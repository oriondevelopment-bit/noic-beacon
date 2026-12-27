# Smart home / IoT

NOIC Beacon can control lights, plugs, thermostats, locks, and sensors.

There are two paths:

1. **Local Starlink / home Wi-Fi (no hub)** — SmartLife / Tuya bulbs and a
   Matter thermostat (including a Google Nest `Thermostat-1.4`). This is the
   path described below.
2. **Home Assistant / MQTT** — optional hub if you already run one.

Settings → title tap → **HA ON/OFF** is the master switch for the HA/MQTT path.
Local Tuya + Matter stay available through **More → HOME**, the phone UI, and
the `control_lights` / `control_thermostat` voice tools.

This is **LOCAL ONLY**. IPs, Tuya local keys, and Matter node ids stay on the
device in `config.yaml` (gitignored). Never commit them.

## SmartLife / Tuya Wi-Fi lights (no hub)

Bulbs on the same Wi-Fi speak Tuya protocol **v3.3 / v3.4 / v3.5** directly.
Install the optional extra once:

```bash
pip install 'grok-spot[iot]'     # tinytuya + MQTT
```

### Get a local key (once)

1. Put the bulb on your Wi-Fi with the SmartLife / Tuya app as usual.
2. On a computer on that LAN: `python -m tinytuya wizard`
3. Copy **device id**, **local key**, and **IP**. These never leave your home.

### Add the bulb

Phone UI (`http://grok-spot.local:8742/` or `http://noic-beacon.local:8742/`):

1. **Smart Home → Scan LAN** (finds IP + device id).
2. Paste the **local key**.
3. **Add SmartLife Light**.

Or in `config.yaml` (placeholders only — use your own values locally):

```yaml
smart_home:
  lights:
    - id: living-room
      name: Living Room Light
      room: Living Room
      ip: 192.168.1.50
      device_id: ""          # from tinytuya wizard
      local_key: ""          # from tinytuya wizard — never commit
      version: "3.3"
      supports_color: true
      supports_temp: true
```

Voice after wake word:

- “Turn on the living room light”
- “Turn off all the lights”
- “Set the kitchen light to 40 percent”
- “Make the lights warm” / “Set the light to blue”

Tools: `control_lights` with action `on` | `off` | `brightness` | `color` |
`temp` | `status`. Target a light name, a room, or `all`.

## Matter thermostat (Nest Thermostat-1.4, no SDM fee)

Beacon talks **Matter cluster `0x0201`** on the LAN. It does **not** use the
paid Google Smart Device Management developer API.

You need a local [python-matter-server](https://github.com/home-assistant-libs/python-matter-server)
(Home Assistant’s Matter add-on provides this on `ws://127.0.0.1:5580/ws`).
Optional fallback: a `chip-tool` binary (`smart_home.thermostat.backend: chip_tool`).

### Pair a Google Nest thermostat

1. In the **Google Home** app, open the Nest thermostat.
2. **Device settings → Linked Matter apps & services**.
3. Create a pairing code (11 digits, or an `MT:…` QR payload).
4. On your phone (same Wi-Fi): open `http://grok-spot.local:8742/`.
5. **Smart Home → Matter pairing code → Pair Matter**.

Beacon commissions the thermostat to `python-matter-server` and stores the
Matter `node_id` locally. After that, temperature and mode stay on your LAN.

```yaml
smart_home:
  thermostat:
    enabled: false
    name: Thermostat
    backend: matter_server
    matter_server_url: ws://127.0.0.1:5580/ws
    node_id: null
    endpoint_id: 1
    unit: F
    min_temp_f: 50          # safety floor
    max_temp_f: 85          # safety ceiling
    chip_tool: ""
```

Setpoints are **always clamped** to `min_temp_f`–`max_temp_f`.

Voice:

- “What’s the thermostat at?”
- “Set the thermostat to 72”
- “Set heat to 68”
- “Turn the thermostat to cool” / “auto” / “off” / “eco”

Tools: `control_thermostat` with action `status` | `set_temp` | `set_mode`.

## Phone UI and REST (`:8742`)

| Method | Path | Body |
| --- | --- | --- |
| GET | `/api/smarthome/status` | — |
| GET | `/api/smarthome/lights` | — |
| POST | `/api/smarthome/lights` | `{name, room, ip, device_id, local_key, version}` |
| DELETE | `/api/smarthome/lights/<light_id>` | — |
| POST | `/api/smarthome/lights/scan` | `{}` |
| POST | `/api/smarthome/lights/control` | `{action, target, value}` |
| GET | `/api/smarthome/thermostat` | — |
| POST | `/api/smarthome/thermostat/config` | `{enabled, unit, min_temp_f, …}` |
| POST | `/api/smarthome/thermostat/pair` | `{pairing_code}` |
| POST | `/api/smarthome/thermostat/control` | `{action, temperature, mode, unit}` |

`GET /status` and `GET /api/status` include a `smart_home` summary (**no local keys**).

## Echo Spot (480×480)

**Settings → title (More) → HOME** — toggle all lights, thermostat **− / +**,
and Heat / Cool / Auto / Off. Same layout language as **More → TV**.

## Home Assistant (optional hub)

Set both, never commit them:

```bash
HA_URL=http://homeassistant.local:8123
HA_TOKEN=your-long-lived-access-token
```

Existing tools stay: `ha_get_state`, `ha_call_service`, `ha_list_entities`.

Unified HA/MQTT tools:

- `smarthome_list(kind?)` — `light` | `plug` | `thermostat` | `lock` | `sensor`
- `smarthome_get(device_id)`
- `smarthome_set(device_id, action, data?)` — `on` / `off` / `toggle` / `lock` /
  `unlock` / `set_temperature`

## MQTT (local LAN)

Optional extra: `pip install 'grok-spot[iot]'`

```yaml
smarthome:
  mqtt:
    enabled: true
    host: 192.168.1.10
    port: 1883
    topic_prefix: grok-spot
```

Username / password from `MQTT_USERNAME` / `MQTT_PASSWORD` only.

## Matter via Home Assistant

Devices already joined to Home Assistant are listed with `source=matter` when
the entity looks like a Matter device. Direct commissioning of those HA-joined
devices is still HA’s job; Nest pairing above uses `python-matter-server`
instead of Google’s cloud SDM API.

## LAN discovery

Best-effort SSDP M-SEARCH plus optional mDNS types (`_home-assistant._tcp`,
`_hap._tcp`, `_matter._tcp`, `_mqtt._tcp`, `_noic-mesh._tcp`). Discovery is
read-only; HA/MQTT control still goes through that hub. Tuya scan is a separate
UDP helper (`POST /api/smarthome/lights/scan`).

Samsung TVs are a separate local-LAN remote (not HA). See [`TV_REMOTE.md`](TV_REMOTE.md).
