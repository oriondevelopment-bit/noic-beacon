# NOIC Beacon visual quick-start

Dead-simple 5-step guide for the [NOIC Survival Projects](https://noicsurvival.com/) area, alongside NOIC Mesh. No terminal. No extra apps. You can do this.

**Hardware:** refurbished 1st-gen Amazon Echo Spot only — model **`VN94DQ`** on the bottom label. **Not** the 2024 Echo Spot.

**Risk.** Unlocking or flashing this hardware can permanently brick it, void any remaining warranty, and may violate applicable law or terms of use. You assume all risk. Read and accept the waiver before the installer will unlock anything: **[https://noicsurvival.com/terms](https://noicsurvival.com/terms)**.

NOIC-Survival LLC is not affiliated with Amazon or xAI.

---

## Gear checklist

Put these on the table before you start:

| Need | Details |
| --- | --- |
| Echo Spot (2017) | Flip it over. Bottom label must say **`VN94DQ`**. If it does not, stop. |
| Micro-USB **data** cable | The kind that can copy photos, not a charge-only stub. |
| Computer | Mac, Windows, or Linux with Python 3.10+. |
| 2.4 GHz Wi-Fi name + password | The 2017 radio cannot see 5 GHz / 6 GHz. |
| xAI API key | From [console.x.ai](https://console.x.ai/) — pasted only into the installer, stored on the Spot. |

Optional later: the NOIC Survival phone app ($19.99/yr) to unlock `noic-core` PQE & LoRa/BLE mesh.

---

## Bottom-label check (do this first)

1. Turn the Spot upside down.
2. Read the model line.
3. You want **`VN94DQ`**.
4. The 2024 Echo Spot is a different product. This kit will not flash it.

---

## 5 steps

### 1. Open the installer (no typing commands)

On the computer, double-click the file that matches your system (inside the `noic-beacon` folder):

- **Mac:** `Install-NOIC-Beacon.command`
- **Windows:** `Install-NOIC-Beacon.bat`
- **Linux:** `install-noic-beacon.sh`

Your browser opens **http://127.0.0.1:8760/**. That page is local — it never leaves this computer.

### 2. Tick the gear list and the DIY waiver

Check:

- 1st-gen Spot `VN94DQ` (not 2024)
- Micro-USB data cable
- This computer

Then tick the required box:

> I have read and accept the NOIC-Survival LLC DIY, Open-Source, and Hardware Projects Assumption of Risk & Liability Waiver (https://noicsurvival.com/terms)

Flash / unlock / restore stay grey until that box is checked.

### 3. Plug in and hold two buttons

1. Plug the Micro-USB **data** cable into the Spot and **straight into the computer** (no hub).
2. Hold **Mute + Volume Down** for **5 seconds** until the screen goes black.
3. The big card in the installer turns **green** the instant boot mode is detected (`0e8d:0003` / `0e8d:2000` BootROM, or fastboot).

If nothing happens: try another cable (charge-only is the #1 miss), a USB 2 port, and on Windows the MediaTek Preloader driver. The sidebar coach will say which.

### 4. Let the wizard back up and install

Press **Run safe flash pipeline**. It only runs hardcoded stages:

1. Automatic backup to `backups/<serial>/` on this computer (never git)
2. Bootloader unlock / TECHO5 Linux (checklist — this repo does not vendor exploits)
3. NOIC Beacon software (keeps existing `.env`, `config.yaml`, `grok-spot.db` on upgrade)
4. Wi-Fi + xAI key (masked boxes; written to the Spot `.env` only)
5. Live check: `http://noic-beacon.local:8742/status` + audio/mic self-test

The yellow **SIMULATION** badge means nothing is written to hardware. That is the safe practice mode.

### 5. Optional: pair the phone app

The last screen shows a **6-character device code**. Open the NOIC Survival app and type it in to unlock proprietary `noic-core` (PQE + LoRa/BLE mesh sidecar). Skip this if you only want Grok Voice on the Spot.

---

## Troubleshooting FAQ

**The screen never goes black.** Hold Mute **and** Volume Down together for a full five seconds. Charge-only cables never show USB data.

**Windows says unknown device.** Install the MediaTek Preloader / VCOM (WinUSB) driver, then replug.

**I have the 2024 Spot.** Stop. Wrong hardware.

**Wi-Fi never joins.** Use the 2.4 GHz name, not 5 GHz.

**Phone cannot open the Beacon.** Same Wi-Fi as the Spot. Allow TCP **8742** and **8743**. Try http://noic-beacon.local:8742/status

**Something stuck.** Use **Rescue & Restore** on the same page (cable, VID/PID, Windows driver, serial lock, restore from automatic backup).

**I want a terminal.** `noic-beacon-installer --dry-run --no-browser` still launches the GUI; `sh installer/setup.sh` is the older CLI. Both default to dry-run.

More detail: [`SETUP.md`](SETUP.md) · [`../installer/README.md`](../installer/README.md)

Terms: **https://noicsurvival.com/terms**
