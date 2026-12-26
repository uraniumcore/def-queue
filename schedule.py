"""IT-2406 Trimester 2 practical schedule & cryptographic 4-day night unlock helper."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

ALMATY_TZ = ZoneInfo("Asia/Almaty")

TRIM2_START = date(2026, 12, 7)
TRIM2_END = date(2027, 2, 13)

HOLIDAYS: dict[date, str] = {
    date(2026, 12, 16): "Independence Day",
    date(2027, 1, 1): "New Year",
    date(2027, 1, 2): "New Year",
    date(2027, 1, 7): "Christmas",
}

WEEKDAY_EN_SHORT = {
    0: "Mon",
    1: "Tue",
    2: "Wed",
    3: "Thu",
    4: "Fri",
    5: "Sat",
    6: "Sun",
}

MONTH_EN_SHORT = {
    1: "Jan",
    2: "Feb",
    3: "Mar",
    4: "Apr",
    5: "May",
    6: "Jun",
    7: "Jul",
    8: "Aug",
    9: "Sep",
    10: "Oct",
    11: "Nov",
    12: "Dec",
}


@dataclass(frozen=True)
class PracticeSlot:
    weekday: int  # 0=Mon .. 6=Sun
    start: time
    end: time
    room: str


@dataclass(frozen=True)
class CourseInfo:
    code: str
    emoji: str
    short_name: str
    full_name: str
    slots: tuple[PracticeSlot, ...]


COURSES: dict[str, CourseInfo] = {
    "ISF": CourseInfo(
        code="ISF",
        emoji="🛡",
        short_name="ISF",
        full_name="Information Security Fundamentals",
        slots=(
            PracticeSlot(1, time(19, 0), time(19, 50), "C1.1.223P"),
            PracticeSlot(5, time(11, 0), time(12, 50), "202P Korkem"),
        ),
    ),
    "CDC": CourseInfo(
        code="CDC",
        emoji="⚡",
        short_name="CDC",
        full_name="Concurrent & Distributed Computing",
        slots=(
            PracticeSlot(1, time(14, 0), time(15, 50), "C1.1.232K"),
            PracticeSlot(5, time(17, 0), time(17, 50), "C1.2.252K"),
        ),
    ),
    "SVV": CourseInfo(
        code="SVV",
        emoji="🧪",
        short_name="SVV",
        full_name="Software Verification & Validation",
        slots=(
            PracticeSlot(3, time(14, 0), time(15, 50), "C1.3.234L"),
            PracticeSlot(4, time(16, 0), time(16, 50), "C1.3.234L"),
        ),
    ),
    "GM": CourseInfo(
        code="GM",
        emoji="🤖",
        short_name="GM",
        full_name="Generative Models",
        slots=(
            PracticeSlot(0, time(17, 0), time(17, 50), "C1.3.349P"),
            PracticeSlot(3, time(12, 0), time(13, 55), "C1.2.222P"),
        ),
    ),
    "PM": CourseInfo(
        code="PM",
        emoji="📊",
        short_name="PM",
        full_name="Project Management",
        slots=(
            PracticeSlot(4, time(17, 0), time(18, 50), "C1.2.242K"),
        ),
    ),
}


@dataclass(frozen=True)
class PracticeSession:
    course_code: str
    dt_start: datetime
    dt_end: datetime
    room: str

    @property
    def course(self) -> CourseInfo:
        return COURSES[self.course_code]

    @property
    def date_iso(self) -> str:
        return self.dt_start.strftime("%Y-%m-%d")

    @property
    def session_code(self) -> str:
        """Compact callback identifier, e.g. ISF_20261229_1900."""
        return f"{self.course_code}_{self.dt_start.strftime('%Y%m%d_%H%M')}"

    @property
    def date_time_label(self) -> str:
        wd = WEEKDAY_EN_SHORT[self.dt_start.weekday()]
        mon = MONTH_EN_SHORT[self.dt_start.month]
        day = self.dt_start.day
        hm = self.dt_start.strftime("%H:%M")
        return f"{wd}, {mon} {day} • {hm}"

    @property
    def button_label(self) -> str:
        return f"{self.course.emoji} {self.course_code} — {self.date_time_label} ({self.room})"

    def format_queue_title(self, label: str = "") -> str:
        clean = label.strip()
        prefix = f"{self.course_code} • {clean}" if clean else self.course_code
        return f"{prefix} — {self.date_time_label} ({self.room})"


def now_almaty() -> datetime:
    return datetime.now(ALMATY_TZ)


def generate_term_night_unlocks(
    start_date: date = TRIM2_START,
    end_date: date = TRIM2_END,
    days_ahead: int = 4,
) -> list[tuple[str, str]]:
    """
    Generate (target_date_iso, unlock_at_iso) pairs for every calendar date in the term.
    Each date D unlocks at a cryptographically random timestamp in [00:00:00, 06:59:59]
    Asia/Almaty on (D - days_ahead). Existing rows in DB are preserved via ON CONFLICT DO NOTHING.
    """
    pairs: list[tuple[str, str]] = []
    cur = start_date
    while cur <= end_date:
        unlock_day = cur - timedelta(days=days_ahead)
        # Cryptographically secure random second in 7-hour night window [00:00:00, 06:59:59]
        offset_sec = secrets.randbelow(7 * 3600)
        unlock_dt = datetime.combine(unlock_day, time(0, 0), tzinfo=ALMATY_TZ) + timedelta(
            seconds=offset_sec
        )
        pairs.append((cur.isoformat(), unlock_dt.isoformat()))
        cur += timedelta(days=1)
    return pairs


def get_unlocked_upcoming_sessions(
    open_dates: set[str],
    ref: datetime | None = None,
) -> list[PracticeSession]:
    """
    Return upcoming practical sessions whose class hasn't ended yet AND whose
    calendar date is currently unlocked in `open_dates` (within the 4-day forward window).
    """
    current = ref.astimezone(ALMATY_TZ) if ref else now_almaty()
    today = current.date()
    max_horizon = today + timedelta(days=5)

    sessions: list[PracticeSession] = []
    d = today
    while d <= max_horizon:
        if d <= TRIM2_END and d not in HOLIDAYS and d.isoformat() in open_dates:
            for course in COURSES.values():
                for slot in course.slots:
                    if slot.weekday != d.weekday():
                        continue
                    dt_start = datetime.combine(d, slot.start, tzinfo=ALMATY_TZ)
                    dt_end = datetime.combine(d, slot.end, tzinfo=ALMATY_TZ)
                    if dt_end <= current:
                        continue
                    sessions.append(
                        PracticeSession(
                            course_code=course.code,
                            dt_start=dt_start,
                            dt_end=dt_end,
                            room=slot.room,
                        )
                    )
        d += timedelta(days=1)

    sessions.sort(key=lambda s: (s.dt_start, s.course_code))
    return sessions


def parse_session_code(code: str) -> PracticeSession | None:
    """Reconstruct PracticeSession from `COURSE_YYYYMMDD_HHMM`."""
    parts = code.split("_")
    if len(parts) != 3:
        return None
    course_code, ymd, hm = parts
    course = COURSES.get(course_code.upper())
    if not course:
        return None
    try:
        dt_start = datetime.strptime(f"{ymd}_{hm}", "%Y%m%d_%H%M").replace(
            tzinfo=ALMATY_TZ
        )
    except ValueError:
        return None
    if dt_start.date() in HOLIDAYS or dt_start.date() > TRIM2_END:
        return None
    for slot in course.slots:
        if slot.weekday == dt_start.weekday() and slot.start == dt_start.time():
            dt_end = datetime.combine(dt_start.date(), slot.end, tzinfo=ALMATY_TZ)
            return PracticeSession(
                course_code=course.code,
                dt_start=dt_start,
                dt_end=dt_end,
                room=slot.room,
            )
    return None
