#!/usr/bin/env python3
"""
Standalone Zigbee -> Apple HomeKit Bridge for GL-MT3000 (Beryl AX)
Features:
- Bridges IKEA TRADFRI Wireless Drivers & Zigbee lights to Apple HomeKit (HAP-python)
- Supports IKEA BILRESA (E2489 / 09B9) dual-button remotes (both + individual light control)
- Home Assistant-style Circadian / Adaptive Lighting with Sleep Mode & manual override detection
- Perceptual S-curve Sunrise Wake-Up Light alarm (synced with Apple Home switch)
- Online atomic SQLite + HomeKit backup/restore & automatic daily router snapshots
"""

from __future__ import annotations

import asyncio
import bisect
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
        self.identify_cluster = endpoint.in_clusters.get(Identify.cluster_id)
        self.has_brightness = self.level_cluster is not None

        manufacturer = str(getattr(device, "manufacturer", None) or "IKEA of Sweden")
        model = str(getattr(device, "model", None) or "TRADFRI Wireless Driver")
        self.set_info_service(
            manufacturer=manufacturer[:64],
            model=model[:64],
            serial_number=f"{self.ieee_str}-{self.ep_id}"[:64],
            firmware_revision="1.2",
        )

        chars = ["On"]
        if self.has_brightness:
            chars.append("Brightness")
        serv_light = self.add_preload_service("Lightbulb", chars=chars)

        self.is_on: bool = bool(meta.get("last_on", False))
        self.brightness: int = max(1, min(100, int(meta.get("last_brightness", 100))))
        self.circadian_enabled: bool = bool(meta.get("circadian_enabled", True))
        self.min_brightness: int = max(1, min(100, int(meta.get("min_brightness", default_floor_for_name(display_name)))))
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

        self._pending_on: bool | None = None
        self._pending_brightness: int | None = None
        self._flush_task: asyncio.Task[None] | None = None
        self._cmd_lock = asyncio.Lock()

        if self.on_off_cluster is not None:
            self.on_off_cluster.add_listener(ClusterAttrListener(self, "on_off"))
        if self.level_cluster is not None:
            self.level_cluster.add_listener(ClusterAttrListener(self, "level"))

    def rebind_endpoint(self, device: Any, endpoint: Any) -> None:
        self.zigpy_device = device
        self.endpoint = endpoint
        self.on_off_cluster = endpoint.in_clusters.get(OnOff.cluster_id)
        self.level_cluster = endpoint.in_clusters.get(LevelControl.cluster_id)
        self.identify_cluster = endpoint.in_clusters.get(Identify.cluster_id)
        if self.on_off_cluster is not None:
            self.on_off_cluster.add_listener(ClusterAttrListener(self, "on_off"))
        if self.level_cluster is not None:
            self.level_cluster.add_listener(ClusterAttrListener(self, "level"))

    def _hk_set_on(self, value: Any) -> None:
        self._pending_on = bool(value)
        self._schedule_flush()

    def _hk_set_brightness(self, value: Any) -> None:
        self._pending_brightness = max(0, min(100, int(value)))
        self._schedule_flush()

    def _schedule_flush(self) -> None:
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = self.driver.loop.create_task(self._debounced_flush())

    async def _debounced_flush(self) -> None:
        await asyncio.sleep(0.045)
        want_on = self._pending_on
        want_bri = self._pending_brightness
        self._pending_on = None
        self._pending_brightness = None
        source = "hk_slider" if want_bri is not None else "hk_toggle"
        await self.apply_state(on=want_on, brightness=want_bri, source=source, notify_hk=False)

    async def apply_state(
        self,
        *,
        on: bool | None = None,
        brightness: int | None = None,
        raw_zb_level: int | None = None,
        transition_ds: int = 3,
        source: str = "auto",
        notify_hk: bool = True,
    ) -> None:
        """
        Send ZCL command to the IKEA driver and sync state.
        Handles Circadian turn-on interception, take_over_control (manual_override),
        and Sunrise cancellation on manual intervention.
        """
        is_manual_dim = source in ("hk_slider", "web_slider", "remote_dim")
        is_manual_any = source in ("hk_slider", "hk_toggle", "web_slider", "web_toggle", "remote_bare", "remote_dim")

        if is_manual_any and self.controller.sunrise_active_key == self.key:
            self.controller.stop_sunrise("Sunrise stopped by manual control")

        turning_off = on is False or (brightness is not None and brightness <= 0)
        if turning_off:
            self.manual_override = False
        elif is_manual_dim:
            self.manual_override = True
        elif on is True and brightness is None and raw_zb_level is None and source in ("hk_toggle", "web_toggle", "remote_bare"):
            # Bare turn-on: clear manual override and apply Circadian target immediately!
            self.manual_override = False
            if self.has_brightness and self.controller.is_circadian_active_for(self):
                brightness = self.controller.compute_circadian_brightness_for_light(self)
                notify_hk = True

        async with self._cmd_lock:
            self._ignore_attr_until = time.monotonic() + (transition_ds / 10.0) + 1.5
            try:
                if turning_off:
                    if self.on_off_cluster is not None:
                        await self.on_off_cluster.off()
                    self.is_on = False
                elif raw_zb_level is not None and self.level_cluster is not None:
                    zbl = max(1, min(254, int(raw_zb_level)))
                    await self.level_cluster.move_to_level_with_on_off(
                        level=zbl,
                        transition_time=transition_ds,
                    )
                    self.is_on = True
                    self.brightness = max(1, min(100, round(zbl * 100 / 254)))
                elif brightness is not None and self.level_cluster is not None:
                    bri = max(1, min(100, int(brightness)))
                    zb_level = max(1, min(254, round(bri * 254 / 100)))
                    await self.level_cluster.move_to_level_with_on_off(
                        level=zb_level,
                        transition_time=transition_ds,
                    )
                    self.is_on = True
                    self.brightness = bri
                elif on is True:
                    if self.on_off_cluster is not None:
                        await self.on_off_cluster.on()
                    self.is_on = True
            except Exception as exc:
                logger.warning("Zigbee command failed for %s: %s", self.display_name, exc)
                raise

            self.controller.store.update(
                self.key,
                last_on=self.is_on,
                last_brightness=self.brightness,
            )
            if notify_hk:
                self._push_to_homekit()

    def _push_to_homekit(self) -> None:
        try:
            self.char_on.set_value(int(self.is_on))
            if self.char_brightness is not None:
                self.char_brightness.set_value(self.brightness)
        except Exception as exc:
            logger.debug("HomeKit notify error for %s: %s", self.display_name, exc)

    def handle_zigbee_attr(self, cluster_kind: str, attrid: Any, value: Any) -> None:
        if time.monotonic() < self._ignore_attr_until:
            return
        attr_id_int = getattr(attrid, "id", attrid)
        if cluster_kind == "on_off" and attr_id_int == 0x0000 and value is not None:
            new_on = bool(value)
            if new_on != self.is_on:
                self.is_on = new_on
                if not new_on:
                    self.manual_override = False
                self.controller.store.update(self.key, last_on=self.is_on)
                self._push_to_homekit()
        elif cluster_kind == "level" and attr_id_int == 0x0000 and value is not None:
            zb_lvl = int(value)
            if zb_lvl > 0:
                new_bri = max(1, min(100, round(zb_lvl * 100 / 254)))
                if new_bri != self.brightness:
                    self.brightness = new_bri
                    self.controller.store.update(self.key, last_brightness=self.brightness)
                    if self.char_brightness is not None:
                        self.char_brightness.set_value(self.brightness)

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

            self.controller.store.update(
                self.key,
                last_on=self.is_on,
                last_brightness=self.brightness,
            )
            self._push_to_homekit()
            logger.info(
                "Synced %s: on=%s brightness=%d%%",
                self.display_name,
                self.is_on,
                self.brightness,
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
        return {
            "key": self.key,
            "aid": self.aid,
            "ieee": self.ieee_str,
            "endpoint_id": self.ep_id,
            "name": self.display_name,
            "manufacturer": str(getattr(self.zigpy_device, "manufacturer", None) or "IKEA"),
            "model": str(getattr(self.zigpy_device, "model", None) or "Zigbee Light"),
            "on": self.is_on,
            "brightness": self.brightness,
            "has_brightness": self.has_brightness,
            "circadian_enabled": self.circadian_enabled,
            "min_brightness": self.min_brightness,
            "manual_override": self.manual_override,
            "target_circadian": self.controller.compute_circadian_brightness_for_light(self),
            "lqi": getattr(self.zigpy_device, "lqi", None),
            "rssi": getattr(self.zigpy_device, "rssi", None),
            "last_seen": round(last_seen, 1) if isinstance(last_seen, (int, float)) else None,
        }


# ---------------------------------------------------------------------------
# Zigbee Remote Control Wrapper (IKEA BILRESA E2489 / 09B9 & TRADFRI Remotes)
# ---------------------------------------------------------------------------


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
        model_raw = str(getattr(self.zigpy_device, "model", None) or "Remote")
        model_display = "BILRESA Dual-Switch (09B9)" if model_raw == "09B9" else model_raw
        return {
            "key": self.key,
            "ieee": self.ieee_str,
            "name": self.name,
            "manufacturer": str(getattr(self.zigpy_device, "manufacturer", None) or "IKEA"),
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
        logger.info("Zigbee device joining: IEEE=%s NWK=0x%04x", device.ieee, device.nwk)
        self.controller.record_event(f"Device joining ({device.ieee}) — interviewing...")

    def device_initialized(self, device: Any, *, new: bool = False) -> None:
        logger.info(
            "Zigbee device initialized: IEEE=%s model=%s manufacturer=%s (new=%s)",
            device.ieee,
            getattr(device, "model", None),
            getattr(device, "manufacturer", None),
            new,
        )
        self.controller.loop.create_task(self.controller.register_zigbee_device(device, is_new=new))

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

        self.permit_join_until: float = 0.0
        self.radio_ready: bool = False
        self.radio_error: str | None = None
        self.events: list[dict[str, Any]] = []

        # Background tasks & Sunrise state
        self._bg_scheduler_task: asyncio.Task[None] | None = None
        self._sunrise_task: asyncio.Task[None] | None = None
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
            if force or abs(target - light.brightness) >= 2:
                coros.append(
                    light.apply_state(
                        brightness=target,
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
                trans_ds = int(step_interval * 10)
                await light.apply_state(
                    raw_zb_level=zb_lvl,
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

                model_hint = str(getattr(device, "model", "") or "").strip()
                light_num = len(self.lights) + 1
                if "TRADFRI" in model_hint.upper() or "ICPSHC" in model_hint.upper():
                    default_name = f"IKEA Light {light_num}"
                elif model_hint:
                    default_name = f"{model_hint[:20]} {light_num}"
                else:
                    default_name = f"Smart Light {light_num}"
                if len(light_eps) > 1:
                    default_name = f"{default_name} ({idx + 1})"

                meta = self.store.ensure_light(key, default_name)
                acc = ZigbeeLightAccessory(
                    self.hk_driver,
                    self,
                    key,
                    device,
                    ep,
                    meta,
                )
                self.lights[key] = acc
                self.hk_bridge.add_accessory(acc)
                added_any = True
                self.record_event(f"Added light '{acc.display_name}' ({device.ieee}) to Apple HomeKit!")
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
            model_raw = str(getattr(device, "model", "") or "").strip()
            if rkey in self.remotes:
                rem = self.remotes[rkey]
                rem.zigpy_device = device
                if is_new:
                    self.loop.create_task(rem.configure_remote())
                return

            remote_num = len(self.remotes) + 1
            if model_raw == "09B9" or "BILRESA" in model_raw.upper():
                default_rname = f"BILRESA Remote {remote_num}"
            else:
                default_rname = f"IKEA Remote {remote_num}"

            rmeta = self.store.ensure_remote(rkey, default_rname)
            rem = ZigbeeRemoteDevice(self, rkey, device, rmeta)
            self.remotes[rkey] = rem
            self.record_event(f"Paired remote '{rem.name}' ({device.ieee})!")
            if is_new:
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
            if cmd_id in (0x01, 0x05) and len(payload) >= 1:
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
        src = "web_slider" if brightness is not None else "web_toggle"
        await light.apply_state(
            on=bool(on) if on is not None else None,
            brightness=int(brightness) if brightness is not None else None,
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
            await light.apply_state(brightness=target, transition_ds=15, source="circadian", notify_hk=True)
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

    async def _handle_index(self, request: web.Request) -> web.Response:
        return web.Response(text=DASHBOARD_HTML, content_type="text/html")

    async def shutdown(self) -> None:
        logger.info("Shutting down Zigbee + HomeKit bridge...")
        self.stop_sunrise()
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
.bri-val { width: 42px; text-align: right; font-size: 0.84rem; color: #d1d5db; font-variant-numeric: tabular-nums; }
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
        <b>TRÅDFRI Driver:</b> Hold paperclip in Reset pinhole ~5s.<br>
        <b>BILRESA Switch:</b> Hold middle button ~10s (amber pulses) &rarr; press 4&times; fast &rarr; press 8&times; fast.
      </div>
      <button class="btn green" style="width:100%;margin-bottom:12px" id="permitBtn" onclick="startPermit()">Start Pairing (180s)</button>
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
async function identifyLight(key) { await api('/api/light/identify', {key}); }
async function clearOverride(key) { await api('/api/light/circadian', {key, clear_override: true}); await refresh(); }
async function setLightCirc(key, field, val) { editingInput = false; await api('/api/light/circadian', {key, [field]: val}); await refresh(); }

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

    // Lights card
    document.getElementById('lightCount').textContent = d.lights.length;
    const lc = document.getElementById('lightsContainer');
    if (!d.lights.length) {
      lc.innerHTML = '<div class="empty">No IKEA lights paired yet.</div>';
    } else if (!draggingKey && !editingInput) {
      lc.innerHTML = d.lights.map(l => `
        <div class="light-row">
          <div class="light-top">
            <div>
              <div class="light-name">
                <span>${esc(l.name)}</span>
                ${l.manual_override ? `<span class="badge purple" onclick="clearOverride('${esc(l.key)}')" title="Click to resume Circadian auto-brightness">Manual Override &times;</span>` : ''}
              </div>
              <div class="light-meta">${esc(l.model)} · Circadian target now: <b>${l.target_circadian}%</b>${l.lqi ? ' · LQI ' + l.lqi : ''}</div>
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
            <span style="font-size:0.78rem;color:#9ca3af">Dim</span>
            <input type="range" min="1" max="100" value="${l.brightness}"
              onmousedown="draggingKey='${esc(l.key)}'" ontouchstart="draggingKey='${esc(l.key)}'"
              oninput="this.nextElementSibling.textContent=this.value+'%'"
              onchange="setBrightness('${esc(l.key)}', this.value)">
            <span class="bri-val">${l.brightness}%</span>
          </div>
          <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;font-size:0.78rem;color:#9ca3af">
            <label style="display:flex;align-items:center;gap:6px;cursor:pointer">
              <input type="checkbox" ${l.circadian_enabled ? 'checked' : ''} onchange="setLightCirc('${esc(l.key)}', 'circadian_enabled', this.checked)">
              Circadian Auto-Brightness
            </label>
            <label style="display:flex;align-items:center;gap:6px">
              Evening floor:
              <input type="number" min="1" max="100" value="${l.min_brightness}" style="width:54px;background:#1f2937;color:#fff;border:1px solid rgba(255,255,255,0.15);border-radius:6px;padding:3px 6px"
                onfocus="editingInput=true" onblur="editingInput=false"
                onchange="setLightCirc('${esc(l.key)}', 'min_brightness', parseInt(this.value||'15',10))">%
            </label>
          </div>` : ''}
        </div>
      `).join('');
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
