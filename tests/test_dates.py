from datetime import date, time

import pytest

from dates import closest, resolve_day, resolve_time, say_times
from schemas import SpokenDay, SpokenTime

MONDAY = date(2026, 12, 21)


@pytest.mark.parametrize(
    ("spoken", "expected"),
    [
        ({"days_from_today": 0}, MONDAY),
        ({"days_from_today": 2}, date(2026, 12, 23)),
        ({"weekday": "friday"}, date(2026, 12, 25)),
        ({"weekday": "monday"}, date(2026, 12, 28)),
        ({"weekday": "friday", "next_week": True}, date(2027, 1, 1)),
        ({"day_of_month": 25}, date(2026, 12, 25)),
        ({"day_of_month": 5}, date(2027, 1, 5)),
        ({"day_of_month": 5, "month": 1}, date(2027, 1, 5)),
        ({"day_of_month": 1, "month": 12}, date(2027, 12, 1)),
        ({"day_of_month": 25, "month": 12, "year": 2027}, date(2027, 12, 25)),
        ({"day_of_month": 31, "month": 2}, None),
        ({}, None),
    ],
)
def test_resolve_day(spoken, expected):
    assert resolve_day(SpokenDay(**spoken), MONDAY) == expected


@pytest.mark.parametrize(
    ("spoken", "expected"),
    [
        ({"hour": 4}, time(16, 0)),
        ({"hour": 10, "minute": 30}, time(10, 30)),
        ({"hour": 12}, time(12, 0)),
        ({"hour": 5}, time(17, 0)),
        ({"hour": 8}, time(8, 0)),
        ({"hour": 16}, time(16, 0)),
        ({"hour": 4, "period": "am"}, time(4, 0)),
        ({"hour": 12, "period": "am"}, time(0, 0)),
        ({"hour": 9, "period": "pm"}, time(21, 0)),
    ],
)
def test_resolve_time(spoken, expected):
    assert resolve_time(SpokenTime(**spoken)) == expected


def test_back_to_back_times_are_said_as_a_range():
    times = [time(9), time(9, 30), time(10), time(14)]
    assert say_times(times) == "9:00 AM to 10:00 AM, 2:00 PM"


def test_closest_times_are_in_order():
    assert closest([time(9), time(15), time(16, 30), time(17)], time(16)) == [time(15), time(16, 30), time(17)]
