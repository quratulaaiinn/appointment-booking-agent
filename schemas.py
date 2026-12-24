from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, StringConstraints


class Booking(BaseModel):
    id: int
    name: str
    phone: str
    start: datetime
    end: datetime
    status: Literal["confirmed", "cancelled"]


class BookingRequest(BaseModel):
    name: str
    phone: str
    start: datetime


class CancelRequest(BaseModel):
    phone: str


class RescheduleRequest(BaseModel):
    phone: str
    start: datetime


class ChatRequest(BaseModel):
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    session_id: UUID | None = None


class AgentReply(BaseModel):
    reply: str
    options: list[str] = []  # short answers the page shows as buttons
    booking: Booking | None = None  # the booking this turn made or changed


class ChatReply(AgentReply):
    session_id: UUID


# What Gemini fills in. The field descriptions are sent to it as part of the schema.
class SpokenDay(BaseModel):
    days_from_today: int | None = Field(
        None, ge=-366, le=366, description="0 for today or aaj, 1 for tomorrow or kal, 2 for parson"
    )
    weekday: (
        Literal["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"] | None
    ) = None
    next_week: bool = Field(False, description="True only if the customer says next week or agle hafte")
    day_of_month: int | None = Field(None, ge=1, le=31)
    month: int | None = Field(None, ge=1, le=12)
    year: int | None = Field(None, description="Only if the customer says the year")


class SpokenTime(BaseModel):
    hour: int = Field(ge=0, le=23, description="The hour as the customer said it")
    minute: int = Field(0, ge=0, le=59)
    period: Literal["am", "pm"] | None = Field(
        None, description="Only if the customer says am or pm, or a part of the day such as subah or shaam"
    )


class Understanding(BaseModel):
    intent: Literal["check", "list", "book", "reschedule", "cancel", "stop"] | None = Field(
        None,
        description="check: ask what times are free. list: see their own bookings. book: make a new one. "
        "reschedule: move one. cancel: cancel one. stop: drop the current request. "
        "Null if the message only answers the assistant or adds a detail.",
    )
    name: str | None = Field(None, description="The customer's own name, if they give it")
    day: SpokenDay | None = Field(
        None, description="The day they want. For reschedule, the new day. For cancel, the day of the booking"
    )
    time: SpokenTime | None = Field(
        None, description="The time they want. For reschedule, the new time. For cancel, the time of the booking"
    )
    booking_id: int | None = Field(None, description="The number of an existing booking")
