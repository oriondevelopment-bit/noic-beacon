# Completeness report

What this pull request contains vs what still needs a physical Echo Spot or
Craig’s go-ahead before any flash.

## Complete in this repository

| Item | Status |
| --- | --- |
| 1. Branded OS overlay + stdlib 480×480 splash (NOIC Beacon / NOIC-Survival LLC) | **Implemented.** Overlay under `os/`, splash module, `rc.local` hook. Does not produce a flashable `.img` in CI. |
| 2. Guided installer Mac/Linux/Windows | **Implemented.** Zero-terminal GUI at `http://127.0.0.1:8760/` (`noic-beacon-installer`, `Install-NOIC-Beacon.command` / `.bat` / `install-noic-beacon.sh`). DIY waiver gate. Live USB probe. Hardcoded flash stages (LLM cannot invent commands). Offline + optional Grok coach on sanitized diagnostics. CLI `grok-spot-setup` remains. Dry-run by default. Refuses preloader/LK/TZ. Never commits secrets. |
| 3. In-device Settings | **Implemented.** Live page-main hitboxes unchanged (volume, mute, persona, voice, language, BACK). Title tap opens IoT / mesh / F-M-N / usage / companion. Persist still writes `config.yaml`. Personas `helpful` / `concise` / `pirate` added so hardware cycling matches packaged YAML. |
| 4. Smart home | **Implemented.** HA (existing) + unified lights/plugs/thermostats/locks/sensors + MQTT extra + Matter-via-HA + SSDP LAN discovery. Zero-IP `:8742` Scan Wi-Fi / Scan for TV, devices.json + one-time SmartLife cloud-import (keys chmod 600, never returned), Matter 3-step pair + loopback `127.0.0.1:5580` bridge helper. |
| 4b. Samsung TV LAN remote | **Implemented.** SSDP + `:8001` probe, WoL, Tizen `ws`/`wss` pairing (token in local `config.yaml` only), voice tools, `:8742` TV Remote + `/api/tv/*`, Echo Spot **More → TV**. Optional TV Playa REST stub when `tv.tv_playa_url` is set. No streaming on Beacon. |
| 5. Offline failover | **Implemented.** Connectivity probe, auto-failover, manual MESH toggle, local TTS backends, **NOIC integration point** (HTTP / CLI / Python plugin). No invented mesh protocol. |
| 6. Companion Mode | **Implemented.** HTTP `/status` + events, WebSocket, desktop `grok-spot-watch`, wink + chime on complete, usage ring, ESP32-C3 scaffold. |
| 7. Local-Only privacy badge + outbound firewall | **Implemented.** `os/firewall/` + `grok_spot.firewall`. Dry-run default, isolated `inet grok_spot` table, LAN 8742/8743 allow. LAN-only IoT UDP 1900/5353/6666/6667/7000 from RFC1918 (`allow-lan-iot-discovery.sh`, never SSH, never TCP). Badge **LOCAL ONLY** / **OFFLINE MESH** on 480×480 + Settings + phone UI. |
| 8. Plain-text MEMORY.md twin | **Implemented.** Two-way SQLite ↔ Markdown. Touchscreen MEMORY panel + phone editor. |
| 9. Phone Settings / memory web UI | **Implemented.** Vanilla HTML/CSS/JS at `http://grok-spot.local:8742/`. Live YAML persist, sanitized export/import. |
| 10. Multi-Spot intercom + Wyoming satellite | **Implemented.** LAN beacons, Drop In, nearest-device wake arbitration, Wyoming adapter, Hey Grok / Hey NOIC hook. |
| 11. PQE provider interface | **Implemented.** Plugin contract + `GROK-PQE/1` envelope. Default unconfigured (no homemade cipher). Optional classical X25519+AES-GCM extra. |
| 12. People folders + offline speaker ID | **Implemented.** Per-person `people/<slug>/` Markdown folders, friend-mode Grok context, mockable embeddings, sherpa-onnx glibc worker, phone UI + REST. Live ONNX scoring still needs the Echo Spot model install in `docs/PEOPLE.md`. |
| 13. Survival mobile contract | **Implemented.** `schemas/beacon-mobile-v1.json` (Draft 2020-12), `docs/MOBILE_APP_SCHEMA.md`, `GET /api/capabilities`, `GET /api/mesh/status`, signed WS `MobileCommandRouter` on `:8743`. Echo Spot VN94DQ TECHO5 v1: `live_listen`/`intercom` on, `camera` off until Phase 2 ISP/V4L2. |
| Docs + tests + dry-run | **Implemented.** See `tests/test_*.py` and `scripts/dry_run_check.py`. |

## Scaffolded (honest)

- **NOIC Mesh Node & Repeater software** — not in this repo. Contract is in `docs/OFFLINE_MESH.md`. `GET /api/mesh/status` reports `sidecarConnected: false` until a sidecar is installed beside Beacon.
- **Echo Spot camera / REMOTE VIEW** — `modules.camera.enabled` is false on VN94DQ TECHO5 v1 until the Phase 2 MediaTek ISP/V4L2 bridge exists.
- **Direct Matter commissioning** — use Home Assistant’s Matter hub.
- **NOIC Beacon Mini firmware** — compiles against placeholder pins; GC9A01 pinout must be confirmed on the real keychain PCB.
- **Redistributable TECHO5+Beacon `.img`** — overlay + installer plan only; building the aarch64 image needs the device toolchain and Craig’s flash go-ahead.

## Needs the physical device (do not do from this agent)

- USB unlock, partition dump of a real unit, amonet-rook, TECHO5 flash
- Confirm ALSA `hw:0,22` / `hw:0,23` still match after overlay (live `run_spot.py` left intact)
- Confirm title-tap “more” page and wink on the 480×480 panel
- avahi / `grok-spot.local` (and `noic-beacon.local`) on the TECHO5 image
- End-to-end MQTT / HA against Craig’s home LAN
- Any spend-affecting xAI session beyond local dry-run

## Live hardware behavior preserved

`SpotAudioIO` (4-mic `hw:0,22`, speaker `hw:0,23`, DL1 clock), `unmute_spot.sh`,
button codes, and **page-main Settings coordinates** are unchanged. Persona
cycling now reloads the prompt on APPLY (previously it only wrote YAML until
process restart) — required for Settings to match the documented behavior.
