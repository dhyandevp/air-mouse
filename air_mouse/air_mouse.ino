#include <ESP8266WiFi.h>
#include <WiFiUdp.h>
#include <Wire.h>
#include "secrets.h"

// --- Hardware & Tuning ---

const int MPU_ADDR  = 0x68;
const int BTN_FLASH = D3; // GPIO 0 (onboard FLASH button, active LOW)

const float SENSITIVITY = 0.28; // Lower speed for steadier control
const float DEADZONE    = 2.0;  // Stronger deadzone to suppress hand tremors (deg/s)

const unsigned long PRESS_DEBOUNCE_MS   = 8;   // Fast press response
const unsigned long RELEASE_DEBOUNCE_MS = 20;  // Prevents accidental drop during drag/hold
const unsigned long TAP_GAP_MS          = 150; // Fast window to detect second tap
const unsigned long HOLD_MS             = 220; // Hold threshold for right-click & hold
const unsigned long CLICK_PULSE_MS      = 65;  // Reliable click pulse width over UDP
const unsigned long DRAG_UNLOCK_MS      = 120; // Freeze cursor during double-tap; unlock if held to drag
const unsigned long POST_CLICK_FREEZE_MS = 100; // Freeze cursor briefly after release so finger lift doesn't move cursor

WiFiUDP udp;
float gyroXOffset = 0, gyroYOffset = 0, gyroZOffset = 0;

enum BtnState {
  IDLE,
  TAP1_DOWN,
  TAP1_WAIT,
  TAP2_DOWN,
  TAP2_WAIT,
  TAP3_DOWN,
  LEFT_HOLD
};

BtnState btnState = IDLE;
bool rawBtnLast = false;
bool btnPressed = false;
unsigned long lastDebounceTime = 0;
unsigned long stateTime = 0;
unsigned long leftPulseUntil = 0;
unsigned long leftPulse2Start = 0;
unsigned long leftPulse2Until = 0;
unsigned long rightPulseUntil = 0;
unsigned long dragUnlockTime = 0;
unsigned long postFreezeUntil = 0;
bool freezeCursor = false;

void readRawGyro(int16_t &gx, int16_t &gy, int16_t &gz) {
  Wire.beginTransmission(MPU_ADDR);
  Wire.write(0x43); // GYRO_XOUT_H register
  Wire.endTransmission(false);
  Wire.requestFrom(MPU_ADDR, 6, true);

  gx = (Wire.read() << 8) | Wire.read();
  gy = (Wire.read() << 8) | Wire.read();
  gz = (Wire.read() << 8) | Wire.read();
}

void calibrateGyro() {
  long sumX = 0, sumY = 0, sumZ = 0;
  const int samples = 300;
  for (int i = 0; i < samples; i++) {
    int16_t gx, gy, gz;
    readRawGyro(gx, gy, gz);
    sumX += gx;
    sumY += gy;
    sumZ += gz;
    delay(5);
  }
  gyroXOffset = sumX / (float)samples;
  gyroYOffset = sumY / (float)samples;
  gyroZOffset = sumZ / (float)samples;
}

void updateButton(int &leftOut, int &rightOut) {
  unsigned long now = millis();
  bool reading = (digitalRead(BTN_FLASH) == LOW);

  if (reading != rawBtnLast) {
    lastDebounceTime = now;
    rawBtnLast = reading;
  }
  unsigned long reqDebounce = reading ? PRESS_DEBOUNCE_MS : RELEASE_DEBOUNCE_MS;
  if ((now - lastDebounceTime) >= reqDebounce) {
    btnPressed = reading;
  }

  bool leftPulse1 = (now < leftPulseUntil);
  bool leftPulse2 = (now >= leftPulse2Start && now < leftPulse2Until);
  leftOut = (leftPulse1 || leftPulse2) ? 1 : 0;
  rightOut = (now < rightPulseUntil) ? 1 : 0;

  // Freeze immediately on raw press (0ms, before debounce) and during post-click settle
  freezeCursor = leftPulse1 || leftPulse2 || (now < rightPulseUntil) || (now < postFreezeUntil);
  if (reading && btnState != LEFT_HOLD && btnState != TAP3_DOWN) {
    freezeCursor = true;
  }

  switch (btnState) {
    case IDLE:
      if (btnPressed) {
        btnState = TAP1_DOWN;
        stateTime = now;
        freezeCursor = true;
      }
      break;

    case TAP1_DOWN:
      if (!btnPressed) {
        btnState = TAP1_WAIT;
        stateTime = now;
        freezeCursor = true;
      } else if ((now - stateTime) >= HOLD_MS) {
        btnState = LEFT_HOLD;
        leftOut = 1;
      } else {
        freezeCursor = true;
      }
      break;

    case TAP1_WAIT:
      freezeCursor = true;
      if (btnPressed) {
        btnState = TAP2_DOWN;
        stateTime = now;
      } else if ((now - stateTime) >= TAP_GAP_MS) {
        // 1 Click confirmed -> Single Left Click
        leftPulseUntil = now + CLICK_PULSE_MS;
        postFreezeUntil = now + CLICK_PULSE_MS + POST_CLICK_FREEZE_MS;
        leftOut = 1;
        btnState = IDLE;
      }
      break;

    case TAP2_DOWN:
      freezeCursor = true;
      if (!btnPressed) {
        btnState = TAP2_WAIT;
        stateTime = now;
      }
      break;

    case TAP2_WAIT:
      freezeCursor = true;
      if (btnPressed) {
        // 3 Clicks -> Right Click
        btnState = TAP3_DOWN;
        rightPulseUntil = now + CLICK_PULSE_MS;
        dragUnlockTime = now + DRAG_UNLOCK_MS;
        rightOut = 1;
      } else if ((now - stateTime) >= TAP_GAP_MS) {
        // 2 Clicks confirmed -> Double Left Click (two 50ms pulses 50ms apart)
        leftPulseUntil = now + 50;
        leftPulse2Start = now + 100;
        leftPulse2Until = now + 150;
        postFreezeUntil = now + 150 + POST_CLICK_FREEZE_MS;
        leftOut = 1;
        btnState = IDLE;
      }
      break;

    case TAP3_DOWN:
      if (btnPressed) {
        rightOut = 1; // 3 Clicks & Hold -> Right Click held
        if (now < dragUnlockTime) {
          freezeCursor = true;
        }
      } else {
        postFreezeUntil = now + POST_CLICK_FREEZE_MS;
        btnState = IDLE;
      }
      break;

    case LEFT_HOLD:
      if (btnPressed) {
        leftOut = 1; // 1 Click & Hold -> Left Click held (drag)
      } else {
        postFreezeUntil = now + POST_CLICK_FREEZE_MS;
        btnState = IDLE;
      }
      break;
  }
}

void setup() {
  Serial.begin(115200);
  pinMode(BTN_FLASH, INPUT_PULLUP);

  // Initialize MPU-6050
  Wire.begin(D2, D1); // SDA, SCL
  Wire.beginTransmission(MPU_ADDR);
  Wire.write(0x6B); // PWR_MGMT_1
  Wire.write(0);    // Wake up MPU-6050
  Wire.endTransmission(true);

  // Enable hardware Digital Low-Pass Filter (DLPF_CFG = 5 -> 10Hz bandwidth)
  // Strongly attenuates 8-12 Hz hand tremor right on the sensor
  Wire.beginTransmission(MPU_ADDR);
  Wire.write(0x1A); // CONFIG register
  Wire.write(0x05);
  Wire.endTransmission(true);

  delay(300); // Let DLPF settle before sampling resting bias
  Serial.println("Keep sensor still... calibrating gyro.");
  calibrateGyro();
  Serial.println("Calibration done!");

  // Connect to Wi-Fi with static IP
  IPAddress localIP(STATIC_IP);
  IPAddress gateway(GATEWAY_IP);
  IPAddress subnet(SUBNET_MASK);
  IPAddress dns(DNS_IP);

  WiFi.mode(WIFI_STA);
  WiFi.setSleepMode(WIFI_NONE_SLEEP); // Eliminate Wi-Fi modem-sleep packet latency
  WiFi.config(localIP, gateway, subnet, dns);
  WiFi.begin(WIFI_SSID, WIFI_PASS);

  unsigned long wifiStart = millis();
  while (WiFi.status() != WL_CONNECTED && (millis() - wifiStart) < 8000) {
    delay(250);
    Serial.print(".");
  }
  if (WiFi.status() == WL_CONNECTED) {
    Serial.print("\nWi-Fi Connected! IP: ");
    Serial.println(WiFi.localIP());
  } else {
    Serial.println("\nWi-Fi unavailable — running in USB Serial mode.");
  }
}

void loop() {
  int16_t rawX, rawY, rawZ;
  readRawGyro(rawX, rawY, rawZ);

  // Convert to deg/s (default sensitivity = 131 LSB/(deg/s))
  float gx = (rawX - gyroXOffset) / 131.0;
  float gz = (rawZ - gyroZOffset) / 131.0;

  // Apply deadzone
  if (abs(gx) < DEADZONE) gx = 0;
  if (abs(gz) < DEADZONE) gz = 0;

  // Map yaw (Z) to horizontal X, pitch (X) to vertical Y
  int dx = (int)(-gz * SENSITIVITY);
  int dy = (int)(-gx * SENSITIVITY);

  int leftBtn = 0, rightBtn = 0;
  updateButton(leftBtn, rightBtn);

  if (freezeCursor) {
    dx = 0;
    dy = 0;
  }

  char packet[32];
  snprintf(packet, sizeof(packet), "%d,%d,%d,%d", dx, dy, leftBtn, rightBtn);

  // Dual-mode output: always stream over USB Serial (115200) and over Wi-Fi UDP when connected
  Serial.println(packet);
  if (WiFi.status() == WL_CONNECTED) {
    udp.beginPacket(PC_IP, UDP_PORT);
    udp.write(packet);
    udp.endPacket();
  }

  delay(8); // ~125 Hz update rate for lower click & cursor latency
}
