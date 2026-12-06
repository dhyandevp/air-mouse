import argparse
import ctypes
import fcntl
import glob
import json
import math
import os
import select
import socket
import struct
import termios
import threading
import time
from pathlib import Path

import cairo
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402

UDP_IP = "0.0.0.0"
DEFAULT_PORT = 4210
DEFAULT_SPEED = 3.0
DEFAULT_SMOOTHING = 0.05
APP_VERSION = "1.0.0"
SITE_URL = "https://air-mouse.dhyandev.sbs"
WEB_FLASHER_URL = "https://airmouseflasher.dhyandev.sbs"
REPO_URL = "https://github.com/dhyandevp/air-mouse"
CONFIG_PATH = Path.home() / ".config" / "air-mouse" / "config.json"
AUTOSTART_PATH = Path.home() / ".config" / "autostart" / "dev.dhyandev.AirMouse.desktop"
LAUNCHER_PATH = Path.home() / ".local" / "bin" / "air-mouse"

# Linux input/uinput constants
EV_SYN = 0x00
EV_KEY = 0x01
EV_REL = 0x02
SYN_REPORT = 0x00
REL_X = 0x00
REL_Y = 0x01
BTN_LEFT = 0x110
BTN_RIGHT = 0x111

UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565
UI_SET_RELBIT = 0x40045566
UI_DEV_SETUP = 0x405C5503
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502
BUS_VIRTUAL = 0x06

INPUT_EVENT_FMT = "llHHi"


# --- Native Rust Tracking & Calibration Core (FFI) ---

def _load_rust_core() -> ctypes.CDLL:
    here = Path(__file__).resolve().parent
    candidates = [
        here / "libair_mouse_core.so",
        here / "tracking_core" / "target" / "release" / "libair_mouse_core.so",
        Path("/app/lib/libair_mouse_core.so"),
        Path("/usr/local/lib/libair_mouse_core.so"),
    ]
    for path in candidates:
        if path.is_file():
            return ctypes.CDLL(str(path))
    raise RuntimeError(
        "Missing libair_mouse_core.so. Build it with: cd tracking_core && cargo build --release"
    )


_CORE = _load_rust_core()


class ParsedPacket(ctypes.Structure):
    _fields_ = [
        ("gyro", ctypes.c_double * 3),
        ("left", ctypes.c_int32),
        ("right", ctypes.c_int32),
        ("dt_us", ctypes.c_uint32),
        ("is_v2", ctypes.c_int32),
        ("frozen", ctypes.c_int32),
    ]


class TrackerConfig(ctypes.Structure):
    _fields_ = [
        ("offset", ctypes.c_double * 3),
        ("proj_x", ctypes.c_double * 3),
        ("proj_y", ctypes.c_double * 3),
        ("deadzone", ctypes.c_double),
        ("speed", ctypes.c_double),
        ("smoothing", ctypes.c_double),
        ("invert_x", ctypes.c_int32),
        ("invert_y", ctypes.c_int32),
    ]


class TrackOutput(ctypes.Structure):
    _fields_ = [
        ("move_x", ctypes.c_int32),
        ("move_y", ctypes.c_int32),
        ("left", ctypes.c_int32),
        ("right", ctypes.c_int32),
        ("vel_x", ctypes.c_double),
        ("vel_y", ctypes.c_double),
        ("is_v2", ctypes.c_int32),
    ]


class CalStatus(ctypes.Structure):
    _fields_ = [
        ("stage", ctypes.c_int32),
        ("progress", ctypes.c_double),
        ("speed_mag", ctypes.c_double),
        ("sample_count", ctypes.c_uint32),
        ("is_v2", ctypes.c_int32),
        ("error_code", ctypes.c_int32),
        ("has_packet", ctypes.c_int32),
        ("can_confirm", ctypes.c_int32),
        ("move_x", ctypes.c_int32),
        ("move_y", ctypes.c_int32),
        ("left", ctypes.c_int32),
        ("right", ctypes.c_int32),
        ("vel_x", ctypes.c_double),
        ("vel_y", ctypes.c_double),
        ("arena_x", ctypes.c_double),
        ("arena_y", ctypes.c_double),
        ("quadrants_mask", ctypes.c_uint32),
        ("test_travel_px", ctypes.c_double),
        ("target_hit", ctypes.c_int32),
        ("offset", ctypes.c_double * 3),
        ("proj_x", ctypes.c_double * 3),
        ("proj_y", ctypes.c_double * 3),
        ("deadzone", ctypes.c_double),
        ("raw_vec", ctypes.c_double * 3),
    ]


_CORE.am_parse_line.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.POINTER(ParsedPacket)]
_CORE.am_parse_line.restype = ctypes.c_int32

_CORE.am_tracker_new.argtypes = []
_CORE.am_tracker_new.restype = ctypes.c_void_p

_CORE.am_tracker_free.argtypes = [ctypes.c_void_p]
_CORE.am_tracker_free.restype = None

_CORE.am_tracker_reset.argtypes = [ctypes.c_void_p]
_CORE.am_tracker_reset.restype = None

_CORE.am_tracker_process_line.argtypes = [
    ctypes.c_void_p,
    ctypes.c_char_p,
    ctypes.c_size_t,
    ctypes.c_double,
    ctypes.POINTER(TrackerConfig),
    ctypes.POINTER(TrackOutput),
]
_CORE.am_tracker_process_line.restype = ctypes.c_int32

_CORE.am_cal_new.argtypes = [ctypes.c_double, ctypes.c_double]
_CORE.am_cal_new.restype = ctypes.c_void_p

_CORE.am_cal_free.argtypes = [ctypes.c_void_p]
_CORE.am_cal_free.restype = None

_CORE.am_cal_set_tuning.argtypes = [
    ctypes.c_void_p,
    ctypes.c_double,
    ctypes.c_double,
    ctypes.c_int32,
    ctypes.c_int32,
]
_CORE.am_cal_set_tuning.restype = None

_CORE.am_cal_retry_step.argtypes = [ctypes.c_void_p, ctypes.c_double]
_CORE.am_cal_retry_step.restype = None

_CORE.am_cal_confirm_step.argtypes = [ctypes.c_void_p, ctypes.c_double]
_CORE.am_cal_confirm_step.restype = None

_CORE.am_cal_mark_target_hit.argtypes = [ctypes.c_void_p]
_CORE.am_cal_mark_target_hit.restype = None

_CORE.am_cal_tick.argtypes = [ctypes.c_void_p, ctypes.c_double, ctypes.POINTER(CalStatus)]
_CORE.am_cal_tick.restype = ctypes.c_int32

_CORE.am_cal_feed_line.argtypes = [
    ctypes.c_void_p,
    ctypes.c_char_p,
    ctypes.c_size_t,
    ctypes.c_double,
    ctypes.POINTER(CalStatus),
]
_CORE.am_cal_feed_line.restype = ctypes.c_int32

_CORE.am_compute_resting_stats.argtypes = [
    ctypes.POINTER(ctypes.c_double),
    ctypes.c_size_t,
    ctypes.c_int32,
    ctypes.POINTER(ctypes.c_double),
    ctypes.POINTER(ctypes.c_double),
]
_CORE.am_compute_resting_stats.restype = ctypes.c_int32


def rust_parse_line(raw: bytes) -> ParsedPacket | None:
    pkt = ParsedPacket()
    if _CORE.am_parse_line(raw, len(raw), ctypes.byref(pkt)) == 1:
        return pkt
    return None


def rust_compute_resting_stats(
    samples: list[tuple[float, float, float]], is_v2: bool
) -> tuple[list[float], float]:
    n = len(samples)
    flat = (ctypes.c_double * (n * 3))()
    for i, (x, y, z) in enumerate(samples):
        flat[i * 3] = x
        flat[i * 3 + 1] = y
        flat[i * 3 + 2] = z
    off_arr = (ctypes.c_double * 3)()
    dz = ctypes.c_double(0.8)
    _CORE.am_compute_resting_stats(flat, n, 1 if is_v2 else 0, off_arr, ctypes.byref(dz))
    return [float(off_arr[0]), float(off_arr[1]), float(off_arr[2])], float(dz.value)


class RustTracker:
    """Managed handle around the native Rust tracking engine."""

    def __init__(self) -> None:
        self._ptr = _CORE.am_tracker_new()

    def reset(self) -> None:
        if self._ptr:
            _CORE.am_tracker_reset(self._ptr)

    def process_line(
        self, raw: bytes, now_s: float, cfg: TrackerConfig
    ) -> TrackOutput | None:
        out = TrackOutput()
        if _CORE.am_tracker_process_line(
            self._ptr, raw, len(raw), now_s, ctypes.byref(cfg), ctypes.byref(out)
        ) == 1:
            return out
        return None

    def close(self) -> None:
        if self._ptr:
            _CORE.am_tracker_free(self._ptr)
            self._ptr = None

    def __del__(self) -> None:
        self.close()


class RustCalibration:
    """Managed handle around the native Rust 4-stage calibration engine."""

    def __init__(self, speed: float, smoothing: float) -> None:
        self._ptr = _CORE.am_cal_new(speed, smoothing)

    def set_tuning(
        self, speed: float, smoothing: float, invert_x: bool, invert_y: bool
    ) -> None:
        if self._ptr:
            _CORE.am_cal_set_tuning(
                self._ptr, speed, smoothing, 1 if invert_x else 0, 1 if invert_y else 0
            )

    def retry_step(self, now_s: float) -> None:
        if self._ptr:
            _CORE.am_cal_retry_step(self._ptr, now_s)

    def confirm_step(self, now_s: float) -> None:
        if self._ptr:
            _CORE.am_cal_confirm_step(self._ptr, now_s)

    def mark_target_hit(self) -> None:
        if self._ptr:
            _CORE.am_cal_mark_target_hit(self._ptr)

    def tick(self, now_s: float) -> CalStatus:
        st = CalStatus()
        if self._ptr:
            _CORE.am_cal_tick(self._ptr, now_s, ctypes.byref(st))
        return st

    def feed_line(self, raw: bytes, now_s: float) -> CalStatus | None:
        if not self._ptr:
            return None
        st = CalStatus()
        if _CORE.am_cal_feed_line(self._ptr, raw, len(raw), now_s, ctypes.byref(st)) == 1:
            return st
        return None

    def close(self) -> None:
        if self._ptr:
            _CORE.am_cal_free(self._ptr)
            self._ptr = None

    def __del__(self) -> None:
        self.close()


class UInputSetup(ctypes.Structure):
    _fields_ = [
        ("bustype", ctypes.c_uint16),
        ("vendor", ctypes.c_uint16),
        ("product", ctypes.c_uint16),
        ("version", ctypes.c_uint16),
        ("name", ctypes.c_char * 80),
        ("ff_effects_max", ctypes.c_uint32),
    ]


class UInputMouse:
    """Native Linux /dev/uinput virtual mouse (avoids Wayland Remote Desktop prompts)."""

    def __init__(self) -> None:
        self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        try:
            fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_KEY)
            fcntl.ioctl(self.fd, UI_SET_KEYBIT, BTN_LEFT)
            fcntl.ioctl(self.fd, UI_SET_KEYBIT, BTN_RIGHT)

            fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_REL)
            fcntl.ioctl(self.fd, UI_SET_RELBIT, REL_X)
            fcntl.ioctl(self.fd, UI_SET_RELBIT, REL_Y)

            setup = UInputSetup()
            setup.bustype = BUS_VIRTUAL
            setup.vendor = 0x1234
            setup.product = 0x5678
            setup.version = 1
            setup.name = b"Air Mouse Virtual Mouse"
            setup.ff_effects_max = 0

            fcntl.ioctl(self.fd, UI_DEV_SETUP, setup)
            fcntl.ioctl(self.fd, UI_DEV_CREATE)
        except Exception:
            os.close(self.fd)
            raise

    def _emit(self, ev_type: int, code: int, value: int) -> None:
        if self.fd < 0:
            return
        now = time.time()
        sec = int(now)
        usec = int((now - sec) * 1_000_000)
        os.write(self.fd, struct.pack(INPUT_EVENT_FMT, sec, usec, ev_type, code, value))

    def _sync(self) -> None:
        self._emit(EV_SYN, SYN_REPORT, 0)

    def move(self, dx: int, dy: int) -> None:
        if dx != 0:
            self._emit(EV_REL, REL_X, dx)
        if dy != 0:
            self._emit(EV_REL, REL_Y, dy)
        if dx != 0 or dy != 0:
            self._sync()

    def set_button(self, code: int, pressed: bool) -> None:
        self._emit(EV_KEY, code, 1 if pressed else 0)
        self._sync()

    def close(self) -> None:
        if self.fd >= 0:
            try:
                fcntl.ioctl(self.fd, UI_DEV_DESTROY)
            except OSError:
                pass
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = -1


def find_serial_port() -> str | None:
    ports = sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*"))
    return ports[0] if ports else None


class SerialPacketReader:
    """Zero-dependency 115200 8N1 USB Serial reader using termios + select."""

    def __init__(self, port: str) -> None:
        self.port = port
        self.fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            attrs = termios.tcgetattr(self.fd)
            attrs[0] = 0  # iflag: raw
            attrs[1] = 0  # oflag: raw
            attrs[2] = (termios.CS8 | termios.CREAD | termios.CLOCAL) & ~termios.HUPCL
            attrs[3] = 0  # lflag: non-canonical, no echo
            attrs[4] = termios.B115200
            attrs[5] = termios.B115200
            attrs[6][termios.VMIN] = 1
            attrs[6][termios.VTIME] = 0
            termios.tcsetattr(self.fd, termios.TCSAFLUSH, attrs)
            time.sleep(0.05)
            termios.tcflush(self.fd, termios.TCIFLUSH)
        except Exception:
            os.close(self.fd)
            raise
        self._buf = bytearray()

    def read_line(self, timeout: float = 0.2) -> bytes | None:
        deadline = time.monotonic() + timeout
        while True:
            nl = self._buf.find(b"\n")
            if nl != -1:
                line = bytes(self._buf[:nl]).strip()
                del self._buf[: nl + 1]
                if line:
                    return line
                continue

            rem = max(0.0, deadline - time.monotonic())
            r, _, _ = select.select([self.fd], [], [], rem)
            if not r:
                return None

            # Drain available bytes once ready without spinning on empty reads
            while True:
                try:
                    chunk = os.read(self.fd, 4096)
                except BlockingIOError:
                    break
                if not chunk:
                    if not os.path.exists(self.port):
                        raise OSError("USB serial device disconnected")
                    break
                self._buf.extend(chunk)
                if len(self._buf) > 4096:
                    last_nl = self._buf.rfind(b"\n", 0, -512)
                    if last_nl != -1:
                        del self._buf[: last_nl + 1]
                if len(chunk) < 4096:
                    break

    def close(self) -> None:
        if self.fd >= 0:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = -1


def default_config() -> dict:
    return {
        "offset": [0.0, 0.0, 0.0],
        "proj_x": [0.0, 0.0, -1.0],
        "proj_y": [-1.0, 0.0, 0.0],
        "deadzone": 1.2,
        "invert_x": False,
        "invert_y": False,
        "speed": DEFAULT_SPEED,
        "smoothing": DEFAULT_SMOOTHING,
        "mode": "wifi",
        "allowed_ip": "",
        "setup_done": False,
    }


def _parse_vec3(val: object, default: list[float]) -> list[float]:
    if isinstance(val, list) and len(val) == 3 and all(isinstance(v, (int, float)) for v in val):
        return [float(val[0]), float(val[1]), float(val[2])]
    return list(default)


def load_config() -> dict:
    config = default_config()
    if CONFIG_PATH.exists():
        try:
            with CONFIG_PATH.open("r", encoding="utf-8") as f:
                data = json.load(f)
            config["offset"] = _parse_vec3(data.get("offset"), config["offset"])
            config["proj_x"] = _parse_vec3(data.get("proj_x"), config["proj_x"])
            config["proj_y"] = _parse_vec3(data.get("proj_y"), config["proj_y"])
            for key in ("deadzone", "speed", "smoothing"):
                if key in data and isinstance(data[key], (int, float)):
                    config[key] = float(data[key])
            if isinstance(data.get("invert_x"), bool):
                config["invert_x"] = data["invert_x"]
            elif data.get("x_sign") == -1:
                config["invert_x"] = True
            if isinstance(data.get("invert_y"), bool):
                config["invert_y"] = data["invert_y"]
            elif data.get("y_sign") == -1:
                config["invert_y"] = True
            if data.get("mode") in ("wifi", "usb"):
                config["mode"] = data["mode"]
            if isinstance(data.get("allowed_ip"), str):
                config["allowed_ip"] = data["allowed_ip"].strip()
            if isinstance(data.get("setup_done"), bool):
                config["setup_done"] = data["setup_done"]
        except (OSError, json.JSONDecodeError):
            pass
    return config


def save_config(config: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with CONFIG_PATH.open("w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)


def build_tracker_config(config: dict) -> TrackerConfig:
    cfg = TrackerConfig()
    for i in range(3):
        cfg.offset[i] = config["offset"][i]
        cfg.proj_x[i] = config["proj_x"][i]
        cfg.proj_y[i] = config["proj_y"][i]
    cfg.deadzone = config["deadzone"]
    cfg.speed = config["speed"]
    cfg.smoothing = config["smoothing"]
    cfg.invert_x = 1 if config.get("invert_x", False) else 0
    cfg.invert_y = 1 if config.get("invert_y", False) else 0
    return cfg


def is_autostart_enabled() -> bool:
    return AUTOSTART_PATH.exists()


def set_autostart_enabled(enabled: bool) -> None:
    if enabled:
        exec_cmd = (
            "flatpak run dev.dhyandev.AirMouse"
            if Path("/.flatpak-info").exists()
            else str(LAUNCHER_PATH)
        )
        AUTOSTART_PATH.parent.mkdir(parents=True, exist_ok=True)
        AUTOSTART_PATH.write_text(
            "[Desktop Entry]\n"
            "Version=1.0\n"
            "Type=Application\n"
            "Name=Air Mouse\n"
            "Comment=Wi-Fi & USB Air Mouse receiver\n"
            f"Exec={exec_cmd}\n"
            "Icon=dev.dhyandev.AirMouse\n"
            "Terminal=false\n"
            "X-GNOME-Autostart-enabled=true\n",
            encoding="utf-8",
        )
    else:
        if AUTOSTART_PATH.exists():
            AUTOSTART_PATH.unlink()


def drain_udp_socket(sock: socket.socket) -> None:
    """Flush any stale queued UDP datagrams without blocking."""
    prev_timeout = sock.gettimeout()
    try:
        sock.setblocking(False)
        for _ in range(256):
            try:
                sock.recvfrom(1024)
            except BlockingIOError:
                break
    except OSError:
        pass
    finally:
        try:
            sock.settimeout(prev_timeout)
        except OSError:
            pass


CAL_STAGE_LABELS = (
    "1. Desk",
    "2. Hand",
    "3. Right",
    "4. Left",
    "5. Up",
    "6. Down",
    "7. Aim Box",
    "8. Live",
)


class CalibrationWindow(Adw.Window):
    """8-step manual-confirm Guided Movement & Drift Calibration with live mouse test."""

    def __init__(
        self,
        parent: Adw.ApplicationWindow,
        speed: float,
        smoothing: float,
        on_done,
    ) -> None:
        super().__init__(transient_for=parent, modal=True, title="Mouse Calibration (8 Steps)")
        self.set_default_size(840, 580)
        self.speed = speed
        self.smoothing = smoothing
        self.on_done = on_done

        self.lock = threading.RLock()
        self.closed = False
        self.engine = RustCalibration(speed, smoothing)
        self.status = self.engine.tick(time.monotonic())
        self.error_msg: str | None = None
        self.prev_left = 0
        self.prev_right = 0
        self._last_mouse: UInputMouse | None = None
        self._saved = False

        toolbar_view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        cancel_btn = Gtk.Button(label="Cancel")
        cancel_btn.connect("clicked", lambda _b: self.close())
        header.pack_start(cancel_btn)

        self.retry_btn = Gtk.Button(label="Retry Step")
        self.retry_btn.connect("clicked", self._on_retry_clicked)
        header.pack_end(self.retry_btn)
        toolbar_view.add_top_bar(header)

        root_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        overlay = Gtk.Overlay()
        overlay.set_hexpand(True)
        overlay.set_vexpand(True)

        self.canvas = Gtk.DrawingArea()
        self.canvas.set_hexpand(True)
        self.canvas.set_vexpand(True)
        self.canvas.set_draw_func(self._on_draw)
        overlay.set_child(self.canvas)

        # Interactive target button shown only in Step 8 (Live Real-Mouse Test)
        self.target_btn = Gtk.Button(label="Move Real Mouse Here & Click to Save")
        self.target_btn.add_css_class("suggested-action")
        self.target_btn.add_css_class("pill")
        self.target_btn.set_halign(Gtk.Align.CENTER)
        self.target_btn.set_valign(Gtk.Align.CENTER)
        self.target_btn.set_margin_top(28)
        self.target_btn.set_size_request(280, 68)
        self.target_btn.set_visible(False)
        self.target_btn.connect("clicked", self._on_save_clicked)
        overlay.add_overlay(self.target_btn)

        root_box.append(overlay)

        # Bottom action & tuning bar
        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        footer.set_margin_top(10)
        footer.set_margin_bottom(12)
        footer.set_margin_start(16)
        footer.set_margin_end(16)

        self.invert_x_check = Gtk.CheckButton(label="Invert Left / Right")
        self.invert_x_check.set_visible(False)
        self.invert_x_check.connect("toggled", self._on_tuning_changed)
        self.invert_y_check = Gtk.CheckButton(label="Invert Up / Down")
        self.invert_y_check.set_visible(False)
        self.invert_y_check.connect("toggled", self._on_tuning_changed)
        footer.append(self.invert_x_check)
        footer.append(self.invert_y_check)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        footer.append(spacer)

        self.confirm_btn = Gtk.Button(label="Next Step")
        self.confirm_btn.add_css_class("suggested-action")
        self.confirm_btn.set_sensitive(False)
        self.confirm_btn.connect("clicked", self._on_confirm_clicked)
        footer.append(self.confirm_btn)

        self.save_btn = Gtk.Button(label="Save Calibration")
        self.save_btn.add_css_class("suggested-action")
        self.save_btn.set_visible(False)
        self.save_btn.connect("clicked", self._on_save_clicked)
        footer.append(self.save_btn)

        root_box.append(footer)
        toolbar_view.set_content(root_box)
        self.set_content(toolbar_view)

        self.connect("close-request", self._on_close)
        GLib.timeout_add(33, self._on_tick)

    def _on_close(self, _win) -> bool:
        with self.lock:
            self.closed = True
            if self._last_mouse is not None:
                try:
                    if self.prev_left:
                        self._last_mouse.set_button(BTN_LEFT, False)
                        self.prev_left = 0
                    if self.prev_right:
                        self._last_mouse.set_button(BTN_RIGHT, False)
                        self.prev_right = 0
                except OSError:
                    pass
                self._last_mouse = None
            self.engine.close()
        return False

    def _on_retry_clicked(self, _btn: Gtk.Button) -> None:
        with self.lock:
            self.error_msg = None
            self.engine.retry_step(time.monotonic())
            self.status = self.engine.tick(time.monotonic())

    def _on_confirm_clicked(self, _btn: Gtk.Button) -> None:
        with self.lock:
            self.engine.confirm_step(time.monotonic())
            self.status = self.engine.tick(time.monotonic())
            if self.status.stage == 8:
                self._commit_and_close()

    def _on_save_clicked(self, _btn: Gtk.Button) -> None:
        with self.lock:
            self.engine.mark_target_hit()
            self.status = self.engine.tick(time.monotonic())
            self._commit_and_close()

    def _on_tuning_changed(self, _btn: Gtk.CheckButton) -> None:
        with self.lock:
            self.engine.set_tuning(
                self.speed,
                self.smoothing,
                self.invert_x_check.get_active(),
                self.invert_y_check.get_active(),
            )
            self.status = self.engine.tick(time.monotonic())

    def _commit_and_close(self) -> None:
        if self._saved or self.closed:
            return
        self._saved = True
        st = self.status
        result = {
            "offset": [round(st.offset[0], 3), round(st.offset[1], 3), round(st.offset[2], 3)],
            "proj_x": [round(st.proj_x[0], 4), round(st.proj_x[1], 4), round(st.proj_x[2], 4)],
            "proj_y": [round(st.proj_y[0], 4), round(st.proj_y[1], 4), round(st.proj_y[2], 4)],
            "deadzone": round(st.deadzone, 2),
            "invert_x": self.invert_x_check.get_active(),
            "invert_y": self.invert_y_check.get_active(),
        }
        GLib.idle_add(self._finish_and_close, result)

    def _finish_and_close(self, result: dict) -> bool:
        if not self.closed:
            self.on_done(result)
            self.close()
        return False

    def feed_line(
        self, raw_line: bytes, now_s: float, mouse: UInputMouse | None = None
    ) -> None:
        with self.lock:
            if self.closed or self.status.stage == 8:
                return
            self._last_mouse = mouse
            st = self.engine.feed_line(raw_line, now_s)
            if st is None:
                return
            self.status = st
            self.error_msg = None

            # Only move real OS /dev/uinput cursor in Step 8 (Live Mouse Test)
            if st.stage == 7 and mouse is not None:
                if st.move_x != 0 or st.move_y != 0:
                    mouse.move(st.move_x, st.move_y)
                if st.left != self.prev_left:
                    mouse.set_button(BTN_LEFT, st.left == 1)
                    self.prev_left = st.left
                if st.right != self.prev_right:
                    mouse.set_button(BTN_RIGHT, st.right == 1)
                    self.prev_right = st.right
            elif mouse is not None and (self.prev_left or self.prev_right):
                if self.prev_left:
                    mouse.set_button(BTN_LEFT, False)
                    self.prev_left = 0
                if self.prev_right:
                    mouse.set_button(BTN_RIGHT, False)
                    self.prev_right = 0

    def _on_tick(self) -> bool:
        with self.lock:
            if self.closed:
                return False
            st = self.engine.tick(time.monotonic())
            self.status = st

        in_verify = (st.stage == 6)
        in_live = (st.stage == 7)
        self.target_btn.set_visible(in_live)
        self.save_btn.set_visible(in_live)
        self.confirm_btn.set_visible(not in_live)
        self.invert_x_check.set_visible(in_verify or in_live)
        self.invert_y_check.set_visible(in_verify or in_live)
        if not in_live:
            self.confirm_btn.set_sensitive(st.can_confirm == 1)
            self.confirm_btn.set_label(
                "Continue to Live Test" if in_verify else "Confirm & Next Step"
            )

        self.canvas.queue_draw()
        return True

    def _on_draw(self, _area, cr: cairo.Context, width: int, height: int) -> None:
        cr.set_source_rgb(0.095, 0.133, 0.114)
        cr.rectangle(0, 0, width, height)
        cr.fill()

        with self.lock:
            st = self.status
            err = self.error_msg

        # 8-step header strip
        gap = 6.0
        pad = 24.0
        pill_w = (width - pad * 2.0 - gap * 7.0) / 8.0
        for idx, label in enumerate(CAL_STAGE_LABELS):
            px = pad + idx * (pill_w + gap)
            py = 16.0
            active = (st.stage == idx)
            done = (st.stage > idx)
            if active:
                cr.set_source_rgba(0.90, 0.68, 0.17, 0.95)
            elif done:
                cr.set_source_rgba(0.33, 0.72, 0.45, 0.50)
            else:
                cr.set_source_rgba(1.0, 1.0, 1.0, 0.10)
            cr.rectangle(px, py, pill_w, 28.0)
            cr.fill()

            cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            cr.set_font_size(11.5)
            cr.set_source_rgba(0.08, 0.11, 0.09, 1.0) if active else cr.set_source_rgba(0.94, 0.94, 0.92, 0.88)
            ext = cr.text_extents(label)
            cr.move_to(px + (pill_w - ext.width) / 2.0, py + 18.5)
            cr.show_text(label)

        cx = width / 2.0
        cy = height / 2.0 + 22.0

        # Stage headline & subtext
        if err:
            title = err
            subtitle = "Check USB / Wi-Fi connection and power on Air Mouse"
        elif st.stage == 0:
            if st.sample_count == 0:
                title = "Step 1/8: Waiting for Air Mouse packets..."
                subtitle = "Place Air Mouse flat on desk and make sure it is connected"
            elif st.error_code == 1:
                title = "Motion detected — keep Air Mouse flat on desk"
                subtitle = f"Restarting zero-bias capture ({st.sample_count} samples)"
            elif st.can_confirm:
                title = "Step 1/8 Complete: Desk Zero-Bias Captured"
                subtitle = f"{st.sample_count} calm samples collected — click 'Confirm & Next Step' when ready"
            else:
                title = "Step 1/8: Place Air Mouse Still on Desk"
                subtitle = f"Measuring clean gyro zero-bias ({st.sample_count}/120 samples)"
        elif st.stage == 1:
            if st.can_confirm:
                title = "Step 2/8 Complete: In-Hand Tremor Baseline Measured"
                subtitle = f"{st.sample_count} samples — click 'Confirm & Next Step' to begin direction sweeps"
            else:
                title = "Step 2/8: Pick Up & Hold Steady in Your Normal Grip"
                subtitle = f"Measuring natural hand tremor floor ({st.sample_count}/120 samples)"
        elif st.stage == 2:
            title = "Step 3/8: Sweep Air Mouse RIGHT →"
            subtitle = (
                "Ready! Click 'Confirm & Next Step' (or Retry Step)"
                if st.can_confirm
                else "Sweep steadily to the RIGHT, then click 'Confirm & Next Step'"
            )
        elif st.stage == 3:
            if st.error_code == 2:
                title = "Moved RIGHT instead of LEFT — click Retry & sweep LEFT ←"
                subtitle = "Sweep smoothly to the LEFT (opposite to Step 3)"
            else:
                title = "Step 4/8: Sweep Air Mouse LEFT ←"
                subtitle = (
                    "Left axis verified! Click 'Confirm & Next Step'"
                    if st.can_confirm
                    else "Sweep steadily to the LEFT, then click 'Confirm & Next Step'"
                )
        elif st.stage == 4:
            if st.error_code == 3:
                title = "Matched Left/Right axis — click Retry & sweep UP ↑"
                subtitle = "Pitch/tilt the Air Mouse UPWARD cleanly"
            else:
                title = "Step 5/8: Sweep Air Mouse UP ↑"
                subtitle = (
                    "Upward sweep captured! Click 'Confirm & Next Step'"
                    if st.can_confirm
                    else "Tilt/move steadily UPWARD, then click 'Confirm & Next Step'"
                )
        elif st.stage == 5:
            if st.error_code == 3:
                title = "Matched Left/Right axis — click Retry & sweep DOWN ↓"
                subtitle = "Pitch/tilt the Air Mouse DOWNWARD cleanly"
            elif st.error_code == 4:
                title = "Moved UP instead of DOWN — click Retry & sweep DOWN ↓"
                subtitle = "Sweep smoothly DOWNWARD (opposite to Step 5)"
            else:
                title = "Step 6/8: Sweep Air Mouse DOWN ↓"
                subtitle = (
                    "All 4 axes locked! Click 'Confirm & Next Step' to test aiming"
                    if st.can_confirm
                    else "Tilt/move steadily DOWNWARD, then click 'Confirm & Next Step'"
                )
        elif st.stage == 6:
            hits = bin(st.quadrants_mask).count("1")
            title = "Step 7/8: Aim Box — Move Cursor into Corners & Check Stillness"
            subtitle = (
                f"{hits}/4 corners touched | Deadzone {st.deadzone:.2f} | "
                f"Hold still to confirm 0 drift, then click Continue"
            )
        elif st.stage == 7:
            title = "Step 8/8: Real Mouse Active — Aim at Center Target & Click"
            subtitle = (
                f"Offset ({st.offset[0]:.2f}, {st.offset[1]:.2f}, {st.offset[2]:.2f}) | "
                f"Deadzone {st.deadzone:.2f} | Real cursor travel {st.test_travel_px:.0f} px"
            )
        else:
            title = "Calibration Complete!"
            subtitle = "Saving calibrated tracking matrix..."

        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(18.5)
        cr.set_source_rgba(0.96, 0.95, 0.92, 1.0)
        ext = cr.text_extents(title)
        cr.move_to((width - ext.width) / 2.0, 82.0)
        cr.show_text(title)

        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(13.0)
        cr.set_source_rgba(0.84, 0.85, 0.82, 0.84)
        ext2 = cr.text_extents(subtitle)
        cr.move_to((width - ext2.width) / 2.0, 106.0)
        cr.show_text(subtitle)

        if st.stage in (0, 1, 2, 3, 4, 5):
            ring_r = 96.0
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.10)
            cr.set_line_width(10.0)
            cr.arc(cx, cy, ring_r, 0, 2 * math.pi)
            cr.stroke()

            if st.progress > 0.0:
                if st.error_code != 0:
                    cr.set_source_rgba(0.92, 0.38, 0.34, 0.95)
                elif st.can_confirm:
                    cr.set_source_rgba(0.34, 0.85, 0.56, 0.98)
                else:
                    cr.set_source_rgba(0.90, 0.68, 0.17, 0.98)
                cr.set_line_width(10.0)
                start_ang = -math.pi / 2.0
                cr.arc(cx, cy, ring_r, start_ang, start_ang + 2 * math.pi * min(1.0, st.progress))
                cr.stroke()

            if st.stage in (0, 1):
                dot_r = min(40.0, 14.0 + st.speed_mag * 2.2)
                ok = (st.error_code == 0)
                cr.set_source_rgba(0.34, 0.85, 0.56, 0.25 if ok else 0.12)
                cr.arc(cx, cy, dot_r + 12.0, 0, 2 * math.pi)
                cr.fill()
                cr.set_source_rgba(0.34, 0.85, 0.56, 0.92) if ok else cr.set_source_rgba(0.92, 0.38, 0.34, 0.92)
                cr.arc(cx, cy, dot_r, 0, 2 * math.pi)
                cr.fill()
            else:
                # Guide arrow that fills/scales dynamically with real detected travel
                cr.set_source_rgba(
                    0.34 if st.can_confirm else 0.96,
                    0.85 if st.can_confirm else 0.95,
                    0.56 if st.can_confirm else 0.92,
                    0.95,
                )
                cr.set_line_width(6.0)
                cr.set_line_cap(cairo.LINE_CAP_ROUND)
                span = 26.0 + 22.0 * min(1.0, st.progress)
                if st.stage == 2:  # RIGHT
                    cr.move_to(cx - span, cy)
                    cr.line_to(cx + span, cy)
                    cr.move_to(cx + span - 20.0, cy - 18.0)
                    cr.line_to(cx + span, cy)
                    cr.line_to(cx + span - 20.0, cy + 18.0)
                elif st.stage == 3:  # LEFT
                    cr.move_to(cx + span, cy)
                    cr.line_to(cx - span, cy)
                    cr.move_to(cx - span + 20.0, cy - 18.0)
                    cr.line_to(cx - span, cy)
                    cr.line_to(cx - span + 20.0, cy + 18.0)
                elif st.stage == 4:  # UP
                    cr.move_to(cx, cy + span)
                    cr.line_to(cx, cy - span)
                    cr.move_to(cx - 18.0, cy - span + 20.0)
                    cr.line_to(cx, cy - span)
                    cr.line_to(cx + 18.0, cy - span + 20.0)
                elif st.stage == 5:  # DOWN
                    cr.move_to(cx, cy - span)
                    cr.line_to(cx, cy + span)
                    cr.move_to(cx - 18.0, cy + span - 20.0)
                    cr.line_to(cx, cy + span)
                    cr.line_to(cx + 18.0, cy + span - 20.0)
                cr.stroke()

                pct_txt = f"{int(st.progress * 100)}%"
                cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
                cr.set_font_size(14.0)
                cr.set_source_rgba(0.90, 0.68, 0.17, 1.0)
                p_ext = cr.text_extents(pct_txt)
                cr.move_to(cx - p_ext.width / 2.0, cy + ring_r + 32.0)
                cr.show_text(pct_txt)

        elif st.stage == 6:
            # Interactive sandboxed 4-quadrant verification arena
            box_w = min(460.0, width - 120.0)
            box_h = min(290.0, height - 180.0)
            bx0 = cx - box_w / 2.0
            by0 = cy - box_h / 2.0
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.05)
            cr.rectangle(bx0, by0, box_w, box_h)
            cr.fill()
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.20)
            cr.set_line_width(1.5)
            cr.rectangle(bx0, by0, box_w, box_h)
            cr.stroke()

            # Crosshair axes
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.10)
            cr.move_to(cx, by0)
            cr.line_to(cx, by0 + box_h)
            cr.move_to(bx0, cy)
            cr.line_to(bx0 + box_w, cy)
            cr.stroke()

            # 4 corner target zones
            corners = (
                (0, bx0 + 34.0, by0 + 34.0, "TL"),
                (1, bx0 + box_w - 34.0, by0 + 34.0, "TR"),
                (2, bx0 + 34.0, by0 + box_h - 34.0, "BL"),
                (3, bx0 + box_w - 34.0, by0 + box_h - 34.0, "BR"),
            )
            for bit, qx, qy, qlabel in corners:
                hit = bool(st.quadrants_mask & (1 << bit))
                cr.set_source_rgba(0.34, 0.85, 0.56, 0.85 if hit else 0.22)
                cr.arc(qx, qy, 20.0, 0, 2 * math.pi)
                cr.fill() if hit else cr.stroke()
                cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
                cr.set_font_size(11.0)
                cr.set_source_rgba(0.08, 0.11, 0.09, 1.0) if hit else cr.set_source_rgba(0.94, 0.94, 0.92, 0.70)
                qext = cr.text_extents(qlabel)
                cr.move_to(qx - qext.width / 2.0, qy + 4.0)
                cr.show_text(qlabel)

            # Live arena cursor driven by calibrated Rust Tracker
            px = cx + st.arena_x * (box_w * 0.46)
            py = cy + st.arena_y * (box_h * 0.46)
            cr.set_source_rgba(0.90, 0.68, 0.17, 0.98)
            cr.arc(px, py, 11.0, 0, 2 * math.pi)
            cr.fill()
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.95)
            cr.set_line_width(2.0)
            cr.arc(px, py, 16.0, 0, 2 * math.pi)
            cr.stroke()

        elif st.stage == 7:
            # Target reticle behind the real GTK Target Button
            cr.set_source_rgba(0.90, 0.68, 0.17, 0.18)
            cr.arc(cx, cy, 152.0, 0, 2 * math.pi)
            cr.fill()
            vx = max(-120.0, min(120.0, st.vel_x * 0.25))
            vy = max(-120.0, min(120.0, st.vel_y * 0.25))
            if abs(vx) > 1.0 or abs(vy) > 1.0:
                cr.set_source_rgba(0.34, 0.85, 0.56, 0.85)
                cr.set_line_width(3.0)
                cr.move_to(cx, cy)
                cr.line_to(cx + vx, cy + vy)
                cr.stroke()
                cr.arc(cx + vx, cy + vy, 6.0, 0, 2 * math.pi)
                cr.fill()


def detect_local_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "192.168.1.100"
    finally:
        s.close()


def open_url(parent: Gtk.Window, url: str) -> None:
    """Open an external URL in the user's default browser (Flatpak portal-safe)."""
    Gtk.UriLauncher(uri=url).launch(parent, None, None)


class WifiSetupWindow(Adw.Window):
    """Minimal Wi-Fi setup dialog: saves ESP8266 IP and links to the Web Flasher."""

    def __init__(self, parent: "AirMouseWindow", on_complete=None) -> None:
        super().__init__(transient_for=parent, modal=True, title="Wi-Fi Setup")
        self.set_default_size(420, 360)
        self.set_resizable(False)
        self.parent_win = parent
        self.on_complete = on_complete

        pc_ip = detect_local_ip()

        toolbar_view = Adw.ToolbarView()
        toolbar_view.add_top_bar(Adw.HeaderBar())

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        content.set_margin_top(16)
        content.set_margin_bottom(16)
        content.set_margin_start(16)
        content.set_margin_end(16)

        group = Adw.PreferencesGroup(
            title="ESP8266 Wi-Fi Connection",
            description="Flash firmware and Wi-Fi on the Web Flasher, then enter your ESP8266 IP address.",
        )

        pc_row = Adw.ActionRow(
            title="Your PC IP (for Web Flasher)",
            subtitle=f"{pc_ip}:{parent.port}",
        )
        group.add(pc_row)

        self.esp_ip_row = Adw.EntryRow(title="ESP8266 IP Address")
        self.esp_ip_row.set_text(parent.config.get("allowed_ip", ""))
        group.add(self.esp_ip_row)
        content.append(group)

        flasher_btn = Gtk.Button(label="Open Web Flasher")
        flasher_btn.connect("clicked", lambda _b: open_url(self, WEB_FLASHER_URL))
        content.append(flasher_btn)

        done_btn = Gtk.Button(label="Save & Continue in Wi-Fi Mode")
        done_btn.add_css_class("suggested-action")
        done_btn.connect("clicked", self._on_done_clicked)
        content.append(done_btn)

        support_btn = Gtk.Button(label="Support & Setup Guide")
        support_btn.add_css_class("flat")
        support_btn.connect("clicked", lambda _b: open_url(self, SITE_URL))
        content.append(support_btn)

        toolbar_view.set_content(content)
        self.set_content(toolbar_view)

    def _on_done_clicked(self, _btn: Gtk.Button) -> None:
        esp_ip = self.esp_ip_row.get_text().strip()
        with self.parent_win.lock:
            self.parent_win.config["allowed_ip"] = esp_ip
            save_config(self.parent_win.config)
        self.parent_win.esp_ip_row.set_text(esp_ip)
        if self.on_complete is not None:
            self.on_complete()
        self.close()


def find_app_icon_path() -> str | None:
    candidates = [
        Path("/app/share/icons/hicolor/128x128/apps/dev.dhyandev.AirMouse.png"),
        Path(__file__).resolve().parent / "flatpak" / "icons" / "128x128.png",
    ]
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


APP_CSS = """
@define-color window_bg_color #18221d;
@define-color window_fg_color #f4f1ea;
@define-color view_bg_color #141c18;
@define-color view_fg_color #f4f1ea;
@define-color headerbar_bg_color #141d18;
@define-color headerbar_fg_color #f4f1ea;
@define-color card_bg_color #212f28;
@define-color card_fg_color #f4f1ea;
@define-color popover_bg_color #24332b;
@define-color popover_fg_color #f4f1ea;
@define-color accent_bg_color #e6ad2b;
@define-color accent_fg_color #161d19;
@define-color accent_color #f2b830;
@define-color destructive_bg_color #b8443e;
@define-color destructive_fg_color #faf7f0;

switch:checked {
    background-color: #546e42;
}
"""


class AirMouseWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application, port: int) -> None:
        super().__init__(application=app, title="Air Mouse")
        self.set_default_size(440, 560)
        self.set_resizable(False)

        self.port = port
        self.config = load_config()
        self.lock = threading.RLock()

        self.running = False
        self.stop_event: threading.Event | None = None
        self.receiver_thread: threading.Thread | None = None
        self.sock: socket.socket | None = None
        self.serial_reader: SerialPacketReader | None = None
        self.mouse: UInputMouse | None = None

        self.cal_window: CalibrationWindow | None = None
        self.last_ui_update = 0.0
        self.manual_stopped = False
        self._save_timer_id = 0

        self._build_ui()
        self.connect("close-request", self._on_close)
        GLib.timeout_add(500, self._usb_autoconnect_tick)

    def _build_ui(self) -> None:
        toolbar_view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        icon_path = find_app_icon_path()
        if icon_path:
            hdr_icon = Gtk.Image.new_from_file(icon_path)
            hdr_icon.set_pixel_size(22)
            header.pack_start(hdr_icon)
        about_btn = Gtk.Button.new_from_icon_name("help-about-symbolic")
        about_btn.set_tooltip_text("Support & About Air Mouse")
        about_btn.connect("clicked", self._on_about_clicked)
        header.pack_end(about_btn)
        toolbar_view.add_top_bar(header)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        content.set_margin_top(14)
        content.set_margin_bottom(14)
        content.set_margin_start(16)
        content.set_margin_end(16)

        # Receiver & Start/Stop group
        receiver_group = Adw.PreferencesGroup(title="Receiver")
        self.mode_row = Adw.ComboRow(
            title="Connection Mode",
            model=Gtk.StringList.new(["Wi-Fi (UDP :4210)", "USB Serial (115200)"]),
        )
        self.mode_row.set_selected(1 if self.config["mode"] == "usb" else 0)
        self.mode_row.connect("notify::selected", self._on_mode_changed)
        receiver_group.add(self.mode_row)

        self.esp_ip_row = Adw.EntryRow(title="ESP8266 IP (Optional filter)")
        self.esp_ip_row.set_text(self.config.get("allowed_ip", ""))
        self.esp_ip_row.connect("changed", self._on_esp_ip_changed)
        receiver_group.add(self.esp_ip_row)

        self.status_row = Adw.ActionRow(
            title="Stopped",
            subtitle=self._ready_subtitle(),
        )
        receiver_group.add(self.status_row)

        ctrl_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        ctrl_box.set_margin_top(10)
        ctrl_box.set_homogeneous(True)

        self.start_button = Gtk.Button(label="Start Air Mouse")
        self.start_button.add_css_class("suggested-action")
        self.start_button.connect("clicked", self._on_start_clicked)

        self.stop_button = Gtk.Button(label="Stop")
        self.stop_button.add_css_class("destructive-action")
        self.stop_button.set_sensitive(False)
        self.stop_button.connect("clicked", self._on_stop_clicked)

        ctrl_box.append(self.start_button)
        ctrl_box.append(self.stop_button)
        receiver_group.add(ctrl_box)

        wizard_btn = Gtk.Button(label="Wi-Fi Setup Wizard")
        wizard_btn.set_margin_top(8)
        wizard_btn.connect("clicked", self._on_wifi_wizard_clicked)
        receiver_group.add(wizard_btn)
        content.append(receiver_group)

        # Speed & Smoothing group
        speed_group = Adw.PreferencesGroup(title="Cursor Speed and Smoothing")
        speed_row = Adw.ActionRow(title="Speed Multiplier")
        self.speed_value_label = Gtk.Label(
            label=f"{self.config['speed']:.2f}x",
            valign=Gtk.Align.CENTER,
        )
        self.speed_value_label.add_css_class("numeric")
        speed_row.add_suffix(self.speed_value_label)

        self.speed_scale = Gtk.Scale.new_with_range(
            Gtk.Orientation.HORIZONTAL, 0.5, 8.0, 0.25
        )
        self.speed_scale.set_value(self.config["speed"])
        self.speed_scale.set_hexpand(True)
        self.speed_scale.set_margin_start(12)
        self.speed_scale.set_margin_end(12)
        self.speed_scale.set_margin_top(4)
        self.speed_scale.set_margin_bottom(4)
        self.speed_scale.connect("value-changed", self._on_speed_changed)

        smooth_row = Adw.ActionRow(title="Jitter Smoothing")
        self.smooth_value_label = Gtk.Label(
            label=f"{int(self.config['smoothing'] * 100)}%",
            valign=Gtk.Align.CENTER,
        )
        self.smooth_value_label.add_css_class("numeric")
        smooth_row.add_suffix(self.smooth_value_label)

        self.smooth_scale = Gtk.Scale.new_with_range(
            Gtk.Orientation.HORIZONTAL, 0.0, 0.8, 0.05
        )
        self.smooth_scale.set_value(self.config["smoothing"])
        self.smooth_scale.set_hexpand(True)
        self.smooth_scale.set_margin_start(12)
        self.smooth_scale.set_margin_end(12)
        self.smooth_scale.set_margin_top(4)
        self.smooth_scale.set_margin_bottom(4)
        self.smooth_scale.connect("value-changed", self._on_smooth_changed)

        speed_group.add(speed_row)
        speed_group.add(self.speed_scale)
        speed_group.add(smooth_row)
        speed_group.add(self.smooth_scale)
        content.append(speed_group)

        # Calibration group (Guided Movement & Drift Calibration)
        cal_group = Adw.PreferencesGroup(title="Calibration")
        self.cal_row = Adw.ActionRow(
            title="Movement and Drift Calibration",
            subtitle=self._format_cal_subtitle(),
        )
        cal_group.add(self.cal_row)

        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        btn_box.set_margin_top(10)
        btn_box.set_homogeneous(True)

        self.cal_button = Gtk.Button(label="Calibrate Mouse")
        self.cal_button.add_css_class("suggested-action")
        self.cal_button.connect("clicked", self._on_calibrate_clicked)

        self.rezero_button = Gtk.Button(label="Re-Zero Drift")
        self.rezero_button.connect("clicked", self._on_rezero_clicked)

        self.reset_button = Gtk.Button(label="Reset")
        self.reset_button.connect("clicked", self._on_reset_clicked)

        btn_box.append(self.cal_button)
        btn_box.append(self.rezero_button)
        btn_box.append(self.reset_button)
        cal_group.add(btn_box)

        invert_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        invert_box.set_margin_top(8)
        invert_box.set_halign(Gtk.Align.CENTER)

        self.invert_x_check = Gtk.CheckButton(label="Invert Left / Right")
        self.invert_x_check.set_active(self.config.get("invert_x", False))
        self.invert_x_check.connect("toggled", self._on_invert_toggled)

        self.invert_y_check = Gtk.CheckButton(label="Invert Up / Down")
        self.invert_y_check.set_active(self.config.get("invert_y", False))
        self.invert_y_check.connect("toggled", self._on_invert_toggled)

        invert_box.append(self.invert_x_check)
        invert_box.append(self.invert_y_check)
        cal_group.add(invert_box)
        content.append(cal_group)

        # Startup group
        startup_group = Adw.PreferencesGroup(title="Startup")
        autostart_row = Adw.ActionRow(
            title="Start on Boot",
            subtitle="Automatically launch Air Mouse when you log in",
        )
        self.autostart_switch = Gtk.Switch(
            active=is_autostart_enabled(),
            valign=Gtk.Align.CENTER,
        )
        self.autostart_switch.connect("notify::active", self._on_autostart_toggled)
        autostart_row.add_suffix(self.autostart_switch)
        autostart_row.set_activatable_widget(self.autostart_switch)
        startup_group.add(autostart_row)
        content.append(startup_group)

        self.root_stack = Gtk.Stack()
        self.root_stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)

        # --- Page 1: First-Run Setup Screen ---
        setup_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        setup_box.set_margin_top(28)
        setup_box.set_margin_bottom(24)
        setup_box.set_margin_start(24)
        setup_box.set_margin_end(24)
        setup_box.set_valign(Gtk.Align.CENTER)

        if icon_path:
            logo_img = Gtk.Image.new_from_file(icon_path)
            logo_img.set_pixel_size(72)
            setup_box.append(logo_img)

        welcome_title = Gtk.Label(label="Welcome to Air Mouse")
        welcome_title.add_css_class("title-1")
        setup_box.append(welcome_title)

        welcome_sub = Gtk.Label(
            label="Choose how you want to connect your ESP8266 / NodeMCU:",
            wrap=True,
            justify=Gtk.Justification.CENTER,
        )
        welcome_sub.add_css_class("dim-label")
        setup_box.append(welcome_sub)

        wifi_setup_btn = Gtk.Button(label="Connect via Wi-Fi")
        wifi_setup_btn.add_css_class("suggested-action")
        wifi_setup_btn.set_margin_top(8)
        wifi_setup_btn.connect("clicked", self._on_first_run_wifi)
        setup_box.append(wifi_setup_btn)

        usb_setup_btn = Gtk.Button(label="Connect via USB Cable (Plug & Play)")
        usb_setup_btn.connect("clicked", self._on_first_run_usb)
        setup_box.append(usb_setup_btn)

        self.setup_status_label = Gtk.Label(label="", wrap=True, justify=Gtk.Justification.CENTER)
        self.setup_status_label.add_css_class("dim-label")
        setup_box.append(self.setup_status_label)

        skip_btn = Gtk.Button(label="Skip Setup")
        skip_btn.add_css_class("flat")
        skip_btn.connect("clicked", lambda _b: self._finish_first_run(self.config["mode"]))
        setup_box.append(skip_btn)

        self.root_stack.add_named(setup_box, "setup")
        self.root_stack.add_named(content, "main")

        if self.config.get("setup_done", False):
            self.root_stack.set_visible_child_name("main")
            if self.config["mode"] == "wifi":
                GLib.idle_add(self._start_receiver)
        else:
            self.root_stack.set_visible_child_name("setup")

        toolbar_view.set_content(self.root_stack)
        self.set_content(toolbar_view)

    def _format_cal_subtitle(self) -> str:
        with self.lock:
            ox, oy, oz = self.config["offset"]
            inv = []
            if self.config.get("invert_x"):
                inv.append("Inv-X")
            if self.config.get("invert_y"):
                inv.append("Inv-Y")
            inv_str = f" | {', '.join(inv)}" if inv else ""
            return (
                f"Offset: ({ox:.2f}, {oy:.2f}, {oz:.2f}) | "
                f"Deadzone: {self.config['deadzone']:.2f}{inv_str}"
            )

    def _ready_subtitle(self) -> str:
        if self.config["mode"] == "usb":
            port = find_serial_port()
            return f"USB Serial ready ({port})" if port else "Waiting for ESP8266 via USB (auto-connects)..."
        return f"Ready on UDP :{self.port}  |  Your PC IP: {detect_local_ip()}"

    def _usb_autoconnect_tick(self) -> bool:
        if (
            self.config["mode"] == "usb"
            and not self.running
            and not self.manual_stopped
            and self.cal_window is None
            and self.root_stack.get_visible_child_name() == "main"
        ):
            port = find_serial_port()
            if port:
                self._start_receiver()
            else:
                self.status_row.set_subtitle("Waiting for ESP8266 via USB (auto-connects)...")
        return True

    def _on_esp_ip_changed(self, row: Adw.EntryRow) -> None:
        with self.lock:
            self.config["allowed_ip"] = row.get_text().strip()
            save_config(self.config)

    def _on_mode_changed(self, combo: Adw.ComboRow, _pspec) -> None:
        new_mode = "usb" if combo.get_selected() == 1 else "wifi"
        was_running = self.running
        self.manual_stopped = False
        if was_running:
            self._stop_receiver()
        with self.lock:
            self.config["mode"] = new_mode
            save_config(self.config)
        self.status_row.set_subtitle(self._ready_subtitle())
        if was_running or new_mode == "wifi" or (new_mode == "usb" and find_serial_port()):
            self._start_receiver()

    def _finish_first_run(self, mode: str) -> None:
        self.manual_stopped = False
        with self.lock:
            self.config["mode"] = mode
            self.config["setup_done"] = True
            save_config(self.config)
        self.mode_row.set_selected(1 if mode == "usb" else 0)
        self.status_row.set_subtitle(self._ready_subtitle())
        self.root_stack.set_visible_child_name("main")
        if mode == "wifi" or (mode == "usb" and find_serial_port()):
            self._start_receiver()

    def _on_first_run_usb(self, _btn: Gtk.Button) -> None:
        port = find_serial_port()
        if port:
            self._finish_first_run("usb")
        else:
            self.setup_status_label.set_text(
                "Please connect your ESP8266 / NodeMCU via USB, then click USB again."
            )

    def _on_first_run_wifi(self, _btn: Gtk.Button) -> None:
        WifiSetupWindow(self, on_complete=lambda: self._finish_first_run("wifi")).present()

    def _on_wifi_wizard_clicked(self, _btn: Gtk.Button) -> None:
        WifiSetupWindow(self, on_complete=lambda: self._finish_first_run("wifi")).present()

    def _on_about_clicked(self, _btn: Gtk.Button) -> None:
        about = Adw.AboutDialog(
            application_name="Air Mouse",
            application_icon="dev.dhyandev.AirMouse",
            version=APP_VERSION,
            developer_name="dhyandevp",
            website=SITE_URL,
            support_url=SITE_URL,
            issue_url=f"{REPO_URL}/issues",
            comments="Low-latency Wi-Fi & USB ESP8266 gyro air mouse for Linux.",
        )
        about.add_link("Web Flasher", WEB_FLASHER_URL)
        about.add_link("GitHub Repository", REPO_URL)
        about.present(self)

    def _on_start_clicked(self, _btn: Gtk.Button) -> None:
        self.manual_stopped = False
        self._start_receiver()

    def _on_stop_clicked(self, _btn: Gtk.Button) -> None:
        self.manual_stopped = True
        self._stop_receiver()

    def _schedule_save(self) -> None:
        if self._save_timer_id:
            GLib.source_remove(self._save_timer_id)
        self._save_timer_id = GLib.timeout_add(300, self._flush_save)

    def _flush_save(self) -> bool:
        self._save_timer_id = 0
        with self.lock:
            save_config(self.config)
        return False

    def _on_speed_changed(self, scale: Gtk.Scale) -> None:
        val = round(scale.get_value(), 2)
        with self.lock:
            self.config["speed"] = val
        self.speed_value_label.set_text(f"{val:.2f}x")
        self._schedule_save()

    def _on_smooth_changed(self, scale: Gtk.Scale) -> None:
        val = round(scale.get_value(), 2)
        with self.lock:
            self.config["smoothing"] = val
        self.smooth_value_label.set_text(f"{int(val * 100)}%")
        self._schedule_save()

    def _on_invert_toggled(self, _btn: Gtk.CheckButton) -> None:
        if getattr(self, "_syncing_invert", False):
            return
        with self.lock:
            self.config["invert_x"] = self.invert_x_check.get_active()
            self.config["invert_y"] = self.invert_y_check.get_active()
            save_config(self.config)
        self.cal_row.set_subtitle(self._format_cal_subtitle())

    def _sync_invert_checks(self) -> None:
        self._syncing_invert = True
        try:
            with self.lock:
                self.invert_x_check.set_active(self.config.get("invert_x", False))
                self.invert_y_check.set_active(self.config.get("invert_y", False))
        finally:
            self._syncing_invert = False

    def _on_autostart_toggled(self, switch: Gtk.Switch, _pspec) -> None:
        set_autostart_enabled(switch.get_active())

    def _on_calibrate_clicked(self, _btn: Gtk.Button) -> None:
        if self.cal_window is not None:
            return

        with self.lock:
            speed = self.config["speed"]
            smoothing = self.config["smoothing"]
            already_running = self.running

        if already_running and self.sock is not None:
            drain_udp_socket(self.sock)

        win = CalibrationWindow(
            self, speed, smoothing, self._on_calibration_done
        )
        self.cal_window = win
        win.connect("close-request", self._on_cal_window_closed)
        win.present()

        if not already_running:
            threading.Thread(target=self._calibrate_standalone_loop, daemon=True).start()

    def _on_cal_window_closed(self, _win) -> bool:
        self.cal_window = None
        return False

    def _on_calibration_done(self, result: dict) -> None:
        with self.lock:
            self.config.update(result)
            save_config(self.config)
        self._sync_invert_checks()
        self.cal_row.set_subtitle(self._format_cal_subtitle())

    def _calibrate_standalone_loop(self) -> None:
        mode = self.config["mode"]
        sock = None
        reader = None
        temp_mouse = None
        try:
            try:
                temp_mouse = UInputMouse()
            except OSError:
                temp_mouse = None

            if mode == "usb":
                dev = find_serial_port()
                if not dev:
                    GLib.idle_add(
                        self._set_cal_error,
                        "No USB serial device found (/dev/ttyUSB* or /dev/ttyACM*)",
                    )
                    return
                reader = SerialPacketReader(dev)
            else:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
                sock.bind((UDP_IP, self.port))
                sock.settimeout(0.15)
                drain_udp_socket(sock)
        except OSError as exc:
            if sock is not None:
                sock.close()
            if reader is not None:
                reader.close()
            if temp_mouse is not None:
                temp_mouse.close()
            GLib.idle_add(self._set_cal_error, f"Connection error: {exc}")
            return

        try:
            while self.cal_window is not None and not self.cal_window.closed:
                if reader is not None:
                    raw_line = reader.read_line(timeout=0.15)
                    if raw_line is None:
                        continue
                else:
                    try:
                        data, addr = sock.recvfrom(1024)
                    except socket.timeout:
                        continue
                    with self.lock:
                        allowed = self.config.get("allowed_ip", "")
                    if allowed and addr[0] != allowed:
                        continue
                    raw_line = data.strip()
                win = self.cal_window
                if win is not None:
                    win.feed_line(raw_line, time.monotonic(), temp_mouse)
        finally:
            if sock is not None:
                sock.close()
            if reader is not None:
                reader.close()
            if temp_mouse is not None:
                try:
                    temp_mouse.set_button(BTN_LEFT, False)
                    temp_mouse.set_button(BTN_RIGHT, False)
                except OSError:
                    pass
                temp_mouse.close()

    def _set_cal_error(self, msg: str) -> bool:
        win = self.cal_window
        if win is not None:
            with win.lock:
                win.error_msg = msg
        return False

    def _on_rezero_clicked(self, _btn: Gtk.Button) -> None:
        self.rezero_button.set_sensitive(False)
        self.cal_row.set_subtitle("Hold Air Mouse still... re-zeroing drift (1.5s)")
        threading.Thread(target=self._rezero_worker, daemon=True).start()

    def _rezero_worker(self) -> None:
        samples: list[tuple[float, float, float]] = []
        is_v2_ref = [True]
        end_t = time.monotonic() + 1.5
        if self.running:
            with self.lock:
                self._rezero_samples = samples
                self._rezero_is_v2 = is_v2_ref
                self._rezero_active = True
            while time.monotonic() < end_t:
                time.sleep(0.05)
            with self.lock:
                self._rezero_active = False
        else:
            mode = self.config["mode"]
            sock = None
            reader = None
            try:
                if mode == "usb":
                    dev = find_serial_port()
                    if dev:
                        reader = SerialPacketReader(dev)
                else:
                    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    sock.bind((UDP_IP, self.port))
                    sock.settimeout(0.15)

                while time.monotonic() < end_t and (sock is not None or reader is not None):
                    if reader is not None:
                        raw_line = reader.read_line(timeout=0.15)
                        if raw_line is None:
                            continue
                    else:
                        try:
                            data, _ = sock.recvfrom(1024)
                        except socket.timeout:
                            continue
                        raw_line = data.strip()
                    pkt = rust_parse_line(raw_line)
                    if pkt is not None:
                        is_v2_ref[0] = (pkt.is_v2 != 0)
                        samples.append((pkt.gyro[0], pkt.gyro[1], pkt.gyro[2]))
            except OSError:
                pass
            finally:
                if sock is not None:
                    sock.close()
                if reader is not None:
                    reader.close()

        GLib.idle_add(self._finish_rezero, samples, is_v2_ref[0])

    def _finish_rezero(
        self, samples: list[tuple[float, float, float]], is_v2: bool
    ) -> bool:
        self.rezero_button.set_sensitive(True)
        if samples:
            offset, dz = rust_compute_resting_stats(samples, is_v2)
            with self.lock:
                self.config["offset"] = offset
                self.config["deadzone"] = dz
                save_config(self.config)
            self.cal_row.set_subtitle(self._format_cal_subtitle())
        else:
            self.cal_row.set_subtitle("No packets received — check connection")
        return False

    def _on_reset_clicked(self, _btn: Gtk.Button) -> None:
        with self.lock:
            defaults = default_config()
            for key in ("offset", "proj_x", "proj_y", "deadzone", "invert_x", "invert_y"):
                self.config[key] = defaults[key]
            save_config(self.config)
        self._sync_invert_checks()
        self.cal_row.set_subtitle(self._format_cal_subtitle())

    def _start_receiver(self) -> None:
        if self.running:
            return

        try:
            self.mouse = UInputMouse()
        except OSError as exc:
            self.status_row.set_title("Virtual mouse error (/dev/uinput)")
            self.status_row.set_subtitle(str(exc))
            return

        mode = self.config["mode"]
        if mode == "usb":
            dev = find_serial_port()
            if not dev:
                self.mouse.close()
                self.mouse = None
                self.status_row.set_title("No USB device found")
                self.status_row.set_subtitle("Connect NodeMCU via USB (/dev/ttyUSB* or /dev/ttyACM*)")
                return
            try:
                self.serial_reader = SerialPacketReader(dev)
            except OSError as exc:
                self.mouse.close()
                self.mouse = None
                self.status_row.set_title(f"Failed to open {dev}")
                self.status_row.set_subtitle(str(exc))
                return
            running_title = f"Running via USB ({dev})"
        else:
            try:
                self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
                self.sock.bind((UDP_IP, self.port))
                self.sock.settimeout(0.2)
                drain_udp_socket(self.sock)
            except OSError as exc:
                self.mouse.close()
                self.mouse = None
                if self.sock is not None:
                    self.sock.close()
                    self.sock = None
                self.status_row.set_title(f"Failed to bind UDP port {self.port}")
                self.status_row.set_subtitle(str(exc))
                return
            running_title = f"Running on UDP port {self.port}"

        self.stop_event = threading.Event()
        self.running = True
        self.start_button.set_sensitive(False)
        self.stop_button.set_sensitive(True)
        self.status_row.set_title(running_title)
        if mode == "wifi":
            self.status_row.set_subtitle(
                f"Listening on {detect_local_ip()}:{self.port} — Power on ESP8266 or use Wi-Fi Setup"
            )
        else:
            self.status_row.set_subtitle("USB connected — streaming...")

        self.receiver_thread = threading.Thread(target=self._receiver_loop, daemon=True)
        self.receiver_thread.start()

    def _stop_receiver(self) -> None:
        if not self.running:
            return

        self.running = False
        if self.stop_event is not None:
            self.stop_event.set()
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        if self.serial_reader is not None:
            self.serial_reader.close()
            self.serial_reader = None
        if self.receiver_thread is not None:
            self.receiver_thread.join(timeout=1.0)
            self.receiver_thread = None
        if self.mouse is not None:
            self.mouse.close()
            self.mouse = None

        self.start_button.set_sensitive(True)
        self.stop_button.set_sensitive(False)
        self.status_row.set_title("Stopped")
        self.status_row.set_subtitle(self._ready_subtitle())

    def _receiver_loop(self) -> None:
        prev_left = 0
        prev_right = 0
        tracker = RustTracker()
        try:
            while self.stop_event is not None and not self.stop_event.is_set():
                if self.serial_reader is not None:
                    try:
                        raw_line = self.serial_reader.read_line(timeout=0.05)
                    except OSError:
                        GLib.idle_add(self._on_usb_disconnected)
                        break
                    if raw_line is None:
                        continue
                    source_label = self.serial_reader.port
                elif self.sock is not None:
                    try:
                        data, addr = self.sock.recvfrom(1024)
                    except socket.timeout:
                        tracker.reset()
                        continue
                    except OSError:
                        break
                    with self.lock:
                        allowed = self.config.get("allowed_ip", "")
                    if allowed and addr[0] != allowed:
                        continue
                    raw_line = data.strip()
                    source_label = addr[0]
                else:
                    break

                now = time.monotonic()
                cal_win = self.cal_window
                if cal_win is not None and not cal_win.closed:
                    cal_win.feed_line(raw_line, now, self.mouse)
                    continue

                if getattr(self, "_rezero_active", False):
                    pkt = rust_parse_line(raw_line)
                    if pkt is not None:
                        with self.lock:
                            if getattr(self, "_rezero_active", False):
                                self._rezero_is_v2[0] = (pkt.is_v2 != 0)
                                self._rezero_samples.append(
                                    (pkt.gyro[0], pkt.gyro[1], pkt.gyro[2])
                                )
                                continue

                with self.lock:
                    cfg = build_tracker_config(self.config)

                out = tracker.process_line(raw_line, now, cfg)
                if out is None:
                    continue

                btn_changed = (out.left != prev_left) or (out.right != prev_right)

                if self.mouse is not None:
                    if out.move_x != 0 or out.move_y != 0:
                        self.mouse.move(out.move_x, out.move_y)

                    if out.left != prev_left:
                        self.mouse.set_button(BTN_LEFT, out.left == 1)
                        prev_left = out.left

                    if out.right != prev_right:
                        self.mouse.set_button(BTN_RIGHT, out.right == 1)
                        prev_right = out.right

                if btn_changed or (now - self.last_ui_update >= 0.15):
                    self.last_ui_update = now
                    btns = []
                    if out.left:
                        btns.append("LEFT")
                    if out.right:
                        btns.append("RIGHT")
                    btn_str = f"  |  {'+'.join(btns)}" if btns else ""
                    proto = "V2" if out.is_v2 else "Legacy"
                    GLib.idle_add(
                        self._update_status_subtitle,
                        f"Connected ({proto}): {source_label}  |  vel=({out.vel_x:+.0f}, {out.vel_y:+.0f}){btn_str}",
                    )
        finally:
            tracker.close()

    def _on_usb_disconnected(self) -> bool:
        self._stop_receiver()
        self.status_row.set_subtitle("USB disconnected — waiting to auto-reconnect...")
        return False

    def _update_status_subtitle(self, text: str) -> bool:
        if self.running:
            self.status_row.set_subtitle(text)
        return False

    def _on_close(self, _win) -> bool:
        self._stop_receiver()
        return False


class AirMouseApp(Adw.Application):
    def __init__(self, port: int) -> None:
        super().__init__(application_id="dev.dhyandev.AirMouse")
        self.port = port
        self.win: AirMouseWindow | None = None

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        provider = Gtk.CssProvider()
        provider.load_from_string(APP_CSS)
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

    def do_activate(self) -> None:
        if self.win is None:
            self.win = AirMouseWindow(self, self.port)
        self.win.present()


def main() -> None:
    parser = argparse.ArgumentParser(description="Air Mouse UDP Receiver (GUI)")
    parser.add_argument("-p", "--port", type=int, default=DEFAULT_PORT, help="UDP port (default: 4210)")
    args, remaining = parser.parse_known_args()

    app = AirMouseApp(port=args.port)
    app.run([__file__, *remaining])


if __name__ == "__main__":
    main()
