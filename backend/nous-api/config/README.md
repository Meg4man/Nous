# Modes & routines

**Modes** are states you switch into (`focus`, `sleep`). **Routines** are automations that fire
on a clock time, on an event, or manually. Each is one JSON file:

```
config/modes/<name>.json
config/routines/<name>.json
```

Edit a file, then `POST /config/reload` (no rebuild needed — this folder is mounted into the
container). A file that fails validation is skipped and listed under `load_errors` in `GET /modes`.

## Before you use the starters

The starter files use placeholder entity IDs (`light.desk`, `light.living_room`) and a placeholder
phone service (`notify.mobile_app_phone`). Once Home Assistant has paired your devices, replace
them with the real ones (HA → Developer tools → States / Actions). `morning-greeting` and
`daily-news` ship with `"enabled": false` — flip them on when you want them.

The phone DnD actions use the Home Assistant **Android** companion app's `command_dnd` notification
command (`priority_only`, `alarms_only`, `total_silence`, `off`).

## Mode

```json
{
  "name": "focus",
  "description": "shown in GET /modes",
  "dnd": true,
  "on_activate":   [ <action>, ... ],
  "on_deactivate": [ <action>, ... ]
}
```

`dnd: true` makes Nous hold back proactive suggestions and skip routines marked `skip_if_dnd`
while the mode is active. Activating a mode first runs the previous mode's `on_deactivate`.

## Routine

```json
{
  "name": "daily-news",
  "enabled": true,
  "trigger": { "type": "time", "at": "08:00", "days": ["mon", "tue"] },
  "actions": [ <action>, ... ],
  "cooldown_minutes": 600,
  "skip_if_dnd": true
}
```

Triggers: `{"type":"time","at":"HH:MM","days":[...]}` (24h, `NOUS_TIMEZONE`, default Europe/Amsterdam;
`days` optional = every day) · `{"type":"event","event":"presence_arrived"}` · `{"type":"manual"}`.

Events arrive via `POST /events/<event>` — point a Home Assistant automation (motion sensor, camera,
phone arriving) or the ESP32 at it. `cooldown_minutes` stops a twitchy sensor from firing the routine
repeatedly. Manual runs (`POST /routines/<name>/run`) ignore enabled, cooldown and DnD.

## Actions

| Action | Example |
|--------|---------|
| Home Assistant service | `{"type":"ha_service","domain":"light","service":"turn_on","entity_id":"light.desk","data":{"brightness_pct":30}}` |
| Say something | `{"type":"say","text":"Focus mode on."}` |
| Ask Nous | `{"type":"agent_prompt","prompt":"Search the web for today's top 5 headlines and read them as a short radio bulletin."}` |

`say` and `agent_prompt` replies go to the outbox (`GET /outbox`) until a speaker is wired to Piper.
Text may contain `{time}`, `{weekday}` and `{date}`. A failing action never stops the ones after it.

**Allowed HA domains:** light, switch, climate, media_player, cover, fan, scene, script,
input_boolean, input_number, notify. **`lock` is deliberately excluded** — no config file can unlock a door.

## Letting Nous write its own

Ask Nous for a new mode ("make me a movie mode, lights at 15%") and it saves a draft in
`config/proposed/`. A draft does **nothing** until you approve it:

```
GET  /proposals
POST /proposals/mode-movie/approve     # or /reject
```

Nous can propose but has no tool to approve, and it cannot overwrite an existing mode or routine.
