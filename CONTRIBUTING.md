# Contributing to Air Mouse

Contributions, bug reports, and improvements are welcome!

## Project Structure

- `air_mouse/air_mouse.ino` — ESP8266 + MPU-6050 firmware (UDP sender at 125 Hz + tap/hold state machine)
- `air_mouse/secrets.example.h` — Template for local Wi-Fi & IP settings (copy to `secrets.h`)
- `air_mouse.py` — Linux GTK4 / Libadwaita receiver + `/dev/uinput` virtual mouse + One Euro Filter + Balloon Calibration

## Development Setup

1. Copy `air_mouse/secrets.example.h` to `air_mouse/secrets.h` (never commit `secrets.h`).
2. Verify Python syntax:
   ```bash
   python3 -m py_compile air_mouse.py
   ```
3. Verify ESP8266 firmware compilation:
   ```bash
   arduino-cli compile --fqbn esp8266:esp8266:nodemcuv2 air_mouse
   ```
4. Open a Pull Request against `main` with a clear description of your change.
