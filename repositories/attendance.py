from __future__ import annotations

from datetime import date, datetime

from psycopg import Connection


def insert_record(
    conn: Connection, *, user_id: int, d: date, session: str, chat_id: int, message_id: int,
    photo_id: str, received_at: datetime, name_request_timeout_seconds: int,
) -> dict | None:
    """ON CONFLICT DO NOTHING chặn telegram_chat_id + telegram_message_id trùng. None nếu trùng."""
    return conn.execute(
        "INSERT INTO attendance_records (user_id, attendance_date, session, telegram_chat_id, "
        "telegram_message_id, photo_id, photo_received_at, name_request_deadline_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, now() + make_interval(secs => %s)) "
        "ON CONFLICT DO NOTHING RETURNING *",
        (user_id, d, session, chat_id, message_id, photo_id, received_at, name_request_timeout_seconds),
    ).fetchone()


def insert_photo(
    conn: Connection, *, record_id: int, sha256: str, temp_path: str, file_ext: str, size: int, source: str
) -> dict:
    return conn.execute(
        "INSERT INTO attendance_photos (attendance_record_id, sha256, temp_path, file_ext, file_size_bytes, source) "
        "VALUES (%s, %s, %s, %s, %s, %s) RETURNING *",
        (record_id, sha256, temp_path, file_ext, size, source),
    ).fetchone()


def find_other_with_hash(conn: Connection, sha256: str, record_id: int) -> dict | None:
    return conn.execute(
        "SELECT attendance_record_id FROM attendance_photos WHERE sha256 = %s AND attendance_record_id <> %s LIMIT 1",
        (sha256, record_id),
    ).fetchone()


def add_flag(conn: Connection, record_id: int, flag: str) -> None:
    conn.execute(
        "UPDATE attendance_records SET flags = array_append(flags, %s) WHERE id = %s",
        (flag, record_id),
    )


def set_sales_point_name(
    conn: Connection, record_id: int, telegram_user_id: int, name: str
) -> dict | None:
    return conn.execute(
        "UPDATE attendance_records SET sales_point_name = %s "
        "WHERE id = %s AND user_id = "
        "(SELECT id FROM users WHERE telegram_user_id = %s) "
        "AND sales_point_name IS NULL AND cancelled_at IS NULL "
        "AND name_request_deadline_at > now() RETURNING *",
        (name, record_id, telegram_user_id),
    ).fetchone()


def get_record_for_name_submission(
    conn: Connection, record_id: int, telegram_user_id: int
) -> dict | None:
    return conn.execute(
        "SELECT r.* FROM attendance_records r JOIN users u ON u.id = r.user_id "
        "WHERE r.id = %s AND u.telegram_user_id = %s FOR UPDATE",
        (record_id, telegram_user_id),
    ).fetchone()


def complete_checkin(
    conn: Connection, record_id: int, *, final_status: str, flags: list[str], resubmit_allowed: bool
) -> dict | None:
    return conn.execute(
        "UPDATE attendance_records SET final_status = %s, flags = %s, "
        "punctuality_status = 'NOT_EVALUATED', resubmit_allowed = %s, "
        "processed_at = now(), checkin_completed_at = now() "
        "WHERE id = %s AND sales_point_name IS NOT NULL AND checkin_completed_at IS NULL "
        "AND verification_status NOT IN ('PENDING', 'PROCESSING') "
        "RETURNING *",
        (final_status, flags, resubmit_allowed, record_id),
    ).fetchone()


def list_checkins_ready_to_complete(conn: Connection, limit: int = 100) -> list[dict]:
    return conn.execute(
        "SELECT * FROM attendance_records WHERE sales_point_name IS NOT NULL "
        "AND checkin_completed_at IS NULL AND verification_status NOT IN ('PENDING', 'PROCESSING') "
        "AND superseded_at IS NULL ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED",
        (limit,),
    ).fetchall()


def create_verification_job(conn: Connection, record_id: int) -> None:
    conn.execute(
        "INSERT INTO verification_jobs (attendance_record_id) VALUES (%s) ON CONFLICT DO NOTHING", (record_id,)
    )


def get_photo_for_upload(conn: Connection, photo_id: int) -> dict | None:
    return conn.execute(
        "SELECT p.*, r.attendance_date, r.session, r.user_id FROM attendance_photos p "
        "JOIN attendance_records r ON r.id = p.attendance_record_id WHERE p.id = %s",
        (photo_id,),
    ).fetchone()


def mark_uploaded(conn: Connection, photo_id: int, public_id: str) -> None:
    conn.execute(
        "UPDATE attendance_photos SET storage_backend = 'cloudinary', cloudinary_public_id = %s, "
        "uploaded_at = now(), last_upload_error = NULL WHERE id = %s",
        (public_id, photo_id),
    )


def mark_saved_locally(conn: Connection, photo_id: int, path: str) -> None:
    conn.execute(
        "UPDATE attendance_photos SET storage_backend = 'local', temp_path = %s, uploaded_at = now(), "
        "last_upload_error = NULL WHERE id = %s",
        (path, photo_id),
    )


def mark_upload_failed(conn: Connection, photo_id: int, error: str) -> None:
    conn.execute(
        "UPDATE attendance_photos SET upload_attempts = upload_attempts + 1, last_upload_error = %s WHERE id = %s",
        (error[:500], photo_id),
    )


def list_pending_uploads(conn: Connection, limit: int, max_attempts: int) -> list[int]:
    rows = conn.execute(
        "SELECT id FROM attendance_photos WHERE storage_backend = 'cloudinary' "
        "AND cloudinary_public_id IS NULL AND upload_attempts < %s "
        "ORDER BY id LIMIT %s",
        (max_attempts, limit),
    ).fetchall()
    return [r["id"] for r in rows]


def get_photo_with_status(conn: Connection, photo_id: int) -> dict | None:
    return conn.execute(
        "SELECT p.*, r.verification_status FROM attendance_photos p "
        "JOIN attendance_records r ON r.id = p.attendance_record_id WHERE p.id = %s",
        (photo_id,),
    ).fetchone()


def clear_temp_path(conn: Connection, photo_id: int) -> None:
    conn.execute("UPDATE attendance_photos SET temp_path = NULL WHERE id = %s", (photo_id,))


def clear_local_path(conn: Connection, path: str) -> None:
    conn.execute(
        "UPDATE attendance_photos SET temp_path = NULL WHERE temp_path = %s AND storage_backend = 'local'",
        (path,),
    )


def set_temp_path(conn: Connection, photo_id: int, path: str) -> None:
    conn.execute("UPDATE attendance_photos SET temp_path = %s WHERE id = %s", (path, photo_id))


def get_latest_active_for_session(conn: Connection, user_id: int, d: date, session: str) -> dict | None:
    return conn.execute(
        "SELECT id, resubmit_allowed, final_status, flags, sales_point_name, "
        "name_request_deadline_at, cancelled_at FROM attendance_records "
        "WHERE user_id = %s AND attendance_date = %s AND session = %s "
        "AND superseded_at IS NULL AND cancelled_at IS NULL "
        "ORDER BY id DESC LIMIT 1",
        (user_id, d, session),
    ).fetchone()


def list_expired_pending_name_requests(conn: Connection, limit: int = 100) -> list[dict]:
    return conn.execute(
        "SELECT * FROM attendance_records "
        "WHERE sales_point_name IS NULL AND cancelled_at IS NULL AND checkin_completed_at IS NULL "
        "AND name_request_deadline_at <= now() "
        "ORDER BY name_request_deadline_at LIMIT %s FOR UPDATE SKIP LOCKED",
        (limit,),
    ).fetchall()


def cancel_pending_name_request(conn: Connection, record_id: int) -> dict | None:
    record = conn.execute(
        "UPDATE attendance_records SET final_status = 'CANCELLED', "
        "verification_status = 'CANCELLED', cancelled_at = now(), "
        "cancelled_reason = 'NAME_REQUEST_TIMEOUT', processed_at = now(), "
        "checkin_completed_at = now(), resubmit_allowed = FALSE "
        "WHERE id = %s AND sales_point_name IS NULL AND cancelled_at IS NULL "
        "AND checkin_completed_at IS NULL AND name_request_deadline_at <= now() "
        "RETURNING *",
        (record_id,),
    ).fetchone()
    if record is None:
        return None
    conn.execute(
        "UPDATE verification_jobs SET status = 'DONE', last_error = 'CHECKIN_CANCELLED', "
        "locked_by = NULL, locked_at = NULL "
        "WHERE attendance_record_id = %s AND status IN ('QUEUED', 'RUNNING')",
        (record_id,),
    )
    return record


def count_resubmission_attempts(conn: Connection, record_id: int) -> int:
    """Đếm số bản ghi trong chuỗi thay ảnh của record_id, không đếm check-in mới trong buổi."""
    return conn.execute(
        "WITH RECURSIVE chain(id) AS ("
        " SELECT id FROM attendance_records WHERE id = %s "
        " UNION ALL "
        " SELECT r.id FROM attendance_records r JOIN chain c ON r.superseded_by = c.id"
        ") SELECT count(*) AS n FROM chain",
        (record_id,),
    ).fetchone()["n"]


def lock_record(conn: Connection, record_id: int) -> dict | None:
    return conn.execute("SELECT * FROM attendance_records WHERE id = %s FOR UPDATE", (record_id,)).fetchone()


def mark_superseded(conn: Connection, record_id: int) -> None:
    conn.execute(
        "UPDATE attendance_records SET superseded_at = now(), resubmit_allowed = FALSE, "
        "final_status = CASE WHEN final_status = 'PENDING_REVIEW' THEN 'REJECTED' ELSE final_status END WHERE id = %s",
        (record_id,),
    )


def link_superseded(conn: Connection, old_id: int, new_id: int) -> None:
    conn.execute("UPDATE attendance_records SET superseded_by = %s WHERE id = %s", (new_id, old_id))
