# Air Mouse (ESP8266 + MPU-6050)

A low-latency wireless Air Mouse using an **ESP8266 (NodeMCU)** + **MPU-6050** gyroscope sending UDP packets to a native **Linux GTK4 / Libadwaita** receiver (`air_mouse.py`) with `/dev/uinput` virtual mouse injection, **One Euro Filter** tremor stabilization, and an interactive **Balloon Pop Calibration** screen.

## Features

- **Hardware + Software Stabilization**:
  - MPU-6050 hardware 20 Hz Digital Low-Pass Filter (`0x1A = 0x04`)
  - Adaptive **One Euro Filter** on the PC receiver (absorbs 8–12 Hz hand tremor at low speeds with zero sweep lag)
- **Single-Button Tap & Hold Controls** (onboard `FLASH` / `D3` button):
  - **1 Click (tap)**: Left Click
  - **1 Click & Hold**: Left Click & Hold (drag)
  - **2 Clicks (double tap)**: Double Left Click
  - **3 Clicks (triple tap)**: Right Click (or **3 Clicks & Hold** for Right Click & Hold)
  - **Anti-slip click freeze**: Freezes cursor movement during click taps so pressing the physical button doesn't push the cursor off target
- **Interactive Balloon Calibration**:
  - Measures resting drift & tremor deadzone, then lets you pop **UP**, **DOWN**, **LEFT**, **RIGHT** balloons to auto-detect axis mapping and direction
- **Native Linux Wayland & X11 Support**:
  - Uses `/dev/uinput` directly (avoids Wayland Remote Desktop permission prompts)
  - Optional **Start on Boot** toggle (`~/.config/autostart`)

## Hardware Wiring (NodeMCU + MPU-6050)

| MPU-6050 | NodeMCU (ESP8266) |
| :--- | :--- |
| VCC | 3.3V |
| GND | GND |
| SCL | D1 (GPIO 5) |
| SDA | D2 (GPIO 4) |

## Setup

### 1. Firmware (ESP8266)

1. Copy the example secrets header and fill in your Wi-Fi and PC IP:
   ```bash
   cp air_mouse/secrets.example.h air_mouse/secrets.h
   ```
2. Edit `air_mouse/secrets.h` with your `WIFI_SSID`, `WIFI_PASS`, `PC_IP`, and `STATIC_IP`.
3. Compile and upload with Arduino IDE or `arduino-cli`:
   ```bash
   arduino-cli compile --fqbn esp8266:esp8266:nodemcuv2 air_mouse
   arduino-cli upload -p /dev/ttyUSB0 --fqbn esp8266:esp8266:nodemcuv2 air_mouse
   ```

### 2. PC Receiver (Linux)

Requires Python 3, PyGObject (`Gtk 4.0`, `Adw 1`), `pycairo`, and read/write access to `/dev/uinput` (e.g., user in the `input` group).

```bash
python3 air_mouse.py
```

- Click **Start Air Mouse** to begin receiving on UDP port `4210`.
- Click **Calibrate (Pop Balloons)** to calibrate zero-drift and axis directions.
- Adjust **Speed Multiplier** and **Jitter Smoothing** live.
