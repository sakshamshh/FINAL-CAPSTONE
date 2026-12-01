#pragma once
// ============================================================
//  TRAFFIC LIGHT SETTINGS  -  edit only this file
// ============================================================

// ---- Wi-Fi: WiFiMulti joins the strongest network in this list ----
struct WifiCred { const char* ssid; const char* pass; };
static const WifiCred WIFI_NETWORKS[] = {
  { "YOUR_HOTSPOT_NAME", "YOUR_HOTSPOT_PASSWORD" },   // phone hotspot
  // { "CampusOrHome", "password" },
};

// ---- Server ----
#define SERVER_HOST  "final-capstone-db9a.onrender.com"
#define SERVER_PORT  443
#define DEVICE_KEY   "change-me-device-key"   // must equal DEVICE_KEY on Render (letters, digits, - _ only)

// ---- Identity: this is the id you will see in the HQ page ----
#define LIGHT_ID     "tl-1"

// ---- OTA ----
#define OTA_PASSWORD "change-me-ota"

// ---- Lamp outputs: CHECK THESE AGAINST YOUR WIRING ----
// Boot test lights Red, then Yellow, then Green for 0.7 s each.
// If you see the reverse pattern (two on, one off), flip RELAY_ACTIVE_LOW.
// Avoid GPIO12 (strapping pin): a relay input pulling it high at power-up can stop the ESP32 booting.
#define PIN_RED      25
#define PIN_YELLOW   26
#define PIN_GREEN    27
#define RELAY_ACTIVE_LOW 1      // 1 = relay board switches ON when the pin is LOW (most SRD boards)
#define STATUS_LED_PIN   2      // onboard LED: solid = server link up, blinking = Wi-Fi only

// ---- Normal cycle (used when no ambulance is nearby, and as the fail-safe) ----
#define RED_MS      10000UL
#define GREEN_MS     8000UL
#define YELLOW_MS    3000UL
#define FAILSAFE_MS 15000UL     // no message from the server for this long -> back to the normal cycle
#define BOOT_LAMP_TEST 1

// ---- Priority hand-over (optional; these are the defaults) ----
// Ambulance enters the zone: yellow blinks ENTER_BLINKS times, then green. It leaves: yellow blinks EXIT_BLINKS times, then red.
#define ENTER_BLINKS 5
#define EXIT_BLINKS  3
#define BLINK_ON_MS  500UL
#define BLINK_OFF_MS 400UL
