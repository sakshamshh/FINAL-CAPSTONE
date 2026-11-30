// GPS diagnostic for the L89HA on ESP32 (Serial2). READ-ONLY: it never sends anything to the GPS.
// Wiring: GPS TX -> GPIO16, GPS RX -> GPIO17, VCC -> 3V3, GND -> GND.
// Open Serial Monitor at 115200. Take the board OUTSIDE (or to an open window) with the GPS patch facing the sky.
// Every 30 s it prints a block between ===REPORT=== and ===END=== : paste that block back.

#include <Arduino.h>

#define GPS_RX_PIN 16
#define GPS_TX_PIN 17
#define REPORT_EVERY_MS 30000UL

struct Sat { char talker[3]; uint8_t prn; uint8_t snr; uint32_t seen; };
Sat sats[64];
int nSats = 0;

uint32_t bytesTotal = 0, linesOk = 0, linesBad = 0, nGGA = 0, nRMC = 0, nGSV = 0, nGSA = 0;
uint32_t startMs = 0, firstSentenceMs = 0, firstFixMs = 0, lastFixMs = 0, lastByteMs = 0;
int ggaQuality = 0, ggaSats = 0, gsaMode = 1;
float ggaHdop = 99.9f, ggaAlt = 0, gsaPdop = 99.9f;
char rmcStatus = 'V';
double lat = 0, lng = 0;
int utcH = -1, utcM = 0, utcS = 0;
long baudUsed = 0;
bool pinsSwapped = false;
char talkersSeen[40] = "";

char line[160];
int lineLen = 0;

static int hexv(char c) { if (c >= '0' && c <= '9') return c - '0'; if (c >= 'A' && c <= 'F') return c - 'A' + 10; if (c >= 'a' && c <= 'f') return c - 'a' + 10; return -1; }

bool checksumOk(const char* s) {
  // s starts with '$', has '*HH'
  const char* star = strchr(s, '*');
  if (!star || star - s < 2) return false;
  uint8_t x = 0;
  for (const char* p = s + 1; p < star; p++) x ^= (uint8_t)*p;
  int h = hexv(star[1]), l = hexv(star[2]);
  if (h < 0 || l < 0) return false;
  return x == (uint8_t)(h * 16 + l);
}

int splitFields(char* s, char** f, int maxf) {
  int n = 0;
  f[n++] = s;
  for (char* p = s; *p && n < maxf; p++) {
    if (*p == ',' || *p == '*') { *p = 0; f[n++] = p + 1; }
  }
  return n;
}

double nmeaToDeg(const char* v, const char* hemi) {
  if (!v || !*v) return 0;
  double raw = atof(v);
  int deg = (int)(raw / 100);
  double d = deg + (raw - deg * 100) / 60.0;
  if (hemi && (hemi[0] == 'S' || hemi[0] == 'W')) d = -d;
  return d;
}

void noteTalker(const char* t) {
  if (strstr(talkersSeen, t)) return;
  if (strlen(talkersSeen) + 4 < sizeof talkersSeen) { strcat(talkersSeen, t); strcat(talkersSeen, " "); }
}

void updateSat(const char* talker, int prn, int snr) {
  for (int i = 0; i < nSats; i++)
    if (sats[i].prn == prn && sats[i].talker[0] == talker[0] && sats[i].talker[1] == talker[1]) {
      sats[i].snr = snr; sats[i].seen = millis(); return;
    }
  if (nSats < 64) { sats[nSats].talker[0] = talker[0]; sats[nSats].talker[1] = talker[1]; sats[nSats].talker[2] = 0; sats[nSats].prn = prn; sats[nSats].snr = snr; sats[nSats].seen = millis(); nSats++; }
}

void handleLine(char* s) {
  if (s[0] != '$') { linesBad++; return; }
  if (!checksumOk(s)) { linesBad++; return; }
  linesOk++;
  if (!firstSentenceMs) firstSentenceMs = millis();
  char t[3] = {s[1], s[2], 0};
  char type[4] = {s[3], s[4], s[5], 0};
  noteTalker(t);
  char* f[24];
  int n = splitFields(s + 7, f, 24);   // s+7 = first field after "$GPGGA,"
  if (!strcmp(type, "GGA") && n >= 10) {
    nGGA++;
    if (strlen(f[0]) >= 6) { utcH = (f[0][0]-'0')*10 + f[0][1]-'0'; utcM = (f[0][2]-'0')*10 + f[0][3]-'0'; utcS = (f[0][4]-'0')*10 + f[0][5]-'0'; }
    ggaQuality = atoi(f[5]);
    ggaSats = atoi(f[6]);
    ggaHdop = *f[7] ? atof(f[7]) : 99.9f;
    ggaAlt = atof(f[8]);
    if (ggaQuality > 0) {
      lat = nmeaToDeg(f[1], f[2]); lng = nmeaToDeg(f[3], f[4]);
      lastFixMs = millis();
      if (!firstFixMs) firstFixMs = millis();
    }
  } else if (!strcmp(type, "RMC") && n >= 3) {
    nRMC++;
    rmcStatus = f[1][0] ? f[1][0] : 'V';
  } else if (!strcmp(type, "GSA") && n >= 16) {
    nGSA++;
    gsaMode = atoi(f[1]);
    gsaPdop = *f[14] ? atof(f[14]) : 99.9f;
  } else if (!strcmp(type, "GSV") && n >= 3) {
    nGSV++;
    for (int i = 3; i + 3 < n; i += 4) {
      int prn = atoi(f[i]);
      if (prn <= 0) continue;
      updateSat(t, prn, *f[i + 3] ? atoi(f[i + 3]) : 0);
    }
  }
}

void feed(char c) {
  bytesTotal++;
  lastByteMs = millis();
  if (c == '$') lineLen = 0;
  if (c == '\n' || c == '\r') {
    if (lineLen > 6) { line[lineLen] = 0; handleLine(line); }
    lineLen = 0;
    return;
  }
  if (lineLen < (int)sizeof(line) - 1) line[lineLen++] = c;
  else lineLen = 0;
}

// ---- autodetect ----
// returns number of valid NMEA sentences heard in 'ms' on this baud/pin combination; rawBytes gets total bytes
int probe(long baud, int rx, int tx, uint32_t ms, uint32_t& rawBytes) {
  Serial2.end();
  delay(30);
  Serial2.setRxBufferSize(1024);
  Serial2.begin(baud, SERIAL_8N1, rx, tx);
  uint32_t t0 = millis();
  rawBytes = 0;
  uint32_t okBefore = linesOk;
  while (millis() - t0 < ms) {
    while (Serial2.available()) { feed((char)Serial2.read()); rawBytes++; }
    delay(1);
  }
  return (int)(linesOk - okBefore);
}

void detect() {
  const long bauds[] = {9600, 115200, 38400, 57600, 19200, 4800, 230400};
  Serial.println("Looking for the GPS (about 25 s)...");
  uint32_t raw;
  int bestRaw = 0;
  for (int pass = 0; pass < 2; pass++) {
    int rx = pass == 0 ? GPS_RX_PIN : GPS_TX_PIN;
    int tx = pass == 0 ? GPS_TX_PIN : GPS_RX_PIN;
    for (unsigned i = 0; i < sizeof(bauds) / sizeof(bauds[0]); i++) {
      int ok = probe(bauds[i], rx, tx, pass == 0 ? 2200 : 1500, raw);
      Serial.printf("  %s pins, %ld baud: %lu bytes, %d valid sentences\n", pass == 0 ? "normal" : "SWAPPED", bauds[i], (unsigned long)raw, ok);
      if ((int)raw > bestRaw) bestRaw = raw;
      if (ok > 0) { baudUsed = bauds[i]; pinsSwapped = (pass == 1); return; }
    }
    if (pass == 0) Serial.println("  nothing on the normal wiring, trying TX/RX swapped...");
  }
  baudUsed = 0;
}

// ---- report ----
int satsInView() { return nSats; }
void satStats(int& tracked, int& ge25, int& ge35, int& bestSnr, float& top4) {
  tracked = ge25 = ge35 = bestSnr = 0;
  int top[4] = {0, 0, 0, 0};
  uint32_t now = millis();
  for (int i = 0; i < nSats; i++) {
    if (now - sats[i].seen > 6000) continue;     // stale entries ignored
    int s = sats[i].snr;
    if (s > 0) tracked++;
    if (s >= 25) ge25++;
    if (s >= 35) ge35++;
    if (s > bestSnr) bestSnr = s;
    for (int k = 0; k < 4; k++) if (s > top[k]) { for (int j = 3; j > k; j--) top[j] = top[j - 1]; top[k] = s; break; }
  }
  top4 = (top[0] + top[1] + top[2] + top[3]) / 4.0f;
}

const char* verdict() {
  uint32_t now = millis();
  if (baudUsed == 0 && bytesTotal == 0)
    return "NO DATA AT ALL. The GPS is not talking: check 3V3 and GND at the GPS pins with a multimeter (should read 3.3 V), "
           "re-seat TX->GPIO16, and if you shorted VCC/GND earlier the module may be dead.";
  if (baudUsed == 0)
    return "BYTES BUT NO VALID NMEA. Wrong baud rate, noisy/loose wire, or a damaged module. Re-seat the wires, keep them short.";
  if (pinsSwapped)
    return "WIRING SWAPPED: data only arrives with TX/RX reversed. Swap the two signal wires (GPS TX to GPIO16, GPS RX to GPIO17).";
  if (now - lastByteMs > 3000)
    return "DATA STOPPED. The GPS went quiet: brown-out or loose power wire.";
  int tracked, g25, g35, best; float top4;
  satStats(tracked, g25, g35, best, top4);
  if (ggaQuality > 0 && gsaMode >= 2 && now - lastFixMs < 3000) {
    if (ggaSats >= 4 && ggaHdop <= 6.0f) return "GOOD. The GPS has a fix the server will accept.";
    return "FIX BUT WEAK. The GPS has a position, but too few satellites or HDOP too high for the server (needs 4+ sats and HDOP 6 or less). Move to a more open spot.";
  }
  if (nSats == 0 && nGSV == 0)
    return "TALKING BUT NO SATELLITES LISTED YET. Normal in the first 10-20 s after power-up; if it persists the antenna sees no sky.";
  if (tracked == 0)
    return "SATELLITES KNOWN BUT NONE TRACKED. Signal is zero: the patch antenna cannot see the sky. Go outdoors, patch facing up.";
  if (g25 < 3)
    return "SIGNAL TOO WEAK (fewer than 3 satellites above 25 dB-Hz). Indoors, under a roof, or the patch is blocked. Go outside / put it on a dashboard in the open.";
  return "SIGNAL OK BUT NO FIX YET. Satellites are strong enough; keep still for a minute (cold start can take 30-90 s, first start after a long time off can take longer).";
}

void printReport() {
  int tracked, g25, g35, best; float top4;
  satStats(tracked, g25, g35, best, top4);
  uint32_t now = millis();
  Serial.println("===REPORT===");
  Serial.printf("uptime_s=%lu\n", (unsigned long)((now - startMs) / 1000));
  Serial.printf("baud=%ld pins=%s\n", baudUsed, pinsSwapped ? "SWAPPED" : "normal");
  Serial.printf("bytes=%lu sentences_ok=%lu bad_checksum=%lu\n", (unsigned long)bytesTotal, (unsigned long)linesOk, (unsigned long)linesBad);
  Serial.printf("GGA=%lu RMC=%lu GSA=%lu GSV=%lu talkers=%s\n", (unsigned long)nGGA, (unsigned long)nRMC, (unsigned long)nGSA, (unsigned long)nGSV, talkersSeen);
  Serial.printf("first_sentence_after_s=%.1f\n", firstSentenceMs ? (firstSentenceMs - startMs) / 1000.0 : -1.0);
  Serial.printf("fix_quality=%d fix_mode=%d rmc=%c sats_used=%d hdop=%.1f pdop=%.1f\n", ggaQuality, gsaMode, rmcStatus, ggaSats, ggaHdop, gsaPdop);
  Serial.printf("time_to_first_fix_s=%.1f\n", firstFixMs ? (firstFixMs - startMs) / 1000.0 : -1.0);
  if (ggaQuality > 0) Serial.printf("position=%.6f,%.6f alt=%.1f m\n", lat, lng, ggaAlt);
  Serial.printf("sats_in_view=%d tracked=%d snr>=25:%d snr>=35:%d best=%d top4_avg=%.1f\n", satsInView(), tracked, g25, g35, best, top4);
  Serial.print("per_satellite: ");
  for (int i = 0; i < nSats; i++) if (now - sats[i].seen < 6000) Serial.printf("%s%d:%d ", sats[i].talker, sats[i].prn, sats[i].snr);
  Serial.println();
  Serial.printf("VERDICT: %s\n", verdict());
  Serial.println("===END===");
}

void setup() {
  Serial.begin(115200);
  delay(500);
  Serial.println();
  Serial.println("GPS diagnostic (read-only). Take the board outside with the GPS patch facing the sky.");
  startMs = millis();
  detect();
  if (baudUsed) Serial.printf("Found NMEA at %ld baud%s.\n", baudUsed, pinsSwapped ? " (wires are SWAPPED)" : "");
  else Serial.println("No valid NMEA found on any baud rate.");
  printReport();
}

void loop() {
  static uint32_t lastRep = millis(), lastLine = 0;
  while (Serial2.available()) feed((char)Serial2.read());
  uint32_t now = millis();
  if (now - lastLine > 2000) {
    lastLine = now;
    int tracked, g25, g35, best; float top4;
    satStats(tracked, g25, g35, best, top4);
    Serial.printf("[%3lus] bytes=%lu ok=%lu bad=%lu | fix=%d sats=%d hdop=%.1f | view=%d tracked=%d strong=%d best=%d\n",
                  (unsigned long)((now - startMs) / 1000), (unsigned long)bytesTotal, (unsigned long)linesOk, (unsigned long)linesBad,
                  ggaQuality, ggaSats, ggaHdop, satsInView(), tracked, g25, best);
  }
  if (now - lastRep > REPORT_EVERY_MS) { lastRep = now; printReport(); }
}
