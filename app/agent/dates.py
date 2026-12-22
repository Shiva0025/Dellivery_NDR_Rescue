"""Dates and delivery slots in IST.

TMS rule (verified on the sandbox): a re-attempt date must be between today and today+3 in IST, and
never a Sunday. Slots are morning, afternoon and evening; each has a time window (SLOT_WINDOWS) that
the agent names when it offers or confirms a slot, e.g. "evening (4pm-7pm)".
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Literal

IST = timezone(timedelta(hours=5, minutes=30), "IST")  # fixed offset: India has no daylight saving
MAX_DAYS_AHEAD = 3
SLOTS = ("morning", "afternoon", "evening")
# A slot for today is offered only if at least this much of it is left.
MIN_LEAD = timedelta(hours=1)

DayCheck = Literal["ok", "sunday", "past", "too_far"]


@dataclass(frozen=True)
class SlotWindow:
    name: str
    start_hour: int
    end_hour: int


def parse_slot_windows(spec: str) -> dict[str, SlotWindow]:
    """'morning:09-12,afternoon:12-16,evening:16-19' -> {name: SlotWindow}."""
    windows: dict[str, SlotWindow] = {}
    for part in spec.split(","):
        name, _, hours = part.strip().partition(":")
        start, _, end = hours.partition("-")
        windows[name.strip()] = SlotWindow(name.strip(), int(start), int(end))
    missing = set(SLOTS) - windows.keys()
    if missing:
        raise ValueError(f"SLOT_WINDOWS is missing {sorted(missing)}")
    return windows


def to_ist(now: datetime) -> datetime:
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return now.astimezone(IST)


def today_ist(now: datetime) -> date:
    return to_ist(now).date()


def check_day(day: date, now: datetime) -> DayCheck:
    today = today_ist(now)
    if day < today:
        return "past"
    if day > today + timedelta(days=MAX_DAYS_AHEAD):
        return "too_far"
    if day.weekday() == 6:
        return "sunday"
    return "ok"


def slot_available(day: date, slot: str, now: datetime, windows: dict[str, SlotWindow]) -> bool:
    """Today's slot is bookable only while at least MIN_LEAD of its window is left."""
    if slot not in windows:
        return False
    local = to_ist(now)
    if day != local.date():
        return True
    end = datetime.combine(day, datetime.min.time(), IST) + timedelta(hours=windows[slot].end_hour)
    return local + MIN_LEAD <= end


def bookable_days(now: datetime, windows: dict[str, SlotWindow]) -> list[date]:
    """Every day a re-attempt can still be booked for, in order (today only if a slot is left)."""
    today = today_ist(now)
    days = []
    for offset in range(MAX_DAYS_AHEAD + 1):
        day = today + timedelta(days=offset)
        if check_day(day, now) != "ok":
            continue
        if offset == 0 and not any(slot_available(day, s, now, windows) for s in SLOTS):
            continue
        days.append(day)
    return days


def next_bookable_day(after: date, now: datetime, windows: dict[str, SlotWindow]) -> date | None:
    for day in bookable_days(now, windows):
        if day > after:
            return day
    return None


def resolve_offset(offset: int, now: datetime) -> date:
    return today_ist(now) + timedelta(days=offset)


def resolve_weekday(weekday: int, now: datetime) -> date:
    """The next date with this weekday (Monday=0). Today's weekday means today."""
    today = today_ist(now)
    return today + timedelta(days=(weekday - today.weekday()) % 7)


def resolve_day_of_month(dom: int, now: datetime) -> date | None:
    """'25th' -> the next 25th (this month, else next month). None if the day does not exist."""
    today = today_ist(now)
    year, month = today.year, today.month
    for _ in range(2):
        try:
            candidate = date(year, month, dom)
        except ValueError:
            candidate = None
        if candidate and candidate >= today:
            return candidate
        month += 1
        if month == 13:
            year, month = year + 1, 1
    return None
