-- Giai đoạn 8a: xác nhận check-in phải nhập tên điểm bán trong 3 phút.
-- Bản ghi hết hạn được soft-cancel, giữ nguyên lịch sử ảnh/OCR/audit.
ALTER TABLE attendance_records
    ADD COLUMN name_request_deadline_at TIMESTAMPTZ,
    ADD COLUMN cancelled_at             TIMESTAMPTZ,
    ADD COLUMN cancelled_reason         TEXT;

-- Các bản ghi đang chờ nhập tên trước migration được cấp 3 phút kể từ lúc migrate.
UPDATE attendance_records
SET name_request_deadline_at = now() + make_interval(mins => 3)
WHERE sales_point_name IS NULL
  AND checkin_completed_at IS NULL
  AND cancelled_at IS NULL;

ALTER TABLE attendance_records DROP CONSTRAINT attendance_records_final_status_check;
ALTER TABLE attendance_records
    ADD CONSTRAINT attendance_records_final_status_check
    CHECK (final_status IN ('RECEIVED', 'VALID', 'LATE', 'REJECTED', 'PENDING_REVIEW', 'CANCELLED'));

ALTER TABLE attendance_records DROP CONSTRAINT attendance_records_verification_status_check;
ALTER TABLE attendance_records
    ADD CONSTRAINT attendance_records_verification_status_check
    CHECK (verification_status IN
        ('PENDING', 'PROCESSING', 'VERIFIED_AUTHENTIC', 'VERIFIED_FAKE', 'VERIFIED_NOT_FOUND',
         'UNABLE_TO_VERIFY', 'AUTOMATION_ERROR', 'MANUAL_REVIEW', 'CANCELLED'));

DROP INDEX uq_attendance_user_date_session_active;
CREATE UNIQUE INDEX uq_attendance_user_date_session_active
    ON attendance_records(user_id, attendance_date, session)
    WHERE superseded_at IS NULL AND cancelled_at IS NULL;

CREATE INDEX idx_attendance_pending_name_request
    ON attendance_records(name_request_deadline_at)
    WHERE sales_point_name IS NULL
      AND cancelled_at IS NULL
      AND checkin_completed_at IS NULL;
