// Ambulance unit - ESP32 + 7Semi L89HA GNSS + 2.8" ST7789/ILI9341 TFT with XPT2046 touch
//
// Libraries (Library Manager):
//   Adafruit GFX Library, Adafruit ST7735 and ST7789 Library (or Adafruit ILI9341), TinyGPSPlus (Mikal Hart),
//   ArduinoJson v7, XPT2046_Touchscreen (Paul Stoffregen)
// Board: "ESP32 Dev Module".  Settings live in config.h; this file needs no edits.
//
// WIRING
//   GPS L89HA : VCC->3V3  GND->GND  TX->GPIO16  RX->GPIO17
//   TFT       : VCC->3V3  GND->GND  CS->GPIO5  RESET->GPIO4  DC->GPIO2
//               SDI(MOSI)->GPIO23  SCK->GPIO18  LED->3V3   (screen VCC may be 3V3 or 5V, see your board)
//   Touch     : T_CLK->GPIO18 (with SCK)  T_DIN->GPIO23 (with SDI)  T_DO->GPIO19  T_CS->GPIO33  T_IRQ unused
//               (screen SDO may stay empty: only touch needs the MISO line)
//
// What it does: reads GPS, posts the position to the server about once a second and
// shows the result. The server decides when a light should turn green.

#include <WiFi.h>
#include <WiFiMulti.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <ArduinoOTA.h>
#include <ArduinoJson.h>
#include <TinyGPSPlus.h>
#include <Adafruit_GFX.h>
#include "config.h"
#if TFT_DRIVER == 0
#include <Adafruit_ILI9341.h>
#else
#include <Adafruit_ST7789.h>
#endif

#define FW_KIND     "ambulance"
#define FW_BASE_URL SERVER_URL
#include "fw_update.h"

// ---------- hardware ----------
#if TFT_DRIVER == 0
Adafruit_ILI9341 tft(TFT_CS_PIN, TFT_DC_PIN, TFT_RST_PIN);
#else
Adafruit_ST7789 tft(TFT_CS_PIN, TFT_DC_PIN, TFT_RST_PIN);
#endif
#if TOUCH_ENABLED
#include "touch.h"
#endif
TinyGPSPlus gps;
#define GPS_SERIAL Serial2
WiFiMulti wifiMulti;

// ---------- shared state (loop task <-> network task) ----------
struct GpsSnap {
  bool fix = false;
  double lat = 0, lng = 0;
  float speedKmh = 0, course = 0, hdop = 99.9f;
  bool courseValid = false;
  int sats = 0;
  uint32_t bytes = 0;
};
struct NetSnap {
  bool wifi = false;
  bool serverOk = false;        // last location post succeeded
  bool authFail = false;
  bool approved = false;
  bool haveNear = false;
  bool nearActive = false;
  char nearName[24] = "";
  float nearDist = 0;
  char reason[20] = "";
  uint32_t okCount = 0, failCount = 0;
};
GpsSnap g_gps;
NetSnap g_net;
SemaphoreHandle_t g_mtx;
char g_id[16];                  // "amb-a1b2c3"
volatile bool g_ota = false;
volatile bool g_fwBusy = false;      // set while a firmware download is running

// Types used in function signatures live above the first function (Arduino auto-prototypes).
struct Fld {
  int16_t x, y, w, h;
  uint8_t sz;
  char last[48];
  uint16_t fg, bg;
};

struct Lock {
  Lock() { xSemaphoreTake(g_mtx, portMAX_DELAY); }
  ~Lock() { xSemaphoreGive(g_mtx); }
};

// ============================================================
//  GPS (loop task)
// ============================================================
void pollGps() {
  while (GPS_SERIAL.available()) {
    char c = (char)GPS_SERIAL.read();
    gps.encode(c);
#if GPS_ECHO_NMEA
    Serial.write(c);
#endif
  }
  static uint32_t lastPublish = 0;
  if (millis() - lastPublish < 200) return;
  lastPublish = millis();

  GpsSnap s;
  s.fix = gps.location.isValid() && gps.location.age() < GPS_MAX_AGE_MS;
  if (gps.location.isValid()) { s.lat = gps.location.lat(); s.lng = gps.location.lng(); }
  s.speedKmh = gps.speed.isValid() ? (float)gps.speed.kmph() : 0;
  s.courseValid = gps.course.isValid() && gps.course.age() < GPS_MAX_AGE_MS;
  s.course = s.courseValid ? (float)gps.course.deg() : 0;
  s.sats = gps.satellites.isValid() ? (int)gps.satellites.value() : 0;
  s.hdop = gps.hdop.isValid() ? (float)gps.hdop.hdop() : 99.9f;
  s.bytes = gps.charsProcessed();
  Lock l;
  g_gps = s;
}

// ============================================================
//  Network task (core 0): Wi-Fi, register, post location
// ============================================================
WiFiClientSecure secureClient;
HTTPClient http;

// Returns the HTTP status code (negative on transport error). On 200 the body is parsed into doc.
int httpPostJson(const char* path, const char* body, JsonDocument& doc) {
  String url = String(SERVER_URL) + path;
  http.setReuse(true);
  http.setTimeout(HTTP_TIMEOUT_MS);
  if (!http.begin(secureClient, url)) return -100;
  http.addHeader("Content-Type", "application/json");
  http.addHeader("X-Device-Key", DEVICE_KEY);
  int code = http.POST((uint8_t*)body, strlen(body));
  if (code == 200) {
    String resp = http.getString();
    if (deserializeJson(doc, resp.c_str())) code = -101;
  }
  http.end();
  if (code < 0) secureClient.stop();
  return code;
}

bool doRegister() {
  char body[160];
  snprintf(body, sizeof body, "{\"id\":\"%s\",\"name\":\"%s\",\"vehicle\":\"%s\"}", g_id, UNIT_NAME, UNIT_VEHICLE);
  JsonDocument doc;
  int code = httpPostJson("/api/ambulances/register", body, doc);
  Serial.printf("[net] register -> HTTP %d\n", code);
  return code == 200;
}

void postLocation(uint32_t& nextIntervalMs) {
  GpsSnap g;
  { Lock l; g = g_gps; }

  char course[24] = "";
  if (g.courseValid) snprintf(course, sizeof course, "\"course\":%.0f,", g.course);
  char body[300];
  snprintf(body, sizeof body,
           "{\"id\":\"%s\",\"lat\":%.6f,\"lng\":%.6f,\"speed_kmh\":%.1f,%s\"sats\":%d,\"hdop\":%.1f,\"fix\":%s,\"fw\":\"%s\"}",
           g_id, g.fix ? g.lat : 0.0, g.fix ? g.lng : 0.0, g.speedKmh, course, g.sats, g.hdop,
           g.fix ? "true" : "false", g_fwId.c_str());

  JsonDocument doc;
  int code = httpPostJson("/api/location", body, doc);

  Lock l;
  if (code == 200) {
    g_net.serverOk = true;
    g_net.authFail = false;
    g_net.okCount++;
    g_net.approved = doc["approved"] | false;
    strlcpy(g_net.reason, doc["reason"] | "", sizeof g_net.reason);
    g_net.haveNear = doc["nearest"].is<JsonObject>();
    if (g_net.haveNear) {
      strlcpy(g_net.nearName, doc["nearest"]["name"] | "?", sizeof g_net.nearName);
      g_net.nearDist = doc["nearest"]["dist_m"] | 0.0f;
      g_net.nearActive = doc["nearest"]["active"] | false;
    } else {
      g_net.nearActive = false;
    }
    nextIntervalMs = doc["next_post_ms"] | 1000;
    Serial.printf("[net] ok approved=%d fix=%d near=%s %.1fm active=%d reason=%s\n", g_net.approved, g.fix,
                  g_net.haveNear ? g_net.nearName : "-", g_net.nearDist, g_net.nearActive, g_net.reason);
  } else {
    g_net.serverOk = false;
    g_net.failCount++;
    g_net.authFail = (code == 401);
    nextIntervalMs = 2000;
    Serial.printf("[net] post failed: HTTP %d\n", code);
  }
}

void netTask(void*) {
  secureClient.setInsecure();   // demo: encrypted, but the server certificate is not verified
  for (size_t i = 0; i < sizeof(WIFI_NETWORKS) / sizeof(WIFI_NETWORKS[0]); i++)
    wifiMulti.addAP(WIFI_NETWORKS[i].ssid, WIFI_NETWORKS[i].pass);

  bool registered = false;
  uint32_t nextPost = 0, lastOk = millis(), lastReg = 0;
  uint32_t lastFw = millis() - (FW_CHECK_EVERY_MS - FW_FIRST_CHECK_MS);
  uint32_t interval = 1000;
  for (;;) {
    if (WiFi.status() != WL_CONNECTED) {
      { Lock l; g_net.wifi = false; g_net.serverOk = false; }
      secureClient.stop();
      wifiMulti.run(10000);
      vTaskDelay(pdMS_TO_TICKS(200));
      continue;
    }
    { Lock l; g_net.wifi = true; }

    uint32_t now = millis();
    if (!registered && now - lastReg > 5000) {
      lastReg = now;
      registered = doRegister();
    }
    if ((int32_t)(now - nextPost) >= 0) {
      nextPost = now + 1000;
      uint32_t next = 1000;
      postLocation(next);
      interval = next;
      nextPost = now + interval;
      bool ok;
      { Lock l; ok = g_net.serverOk; }
      if (ok) lastOk = millis();
      else if (millis() - lastOk > REBOOT_AFTER_MS) {
        Serial.println("[net] server unreachable too long, rebooting");
        ESP.restart();
      }
    }
    if (millis() - lastFw >= FW_CHECK_EVERY_MS) {
      lastFw = millis();
      bool skip;
      { Lock l; skip = !g_net.serverOk || g_net.nearActive; }   // never update while holding a light green
      if (!skip) fwCheckAndUpdate(secureClient, g_fwBusy);
    }
    vTaskDelay(pdMS_TO_TICKS(20));
  }
}

// ============================================================
//  Display (loop task)
// ============================================================
#define C_BG    0x0000
#define C_TEXT  0xFFFF
#define C_DIM   0x8410
#define C_GREEN 0x0540
#define C_RED   0xB000
#define C_AMBER 0xC460
#define C_BLUE  0x0210

Fld F_HDR    = {0,   0, 240, 24, 2, "", 0, 0};
Fld F_BANNER = {0,  28, 240, 56, 3, "", 0, 0};
Fld F_DETAIL = {0,  84, 240, 28, 2, "", 0, 0};
Fld F_NNAME  = {0, 138, 240, 26, 2, "", 0, 0};
Fld F_NDIST  = {0, 164, 240, 44, 4, "", 0, 0};
Fld F_LAT    = {0, 220, 240, 22, 2, "", 0, 0};
Fld F_LNG    = {0, 242, 240, 22, 2, "", 0, 0};
Fld F_SPD    = {0, 264, 240, 22, 2, "", 0, 0};
Fld F_SAT    = {0, 286, 240, 22, 2, "", 0, 0};
Fld F_FOOT   = {0, 308, 240, 12, 1, "", 0, 0};

void drawFld(Fld& f, const char* txt, uint16_t fg, uint16_t bg) {
  if (f.fg == fg && f.bg == bg && strcmp(f.last, txt) == 0) return;
  tft.fillRect(f.x, f.y, f.w, f.h, bg);
  tft.setTextColor(fg, bg);
  tft.setTextSize(f.sz);
  tft.setCursor(f.x + 6, f.y + (f.h - 8 * f.sz) / 2);
  tft.print(txt);
  strlcpy(f.last, txt, sizeof f.last);
  f.fg = fg; f.bg = bg;
}

void drawStatic() {
  tft.fillScreen(C_BG);
  tft.setTextSize(1);
  tft.setTextColor(C_DIM, C_BG);
  tft.setCursor(6, 120);
  tft.print("NEAREST TRAFFIC LIGHT");
  tft.drawFastHLine(0, 214, 240, C_DIM);
  // force every field to redraw
  Fld* all[] = {&F_HDR, &F_BANNER, &F_DETAIL, &F_NNAME, &F_NDIST, &F_LAT, &F_LNG, &F_SPD, &F_SAT, &F_FOOT};
  for (Fld* f : all) { f->last[0] = '\x01'; f->last[1] = 0; }
}

void drawScreen() {
  GpsSnap g; NetSnap n;
  { Lock l; g = g_gps; n = g_net; }

  const char* big; char detail[32]; uint16_t bg;
  if (!n.wifi)               { big = "NO WIFI";     strcpy(detail, "Searching Wi-Fi");  bg = C_RED; }
  else if (n.authFail)       { big = "BAD KEY";     strcpy(detail, "Check DEVICE_KEY"); bg = C_RED; }
  else if (!n.serverOk)      { big = "NO SERVER";   snprintf(detail, sizeof detail, "Retrying (%lu)", (unsigned long)n.failCount); bg = C_RED; }
  else if (!n.approved)      { big = "PENDING";     strcpy(detail, "Waiting for HQ");   bg = C_AMBER; }
  else if (millis() > 8000 && g.bytes == 0) { big = "NO GPS DATA"; strcpy(detail, "Check TX/RX wires"); bg = C_RED; }
  else if (!g.fix)           { big = "NO GPS FIX";  snprintf(detail, sizeof detail, "Sats:%d - need sky", g.sats); bg = C_AMBER; }
  else if (n.nearActive)     { big = "PRIORITY";    strcpy(detail, "Light turning green"); bg = C_GREEN; }
  else                       { big = "READY";       strcpy(detail, "Tracking OK");       bg = C_BLUE; }

  char buf[40];
  snprintf(buf, sizeof buf, "%s  %ddBm", g_id, n.wifi ? WiFi.RSSI() : 0);
  drawFld(F_HDR, buf, C_TEXT, 0x2104);
  drawFld(F_BANNER, big, C_TEXT, bg);
  drawFld(F_DETAIL, detail, C_TEXT, bg);

  if (n.haveNear && n.approved) {
    drawFld(F_NNAME, n.nearName, C_TEXT, C_BG);
    snprintf(buf, sizeof buf, "%.0f m", n.nearDist);
    drawFld(F_NDIST, buf, n.nearActive ? 0x07E0 : C_TEXT, C_BG);
  } else {
    drawFld(F_NNAME, "-", C_DIM, C_BG);
    drawFld(F_NDIST, "--", C_DIM, C_BG);
  }

  if (g.fix) {
    snprintf(buf, sizeof buf, "LAT %.6f", g.lat);   drawFld(F_LAT, buf, C_TEXT, C_BG);
    snprintf(buf, sizeof buf, "LNG %.6f", g.lng);   drawFld(F_LNG, buf, C_TEXT, C_BG);
  } else {
    drawFld(F_LAT, "LAT --", C_DIM, C_BG);
    drawFld(F_LNG, "LNG --", C_DIM, C_BG);
  }
  snprintf(buf, sizeof buf, "SPD %.1f km/h", g.speedKmh);        drawFld(F_SPD, buf, g.fix ? C_TEXT : C_DIM, C_BG);
  snprintf(buf, sizeof buf, "SAT %d  HDOP %.1f", g.sats, g.hdop); drawFld(F_SAT, buf, C_TEXT, C_BG);
  snprintf(buf, sizeof buf, "ok %lu  fail %lu  %s", (unsigned long)n.okCount, (unsigned long)n.failCount,
           n.wifi ? WiFi.localIP().toString().c_str() : "no ip");
  drawFld(F_FOOT, buf, C_DIM, C_BG);
}

// ============================================================
//  OTA
// ============================================================
bool otaStarted = false;

void startOta() {
  ArduinoOTA.setHostname(g_id);
  ArduinoOTA.setPassword(OTA_PASSWORD);
  ArduinoOTA.onStart([]() {
    g_ota = true;
    tft.fillScreen(C_BG);
    tft.setTextColor(C_TEXT, C_BG);
    tft.setTextSize(3);
    tft.setCursor(10, 130);
    tft.print("UPDATING");
  });
  ArduinoOTA.onEnd([]() { g_ota = false; });
  ArduinoOTA.onError([](ota_error_t) { g_ota = false; drawStatic(); });
  ArduinoOTA.begin();
  otaStarted = true;
  Serial.printf("[ota] ready as %s\n", g_id);
}

// ============================================================
void setup() {
  Serial.begin(115200);
#if TOUCH_ENABLED
  pinMode(TOUCH_CS_PIN, OUTPUT);          // keep the touch chip deselected while the screen starts up
  digitalWrite(TOUCH_CS_PIN, HIGH);
#endif
  g_mtx = xSemaphoreCreateMutex();

  uint64_t mac = ESP.getEfuseMac();
  snprintf(g_id, sizeof g_id, "amb-%02x%02x%02x", (uint8_t)(mac >> 24), (uint8_t)(mac >> 32), (uint8_t)(mac >> 40));
  Serial.printf("\nAmbulance unit %s\n", g_id);
  if (strcmp(DEVICE_KEY, "change-me-device-key") == 0) Serial.println("WARNING: DEVICE_KEY is still the default");
  if (strcmp(OTA_PASSWORD, "change-me-ota") == 0) Serial.println("WARNING: OTA_PASSWORD is still the default");

#if TFT_DRIVER == 0
  tft.begin(TFT_SPI_HZ);
#else
  tft.init(240, 320);
  tft.setSPISpeed(TFT_SPI_HZ);
#endif
  tft.setRotation(TFT_ROTATION);
  {
#if TFT_DRIVER == 0
    static const uint8_t madctl[4] = {0x48, 0x28, 0x88, 0xE8};   // Adafruit ILI9341 per-rotation values
#else
    static const uint8_t madctl[4] = {0x00, 0x60, 0xC0, 0xA0};   // Adafruit ST7789 per-rotation values
#endif
    uint8_t m = madctl[TFT_ROTATION & 3] ^ TFT_MADCTL_XOR;
    tft.sendCommand(0x36, &m, 1);
    tft.invertDisplay(TFT_INVERT);
  }
  tft.fillScreen(C_BG);
  tft.setTextColor(C_TEXT, C_BG);
  tft.setTextSize(2);
  tft.setCursor(10, 130); tft.print("AMBULANCE UNIT");
  tft.setCursor(10, 160); tft.print(g_id);
#if TOUCH_ENABLED
  touchBegin();
  tft.setTextSize(1); tft.setTextColor(C_DIM, C_BG);
  if (TOUCH_BOOT_RECAL && g_touchOk) { tft.setCursor(10, 190); tft.print("Hold the screen now to recalibrate touch"); }
#endif

  fwInit();
  GPS_SERIAL.setRxBufferSize(1024);
  GPS_SERIAL.begin(GPS_BAUD, SERIAL_8N1, GPS_RX_PIN, GPS_TX_PIN);

  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.setAutoReconnect(true);
  xTaskCreatePinnedToCore(netTask, "net", 12288, nullptr, 1, nullptr, 0);

#if TOUCH_ENABLED
  // Already calibrated: only a deliberate 1.5 s press on this screen (or TOUCH_RECALIBRATE) redoes it.
  bool forced = TOUCH_RECALIBRATE;
  if (g_touchOk && !forced && TOUCH_BOOT_RECAL) forced = touchBootHold(2500UL, 1500UL);
  else if (g_touchOk && !forced) delay(1800);
  if (!g_touchOk || forced) runTouchSetup(!g_touchOk && !forced);
#else
  delay(800);
#endif
  drawStatic();
}

void loop() {
  pollGps();
  if (WiFi.status() == WL_CONNECTED && !otaStarted) startOta();
  if (otaStarted) ArduinoOTA.handle();
  if (g_ota) return;

  static bool fwShown = false;
  if (g_fwBusy) {
    if (!fwShown) {
      fwShown = true;
      tft.fillScreen(C_BG);
      tft.setTextColor(C_TEXT, C_BG);
      tft.setTextSize(3);
      tft.setCursor(10, 110); tft.print("UPDATING");
      tft.setTextSize(2);
      tft.setCursor(10, 150); tft.print("Do not unplug");
    }
    delay(20);
    return;
  }
  if (fwShown) { fwShown = false; drawStatic(); }

#if TOUCH_ENABLED && TOUCH_HOLD_RECAL
  if (touchHeld()) {
    bool busy;
    { Lock l; busy = g_net.nearActive; }
    if (!busy) { runTouchSetup(false); drawStatic(); }       // never while an ambulance is holding a light
  }
#endif

  static uint32_t lastDraw = 0;
  if (millis() - lastDraw >= 250) {
    lastDraw = millis();
    drawScreen();
  }
  delay(2);
}
