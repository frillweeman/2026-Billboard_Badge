"""TRMNL (BYOS) client: shows pages served by a TRMNL-compatible server.

Talks the TRMNL device protocol (GET /api/setup, GET /api/display, then the
image at image_url) so a self-hosted server such as LaraPaper can cycle pages
(bus times, calendar, ...) on the badge.

Two ways to redraw, picked by "refresh" in data/trmnl.json:
  "factory"  the panel's own waveform through the stock driver (lib/epd.py): about
             33 s of flashing, black/white/red, the cleanest result (default)
  "flash"    a few short black/white flashes, then lib/epd_partial.py: about 10 s,
             black and white only (red is drawn as black), faint ghosting

Config:
  data/wlan_credentials.json  [{"ssid": "...", "key": "..."}]  (same as http_poller)
  data/trmnl.json             see trmnl.sample.json
"""

import asyncio as aio
import framebuf
import gc
import os
import struct
import sys

import network
import requests
from ubinascii import hexlify

from apps.base_app import BaseApp
from lib.board import reg_in_v_sns
from lib.epd import display
from lib.epd_partial import PartialEPD
from lib.json_configs import load, store
from lib.large_png import show_png

WLAN_CREDENTIALS_FILE = "data/wlan_credentials.json"
CONFIG_FILE = "data/trmnl.json"
FW_VERSION = "badge-trmnl-0.1"
WIDTH = 960
HEIGHT = 672
FLASHES = 3   # "flash" refresh only: black/white flashes before a redraw, ~3 s each
PLANE_BYTES = WIDTH * HEIGHT // 8

DEFAULTS = {
    "server": "",           # e.g. "http://192.168.1.10:4567" (no trailing slash)
    "api_key": "",          # filled in by /api/setup
    "refresh": "factory",   # or "flash", see above
    "min_refresh": 10,      # never poll faster than this many seconds
    "retry": 30,            # wait this long after a failed cycle
    "keep_wifi_under": 90,  # stay on WiFi between cycles when the refresh interval is below this
}


def decode_bmp(data, buf):
    """Copy an uncompressed 1-bit BMP into buf (960 x 672, MONO_HLSB, 1 = black).

    This is TRMNL's native image format (what "BMP3 1-bit" servers send). Rows
    are byte-aligned in both formats, so each row is a slice copy, inverted
    when the file's palette makes bit 1 white. Images smaller than the panel
    are placed top-left (width must be a multiple of 8); buf should be cleared.
    """
    if data[:2] != b"BM":
        raise ValueError("not a BMP")
    offset, header = struct.unpack_from("<II", data, 10)
    width, height, _planes, bpp, compression = struct.unpack_from("<iiHHI", data, 18)
    if bpp != 1 or compression != 0 or header < 40:
        raise ValueError("need an uncompressed 1-bit BMP (BMP3 1-bit)")
    top_down = height < 0
    height = abs(height)
    if width % 8 or width > WIDTH or height > HEIGHT:
        raise ValueError("BMP is %dx%d, panel is %dx%d" % (width, height, WIDTH, HEIGHT))
    pal = 14 + header
    # Palette entries are B, G, R, 0. Bit 1 is black when entry 1 is the darker one.
    invert = sum(data[pal + 4:pal + 7]) >= sum(data[pal:pal + 3])
    stride = ((width + 31) // 32) * 4
    wb = width // 8
    mask = int.from_bytes(b"\xff" * wb, "big")
    row_bytes = WIDTH // 8
    for y in range(height):
        src = offset + (y if top_down else height - 1 - y) * stride
        row = bytes(data[src:src + wb])
        if invert:
            row = (int.from_bytes(row, "big") ^ mask).to_bytes(wb, "big")
        dst = y * row_bytes
        buf[dst:dst + wb] = row


def _int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class TrmnlApp(BaseApp):
    def __init__(self, name: str | None = None) -> None:
        super().__init__("TRMNL")
        self.nic = network.WLAN(network.WLAN.IF_STA)
        self.panel = PartialEPD()
        self.task = None
        self.cfg = dict(DEFAULTS)
        self.last_filename = None
        self.shown = None           # "factory" refresh: the (black, red) planes on the panel
        self.battery = 0.0

    # ---- app lifecycle -----------------------------------------------------

    def run(self):
        # Called repeatedly by the app switcher; must return quickly.
        if self.launched and self.task is None:
            self.task = aio.create_task(self._main())

    def on_exit(self):
        """Leaving for the menu: stop and hand the panel back to the stock driver."""
        if self.task is not None:
            self.task.cancel()
            self.task = None

    # ---- config ------------------------------------------------------------

    def _load_config(self):
        cfg = dict(DEFAULTS)
        cfg.update(load(CONFIG_FILE))
        cfg["server"] = cfg["server"].rstrip("/")
        self.cfg = cfg
        if not cfg["server"]:
            raise ValueError("data/trmnl.json needs a \"server\" URL")

    def _save_api_key(self, key):
        self.cfg["api_key"] = key
        try:
            saved = load(CONFIG_FILE)
        except Exception:
            saved = {}
        saved["api_key"] = key
        store(saved, CONFIG_FILE)

    # ---- main task ---------------------------------------------------------

    async def _main(self):
        try:
            self._load_config()
            if self.cfg["refresh"] == "flash":
                await self.panel.start()   # takes the panel from the stock driver until stop()
            self.last_filename = None
            self.shown = None
            while True:
                delay = self.cfg["retry"]
                try:
                    delay = await self._cycle()
                except Exception as ex:
                    print("trmnl: cycle failed:", ex)
                    sys.print_exception(ex)
                    self._wifi_off()
                gc.collect()
                await aio.sleep(delay)
        except Exception as ex:
            print("trmnl: stopped:", ex)
            sys.print_exception(ex)
        finally:
            self._wifi_off()
            try:
                await self.panel.stop()
            except Exception as ex:
                sys.print_exception(ex)

    async def _cycle(self):
        """One pass: ask the server, fetch the image if it changed, show it. Returns seconds to wait."""
        if not (self.nic.active() and self.nic.isconnected()):
            self.battery = self._battery_volts()   # before WiFi: the pin is on ADC2
        battery = self.battery
        await self._connect()
        mac = hexlify(self.nic.config("mac"), ":").decode().upper()
        image = None
        refresh = self.cfg["retry"]
        try:
            if not self.cfg["api_key"]:
                self._setup(mac)
            info = self._display(mac, battery)
            refresh = max(_int(info.get("refresh_rate"), 60), self.cfg["min_refresh"])
            url = info.get("image_url")
            name = info.get("filename") or url
            if url and name != self.last_filename:
                image = self._download(url)
        except BaseException:
            self._wifi_off()
            raise
        if refresh >= self.cfg["keep_wifi_under"]:
            self._wifi_off()   # long gap: save power. Short gap: staying joined saves seconds per cycle.

        if image is not None:
            await self._show(image)
            self.last_filename = name   # only once it is really on the panel
        return refresh

    # ---- WiFi --------------------------------------------------------------

    async def _connect(self):
        self.nic.active(True)
        if self.nic.isconnected():
            return
        for cred in load(WLAN_CREDENTIALS_FILE):
            print("trmnl: connecting to", cred["ssid"])
            try:
                self.nic.connect(cred["ssid"], cred["key"])
            except Exception as ex:
                sys.print_exception(ex)
                continue
            for _ in range(40):
                if self.nic.isconnected():
                    print("trmnl: connected, ip", self.nic.ipconfig("addr4"))
                    return
                await aio.sleep_ms(250)
        raise OSError("could not join any configured WiFi network")

    def _wifi_off(self):
        try:
            if self.nic.active():
                self.nic.disconnect()
                self.nic.active(False)
        except Exception:
            pass

    def _battery_volts(self):
        try:
            return reg_in_v_sns.read_uv() * 2 / 1000000   # 1/2 divider on the board
        except Exception:
            return 0.0

    # ---- TRMNL protocol ----------------------------------------------------

    def _get_json(self, path, headers):
        url = self.cfg["server"] + path
        print("trmnl: GET", url)
        r = requests.get(url, headers=headers)
        try:
            if r.status_code == 404:
                return None
            if not 200 <= r.status_code < 300:
                raise OSError("%s: HTTP %d" % (path, r.status_code))
            return r.json()
        finally:
            r.close()

    def _setup(self, mac):
        """GET /api/setup: the server hands out an api_key for this MAC."""
        data = self._get_json("/api/setup", {"ID": mac, "FW-Version": FW_VERSION, "Model": "badge"})
        key = data.get("api_key") if data else None
        if not key:
            # Servers with auto-join (LaraPaper) register the device on the first
            # /api/display call, so invent a token and let them keep it.
            key = hexlify(os.urandom(11)).decode()
            print("trmnl: setup gave no api_key, using a generated one")
        self._save_api_key(key)

    def _display(self, mac, battery):
        """GET /api/display: which image to show and when to come back."""
        headers = {
            "ID": mac,
            "Access-Token": self.cfg["api_key"],
            "Width": str(WIDTH),
            "Height": str(HEIGHT),
            "FW-Version": FW_VERSION,
            "Battery-Voltage": "%.2f" % battery,
            "RSSI": str(self.nic.status("rssi")),
            "Refresh-Rate": str(self.cfg["min_refresh"]),
        }
        info = self._get_json("/api/display", headers)
        if info is None:
            # Server doesn't know this key (new server or wiped DB): set up again next cycle.
            self._save_api_key("")
            raise OSError("server does not know this device (404)")
        print("trmnl: display ->", info)
        return info

    def _download(self, url):
        print("trmnl: GET", url)
        r = requests.get(url)
        try:
            if not 200 <= r.status_code < 300:
                raise OSError("image: HTTP %d" % r.status_code)
            return r.content
        finally:
            r.close()

    # ---- display -----------------------------------------------------------

    async def _show(self, image):
        """Redraw the panel, but only if the picture changed."""
        if self.cfg["refresh"] == "flash":
            await self._show_flash(image)
        else:
            await self._show_factory(image)

    def _decode(self, image, black, red):
        """Draw a 1-bit BMP or a palette PNG into two cleared planes."""
        if image[:2] == b"BM":
            decode_bmp(image, black)
        else:
            show_png(None, black, red, data=image)

    async def _show_factory(self, image):
        black = bytearray(PLANE_BYTES)
        red = bytearray(PLANE_BYTES)
        self._decode(image, black, red)
        if self.shown == (black, red):
            print("trmnl: picture unchanged, panel left alone")
            return
        display.black.blit(framebuf.FrameBuffer(black, WIDTH, HEIGHT, framebuf.MONO_HLSB), 0, 0)
        display.red.blit(framebuf.FrameBuffer(red, WIDTH, HEIGHT, framebuf.MONO_HLSB), 0, 0)
        display.update()
        while not display.is_done_updating():
            await aio.sleep_ms(200)
        self.shown = (black, red)
        print("trmnl: panel redrawn (factory refresh)")

    async def _show_flash(self, image):
        panel = self.panel
        panel.clear()
        red = bytearray(PLANE_BYTES)
        self._decode(image, panel.buf, red)
        # No red in this mode: draw red pixels black rather than lose them.
        panel.fb.blit(framebuf.FrameBuffer(red, WIDTH, HEIGHT, framebuf.MONO_HLSB), 0, 0, 0)
        if not panel.changed():
            print("trmnl: picture unchanged, panel left alone")
            return
        for _ in range(FLASHES - 1):     # invert back and forth to shake off ghosting
            await panel.wipe()
        await panel.restart(wipe=True)   # the last flash, then a fresh session to draw in
        ms = await panel.show()
        print("trmnl: panel redrawn (%d ms after the flashes)" % ms)
