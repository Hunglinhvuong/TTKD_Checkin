from contextlib import contextmanager
from datetime import datetime
import logging
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from bot import app as bot_app
from config.logging_config import setup_logging
from repositories import attendance as attendance_repo
from services import attendance as attendance_service
from services import verification
from services.verification_types import VerificationOutcome


def test_pending_name_request_blocks_another_photo(monkeypatch):
    user = {"id": 10, "status": "APPROVED"}
    active = {
        "id": 20,
        "resubmit_allowed": False,
        "final_status": "RECEIVED",
        "flags": [],
        "sales_point_name": None,
        "name_request_deadline_at": datetime(2026, 12, 12, 12, 3, tzinfo=ZoneInfo("UTC")),
        "cancelled_at": None,
    }
    monkeypatch.setattr(attendance_service.users, "get_by_telegram_id", lambda *_: user)
    monkeypatch.setattr(attendance_service.holidays, "get", lambda *_: None)
    monkeypatch.setattr(
        attendance_service.attendance,
        "get_latest_active_for_session",
        lambda *_: active,
    )
    monkeypatch.setattr(
        attendance_service.attendance,
        "cancel_pending_name_request",
        lambda *_: None,
    )

    result = attendance_service._check(
        object(),
        telegram_user_id=100,
        received_at=datetime(2026, 12, 14, 10, tzinfo=ZoneInfo("UTC")),
        tz="Asia/Ho_Chi_Minh",
    )

    assert result.kind == "PENDING_SALES_POINT_NAME"


def test_completed_checkin_allows_another_photo_in_same_session(monkeypatch):
    user = {"id": 10, "status": "APPROVED"}
    active = {
        "id": 20,
        "resubmit_allowed": False,
        "final_status": "VALID",
        "flags": [],
        "sales_point_name": "Cửa hàng A",
        "name_request_deadline_at": None,
        "cancelled_at": None,
    }
    monkeypatch.setattr(attendance_service.users, "get_by_telegram_id", lambda *_: user)
    monkeypatch.setattr(attendance_service.holidays, "get", lambda *_: None)
    monkeypatch.setattr(
        attendance_service.attendance,
        "get_latest_active_for_session",
        lambda *_: active,
    )
    monkeypatch.setattr(
        attendance_service.attendance,
        "count_resubmission_attempts",
        lambda *_: (_ for _ in ()).throw(AssertionError("completed check-in must not count as resubmission")),
    )

    result = attendance_service._check(
        object(),
        telegram_user_id=100,
        received_at=datetime(2026, 12, 14, 10, tzinfo=ZoneInfo("UTC")),
        tz="Asia/Ho_Chi_Minh",
    )

    assert result.kind == "OK"
    assert result.supersedes is None


def test_rejected_checkin_keeps_resubmission_behavior(monkeypatch):
    user = {"id": 10, "status": "APPROVED"}
    active = {
        "id": 20,
        "resubmit_allowed": True,
        "final_status": "REJECTED",
        "flags": [],
        "sales_point_name": "Cửa hàng A",
        "name_request_deadline_at": None,
        "cancelled_at": None,
    }
    monkeypatch.setattr(attendance_service.users, "get_by_telegram_id", lambda *_: user)
    monkeypatch.setattr(attendance_service.holidays, "get", lambda *_: None)
    monkeypatch.setattr(
        attendance_service.attendance,
        "get_latest_active_for_session",
        lambda *_: active,
    )
    monkeypatch.setattr(attendance_service.attendance, "count_resubmission_attempts", lambda *_: 1)

    result = attendance_service._check(
        object(),
        telegram_user_id=100,
        received_at=datetime(2026, 12, 14, 10, tzinfo=ZoneInfo("UTC")),
        tz="Asia/Ho_Chi_Minh",
    )

    assert result.kind == "OK"
    assert result.supersedes == 20


def test_resubmission_attempt_count_is_scoped_to_record_chain():
    class Conn:
        def execute(self, sql, params):
            assert "WITH RECURSIVE" in sql
            assert params == (20,)
            return SimpleNamespace(fetchone=lambda: {"n": 2})

    assert attendance_repo.count_resubmission_attempts(Conn(), 20) == 2


def test_cancelled_verification_job_does_not_save_ocr(monkeypatch):
    calls = []

    @contextmanager
    def fake_get_conn():
        yield object()

    monkeypatch.setattr(verification, "get_conn", fake_get_conn)
    monkeypatch.setattr(
        verification.repo,
        "get_record",
        lambda *_args, **_kwargs: {"cancelled_at": datetime(2026, 12, 12, tzinfo=ZoneInfo("UTC"))},
    )
    monkeypatch.setattr(
        verification.repo,
        "finish_job",
        lambda *_args, **_kwargs: calls.append(("job", _args, _kwargs)),
    )
    monkeypatch.setattr(
        verification.repo,
        "finish_log",
        lambda *_args, **_kwargs: calls.append(("log", _args, _kwargs)),
    )
    monkeypatch.setattr(
        verification.repo,
        "save_ocr_result",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("OCR must not be saved")),
    )

    job = verification.ClaimedJob(
        job_id=1,
        record_id=2,
        attempts=1,
        max_attempts=3,
        log_id=3,
        record={},
        photo={},
    )
    result = verification.complete(job, VerificationOutcome("VERIFIED_AUTHENTIC"))

    assert result.kind == "CANCELLED"
    assert [call[0] for call in calls] == ["job", "log"]


def test_bot_timeout_sweep_notifies_user(monkeypatch, caplog):
    sent = []

    class Bot:
        async def send_message(self, chat_id, text, **kwargs):
            sent.append((chat_id, text, kwargs))

    cancelled = attendance_service.CancelledCheckin(
        telegram_chat_id=-100,
        telegram_message_id=42,
    )
    monkeypatch.setattr(
        attendance_service,
        "cancel_expired_pending_checkins",
        lambda: [cancelled],
    )

    import asyncio

    caplog.set_level(logging.INFO, logger="bot.app")
    asyncio.run(bot_app._expire_pending_name_requests(SimpleNamespace(bot=Bot())))

    assert len(sent) == 1
    assert sent[0][0] == -100
    assert "hủy" in sent[0][1]
    assert "gửi lại" in sent[0][1]
    assert sent[0][2]["reply_to_message_id"] == 42
    assert sent[0][2]["allow_sending_without_reply"] is True
    assert sum("hết thời gian nhập tên" in record.message for record in caplog.records) == 1


def test_bot_timeout_sweep_does_not_log_when_nothing_cancelled(monkeypatch, caplog):
    monkeypatch.setattr(attendance_service, "cancel_expired_pending_checkins", lambda: [])

    import asyncio

    caplog.set_level(logging.INFO, logger="bot.app")
    asyncio.run(bot_app._expire_pending_name_requests(SimpleNamespace(bot=object())))

    assert not [record for record in caplog.records if "hết thời gian nhập tên" in record.message]


def test_scheduler_success_logs_are_suppressed():
    root = logging.getLogger()
    scheduler = logging.getLogger("apscheduler")
    original_handlers = list(root.handlers)
    original_root_level = root.level
    original_scheduler_level = scheduler.level
    try:
        setup_logging("DEBUG")
        assert scheduler.level == logging.WARNING
    finally:
        root.handlers[:] = original_handlers
        root.setLevel(original_root_level)
        scheduler.setLevel(original_scheduler_level)
