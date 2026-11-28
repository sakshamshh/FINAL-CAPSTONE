#pragma once
// Over-the-internet firmware update (pull model).
//
// Every minute the unit asks the server for the MD5 of the firmware uploaded on the HQ page.
// If it differs from what this unit runs, it downloads the .bin over HTTPS (the server also
// sends the MD5 so a corrupted download is rejected) and reboots into it.
//
// Include after config.h, with FW_KIND ("ambulance" / "trafficlight") and FW_BASE_URL defined.
// Needs a partition scheme with OTA slots (Arduino IDE default "Default 4MB with spiffs" is fine).
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <HTTPUpdate.h>
#include <Preferences.h>
#include <ArduinoJson.h>

#define FW_CHECK_EVERY_MS 60000UL
#define FW_FIRST_CHECK_MS 30000UL      // first check this long after boot

static String g_fwRun;                 // MD5 of the image running now
static String g_fwId;                  // first 8 characters, shown on the HQ page

static String fwReadApplied() {
  Preferences p; p.begin("fw", false);
  String s = p.getString("applied", "");
  p.end();
  return s;
}
static void fwWriteApplied(const String& v) {
  Preferences p; p.begin("fw", false);
  p.putString("applied", v);
  p.end();
}

// Call once in setup().
static void fwInit() {
  g_fwRun = ESP.getSketchMD5();
  String applied = fwReadApplied();
  String id = applied.length() ? applied : g_fwRun;
  g_fwId = id.substring(0, 8);
  Serial.printf("[fw] running %s\n", g_fwId.c_str());
}

// Checks the server; if newer firmware exists, downloads it and reboots (does not return on success).
static void fwCheckAndUpdate(WiFiClientSecure& client, volatile bool& busy) {
  client.stop();
  HTTPClient http;
  http.setTimeout(8000);
  if (!http.begin(client, String(FW_BASE_URL) + "/api/firmware/" FW_KIND "/info?key=" DEVICE_KEY)) return;
  int code = http.GET();
  String body = (code == 200) ? http.getString() : String("");
  http.end();
  client.stop();
  if (code != 200) return;                       // 404 = nothing uploaded yet

  JsonDocument doc;
  if (deserializeJson(doc, body.c_str())) return;
  String md5 = doc["md5"] | "";
  if (md5.length() != 32) return;

  String applied = fwReadApplied();
  if (md5.equalsIgnoreCase(g_fwRun) || md5.equalsIgnoreCase(applied)) return;   // already on it

  Serial.printf("[fw] new firmware %s, downloading\n", md5.substring(0, 8).c_str());
  fwWriteApplied(md5);                           // written first: if the MD5 never matches the running
                                                 // image we do not loop forever re-downloading
  busy = true;
  httpUpdate.rebootOnUpdate(true);
  t_httpUpdate_return r = httpUpdate.update(client, String(FW_BASE_URL) + "/api/firmware/" FW_KIND "/bin?key=" DEVICE_KEY);
  busy = false;
  fwWriteApplied(applied);                       // only reached when the update did not happen
  Serial.printf("[fw] update failed (%d): %s\n", (int)r, httpUpdate.getLastErrorString().c_str());
  client.stop();
}
