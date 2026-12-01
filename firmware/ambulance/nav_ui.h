#pragma once
// ============================================================
//  Navigation screens (included by ambulance.ino after the idle screen code)
//
//  IDLE    : the normal status screen (drawScreen in ambulance.ino)
//  ALERT   : full-screen red "EMERGENCY" for 3 seconds when HQ sends this unit somewhere
//  NAV     : turn arrow + distance + street on top, map picture, next traffic light and trip left below
//  CHOOSE  : after pickup, a list of nearby hospitals. Tap one and it starts navigating there.
//
//  The server works out routes, turns, hospitals and draws the map picture. This file only draws
//  what it is told and sends taps back (patient on board, hospital chosen, handed over).
// ============================================================
#include <TJpg_Decoder.h>

#define C_NAVBG  0x1AF8      // ambulance blue
#define C_ROWA   0x2104
#define C_ROWB   0x1082
#define C_YELLOW 0xFFE0
#define C_LAMPR  0xF800
#define C_LAMPG  0x07E0
#define HROW     50          // hospital list row pitch (5 rows end at y=294, status line below)

enum UiMode : uint8_t { UI_IDLE, UI_ALERT, UI_NAV, UI_CHOOSE };
static UiMode g_ui = UI_IDLE;

static Fld N_TD = {62,   4, 178, 28, 3, "", 0, 0};     // distance to the next turn
static Fld N_TT = {62,  34, 178, 22, 1, "", 0, 0};     // what to do and where
static Fld N_LN = { 0, 266, 150, 14, 1, "", 0, 0};     // next light: name
static Fld N_LD = { 0, 280, 150, 36, 3, "", 0, 0};     // next light: distance
static Fld N_RD = {150, 268,  90, 24, 2, "", 0, 0};    // trip: distance left
static Fld N_ET = {150, 294,  90, 24, 2, "", 0, 0};    // trip: time left

static uint16_t g_hudBg = 0;
static uint16_t g_arrowKey = 0xFFFF;
static bool g_mapDrawn = false;
static bool g_btnShown = false, g_btnBusy = false;
static uint32_t g_alertUntil = 0, g_alertKey = 0;
static uint32_t g_chooseSig = 0;
static int g_flashRow = -1;
static uint32_t g_failShown = 0;

// ---------- small helpers ----------
static void navDist(uint32_t m, char* out, size_t n) {
  if (m >= 10000)      snprintf(out, n, "%lu km", (unsigned long)(m / 1000));
  else if (m >= 1000)  snprintf(out, n, "%.1f km", m / 1000.0f);
  else if (m >= 100)   snprintf(out, n, "%lu m", (unsigned long)((m + 5) / 10 * 10));
  else                 snprintf(out, n, "%lu m", (unsigned long)m);
}
static void navEta(uint32_t s, char* out, size_t n) {
  if (s < 60)        strlcpy(out, "<1 min", n);
  else if (s < 5400) snprintf(out, n, "%lu min", (unsigned long)((s + 30) / 60));
  else               snprintf(out, n, "%luh%02lu", (unsigned long)(s / 3600), (unsigned long)((s % 3600) / 60));
}
static void navFit(char* dst, size_t n, const char* src, size_t maxChars) {
  if (maxChars >= n) maxChars = n - 1;
  size_t L = strlen(src);
  if (L <= maxChars) { strlcpy(dst, src, n); return; }
  if (maxChars < 3) { dst[0] = 0; return; }
  memcpy(dst, src, maxChars - 2);
  dst[maxChars - 2] = '.'; dst[maxChars - 1] = '.'; dst[maxChars] = 0;
}
static uint32_t navHash(const char* s) { uint32_t h = 2166136261u; while (*s) { h ^= (uint8_t)*s++; h *= 16777619u; } return h; }
static uint16_t lampColor(uint8_t st) { return st == 1 ? C_LAMPR : st == 2 ? C_YELLOW : st == 3 ? C_LAMPG : C_DIM; }
static void forceField(Fld& f) { f.last[0] = '\x01'; f.last[1] = 0; }

static void centerText(const char* t, int y, uint8_t sz, uint16_t fg, uint16_t bg) {
  int w = (int)strlen(t) * 6 * sz;
  tft.setTextSize(sz); tft.setTextColor(fg, bg);
  tft.setCursor(w >= 240 ? 0 : (240 - w) / 2, y);
  tft.print(t);
}

// ---------- the turn arrow (48 x 48, white on the bar colour) ----------
static void navArrow(uint8_t code, uint16_t bg) {
  const int ox = 8, oy = 6; const uint16_t W = 0xFFFF;
  tft.fillRect(0, 0, 62, 58, bg);
  switch (code) {
    case 1: case 5:                                   // left
      tft.fillRect(ox + 28, oy + 20, 12, 28, W);
      tft.fillRect(ox + 14, oy + 14, 26, 12, W);
      tft.fillTriangle(ox, oy + 20, ox + 16, oy + 2, ox + 16, oy + 38, W);
      break;
    case 2: case 6:                                   // right
      tft.fillRect(ox + 8, oy + 20, 12, 28, W);
      tft.fillRect(ox + 8, oy + 14, 26, 12, W);
      tft.fillTriangle(ox + 48, oy + 20, ox + 32, oy + 2, ox + 32, oy + 38, W);
      break;
    case 3: case 4: {                                 // bear left / right: leaning arrow
      int d = (code == 3) ? -9 : 9;
      tft.fillRect(ox + 18, oy + 22, 12, 26, W);
      tft.fillTriangle(ox + 24 + d, oy, ox + 4 + d, oy + 24, ox + 44 + d, oy + 24, W);
      break; }
    case 7:                                           // U-turn
      tft.fillRect(ox + 30, oy + 16, 12, 32, W);
      tft.fillRect(ox + 10, oy + 6, 32, 12, W);
      tft.fillRect(ox + 10, oy + 6, 12, 26, W);
      tft.fillTriangle(ox + 16, oy + 46, ox + 2, oy + 30, ox + 30, oy + 30, W);
      break;
    case 8:                                           // roundabout
      for (int r = 14; r <= 18; r++) tft.drawCircle(ox + 24, oy + 30, r, W);
      tft.fillRect(ox + 20, oy + 8, 8, 14, W);
      tft.fillTriangle(ox + 24, oy, ox + 12, oy + 14, ox + 36, oy + 14, W);
      break;
    case 9:                                           // arrive: map pin
      tft.fillCircle(ox + 24, oy + 18, 17, W);
      tft.fillTriangle(ox + 8, oy + 28, ox + 40, oy + 28, ox + 24, oy + 48, W);
      tft.fillCircle(ox + 24, oy + 18, 7, bg);
      break;
    case 255: break;                                  // nothing to show yet
    default:                                          // straight
      tft.fillTriangle(ox + 24, oy, ox + 4, oy + 22, ox + 44, oy + 22, W);
      tft.fillRect(ox + 18, oy + 22, 12, 26, W);
  }
}

// ---------- map controls (drawn on top of the map, bottom-right like a phone map) ----------
#define C_MAPBLUE 0x443E
#define VIEW_DZ_MIN (-3)
#define VIEW_DZ_MAX 2
#define VIEW_PAN_MAX 160
#define BTN_X 200
#define BTN_W 36
#define BTN_H 34
enum { B_NONE = 0, B_PLUS, B_MINUS, B_OVER, B_HOME };
static const int16_t BTN_Y[5] = {0, NAV_MAP_Y + 6, NAV_MAP_Y + 44, NAV_MAP_Y + 82, NAV_MAP_Y + NAV_MAP_H - 40};
static uint32_t g_viewAt = 0;           // last time the person touched the map
static uint32_t g_btnsKey = 0xFFFFFFFFu;
static bool g_updating = false;

static bool viewIsDefault() { Lock l; return g_view.dz == 0 && g_view.px == 0 && g_view.py == 0 && !g_view.ov; }
static void viewChanged() { g_view.rev++; g_viewAt = millis(); g_updating = true; }
static void viewReset()   { Lock l; g_view.dz = 0; g_view.px = 0; g_view.py = 0; g_view.ov = false; viewChanged(); }
static void viewZoom(int d) {
  Lock l;
  int z = g_view.dz + d;
  if (z < VIEW_DZ_MIN) z = VIEW_DZ_MIN;
  if (z > VIEW_DZ_MAX) z = VIEW_DZ_MAX;
  g_view.ov = false; g_view.dz = (int8_t)z; viewChanged();
}
static void viewPan(int dx, int dy) {
  Lock l;
  if (g_view.ov) return;
  int x = g_view.px + dx, y = g_view.py + dy;
  x = x < -VIEW_PAN_MAX ? -VIEW_PAN_MAX : x > VIEW_PAN_MAX ? VIEW_PAN_MAX : x;
  y = y < -VIEW_PAN_MAX ? -VIEW_PAN_MAX : y > VIEW_PAN_MAX ? VIEW_PAN_MAX : y;
  g_view.px = (int16_t)x; g_view.py = (int16_t)y;
  viewChanged();
}
static void viewOverview() { Lock l; g_view.ov = !g_view.ov; if (g_view.ov) { g_view.px = 0; g_view.py = 0; } viewChanged(); }

static int mapBtnAt(int16_t x, int16_t y) {
  if (x < BTN_X - 4) return B_NONE;
  for (int b = B_PLUS; b <= B_HOME; b++)
    if (y >= BTN_Y[b] - 4 && y < BTN_Y[b] + BTN_H + 4) return b;
  return B_NONE;
}

static void drawBtn(int b, bool active) {
  int x = BTN_X, y = BTN_Y[b];
  uint16_t ink = active ? C_MAPBLUE : 0x4208;
  tft.fillRect(x, y, BTN_W, BTN_H, 0xC618);                 // soft edge
  tft.fillRect(x + 1, y + 1, BTN_W - 2, BTN_H - 2, 0xFFFF);
  int cx = x + BTN_W / 2, cy = y + BTN_H / 2;
  switch (b) {
    case B_PLUS:  tft.fillRect(cx - 8, cy - 1, 17, 3, ink); tft.fillRect(cx - 1, cy - 8, 3, 17, ink); break;
    case B_MINUS: tft.fillRect(cx - 8, cy - 1, 17, 3, ink); break;
    case B_OVER:                                              // two dots joined by a road: the whole trip
      tft.drawLine(cx - 8, cy + 7, cx - 1, cy - 1, ink); tft.drawLine(cx - 8, cy + 8, cx - 1, cy, ink);
      tft.drawLine(cx - 1, cy - 1, cx + 8, cy - 7, ink); tft.drawLine(cx - 1, cy, cx + 8, cy - 6, ink);
      tft.fillCircle(cx - 8, cy + 8, 3, ink); tft.fillCircle(cx + 8, cy - 8, 3, ink);
      break;
    case B_HOME:                                              // target: back to the ambulance
      tft.drawCircle(cx, cy, 9, ink); tft.drawCircle(cx, cy, 8, ink); tft.fillCircle(cx, cy, 3, ink);
      tft.fillRect(cx - 1, cy - 13, 3, 5, ink); tft.fillRect(cx - 1, cy + 9, 3, 5, ink);
      tft.fillRect(cx - 13, cy - 1, 5, 3, ink); tft.fillRect(cx + 9, cy - 1, 5, 3, ink);
      break;
  }
}

static void drawMapButtons(bool force) {
  bool def = viewIsDefault(); bool ov; { Lock l; ov = g_view.ov; }
  uint32_t key = (def ? 1u : 0u) | (ov ? 2u : 0u) | (g_updating ? 4u : 0u);
  if (!force && key == g_btnsKey) return;
  g_btnsKey = key;
  drawBtn(B_PLUS, false); drawBtn(B_MINUS, false);
  drawBtn(B_OVER, ov); drawBtn(B_HOME, !def && !ov);
  if (g_updating) {                                           // small chip until the new picture arrives
    tft.fillRect(6, NAV_MAP_Y + 6, 74, 14, 0x2104);
    tft.setTextSize(1); tft.setTextColor(0xFFFF, 0x2104); tft.setCursor(10, NAV_MAP_Y + 10); tft.print("Updating...");
  }
}

// ---------- map picture ----------
static bool navJpegOut(int16_t x, int16_t y, uint16_t w, uint16_t h, uint16_t* bmp) {
  if (y >= tft.height()) return false;
#if JPEG_SWAP_BYTES
  for (uint32_t i = 0; i < (uint32_t)w * h; i++) bmp[i] = (uint16_t)((bmp[i] << 8) | (bmp[i] >> 8));
#endif
  tft.drawRGBBitmap(x, y, bmp, w, h);
  return true;
}

static void navMapPlaceholder(const char* msg) {
  tft.fillRect(0, NAV_MAP_Y, 240, NAV_MAP_H, C_ROWB);
  centerText(msg, NAV_MAP_Y + NAV_MAP_H / 2 - 8, 2, C_DIM, C_ROWB);
}

// Draws the newest map frame if there is one. Returns true when the picture changed.
static bool navDrawMap() {
  int idx; uint32_t len;
  { Lock l;
    if (g_mapReady < 0) return false;
    idx = g_mapReady; len = g_mapLen; g_mapReady = -1; g_mapDecode = idx; }
  JRESULT r = TJpgDec.drawJpg(0, NAV_MAP_Y, g_mapBuf[idx], len);
  { Lock l; g_mapDecode = -1; }
  if (r != JDR_OK) { Serial.printf("[nav] map decode error %d\n", (int)r); return false; }
  g_mapDrawn = true;
  g_updating = false;
  return true;
}

// ---------- touch: one event when a finger lifts, either a tap or a drag ----------
enum Gesture : uint8_t { G_NONE, G_TAP, G_DRAG };
static Gesture navGesture(int16_t& x, int16_t& y, int16_t& dx, int16_t& dy) {
  static uint32_t lastPoll = 0, downAt = 0, lastEnd = 0;
  static bool down = false;
  static int16_t sx = 0, sy = 0, lx = 0, ly = 0;
  if (millis() - lastPoll < 15) return G_NONE;
  lastPoll = millis();
  int16_t tx, ty;
  if (touchRead(tx, ty)) {
    if (!down) { down = true; downAt = millis(); sx = tx; sy = ty; }
    lx = tx; ly = ty;
    return G_NONE;
  }
  if (!down) return G_NONE;
  down = false;
  if (millis() - downAt < 40 || millis() - lastEnd < 250) return G_NONE;
  lastEnd = millis();
  int ddx = lx - sx, ddy = ly - sy;
  if (abs(ddx) > 12 || abs(ddy) > 12) { x = sx; y = sy; dx = ddx; dy = ddy; return G_DRAG; }
  x = lx; y = ly; dx = dy = 0;
  return G_TAP;
}

// ---------- screens ----------
static void drawAlert(const NavSnap& N) {
  tft.fillScreen(C_RED);
  centerText("EMERGENCY", 70, 3, 0xFFFF, C_RED);
  char b[32];
  navFit(b, sizeof b, N.label, 19);
  centerText(b, 130, 2, 0xFFFF, C_RED);
  centerText("Navigation starting", 200, 2, 0xFFFF, C_RED);
}

static void enterNav() {
  tft.fillScreen(C_BG);
  tft.drawFastHLine(0, 266, 240, C_DIM);
  tft.drawFastVLine(150, 267, 53, C_DIM);
  forceField(N_TD); forceField(N_TT); forceField(N_LN); forceField(N_LD); forceField(N_RD); forceField(N_ET);
  g_hudBg = 0; g_arrowKey = 0xFFFF; g_mapDrawn = false; g_btnShown = false; g_btnBusy = false;
  { Lock l; g_view = {0, 0, 0, false, g_view.rev + 1}; }
  g_updating = false; g_viewAt = 0;
  navMapPlaceholder("Loading map");
  drawMapButtons(true);
}

static void drawNavButton(const NavSnap& N, bool busy) {
  tft.fillRect(0, 266, 240, 54, busy ? C_ROWA : C_GREEN);
  centerText(busy ? "SENDING..." : (N.phase == 0 ? "PATIENT ON BOARD" : "HANDED OVER"),
             284, 2, 0xFFFF, busy ? C_ROWA : C_GREEN);
  if (!busy) centerText("tap when ready", 304, 1, 0xFFFF, C_GREEN);
}

static void updateNav(const NavSnap& N, const GpsSnap& g) {
  // ---- top bar
  uint16_t bg = C_NAVBG;
  char big[24] = "", small[40] = "";
  uint8_t arrow = 255;
  bool failRecent = g_failShown && millis() - g_failShown < 2500;
  const bool pinOnly = !N.active;                  // pinned by HQ with no job: map plus the nearest light, no route
  bool nearAct = false, haveNear = false; char nName[24] = ""; float nDist = 0;
  { Lock l; nearAct = g_net.nearActive; haveNear = g_net.haveNear; strlcpy(nName, g_net.nearName, sizeof nName); nDist = g_net.nearDist; }
  if (pinOnly) {
    strcpy(big, nearAct ? "PRIORITY" : "PINNED");
    strcpy(small, nearAct ? "Light turning green" : "Position set by HQ");
    bg = nearAct ? C_GREEN : C_AMBER;
  } else if (!N.haveRoute) {
    strcpy(big, "ROUTE...");
    snprintf(small, sizeof small, N.phase == 2 ? "To %s" : "Getting the route", N.dest);
  } else {
    arrow = N.arrive ? 9 : N.turn;
    navDist(N.arrive ? N.remM : N.turnM, big, sizeof big);
    if (N.arrive) navFit(small, sizeof small, N.dest, 28);
    else {
      char t[40];
      if (N.street[0]) snprintf(t, sizeof t, "%s - %s", N.text, N.street); else strlcpy(t, N.text, sizeof t);
      navFit(small, sizeof small, t, 28);
    }
    if (N.arrive) bg = C_GREEN;
    if (N.approx)  { bg = C_AMBER; strcpy(small, "Straight line, no roads"); }
    if (N.off)     { bg = C_AMBER; strcpy(small, "Off route, finding a way"); }
  }
  if (pinOnly) {
  } else if (!g.fix && !g.hold && (g_posSrc == 2 || g_posSrc == 3)) {
    bg = C_AMBER;
    if (g_posSrc == 2) snprintf(small, sizeof small, "Wi-Fi position ~%um, no GPS", (unsigned)(g_posAcc > 999 ? 999 : g_posAcc));
    else strcpy(small, "Position set by HQ, no GPS");
  } else if (!g.fix) {
    bg = C_AMBER;
    char why[28]; gpsWhyText(g, why, sizeof why);
    snprintf(small, sizeof small, g.hold ? "GPS weak: %s" : "No GPS: %s", why);
  }
  if (failRecent){ bg = C_RED;   strcpy(small, "No answer. Tap again."); }

  if (bg != g_hudBg) { g_hudBg = bg; g_arrowKey = 0xFFFF; forceField(N_TD); forceField(N_TT); }
  if (arrow != g_arrowKey) { g_arrowKey = arrow; navArrow(arrow, bg); }
  drawFld(N_TD, big, 0xFFFF, bg);
  drawFld(N_TT, small, 0xFFFF, bg);

  // ---- bottom bar
  bool showBtn = !pinOnly && N.haveRoute && N.arrive;
  bool busy = g_actBusy;
  if (showBtn != g_btnShown || (showBtn && busy != g_btnBusy)) {
    g_btnShown = showBtn; g_btnBusy = busy;
    if (showBtn) drawNavButton(N, busy);
    else {
      tft.fillRect(0, 266, 240, 54, C_BG);
      tft.drawFastHLine(0, 266, 240, C_DIM);
      tft.drawFastVLine(150, 267, 53, C_DIM);
      forceField(N_LN); forceField(N_LD); forceField(N_RD); forceField(N_ET);
    }
  }
  if (!showBtn) {
    char a[28], b[16], c[16], d[16];
    if (pinOnly) {
      if (haveNear) {
        snprintf(a, sizeof a, "Nearest: %s", nName);
        char fitted[28]; navFit(fitted, sizeof fitted, a, 24);
        navDist((uint32_t)(nDist < 0 ? 0 : nDist), b, sizeof b);
        drawFld(N_LN, fitted, C_TEXT, C_BG);
        drawFld(N_LD, b, nearAct ? C_LAMPG : C_TEXT, C_BG);
      } else {
        drawFld(N_LN, "No traffic light placed", C_DIM, C_BG);
        drawFld(N_LD, "--", C_DIM, C_BG);
      }
    } else if (N.haveRoute && N.haveLight) {
      snprintf(a, sizeof a, N.lightOnRoute ? "%s" : "Nearest: %s", N.lightName);
      char fitted[28]; navFit(fitted, sizeof fitted, a, 24);
      navDist(N.lightM, b, sizeof b);
      drawFld(N_LN, fitted, C_TEXT, C_BG);
      drawFld(N_LD, b, lampColor(N.lightState), C_BG);
    } else {
      drawFld(N_LN, N.haveRoute ? "No traffic light placed" : "", C_DIM, C_BG);
      drawFld(N_LD, N.haveRoute ? "--" : "", C_DIM, C_BG);
    }
    if (N.haveRoute && !pinOnly) { navDist(N.remM, c, sizeof c); navEta(N.etaS, d, sizeof d); }
    else { c[0] = 0; d[0] = 0; }
    drawFld(N_RD, c, C_TEXT, C_BG);
    drawFld(N_ET, d, C_DIM, C_BG);
  }

  // ---- map
  bool fresh = navDrawMap();
  if (fresh) drawMapButtons(true);
  if (!g_mapDrawn && millis() > 3000 && !g.fix && g_posSrc == 0) navMapPlaceholder("Waiting for position");
  (void)fresh;
}

static void drawChoose(const NavSnap& N) {
  tft.fillScreen(C_BG);
  tft.fillRect(0, 0, 240, 40, C_AMBER);
  tft.setTextColor(0xFFFF, C_AMBER); tft.setTextSize(2); tft.setCursor(8, 5); tft.print("CHOOSE HOSPITAL");
  tft.setTextSize(1); tft.setCursor(8, 27); tft.print("Patient on board. Tap one to go there.");
  if (N.hs == 0) {
    centerText("Finding hospitals", 130, 2, C_TEXT, C_BG);
    centerText("nearby...", 156, 2, C_DIM, C_BG);
  } else if (N.hs == 2) {
    centerText("No hospitals found", 100, 2, C_TEXT, C_BG);
    centerText("Server could not look them up", 126, 1, C_DIM, C_BG);
    tft.fillRect(20, 170, 200, 54, C_NAVBG);
    centerText("TRY AGAIN", 188, 2, 0xFFFF, C_NAVBG);
  } else {
    for (int i = 0; i < N.nHosp; i++) {
      int y = 44 + i * HROW;
      uint16_t rb = (g_flashRow == i) ? C_GREEN : (i & 1 ? C_ROWB : C_ROWA);
      tft.fillRect(0, y, 240, HROW - 4, rb);
      char nm[24]; navFit(nm, sizeof nm, N.hosp[i].name, 19);
      tft.setTextColor(0xFFFF, rb); tft.setTextSize(2); tft.setCursor(6, y + 7); tft.print(nm);
      char d[16], e[16], line[40];
      navDist(N.hosp[i].m, d, sizeof d); navEta(N.hosp[i].s, e, sizeof e);
      snprintf(line, sizeof line, "%s   %s", d, e);
      tft.setTextSize(2); tft.setTextColor(0xC618, rb); tft.setCursor(6, y + 28); tft.print(line);
    }
  }
}

static uint32_t chooseSig(const NavSnap& N) {
  uint32_t h = N.hs * 7u + N.nHosp * 131u;
  for (int i = 0; i < N.nHosp; i++) h = h * 31u + navHash(N.hosp[i].name) + N.hosp[i].m;
  return h;
}

// ---------- the one function ambulance.ino calls every loop ----------
static void navEnter(UiMode m, const NavSnap& N) {
  g_ui = m;
  switch (m) {
    case UI_IDLE:   drawStatic(); break;
    case UI_ALERT:  g_alertUntil = millis() + 3000; drawAlert(N); break;
    case UI_NAV:    enterNav(); break;
    case UI_CHOOSE: g_chooseSig = 0; g_flashRow = -1; break;
  }
}

static void navInit() {
  TJpgDec.setJpgScale(1);
  TJpgDec.setCallback(navJpegOut);
}

static void navLoop() {
  NetSnap n; GpsSnap g;
  { Lock l; n = g_net; g = g_gps; }
  const NavSnap& N = n.nav;

  UiMode want = UI_IDLE;
  if (n.approved && N.active) want = (N.phase == 1) ? UI_CHOOSE : UI_NAV;
  else if (n.approved && g_posSrc == 3) want = UI_NAV;                 // pinned by HQ, no job: show the map anyway
  if (!N.active) g_alertKey = 0;

  if (g_ui == UI_ALERT) {                       // hold the alert a moment, unless the job disappears
    if (!N.active) { navEnter(UI_IDLE, N); return; }
    if ((int32_t)(millis() - g_alertUntil) < 0) return;
    navEnter(want, N);
  } else if (want != g_ui) {
    if (want == UI_NAV && N.active && N.phase == 0 && navHash(N.label) != g_alertKey && g_ui == UI_IDLE) {
      g_alertKey = navHash(N.label);
      navEnter(UI_ALERT, N);
      return;
    }
    navEnter(want, N);
  }

  int16_t tx = 0, ty = 0, gdx = 0, gdy = 0;
  Gesture gest = navGesture(tx, ty, gdx, gdy);
  bool tap = (gest == G_TAP);
  uint32_t failAt = g_actFailAt;
  if (failAt && failAt != g_failShown) g_failShown = failAt;

  if (g_ui == UI_NAV) {
    if (tap) {
      int b = mapBtnAt(tx, ty);
      if (ty >= NAV_MAP_Y && ty < NAV_MAP_Y + NAV_MAP_H && b != B_NONE) {
        if (b == B_PLUS) viewZoom(+1);
        else if (b == B_MINUS) viewZoom(-1);
        else if (b == B_OVER) viewOverview();
        else viewReset();
      } else if (N.active && N.haveRoute && N.arrive && ty >= 266 && !g_actBusy) {
        requestAction(N.phase == 0 ? 1 : 3, 0);
      }
    } else if (gest == G_DRAG && ty >= NAV_MAP_Y && ty < NAV_MAP_Y + NAV_MAP_H && mapBtnAt(tx, ty) == B_NONE) {
      viewPan(gdx, gdy);                                      // drag the map like a phone: it moves with the finger
    }
    if (!viewIsDefault() && millis() - g_viewAt > 20000UL) viewReset();   // never leave the crew looking elsewhere
    updateNav(N, g);
    drawMapButtons(false);
  } else if (g_ui == UI_CHOOSE) {
    uint32_t sig = chooseSig(N) ^ (g_actBusy ? 0x5A5Au : 0);
    if (tap && !g_actBusy) {
      if (N.hs == 1 && ty >= 44 && ty < 44 + N.nHosp * HROW) {
        g_flashRow = (ty - 44) / HROW;
        requestAction(2, (int8_t)g_flashRow);
        drawChoose(N);
        centerText("Sending...", 298, 2, 0xFFFF, C_BG);
        g_chooseSig = chooseSig(N) ^ 0x5A5Au;
        return;
      }
      if (N.hs == 2 && tx >= 20 && tx < 220 && ty >= 170 && ty < 224) {
        requestAction(1, 0);                   // asks the server to look for hospitals again
        centerText("Looking again...", 250, 2, 0xFFFF, C_BG);
      }
    }
    static uint32_t failDrawn = 0;
    bool failing = g_failShown && millis() - g_failShown < 2500 && !g_actBusy;
    if (sig != g_chooseSig && !g_actBusy) { g_chooseSig = sig; g_flashRow = -1; drawChoose(N); failDrawn = 0; }
    if (failing && failDrawn != g_failShown) { failDrawn = g_failShown; centerText("No answer. Tap again.", 298, 2, C_RED, C_BG); }
    if (!failing && failDrawn) { failDrawn = 0; g_chooseSig = 0; }          // clear the message by redrawing
  }
}
