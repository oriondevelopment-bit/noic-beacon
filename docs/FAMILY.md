# Family Beacon: flash once, then leave it plugged in

This is the plain-English companion to the phone page at
`http://noic-beacon.local:8742/` (also `http://grok-spot.local:8742/`).

After the first USB flash, nobody needs a cable again. The Beacon checks for
**signed** updates by itself, speaks household reminders even if Wi-Fi drops,
can ring a phone or tablet, and lets approved family drop in for a check-in
call. No SSH, no open inbound ports for updates.

Never put real names, Wi-Fi passwords, API keys, or private URLs in this
repository. Those stay in `config.yaml` on the device (`chmod 600`).

## Updates (OTA)

The Beacon **pulls** a JSON release manifest over HTTPS (GitHub Releases for
`oriondevelopment-bit/noic-beacon`, or `ota.manifest_url`). It verifies an
Ed25519 signature against the pinned public key **and** the SHA-256 of the
tarball before unpacking anything. Only the code tree (`src/`, and `tools/` /
`pyproject.toml` when present) is staged, backed up, and swapped. User data
and runtimes on the device are never replaced. If the new version does not
come up healthy, it rolls back the previous code tree by itself.

- Checks on every boot, plus a quiet daily check (default 3 AM local).
- Companion: **Check for updates**, **Install update now**, **Auto-update**.
- API: `/api/ota/status`, `/api/ota/check`, `/api/ota/apply`, `/api/ota/config`.
- Official releases use the baked-in Ed25519 public key. Forks may override
  `ota.public_key` in `config.yaml`. Extra: `pip install 'grok-spot[ota]'`.

## Reminders

Reminders live in a local JSON file next to the database (`chmod 600`). They
keep firing if the internet is down.

Say “remind me to take my pills every morning at eight”, “time to check blood
pressure”, or “call family on Sundays”. When one fires, the Beacon plays a
gentle chime, speaks the line, and shows a large high-contrast card on the
480×480 screen until someone says they took them / taps **Done**, or snoozes
(default 12 minutes).

Every fresh install seeds a **monthly hardware refresh** (1st of the month at
11:00 local, on by default): unplug power for about 10 seconds and plug it
back in so older Echo hardware can come up clean and check for updates.
Toggle it off on the companion page if you do not want it.

Voice tools: `add_reminder`, `list_reminders`, `complete_reminder`,
`snooze_reminder`, `delete_reminder`. REST: `/api/reminders`.

## Find My Phone / iPad

Say “Where’s my phone?”, “Find my iPhone”, or “Find my iPad”.

There is **no Apple password scraping**. Each device on the companion card is
a short name plus one trigger:

1. **webhook** — POST/GET an iOS Shortcut, Pushcut, Home Assistant, ntfy, or
   Pushover HTTPS URL (works on iPhone and iPad with a loud critical alert).
2. **ntfy** — `ntfy.sh` or a self-hosted ntfy topic, high/urgent priority.
3. **pushover** — optional emergency / loud sound.
4. **ring_webhook** — a voice-call URL (Twilio or any HTTPS URL you supply).

Tap **Ring / Ping Now** to test. Setup is two steps on the phone or tablet:
make a Shortcut that sounds an alarm, then point a webhook / ntfy / Pushover
trigger at it.

Voice tool: `find_device`. REST: `/api/find-device`.

## Family Check-In

Approved family can open a browser, say hello, talk both ways, and show their
camera on the Beacon’s round screen.

- **Caller → Beacon video** works today on 1st-gen Echo Spot: JPEG frames over
  the companion WebSocket/HTTP paint `/dev/fb0` at 480×480 with a **FAMILY CALL**
  banner and End Call.
- **Beacon → caller video** turns on automatically when `/dev/video*` exists.
  On TECHO5 v1 Echo Spot (`VN94DQ`) the GC0312 camera has no V4L2 node, so the
  API reports `beacon_camera_available: false` and the UI says *2-way audio +
  your video on the Beacon screen; Beacon camera is not available on this OS*
  instead of erroring.
- **2-way audio** uses the existing companion surface (caller mic ↔ speaker,
  Beacon mic ↔ caller).
- Privacy: approved-caller token and/or family PIN, **Ask before answering**
  vs **Family auto-answer** (5-second chime and on-screen countdown), and
  **Do Not Disturb** so nobody can drop in uninvited.

REST: `/api/checkin`. WebSocket events: `checkin.ring`, `checkin.frame`,
`checkin.audio`, `checkin.answer`, `checkin.end`.
