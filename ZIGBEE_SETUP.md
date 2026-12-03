# Zigbee & Apple HomeKit Bridge Setup (GL-MT3000)

Standalone Zigbee 3.0 coordinator and Apple HomeKit (`HAP-python`) bridge running directly on the **GL.iNet Beryl AX (GL-MT3000)** with a **SONOFF Dongle Plus MG24** (`ZBDongle-PMG24`), supporting **IKEA KAJPLATS** bulbs (WS & CWS), **IKEA TRÅDFRI** bulbs & Wireless Drivers, **ORMANÄS / VARMBLIXT / STOFTMOLN**, and **BILRESA / RODRET / STYRBAR** remotes.

No external server, Raspberry Pi, Homebridge, or Apple TV / HomePod is required for local Wi-Fi Apple Home & Siri control.

---

## Architecture

```
[IKEA TRÅDFRI Wireless Driver(s)]
         │  Zigbee 3.0 (Channel 15, 2.4 GHz)
         ▼
[SONOFF Dongle Plus MG24]  (/dev/ttyUSB0, CP2102N @ 115200 baud)
         │  USB 2.0 extension cable -> Beryl AX USB-A 3.0 port
         ▼
┌────────────────────────────────────────────────────────┐
│ GL-MT3000 (Beryl AX)                                   │
│ /etc/init.d/zigbee-homekit                             │
│   └── Alpine 3.21 chroot (/root/zigbee-root)           │
│       └── Python 3.12: /app/zigbee_homekit.py          │
│           ├── bellows + zigpy (EmberZNet NCP)          │
│           ├── HAP-python (:51826 + mDNS :5353)         │
│           └── Web UI & REST API (:8088)                │
└────────────────────────────────────────────────────────┘
         │  Local Wi-Fi ("may you be happy" / 192.168.8.1)
         ▼
[iPhone: Apple Home App, Control Center & Siri]
```

### Persistent Files on Router (`/overlay`)
- `/root/zigbee-root/` — Minimal Alpine 3.21 `aarch64` environment (~52 MB) with Python 3.12, `bellows`, `zigpy`, and `HAP-python`
- `/root/zigbee-data/zigbee.db` — SQLite database storing Zigbee network keys and paired devices
- `/root/zigbee-data/homekit.state` — Apple HomeKit pairing keys and configuration state
- `/root/zigbee-data/devices.json` — Persistent HomeKit Accessory IDs (`aid`) and custom light names
- `/etc/init.d/zigbee-homekit` — OpenWrt `procd` startup script (`START=98`)

---

## Web Dashboard & URLs

| URL | Purpose |
|-----|---------|
| `http://192.168.8.1:8088/` | Dashboard when connected to Beryl AX Wi-Fi (`may you be happy`) |
| `http://192.168.0.2:8088/` | Dashboard from upstream home LAN |
| `http://192.168.8.1:8088/api/toggle-all` | One-tap HTTP endpoint to toggle all paired lights (works with iOS Shortcuts / `curl`) |

---

## Pairing IKEA Smart Lights (KAJPLATS, TRÅDFRI) & BILRESA Remotes

### 1. Pair IKEA KAJPLATS Smart Bulbs (Hidden Zigbee Mode)
Out of the box, **KAJPLATS** bulbs default to Matter-over-Thread. Like BILRESA, they include a hidden Zigbee mode (used by Home Assistant ZHA & Zigbee2MQTT) so they pair directly with the Sonoff Zigbee coordinator without a Thread Border Router:

1. Open the dashboard (`http://192.168.8.1:8088` or `http://192.168.0.2:8088`).
2. Click **KAJPLATS 6×+12× Pacer** (or **6×+15× (Clear)** for clear-glass filament variants like `LED2401G5` / `LED2411G3` / `LED2402C3`) — this automatically opens Zigbee pairing and paces each 1-second switch flip visually and audibly:
   - **Step 1 (Factory Reset — 6×):** Turn the lamp **ON (~1s) / OFF (~1s) 6 times**, leaving it **ON** on the 6th cycle for ~5 seconds until it flashes warm white. *(Important: cycles only count if power is cut within <2s of turning on!)*
   - **Step 2 (Hidden Zigbee Mode — 12× or 15×):** Turn **OFF** for ~1.5s, then toggle **ON (~1s) / OFF (~1s) 12 times** (or **15 times** on clear bulbs), leaving it **ON** on the final cycle.
   - *(Tip: If the lamp is plugged into a paired Zigbee smart plug, select the plug in the dashboard and click **Auto 6+12×** to run the sequence automatically.)*
3. The bulb flashes **cool white** and joins within ~10–20 seconds:
   - **White Spectrum (`WS`)** bulbs expose **Brightness + Warm/Cool Color Temperature (`2200K–6500K`)** in Apple Home & Circadian Lighting.
   - **Color & White Spectrum (`CWS`)** bulbs expose **Brightness + Color Wheel (`Hue`/`Saturation`) + Color Temperature (`1800K–6500K`)** in Apple Home.
   - Includes Home Assistant ZHA's `ForceOnLight` quirk for KAJPLATS firmware `1.1.20` and empty-attribute ZCL fingerprinting (`model=""` / `LED Light0x07C2`).

### 2. Pair Classic IKEA Zigbee Bulbs & Lamps (TRÅDFRI, ORMANÄS, STOFTMOLN, PILSKOTT)
1. Click **Start Pairing (180s)** on the dashboard.
2. Power-cycle the lamp **6 times** (~1s ON / ~1s OFF), leaving it **ON** on the 6th cycle until the light pulses.
3. It appears automatically under **Paired Lights** and in Apple Home.

### 3. Pair TRÅDFRI Wireless Drivers (Wardrobe & Kitchen)
1. Open the dashboard (`http://192.168.8.1:8088` or `http://192.168.0.2:8088`).
2. Click **Start Pairing (180s)**.
3. On your powered **IKEA TRÅDFRI Wireless Driver**, insert a paperclip into the tiny **Reset pinhole** and hold for **~5 seconds** until the connected LEDs pulse or flash.
4. Wait ~10–20 seconds — the driver will appear under **Paired Lights** automatically.
5. Click **Blink** to verify which physical driver it is, and click **Rename** to name them (e.g., `Wardrobe Lights` and `Kitchen Lights`).

### 4. Pair IKEA BILRESA Dual-Switch (`E2489` / `09B9`) in Hidden Zigbee Mode
Out of the box, BILRESA defaults to Matter-over-Thread. Use IKEA's hidden Zigbee sequence so it joins the Sonoff coordinator directly:
1. Click **Start Pairing (180s)** on the dashboard and keep the BILRESA near the Sonoff dongle.
2. Remove the battery cover to expose the middle **pairing button**:
   - **Step 1 (Factory Reset):** Press and **hold for ~10 seconds** until the red blinking stops and the **amber LED begins pulsing**, then release.
   - **Step 2 (Touchlink Mode):** Quickly press the button **4 times** (amber LED blinks rapidly).
   - **Step 3 (Coordinator Zigbee Mode):** Quickly press the button **8 times** (LED turns off — it is now joining Zigbee).
3. Wait ~10–20 seconds — **BILRESA Remote 1** will appear under **Paired Remotes** on the dashboard!

### Default BILRESA Button Behavior (Customizable in Dashboard)
- **Single-Press Top (`|`) / Bottom (`O`):** Turns **both** lights (`Wardrobe` + `Kitchen`) **ON / OFF together**
- **Hold Top / Hold Bottom:** Smoothly **dims up / down** whichever light(s) are currently ON
- **Double-Press Top (`||`):** Toggles **Light #1 only** (e.g., `living room`)
- **Double-Press Bottom (`OO`):** Toggles **Light #2 only** (e.g., `kitchen`)
*(Note: If the BILRESA has been idle in deep sleep, the first press wakes the battery radio up.)*

---

## Circadian Lighting & Sunrise Wake-Up Light

### Circadian Lighting (Home Assistant `Adaptive Lighting` Model)
- Computes daily astronomical `sunrise`, `solar_noon`, `sunset`, and `solar_midnight` offline via NOAA solar equations, with a configurable **Earliest Sunset** winter clamp (default `18:30`).
- **Per-light evening floors:** `living room` defaults to `15%`, `kitchen` defaults to `35%`.
- **Zero-flash turn-on:** Bare turn-on commands (from Apple Home, Siri, BILRESA single/double press, or Web UI) power the driver directly to the current solar target brightness.
- **Manual override (`take_over_control`):** Adjusting brightness via the Apple Home slider, Siri, BILRESA hold-to-dim, or Web UI pauses Circadian adjustments for that light until it is next turned OFF (or *Manual Override ×* is clicked).
- **Apple Home Switches:** Exposes **`Circadian Lighting`** and **`Sleep Mode`** (`6%` nightlight) as native switches inside the Apple Home app.

### Sunrise Wake-Up Light (`living room` Wardrobe)
- Smoothly ramps your `living room` wardrobe driver from a barely-visible `0.4%` ember glow (`zb_level=1`) up to peak brightness along a perceptual curve ($p^{2.2}$) using full 1–254 hardware PWM transitions, finishing right at your configured **Wake-Up Time**.
- Synced two-way with the **`Sunrise Alarm`** switch inside Apple Home (so you can arm/disarm via Siri or Control Center).
- Pressing OFF on your BILRESA remote or Apple Home during a sunrise immediately cancels it for that morning.
- Includes a **Test 60s Sunrise Demo** button on the `:8088` dashboard.

---

## Adding to Apple Home (iPhone)

1. Connect your iPhone to your Beryl AX Wi-Fi (`may you be happy`).
2. Open the **Home** app on iPhone -> tap **`+`** -> **Add Accessory**.
3. Scan the QR code shown on the `:8088` dashboard (or tap *More Options* -> select **Beryl Lights** and enter setup code **`384-92-615`**).
4. When prompted about an *Uncertified Accessory*, tap **Add Anyway**.
5. Assign each IKEA light to your room.

### Using Lights During Nighttime Lockdown (9 PM – 5 AM)
When `gatekeeper.py` locks internet access at 9 PM:
- HomeKit (`:51826` TCP and `:5353` UDP mDNS) and the `:8088` dashboard remain **100% available locally** on `br-lan`.
- If iOS displays the captive portal login popup at night and you don't want internet, tap **Cancel -> Use Without Internet** so your iPhone stays associated with Wi-Fi for local Apple Home & Siri control.

---

## Redeploying Code Updates

```bash
# Deploy updated zigbee_homekit.py
cat zigbee_homekit.py | ssh root@192.168.0.2 "cat > /root/zigbee-root/app/zigbee_homekit.py"

# Deploy updated init script
cat init.d/zigbee-homekit | ssh root@192.168.0.2 "cat > /etc/init.d/zigbee-homekit && chmod +x /etc/init.d/zigbee-homekit"

# Restart service
ssh root@192.168.0.2 "/etc/init.d/zigbee-homekit restart"

# View live logs
ssh root@192.168.0.2 "logread -f | grep -E 'zigbee|chroot'"
```

---

## Backup & Restore (Disaster Recovery)

All pairing data lives in `/root/zigbee-data/` (`zigbee.db` including the full coordinator key backup, `homekit.state` with Apple Home pairing keys, and `devices.json` with room names, HomeKit `aid`s, and BILRESA mappings).

Local backups are stored in `backups/` (gitignored because they contain private Zigbee network keys and HomeKit Ed25519 keys).

```bash
# Pull an atomic live backup (safe while service is running)
./scripts/backup_zigbee.sh

# Restore after a router factory reset or re-install
./scripts/backup_zigbee.sh --restore backups/zigbee-backup-latest.tar.gz
```

