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

CAL_PREP_SECS = 1.8
CAL_RECORD_SECS = 2.5
CAL_STEP_SECS = CAL_PREP_SECS + CAL_RECORD_SECS

CAL_STEPS = [
    ("still", "Step 1/5: Hold Air Mouse STILL"),
    ("right", "Step 2/5: Move Air Mouse RIGHT →"),
    ("left", "Step 3/5: Move Air Mouse LEFT ←"),
    ("up", "Step 4/5: Move Air Mouse UP ↑"),
    ("down", "Step 5/5: Move Air Mouse DOWN ↓"),
]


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
        self.fd = os.open(port, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            attrs = termios.tcgetattr(self.fd)
            attrs[0] = 0  # iflag: raw
            attrs[1] = 0  # oflag: raw
            attrs[2] = (termios.CS8 | termios.CREAD | termios.CLOCAL) & ~termios.HUPCL
            attrs[3] = 0  # lflag: non-canonical, no echo
            attrs[4] = termios.B115200
            attrs[5] = termios.B115200
            attrs[6][termios.VMIN] = 0
            attrs[6][termios.VTIME] = 0
            termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
            termios.tcflush(self.fd, termios.TCIFLUSH)
        except Exception:
            os.close(self.fd)
            raise
        self._buf = bytearray()

    def read_packet(self, timeout: float = 0.2) -> tuple[int, int, int, int] | None:
        while True:
            # Drain any ready OS serial bytes immediately to prevent buffer lag
            while True:
                try:
                    chunk = os.read(self.fd, 1024)
                except BlockingIOError:
                    break
                if not chunk:
                    if not os.path.exists(self.port):
                        raise OSError("USB serial device disconnected")
                    break
                self._buf.extend(chunk)
                if len(self._buf) > 4096:
                    # Keep only most recent lines if buffer backed up
                    last_nl = self._buf.rfind(b"\n", 0, -512)
                    if last_nl != -1:
                        del self._buf[: last_nl + 1]

            nl = self._buf.find(b"\n")
            if nl != -1:
                line = self._buf[:nl].decode(errors="ignore").strip()
                del self._buf[: nl + 1]
                try:
                    dx, dy, left, right = map(int, line.split(","))
                    return dx, dy, left, right
                except ValueError:
                    continue

            r, _, _ = select.select([self.fd], [], [], timeout)
            if not r:
                return None
            try:
                chunk = os.read(self.fd, 1024)
            except BlockingIOError:
                continue
            if not chunk:
                if not os.path.exists(self.port):
                    raise OSError("USB serial device disconnected")
                return None
            self._buf.extend(chunk)

    def close(self) -> None:
        if self.fd >= 0:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = -1


def default_config() -> dict:
    return {
        "offset_x": 0.0,
        "offset_y": 0.0,
        "deadzone": 0.5,
        "speed": DEFAULT_SPEED,
        "smoothing": DEFAULT_SMOOTHING,
        "mode": "wifi",
        "allowed_ip": "",
        "setup_done": False,
        "x_axis": 0,
        "x_sign": 1,
        "y_axis": 1,
        "y_sign": 1,
    }


def load_config() -> dict:
    config = default_config()
    if CONFIG_PATH.exists():
        try:
            with CONFIG_PATH.open("r", encoding="utf-8") as f:
                data = json.load(f)
            for key in ("offset_x", "offset_y", "deadzone", "speed", "smoothing"):
                if key in data and isinstance(data[key], (int, float)):
                    config[key] = float(data[key])
            if data.get("mode") in ("wifi", "usb"):
                config["mode"] = data["mode"]
            if isinstance(data.get("allowed_ip"), str):
                config["allowed_ip"] = data["allowed_ip"].strip()
            if isinstance(data.get("setup_done"), bool):
                config["setup_done"] = data["setup_done"]
            for key in ("x_axis", "y_axis"):
                if key in data and data[key] in (0, 1):
                    config[key] = int(data[key])
            for key in ("x_sign", "y_sign"):
                if key in data and data[key] in (-1, 1):
                    config[key] = int(data[key])
        except (OSError, json.JSONDecodeError):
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


class OneEuroFilter:
    """Adaptive low-pass filter: suppresses slow hand tremor without adding sweep lag."""

    def __init__(self, min_cutoff: float = 1.2, beta: float = 0.02, d_cutoff: float = 1.0) -> None:
        self.min_cutoff = min_cutoff
        self.beta = beta
        self.d_cutoff = d_cutoff
        self.x_prev: float | None = None
        self.dx_prev = 0.0
        self.t_prev: float | None = None

    @staticmethod
    def _alpha(dt: float, cutoff: float) -> float:
        r = 2.0 * math.pi * cutoff * dt
        return r / (r + 1.0)

    def filter(self, x: float, t: float, min_cutoff: float, beta: float) -> float:
        if self.t_prev is None or self.x_prev is None:
            self.t_prev = t
            self.x_prev = x
            self.dx_prev = 0.0
            return x

        dt = max(1e-4, min(0.1, t - self.t_prev))
        self.t_prev = t

        edx = (x - self.x_prev) / dt
        a_d = self._alpha(dt, self.d_cutoff)
        dx = a_d * edx + (1.0 - a_d) * self.dx_prev

        cutoff = min_cutoff + beta * abs(dx)
        a = self._alpha(dt, cutoff)
        x_filtered = a * x + (1.0 - a) * self.x_prev

        self.x_prev = x_filtered
        self.dx_prev = dx
        return x_filtered

    def reset(self) -> None:
        self.x_prev = None
        self.dx_prev = 0.0
        self.t_prev = None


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


def recv_udp_burst(
    sock: socket.socket,
    allowed_ip: str,
    prev_left: int,
    prev_right: int,
) -> tuple[int, int, int, int, str] | None:
    """Wait for a UDP packet, then coalesce any queued burst without losing button edges."""
    while True:
        data, addr = sock.recvfrom(1024)
        if allowed_ip and addr[0] != allowed_ip:
            continue
        try:
            dx, dy, left, right = map(int, data.decode().strip().split(","))
            break
        except ValueError:
            continue

    source_ip = addr[0]
    if left != prev_left or right != prev_right:
        return dx, dy, left, right, source_ip

    prev_timeout = sock.gettimeout()
    try:
        sock.setblocking(False)
        for _ in range(32):
            try:
                more_data, more_addr = sock.recvfrom(1024)
            except BlockingIOError:
                break
            if allowed_ip and more_addr[0] != allowed_ip:
                continue
            try:
                mdx, mdy, mleft, mright = map(int, more_data.decode().strip().split(","))
            except ValueError:
                continue
            dx += mdx
            dy += mdy
            left = mleft
            right = mright
            source_ip = more_addr[0]
            if left != prev_left or right != prev_right:
                break
    finally:
        try:
            sock.settimeout(prev_timeout)
        except OSError:
            pass

    return dx, dy, left, right, source_ip


def compute_resting_stats(samples: list[tuple[int, int]]) -> tuple[float, float, float]:
    """Compute outlier-resistant trimmed mean offsets and tremor deadzone."""
    xs = sorted(x for x, _ in samples)
    ys = sorted(y for _, y in samples)
    trim = len(samples) // 10
    if trim > 0 and len(samples) > 2 * trim:
        xs = xs[trim:-trim]
        ys = ys[trim:-trim]

    ox = sum(xs) / len(xs)
    oy = sum(ys) / len(ys)
    mdx = sum(abs(x - ox) for x in xs) / len(xs)
    mdy = sum(abs(y - oy) for y in ys) / len(ys)
    sx = math.sqrt(sum((x - ox) ** 2 for x in xs) / len(xs))
    sy = math.sqrt(sum((y - oy) ** 2 for y in ys) / len(ys))
    # Only apply extra deadzone if there is actual resting jitter/bias;
    # otherwise keep deadzone low (0.5) so 1-unit raw movements aren't swallowed.
    raw_dz = round(max(mdx + sx, mdy + sy), 2)
    deadzone = min(2.5, raw_dz) if raw_dz > 0.5 else 0.5
    return round(ox, 3), round(oy, 3), deadzone


def compute_calibration(stage_samples: dict[str, list[tuple[int, int]]]) -> dict | None:
    still = stage_samples.get("still", [])
    if not still:
        return None

    offset_x = sum(x for x, _ in still) / len(still)
    offset_y = sum(y for _, y in still) / len(still)

    mean_dev_x = sum(abs(x - offset_x) for x, _ in still) / len(still)
    mean_dev_y = sum(abs(y - offset_y) for _, y in still) / len(still)
    std_x = math.sqrt(sum((x - offset_x) ** 2 for x, _ in still) / len(still))
    std_y = math.sqrt(sum((y - offset_y) ** 2 for _, y in still) / len(still))
    deadzone = min(2.5, round(max(mean_dev_x + std_x, mean_dev_y + std_y), 2))

    def net_sum(key: str) -> tuple[float, float]:
        pts = stage_samples.get(key, [])
        thresh = max(1.0, deadzone)
        sx = 0.0
        sy = 0.0
        for x, y in pts:
            dx_c = x - offset_x
            dy_c = y - offset_y
            if abs(dx_c) > thresh:
                sx += dx_c
            if abs(dy_c) > thresh:
                sy += dy_c
        return sx, sy

    rx_dx, rx_dy = net_sum("right")
    lx_dx, lx_dy = net_sum("left")
    ux_dx, ux_dy = net_sum("up")
    dx_dx, dx_dy = net_sum("down")

    horiz_dx = rx_dx - lx_dx
    horiz_dy = rx_dy - lx_dy
    if abs(horiz_dx) >= abs(horiz_dy):
        x_axis = 0
        x_sign = 1 if horiz_dx >= 0 else -1
    else:
        x_axis = 1
        x_sign = 1 if horiz_dy >= 0 else -1

    vert_dx = dx_dx - ux_dx
    vert_dy = dx_dy - ux_dy
    other_axis = 1 - x_axis
    vert_vals = (vert_dx, vert_dy)
    if abs(vert_vals[other_axis]) > 5.0 or abs(vert_vals[other_axis]) >= abs(vert_vals[x_axis]) * 0.5:
        y_axis = other_axis
    else:
        y_axis = 0 if abs(vert_dx) >= abs(vert_dy) else 1
    y_sign = 1 if vert_vals[y_axis] >= 0 else -1

    return {
        "offset_x": round(offset_x, 3),
        "offset_y": round(offset_y, 3),
        "deadzone": deadzone,
        "x_axis": x_axis,
        "x_sign": x_sign,
        "y_axis": y_axis,
        "y_sign": y_sign,
    }


BALLOON_ORDER = ("up", "down", "left", "right")
BALLOON_META = {
    "up": ("UP", (0.95, 0.36, 0.42)),
    "down": ("DOWN", (0.30, 0.72, 0.96)),
    "left": ("LEFT", (0.98, 0.72, 0.25)),
    "right": ("RIGHT", (0.34, 0.85, 0.56)),
}


class BalloonCalibrationWindow(Adw.Window):
    """Full-screen-style interactive Balloon Pop calibration arena."""

    def __init__(self, parent: Adw.ApplicationWindow, speed: float, on_done) -> None:
        super().__init__(transient_for=parent, modal=True, title="Balloon Calibration")
        self.set_default_size(780, 560)
        self.speed = max(1.0, speed)
        self.on_done = on_done

        self.lock = threading.RLock()
        self.closed = False
        self.stage = "still"  # "still" -> "up" -> "down" -> "left" -> "right" -> "done"
        self.still_start = time.monotonic()
        self.still_duration = 2.5
        self.still_samples: list[tuple[int, int]] = []

        self.offset_x = 0.0
        self.offset_y = 0.0
        self.deadzone = 0.8

        self.x_axis: int | None = None
        self.x_sign: int = 1
        self.y_axis: int | None = None
        self.y_sign: int = 1

        # Crosshair offset from center (-1.0..1.0 normalized, scaled to arena)
        self.cursor_x = 0.0
        self.cursor_y = 0.0
        self.raw_travel_dx = 0.0
        self.raw_travel_dy = 0.0
        self.stage_sums: dict[str, list[float]] = {k: [0.0, 0.0] for k in BALLOON_ORDER}
        self.prev_right = 0

        self.popped: set[str] = set()
        self.pop_bursts: list[tuple[str, float]] = []
        self.hint_text = "Hold your Air Mouse STILL for 2.5s..."

        toolbar_view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        cancel_btn = Gtk.Button(label="Cancel")
        cancel_btn.connect("clicked", lambda _b: self.close())
        header.pack_start(cancel_btn)
        toolbar_view.add_top_bar(header)

        self.canvas = Gtk.DrawingArea()
        self.canvas.set_hexpand(True)
        self.canvas.set_vexpand(True)
        self.canvas.set_draw_func(self._on_draw)
        toolbar_view.set_content(self.canvas)
        self.set_content(toolbar_view)

        self.connect("close-request", self._on_close)
        GLib.timeout_add(33, self._on_tick)

    def _on_close(self, _win) -> bool:
        with self.lock:
            self.closed = True
        return False

    def _balloon_pos(self, key: str, w: float, h: float) -> tuple[float, float]:
        cx, cy = w / 2.0, h / 2.0 + 18.0
        dx = min(230.0, w * 0.30)
        dy = min(155.0, h * 0.29)
        if key == "up":
            return cx, cy - dy
        if key == "down":
            return cx, cy + dy
        if key == "left":
            return cx - dx, cy
        return cx + dx, cy

    def feed_packet(self, dx: int, dy: int, clicked: int) -> None:
        click_edge = (clicked == 1 and self.prev_right == 0)
        self.prev_right = clicked

        with self.lock:
            if self.closed or self.stage == "done":
                return

            if self.stage == "still":
                self.still_samples.append((dx, dy))
                return

            adj_dx = dx - self.offset_x
            adj_dy = dy - self.offset_y
            if abs(adj_dx) <= self.deadzone:
                adj_dx = 0.0
            if abs(adj_dy) <= self.deadzone:
                adj_dy = 0.0

            self.raw_travel_dx += adj_dx
            self.raw_travel_dy += adj_dy
            if self.stage in self.stage_sums:
                self.stage_sums[self.stage][0] += adj_dx
                self.stage_sums[self.stage][1] += adj_dy

            # Dynamically steer along the strongest movement axis without premature locking
            raw = (adj_dx, adj_dy)
            arena_speed = 1.6
            if self.stage in ("up", "down"):
                self.cursor_x = 0.0
                if abs(self.raw_travel_dy) >= abs(self.raw_travel_dx):
                    dyn_axis = 1
                    dyn_net = self.raw_travel_dy
                else:
                    dyn_axis = 0
                    dyn_net = self.raw_travel_dx
                if abs(dyn_net) > 3.0:
                    dyn_sign = (-1 if dyn_net >= 0 else 1) if self.stage == "up" else (1 if dyn_net >= 0 else -1)
                    self.cursor_y += raw[dyn_axis] * dyn_sign * arena_speed
            elif self.stage in ("left", "right"):
                self.cursor_y = 0.0
                if abs(self.raw_travel_dx) >= abs(self.raw_travel_dy):
                    dyn_axis = 0
                    dyn_net = self.raw_travel_dx
                else:
                    dyn_axis = 1
                    dyn_net = self.raw_travel_dy
                if abs(dyn_net) > 3.0:
                    dyn_sign = (-1 if dyn_net >= 0 else 1) if self.stage == "left" else (1 if dyn_net >= 0 else -1)
                    self.cursor_x += raw[dyn_axis] * dyn_sign * arena_speed

            # Clamp crosshair inside arena
            w = max(400.0, float(self.canvas.get_width() or 780))
            h = max(300.0, float(self.canvas.get_height() or 520))
            self.cursor_x = max(-w * 0.44, min(w * 0.44, self.cursor_x))
            self.cursor_y = max(-h * 0.40, min(h * 0.40, self.cursor_y))

            if click_edge:
                self._try_pop_balloon(w, h)

    def _try_pop_balloon(self, w: float, h: float) -> None:
        if self.stage not in BALLOON_META:
            return
        bx, by = self._balloon_pos(self.stage, w, h)
        cx, cy = w / 2.0 + self.cursor_x, h / 2.0 + 18.0 + self.cursor_y
        dist = math.hypot(cx - bx, cy - by)

        moved_enough = (
            (self.stage == "up" and self.cursor_y < -45)
            or (self.stage == "down" and self.cursor_y > 45)
            or (self.stage == "left" and self.cursor_x < -55)
            or (self.stage == "right" and self.cursor_x > 55)
        )

        if dist <= 82.0 or moved_enough:
            popped_key = self.stage
            self.popped.add(popped_key)
            self.pop_bursts.append((popped_key, time.monotonic()))

            idx = BALLOON_ORDER.index(popped_key)
            if idx + 1 < len(BALLOON_ORDER):
                self.stage = BALLOON_ORDER[idx + 1]
                self.cursor_x = 0.0
                self.cursor_y = 0.0
                self.raw_travel_dx = 0.0
                self.raw_travel_dy = 0.0
                label = BALLOON_META[self.stage][0]
                self.hint_text = f"Move {label} to the glowing balloon and CLICK to pop!"
            else:
                self.stage = "done"
                self.hint_text = "All balloons popped! Calibration saved."
                # Compute final axes from full UP/DOWN and LEFT/RIGHT vectors
                vert_dx = self.stage_sums["down"][0] - self.stage_sums["up"][0]
                vert_dy = self.stage_sums["down"][1] - self.stage_sums["up"][1]
                if abs(vert_dy) >= abs(vert_dx):
                    y_axis = 1
                    y_sign = 1 if vert_dy >= 0 else -1
                else:
                    y_axis = 0
                    y_sign = 1 if vert_dx >= 0 else -1

                x_axis = 1 - y_axis
                horiz_vec = (
                    self.stage_sums["right"][0] - self.stage_sums["left"][0],
                    self.stage_sums["right"][1] - self.stage_sums["left"][1],
                )
                x_sign = 1 if horiz_vec[x_axis] >= 0 else -1

                result = {
                    "offset_x": round(self.offset_x, 3),
                    "offset_y": round(self.offset_y, 3),
                    "deadzone": self.deadzone,
                    "x_axis": x_axis,
                    "x_sign": x_sign,
                    "y_axis": y_axis,
                    "y_sign": y_sign,
                }
                GLib.timeout_add(650, self._finish_and_close, result)
        else:
            label = BALLOON_META[self.stage][0]
            self.hint_text = f"Aim closer to the {label} balloon, then CLICK!"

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
                elapsed = time.monotonic() - self.still_start
                rem = max(0.0, self.still_duration - elapsed)
                if elapsed >= self.still_duration:
                    if self.still_samples:
                        self.offset_x, self.offset_y, self.deadzone = compute_resting_stats(self.still_samples)
                        self.stage = BALLOON_ORDER[0]
                        self.cursor_x = 0.0
                        self.cursor_y = 0.0
                        self.raw_travel_dx = 0.0
                        self.raw_travel_dy = 0.0
                        self.hint_text = f"Move {BALLOON_META[self.stage][0]} to the glowing balloon and CLICK to pop!"
                    else:
                        self.still_start = time.monotonic()
                        self.hint_text = "No packets yet — make sure Air Mouse is on..."
                else:
                    self.hint_text = f"Hold Air Mouse STILL... {rem:.1f}s ({len(self.still_samples)} samples)"

        self.canvas.queue_draw()
        return True

    def _on_draw(self, _area, cr: cairo.Context, width: int, height: int) -> None:
        # Arena background (deep forest matching app logo)
        cr.set_source_rgb(0.095, 0.133, 0.114)
        cr.rectangle(0, 0, width, height)
        cr.fill()

        now = time.monotonic()
        cx, cy = width / 2.0, height / 2.0 + 18.0

        # Subtle center axes
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.08)
        cr.set_line_width(1.5)
        cr.set_dash([6.0, 6.0])
        cr.move_to(cx, 54)
        cr.line_to(cx, height - 20)
        cr.move_to(30, cy)
        cr.line_to(width - 30, cy)
        cr.stroke()
        cr.set_dash([])

        # Draw 4 balloons
        for key in BALLOON_ORDER:
            bx, by = self._balloon_pos(key, width, height)
            label, (r, g, b) = BALLOON_META[key]

            if key in self.popped:
                # Popped ring
                cr.set_source_rgba(r, g, b, 0.22)
                cr.set_line_width(2.0)
                cr.arc(bx, by, 44, 0, 2 * math.pi)
                cr.stroke()
                continue

            is_active = (self.stage == key)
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
            alpha = 0.95 if is_active else 0.30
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
        for key, t0 in self.pop_bursts:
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
        if self.stage != "still":
            px = cx + self.cursor_x
            py = cy + self.cursor_y
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.95)
            cr.set_line_width(2.5)
            cr.arc(px, py, 14, 0, 2 * math.pi)
            cr.stroke()
            cr.set_source_rgba(0.95, 0.72, 0.19, 1.0)
            cr.arc(px, py, 5, 0, 2 * math.pi)
            cr.fill()

        # Top instruction banner
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(16.0)
        cr.set_source_rgba(0.95, 0.96, 0.98, 1.0)
        ext = cr.text_extents(self.hint_text)
        cr.move_to((width - ext.width) / 2.0, 34.0)
        cr.show_text(self.hint_text)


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


def send_wifi_config_serial(
    port: str, ssid: str, pwd: str, pc_ip: str, static_ip: str, udp_port: str
) -> tuple[bool, str]:
    """Push SET_WIFI credentials directly to an ESP8266 connected over USB Serial."""
    fd = -1
    try:
        fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        attrs = termios.tcgetattr(fd)
        attrs[0] = 0
        attrs[1] = 0
        attrs[2] = (termios.CS8 | termios.CREAD | termios.CLOCAL) & ~termios.HUPCL
        attrs[3] = 0
        attrs[4] = termios.B115200
        attrs[5] = termios.B115200
        attrs[6][termios.VMIN] = 0
        attrs[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        termios.tcflush(fd, termios.TCIFLUSH)

        cmd = f"SET_WIFI:{ssid}|{pwd}|{pc_ip}|{static_ip}|{udp_port}\n".encode("utf-8")
        os.write(fd, cmd)

        buf = bytearray()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            r, _, _ = select.select([fd], [], [], 0.15)
            if not r:
                continue
            try:
                chunk = os.read(fd, 512)
            except BlockingIOError:
                continue
            if chunk:
                buf.extend(chunk)
                text = buf.decode(errors="ignore")
                if "WIFI_CFG_SAVED" in text:
                    return True, f"Wi-Fi saved to NodeMCU ({port})!"
        return True, f"Sent Wi-Fi config to {port}. Reconnecting..."
    except OSError as exc:
        return False, f"USB write failed: {exc}"
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


class WifiSetupWindow(Adw.Window):
    """Production Wi-Fi setup wizard: provision ESP8266 over USB or open Web Flasher."""

    def __init__(self, parent: Adw.ApplicationWindow, on_complete=None) -> None:
        super().__init__(transient_for=parent, modal=True, title="Wi-Fi Setup")
        self.set_default_size(440, 540)
        self.set_resizable(False)
        self.on_complete = on_complete

        pc_ip = detect_local_ip()
        parts = pc_ip.split(".")
        prefix = ".".join(parts[:3]) if len(parts) == 4 else "192.168.1"

        toolbar_view = Adw.ToolbarView()
        toolbar_view.add_top_bar(Adw.HeaderBar())

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        content.set_margin_top(14)
        content.set_margin_bottom(14)
        content.set_margin_start(16)
        content.set_margin_end(16)

        group = Adw.PreferencesGroup(
            title="ESP8266 Wi-Fi Setup",
            description="Flash firmware via the Web Flasher or save Wi-Fi directly to your NodeMCU over USB.",
        )

        self.ssid_row = Adw.EntryRow(title="Wi-Fi SSID (2.4 GHz)")
        self.pass_row = Adw.PasswordEntryRow(title="Wi-Fi Password")
        self.pc_ip_row = Adw.EntryRow(title="PC IP Address (Detected)")
        self.pc_ip_row.set_text(pc_ip)
        self.static_ip_row = Adw.EntryRow(title="ESP8266 Static IP")
        self.static_ip_row.set_text(f"{prefix}.29")
        self.port_row = Adw.EntryRow(title="UDP Port")
        self.port_row.set_text(str(DEFAULT_PORT))

        for row in (
            self.ssid_row,
            self.pass_row,
            self.pc_ip_row,
            self.static_ip_row,
            self.port_row,
        ):
            group.add(row)
        content.append(group)

        self.status_label = Gtk.Label(
            label="Use Web Flasher for first-time setup, or save Wi-Fi via USB.",
            wrap=True,
            justify=Gtk.Justification.CENTER,
        )
        self.status_label.add_css_class("dim-label")
        content.append(self.status_label)

        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        btn_box.set_homogeneous(True)

        self.save_usb_btn = Gtk.Button(label="Save Wi-Fi (USB)")
        self.save_usb_btn.connect("clicked", self._on_save_usb_clicked)

        flasher_btn = Gtk.Button(label="Open Web Flasher")
        flasher_btn.connect("clicked", lambda _b: open_url(self, WEB_FLASHER_URL))

        btn_box.append(self.save_usb_btn)
        btn_box.append(flasher_btn)
        content.append(btn_box)

        done_btn = Gtk.Button(label="Continue in Wi-Fi Mode")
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
        if self.on_complete is not None:
            self.on_complete()
        self.close()

    def _on_save_usb_clicked(self, _btn: Gtk.Button) -> None:
        ssid = self.ssid_row.get_text().strip()
        pwd = self.pass_row.get_text()
        pc_ip = self.pc_ip_row.get_text().strip() or detect_local_ip()
        static_ip = self.static_ip_row.get_text().strip() or "192.168.1.29"
        udp_port = self.port_row.get_text().strip() or str(DEFAULT_PORT)

        if not ssid:
            self.status_label.set_text("Please enter your 2.4 GHz Wi-Fi SSID first.")
            return

        port = find_serial_port()
        if not port:
            self.status_label.set_text(
                "No USB device found. Connect NodeMCU via USB or click Open Web Flasher."
            )
            return

        self.save_usb_btn.set_sensitive(False)
        self.status_label.set_text(f"Sending Wi-Fi config to {port}...")

        def worker() -> None:
            ok, msg = send_wifi_config_serial(port, ssid, pwd, pc_ip, static_ip, udp_port)
            GLib.idle_add(self._on_usb_save_done, ok, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _on_usb_save_done(self, _ok: bool, msg: str) -> bool:
        self.save_usb_btn.set_sensitive(True)
        self.status_label.set_text(msg)
        return False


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

        self.cal_window: BalloonCalibrationWindow | None = None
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
        self.invert_x_check.set_active(self.config["x_sign"] < 0)
        self.invert_x_check.connect("toggled", self._on_invert_toggled)

        self.invert_y_check = Gtk.CheckButton(label="Invert Up / Down")
        self.invert_y_check.set_active(self.config["y_sign"] < 0)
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
            ax_names = ("dx", "dy")
            xs = "+" if self.config["x_sign"] > 0 else "-"
            ys = "+" if self.config["y_sign"] > 0 else "-"
            return (
                f"Offset: ({self.config['offset_x']}, {self.config['offset_y']}) | "
                f"Deadzone: {self.config['deadzone']} | "
                f"X={xs}{ax_names[self.config['x_axis']]}, Y={ys}{ax_names[self.config['y_axis']]}"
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
            self.config["x_sign"] = -1 if self.invert_x_check.get_active() else 1
            self.config["y_sign"] = -1 if self.invert_y_check.get_active() else 1
            save_config(self.config)
        self.cal_row.set_subtitle(self._format_cal_subtitle())

    def _sync_invert_checks(self) -> None:
        self._syncing_invert = True
        try:
            with self.lock:
                self.invert_x_check.set_active(self.config["x_sign"] < 0)
                self.invert_y_check.set_active(self.config["y_sign"] < 0)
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

        if already_running and self.sock is not None:
            drain_udp_socket(self.sock)

        win = BalloonCalibrationWindow(self, speed, self._on_balloon_calibration_done)
        self.cal_window = win
        win.connect("close-request", self._on_cal_window_closed)
        win.present()

        if not already_running:
            threading.Thread(target=self._calibrate_standalone_loop, daemon=True).start()

    def _on_cal_window_closed(self, _win) -> bool:
        self.cal_window = None
        return False

    def _on_balloon_calibration_done(self, result: dict) -> None:
        with self.lock:
            self.config.update(result)
            save_config(self.config)
        self._sync_invert_checks()
        self.cal_row.set_subtitle(self._format_cal_subtitle())

    def _calibrate_standalone_loop(self) -> None:
        mode = self.config["mode"]
        sock = None
        reader = None
        try:
            if mode == "usb":
                dev = find_serial_port()
                if not dev:
                    GLib.idle_add(self._set_cal_error, "No USB serial device found (/dev/ttyUSB* or /dev/ttyACM*)")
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
            GLib.idle_add(self._set_cal_error, f"Connection error: {exc}")
            return

        try:
            while self.cal_window is not None and not self.cal_window.closed:
                if reader is not None:
                    pkt = reader.read_packet(timeout=0.15)
                    if pkt is None:
                        continue
                    dx, dy, left, right = pkt
                else:
                    try:
                        data, addr = sock.recvfrom(1024)
                    except socket.timeout:
                        continue
                    with self.lock:
                        allowed = self.config.get("allowed_ip", "")
                    if allowed and addr[0] != allowed:
                        continue
                    try:
                        dx, dy, left, right = map(int, data.decode().strip().split(","))
                    except ValueError:
                        continue
                win = self.cal_window
                if win is not None:
                    win.feed_packet(dx, dy, 1 if (left or right) else 0)
        finally:
            if sock is not None:
                sock.close()
            if reader is not None:
                reader.close()

    def _set_cal_error(self, msg: str) -> bool:
        win = self.cal_window
        if win is not None:
            win.hint_text = msg
        return False

    def _on_rezero_clicked(self, _btn: Gtk.Button) -> None:
        self.rezero_button.set_sensitive(False)
        self.cal_row.set_subtitle("Hold Air Mouse still... re-zeroing drift (1.5s)")
        threading.Thread(target=self._rezero_worker, daemon=True).start()

    def _rezero_worker(self) -> None:
        samples: list[tuple[int, int]] = []
        end_t = time.monotonic() + 1.5
        if self.running:
            with self.lock:
                self._rezero_samples = samples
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
                        pkt = reader.read_packet(timeout=0.15)
                        if pkt is not None:
                            samples.append((pkt[0], pkt[1]))
                    else:
                        try:
                            data, _ = sock.recvfrom(1024)
                        except socket.timeout:
                            continue
                        try:
                            dx, dy, _, _ = map(int, data.decode().strip().split(","))
                            samples.append((dx, dy))
                        except ValueError:
                            continue
            except OSError:
                pass
            finally:
                if sock is not None:
                    sock.close()
                if reader is not None:
                    reader.close()

        GLib.idle_add(self._finish_rezero, samples)

    def _finish_rezero(self, samples: list[tuple[int, int]]) -> bool:
        self.rezero_button.set_sensitive(True)
        if samples:
            ox, oy, dz = compute_resting_stats(samples)
            with self.lock:
                self.config["offset_x"] = ox
                self.config["offset_y"] = oy
                self.config["deadzone"] = dz
                save_config(self.config)
            self.cal_row.set_subtitle(self._format_cal_subtitle())
        else:
            self.cal_row.set_subtitle("No packets received — check Wi-Fi")
        return False

    def _on_reset_clicked(self, _btn: Gtk.Button) -> None:
        with self.lock:
            speed = self.config["speed"]
            smoothing = self.config["smoothing"]
            self.config = default_config()
            self.config["speed"] = speed
            self.config["smoothing"] = smoothing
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
        accum_x = 0.0
        accum_y = 0.0
        filter_x = OneEuroFilter()
        filter_y = OneEuroFilter()

        while self.stop_event is not None and not self.stop_event.is_set():
            if self.serial_reader is not None:
                try:
                    pkt = self.serial_reader.read_packet(timeout=0.05)
                except OSError:
                    GLib.idle_add(self._on_usb_disconnected)
                    break
                if pkt is None:
                    continue
                dx, dy, left, right = pkt
                source_label = self.serial_reader.port
            elif self.sock is not None:
                with self.lock:
                    allowed = self.config.get("allowed_ip", "")
                try:
                    burst = recv_udp_burst(self.sock, allowed, prev_left, prev_right)
                except socket.timeout:
                    filter_x.reset()
                    filter_y.reset()
                    accum_x = 0.0
                    accum_y = 0.0
                    continue
                except OSError:
                    break
                if burst is None:
                    continue
                dx, dy, left, right, source_label = burst
            else:
                break

            now = time.monotonic()
            cal_win = self.cal_window
            if cal_win is not None and not cal_win.closed:
                cal_win.feed_packet(dx, dy, 1 if (left or right) else 0)
                continue

            if getattr(self, "_rezero_active", False):
                with self.lock:
                    if getattr(self, "_rezero_active", False):
                        self._rezero_samples.append((dx, dy))
                        continue

            with self.lock:
                offset_x = self.config["offset_x"]
                offset_y = self.config["offset_y"]
                deadzone = self.config["deadzone"]
                speed = self.config["speed"]
                smoothing = self.config["smoothing"]
                x_axis = self.config["x_axis"]
                x_sign = self.config["x_sign"]
                y_axis = self.config["y_axis"]
                y_sign = self.config["y_sign"]

            raw = (dx - offset_x, dy - offset_y)
            adj_x = raw[x_axis] * x_sign
            adj_y = raw[y_axis] * y_sign

            if abs(adj_x) <= deadzone:
                adj_x = 0.0
            if abs(adj_y) <= deadzone:
                adj_y = 0.0

            if smoothing > 0.01:
                # Map smoothing 0.0..0.8 -> min_cutoff 3.0..0.25 Hz, beta 0.06..0.004
                ratio = min(1.0, smoothing / 0.8)
                min_cutoff = 3.0 - 2.75 * ratio
                beta = 0.06 - 0.056 * ratio
                smooth_x = filter_x.filter(adj_x, now, min_cutoff, beta)
                smooth_y = filter_y.filter(adj_y, now, min_cutoff, beta)
            else:
                smooth_x = adj_x
                smooth_y = adj_y

            accum_x += smooth_x * speed
            accum_y += smooth_y * speed

            move_x = int(accum_x)
            move_y = int(accum_y)
            accum_x -= move_x
            accum_y -= move_y

            btn_changed = (left != prev_left) or (right != prev_right)

            if self.mouse is not None:
                if move_x != 0 or move_y != 0:
                    self.mouse.move(move_x, move_y)

                if left != prev_left:
                    self.mouse.set_button(BTN_LEFT, left == 1)
                    prev_left = left

                if right != prev_right:
                    self.mouse.set_button(BTN_RIGHT, right == 1)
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
                    f"Connected: {source_label}  |  dx={dx}, dy={dy}{btn_str}",
                )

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
