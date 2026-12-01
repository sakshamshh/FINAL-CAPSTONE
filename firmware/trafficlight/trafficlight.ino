// Traffic light unit - ESP32 driving three lamp relays
//
// Libraries (Library Manager): WebSockets (Markus Sattler), ArduinoJson v7
// Board: "ESP32 Dev Module".  Settings live in config.h; this file needs no edits.
//
// Behaviour
//   NORMAL    runs its own red -> green -> yellow cycle (also the fail-safe)
//   PRIORITY  server says an ambulance is in the zone: YELLOW blinks ENTER_BLINKS times (5), then GREEN is held
//   When priority ends: YELLOW blinks EXIT_BLINKS times (3), then RED, then the normal cycle resumes
//   red/yellow/green/off   HQ override
//   If the server link drops or goes silent for FAILSAFE_MS the light returns to the normal cycle.
//   When an HQ override ends: GREEN -> YELLOW (3 s) -> RED, then the cycle resumes.

#include <WiFi.h>
#include <WiFiMulti.h>
#include <WebSocketsClient.h>
#include <ArduinoJson.h>
#include <ArduinoOTA.h>
#include "config.h"

// priority hand-over blinks (defaults, config.h may override them)
#ifndef ENTER_BLINKS
#define ENTER_BLINKS 5          // yellow blinks before green is held
#endif
#ifndef EXIT_BLINKS
#define EXIT_BLINKS  3          // yellow blinks before red
#endif
#ifndef BLINK_ON_MS
#define BLINK_ON_MS  500UL
#endif
#ifndef BLINK_OFF_MS
#define BLINK_OFF_MS 400UL
#endif

#define FW_KIND     "trafficlight"
#define FW_BASE_URL "https://" SERVER_HOST
#include "fw_update.h"

WiFiMulti wifiMulti;
WebSocketsClient ws;

enum Cmd : uint8_t { CMD_NORMAL, CMD_PRIORITY, CMD_RED, CMD_YELLOW, CMD_GREEN, CMD_OFF };
enum Lamp : uint8_t { L_OFF, L_RED, L_YELLOW, L_GREEN };
enum Phase : uint8_t { PH_RED, PH_GREEN, PH_YELLOW };
enum Seq : uint8_t { SQ_NONE, SQ_ENTER, SQ_EXIT };

// Timing, changed from the HQ page and saved in flash. config.h only holds the first-boot defaults.
struct LampCfg { uint32_t redMs, greenMs, yellowMs, enterBlinks, exitBlinks, blinkOn, blinkOff; };   // types stay above the first function (Arduino auto-prototypes)

LampCfg g_cfg = { RED_MS, GREEN_MS, YELLOW_MS, ENTER_BLINKS, EXIT_BLINKS, BLINK_ON_MS, BLINK_OFF_MS };
volatile uint8_t  g_cmd = CMD_NORMAL;
volatile uint32_t g_cmdAt = 0;      // millis() of the last server message
volatile bool     g_wsUp = false;
volatile uint8_t  g_lamp = L_OFF;
volatile uint8_t  g_effective = CMD_NORMAL;
volatile bool     g_fwBusy = false;
WiFiClientSecure  fwClient;

#define PIN_ON   (RELAY_ACTIVE_LOW ? LOW : HIGH)
#define PIN_OFF  (RELAY_ACTIVE_LOW ? HIGH : LOW)

// ---------- lamps ----------
void setLamp(uint8_t l) {
  digitalWrite(PIN_RED,    l == L_RED    ? PIN_ON : PIN_OFF);
  digitalWrite(PIN_YELLOW, l == L_YELLOW ? PIN_ON : PIN_OFF);
  digitalWrite(PIN_GREEN,  l == L_GREEN  ? PIN_ON : PIN_OFF);
  if (g_lamp != l) {
    static const char* names[] = {"OFF", "RED", "YELLOW", "GREEN"};
    Serial.printf("[lamp] %s\n", names[l]);
  }
  g_lamp = l;
}

const char* lampName(uint8_t l) {
  static const char* n[] = {"off", "red", "yellow", "green"};
  return n[l];
}
const char* cmdName(uint8_t c) {
  static const char* n[] = {"normal", "priority", "red", "yellow", "green", "off"};
  return n[c];
}

// ---------- settings (flash) ----------
// The same limits the server enforces; the unit checks them again so a bad message cannot break the lamps.
static uint32_t clampU(uint32_t v, uint32_t lo, uint32_t hi) { return v < lo ? lo : v > hi ? hi : v; }

void cfgClamp(LampCfg& c) {
  c.redMs = clampU(c.redMs, 1000, 120000);  c.greenMs = clampU(c.greenMs, 1000, 120000);  c.yellowMs = clampU(c.yellowMs, 500, 20000);
  c.enterBlinks = clampU(c.enterBlinks, 0, 20);  c.exitBlinks = clampU(c.exitBlinks, 0, 20);
  c.blinkOn = clampU(c.blinkOn, 100, 3000);  c.blinkOff = clampU(c.blinkOff, 100, 3000);
}

void cfgLoad() {
  Preferences p; p.begin("tl", true);
  LampCfg c = g_cfg;
  c.redMs = p.getUInt("red", c.redMs);  c.greenMs = p.getUInt("green", c.greenMs);  c.yellowMs = p.getUInt("yellow", c.yellowMs);
  c.enterBlinks = p.getUInt("enter", c.enterBlinks);  c.exitBlinks = p.getUInt("exit", c.exitBlinks);
  c.blinkOn = p.getUInt("bon", c.blinkOn);  c.blinkOff = p.getUInt("boff", c.blinkOff);
  p.end();
  cfgClamp(c);
  g_cfg = c;
}

void cfgSave(const LampCfg& c) {
  Preferences p; p.begin("tl", false);
  p.putUInt("red", c.redMs);  p.putUInt("green", c.greenMs);  p.putUInt("yellow", c.yellowMs);
  p.putUInt("enter", c.enterBlinks);  p.putUInt("exit", c.exitBlinks);
  p.putUInt("bon", c.blinkOn);  p.putUInt("boff", c.blinkOff);
  p.end();
}

// Takes the "cfg" object of a server message. Only a change is written to flash.
void cfgApply(JsonObjectConst o) {
  LampCfg c = g_cfg;
  c.redMs = o["red_ms"] | c.redMs;  c.greenMs = o["green_ms"] | c.greenMs;  c.yellowMs = o["yellow_ms"] | c.yellowMs;
  c.enterBlinks = o["enter_blinks"] | c.enterBlinks;  c.exitBlinks = o["exit_blinks"] | c.exitBlinks;
  c.blinkOn = o["blink_on_ms"] | c.blinkOn;  c.blinkOff = o["blink_off_ms"] | c.blinkOff;
  cfgClamp(c);
  if (memcmp(&c, &g_cfg, sizeof c) == 0) return;
  g_cfg = c;
  cfgSave(c);
  Serial.printf("[cfg] new timing saved: red %lu green %lu yellow %lu ms, blinks %lu/%lu\n",
                (unsigned long)c.redMs, (unsigned long)c.greenMs, (unsigned long)c.yellowMs,
                (unsigned long)c.enterBlinks, (unsigned long)c.exitBlinks);
}

// ---------- state machine (loop task) ----------
Phase phase = PH_RED;
uint32_t phaseStart = 0;
bool wasOverridden = false;
Seq seq = SQ_NONE;              // yellow-blink hand-over in progress
uint32_t seqStart = 0;
bool inPriority = false;        // priority is on, or its exit blinks are still running

void startPhase(Phase p) {
  phase = p;
  phaseStart = millis();
  setLamp(p == PH_RED ? L_RED : p == PH_GREEN ? L_GREEN : L_YELLOW);
}

uint8_t effectiveCmd() {
  if (!g_wsUp || millis() - g_cmdAt > FAILSAFE_MS) return CMD_NORMAL;
  return g_cmd;
}

// yellow blinks for the hand-over; true once all blinks are done
bool blinkDone(uint32_t blinks, uint32_t onMs, uint32_t offMs) {
  uint32_t el = millis() - seqStart;
  uint32_t period = onMs + offMs;
  if (el >= blinks * period) return true;
  uint8_t want = (el % period) < onMs ? L_YELLOW : L_OFF;
  if (g_lamp != want) setLamp(want);
  return false;
}

void updateLamps() {
  uint8_t c = effectiveCmd();
  g_effective = c;
  const LampCfg cfg = g_cfg;                     // one consistent copy per pass

  if (c == CMD_PRIORITY) {
    if (!inPriority || seq == SQ_EXIT) {         // an ambulance arrives (or comes back mid-exit): blink, then green
      inPriority = true;
      seq = SQ_ENTER;
      seqStart = millis();
    }
    wasOverridden = true;
    if (seq == SQ_ENTER) {
      if (!blinkDone(cfg.enterBlinks, cfg.blinkOn, cfg.blinkOff)) return;
      seq = SQ_NONE;
    }
    if (g_lamp != L_GREEN) setLamp(L_GREEN);
    return;
  }
  if (inPriority) {
    if (c == CMD_NORMAL) {                       // priority over (or the link was lost): blink, then red
      if (seq != SQ_EXIT) { seq = SQ_EXIT; seqStart = millis(); }
      if (!blinkDone(cfg.exitBlinks, cfg.blinkOn, cfg.blinkOff)) return;
      inPriority = false;
      seq = SQ_NONE;
      wasOverridden = false;
      startPhase(PH_RED);                        // the normal cycle resumes from red
      return;
    }
    inPriority = false;                          // an HQ override takes over: handled below
    seq = SQ_NONE;
  }

  switch (c) {
    case CMD_GREEN:    if (g_lamp != L_GREEN)  setLamp(L_GREEN);  wasOverridden = true; return;
    case CMD_RED:      if (g_lamp != L_RED)    setLamp(L_RED);    wasOverridden = true; return;
    case CMD_YELLOW:   if (g_lamp != L_YELLOW) setLamp(L_YELLOW); wasOverridden = true; return;
    case CMD_OFF:      if (g_lamp != L_OFF)    setLamp(L_OFF);    wasOverridden = true; return;
    default: break;
  }

  // normal cycle
  if (wasOverridden) {
    wasOverridden = false;
    startPhase(g_lamp == L_GREEN ? PH_YELLOW : PH_RED);   // never drop straight from green to red
  }
  uint32_t el = millis() - phaseStart;
  switch (phase) {
    case PH_RED:    if (el >= cfg.redMs)    startPhase(PH_GREEN);  break;
    case PH_GREEN:  if (el >= cfg.greenMs)  startPhase(PH_YELLOW); break;
    case PH_YELLOW: if (el >= cfg.yellowMs) startPhase(PH_RED);    break;
  }
}

// ---------- websocket ----------
void onWsEvent(WStype_t type, uint8_t* payload, size_t length) {
  switch (type) {
    case WStype_CONNECTED:
      Serial.println("[ws] connected");
      g_wsUp = true;
      g_cmdAt = millis();
      break;
    case WStype_DISCONNECTED:
      Serial.println("[ws] disconnected");
      g_wsUp = false;
      break;
    case WStype_TEXT: {
      JsonDocument doc;
      if (deserializeJson(doc, payload, length)) return;
      if (strcmp(doc["type"] | "", "cmd") != 0) return;
      const char* m = doc["mode"] | "normal";
      uint8_t c = CMD_NORMAL;
      if      (!strcmp(m, "priority")) c = CMD_PRIORITY;
      else if (!strcmp(m, "red"))      c = CMD_RED;
      else if (!strcmp(m, "yellow"))   c = CMD_YELLOW;
      else if (!strcmp(m, "green"))    c = CMD_GREEN;
      else if (!strcmp(m, "off"))      c = CMD_OFF;
      if (doc["cfg"].is<JsonObject>()) cfgApply(doc["cfg"].as<JsonObjectConst>());
      if (c != g_cmd) Serial.printf("[ws] command: %s (%s)\n", m, (const char*)(doc["src"] | "?"));
      g_cmd = c;
      g_cmdAt = millis();
      break;
    }
    default: break;
  }
}

void sendStatus() {
  if (!g_wsUp) return;
  char body[330];
  const LampCfg c = g_cfg;
  snprintf(body, sizeof body, "{\"type\":\"status\",\"lamp\":\"%s\",\"mode\":\"%s\",\"rssi\":%d,\"fw\":\"%s\","
           "\"cfg\":{\"red_ms\":%lu,\"green_ms\":%lu,\"yellow_ms\":%lu,\"enter_blinks\":%lu,\"exit_blinks\":%lu,"
           "\"blink_on_ms\":%lu,\"blink_off_ms\":%lu}}",
           lampName(g_lamp), cmdName(g_effective), WiFi.RSSI(), g_fwId.c_str(),
           (unsigned long)c.redMs, (unsigned long)c.greenMs, (unsigned long)c.yellowMs,
           (unsigned long)c.enterBlinks, (unsigned long)c.exitBlinks, (unsigned long)c.blinkOn, (unsigned long)c.blinkOff);
  ws.sendTXT(body);
}

// ---------- network task (core 0): Wi-Fi, websocket, OTA ----------
void netTask(void*) {
  for (size_t i = 0; i < sizeof(WIFI_NETWORKS) / sizeof(WIFI_NETWORKS[0]); i++)
    wifiMulti.addAP(WIFI_NETWORKS[i].ssid, WIFI_NETWORKS[i].pass);

  fwClient.setInsecure();   // demo: encrypted, but the server certificate is not verified
  bool wsStarted = false, otaStarted = false;
  uint32_t lastStatus = 0;
  uint32_t lastFw = millis() - (FW_CHECK_EVERY_MS - FW_FIRST_CHECK_MS);
  for (;;) {
    if (WiFi.status() != WL_CONNECTED) {
      g_wsUp = false;
      wifiMulti.run(10000);
      vTaskDelay(pdMS_TO_TICKS(200));
      continue;
    }
    if (!wsStarted) {
      ws.beginSSL(SERVER_HOST, SERVER_PORT, "/ws/light/" LIGHT_ID "?key=" DEVICE_KEY);
      ws.onEvent(onWsEvent);
      ws.setReconnectInterval(3000);
      ws.enableHeartbeat(15000, 3000, 2);
      wsStarted = true;
    }
    if (!otaStarted) {
      ArduinoOTA.setHostname(LIGHT_ID);
      ArduinoOTA.setPassword(OTA_PASSWORD);
      ArduinoOTA.begin();
      otaStarted = true;
    }
    ws.loop();
    ArduinoOTA.handle();
    if (millis() - lastStatus > 5000) { lastStatus = millis(); sendStatus(); }
    if (millis() - lastFw >= FW_CHECK_EVERY_MS) {
      lastFw = millis();
      // only while the lamps run their normal cycle: never update mid-priority or mid-override
      if (g_wsUp && g_effective == CMD_NORMAL) fwCheckAndUpdate(fwClient, g_fwBusy);
    }
    vTaskDelay(pdMS_TO_TICKS(5));
  }
}

// ---------- setup / loop ----------
void bootLampTest() {
  Serial.println("[boot] lamp test: red, yellow, green");
  setLamp(L_RED);    delay(700);
  setLamp(L_YELLOW); delay(700);
  setLamp(L_GREEN);  delay(700);
  setLamp(L_OFF);    delay(300);
}

void setup() {
  Serial.begin(115200);
  // set the OFF level first, then make the pin an output: no relay click at power-up
  uint8_t pins[] = {PIN_RED, PIN_YELLOW, PIN_GREEN};
  for (uint8_t p : pins) { digitalWrite(p, PIN_OFF); pinMode(p, OUTPUT); }
  pinMode(STATUS_LED_PIN, OUTPUT);
  Serial.printf("\nTraffic light %s\n", LIGHT_ID);
  if (strcmp(DEVICE_KEY, "change-me-device-key") == 0) Serial.println("WARNING: DEVICE_KEY is still the default");
  if (strcmp(OTA_PASSWORD, "change-me-ota") == 0) Serial.println("WARNING: OTA_PASSWORD is still the default");

#if BOOT_LAMP_TEST
  bootLampTest();
#endif
  cfgLoad();
  startPhase(PH_RED);
  fwInit();

  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.setAutoReconnect(true);
  xTaskCreatePinnedToCore(netTask, "net", 12288, nullptr, 1, nullptr, 0);
}

void loop() {
  updateLamps();

  if (g_wsUp) digitalWrite(STATUS_LED_PIN, HIGH);
  else if (WiFi.status() == WL_CONNECTED) digitalWrite(STATUS_LED_PIN, (millis() / 250) % 2);
  else digitalWrite(STATUS_LED_PIN, LOW);
  delay(5);
}
