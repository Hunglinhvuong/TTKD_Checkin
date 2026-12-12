-- Giai đoạn 8b: cho phép nhiều lượt check-in trong cùng ngày/buổi.
-- Các lượt gửi lại ảnh bị từ chối vẫn dùng cơ chế supersede riêng.
DROP INDEX uq_attendance_user_date_session_active;

CREATE INDEX idx_attendance_user_date_session_active
    ON attendance_records(user_id, attendance_date, session, id DESC)
    WHERE superseded_at IS NULL AND cancelled_at IS NULL;
