#!/usr/bin/env python3
"""
Standalone Zigbee -> Apple HomeKit Bridge for GL-MT3000 (Beryl AX)
Bridges IKEA TRADFRI Wireless Drivers (and other Zigbee lights) via a
SONOFF Zigbee USB Dongle directly to Apple HomeKit (HAP-python) + a local Web UI.
"""

from __future__ import annotations

import asyncio
import glob
import io
import ipaddress
import json
import logging
import os
import signal
import subprocess
import sys
import time
from typing import Any

import pyqrcode
from aiohttp import web
from zeroconf import InterfaceChoice

import zigpy.types as t
from bellows.zigbee.application import ControllerApplication
from zigpy.zcl.clusters.general import Identify, LevelControl, OnOff

from pyhap.accessory import Accessory, Bridge
from pyhap.accessory_driver import AccessoryDriver
from pyhap.const import CATEGORY_LIGHTBULB

# ---------------------------------------------------------------------------
# Configuration & Paths
# ---------------------------------------------------------------------------

DATA_DIR = os.environ.get("ZIGBEE_DATA_DIR", "/data")
ZIGBEE_DB_PATH = os.path.join(DATA_DIR, "zigbee.db")
HOMEKIT_STATE_PATH = os.path.join(DATA_DIR, "homekit.state")
DEVICES_JSON_PATH = os.path.join(DATA_DIR, "devices.json")

SERIAL_PORT_ENV = os.environ.get("ZIGBEE_SERIAL_PORT", "")
SERIAL_BAUDRATE = int(os.environ.get("ZIGBEE_BAUDRATE", "115200"))
ZIGBEE_CHANNEL = int(os.environ.get("ZIGBEE_CHANNEL", "15"))

HAP_PORT = int(os.environ.get("HAP_PORT", "51826"))
HAP_PINCODE = os.environ.get("HAP_PINCODE", "384-92-615").encode("ascii")
BRIDGE_NAME = os.environ.get("BRIDGE_NAME", "Beryl Lights")

WEB_PORT = int(os.environ.get("WEB_PORT", "8088"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("zigbee-homekit")
# Keep chatty low-level frame logs quiet unless debugging
logging.getLogger("bellows.ezsp").setLevel(logging.WARNING)
logging.getLogger("bellows.uart").setLevel(logging.WARNING)
logging.getLogger("zigpy").setLevel(logging.INFO)
logging.getLogger("pyhap").setLevel(logging.INFO)


# ---------------------------------------------------------------------------
# Hardware & Network Discovery Helpers
# ---------------------------------------------------------------------------


def detect_serial_port() -> str:
    """Locate the Sonoff CP210x / ACM USB serial device."""
    if SERIAL_PORT_ENV and os.path.exists(SERIAL_PORT_ENV):
        return SERIAL_PORT_ENV

    for tty_sys in sorted(glob.glob("/sys/bus/usb-serial/devices/ttyUSB*")):
        tty_name = os.path.basename(tty_sys)
        dev_path = f"/dev/{tty_name}"
        real = os.path.realpath(tty_sys)
        # Walk up sysfs to check USB idVendor (10c4 = Silicon Labs CP210x used by Sonoff)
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
    """Return router private IPv4 addresses (prioritizing br-lan 192.168.8.1)."""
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
            cidr = parts[3]
            ip_str = cidr.split("/")[0]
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
# Persistent Metadata Store (/data/devices.json)
# ---------------------------------------------------------------------------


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

    def ensure_device(self, key: str, default_name: str) -> dict[str, Any]:
        if key not in self.data:
            used_aids = {
                int(v["aid"])
                for v in self.data.values()
                if isinstance(v, dict) and "aid" in v
            }
            aid = 2
            while aid in used_aids or aid == 7:
                aid += 1
            self.data[key] = {
                "aid": aid,
                "name": default_name,
                "last_on": False,
                "last_brightness": 100,
            }
            self.save()
        return self.data[key]

    def update(self, key: str, **kwargs: Any) -> None:
        if key in self.data:
            self.data[key].update(kwargs)
            self.save()


# ---------------------------------------------------------------------------
# HomeKit Lightbulb Accessory Mapped to a Zigbee Endpoint
# ---------------------------------------------------------------------------


class ClusterAttrListener:
    """Receives live ZCL attribute updates from zigpy and pushes to HomeKit."""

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
            firmware_revision="1.0",
        )

        chars = ["On"]
        if self.has_brightness:
            chars.append("Brightness")
        serv_light = self.add_preload_service("Lightbulb", chars=chars)

        self.is_on: bool = bool(meta.get("last_on", False))
        self.brightness: int = max(1, min(100, int(meta.get("last_brightness", 100))))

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

        # Debounce state so simultaneous HomeKit On + Brightness writes merge cleanly
        self._pending_on: bool | None = None
        self._pending_brightness: int | None = None
        self._flush_task: asyncio.Task[None] | None = None
        self._cmd_lock = asyncio.Lock()

        # Attach ZCL attribute listeners
        if self.on_off_cluster is not None:
            self.on_off_cluster.add_listener(ClusterAttrListener(self, "on_off"))
        if self.level_cluster is not None:
            self.level_cluster.add_listener(ClusterAttrListener(self, "level"))

    def rebind_endpoint(self, device: Any, endpoint: Any) -> None:
        """Refresh zigpy references if device re-joins or re-interviews."""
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
        await self.apply_state(on=want_on, brightness=want_bri, notify_hk=False)

    async def apply_state(
        self,
        *,
        on: bool | None = None,
        brightness: int | None = None,
        notify_hk: bool = True,
    ) -> None:
        """Send ZCL command to the IKEA driver and sync state."""
        async with self._cmd_lock:
            try:
                if on is False or (brightness is not None and brightness <= 0):
                    if self.on_off_cluster is not None:
                        await self.on_off_cluster.off()
                    self.is_on = False
                elif brightness is not None and self.level_cluster is not None:
                    bri = max(1, min(100, int(brightness)))
                    zb_level = max(1, min(254, round(bri * 254 / 100)))
                    await self.level_cluster.move_to_level_with_on_off(
                        level=zb_level,
                        transition_time=3,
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
        attr_id_int = getattr(attrid, "id", attrid)
        if cluster_kind == "on_off" and attr_id_int == 0x0000 and value is not None:
            new_on = bool(value)
            if new_on != self.is_on:
                self.is_on = new_on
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
        """Bind clusters, configure reporting, and read initial state."""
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
            logger.info("Initial poll deferred for %s (offline or sleeping): %s", self.display_name, exc)

    async def identify_blink(self) -> None:
        """Blink the connected IKEA lights so the user can identify the driver."""
        if self.identify_cluster is not None:
            try:
                await self.identify_cluster.identify(identify_time=4)
                return
            except Exception:
                pass
        was_on = self.is_on
        await self.apply_state(on=not was_on)
        await asyncio.sleep(0.6)
        await self.apply_state(on=was_on)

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
            "lqi": getattr(self.zigpy_device, "lqi", None),
            "rssi": getattr(self.zigpy_device, "rssi", None),
            "last_seen": round(last_seen, 1) if isinstance(last_seen, (int, float)) else None,
        }


# ---------------------------------------------------------------------------
# Main Zigbee + HomeKit + Web UI Controller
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
        self.store = DeviceMetadataStore(DEVICES_JSON_PATH)

        self.serial_port: str = detect_serial_port()
        self.advertised_ips: list[str] = detect_advertised_ips()
        self.zb_app: ControllerApplication | None = None
        self.hk_driver: AccessoryDriver | None = None
        self.hk_bridge: Bridge | None = None
        self.web_runner: web.AppRunner | None = None

        self.lights: dict[str, ZigbeeLightAccessory] = {}
        self.permit_join_until: float = 0.0
        self.radio_ready: bool = False
        self.radio_error: str | None = None
        self.events: list[dict[str, Any]] = []

    def record_event(self, message: str) -> None:
        logger.info(message)
        self.events.insert(
            0,
            {
                "time": time.strftime("%H:%M:%S"),
                "message": message,
            },
        )
        del self.events[25:]

    async def start(self) -> None:
        # 1. Start Web UI immediately so status/QR are reachable even while radio boots
        await self._start_web_server()

        # 2. Initialize Zigbee radio (before HomeKit starts so existing lights preload!)
        await self._start_zigbee()

        # 3. Initialize & advertise Apple HomeKit Bridge
        await self._start_homekit()

        # 4. Poll existing lights in background
        for light in list(self.lights.values()):
            self.loop.create_task(light.configure_and_poll())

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
            firmware_revision="1.0.0",
        )

        # Preload any already-paired Zigbee lights before starting driver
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
        """Create/update HomeKit Lightbulb accessories for a Zigbee device."""
        if getattr(device, "nwk", 0) == 0x0000:
            return
        if self.hk_driver is None or self.hk_bridge is None:
            return

        added_any = False
        light_eps = [
            ep
            for ep_id, ep in sorted(device.endpoints.items())
            if ep_id not in (0, 242) and OnOff.cluster_id in getattr(ep, "in_clusters", {})
        ]

        if not light_eps:
            logger.info("Device %s (%s) has no OnOff light endpoints.", device.ieee, getattr(device, "model", "?"))
            return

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

            meta = self.store.ensure_device(key, default_name)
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

    async def permit_join(self, duration_s: int = 180) -> None:
        if not self.zb_app or not self.radio_ready:
            raise RuntimeError("Zigbee coordinator is not ready")
        duration_s = max(15, min(254, int(duration_s)))
        await self.zb_app.permit(duration_s)
        self.permit_join_until = time.time() + duration_s
        self.record_event(
            f"Pairing mode OPEN for {duration_s}s — hold paperclip in TRADFRI reset pinhole for 5s!"
        )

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
        app = web.Application()
        app.router.add_get("/", self._handle_index)
        app.router.add_get("/qr.svg", self._handle_qr_svg)
        app.router.add_get("/api/status", self._handle_status)
        app.router.add_post("/api/permit", self._handle_permit)
        app.router.add_post("/api/light/set", self._handle_light_set)
        app.router.add_post("/api/light/identify", self._handle_light_identify)
        app.router.add_post("/api/light/rename", self._handle_light_rename)
        app.router.add_post("/api/light/remove", self._handle_light_remove)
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
        now = time.time()
        permit_remaining = max(0, int(self.permit_join_until - now))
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
        return web.json_response(
            {
                "radio_ready": self.radio_ready,
                "radio_error": self.radio_error,
                "zigbee": net_info,
                "homekit": hk_info,
                "permit_join_remaining": permit_remaining,
                "lights": [l.to_dict() for l in sorted(self.lights.values(), key=lambda x: x.aid)],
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
        await light.apply_state(
            on=bool(on) if on is not None else None,
            brightness=int(brightness) if brightness is not None else None,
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

    async def _handle_toggle_all(self, request: web.Request) -> web.Response:
        if not self.lights:
            return web.json_response({"ok": True, "count": 0})
        any_on = any(l.is_on for l in self.lights.values())
        target = not any_on
        await asyncio.gather(
            *(l.apply_state(on=target, notify_hk=True) for l in self.lights.values()),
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
  padding: 24px 16px 48px;
}
.wrap { max-width: 780px; margin: 0 auto; display: flex; flex-direction: column; gap: 18px; }
.header { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; }
.header h1 { font-size: 1.45rem; font-weight: 700; color: #fff; }
.badge {
  display: inline-flex; align-items: center; gap: 7px;
  padding: 6px 12px; border-radius: 999px; font-size: 0.8rem; font-weight: 600;
  background: rgba(16, 185, 129, 0.15); color: #34d399; border: 1px solid rgba(52, 211, 153, 0.3);
}
.badge.warn { background: rgba(245, 158, 11, 0.16); color: #fbbf24; border-color: rgba(251, 191, 36, 0.3); }
.dot { width: 8px; height: 8px; border-radius: 50%; background: currentColor; }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(310px, 1fr)); gap: 18px; }
.card {
  background: rgba(255, 255, 255, 0.055);
  backdrop-filter: blur(12px);
  border: 1px solid rgba(255, 255, 255, 0.1);
  border-radius: 18px;
  padding: 22px;
  box-shadow: 0 8px 30px rgba(0, 0, 0, 0.25);
}
.card h2 { font-size: 1.05rem; color: #fff; margin-bottom: 8px; display: flex; align-items: center; justify-content: space-between; }
.sub { font-size: 0.86rem; color: #9ca3af; line-height: 1.45; margin-bottom: 14px; }
.qr-box {
  display: flex; align-items: center; gap: 18px; flex-wrap: wrap;
  background: rgba(0, 0, 0, 0.22); padding: 14px; border-radius: 14px;
}
.qr-box img { width: 132px; height: 132px; border-radius: 10px; background: #fff; flex-shrink: 0; }
.pin-label { font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.08em; color: #9ca3af; }
.pin {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 1.45rem; font-weight: 700; color: #fff; letter-spacing: 0.06em; margin: 4px 0 8px;
}
.btn {
  appearance: none; border: none; cursor: pointer;
  padding: 10px 16px; border-radius: 11px; font-weight: 600; font-size: 0.9rem;
  background: #3b82f6; color: #fff; transition: transform 0.1s, opacity 0.15s;
}
.btn:hover { opacity: 0.92; }
.btn:active { transform: scale(0.98); }
.btn.green { background: #10b981; }
.btn.ghost { background: rgba(255,255,255,0.09); color: #d1d5db; font-size: 0.8rem; padding: 7px 12px; }
.btn.danger { background: rgba(239, 68, 68, 0.18); color: #fca5a5; font-size: 0.78rem; padding: 6px 11px; }
.steps { font-size: 0.84rem; color: #cbd5e1; padding-left: 18px; line-height: 1.6; margin-bottom: 14px; }
.light-list { display: flex; flex-direction: column; gap: 12px; }
.light-row {
  background: rgba(0, 0, 0, 0.22); border: 1px solid rgba(255,255,255,0.08);
  border-radius: 14px; padding: 14px 16px; display: flex; flex-direction: column; gap: 10px;
}
.light-top { display: flex; justify-content: space-between; align-items: center; gap: 10px; }
.light-name { font-weight: 600; font-size: 1rem; color: #fff; }
.light-meta { font-size: 0.76rem; color: #9ca3af; }
.light-actions { display: flex; align-items: center; gap: 8px; }
.toggle-btn {
  min-width: 72px; padding: 8px 14px; border-radius: 999px; font-weight: 700; font-size: 0.85rem;
  border: none; cursor: pointer;
  background: rgba(255,255,255,0.12); color: #e5e7eb;
}
.toggle-btn.on { background: #fbbf24; color: #111827; box-shadow: 0 0 18px rgba(251, 191, 36, 0.4); }
.slider-row { display: flex; align-items: center; gap: 12px; }
.slider-row input[type=range] { flex: 1; accent-color: #fbbf24; cursor: pointer; }
.bri-val { width: 42px; text-align: right; font-size: 0.85rem; color: #d1d5db; font-variant-numeric: tabular-nums; }
.empty { text-align: center; padding: 24px 12px; color: #9ca3af; font-size: 0.9rem; }
.events { font-family: ui-monospace, SFMono-Regular, monospace; font-size: 0.78rem; color: #9ca3af; max-height: 150px; overflow-y: auto; display: flex; flex-direction: column; gap: 4px; }
</style>
</head>
<body>
<div class="wrap">
  <div class="header">
    <div>
      <h1>Beryl AX · IKEA Lights &amp; HomeKit</h1>
      <div class="sub" id="radioSub" style="margin:2px 0 0">Connecting to Sonoff Dongle Plus MG24...</div>
    </div>
    <div class="badge" id="radioBadge"><span class="dot"></span><span id="radioStatus">Starting...</span></div>
  </div>

  <div class="grid">
    <div class="card">
      <h2>
        <span>1. Pair IKEA TRÅDFRI Driver</span>
        <span class="badge warn" id="permitBadge" style="display:none"></span>
      </h2>
      <ol class="steps">
        <li>Click <b>Start Pairing (180s)</b> below.</li>
        <li>Use a paperclip to press &amp; hold the tiny <b>Reset pinhole</b> on your IKEA TRÅDFRI Wireless Driver for <b>~5 seconds</b> until the connected lights pulse/flash.</li>
        <li>Keep watching below — the driver will appear automatically within ~15 seconds!</li>
      </ol>
      <button class="btn green" id="permitBtn" onclick="startPermit()">Start Pairing (180s)</button>
    </div>

    <div class="card">
      <h2>
        <span>2. Add to Apple Home (iPhone)</span>
        <span class="badge" id="hkBadge">...</span>
      </h2>
      <p class="sub">Connect your iPhone to your Beryl AX Wi-Fi (<b>may you be happy</b>), open the <b>Apple Home</b> app &rarr; <b>+</b> &rarr; <b>Add Accessory</b>, and scan:</p>
      <div class="qr-box">
        <img src="/qr.svg" alt="HomeKit QR">
        <div>
          <div class="pin-label">HomeKit Setup Code</div>
          <div class="pin" id="hkPin">---</div>
          <div style="font-size:0.77rem;color:#9ca3af;margin-bottom:8px">If iOS says <i>Uncertified Accessory</i>, tap <b>Add Anyway</b>.</div>
          <button class="btn danger" onclick="resetHomeKit()">Reset Pairing</button>
        </div>
      </div>
    </div>
  </div>

  <div class="card">
    <h2>
      <span>Paired Lights (<span id="lightCount">0</span>)</span>
      <button class="btn ghost" onclick="toggleAll()">Toggle All</button>
    </h2>
    <div id="lightsContainer" class="light-list">
      <div class="empty">No IKEA lights paired yet. Click <b>Start Pairing (180s)</b> above and reset your TRÅDFRI driver!</div>
    </div>
  </div>

  <div class="card">
    <h2>Recent Activity</h2>
    <div class="events" id="eventsBox"></div>
  </div>
</div>

<script>
let draggingKey = null;

async function api(path, body) {
  const res = await fetch(path, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: body ? JSON.stringify(body) : '{}'
  });
  return res.json();
}

async function startPermit() {
  await api('/api/permit', {duration: 180});
  await refresh();
}

async function toggleLight(key, currentOn) {
  await api('/api/light/set', {key, on: !currentOn});
  await refresh();
}

async function setBrightness(key, val) {
  draggingKey = null;
  await api('/api/light/set', {key, brightness: parseInt(val, 10)});
  await refresh();
}

async function identifyLight(key) {
  await api('/api/light/identify', {key});
}

async function renameLight(key, currentName) {
  const name = prompt('Enter new name (also updates Apple Home):', currentName);
  if (name && name.trim()) {
    await api('/api/light/rename', {key, name: name.trim()});
    await refresh();
  }
}

async function removeLight(key, name) {
  if (confirm('Remove "' + name + '" from Zigbee network?')) {
    await api('/api/light/remove', {key});
    await refresh();
  }
}

async function toggleAll() {
  await api('/api/toggle-all');
  await refresh();
}

async function resetHomeKit() {
  if (confirm('Reset Apple HomeKit pairing state? You will need to re-scan the QR code in Apple Home.')) {
    await api('/api/homekit/reset');
    setTimeout(refresh, 3000);
  }
}

function esc(s) {
  return String(s || '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

async function refresh() {
  try {
    const r = await fetch('/api/status');
    const d = await r.json();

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

    document.getElementById('lightCount').textContent = d.lights.length;
    const lc = document.getElementById('lightsContainer');
    if (!d.lights.length) {
      lc.innerHTML = '<div class="empty">No IKEA lights paired yet. Click <b>Start Pairing (180s)</b> above and hold the reset pinhole on your TRÅDFRI driver!</div>';
    } else if (!draggingKey) {
      lc.innerHTML = d.lights.map(l => `
        <div class="light-row">
          <div class="light-top">
            <div>
              <div class="light-name">${esc(l.name)}</div>
              <div class="light-meta">${esc(l.manufacturer)} · ${esc(l.model)} · ${esc(l.ieee)}${l.lqi ? ' · LQI ' + l.lqi : ''}</div>
            </div>
            <div class="light-actions">
              <button class="btn ghost" onclick="identifyLight('${esc(l.key)}')" title="Blink light">Blink</button>
              <button class="btn ghost" onclick="renameLight('${esc(l.key)}', '${esc(l.name)}')">Rename</button>
              <button class="btn danger" onclick="removeLight('${esc(l.key)}', '${esc(l.name)}')">&times;</button>
              <button class="toggle-btn ${l.on ? 'on' : ''}" onclick="toggleLight('${esc(l.key)}', ${l.on})">${l.on ? 'ON' : 'OFF'}</button>
            </div>
          </div>
          ${l.has_brightness ? `
          <div class="slider-row">
            <span style="font-size:0.8rem;color:#9ca3af">Dim</span>
            <input type="range" min="1" max="100" value="${l.brightness}"
              onmousedown="draggingKey='${esc(l.key)}'" ontouchstart="draggingKey='${esc(l.key)}'"
              oninput="this.nextElementSibling.textContent=this.value+'%'"
              onchange="setBrightness('${esc(l.key)}', this.value)">
            <span class="bri-val">${l.brightness}%</span>
          </div>` : ''}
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
