# NOIC Survival Mobile App ↔ NOIC Beacon

Developer contract for the **NOIC Survival** iOS and Android app talking to a
**NOIC Beacon** on the LAN (and off-LAN through an encrypted relay). The machine
schema is [`schemas/beacon-mobile-v1.json`](../schemas/beacon-mobile-v1.json)
(JSON Schema Draft 2020-12, `schemaVersion: "1.0"`).

This public repository is MIT and **does not** include proprietary
`crates/noic-core`. Examples below use placeholders only — never real names,
IPs, MACs, keys, or secrets.

| Port | Role |
| --- | --- |
| **8742** | Companion HTTP. `GET /api/capabilities`, `GET /api/mesh/status`, QR JSON at `GET /api/pair`. |
| **8743** | Companion WebSocket. Signed cmd frames, live `event` diffs, WebRTC signaling, E2E envelopes. |
| Relay | `nooneiscoming.us` — forwards **opaque ciphertext** only. |

LAN first. If `ws://<lanHost>:8743` fails, the phone opens an identical E2E
envelope stream through the relay. Inner JSON is the same on both paths.

## Hardware notes (Echo Spot `VN94DQ` / TECHO5 v1)

Refurbished 1st-gen Amazon Echo Spot (`VN94DQ`, MediaTek MT8163) running
**TECHO5 v1**:

| Module | TECHO5 v1 |
| --- | --- |
| `live_listen` | **true** — 4-mic array (`hw:0,22`) |
| `intercom` | **true** — LAN Drop In + WebRTC |
| `camera` | **false** until the Phase 2 MediaTek ISP/V4L2 bridge lands |

`GET /api/capabilities` reports `hardwareModel: "VN94DQ"` and
`modules.camera.phase: "phase2_isp"` on that image. Desktop / generic hosts
report `hardwareModel: "generic"` and still expose `live_listen` / `intercom`
against the local mic and speaker.

## Pairing (QR + 8-char code)

The Beacon screen shows a QR code **and** an 8-character Crockford-ish token
(alphabet `ABCDEFGHJKMNPQRSTUVWXYZ23456789`, no `0/O/1/I/L`).

```json
{
  "beaconId": "beacon-demo-0001",
  "pubKey": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
  "keyType": "x25519",
  "lanHost": "noic-beacon.local",
  "httpPort": 8742,
  "wsPort": 8743,
  "pairToken": "AB3DEFGH",
  "relayHost": "nooneiscoming.us",
  "schemaVersion": "1.0"
}
```

`pubKey` is the Beacon’s X25519 identity (placeholder above is 32 zero bytes).
`GET /api/pair` returns the live payload.

### Handshake and owner-key pinning

1. Phone scans the QR **or** types the 8-char `pairToken`.
2. Phone connects `ws://noic-beacon.local:8743` (LAN first).
3. Phone sends a `pair` handshake with its **Ed25519** owner public key:

```json
{
  "type": "pair",
  "id": "pair-001",
  "pairToken": "AB3DEFGH",
  "ownerPubKey": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
  "keyType": "ed25519",
  "ts": 1766800000000,
  "beaconId": "beacon-demo-0001"
}
```

4. Beacon replies `{ "ok": true, "state": { "awaitingPhysicalConfirm": true } }`
   and waits. **A tap on the Beacon 480×480 screen** pins the owner key.
5. After the tap, `privacyState.ownerPaired` is `true`. The 8-char token
   rotates. All later cmd frames MUST carry an Ed25519 `sig` over canonical
   JSON `{action,id,module,params,ts}` (sorted keys, no extra whitespace).
6. **Revoke and re-pair also require a physical tap on the Beacon.** A phone
   on the relay cannot clear or replace the pinned key. Non-owner keys are
   rejected.

The optional 6-character installer code for a paid `noic-core` sidecar upgrade
is a **different** flow (`docs` / installer GUI). Do not mix the two tokens.

## Unified E2E envelope (LAN + relay)

Inner JSON (cmd / response / event / WebRTC) is sealed with **X25519** plus
**ChaCha20-Poly1305** or **AES-256-GCM**. The relay is only allowed to see
`ek`, `nonce`, and `ct`.

```json
{
  "v": 1,
  "kem": "X25519",
  "aead": "ChaCha20-Poly1305",
  "ek": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
  "nonce": "AAAAAAAAAAAAAAAA",
  "ct": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
  "aad": "YmVhY29uLWRlbW8tMDAwMXxsYW4=",
  "transport": "lan",
  "beaconId": "beacon-demo-0001"
}
```

`aad` SHOULD bind `beaconId|transport` (`lan` or `relay`). HKDF info label is
`noic-beacon/mobile/x25519`.

## Signed WebSocket frames (`:8743`)

**Request**

```json
{
  "id": "cmd-0001",
  "module": "display",
  "action": "get",
  "params": {},
  "ts": 1766800000000,
  "sig": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=="
}
```

`ts` is Unix epoch **milliseconds**. Frames older than **120 seconds** are
rejected. `sig` is Base64 Ed25519 over the canonical JSON of
`{id, module, action, params, ts}` (the `sig` field is excluded).

**Response**

```json
{
  "id": "cmd-0001",
  "ok": true,
  "state": { "brightness_pct": 78, "persona": "snarky" },
  "error": null
}
```

On failure `ok` is `false`, `error` is a string
(`unauthorized: owner signature rejected (non-owner key)`,
`timestamp expired`, `unknown module '…'`, …), and `state` may still carry a
safe snapshot.

**Live state diffs**

```json
{
  "type": "event",
  "topic": "mesh.status",
  "payload": {
    "nodeId": "beacon-demo-0001",
    "peerCount": 0,
    "radio": "wifi",
    "transports": ["wifi"],
    "uptimeSeconds": 12,
    "relayMode": "lan",
    "sidecarConnected": false
  },
  "ts": 1766800000000
}
```

Topics are `<module>.<noun>` (`display.brightness`, `intercom.session`,
`privacy.banner`, `mesh.status`).

## Capabilities — `GET /api/capabilities`

```json
{
  "schemaVersion": "1.0",
  "firmwareVersion": "0.4.0 / TECHO5 v1",
  "hardwareModel": "VN94DQ",
  "httpPort": 8742,
  "wsPort": 8743,
  "relayHost": "nooneiscoming.us",
  "modules": {
    "intercom": {
      "enabled": true,
      "version": "1.0",
      "dropIn": true,
      "webrtc": true,
      "privacyBanner": "INTERCOM"
    },
    "live_listen": {
      "enabled": true,
      "version": "1.0",
      "webrtc": true,
      "micArray": true,
      "privacyBanner": "LIVE LISTEN"
    },
    "camera": {
      "enabled": false,
      "version": "1.0",
      "available": false,
      "webrtc": false,
      "privacyBanner": "REMOTE VIEW",
      "hardware": "MediaTek ISP/V4L2",
      "phase": "phase2_isp",
      "notes": "Echo Spot VN94DQ TECHO5 v1 exposes live_listen=true and intercom=true. camera is false until the Phase 2 MediaTek ISP/V4L2 bridge is added."
    },
    "mesh": {
      "enabled": false,
      "version": "1.0",
      "sidecar": false,
      "transports": ["wifi"]
    },
    "people_voices": {
      "enabled": true,
      "version": "1.0",
      "peopleCount": 0,
      "speakerId": true,
      "onDeviceOnly": true
    },
    "samsung_tv": {
      "enabled": true,
      "version": "1.0",
      "configured": false,
      "tokenPresent": false,
      "lanOnly": true
    },
    "smartlife_lights": {
      "enabled": true,
      "version": "1.0",
      "lightCount": 0,
      "protocol": "tuya-lan",
      "lanOnly": true
    },
    "matter_nest": {
      "enabled": false,
      "version": "1.0",
      "configured": false,
      "cluster": "0x0201",
      "lanOnly": true
    },
    "display": {
      "enabled": true,
      "version": "1.0",
      "width": 480,
      "height": 480,
      "circular": true,
      "brightnessPct": 78
    },
    "ota": {
      "enabled": true,
      "version": "1.0",
      "pullOnly": true,
      "inboundPorts": false,
      "autoUpdate": true,
      "signed": true
    },
    "reminders": {
      "enabled": true,
      "version": "1.0",
      "localPersistence": true,
      "spoken": true,
      "onScreenCard": true,
      "hardwareRefresh": true
    },
    "find_device": {
      "enabled": true,
      "version": "1.0",
      "deviceCount": 0,
      "methods": ["webhook", "ntfy", "pushover", "ring_webhook"],
      "noApplePassword": true
    },
    "checkin": {
      "enabled": true,
      "version": "1.0",
      "dnd": false,
      "callerVideo": true,
      "beaconCameraAvailable": false,
      "twoWayAudio": true,
      "privacyBanner": "FAMILY CALL",
      "notes": "Echo Spot VN94DQ TECHO5 v1 exposes live_listen=true and intercom=true. camera is false until the Phase 2 MediaTek ISP/V4L2 bridge is added."
    }
  },
  "privacyState": {
    "banner": null,
    "activeSessions": [],
    "ownerPaired": false
  }
}
```

`privacyState.banner` is `null`, `"REMOTE VIEW"`, `"LIVE LISTEN"`, or
`"INTERCOM"`. Beacon paints that banner on the 480×480 face **before** the
mic or camera opens. The phone cannot hide it.

## Mesh sidecar — `GET /api/mesh/status` and `mesh.*`

```json
{
  "nodeId": "beacon-demo-0001",
  "peerCount": 0,
  "radio": "wifi",
  "transports": ["wifi"],
  "uptimeSeconds": 42,
  "relayMode": "lan",
  "sidecarConnected": false
}
```

`sidecarConnected` stays `false` in this repo: the proprietary mesh sidecar is
not shipped here. `relayMode` is `lan`, `relay`, or `offline`.

---

## WebRTC (`intercom` / `live_listen` / `camera`)

SDP offer/answer and ICE candidates ride **inside** the E2E-encrypted control
channel as `params.signal` on `start` / `offer` / `answer` / `signal` actions.

```json
{
  "id": "rtc-1",
  "module": "intercom",
  "action": "offer",
  "params": {
    "sessionId": "sess-1",
    "signal": {
      "sessionId": "sess-1",
      "media": "intercom",
      "kind": "offer",
      "sdpType": "offer",
      "sdp": "v=0\\r\\no=- 0 0 IN IP4 127.0.0.1\\r\\ns=-\\r\\nt=0 0\\r\\n"
    }
  },
  "ts": 1766800000000,
  "sig": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=="
}
```

ICE:

```json
{
  "kind": "ice",
  "media": "live_listen",
  "sessionId": "sess-2",
  "candidate": {
    "candidate": "candidate:0 1 UDP 2122252543 127.0.0.1 9 typ host",
    "sdpMid": "0",
    "sdpMLineIndex": 0
  }
}
```

Rules the firmware enforces:

1. Owner signature (or pinned key) is valid. Any other key → reject.
2. Privacy banner is on screen (`INTERCOM` / `LIVE LISTEN` / `REMOTE VIEW`)
   **before** the mic or camera pipeline starts.
3. `camera` on VN94DQ TECHO5 v1 returns
   `ok: false` with the Phase 2 note and never opens a sensor.

---

## Module request / response examples

Every example is a **request** `{ id, module, action, params, ts, sig }` and
the matching **response** `{ id, ok, state, error }`. Signatures are
placeholders.

### `display`

**get**

```json
{"id":"d1","module":"display","action":"get","params":{},"ts":1766800000000,"sig":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=="}
```

```json
{"id":"d1","ok":true,"state":{"brightness":200,"brightness_pct":78,"persona":"snarky","voice":"Ara","language":"English","muted":false,"volume_pct":60},"error":null}
```

**set_brightness** — `params.brightness` (25–255) or `params.brightness_pct` (10–100)

```json
{"id":"d2","module":"display","action":"set_brightness","params":{"brightness_pct":40},"ts":1766800000000,"sig":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=="}
```

**set_persona / set_voice / set_language / set_mute / set_volume**

```json
{"id":"d3","module":"display","action":"set_persona","params":{"persona":"jarvis"},"ts":1766800000000,"sig":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=="}
```

### `samsung_tv`

LAN-only. Pairing tokens never leave the device and are never in `state`.

| action | params | notes |
| --- | --- | --- |
| `status` | `{}` | reachability, power; `tokenPresent` boolean only |
| `discover` | `{}` | SSDP on the LAN |
| `power` | `{ "action": "toggle" }` | `on` / `off` / `toggle` |
| `key` | `{ "key": "KEY_MUTE", "count": 1 }` | Tizen key names |
| `app` | `{ "app": "YouTube" }` | launch by name |
| `pair` | `{}` | TV shows Allow; owner taps the TV |

```json
{"id":"tv1","module":"samsung_tv","action":"power","params":{"action":"toggle"},"ts":1766800000000,"sig":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=="}
```

```json
{"id":"tv1","ok":true,"state":{"ok":true,"reachable":true,"power":"on","token_present":true},"error":null}
```

### `smartlife_lights`

Tuya LAN v3.3 / v3.4 / v3.5. `local_key` is never returned.

| action | params |
| --- | --- |
| `list` | `{}` |
| `status` | `{ "target": "all" }` |
| `on` / `off` | `{ "target": "living-room" }` |
| `brightness` | `{ "target": "all", "brightness": 40 }` |
| `color` | `{ "target": "living-room", "color": "blue" }` |
| `temp` | `{ "target": "all", "temp": "warm" }` |
| `scan` | `{ "timeout": 8 }` |

```json
{"id":"lt1","module":"smartlife_lights","action":"on","params":{"target":"Living Room Light"},"ts":1766800000000,"sig":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=="}
```

```json
{"id":"lt1","ok":true,"state":{"ok":true,"lights":[{"id":"living-room","name":"Living Room Light","on":true}]},"error":null}
```

Placeholder IP in local config only: `192.168.1.50`. Do not commit keys.

### `matter_nest`

Matter cluster `0x0201` (Nest `Thermostat-1.4` and other Matter stats). No
Google SDM developer fee.

| action | params |
| --- | --- |
| `status` | `{}` |
| `set_temperature` | `{ "temperature": 72, "unit": "F" }` |
| `set_mode` | `{ "mode": "heat" }` |

`mode`: `off` / `heat` / `cool` / `heat_cool` / `eco`. Setpoints clamp to
`min_temp_f`–`max_temp_f` (default 50–85 °F).

```json
{"id":"th1","module":"matter_nest","action":"set_temperature","params":{"temperature":72,"unit":"F"},"ts":1766800000000,"sig":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=="}
```

```json
{"id":"th1","ok":true,"state":{"ok":true,"current":70.0,"target":72.0,"mode":"heat","unit":"F"},"error":null}
```

### `ota`

Pull-only signed updates. `pullOnly` is always true; `inboundPorts` is always false.

| action | params |
| --- | --- |
| `status` | `{}` |
| `check` | `{ "apply": false }` |
| `apply` | `{}` |
| `config` | `{ "autoUpdate": true }` |

### `reminders`

Local JSON (chmod 600). Still fire when Wi-Fi is down.

| action | params |
| --- | --- |
| `list` | `{}` |
| `add` | `{ "text": "Time to take your pills.", "schedule_kind": "daily", "hour": 8 }` |
| `complete` | `{ "id": "…" }` |
| `snooze` | `{ "id": "…", "minutes": 12 }` |
| `delete` | `{ "id": "…" }` |

### `find_device`

No Apple passwords. Methods: `webhook`, `ntfy`, `pushover`, `ring_webhook`.

| action | params |
| --- | --- |
| `list` | `{}` |
| `ping` | `{ "device": "phone" }` |

### `checkin`

Caller → Beacon video always. Beacon → caller video only when `/dev/video*` exists.

| action | params |
| --- | --- |
| `status` | `{}` |
| `ring` | `{ "token": "…" }` |
| `answer` | `{}` |
| `end` | `{}` |
| `dnd` | `{ "dnd": true }` |

### `people_voices`

On-device folders + speaker embeddings. Raw enrollment audio is discarded.
Never send a household member’s legal name in issues or logs; examples use
generic given names already used in this repo (`Alex`, `Pat`).

| action | params |
| --- | --- |
| `list` | `{}` |
| `get` | `{ "slug": "alex" }` |
| `create` | `{ "name": "Alex" }` |
| `activate` | `{ "slug": "alex" }` |
| `enroll` | `{ "slug": "alex", "pcm16": "<base64>", "sample_rate": 16000 }` |
| `category` | `{ "slug": "alex", "category": "likes", "action": "add", "item": "espresso" }` |
| `forget_voiceprint` | `{ "slug": "alex" }` |

```json
{"id":"pv1","module":"people_voices","action":"list","params":{},"ts":1766800000000,"sig":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=="}
```

```json
{"id":"pv1","ok":true,"state":{"ok":true,"people":[],"people_count":0},"error":null}
```

### `mesh`

| action | params |
| --- | --- |
| `status` | `{}` — same body as `GET /api/mesh/status` |
| `query` | `{ "text": "status" }` — offline/mesh failover text |
| `set_enabled` | `{ "enabled": true }` — MESH ON (local-only failover) |

```json
{"id":"m1","module":"mesh","action":"status","params":{},"ts":1766800000000,"sig":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=="}
```

```json
{"id":"m1","ok":true,"state":{"nodeId":"beacon-demo-0001","peerCount":0,"radio":"wifi","transports":["wifi"],"uptimeSeconds":9,"relayMode":"lan","sidecarConnected":false},"error":null}
```

### `intercom`

| action | params |
| --- | --- |
| `status` | `{}` |
| `invite` | `{ "to_id": "<peer>" }` — LAN Drop In |
| `start` / `offer` / `answer` / `signal` | WebRTC `params.signal` |
| `stop` / `hangup` | `{ "sessionId": "sess-1" }` |

Starting a session sets `privacyState.banner` to `"INTERCOM"` **before** the
mic opens.

```json
{"id":"ic1","module":"intercom","action":"start","params":{"sessionId":"sess-1"},"ts":1766800000000,"sig":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=="}
```

```json
{"id":"ic1","ok":true,"state":{"ok":true,"banner":"INTERCOM","privacyBannerRequired":true,"session":{"id":"sess-1","kind":"intercom","banner":"INTERCOM"}},"error":null}
```

### `live_listen`

Same shape as intercom. Banner is `"LIVE LISTEN"`. Enabled on VN94DQ TECHO5 v1.

```json
{"id":"ll1","module":"live_listen","action":"start","params":{"sessionId":"listen-1"},"ts":1766800000000,"sig":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=="}
```

```json
{"id":"ll1","ok":true,"state":{"ok":true,"banner":"LIVE LISTEN","privacyBannerRequired":true},"error":null}
```

### `camera`

On TECHO5 v1 the router **refuses** before any sensor work:

```json
{"id":"cam1","module":"camera","action":"start","params":{"sessionId":"view-1"},"ts":1766800000000,"sig":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=="}
```

```json
{"id":"cam1","ok":false,"state":{"ok":false,"enabled":false,"available":false,"phase":"phase2_isp"},"error":"Echo Spot VN94DQ TECHO5 v1 exposes live_listen=true and intercom=true. camera is false until the Phase 2 MediaTek ISP/V4L2 bridge is added."}
```

When Phase 2 sets `hardware.camera_v4l2: true`, `start` behaves like
`live_listen` with banner `"REMOTE VIEW"`.

---

## Auth and error matrix

| Condition | `error` |
| --- | --- |
| Not yet paired | `unauthorized: owner is not paired` |
| Missing `sig` while paired | `unauthorized: owner signature required` |
| Wrong owner key | `unauthorized: owner signature rejected (non-owner key)` |
| `ts` skew > 120s | `timestamp expired` |
| Unknown `module` | `unknown module '…'` |
| Missing `id` / `action` / `params` / `ts` | `missing fields: …` |
| Camera on TECHO5 v1 | Phase 2 note (above) |

## Implementation map (this repo)

| Piece | Path |
| --- | --- |
| JSON Schema | `schemas/beacon-mobile-v1.json` |
| Router + HTTP | `src/grok_spot/mobile_api.py` (`MobileCommandRouter`, `MobileRuntime`) |
| HTTP mount | `src/grok_spot/webui.py` → companion `:8742` |
| WS mount | `src/grok_spot/companion.py` `:8743` |
| Tests | `tests/test_mobile_api.py` |
