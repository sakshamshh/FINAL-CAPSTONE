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
// 0 = portrait, pins at the bottom.  If the screen is upside down use 2.
// Screen settings: run the tftcal calibrator sketch and paste its 4 lines here.
#define TFT_DRIVER     0         // 0 = ILI9341, 1 = ST7789 (needs library "Adafruit ST7735 and ST7789 Library")
#define TFT_ROTATION   0
#define TFT_MADCTL_XOR 0x00      // 0x08 swaps red/blue, 0x40 mirrors left-right, 0x80 mirrors up-down
#define TFT_INVERT     0         // 1 = inverted colours
#define TFT_SPI_HZ     20000000UL

// ---- Behaviour ----
#define GPS_MAX_AGE_MS     3000   // a fix older than this counts as lost
#define HTTP_TIMEOUT_MS    6000
#define REBOOT_AFTER_MS    600000UL   // reboot if the server was unreachable this long
#define GPS_ECHO_NMEA      0      // 1 = copy raw GPS sentences to the serial monitor
