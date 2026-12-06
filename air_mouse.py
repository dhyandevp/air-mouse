import argparse
import ctypes
from dataclasses import dataclass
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
DEFAULT_SMOOTHING = 0.20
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
INPUT_EVENT_STRUCT = struct.Struct(INPUT_EVENT_FMT)

BALLOON_ORDER = ("up", "down", "left", "right")
BALLOON_META = {
    "up": ("UP", (0.95, 0.36, 0.42)),
    "down": ("DOWN", (0.30, 0.72, 0.96)),
    "left": ("LEFT", (0.98, 0.72, 0.25)),
    "right": ("RIGHT", (0.34, 0.85, 0.56)),
}


@dataclass(slots=True)
class ParsedPacket:
    gx: float
    gy: float
    gz: float
    left: int
    right: int
    dt_s: float
    is_v2: bool
    frozen: bool


def parse_packet_line(raw: bytes | str) -> ParsedPacket | None:
    """Parse AM2 (3-axis centi-deg/s) or legacy (4-int) packet lines."""
    if isinstance(raw, bytes):
        text = raw.decode(errors="ignore").strip()
    else:
        text = raw.strip()
    if not text:
        return None

    if text.startswith("AM2,"):
        parts = text[4:].split(",")
        if len(parts) not in (6, 7):
            return None
        try:
            gx = int(parts[0]) / 100.0
            gy = int(parts[1]) / 100.0
            gz = int(parts[2]) / 100.0
            left = 1 if int(parts[3]) != 0 else 0
            right = 1 if int(parts[4]) != 0 else 0
            dt_us = int(parts[5])
            frozen = bool(int(parts[6])) if len(parts) == 7 else False
        except ValueError:
            return None
        dt_s = max(0.002, min(0.05, dt_us / 1_000_000.0)) if dt_us > 0 else 0.008
        return ParsedPacket(gx, gy, gz, left, right, dt_s, True, frozen)

    parts = text.split(",")
    if len(parts) != 4:
        return None
    try:
        dx = float(int(parts[0]))
        dy = float(int(parts[1]))
        left = 1 if int(parts[2]) != 0 else 0
        right = 1 if int(parts[3]) != 0 else 0
    except ValueError:
        return None
    return ParsedPacket(dx, dy, 0.0, left, right, 0.01, False, False)


def _dot3(a: tuple[float, float, float] | list[float], b: tuple[float, float, float] | list[float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _norm3(a: tuple[float, float, float] | list[float]) -> float:
    return math.sqrt(a[0] * a[0] + a[1] * a[1] + a[2] * a[2])


def _normalize3(a: tuple[float, float, float] | list[float]) -> list[float] | None:
    n = _norm3(a)
    if n < 1e-6:
        return None
    return [a[0] / n, a[1] / n, a[2] / n]


def compute_resting_stats(
    samples: list[tuple[float, float, float]], is_v2: bool
) -> tuple[list[float], float]:
    """Compute outlier-resistant 3D trimmed-mean resting offset and radial deadzone."""
    if not samples:
        return [0.0, 0.0, 0.0], (0.8 if is_v2 else 0.5)

    n = len(samples)
    trim_off = (n * 15) // 100
    offset = [0.0, 0.0, 0.0]
    for axis in range(3):
        vals = sorted(s[axis] for s in samples)
        sliced = vals[trim_off : n - trim_off] if trim_off > 0 and n > 2 * trim_off else vals
        offset[axis] = round(sum(sliced) / len(sliced), 3)

    radials = sorted(
        _norm3((s[0] - offset[0], s[1] - offset[1], s[2] - offset[2]))
        for s in samples
    )
    trim_r = (n * 10) // 100
    r_slice = radials[trim_r : n - trim_r] if trim_r > 0 and n > 2 * trim_r else radials
    mean_r = sum(r_slice) / len(r_slice)
    var_r = sum((r - mean_r) ** 2 for r in r_slice) / len(r_slice)
    std_r = math.sqrt(var_r)

    if is_v2:
        deadzone = max(1.4, min(3.5, round(mean_r + 1.6 * std_r, 2)))
    else:
        deadzone = max(1.0, min(2.5, round(mean_r + 1.4 * std_r, 2)))
    return offset, deadzone


class OneEuroFilter:
    """Adaptive low-pass filter: suppresses hand tremor without fast-sweep lag."""

    def __init__(self, d_cutoff: float = 1.0) -> None:
        self.d_cutoff = d_cutoff
        self.x_prev: float | None = None
        self.dx_prev = 0.0

    @staticmethod
    def _alpha(dt: float, cutoff: float) -> float:
        r = 2.0 * math.pi * cutoff * dt
        return r / (r + 1.0)

    def filter(self, x: float, dt: float, min_cutoff: float, beta: float) -> float:
        if self.x_prev is None:
            self.x_prev = x
            self.dx_prev = 0.0
            return x

        dt = max(0.002, min(0.08, dt))
        edx = (x - self.x_prev) / dt
        a_d = self._alpha(dt, self.d_cutoff)
        dx = a_d * edx + (1.0 - a_d) * self.dx_prev

        cutoff = max(0.05, min_cutoff + beta * abs(dx))
        a = self._alpha(dt, cutoff)
        x_filtered = a * x + (1.0 - a) * self.x_prev

        self.x_prev = x_filtered
        self.dx_prev = dx
        return x_filtered

    def reset(self) -> None:
        self.x_prev = None
        self.dx_prev = 0.0


class AirMouseTracker:
    """Precise 3D gyro-to-cursor tracker with thermal drift auto-zero and One Euro Filter."""

    def __init__(self) -> None:
        self.filter_x = OneEuroFilter()
        self.filter_y = OneEuroFilter()
        self.accum_x = 0.0
        self.accum_y = 0.0
        self.prev_t: float | None = None
        self.live_bias = [0.0, 0.0, 0.0]
        self.rate_ema = [0.0, 0.0, 0.0]
        self.jitter_ema = 0.0
        self.still_elapsed = 0.0
        self.quiet_elapsed = 0.0
        self.last_is_v2: bool | None = None

    def reset(self) -> None:
        self.filter_x.reset()
        self.filter_y.reset()
        self.accum_x = 0.0
        self.accum_y = 0.0
        self.prev_t = None
        self.live_bias = [0.0, 0.0, 0.0]
        self.rate_ema = [0.0, 0.0, 0.0]
        self.jitter_ema = 0.0
        self.still_elapsed = 0.0
        self.quiet_elapsed = 0.0
        self.last_is_v2 = None

    def process(
        self, pkt: ParsedPacket, now_s: float, cfg: dict
    ) -> tuple[int, int, int, int, float, float]:
        if self.last_is_v2 != pkt.is_v2:
            self.reset()
            self.last_is_v2 = pkt.is_v2

        host_dt = max(0.002, min(0.08, now_s - self.prev_t)) if self.prev_t is not None else 0.01
        self.prev_t = now_s
        dt_s = pkt.dt_s if pkt.is_v2 else host_dt

        # Anti-slip click freeze from firmware: keep cursor dead still without subtracting offset
        if pkt.frozen:
            self.filter_x.reset()
            self.filter_y.reset()
            self.accum_x = 0.0
            self.accum_y = 0.0
            self.quiet_elapsed = 0.0
            self.still_elapsed = 0.0
            return 0, 0, pkt.left, pkt.right, 0.0, 0.0

        gyro = (pkt.gx, pkt.gy, pkt.gz)
        offset = cfg["offset"]

        # Desk-still thermal drift cancellation (only when truly motionless on a desk):
        # Never adapts while held in hand so slow pans never create reverse drift on stop.
        if pkt.left == 0 and pkt.right == 0:
            diff = _norm3((
                gyro[0] - self.rate_ema[0],
                gyro[1] - self.rate_ema[1],
                gyro[2] - self.rate_ema[2],
            ))
            for i in range(3):
                self.rate_ema[i] = self.rate_ema[i] * 0.90 + gyro[i] * 0.10
            self.jitter_ema = self.jitter_ema * 0.90 + diff * 0.10

            raw_off_mag = _norm3((
                gyro[0] - offset[0],
                gyro[1] - offset[1],
                gyro[2] - offset[2],
            ))

            desk_still = pkt.is_v2 and diff < 0.22 and self.jitter_ema < 0.18 and raw_off_mag < 4.0
            if desk_still:
                self.still_elapsed += dt_s
                if self.still_elapsed >= 1.0:
                    alpha = 0.025
                    for i in range(3):
                        target = gyro[i] - offset[i]
                        self.live_bias[i] = max(-4.0, min(4.0, self.live_bias[i] * (1.0 - alpha) + target * alpha))
            else:
                self.still_elapsed = 0.0
        else:
            self.still_elapsed = 0.0

        v = (
            gyro[0] - offset[0] - self.live_bias[0],
            gyro[1] - offset[1] - self.live_bias[1],
            gyro[2] - offset[2] - self.live_bias[2],
        )

        proj_x = cfg["proj_x"]
        proj_y = cfg["proj_y"]
        if not pkt.is_v2:
            if math.hypot(proj_x[0], proj_x[1]) < 0.2 or math.hypot(proj_y[0], proj_y[1]) < 0.2:
                proj_x = [1.0, 0.0, 0.0]
                proj_y = [0.0, 1.0, 0.0]

        x_flip = -1.0 if cfg.get("invert_x", False) else 1.0
        y_flip = -1.0 if cfg.get("invert_y", False) else 1.0
        vx = _dot3(v, proj_x) * x_flip
        vy = _dot3(v, proj_y) * y_flip

        dz = max(0.0, float(cfg["deadzone"]))
        r = math.hypot(vx, vy)
        if r <= dz or r == 0.0:
            rx, ry = 0.0, 0.0
        else:
            scale = (r - dz) / r
            rx, ry = vx * scale, vy * scale

        r_eff = math.hypot(rx, ry)
        if pkt.is_v2:
            # Calm precision curve: surgical slow micro-aiming, smooth fast sweeps
            accel = (
                0.45
                + 0.55 * min(1.0, r_eff / 20.0)
                + 0.35 * max(0.0, min(1.0, (r_eff - 30.0) / 50.0))
            )
            unit_to_rate = 20.0 * accel
        else:
            unit_to_rate = 100.0

        rate_x = rx * unit_to_rate
        rate_y = ry * unit_to_rate

        smoothing = float(cfg["smoothing"])
        use_filter = smoothing > 0.01
        if use_filter:
            ratio = max(0.0, min(1.0, smoothing / 0.8))
            min_cutoff = 1.6 - 1.35 * ratio
            beta = 0.045 - 0.039 * ratio
        else:
            min_cutoff = 0.0
            beta = 0.0

        if rx == 0.0 and ry == 0.0:
            self.quiet_elapsed += dt_s
            if self.quiet_elapsed >= 0.035:
                self.filter_x.reset()
                self.filter_y.reset()
                if abs(self.accum_x) < 0.45:
                    self.accum_x = 0.0
                if abs(self.accum_y) < 0.45:
                    self.accum_y = 0.0
                smooth_x, smooth_y = 0.0, 0.0
            elif use_filter:
                smooth_x = self.filter_x.filter(0.0, dt_s, min_cutoff, beta)
                smooth_y = self.filter_y.filter(0.0, dt_s, min_cutoff, beta)
            else:
                smooth_x, smooth_y = 0.0, 0.0
        else:
            self.quiet_elapsed = 0.0
            if use_filter:
                smooth_x = self.filter_x.filter(rate_x, dt_s, min_cutoff, beta)
                smooth_y = self.filter_y.filter(rate_y, dt_s, min_cutoff, beta)
            else:
                smooth_x, smooth_y = rate_x, rate_y

        speed = float(cfg["speed"])
        disp_dt = dt_s if pkt.is_v2 else 0.01
        delta_x = max(-180.0, min(180.0, smooth_x * disp_dt * speed))
        delta_y = max(-180.0, min(180.0, smooth_y * disp_dt * speed))

        self.accum_x += delta_x
        self.accum_y += delta_y
        move_x = int(self.accum_x)
        move_y = int(self.accum_y)
        self.accum_x -= move_x
        self.accum_y -= move_y

        return move_x, move_y, pkt.left, pkt.right, smooth_x * speed, smooth_y * speed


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
        self._left_down = False
        self._right_down = False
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

    def _emit_ts(self, sec: int, usec: int, ev_type: int, code: int, value: int) -> None:
        if self.fd < 0:
            return
        os.write(self.fd, INPUT_EVENT_STRUCT.pack(sec, usec, ev_type, code, value))

    def move(self, dx: int, dy: int) -> None:
        if dx == 0 and dy == 0:
            return
        now = time.time()
        sec = int(now)
        usec = int((now - sec) * 1_000_000)
        if dx != 0:
            self._emit_ts(sec, usec, EV_REL, REL_X, dx)
        if dy != 0:
            self._emit_ts(sec, usec, EV_REL, REL_Y, dy)
        self._emit_ts(sec, usec, EV_SYN, SYN_REPORT, 0)

    def set_button(self, code: int, pressed: bool) -> None:
        if code == BTN_LEFT:
            self._left_down = pressed
        elif code == BTN_RIGHT:
            self._right_down = pressed
        now = time.time()
        sec = int(now)
        usec = int((now - sec) * 1_000_000)
        self._emit_ts(sec, usec, EV_KEY, code, 1 if pressed else 0)
        self._emit_ts(sec, usec, EV_SYN, SYN_REPORT, 0)

    def close(self) -> None:
        if self.fd >= 0:
            try:
                if self._left_down:
                    self.set_button(BTN_LEFT, False)
                if self._right_down:
                    self.set_button(BTN_RIGHT, False)
            except OSError:
                pass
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
        self.fd = os.open(port, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            attrs = termios.tcgetattr(self.fd)
            attrs[0] = 0  # iflag: raw
            attrs[1] = 0  # oflag: raw
            attrs[2] = (termios.CS8 | termios.CREAD | termios.CLOCAL | termios.B115200) & ~termios.HUPCL
            attrs[3] = 0  # lflag: non-canonical, no echo
            attrs[4] = termios.B115200
            attrs[5] = termios.B115200
            attrs[6][termios.VMIN] = 0
            attrs[6][termios.VTIME] = 0
            termios.tcsetattr(self.fd, termios.TCSAFLUSH, attrs)
            time.sleep(0.05)
            termios.tcflush(self.fd, termios.TCIFLUSH)
        except Exception:
            os.close(self.fd)
            raise
        self._buf = bytearray()

    def drain(self) -> None:
        """Discard any buffered serial bytes so calibration starts on fresh live packets."""
        if self.fd < 0:
            return
        self._buf.clear()
        try:
            termios.tcflush(self.fd, termios.TCIFLUSH)
        except (OSError, termios.error):
            pass
        for _ in range(16):
            try:
                chunk = os.read(self.fd, 4096)
                if not chunk or len(chunk) < 4096:
                    break
            except (BlockingIOError, OSError):
                break

    def read_line(self, timeout: float = 0.2) -> bytes | None:
        if self.fd < 0:
            raise OSError("USB serial reader closed")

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
            try:
                r, _, _ = select.select([self.fd], [], [], rem)
            except (OSError, ValueError) as exc:
                raise OSError("USB serial device closed") from exc
            if not r:
                return None

            first_read = True
            while True:
                try:
                    chunk = os.read(self.fd, 4096)
                except BlockingIOError:
                    break
                if not chunk:
                    if first_read or not os.path.exists(self.port):
                        raise OSError("USB serial device disconnected")
                    break
                first_read = False
                self._buf.extend(chunk)
                if len(self._buf) > 2048:
                    last_nl = self._buf.rfind(b"\n", 0, -512)
                    if last_nl != -1:
                        del self._buf[: last_nl + 1]
                if len(chunk) < 4096:
                    break

    def close(self) -> None:
        if self.fd >= 0:
            fd = self.fd
            self.fd = -1
            try:
                os.close(fd)
            except OSError:
                pass


def default_config() -> dict:
    return {
        "offset": [0.0, 0.0, 0.0],
        "proj_x": [0.0, 0.0, -1.0],
        "proj_y": [-1.0, 0.0, 0.0],
        "deadzone": 1.5,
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

            # Legacy 2D config migration if old keys exist without 3D keys
            if "offset" not in data and ("offset_x" in data or "offset_y" in data):
                config["offset"] = [
                    float(data.get("offset_x", 0.0)),
                    float(data.get("offset_y", 0.0)),
                    0.0,
                ]
            if "proj_x" not in data and "x_axis" in data:
                xa = 0 if data.get("x_axis") == 0 else 1
                xs = -1.0 if data.get("x_sign") == -1 else 1.0
                ya = 0 if data.get("y_axis") == 0 else 1
                ys = -1.0 if data.get("y_sign") == -1 else 1.0
                px = [0.0, 0.0, 0.0]
                py = [0.0, 0.0, 0.0]
                px[xa] = xs
                py[ya] = ys
                config["proj_x"] = px
                config["proj_y"] = py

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
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            pass
    return config


def save_config(config: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with CONFIG_PATH.open("w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)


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


def _snap_cardinal_or_norm(vec: list[float]) -> tuple[list[float], int | None]:
    """Snap to a pure hardware axis when >=72% aligned to avoid wrist-roll cross-coupling."""
    n = _norm3(vec)
    if n < 1e-6:
        return [0.0, 0.0, 0.0], None
    abs_vals = [abs(vec[0]), abs(vec[1]), abs(vec[2])]
    best_idx = max(range(3), key=lambda i: abs_vals[i])
    if abs_vals[best_idx] >= 0.72 * n:
        snapped = [0.0, 0.0, 0.0]
        snapped[best_idx] = 1.0 if vec[best_idx] >= 0.0 else -1.0
        return snapped, best_idx
    return [round(vec[0] / n, 4), round(vec[1] / n, 4), round(vec[2] / n, 4)], None


def compute_balloon_axes(
    stage_vecs: dict[str, list[float]], is_v2: bool
) -> tuple[list[float], list[float]] | None:
    """Derive clean orthonormal screen axes (proj_x, proj_y) from UP/DOWN/LEFT/RIGHT sweeps."""
    up = stage_vecs["up"]
    down = stage_vecs["down"]
    left = stage_vecs["left"]
    right = stage_vecs["right"]

    # UP aims toward -Y on screen, DOWN toward +Y -> vertical +Y axis = down - up
    vert_raw = [down[i] - up[i] for i in range(3)]
    horiz_raw = [right[i] - left[i] for i in range(3)]
    if not is_v2:
        vert_raw[2] = 0.0
        horiz_raw[2] = 0.0

    if _norm3(vert_raw) < 1e-6 or _norm3(horiz_raw) < 1e-6:
        return None

    proj_y, y_cardinal = _snap_cardinal_or_norm(vert_raw)
    dot_hy = _dot3(horiz_raw, proj_y)
    horiz_ortho = [horiz_raw[i] - proj_y[i] * dot_hy for i in range(3)]
    if _norm3(horiz_ortho) < 0.35 * max(1.0, _norm3(horiz_raw)):
        return None

    proj_x, x_cardinal = _snap_cardinal_or_norm(horiz_ortho)
    if x_cardinal is not None and x_cardinal == y_cardinal:
        return None
    return proj_x, proj_y


class BalloonCalibrationWindow(Adw.Window):
    """Interactive Balloon Pop calibration arena supporting 3D AM2 and legacy packets."""

    def __init__(self, parent: Adw.ApplicationWindow, speed: float, on_done) -> None:
        super().__init__(transient_for=parent, modal=True, title="Balloon Calibration")
        self.set_default_size(780, 560)
        self.speed = max(1.0, speed)
        self.on_done = on_done

        self.lock = threading.RLock()
        self.closed = False
        self.error_msg: str | None = None
        self.is_v2 = True

        self.stage = "still"  # "still" -> "up" -> "down" -> "left" -> "right" -> "done"
        self.still_duration = 2.0
        self.still_start: float | None = None
        self.still_samples: list[tuple[float, float, float]] = []
        self.still_sum = [0.0, 0.0, 0.0]

        self.offset = [0.0, 0.0, 0.0]
        self.deadzone = 0.8

        self.guard_until = 0.0
        self.prev_t: float | None = None
        self.start_x = 0.0
        self.start_y = 0.0
        self.cursor_x = 0.0
        self.cursor_y = 0.0
        self.stage_vec = [0.0, 0.0, 0.0]
        self.peak_vec = [0.0, 0.0, 0.0]
        self.locked_dir: list[float] | None = None
        self.stage_vecs: dict[str, list[float]] = {k: [0.0, 0.0, 0.0] for k in BALLOON_ORDER}
        self.prev_btn = 0

        self.popped: set[str] = set()
        self.pop_bursts: list[tuple[str, float]] = []
        self.hint_text = "Waiting for Air Mouse packets..."
        self.subhint_text = "Hold your Air Mouse steady to zero drift"

        toolbar_view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        cancel_btn = Gtk.Button(label="Cancel")
        cancel_btn.connect("clicked", lambda _b: self.close())
        header.pack_start(cancel_btn)

        retry_btn = Gtk.Button(label="Restart")
        retry_btn.connect("clicked", lambda _b: self._restart())
        header.pack_end(retry_btn)
        toolbar_view.add_top_bar(header)

        self.canvas = Gtk.DrawingArea()
        self.canvas.set_hexpand(True)
        self.canvas.set_vexpand(True)
        self.canvas.set_focusable(True)
        self.canvas.set_draw_func(self._on_draw)

        click_ctrl = Gtk.GestureClick()
        click_ctrl.connect("pressed", self._on_canvas_click)
        self.canvas.add_controller(click_ctrl)

        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_ctrl)

        toolbar_view.set_content(self.canvas)
        self.set_content(toolbar_view)
        self.canvas.grab_focus()

        self.connect("close-request", self._on_close)
        GLib.timeout_add(33, self._on_tick)

    def _restart(self) -> None:
        with self.lock:
            self.error_msg = None
            self.stage = "still"
            self.still_start = None
            self.still_samples.clear()
            self.still_sum = [0.0, 0.0, 0.0]
            self.start_x = 0.0
            self.start_y = 0.0
            self.cursor_x = 0.0
            self.cursor_y = 0.0
            self.stage_vec = [0.0, 0.0, 0.0]
            self.peak_vec = [0.0, 0.0, 0.0]
            self.locked_dir = None
            self.stage_vecs = {k: [0.0, 0.0, 0.0] for k in BALLOON_ORDER}
            self.popped.clear()
            self.pop_bursts.clear()
            self.hint_text = "Hold your Air Mouse STILL for 2.0s..."
            self.subhint_text = "Measuring resting bias and tremor floor"

    def _on_close(self, _win) -> bool:
        with self.lock:
            self.closed = True
        return False

    def _balloon_pos(self, key: str, w: float, h: float) -> tuple[float, float]:
        cx, cy = w / 2.0, h / 2.0 + 22.0
        dx = min(230.0, w * 0.30)
        dy = min(155.0, h * 0.28)
        if key == "up":
            return cx, cy - dy
        if key == "down":
            return cx, cy + dy
        if key == "left":
            return cx - dx, cy
        return cx + dx, cy

    def _reset_balloon_stage(self, stage: str, now_s: float) -> None:
        self.stage = stage
        self.guard_until = now_s + (0.55 if stage == "left" else 0.35)
        w = max(400.0, float(self.canvas.get_width() or 780))
        h = max(300.0, float(self.canvas.get_height() or 520))
        cx, cy = w / 2.0, h / 2.0 + 22.0
        if stage == "down":
            ux, uy = self._balloon_pos("up", w, h)
            self.start_x, self.start_y = ux - cx, uy - cy
        elif stage == "right":
            lx, ly = self._balloon_pos("left", w, h)
            self.start_x, self.start_y = lx - cx, ly - cy
        else:
            self.start_x = 0.0
            self.start_y = 0.0
        self.cursor_x = self.start_x
        self.cursor_y = self.start_y
        self.stage_vec = [0.0, 0.0, 0.0]
        self.peak_vec = [0.0, 0.0, 0.0]
        self.locked_dir = None
        label = BALLOON_META[stage][0]
        self.hint_text = f"Move {label} to the glowing balloon and CLICK to pop!"
        self.subhint_text = "Click your Air Mouse button (or press Space) when on the balloon"

    def _on_key_pressed(self, _ctrl, keyval: int, _keycode: int, _state: Gdk.ModifierType) -> bool:
        if keyval in (Gdk.KEY_space, Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            with self.lock:
                if self.stage in BALLOON_META:
                    w = max(400.0, float(self.canvas.get_width() or 780))
                    h = max(300.0, float(self.canvas.get_height() or 520))
                    self._try_pop_balloon(w, h)
            return True
        return False

    def _on_canvas_click(self, _gesture, _n_press: int, x: float, y: float) -> None:
        self.canvas.grab_focus()
        with self.lock:
            if self.stage not in BALLOON_META:
                return
            w = max(400.0, float(self.canvas.get_width() or 780))
            h = max(300.0, float(self.canvas.get_height() or 520))
            bx, by = self._balloon_pos(self.stage, w, h)
            self._try_pop_balloon(w, h, force_allow=(math.hypot(x - bx, y - by) <= 75.0))

    def feed_line(self, raw_line: bytes, now_s: float) -> None:
        pkt = parse_packet_line(raw_line)
        if pkt is None:
            return

        btn_now = 1 if (pkt.left or pkt.right) else 0

        with self.lock:
            click_edge = btn_now == 1 and self.prev_btn == 0
            self.prev_btn = btn_now

            if self.closed or self.stage == "done":
                return
            self.error_msg = None

            host_dt = max(0.002, min(0.08, now_s - self.prev_t)) if self.prev_t is not None else 0.01
            self.prev_t = now_s
            dt_s = pkt.dt_s if pkt.is_v2 else host_dt

            if self.stage == "still":
                if not self.still_samples:
                    self.is_v2 = pkt.is_v2
                    self.still_start = now_s
                if pkt.frozen:
                    return

                sample = (pkt.gx, pkt.gy, pkt.gz)
                n = len(self.still_samples)
                if n >= 10:
                    mean = (self.still_sum[0] / n, self.still_sum[1] / n, self.still_sum[2] / n)
                    dev = _norm3((sample[0] - mean[0], sample[1] - mean[1], sample[2] - mean[2]))
                    spike = 15.0 if self.is_v2 else 6.0
                    if dev > spike:
                        self.still_samples.clear()
                        self.still_sum = [0.0, 0.0, 0.0]
                        self.still_start = now_s
                        self.subhint_text = "Movement detected — hold steady..."
                        return

                self.still_samples.append(sample)
                self.still_sum[0] += sample[0]
                self.still_sum[1] += sample[1]
                self.still_sum[2] += sample[2]
                return

            if now_s < self.guard_until:
                return

            w = max(400.0, float(self.canvas.get_width() or 780))
            h = max(300.0, float(self.canvas.get_height() or 520))

            # Always handle Air Mouse button clicks BEFORE checking pkt.frozen,
            # because firmware sets frozen=1 during every click pulse.
            if click_edge:
                self._try_pop_balloon(w, h, now_s=now_s)
                return

            if pkt.frozen:
                return

            vx = pkt.gx - self.offset[0]
            vy = pkt.gy - self.offset[1]
            vz = pkt.gz - self.offset[2]
            cal_dz = max(2.2, self.deadzone) if self.is_v2 else max(1.5, self.deadzone)
            r = _norm3((vx, vy, vz))
            if r <= cal_dz or r == 0.0:
                vx = vy = vz = 0.0
            else:
                scale = (r - cal_dz) / r
                vx *= scale
                vy *= scale
                vz *= scale

            integ_scale = dt_s if self.is_v2 else (dt_s * 60.0)
            self.stage_vec[0] += vx * integ_scale
            self.stage_vec[1] += vy * integ_scale
            self.stage_vec[2] += vz * integ_scale

            if _norm3(self.stage_vec) > _norm3(self.peak_vec):
                self.peak_vec = list(self.stage_vec)

            lock_thresh = 3.5 if self.is_v2 else 4.0
            if self.locked_dir is None and _norm3(self.stage_vec) >= lock_thresh:
                self.locked_dir = _normalize3(self.stage_vec)

            bx, by = self._balloon_pos(self.stage, w, h)
            cx, cy = w / 2.0, h / 2.0 + 22.0
            sx, sy = cx + self.start_x, cy + self.start_y
            target_dx, target_dy = bx - sx, by - sy
            target_dist = max(1.0, math.hypot(target_dx, target_dy))
            full_sweep = self.stage in ("down", "right")
            span_deg = (24.0 if full_sweep else 16.0) if self.is_v2 else (30.0 if full_sweep else 20.0)
            px_per_deg = target_dist / span_deg

            if self.locked_dir is not None:
                proj = _dot3(self.stage_vec, self.locked_dir)
                if proj < -1.5:
                    self.locked_dir = None
                    self.peak_vec = list(self.stage_vec)
                else:
                    travel = max(-45.0, min(target_dist * 1.10, proj * px_per_deg))
                    self.cursor_x = self.start_x + (target_dx / target_dist) * travel
                    self.cursor_y = self.start_y + (target_dy / target_dist) * travel
            else:
                mag = _norm3(self.stage_vec)
                travel = min(target_dist * 0.22, mag * px_per_deg)
                self.cursor_x = self.start_x + (target_dx / target_dist) * travel
                self.cursor_y = self.start_y + (target_dy / target_dist) * travel

    def _try_pop_balloon(
        self, w: float, h: float, force_allow: bool = False, now_s: float | None = None
    ) -> None:
        if self.stage not in BALLOON_META:
            return

        t_now = time.monotonic() if now_s is None else now_s
        bx, by = self._balloon_pos(self.stage, w, h)
        cx, cy = w / 2.0 + self.cursor_x, h / 2.0 + 22.0 + self.cursor_y
        dist = math.hypot(cx - bx, cy - by)
        min_peak = 6.0 if self.is_v2 else 6.0

        if not (force_allow or dist <= 95.0 or _norm3(self.peak_vec) >= min_peak):
            label = BALLOON_META[self.stage][0]
            self.subhint_text = f"Move further {label} toward the balloon, then CLICK!"
            return

        popped_key = self.stage
        self.stage_vecs[popped_key] = list(self.peak_vec)
        self.popped.add(popped_key)
        self.pop_bursts.append((popped_key, time.monotonic()))

        idx = BALLOON_ORDER.index(popped_key)
        if idx + 1 < len(BALLOON_ORDER):
            self._reset_balloon_stage(BALLOON_ORDER[idx + 1], t_now)
            return

        axes = compute_balloon_axes(self.stage_vecs, self.is_v2)
        if axes is None:
            self.popped.clear()
            self.pop_bursts.clear()
            self.stage_vecs = {k: [0.0, 0.0, 0.0] for k in BALLOON_ORDER}
            self._reset_balloon_stage(BALLOON_ORDER[0], t_now)
            self.hint_text = "Up/Down & Left/Right overlapped — let's pop again!"
            return

        proj_x, proj_y = axes
        self.stage = "done"
        self.hint_text = "All balloons popped! Calibration saved."
        self.subhint_text = f"Offset ({self.offset[0]:.2f}, {self.offset[1]:.2f}, {self.offset[2]:.2f}) | Deadzone {self.deadzone:.2f}"
        result = {
            "offset": list(self.offset),
            "proj_x": proj_x,
            "proj_y": proj_y,
            "deadzone": self.deadzone,
            "invert_x": False,
            "invert_y": False,
        }
        GLib.timeout_add(650, self._finish_and_close, result)

    def _finish_and_close(self, result: dict) -> bool:
        if not self.closed:
            self.on_done(result)
            self.close()
        return False

    def _on_tick(self) -> bool:
        with self.lock:
            if self.closed:
                return False
            if self.stage == "still":
                if self.error_msg:
                    self.hint_text = self.error_msg
                    self.subhint_text = "Check USB / Wi-Fi connection and power on Air Mouse"
                elif self.still_start is None or not self.still_samples:
                    self.hint_text = "Waiting for Air Mouse packets..."
                    self.subhint_text = "Make sure your Air Mouse is connected and powered on"
                else:
                    elapsed = time.monotonic() - self.still_start
                    rem = max(0.0, self.still_duration - elapsed)
                    if elapsed >= self.still_duration and len(self.still_samples) >= 30:
                        self.offset, self.deadzone = compute_resting_stats(
                            self.still_samples, self.is_v2
                        )
                        self._reset_balloon_stage(BALLOON_ORDER[0], time.monotonic())
                    else:
                        self.hint_text = f"Hold Air Mouse STILL... {rem:.1f}s ({len(self.still_samples)} samples)"

        self.canvas.queue_draw()
        return True

    def _on_draw(self, _area, cr: cairo.Context, width: int, height: int) -> None:
        cr.set_source_rgb(0.095, 0.133, 0.114)
        cr.rectangle(0, 0, width, height)
        cr.fill()

        with self.lock:
            stage = self.stage
            popped = set(self.popped)
            bursts = list(self.pop_bursts)
            cursor_x = self.cursor_x
            cursor_y = self.cursor_y
            hint = self.hint_text
            subhint = self.subhint_text
            still_prog = (
                min(1.0, (time.monotonic() - self.still_start) / self.still_duration)
                if stage == "still" and self.still_start is not None and self.still_samples
                else 0.0
            )

        now = time.monotonic()
        cx, cy = width / 2.0, height / 2.0 + 22.0

        # Subtle dashed center crosshairs
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.08)
        cr.set_line_width(1.5)
        cr.set_dash([6.0, 6.0])
        cr.move_to(cx, 72)
        cr.line_to(cx, height - 24)
        cr.move_to(30, cy)
        cr.line_to(width - 30, cy)
        cr.stroke()
        cr.set_dash([])

        if stage == "still":
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.12)
            cr.set_line_width(8.0)
            cr.arc(cx, cy, 74.0, 0, 2 * math.pi)
            cr.stroke()
            if still_prog > 0.0:
                cr.set_source_rgba(0.90, 0.68, 0.17, 0.96)
                cr.set_line_width(8.0)
                cr.arc(cx, cy, 74.0, -math.pi / 2.0, -math.pi / 2.0 + 2 * math.pi * still_prog)
                cr.stroke()

        # Draw 4 balloons
        for key in BALLOON_ORDER:
            bx, by = self._balloon_pos(key, width, height)
            label, (r, g, b) = BALLOON_META[key]

            if key in popped:
                cr.set_source_rgba(r, g, b, 0.22)
                cr.set_line_width(2.0)
                cr.arc(bx, by, 44, 0, 2 * math.pi)
                cr.stroke()
                continue

            is_active = stage == key
            bob = math.sin(now * 3.5) * 5.0 if is_active else 0.0
            by_bob = by + bob

            if is_active:
                glow_r = 58.0 + 6.0 * math.sin(now * 5.0)
                cr.set_source_rgba(r, g, b, 0.25)
                cr.arc(bx, by_bob, glow_r, 0, 2 * math.pi)
                cr.fill()

            # Balloon string
            cr.set_source_rgba(0.85, 0.85, 0.9, 0.45 if is_active else 0.2)
            cr.set_line_width(2.0)
            cr.move_to(bx, by_bob + 46)
            cr.line_to(bx, by_bob + 72)
            cr.stroke()

            # Balloon body
            alpha = 0.95 if is_active else 0.28
            cr.set_source_rgba(r, g, b, alpha)
            cr.arc(bx, by_bob, 46, 0, 2 * math.pi)
            cr.fill()

            # Shine highlight
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.32 if is_active else 0.1)
            cr.arc(bx - 15, by_bob - 15, 11, 0, 2 * math.pi)
            cr.fill()

            # Label inside balloon
            cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
            cr.set_font_size(14.0)
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.98 if is_active else 0.5)
            ext = cr.text_extents(label)
            cr.move_to(bx - ext.width / 2.0, by_bob + 5)
            cr.show_text(label)

        # Pop burst animations
        for key, t0 in bursts:
            age = now - t0
            if age < 0.45:
                bx, by = self._balloon_pos(key, width, height)
                _, (r, g, b) = BALLOON_META[key]
                prog = age / 0.45
                cr.set_source_rgba(r, g, b, 1.0 - prog)
                cr.set_line_width(3.0)
                for ang_i in range(8):
                    ang = ang_i * (math.pi / 4.0)
                    r1 = 25 + 45 * prog
                    r2 = 38 + 60 * prog
                    cr.move_to(bx + math.cos(ang) * r1, by + math.sin(ang) * r1)
                    cr.line_to(bx + math.cos(ang) * r2, by + math.sin(ang) * r2)
                cr.stroke()

        # Crosshair / cursor
        if stage != "still":
            px = cx + cursor_x
            py = cy + cursor_y
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.95)
            cr.set_line_width(2.5)
            cr.arc(px, py, 14, 0, 2 * math.pi)
            cr.stroke()
            cr.set_source_rgba(0.95, 0.72, 0.19, 1.0)
            cr.arc(px, py, 5, 0, 2 * math.pi)
            cr.fill()

        # Top instruction banners
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(17.0)
        cr.set_source_rgba(0.96, 0.95, 0.92, 1.0)
        ext = cr.text_extents(hint)
        cr.move_to((width - ext.width) / 2.0, 32.0)
        cr.show_text(hint)

        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(12.5)
        cr.set_source_rgba(0.84, 0.85, 0.82, 0.80)
        ext2 = cr.text_extents(subhint)
        cr.move_to((width - ext2.width) / 2.0, 54.0)
        cr.show_text(subhint)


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
    """Minimal Wi-Fi setup dialog: shows PC IP, links to the Web Flasher, and saves ESP8266 IP."""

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
            description="Configure Wi-Fi on the Web Flasher, then enter your ESP8266 IP (optional).",
        )

        pc_row = Adw.ActionRow(
            title="Your PC IP (for Web Flasher)",
            subtitle=f"{pc_ip}:{parent.port}",
        )
        group.add(pc_row)

        self.esp_ip_row = Adw.EntryRow(title="ESP8266 IP Address (Optional filter)")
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
            self.parent_win._cfg_version += 1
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
        self._cfg_version = 1
        self.lock = threading.RLock()

        self.running = False
        self.stop_event: threading.Event | None = None
        self.receiver_thread: threading.Thread | None = None
        self.sock: socket.socket | None = None
        self.serial_reader: SerialPacketReader | None = None
        self.mouse: UInputMouse | None = None

        self.cal_window: BalloonCalibrationWindow | None = None
        self._cal_thread_active = False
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

        self.wizard_btn = Gtk.Button(label="Wi-Fi Setup Wizard")
        self.wizard_btn.set_margin_top(8)
        self.wizard_btn.connect("clicked", self._on_wifi_wizard_clicked)
        receiver_group.add(self.wizard_btn)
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

        # Calibration group (Balloon Pop Arena)
        cal_group = Adw.PreferencesGroup(title="Balloon Calibration")
        self.cal_row = Adw.ActionRow(
            title="Zero-Drift and Direction Mapping",
            subtitle=self._format_cal_subtitle(),
        )
        cal_group.add(self.cal_row)

        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        btn_box.set_margin_top(10)
        btn_box.set_homogeneous(True)

        self.cal_button = Gtk.Button(label="Calibrate (Pop Balloons)")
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

        # --- First-Run Setup Screen ---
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

        usb_setup_btn = Gtk.Button(label="Connect via USB Cable (Plug & Play)")
        usb_setup_btn.add_css_class("suggested-action")
        usb_setup_btn.set_margin_top(8)
        usb_setup_btn.connect("clicked", self._on_first_run_usb)
        setup_box.append(usb_setup_btn)

        wifi_setup_btn = Gtk.Button(label="Connect via Wi-Fi")
        wifi_setup_btn.connect("clicked", self._on_first_run_wifi)
        setup_box.append(wifi_setup_btn)

        skip_btn = Gtk.Button(label="Skip Setup")
        skip_btn.add_css_class("flat")
        skip_btn.connect("clicked", lambda _b: self._finish_first_run(self.config["mode"]))
        setup_box.append(skip_btn)

        self.root_stack.add_named(setup_box, "setup")
        self.root_stack.add_named(content, "main")

        self._sync_mode_visibility()

        if self.config.get("setup_done", False):
            self.root_stack.set_visible_child_name("main")
            if self.config["mode"] == "wifi":
                GLib.idle_add(self._start_receiver)
        else:
            self.root_stack.set_visible_child_name("setup")

        toolbar_view.set_content(self.root_stack)
        self.set_content(toolbar_view)

    def _sync_mode_visibility(self) -> None:
        is_wifi = self.config["mode"] == "wifi"
        self.esp_ip_row.set_visible(is_wifi)
        self.wizard_btn.set_visible(is_wifi)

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
            and not self._cal_thread_active
            and not getattr(self, "_rezero_thread_active", False)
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
            self._cfg_version += 1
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
        self._sync_mode_visibility()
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
        self._sync_mode_visibility()
        self.status_row.set_subtitle(self._ready_subtitle())
        self.root_stack.set_visible_child_name("main")
        if mode == "wifi" or (mode == "usb" and find_serial_port()):
            self._start_receiver()

    def _on_first_run_usb(self, _btn: Gtk.Button) -> None:
        self._finish_first_run("usb")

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
            self._cfg_version += 1
        self.speed_value_label.set_text(f"{val:.2f}x")
        self._schedule_save()

    def _on_smooth_changed(self, scale: Gtk.Scale) -> None:
        val = round(scale.get_value(), 2)
        with self.lock:
            self.config["smoothing"] = val
            self._cfg_version += 1
        self.smooth_value_label.set_text(f"{int(val * 100)}%")
        self._schedule_save()

    def _on_invert_toggled(self, _btn: Gtk.CheckButton) -> None:
        if getattr(self, "_syncing_invert", False):
            return
        with self.lock:
            self.config["invert_x"] = self.invert_x_check.get_active()
            self.config["invert_y"] = self.invert_y_check.get_active()
            self._cfg_version += 1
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
            already_running = self.running

        if already_running:
            self._pending_cal_drain = True

        win = BalloonCalibrationWindow(self, speed, self._on_calibration_done)
        self.cal_window = win
        win.connect("close-request", self._on_cal_window_closed)
        win.present()

        if not already_running:
            self._cal_thread_active = True
            threading.Thread(target=self._calibrate_standalone_loop, daemon=True).start()

    def _on_cal_window_closed(self, _win) -> bool:
        self.cal_window = None
        return False

    def _on_calibration_done(self, result: dict) -> None:
        with self.lock:
            self.config.update(result)
            self._cfg_version += 1
            save_config(self.config)
        self._sync_invert_checks()
        self.cal_row.set_subtitle(self._format_cal_subtitle())

    def _calibrate_standalone_loop(self) -> None:
        mode = self.config["mode"]
        sock = None
        reader = None
        try:
            if mode == "wifi":
                try:
                    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
                    sock.bind((UDP_IP, self.port))
                    sock.settimeout(0.15)
                    drain_udp_socket(sock)
                except OSError as exc:
                    GLib.idle_add(self._set_cal_error, f"UDP error: {exc}")
                    return

            while self.cal_window is not None and not self.cal_window.closed:
                if mode == "usb":
                    if reader is None:
                        dev = find_serial_port()
                        if not dev:
                            GLib.idle_add(
                                self._set_cal_error,
                                "Waiting for USB Air Mouse (/dev/ttyUSB* or /dev/ttyACM*)...",
                            )
                            time.sleep(0.25)
                            continue
                        try:
                            reader = SerialPacketReader(dev)
                        except PermissionError:
                            GLib.idle_add(
                                self._set_cal_error,
                                f"Permission denied on {dev} (add user to dialout group)",
                            )
                            time.sleep(0.5)
                            continue
                        except OSError as exc:
                            GLib.idle_add(self._set_cal_error, f"USB error: {exc}")
                            time.sleep(0.25)
                            continue

                    try:
                        raw_line = reader.read_line(timeout=0.15)
                    except OSError:
                        reader.close()
                        reader = None
                        GLib.idle_add(self._set_cal_error, "USB disconnected — waiting to reconnect...")
                        time.sleep(0.25)
                        continue
                    if raw_line is None:
                        continue
                else:
                    try:
                        data, addr = sock.recvfrom(1024)
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    with self.lock:
                        allowed = self.config.get("allowed_ip", "")
                    if allowed and addr[0] != allowed:
                        continue
                    raw_line = data.strip()

                win = self.cal_window
                if win is not None and not win.closed:
                    win.feed_line(raw_line, time.monotonic())
        finally:
            if sock is not None:
                sock.close()
            if reader is not None:
                reader.close()
            self._cal_thread_active = False

    def _set_cal_error(self, msg: str) -> bool:
        win = self.cal_window
        if win is not None:
            with win.lock:
                win.error_msg = msg
        return False

    def _on_rezero_clicked(self, _btn: Gtk.Button) -> None:
        self.rezero_button.set_sensitive(False)
        self._rezero_thread_active = True
        self.cal_row.set_subtitle("Hold Air Mouse still... re-zeroing drift (1.5s)")
        threading.Thread(target=self._rezero_worker, daemon=True).start()

    def _rezero_worker(self) -> None:
        samples: list[tuple[float, float, float]] = []
        is_v2_ref = [True]
        end_t = time.monotonic() + 1.5
        try:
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
                        pkt = parse_packet_line(raw_line)
                        if pkt is not None and not pkt.frozen:
                            is_v2_ref[0] = pkt.is_v2
                            samples.append((pkt.gx, pkt.gy, pkt.gz))
                except OSError:
                    pass
                finally:
                    if sock is not None:
                        sock.close()
                    if reader is not None:
                        reader.close()
        finally:
            self._rezero_thread_active = False

        GLib.idle_add(self._finish_rezero, samples, is_v2_ref[0])

    def _finish_rezero(
        self, samples: list[tuple[float, float, float]], is_v2: bool
    ) -> bool:
        self.rezero_button.set_sensitive(True)
        if samples:
            offset, dz = compute_resting_stats(samples, is_v2)
            with self.lock:
                self.config["offset"] = offset
                self.config["deadzone"] = dz
                self._cfg_version += 1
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
            self._cfg_version += 1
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
            except PermissionError:
                self.mouse.close()
                self.mouse = None
                self.status_row.set_title(f"Permission denied on {dev}")
                self.status_row.set_subtitle("Run: sudo usermod -aG dialout $USER and re-login")
                return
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
        if self.serial_reader is not None:
            self.serial_reader.close()
        if self.receiver_thread is not None:
            self.receiver_thread.join(timeout=1.0)
            self.receiver_thread = None
        self.sock = None
        self.serial_reader = None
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
        tracker = AirMouseTracker()
        cached_ver = -1
        cfg: dict = {}
        allowed = ""
        stop_evt = self.stop_event
        reader = self.serial_reader
        sock = self.sock
        mouse = self.mouse

        while stop_evt is not None and not stop_evt.is_set():
            if self._cfg_version != cached_ver:
                with self.lock:
                    cached_ver = self._cfg_version
                    allowed = self.config.get("allowed_ip", "")
                    cfg = {
                        "offset": list(self.config["offset"]),
                        "proj_x": list(self.config["proj_x"]),
                        "proj_y": list(self.config["proj_y"]),
                        "deadzone": self.config["deadzone"],
                        "speed": self.config["speed"],
                        "smoothing": self.config["smoothing"],
                        "invert_x": self.config.get("invert_x", False),
                        "invert_y": self.config.get("invert_y", False),
                    }

            if getattr(self, "_pending_cal_drain", False):
                self._pending_cal_drain = False
                if sock is not None:
                    drain_udp_socket(sock)
                if reader is not None:
                    reader.drain()

            if reader is not None:
                try:
                    raw_line = reader.read_line(timeout=0.05)
                except OSError:
                    if not stop_evt.is_set():
                        GLib.idle_add(self._on_usb_disconnected)
                    break
                if raw_line is None:
                    continue
                source_label = reader.port
            elif sock is not None:
                try:
                    data, addr = sock.recvfrom(1024)
                except socket.timeout:
                    tracker.reset()
                    continue
                except OSError:
                    break
                if allowed and addr[0] != allowed:
                    continue
                raw_line = data.strip()
                source_label = addr[0]
            else:
                break

            now = time.monotonic()
            cal_win = self.cal_window
            if cal_win is not None and not cal_win.closed:
                if mouse is not None:
                    if prev_left:
                        mouse.set_button(BTN_LEFT, False)
                        prev_left = 0
                    if prev_right:
                        mouse.set_button(BTN_RIGHT, False)
                        prev_right = 0
                cal_win.feed_line(raw_line, now)
                continue

            pkt = parse_packet_line(raw_line)
            if pkt is None:
                continue

            if getattr(self, "_rezero_active", False):
                with self.lock:
                    if getattr(self, "_rezero_active", False):
                        if not pkt.frozen:
                            self._rezero_is_v2[0] = pkt.is_v2
                            self._rezero_samples.append((pkt.gx, pkt.gy, pkt.gz))
                        continue

            move_x, move_y, left, right, vel_x, vel_y = tracker.process(pkt, now, cfg)
            btn_changed = (left != prev_left) or (right != prev_right)

            if mouse is not None:
                if move_x != 0 or move_y != 0:
                    mouse.move(move_x, move_y)

                if left != prev_left:
                    mouse.set_button(BTN_LEFT, left == 1)
                    prev_left = left

                if right != prev_right:
                    mouse.set_button(BTN_RIGHT, right == 1)
                    prev_right = right

            if btn_changed or (now - self.last_ui_update >= 0.15):
                self.last_ui_update = now
                btns = []
                if left:
                    btns.append("LEFT")
                if right:
                    btns.append("RIGHT")
                btn_str = f"  |  {'+'.join(btns)}" if btns else ""
                GLib.idle_add(
                    self._update_status_subtitle,
                    f"Connected: {source_label}  |  vel=({vel_x:+.0f}, {vel_y:+.0f}){btn_str}",
                )

    def _on_usb_disconnected(self) -> bool:
        self._stop_receiver()
        if self.config["mode"] == "usb":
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
        Gtk.Window.set_default_icon_name("dev.dhyandev.AirMouse")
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
    parser = argparse.ArgumentParser(description="Air Mouse Receiver (GUI)")
    parser.add_argument("-p", "--port", type=int, default=DEFAULT_PORT, help="UDP port (default: 4210)")
    args, remaining = parser.parse_known_args()

    app = AirMouseApp(port=args.port)
    app.run([__file__, *remaining])


if __name__ == "__main__":
    main()
