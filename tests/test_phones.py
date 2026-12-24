import pytest

from phones import clean_phone


@pytest.mark.parametrize(
    "text",
    ["0300 123-4567", "+92 (300) 1234567", "+92 0300 1234567", "0092 3001234567", "923001234567", "3001234567"],
)
def test_one_mobile_number_has_one_form(text):
    assert clean_phone(text) == "03001234567"


@pytest.mark.parametrize(
    ("text", "expected"),
    [("051 1234567", "0511234567"), ("042 35761234", "04235761234"), ("+44 7911 123456", "+447911123456")],
)
def test_landlines_and_other_countries(text, expected):
    assert clean_phone(text) == expected


@pytest.mark.parametrize(
    "text",
    ["033414843450889", "0300123456", "030012345678", "+92 300 12345", "12345", "0300-abc-4567", "0000000000", ""],
)
def test_wrong_numbers(text):
    assert clean_phone(text) is None
