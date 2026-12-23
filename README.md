# HA Reminders

Actionable, snoozable reminders for Home Assistant — now as a single HACS
**integration** with three ways to create and manage reminders:

- ⏰ **Scheduled reminders** — at a fixed time, one-shot by default (opt in to
  repeating with `one_shot: false` or by switching **Only once** off)
- 📍 **Location-based reminders** — fire when you enter or leave a zone
- 🗣️ **Voice assistant support** — create, list, delete, snooze and complete
  reminders with Assistant
- 🎛️ **Dashboard card** — view, edit, snooze, complete and delete reminders
  from Lovelace

This is the successor to the included legacy
[`actionnable-task-reminder.yaml`](actionnable-task-reminder.yaml) blueprint:
it keeps the exact same notification behavior (acknowledge + snooze buttons,
notification groups, resend loop) but the integration owns the reminder store
and scheduler — no generated automations, and reminders are first-class
entities you can see and edit.

> **Credits:** the notification behavior is ported from the original
> ["Actionnable Task Reminder" blueprint](https://gist.github.com/sisimomo/107659d44c827a8680b1edbadd4c965b)
> by [@sisimomo](https://github.com/sisimomo), which is kept in this
> repository (unchanged) for reference.

> **Minimum requirements:** Home Assistant **2024.6+**, HACS 2.x.

---

## Installation

1. Add this repository to HACS:
   **HACS → ⋮ → Custom repositories** →
   `https://github.com/ksmarty/ha-reminders` →
   category **Integration**.
2. Install **HA Reminders** from HACS and restart Home Assistant.
3. Go to **Settings → Devices & Services → Add Integration → HA Reminders**
   and configure the global defaults (all overridable per reminder).

### 1. Enable the voice sentences

Home Assistant only loads custom sentences from
`<config>/custom_sentences/<language>/`, so run the installer once — from
**Developer Tools → Actions**:

```yaml
action: ha_reminders.install_sentences
```

It copies the templates into your config directory and reloads the
conversation agent, so voice commands work immediately (no restart). Local
edits are kept as `reminders.yaml.bak`. Re-run it after an update to pick up
new phrasings.

<details>
<summary>Manual alternative</summary>

```bash
HA_CONFIG=/path/to/your/config ./scripts/install_custom_sentences.sh
```

or copy `custom_sentences/en/reminders.yaml` from this repository to
`<config>/custom_sentences/en/reminders.yaml` and restart Home Assistant.
</details>

### 2. Use the sidebar panel or the dashboard card

**Sidebar panel** — nothing to configure. After setup a **Reminders** entry
appears in the sidebar with the full reminder list: create, edit, snooze,
complete, enable/disable and delete from one page. The header stays put and
only the reminders scroll, in three collapsible cards labelled with their
count: **Time** (soonest first) and **Location** (in the order they were
added), both open, and **Completed** at the bottom, closed, most recently
completed first. All three cards are always shown, even when one is empty.
The **Completed** header carries a bin button that removes everything in the
section in one go.

Marking a **repeating** reminder done only clears the occurrence that just
fired. It stays in **Time**, showing its next date and a `· repeats` hint, so
it is clear it will come back. A one-shot reminder — the default for a timed
one — is **Active** once delivered and moves to **Completed** when it is
acknowledged, from the notification or the panel, and stays there.

**Dashboard card** — on any dashboard: **Add card** → search **"HA Reminders"**
(`type: custom:ha-reminders-card`). Both surfaces are served by the
integration itself, so there is no manual resource URL to add.

---

## Creating reminders

### Services (`ha_reminders.*`)

| Service | Description |
| --- | --- |
| `ha_reminders.create` | Create a reminder. Required: `title` (`message` is optional — without it the notification repeats the title). Returns `reminder_id`. |
| `ha_reminders.notify` | Send a one-off notification now, storing nothing — no reminder in the panel, no sensor entity; the notification is forgotten when Home Assistant restarts. Required: `title`. Optional `tag` names the notification so `clear` can remove it. Returns `notification_id`. |
| `ha_reminders.clear` | Remove a notification by its tag (`tag`, one or a list). Required: `tag`. Returns `cleared`. |
| `ha_reminders.update` | Update a reminder (`reminder_id` + partial payload; listed fields replace the whole value). |
| `ha_reminders.delete` | Delete a reminder (`reminder_id`). |
| `ha_reminders.list` | List all reminders with runtime status (no arguments). |
| `ha_reminders.snooze` | Snooze a reminder (`reminder_id`, `minutes`). |
| `ha_reminders.complete` | Acknowledge a reminder: runs its acknowledge actions and notifies the rest of the group (`reminder_id`, optional `user_name`). |
| `ha_reminders.set_enabled` | Enable/disable a reminder (`reminder_id`, `enabled`). |
| `ha_reminders.install_sentences` | Copy the Assist sentence templates into `<config>/custom_sentences/` and reload Assist (`language`, default `en`). |

Full payload for `create`/`update`:

```yaml
service: ha_reminders.create
data:
  title: Take out the trash
  message: The bins go out tonight!
  notify_service: notify.mobile_app_pixel_8
  user_name: Kyle
  trigger_type: time          # time | zone_enter | zone_leave
  # time trigger
  time: "20:00"               # HH:MM
  every_x_days: 1
  start_date: "2026-09-01"    # optional
  stop_date: "2026-12-31"     # optional
  exclude_days_of_week: [0, 6]  # Mon=0 ... Sun=6
  # zone trigger (when trigger_type is zone_enter / zone_leave)
  zone_entity_id: zone.home
  person_entity_ids: [person.kyle]
  time_window_start: "09:00"  # optional gate
  time_window_end: "17:00"
  # notification behavior
  icon: mdi:bell-ring-outline  # optional: mdi:… status-bar icon, or an image URL
  click_url: "https://tasks.example.com/tasks?task=42"  # optional: tapping opens this
  acknowledge_action_title: Mark as done
  acknowledge_actions:        # optional service calls on acknowledge
    - service: script.trash_reminder_acknowledged
      data:
        who: kyle
  snooze_delays: [5, 15, 30, 45, 60]
  snooze_text: "Snooze for ${time}"
  wait_time_if_no_action: 15  # resend delay in minutes
  notification_count: 100     # max repeats when ignored
  notification_group: ""      # shared group: ack stops it everywhere
  one_shot: false             # opt in to repeating; omit (or true) to fire once
```

`message` is optional: leave it out and the notification body repeats the
`title`. `one_shot` defaults to `true` for a **time** reminder — `time` +
`one_shot: true` fires once at that time on `start_date` (default today).
The sample above sets `one_shot: false`, which is how a reminder repeats:
every `every_x_days` days, skipping `exclude_days_of_week`. A **zone**
reminder is a standing rule and defaults to `one_shot: false` (it keeps
firing until it is acknowledged).

Example automation — a one-shot zone reminder:

```yaml
alias: Remind me when I get home
triggers:
  - trigger: state
    entity_id: person.kyle
    to: zone.home
actions:
  - service: ha_reminders.create
    data:
      title: Unpack the groceries
      message: Put the cold stuff away first!
      notify_service: notify.mobile_app_pixel_8
      trigger_type: zone_enter
      zone_entity_id: zone.home
      person_entity_ids: [person.kyle]
      one_shot: true
```

> ⚠️ **Never use the generic `notify` service** (`notify_service: notify`). It
> is not tied to a device: with no target it broadcasts to **every** notify
> target, so one reminder notifies the whole household. Always target a device,
> e.g. `notify.mobile_app_pixel_8`.
>
> **`notify_service`** — use the service id exactly as Home Assistant lists it
> under **Developer Tools → Actions**, e.g. `notify.mobile_app_pixel_8`. A bare
> device name (`mobile_app_pixel_8`) is also accepted and resolved against the
> `notify` domain, as is the legacy blueprint form where the device was its own
> domain. The dropdowns in the card editor and integration options offer the
> correct values.
>
> **`user_name`** is who the reminder is for — it is embedded in the
> notification action strings and shown in the message the rest of a
> notification group receives when someone acknowledges
> (e.g. `Kyle acknowledged: Take out the trash`).

### One-off notifications (`ha_reminders.notify`)

`ha_reminders.notify` sends a notification immediately and stores nothing: no
reminder appears in the panel, no `sensor.ha_reminder_*` entity is created, and
the notification is forgotten when Home Assistant restarts. Reach for it when
Home Assistant should deliver the message without taking on a schedule — a task
app pushing "the bins go out tonight", a doorbell, a build that finished.

```yaml
service: ha_reminders.notify
data:
  title: Take out the trash
  message: The bins go out tonight!
  notify_service: notify.mobile_app_pixel_8
  click_url: "https://tasks.example.com/tasks?task=42"
  acknowledge_actions:
    - service: script.bins_taken_out
```

Only `title` is required. `message` falls back to the title, and the other
fields are the notification half of `create` (`notify_service` falls back to the
configured default): the icon, colour, channel and action buttons are the same,
so a one-off notification looks and behaves like a reminder's. Acknowledging it
runs its `acknowledge_actions`; snoozing it sends the same notification again
after the chosen delay.

The service returns `notification_id`, which `ha_reminders.complete` and
`ha_reminders.snooze` accept for as long as the notification is tracked — the
most recent 100 are held in memory, and a restart drops them. Nothing being
stored also means a one-off notification never fires on its own: send it from a
trigger, or from whatever decides the moment has come.

#### Clearing a notification you sent

Name the notification with `tag` when you send it, and take it away later with
`ha_reminders.clear` and the same tag. This is the companion app's documented
clearing (`message: clear_notification` under the original tag), so the
notification disappears from the phone instead of waiting to be swiped away.

```yaml
# Send it
service: ha_reminders.notify
data:
  title: Stretch
  message: Ten minutes before bed
  tag: habit-h1-2026-05-04
  notify_service: notify.mobile_app_pixel_8

# And, once it is done, take it away
service: ha_reminders.clear
data:
  tag: habit-h1-2026-05-04
```

`tag` also accepts a list, which clears several notifications in one call — one
per day, for instance. Without a `tag`, a one-off falls back to a tag derived
from its `notification_id`; sending the same notification again still replaces
the previous one, but nothing outside the integration can name it, so it cannot
be cleared by tag.

The clear goes to the notification service the original sent through — the
`notify_service` of the clear call, or the configured default. A device that
never held the tag ignores the message, which is why a clear aimed at the wrong
device removes nothing rather than something else.

### LLM-based assistants

Conversational agents that run on an LLM (the OpenAI/Anthropic integrations, or
any custom agent such as an OpenRouter preset) don't match sentences — they
call **tools**. The integration exposes its reminder intents as tools, so those
agents can manage reminders directly:

| Tool | Purpose |
| --- | --- |
| `ha_reminders__ReminderCreate` | create one (zone + direction for location, minutes for a one-shot relative reminder, time for one at that time of day) |
| `ha_reminders__ReminderList` | read them back |
| `ha_reminders__ReminderComplete` | mark one done |
| `ha_reminders__ReminderSnooze` | snooze a notification |
| `ha_reminders__ReminderDelete` | delete one |

Nothing to configure — the tools are offered to whichever agent you talk to, so
"remind me to take out the trash when I get home" works through an LLM agent
too.

### Global defaults (config entry)

The **Settings → Devices & Services → HA Reminders** entry holds defaults
applied to every new reminder; anything you leave unset falls back to them,
and every value can still be overridden per reminder:

- **Default notification service** — dropdown of all installed `notify`
  services (`mobile_app_*`, `notify` groups, …). `No default` means each
  reminder must pick its own service.
- **Default user name** — who reminders are for by default (shown in
  notification-group acknowledgement messages).
- **Default snooze delays / resend delay / max repeats / snooze text /
  acknowledge action title** — notification behavior defaults.
- **Default notification icon** — shown on every reminder notification.
  Either a Material Design Icon slug or an image URL (public, or a relative
  path such as `/local/reminder.png`); it ships as `mdi:bell-ring`. Reminders
  can override it individually, and clearing the option turns the icon off.
  Because it is resolved when the notification is sent, changing it restyles
  reminders that already exist.
- **Persons watched by voice-created zone reminders** — when you create a
  zone reminder via Assist ("remind me to … when I leave work"), the persons
  to watch; empty falls back to all `person.*` entities.

### Notification behavior (blueprint parity)

- One notification per reminder: the tag `taskReminder╡<id>` replaces earlier
  ones of the same reminder.
- **Custom notification icon**: the integration default icon (see above), or
  the reminder's own `icon`. An `mdi:` value sets the status-bar/sender icon
  (`notification_icon`), anything else is passed as `icon_url`.
- Action buttons: **acknowledge** plus one **snooze** per `snooze_delays`
  entry. Snooze titles format delays as `5m`, `1h`, `1h30m`.
- **Tapping the notification**: `click_url` opens that URL when the
  notification itself is tapped — sent as `url` for iOS and `clickAction` for
  Android, so both platforms read it. It is independent of the action buttons,
  which keep their own encoding.
- **Ignored notifications are not repeated by default** — a reminder notifies
  once. Set `notification_count` above 1 to nag, with
  `wait_time_if_no_action` minutes between repeats.
- **Location reminders repeat on every arrival** until they are acknowledged;
  once marked done they stay done. To use one again, re-enable it (toggle) or
  edit its schedule — both re-arm it. A repeating time reminder is only done
  for the occurrence that just fired: it stays in the list showing its next
  date. A one-shot reminder (the default) stays done once acknowledged;
  editing its schedule or toggling it off and on re-arms it.
- A pending snooze survives a Home Assistant restart and fires at its snooze
  time; a delivered one-shot that was never acknowledged stays **Active** and
  does not re-arm.
- Notification groups: when anyone acknowledges, every other reminder with the
  same `notification_group` stops and its devices receive a
  "someone acknowledged" notification.
- Action strings keep the blueprint encoding (`taskReminder╡<id>╡<group>╡<minutes>╡<user>`),
  so existing automations that react to these actions keep working.

### Voice examples

Once the custom sentences are installed, say:

| You say | Result |
| --- | --- |
| "remind me to take out the trash at 8 pm" | daily reminder at 20:00 |
| "remind me to stretch in 30 minutes" | one-shot reminder in 30 min |
| "remind me to buy milk when I get home" | `zone_enter` reminder on `zone.home` |
| "remind me to feed the cat when I leave work" | `zone_leave` reminder on `zone.work` |
| "list my reminders" | reads back the pending reminders |
| "complete reminder take out the trash" | acknowledges the reminder |
| "snooze reminder take out the trash for 30 minutes" | snoozes it |
| "delete reminder number 2" | deletes the second pending reminder |

Zone reminders created by voice watch the person entities configured under
**Integration options → "Person entities used by zone reminders created via
voice"** (default: all `person.*` entities).

## Entities

Every reminder is exposed as a sensor:

- `sensor.ha_reminder_<slug>_<id>` — state is the runtime status
  (`scheduled` / `active` / `snoozed` / `completed` / `disabled`); attributes
  carry the full reminder payload plus `status`, `next_fire`, `snooze_until`
  and `notified_count`.

The entity is created with the reminder and deleted with it — no orphan
entities are left in **Settings → Entities**. Entries earlier versions left
behind are cleaned up the next time the integration loads.

Useful for automations, e.g. a badge for active reminders:

```yaml
trigger:
  - trigger: time_pattern
    minutes: "/5"
condition:
  - condition: template
    value_template: >-
      {{ states.sensor
         | selectattr('entity_id', 'match', '^sensor\\.ha_reminder_')
         | map(attribute='state')
         | select('eq', 'active')
         | list | length > 0 }}
```

## Development

```bash
./scripts/dev_setup.sh          # venv + pytest + card dependencies
.venv/bin/pytest                # pure-Python unit tests (no HA runtime needed)
cd card
npm run lint                    # eslint
npm run build                   # writes custom_components/ha_reminders/www/ha-reminders.js
```

The built bundle is committed; CI (`build-card.yaml`) fails if it drifts from
`card/src`.

## Troubleshooting

- **Voice sentences don't respond** — make sure the file landed at
  `<config>/custom_sentences/en/reminders.yaml` and that Assist was reloaded.
- **Card not in the card picker** — check the Home Assistant log for the
  "Card bundle not found" warning (the `www/ha-reminders.js` bundle is
  missing/mismatched with the integration) and rebuild from `card/`.
- **Reminders not firing** — confirm the zone/person entities exist for zone
  reminders and that `notify_service` matches a working notify service.

## License

Apache-2.0 · see [LICENSE](LICENSE). This project is not affiliated with
Home Assistant or HACS.