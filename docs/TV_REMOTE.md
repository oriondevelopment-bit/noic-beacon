# Samsung TV remote (local LAN)

NOIC Beacon can control a **2018+ Samsung Tizen Smart TV** on the same Wi-Fi
(Starlink, home router, etc.) with no hub and no cloud. Commands go from the
Echo Spot (or the phone UI on `:8742`) straight to the TV’s local WebSocket
remote API. Commercial video is **not** streamed on the Spot.

This is **LOCAL ONLY**. Pairing tokens, IPs, and MACs stay on the device in
`config.yaml` (gitignored). Never commit them.

## What you need

- Samsung Smart TV, 2018 or newer (Tizen), on the same LAN as the Spot
- On the TV: **Settings → General → External Device Manager → Device Connect Manager**
  - **Access Notification**: On
  - **Device List**: the Spot / phone will show as **NOIC Beacon**
- Optional for Power On: **Settings → General → Network → Expert Settings →
  Power On with Mobile** (Wake-on-LAN over Wi-Fi)

Older sets that only speak `ws://:8001` (no token) still work: set
`tv.use_tls: false` and `tv.port: 8001`.

## Pair once

1. Turn the TV **on**.
2. On your phone (same Wi-Fi): open `http://grok-spot.local:8742/`
   (also `http://noic-beacon.local:8742/`).
3. **TV Remote → Scan for TV**. Tap your TV in the list (no IP address needed).
4. Tap **Pair**. Look at the TV and press **Allow** on the remote.
5. Beacon stores the pairing token locally. Later commands do not re-prompt.

Manual IP/MAC entry is tucked under **Advanced: enter TV IP manually**.

You can also set `tv:` in `config.yaml` (leave `token` empty until Pair fills it):

```yaml
tv:
  enabled: false          # flips on after a successful save/pair
  ip: ""
  mac: ""
  port: 8002
  use_tls: true
  token: ""
  name: NOIC Beacon
  tv_playa_url: ""        # optional local TV Playa REST; leave empty
```

## Voice (`Beacon`)

After wake word:

- “Turn on the TV” / “Turn off the TV”
- “Mute the TV” / “Turn the volume up 5” / “Lower the volume”
- “Pause” / “Play” / “Go home” / “Switch input” / “Go back”
- “Open YouTube on the TV” / “Open Plex”
- “Search YouTube for lo-fi beats” / “Type cats on the TV”
- “Find my Samsung TV”

Tools: `tv_power`, `tv_volume`, `tv_remote`, `tv_launch_app`, `tv_type_text`,
`tv_search`, `tv_discover`.
`tv_playa_query` is registered **only** when `tv.tv_playa_url` is set.

Text entry uses the paired WebSocket (`SendInputString` + `SendInputEnd`, then
`KEY_ENTER` when submitting). YouTube search tries a REST/WebSocket `metaTag`
deep-link first, then launch + type. Do **not** spell queries with the D-pad.

## Phone UI and REST (`:8742`)

Tap controls: Scan for TV / Pair, Power, Vol− / Mute / Vol+, Play / Pause,
D-pad, Home / Back / Source, and app buttons (YouTube, Netflix, Prime, Plex,
Disney+, Spotify). Apps launch **on the TV**, not on the Spot.

| Method | Path | Body |
| --- | --- | --- |
| GET | `/api/tv/status` | — |
| POST | `/api/tv/discover` | `{}` |
| POST | `/api/tv/config` | `{ip, mac, port, enabled}` |
| POST | `/api/tv/pair` | `{}` |
| POST | `/api/tv/power` | `{action: "on"\|"off"\|"toggle"}` |
| POST | `/api/tv/key` | `{key: "KEY_VOLUP", count: 1}` |
| POST | `/api/tv/app` | `{app: "youtube"}` |

`GET /status` and `GET /api/status` include a `tv` summary (**no token value**).

## Echo Spot (480×480)

**Settings → title (More) → TV** — large pills for Power, Vol− / Mute / Vol+,
Play/Pause, and Home. Same layout language as **More → SCREEN**.

## How it talks to the TV

1. **Discovery:** SSDP `urn:samsung.com:device:RemoteControlReceiver:1` (and
   `ssdp:all` filtered for Samsung), then `GET http://<ip>:8001/api/v2/` for
   name, model, MAC, `TokenAuthSupport`.
2. **Transport:** `wss://<ip>:8002/api/v2/channels/samsung.remote.control?name=<base64("NOIC Beacon")>&token=…`
   with TLS verification relaxed for the TV’s self-signed LAN cert. Fallback:
   `ws://<ip>:8001/...` when `use_tls` is false.
3. **Power on:** UDP Wake-on-LAN magic packet to port 9. **Power off / toggle:**
   `KEY_POWER`.
4. **Apps:** `POST http://<ip>:8001/api/v2/applications/<app_id>` (WebSocket
   `ed.apps.launch` fallback). YouTube search may include a `metaTag`.
5. **Text:** WebSocket `ms.remote.control` `SendInputString` (UTF-8 as standard
   base64 in `Cmd`) then `SendInputEnd`.

Connect/send timeouts are ~2–3 seconds so the audio path (`hw:0,22` / `hw:0,23`)
is never blocked. Pairing waits longer so you can tap Allow. Missing, off, or
unreachable TVs return a clear error and do not crash the daemon.

Public IPs are refused. This module never calls xAI for video.

## Optional TV Playa hook

If you run **TV Playa**’s local REST backend later, set `tv.tv_playa_url` to a
LAN URL (for example `http://192.168.x.x:8787`). Beacon will POST Watch Memory /
profiles / Anti-Flip Rescue queries there. Leave it empty and the hook stays
inactive — no double AI billing, no streaming on Beacon.
