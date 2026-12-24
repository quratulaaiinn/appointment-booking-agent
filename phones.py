import re


def clean_phone(text: str) -> str | None:
    """Return one standard form of a phone number, or None if it cannot be a real one.

    Pakistani numbers become 03001234567 however they are written, so a customer who books with
    0300 and comes back with +92 300 is the same customer. Other countries need + or 00.
    """
    phone = re.sub(r"[\s()-]", "", text)
    phone = re.sub(r"^00", "+", phone)
    phone = re.sub(r"^(?:\+920?|92(?=\d{10}$)|(?=3\d{9}$))", "0", phone)
    # Mobile: 03 and 9 digits. Landline: area code and number, 10 or 11 digits together.
    if re.fullmatch(r"03\d{9}|0[1-24-9]\d{8,9}|\+[1-9]\d{7,14}", phone, re.ASCII):
        return phone
    return None
