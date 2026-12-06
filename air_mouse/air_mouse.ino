#include <ArduinoOTA.h>
#include <EEPROM.h>
#include <ESP8266WiFi.h>
#include <WiFiUdp.h>
#include <Wire.h>
#include "secrets.h"

#define WIFI_CFG_MAGIC 0x41495231UL

struct WifiConfig {
  uint32_t magic;
  char ssid[64];
  char pass[64];
  char pcIp[32];
  uint16_t udpPort;
  uint8_t staticIp[4];
};

WifiConfig wifiCfg;
bool wifiAnnounced = false;
int udpDxAccum = 0;
int udpDyAccum = 0;
int udpPrevLeft = 0;
int udpPrevRight = 0;
unsigned long lastUdpSendMs = 0;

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
  const int samples = 120;
  for (int i = 0; i < samples; i++) {
    int16_t gx, gy, gz;
    readRawGyro(gx, gy, gz);
    sumX += gx;
    sumY += gy;
    sumZ += gz;
    delay(3);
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

void loadWifiConfig() {
  EEPROM.begin(sizeof(WifiConfig));
  EEPROM.get(0, wifiCfg);
  if (wifiCfg.magic != WIFI_CFG_MAGIC || wifiCfg.ssid[0] == '\0') {
    wifiCfg.magic = WIFI_CFG_MAGIC;
    strncpy(wifiCfg.ssid, WIFI_SSID, sizeof(wifiCfg.ssid) - 1);
    wifiCfg.ssid[sizeof(wifiCfg.ssid) - 1] = '\0';
    strncpy(wifiCfg.pass, WIFI_PASS, sizeof(wifiCfg.pass) - 1);
    wifiCfg.pass[sizeof(wifiCfg.pass) - 1] = '\0';
    strncpy(wifiCfg.pcIp, PC_IP, sizeof(wifiCfg.pcIp) - 1);
    wifiCfg.pcIp[sizeof(wifiCfg.pcIp) - 1] = '\0';
    wifiCfg.udpPort = UDP_PORT;
    IPAddress defIp(STATIC_IP);
    for (int i = 0; i < 4; i++) wifiCfg.staticIp[i] = defIp[i];
  }
}

void connectWifi() {
  if (strcmp(wifiCfg.ssid, "YOUR_WIFI_SSID") == 0 || wifiCfg.ssid[0] == '\0') {
    Serial.println("No Wi-Fi configured yet — running in USB Serial mode.");
    return;
  }

  IPAddress localIP(wifiCfg.staticIp[0], wifiCfg.staticIp[1], wifiCfg.staticIp[2], wifiCfg.staticIp[3]);
  IPAddress gateway(wifiCfg.staticIp[0], wifiCfg.staticIp[1], wifiCfg.staticIp[2], 1);
  IPAddress subnet(SUBNET_MASK);
  IPAddress dns(wifiCfg.staticIp[0], wifiCfg.staticIp[1], wifiCfg.staticIp[2], 1);

  wifiAnnounced = false;
  WiFi.disconnect(true);
  WiFi.mode(WIFI_STA);
  WiFi.config(localIP, gateway, subnet, dns);
  WiFi.begin(wifiCfg.ssid, wifiCfg.pass);
  WiFi.setSleepMode(WIFI_NONE_SLEEP); // Assert after WiFi.begin so SDK never enables modem sleep
  WiFi.setOutputPower(20.5);
  // Non-blocking: Wi-Fi connects in background while USB Serial streams immediately!
}

void checkSerialConfig() {
  if (!Serial.available()) return;
  String line = Serial.readStringUntil('\n');
  line.trim();
  if (!line.startsWith("SET_WIFI:")) return;

  // Format: SET_WIFI:ssid|pass|pc_ip|static_ip|port
  String payload = line.substring(9);
  int p1 = payload.indexOf('|');
  int p2 = payload.indexOf('|', p1 + 1);
  int p3 = payload.indexOf('|', p2 + 1);
  int p4 = payload.indexOf('|', p3 + 1);
  if (p1 < 0 || p2 < 0 || p3 < 0 || p4 < 0) return;

  String sSsid = payload.substring(0, p1);
  String sPass = payload.substring(p1 + 1, p2);
  String sPcIp = payload.substring(p2 + 1, p3);
  String sStatic = payload.substring(p3 + 1, p4);
  int sPort = payload.substring(p4 + 1).toInt();

  wifiCfg.magic = WIFI_CFG_MAGIC;
  strncpy(wifiCfg.ssid, sSsid.c_str(), sizeof(wifiCfg.ssid) - 1);
  wifiCfg.ssid[sizeof(wifiCfg.ssid) - 1] = '\0';
  strncpy(wifiCfg.pass, sPass.c_str(), sizeof(wifiCfg.pass) - 1);
  wifiCfg.pass[sizeof(wifiCfg.pass) - 1] = '\0';
  strncpy(wifiCfg.pcIp, sPcIp.c_str(), sizeof(wifiCfg.pcIp) - 1);
  wifiCfg.pcIp[sizeof(wifiCfg.pcIp) - 1] = '\0';
  wifiCfg.udpPort = (sPort > 0 && sPort <= 65535) ? (uint16_t)sPort : 4210;

  IPAddress parsedIp;
  if (parsedIp.fromString(sStatic)) {
    for (int i = 0; i < 4; i++) wifiCfg.staticIp[i] = parsedIp[i];
  }

  EEPROM.put(0, wifiCfg);
  EEPROM.commit();
  Serial.println("WIFI_CFG_SAVED");
  connectWifi();
}

void setup() {
  Serial.begin(115200);
  Serial.setTimeout(50);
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

  delay(150); // Let DLPF settle before sampling resting bias
  Serial.println("Keep sensor still... calibrating gyro.");
  calibrateGyro();
  Serial.println("Calibration done!");

  loadWifiConfig();
  connectWifi();
  ArduinoOTA.setHostname("air-mouse");
  ArduinoOTA.begin();
}

void loop() {
  checkSerialConfig();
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

  // Dual-mode output: stream 125 Hz over USB Serial, and 62.5 Hz (16ms) coalesced frames
  // over Wi-Fi UDP (plus instant flush on button edges) to avoid AP/LWIP TX queue lag.
  Serial.println(packet);
  if (WiFi.status() == WL_CONNECTED) {
    ArduinoOTA.handle();
    if (!wifiAnnounced) {
      wifiAnnounced = true;
      WiFi.setSleepMode(WIFI_NONE_SLEEP);
      Serial.print("WIFI_CONNECTED_IP:");
      Serial.println(WiFi.localIP());
    }
    udpDxAccum += dx;
    udpDyAccum += dy;
    unsigned long nowMs = millis();
    bool btnEdge = (leftBtn != udpPrevLeft || rightBtn != udpPrevRight);
    if (btnEdge || (nowMs - lastUdpSendMs) >= 16) {
      char udpPacket[32];
      snprintf(udpPacket, sizeof(udpPacket), "%d,%d,%d,%d", udpDxAccum, udpDyAccum, leftBtn, rightBtn);
      udp.beginPacket(wifiCfg.pcIp, wifiCfg.udpPort);
      udp.write(udpPacket);
      udp.endPacket();
      udpDxAccum = 0;
      udpDyAccum = 0;
      udpPrevLeft = leftBtn;
      udpPrevRight = rightBtn;
      lastUdpSendMs = nowMs;
    }
  } else {
    wifiAnnounced = false;
    udpDxAccum = 0;
    udpDyAccum = 0;
  }

  delay(8); // ~125 Hz update rate for lower click & cursor latency
}
