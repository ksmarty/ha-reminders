"""Reminder data model for HA Reminders.

Pure dataclasses + (de)serialization + validation. No Home Assistant imports
at module level, so this file is unit-testable without an HA runtime.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta
from typing import Any
from uuid import uuid4

from .const import (
    DEFAULT_ACKNOWLEDGE_ACTION_TITLE,
    DEFAULT_ACKNOWLEDGE_NOTIFICATION_BODY,
    DEFAULT_ACKNOWLEDGE_NOTIFICATION_TITLE,
    DEFAULT_NOTIFICATION_COUNT,
    DEFAULT_SNOOZE_DELAYS,
    DEFAULT_SNOOZE_TEXT,
    DEFAULT_USER_NAME,
    DEFAULT_WAIT_TIME_IF_NO_ACTION,
    STATUS_ACTIVE,
    STATUS_COMPLETED,
    STATUS_DISABLED,
    STATUS_SCHEDULED,
    STATUS_SNOOZED,
    TRIGGER_TIME,
    TRIGGER_ZONE_ENTER,
    TRIGGER_ZONE_LEAVE,
    TRIGGER_TYPES,
)
from .util import as_list, coerce_bool

_MAX_OCCURRENCE_SCAN = 10000


def _parse_date(value: Any) -> date | None:
    """Parse a date from None/""/date/datetime/ISO string."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    return date.fromisoformat(text)


def _parse_time(value: Any) -> dtime | None:
    """Parse a time from None/""/time/`HH:MM`/`HH:MM:SS` string."""
    if value is None or value == "":
        return None
    if isinstance(value, dtime):
        return value
    text = str(value).strip()
    if not text:
        return None
    if len(text.split(":")) == 2:
        text = f"{text}:00"
    return dtime.fromisoformat(text)


def _coerce_weekday_list(value: Any) -> list[int]:
    result = []
    for item in as_list(value, int):
        if item < 0 or item > 6:
            raise ValueError(f"invalid weekday: {item}")
        result.append(item)
    return sorted(set(result))


def _coerce_delay_list(value: Any) -> list[int]:
    result = []
    for item in as_list(value, int):
        if item < 1:
            raise ValueError(f"invalid snooze delay: {item}")
        result.append(item)
    return sorted(set(result))


def _coerce_service_action_list(value: Any) -> list[dict[str, Any]]:
    """Return the acknowledge actions as a list of service-call mappings.

    A mapping is one action, not a list of them, so it is wrapped rather than
    iterated. Everything else has to be a non-string sequence: `as_list` would
    render a mapping with `str()` first, which is how a single action used to
    come back as a stringified dict and be dropped on the floor, silently
    taking every caller's `acknowledge_actions` with it.
    """
    if isinstance(value, Mapping):
        return [dict(value)]
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    return [dict(item) for item in value if isinstance(item, Mapping)]


def default_one_shot(trigger_type: str) -> bool:
    """Return whether a new reminder of this trigger type fires only once.

    A time reminder defaults to firing once. Creating one and having it repeat
    every day forever is the surprising case ("remind me to take the bins out"
    means tomorrow, not every day from now on), so repeating is opt-in. A zone
    reminder is a standing rule ("tell me when I get home"), so it keeps
    firing until it is acknowledged.
    """
    return trigger_type == TRIGGER_TIME


@dataclass
class Reminder:
    """One normalized reminder record."""

    id: str
    title: str
    message: str
    notify_service: str
    trigger_type: str = TRIGGER_TIME
    enabled: bool = True
    subtitle: str = ""
    user_name: str = DEFAULT_USER_NAME

    # Metadata: when the reminder was added (ISO 8601, stamped by the
    # coordinator). The sidebar panel orders location reminders by it.
    created_at: str = ""

    # Time trigger fields
    start_date: date | None = None
    stop_date: date | None = None
    time: dtime | None = None
    every_x_days: int = 1
    exclude_days_of_week: list[int] = field(default_factory=list)

    # Zone trigger fields
    zone_entity_id: str | None = None
    person_entity_ids: list[str] = field(default_factory=list)
    time_window_start: dtime | None = None
    time_window_end: dtime | None = None

    # Notification behavior
    acknowledge_action_title: str = DEFAULT_ACKNOWLEDGE_ACTION_TITLE
    acknowledge_actions: list[dict[str, Any]] = field(default_factory=list)
    snooze_delays: list[int] = field(default_factory=lambda: list(DEFAULT_SNOOZE_DELAYS))
    snooze_text: str = DEFAULT_SNOOZE_TEXT
    wait_time_if_no_action: int = DEFAULT_WAIT_TIME_IF_NO_ACTION
    notification_count: int = DEFAULT_NOTIFICATION_COUNT
    icon: str = ""
    color: str = ""
    channel: str = ""
    channel_importance: str = ""
    notification_group: str = ""
    # Only-once is the default for a time reminder; see `default_one_shot`.
    one_shot: bool = True
    acknowledge_notification_title: str = DEFAULT_ACKNOWLEDGE_NOTIFICATION_TITLE
    acknowledge_notification_body: str = DEFAULT_ACKNOWLEDGE_NOTIFICATION_BODY

    # Optional tap target: the companion app opens this URL when the
    # notification itself is tapped. Empty means "whatever the app does by
    # default", so existing reminders are unaffected.
    click_url: str = ""

    # Notification tag. Empty means the tag is derived from the id (see
    # `notify.notification_tag`); a caller that wants to clear the notification
    # later sends its own value here and repeats it in `clear`.
    tag: str = ""

    # ------------------------------------------------------------------
    # Serialization
    # ------------------------------------------------------------------
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Reminder":
        """Build a Reminder from a (validated) payload dict."""
        payload = dict(data or {})

        def get(key: str) -> Any:
            return payload.get(key)

        try:
            trigger_type = get("trigger_type") or TRIGGER_TIME
            if trigger_type not in TRIGGER_TYPES:
                raise ValueError(f"unknown trigger_type: {trigger_type}")

            reminder = cls(
                id=str(get("id") or uuid4().hex),
                title=str(get("title") or ""),
                subtitle=str(get("subtitle") or ""),
                message=str(get("message") or ""),
                enabled=coerce_bool(get("enabled") if "enabled" in payload else True),
                notify_service=str(get("notify_service") or ""),
                user_name=str(get("user_name") or DEFAULT_USER_NAME),
                created_at=str(get("created_at") or ""),
                trigger_type=trigger_type,
                start_date=_parse_date(get("start_date")),
                stop_date=_parse_date(get("stop_date")),
                time=_parse_time(get("time")),
                every_x_days=(
                    int(get("every_x_days"))
                    if get("every_x_days") is not None
                    else 1
                ),
                exclude_days_of_week=_coerce_weekday_list(get("exclude_days_of_week")),
                zone_entity_id=str(get("zone_entity_id") or "") or None,
                person_entity_ids=as_list(get("person_entity_ids"), str),
                time_window_start=_parse_time(get("time_window_start")),
                time_window_end=_parse_time(get("time_window_end")),
                acknowledge_action_title=str(
                    get("acknowledge_action_title") or DEFAULT_ACKNOWLEDGE_ACTION_TITLE
                ),
                acknowledge_actions=_coerce_service_action_list(
                    get("acknowledge_actions")
                ),
                snooze_delays=(
                    _coerce_delay_list(get("snooze_delays"))
                    if "snooze_delays" in payload
                    else list(DEFAULT_SNOOZE_DELAYS)
                ),
                snooze_text=str(get("snooze_text") or DEFAULT_SNOOZE_TEXT),
                wait_time_if_no_action=(
                    int(get("wait_time_if_no_action"))
                    if get("wait_time_if_no_action") is not None
                    else DEFAULT_WAIT_TIME_IF_NO_ACTION
                ),
                notification_count=(
                    int(get("notification_count"))
                    if get("notification_count") is not None
                    else DEFAULT_NOTIFICATION_COUNT
                ),
                icon=str(get("icon") or ""),
                color=str(get("color") or ""),
                channel=str(get("channel") or ""),
                channel_importance=str(get("channel_importance") or ""),
                notification_group=str(get("notification_group") or ""),
                one_shot=coerce_bool(
                    get("one_shot")
                    if "one_shot" in payload
                    else default_one_shot(str(get("trigger_type") or TRIGGER_TIME))
                ),
                acknowledge_notification_title=str(
                    get("acknowledge_notification_title")
                    or DEFAULT_ACKNOWLEDGE_NOTIFICATION_TITLE
                ),
                acknowledge_notification_body=str(
                    get("acknowledge_notification_body")
                    or DEFAULT_ACKNOWLEDGE_NOTIFICATION_BODY
                ),
                click_url=str(get("click_url") or ""),
                tag=str(get("tag") or ""),
            )
        except (TypeError, ValueError):
            raise
        reminder.validate()
        return reminder

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-safe dict."""
        return {
            "id": self.id,
            "title": self.title,
            "subtitle": self.subtitle,
            "message": self.message,
            "enabled": self.enabled,
            "notify_service": self.notify_service,
            "user_name": self.user_name,
            "created_at": self.created_at,
            "trigger_type": self.trigger_type,
            "start_date": self.start_date.isoformat() if self.start_date else None,
            "stop_date": self.stop_date.isoformat() if self.stop_date else None,
            "time": self.time.strftime("%H:%M") if self.time else None,
            "every_x_days": self.every_x_days,
            "exclude_days_of_week": self.exclude_days_of_week,
            "zone_entity_id": self.zone_entity_id,
            "person_entity_ids": self.person_entity_ids,
            "time_window_start": (
                self.time_window_start.strftime("%H:%M")
                if self.time_window_start
                else None
            ),
            "time_window_end": (
                self.time_window_end.strftime("%H:%M") if self.time_window_end else None
            ),
            "acknowledge_action_title": self.acknowledge_action_title,
            "acknowledge_actions": self.acknowledge_actions,
            "snooze_delays": self.snooze_delays,
            "snooze_text": self.snooze_text,
            "wait_time_if_no_action": self.wait_time_if_no_action,
            "notification_count": self.notification_count,
            "icon": self.icon,
            "color": self.color,
            "channel": self.channel,
            "channel_importance": self.channel_importance,
            "notification_group": self.notification_group,
            "one_shot": self.one_shot,
            "acknowledge_notification_title": self.acknowledge_notification_title,
            "acknowledge_notification_body": self.acknowledge_notification_body,
            "click_url": self.click_url,
            "tag": self.tag,
        }

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------
    def validate(self) -> "Reminder":
        """Validate the record, raising ValueError with a friendly message."""
        if not self.title or not str(self.title).strip():
            raise ValueError("title is required")
        # `message` is optional: the notification falls back to the title
        # (see `notify.async_send_reminder`).
        if not self.notify_service:
            raise ValueError("notify_service is required")
        if self.trigger_type not in TRIGGER_TYPES:
            raise ValueError(f"unknown trigger_type: {self.trigger_type}")
        if self.every_x_days < 1:
            raise ValueError("every_x_days must be at least 1")
        if not self.snooze_delays:
            raise ValueError("snooze_delays must not be empty")
        if self.wait_time_if_no_action < 1:
            raise ValueError("wait_time_if_no_action must be at least 1")
        if self.notification_count < 1:
            raise ValueError("notification_count must be at least 1")
        if (
            self.start_date is not None
            and self.stop_date is not None
            and self.stop_date < self.start_date
        ):
            raise ValueError("stop_date must not be before start_date")

        if self.trigger_type == TRIGGER_TIME:
            if self.time is None:
                raise ValueError("time is required for time reminders")
        else:
            if not self.zone_entity_id:
                raise ValueError("zone_entity_id is required for zone reminders")
            if not self.person_entity_ids:
                raise ValueError("person_entity_ids is required for zone reminders")
            if (
                self.time_window_start is not None
                and self.time_window_end is not None
                and self.time_window_end < self.time_window_start
            ):
                raise ValueError(
                    "time_window_end must not be before time_window_start"
                )
        return self

    # ------------------------------------------------------------------
    # Scheduling logic (pure — unit tested without HA)
    # ------------------------------------------------------------------
    def is_time_trigger(self) -> bool:
        return self.trigger_type == TRIGGER_TIME

    def is_zone_trigger(self) -> bool:
        return self.trigger_type in (TRIGGER_ZONE_ENTER, TRIGGER_ZONE_LEAVE)

    def next_occurrence(
        self,
        now: datetime,
        one_shot_fired: bool = False,
    ) -> datetime | None:
        """Return the next eligible local (naive) fire time, or None.

        Eligible dates are `start_date + k * every_x_days` (k >= 0) on which the
        weekday is not excluded and which fall at or after `start_date` and at
        or before `stop_date`. Excluded weekdays are skipped, not shifted.
        """
        if not self.is_time_trigger() or self.time is None:
            return None
        if self.one_shot and one_shot_fired:
            return None

        anchor = self.start_date or now.date()
        if self.stop_date is not None and anchor > self.stop_date:
            return None
        if self.one_shot and anchor < now.date():
            anchor = now.date()

        steps = max(0, math.ceil((now.date() - anchor).days / self.every_x_days))
        # `steps` is the first k whose candidate date is >= today. Start there
        # and walk forward until an eligible non-excluded date is found.
        for k in range(steps, steps + _MAX_OCCURRENCE_SCAN):
            candidate = anchor + timedelta(days=k * self.every_x_days)
            if self.stop_date is not None and candidate > self.stop_date:
                return None
            if candidate.weekday() in self.exclude_days_of_week:
                continue
            fire_at = datetime.combine(candidate, self.time)
            if candidate == now.date() and fire_at < now:
                continue
            return fire_at
        return None

    def zone_gate(self, now: datetime) -> bool:
        """Check date/weekday/time-window gates for a zone reminder.

        `now` is a local (naive) datetime. Called at transition time.
        """
        if self.start_date is not None and now.date() < self.start_date:
            return False
        if self.stop_date is not None and now.date() > self.stop_date:
            return False
        if now.date().weekday() in self.exclude_days_of_week:
            return False
        if self.time_window_start is not None and now.time() < self.time_window_start:
            return False
        if self.time_window_end is not None and now.time() > self.time_window_end:
            return False
        return True


def compute_status(reminder: Reminder, runtime: dict[str, Any], now: datetime) -> str:
    """Compute the display status of a reminder from its runtime state."""
    if not reminder.enabled:
        return STATUS_DISABLED
    if runtime.get("completed"):
        if reminder.is_time_trigger() and not reminder.one_shot:
            # A repeating reminder is only done for the cycle that just
            # finished. It comes back at its next occurrence, so it must stay
            # in the list (in the Time group, showing when it fires again)
            # rather than being filed away under Completed. Only an exhausted
            # schedule counts as finished.
            if reminder.next_occurrence(now) is not None:
                return STATUS_SCHEDULED
        return STATUS_COMPLETED
    snooze_until = runtime.get("snooze_until")
    if snooze_until is not None and snooze_until > now:
        return STATUS_SNOOZED
    if runtime.get("cycle_active"):
        return STATUS_ACTIVE
    if reminder.one_shot and runtime.get("one_shot_fired"):
        # Delivered once and waiting for the user to acknowledge it: not
        # Completed (the task may still be undone) and not Scheduled (it will
        # not fire on its own again).
        return STATUS_ACTIVE
    if reminder.is_time_trigger():
        if reminder.next_occurrence(
            now, one_shot_fired=bool(runtime.get("one_shot_fired"))
        ):
            return STATUS_SCHEDULED
        return STATUS_COMPLETED
    return STATUS_SCHEDULED