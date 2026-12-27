# Setup guide (non-expert)

Open-source firmware tools compatible with refurbished 1st-gen Amazon Echo Spot
(model VN94DQ, codename `rook`) hardware. Connects to xAI's Grok Voice API using
your own API key. It is **not** the later Echo Spot. Unlocking can permanently
brick the unit. This repository never flashes a device for you. DIY risk and
terms: https://noicsurvival.com/terms

## What you need

- The Spot, a USB cable, and a computer (Mac, Linux, or Windows)
- Python 3.10+
- An [xAI API key](https://console.x.ai/)
- Optional: Home Assistant URL + long-lived token
- Willingness to lose the device if the unlock fails

## 1. Practice on this computer (no hardware)

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[ui,dev]"
cp .env.example .env               # put XAI_API_KEY here; never commit .env
grok-spot --ptt                    # talk through your computer mic
grok-spot --demo-ui                # round face, no key
grok-spot --demo-settings          # Settings overlay
grok-spot --demo-usage             # Usage & Reset ring
```

## 2. Guided installer (GUI first)

Double-click `Install-NOIC-Beacon.command` (macOS), `Install-NOIC-Beacon.bat`
(Windows), or `install-noic-beacon.sh` (Linux). The local wizard opens at
**http://127.0.0.1:8760/**. Tick the DIY waiver at https://noicsurvival.com/terms,
plug in a Micro-USB **data** cable, hold Mute + Volume Down until the card turns
green, then run the hardcoded backup → TECHO5 → deploy → Wi-Fi/key → verify
pipeline. Beginner kit: [`INSTALL_KIT.md`](INSTALL_KIT.md).

CLI (same dry-run default):

```bash
sh installer/setup.sh              # Windows: powershell -File installer\setup.ps1
```

The installer asks for Wi-Fi, API key, voice, persona, and language, then writes
them to a **local** folder (`~/.local/share/grok-spot-setup/...`). Secrets never
go into git.

Default is **dry-run**. It will not talk to USB. Add `--no-dry-run` only on your
machine with the Spot plugged in, then type `I-UNDERSTAND-BRICK-RISK`.

`--execute-flash` is a second opt-in and still refuses preloader / LK / TZ.

## 3. Unlock (amonet-rook)

Follow R0rt1z2’s thread exactly:

https://xdaforums.com/t/unlock-root-twrp-unbrick-amazon-echo-spot-2017-rook.4754878/

Supported stock Fire OS: **5.5.6.9**, **5.5.5.2**, **5.5.3.4**. Anything else is
refused. Do not interrupt the exploit after the grace period.

This repo does **not** vendor amonet-rook.

## 4. Linux image (TECHO5) + NOIC Beacon overlay

Install **[TECHO5 Spot](https://github.com/HuskerMinion/techo5-spot)** (the live
unit uses v1.4.88). Then apply branding and the grok-spot runtime:

1. Overlay `os/overlay/` (hostname `grok-spot`, motd, avahi, splash hook).
2. Keep the verified live boot path in `hardware/echo-spot/rc.local`:
   hold TECHO5 UI → branded splash → unmute ALSA → chroot `run_spot.py`.
3. Copy `hardware/echo-spot/{run_spot.py,unmute_spot.sh,rc.local,splash.py}`
   and this repo into `/data/grok-spot` as on the live device.
4. Put `XAI_API_KEY` in `/data/grok-spot/.env` (chmod 600).

Details: `os/README.md`, `hardware/echo-spot/README.md`.

## 5. After first boot

- Tap the round face → Settings (volume, mute, persona, voice, language).
- Tap the **NOIC BEACON** title → IoT / mesh / female-male-neutral / usage ring.
- Companion: `http://grok-spot.local:8742/status` (also `http://noic-beacon.local:8742/status`)
- People & Voices (phone UI): `http://grok-spot.local:8742/` — enroll voices and edit friend folders. Optional on-device speaker model: [`PEOPLE.md`](PEOPLE.md).
- Desktop watcher: `grok-spot-watch status --host grok-spot.local`

Nothing in this guide should be done by a cloud agent against a physical Spot.
