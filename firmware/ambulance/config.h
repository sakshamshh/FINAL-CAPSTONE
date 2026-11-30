#pragma once
// ============================================================
//  AMBULANCE UNIT SETTINGS  -  edit only this file
// ============================================================

// ---- Wi-Fi: WiFiMulti joins the strongest network in this list ----
struct WifiCred { const char* ssid; const char* pass; };
static const WifiCred WIFI_NETWORKS[] = {
  { "YOUR_HOTSPOT_NAME", "YOUR_HOTSPOT_PASSWORD" },   // phone hotspot
  // { "CampusOrHome", "password" },
};

// ---- Server ----
#define SERVER_URL   "https://final-capstone-db9a.onrender.com"
#define DEVICE_KEY   "change-me-device-key"   // must equal DEVICE_KEY set on Render

// ---- Identity ----
// The unit ID is built from the chip's MAC ("amb-a1b2c3"), so it never changes.
#define UNIT_NAME    "Ambulance Unit 1"
#define UNIT_VEHICLE "ESP32 + L89HA"

// ---- OTA (update over Wi-Fi from the Arduino IDE) ----
#define OTA_PASSWORD "change-me-ota"

// ---- Pins (match the wiring in the README) ----
#define TFT_CS_PIN   5
#define TFT_DC_PIN   2
#define TFT_RST_PIN  4
#define GPS_RX_PIN   16     // ESP32 RX  <- GPS TX
#define GPS_TX_PIN   17     // ESP32 TX  -> GPS RX
#define GPS_BAUD     9600   // L89HA default

// ---- Display ----
// 0 = portrait, pins at the bottom.  2 = flipped 180 degrees (currently flipped).
// Screen settings: run the tftcal calibrator sketch and paste its 4 lines here.
#define TFT_DRIVER     1         // 0 = ILI9341, 1 = ST7789 (needs library "Adafruit ST7735 and ST7789 Library")
#define TFT_ROTATION   2
#define TFT_MADCTL_XOR 0x00      // 0x08 swaps red/blue, 0x40 mirrors left-right, 0x80 mirrors up-down
#define TFT_INVERT     0         // 1 = inverted colours
#define TFT_SPI_HZ     10000000UL

// ---- Touch (XPT2046 on the same SPI wires as the screen) ----
// Wiring: T_CLK to the same pin as SCK (D18), T_DIN to SDI (D23), T_DO to D19, T_CS to D33. T_IRQ is not used.
#define TOUCH_ENABLED     1       // 0 = ignore the touch panel completely
#define TOUCH_CS_PIN      33
#define TOUCH_RECALIBRATE 0       // 1 = run calibration again at next boot (put back to 0 afterwards)
#define TOUCH_BOOT_RECAL  1       // hold a finger on the start-up screen for 1.5 s to recalibrate
#define TOUCH_HOLD_RECAL  0       // 1 = also recalibrate by holding the main screen (0 = a stray press can never wipe it)
#define TOUCH_HOLD_CAL_MS 4000UL  // how long that hold takes, only used when TOUCH_HOLD_RECAL is 1
// Optional fixed calibration, used only if the chip's memory has none. Copy the six numbers from the
// "[touch] cal ..." line in the serial monitor:  #define TOUCH_DEFAULT_CAL { a, b, c, d, e, f }
#define TOUCH_AUTO_WAIT_MS 30000UL // unattended first boot: give up if nobody taps within this time
#define TOUCH_MAX_ERR_PX  10      // reject a calibration whose worst error is bigger than this (pixels)

// ---- Navigation screen (needs the touch panel) ----
// Layout on the 240x320 screen: top bar 0-57 (turn arrow, distance, street), map picture, bottom bar from 266.
#define NAV_MAP_Y       58      // top of the map picture
#define NAV_MAP_H       208     // height of the map picture (58 + 208 = 266)
#define JPEG_SWAP_BYTES 0       // 1 only if the map shows wrong, noisy colours

// ---- Behaviour ----
#define GPS_MAX_AGE_MS     3000   // a fix older than this counts as lost
#define HTTP_TIMEOUT_MS    6000
#define REBOOT_AFTER_MS    600000UL   // reboot if the server was unreachable this long
#define GPS_HOLD_MS        15000  // after losing the fix keep showing the last position this long (underpass, trees)
#define GPS_AUTOBAUD       1      // if no valid sentences for 4 s, try other baud rates and remember the one that works
#define GPS_STATUS_LOG_MS  5000   // one [gps] status line on the serial monitor this often
#define WIFI_SCAN_EVERY_MS 12000  // while GPS has no fix: scan Wi-Fi this often so the server can estimate the position
#define GPS_ECHO_NMEA      0      // 1 = copy raw GPS sentences to the serial monitor
