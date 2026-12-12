"""Tiếp nhận điểm danh: kiểm tra quyền/ngày/buổi và chống trùng tin nhắn bằng transaction."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from database.connection import get_conn
from repositories import attendance, audit, conversations, holidays, users
from services import punctuality
from services.workcalendar import is_working_day, session_for, to_local

# Giữ tối đa 3 lần gửi lại trong một chuỗi thay ảnh; không giới hạn check-in mới trong buổi.
MAX_RESUBMISSION_ATTEMPTS = 3
NAME_REQUEST_TIMEOUT_SECONDS = 3 * 60


@dataclass(frozen=True)
class PhotoIntake:
    telegram_user_id: int
    chat_id: int
    message_id: int
    file_unique_id: str
    received_at: datetime  # msg.date (UTC) - thời điểm Telegram nhận ảnh
    sha256: str
    temp_path: str
    file_ext: str
    file_size: int
    source: str  # PHOTO | DOCUMENT


@dataclass(frozen=True)
class Eligibility:
    # NOT_REGISTERED | PENDING | REJECTED | DISABLED | NON_WORKING_DAY |
    # PENDING_SALES_POINT_NAME | DUPLICATE | OK
    kind: str
    user: dict | None = None
    work_date: date | None = None
    session: str | None = None
    holiday_name: str | None = None
    supersedes: int | None = None  # id bản ghi được phép thay thế bằng ảnh gửi lại
    cancelled: CancelledCheckin | None = None


@dataclass(frozen=True)
class IntakeResult:
    kind: str  # như Eligibility
    user: dict | None = None
    work_date: date | None = None
    session: str | None = None
    holiday_name: str | None = None
    record: dict | None = None
    photo: dict | None = None
    flagged: bool = False
    superseded_id: int | None = None
    cancelled: CancelledCheckin | None = None


@dataclass(frozen=True)
class SalesPointNameResult:
    kind: str  # NO_STATE | INVALID | COMPLETED | WAITING | NOT_FOUND | EXPIRED | ALREADY_COMPLETED
    completion: CheckinCompletion | None = None


@dataclass(frozen=True)
class CheckinCompletion:
    final_status: str
    reason: str | None
    resubmit_allowed: bool
    telegram_chat_id: int
    telegram_message_id: int
    sales_point_name: str


@dataclass(frozen=True)
class CancelledCheckin:
    telegram_chat_id: int
    telegram_message_id: int


class _Duplicate(Exception):
    pass


def _check(conn, telegram_user_id: int, received_at: datetime, tz: str) -> Eligibility:
    user = users.get_by_telegram_id(conn, telegram_user_id)
    if user is None:
        return Eligibility("NOT_REGISTERED")
    if user["status"] != "APPROVED":
        return Eligibility(user["status"], user)
    local = to_local(received_at, tz)
    d, session = local.date(), session_for(local)
    override = holidays.get(conn, d)
    if not is_working_day(d, override):
        return Eligibility("NON_WORKING_DAY", user, d, session, override["name"] if override else None)
    active = attendance.get_latest_active_for_session(conn, user["id"], d, session)
    if active is None:
        return Eligibility("OK", user, d, session)
    if active["sales_point_name"] is None:
        cancelled = _cancel_pending_name_request(conn, active["id"])
        active = attendance.get_latest_active_for_session(conn, user["id"], d, session)
        if active is None:
            return Eligibility("OK", user, d, session, cancelled=cancelled)
        if cancelled is None and active["sales_point_name"] is None:
            return Eligibility("PENDING_SALES_POINT_NAME", user, d, session)
    retryable_mismatch = {"CAPTURE_DATE_MISMATCH", "CAPTURE_SESSION_MISMATCH"}
    if (
        active["resubmit_allowed"]
        or active["final_status"] == "REJECTED"
        or retryable_mismatch.intersection(active["flags"])
    ):
        if attendance.count_resubmission_attempts(conn, active["id"]) < MAX_RESUBMISSION_ATTEMPTS:
            return Eligibility("OK", user, d, session, supersedes=active["id"])
    return Eligibility("OK", user, d, session)


def precheck(telegram_user_id: int, received_at: datetime, tz: str) -> Eligibility:
    """Kiểm tra rẻ trước khi tải ảnh."""
    with get_conn() as conn:
        return _check(conn, telegram_user_id, received_at, tz)


def normalize_sales_point_name(raw_name: str | None) -> str | None:
    if not raw_name:
        return None
    name = " ".join(raw_name.split())
    return name if 1 <= len(name) <= 200 else None


def _cancel_pending_name_request(conn, record_id: int) -> CancelledCheckin | None:
    record = attendance.cancel_pending_name_request(conn, record_id)
    if record is None:
        return None
    user = users.get_by_id(conn, record["user_id"])
    if user is not None:
        conversations.clear_if_attendance_record(
            conn, user["telegram_user_id"], record["telegram_chat_id"], record["id"]
        )
    audit.add(
        conn,
        action="ATTENDANCE_CHECKIN_CANCELLED",
        entity_type="attendance_records",
        entity_id=record["id"],
        actor_type="SYSTEM",
        new_value={
            "final_status": "CANCELLED",
            "cancelled_reason": "NAME_REQUEST_TIMEOUT",
        },
        reason="Không nhập tên điểm bán trong 3 phút",
    )
    return CancelledCheckin(record["telegram_chat_id"], record["telegram_message_id"])


def cancel_expired_pending_checkins(limit: int = 100) -> list[CancelledCheckin]:
    with get_conn() as conn:
        records = attendance.list_expired_pending_name_requests(conn, limit)
        results = [_cancel_pending_name_request(conn, record["id"]) for record in records]
        return [result for result in results if result is not None]


def complete_checkin(conn, record: dict, tz: str) -> CheckinCompletion | None:
    if (
        not record["sales_point_name"]
        or record["checkin_completed_at"] is not None
        or record["verification_status"] in ("PENDING", "PROCESSING")
    ):
        return None

    flags = [flag for flag in record["flags"] if flag not in punctuality.EVAL_FLAGS]
    if record["verification_status"] == "VERIFIED_AUTHENTIC":
        evaluation = punctuality.evaluate(
            session=record["session"],
            capture_time=record["photo_taken_at"],
            tz=tz,
        )
        flags.extend(flag for flag in evaluation.flags if flag not in flags)
        final_status = evaluation.final_status
        reason = (
            "SESSION_MISMATCH" if "CAPTURE_SESSION_MISMATCH" in evaluation.flags
            else "NO_CAPTURE_TIME" if "NO_CAPTURE_TIME" in evaluation.flags
            else None
        )
    else:
        final_status = "REJECTED"
        reason = "OCR_READ_FAILED"

    resubmit_allowed = (
        final_status == "REJECTED"
        and attendance.count_resubmission_attempts(conn, record["id"]) < MAX_RESUBMISSION_ATTEMPTS
    )
    completed = attendance.complete_checkin(
        conn,
        record["id"],
        final_status=final_status,
        flags=flags,
        resubmit_allowed=resubmit_allowed,
    )
    if completed is None:
        return None

    audit.add(
        conn,
        action="ATTENDANCE_CHECKIN_COMPLETED",
        entity_type="attendance_records",
        entity_id=record["id"],
        actor_type="SYSTEM",
        new_value={
            "final_status": final_status,
            "sales_point_name": record["sales_point_name"],
            "capture_session_matches": final_status == "VALID",
            "resubmit_allowed": resubmit_allowed,
        },
        reason=reason,
    )
    return CheckinCompletion(
        final_status=final_status,
        reason=reason,
        resubmit_allowed=resubmit_allowed,
        telegram_chat_id=record["telegram_chat_id"],
        telegram_message_id=record["telegram_message_id"],
        sales_point_name=record["sales_point_name"],
    )


def submit_sales_point_name(
    telegram_user_id: int, chat_id: int, raw_name: str | None, tz: str = "Asia/Ho_Chi_Minh"
) -> SalesPointNameResult:
    with get_conn() as conn:
        state = conversations.get_state(conn, telegram_user_id, chat_id, for_update=True)
        if not state or state["state"] != conversations.AWAITING_SALES_POINT_NAME:
            return SalesPointNameResult("NO_STATE")
        name = normalize_sales_point_name(raw_name)
        if name is None:
            return SalesPointNameResult("INVALID")
        record_id = state["data"].get("attendance_record_id")
        if not isinstance(record_id, int):
            conversations.clear(conn, telegram_user_id, chat_id)
            return SalesPointNameResult("NOT_FOUND")
        record = attendance.get_record_for_name_submission(conn, record_id, telegram_user_id)
        if record is None:
            conversations.clear(conn, telegram_user_id, chat_id)
            return SalesPointNameResult("NOT_FOUND")
        if record["cancelled_at"] is not None or record["final_status"] == "CANCELLED":
            conversations.clear(conn, telegram_user_id, chat_id)
            return SalesPointNameResult("EXPIRED")
        if record["sales_point_name"] is not None:
            conversations.clear(conn, telegram_user_id, chat_id)
            return SalesPointNameResult("ALREADY_COMPLETED")

        record = attendance.set_sales_point_name(conn, record_id, telegram_user_id, name)
        if record is None:
            cancelled = _cancel_pending_name_request(conn, record_id)
            conversations.clear(conn, telegram_user_id, chat_id)
            if cancelled is not None:
                return SalesPointNameResult("EXPIRED")
            return SalesPointNameResult("NOT_FOUND")
        if record:
            audit.add(
                conn,
                action="ATTENDANCE_SALES_POINT_NAME_SET",
                entity_type="attendance_records",
                entity_id=record_id,
                actor_telegram_id=telegram_user_id,
                actor_type="USER",
                new_value={"sales_point_name": name},
            )
        conversations.clear(conn, telegram_user_id, chat_id)
        if record is None:
            return SalesPointNameResult("NOT_FOUND")
        completion = complete_checkin(conn, record, tz)
        return SalesPointNameResult("COMPLETED" if completion else "WAITING", completion)


def complete_pending_checkins(tz: str, limit: int = 100) -> list[CheckinCompletion]:
    with get_conn() as conn:
        records = attendance.list_checkins_ready_to_complete(conn, limit)
        results = [complete_checkin(conn, record, tz) for record in records]
        return [result for result in results if result is not None]


def record_intake(intake: PhotoIntake, tz: str) -> IntakeResult:
    """Một transaction: kiểm tra lại -> đánh dấu bản ghi cũ nếu gửi lại -> tạo bản ghi/ảnh/job/audit."""
    with get_conn() as conn:
        el = _check(conn, intake.telegram_user_id, intake.received_at, tz)
        if el.kind != "OK":
            return IntakeResult(el.kind, el.user, el.work_date, el.session, el.holiday_name)

        try:
            with conn.transaction():  # savepoint: nếu thua cuộc đua thì hoàn tác cả việc đánh dấu thay thế
                if el.supersedes:
                    old = attendance.lock_record(conn, el.supersedes)
                    if old is None or old["superseded_at"] is not None or not old["resubmit_allowed"]:
                        raise _Duplicate
                    attendance.mark_superseded(conn, old["id"])  # phải trước khi chèn bản ghi mới (unique một phần)

                record = attendance.insert_record(
                    conn,
                    user_id=el.user["id"],
                    d=el.work_date,
                    session=el.session,
                    chat_id=intake.chat_id,
                    message_id=intake.message_id,
                    photo_id=intake.file_unique_id,
                    received_at=intake.received_at,
                    name_request_timeout_seconds=NAME_REQUEST_TIMEOUT_SECONDS,
                )
                if record is None:  # thua cuộc đua với tin nhắn khác của cùng người/buổi (hoặc tin nhắn đã xử lý)
                    raise _Duplicate

                conversations.set_state(
                    conn,
                    intake.telegram_user_id,
                    intake.chat_id,
                    conversations.AWAITING_SALES_POINT_NAME,
                    {
                        "attendance_record_id": record["id"],
                        "name_request_deadline_at": record["name_request_deadline_at"].isoformat(),
                    },
                    ttl_minutes=3,
                )

                if el.supersedes:
                    attendance.link_superseded(conn, el.supersedes, record["id"])
                    audit.add(
                        conn, action="ATTENDANCE_SUPERSEDED", entity_type="attendance_records", entity_id=el.supersedes,
                        actor_telegram_id=intake.telegram_user_id, actor_type="USER",
                        new_value={"superseded_by": record["id"]},
                        reason="Gửi ảnh thay thế sau khi ảnh trước bị từ chối hoặc sai ngày/buổi",
                    )

                flagged = attendance.find_other_with_hash(conn, intake.sha256, record["id"]) is not None
                photo = attendance.insert_photo(
                    conn,
                    record_id=record["id"],
                    sha256=intake.sha256,
                    temp_path=intake.temp_path,
                    file_ext=intake.file_ext,
                    size=intake.file_size,
                    source=intake.source,
                )
                if flagged:
                    attendance.add_flag(conn, record["id"], "DUPLICATE_PHOTO_HASH")
                attendance.create_verification_job(conn, record["id"])
                audit.add(
                    conn,
                    action="ATTENDANCE_RECEIVED",
                    entity_type="attendance_records",
                    entity_id=record["id"],
                    actor_telegram_id=intake.telegram_user_id,
                    actor_type="USER",
                    new_value={
                        "date": el.work_date.isoformat(),
                        "session": el.session,
                        "sha256": intake.sha256,
                        "flags": ["DUPLICATE_PHOTO_HASH"] if flagged else [],
                        "resubmission": bool(el.supersedes),
                    },
                )
        except _Duplicate:
            return IntakeResult("DUPLICATE", el.user, el.work_date, el.session)
        return IntakeResult(
            "OK", el.user, el.work_date, el.session, None, record, photo, flagged, el.supersedes,
            cancelled=el.cancelled,
        )
