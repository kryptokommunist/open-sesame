#!/usr/bin/env python3
"""
Standalone Zigbee -> Apple HomeKit Bridge for GL-MT3000 (Beryl AX)
Features:
- Bridges IKEA KAJPLATS (WS/CWS in hidden Zigbee mode), TRADFRI bulbs/drivers & Zigbee lights to Apple HomeKit
- Full White Spectrum (ColorTemperature) & RGB Color (Hue/Saturation/XY) + KAJPLATS ForceOnLight quirk
- Supports IKEA BILRESA (E2489 / E2490), RODRET, STYRBAR & TRADFRI remotes
- Home Assistant-style Circadian / Adaptive Lighting (brightness + color temperature) with Sleep Mode
- Perceptual S-curve Sunrise Wake-Up Light alarm (warm ember to morning daylight, synced with Apple Home)
- Online atomic SQLite + HomeKit backup/restore & automatic daily router snapshots
"""

from __future__ import annotations

import asyncio
import bisect
import colorsys
import datetime
import glob
import io
import ipaddress
import json
import logging
import math
import os
import shutil
import signal
import sqlite3
import subprocess
import tarfile
import tempfile
import time
from typing import Any

import pyqrcode
from aiohttp import web
from zeroconf import InterfaceChoice

import zigpy.types as t
from bellows.zigbee.application import ControllerApplication
from zigpy.zcl import foundation
from zigpy.zcl.clusters.general import Identify, LevelControl, OnOff, PowerConfiguration, Scenes
from zigpy.zcl.clusters.lighting import Color
from zigpy.zcl.clusters.lightlink import LightLink

from pyhap.accessory import Accessory, Bridge
from pyhap.accessory_driver import AccessoryDriver
from pyhap.const import CATEGORY_LIGHTBULB, CATEGORY_SWITCH

# ---------------------------------------------------------------------------
# Configuration & Paths
# ---------------------------------------------------------------------------

DATA_DIR = os.environ.get("ZIGBEE_DATA_DIR", "/data")
ZIGBEE_DB_PATH = os.path.join(DATA_DIR, "zigbee.db")
HOMEKIT_STATE_PATH = os.path.join(DATA_DIR, "homekit.state")
DEVICES_JSON_PATH = os.path.join(DATA_DIR, "devices.json")
SETTINGS_JSON_PATH = os.path.join(DATA_DIR, "settings.json")
AUTO_BACKUP_DIR = os.path.join(DATA_DIR, "auto_backups")

SERIAL_PORT_ENV = os.environ.get("ZIGBEE_SERIAL_PORT", "")
SERIAL_BAUDRATE = int(os.environ.get("ZIGBEE_BAUDRATE", "115200"))
ZIGBEE_CHANNEL = int(os.environ.get("ZIGBEE_CHANNEL", "15"))

BILRESA_DEFAULT_GROUPS = (0, 21658)

HAP_PORT = int(os.environ.get("HAP_PORT", "51826"))
HAP_PINCODE = os.environ.get("HAP_PINCODE", "384-92-615").encode("ascii")
BRIDGE_NAME = os.environ.get("BRIDGE_NAME", "Beryl Lights")

# Reserved HomeKit AIDs for virtual feature switches
AID_CIRCADIAN_SWITCH = 900
AID_SLEEP_SWITCH = 901
AID_SUNRISE_SWITCH = 902

WEB_PORT = int(os.environ.get("WEB_PORT", "8088"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("zigbee-homekit")
logging.getLogger("bellows.ezsp").setLevel(logging.WARNING)
logging.getLogger("bellows.uart").setLevel(logging.WARNING)
logging.getLogger("zigpy").setLevel(logging.INFO)
logging.getLogger("pyhap").setLevel(logging.INFO)


# ---------------------------------------------------------------------------
# Pure-Python Solar & Circadian Calculator (HA Adaptive Lighting Model)
# ---------------------------------------------------------------------------


def parse_hhmm(val: str | None) -> datetime.time | None:
    if not val or ":" not in str(val):
        return None
    try:
        parts = str(val).strip().split(":")
        return datetime.time(max(0, min(23, int(parts[0]))), max(0, min(59, int(parts[1]))))
    except Exception:
        return None


def calc_noaa_sun_events(
    d: datetime.date,
    lat: float,
    lon: float,
    tz: datetime.tzinfo,
) -> tuple[datetime.datetime, datetime.datetime, datetime.datetime]:
    """Compute local aware (sunrise, solar_noon, sunset) using NOAA equations."""
    n = d.timetuple().tm_yday
    gamma = 2.0 * math.pi / 365.0 * (n - 1 + 0.5)
    eqtime = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2 * gamma)
        - 0.040849 * math.sin(2 * gamma)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2 * gamma)
        + 0.000907 * math.sin(2 * gamma)
        - 0.002697 * math.cos(3 * gamma)
        + 0.001480 * math.sin(3 * gamma)
    )
    lat_rad = math.radians(max(-65.0, min(65.0, float(lat))))
    zenith = math.radians(90.833)
    cos_ha = (math.cos(zenith) / (math.cos(lat_rad) * math.cos(decl))) - (
        math.tan(lat_rad) * math.tan(decl)
    )
    cos_ha = max(-0.999, min(0.999, cos_ha))
    ha_deg = math.degrees(math.acos(cos_ha))

    noon_utc_min = 720.0 - 4.0 * float(lon) - eqtime
    sunrise_utc_min = noon_utc_min - 4.0 * ha_deg
    sunset_utc_min = noon_utc_min + 4.0 * ha_deg

    base_utc = datetime.datetime(d.year, d.month, d.day, tzinfo=datetime.timezone.utc)
    sr = (base_utc + datetime.timedelta(minutes=sunrise_utc_min)).astimezone(tz)
    sn = (base_utc + datetime.timedelta(minutes=noon_utc_min)).astimezone(tz)
    ss = (base_utc + datetime.timedelta(minutes=sunset_utc_min)).astimezone(tz)
    return sr, sn, ss


class CircadianCalculator:
    """Implements Home Assistant basnijholt/adaptive-lighting parabolic solar curve."""

    @staticmethod
    def day_anchors(
        d: datetime.date,
        lat: float,
        lon: float,
        tz: datetime.tzinfo,
        min_sunset_hhmm: str | None = "18:30",
        max_sunrise_hhmm: str | None = None,
    ) -> list[tuple[str, float]]:
        sr, _, ss = calc_noaa_sun_events(d, lat, lon, tz)
        next_sr, _, _ = calc_noaa_sun_events(d + datetime.timedelta(days=1), lat, lon, tz)

        max_sr_t = parse_hhmm(max_sunrise_hhmm)
        if max_sr_t is not None:
            clamp_sr = datetime.datetime.combine(d, max_sr_t, tzinfo=tz)
            if sr > clamp_sr:
                sr = clamp_sr
            clamp_next_sr = datetime.datetime.combine(
                d + datetime.timedelta(days=1), max_sr_t, tzinfo=tz
            )
            if next_sr > clamp_next_sr:
                next_sr = clamp_next_sr

        min_ss_t = parse_hhmm(min_sunset_hhmm)
        if min_ss_t is not None:
            clamp_ss = datetime.datetime.combine(d, min_ss_t, tzinfo=tz)
            if ss < clamp_ss:
                ss = clamp_ss

        # Ensure strict ordering sunrise < noon < sunset < midnight
        if ss <= sr + datetime.timedelta(hours=2):
            ss = sr + datetime.timedelta(hours=2)
        noon = sr + (ss - sr) / 2
        if next_sr <= ss + datetime.timedelta(hours=1):
            next_sr = ss + datetime.timedelta(hours=4)
        midnight = ss + (next_sr - ss) / 2

        return [
            ("sunrise", sr.timestamp()),
            ("solar_noon", noon.timestamp()),
            ("sunset", ss.timestamp()),
            ("solar_midnight", midnight.timestamp()),
        ]

    @classmethod
    def sun_position(
        cls,
        dt: datetime.datetime,
        lat: float,
        lon: float,
        min_sunset_hhmm: str | None = "18:30",
        max_sunrise_hhmm: str | None = None,
    ) -> float:
        tz = dt.tzinfo or datetime.datetime.now().astimezone().tzinfo
        d = dt.date()
        events: list[tuple[str, float]] = []
        for delta in (-2, -1, 0, 1):
            events.extend(
                cls.day_anchors(
                    d + datetime.timedelta(days=delta),
                    lat,
                    lon,
                    tz,
                    min_sunset_hhmm=min_sunset_hhmm,
                    max_sunrise_hhmm=max_sunrise_hhmm,
                )
            )
        events.sort(key=lambda item: item[1])
        ts_list = [ts for _, ts in events]
        target_ts = dt.timestamp()
        idx = bisect.bisect(ts_list, target_ts)
        idx = max(1, min(len(events) - 1, idx))
        _, prev_ts = events[idx - 1]
        next_ev, next_ts = events[idx]

        if abs(next_ts - prev_ts) < 1.0:
            return 0.0

        h, x = (prev_ts, next_ts) if next_ev in ("sunset", "sunrise") else (next_ts, prev_ts)
        k = 1.0 if next_ev in ("sunset", "solar_noon") else -1.0
        ratio = (target_ts - h) / (h - x)
        val = k * (1.0 - (ratio * ratio))
        return max(-1.0, min(1.0, val))

    @classmethod
    def brightness_pct(
        cls,
        dt: datetime.datetime,
        *,
        min_bri: int,
        max_bri: int,
        sleep_bri: int,
        is_sleep: bool,
        lat: float,
        lon: float,
        min_sunset_hhmm: str | None = "18:30",
        max_sunrise_hhmm: str | None = None,
    ) -> int:
        if is_sleep:
            return max(1, min(100, int(sleep_bri)))
        pos = cls.sun_position(
            dt,
            lat=lat,
            lon=lon,
            min_sunset_hhmm=min_sunset_hhmm,
            max_sunrise_hhmm=max_sunrise_hhmm,
        )
        if pos > 0:
            return max(1, min(100, int(max_bri)))
        lo = max(1, min(100, int(min_bri)))
        hi = max(lo, min(100, int(max_bri)))
        val = lo + (hi - lo) * (1.0 + pos)
        return max(1, min(100, round(val)))

    @classmethod
    def color_temp_mireds(
        cls,
        dt: datetime.datetime,
        *,
        min_mireds: int = 153,
        max_mireds: int = 454,
        day_kelvin: int = 4800,
        sunset_kelvin: int = 2700,
        night_kelvin: int = 2200,
        is_sleep: bool = False,
        lat: float = 51.0,
        lon: float = 10.0,
        min_sunset_hhmm: str | None = "18:30",
        max_sunrise_hhmm: str | None = None,
    ) -> int:
        """Compute Home Assistant adaptive-lighting solar color temperature in mireds."""
        lo_m = max(140, int(min_mireds))
        hi_m = max(lo_m + 1, int(max_mireds))
        if is_sleep:
            return hi_m
        pos = cls.sun_position(
            dt,
            lat=lat,
            lon=lon,
            min_sunset_hhmm=min_sunset_hhmm,
            max_sunrise_hhmm=max_sunrise_hhmm,
        )
        if pos >= 0.0:
            kelvin = sunset_kelvin + (day_kelvin - sunset_kelvin) * pos
        else:
            kelvin = night_kelvin + (sunset_kelvin - night_kelvin) * (1.0 + pos)
        mireds = round(1_000_000 / max(1500.0, float(kelvin)))
        return max(lo_m, min(hi_m, mireds))


# ---------------------------------------------------------------------------
# Color Space Conversions & IKEA / KAJPLATS Device Fingerprinting
# ---------------------------------------------------------------------------


def mireds_to_kelvin(mireds: int | float) -> int:
    return max(1500, min(10000, round(1_000_000 / max(1.0, float(mireds)))))


def kelvin_to_mireds(kelvin: int | float) -> int:
    return max(140, min(600, round(1_000_000 / max(1000.0, float(kelvin)))))


def hs_to_xy(hue_deg: float, sat_pct: float) -> tuple[int, int]:
    """Convert HomeKit (Hue 0..360, Saturation 0..100) to ZCL CIE 1931 XY (0..65279)."""
    h = (float(hue_deg) % 360.0) / 360.0
    s = max(0.0, min(100.0, float(sat_pct))) / 100.0
    r_srgb, g_srgb, b_srgb = colorsys.hsv_to_rgb(h, s, 1.0)

    def _lin(c: float) -> float:
        return ((c + 0.055) / 1.055) ** 2.4 if c > 0.04045 else c / 12.92

    r, g, b = _lin(r_srgb), _lin(g_srgb), _lin(b_srgb)
    X = r * 0.664511 + g * 0.154324 + b * 0.162028
    Y = r * 0.283881 + g * 0.668433 + b * 0.047685
    Z = r * 0.000088 + g * 0.072310 + b * 0.986039
    total = X + Y + Z
    if total <= 1e-6:
        x, y = 0.3127, 0.3290
    else:
        x, y = X / total, Y / total
    return (
        max(0, min(65279, round(x * 65535))),
        max(0, min(65279, round(y * 65535))),
    )


def xy_to_hs(zb_x: int, zb_y: int) -> tuple[float, float]:
    """Convert ZCL CIE 1931 XY (0..65535) to HomeKit (Hue 0..360, Saturation 0..100)."""
    x = max(0.0001, min(0.9999, float(zb_x) / 65535.0))
    y = max(0.0001, min(0.9999, float(zb_y) / 65535.0))
    z = max(0.0, 1.0 - x - y)
    Y = 1.0
    X = (Y / y) * x
    Z = (Y / y) * z

    r = X * 1.656492 - Y * 0.354851 - Z * 0.255038
    g = -X * 0.707196 + Y * 1.655397 + Z * 0.036152
    b = X * 0.051713 - Y * 0.121364 + Z * 1.011530

    def _gamma(c: float) -> float:
        c = max(0.0, c)
        return 12.92 * c if c <= 0.0031308 else 1.055 * (c ** (1.0 / 2.4)) - 0.055

    r, g, b = _gamma(r), _gamma(g), _gamma(b)
    mx = max(r, g, b)
    if mx > 1.0:
        r, g, b = r / mx, g / mx, b / mx
    h, s, _ = colorsys.rgb_to_hsv(max(0.0, min(1.0, r)), max(0.0, min(1.0, g)), max(0.0, min(1.0, b)))
    return round(h * 360.0, 1), round(s * 100.0, 1)


def kelvin_to_hs(kelvin: float) -> tuple[float, float]:
    """Tanner Helland approximation matching Home Assistant color_temperature_to_hs for iOS Home UI."""
    tmp = max(1000.0, min(40000.0, float(kelvin))) / 100.0
    if tmp <= 66.0:
        r = 255.0
        g = 99.4708025861 * math.log(max(1.0, tmp)) - 161.1195681661
        b = 0.0 if tmp <= 19.0 else 138.5177312231 * math.log(tmp - 10.0) - 305.0447927307
    else:
        r = 329.698727446 * ((tmp - 60.0) ** -0.1332047592)
        g = 288.1221695283 * ((tmp - 60.0) ** -0.0755148492)
        b = 255.0
    r = max(0.0, min(255.0, r)) / 255.0
    g = max(0.0, min(255.0, g)) / 255.0
    b = max(0.0, min(255.0, b)) / 255.0
    h, s, _ = colorsys.rgb_to_hsv(r, g, b)
    return round(h * 360.0, 1), round(s * 100.0, 1)


def hs_to_hex(hue_deg: float, sat_pct: float) -> str:
    r, g, b = colorsys.hsv_to_rgb((float(hue_deg) % 360.0) / 360.0, max(0.0, min(100.0, float(sat_pct))) / 100.0, 1.0)
    return f"#{round(r * 255):02x}{round(g * 255):02x}{round(b * 255):02x}"


def sanitize_zb_str(val: Any) -> str:
    """Strip NUL bytes and non-printable chars (e.g. Telink KAJPLATS 'LED Light0x07C2\\x00')."""
    if val is None:
        return ""
    raw = str(val).replace("\x00", "")
    return "".join(ch for ch in raw if ch.isprintable()).strip()


IKEA_LIGHT_KEYWORDS = (
    "KAJPLATS",
    "TRADFRI",
    "ICPSHC",
    "VARMBLIXT",
    "ORMANAS",
    "JETSTROM",
    "STOFTMOLN",
    "PILSKOTT",
    "NYMANE",
    "FLOALT",
    "GUNNARP",
    "LEPTITER",
    "SILVERGLANS",
    "MYRVARV",
    "NORRFLY",
    "MITTLED",
    "SKYDRAG",
    "YTBERG",
    "TVARDRAG",
    "TRETAKT",
    "INSPELNING",
    "GRILLPLATS",
    "TOFSMYGGA",
)


def identify_zigbee_light_profile(
    device: Any,
    endpoint: Any,
    *,
    color_caps_raw: int | None = None,
    min_mireds_raw: int | None = None,
    max_mireds_raw: int | None = None,
) -> dict[str, Any]:
    """
    Detect IKEA / KAJPLATS light capabilities and quirks using ZHA & Zigbee2MQTT fingerprints.
    Handles:
    - Silabs KAJPLATS in hidden Zigbee mode reporting empty model='' & manufacturer=''
    - Telink KAJPLATS reporting manufacturer='LED Light0x07C2\\x00' & device_type=0x0102 for WS bulbs
    - Classic IKEA TRADFRI / ORMANAS / VARMBLIXT / STOFTMOLN bulbs, panels, strips & drivers
    """
    raw_manuf = sanitize_zb_str(getattr(device, "manufacturer", None))
    raw_model = sanitize_zb_str(getattr(device, "model", None))
    manuf_up = raw_manuf.upper()
    model_up = raw_model.upper()

    node_desc = getattr(device, "node_desc", None)
    manuf_code = getattr(node_desc, "manufacturer_code", None)
    in_clusters = getattr(endpoint, "in_clusters", {}) or {}
    has_color_cluster = Color.cluster_id in in_clusters
    has_lightlink = LightLink.cluster_id in in_clusters
    has_gp_ep = 242 in (getattr(device, "endpoints", {}) or {})
    profile_id = getattr(endpoint, "profile_id", None)
    dev_type = getattr(endpoint, "device_type", None)

    # Structural fingerprint for KAJPLATS bulbs reporting empty Basic strings (ZHA #4686 / Z2M #30211)
    kajplats_fingerprint = (
        not raw_model
        and not raw_manuf
        and has_color_cluster
        and profile_id == 0x0104
        and (has_lightlink or has_gp_ep or manuf_code in (4169, 4476, 4417))
    )
    is_kajplats = (
        "KAJPLATS" in model_up
        or "0X07C2" in manuf_up
        or kajplats_fingerprint
    )
    is_ikea = (
        is_kajplats
        or "IKEA" in manuf_up
        or manuf_code in (4476, 4169)
        or any(kw in model_up for kw in IKEA_LIGHT_KEYWORDS)
    )

    has_color_temp = False
    has_color = False
    supports_hs = False
    min_mireds = 153
    max_mireds = 454

    if has_color_cluster:
        model_ws_only = (
            (" WS" in f" {model_up}" or model_up.endswith("WS"))
            and "CWS" not in model_up
        )
        model_cws = (
            "CWS" in model_up
            or "VARMBLIXT" in model_up
            or "ORMANAS" in model_up
        )
        dt_ws_only = dev_type in (0x010C, 0x0220)  # 268 / 544 Color Temperature Light
        dt_cws = dev_type in (0x010D, 0x0210)      # 269 / 528 Extended Color Light
        dt_color = dev_type in (0x0102, 0x0200)    # 258 / 512 Color Dimmable Light

        if color_caps_raw is not None and int(color_caps_raw) > 0:
            caps = int(color_caps_raw)
            cap_ct = bool(caps & 0x0010)
            cap_xy = bool(caps & 0x0008)
            cap_hs = bool(caps & 0x0001) or bool(caps & 0x0002)
            has_color_temp = cap_ct or model_ws_only or model_cws or dt_ws_only or dt_cws
            has_color = (cap_xy or cap_hs) and not model_ws_only and not dt_ws_only
            supports_hs = cap_hs or (is_kajplats and has_color)
        else:
            has_color_temp = model_ws_only or model_cws or dt_ws_only or dt_cws or (is_kajplats and not dt_color)
            has_color = (model_cws or dt_cws or dt_color) and not model_ws_only and not dt_ws_only
            if not has_color_temp and not has_color:
                has_color_temp = True
            supports_hs = is_kajplats and has_color

        if (is_kajplats and has_color) or "VARMBLIXT" in model_up:
            max_mireds = 555
        if min_mireds_raw is not None and 100 <= int(min_mireds_raw) <= 450:
            min_mireds = max(140, int(min_mireds_raw))
        if max_mireds_raw is not None and 250 <= int(max_mireds_raw) <= 650:
            max_mireds = min(600, int(max_mireds_raw))
        if max_mireds <= min_mireds:
            max_mireds = max(454, min_mireds + 50)

    if is_kajplats:
        manufacturer_display = "IKEA of Sweden"
        if raw_model:
            model_display = raw_model
        elif has_color:
            model_display = "KAJPLATS CWS (Zigbee Mode)"
        else:
            model_display = "KAJPLATS WS (Zigbee Mode)"
    elif is_ikea:
        manufacturer_display = raw_manuf if raw_manuf and "0X07C2" not in manuf_up else "IKEA of Sweden"
        model_display = raw_model or "IKEA Smart Light"
    else:
        manufacturer_display = raw_manuf or "Zigbee"
        model_display = raw_model or "Smart Light"

    return {
        "is_ikea": is_ikea,
        "is_kajplats": is_kajplats,
        "manufacturer": manufacturer_display[:64],
        "model": model_display[:64],
        "has_color_temp": has_color_temp,
        "has_color": has_color,
        "supports_hs": supports_hs,
        "min_mireds": min_mireds,
        "max_mireds": max_mireds,
        # ZHA #5552 / PR #5863 ForceOnLight: KAJPLATS fw 1.1.20 ignores move_to_level_with_on_off
        # when target_level <= stored_level while off, and drops Color commands sent while off.
        "force_on": is_kajplats,
    }


# ---------------------------------------------------------------------------
# Hardware & Network Discovery Helpers
# ---------------------------------------------------------------------------


def detect_serial_port() -> str:
    if SERIAL_PORT_ENV and os.path.exists(SERIAL_PORT_ENV):
        return SERIAL_PORT_ENV

    for tty_sys in sorted(glob.glob("/sys/bus/usb-serial/devices/ttyUSB*")):
        tty_name = os.path.basename(tty_sys)
        dev_path = f"/dev/{tty_name}"
        real = os.path.realpath(tty_sys)
        cur = real
        for _ in range(5):
            vendor_file = os.path.join(cur, "idVendor")
            if os.path.exists(vendor_file):
                try:
                    with open(vendor_file, "r", encoding="utf-8") as f:
                        if f.read().strip().lower() in ("10c4", "1a86"):
                            return dev_path
                except OSError:
                    pass
                break
            cur = os.path.dirname(cur)

    for pattern in ("/dev/ttyUSB*", "/dev/ttyACM*"):
        matches = sorted(glob.glob(pattern))
        if matches:
            return matches[0]

    return "/dev/ttyUSB0"


def detect_advertised_ips() -> list[str]:
    ips: list[str] = []
    try:
        out = subprocess.check_output(["ip", "-4", "-o", "addr", "show"], text=True)
        lan_ips: list[str] = []
        other_ips: list[str] = []
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 4:
                continue
            ifname = parts[1]
            ip_str = parts[3].split("/")[0]
            try:
                ip_obj = ipaddress.ip_address(ip_str)
            except ValueError:
                continue
            if ip_obj.is_loopback or not ip_obj.is_private:
                continue
            if ifname == "br-lan":
                lan_ips.append(ip_str)
            elif ifname in ("eth0", "apcli0"):
                other_ips.append(ip_str)
        ips = lan_ips + [ip for ip in other_ips if ip not in lan_ips]
    except Exception as exc:
        logger.warning("Could not inspect interfaces via ip: %s", exc)

    if not ips:
        ips = ["192.168.8.1"]
    return ips


# ---------------------------------------------------------------------------
# Persistent Stores (/data/devices.json & /data/settings.json)
# ---------------------------------------------------------------------------


def default_floor_for_name(name: str) -> int:
    return 35 if "kitchen" in name.lower() else 15


class DeviceMetadataStore:
    def __init__(self, path: str) -> None:
        self.path = path
        self.data: dict[str, dict[str, Any]] = {}
        self.load()

    def load(self) -> None:
        if os.path.exists(self.path):
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if isinstance(loaded, dict):
                        self.data = loaded
            except Exception as exc:
                logger.warning("Failed loading %s: %s", self.path, exc)

    def save(self) -> None:
        tmp_path = f"{self.path}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=2, sort_keys=True)
            os.replace(tmp_path, self.path)
        except Exception as exc:
            logger.error("Failed saving %s: %s", self.path, exc)

    def ensure_light(self, key: str, default_name: str) -> dict[str, Any]:
        reserved = {7, AID_CIRCADIAN_SWITCH, AID_SLEEP_SWITCH, AID_SUNRISE_SWITCH}
        if key not in self.data or "aid" not in self.data[key]:
            used_aids = {
                int(v["aid"])
                for v in self.data.values()
                if isinstance(v, dict) and "aid" in v
            }
            aid = 2
            while aid in used_aids or aid in reserved:
                aid += 1
            self.data[key] = {
                "kind": "light",
                "aid": aid,
                "name": default_name,
                "last_on": False,
                "last_brightness": 100,
                "circadian_enabled": True,
                "min_brightness": default_floor_for_name(default_name),
            }
            self.save()
        else:
            entry = self.data[key]
            changed = False
            if "circadian_enabled" not in entry:
                entry["circadian_enabled"] = True
                changed = True
            if "min_brightness" not in entry:
                entry["min_brightness"] = default_floor_for_name(entry.get("name", default_name))
                changed = True
            if changed:
                self.save()
        return self.data[key]

    def ensure_remote(self, key: str, default_name: str) -> dict[str, Any]:
        if key not in self.data or self.data[key].get("kind") != "remote":
            self.data[key] = {
                "kind": "remote",
                "name": default_name,
                "single_target": "all",
                "double_on_target": "auto_1",
                "double_off_target": "auto_2",
            }
            self.save()
        return self.data[key]

    def update(self, key: str, **kwargs: Any) -> None:
        if key in self.data:
            self.data[key].update(kwargs)
            self.save()


DEFAULT_SETTINGS: dict[str, Any] = {
    "circadian": {
        "enabled": True,
        "sleep_mode": False,
        "latitude": 51.0,
        "longitude": 10.0,
        "max_brightness": 100,
        "sleep_brightness": 6,
        "min_sunset_time": "18:30",
        "max_sunrise_time": "08:30",
        "auto_sleep_enabled": False,
        "auto_sleep_start": "22:30",
        "auto_sleep_end": "06:00",
    },
    "sunrise": {
        "enabled": False,
        "wake_time": "07:00",
        "duration_min": 30,
        "peak_brightness": 100,
        "target_light_key": "auto_living",
        "days": [0, 1, 2, 3, 4],
        "last_triggered_date": "",
    },
    "last_auto_backup_date": "",
}


class SettingsStore:
    def __init__(self, path: str) -> None:
        self.path = path
        self.data: dict[str, Any] = json.loads(json.dumps(DEFAULT_SETTINGS))
        self.load()

    def load(self) -> None:
        if os.path.exists(self.path):
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    for section in ("circadian", "sunrise"):
                        if isinstance(loaded.get(section), dict):
                            self.data[section].update(loaded[section])
                    if "last_auto_backup_date" in loaded:
                        self.data["last_auto_backup_date"] = loaded["last_auto_backup_date"]
            except Exception as exc:
                logger.warning("Failed loading %s: %s", self.path, exc)

    def save(self) -> None:
        tmp_path = f"{self.path}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=2, sort_keys=True)
            os.replace(tmp_path, self.path)
        except Exception as exc:
            logger.error("Failed saving %s: %s", self.path, exc)


# ---------------------------------------------------------------------------
# HomeKit Virtual Feature Switch (Circadian / Sleep Mode / Sunrise Alarm)
# ---------------------------------------------------------------------------


class VirtualFeatureSwitch(Accessory):
    category = CATEGORY_SWITCH

    def __init__(
        self,
        driver: AccessoryDriver,
        display_name: str,
        *,
        aid: int,
        serial_suffix: str,
        initial_on: bool,
        on_toggle: Any,
    ) -> None:
        super().__init__(driver, display_name, aid=aid)
        self._on_toggle = on_toggle
        self.set_info_service(
            manufacturer="Beryl Smart Lighting",
            model="Virtual Feature Switch",
            serial_number=f"BERYL-{serial_suffix}",
            firmware_revision="1.2",
        )
        serv = self.add_preload_service("Switch")
        self.char_on = serv.configure_char(
            "On",
            value=int(bool(initial_on)),
            setter_callback=self._handle_hk_set,
        )

    def _handle_hk_set(self, value: Any) -> None:
        self.driver.loop.create_task(self._on_toggle(bool(value), from_hk=True))

    def sync_state(self, state: bool) -> None:
        try:
            self.char_on.set_value(int(bool(state)))
        except Exception:
            pass


# ---------------------------------------------------------------------------
# HomeKit Lightbulb Accessory Mapped to a Zigbee Light / Driver Endpoint
# ---------------------------------------------------------------------------


class ClusterAttrListener:
    def __init__(self, light: "ZigbeeLightAccessory", cluster_kind: str) -> None:
        self.light = light
        self.cluster_kind = cluster_kind

    def attribute_updated(self, attrid: Any, value: Any, *args: Any) -> None:
        self.light.handle_zigbee_attr(self.cluster_kind, attrid, value)


class ZigbeeLightAccessory(Accessory):
    category = CATEGORY_LIGHTBULB

    def __init__(
        self,
        driver: AccessoryDriver,
        controller: "ZigbeeHomeKitController",
        key: str,
        device: Any,
        endpoint: Any,
        meta: dict[str, Any],
        profile: dict[str, Any],
    ) -> None:
        display_name = meta.get("name") or f"Light {key[-5:]}"
        super().__init__(driver, display_name, aid=int(meta["aid"]))

        self.controller = controller
        self.key = key
        self.zigpy_device = device
        self.endpoint = endpoint
        self.ieee_str = str(device.ieee)
        self.ep_id = endpoint.endpoint_id

        self.on_off_cluster = endpoint.in_clusters.get(OnOff.cluster_id)
        self.level_cluster = endpoint.in_clusters.get(LevelControl.cluster_id)
        self.color_cluster = endpoint.in_clusters.get(Color.cluster_id)
        self.identify_cluster = endpoint.in_clusters.get(Identify.cluster_id)

        self.has_brightness: bool = self.level_cluster is not None
        self.has_color_temp: bool = bool(profile.get("has_color_temp")) and self.color_cluster is not None
        self.has_color: bool = bool(profile.get("has_color")) and self.color_cluster is not None
        self.supports_hs: bool = bool(profile.get("supports_hs"))
        self.min_mireds: int = int(profile.get("min_mireds", 153))
        self.max_mireds: int = int(profile.get("max_mireds", 454))
        self.force_on: bool = bool(profile.get("force_on", False))
        self.is_kajplats: bool = bool(profile.get("is_kajplats", False))
        self.manufacturer_label: str = str(profile.get("manufacturer") or "IKEA of Sweden")
        self.model_label: str = str(profile.get("model") or "TRADFRI Wireless Driver")

        self.set_info_service(
            manufacturer=self.manufacturer_label[:64],
            model=self.model_label[:64],
            serial_number=f"{self.ieee_str}-{self.ep_id}"[:64],
            firmware_revision="1.3",
        )

        # Match Home Assistant components/homekit/type_lights.py characteristic layout
        chars = ["On"]
        if self.has_brightness:
            chars.append("Brightness")
        if self.has_color:
            chars.extend(["Hue", "Saturation"])
        if self.has_color_temp:
            chars.append("ColorTemperature")
        serv_light = self.add_preload_service("Lightbulb", chars=chars)

        self.is_on: bool = bool(meta.get("last_on", False))
        self.brightness: int = max(1, min(100, int(meta.get("last_brightness", 100))))
        default_cm = "color_temp" if self.has_color_temp else ("hs" if self.has_color else "brightness")
        self.color_mode: str = str(meta.get("last_color_mode", default_cm))
        default_ct = max(self.min_mireds, min(self.max_mireds, 370))
        self.color_temp_mireds: int = max(
            self.min_mireds,
            min(self.max_mireds, int(meta.get("last_color_temp_mireds", default_ct))),
        )
        self.hue: float = max(0.0, min(360.0, float(meta.get("last_hue", 30.0))))
        self.saturation: float = max(0.0, min(100.0, float(meta.get("last_saturation", 75.0))))

        self.circadian_enabled: bool = bool(meta.get("circadian_enabled", True))
        self.min_brightness: int = max(
            1,
            min(100, int(meta.get("min_brightness", default_floor_for_name(display_name)))),
        )
        self.manual_override: bool = False
        self._ignore_attr_until: float = 0.0

        self.char_on = serv_light.configure_char(
            "On",
            value=int(self.is_on),
            setter_callback=self._hk_set_on,
        )
        self.char_brightness = None
        if self.has_brightness:
            self.char_brightness = serv_light.configure_char(
                "Brightness",
                value=self.brightness,
                setter_callback=self._hk_set_brightness,
            )
        self.char_hue = None
        self.char_saturation = None
        if self.has_color:
            self.char_hue = serv_light.configure_char(
                "Hue",
                value=round(self.hue, 0),
                setter_callback=self._hk_set_hue,
            )
            self.char_saturation = serv_light.configure_char(
                "Saturation",
                value=round(self.saturation, 0),
                setter_callback=self._hk_set_saturation,
            )
        self.char_color_temp = None
        if self.has_color_temp:
            self.char_color_temp = serv_light.configure_char(
                "ColorTemperature",
                value=self.color_temp_mireds,
                properties={
                    "minValue": self.min_mireds,
                    "maxValue": self.max_mireds,
                },
                setter_callback=self._hk_set_color_temp,
            )

        self._pending_on: bool | None = None
        self._pending_brightness: int | None = None
        self._pending_color_temp: int | None = None
        self._pending_hue: float | None = None
        self._pending_saturation: float | None = None
        self._flush_task: asyncio.Task[None] | None = None
        self._cmd_lock = asyncio.Lock()

        self._attach_cluster_listeners()

    def _attach_cluster_listeners(self) -> None:
        if self.on_off_cluster is not None:
            self.on_off_cluster.add_listener(ClusterAttrListener(self, "on_off"))
        if self.level_cluster is not None:
            self.level_cluster.add_listener(ClusterAttrListener(self, "level"))
        if self.color_cluster is not None:
            self.color_cluster.add_listener(ClusterAttrListener(self, "color"))

    def rebind_endpoint(self, device: Any, endpoint: Any) -> None:
        self.zigpy_device = device
        self.endpoint = endpoint
        self.on_off_cluster = endpoint.in_clusters.get(OnOff.cluster_id)
        self.level_cluster = endpoint.in_clusters.get(LevelControl.cluster_id)
        self.color_cluster = endpoint.in_clusters.get(Color.cluster_id)
        self.identify_cluster = endpoint.in_clusters.get(Identify.cluster_id)
        self._attach_cluster_listeners()

    def _hk_set_on(self, value: Any) -> None:
        self._pending_on = bool(value)
        self._schedule_flush()

    def _hk_set_brightness(self, value: Any) -> None:
        self._pending_brightness = max(0, min(100, int(value)))
        self._schedule_flush()

    def _hk_set_color_temp(self, value: Any) -> None:
        # Newest color mode wins (Home Assistant type_lights.py pattern)
        self._pending_hue = None
        self._pending_saturation = None
        self._pending_color_temp = max(self.min_mireds, min(self.max_mireds, int(value)))
        self._schedule_flush()

    def _hk_set_hue(self, value: Any) -> None:
        self._pending_color_temp = None
        self._pending_hue = max(0.0, min(360.0, float(value)))
        self._schedule_flush()

    def _hk_set_saturation(self, value: Any) -> None:
        self._pending_color_temp = None
        self._pending_saturation = max(0.0, min(100.0, float(value)))
        self._schedule_flush()

    def _schedule_flush(self) -> None:
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = self.driver.loop.create_task(self._debounced_flush())

    async def _debounced_flush(self) -> None:
        await asyncio.sleep(0.045)
        want_on = self._pending_on
        want_bri = self._pending_brightness
        want_ct = self._pending_color_temp
        want_hue = self._pending_hue
        want_sat = self._pending_saturation
        self._pending_on = None
        self._pending_brightness = None
        self._pending_color_temp = None
        self._pending_hue = None
        self._pending_saturation = None

        if want_ct is not None or want_hue is not None or want_sat is not None:
            source = "hk_color"
        elif want_bri is not None:
            source = "hk_slider"
        else:
            source = "hk_toggle"
        await self.apply_state(
            on=want_on,
            brightness=want_bri,
            color_temp_mireds=want_ct,
            hue=want_hue,
            saturation=want_sat,
            source=source,
            notify_hk=False,
        )

    async def apply_state(
        self,
        *,
        on: bool | None = None,
        brightness: int | None = None,
        raw_zb_level: int | None = None,
        color_temp_mireds: int | None = None,
        hue: float | None = None,
        saturation: float | None = None,
        transition_ds: int = 3,
        source: str = "auto",
        notify_hk: bool = True,
    ) -> None:
        """
        Send ZCL commands to the IKEA light/driver and sync state.
        Implements:
        - Home Assistant ZHA ForceOnLight quirk for KAJPLATS (sends explicit OnOff.on()
          after move_to_level_with_on_off and before Color commands so bulbs never stay off
          or drop ColorTemperature/HS updates when target_level <= stored_level).
        - Circadian brightness & color-temperature interception + manual_override tracking.
        """
        is_manual_adjust = source in ("hk_slider", "web_slider", "remote_dim", "hk_color", "web_color")
        is_manual_any = is_manual_adjust or source in ("hk_toggle", "web_toggle", "remote_bare")

        if is_manual_any and self.controller.sunrise_active_key == self.key:
            self.controller.stop_sunrise("Sunrise stopped by manual control")

        has_color_req = color_temp_mireds is not None or hue is not None or saturation is not None
        turning_off = on is False or (brightness is not None and brightness <= 0)
        if turning_off:
            self.manual_override = False
        elif is_manual_adjust:
            self.manual_override = True
        elif (
            on is True
            and brightness is None
            and raw_zb_level is None
            and not has_color_req
            and source in ("hk_toggle", "web_toggle", "remote_bare")
        ):
            # Bare turn-on: clear manual override and apply Circadian brightness + color temp!
            self.manual_override = False
            if self.controller.is_circadian_active_for(self):
                if self.has_brightness:
                    brightness = self.controller.compute_circadian_brightness_for_light(self)
                if self.has_color_temp:
                    color_temp_mireds = self.controller.compute_circadian_color_temp_for_light(self)
                notify_hk = True

        async with self._cmd_lock:
            was_on = self.is_on
            self._ignore_attr_until = time.monotonic() + (transition_ds / 10.0) + 1.5
            try:
                if turning_off:
                    if self.on_off_cluster is not None:
                        await self.on_off_cluster.off()
                    self.is_on = False
                else:
                    if raw_zb_level is not None and self.level_cluster is not None:
                        zbl = max(1, min(254, int(raw_zb_level)))
                        await self.level_cluster.move_to_level_with_on_off(
                            level=zbl,
                            transition_time=transition_ds,
                        )
                        if (self.force_on or (not was_on and self.color_cluster is not None)) and self.on_off_cluster is not None:
                            await self.on_off_cluster.on()
                        self.is_on = True
                        self.brightness = max(1, min(100, round(zbl * 100 / 254)))
                    elif brightness is not None and self.level_cluster is not None:
                        bri = max(1, min(100, int(brightness)))
                        min_zbl = 2 if (self.is_kajplats and bri > 1) else 1
                        zb_level = max(min_zbl, min(254, round(bri * 254 / 100)))
                        await self.level_cluster.move_to_level_with_on_off(
                            level=zb_level,
                            transition_time=transition_ds,
                        )
                        if (self.force_on or (not was_on and self.color_cluster is not None)) and self.on_off_cluster is not None:
                            await self.on_off_cluster.on()
                        self.is_on = True
                        self.brightness = bri
                    elif on is True or (not was_on and has_color_req):
                        if self.on_off_cluster is not None:
                            await self.on_off_cluster.on()
                        self.is_on = True

                    # Send Color commands AFTER the bulb is guaranteed ON (KAJPLATS options=0)
                    if color_temp_mireds is not None and self.has_color_temp and self.color_cluster is not None:
                        ct = max(self.min_mireds, min(self.max_mireds, int(color_temp_mireds)))
                        await self.color_cluster.move_to_color_temp(
                            color_temp_mireds=ct,
                            transition_time=transition_ds,
                        )
                        self.color_temp_mireds = ct
                        self.color_mode = "color_temp"
                    elif (hue is not None or saturation is not None) and self.has_color and self.color_cluster is not None:
                        new_h = max(0.0, min(360.0, float(hue if hue is not None else self.hue)))
                        new_s = max(0.0, min(100.0, float(saturation if saturation is not None else self.saturation)))
                        if self.supports_hs:
                            zb_h = max(0, min(254, round(new_h * 254.0 / 360.0)))
                            zb_s = max(0, min(254, round(new_s * 254.0 / 100.0)))
                            await self.color_cluster.move_to_hue_and_saturation(
                                hue=zb_h,
                                saturation=zb_s,
                                transition_time=transition_ds,
                            )
                        else:
                            cx, cy = hs_to_xy(new_h, new_s)
                            await self.color_cluster.move_to_color(
                                color_x=cx,
                                color_y=cy,
                                transition_time=transition_ds,
                            )
                        self.hue = new_h
                        self.saturation = new_s
                        self.color_mode = "hs"
            except Exception as exc:
                logger.warning("Zigbee command failed for %s: %s", self.display_name, exc)
                raise

            self.controller.store.update(
                self.key,
                last_on=self.is_on,
                last_brightness=self.brightness,
                last_color_mode=self.color_mode,
                last_color_temp_mireds=self.color_temp_mireds,
                last_hue=round(self.hue, 1),
                last_saturation=round(self.saturation, 1),
            )
            if notify_hk:
                self._push_to_homekit()

    def _push_to_homekit(self) -> None:
        try:
            self.char_on.set_value(int(self.is_on))
            if self.char_brightness is not None:
                self.char_brightness.set_value(self.brightness)
            # Set Hue/Saturation BEFORE ColorTemperature so iOS Home renders white swatches properly
            if self.char_hue is not None and self.char_saturation is not None:
                if self.color_mode == "color_temp" and self.has_color_temp:
                    th, ts = kelvin_to_hs(mireds_to_kelvin(self.color_temp_mireds))
                    self.char_hue.set_value(round(th, 0))
                    self.char_saturation.set_value(round(ts, 0))
                else:
                    self.char_hue.set_value(round(self.hue, 0))
                    self.char_saturation.set_value(round(self.saturation, 0))
            if self.char_color_temp is not None and (not self.has_color or self.color_mode == "color_temp"):
                self.char_color_temp.set_value(self.color_temp_mireds)
        except Exception as exc:
            logger.debug("HomeKit notify error for %s: %s", self.display_name, exc)

    def handle_zigbee_attr(self, cluster_kind: str, attrid: Any, value: Any) -> None:
        if time.monotonic() < self._ignore_attr_until or value is None:
            return
        attr_id_int = getattr(attrid, "id", attrid)
        if cluster_kind == "on_off" and attr_id_int == 0x0000:
            new_on = bool(value)
            if new_on != self.is_on:
                self.is_on = new_on
                if not new_on:
                    self.manual_override = False
                self.controller.store.update(self.key, last_on=self.is_on)
                self._push_to_homekit()
        elif cluster_kind == "level" and attr_id_int == 0x0000:
            zb_lvl = int(value)
            if zb_lvl > 0:
                new_bri = max(1, min(100, round(zb_lvl * 100 / 254)))
                if new_bri != self.brightness:
                    self.brightness = new_bri
                    self.controller.store.update(self.key, last_brightness=self.brightness)
                    if self.char_brightness is not None:
                        self.char_brightness.set_value(self.brightness)
        elif cluster_kind == "color":
            if attr_id_int == 0x0007 and self.has_color_temp:
                ct = max(self.min_mireds, min(self.max_mireds, int(value)))
                if ct != self.color_temp_mireds:
                    self.color_temp_mireds = ct
                    if not self.has_color:
                        self.color_mode = "color_temp"
                    self.controller.store.update(
                        self.key,
                        last_color_temp_mireds=self.color_temp_mireds,
                        last_color_mode=self.color_mode,
                    )
                    self._push_to_homekit()
            elif attr_id_int == 0x0008:
                cm_int = int(value)
                self.color_mode = "color_temp" if cm_int == 2 and self.has_color_temp else ("hs" if self.has_color else self.color_mode)
            elif attr_id_int == 0x0000 and self.has_color:
                self.hue = round(max(0, min(254, int(value))) * 360.0 / 254.0, 1)
                self._push_to_homekit()
            elif attr_id_int == 0x0001 and self.has_color:
                self.saturation = round(max(0, min(254, int(value))) * 100.0 / 254.0, 1)
                self._push_to_homekit()

    async def configure_and_poll(self) -> None:
        try:
            if self.on_off_cluster is not None:
                try:
                    await self.on_off_cluster.bind()
                    await self.on_off_cluster.configure_reporting(
                        "on_off", min_interval=1, max_interval=300, reportable_change=1
                    )
                except Exception as exc:
                    logger.debug("OnOff reporting setup note (%s): %s", self.display_name, exc)

                res = await self.on_off_cluster.read_attributes(["on_off"])
                attrs = res[0] if isinstance(res, (list, tuple)) and res else {}
                if "on_off" in attrs and attrs["on_off"] is not None:
                    self.is_on = bool(attrs["on_off"])
                elif 0x0000 in attrs and attrs[0x0000] is not None:
                    self.is_on = bool(attrs[0x0000])

            if self.level_cluster is not None:
                try:
                    await self.level_cluster.bind()
                    await self.level_cluster.configure_reporting(
                        "current_level",
                        min_interval=1,
                        max_interval=300,
                        reportable_change=2,
                    )
                except Exception as exc:
                    logger.debug("Level reporting setup note (%s): %s", self.display_name, exc)

                res = await self.level_cluster.read_attributes(["current_level"])
                attrs = res[0] if isinstance(res, (list, tuple)) and res else {}
                raw_lvl = attrs.get("current_level", attrs.get(0x0000))
                if raw_lvl is not None and int(raw_lvl) > 0:
                    self.brightness = max(1, min(100, round(int(raw_lvl) * 100 / 254)))

            if self.color_cluster is not None and (self.has_color_temp or self.has_color):
                try:
                    await self.color_cluster.bind()
                    if self.has_color_temp:
                        await self.color_cluster.configure_reporting(
                            "color_temperature",
                            min_interval=5,
                            max_interval=600,
                            reportable_change=2,
                        )
                except Exception as exc:
                    logger.debug("Color reporting setup note (%s): %s", self.display_name, exc)

                read_names = ["color_mode"]
                if self.has_color_temp:
                    read_names.append("color_temperature")
                if self.has_color:
                    read_names.extend(
                        ["current_hue", "current_saturation"] if self.supports_hs else ["current_x", "current_y"]
                    )
                try:
                    res = await self.color_cluster.read_attributes(read_names)
                    cattrs = res[0] if isinstance(res, (list, tuple)) and res else {}
                    cm_val = cattrs.get("color_mode", cattrs.get(0x0008))
                    if cm_val is not None:
                        if not self.has_color or int(cm_val) == 2:
                            self.color_mode = "color_temp"
                        elif self.has_color:
                            self.color_mode = "hs"
                    ct_val = cattrs.get("color_temperature", cattrs.get(0x0007))
                    if ct_val is not None and self.has_color_temp and int(ct_val) > 0:
                        self.color_temp_mireds = max(self.min_mireds, min(self.max_mireds, int(ct_val)))
                    if self.has_color:
                        if self.supports_hs:
                            ch = cattrs.get("current_hue", cattrs.get(0x0000))
                            cs = cattrs.get("current_saturation", cattrs.get(0x0001))
                            if ch is not None and cs is not None:
                                self.hue = round(max(0, min(254, int(ch))) * 360.0 / 254.0, 1)
                                self.saturation = round(max(0, min(254, int(cs))) * 100.0 / 254.0, 1)
                        else:
                            cx = cattrs.get("current_x", cattrs.get(0x0003))
                            cy = cattrs.get("current_y", cattrs.get(0x0004))
                            if cx is not None and cy is not None:
                                self.hue, self.saturation = xy_to_hs(int(cx), int(cy))
                except Exception as exc:
                    logger.debug("Color poll note (%s): %s", self.display_name, exc)

            self.controller.store.update(
                self.key,
                last_on=self.is_on,
                last_brightness=self.brightness,
                last_color_mode=self.color_mode,
                last_color_temp_mireds=self.color_temp_mireds,
                last_hue=round(self.hue, 1),
                last_saturation=round(self.saturation, 1),
            )
            self._push_to_homekit()
            logger.info(
                "Synced %s: on=%s brightness=%d%% mode=%s",
                self.display_name,
                self.is_on,
                self.brightness,
                self.color_mode,
            )
        except Exception as exc:
            logger.info("Initial poll deferred for %s: %s", self.display_name, exc)

    async def identify_blink(self) -> None:
        if self.identify_cluster is not None:
            try:
                await self.identify_cluster.identify(identify_time=4)
                return
            except Exception:
                pass
        was_on = self.is_on
        await self.apply_state(on=not was_on, source="identify")
        await asyncio.sleep(0.6)
        await self.apply_state(on=was_on, source="identify")

    def to_dict(self) -> dict[str, Any]:
        last_seen = getattr(self.zigpy_device, "last_seen", None)
        if isinstance(last_seen, datetime.datetime):
            last_seen_ts: float | None = round(last_seen.timestamp(), 1)
        elif isinstance(last_seen, (int, float)):
            last_seen_ts = round(float(last_seen), 1)
        else:
            last_seen_ts = None

        target_ct_mireds = (
            self.controller.compute_circadian_color_temp_for_light(self)
            if self.has_color_temp
            else None
        )
        return {
            "key": self.key,
            "aid": self.aid,
            "ieee": self.ieee_str,
            "endpoint_id": self.ep_id,
            "name": self.display_name,
            "manufacturer": self.manufacturer_label,
            "model": self.model_label,
            "is_kajplats": self.is_kajplats,
            "on": self.is_on,
            "brightness": self.brightness,
            "has_brightness": self.has_brightness,
            "has_color_temp": self.has_color_temp,
            "has_color": self.has_color,
            "color_mode": self.color_mode,
            "color_temp_mireds": self.color_temp_mireds,
            "color_temp_kelvin": mireds_to_kelvin(self.color_temp_mireds),
            "min_mireds": self.min_mireds,
            "max_mireds": self.max_mireds,
            "hue": round(self.hue, 1),
            "saturation": round(self.saturation, 1),
            "color_hex": hs_to_hex(self.hue, self.saturation),
            "circadian_enabled": self.circadian_enabled,
            "min_brightness": self.min_brightness,
            "manual_override": self.manual_override,
            "target_circadian": self.controller.compute_circadian_brightness_for_light(self),
            "target_circadian_kelvin": mireds_to_kelvin(target_ct_mireds) if target_ct_mireds else None,
            "lqi": getattr(self.zigpy_device, "lqi", None),
            "rssi": getattr(self.zigpy_device, "rssi", None),
            "last_seen": last_seen_ts,
        }


# ---------------------------------------------------------------------------
# Zigbee Remote Control Wrapper (IKEA BILRESA, RODRET, STYRBAR & TRADFRI)
# ---------------------------------------------------------------------------


REMOTE_MODEL_LABELS: dict[str, str] = {
    "09B9": "BILRESA Dual-Switch (09B9)",
    "09BA": "BILRESA Scroll Wheel (09BA)",
    "RODRET DIMMER": "RODRET Wireless Dimmer",
    "REMOTE CONTROL N2": "STYRBAR Remote Control",
    "SOMRIG SHORTCUT BUTTON": "SOMRIG Shortcut Button",
    "TRADFRI ON/OFF SWITCH": "TRÅDFRI On/Off Switch",
}


class ZigbeeRemoteDevice:
    def __init__(
        self,
        controller: "ZigbeeHomeKitController",
        key: str,
        device: Any,
        meta: dict[str, Any],
    ) -> None:
        self.controller = controller
        self.key = key
        self.zigpy_device = device
        self.ieee_str = str(device.ieee)
        self.name: str = meta.get("name") or f"IKEA Remote {self.ieee_str[-5:]}"
        self.single_target: str = meta.get("single_target", "all")
        self.double_on_target: str = meta.get("double_on_target", "auto_1")
        self.double_off_target: str = meta.get("double_off_target", "auto_2")
        self.last_action: str | None = None
        self.last_action_time: str | None = None
        self._dim_task: asyncio.Task[None] | None = None

    async def configure_remote(self) -> None:
        for ep_id, ep in sorted(self.zigpy_device.endpoints.items()):
            if ep_id in (0, 242):
                continue
            for cid in (OnOff.cluster_id, LevelControl.cluster_id, Scenes.cluster_id):
                out_cl = ep.out_clusters.get(cid)
                if out_cl is not None:
                    try:
                        await out_cl.bind()
                    except Exception:
                        pass
            pwr = ep.in_clusters.get(PowerConfiguration.cluster_id)
            if pwr is not None:
                try:
                    await pwr.bind()
                except Exception:
                    pass

    def stop_dimming(self) -> None:
        if self._dim_task is not None and not self._dim_task.done():
            self._dim_task.cancel()
        self._dim_task = None

    def start_dimming(self, direction: int) -> None:
        self.stop_dimming()
        self._dim_task = self.controller.loop.create_task(self._dim_loop(direction))

    async def _dim_loop(self, direction: int) -> None:
        try:
            targets = self.controller.resolve_target_lights(self.single_target)
            if not targets:
                return
            active = [l for l in targets if l.is_on and l.has_brightness]
            if not active:
                if direction > 0:
                    active = [l for l in targets if l.has_brightness]
                    for l in active:
                        l.brightness = 5
                else:
                    return
            for _ in range(14):
                coros = []
                for l in active:
                    next_bri = max(3, min(100, l.brightness + (14 * direction)))
                    coros.append(
                        l.apply_state(
                            brightness=next_bri,
                            transition_ds=3,
                            source="remote_dim",
                            notify_hk=True,
                        )
                    )
                await asyncio.gather(*coros, return_exceptions=True)
                await asyncio.sleep(0.32)
        except asyncio.CancelledError:
            return

    def to_dict(self) -> dict[str, Any]:
        model_raw = sanitize_zb_str(getattr(self.zigpy_device, "model", None)) or "Remote"
        model_display = REMOTE_MODEL_LABELS.get(model_raw.upper(), model_raw)
        return {
            "key": self.key,
            "ieee": self.ieee_str,
            "name": self.name,
            "manufacturer": sanitize_zb_str(getattr(self.zigpy_device, "manufacturer", None)) or "IKEA",
            "model": model_display,
            "single_target": self.single_target,
            "double_on_target": self.double_on_target,
            "double_off_target": self.double_off_target,
            "last_action": self.last_action,
            "last_action_time": self.last_action_time,
            "lqi": getattr(self.zigpy_device, "lqi", None),
        }


# ---------------------------------------------------------------------------
# Main Zigbee + HomeKit + Circadian + Sunrise + Web UI Controller
# ---------------------------------------------------------------------------


class ZigpyAppListener:
    def __init__(self, controller: "ZigbeeHomeKitController") -> None:
        self.controller = controller

    def device_joined(self, device: Any) -> None:
        ieee_str = str(device.ieee)
        self.controller._recently_joined[ieee_str] = time.monotonic()
        self.controller._init_retries.pop(ieee_str, None)
        logger.info("Zigbee device joining: IEEE=%s NWK=0x%04x", device.ieee, device.nwk)
        self.controller.record_event(f"Device joining ({device.ieee}) — interviewing...")

    def device_initialized(self, device: Any, *, new: bool = False) -> None:
        ieee_str = str(device.ieee)
        joined_ts = self.controller._recently_joined.pop(ieee_str, None)
        self.controller._init_retries.pop(ieee_str, None)
        is_new = bool(new or (joined_ts is not None and (time.monotonic() - joined_ts) < 300.0))
        logger.info(
            "Zigbee device initialized: IEEE=%s model=%r manufacturer=%r (new=%s)",
            device.ieee,
            getattr(device, "model", None),
            getattr(device, "manufacturer", None),
            is_new,
        )
        self.controller.loop.create_task(self.controller.register_zigbee_device(device, is_new=is_new))

    def device_init_failure(self, device: Any) -> None:
        """Retry Zigbee interview on transient timeout (Home Assistant ZHA pattern)."""
        self.controller.loop.create_task(self.controller.handle_device_init_failure(device))

    def handle_message(
        self,
        device: Any,
        profile: int,
        cluster: int,
        src_ep: int,
        dst_ep: int,
        message: bytes,
    ) -> None:
        self.controller.handle_raw_zcl_message(device, cluster, src_ep, message)

    def device_left(self, device: Any) -> None:
        logger.info("Zigbee device left network: %s", device.ieee)
        self.controller.record_event(f"Device left network: {device.ieee}")

    def device_removed(self, device: Any) -> None:
        logger.info("Zigbee device removed: %s", device.ieee)
        self.controller.record_event(f"Device removed: {device.ieee}")


class ZigbeeHomeKitController:
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        os.makedirs(DATA_DIR, exist_ok=True)
        os.makedirs(AUTO_BACKUP_DIR, exist_ok=True)
        self.store = DeviceMetadataStore(DEVICES_JSON_PATH)
        self.settings = SettingsStore(SETTINGS_JSON_PATH)

        self.serial_port: str = detect_serial_port()
        self.advertised_ips: list[str] = detect_advertised_ips()
        self.zb_app: ControllerApplication | None = None
        self.hk_driver: AccessoryDriver | None = None
        self.hk_bridge: Bridge | None = None
        self.web_runner: web.AppRunner | None = None

        self.sw_circadian: VirtualFeatureSwitch | None = None
        self.sw_sleep: VirtualFeatureSwitch | None = None
        self.sw_sunrise: VirtualFeatureSwitch | None = None

        self.lights: dict[str, ZigbeeLightAccessory] = {}
        self.remotes: dict[str, ZigbeeRemoteDevice] = {}
        self._dedup_tsn: dict[tuple[str, int, int], float] = {}
        self._recently_joined: dict[str, float] = {}
        self._init_retries: dict[str, int] = {}

        self.permit_join_until: float = 0.0
        self.radio_ready: bool = False
        self.radio_error: str | None = None
        self.events: list[dict[str, Any]] = []

        # Background tasks, Sunrise & KAJPLATS Smart-Plug Power-Cycler state
        self._bg_scheduler_task: asyncio.Task[None] | None = None
        self._sunrise_task: asyncio.Task[None] | None = None
        self._kajplats_cycle_task: asyncio.Task[None] | None = None
        self.kajplats_cycle_status: str | None = None
        self.sunrise_active_key: str | None = None
        self.sunrise_progress_pct: int = 0
        self.sunrise_is_demo: bool = False
        self._prev_auto_sleep_window: bool | None = None

    def record_event(self, message: str) -> None:
        logger.info(message)
        self.events.insert(
            0,
            {
                "time": time.strftime("%H:%M:%S"),
                "message": message,
            },
        )
        del self.events[30:]

    async def start(self) -> None:
        await self._start_web_server()
        await self._start_zigbee()
        await self._start_homekit()

        for light in list(self.lights.values()):
            self.loop.create_task(light.configure_and_poll())

        self._bg_scheduler_task = self.loop.create_task(self._scheduler_loop())

    # -----------------------------------------------------------------------
    # Circadian & Sunrise Logic
    # -----------------------------------------------------------------------

    def local_now(self) -> datetime.datetime:
        return datetime.datetime.now().astimezone()

    def is_circadian_active_for(self, light: ZigbeeLightAccessory) -> bool:
        c = self.settings.data["circadian"]
        return bool(c.get("enabled", True)) and bool(light.circadian_enabled)

    def compute_circadian_brightness_for_light(
        self,
        light: ZigbeeLightAccessory,
        dt: datetime.datetime | None = None,
    ) -> int:
        c = self.settings.data["circadian"]
        when = dt or self.local_now()
        return CircadianCalculator.brightness_pct(
            when,
            min_bri=light.min_brightness,
            max_bri=int(c.get("max_brightness", 100)),
            sleep_bri=int(c.get("sleep_brightness", 6)),
            is_sleep=bool(c.get("sleep_mode", False)),
            lat=float(c.get("latitude", 51.0)),
            lon=float(c.get("longitude", 10.0)),
            min_sunset_hhmm=c.get("min_sunset_time") or None,
            max_sunrise_hhmm=c.get("max_sunrise_time") or None,
        )

    def compute_circadian_color_temp_for_light(
        self,
        light: ZigbeeLightAccessory,
        dt: datetime.datetime | None = None,
    ) -> int:
        c = self.settings.data["circadian"]
        when = dt or self.local_now()
        return CircadianCalculator.color_temp_mireds(
            when,
            min_mireds=light.min_mireds,
            max_mireds=light.max_mireds,
            is_sleep=bool(c.get("sleep_mode", False)),
            lat=float(c.get("latitude", 51.0)),
            lon=float(c.get("longitude", 10.0)),
            min_sunset_hhmm=c.get("min_sunset_time") or None,
            max_sunrise_hhmm=c.get("max_sunrise_time") or None,
        )

    def compute_curve_preview_24h(self, min_bri: int = 15) -> list[dict[str, Any]]:
        """Generate 49 points (00:00..24:00 every 30m) for the UI SVG chart."""
        c = self.settings.data["circadian"]
        now = self.local_now()
        tz = now.tzinfo
        day_start = datetime.datetime(now.year, now.month, now.day, 0, 0, tzinfo=tz)
        pts: list[dict[str, Any]] = []
        for step in range(49):
            t_pt = day_start + datetime.timedelta(minutes=30 * step)
            is_slp = False
            if c.get("auto_sleep_enabled"):
                is_slp = self._in_hhmm_window(
                    t_pt.time(),
                    c.get("auto_sleep_start", "22:30"),
                    c.get("auto_sleep_end", "06:00"),
                )
            b = CircadianCalculator.brightness_pct(
                t_pt,
                min_bri=min_bri,
                max_bri=int(c.get("max_brightness", 100)),
                sleep_bri=int(c.get("sleep_brightness", 6)),
                is_sleep=is_slp,
                lat=float(c.get("latitude", 51.0)),
                lon=float(c.get("longitude", 10.0)),
                min_sunset_hhmm=c.get("min_sunset_time") or None,
                max_sunrise_hhmm=c.get("max_sunrise_time") or None,
            )
            pts.append({"hour": round(step * 0.5, 1), "brightness": b})
        return pts

    @staticmethod
    def _in_hhmm_window(now_t: datetime.time, start_str: str, end_str: str) -> bool:
        st = parse_hhmm(start_str)
        et = parse_hhmm(end_str)
        if st is None or et is None:
            return False
        if st <= et:
            return st <= now_t < et
        return now_t >= st or now_t < et

    async def set_circadian_enabled(self, enabled: bool, *, from_hk: bool = False) -> None:
        self.settings.data["circadian"]["enabled"] = bool(enabled)
        self.settings.save()
        if not from_hk and self.sw_circadian is not None:
            self.sw_circadian.sync_state(enabled)
        self.record_event(f"Circadian Lighting {'ENABLED' if enabled else 'DISABLED'}")
        if enabled:
            for l in self.lights.values():
                if l.circadian_enabled:
                    l.manual_override = False
            await self.apply_circadian_to_active_lights(transition_ds=15, force=True)

    async def set_sleep_mode(self, sleep_on: bool, *, from_hk: bool = False) -> None:
        self.settings.data["circadian"]["sleep_mode"] = bool(sleep_on)
        self.settings.save()
        if not from_hk and self.sw_sleep is not None:
            self.sw_sleep.sync_state(sleep_on)
        self.record_event(f"Sleep Mode {'ON' if sleep_on else 'OFF'}")
        for l in self.lights.values():
            if l.circadian_enabled:
                l.manual_override = False
        if self.settings.data["circadian"].get("enabled", True) or sleep_on:
            await self.apply_circadian_to_active_lights(transition_ds=15, force=True)

    async def set_sunrise_enabled(self, enabled: bool, *, from_hk: bool = False) -> None:
        self.settings.data["sunrise"]["enabled"] = bool(enabled)
        self.settings.save()
        if not from_hk and self.sw_sunrise is not None:
            self.sw_sunrise.sync_state(enabled)
        self.record_event(
            f"Sunrise Wake-Up Alarm {'ARMED (' + self.settings.data['sunrise'].get('wake_time', '07:00') + ')' if enabled else 'DISARMED'}"
        )
        if not enabled and self.sunrise_active_key and not self.sunrise_is_demo:
            self.stop_sunrise("Sunrise alarm disarmed")

    async def apply_circadian_to_active_lights(
        self,
        *,
        transition_ds: int = 40,
        force: bool = False,
    ) -> None:
        c = self.settings.data["circadian"]
        if not c.get("enabled", True) and not c.get("sleep_mode", False):
            return
        coros = []
        for light in self.lights.values():
            if not light.is_on or not light.has_brightness:
                continue
            if not light.circadian_enabled and not c.get("sleep_mode", False):
                continue
            if light.manual_override and not force:
                continue
            if self.sunrise_active_key == light.key:
                continue
            target = self.compute_circadian_brightness_for_light(light)
            want_ct: int | None = None
            if light.has_color_temp and (force or light.color_mode == "color_temp"):
                ct_target = self.compute_circadian_color_temp_for_light(light)
                if force or abs(ct_target - light.color_temp_mireds) >= 4:
                    want_ct = ct_target
            if force or abs(target - light.brightness) >= 2 or want_ct is not None:
                coros.append(
                    light.apply_state(
                        brightness=target,
                        color_temp_mireds=want_ct,
                        transition_ds=transition_ds,
                        source="circadian",
                        notify_hk=True,
                    )
                )
        if coros:
            await asyncio.gather(*coros, return_exceptions=True)

    def resolve_sunrise_light(self) -> ZigbeeLightAccessory | None:
        ordered = self.sorted_lights()
        if not ordered:
            return None
        spec = self.settings.data["sunrise"].get("target_light_key", "auto_living")
        if spec in self.lights:
            return self.lights[spec]
        for l in ordered:
            lname = l.display_name.lower()
            if "living" in lname or "wardrobe" in lname:
                return l
        return ordered[0]

    def start_sunrise(self, *, demo: bool = False) -> ZigbeeLightAccessory:
        light = self.resolve_sunrise_light()
        if light is None:
            raise RuntimeError("No paired lights available for Sunrise")
        self.stop_sunrise()
        self.sunrise_active_key = light.key
        self.sunrise_progress_pct = 0
        self.sunrise_is_demo = demo
        self._sunrise_task = self.loop.create_task(self._run_sunrise_ramp(light, demo=demo))
        return light

    def stop_sunrise(self, reason: str | None = None) -> None:
        if self._sunrise_task is not None and not self._sunrise_task.done():
            self._sunrise_task.cancel()
        self._sunrise_task = None
        was_active = self.sunrise_active_key is not None
        self.sunrise_active_key = None
        self.sunrise_progress_pct = 0
        self.sunrise_is_demo = False
        if was_active and reason:
            self.record_event(reason)

    async def _run_sunrise_ramp(self, light: ZigbeeLightAccessory, *, demo: bool = False) -> None:
        sr_cfg = self.settings.data["sunrise"]
        total_seconds = 60.0 if demo else max(60.0, float(sr_cfg.get("duration_min", 30)) * 60.0)
        step_interval = 2.0 if demo else 12.0
        peak_pct = max(10, min(100, int(sr_cfg.get("peak_brightness", 100))))
        peak_zb = max(10, min(254, round(peak_pct * 254 / 100)))

        try:
            # Automatically exit Sleep Mode when morning Sunrise begins
            if not demo and self.settings.data["circadian"].get("sleep_mode"):
                await self.set_sleep_mode(False, from_hk=False)

            light.manual_override = False
            mode_label = "60s Demo Sunrise" if demo else f"{int(total_seconds // 60)}m Sunrise Wake-Up"
            self.record_event(f"Starting {mode_label} on '{light.display_name}' (1% -> {peak_pct}%)")

            t0 = time.monotonic()
            while True:
                elapsed = time.monotonic() - t0
                progress = min(1.0, elapsed / total_seconds)
                self.sunrise_progress_pct = round(progress * 100)

                # Perceptual power curve (p^2.2) using full 1..254 Zigbee PWM resolution
                zb_lvl = max(1, min(peak_zb, round(1 + (peak_zb - 1) * (progress ** 2.2))))
                ct_step: int | None = None
                if light.has_color_temp:
                    start_m = light.max_mireds
                    end_m = max(light.min_mireds, min(light.max_mireds, 285))
                    ct_step = round(start_m + (end_m - start_m) * (progress ** 1.4))
                trans_ds = int(step_interval * 10)
                await light.apply_state(
                    raw_zb_level=zb_lvl,
                    color_temp_mireds=ct_step,
                    transition_ds=trans_ds,
                    source="sunrise",
                    notify_hk=True,
                )

                if progress >= 1.0:
                    break
                await asyncio.sleep(step_interval)

            self.record_event(f"Sunrise complete on '{light.display_name}' ({peak_pct}%)!")
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning("Sunrise ramp error: %s", exc)
        finally:
            if self.sunrise_active_key == light.key:
                self.sunrise_active_key = None
                self.sunrise_progress_pct = 0
                self.sunrise_is_demo = False

    async def _scheduler_loop(self) -> None:
        """Runs every 15s: checks Sunrise alarm trigger, Auto-Sleep window, Circadian ticks, and daily backup."""
        last_circadian_tick = 0.0
        while True:
            try:
                await asyncio.sleep(15.0)
                now = self.local_now()
                today_str = now.strftime("%Y-%m-%d")

                # 1. Check Auto-Sleep schedule transitions
                c_cfg = self.settings.data["circadian"]
                if c_cfg.get("auto_sleep_enabled"):
                    in_win = self._in_hhmm_window(
                        now.time(),
                        c_cfg.get("auto_sleep_start", "22:30"),
                        c_cfg.get("auto_sleep_end", "06:00"),
                    )
                    if self._prev_auto_sleep_window is not None and in_win != self._prev_auto_sleep_window:
                        await self.set_sleep_mode(in_win, from_hk=False)
                    self._prev_auto_sleep_window = in_win
                else:
                    self._prev_auto_sleep_window = None

                # 2. Check Sunrise Wake-Up trigger (starts `duration_min` before `wake_time`)
                sr_cfg = self.settings.data["sunrise"]
                if (
                    sr_cfg.get("enabled")
                    and self.sunrise_active_key is None
                    and sr_cfg.get("last_triggered_date") != today_str
                ):
                    wake_t = parse_hhmm(sr_cfg.get("wake_time", "07:00"))
                    if wake_t is not None:
                        wake_dt = datetime.datetime.combine(now.date(), wake_t, tzinfo=now.tzinfo)
                        dur_min = max(1, int(sr_cfg.get("duration_min", 30)))
                        start_dt = wake_dt - datetime.timedelta(minutes=dur_min)
                        # Note: check weekday of wake_dt so a 00:15 wake-up starting at 23:45 still matches
                        allowed_days = sr_cfg.get("days", [0, 1, 2, 3, 4])
                        if wake_dt.weekday() in allowed_days:
                            diff_s = (now - start_dt).total_seconds()
                            if 0.0 <= diff_s <= 90.0:
                                sr_cfg["last_triggered_date"] = today_str
                                self.settings.save()
                                self.start_sunrise(demo=False)

                # 3. Periodic Circadian smooth update every 75s
                mono = time.monotonic()
                if mono - last_circadian_tick >= 75.0:
                    last_circadian_tick = mono
                    await self.apply_circadian_to_active_lights(transition_ds=50, force=False)

                # 4. Automatic daily rolling backup on router (/data/auto_backups)
                if self.settings.data.get("last_auto_backup_date") != today_str and self.radio_ready:
                    self.create_auto_router_backup(today_str)
                    self.settings.data["last_auto_backup_date"] = today_str
                    self.settings.save()

            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.warning("Scheduler loop error: %s", exc)

    # -----------------------------------------------------------------------
    # Atomic Online Backup & Restore
    # -----------------------------------------------------------------------

    def build_backup_tar_bytes(self) -> bytes:
        buf = io.BytesIO()
        with tempfile.TemporaryDirectory() as td:
            if os.path.exists(ZIGBEE_DB_PATH):
                src = sqlite3.connect(ZIGBEE_DB_PATH)
                dst = sqlite3.connect(os.path.join(td, "zigbee.db"))
                src.backup(dst)
                dst.close()
                src.close()
            for fn in ("devices.json", "settings.json", "homekit.state"):
                p = os.path.join(DATA_DIR, fn)
                if os.path.exists(p):
                    shutil.copy2(p, os.path.join(td, fn))
            with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                for fn in sorted(os.listdir(td)):
                    tf.add(os.path.join(td, fn), arcname=fn)
        return buf.getvalue()

    def create_auto_router_backup(self, date_str: str) -> None:
        try:
            os.makedirs(AUTO_BACKUP_DIR, exist_ok=True)
            raw = self.build_backup_tar_bytes()
            out_path = os.path.join(AUTO_BACKUP_DIR, f"auto-{date_str}.tar.gz")
            with open(out_path, "wb") as f:
                f.write(raw)
            # Keep only 3 most recent auto-backups (~18 KB total)
            snaps = sorted(glob.glob(os.path.join(AUTO_BACKUP_DIR, "auto-*.tar.gz")))
            for old in snaps[:-3]:
                with contextlib.suppress(OSError):
                    os.remove(old)
        except Exception as exc:
            logger.warning("Auto-backup error: %s", exc)

    # -----------------------------------------------------------------------
    # Zigbee & HomeKit Startup
    # -----------------------------------------------------------------------

    async def _start_zigbee(self) -> None:
        self.serial_port = detect_serial_port()
        self.record_event(f"Connecting to Sonoff Zigbee dongle on {self.serial_port}...")

        cfg = {
            "database_path": ZIGBEE_DB_PATH,
            "device": {
                "path": self.serial_port,
                "baudrate": SERIAL_BAUDRATE,
                "flow_control": None,
            },
            "network": {
                "channel": ZIGBEE_CHANNEL,
                "channels": [15, 20, 25, 11],
            },
            "ota": {
                "providers": [],
            },
        }

        for attempt in range(1, 5):
            try:
                self.zb_app = await ControllerApplication.new(
                    dict(cfg),
                    auto_form=True,
                    start_radio=True,
                )
                self.zb_app.add_listener(ZigpyAppListener(self))

                for gid in BILRESA_DEFAULT_GROUPS:
                    try:
                        await self.zb_app.subscribe_to_multicast_group(t.Group(gid), endpoint_id=1)
                    except Exception as exc:
                        logger.debug("Multicast group %d subscribe note: %s", gid, exc)

                self.radio_ready = True
                self.radio_error = None
                net = self.zb_app.state.network_info
                self.record_event(
                    f"Zigbee coordinator online (Channel {net.channel}, PAN 0x{net.pan_id:04X})"
                )
                break
            except Exception as exc:
                self.radio_error = str(exc)
                logger.error("Zigbee startup attempt %d/4 failed: %s", attempt, exc)
                if attempt < 4:
                    await asyncio.sleep(3)
                    self.serial_port = detect_serial_port()

    async def _start_homekit(self) -> None:
        self.advertised_ips = detect_advertised_ips()
        logger.info(
            "Starting HomeKit Bridge '%s' on port %d (advertising %s)",
            BRIDGE_NAME,
            HAP_PORT,
            self.advertised_ips,
        )

        self.hk_driver = AccessoryDriver(
            address=self.advertised_ips[0],
            listen_address="0.0.0.0",
            advertised_address=self.advertised_ips,
            interface_choice=InterfaceChoice.All,
            port=HAP_PORT,
            pincode=HAP_PINCODE,
            persist_file=HOMEKIT_STATE_PATH,
            loop=self.loop,
        )
        self.hk_bridge = Bridge(self.hk_driver, BRIDGE_NAME)
        self.hk_bridge.set_info_service(
            manufacturer="GL.iNet + Sonoff",
            model="GL-MT3000 Zigbee Bridge",
            serial_number="MT3000-MG24",
            firmware_revision="1.2.0",
        )

        # Register virtual HomeKit switches (Circadian, Sleep Mode, Sunrise Alarm)
        c_cfg = self.settings.data["circadian"]
        sr_cfg = self.settings.data["sunrise"]
        self.sw_circadian = VirtualFeatureSwitch(
            self.hk_driver,
            "Circadian Lighting",
            aid=AID_CIRCADIAN_SWITCH,
            serial_suffix="CIRCADIAN",
            initial_on=bool(c_cfg.get("enabled", True)),
            on_toggle=self.set_circadian_enabled,
        )
        self.sw_sleep = VirtualFeatureSwitch(
            self.hk_driver,
            "Sleep Mode",
            aid=AID_SLEEP_SWITCH,
            serial_suffix="SLEEP",
            initial_on=bool(c_cfg.get("sleep_mode", False)),
            on_toggle=self.set_sleep_mode,
        )
        self.sw_sunrise = VirtualFeatureSwitch(
            self.hk_driver,
            "Sunrise Alarm",
            aid=AID_SUNRISE_SWITCH,
            serial_suffix="SUNRISE",
            initial_on=bool(sr_cfg.get("enabled", False)),
            on_toggle=self.set_sunrise_enabled,
        )
        self.hk_bridge.add_accessory(self.sw_circadian)
        self.hk_bridge.add_accessory(self.sw_sleep)
        self.hk_bridge.add_accessory(self.sw_sunrise)

        if self.zb_app is not None:
            for dev in list(self.zb_app.devices.values()):
                if dev.nwk == 0x0000:
                    continue
                await self.register_zigbee_device(dev, is_new=False, notify_mdns=False)

        self.hk_driver.add_accessory(self.hk_bridge)
        if os.path.exists(HOMEKIT_STATE_PATH):
            try:
                self.hk_driver.load()
            except Exception as exc:
                logger.warning("Could not load existing HomeKit state, starting fresh: %s", exc)

        await self.hk_driver.async_start()
        paired = bool(self.hk_driver.state.paired)
        self.record_event(
            f"Apple HomeKit ready on port {HAP_PORT} ({'Paired with iPhone' if paired else 'Ready to pair in Apple Home'})"
        )

    async def handle_device_init_failure(self, device: Any) -> None:
        ieee_str = str(device.ieee)
        attempt = self._init_retries.get(ieee_str, 0) + 1
        self._init_retries[ieee_str] = attempt
        if attempt <= 3:
            self.record_event(f"Interview retry {attempt}/3 for {ieee_str}...")
            await asyncio.sleep(1.5 * attempt)
            if not getattr(device, "is_initialized", False):
                device.schedule_initialize()
            return

        self._init_retries.pop(ieee_str, None)
        has_usable_ep = any(
            ep_id not in (0, 242)
            and (
                OnOff.cluster_id in getattr(ep, "in_clusters", {})
                or OnOff.cluster_id in getattr(ep, "out_clusters", {})
                or LevelControl.cluster_id in getattr(ep, "out_clusters", {})
            )
            for ep_id, ep in getattr(device, "endpoints", {}).items()
        )
        if has_usable_ep:
            self.record_event(f"Partial interview succeeded for {ieee_str} — registering device")
            if self.zb_app is not None and getattr(device, "original_signature", None) is None:
                with contextlib.suppress(Exception):
                    device = self.zb_app._finalize_device(device)
            await self.register_zigbee_device(device, is_new=True, notify_mdns=True)
        else:
            self.record_event(f"Interview failed for {ieee_str} — move closer to Beryl AX and retry")

    async def _probe_endpoint_profile(
        self,
        device: Any,
        ep: Any,
        existing_meta: dict[str, Any] | None,
    ) -> dict[str, Any]:
        color_cl = getattr(ep, "in_clusters", {}).get(Color.cluster_id)
        caps_raw: int | None = None
        min_m_raw: int | None = None
        max_m_raw: int | None = None

        if existing_meta and existing_meta.get("caps_probed"):
            caps_raw = existing_meta.get("color_caps_raw")
            min_m_raw = existing_meta.get("min_mireds")
            max_m_raw = existing_meta.get("max_mireds")
        elif color_cl is not None:
            with contextlib.suppress(Exception):
                caps_raw = color_cl.get("color_capabilities")
                min_m_raw = color_cl.get("color_temp_physical_min")
                max_m_raw = color_cl.get("color_temp_physical_max")
            if caps_raw is None:
                try:
                    res = await asyncio.wait_for(
                        color_cl.read_attributes(
                            [
                                "color_capabilities",
                                "color_temp_physical_min",
                                "color_temp_physical_max",
                                "options",
                            ]
                        ),
                        timeout=4.0,
                    )
                    attrs = res[0] if isinstance(res, (list, tuple)) and res else {}
                    caps_raw = attrs.get("color_capabilities", attrs.get(0x400A))
                    min_m_raw = attrs.get("color_temp_physical_min", attrs.get(0x400B))
                    max_m_raw = attrs.get("color_temp_physical_max", attrs.get(0x400C))
                except Exception as exc:
                    logger.debug("Color capability probe note (%s): %s", device.ieee, exc)

        prof = identify_zigbee_light_profile(
            device,
            ep,
            color_caps_raw=int(caps_raw) if caps_raw is not None else None,
            min_mireds_raw=int(min_m_raw) if min_m_raw is not None else None,
            max_mireds_raw=int(max_m_raw) if max_m_raw is not None else None,
        )
        prof["color_caps_raw"] = int(caps_raw) if caps_raw is not None else None
        return prof

    async def register_zigbee_device(
        self,
        device: Any,
        *,
        is_new: bool = False,
        notify_mdns: bool = True,
    ) -> None:
        if getattr(device, "nwk", 0) == 0x0000:
            return
        if self.hk_driver is None or self.hk_bridge is None:
            return

        light_eps = [
            ep
            for ep_id, ep in sorted(device.endpoints.items())
            if ep_id not in (0, 242) and OnOff.cluster_id in getattr(ep, "in_clusters", {})
        ]

        if light_eps:
            added_any = False
            for idx, ep in enumerate(light_eps):
                key = f"{device.ieee}:{ep.endpoint_id}"
                if key in self.lights:
                    acc = self.lights[key]
                    acc.rebind_endpoint(device, ep)
                    self.loop.create_task(acc.configure_and_poll())
                    continue

                existing_meta = self.store.data.get(key)
                profile = await self._probe_endpoint_profile(device, ep, existing_meta)

                light_num = len(self.lights) + 1
                if profile["is_kajplats"]:
                    default_name = f"KAJPLATS Light {light_num}"
                elif profile["is_ikea"]:
                    default_name = f"IKEA Light {light_num}"
                elif profile["model"] and profile["model"] != "Smart Light":
                    default_name = f"{profile['model'][:20]} {light_num}"
                else:
                    default_name = f"Smart Light {light_num}"
                if len(light_eps) > 1:
                    default_name = f"{default_name} ({idx + 1})"

                meta = self.store.ensure_light(key, default_name)
                if Color.cluster_id in getattr(ep, "in_clusters", {}):
                    self.store.update(
                        key,
                        caps_probed=True,
                        color_caps_raw=profile.get("color_caps_raw"),
                        has_color_temp=profile["has_color_temp"],
                        has_color=profile["has_color"],
                        supports_hs=profile["supports_hs"],
                        min_mireds=profile["min_mireds"],
                        max_mireds=profile["max_mireds"],
                    )

                acc = ZigbeeLightAccessory(
                    self.hk_driver,
                    self,
                    key,
                    device,
                    ep,
                    meta,
                    profile,
                )
                self.lights[key] = acc
                self.hk_bridge.add_accessory(acc)
                added_any = True
                kind_tag = (
                    "Color + White Spectrum"
                    if acc.has_color
                    else ("White Spectrum" if acc.has_color_temp else "Dimmable")
                )
                self.record_event(
                    f"Added {kind_tag} light '{acc.display_name}' ({acc.model_label}) to Apple HomeKit!"
                )
                if notify_mdns:
                    self.loop.create_task(acc.configure_and_poll())

            if added_any and notify_mdns and self.hk_driver.advertiser is not None:
                self.hk_driver.state.increment_config_version()
                self.hk_driver.async_persist()
                self.hk_driver.async_update_advertisement()
            return

        remote_eps = [
            ep
            for ep_id, ep in sorted(device.endpoints.items())
            if ep_id not in (0, 242)
            and (
                OnOff.cluster_id in getattr(ep, "out_clusters", {})
                or LevelControl.cluster_id in getattr(ep, "out_clusters", {})
            )
        ]
        if remote_eps:
            rkey = str(device.ieee)
            model_raw = sanitize_zb_str(getattr(device, "model", ""))
            model_up = model_raw.upper()
            if rkey in self.remotes:
                rem = self.remotes[rkey]
                rem.zigpy_device = device
                if is_new:
                    self.loop.create_task(rem.configure_remote())
                return

            remote_num = len(self.remotes) + 1
            if model_up in ("09B9", "09BA") or "BILRESA" in model_up:
                default_rname = f"BILRESA Remote {remote_num}"
            elif "RODRET" in model_up:
                default_rname = f"RODRET Remote {remote_num}"
            elif "REMOTE CONTROL N2" in model_up or "STYRBAR" in model_up:
                default_rname = f"STYRBAR Remote {remote_num}"
            elif "SOMRIG" in model_up:
                default_rname = f"SOMRIG Button {remote_num}"
            else:
                default_rname = f"IKEA Remote {remote_num}"

            rmeta = self.store.ensure_remote(rkey, default_rname)
            rem = ZigbeeRemoteDevice(self, rkey, device, rmeta)
            self.remotes[rkey] = rem
            self.record_event(f"Paired remote '{rem.name}' ({device.ieee})!")
            self.loop.create_task(rem.configure_remote())

    # -----------------------------------------------------------------------
    # Incoming Remote Button Decoding (BILRESA single, double, hold/release)
    # -----------------------------------------------------------------------

    def sorted_lights(self) -> list[ZigbeeLightAccessory]:
        return sorted(self.lights.values(), key=lambda x: x.aid)

    def resolve_target_lights(self, target_spec: str) -> list[ZigbeeLightAccessory]:
        ordered = self.sorted_lights()
        if not ordered or target_spec == "none":
            return []
        if target_spec == "all":
            return ordered
        if target_spec == "auto_1":
            return [ordered[0]]
        if target_spec == "auto_2":
            return [ordered[1]] if len(ordered) >= 2 else [ordered[0]]
        found = self.lights.get(target_spec)
        return [found] if found else ordered

    def handle_raw_zcl_message(
        self,
        device: Any,
        cluster_id: int,
        src_ep: int,
        raw_bytes: bytes,
    ) -> None:
        if getattr(device, "nwk", 0) == 0x0000 or src_ep in (0, 242):
            return
        rkey = str(device.ieee)
        rem = self.remotes.get(rkey)
        if rem is None:
            return

        try:
            hdr, payload = foundation.ZCLHeader.deserialize(raw_bytes)
        except Exception:
            return

        if not hdr.frame_control.is_cluster:
            return

        now = time.monotonic()
        if len(self._dedup_tsn) > 128:
            cutoff = now - 5.0
            self._dedup_tsn = {k: v for k, v in self._dedup_tsn.items() if v > cutoff}
        dedup_key = (rkey, cluster_id, int(hdr.tsn))
        if now - self._dedup_tsn.get(dedup_key, 0.0) < 1.8:
            return
        self._dedup_tsn[dedup_key] = now

        cmd_id = int(hdr.command_id)
        action: str | None = None

        if cluster_id == OnOff.cluster_id:
            if cmd_id in (0x01, 0x42):
                action = "on"
            elif cmd_id in (0x00, 0x40):
                action = "off"
            elif cmd_id == 0x02:
                action = "toggle"
        elif cluster_id == Scenes.cluster_id:
            if cmd_id == 0x07 and len(payload) >= 2:
                val = int.from_bytes(payload[:2], "little")
                if val == 2:
                    return
                action = "off_double" if val == 257 else "on_double"
        elif cluster_id == LevelControl.cluster_id:
            if cmd_id in (0x00, 0x04) and len(payload) >= 1:
                # BILRESA Scroll Wheel (09BA) sends move_to_level / move_to_level_with_on_off
                lvl_pct = max(1, min(100, round(int(payload[0]) * 100 / 254)))
                action = f"level:{lvl_pct}"
            elif cmd_id in (0x01, 0x05) and len(payload) >= 1:
                move_mode = payload[0]
                action = "hold_up" if move_mode == 0 else "hold_down"
            elif cmd_id in (0x02, 0x06) and len(payload) >= 1:
                step_mode = payload[0]
                action = "step_up" if step_mode == 0 else "step_down"
            elif cmd_id in (0x03, 0x07):
                action = "release"

        if action:
            self.loop.create_task(self._execute_remote_action(rem, action))

    async def _execute_remote_action(self, rem: ZigbeeRemoteDevice, action: str) -> None:
        rem.last_action = action
        rem.last_action_time = time.strftime("%H:%M:%S")
        self.record_event(f"{rem.name}: {action}")

        if action == "hold_up":
            rem.start_dimming(+1)
            return
        if action == "hold_down":
            rem.start_dimming(-1)
            return
        if action == "release":
            rem.stop_dimming()
            return

        rem.stop_dimming()

        if action.startswith("level:"):
            pct = max(1, min(100, int(action.split(":", 1)[1])))
            targets = [l for l in self.resolve_target_lights(rem.single_target) if l.has_brightness]
            await asyncio.gather(
                *(l.apply_state(brightness=pct, source="remote_dim", notify_hk=True) for l in targets),
                return_exceptions=True,
            )
            return

        if action in ("on", "off", "toggle"):
            targets = self.resolve_target_lights(rem.single_target)
            if not targets:
                return
            want_on = (not any(l.is_on for l in targets)) if action == "toggle" else (action == "on")
            await asyncio.gather(
                *(l.apply_state(on=want_on, source="remote_bare", notify_hk=True) for l in targets),
                return_exceptions=True,
            )
        elif action == "on_double":
            targets = self.resolve_target_lights(rem.double_on_target)
            if not targets:
                return
            want_on = not any(l.is_on for l in targets)
            await asyncio.gather(
                *(l.apply_state(on=want_on, source="remote_bare", notify_hk=True) for l in targets),
                return_exceptions=True,
            )
        elif action == "off_double":
            targets = self.resolve_target_lights(rem.double_off_target)
            if not targets:
                return
            want_on = not any(l.is_on for l in targets)
            await asyncio.gather(
                *(l.apply_state(on=want_on, source="remote_bare", notify_hk=True) for l in targets),
                return_exceptions=True,
            )
        elif action in ("step_up", "step_down"):
            delta = 15 if action == "step_up" else -15
            targets = [l for l in self.resolve_target_lights(rem.single_target) if l.has_brightness]
            await asyncio.gather(
                *(
                    l.apply_state(
                        brightness=max(3, min(100, l.brightness + delta)),
                        source="remote_dim",
                        notify_hk=True,
                    )
                    for l in targets
                ),
                return_exceptions=True,
            )

    async def permit_join(self, duration_s: int = 180) -> None:
        if not self.zb_app or not self.radio_ready:
            raise RuntimeError("Zigbee coordinator is not ready")
        duration_s = max(15, min(254, int(duration_s)))
        await self.zb_app.permit(duration_s)
        self.permit_join_until = time.time() + duration_s
        self.record_event(f"Pairing mode OPEN for {duration_s}s!")

    def get_qr_svg(self) -> str:
        if not self.hk_bridge:
            return ""
        uri = self.hk_bridge.xhm_uri()
        buf = io.BytesIO()
        qr = pyqrcode.create(uri)
        qr.svg(buf, scale=5, background="#ffffff", module_color="#111827", quiet_zone=3)
        return buf.getvalue().decode("utf-8")

    # -----------------------------------------------------------------------
    # Web Dashboard & JSON API (aiohttp on port 8088)
    # -----------------------------------------------------------------------

    async def _start_web_server(self) -> None:
        app = web.Application(client_max_size=16 * 1024 * 1024)
        app.router.add_get("/", self._handle_index)
        app.router.add_get("/qr.svg", self._handle_qr_svg)
        app.router.add_get("/api/status", self._handle_status)
        app.router.add_post("/api/permit", self._handle_permit)
        app.router.add_post("/api/light/set", self._handle_light_set)
        app.router.add_post("/api/light/identify", self._handle_light_identify)
        app.router.add_post("/api/light/rename", self._handle_light_rename)
        app.router.add_post("/api/light/circadian", self._handle_light_circadian)
        app.router.add_post("/api/light/remove", self._handle_light_remove)
        app.router.add_post("/api/remote/config", self._handle_remote_config)
        app.router.add_post("/api/remote/remove", self._handle_remote_remove)
        app.router.add_post("/api/circadian/config", self._handle_circadian_config)
        app.router.add_post("/api/sunrise/config", self._handle_sunrise_config)
        app.router.add_post("/api/sunrise/start", self._handle_sunrise_start)
        app.router.add_post("/api/sunrise/stop", self._handle_sunrise_stop)
        app.router.add_get("/api/backup/download", self._handle_backup_download)
        app.router.add_post("/api/backup/restore", self._handle_backup_restore)
        app.router.add_post("/api/toggle-all", self._handle_toggle_all)
        app.router.add_get("/api/toggle-all", self._handle_toggle_all)
        app.router.add_post("/api/homekit/reset", self._handle_homekit_reset)
        app.router.add_post("/api/kajplats/cycle", self._handle_kajplats_cycle)
        app.router.add_post("/api/kajplats/stop", self._handle_kajplats_stop)

        self.web_runner = web.AppRunner(app, access_log=None)
        await self.web_runner.setup()
        site = web.TCPSite(self.web_runner, "0.0.0.0", WEB_PORT)
        await site.start()
        logger.info("Web UI listening on http://0.0.0.0:%d", WEB_PORT)

    async def _handle_qr_svg(self, request: web.Request) -> web.Response:
        return web.Response(text=self.get_qr_svg(), content_type="image/svg+xml")

    async def _handle_status(self, request: web.Request) -> web.Response:
        now_ts = time.time()
        permit_remaining = max(0, int(self.permit_join_until - now_ts))
        net_info = None
        if self.zb_app and self.radio_ready:
            net = self.zb_app.state.network_info
            node = self.zb_app.state.node_info
            net_info = {
                "ieee": str(node.ieee),
                "channel": net.channel,
                "pan_id": f"0x{net.pan_id:04X}",
                "serial_port": self.serial_port,
            }
        hk_info = None
        if self.hk_driver and self.hk_bridge:
            hk_info = {
                "paired": bool(self.hk_driver.state.paired),
                "pincode": self.hk_driver.state.pincode.decode("ascii"),
                "port": HAP_PORT,
                "xhm_uri": self.hk_bridge.xhm_uri(),
                "advertised_ips": self.advertised_ips,
                "bridge_name": BRIDGE_NAME,
            }

        now_dt = self.local_now()
        c_cfg = self.settings.data["circadian"]
        sr, sn, ss = calc_noaa_sun_events(
            now_dt.date(),
            float(c_cfg.get("latitude", 51.0)),
            float(c_cfg.get("longitude", 10.0)),
            now_dt.tzinfo,
        )
        anchors = dict(
            CircadianCalculator.day_anchors(
                now_dt.date(),
                float(c_cfg.get("latitude", 51.0)),
                float(c_cfg.get("longitude", 10.0)),
                now_dt.tzinfo,
                min_sunset_hhmm=c_cfg.get("min_sunset_time") or None,
                max_sunrise_hhmm=c_cfg.get("max_sunrise_time") or None,
            )
        )
        eff_sunset = datetime.datetime.fromtimestamp(anchors["sunset"], tz=now_dt.tzinfo)
        sample_floor = 15
        ordered = self.sorted_lights()
        if ordered:
            sample_floor = min(l.min_brightness for l in ordered)
        now_target = CircadianCalculator.brightness_pct(
            now_dt,
            min_bri=sample_floor,
            max_bri=int(c_cfg.get("max_brightness", 100)),
            sleep_bri=int(c_cfg.get("sleep_brightness", 6)),
            is_sleep=bool(c_cfg.get("sleep_mode", False)),
            lat=float(c_cfg.get("latitude", 51.0)),
            lon=float(c_cfg.get("longitude", 10.0)),
            min_sunset_hhmm=c_cfg.get("min_sunset_time") or None,
            max_sunrise_hhmm=c_cfg.get("max_sunrise_time") or None,
        )

        sr_target_light = self.resolve_sunrise_light()
        sr_cfg = dict(self.settings.data["sunrise"])
        sr_cfg["active_key"] = self.sunrise_active_key
        sr_cfg["progress_pct"] = self.sunrise_progress_pct
        sr_cfg["is_demo"] = self.sunrise_is_demo
        sr_cfg["resolved_light_name"] = sr_target_light.display_name if sr_target_light else None

        return web.json_response(
            {
                "radio_ready": self.radio_ready,
                "radio_error": self.radio_error,
                "zigbee": net_info,
                "homekit": hk_info,
                "permit_join_remaining": permit_remaining,
                "lights": [l.to_dict() for l in ordered],
                "remotes": [r.to_dict() for r in self.remotes.values()],
                "circadian": {
                    **c_cfg,
                    "now_hhmm": now_dt.strftime("%H:%M"),
                    "now_hour_float": round(now_dt.hour + now_dt.minute / 60.0, 2),
                    "real_sunrise": sr.strftime("%H:%M"),
                    "solar_noon": sn.strftime("%H:%M"),
                    "real_sunset": ss.strftime("%H:%M"),
                    "effective_sunset": eff_sunset.strftime("%H:%M"),
                    "current_target_pct": now_target,
                    "curve_24h": self.compute_curve_preview_24h(min_bri=sample_floor),
                },
                "sunrise": sr_cfg,
                "kajplats_cycle_status": self.kajplats_cycle_status,
                "events": self.events,
            }
        )

    async def _handle_permit(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        duration = int(body.get("duration", 180))
        await self.permit_join(duration)
        return web.json_response({"ok": True, "permit_join_remaining": duration})

    async def _handle_light_set(self, request: web.Request) -> web.Response:
        body = await request.json()
        key = body.get("key", "")
        light = self.lights.get(key)
        if not light:
            raise web.HTTPNotFound(text="Light not found")
        on = body.get("on")
        brightness = body.get("brightness")
        ct_mireds: int | None = None
        if body.get("color_temp_mireds") is not None:
            ct_mireds = int(body["color_temp_mireds"])
        elif body.get("color_temp_kelvin") is not None:
            ct_mireds = kelvin_to_mireds(int(body["color_temp_kelvin"]))

        hue: float | None = float(body["hue"]) if body.get("hue") is not None else None
        saturation: float | None = float(body["saturation"]) if body.get("saturation") is not None else None
        if body.get("color_hex"):
            hx = str(body["color_hex"]).strip().lstrip("#")
            if len(hx) == 6:
                r = int(hx[0:2], 16) / 255.0
                g = int(hx[2:4], 16) / 255.0
                b = int(hx[4:6], 16) / 255.0
                h_f, s_f, _ = colorsys.rgb_to_hsv(r, g, b)
                hue = round(h_f * 360.0, 1)
                saturation = round(s_f * 100.0, 1)

        if ct_mireds is not None or hue is not None or saturation is not None:
            src = "web_color"
        elif brightness is not None:
            src = "web_slider"
        else:
            src = "web_toggle"

        await light.apply_state(
            on=bool(on) if on is not None else None,
            brightness=int(brightness) if brightness is not None else None,
            color_temp_mireds=ct_mireds,
            hue=hue,
            saturation=saturation,
            source=src,
            notify_hk=True,
        )
        return web.json_response({"ok": True, "light": light.to_dict()})

    async def _handle_light_circadian(self, request: web.Request) -> web.Response:
        body = await request.json()
        key = body.get("key", "")
        light = self.lights.get(key)
        if not light:
            raise web.HTTPNotFound(text="Light not found")
        updates: dict[str, Any] = {}
        if "circadian_enabled" in body:
            light.circadian_enabled = bool(body["circadian_enabled"])
            updates["circadian_enabled"] = light.circadian_enabled
            if light.circadian_enabled:
                light.manual_override = False
        if "min_brightness" in body:
            light.min_brightness = max(1, min(100, int(body["min_brightness"])))
            updates["min_brightness"] = light.min_brightness
        if body.get("clear_override"):
            light.manual_override = False
        if updates:
            self.store.update(key, **updates)
        if light.is_on and light.circadian_enabled and not light.manual_override:
            target = self.compute_circadian_brightness_for_light(light)
            ct_target = self.compute_circadian_color_temp_for_light(light) if light.has_color_temp else None
            await light.apply_state(
                brightness=target,
                color_temp_mireds=ct_target,
                transition_ds=15,
                source="circadian",
                notify_hk=True,
            )
        return web.json_response({"ok": True, "light": light.to_dict()})

    async def _handle_light_identify(self, request: web.Request) -> web.Response:
        body = await request.json()
        light = self.lights.get(body.get("key", ""))
        if not light:
            raise web.HTTPNotFound(text="Light not found")
        await light.identify_blink()
        return web.json_response({"ok": True})

    async def _handle_light_rename(self, request: web.Request) -> web.Response:
        body = await request.json()
        key = body.get("key", "")
        new_name = str(body.get("name", "")).strip()[:48]
        light = self.lights.get(key)
        if not light or not new_name:
            raise web.HTTPBadRequest(text="Invalid light or name")
        light.display_name = new_name
        self.store.update(key, name=new_name)
        try:
            info_serv = light.get_service("AccessoryInformation")
            info_serv.configure_char("Name", value=new_name)
        except Exception:
            pass
        if self.hk_driver and self.hk_driver.advertiser is not None:
            self.hk_driver.state.increment_config_version()
            self.hk_driver.async_persist()
            self.hk_driver.async_update_advertisement()
        self.record_event(f"Renamed light to '{new_name}'")
        return web.json_response({"ok": True, "light": light.to_dict()})

    async def _handle_light_remove(self, request: web.Request) -> web.Response:
        body = await request.json()
        key = body.get("key", "")
        light = self.lights.get(key)
        if not light or not self.zb_app:
            raise web.HTTPNotFound(text="Light not found")
        ieee = light.zigpy_device.ieee
        await self.zb_app.remove(ieee)
        self.lights.pop(key, None)
        if self.hk_bridge and light.aid in self.hk_bridge.accessories:
            del self.hk_bridge.accessories[light.aid]
        if self.hk_driver and self.hk_driver.advertiser is not None:
            self.hk_driver.state.increment_config_version()
            self.hk_driver.async_persist()
            self.hk_driver.async_update_advertisement()
        return web.json_response({"ok": True})

    async def _handle_remote_config(self, request: web.Request) -> web.Response:
        body = await request.json()
        key = body.get("key", "")
        rem = self.remotes.get(key)
        if not rem:
            raise web.HTTPNotFound(text="Remote not found")
        updates: dict[str, Any] = {}
        if "name" in body and str(body["name"]).strip():
            rem.name = str(body["name"]).strip()[:48]
            updates["name"] = rem.name
        for field in ("single_target", "double_on_target", "double_off_target"):
            if field in body:
                val = str(body[field])
                setattr(rem, field, val)
                updates[field] = val
        if updates:
            self.store.update(key, **updates)
            self.record_event(f"Updated button mapping for '{rem.name}'")
        return web.json_response({"ok": True, "remote": rem.to_dict()})

    async def _handle_remote_remove(self, request: web.Request) -> web.Response:
        body = await request.json()
        key = body.get("key", "")
        rem = self.remotes.get(key)
        if not rem or not self.zb_app:
            raise web.HTTPNotFound(text="Remote not found")
        rem.stop_dimming()
        await self.zb_app.remove(rem.zigpy_device.ieee)
        self.remotes.pop(key, None)
        return web.json_response({"ok": True})

    async def _handle_circadian_config(self, request: web.Request) -> web.Response:
        body = await request.json()
        c = self.settings.data["circadian"]
        if "enabled" in body:
            await self.set_circadian_enabled(bool(body["enabled"]), from_hk=False)
        if "sleep_mode" in body:
            await self.set_sleep_mode(bool(body["sleep_mode"]), from_hk=False)
        for int_f in ("max_brightness", "sleep_brightness"):
            if int_f in body:
                c[int_f] = max(1, min(100, int(body[int_f])))
        for flt_f in ("latitude", "longitude"):
            if flt_f in body:
                c[flt_f] = round(float(body[flt_f]), 4)
        for str_f in ("min_sunset_time", "max_sunrise_time", "auto_sleep_start", "auto_sleep_end"):
            if str_f in body:
                c[str_f] = str(body[str_f]).strip()
        if "auto_sleep_enabled" in body:
            c["auto_sleep_enabled"] = bool(body["auto_sleep_enabled"])
        self.settings.save()
        await self.apply_circadian_to_active_lights(transition_ds=15, force=False)
        return web.json_response({"ok": True, "circadian": c})

    async def _handle_sunrise_config(self, request: web.Request) -> web.Response:
        body = await request.json()
        sr = self.settings.data["sunrise"]
        if "enabled" in body:
            await self.set_sunrise_enabled(bool(body["enabled"]), from_hk=False)
        if "wake_time" in body and parse_hhmm(body["wake_time"]) is not None:
            sr["wake_time"] = str(body["wake_time"]).strip()
            sr["last_triggered_date"] = ""
        if "duration_min" in body:
            sr["duration_min"] = max(1, min(120, int(body["duration_min"])))
        if "peak_brightness" in body:
            sr["peak_brightness"] = max(10, min(100, int(body["peak_brightness"])))
        if "target_light_key" in body:
            sr["target_light_key"] = str(body["target_light_key"])
        if "days" in body and isinstance(body["days"], list):
            sr["days"] = sorted({int(d) for d in body["days"] if 0 <= int(d) <= 6})
        self.settings.save()
        return web.json_response({"ok": True, "sunrise": sr})

    async def _handle_sunrise_start(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        demo = bool(body.get("demo", False))
        light = self.start_sunrise(demo=demo)
        return web.json_response({"ok": True, "target": light.display_name, "demo": demo})

    async def _handle_sunrise_stop(self, request: web.Request) -> web.Response:
        self.stop_sunrise("Sunrise stopped from dashboard")
        return web.json_response({"ok": True})

    async def _handle_backup_download(self, request: web.Request) -> web.Response:
        raw = self.build_backup_tar_bytes()
        stamp = time.strftime("%Y%m%d-%H%M%S")
        return web.Response(
            body=raw,
            content_type="application/gzip",
            headers={
                "Content-Disposition": f'attachment; filename="beryl-zigbee-backup-{stamp}.tar.gz"'
            },
        )

    async def _handle_backup_restore(self, request: web.Request) -> web.Response:
        reader = await request.multipart()
        field = await reader.next()
        if field is None:
            raise web.HTTPBadRequest(text="Missing archive file")
        data = await field.read(decode=False)
        buf = io.BytesIO(data)
        with tempfile.TemporaryDirectory() as td:
            with tarfile.open(fileobj=buf, mode="r:gz") as tf:
                names = set(tf.getnames())
                allowed = {"zigbee.db", "devices.json", "settings.json", "homekit.state"}
                if not (names & allowed):
                    raise web.HTTPBadRequest(text="Invalid backup archive")
                for member in tf.getmembers():
                    bname = os.path.basename(member.name)
                    if bname in allowed and member.isfile():
                        fobj = tf.extractfile(member)
                        if fobj is not None:
                            with open(os.path.join(td, bname), "wb") as out_f:
                                out_f.write(fobj.read())
            # Remove SQLite WAL/SHM before replacing DB and restarting
            for wal in ("zigbee.db-wal", "zigbee.db-shm"):
                p = os.path.join(DATA_DIR, wal)
                if os.path.exists(p):
                    os.remove(p)
            for bname in os.listdir(td):
                shutil.copy2(os.path.join(td, bname), os.path.join(DATA_DIR, bname))
        self.record_event("Backup restored — restarting bridge...")
        self.loop.call_later(0.5, lambda: os.kill(os.getpid(), signal.SIGTERM))
        return web.json_response({"ok": True})

    async def _handle_toggle_all(self, request: web.Request) -> web.Response:
        if not self.lights:
            return web.json_response({"ok": True, "count": 0})
        any_on = any(l.is_on for l in self.lights.values())
        target = not any_on
        await asyncio.gather(
            *(l.apply_state(on=target, source="web_toggle", notify_hk=True) for l in self.lights.values()),
            return_exceptions=True,
        )
        return web.json_response({"ok": True, "on": target, "count": len(self.lights)})

    async def _handle_homekit_reset(self, request: web.Request) -> web.Response:
        if os.path.exists(HOMEKIT_STATE_PATH):
            os.remove(HOMEKIT_STATE_PATH)
        self.record_event("HomeKit pairing reset — restarting bridge...")
        self.loop.call_later(0.5, lambda: os.kill(os.getpid(), signal.SIGTERM))
        return web.json_response({"ok": True})

    def stop_kajplats_cycle(self, reason: str | None = None) -> None:
        if self._kajplats_cycle_task is not None and not self._kajplats_cycle_task.done():
            self._kajplats_cycle_task.cancel()
        self._kajplats_cycle_task = None
        self.kajplats_cycle_status = None
        if reason:
            self.record_event(reason)

    async def _run_kajplats_plug_cycle(self, plug: ZigbeeLightAccessory, zigbee_cycles: int) -> None:
        """Home Assistant Blueprint-style automated 6x + 12x/15x smart-plug power cycler for KAJPLATS."""
        try:
            await self.permit_join(240)
            self.record_event(f"KAJPLATS auto-cycler started on '{plug.display_name}' (6x reset + {zigbee_cycles}x Zigbee)")
            self.kajplats_cycle_status = "Preparing (turning outlet OFF)..."
            await plug.apply_state(on=False, source="auto", notify_hk=True)
            await asyncio.sleep(1.5)

            for i in range(1, 7):
                self.kajplats_cycle_status = f"Step 1/2 · Factory Reset {i}/6 (ON)"
                await plug.apply_state(on=True, source="auto", notify_hk=True)
                if i < 6:
                    await asyncio.sleep(1.0)
                    self.kajplats_cycle_status = f"Step 1/2 · Factory Reset {i}/6 (OFF)"
                    await plug.apply_state(on=False, source="auto", notify_hk=True)
                    await asyncio.sleep(1.0)
                else:
                    self.kajplats_cycle_status = "Waiting 6s for factory reset flash..."
                    await asyncio.sleep(6.0)

            await plug.apply_state(on=False, source="auto", notify_hk=True)
            await asyncio.sleep(1.5)

            for i in range(1, zigbee_cycles + 1):
                self.kajplats_cycle_status = f"Step 2/2 · Zigbee Mode {i}/{zigbee_cycles} (ON)"
                await plug.apply_state(on=True, source="auto", notify_hk=True)
                if i < zigbee_cycles:
                    await asyncio.sleep(1.0)
                    self.kajplats_cycle_status = f"Step 2/2 · Zigbee Mode {i}/{zigbee_cycles} (OFF)"
                    await plug.apply_state(on=False, source="auto", notify_hk=True)
                    await asyncio.sleep(1.0)

            self.kajplats_cycle_status = "Sequence complete — waiting for KAJPLATS bulb to join..."
            self.record_event("KAJPLATS power-cycle complete — waiting for bulb to join Zigbee...")
            await asyncio.sleep(15.0)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning("KAJPLATS plug cycler error: %s", exc)
            self.record_event(f"KAJPLATS cycler error: {exc}")
        finally:
            self.kajplats_cycle_status = None
            self._kajplats_cycle_task = None

    async def _handle_kajplats_cycle(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        plug_key = str(body.get("plug_key", ""))
        cycles = 15 if int(body.get("cycles", 12)) >= 15 else 12
        plug = self.lights.get(plug_key)
        if not plug:
            raise web.HTTPNotFound(text="Smart plug/switch not found")
        self.stop_kajplats_cycle()
        self._kajplats_cycle_task = self.loop.create_task(self._run_kajplats_plug_cycle(plug, cycles))
        return web.json_response({"ok": True})

    async def _handle_kajplats_stop(self, request: web.Request) -> web.Response:
        self.stop_kajplats_cycle("KAJPLATS smart-plug cycler stopped")
        return web.json_response({"ok": True})

    async def _handle_index(self, request: web.Request) -> web.Response:
        return web.Response(text=DASHBOARD_HTML, content_type="text/html")

    async def shutdown(self) -> None:
        logger.info("Shutting down Zigbee + HomeKit bridge...")
        self.stop_sunrise()
        self.stop_kajplats_cycle()
        if self._bg_scheduler_task is not None:
            self._bg_scheduler_task.cancel()
        for rem in self.remotes.values():
            rem.stop_dimming()
        if self.hk_driver is not None:
            try:
                await self.hk_driver.async_stop()
            except Exception as exc:
                logger.debug("HomeKit stop error: %s", exc)
        if self.zb_app is not None:
            try:
                await self.zb_app.shutdown()
            except Exception as exc:
                logger.debug("Zigbee shutdown error: %s", exc)
        if self.web_runner is not None:
            try:
                await self.web_runner.cleanup()
            except Exception:
                pass


import contextlib  # noqa: E402


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Beryl Zigbee &amp; HomeKit Bridge</title>
<style>
* { box-sizing: border-box; margin: 0; padding: 0; }
body {
  font-family: -apple-system, BlinkMacSystemFont, 'SF Pro Text', 'Segoe UI', sans-serif;
  background: linear-gradient(135deg, #131524 0%, #16213e 100%);
  color: #e5e7eb;
  min-height: 100vh;
  padding: 24px 16px 56px;
}
.wrap { max-width: 860px; margin: 0 auto; display: flex; flex-direction: column; gap: 18px; }
.header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; }
.header h1 { font-size: 1.42rem; font-weight: 700; color: #fff; }
.badge {
  display: inline-flex; align-items: center; gap: 7px;
  padding: 5px 11px; border-radius: 999px; font-size: 0.78rem; font-weight: 600;
  background: rgba(16, 185, 129, 0.15); color: #34d399; border: 1px solid rgba(52, 211, 153, 0.3);
}
.badge.warn { background: rgba(245, 158, 11, 0.16); color: #fbbf24; border-color: rgba(251, 191, 36, 0.3); }
.badge.purple { background: rgba(139, 92, 246, 0.18); color: #c4b5fd; border-color: rgba(167, 139, 250, 0.35); cursor: pointer; }
.dot { width: 8px; height: 8px; border-radius: 50%; background: currentColor; }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 18px; }
.card {
  background: rgba(255, 255, 255, 0.055);
  backdrop-filter: blur(12px);
  border: 1px solid rgba(255, 255, 255, 0.1);
  border-radius: 18px;
  padding: 20px;
  box-shadow: 0 8px 30px rgba(0, 0, 0, 0.25);
}
.card h2 { font-size: 1.03rem; color: #fff; margin-bottom: 8px; display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.sub { font-size: 0.83rem; color: #9ca3af; line-height: 1.45; margin-bottom: 12px; }
.qr-box {
  display: flex; align-items: center; gap: 16px; flex-wrap: wrap;
  background: rgba(0, 0, 0, 0.22); padding: 13px; border-radius: 14px;
}
.qr-box img { width: 120px; height: 120px; border-radius: 10px; background: #fff; flex-shrink: 0; }
.pin-label { font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.08em; color: #9ca3af; }
.pin {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 1.35rem; font-weight: 700; color: #fff; letter-spacing: 0.06em; margin: 3px 0 7px;
}
.btn {
  appearance: none; border: none; cursor: pointer;
  padding: 9px 14px; border-radius: 10px; font-weight: 600; font-size: 0.85rem;
  background: #3b82f6; color: #fff; transition: transform 0.1s, opacity 0.15s; text-decoration: none; display: inline-flex; align-items: center; justify-content: center;
}
.btn:hover { opacity: 0.92; }
.btn:active { transform: scale(0.98); }
.btn.green { background: #10b981; }
.btn.amber { background: #f59e0b; color: #111827; }
.btn.ghost { background: rgba(255,255,255,0.09); color: #d1d5db; font-size: 0.79rem; padding: 6px 11px; }
.btn.danger { background: rgba(239, 68, 68, 0.18); color: #fca5a5; font-size: 0.77rem; padding: 6px 11px; }
.guide-box { background: rgba(0,0,0,0.2); border-radius: 11px; padding: 9px 11px; margin-bottom: 9px; font-size: 0.8rem; color: #cbd5e1; line-height: 1.48; }
.guide-box b { color: #fff; }
.light-list { display: flex; flex-direction: column; gap: 12px; }
.light-row {
  background: rgba(0, 0, 0, 0.22); border: 1px solid rgba(255,255,255,0.08);
  border-radius: 14px; padding: 14px 15px; display: flex; flex-direction: column; gap: 10px;
}
.light-top { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; }
.light-name { font-weight: 600; font-size: 0.98rem; color: #fff; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.light-meta { font-size: 0.75rem; color: #9ca3af; margin-top: 2px; }
.light-actions { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; }
.toggle-btn {
  min-width: 68px; padding: 7px 13px; border-radius: 999px; font-weight: 700; font-size: 0.82rem;
  border: none; cursor: pointer;
  background: rgba(255,255,255,0.12); color: #e5e7eb;
}
.toggle-btn.on { background: #fbbf24; color: #111827; box-shadow: 0 0 16px rgba(251, 191, 36, 0.4); }
.toggle-btn.sleep-on { background: #8b5cf6; color: #fff; box-shadow: 0 0 16px rgba(139, 92, 246, 0.45); }
.slider-row { display: flex; align-items: center; gap: 12px; }
.slider-row input[type=range] { flex: 1; accent-color: #fbbf24; cursor: pointer; }
.slider-row input[type=range].ct-range {
  appearance: none; -webkit-appearance: none; height: 8px; border-radius: 999px;
  background: linear-gradient(90deg, #ff9e2c 0%, #ffd99b 42%, #fff8eb 68%, #cbe4ff 100%);
  outline: none;
}
.slider-row input[type=range].ct-range::-webkit-slider-thumb {
  -webkit-appearance: none; width: 17px; height: 17px; border-radius: 50%;
  background: #fff; border: 2px solid #111827; box-shadow: 0 1px 5px rgba(0,0,0,0.45); cursor: pointer;
}
.bri-val { width: 52px; text-align: right; font-size: 0.82rem; color: #d1d5db; font-variant-numeric: tabular-nums; }
.color-row { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; }
.color-picker {
  width: 30px; height: 26px; border: 1px solid rgba(255,255,255,0.25);
  border-radius: 7px; background: transparent; padding: 0; cursor: pointer;
}
.swatch {
  width: 22px; height: 22px; border-radius: 999px; border: 1.5px solid rgba(255,255,255,0.28);
  cursor: pointer; transition: transform 0.1s;
}
.swatch:hover { transform: scale(1.12); }
.pacer-box {
  border-radius: 12px; padding: 11px 12px; margin-bottom: 10px;
  border: 1px solid rgba(255,255,255,0.14); background: rgba(0,0,0,0.3);
  transition: background 0.12s, border-color 0.12s;
}
.pacer-box.pacer-on {
  background: rgba(251, 191, 36, 0.28); border-color: rgba(251, 191, 36, 0.75);
  box-shadow: 0 0 20px rgba(251, 191, 36, 0.25);
}
.pacer-box.pacer-off {
  background: rgba(15, 23, 42, 0.85); border-color: rgba(148, 163, 184, 0.35);
}
.map-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; margin-top: 4px; }
.map-item label { display: block; font-size: 0.73rem; color: #9ca3af; margin-bottom: 4px; }
.map-item select, .map-item input[type=time], .map-item input[type=number] {
  width: 100%; padding: 7px 9px; border-radius: 9px;
  background: #1f2937; color: #f3f4f6; border: 1px solid rgba(255,255,255,0.15); font-size: 0.83rem;
}
.days-row { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 4px; }
.day-pill {
  padding: 5px 10px; border-radius: 8px; font-size: 0.76rem; font-weight: 600; cursor: pointer;
  background: rgba(255,255,255,0.08); color: #9ca3af; border: 1px solid rgba(255,255,255,0.1);
}
.day-pill.active { background: rgba(251, 191, 36, 0.22); color: #fbbf24; border-color: rgba(251, 191, 36, 0.5); }
.curve-box { background: rgba(0,0,0,0.25); border-radius: 12px; padding: 10px 10px 6px; margin-bottom: 12px; }
.progress-bar { width: 100%; height: 8px; border-radius: 999px; background: rgba(255,255,255,0.1); overflow: hidden; margin-top: 8px; }
.progress-fill { height: 100%; background: linear-gradient(90deg, #f59e0b, #fde047); transition: width 0.5s; }
.empty { text-align: center; padding: 18px 12px; color: #9ca3af; font-size: 0.86rem; }
.events { font-family: ui-monospace, SFMono-Regular, monospace; font-size: 0.77rem; color: #9ca3af; max-height: 140px; overflow-y: auto; display: flex; flex-direction: column; gap: 4px; }
</style>
</head>
<body>
<div class="wrap">
  <div class="header">
    <div>
      <h1>Beryl AX · Smart Lighting &amp; HomeKit</h1>
      <div class="sub" id="radioSub" style="margin:2px 0 0">Connecting to Sonoff Dongle Plus MG24...</div>
    </div>
    <div class="badge" id="radioBadge"><span class="dot"></span><span id="radioStatus">Starting...</span></div>
  </div>

  <!-- LIGHTS -->
  <div class="card">
    <h2>
      <span>Paired Lights (<span id="lightCount">0</span>)</span>
      <button class="btn ghost" onclick="toggleAll()">Toggle All</button>
    </h2>
    <div id="lightsContainer" class="light-list">
      <div class="empty">Loading lights...</div>
    </div>
  </div>

  <!-- CIRCADIAN + SUNRISE -->
  <div class="grid">
    <div class="card">
      <h2>
        <span>Circadian Lighting</span>
        <div style="display:flex;gap:6px">
          <button class="toggle-btn" id="sleepBtn" onclick="toggleSleepMode()">Sleep</button>
          <button class="toggle-btn" id="circBtn" onclick="toggleCircadian()">OFF</button>
        </div>
      </h2>
      <div class="sub" id="circMeta">Calculating solar curve...</div>
      <div class="curve-box" id="curveSvgBox"></div>
      <div class="map-grid">
        <div class="map-item">
          <label>Earliest Sunset (Winter Clamp)</label>
          <input type="time" id="cMinSunset" onfocus="editingInput=true" onblur="editingInput=false" onchange="saveCircadian()">
        </div>
        <div class="map-item">
          <label>Sleep Brightness (%)</label>
          <input type="number" min="1" max="50" id="cSleepBri" onfocus="editingInput=true" onblur="editingInput=false" onchange="saveCircadian()">
        </div>
      </div>
      <div style="margin-top:10px;display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:0.8rem;color:#cbd5e1">
        <label style="display:flex;align-items:center;gap:6px;cursor:pointer">
          <input type="checkbox" id="cAutoSleep" onchange="saveCircadian()"> Auto-Sleep Schedule:
        </label>
        <input type="time" id="cSleepStart" style="background:#1f2937;color:#fff;border:1px solid rgba(255,255,255,0.15);border-radius:7px;padding:4px 6px" onfocus="editingInput=true" onblur="editingInput=false" onchange="saveCircadian()">
        <span>&rarr;</span>
        <input type="time" id="cSleepEnd" style="background:#1f2937;color:#fff;border:1px solid rgba(255,255,255,0.15);border-radius:7px;padding:4px 6px" onfocus="editingInput=true" onblur="editingInput=false" onchange="saveCircadian()">
      </div>
    </div>

    <div class="card">
      <h2>
        <span>Sunrise Wake-Up Light</span>
        <button class="toggle-btn" id="sunriseBtn" onclick="toggleSunriseAlarm()">OFF</button>
      </h2>
      <p class="sub">Smoothly ramps your wardrobe light from a 0.4% ember glow up to full morning brightness by your wake-up time (synced with <b>Sunrise Alarm</b> in Apple Home).</p>
      <div class="map-grid">
        <div class="map-item">
          <label>Full Brightness By</label>
          <input type="time" id="srWakeTime" onfocus="editingInput=true" onblur="editingInput=false" onchange="saveSunrise()">
        </div>
        <div class="map-item">
          <label>Ramp Duration (min)</label>
          <input type="number" min="5" max="90" id="srDuration" onfocus="editingInput=true" onblur="editingInput=false" onchange="saveSunrise()">
        </div>
        <div class="map-item">
          <label>Target Light</label>
          <select id="srTarget" onfocus="editingInput=true" onblur="editingInput=false" onchange="saveSunrise()"></select>
        </div>
        <div class="map-item">
          <label>Peak Brightness (%)</label>
          <input type="number" min="20" max="100" id="srPeak" onfocus="editingInput=true" onblur="editingInput=false" onchange="saveSunrise()">
        </div>
      </div>
      <div style="margin-top:10px">
        <div style="font-size:0.73rem;color:#9ca3af;margin-bottom:4px">Active Wake-Up Days</div>
        <div class="days-row" id="srDaysRow"></div>
      </div>
      <div id="srActiveBox" style="display:none;margin-top:12px;background:rgba(245,158,11,0.14);padding:10px 12px;border-radius:11px">
        <div style="display:flex;justify-content:space-between;align-items:center;font-size:0.82rem;color:#fde68a">
          <span id="srActiveText">Sunrise in progress...</span>
          <button class="btn danger" onclick="stopSunriseNow()">Stop</button>
        </div>
        <div class="progress-bar"><div class="progress-fill" id="srProgressFill" style="width:0%"></div></div>
      </div>
      <div style="display:flex;gap:8px;margin-top:14px;flex-wrap:wrap">
        <button class="btn amber" onclick="startSunriseNow(true)">Test 60s Sunrise Demo</button>
        <button class="btn ghost" onclick="startSunriseNow(false)">Run Full Sunrise Now</button>
      </div>
    </div>
  </div>

  <!-- REMOTES -->
  <div class="card">
    <h2><span>Paired Remotes (<span id="remoteCount">0</span>)</span></h2>
    <p class="sub" style="margin-bottom:10px">Single-press controls both lights together (+ hold to dim); double-press Top or Bottom toggles just one light.</p>
    <div id="remotesContainer" class="light-list"></div>
  </div>

  <!-- PAIRING + HOMEKIT + BACKUP -->
  <div class="grid">
    <div class="card">
      <h2>
        <span>Pair New Devices &amp; Backup</span>
        <span class="badge warn" id="permitBadge" style="display:none"></span>
      </h2>
      <div class="guide-box">
        <b>KAJPLATS Bulb (Hidden Zigbee Mode):</b> Power-cycle <b>6&times;</b> (~1s ON / ~1s OFF) to reset &rarr; wait 5s &rarr; power-cycle <b>12&times;</b> (<b>15&times;</b> on clear filament bulbs) ending <b>ON</b> until it flashes cool white.<br>
        <b>TRÅDFRI / IKEA Zigbee Bulb:</b> Power-cycle <b>6&times;</b> (~1s ON / ~1s OFF) ending <b>ON</b>.<br>
        <b>TRÅDFRI Driver:</b> Hold paperclip in Reset pinhole ~5s.<br>
        <b>BILRESA Switch:</b> Hold middle button ~10s (amber pulses) &rarr; press 4&times; fast &rarr; press 8&times; fast.
      </div>
      <div id="pacerBox" class="pacer-box" style="display:none">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px">
          <div>
            <div id="pacerPhase" style="font-size:0.75rem;color:#cbd5e1">KAJPLATS Switch Pacer</div>
            <div id="pacerAction" style="font-size:1.05rem;font-weight:800;color:#fff;margin-top:2px">Get Ready...</div>
          </div>
          <button class="btn danger" onclick="stopKajplatsHelper()">Stop</button>
        </div>
      </div>
      <button class="btn green" style="width:100%;margin-bottom:8px" id="permitBtn" onclick="startPermit()">Start Pairing (180s)</button>
      <div style="display:flex;gap:7px;flex-wrap:wrap;margin-bottom:12px">
        <button class="btn ghost" style="flex:1" onclick="startKajplatsPacer(12)" title="Matter bulbs (KAJPLATS): 6x reset + 12x switch to hidden Zigbee mode">KAJPLATS 6&times;+12&times;</button>
        <button class="btn ghost" style="flex:1" onclick="startKajplatsPacer(15)" title="Clear filament KAJPLATS bulbs: 6x reset + 15x switch to hidden Zigbee mode">KAJPLATS 6&times;+15&times; (Clear)</button>
        <button class="btn ghost" style="flex:1" onclick="startKajplatsPacer(0)" title="Classic Zigbee bulbs (TRÅDFRI / ORMANÄS / STOFTMOLN): 6x reset &amp; pair">TRÅDFRI 6&times; Pacer</button>
      </div>
      <div id="plugCyclerRow" style="display:none;margin-bottom:12px;gap:6px;align-items:center;flex-wrap:wrap;font-size:0.78rem;color:#cbd5e1">
        <span>Auto-cycle via smart plug:</span>
        <select id="plugSelect" style="flex:1;padding:5px 8px;border-radius:8px;background:#1f2937;color:#fff;border:1px solid rgba(255,255,255,0.15)"></select>
        <button class="btn amber" style="padding:6px 10px;font-size:0.78rem" onclick="runSmartPlugCycler(12)">Auto 6+12&times;</button>
      </div>
      <div style="border-top:1px solid rgba(255,255,255,0.1);padding-top:12px;display:flex;gap:8px;flex-wrap:wrap;align-items:center">
        <a class="btn ghost" href="/api/backup/download">Download Backup (.tar.gz)</a>
        <label class="btn ghost" style="cursor:pointer">
          Restore Backup
          <input type="file" accept=".gz,.tgz" style="display:none" onchange="uploadRestore(this)">
        </label>
      </div>
    </div>

    <div class="card">
      <h2>
        <span>Apple HomeKit</span>
        <span class="badge" id="hkBadge">...</span>
      </h2>
      <p class="sub">Includes your lights plus <b>Circadian Lighting</b>, <b>Sleep Mode</b>, and <b>Sunrise Alarm</b> switches in Apple Home:</p>
      <div class="qr-box">
        <img src="/qr.svg" alt="HomeKit QR">
        <div>
          <div class="pin-label">HomeKit Setup Code</div>
          <div class="pin" id="hkPin">---</div>
          <button class="btn danger" onclick="resetHomeKit()">Reset HomeKit Pairing</button>
        </div>
      </div>
    </div>
  </div>

  <div class="card">
    <h2>Recent Activity</h2>
    <div class="events" id="eventsBox"></div>
  </div>
</div>

<script>
let draggingKey = null;
let editingInput = false;
let latestData = null;
const DAY_NAMES = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];

async function api(path, body) {
  const res = await fetch(path, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: body ? JSON.stringify(body) : '{}'
  });
  return res.json();
}

async function startPermit() { await api('/api/permit', {duration: 180}); await refresh(); }
async function toggleLight(key, currentOn) { await api('/api/light/set', {key, on: !currentOn}); await refresh(); }
async function setBrightness(key, val) { draggingKey = null; await api('/api/light/set', {key, brightness: parseInt(val, 10)}); await refresh(); }
async function setColorTempKelvin(key, kelvin) { draggingKey = null; await api('/api/light/set', {key, color_temp_kelvin: parseInt(kelvin, 10)}); await refresh(); }
async function setColorHex(key, hex) { draggingKey = null; await api('/api/light/set', {key, color_hex: hex}); await refresh(); }
async function setColorHS(key, hue, saturation) { await api('/api/light/set', {key, hue, saturation}); await refresh(); }
async function identifyLight(key) { await api('/api/light/identify', {key}); }
async function clearOverride(key) { await api('/api/light/circadian', {key, clear_override: true}); await refresh(); }
async function setLightCirc(key, field, val) { editingInput = false; await api('/api/light/circadian', {key, [field]: val}); await refresh(); }

let pacerAbort = false;
let audioCtx = null;
function playTick(freq, ms) {
  try {
    if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state === 'suspended') audioCtx.resume();
    const osc = audioCtx.createOscillator();
    const gain = audioCtx.createGain();
    osc.frequency.value = freq;
    gain.gain.value = 0.08;
    osc.connect(gain);
    gain.connect(audioCtx.destination);
    osc.start();
    osc.stop(audioCtx.currentTime + ms / 1000);
  } catch (e) {}
}
function sleepMs(ms) { return new Promise(r => setTimeout(r, ms)); }

async function stopKajplatsHelper() {
  pacerAbort = true;
  document.getElementById('pacerBox').style.display = 'none';
  if (latestData && latestData.kajplats_cycle_status) {
    await api('/api/kajplats/stop');
    await refresh();
  }
}

async function runSmartPlugCycler(cycles) {
  const plugKey = document.getElementById('plugSelect').value;
  if (!plugKey) return;
  await api('/api/kajplats/cycle', {plug_key: plugKey, cycles});
  await refresh();
}

async function startKajplatsPacer(zbCycles) {
  pacerAbort = true;
  await sleepMs(60);
  pacerAbort = false;
  const box = document.getElementById('pacerBox');
  const ph = document.getElementById('pacerPhase');
  const act = document.getElementById('pacerAction');
  const initialCount = latestData && latestData.lights ? latestData.lights.length : 0;
  box.style.display = 'block';
  box.className = 'pacer-box pacer-off';
  ph.textContent = 'Opening Zigbee Pairing (240s)...';
  act.textContent = 'Start with lamp switch OFF';
  await api('/api/permit', {duration: 240});
  await refresh();
  for (let c = 3; c >= 1; c--) {
    if (pacerAbort) return;
    act.textContent = 'Switch OFF · Starting in ' + c + 's...';
    playTick(300, 60);
    await sleepMs(1000);
  }
  for (let i = 1; i <= 6; i++) {
    if (pacerAbort) return;
    box.className = 'pacer-box pacer-on';
    ph.textContent = (zbCycles > 0 ? 'Step 1/2 · Factory Reset (' : 'Zigbee Reset & Pair (') + i + '/6)';
    act.textContent = i < 6 ? 'SWITCH ON (1.0s)' : (zbCycles > 0 ? 'SWITCH ON — Wait for reset flash' : 'LEAVE ON! Bulb pulses & joins Zigbee');
    playTick(i < 6 || zbCycles > 0 ? 740 : 980, i < 6 || zbCycles > 0 ? 90 : 220);
    if (i < 6) {
      await sleepMs(1000);
      if (pacerAbort) return;
      box.className = 'pacer-box pacer-off';
      act.textContent = 'SWITCH OFF (1.0s)';
      playTick(330, 80);
      await sleepMs(1000);
    } else if (zbCycles > 0) {
      for (let w = 5; w >= 1; w--) {
        if (pacerAbort) return;
        act.textContent = 'Leave ON · Resetting (' + w + 's)...';
        await sleepMs(1000);
      }
    }
  }
  if (zbCycles > 0) {
    if (pacerAbort) return;
    box.className = 'pacer-box pacer-off';
    ph.textContent = 'Preparing Step 2/2 (Hidden Zigbee Mode)...';
    act.textContent = 'SWITCH OFF (1.5s)';
    playTick(330, 90);
    await sleepMs(1500);

    for (let i = 1; i <= zbCycles; i++) {
      if (pacerAbort) return;
      box.className = 'pacer-box pacer-on';
      ph.textContent = 'Step 2/2 · Zigbee Mode (' + i + '/' + zbCycles + ')';
      act.textContent = i < zbCycles ? 'SWITCH ON (1.0s)' : 'LEAVE ON! Bulb flashes cool white & joins';
      playTick(i < zbCycles ? 740 : 980, i < zbCycles ? 90 : 220);
      if (i < zbCycles) {
        await sleepMs(1000);
        if (pacerAbort) return;
        box.className = 'pacer-box pacer-off';
        act.textContent = 'SWITCH OFF (1.0s)';
        playTick(330, 80);
        await sleepMs(1000);
      }
    }
  }
  for (let w = 0; w < 20; w++) {
    if (pacerAbort) return;
    await sleepMs(1500);
    if (latestData && latestData.lights && latestData.lights.length > initialCount) {
      ph.textContent = 'Success!';
      act.textContent = 'KAJPLATS bulb paired & added to HomeKit!';
      playTick(1046, 180);
      await sleepMs(4000);
      break;
    }
  }
  if (!pacerAbort) box.style.display = 'none';
}

async function renameLight(key, currentName) {
  const name = prompt('Enter light name:', currentName);
  if (name && name.trim()) { await api('/api/light/rename', {key, name: name.trim()}); await refresh(); }
}
async function removeLight(key, name) {
  if (confirm('Remove "' + name + '" from Zigbee network?')) { await api('/api/light/remove', {key}); await refresh(); }
}

async function updateRemote(key, field, value) { editingInput = false; await api('/api/remote/config', {key, [field]: value}); await refresh(); }
async function renameRemote(key, currentName) {
  const name = prompt('Enter remote name:', currentName);
  if (name && name.trim()) { await api('/api/remote/config', {key, name: name.trim()}); await refresh(); }
}
async function removeRemote(key, name) {
  if (confirm('Remove remote "' + name + '"?')) { await api('/api/remote/remove', {key}); await refresh(); }
}

async function toggleCircadian() {
  if (!latestData) return;
  await api('/api/circadian/config', {enabled: !latestData.circadian.enabled});
  await refresh();
}
async function toggleSleepMode() {
  if (!latestData) return;
  await api('/api/circadian/config', {sleep_mode: !latestData.circadian.sleep_mode});
  await refresh();
}
async function saveCircadian() {
  editingInput = false;
  await api('/api/circadian/config', {
    min_sunset_time: document.getElementById('cMinSunset').value,
    sleep_brightness: parseInt(document.getElementById('cSleepBri').value || '6', 10),
    auto_sleep_enabled: document.getElementById('cAutoSleep').checked,
    auto_sleep_start: document.getElementById('cSleepStart').value,
    auto_sleep_end: document.getElementById('cSleepEnd').value,
  });
  await refresh();
}

async function toggleSunriseAlarm() {
  if (!latestData) return;
  await api('/api/sunrise/config', {enabled: !latestData.sunrise.enabled});
  await refresh();
}
async function saveSunrise() {
  editingInput = false;
  await api('/api/sunrise/config', {
    wake_time: document.getElementById('srWakeTime').value,
    duration_min: parseInt(document.getElementById('srDuration').value || '30', 10),
    target_light_key: document.getElementById('srTarget').value,
    peak_brightness: parseInt(document.getElementById('srPeak').value || '100', 10),
  });
  await refresh();
}
async function toggleSunriseDay(dayIdx) {
  if (!latestData) return;
  const cur = new Set(latestData.sunrise.days || []);
  if (cur.has(dayIdx)) cur.delete(dayIdx); else cur.add(dayIdx);
  await api('/api/sunrise/config', {days: Array.from(cur)});
  await refresh();
}
async function startSunriseNow(demo) { await api('/api/sunrise/start', {demo}); await refresh(); }
async function stopSunriseNow() { await api('/api/sunrise/stop'); await refresh(); }

async function uploadRestore(input) {
  if (!input.files.length) return;
  if (!confirm('Restore backup archive and restart lighting bridge?')) { input.value = ''; return; }
  const fd = new FormData();
  fd.append('file', input.files[0]);
  await fetch('/api/backup/restore', {method: 'POST', body: fd});
  input.value = '';
  setTimeout(refresh, 3500);
}

async function toggleAll() { await api('/api/toggle-all'); await refresh(); }
async function resetHomeKit() {
  if (confirm('Reset Apple HomeKit pairing state? You will need to re-scan the QR code in Apple Home.')) {
    await api('/api/homekit/reset');
    setTimeout(refresh, 3000);
  }
}

function esc(s) {
  return String(s || '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function buildOptions(lights, selected, includeAutos) {
  let opts = `<option value="all" ${selected==='all'?'selected':''}>All Lights (Both Together)</option>`;
  if (includeAutos) {
    const l1 = lights[0] ? ` (${esc(lights[0].name)})` : '';
    const l2 = lights[1] ? ` (${esc(lights[1].name)})` : '';
    opts += `<option value="auto_1" ${selected==='auto_1'?'selected':''}>Light #1 Only${l1}</option>`;
    opts += `<option value="auto_2" ${selected==='auto_2'?'selected':''}>Light #2 Only${l2}</option>`;
  }
  for (const l of lights) {
    opts += `<option value="${esc(l.key)}" ${selected===l.key?'selected':''}>Only: ${esc(l.name)}</option>`;
  }
  opts += `<option value="none" ${selected==='none'?'selected':''}>Do Nothing</option>`;
  return opts;
}

function renderCurveSvg(c) {
  const pts = c.curve_24h || [];
  if (!pts.length) return '';
  const W = 340, H = 92, padL = 26, padR = 8, padT = 10, padB = 18;
  const plotW = W - padL - padR, plotH = H - padT - padB;
  const xOf = h => padL + (h / 24) * plotW;
  const yOf = b => padT + (1 - b / 100) * plotH;
  const dPath = pts.map((p, i) => `${i===0?'M':'L'}${xOf(p.hour).toFixed(1)},${yOf(p.brightness).toFixed(1)}`).join(' ');
  const areaPath = `${dPath} L${xOf(24).toFixed(1)},${(padT+plotH).toFixed(1)} L${padL},${(padT+plotH).toFixed(1)} Z`;
  const nx = xOf(c.now_hour_float || 12), ny = yOf(c.current_target_pct || 100);
  return `<svg viewBox="0 0 ${W} ${H}" width="100%" height="96">
    <defs>
      <linearGradient id="cg" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="#fbbf24" stop-opacity="0.38"/>
        <stop offset="100%" stop-color="#fbbf24" stop-opacity="0.02"/>
      </linearGradient>
    </defs>
    <line x1="${padL}" y1="${yOf(100)}" x2="${W-padR}" y2="${yOf(100)}" stroke="rgba(255,255,255,0.08)" stroke-dasharray="3,3"/>
    <line x1="${padL}" y1="${yOf(50)}" x2="${W-padR}" y2="${yOf(50)}" stroke="rgba(255,255,255,0.08)" stroke-dasharray="3,3"/>
    <text x="2" y="${yOf(100)+4}" fill="#9ca3af" font-size="9">100%</text>
    <text x="6" y="${yOf(50)+3}" fill="#9ca3af" font-size="9">50%</text>
    <text x="${xOf(0)-4}" y="${H-3}" fill="#9ca3af" font-size="9">0h</text>
    <text x="${xOf(6)-6}" y="${H-3}" fill="#9ca3af" font-size="9">6h</text>
    <text x="${xOf(12)-8}" y="${H-3}" fill="#9ca3af" font-size="9">12h</text>
    <text x="${xOf(18)-8}" y="${H-3}" fill="#9ca3af" font-size="9">18h</text>
    <text x="${xOf(24)-14}" y="${H-3}" fill="#9ca3af" font-size="9">24h</text>
    <path d="${areaPath}" fill="url(#cg)"/>
    <path d="${dPath}" fill="none" stroke="#fbbf24" stroke-width="2.2"/>
    <circle cx="${nx.toFixed(1)}" cy="${ny.toFixed(1)}" r="4.5" fill="#fff" stroke="#f59e0b" stroke-width="2"/>
  </svg>`;
}

async function refresh() {
  try {
    const r = await fetch('/api/status');
    const d = await r.json();
    latestData = d;

    const rb = document.getElementById('radioBadge');
    const rs = document.getElementById('radioStatus');
    const rsub = document.getElementById('radioSub');
    if (d.radio_ready && d.zigbee) {
      rb.className = 'badge';
      rs.textContent = 'Zigbee Ch ' + d.zigbee.channel + ' · Online';
      rsub.textContent = 'SONOFF Dongle Plus MG24 (' + d.zigbee.serial_port + ' · PAN ' + d.zigbee.pan_id + ')';
    } else {
      rb.className = 'badge warn';
      rs.textContent = d.radio_error ? 'Radio Error' : 'Starting...';
      rsub.textContent = d.radio_error || 'Initializing coordinator...';
    }

    const pb = document.getElementById('permitBadge');
    const pbtn = document.getElementById('permitBtn');
    if (d.permit_join_remaining > 0) {
      pb.style.display = 'inline-flex';
      pb.textContent = 'Listening: ' + d.permit_join_remaining + 's';
      pbtn.textContent = 'Extend Pairing (180s)';
    } else {
      pb.style.display = 'none';
      pbtn.textContent = 'Start Pairing (180s)';
    }

    if (d.homekit) {
      document.getElementById('hkPin').textContent = d.homekit.pincode;
      const hkb = document.getElementById('hkBadge');
      hkb.className = d.homekit.paired ? 'badge' : 'badge warn';
      hkb.textContent = d.homekit.paired ? 'Paired with HomeKit' : 'Unpaired';
    }

    // Circadian card
    if (d.circadian) {
      const c = d.circadian;
      const cBtn = document.getElementById('circBtn');
      cBtn.className = 'toggle-btn ' + (c.enabled ? 'on' : '');
      cBtn.textContent = c.enabled ? 'ON' : 'OFF';
      const sBtn = document.getElementById('sleepBtn');
      sBtn.className = 'toggle-btn ' + (c.sleep_mode ? 'sleep-on' : '');
      sBtn.textContent = c.sleep_mode ? 'Sleep ON' : 'Sleep';
      document.getElementById('circMeta').innerHTML =
        `Sunrise <b>${esc(c.real_sunrise)}</b> · Sunset <b>${esc(c.real_sunset)}</b> (dimming starts <b>${esc(c.effective_sunset)}</b>) · Now: <b>${c.current_target_pct}%</b>`;
      document.getElementById('curveSvgBox').innerHTML = renderCurveSvg(c);
      if (!editingInput) {
        document.getElementById('cMinSunset').value = c.min_sunset_time || '18:30';
        document.getElementById('cSleepBri').value = c.sleep_brightness;
        document.getElementById('cAutoSleep').checked = !!c.auto_sleep_enabled;
        document.getElementById('cSleepStart').value = c.auto_sleep_start || '22:30';
        document.getElementById('cSleepEnd').value = c.auto_sleep_end || '06:00';
      }
    }

    // Sunrise card
    if (d.sunrise) {
      const sr = d.sunrise;
      const srBtn = document.getElementById('sunriseBtn');
      srBtn.className = 'toggle-btn ' + (sr.enabled ? 'on' : '');
      srBtn.textContent = sr.enabled ? 'Armed' : 'OFF';
      if (!editingInput) {
        document.getElementById('srWakeTime').value = sr.wake_time || '07:00';
        document.getElementById('srDuration').value = sr.duration_min || 30;
        document.getElementById('srPeak').value = sr.peak_brightness || 100;
        const autoName = sr.resolved_light_name ? `Auto (${esc(sr.resolved_light_name)})` : 'Auto (Living Room)';
        let tOpts = `<option value="auto_living" ${sr.target_light_key==='auto_living'?'selected':''}>${autoName}</option>`;
        for (const l of d.lights) {
          tOpts += `<option value="${esc(l.key)}" ${sr.target_light_key===l.key?'selected':''}>${esc(l.name)}</option>`;
        }
        document.getElementById('srTarget').innerHTML = tOpts;
      }
      const activeDays = new Set(sr.days || []);
      document.getElementById('srDaysRow').innerHTML = DAY_NAMES.map((nm, idx) =>
        `<span class="day-pill ${activeDays.has(idx)?'active':''}" onclick="toggleSunriseDay(${idx})">${nm}</span>`
      ).join('');
      const actBox = document.getElementById('srActiveBox');
      if (sr.active_key) {
        actBox.style.display = 'block';
        document.getElementById('srActiveText').textContent =
          (sr.is_demo ? 'Demo Sunrise: ' : 'Sunrise Wake-Up: ') + sr.progress_pct + '%';
        document.getElementById('srProgressFill').style.width = sr.progress_pct + '%';
      } else {
        actBox.style.display = 'none';
      }
    }

    // Smart-plug auto-cycler status & plug selector
    if (d.kajplats_cycle_status) {
      const box = document.getElementById('pacerBox');
      box.style.display = 'block';
      box.className = 'pacer-box pacer-on';
      document.getElementById('pacerPhase').textContent = 'Automated Smart-Plug Power-Cycler';
      document.getElementById('pacerAction').textContent = d.kajplats_cycle_status;
    }
    const plugs = (d.lights || []).filter(l => !l.has_brightness);
    const plugRow = document.getElementById('plugCyclerRow');
    if (plugs.length && !editingInput) {
      plugRow.style.display = 'flex';
      document.getElementById('plugSelect').innerHTML = plugs.map(p => `<option value="${esc(p.key)}">${esc(p.name)}</option>`).join('');
    } else if (!plugs.length) {
      plugRow.style.display = 'none';
    }

    // Lights card
    document.getElementById('lightCount').textContent = d.lights.length;
    const lc = document.getElementById('lightsContainer');
    if (!d.lights.length) {
      lc.innerHTML = '<div class="empty">No IKEA lights paired yet.</div>';
    } else if (!draggingKey && !editingInput) {
      lc.innerHTML = d.lights.map(l => {
        const minK = l.max_mireds ? Math.round(1000000 / l.max_mireds) : 2200;
        const maxK = l.min_mireds ? Math.round(1000000 / l.min_mireds) : 6500;
        const curK = l.color_temp_kelvin || 2700;
        const circNote = l.target_circadian_kelvin
          ? `<b>${l.target_circadian}% · ${l.target_circadian_kelvin}K</b>`
          : `<b>${l.target_circadian}%</b>`;
        return `
        <div class="light-row">
          <div class="light-top">
            <div>
              <div class="light-name">
                <span>${esc(l.name)}</span>
                ${l.manual_override ? `<span class="badge purple" onclick="clearOverride('${esc(l.key)}')" title="Click to resume Circadian auto-lighting">Manual Override &times;</span>` : ''}
              </div>
              <div class="light-meta">${esc(l.model)} · Circadian target now: ${circNote}${l.lqi ? ' · LQI ' + l.lqi : ''}</div>
            </div>
            <div class="light-actions">
              <button class="btn ghost" onclick="identifyLight('${esc(l.key)}')">Blink</button>
              <button class="btn ghost" onclick="renameLight('${esc(l.key)}', '${esc(l.name)}')">Rename</button>
              <button class="btn danger" onclick="removeLight('${esc(l.key)}', '${esc(l.name)}')">&times;</button>
              <button class="toggle-btn ${l.on ? 'on' : ''}" onclick="toggleLight('${esc(l.key)}', ${l.on})">${l.on ? 'ON' : 'OFF'}</button>
            </div>
          </div>
          ${l.has_brightness ? `
          <div class="slider-row">
            <span style="font-size:0.78rem;color:#9ca3af;width:36px">Dim</span>
            <input type="range" min="1" max="100" value="${l.brightness}"
              onmousedown="draggingKey='${esc(l.key)}'" ontouchstart="draggingKey='${esc(l.key)}'"
              oninput="this.nextElementSibling.textContent=this.value+'%'"
              onchange="setBrightness('${esc(l.key)}', this.value)">
            <span class="bri-val">${l.brightness}%</span>
          </div>` : ''}
          ${l.has_color_temp ? `
          <div class="slider-row">
            <span style="font-size:0.78rem;color:#9ca3af;width:36px">Tone</span>
            <input type="range" class="ct-range" min="${minK}" max="${maxK}" step="50" value="${Math.max(minK, Math.min(maxK, curK))}"
              onmousedown="draggingKey='${esc(l.key)}'" ontouchstart="draggingKey='${esc(l.key)}'"
              oninput="this.nextElementSibling.textContent=this.value+'K'"
              onchange="setColorTempKelvin('${esc(l.key)}', this.value)">
            <span class="bri-val">${curK}K</span>
          </div>` : ''}
          ${l.has_color ? `
          <div class="color-row">
            <span style="font-size:0.78rem;color:#9ca3af;width:36px">Color</span>
            <input type="color" class="color-picker" value="${esc(l.color_hex || '#ff9e2c')}"
              onfocus="editingInput=true" onblur="editingInput=false"
              onchange="editingInput=false;setColorHex('${esc(l.key)}', this.value)" title="Pick RGB color">
            <button class="swatch" style="background:#ffb86b" title="Warm White (2700K)" onclick="setColorTempKelvin('${esc(l.key)}', 2700)"></button>
            <button class="swatch" style="background:#f4f8ff" title="Daylight (4800K)" onclick="setColorTempKelvin('${esc(l.key)}', 4800)"></button>
            <button class="swatch" style="background:#ff6b35" title="Sunset Amber" onclick="setColorHS('${esc(l.key)}', 18, 92)"></button>
            <button class="swatch" style="background:#ff3b5c" title="Coral Red" onclick="setColorHS('${esc(l.key)}', 350, 88)"></button>
            <button class="swatch" style="background:#8b5cf6" title="Violet" onclick="setColorHS('${esc(l.key)}', 262, 82)"></button>
            <button class="swatch" style="background:#0ea5e9" title="Ocean Blue" onclick="setColorHS('${esc(l.key)}', 199, 90)"></button>
          </div>` : ''}
          ${l.has_brightness ? `
          <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;font-size:0.78rem;color:#9ca3af">
            <label style="display:flex;align-items:center;gap:6px;cursor:pointer">
              <input type="checkbox" ${l.circadian_enabled ? 'checked' : ''} onchange="setLightCirc('${esc(l.key)}', 'circadian_enabled', this.checked)">
              Circadian ${l.has_color_temp ? 'Auto-Brightness &amp; Warmth' : 'Auto-Brightness'}
            </label>
            <label style="display:flex;align-items:center;gap:6px">
              Evening floor:
              <input type="number" min="1" max="100" value="${l.min_brightness}" style="width:54px;background:#1f2937;color:#fff;border:1px solid rgba(255,255,255,0.15);border-radius:6px;padding:3px 6px"
                onfocus="editingInput=true" onblur="editingInput=false"
                onchange="setLightCirc('${esc(l.key)}', 'min_brightness', parseInt(this.value||'15',10))">%
            </label>
          </div>` : ''}
        </div>`;
      }).join('');
    }

    // Remotes card
    const remotes = d.remotes || [];
    document.getElementById('remoteCount').textContent = remotes.length;
    const rc = document.getElementById('remotesContainer');
    if (!remotes.length) {
      rc.innerHTML = '<div class="empty">No BILRESA remote paired yet.</div>';
    } else if (!editingInput) {
      rc.innerHTML = remotes.map(rm => `
        <div class="light-row">
          <div class="light-top">
            <div>
              <div class="light-name">${esc(rm.name)}</div>
              <div class="light-meta">${esc(rm.model)}${rm.last_action ? ' · Last press: <b>' + esc(rm.last_action) + '</b> (' + esc(rm.last_action_time) + ')' : ''}</div>
            </div>
            <div class="light-actions">
              <button class="btn ghost" onclick="renameRemote('${esc(rm.key)}', '${esc(rm.name)}')">Rename</button>
              <button class="btn danger" onclick="removeRemote('${esc(rm.key)}', '${esc(rm.name)}')">&times;</button>
            </div>
          </div>
          <div class="map-grid">
            <div class="map-item">
              <label>Single Press &amp; Hold-Dim</label>
              <select onfocus="editingInput=true" onblur="editingInput=false" onchange="updateRemote('${esc(rm.key)}', 'single_target', this.value)">
                ${buildOptions(d.lights, rm.single_target, false)}
              </select>
            </div>
            <div class="map-item">
              <label>Double-Press Top</label>
              <select onfocus="editingInput=true" onblur="editingInput=false" onchange="updateRemote('${esc(rm.key)}', 'double_on_target', this.value)">
                ${buildOptions(d.lights, rm.double_on_target, true)}
              </select>
            </div>
            <div class="map-item">
              <label>Double-Press Bottom</label>
              <select onfocus="editingInput=true" onblur="editingInput=false" onchange="updateRemote('${esc(rm.key)}', 'double_off_target', this.value)">
                ${buildOptions(d.lights, rm.double_off_target, true)}
              </select>
            </div>
          </div>
        </div>
      `).join('');
    }

    document.getElementById('eventsBox').innerHTML = (d.events || [])
      .map(e => `<div><span style="color:#60a5fa">[${esc(e.time)}]</span> ${esc(e.message)}</div>`)
      .join('');
  } catch (e) {}
}

refresh();
setInterval(refresh, 2500);
</script>
</body>
</html>
"""


def main() -> None:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    controller = ZigbeeHomeKitController(loop)

    stop_event = asyncio.Event()

    def _signal_handler() -> None:
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _signal_handler)
        except NotImplementedError:
            pass

    async def runner() -> None:
        await controller.start()
        await stop_event.wait()
        await controller.shutdown()

    try:
        loop.run_until_complete(runner())
    finally:
        loop.close()


if __name__ == "__main__":
    main()
