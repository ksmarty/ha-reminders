"""Scheduling for HA Reminders.

Owns every timer (next occurrence, resend, snooze) plus the zone state-change
listeners. On every coordinator data change the whole schedule is rebuilt,
which keeps the timers consistent with CRUD operations at the cost of a few
cheap resubscribes.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Callable

from homeassistant.core import Event, HomeAssistant, State
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_state_change_event,
)
from homeassistant.util import dt as dt_util

from .const import TRIGGER_ZONE_ENTER, TRIGGER_ZONE_LEAVE
from .models import Reminder

_LOGGER = logging.getLogger(__name__)

# Timer kinds used to tell the coordinator why a fire happened.
KIND_OCCURRENCE = "occurrence"
KIND_RESEND = "resend"
KIND_SNOOZE = "snooze"
KIND_ROLLOVER = "rollover"


def zone_state_is_in(
    state_value: str | None,
    zone_entity_id: str,
    zone_friendly_name: str | None = None,
) -> bool:
    """Return True when a person/tracker state value means "inside the zone".

    Home Assistant reports the zone a tracker is in as the zone's *name*, not
    its entity id: `home` for `zone.home` (STATE_HOME) and the zone's friendly
    name otherwise. The zone entity id itself is also accepted so manually set
    states (Developer Tools → States) and integrations that use the entity id
    both work.
    """
    if not state_value:
        return False
    value = str(state_value).strip().casefold()
    if not value or value in {"unknown", "unavailable", "not_home", "none"}:
        return False

    object_id = zone_entity_id.split(".", 1)[-1]
    candidates = {
        zone_entity_id.strip().casefold(),
        object_id.casefold(),
        object_id.replace("_", " ").casefold(),
    }
    if zone_friendly_name:
        candidates.add(zone_friendly_name.strip().casefold())
    return value in candidates


def _is_in_zone(
    state: State | None,
    zone_entity_id: str,
    zone_friendly_name: str | None = None,
) -> bool:
    """True when a person state is currently inside the given zone."""
    if state is None:
        return False
    return zone_state_is_in(state.state, zone_entity_id, zone_friendly_name)


class ReminderScheduler:
    """Reschedules everything whenever the coordinator data changes."""

    def __init__(self, hass: HomeAssistant, coordinator: Any) -> None:
        self._hass = hass
        self._coordinator = coordinator
        self._timers: dict[str, Callable[[], None]] = {}
        self._zone_unsub: Callable[[], None] | None = None
        self._zone_persons: set[str] = set()
        self._publishing = False
        self._unsubs: list[Callable[[], None]] = []
        self._unsubs.append(coordinator.async_add_listener(self._handle_data_change))

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def async_shutdown(self) -> None:
        """Cancel every timer and listener."""
        for unsub in self._timers.values():
            unsub()
        self._timers.clear()
        if self._zone_unsub is not None:
            self._zone_unsub()
            self._zone_unsub = None
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()

    # ------------------------------------------------------------------
    # Rescheduling
    # ------------------------------------------------------------------
    def _handle_data_change(self) -> None:
        """Coordinator data changed; rebuild schedule asynchronously."""
        if self._publishing:
            # Triggered by the refresh at the end of a reschedule — the
            # schedule is already current.
            return
        self._hass.async_create_task(self.async_reschedule())

    @staticmethod
    def _set_next_fire(
        runtime: dict[str, Any], event: datetime | None
    ) -> bool:
        """Write next_fire and report whether it changed."""
        changed = runtime.get("next_fire") != event
        runtime["next_fire"] = event
        return changed

    async def async_reschedule(self) -> None:
        """Cancel all timers and schedule fresh ones from current data."""
        for unsub in self._timers.values():
            unsub()
        self._timers.clear()

        now_local = dt_util.now().replace(tzinfo=None)
        persons: set[str] = set()
        next_fire_changed = False

        for reminder in self._coordinator.data:
            runtime = self._coordinator.runtime_of(reminder.id)

            if not reminder.enabled:
                # A disabled reminder must not fire — including time reminders,
                # which used to stay armed and notify anyway.
                next_fire_changed |= self._set_next_fire(runtime, None)
                continue

            if reminder.is_zone_trigger():
                persons.update(reminder.person_entity_ids)
                self._init_zone_membership(reminder, runtime)
                # Zone reminders have no scheduled occurrence, but an active
                # cycle (snooze / resend) still needs its timer.
                event, kind = self._pending_cycle_event(runtime, now_local)
                next_fire_changed |= self._set_next_fire(runtime, event)
                if event is not None:
                    self._start_timer(reminder.id, event, kind)
                continue

            event, kind = self._next_time_event(reminder, runtime, now_local)
            next_fire_changed |= self._set_next_fire(runtime, event)
            if event is None:
                continue
            self._start_timer(reminder.id, event, kind)

        # Daily rollover: re-evaluate tomorrow so sensor next_fire / schedules
        # stay fresh after midnight.
        midnight = (now_local + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        self._start_timer("__rollover", midnight, KIND_ROLLOVER)

        await self._ensure_zone_listener(persons)

        if next_fire_changed and not self._publishing:
            # next_fire is exposed through describe(); without pushing the new
            # value a freshly created/edited reminder showed no (or the stale)
            # fire time in the card until something else refreshed.
            self._publishing = True
            try:
                self._coordinator.async_refresh()
            finally:
                self._publishing = False

    @staticmethod
    def _pending_cycle_event(
        runtime: dict[str, Any], now_local: datetime
    ) -> tuple[datetime | None, str]:
        """Return a pending snooze/resend timer for an active cycle."""
        snooze_until = runtime.get("snooze_until")
        if snooze_until is not None:
            if snooze_until > now_local:
                return snooze_until, KIND_SNOOZE
            runtime.pop("snooze_until", None)

        next_resend = runtime.get("next_resend")
        if runtime.get("cycle_active") and next_resend is not None:
            if next_resend > now_local:
                return next_resend, KIND_RESEND
            runtime.pop("next_resend", None)

        return None, KIND_OCCURRENCE

    def _next_time_event(
        self, reminder: Reminder, runtime: dict[str, Any], now_local: datetime
    ) -> tuple[datetime | None, str]:
        """Pick the next timer target for a time reminder."""
        event, kind = self._pending_cycle_event(runtime, now_local)
        if event is not None:
            return event, kind

        if reminder.one_shot and runtime.get("completed"):
            return None, KIND_OCCURRENCE

        occurrence = reminder.next_occurrence(
            now_local, one_shot_fired=bool(runtime.get("one_shot_fired"))
        )
        if occurrence is None:
            return None, KIND_OCCURRENCE
        return occurrence, KIND_OCCURRENCE

    def _start_timer(
        self, reminder_id: str, when_local: datetime, kind: str
    ) -> None:
        """Schedule a one-shot timer at a local wall-clock time."""
        if when_local <= dt_util.now().replace(tzinfo=None):
            return

        async def _fired(now: datetime) -> None:
            if kind == KIND_ROLLOVER:
                self._handle_data_change()
                return
            await self._coordinator.async_notify_fired(reminder_id, kind=kind)

        self._timers[reminder_id] = async_track_point_in_utc_time(
            self._hass, _fired, dt_util.as_utc(when_local)
        )

    # ------------------------------------------------------------------
    # Zone triggers
    # ------------------------------------------------------------------
    def _zone_friendly_name(self, zone_entity_id: str) -> str | None:
        """Return the zone's friendly name (HA reports it as the tracker state)."""
        zone_state = self._hass.states.get(zone_entity_id)
        if zone_state is None:
            return None
        friendly_name = zone_state.attributes.get("friendly_name")
        return str(friendly_name) if friendly_name else None

    async def _ensure_zone_listener(self, persons: set[str]) -> None:
        """Make sure the state listener covers exactly the persons in use."""
        if persons == self._zone_persons:
            return
        if self._zone_unsub is not None:
            self._zone_unsub()
            self._zone_unsub = None
        self._zone_persons = set(persons)
        if not persons:
            return
        self._zone_unsub = async_track_state_change_event(
            self._hass, sorted(persons), self._handle_zone_event
        )

    def _init_zone_membership(
        self, reminder: Reminder, runtime: dict[str, Any]
    ) -> None:
        """Track the current zone membership of each watched person.

        Initialized from the current state so a freshly created reminder does
        not fire just because someone is already in the zone.
        """
        membership = runtime.setdefault("zone_membership", {})
        for person in reminder.person_entity_ids:
            if person not in membership:
                membership[person] = _is_in_zone(
                    self._hass.states.get(person),
                    reminder.zone_entity_id or "",
                    self._zone_friendly_name(reminder.zone_entity_id or ""),
                )

    async def _handle_zone_event(self, event: Event) -> None:
        """React to a person state change; fire or re-arm zone reminders."""
        old_state: State | None = event.data.get("old_state")
        new_state: State | None = event.data.get("new_state")
        entity_id = event.data.get("entity_id")
        if old_state is None or new_state is None or not isinstance(entity_id, str):
            return

        for reminder in self._coordinator.zone_reminders_for(person=entity_id):
            if not reminder.enabled:
                continue
            runtime = self._coordinator.runtime_of(reminder.id)
            membership = runtime.setdefault("zone_membership", {})
            was_in = membership.get(entity_id, False)
            is_in = _is_in_zone(
                new_state,
                reminder.zone_entity_id or "",
                self._zone_friendly_name(reminder.zone_entity_id or ""),
            )
            if was_in == is_in:
                continue
            membership[entity_id] = is_in

            entered = not was_in and is_in
            left = was_in and not is_in

            if reminder.trigger_type == TRIGGER_ZONE_ENTER and entered:
                if not runtime.get("completed") and reminder.zone_gate(
                    dt_util.now().replace(tzinfo=None)
                ):
                    await self._coordinator.async_notify_fired(reminder.id)
            elif reminder.trigger_type == TRIGGER_ZONE_LEAVE and left:
                if not runtime.get("completed") and reminder.zone_gate(
                    dt_util.now().replace(tzinfo=None)
                ):
                    await self._coordinator.async_notify_fired(reminder.id)
            # Acknowledged zone reminders stay done: they are re-armed by
            # enabling them again or editing them, not by the next transition.

            self._coordinator.async_refresh()