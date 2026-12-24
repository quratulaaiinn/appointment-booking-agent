from datetime import date, time, timedelta

import config
from schemas import SpokenDay, SpokenTime

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def resolve_day(spoken: SpokenDay, today: date) -> date | None:
    if spoken.days_from_today is not None:
        return today + timedelta(days=spoken.days_from_today)
    if spoken.weekday:
        target = WEEKDAYS.index(spoken.weekday)
        if spoken.next_week:
            return today + timedelta(days=7 - today.weekday() + target)
        # The next one after today: on a Friday, "Friday" means the one a week away.
        return today + timedelta(days=(target - today.weekday() - 1) % 7 + 1)
    if spoken.day_of_month:
        return _next_date(spoken, today)
    return None


def resolve_time(spoken: SpokenTime) -> time:
    hour = spoken.hour
    if spoken.period == "pm" and hour < 12:
        hour += 12
    elif spoken.period == "am" and hour == 12:
        hour = 0
    said = time(hour, spoken.minute)
    if spoken.period is None and hour < 12:
        # "4" without am or pm is whichever of 4:00 and 16:00 is nearer to opening hours.
        return min(said, said.replace(hour=hour + 12), key=_minutes_from_opening_hours)
    return said


def say_day(day: date) -> str:
    return f"{day:%A} {day.day} {day:%B}"


def say_time(moment: time) -> str:
    return f"{moment:%I:%M %p}".lstrip("0")


def say_times(times: list[time]) -> str:
    """Join back-to-back start times into ranges: 9:00 AM to 11:30 AM, 2:00 PM."""
    ranges = []
    for moment in times:
        if ranges and _minutes(moment) - _minutes(ranges[-1][1]) == config.SLOT_MINUTES:
            ranges[-1][1] = moment
        else:
            ranges.append([moment, moment])
    return ", ".join(
        say_time(first) if first == last else f"{say_time(first)} to {say_time(last)}" for first, last in ranges
    )


def last_start() -> time:
    slots = (_minutes(config.CLOSE_TIME) - _minutes(config.OPEN_TIME)) // config.SLOT_MINUTES
    hour, minute = divmod(_minutes(config.OPEN_TIME) + (slots - 1) * config.SLOT_MINUTES, 60)
    return time(hour, minute)


def closest(times: list[time], wanted: time, count: int = 3) -> list[time]:
    return sorted(sorted(times, key=lambda moment: abs(_minutes(moment) - _minutes(wanted)))[:count])


def _next_date(spoken: SpokenDay, today: date) -> date | None:
    if spoken.month and spoken.year:
        return _make_date(spoken.year, spoken.month, spoken.day_of_month)
    # Without a year or month, take the first matching date that has not passed.
    for ahead in range(13):
        years, month = divmod(today.month - 1 + ahead, 12)
        if spoken.month and spoken.month != month + 1:
            continue
        day = _make_date(today.year + years, month + 1, spoken.day_of_month)
        if day and day >= today:
            return day
    return None


def _make_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _minutes_from_opening_hours(moment: time) -> int:
    return max(_minutes(config.OPEN_TIME) - _minutes(moment), _minutes(moment) - _minutes(config.CLOSE_TIME), 0)


def _minutes(moment: time) -> int:
    return moment.hour * 60 + moment.minute
