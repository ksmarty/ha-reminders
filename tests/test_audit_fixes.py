"""Regression tests for the behaviour fixed in the audit pass.

Each test pins one defect: disabled time reminders fired, snoozes were
swallowed once the notification count was reached, fired one-shots could not be
re-armed, schedule edits did not revive a completed reminder, options-flow
edits never reached the running coordinator, the scheduler did not push a new
next_fire, and a raised delivery error was invisible to the failure path.
"""

from __future__ import annotations

import asyncio
import os
from datetime import timedelta

import pytest

pytest.importorskip("homeassistant")

from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402
from homeassistant.util import dt as dt_util  # noqa: E402

from custom_components.ha_reminders.const import (  # noqa: E402
    CONF_DEFAULT_NOTIFY_SERVICE,
)
from custom_components.ha_reminders.coordinator import (  # noqa: E402
    ReminderCoordinator,
)
from custom_components.ha_reminders.scheduler import (  # noqa: E402
    KIND_SNOOZE,
    ReminderScheduler,
)


async def _build(tmp_path, notify_handler=None, options=None):
    config_dir = str(tmp_path)
    os.makedirs(os.path.join(config_dir, ".storage"), exist_ok=True)

    hass = HomeAssistant(config_dir)
    hass.config.config_dir = config_dir

    from homeassistant.helpers import frame  # noqa: PLC0415

    if hasattr(frame, "async_setup"):
        frame.async_setup(hass)

    calls: list[tuple[str, str, dict]] = []

    async def _fake_notify(call) -> None:  # noqa: ANN001
        calls.append((call.domain, call.service, dict(call.data)))

    hass.services.async_register(
        "notify", "mobile_app_test", notify_handler or _fake_notify
    )

    coordinator = ReminderCoordinator(hass, options or {})
    coordinator.async_set_updated_data(await coordinator._async_update_data())  # noqa: SLF001
    scheduler = ReminderScheduler(hass, coordinator)
    coordinator.set_scheduler(scheduler)
    return hass, coordinator, scheduler, calls


def _future(minutes: int = 5) -> str:
    now = dt_util.now().replace(tzinfo=None) + timedelta(minutes=minutes)
    return now.strftime("%H:%M")


async def _teardown(coordinator, hass) -> None:
    await coordinator.async_shutdown()
    await hass.async_stop()


def _time_payload(**overrides) -> dict:
    payload = {
        "title": "Audit test",
        "message": "hello",
        "notify_service": "notify.mobile_app_test",
        "trigger_type": "time",
        "time": _future(),
    }
    payload.update(overrides)
    return payload


async def _run_disabled(tmp_path):
    hass, coordinator, scheduler, calls = await _build(tmp_path)
    try:
        rid = await coordinator.async_create(_time_payload(one_shot=True))
        await scheduler.async_reschedule()
        armed = rid in scheduler._timers  # noqa: SLF001

        await coordinator.async_set_enabled(rid, False)
        await scheduler.async_reschedule()
        armed_while_disabled = rid in scheduler._timers  # noqa: SLF001
        next_fire = coordinator.describe(coordinator.get(rid))["next_fire"]

        # Even a stray fire call must not deliver for a disabled reminder.
        await coordinator.async_notify_fired(rid)
        return armed, armed_while_disabled, next_fire, len(calls)
    finally:
        await _teardown(coordinator, hass)


def test_disabled_time_reminder_is_not_armed_or_fired(tmp_path) -> None:
    armed, armed_while_disabled, next_fire, call_count = asyncio.run(
        _run_disabled(tmp_path)
    )
    assert armed
    assert not armed_while_disabled
    assert next_fire is None
    assert call_count == 0


async def _run_snooze(tmp_path):
    hass, coordinator, _scheduler, calls = await _build(tmp_path)
    try:
        rid = await coordinator.async_create(
            _time_payload(one_shot=True, snooze_delays=[1])
        )
        await coordinator.async_notify_fired(rid)
        after_first = coordinator.describe(coordinator.get(rid))["status"]

        await coordinator.async_snooze(rid, 5)
        after_snooze = coordinator.describe(coordinator.get(rid))["status"]

        await coordinator.async_notify_fired(rid, kind=KIND_SNOOZE)
        after_second = coordinator.describe(coordinator.get(rid))["status"]
        return after_first, after_snooze, after_second, len(calls)
    finally:
        await _teardown(coordinator, hass)


def test_snooze_delivers_even_when_notification_count_is_one(tmp_path) -> None:
    after_first, after_snooze, after_second, call_count = asyncio.run(
        _run_snooze(tmp_path)
    )
    assert after_first == "active"
    assert after_snooze == "snoozed"
    assert call_count == 2
    assert after_second == "active"


async def _run_reenable(tmp_path):
    hass, coordinator, scheduler, _calls = await _build(tmp_path)
    try:
        rid = await coordinator.async_create(_time_payload(one_shot=True))
        await coordinator.async_notify_fired(rid)
        fired_status = coordinator.describe(coordinator.get(rid))["status"]

        await coordinator.async_set_enabled(rid, False)
        await coordinator.async_set_enabled(rid, True)
        status = coordinator.describe(coordinator.get(rid))["status"]
        await scheduler.async_reschedule()
        return fired_status, status, rid in scheduler._timers  # noqa: SLF001
    finally:
        await _teardown(coordinator, hass)


def test_reenable_rearms_a_fired_one_shot(tmp_path) -> None:
    fired_status, status, armed = asyncio.run(_run_reenable(tmp_path))
    assert fired_status == "active"
    assert status == "scheduled"
    assert armed


async def _run_edit(tmp_path):
    hass, coordinator, scheduler, _calls = await _build(tmp_path)
    try:
        rid = await coordinator.async_create(_time_payload(one_shot=True))
        await coordinator.async_notify_fired(rid)

        # Editing an unrelated field keeps it as it was (active: delivered,
        # not yet acknowledged).
        await coordinator.async_update(rid, {"message": "changed"})
        status_message_only = coordinator.describe(coordinator.get(rid))["status"]

        # Editing the schedule revives it.
        await coordinator.async_update(rid, {"time": _future(9)})
        status_schedule_edit = coordinator.describe(coordinator.get(rid))["status"]
        await scheduler.async_reschedule()
        return (
            status_message_only,
            status_schedule_edit,
            rid in scheduler._timers,  # noqa: SLF001
        )
    finally:
        await _teardown(coordinator, hass)


def test_schedule_edit_rearms_completed_one_shot(tmp_path) -> None:
    status_message_only, status_schedule_edit, armed = asyncio.run(
        _run_edit(tmp_path)
    )
    assert status_message_only == "active"
    assert status_schedule_edit == "scheduled"
    assert armed


async def _run_options(tmp_path):
    hass, coordinator, _scheduler, _calls = await _build(tmp_path)
    try:
        coordinator.update_options(
            {CONF_DEFAULT_NOTIFY_SERVICE: "notify.mobile_app_test"}
        )
        rid_implicit = await coordinator.async_create(
            {"title": "Implicit", "trigger_type": "time", "time": _future()}
        )
        rid_empty = await coordinator.async_create(
            {
                "title": "Empty",
                "trigger_type": "time",
                "time": _future(),
                "notify_service": "",
            }
        )
        return (
            coordinator.get(rid_implicit).notify_service,
            coordinator.get(rid_empty).notify_service,
        )
    finally:
        await _teardown(coordinator, hass)


def test_options_update_applies_live_and_empty_service_falls_back(tmp_path) -> None:
    implicit, empty = asyncio.run(_run_options(tmp_path))
    assert implicit == "notify.mobile_app_test"
    assert empty == "notify.mobile_app_test"


async def _run_next_fire_publish(tmp_path):
    hass, coordinator, _scheduler, _calls = await _build(tmp_path)
    observed: list[str | None] = []

    def _listener() -> None:
        reminder = next(
            (r for r in coordinator.data or [] if r.title == "Publish test"), None
        )
        if reminder is not None:
            observed.append(coordinator.describe(reminder)["next_fire"])

    coordinator.async_add_listener(_listener)
    try:
        await coordinator.async_create(
            _time_payload(title="Publish test", one_shot=True)
        )
        # Let the scheduler's reschedule task run (and its refresh land).
        for _ in range(5):
            await asyncio.sleep(0)
        return observed
    finally:
        await _teardown(coordinator, hass)


def test_scheduler_pushes_fresh_next_fire(tmp_path) -> None:
    observed = asyncio.run(_run_next_fire_publish(tmp_path))
    assert any(value is not None for value in observed), observed


async def _run_delivery_failure(tmp_path):
    async def _failing_notify(call) -> None:  # noqa: ANN001
        raise HomeAssistantError("device unreachable")

    hass, coordinator, scheduler, _calls = await _build(
        tmp_path, notify_handler=_failing_notify
    )
    try:
        rid = await coordinator.async_create(
            _time_payload(
                title="Failing",
                one_shot=False,
                notification_count=2,
                wait_time_if_no_action=1,
            )
        )
        await scheduler.async_reschedule()
        await coordinator.async_notify_fired(rid)
        described = coordinator.describe(coordinator.get(rid))
        return described["status"], described["notified_count"]
    finally:
        await _teardown(coordinator, hass)


def test_delivery_failure_closes_cycle_without_raising(tmp_path) -> None:
    status, notified_count = asyncio.run(_run_delivery_failure(tmp_path))
    assert status == "scheduled"
    assert notified_count == 0
