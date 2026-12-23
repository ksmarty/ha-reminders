"""Notification payload building and sending.

Keeps the `taskReminder╡<id>╡<group>╡<minutes>╡<user>` action encoding used by
the legacy blueprint so existing notification actions keep working.

A reminder may also carry a `click_url`: tapping the notification itself opens
that URL, which is how a tap lands on the app screen the reminder belongs to.
It is independent of the action buttons. The companion app reads `url` on iOS
and `clickAction` on Android, so both keys are sent.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import (
    ACKNOWLEDGE_MINUTES,
    ACTION_PREFIX,
    ACTION_SEPARATOR,
    MDI_ICON_PREFIX,
)
from .models import Reminder
from .util import format_delay

_LOGGER = logging.getLogger(__name__)

# Generic notify services are not device specific: `notify.notify` broadcasts to
# every notify target when no target is given (components/notify/legacy.py),
# and `notify.send_message` requires an entity target.
_GENERIC_NOTIFY_TARGETS = {("notify", "notify"), ("notify", "send_message")}


def is_generic_notify_target(domain: str, service: str) -> bool:
    """Return True for notify targets that are not tied to a single device."""
    return (domain, service) in _GENERIC_NOTIFY_TARGETS


def action_string(
    reminder_id: str,
    notification_group: str,
    minutes: int,
    user_name: str,
) -> str:
    """Encode a notification action string."""
    return ACTION_SEPARATOR.join(
        (ACTION_PREFIX, reminder_id, notification_group, str(minutes), user_name)
    )


def notification_tag(reminder_id: str) -> str:
    """Tag used to replace the previous notification for the same reminder."""
    return f"{ACTION_PREFIX}{ACTION_SEPARATOR}{reminder_id}"


def reminder_notification_tag(reminder: Reminder) -> str:
    """The tag a reminder's notification carries.

    A caller that intends to clear the notification later can name the tag
    itself (the `notify` service's `tag` field), and the same value then appears
    in `data.tag` so a `clear` with it removes exactly this notification.
    Reminders that do not name one keep the tag derived from their id, which is
    what makes a resend replace the previous notification.
    """
    return reminder.tag or notification_tag(reminder.id)


def parse_action(action: str) -> tuple[str, str, str, int, str] | None:
    """Parse a `taskReminder╡...` action string.

    Returns (prefix, reminder_id, group, minutes, user_name) or None when the
    action does not belong to this integration.
    """
    parts = str(action).split(ACTION_SEPARATOR)
    if len(parts) < 5 or parts[0] != ACTION_PREFIX:
        return None
    try:
        minutes = int(parts[3])
    except ValueError:
        return None
    return parts[0], parts[1], parts[2], minutes, parts[4]


def resolve_notify_target(
    notify_service: str, has_service: Callable[[str, str], bool]
) -> tuple[str, str]:
    """Resolve a stored notify target into a (domain, service) pair.

    Accepted forms:
    - explicit `domain.service` — what the HA UI lists, e.g.
      `notify.mobile_app_pixel_8`
    - bare modern service name — `mobile_app_pixel_8` (resolved against the
      `notify` domain, which is how HA registers it today)
    - legacy blueprint form — a per-device domain offering a `notify` service
    """
    value = str(notify_service or "").strip()
    if not value:
        return "notify", "notify"
    if "." in value:
        domain, service = value.split(".", 1)
        return domain, service
    if has_service("notify", value):
        return "notify", value
    if has_service(value, "notify"):
        return value, "notify"
    # Unknown: assume the modern form so the error message names something
    # the user can compare against their service list.
    return "notify", value


def _resolve(hass: HomeAssistant, reminder: Reminder) -> tuple[str, str]:
    """Resolve and validate the notify target for a reminder."""
    domain, service = resolve_notify_target(
        reminder.notify_service, hass.services.has_service
    )
    if not hass.services.has_service(domain, service):
        raise HomeAssistantError(
            f"notify service '{domain}.{service}' does not exist "
            f"(reminder uses '{reminder.notify_service}')"
        )
    if is_generic_notify_target(domain, service):
        _LOGGER.warning(
            "Reminder '%s' uses the generic notify service '%s.%s', which is "
            "not tied to a device — 'notify.notify' notifies every device. Set "
            "notify_service to a specific service such as "
            "'notify.mobile_app_pixel_8' to reach one device only.",
            reminder.title,
            domain,
            service,
        )
    return domain, service


def icon_payload(icon: str) -> dict[str, str]:
    """Map a configured icon to the companion-app notification data keys.

    The companion app takes a Material Design Icon slug through
    `notification_icon` and an image through `icon_url` (documented under
    "Notification icon and color"). Anything without the `mdi:` prefix is
    treated as an image URL, which also covers relative paths such as
    `/local/icon.png`. An empty value adds no key at all, so the app keeps its
    own default.
    """
    value = str(icon or "").strip()
    if not value:
        return {}
    if value.startswith(MDI_ICON_PREFIX):
        return {"notification_icon": value}
    return {"icon_url": value}


def click_payload(click_url: str) -> dict[str, str]:
    """Map a configured tap target to the companion-app notification keys.

    iOS opens the `url` key when the notification itself is tapped; Android uses
    `clickAction` for the same purpose. Both are sent so one reminder behaves
    the same on either phone, and each app ignores the key it does not read. An
    empty value adds no key at all, so the app keeps its own default (opening
    itself on its home screen).
    """
    value = str(click_url or "").strip()
    if not value:
        return {}
    return {"url": value, "clickAction": value}


async def async_send_reminder(
    hass: HomeAssistant, reminder: Reminder, default_icon: str = ""
) -> None:
    """Send (or resend) the reminder notification."""
    domain, service = _resolve(hass, reminder)
    await hass.services.async_call(
        domain,
        service,
        {
            "title": reminder.title,
            # A message is optional: without one the notification body repeats
            # the title rather than sending an empty message.
            "message": reminder.message or reminder.title,
            "data": build_reminder_data(reminder, default_icon),
        },
        # Blocking so a rejected send reaches the caller: the coordinator's
        # failure path (and `async_notify_once`'s error) depends on it.
        blocking=True,
    )


def build_reminder_data(reminder: Reminder, default_icon: str = "") -> dict[str, Any]:
    """Build the service data for a reminder notification.

    `default_icon` is the integration-wide icon, used when the reminder does
    not carry one of its own.
    """
    actions = [
        {
            "action": action_string(
                reminder.id, reminder.notification_group, ACKNOWLEDGE_MINUTES,
                reminder.user_name,
            ),
            "title": reminder.acknowledge_action_title,
        }
    ]
    for minutes in reminder.snooze_delays:
        actions.append(
            {
                "action": action_string(
                    reminder.id, reminder.notification_group, minutes,
                    reminder.user_name,
                ),
                "title": reminder.snooze_text.replace("${time}", format_delay(minutes)),
            }
        )

    data: dict[str, Any] = {
        "subtitle": reminder.subtitle or "",
        "subject": reminder.subtitle or "",
        "channel": reminder.channel or "",
        "importance": reminder.channel_importance or "",
        "color": reminder.color or "",
        "tag": reminder_notification_tag(reminder),
        "actions": actions,
        **icon_payload(reminder.icon or default_icon),
        **click_payload(reminder.click_url),
    }
    # Only include keys that carry a value; some platforms treat empty strings
    # as meaningful values.
    return {key: value for key, value in data.items() if value}


async def async_send_acknowledged(
    hass: HomeAssistant,
    reminder: Reminder,
    acknowledged_by: str,
    default_icon: str = "",
) -> None:
    """Notify the other members of a notification group that a task is done."""
    domain, service = _resolve(hass, reminder)
    data: dict[str, Any] = {
        "subtitle": reminder.subtitle or "",
        "subject": reminder.subtitle or "",
        "channel": reminder.channel or "",
        "tag": reminder_notification_tag(reminder),
        **icon_payload(reminder.icon or default_icon),
    }
    await hass.services.async_call(
        domain,
        service,
        {
            "title": reminder.acknowledge_notification_title.replace(
                "{user}", acknowledged_by
            ),
            "message": reminder.acknowledge_notification_body.replace(
                "{user}", acknowledged_by
            )
            or f"{acknowledged_by} acknowledged: {reminder.title}",
            "data": {key: value for key, value in data.items() if value},
        },
        blocking=True,
    )

CLEAR_MESSAGE = "clear_notification"


async def async_clear(
    hass: HomeAssistant, tags: list[str], notify_service: str = ""
) -> int:
    """Remove the notifications carrying these tags, returning how many were sent.

    The companion app clears a notification when it receives another one with the
    same tag and the message `clear_notification` (see "Clearing" in its
    notification docs), so this is a normal notification call with a body the app
    reads as an instruction. It goes through the same target resolution as a
    reminder, because a clear sent to a different service than the original
    notification would reach the wrong device and remove nothing.
    """
    wanted = [str(tag).strip() for tag in tags if str(tag).strip()]
    if not wanted:
        return 0
    # The same resolution the send used, deliberately including a generic target
    # such as `notify.notify`: that is where the notification went, so that is
    # where its clear has to go. A device that never held the tag ignores it.
    domain, service = resolve_notify_target(notify_service, hass.services.has_service)
    if not hass.services.has_service(domain, service):
        raise HomeAssistantError(
            f"notify service '{domain}.{service}' does not exist"
        )
    for tag in wanted:
        await hass.services.async_call(
            domain,
            service,
            {"message": CLEAR_MESSAGE, "data": {"tag": tag}},
            blocking=True,
        )
    _LOGGER.debug("Cleared %s notification(s) on %s.%s", len(wanted), domain, service)
    return len(wanted)
