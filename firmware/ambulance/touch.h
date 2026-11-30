#pragma once
// ============================================================
//  Touch panel (XPT2046, on the display's SPI bus) + automatic calibration
//  Library: "XPT2046_Touchscreen" by Paul Stoffregen (Library Manager)
//
//  Calibration is 9 taps on a 3 x 3 grid and runs by itself on the first boot only. After that it is stored in the
//  chip's memory and survives reboots, power cuts and Wi-Fi updates. It runs again only if you
//    - hold a finger on the screen for 1.5 s while "AMBULANCE UNIT" is showing at boot, or
//    - set TOUCH_RECALIBRATE to 1 in config.h for one boot, or
//    - change TFT_ROTATION / TFT_MADCTL_XOR (the calibration belongs to one orientation).
//  Holding the main screen can also be switched on with TOUCH_HOLD_RECAL (off by default).
// ============================================================
#include <XPT2046_Touchscreen.h>
#include <Preferences.h>
#include <math.h>

void pollGps();   // defined in ambulance.ino: keep the GPS fed while we wait for fingers

struct TouchCal {
  float a, b, c;      // screen x = a*rawX + b*rawY + c
  float d, e, f;      // screen y = d*rawX + e*rawY + f
  uint32_t sig;       // rotation the calibration was made for
  uint32_t magic;
};
static const uint32_t TOUCH_MAGIC = 0x7C41B002UL;
static const uint32_t TOUCH_SIG = ((uint32_t)TFT_ROTATION << 8) | (uint32_t)TFT_MADCTL_XOR;

XPT2046_Touchscreen ts(TOUCH_CS_PIN);
TouchCal g_cal;
bool g_touchOk = false;       // a valid calibration is loaded

// ---------- loading / saving ----------
static void touchPrintCal(const char* how) {
  Serial.printf("[touch] cal %s: a=%.5f b=%.5f c=%.2f d=%.5f e=%.5f f=%.2f\n",
                how, g_cal.a, g_cal.b, g_cal.c, g_cal.d, g_cal.e, g_cal.f);
}

void touchBegin() {
  ts.begin();
  Preferences p;
  TouchCal c;
  memset(&c, 0, sizeof c);
  if (p.begin("touch", true)) {
    size_t n = p.getBytes("cal", &c, sizeof c);
    p.end();
    if (n == sizeof c && c.magic == TOUCH_MAGIC && c.sig == TOUCH_SIG) { g_cal = c; g_touchOk = true; }
  }
  const char* how = "loaded from memory";
#ifdef TOUCH_DEFAULT_CAL
  if (!g_touchOk) {
    const float d[6] = TOUCH_DEFAULT_CAL;
    g_cal.a = d[0]; g_cal.b = d[1]; g_cal.c = d[2]; g_cal.d = d[3]; g_cal.e = d[4]; g_cal.f = d[5];
    g_cal.sig = TOUCH_SIG; g_cal.magic = TOUCH_MAGIC;
    g_touchOk = true; how = "built-in default";
  }
#endif
  if (g_touchOk) touchPrintCal(how);
  else Serial.println("[touch] no calibration stored, will run setup");
}

// Writes the calibration and reads it straight back, so the log says whether it really stuck.
bool touchSave() {
  Preferences p;
  bool ok = false;
  if (p.begin("touch", false)) {
    size_t w = p.putBytes("cal", &g_cal, sizeof g_cal);
    TouchCal back;
    memset(&back, 0, sizeof back);
    size_t r = p.getBytes("cal", &back, sizeof back);
    p.end();
    ok = (w == sizeof g_cal && r == sizeof back && memcmp(&back, &g_cal, sizeof back) == 0);
  }
  Serial.printf("[touch] save %s\n", ok ? "verified (kept across reboots)" : "FAILED (works until power-off only)");
  return ok;
}

// ---------- reading ----------
// Screen position of the finger, in the current rotation. False when nothing is pressed.
bool touchRead(int16_t& x, int16_t& y) {
  if (!g_touchOk || !ts.touched()) return false;
  TS_Point p = ts.getPoint();
  float fx = g_cal.a * p.x + g_cal.b * p.y + g_cal.c;
  float fy = g_cal.d * p.x + g_cal.e * p.y + g_cal.f;
  int ix = (int)(fx + (fx < 0 ? -0.5f : 0.5f)), iy = (int)(fy + (fy < 0 ? -0.5f : 0.5f));
  if (ix < 0) ix = 0;
  if (iy < 0) iy = 0;
  if (ix > tft.width() - 1) ix = tft.width() - 1;
  if (iy > tft.height() - 1) iy = tft.height() - 1;
  x = (int16_t)ix; y = (int16_t)iy;
  return true;
}

// True when a finger stays on the start-up screen for needMs within windowMs. Only used once
// calibrated, so a loose touch wire can never trap the unit in setup screens.
bool touchBootHold(uint32_t windowMs, uint32_t needMs) {
  uint32_t t0 = millis(), downSince = 0;
  while (millis() - t0 < windowMs) {
    pollGps();
    if (ts.touched()) {
      if (!downSince) downSince = millis();
      if (millis() - downSince >= needMs) return true;
    } else {
      downSince = 0;
    }
    delay(20);
  }
  return false;
}

// True once a finger has been held down for TOUCH_HOLD_CAL_MS. Only works once calibrated.
bool touchHeld() {
  static uint32_t downSince = 0, lastPoll = 0;
  if (!g_touchOk || millis() - lastPoll < 40) return false;
  lastPoll = millis();
  if (!ts.touched()) { downSince = 0; return false; }
  if (!downSince) downSince = millis();
  if (millis() - downSince >= TOUCH_HOLD_CAL_MS) { downSince = 0; return true; }
  return false;
}

// ---------- helpers for the setup screens ----------
static void touchWaitRelease() {
  uint32_t quiet = millis(), start = millis();
  while (millis() - quiet < 150 && millis() - start < 2000) {
    pollGps();
    if (ts.touched()) quiet = millis();
    delay(5);
  }
}

// 1 = good sample, 0 = too short or too shaky (ask again), -1 = nobody touched within timeoutMs
static int touchSample(double& rx, double& ry, uint32_t timeoutMs) {
  uint32_t t0 = millis();
  while (!ts.touched()) {
    if (millis() - t0 > timeoutMs) return -1;
    pollGps();
    delay(5);
  }
  int xs[14], ys[14], n = 0;
  while (n < 14 && ts.touched()) {
    TS_Point p = ts.getPoint();
    xs[n] = p.x; ys[n] = p.y; n++;
    delay(8);
  }
  if (n < 8) return 0;
  int sx[14], sy[14];
  for (int i = 0; i < n; i++) { sx[i] = xs[i]; sy[i] = ys[i]; }
  for (int i = 1; i < n; i++) {                        // insertion sort for the medians
    int vx = sx[i], vy = sy[i], j = i - 1;
    while (j >= 0 && sx[j] > vx) { sx[j + 1] = sx[j]; j--; }
    sx[j + 1] = vx;
    j = i - 1;
    while (j >= 0 && sy[j] > vy) { sy[j + 1] = sy[j]; j--; }
    sy[j + 1] = vy;
  }
  int mx = sx[n / 2], my = sy[n / 2], cnt = 0;
  double sumx = 0, sumy = 0;
  for (int i = 0; i < n; i++)
    if (abs(xs[i] - mx) < 120 && abs(ys[i] - my) < 120) { sumx += xs[i]; sumy += ys[i]; cnt++; }
  if (cnt < 6) return 0;
  rx = sumx / cnt; ry = sumy / cnt;
  return 1;
}

static bool solve3(double M[3][3], const double v[3], double out[3]) {
  double det = M[0][0] * (M[1][1] * M[2][2] - M[1][2] * M[2][1])
             - M[0][1] * (M[1][0] * M[2][2] - M[1][2] * M[2][0])
             + M[0][2] * (M[1][0] * M[2][1] - M[1][1] * M[2][0]);
  if (fabs(det) < 1e-3) return false;
  for (int k = 0; k < 3; k++) {
    double T[3][3];
    for (int r = 0; r < 3; r++)
      for (int c = 0; c < 3; c++) T[r][c] = (c == k) ? v[r] : M[r][c];
    double dk = T[0][0] * (T[1][1] * T[2][2] - T[1][2] * T[2][1])
              - T[0][1] * (T[1][0] * T[2][2] - T[1][2] * T[2][0])
              + T[0][2] * (T[1][0] * T[2][1] - T[1][1] * T[2][0]);
    out[k] = dk / det;
  }
  return true;
}

// Least-squares fit of screen = A * raw + offset over all points. Returns the worst error in pixels.
static bool touchFit(const double* rx, const double* ry, const int* tx, const int* ty, int n, TouchCal& out, float& maxErr) {
  double minx = rx[0], maxx = rx[0], miny = ry[0], maxy = ry[0];
  for (int i = 1; i < n; i++) {
    if (rx[i] < minx) minx = rx[i];
    if (rx[i] > maxx) maxx = rx[i];
    if (ry[i] < miny) miny = ry[i];
    if (ry[i] > maxy) maxy = ry[i];
  }
  if ((maxx - minx) + (maxy - miny) < 1500) return false;     // every tap landed in the same place
  double S[3][3] = {{0, 0, 0}, {0, 0, 0}, {0, 0, 0}}, bx[3] = {0, 0, 0}, by[3] = {0, 0, 0};
  for (int i = 0; i < n; i++) {
    double r[3] = {rx[i], ry[i], 1.0};
    for (int a = 0; a < 3; a++) {
      for (int b = 0; b < 3; b++) S[a][b] += r[a] * r[b];
      bx[a] += r[a] * tx[i];
      by[a] += r[a] * ty[i];
    }
  }
  double X[3], Y[3];
  double S2[3][3];
  memcpy(S2, S, sizeof S);
  if (!solve3(S, bx, X) || !solve3(S2, by, Y)) return false;
  out.a = (float)X[0]; out.b = (float)X[1]; out.c = (float)X[2];
  out.d = (float)Y[0]; out.e = (float)Y[1]; out.f = (float)Y[2];
  maxErr = 0;
  for (int i = 0; i < n; i++) {
    double px = X[0] * rx[i] + X[1] * ry[i] + X[2], py = Y[0] * rx[i] + Y[1] * ry[i] + Y[2];
    float e = (float)sqrt((px - tx[i]) * (px - tx[i]) + (py - ty[i]) * (py - ty[i]));
    if (e > maxErr) maxErr = e;
  }
  return true;
}

static void touchCross(int x, int y, uint16_t col) {
  tft.drawFastHLine(x - 14, y, 29, col);
  tft.drawFastVLine(x, y - 14, 29, col);
  tft.drawCircle(x, y, 7, col);
}

static void touchTitle(const char* l1, const char* l2) {
  tft.fillRect(0, 50, tft.width(), 80, 0x0000);
  tft.setTextColor(0xFFFF, 0x0000);
  tft.setTextSize(2);
  tft.setCursor(10, 58);  tft.print(l1);
  tft.setTextSize(1);
  tft.setTextColor(0x8410, 0x0000);
  tft.setCursor(10, 86);  tft.print(l2);
}

// Nine taps on a 3 x 3 grid (corners, edges, middle). Returns false if nobody answered or it never got accurate.
static bool touchCalibrate(bool unattended) {
  const int W = tft.width(), H = tft.height(), M = 24;
  const int gx[3] = {M, W / 2, W - M}, gy[3] = {M, H / 2, H - M};
  int tx[9], ty[9];
  for (int j = 0; j < 3; j++) for (int i = 0; i < 3; i++) { tx[j * 3 + i] = gx[i]; ty[j * 3 + i] = gy[j]; }
  for (int attempt = 0; attempt < 3; attempt++) {
    double rx[9], ry[9];
    tft.fillScreen(0x0000);
    for (int i = 0; i < 9; i++) {
      bool got = false;
      for (int tries = 0; tries < 4 && !got; tries++) {
        char step[24];
        snprintf(step, sizeof step, "Step %d of 9", i + 1);
        touchTitle("TOUCH SETUP", tries ? "Press a little firmer and hold" : "Press and hold the white cross");
        tft.setTextSize(1); tft.setTextColor(0x8410, 0x0000); tft.setCursor(10, 100); tft.print(step);
        touchCross(tx[i], ty[i], 0xFFFF);
        touchWaitRelease();
        int r = touchSample(rx[i], ry[i], (i == 0 && unattended) ? TOUCH_AUTO_WAIT_MS : 60000UL);
        if (r < 0) {
          tft.fillScreen(0x0000);
          touchTitle("NO TOUCH SEEN", "Skipping. Will ask again next boot");
          delay(1800);
          return false;
        }
        if (r == 1) got = true;
      }
      if (!got) return false;
      tft.fillCircle(tx[i], ty[i], 6, 0x07E0);
      delay(250);
      touchCross(tx[i], ty[i], 0x0000);
      tft.fillCircle(tx[i], ty[i], 6, 0x0000);
    }
    TouchCal c;
    float err = 0;
    if (touchFit(rx, ry, tx, ty, 9, c, err) && err <= TOUCH_MAX_ERR_PX) {
      c.sig = TOUCH_SIG; c.magic = TOUCH_MAGIC;
      g_cal = c; g_touchOk = true;
      Serial.printf("[touch] calibrated, worst error %.1f px\n", err);
      touchPrintCal("new");
      touchSave();
      char l[32];
      snprintf(l, sizeof l, "Worst error %.0f px", err);
      tft.fillScreen(0x0000);
      touchTitle("CALIBRATED", l);
      delay(900);
      return true;
    }
    Serial.printf("[touch] attempt %d rejected, error %.1f px\n", attempt + 1, err);
    tft.fillScreen(0x0000);
    touchTitle("NOT ACCURATE", "Let's do that again");
    delay(1500);
  }
  return false;
}

// Draw with your finger. REDO runs the calibration again, DONE carries on. Returns true for REDO.
static bool touchTest() {
  const int W = tft.width(), H = tft.height();
  const int by = H - 52, bh = 42, bw = 104;
  tft.fillScreen(0x0000);
  tft.setTextColor(0xFFFF, 0x0000); tft.setTextSize(2);
  tft.setCursor(10, 10); tft.print("TOUCH TEST");
  tft.setTextSize(1); tft.setTextColor(0x8410, 0x0000);
  tft.setCursor(10, 34); tft.print("Draw anywhere. Dots should follow your finger.");
  tft.fillRect(10, by, bw, bh, 0xC460);
  tft.fillRect(W - 10 - bw, by, bw, bh, 0x0540);
  tft.setTextColor(0xFFFF, 0xC460); tft.setTextSize(2);
  tft.setCursor(10 + (bw - 8 * 12) / 2 + 4, by + 13); tft.print("REDO");
  tft.setTextColor(0xFFFF, 0x0540);
  tft.setCursor(W - 10 - bw + (bw - 4 * 12) / 2, by + 13); tft.print("DONE");
  touchWaitRelease();
  uint32_t last = millis();
  for (;;) {
    pollGps();
    int16_t x, y;
    if (touchRead(x, y)) {
      last = millis();
      if (y >= by - 6 && y < by + bh + 6) {
        if (x >= 10 && x < 10 + bw)             return true;
        if (x >= W - 10 - bw && x < W - 10)     return false;
      } else if (y > 48) {
        tft.fillCircle(x, y, 3, 0xFFFF);
      }
    }
    if (millis() - last > 90000UL) return false;
    delay(8);
  }
}

// Whole flow: calibrate, test, repeat while the person presses REDO.
void runTouchSetup(bool unattended) {
  for (;;) {
    if (!touchCalibrate(unattended)) break;
    if (!touchTest()) break;
    unattended = false;
  }
}
