# Zigbee & Apple HomeKit Bridge Setup (GL-MT3000)

Standalone Zigbee 3.0 coordinator and Apple HomeKit (`HAP-python`) bridge running directly on the **GL.iNet Beryl AX (GL-MT3000)** with a **SONOFF Dongle Plus MG24** (`ZBDongle-PMG24`) and **IKEA TRÅDFRI Wireless Drivers**.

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

## Pairing IKEA TRÅDFRI Wireless Drivers

1. Open the dashboard (`http://192.168.8.1:8088` or `http://192.168.0.2:8088`).
2. Click **Start Pairing (180s)**.
3. On your powered **IKEA TRÅDFRI Wireless Driver**, insert a paperclip into the tiny **Reset pinhole** and hold for **~5 seconds** until the connected wardrobe/shelf LEDs pulse or flash.
4. Wait ~10–20 seconds — the driver will appear under **Paired Lights** automatically.
5. Click **Blink** to verify which physical driver it is, and click **Rename** to name it (e.g., `Wardrobe Lights` or `Shelf Lights`).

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
