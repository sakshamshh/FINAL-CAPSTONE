// Ambulance unit - ESP32 + 7Semi L89HA GNSS + 2.8" ST7789/ILI9341 TFT with XPT2046 touch
//
// Libraries (Library Manager):
//   Adafruit GFX Library, Adafruit ST7735 and ST7789 Library (or Adafruit ILI9341), TinyGPSPlus (Mikal Hart),
//   ArduinoJson v7, XPT2046_Touchscreen (Paul Stoffregen), TJpg_Decoder (Bodmer)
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
// Navigation: when HQ sends this unit to an emergency, the screen becomes a map with turn-by-turn
// directions and the distance to the next traffic light (nav_ui.h). After pickup you choose a hospital
// on the touch screen and it navigates there. The map picture is drawn by the server.

#include <WiFi.h>
#include <WiFiMulti.h>
#include <WiFiClientSecure.h>
#include <esp_system.h>
#include <HTTPClient.h>
#include <ArduinoOTA.h>
#include <ArduinoJson.h>
#include <TinyGPSPlus.h>
#include <Preferences.h>
#include <Adafruit_GFX.h>
#include <TJpg_Decoder.h>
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
  bool hold = false;                 // fix just lost: lat/lng are the last good position
  double lat = 0, lng = 0;
  float speedKmh = 0, course = 0, hdop = 99.9f;
  bool courseValid = false;
  int sats = 0;                      // used in the fix
  int satsView = 0;                  // heard in the sky (GSV)
  int satsStrong = 0;                // heard with a usable signal (25 dB-Hz or more)
  uint8_t why = 0;                   // GW_* reason for having no fix
  uint32_t fixAgeS = 0xFFFFFFFFu;    // seconds since the last good fix
  uint32_t baud = 0;
  uint32_t bytes = 0;
};
enum GpsWhy : uint8_t { GW_OK = 0, GW_NODATA, GW_GARBAGE, GW_NOSATS, GW_WEAK, GW_ACQUIRE, GW_LOST, GW_STOPPED };
struct HospRow { char name[30]; uint32_t m; uint32_t s; };
struct NavSnap {
  bool active = false;
  uint8_t phase = 0;                 // 0 to the patient, 1 choosing a hospital, 2 to the hospital
  char label[32] = "";
  char dest[32] = "";
  bool haveRoute = false;
  uint32_t remM = 0, etaS = 0, turnM = 0;
  uint8_t turn = 0;                  // 0 straight 1 left 2 right 3 slight left 4 slight right 5 sharp left 6 sharp right 7 u-turn 8 roundabout 9 arrive
  char text[32] = "";
  char street[28] = "";
  bool arrive = false, approx = false, off = false;
  bool haveLight = false, lightOnRoute = false;
  char lightName[26] = "";
  uint32_t lightM = 0;
  uint8_t lightState = 0;            // 0 dark 1 red 2 yellow 3 green
  int32_t mapRev = 0;
  uint8_t hs = 0;                    // hospital list: 0 loading 1 ready 2 error
  uint8_t nHosp = 0;
  HospRow hosp[5];
};
struct NetSnap {
  NavSnap nav;
  bool wifi = false;
  bool serverOk = false;        // last location post succeeded
  bool authFail = false;
  bool approved = false;
  bool haveNear = false;
  bool nearActive = false;
  int32_t pinRev = 0;           // changes when the map shown while pinned (no job) needs redrawing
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

// Where the server says our position comes from: 0 none, 1 GPS, 2 Wi-Fi, 3 pinned by HQ, 4 last known. Set by the net task.
volatile uint8_t g_posSrc = 0;
volatile uint16_t g_posAcc = 0;            // metres
volatile bool g_wifiOk = true;             // false when the server has no Wi-Fi positioning key: stop scanning
struct ApRec { uint8_t mac[6]; int8_t rssi; uint8_t ch; };
ApRec g_aps[12];
uint8_t g_apN = 0;
uint32_t g_apAt = 0;                       // millis() of the last scan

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
// Satellites heard in the sky: a tiny GSV reader, because TinyGPSPlus only reports the ones used in the fix.
struct SatSeen { char talker; uint8_t prn; uint8_t snr; uint32_t seen; };
SatSeen g_satTab[48];
char g_nmea[120];
uint8_t g_nmeaLen = 0;
uint32_t g_gpsBaud = 0;
const uint32_t GPS_BAUD_LIST[] = {9600, 115200, 38400, 57600, 19200, 4800};

static int hexVal(char c) {
  if (c >= '0' && c <= '9') return c - '0';
  if (c >= 'A' && c <= 'F') return c - 'A' + 10;
  return -1;
}

static void satNote(char talker, int prn, int snr) {
  int slot = -1; uint32_t oldest = 0xFFFFFFFFu;
  for (int i = 0; i < 48; i++) {
    if (g_satTab[i].talker == talker && g_satTab[i].prn == prn) { slot = i; break; }
    if (g_satTab[i].seen < oldest) { oldest = g_satTab[i].seen; slot = i; }
  }
  g_satTab[slot].talker = talker; g_satTab[slot].prn = (uint8_t)prn;
  g_satTab[slot].snr = (uint8_t)snr; g_satTab[slot].seen = millis();
}

static void nmeaTap(char c) {
  if (c == '$') g_nmeaLen = 0;
  if (c == '\n' || c == '\r') {
    if (g_nmeaLen > 12) {
      g_nmea[g_nmeaLen] = 0;
      char* star = strchr(g_nmea, '*');
      if (g_nmea[0] == '$' && g_nmea[1] == 'G' && !strncmp(g_nmea + 3, "GSV", 3) && star && star[1] && star[2]) {
        uint8_t x = 0;
        for (char* p = g_nmea + 1; p < star; p++) x ^= (uint8_t)*p;
        if (hexVal(star[1]) >= 0 && hexVal(star[2]) >= 0 && x == (uint8_t)(hexVal(star[1]) * 16 + hexVal(star[2]))) {
          char talker = g_nmea[2];
          char* f[24]; int n = 0;
          f[n++] = g_nmea;
          for (char* p = g_nmea; *p && n < 24; p++) if (*p == ',' || *p == '*') { *p = 0; f[n++] = p + 1; }
          for (int i = 4; i + 3 < n; i += 4) {
            int prn = atoi(f[i]);
            if (prn > 0) satNote(talker, prn, *f[i + 3] ? atoi(f[i + 3]) : 0);
          }
        }
      }
    }
    g_nmeaLen = 0;
    return;
  }
  if (g_nmeaLen < sizeof(g_nmea) - 1) g_nmea[g_nmeaLen++] = c; else g_nmeaLen = 0;
}

static void satCount(int& view, int& strong) {
  view = strong = 0;
  uint32_t now = millis();
  for (int i = 0; i < 48; i++) {
    if (!g_satTab[i].seen || now - g_satTab[i].seen > 6000) continue;
    view++;
    if (g_satTab[i].snr >= 25) strong++;
  }
}

uint32_t gpsSavedBaud() {
  Preferences p; p.begin("gps", true);
  uint32_t b = p.getUInt("baud", GPS_BAUD);
  p.end();
  return b ? b : GPS_BAUD;
}

void gpsStart() {
  g_gpsBaud = gpsSavedBaud();
  GPS_SERIAL.setRxBufferSize(1024);
  GPS_SERIAL.begin(g_gpsBaud, SERIAL_8N1, GPS_RX_PIN, GPS_TX_PIN);
}

// Why there is no fix, in plain words that fit the screen (20 characters at text size 2).
void gpsWhyText(const GpsSnap& g, char* out, size_t n) {
  switch (g.why) {
    case GW_NODATA:  snprintf(out, n, "No data: wires/power"); break;
    case GW_GARBAGE: snprintf(out, n, "Scan baud %lu", (unsigned long)g.baud); break;
    case GW_STOPPED: snprintf(out, n, "GPS stopped talking"); break;
    case GW_NOSATS:  snprintf(out, n, "No sats: go outside"); break;
    case GW_WEAK:    snprintf(out, n, "Weak %d/%d need sky", g.satsStrong, g.satsView); break;
    case GW_ACQUIRE: snprintf(out, n, "Locking %d/%d sats", g.satsStrong, g.satsView); break;
    case GW_LOST:    snprintf(out, n, "Lost %lus, holding", (unsigned long)g.fixAgeS); break;
    default:         snprintf(out, n, "Sats:%d", g.sats); break;
  }
}

void pollGps() {
  while (GPS_SERIAL.available()) {
    char c = (char)GPS_SERIAL.read();
    gps.encode(c);
    nmeaTap(c);
#if GPS_ECHO_NMEA
    Serial.write(c);
#endif
  }

  // Valid sentences stopped arriving: the module is on another baud rate (or was reset). Try the others.
  static uint32_t lastPassed = 0, lastPassedMs = 0, lastValidMs = 0, rotIdx = 0;
  static bool rotated = false;
  uint32_t passed = gps.passedChecksum();
  static uint32_t lastCall = 0;
  if (lastPassedMs == 0 || millis() - lastCall > 1500) lastPassedMs = millis();   // loop was busy (setup, touch calibration): give the GPS a fresh window
  lastCall = millis();
  if (passed != lastPassed) {
    lastPassed = passed; lastPassedMs = millis(); lastValidMs = millis();
    if (rotated) {                                   // a rotation just found it: remember for next boot
      rotated = false;
      Preferences p; p.begin("gps", false); p.putUInt("baud", g_gpsBaud); p.end();
      Serial.printf("[gps] locked on %lu baud, saved\n", (unsigned long)g_gpsBaud);
    }
  }
#if GPS_AUTOBAUD
  if (millis() > 4000 && millis() - lastPassedMs > 4000) {
    uint32_t next;
    do { next = GPS_BAUD_LIST[rotIdx++ % (sizeof GPS_BAUD_LIST / sizeof GPS_BAUD_LIST[0])]; } while (next == g_gpsBaud);
    g_gpsBaud = next;
    GPS_SERIAL.end();
    GPS_SERIAL.setRxBufferSize(1024);
    GPS_SERIAL.begin(g_gpsBaud, SERIAL_8N1, GPS_RX_PIN, GPS_TX_PIN);
    lastPassedMs = millis();
    rotated = true;
    Serial.printf("[gps] no valid data, trying %lu baud\n", (unsigned long)g_gpsBaud);
  }
#endif

  static uint32_t lastPublish = 0, lastFixMs = 0, lastLog = 0;
  if (millis() - lastPublish < 200) return;
  lastPublish = millis();

  GpsSnap s;
  bool fresh = gps.location.isValid() && gps.location.age() < GPS_MAX_AGE_MS;
  uint32_t now = millis();
  if (fresh) lastFixMs = now;
  s.fix = fresh;
  s.hold = !fresh && lastFixMs != 0 && now - lastFixMs < GPS_HOLD_MS;
  if (gps.location.isValid()) { s.lat = gps.location.lat(); s.lng = gps.location.lng(); }
  s.fixAgeS = lastFixMs ? (now - lastFixMs) / 1000 : 0xFFFFFFFFu;
  s.speedKmh = gps.speed.isValid() ? (float)gps.speed.kmph() : 0;
  s.courseValid = gps.course.isValid() && gps.course.age() < GPS_MAX_AGE_MS;
  s.course = s.courseValid ? (float)gps.course.deg() : 0;
  s.sats = gps.satellites.isValid() ? (int)gps.satellites.value() : 0;
  s.hdop = gps.hdop.isValid() ? (float)gps.hdop.hdop() : 99.9f;
  s.bytes = gps.charsProcessed();
  s.baud = g_gpsBaud;
  satCount(s.satsView, s.satsStrong);
  if (!s.fix) {
    if (s.hold)                           s.why = GW_LOST;
    else if (s.bytes == 0)                s.why = GW_NODATA;
    else if (passed == 0)                 s.why = GW_GARBAGE;
    else if (now - lastValidMs > 3000)    s.why = GW_STOPPED;
    else if (s.satsView == 0)             s.why = GW_NOSATS;
    else if (s.satsStrong < 3)            s.why = GW_WEAK;
    else                                  s.why = GW_ACQUIRE;
  }
  if (now - lastLog >= GPS_STATUS_LOG_MS) {
    lastLog = now;
    Serial.printf("[gps] baud=%lu bytes=%lu ok=%lu bad=%lu fix=%d used=%d view=%d strong=%d hdop=%.1f why=%u\n",
                  (unsigned long)s.baud, (unsigned long)s.bytes, (unsigned long)passed, (unsigned long)gps.failedChecksum(),
                  s.fix, s.sats, s.satsView, s.satsStrong, s.hdop, (unsigned)s.why);
  }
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

// ---------- navigation: what the server tells us, what we ask it, the map picture ----------
#if TOUCH_ENABLED
#define MAP_BUF_MAX 20000
uint8_t* g_mapBuf[2] = {nullptr, nullptr};
volatile int g_mapReady = -1;          // buffer holding a frame the screen has not drawn yet
volatile int g_mapDecode = -1;         // buffer the screen is drawing right now
volatile uint32_t g_mapLen = 0;
volatile uint32_t g_mapAt = 0;         // millis() of the last good frame

// What the person asked the map to show (zoom, drag, whole trip). Changed by the screen code, read by the net task.
struct MapView { int8_t dz; int16_t px, py; bool ov; uint32_t rev; };
MapView g_view = {0, 0, 0, false, 0};

volatile uint8_t g_actKind = 0;        // 1 patient on board, 2 choose hospital, 3 handed over
volatile int8_t g_actIdx = 0;
volatile bool g_actBusy = false;       // a tap is being sent to the server
volatile uint32_t g_actFailAt = 0;

void requestAction(uint8_t kind, int8_t idx) {
  Lock l;
  if (g_actBusy) return;
  g_actKind = kind; g_actIdx = idx; g_actBusy = true;
}

static uint8_t lampCode(const char* s) {
  if (!strcmp(s, "red")) return 1;
  if (!strcmp(s, "yellow")) return 2;
  if (!strcmp(s, "green")) return 3;
  return 0;
}

// Called with the lock held.
void parseNav(JsonVariant v) {
  NavSnap& N = g_net.nav;
  if (!v.is<JsonObject>()) { N.active = false; return; }
  JsonObject o = v.as<JsonObject>();
  N = NavSnap();
  N.active = true;
  const char* ph = o["phase"] | "to_patient";
  N.phase = !strcmp(ph, "choose_hospital") ? 1 : !strcmp(ph, "to_hospital") ? 2 : 0;
  strlcpy(N.label, o["label"] | "Emergency", sizeof N.label);
  strlcpy(N.dest, o["dest"] | "", sizeof N.dest);
  N.mapRev = o["map_rev"] | 0;
  if (N.phase == 1) {
    const char* hs = o["hs"] | "loading";
    N.hs = !strcmp(hs, "ready") ? 1 : !strcmp(hs, "error") ? 2 : 0;
    for (JsonObject h : o["hospitals"].as<JsonArray>()) {
      if (N.nHosp >= 5) break;
      HospRow& r = N.hosp[N.nHosp++];
      strlcpy(r.name, h["n"] | "?", sizeof r.name);
      r.m = h["m"] | 0; r.s = h["s"] | 0;
    }
    if (N.hs == 1 && N.nHosp == 0) N.hs = 2;
    return;
  }
  N.haveRoute = !o["rem_m"].isNull();
  if (!N.haveRoute) return;
  N.remM = o["rem_m"] | 0; N.etaS = o["eta_s"] | 0;
  N.turn = o["turn"] | 0; N.turnM = o["turn_m"] | 0;
  strlcpy(N.text, o["text"] | "", sizeof N.text);
  strlcpy(N.street, o["street"] | "", sizeof N.street);
  N.arrive = o["arrive"] | false; N.approx = o["approx"] | false; N.off = o["off"] | false;
  if (o["light"].is<JsonObject>()) {
    JsonObject L = o["light"];
    N.haveLight = true;
    strlcpy(N.lightName, L["name"] | "", sizeof N.lightName);
    N.lightM = L["m"] | 0;
    N.lightOnRoute = L["on_route"] | false;
    N.lightState = lampCode(L["state"] | "off");
  }
}

// Sends the tap the person made. Runs in the network task.
void runAction() {
  char path[64], body[24];
  uint8_t kind = g_actKind; int8_t idx = g_actIdx;
  strcpy(body, "{}");
  if (kind == 1)      snprintf(path, sizeof path, "/api/nav/%s/pickup", g_id);
  else if (kind == 2) { snprintf(path, sizeof path, "/api/nav/%s/hospital", g_id); snprintf(body, sizeof body, "{\"i\":%d}", idx); }
  else                snprintf(path, sizeof path, "/api/nav/%s/complete", g_id);
  JsonDocument doc;
  int code = httpPostJson(path, body, doc);
  Serial.printf("[nav] action %u -> HTTP %d\n", kind, code);
  Lock l;
  if (code != 200) g_actFailAt = millis();
  g_actKind = 0; g_actBusy = false;
}

// Downloads the current map picture into the free buffer.
// Returns 0 = nothing new, 1 = a complete frame, 2 = a frame with blank tiles (the server is still downloading them: ask again soon).
int fetchMap() {
  int w;
  { Lock l;
    if (g_mapDecode != 0 && g_mapReady != 0) w = 0;
    else if (g_mapDecode != 1 && g_mapReady != 1) w = 1;
    else return 0; }
  uint32_t t0Map = millis();
  char url[160];
  MapView v;
  { Lock l; v = g_view; }
  snprintf(url, sizeof url, "%s/api/nav/%s/map.jpg?w=240&h=%d&dz=%d&px=%d&py=%d&ov=%d",
           SERVER_URL, g_id, NAV_MAP_H, v.dz, v.px, v.py, v.ov ? 1 : 0);
  http.setReuse(true);
  http.setTimeout(4000);
  if (!http.begin(secureClient, url)) return 0;
  http.addHeader("X-Device-Key", DEVICE_KEY);
  static const char* kHdr[] = {"X-Map-Partial"};
  http.collectHeaders(kHdr, 1);
  int code = http.GET();
  bool ok = false, part = false;
  if (code == 200) {
    int len = http.getSize();
    if (len > 0 && len <= MAP_BUF_MAX) {
      WiFiClient* st = http.getStreamPtr();
      int got = 0; uint32_t t0 = millis();
      while (got < len && millis() - t0 < 3500) {
        int n = st->readBytes(g_mapBuf[w] + got, len - got);
        if (n > 0) got += n;
        else if (!http.connected()) break;
        else vTaskDelay(1);
      }
      if (got == len) { Lock l; g_mapReady = w; g_mapLen = len; g_mapAt = millis(); ok = true; }
      part = http.header("X-Map-Partial").length() > 0;
    }
  }
  http.end();
  if (!ok) secureClient.stop();
  Serial.printf("[map] HTTP %d %u ms %s\n", code, (unsigned)(millis() - t0Map), ok ? (part ? "frame with blank tiles" : "frame ok") : "FAILED");
  return ok ? (part ? 2 : 1) : 0;
}
#endif

// Wi-Fi networks around us, for the server to turn into an approximate position when GPS has no fix.
// Runs in the network task (a scan takes about 1.5 s). Phone hotspots (locally administered addresses) are skipped.
static void scanAps() {
  int n = WiFi.scanNetworks(false, false, false, 120);
  g_apN = 0;
  for (int i = 0; i < n; i++) {
    int rssi = WiFi.RSSI(i);
    uint8_t* b = WiFi.BSSID(i);
    if (!b || rssi < -92 || (b[0] & 0x02)) continue;
    ApRec r; memcpy(r.mac, b, 6); r.rssi = (int8_t)rssi; r.ch = (uint8_t)WiFi.channel(i);
    int at = g_apN;
    if (g_apN < 12) g_apN++;
    else if (rssi <= g_aps[11].rssi) continue;
    else at = 11;
    while (at > 0 && g_aps[at - 1].rssi < r.rssi) { g_aps[at] = g_aps[at - 1]; at--; }
    g_aps[at] = r;
  }
  WiFi.scanDelete();
  g_apAt = millis();
  Serial.printf("[wifipos] scan saw %d networks, kept %u usable\n", n, (unsigned)g_apN);
}

void postLocation(uint32_t& nextIntervalMs) {
  GpsSnap g;
  { Lock l; g = g_gps; }

  bool wantAps = !g.fix && !g.hold && g_wifiOk && millis() > 6000;
  static uint32_t lastScan = 0;
  if (wantAps && (lastScan == 0 || millis() - lastScan > WIFI_SCAN_EVERY_MS)) { scanAps(); lastScan = millis(); }

  char course[24] = "";
  if (g.courseValid) snprintf(course, sizeof course, "\"course\":%.0f,", g.course);
  char body[1000];
  int len = snprintf(body, sizeof body,
           "{\"id\":\"%s\",\"lat\":%.6f,\"lng\":%.6f,\"speed_kmh\":%.1f,%s\"sats\":%d,\"hdop\":%.1f,\"fix\":%s,\"fw\":\"%s\"",
           g_id, g.fix ? g.lat : 0.0, g.fix ? g.lng : 0.0, g.speedKmh, course, g.sats, g.hdop,
           g.fix ? "true" : "false", g_fwId.c_str());
  if (wantAps && g_apN >= 2 && g_apAt && millis() - g_apAt < 40000UL && len > 0 && len < (int)sizeof body - 60) {
    len += snprintf(body + len, sizeof body - len, ",\"aps\":[");
    for (uint8_t i = 0; i < g_apN && len < (int)sizeof body - 60; i++) {
      const ApRec& a = g_aps[i];
      len += snprintf(body + len, sizeof body - len, "%s{\"m\":\"%02x:%02x:%02x:%02x:%02x:%02x\",\"r\":%d,\"c\":%u}",
                      i ? "," : "", a.mac[0], a.mac[1], a.mac[2], a.mac[3], a.mac[4], a.mac[5], a.rssi, a.ch);
    }
    len += snprintf(body + len, sizeof body - len, "]");
  }
  if (len > 0 && len < (int)sizeof body - 2) { body[len++] = '}'; body[len] = 0; }

  JsonDocument doc;
  int code = httpPostJson("/api/location", body, doc);

  Lock l;
  if (code == 200) {
    g_net.serverOk = true;
    g_net.authFail = false;
    g_net.okCount++;
    g_net.approved = doc["approved"] | false;
    strlcpy(g_net.reason, doc["reason"] | "", sizeof g_net.reason);
    {
      const char* ps = doc["pos"]["src"] | "";
      g_posSrc = !strcmp(ps, "gps") ? 1 : !strcmp(ps, "wifi") ? 2 : !strcmp(ps, "manual") ? 3 : !strcmp(ps, "last") ? 4 : 0;
      g_posAcc = (uint16_t)(doc["pos"]["acc"] | 0);
      g_wifiOk = doc["wifi_ok"] | true;
    }
    g_net.pinRev = doc["map_rev"] | 0;
    g_net.haveNear = doc["nearest"].is<JsonObject>();
    if (g_net.haveNear) {
      strlcpy(g_net.nearName, doc["nearest"]["name"] | "?", sizeof g_net.nearName);
      g_net.nearDist = doc["nearest"]["dist_m"] | 0.0f;
      g_net.nearActive = doc["nearest"]["active"] | false;
    } else {
      g_net.nearActive = false;
    }
#if TOUCH_ENABLED
    parseNav(doc["nav"]);
#endif
    nextIntervalMs = doc["next_post_ms"] | 1000;
    Serial.printf("[net] ok approved=%d fix=%d pos=%u/%um near=%s %.1fm active=%d reason=%s\n", g_net.approved, g.fix,
                  (unsigned)g_posSrc, (unsigned)g_posAcc, g_net.haveNear ? g_net.nearName : "-", g_net.nearDist, g_net.nearActive, g_net.reason);
  } else {
    g_net.serverOk = false;
    g_net.failCount++;
    g_net.authFail = (code == 401);
    nextIntervalMs = 2000;
    Serial.printf("[net] post failed: HTTP %d\n", code);
  }
}

// While not connected, every 15 s say why: is the hotspot even visible to the ESP32, on which channel, how strong.
static const char* wifiStatusName(int s) {
  switch (s) {
    case 0: return "idle";
    case 1: return "network not found";
    case 3: return "connected";
    case 4: return "connect failed (usually a wrong password)";
    case 5: return "connection lost";
    case 6: return "disconnected";
    default: return "other";
  }
}

static void wifiDiag() {
  static uint32_t last = 0;
  if (last && millis() - last < 15000UL) return;
  last = millis();
  Serial.printf("[wifi] not connected, status %d = %s\n", WiFi.status(), wifiStatusName(WiFi.status()));
  int n = WiFi.scanNetworks(false, true);
  Serial.printf("[wifi] scan sees %d networks (2.4 GHz only; a 5 GHz-only hotspot is invisible)\n", n);
  for (size_t k = 0; k < sizeof(WIFI_NETWORKS) / sizeof(WIFI_NETWORKS[0]); k++) {
    bool seen = false;
    for (int i = 0; i < n && !seen; i++) {
      if (strcmp(WiFi.SSID(i).c_str(), WIFI_NETWORKS[k].ssid) == 0) {
        seen = true;
        Serial.printf("[wifi] '%s' is VISIBLE: channel %d, %d dBm%s\n", WIFI_NETWORKS[k].ssid, WiFi.channel(i), WiFi.RSSI(i),
                      WiFi.RSSI(i) < -80 ? " (very weak, move the phone closer)" : "");
      }
    }
    if (!seen) Serial.printf("[wifi] '%s' is NOT visible: hotspot off, name typed wrong, or it is 5 GHz only\n", WIFI_NETWORKS[k].ssid);
  }
  for (int i = 0; i < n && i < 8; i++)
    Serial.printf("[wifi]   seen: '%s' ch %d %d dBm %s\n", WiFi.SSID(i).c_str(), WiFi.channel(i), WiFi.RSSI(i),
                  WiFi.encryptionType(i) == WIFI_AUTH_OPEN ? "open" : "secured");
  WiFi.scanDelete();
}

void netTask(void*) {
  secureClient.setInsecure();   // demo: encrypted, but the server certificate is not verified
  for (size_t i = 0; i < sizeof(WIFI_NETWORKS) / sizeof(WIFI_NETWORKS[0]); i++)
    wifiMulti.addAP(WIFI_NETWORKS[i].ssid, WIFI_NETWORKS[i].pass);

#if TOUCH_ENABLED
  for (int i = 0; i < 2; i++) g_mapBuf[i] = (uint8_t*)malloc(MAP_BUF_MAX);
  if (!g_mapBuf[0] || !g_mapBuf[1]) Serial.println("[nav] not enough memory for the map picture");
  uint32_t lastMapAt = 0;
  int32_t lastMapRev = -1;
  uint8_t mapTries = 0;
  bool mapRetry = false;                 // last picture was incomplete or failed: ask again soon
#endif
  bool registered = false, wasUp = false;
  uint32_t nextPost = 0, lastOk = millis(), lastReg = 0;
  uint32_t lastFw = millis() - (FW_CHECK_EVERY_MS - FW_FIRST_CHECK_MS);
  uint32_t interval = 1000;
  for (;;) {
    if (WiFi.status() != WL_CONNECTED) {
      { Lock l; g_net.wifi = false; g_net.serverOk = false; }
      secureClient.stop();
      if (wasUp) { wasUp = false; Serial.println("[wifi] connection lost"); }
      if (wifiMulti.run(10000) != WL_CONNECTED) wifiDiag();
      vTaskDelay(pdMS_TO_TICKS(200));
      continue;
    }
    if (!wasUp) {
      wasUp = true;
      Serial.printf("[wifi] connected to '%s', ip %s, %d dBm\n", WiFi.SSID().c_str(), WiFi.localIP().toString().c_str(), WiFi.RSSI());
    }
    { Lock l; g_net.wifi = true; }

    uint32_t now = millis();
    if (!registered && now - lastReg > 5000) {
      lastReg = now;
      registered = doRegister();
    }
#if TOUCH_ENABLED
    if (g_actBusy) { runAction(); nextPost = millis(); now = millis(); }   // a tap goes first, then refresh at once
#endif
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
#if TOUCH_ENABLED
    {
      bool want, near; int32_t rev;
      { Lock l;
        bool job = g_net.nav.active, pin = !job && g_posSrc == 3;           // a job, or just a pin set by HQ: both show the map
        want = g_net.approved && g_net.serverOk && ((job && g_net.nav.phase != 1) || pin);
        rev = (job ? g_net.nav.mapRev : g_net.pinRev) ^ (int32_t)(g_view.rev * 2654435761u); near = g_net.nearActive; }
      if (!want) lastMapRev = -1;
      else if (g_mapBuf[0] && g_mapBuf[1] && rev != lastMapRev &&
               millis() - lastMapAt >= (mapRetry ? 800UL : (near ? 2500UL : 900UL))) {
        lastMapAt = millis();
        int r = fetchMap();
        if (r == 1) { lastMapRev = rev; mapRetry = false; mapTries = 0; }
        else if (++mapTries >= 6) { if (r == 2) lastMapRev = rev; mapRetry = false; mapTries = 0; }   // give up fast retries (tile server down)
        else mapRetry = true;            // blank tiles or a failed download: try again after 0.8 s
      }
    }
#endif
    if (millis() - lastFw >= FW_CHECK_EVERY_MS) {
      lastFw = millis();
      bool skip;
      { Lock l; skip = !g_net.serverOk || g_net.nearActive || g_net.nav.active; }   // never update while holding a light green or on a job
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
  else if (!g.fix && !g.hold && g_posSrc == 2) { big = "WIFI POS"; snprintf(detail, sizeof detail, "~%um, GPS searching", (unsigned)(g_posAcc > 999 ? 999 : g_posAcc)); bg = C_AMBER; }
  else if (!g.fix && !g.hold && g_posSrc == 3 && n.nearActive) { big = "PRIORITY"; strcpy(detail, "Light turning green (pin)"); bg = C_GREEN; }
  else if (!g.fix && !g.hold && g_posSrc == 3) { big = "PINNED POS"; strcpy(detail, "Set by HQ, no GPS"); bg = C_AMBER; }
  else if (!g.fix && g.hold) { big = "GPS WEAK";    gpsWhyText(g, detail, sizeof detail); bg = C_AMBER; }
  else if (millis() > 8000 && !g.fix && (g.why == GW_NODATA || g.why == GW_GARBAGE || g.why == GW_STOPPED))
                             { big = "NO GPS DATA"; gpsWhyText(g, detail, sizeof detail); bg = C_RED; }
  else if (!g.fix)           { big = "NO GPS FIX";  gpsWhyText(g, detail, sizeof detail); bg = C_AMBER; }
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
  snprintf(buf, sizeof buf, "SAT %d/%d HDOP %.1f", g.sats, g.satsView, g.hdop); drawFld(F_SAT, buf, C_TEXT, C_BG);
  snprintf(buf, sizeof buf, "ok %lu  fail %lu  %s", (unsigned long)n.okCount, (unsigned long)n.failCount,
           n.wifi ? WiFi.localIP().toString().c_str() : "no ip");
  drawFld(F_FOOT, buf, C_DIM, C_BG);
}

#if TOUCH_ENABLED
#include "nav_ui.h"
#endif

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
  {
    esp_reset_reason_t rr = esp_reset_reason();
    Serial.printf("\nreset reason %d (%s)\n", (int)rr, rr == ESP_RST_BROWNOUT ? "BROWNOUT: the power supply sagged, check wiring / USB cable / port"
                                                    : rr == ESP_RST_POWERON ? "power on" : rr == ESP_RST_SW ? "software restart"
                                                    : rr == ESP_RST_PANIC ? "crash" : "other");
  }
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
  navInit();
  tft.setTextSize(1); tft.setTextColor(C_DIM, C_BG);
  if (TOUCH_BOOT_RECAL && g_touchOk) { tft.setCursor(10, 190); tft.print("Hold the screen now to recalibrate touch"); }
#endif

  fwInit();
  gpsStart();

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

#if TOUCH_ENABLED
  navLoop();
  if (g_ui != UI_IDLE) { delay(2); return; }       // a navigation screen is showing
#endif

  static uint32_t lastDraw = 0;
  if (millis() - lastDraw >= 250) {
    lastDraw = millis();
    drawScreen();
  }
  delay(2);
}
