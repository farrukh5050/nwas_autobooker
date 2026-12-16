
from enum import Enum
from sqlalchemy import Enum as SAEnum
from enum import Enum

from sqlalchemy import Enum as SAEnum

def pg_enum(cls, name):
    return SAEnum(cls, name=name, values_callable=lambda e: [m.value for m in e])


class EventType(str, Enum):
    TIME_CHANGE = "time_change"
    CANCELLED = "cancelled"
    ABORTED = "aborted"
    REBOOK = "rebook"


class EventStatus(str, Enum):
    PENDING = "pending"
    DONE = "done"        # old "updated"
    SKIPPED = "skipped"
    HELD = "held"  # needs a human decision; never auto-retried


class BookingStatus(str, Enum):
    PENDING = "pending"          # intent committed, not yet sent
    BOOKED = "booked"
    UNCERTAIN = "uncertain"      # sent, outcome unknown
    FAILED = "failed"
    CANCELLED = "cancelled"
    SUPERSEDED = "superseded"    # replaced by a rebook