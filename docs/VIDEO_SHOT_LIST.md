# NOIC Beacon installer — video shot list

Five clips, **30–45 seconds each**, for Base Camp and Summit Sammy. Film the real 1st-gen Echo Spot (`VN94DQ`) plus the local installer GUI at `http://127.0.0.1:8760/`. No terminal windows in the hero cuts. Super: **DIY — you can brick this. https://noicsurvival.com/terms**

Record 1080p (or 4K for crop), 24 or 30 fps, quiet room, round Spot face filling a third of the frame.

---

## Clip 1 — Bottom label (30–40s)

**On camera:** Base Camp holds the Spot upside down. Summit Sammy points at the model line.

| Beat | Seconds | Picture | Say / super |
| --- | --- | --- | --- |
| 1 | 0–8 | Hands flip the Spot. Macro of the bottom label. | “First-gen Echo Spot only.” |
| 2 | 8–20 | Push-in on **`VN94DQ`**. Cutaway: 2024 Spot on a “NO” card if you have one, or a still. | Super: `VN94DQ`  ✓   2024 Echo Spot  ✗ |
| 3 | 20–35 | Gear on the table: Spot, Micro-USB data cable, laptop. | “Data cable, not charge-only. Mac, Windows, or Linux.” |
| 4 | 35–45 | Still of https://noicsurvival.com/terms on a phone. | “Read the waiver. You can brick this.” |

**Screenshot to grab:** bottom-label `VN94DQ` macro; 2024 vs 2017 comparison card.

---

## Clip 2 — One-click launch + waiver (30–40s)

**On camera:** Summit Sammy double-clicks. Browser opens by itself.

| Beat | Seconds | Picture | Say / super |
| --- | --- | --- | --- |
| 1 | 0–8 | Finder / Explorer: `Install-NOIC-Beacon.command` (Mac), `.bat` (Windows), or `install-noic-beacon.sh` (Linux). Double-click. | “No Terminal. Double-click.” |
| 2 | 8–18 | Browser lands on `http://127.0.0.1:8760/`. Yellow **SIMULATION** badge visible. | Super: Local only · 127.0.0.1:8760 |
| 3 | 18–32 | Tick the three gear boxes, then the **unchecked** waiver checkbox. Flash buttons stay grey until the click. | Read the waiver line out loud, slowly. |
| 4 | 32–45 | Cursor hits **Continue to plug-in**. | “Flash stays locked until you agree.” |

**Screenshot to grab:** Step 0 with waiver unchecked and flash disabled; same frame after check.

---

## Clip 3 — Plug in, hold buttons, green card (35–45s)

**On camera:** Base Camp on the buttons. GUI fills the other half of a split.

| Beat | Seconds | Picture | Say / super |
| --- | --- | --- | --- |
| 1 | 0–8 | Plug Micro-USB into the Spot, then **straight into the computer** (not a hub). | “Data cable. Rear port.” |
| 2 | 8–20 | Fingers hold **Mute + Volume Down**. Count “one… five.” Screen goes black. | Super: Hold Mute + Volume Down · 5 seconds |
| 3 | 20–32 | GUI boot card snaps from dark to **green**. VID/PID `0e8d:0003` or fastboot. | “Green means boot mode. You can let go.” |
| 4 | 32–45 | Optional miss: charge-only cable, coach says “swap the cable.” Then cut back to green. | Coach sidebar in frame. |

**Screenshot to grab:** waiting card (not green); green BootROM card; coach “charge-only” line.

---

## Clip 4 — Safe pipeline + secrets boxes (35–45s)

**On camera:** Step 2 pipeline dots. No secrets readable on screen.

| Beat | Seconds | Picture | Say / super |
| --- | --- | --- | --- |
| 1 | 0–10 | Five stages listed: backup, unlock/TECHO5, deploy, Wi-Fi+key, verify. | “Hardcoded steps. No AI flash commands.” |
| 2 | 10–22 | **Run safe flash pipeline**. Dots go yellow → green. `backups/<serial>/` mentioned, not opened if it shows home paths. | Super: Automatic backup on this computer |
| 3 | 22–35 | Masked Wi-Fi password + xAI key fields. Type dummy bullets only. | “Keys stay on the Spot. Never in the coach.” |
| 4 | 35–45 | Verify line: `http://noic-beacon.local:8742/status`. | “Existing .env and grok-spot.db are kept on upgrade.” |

**Screenshot to grab:** pipeline all green (simulation); masked input fields with no real secrets; verify URL.

---

## Clip 5 — Six-character pairing + you’re done (30–40s)

**On camera:** Summit Sammy with the phone app; Base Camp with the Spot face.

| Beat | Seconds | Picture | Say / super |
| --- | --- | --- | --- |
| 1 | 0–8 | Step 3 giant 6-character code (use a throwaway / dry-run code). | “Optional $19.99 a year.” |
| 2 | 8–22 | Phone: NOIC Survival app, type the code. Super: `noic-core` PQE + LoRa/BLE mesh sidecar. | “Voice works without this.” |
| 3 | 22–32 | Spot round face idle (Grok Bot). Companion URL on a phone browser. | `http://noic-beacon.local:8742/` |
| 4 | 32–45 | Both hosts to camera. | “You installed NOIC Beacon. You never opened Terminal.” |

**Screenshot to grab:** pairing code screen; phone app code field; companion status page; Rescue & Restore panel.

---

## Shared end card (all five, 3s)

NOIC Beacon · NOIC-Survival LLC · not affiliated with Amazon or xAI  
DIY risk · https://noicsurvival.com/terms  
`github.com/oriondevelopment-bit/noic-beacon`

## File names

`01-bottom-label.mp4` · `02-waiver.mp4` · `03-boot-green.mp4` · `04-pipeline.mp4` · `05-pairing.mp4`

Stills: `ss-vn94dq.jpg` · `ss-waiver-locked.png` · `ss-boot-green.png` · `ss-pipeline.png` · `ss-pair-code.png`
