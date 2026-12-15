"""Pure evaluation of cron, event-driven, and inactive workflow slots.

Cron evaluation inspects only the current local minute. Callers must persist a
returned slot and pass it back as ``last_slot``; this makes retries idempotent
without replaying missed minutes after a pause. Event workflows accept one
current event at a time and an external set of consumed event IDs.
"""

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WorkflowKind = Literal["cron", "event", "inactive"]
from datetime import UTC

_MONTH_NAMES = {
    name: number
    for number, names in enumerate(
        (
            ("JAN",),
            ("FEB",),
            ("MAR",),
            ("APR",),
            ("MAY",),
            ("JUN",),
            ("JUL",),
            ("AUG",),
            ("SEP",),
            ("OCT",),
            ("NOV",),
            ("DEC",),
        ),
        start=1,
    )
    for name in names
}
_WEEKDAY_NAMES = {
    name: number
    for number, names in enumerate(
        (("SUN",), ("MON",), ("TUE",), ("WED",), ("THU",), ("FRI",), ("SAT",))
    )
    for name in names
}


@dataclass(frozen=True)
class _Field:
    values: frozenset[int]
    unrestricted: bool

    def matches(self, value: int) -> bool:
        return value in self.values


def _field_value(
    token: str, minimum: int, maximum: int, aliases: dict[str, int]
) -> int:
    value = aliases.get(token.upper())
    if value is None:
        try:
            value = int(token)
        except ValueError as exc:
            raise ValueError("invalid cron field value") from exc
    if not minimum <= value <= maximum:
        raise ValueError("cron field value out of range")
    return value


def _parse_field(
    spec: str,
    minimum: int,
    maximum: int,
    *,
    aliases: dict[str, int] | None = None,
    sunday_seven: bool = False,
) -> _Field:
    if not spec:
        raise ValueError("empty cron field")
    aliases = aliases or {}
    values: set[int] = set()

    for item in spec.split(","):
        if not item:
            raise ValueError("empty cron list item")
        base, slash, step_text = item.partition("/")
        if slash:
            if not step_text or "/" in step_text or not step_text.isdecimal():
                raise ValueError("invalid cron step")
            step = int(step_text)
            if step < 1:
                raise ValueError("cron step must be positive")
        else:
            step = 1

        if base == "*":
            start, end = minimum, maximum
        elif "-" in base:
            if base.count("-") != 1:
                raise ValueError("invalid cron range")
            first, last = base.split("-")
            start = _field_value(first, minimum, maximum, aliases)
            end = _field_value(last, minimum, maximum, aliases)
            if start > end:
                raise ValueError("descending cron range")
        else:
            start = _field_value(base, minimum, maximum, aliases)
            end = maximum if slash else start

        for value in range(start, end + 1, step):
            if sunday_seven and value == 7:
                value = 0
            values.add(value)

    if sunday_seven:
        domain = frozenset(range(7))
    else:
        domain = frozenset(range(minimum, maximum + 1))
    return _Field(frozenset(values), frozenset(values) == domain)


@dataclass(frozen=True)
class _Cron:
    minute: _Field
    hour: _Field
    day_of_month: _Field
    month: _Field
    day_of_week: _Field

    def matches(self, instant: datetime) -> bool:
        sunday_zero_weekday = (instant.weekday() + 1) % 7
        dom_matches = self.day_of_month.matches(instant.day)
        dow_matches = self.day_of_week.matches(sunday_zero_weekday)
        if self.day_of_month.unrestricted:
            day_matches = dow_matches
        elif self.day_of_week.unrestricted:
            day_matches = dom_matches
        else:
            # Traditional cron semantics: restricted day-of-month and
            # day-of-week fields are alternatives, while month is conjunctive.
            day_matches = dom_matches or dow_matches
        return (
            self.minute.matches(instant.minute)
            and self.hour.matches(instant.hour)
            and self.month.matches(instant.month)
            and day_matches
        )


def _parse_cron(schedule: str) -> _Cron:
    if not isinstance(schedule, str):
        raise TypeError("cron schedule must be text")
    fields = schedule.split()
    if len(fields) != 5:
        raise ValueError("cron schedule must have five fields")
    return _Cron(
        minute=_parse_field(fields[0], 0, 59),
        hour=_parse_field(fields[1], 0, 23),
        day_of_month=_parse_field(fields[2], 1, 31),
        month=_parse_field(fields[3], 1, 12, aliases=_MONTH_NAMES),
        day_of_week=_parse_field(
            fields[4], 0, 7, aliases=_WEEKDAY_NAMES, sunday_seven=True
        ),
    )


def _load_zone(name: str) -> ZoneInfo:
    if not isinstance(name, str) or not name:
        raise ValueError("timezone must be an IANA timezone name")
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError("unknown IANA timezone") from exc


def _require_aware(value: datetime, name: str) -> None:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValueError(f"{name} must be timezone-aware")


@dataclass(frozen=True)
class Workflow:
    """Inputs needed to decide whether one workflow may run now.

    ``requires`` names must be present in ``available_dependencies`` at
    evaluation time. A dependency belongs in that set only when it is itself
    enabled and ready.
    """

    kind: WorkflowKind
    enabled: bool = True
    integration_enabled: bool = True
    requires: frozenset[str] = frozenset()
    schedule: str | None = None
    timezone: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in ("cron", "event", "inactive"):
            raise ValueError("unknown workflow kind")
        if not isinstance(self.enabled, bool) or not isinstance(
            self.integration_enabled, bool
        ):
            raise TypeError("workflow and integration enabled flags must be booleans")
        if isinstance(self.requires, (str, bytes)):
            raise TypeError("workflow requirements must be a collection of names")
        try:
            requirements = frozenset(self.requires)
        except TypeError as exc:
            raise ValueError("workflow requirements must be iterable") from exc
        if any(not isinstance(name, str) or not name for name in requirements):
            raise ValueError("dependency names must be non-empty text")
        object.__setattr__(self, "requires", requirements)

        if self.kind == "cron":
            if self.schedule is None or self.timezone is None:
                raise ValueError("cron workflow requires a schedule and timezone")
            _parse_cron(self.schedule)
            _load_zone(self.timezone)
        elif self.schedule is not None or self.timezone is not None:
            raise ValueError("only cron workflows may have a schedule and timezone")


@dataclass(frozen=True)
class DueDecision:
    due: bool
    reason: str
    slot: datetime | None = None
    event_id: str | None = None
    missing_dependencies: tuple[str, ...] = ()


def _not_due(
    reason: str,
    *,
    slot: datetime | None = None,
    event_id: str | None = None,
    missing_dependencies: tuple[str, ...] = (),
) -> DueDecision:
    return DueDecision(False, reason, slot, event_id, missing_dependencies)


def evaluate_due_slot(
    workflow: Workflow,
    now: datetime,
    *,
    available_dependencies: Iterable[str] = (),
    last_slot: datetime | None = None,
    event_id: str | None = None,
    consumed_event_ids: Collection[str] = (),
) -> DueDecision:
    """Evaluate one current instant or event, without scanning for catch-up.

    Cron slots are the current timezone-local minute only. A caller must
    persist a returned slot and pass it back as ``last_slot`` to prevent
    duplicate dispatch. Slot comparison is by absolute instant, so the two
    occurrences of a repeated DST minute are distinct slots. A missed minute
    is never returned later as backlog.

    For event workflows, pass at most the single newly received ``event_id``.
    ``consumed_event_ids`` is the caller's durable deduplication ledger; this
    function does not mutate it or collect queued events.
    """
    _require_aware(now, "now")
    if not isinstance(workflow, Workflow):
        raise TypeError("workflow must be a Workflow")
    if last_slot is not None:
        _require_aware(last_slot, "last_slot")
    if isinstance(available_dependencies, (str, bytes)):
        raise TypeError("available dependencies must be a collection of names")
    try:
        available = frozenset(available_dependencies)
    except TypeError as exc:
        raise ValueError("available dependencies must be iterable") from exc
    if any(not isinstance(name, str) or not name for name in available):
        raise ValueError("dependency names must be non-empty text")

    if workflow.kind == "cron":
        if event_id is not None or consumed_event_ids:
            raise ValueError("event identifiers apply only to event workflows")
    elif last_slot is not None:
        raise ValueError("last_slot applies only to cron workflows")
    elif workflow.kind != "event" and (event_id is not None or consumed_event_ids):
        raise ValueError("event identifiers apply only to event workflows")

    if not workflow.enabled:
        return _not_due("workflow_disabled")
    if not workflow.integration_enabled:
        return _not_due("integration_disabled")
    if workflow.kind == "inactive":
        return _not_due("inactive")

    missing = tuple(sorted(workflow.requires - available))
    if missing:
        return _not_due("missing_dependencies", missing_dependencies=missing)

    if workflow.kind == "event":
        if event_id is None:
            return _not_due("awaiting_event")
        if not isinstance(event_id, str) or not event_id:
            raise ValueError("event_id must be non-empty text")
        if isinstance(consumed_event_ids, (str, bytes)):
            raise ValueError("consumed event IDs must be a collection")
        if event_id in consumed_event_ids:
            return _not_due("event_already_consumed", event_id=event_id)
        return DueDecision(True, "event", event_id=event_id)

    cron = _parse_cron(workflow.schedule)
    zone = _load_zone(workflow.timezone)
    local_now = now.astimezone(zone)
    slot = local_now.replace(second=0, microsecond=0, fold=local_now.fold)
    if not cron.matches(slot):
        return _not_due("not_scheduled_minute")
    if last_slot is not None and slot.astimezone(UTC) <= last_slot.astimezone(UTC):
        return _not_due("slot_already_consumed", slot=slot)
    return DueDecision(True, "cron", slot=slot)
