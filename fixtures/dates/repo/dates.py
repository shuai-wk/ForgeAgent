from datetime import date, timedelta


def tomorrow(day: date) -> date:
    if day.month == 2 and day.day == 28:
        return date(day.year, 3, 1)
    return day + timedelta(days=1)
