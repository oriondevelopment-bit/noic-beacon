# Smart home / IoT

NOIC Beacon can control lights, plugs, thermostats, locks, and sensors.

There are two paths:

1. **Local Starlink / home Wi-Fi (no hub)** — SmartLife / Tuya bulbs and a
   Matter thermostat (including a Google Nest `Thermostat-1.4`). This is the
   path described below. **Homeowners never type an IP address.**
2. **Home Assistant / MQTT** — optional hub if you already run one.

Settings → title tap → **HA ON/OFF** is the master switch for the HA/MQTT path.
Local Tuya + Matter stay available through **More → HOME**, the phone UI, and
the `control_lights` / `control_thermostat` voice tools.

This is **LOCAL ONLY**. Tuya local keys and Matter node ids stay on the
device in `config.yaml` (gitignored, `chmod 600`). Never commit them.

## LAN-only IoT discovery firewall (why this is safe)

Beacon’s default INPUT policy stays **DROP**. Discovery still needs a few
**UDP** ports so bulbs, TVs, and Matter devices can find the Spot on home
Wi-Fi. The helper `os/firewall/allow-lan-iot-discovery.sh` (also
`scripts/allow-lan-iot-discovery.sh`) inserts those rules **only for
RFC-1918 private LAN sources**, before any final DROP:

| UDP port | What uses it |
| --- | --- |
| 1900 | SSDP (Samsung TV scan) |
| 5353 | mDNS / Matter |
| 6666, 6667, 7000 | Tuya / SmartLife local broadcast |

Allowed sources: `192.168.0.0/16`, `10.0.0.0/8`, `172.16.0.0/12`.

That is safe because:

- A packet from the public internet is not an RFC-1918 source, so it never matches.
- **No TCP ports are opened.** SSH stays off. Companion TCP 8742/8743 is a
  separate, existing LAN allow — this helper does not touch it.
- The INPUT **policy is never changed**. Rules are inserted before DROP.
- Kernels without `xt_multiport` fall back to one rule per port.

Boot hooks (`hardware/echo-spot/rc.local` and
`os/overlay/etc/local.d/grok-spot-lan-iot.start`) apply the helper
idempotently. The nftables plan in `os/firewall/grok-spot-firewall.sh`
lists the same UDP ports.

```sh
sh os/firewall/allow-lan-iot-discovery.sh --dry-run
sudo sh os/firewall/allow-lan-iot-discovery.sh --apply
```

## SmartLife / Tuya Wi-Fi lights (no hub, no IP typing)

Bulbs on the same Wi-Fi speak Tuya protocol **v3.3 / v3.4 / v3.5** directly.
Install the optional extra once:

```bash
pip install 'grok-spot[iot]'     # tinytuya + MQTT
```

### Phone UI (`:8742`) — 1-tap scan

1. Open `http://grok-spot.local:8742/` (or `http://noic-beacon.local:8742/`).
2. **Smart Home → Scan Wi-Fi.** Beacon finds bulbs on your home Wi-Fi.
   Each bulb is a card with a room/name box and **Add**. IP and Device ID
   are filled in under the hood — you never type `192.168.x.x`.
3. Import local keys **once** (pick one):
   - Drop a `devices.json` file from a previous tinytuya export, **or**
   - Tap **Or paste SmartLife credentials once**, paste Access ID + Access
     Secret, tap **Fetch local keys**. Beacon calls `tinytuya.Cloud` once,
     writes local keys to `config.yaml` (`chmod 600`), and **discards the
     cloud login**. It is never saved to disk.
4. After that, every on/off/dim/color command is **100% LOCAL ONLY**.

Advanced: expand **Advanced: manual light entry** only if you already have
an IP, Device ID, and local key. Non-technical setup never needs that panel.

REST:

| Method | Path | Body |
| --- | --- | --- |
| GET or POST | `/api/smarthome/lights/scan` | optional `{timeout}` |
| POST | `/api/smarthome/lights/import-json` | tinytuya `devices.json` array, `{devices:[…]}`, or one object |
| POST | `/api/smarthome/lights/cloud-import` | `{api_key, api_secret, api_region?}` — used once, never persisted |

Responses **never** include local keys or cloud secrets.

Or in `config.yaml` (placeholders only — use your own values locally):

```yaml
smart_home:
  lights:
    - id: living-room
      name: Living Room Light
      room: Living Room
      ip: 192.168.1.50
      device_id: ""          # filled by Scan Wi-Fi
      local_key: ""          # filled by import-json / cloud-import — never commit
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

## Matter thermostat (Nest Thermostat-1.4, no SDM fee, no IP)

Beacon talks **Matter cluster `0x0201`** on the LAN. It does **not** use the
paid Google Smart Device Management developer API. **No IP address is ever
needed** for a Matter thermostat.

The Matter server stays on loopback **`127.0.0.1:5580`** (never LAN, never
WAN). Phone UI status is plain English (“Ready to pair”, “Local Matter
bridge not installed yet — tap Start local Matter bridge”) — never a raw
`ConnectionRefusedError` or `ws://127.0.0.1:5580/ws` string.

### Pair a Google Nest thermostat (3 steps, on the phone UI)

1. Open the **Google Home** app → tap your **Thermostat** → **Settings**
   (gear) → **Linked Matter apps & services** → **Link apps & services**.
2. Copy the **11-digit pairing code**.
3. Paste it on `http://grok-spot.local:8742/` and tap **Pair Thermostat**.

If the local bridge is not running, tap **Start local Matter bridge**
(`POST /api/smarthome/thermostat/start-bridge`). Beacon looks for a
`matter-server` binary and starts it with
`--listen-address 127.0.0.1 --port 5580` only.

Optional fallback: a `chip-tool` binary (`smart_home.thermostat.backend: chip_tool`).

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
| GET or POST | `/api/smarthome/lights/scan` | `{}` |
| POST | `/api/smarthome/lights/import-json` | tinytuya devices.json |
| POST | `/api/smarthome/lights/cloud-import` | `{api_key, api_secret, api_region?}` |
| POST | `/api/smarthome/lights/control` | `{action, target, value}` |
| GET | `/api/smarthome/thermostat` | — |
| POST | `/api/smarthome/thermostat/config` | `{enabled, unit, min_temp_f, …}` |
| POST | `/api/smarthome/thermostat/pair` | `{pairing_code}` |
| POST | `/api/smarthome/thermostat/start-bridge` | `{}` |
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
UDP helper (`GET`/`POST /api/smarthome/lights/scan`).

Samsung TVs are a separate local-LAN remote (not HA). See [`TV_REMOTE.md`](TV_REMOTE.md).
**Scan for TV** is the homeowner action; manual IP entry is under
**Advanced: enter TV IP manually**.
