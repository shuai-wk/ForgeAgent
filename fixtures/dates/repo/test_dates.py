from datetime import date

from dates import tomorrow


def test_leap_day():
    assert tomorrow(date(2024, 2, 28)) == date(2024, 2, 29), "LEAP_DAY"


def test_ordinary_february():
    assert tomorrow(date(2023, 2, 28)) == date(2023, 3, 1)


def test_year_end():
    assert tomorrow(date(2024, 12, 31)) == date(2025, 1, 1)
