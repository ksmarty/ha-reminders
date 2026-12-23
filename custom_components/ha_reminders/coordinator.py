"""Coordinator for HA Reminders.

Holds the in-memory reminder list, persists it — together with the durable
part of the runtime state, so an acknowledged reminder stays acknowledged
across a reload — computes the runtime state exposed to the sensor entities,
and drives the notification lifecycle (fire -> resend ->
acknowledge/snooze) in cooperation with the scheduler.

It also sends one-off notifications (`async_notify_once`, behind the `notify`
service): a notification with no reminder behind it, for callers that want Home
Assistant to deliver a message without adding an entry to the panel.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Callable, Mapping
from uuid import uuid4

from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from . import notify
from .const import (
    ATTR_COMPLETED_AT,
    ATTR_NEXT_FIRE,
    ATTR_NOTIFIED_COUNT,
    ATTR_REMINDER_ID,
    ATTR_SNOOZE_UNTIL,
    ATTR_STATUS,
    CONF_DEFAULT_ACKNOWLEDGE_ACTION_TITLE,
    CONF_DEFAULT_ICON,
    CONF_DEFAULT_NOTIFICATION_COUNT,
    CONF_DEFAULT_NOTIFY_SERVICE,
    CONF_DEFAULT_PERSON_ENTITY_IDS,
    CONF_DEFAULT_SNOOZE_DELAYS,
    CONF_DEFAULT_SNOOZE_TEXT,
    CONF_DEFAULT_USER_NAME,
    CONF_DEFAULT_WAIT_TIME_IF_NO_ACTION,
    DEFAULT_ICON,
    DOMAIN,
    DURABLE_RUNTIME_KEYS,
    ONE_OFF_TRACKED_LIMIT,
    TRIGGER_TIME,
    TRIGGER_ZONE_ENTER,
    TRIGGER_ZONE_LEAVE,
)
from .models import Reminder, compute_status
from .scheduler import KIND_OCCURRENCE, KIND_SNOOZE, ReminderScheduler
from .store import ReminderStore
from .util import as_list, local_now

_LOGGER = logging.getLogger(__name__)

# Fields whose change alters when a time reminder fires; editing any of them
# re-arms a completed reminder the same way editing a zone reminder does.
_SCHEDULE_FIELDS = (
    "trigger_type",
    "time",
    "start_date",
    "stop_date",
    "every_x_days",
    "exclude_days_of_week",
    "time_window_start",
    "time_window_end",
    "zone_entity_id",
    "person_entity_ids",
    "one_shot",
)


def _naive_now() -> datetime:
    return local_now()


class ReminderCoordinator(DataUpdateCoordinator[list[Reminder]]):
    """Owns reminder records, their runtime state and the notification loop."""

    def __init__(self, hass: HomeAssistant, options: Mapping[str, Any]) -> None:
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=None)
        self._store = ReminderStore(hass)
        self._options = dict(options or {})
        self._reminders: list[Reminder] = []
        self._runtime: dict[str, dict[str, Any]] = {}
        self._scheduler: ReminderScheduler | None = None
        self._person_reminder_map: dict[str, list[Reminder]] = {}
        # Sent one-off notifications, and the pending re-send a snooze armed for
        # each. Both live in memory only: a one-off notification is not a record,
        # so a restart forgets it (see `async_notify_once`).
        self._one_offs: dict[str, Reminder] = {}
        self._one_off_timers: dict[str, Callable[[], None]] = {}

    # ------------------------------------------------------------------
    # DataUpdateCoordinator
    # ------------------------------------------------------------------
    async def _async_update_data(self) -> list[Reminder]:
        """Load persisted reminders and their durable runtime state."""
        self._reminders, saved_runtime = await self._store.async_load()
        for reminder in self._reminders:
            self._runtime.setdefault(reminder.id, {})
        # Restore only the durable keys, and only for reminders that still
        # exist — a reminder deleted while we were down leaves nothing behind.
        for reminder_id, saved in saved_runtime.items():
            state = self._runtime.get(reminder_id)
            if state is None:
                continue
            for key in DURABLE_RUNTIME_KEYS:
                if key not in saved:
                    continue
                value = saved[key]
                if key == "snooze_until" and isinstance(value, str):
                    # JSON has no datetime: snooze_until is stored as an ISO
                    # string (naive local time) and has to come back as one.
                    try:
                        value = datetime.fromisoformat(value)
                    except ValueError:
                        continue
                state[key] = value
        self._rebuild_person_map()
        return self._reminders

    # ------------------------------------------------------------------
    # Public accessors
    # ------------------------------------------------------------------
    @property
    def options(self) -> dict[str, Any]:
        return dict(self._options)

    def update_options(self, options: Mapping[str, Any]) -> None:
        """Apply edited config-entry options without reloading the entry.

        Options are read live (default notify target, icon, snooze delays at
        create/send time), so replacing the mapping is enough; without the
        entry's update listener an options-flow edit never reached the running
        coordinator and only took effect after a restart.
        """
        self._options = dict(options or {})

    @property
    def default_icon(self) -> str:
        """Icon used for reminders that do not carry one of their own.

        Read at send time, so changing the option restyles every reminder that
        does not override it — including ones created before it existed. An
        explicitly empty option means "no icon"; only a missing option falls
        back to the built-in default.
        """
        return str(self._options.get(CONF_DEFAULT_ICON, DEFAULT_ICON) or "")

    def get(self, reminder_id: str) -> Reminder | None:
        """Return a reminder by id (also accepts its sensor entity id)."""
        reminder = next((r for r in self._reminders if r.id == reminder_id), None)
        if reminder is None and reminder_id.startswith("sensor."):
            state = self.hass.states.get(reminder_id)
            if state is not None:
                resolved = state.attributes.get(ATTR_REMINDER_ID)
                if isinstance(resolved, str):
                    reminder = next(
                        (r for r in self._reminders if r.id == resolved), None
                    )
        return reminder

    def one_off(self, notification_id: str) -> Reminder | None:
        """Return a one-off notification that is still tracked, if any.

        `get` deliberately stays about stored reminders; a one-off notification
        is only reachable through here, and only until it is acknowledged or
        Home Assistant restarts.
        """
        return self._one_offs.get(notification_id)

    def runtime_of(self, reminder_id: str) -> dict[str, Any]:
        """Return the mutable runtime state dict for a reminder."""
        return self._runtime.setdefault(reminder_id, {})

    def zone_reminders_for(self, person: str) -> list[Reminder]:
        """Return zone reminders watching the given person entity."""
        return list(self._person_reminder_map.get(person, []))

    def describe(self, reminder: Reminder) -> dict[str, Any]:
        """Merge the record with runtime info (service list / sensor attrs)."""
        data = reminder.to_dict()
        runtime = self.runtime_of(reminder.id)
        data[ATTR_REMINDER_ID] = reminder.id
        data[ATTR_STATUS] = compute_status(reminder, runtime, _naive_now())
        data[ATTR_NEXT_FIRE] = (
            runtime.get("next_fire").isoformat()
            if isinstance(runtime.get("next_fire"), datetime)
            else None
        )
        data[ATTR_SNOOZE_UNTIL] = (
            runtime.get("snooze_until").isoformat()
            if isinstance(runtime.get("snooze_until"), datetime)
            else None
        )
        data[ATTR_NOTIFIED_COUNT] = int(runtime.get("notified_count", 0))
        data[ATTR_COMPLETED_AT] = runtime.get("completed_at")
        return data

    # ------------------------------------------------------------------
    # CRUD (all mutations persist, then notify listeners)
    # ------------------------------------------------------------------
    async def async_create(self, payload: dict[str, Any]) -> str:
        """Create a reminder applying global defaults; returns its id."""
        data = dict(self._defaults_for(payload))
        data.update(payload)
        # An explicitly passed empty string overwrites the default, so fall
        # back to the configured default rather than failing validation.
        if not str(data.get("notify_service") or "").strip():
            default_service = self._options.get(CONF_DEFAULT_NOTIFY_SERVICE)
            if default_service:
                data["notify_service"] = default_service
        # Metadata for ordering ("time added"); stamped once and never edited.
        if not data.get("created_at"):
            data["created_at"] = _naive_now().isoformat()
        try:
            reminder = Reminder.from_dict(data)
        except (TypeError, ValueError) as err:
            raise HomeAssistantError(str(err)) from err
        self._reminders.append(reminder)
        self._runtime[reminder.id] = {}
        self._warn_if_broadcast_target(reminder)
        await self._persist_and_refresh()
        _LOGGER.debug("Created reminder %s (%s)", reminder.id, reminder.title)
        return reminder.id

    async def async_update(
        self, reminder_id: str, payload: dict[str, Any]
    ) -> None:
        """Merge a partial payload into an existing reminder (full replace of
        any listed field)."""
        reminder = self.get(reminder_id)
        if reminder is None:
            raise HomeAssistantError(f"Unknown reminder id: {reminder_id}")
        merged = dict(reminder.to_dict())
        merged.update(payload)
        try:
            updated = Reminder.from_dict(merged)
            updated.id = reminder_id
        except (TypeError, ValueError) as err:
            raise HomeAssistantError(str(err)) from err
        index = self._reminders.index(reminder)
        self._reminders[index] = updated
        before = reminder.to_dict()
        after = updated.to_dict()
        runtime = self.runtime_of(reminder_id)
        if updated.is_zone_trigger():
            # Editing a completed zone reminder re-arms it, so it fires again
            # on the next arrival (the documented way to reuse it).
            self._clear_completed(runtime)
        elif any(
            before.get(key) != after.get(key) for key in _SCHEDULE_FIELDS
        ):
            # A changed time/schedule takes over from a finished one: without
            # this an edited one-shot stayed completed and never fired again.
            self._clear_completed(runtime)
        if any(
            before.get(key) != after.get(key)
            for key in ("trigger_type", "zone_entity_id", "person_entity_ids")
        ):
            # Membership was tracked against the old zone/persons; re-seed it
            # from the current states on the next reschedule.
            runtime.pop("zone_membership", None)
        self._warn_if_broadcast_target(updated)
        await self._persist_and_refresh()

    async def async_delete(self, reminder_id: str) -> None:
        """Remove a reminder."""
        reminder = self.get(reminder_id)
        if reminder is None:
            raise HomeAssistantError(f"Unknown reminder id: {reminder_id}")
        self._reminders.remove(reminder)
        self._runtime.pop(reminder_id, None)
        await self._persist_and_refresh()

    async def async_set_enabled(self, reminder_id: str, enabled: bool) -> None:
        """Enable or disable a reminder."""
        reminder = self.get(reminder_id)
        if reminder is None:
            raise HomeAssistantError(f"Unknown reminder id: {reminder_id}")
        reminder.enabled = bool(enabled)
        runtime = self.runtime_of(reminder_id)
        if enabled:
            # Re-arm a completed cycle when re-enabled.
            self._clear_completed(runtime)
        else:
            # A disabled reminder keeps no pending delivery: drop the cycle so
            # re-enabling starts clean instead of firing a stale snooze/resend.
            runtime["cycle_active"] = False
            runtime.pop("snooze_until", None)
            runtime.pop("next_resend", None)
            # Re-seed zone membership on re-enable so a person who moved while
            # the reminder was off does not trigger a stale transition.
            runtime.pop("zone_membership", None)
            runtime["next_fire"] = None
        await self._persist_and_refresh()

    async def async_snooze(self, reminder_id: str, minutes: int) -> None:
        """Snooze a reminder notification for `minutes`.

        For a one-off notification there is no schedule to move, so snoozing
        means sending the same notification again after the delay.
        """
        one_off = self._one_offs.get(reminder_id)
        if one_off is not None:
            self._snooze_one_off(one_off, minutes)
            return
        reminder = self.get(reminder_id)
        if reminder is None:
            raise HomeAssistantError(f"Unknown reminder id: {reminder_id}")
        runtime = self.runtime_of(reminder_id)
        # A snooze is the user asking to be reminded again, so the reminder
        # leaves the completed state and comes back as snoozed until it fires.
        self._clear_completed(runtime)
        runtime["snooze_until"] = _naive_now() + timedelta(minutes=int(minutes))
        runtime.pop("next_resend", None)
        runtime["cycle_active"] = True
        runtime["next_fire"] = runtime["snooze_until"]
        await self._persist_and_refresh()

    async def async_complete(
        self, reminder_id: str, user_name: str | None = None
    ) -> None:
        """Acknowledge a reminder: run ack actions, notify the group.

        A one-off notification has no group and nothing to complete: its
        acknowledge actions run and it is forgotten.
        """
        one_off = self._one_offs.get(reminder_id)
        if one_off is not None:
            await self.async_complete_one_off(one_off)
            return
        reminder = self.get(reminder_id)
        if reminder is None:
            raise HomeAssistantError(f"Unknown reminder id: {reminder_id}")
        runtime = self.runtime_of(reminder_id)
        acknowledged_by = (user_name or reminder.user_name) or reminder.user_name

        await self._run_acknowledge_actions(reminder)
        await self._notify_group_completed(reminder, acknowledged_by)

        runtime["completed"] = True
        runtime["completed_at"] = _naive_now().isoformat()
        runtime["cycle_active"] = False
        runtime["snooze_until"] = None
        # A repeating reminder is only done for the cycle that just finished:
        # it comes back at its next occurrence, so keep that time visible
        # instead of clearing it and looking finished for good.
        if reminder.is_time_trigger() and not reminder.one_shot:
            runtime["next_fire"] = reminder.next_occurrence(_naive_now())
        else:
            runtime["next_fire"] = None
        runtime.pop("next_resend", None)
        runtime["notified_count"] = 0
        await self._persist_and_refresh()
        _LOGGER.debug("Reminder %s completed by %s", reminder.id, acknowledged_by)

    # ------------------------------------------------------------------
    # One-off notifications (nothing stored, nothing scheduled)
    # ------------------------------------------------------------------
    async def async_notify_once(self, payload: dict[str, Any]) -> str:
        """Send a notification now and keep it only until it is acknowledged.

        The counterpart of `async_create` for a caller that wants Home
        Assistant to deliver a message without a reminder appearing in the
        panel: no record is written, no sensor entity is created and the
        scheduler is never involved. The notification is built by the same code
        as a reminder's, so it carries the same tag, action buttons, icon,
        colour and channel — which also means its acknowledge and snooze
        buttons work (`complete` and `snooze` accept the returned id).

        Returns the notification id. Raises `HomeAssistantError` when the
        delivery fails, so that a caller can fall back to its own notification
        path instead of believing the message showed up.
        """
        reminder = self._one_off_from_payload(payload)
        # Deliver before tracking: a failed send must not leave buttons pointing
        # at a notification nobody ever received.
        await notify.async_send_reminder(self.hass, reminder, self.default_icon)
        self._remember_one_off(reminder)
        _LOGGER.debug("Sent one-off notification '%s' (%s)", reminder.title, reminder.id)
        return reminder.id

    async def async_complete_one_off(self, reminder: Reminder) -> None:
        """Acknowledge a one-off notification: run its actions, then forget it."""
        await self._run_acknowledge_actions(reminder)
        self._forget_one_off(reminder.id)
        _LOGGER.debug("One-off notification %s acknowledged", reminder.id)

    def _one_off_from_payload(self, payload: dict[str, Any]) -> Reminder:
        """Build the transient record behind a one-off notification.

        It is a full `Reminder` because the notification is built from one; the
        scheduling fields are inert. Nothing is scheduled, so `time` is simply
        "now" — the record exists to be delivered, not to fire later.
        """
        now = _naive_now()
        data = {**self._defaults_for(payload), **payload}
        data.update(
            {
                "id": uuid4().hex,
                "trigger_type": TRIGGER_TIME,
                "time": now.strftime("%H:%M"),
                "created_at": now.isoformat(),
                # A one-off is delivered once here, so the resend loop that
                # `notification_count` drives has nothing to do.
                "one_shot": True,
                "notification_count": 1,
            }
        )
        try:
            return Reminder.from_dict(data)
        except (TypeError, ValueError) as err:
            # The caller's payload cannot become a notification (no notify
            # service to send through, a delay out of range): report it the way
            # the other services do rather than letting a bare ValueError
            # escape the service call.
            raise HomeAssistantError(str(err)) from err

    def _remember_one_off(self, reminder: Reminder) -> None:
        """Track a sent one-off so its buttons keep working, bounded in size."""
        self._one_offs[reminder.id] = reminder
        overflow = len(self._one_offs) - ONE_OFF_TRACKED_LIMIT
        if overflow <= 0:
            return
        # Oldest first: a dict keeps insertion order, and dropping a notification
        # from the map only means its buttons stop responding.
        for reminder_id in list(self._one_offs)[:overflow]:
            self._forget_one_off(reminder_id)

    def _forget_one_off(self, reminder_id: str) -> None:
        """Drop a one-off notification and cancel the re-send it armed."""
        self._one_offs.pop(reminder_id, None)
        cancel = self._one_off_timers.pop(reminder_id, None)
        if cancel is not None:
            cancel()

    def _snooze_one_off(self, reminder: Reminder, minutes: int) -> None:
        """Send a one-off notification again after `minutes`.

        A later snooze replaces an earlier one, so tapping snooze twice brings
        the notification back once, after the second delay.
        """
        if reminder.id not in self._one_offs:
            return
        self._forget_one_off_timer(reminder.id)

        async def _resend(_now: datetime) -> None:
            await self._resend_one_off(reminder)

        self._one_off_timers[reminder.id] = async_call_later(
            self.hass, int(minutes) * 60, _resend
        )
        _LOGGER.debug(
            "One-off notification %s snoozed for %s minutes", reminder.id, minutes
        )

    def _forget_one_off_timer(self, reminder_id: str) -> None:
        """Cancel the pending re-send of a one-off notification, if any."""
        cancel = self._one_off_timers.pop(reminder_id, None)
        if cancel is not None:
            cancel()

    async def _resend_one_off(self, reminder: Reminder) -> None:
        """Deliver a snoozed one-off notification again."""
        if reminder.id not in self._one_offs:
            return
        try:
            await notify.async_send_reminder(self.hass, reminder, self.default_icon)
        except Exception:  # noqa: BLE001 - a failed re-send must not break the loop
            _LOGGER.exception(
                "Could not re-send one-off notification %s", reminder.id
            )

    # ------------------------------------------------------------------
    # Notification lifecycle (called by the scheduler)
    # ------------------------------------------------------------------
    async def async_notify_fired(
        self, reminder_id: str, kind: str = KIND_OCCURRENCE
    ) -> None:
        """A timer fired: start/resume the notification loop for a reminder."""
        reminder = self.get(reminder_id)
        if reminder is None or not reminder.enabled:
            return
        runtime = self.runtime_of(reminder_id)

        runtime.pop("snooze_until", None)
        if kind == KIND_OCCURRENCE:
            self._clear_completed(runtime)
        elif kind == KIND_SNOOZE:
            # A snooze is a fresh, explicitly requested delivery: the previous
            # cycle's count must not swallow it (with the default count of 1
            # the guard below closed the cycle and nothing was re-sent).
            runtime["notified_count"] = 0
            runtime["cycle_active"] = True

        if runtime.get("cycle_active") and runtime.get("notified_count", 0) >= (
            reminder.notification_count
        ):
            runtime["cycle_active"] = False
            runtime.pop("next_resend", None)
            await self._persist_and_refresh()
            return

        if not runtime.get("cycle_active"):
            runtime["cycle_active"] = True
            runtime["notified_count"] = 0

        # Deliver first — a failed send must not consume the cycle.
        try:
            await notify.async_send_reminder(self.hass, reminder, self.default_icon)
        except Exception as err:  # noqa: BLE001 - surfaced to the user via log
            await self._handle_delivery_failure(reminder, runtime, err)
            return

        runtime["notified_count"] = int(runtime.get("notified_count", 0)) + 1

        if reminder.one_shot:
            # One-shot fires once, but the delivery only *asks* the user to
            # act: stay armed (Active) until it is acknowledged, so Snooze and
            # Mark done keep working instead of filing it as Completed at send
            # time. Remaining resends (notification_count > 1) still run.
            runtime["one_shot_fired"] = True
            runtime["next_fire"] = None

        if runtime["notified_count"] < reminder.notification_count:
            runtime["next_resend"] = _naive_now() + timedelta(
                minutes=reminder.wait_time_if_no_action
            )
            runtime["next_fire"] = runtime["next_resend"]
        else:
            runtime["cycle_active"] = False
            runtime["next_fire"] = None
            runtime.pop("next_resend", None)
        await self._persist_and_refresh()

    async def _handle_delivery_failure(
        self, reminder: Reminder, runtime: dict[str, Any], err: Exception
    ) -> None:
        """Log a failed notification and leave the reminder armed.

        Retrying immediately is pointless (a wrong notify service stays wrong),
        so the cycle is closed and the reminder stays scheduled for its next
        occurrence.
        """
        _LOGGER.error(
            "Reminder '%s' could not be delivered via '%s': %s",
            reminder.title,
            reminder.notify_service,
            err,
        )
        runtime["cycle_active"] = False
        runtime["next_fire"] = None
        runtime.pop("next_resend", None)
        await self._persist_and_refresh()

    async def async_handle_action_event(self, event: Event) -> None:
        """Handle a mobile_app_notification_action event."""
        action = (event.data or {}).get("action")
        if not isinstance(action, str):
            return
        parsed = notify.parse_action(action)
        if parsed is None:
            return
        _, reminder_id, _, minutes, _user = parsed
        # A one-off notification answers to its own id, so the action buttons of
        # one that is still tracked are handled exactly like a reminder's.
        if self.get(reminder_id) is None and reminder_id not in self._one_offs:
            return
        if minutes == -1:
            await self.async_complete(reminder_id, user_name=_user or None)
        else:
            await self.async_snooze(reminder_id, minutes)

    # ------------------------------------------------------------------
    # Scheduler wiring
    # ------------------------------------------------------------------
    def set_scheduler(self, scheduler: ReminderScheduler) -> None:
        self._scheduler = scheduler

    def async_refresh(self) -> None:
        """Publish current data to listeners (sensors, scheduler)."""
        self.async_set_updated_data(self._reminders)

    async def async_shutdown(self) -> None:
        """Stop the scheduler and drop coordinator state."""
        if self._scheduler is not None:
            self._scheduler.async_shutdown()
            self._scheduler = None
        for reminder_id in list(self._one_offs):
            self._forget_one_off(reminder_id)
        await super().async_shutdown()

    @property
    def default_notify_service(self) -> str:
        """The notification service a one-off goes through unless it names one."""
        return str(self._options.get(CONF_DEFAULT_NOTIFY_SERVICE) or "")

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------
    def _defaults_for(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Defaults applied to new reminders from the config entry options."""
        options = self._options
        defaults: dict[str, Any] = {
            "user_name": str(
                options.get(CONF_DEFAULT_USER_NAME) or ""
            ) or None,
            "snooze_delays": as_list(
                options.get(CONF_DEFAULT_SNOOZE_DELAYS), int
            )
            or None,
            "snooze_text": options.get(CONF_DEFAULT_SNOOZE_TEXT) or None,
            "acknowledge_action_title": options.get(
                CONF_DEFAULT_ACKNOWLEDGE_ACTION_TITLE
            )
            or None,
            "wait_time_if_no_action": options.get(
                CONF_DEFAULT_WAIT_TIME_IF_NO_ACTION
            ),
            "notification_count": options.get(CONF_DEFAULT_NOTIFICATION_COUNT),
        }
        if not payload.get("notify_service"):
            defaults["notify_service"] = options.get(CONF_DEFAULT_NOTIFY_SERVICE)
        return {k: v for k, v in defaults.items() if v is not None}

    def _warn_if_broadcast_target(self, reminder: Reminder) -> None:
        """Warn when a reminder would notify every device (generic target)."""
        if self.would_broadcast(reminder):
            _LOGGER.warning(
                "Reminder '%s' targets the generic notify service '%s', which "
                "notifies every device. Set notify_service to a specific "
                "service, e.g. 'notify.mobile_app_pixel_8'.",
                reminder.title,
                reminder.notify_service,
            )

    def would_broadcast(self, reminder: Reminder) -> bool:
        """Return True when the reminder's notify target is not device specific."""
        domain, service = notify.resolve_notify_target(
            reminder.notify_service, self.hass.services.has_service
        )
        return notify.is_generic_notify_target(domain, service)

    def _rebuild_person_map(self) -> None:
        person_map: dict[str, list[Reminder]] = {}
        for reminder in self._reminders:
            if reminder.is_zone_trigger():
                for person in reminder.person_entity_ids:
                    person_map.setdefault(person, []).append(reminder)
        self._person_reminder_map = person_map

    def _apply_voice_person_defaults(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Fill person entities for voice-created zone reminders."""
        if not payload.get("person_entity_ids"):
            configured = as_list(self._options.get(CONF_DEFAULT_PERSON_ENTITY_IDS))
            if configured:
                payload["person_entity_ids"] = configured
            else:
                payload["person_entity_ids"] = [
                    state.entity_id
                    for state in self.hass.states.async_all("person")
                ]
        return payload

    def apply_voice_defaults(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Public hook used by the intent handlers before creating."""
        if payload.get("trigger_type") in (TRIGGER_ZONE_ENTER, TRIGGER_ZONE_LEAVE):
            self._apply_voice_person_defaults(payload)
        return payload

    async def _run_acknowledge_actions(self, reminder: Reminder) -> None:
        """Execute the configure acknowledge actions (service calls)."""
        for action in reminder.acknowledge_actions or []:
            if not isinstance(action, dict):
                continue
            service = action.get("service") or action.get("action")
            if not isinstance(service, str) or "." not in service:
                _LOGGER.warning(
                    "Skipping acknowledge action without 'domain.service': %s",
                    action,
                )
                continue
            domain, service_name = service.split(".", 1)
            data = action.get("data") or action.get("service_data") or {}
            try:
                # blocking=True so a failing action is caught and logged here
                # (a fire-and-forget call reports its error elsewhere).
                await self.hass.services.async_call(
                    domain, service_name, data, blocking=True
                )
            except Exception:  # noqa: BLE001 - never let one bad action break ack
                _LOGGER.exception("Acknowledge action failed for %s", reminder.id)

    async def _notify_group_completed(
        self, reminder: Reminder, acknowledged_by: str
    ) -> None:
        """Tell the rest of a notification group that the task is done."""
        if not reminder.notification_group:
            return
        for other in self._reminders:
            if other.id == reminder.id:
                continue
            if other.notification_group != reminder.notification_group:
                continue
            try:
                await notify.async_send_acknowledged(
                    self.hass, other, acknowledged_by, self.default_icon
                )
            except Exception:  # noqa: BLE001
                _LOGGER.exception(
                    "Failed to notify group member %s about completion", other.id
                )

    async def _persist_and_refresh(self) -> None:
        """Persist the list and push the new state to all listeners."""
        await self._store.async_save(self._reminders, self._durable_runtime())
        self._rebuild_person_map()
        self.async_refresh()

    @staticmethod
    def _clear_completed(runtime: dict[str, Any]) -> None:
        """Re-arm a reminder: the flag, its timestamp and the fired-one-shot
        marker always move together — leaving `one_shot_fired` behind made a
        re-enabled one-shot look completed and never fire again."""
        runtime["completed"] = False
        runtime.pop("completed_at", None)
        runtime["one_shot_fired"] = False

    def _durable_runtime(self) -> dict[str, dict[str, Any]]:
        """The part of the runtime state that is written to storage.

        Only `DURABLE_RUNTIME_KEYS` are kept: the rest is a pending timer or a
        derived snapshot that is rebuilt from the current data on load.
        """
        snapshot: dict[str, dict[str, Any]] = {}
        for reminder_id, state in self._runtime.items():
            saved: dict[str, Any] = {}
            for key in DURABLE_RUNTIME_KEYS:
                value = state.get(key)
                # Defaults carry no information and would bloat every save
                # (and make a re-armed reminder look as if it still held a
                # snooze or a fired marker).
                if value is None or value is False:
                    continue
                saved[key] = (
                    value.isoformat() if isinstance(value, datetime) else value
                )
            if saved:
                snapshot[reminder_id] = saved
        return snapshot