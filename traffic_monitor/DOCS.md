# Traffic Monitor

Monitor drive time and live traffic conditions for routes you define, and pick which
of several suggested routes you actually drive.

## Getting started

1. Get a free [TomTom Developer](https://developer.tomtom.com/) API key. No credit
   card is required for the free tier (20,000 requests/month).
2. Open this add-on's **Configuration** tab and fill in **API Key**.
3. Make sure an MQTT broker is running (the **Mosquitto broker** add-on works) and
   the MQTT integration is set up in Home Assistant. Traffic Monitor discovers it
   automatically and does not need separate MQTT settings.
4. Start the add-on and open **Traffic Monitor** from the sidebar.
5. Click **+ Add Route**, fill in a name and your origin/destination addresses,
   click **Preview route** to see alternatives on the map, click one to pick it
   (or leave the fastest one selected), then **Save route**. Within a minute or
   so you'll see a new device (named after your route) with 7 sensors under
   **Settings &rarr; Devices & Services &rarr; MQTT**.

The `/api/routes` API below still works directly if you'd rather script it.

See the project [ROADMAP](https://github.com/wrcrooks/HA-Traffic-Monitor/blob/main/ROADMAP.md)
for what's coming next -- notably, picking a non-default alternative in the UI
doesn't yet make that specific route "stick" through changing traffic
conditions; that's route pinning, arriving in M5.

## Configuration options

| Option | Description |
|---|---|
| `api_key` | Your TomTom API key. |
| `unit_system` | `metric` or `imperial`. Controls the units shown for distance. |
| `log_level` | Add-on log verbosity: `trace`, `debug`, `info`, `notice`, `warning`, `error`, `fatal`. |
| `mqtt_host` / `mqtt_port` / `mqtt_username` / `mqtt_password` | Optional. Only needed if your MQTT broker isn't discoverable via the Supervisor's `mqtt` service. |
| `route_name` / `route_origin` / `route_destination` / `route_avoid_tolls` / `route_poll_interval_minutes` | Legacy: only used once, as a one-time migration seed if upgrading from v0.2 with routes.json still empty. Leave blank otherwise -- manage routes via the API. |

## Routes API

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/routes` | List all routes. |
| `POST` | `/api/routes` | Create a route. Body: `name`, `origin_address`, `destination_address`, `avoid_tolls`, `poll_interval_minutes` (1-1440), `schedule` (`{"days": [0-6, Mon=0], "windows": [{"start": "HH:MM", "end": "HH:MM"}]}`, omit for "always active"), `enabled`. |
| `GET` / `PUT` / `DELETE` | `/api/routes/{id}` | Fetch, replace, or remove a single route. Deleting removes its entities from HA immediately. |
| `POST` | `/api/routes/preview` | Geocode + calculate a route (with alternatives and full geometry) without saving it. Spends API budget like a real poll. |
| `GET` | `/api/routes/status` / `/api/routes/{id}/status` | Last-published live state for one or all routes -- what the UI's route list reads. |
| `GET` | `/api/usage` | Current TomTom API budget: `used_30d`, `remaining`, `monthly_limit`, `usage_ratio`, `warning`, `exhausted`. |

## Entities

Everything is created automatically through MQTT Discovery -- no YAML. Entity IDs are
derived from the route's name, so a route called "My Commute" produces
`sensor.my_commute_duration`, `button.my_commute_refresh`, and so on. Rename any of
them from the HA UI as usual.

### Per route (one device per route)

| Entity | Type | What it's for |
|---|---|---|
| Duration | `sensor` (min) | Current drive time with live traffic |
| Typical Duration | `sensor` (min) | Free-flow baseline |
| Delay | `sensor` (min) | Duration minus typical -- **the one most automations should use** |
| Incident Delay | `sensor` (min) | TomTom's incident-relative delay; usually 0 outside accidents/closures |
| Distance | `sensor` (km/mi) | Follows the `unit_system` option |
| ETA | `sensor` (timestamp) | Arrival time if you left now |
| Traffic Level | `sensor` (enum) | `free_flow` / `light` / `moderate` / `heavy` |
| In Active Window | `binary_sensor` | On while the route is inside its configured schedule |
| Stale | `binary_sensor` (problem, diagnostic) | On when the shown values didn't come from the latest poll (outside window, failed poll, budget exhausted, or polling switched off) |
| Refresh | `button` | Poll right now, even outside the active window. Ignored within 60 s of the previous poll so a looping automation can't drain your API budget |
| Polling | `switch` (config) | Enable/disable polling for the route -- the same setting as the UI's toggle |

The Duration sensor also carries `route_name`, `origin`, `destination`, `avoid_tolls`,
`last_updated`, `stale`, and `in_active_window` as attributes.

### Add-on wide ("Traffic Monitor" device)

| Entity | Type |
|---|---|
| API Requests Used (30d) | `sensor` (diagnostic) |
| API Requests Remaining | `sensor` (diagnostic) |
| API Budget Warning | `binary_sensor` (problem) -- on at 80% of the monthly limit |

All entities go `unavailable` if the add-on stops.

### Automation examples

Warn me before I leave if the commute is bad:

```yaml
automation:
  - alias: "Commute delay warning"
    triggers:
      - trigger: numeric_state
        entity_id: sensor.my_commute_delay
        above: 10
    conditions:
      - condition: state
        entity_id: binary_sensor.my_commute_in_active_window
        state: "on"
      - condition: state
        entity_id: binary_sensor.my_commute_stale
        state: "off"
    actions:
      - action: notify.mobile_app_phone
        data:
          message: >
            Commute is {{ states('sensor.my_commute_duration') }} min
            ({{ states('sensor.my_commute_delay') }} min of delay).
```

Get a fresh number the moment you walk out the door, and only poll on workdays:

```yaml
automation:
  - alias: "Refresh commute on leaving home"
    triggers:
      - trigger: state
        entity_id: person.me
        from: home
    actions:
      - action: button.press
        target:
          entity_id: button.my_commute_refresh

  - alias: "Pause commute polling on holidays"
    triggers:
      - trigger: state
        entity_id: calendar.holidays
    actions:
      - action: >
          switch.turn_{{ 'off' if is_state('calendar.holidays', 'on') else 'on' }}
        target:
          entity_id: switch.my_commute_polling
```

## API usage

The free TomTom tier allows 20,000 requests/month. Traffic Monitor tracks usage
internally on a rolling 30-day basis (`GET /api/usage`) and will stop polling before
exceeding your budget. Give a route a `schedule` with specific active windows (e.g.
weekday rush hours only) to make many routes fit comfortably inside the free tier --
see the ROADMAP for the numbers behind this.

## Support

This add-on is under active development. Please file issues on
[GitHub](https://github.com/wrcrooks/HA-Traffic-Monitor/issues).
