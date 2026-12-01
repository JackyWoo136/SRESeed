"""Cron scheduling helpers for recurring console evaluations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones


class ScheduleValidationError(ValueError):
    """Raised when a schedule cannot be parsed or has no future run."""


@dataclass(frozen=True)
class ParsedCron:
    minutes: frozenset[int]
    hours: frozenset[int]
    days_of_month: frozenset[int]
    months: frozenset[int]
    days_of_week: frozenset[int]
    day_of_month_wildcard: bool
    day_of_week_wildcard: bool


_MONTH_ALIASES = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}
_WEEKDAY_ALIASES = {
    "SUN": 0,
    "MON": 1,
    "TUE": 2,
    "WED": 3,
    "THU": 4,
    "FRI": 5,
    "SAT": 6,
}
_DEFAULT_TIMEZONES = (
    "Asia/Shanghai",
    "UTC",
    "Asia/Tokyo",
    "Asia/Singapore",
    "Europe/London",
    "Europe/Berlin",
    "America/New_York",
    "America/Los_Angeles",
)


def available_timezone_names() -> list[str]:
    """Return IANA timezone names with common choices first."""

    known = available_timezones()
    ordered = [name for name in _DEFAULT_TIMEZONES if name in known]
    return ordered + sorted(known - set(ordered))


def validate_timezone_name(name: str) -> str:
    """Validate and return an IANA timezone name."""

    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ScheduleValidationError(f"unknown IANA timezone: {name}") from exc
    return name


def canonical_cron_expression(
    mode: str,
    *,
    minute: int,
    hour: int,
    day_of_week: int,
    day_of_month: int,
    custom_expression: str,
) -> str:
    """Build a canonical five-field cron expression from a console schedule."""

    expressions = {
        "hourly": f"{minute} * * * *",
        "daily": f"{minute} {hour} * * *",
        "weekly": f"{minute} {hour} * * {day_of_week}",
        "monthly": f"{minute} {hour} {day_of_month} * *",
    }
    expression = custom_expression if mode == "cron" else expressions.get(mode)
    if expression is None:
        raise ScheduleValidationError(f"unsupported schedule mode: {mode}")
    return normalize_cron_expression(expression)


def normalize_cron_expression(expression: str) -> str:
    """Normalize and validate a standard five-field cron expression."""

    normalized = " ".join(expression.upper().split())
    parse_cron_expression(normalized)
    return normalized


def parse_cron_expression(expression: str) -> ParsedCron:
    """Parse the supported standard five-field cron syntax."""

    fields = expression.split()
    if len(fields) != 5:
        raise ScheduleValidationError("cron expression must contain exactly five fields")
    minutes, _ = _parse_field(fields[0], 0, 59)
    hours, _ = _parse_field(fields[1], 0, 23)
    days_of_month, day_of_month_wildcard = _parse_field(fields[2], 1, 31)
    months, _ = _parse_field(fields[3], 1, 12, aliases=_MONTH_ALIASES)
    days_of_week, day_of_week_wildcard = _parse_field(
        fields[4],
        0,
        7,
        aliases=_WEEKDAY_ALIASES,
        sunday_alias=True,
    )
    return ParsedCron(
        minutes=minutes,
        hours=hours,
        days_of_month=days_of_month,
        months=months,
        days_of_week=days_of_week,
        day_of_month_wildcard=day_of_month_wildcard,
        day_of_week_wildcard=day_of_week_wildcard,
    )


def next_cron_run(expression: str, timezone_name: str, after: datetime) -> datetime:
    """Return the first UTC run strictly after ``after``."""

    parsed = parse_cron_expression(normalize_cron_expression(expression))
    zone = ZoneInfo(validate_timezone_name(timezone_name))
    after_utc = _as_utc(after)
    local_date = after_utc.astimezone(zone).date()

    for day_offset in range(0, (8 * 366) + 1):
        candidate_date = local_date + timedelta(days=day_offset)
        if not _date_matches(parsed, candidate_date):
            continue
        candidates: list[datetime] = []
        for hour in sorted(parsed.hours):
            for minute in sorted(parsed.minutes):
                wall_time = datetime(
                    candidate_date.year,
                    candidate_date.month,
                    candidate_date.day,
                    hour,
                    minute,
                )
                for fold in (0, 1):
                    local_candidate = wall_time.replace(tzinfo=zone, fold=fold)
                    candidate_utc = local_candidate.astimezone(UTC)
                    round_trip = candidate_utc.astimezone(zone)
                    if (
                        round_trip.replace(tzinfo=None) != wall_time
                        or round_trip.fold != fold
                        or candidate_utc <= after_utc
                    ):
                        continue
                    candidates.append(candidate_utc)
        if candidates:
            return min(candidates)
    raise ScheduleValidationError("cron expression has no future run within eight years")


def _parse_field(
    raw: str,
    minimum: int,
    maximum: int,
    *,
    aliases: dict[str, int] | None = None,
    sunday_alias: bool = False,
) -> tuple[frozenset[int], bool]:
    aliases = aliases or {}
    values: set[int] = set()
    wildcard = raw == "*"
    for item in raw.split(","):
        if not item:
            raise ScheduleValidationError(f"empty cron field item: {raw}")
        base, step = _split_step(item)
        if base == "*":
            start, end = minimum, maximum
        elif "-" in base:
            bounds = base.split("-")
            if len(bounds) != 2:
                raise ScheduleValidationError(f"invalid cron range: {base}")
            start = _parse_value(bounds[0], minimum, maximum, aliases)
            end = _parse_value(bounds[1], minimum, maximum, aliases)
            if start > end:
                raise ScheduleValidationError(f"cron range must be ascending: {base}")
        else:
            start = _parse_value(base, minimum, maximum, aliases)
            end = maximum if "/" in item else start
        values.update(range(start, end + 1, step))
    if sunday_alias and 7 in values:
        values.remove(7)
        values.add(0)
    if not values:
        raise ScheduleValidationError(f"cron field has no values: {raw}")
    return frozenset(values), wildcard


def _split_step(item: str) -> tuple[str, int]:
    parts = item.split("/")
    if len(parts) > 2:
        raise ScheduleValidationError(f"invalid cron step: {item}")
    if len(parts) == 1:
        return item, 1
    try:
        step = int(parts[1])
    except ValueError as exc:
        raise ScheduleValidationError(f"invalid cron step: {item}") from exc
    if step < 1:
        raise ScheduleValidationError(f"cron step must be positive: {item}")
    return parts[0], step


def _parse_value(
    raw: str,
    minimum: int,
    maximum: int,
    aliases: dict[str, int],
) -> int:
    if raw in aliases:
        value = aliases[raw]
    else:
        try:
            value = int(raw)
        except ValueError as exc:
            raise ScheduleValidationError(f"invalid cron value: {raw}") from exc
    if not minimum <= value <= maximum:
        raise ScheduleValidationError(
            f"cron value {value} is outside the allowed range {minimum}-{maximum}"
        )
    return value


def _date_matches(parsed: ParsedCron, candidate: date) -> bool:
    if candidate.month not in parsed.months:
        return False
    day_of_month_matches = candidate.day in parsed.days_of_month
    cron_weekday = (candidate.weekday() + 1) % 7
    day_of_week_matches = cron_weekday in parsed.days_of_week
    if parsed.day_of_month_wildcard:
        return day_of_week_matches
    if parsed.day_of_week_wildcard:
        return day_of_month_matches
    return day_of_month_matches or day_of_week_matches


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
