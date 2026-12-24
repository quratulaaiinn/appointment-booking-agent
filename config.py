import os
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
DATABASE_PATH = BASE_DIR / os.getenv("DATABASE_PATH", "data/bookings.db")

TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Asia/Karachi"))
OPEN_TIME = time.fromisoformat(os.getenv("OPEN_TIME", "09:00"))
CLOSE_TIME = time.fromisoformat(os.getenv("CLOSE_TIME", "17:00"))
SLOT_MINUTES = int(os.getenv("SLOT_MINUTES", "30"))
# ISO weekdays: 1 is Monday, 7 is Sunday.
WORKING_DAYS = {int(day) for day in os.getenv("WORKING_DAYS", "1,2,3,4,5,6").split(",")}
BOOKING_WINDOW_DAYS = int(os.getenv("BOOKING_WINDOW_DAYS", "30"))
API_KEY = os.getenv("API_KEY", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
GOOGLE_CALENDAR_ID = os.getenv("GOOGLE_CALENDAR_ID", "")
GOOGLE_CREDENTIALS_FILE = BASE_DIR / os.getenv("GOOGLE_CREDENTIALS_FILE", "google-credentials.json")

if OPEN_TIME >= CLOSE_TIME:
    raise ValueError("OPEN_TIME must be before CLOSE_TIME")
if SLOT_MINUTES <= 0:
    raise ValueError("SLOT_MINUTES must be > 0")
if not WORKING_DAYS <= set(range(1, 8)):
    raise ValueError("WORKING_DAYS must be ISO weekdays from 1 to 7")
if BOOKING_WINDOW_DAYS <= 0:
    raise ValueError("BOOKING_WINDOW_DAYS must be > 0")
if GOOGLE_CALENDAR_ID and not GOOGLE_CREDENTIALS_FILE.is_file():
    raise ValueError(f"GOOGLE_CALENDAR_ID is set but {GOOGLE_CREDENTIALS_FILE} does not exist")
