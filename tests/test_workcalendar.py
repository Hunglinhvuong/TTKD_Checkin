from datetime import date

from services.workcalendar import is_working_day


def test_default_working_days_include_saturday():
    assert is_working_day(date(2026, 12, 12), None) is True


def test_default_working_days_exclude_sunday():
    assert is_working_day(date(2026, 12, 13), None) is False


def test_holiday_override_takes_precedence():
    assert is_working_day(date(2026, 12, 12), {"is_working_day": False}) is False
    assert is_working_day(date(2026, 12, 13), {"is_working_day": True}) is True
