<div align="center">

# 🖱️ Air Mouse (ESP8266 + MPU-6050)

**Low-latency wireless Air Mouse powered by an ESP8266 NodeMCU & MPU-6050 gyroscope, paired with a native Linux GTK4 / Libadwaita receiver, `/dev/uinput` virtual mouse driver, One Euro Filter tremor stabilization, and interactive Balloon Pop Calibration.**

[![CI](https://github.com/dhyandevp/air-mouse/actions/workflows/ci.yml/badge.svg)](https://github.com/dhyandevp/air-mouse/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![ESP8266](https://img.shields.io/badge/Hardware-ESP8266%20%2B%20MPU6050-orange.svg)](#hardware-wiring)
[![Linux](https://img.shields.io/badge/OS-Linux%20Wayland%20%26%20X11-informational.svg)](#2-pc-receiver-linux)
[![GTK4](https://img.shields.io/badge/UI-GTK4%20%2F%20Libadwaita-4A86CF.svg)](#features)

</div>

---

## 🎥 Demo

<div align="center">
  <img src="docs/media/demo.gif" alt="Air Mouse Live Demo" width="300" />
  <br />
  <sub><a href="docs/media/demo.mp4">Watch full 720p demo video (docs/media/demo.mp4)</a></sub>
</div>

---

## 📸 Hardware & Calibration

| Breadboard Wiring | In-Hand Grip | Click-Ready Grip |
| :---: | :---: | :---: |
| <img src="docs/media/hardware-wiring.jpg" alt="NodeMCU ESP8266 and MPU-6050 breadboard wiring" width="260" /> | <img src="docs/media/in-hand.jpg" alt="Air Mouse prototype held in hand" width="260" /> | <img src="docs/media/click-grip.jpg" alt="Thumb positioned on onboard FLASH button" width="260" /> |

### Interactive Balloon Pop Calibration
<div align="center">
  <img src="docs/media/balloon-calibration.png" alt="Balloon Pop Calibration Screen" width="600" />
  <br />
  <sub>Hold still for 2.5s to measure resting drift & deadzone, then move toward each glowing balloon (UP, DOWN, LEFT, RIGHT) and click to pop it — automatically mapping your sensor axes and orientation.</sub>
</div>

---

## ✨ Features

- **Dual-Layer Tremor Stabilization**:
  - **Hardware**: MPU-6050 internal 20 Hz Digital Low-Pass Filter (`0x1A = 0x04`) strips high-frequency sensor noise on-chip.
  - **Software**: Adaptive **One Euro Filter** in `air_mouse.py` absorbs 8–12 Hz hand tremor during slow aiming while keeping fast sweeps lag-free.
- **Anti-Slip Click Freeze**:
  - Locks cursor movement at **0 ms** the instant the button pin goes `LOW` and holds for **100 ms** after release so pushing or lifting your finger never nudges the cursor off target.
- **Low-Latency Wi-Fi UDP (125 Hz)**:
  - `WiFi.setSleepMode(WIFI_NONE_SLEEP)` eliminates ESP8266 modem-sleep packet jitter, with static IP support.
- **Native Wayland & X11 Support**:
  - Injects cursor & click events directly via Linux `/dev/uinput` — no XWayland Remote Desktop permission prompts.
- **Native GTK4 / Libadwaita App**:
  - **Start / Stop** receiver controls, live **Speed** & **Jitter Smoothing** sliders, **Re-Zero Drift (1.5s)** button, **Invert** toggles, and **Start on Boot** (`~/.config/autostart`).

---

## 🔌 Connection Modes: Wi-Fi vs USB Serial (Security & Comparison)

Is opening UDP port `4210` safe? **Yes on a trusted home LAN** — the port only listens for `dx,dy,left,right` integers while **Start Air Mouse** is active (closed immediately on **Stop**) and is not exposed to the internet unless you port-forward it on your router. On public/untrusted Wi-Fi, use **USB Serial** instead (zero open network ports).

| Feature | Wi-Fi Mode (UDP `:4210`) | USB Serial Mode (`115200` baud) |
| :--- | :--- | :--- |
| **Network Port Open?** | Yes (`UDP 4210` only while running) | **No (zero open ports)** |
| **Safe on Public Wi-Fi?** | Local LAN recommended | **100% safe everywhere** |
| **Freedom of Movement** | Full wireless range | Tethered via USB cable |
| **Setup Required** | `secrets.h` Wi-Fi + PC IP | **Plug & Play** (`/dev/ttyUSB*` / `/dev/ttyACM*`) |
| **Works Offline?** | Needs router / hotspot | **Yes** |
| **Hardware Support** | Same ESP8266 firmware | Same ESP8266 firmware |

---

## 🧭 Architecture

```mermaid
flowchart LR
    A["MPU-6050 Gyro\n(20 Hz Hardware DLPF)"] -->|I2C D1/D2| B["ESP8266 NodeMCU\n(125 Hz + Tap/Hold + Freeze)"]
    B -->|Wi-Fi UDP :4210| C["air_mouse.py\n(GTK4 + One Euro Filter)"]
    B -->|USB Serial 115200| C
    C -->|/dev/uinput| D["Linux Wayland / X11\nVirtual Mouse"]
```

---

## 🔌 Hardware Wiring

| MPU-6050 Pin | NodeMCU (ESP8266) Pin | Purpose |
| :--- | :--- | :--- |
| `VCC` | `3.3V` | Power |
| `GND` | `GND` | Ground |
| `SCL` | `D1` (GPIO 5) | I2C Clock |
| `SDA` | `D2` (GPIO 4) | I2C Data |

> Uses the onboard **FLASH** button (`D3` / GPIO 0) for all mouse clicks — no external button required.

---

## 🕹️ Button Controls

| Action | Mouse Output | Details |
| :--- | :--- | :--- |
| **1 Click** (single tap) | **Left Click** | `65 ms` pulse after `150 ms` tap window |
| **1 Click & Hold** (`≥ 220 ms`) | **Left Click & Hold** | Unlocks movement for dragging/selecting |
| **2 Clicks** (double tap) | **Double Left Click** | Two clean `50 ms` pulses `50 ms` apart |
| **3 Clicks** (triple tap) | **Right Click** | Context menu click without stray left clicks |
| **3 Clicks & Hold** | **Right Click & Hold** | Right-drag until released |

---

## 🚀 Quick Start

### 1. ESP8266 Firmware

1. Copy the example config header and add your local Wi-Fi & PC IP:
   ```bash
   cp air_mouse/secrets.example.h air_mouse/secrets.h
   ```
2. Edit `air_mouse/secrets.h` (`WIFI_SSID`, `WIFI_PASS`, `PC_IP`, `STATIC_IP`).
3. Compile and flash using `arduino-cli` (or Arduino IDE):
   ```bash
   arduino-cli compile --fqbn esp8266:esp8266:nodemcuv2 air_mouse
   arduino-cli upload -p /dev/ttyUSB0 --fqbn esp8266:esp8266:nodemcuv2 air_mouse
   ```

### 2. PC Receiver (Linux Flatpak — Recommended for All Distros)

Install the pre-built Flatpak bundle directly (requires `org.gnome.Platform//50`):

```bash
flatpak install --user dev.dhyandev.AirMouse.flatpak
flatpak run dev.dhyandev.AirMouse
```

Or build the `.flatpak` bundle yourself from source:

```bash
./flatpak/build-flatpak.sh
```

<details>
<summary>Alternative: Run directly with Python 3 (no Flatpak)</summary>

Ensure your user has access to `/dev/uinput` (`input` group) and `/dev/ttyUSB0` (`dialout` group), with PyGObject (`Gtk 4.0`, `Adw 1`, `pycairo`) installed:

```bash
python3 air_mouse.py
```

</details>

1. Open **Air Mouse**, choose **Wi-Fi (UDP :4210)** or **USB Serial (115200)**, and click **Start Air Mouse**.
2. Click **Calibrate (Pop Balloons)** to zero drift and map directions.
3. Tune **Speed Multiplier** (recommended `3.00x`) and **Jitter Smoothing** (recommended `5%` with the hardware DLPF enabled).

---

## 📄 License

This project is licensed under the [MIT License](LICENSE).
