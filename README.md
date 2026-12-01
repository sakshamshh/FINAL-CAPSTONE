# Ambulance Priority Traffic Light v3

```
ambulance unit (ESP32+GPS+TFT) --POST /api/location--> server --WebSocket--> traffic light (ESP32+relays)
                                                         ^
                                                  HQ page (browser)
```
The server decides. The ambulance only reports its position; the light only obeys.

## 1. Server (Render)
1. Supabase SQL editor: run `server/schema.sql` (creates 2 new tables).
2. Render service, root directory `server`, start command `uvicorn app.main:app --host 0.0.0.0 --port $PORT`.
3. Environment variables:
   - `ADMIN_KEY`  password for the HQ page
   - `DEVICE_KEY` shared key for the two ESP32 units (letters, digits, - _ only)
   - `SUPABASE_URL`, `SUPABASE_KEY` (service-role key). Optional: without them the server runs in memory only.
   - Optional Wi-Fi positioning (no key needed): an ambulance with no GPS fix gets an approximate position (about 20-150 m, where the networks are known) from the Wi-Fi around it, using the free beaconDB service. It moves the map dot and navigation only, never a traffic light. `GEOLOCATION_URL` swaps the service (same /v1/geolocate format, `GEOLOCATION_API_KEY` if it wants one), `GEOLOCATION_URL=off` disables it. HQ can also pin an ambulance by hand (ambulance row, "Set position on map"): this is the backup when GPS fails. A pin triggers lights like GPS does: a light goes to priority while the pin is inside its radius, and back to normal when the pin is moved out or cleared. Real GPS replaces the pin as soon as it has a good fix.
4. Open `https://<your-app>.onrender.com/`, enter the admin key.

Free Render sleeps when idle: open `/health` a minute before the demo.

## 2. Flash the ESP32s (Arduino IDE, board "ESP32 Dev Module")
Libraries: Adafruit GFX, Adafruit ILI9341, TinyGPSPlus, ArduinoJson **v7**, WebSockets (Markus Sattler).

Edit only `config.h` in each sketch: Wi-Fi list, `DEVICE_KEY` (same as Render), `OTA_PASSWORD`.
- `firmware/ambulance`: wiring is in the top comment of `ambulance.ino`.
- `firmware/trafficlight`: check `PIN_*` and `RELAY_ACTIVE_LOW`. At power-up it lights red, yellow, green for 0.7 s each; if that shows the reverse pattern, flip `RELAY_ACTIVE_LOW`.

### Updating over the internet
The first flash of each unit has to be over USB. After that:
1. Change the sketch, then Arduino IDE: Sketch > Export Compiled Binary. Take `<sketch>.ino.bin` from the sketch folder (not the `.bootloader`, `.partitions` or `.merged` files).
2. HQ page > Firmware card > choose the file for that unit type > Upload.
3. Each unit checks the server about 30 s after boot and then every minute. If the MD5 differs it downloads, verifies and reboots. The HQ cards show each unit's firmware id with (current) or (old).
- The ambulance does not update while it holds a light green; the traffic light only updates while it is on its normal cycle (never mid-priority or mid-override).
- The ambulance screen shows UPDATING while it downloads: do not unplug it.
- Needs a partition scheme with two app slots (the Arduino default "Default 4MB with spiffs" is fine; "Huge APP" is not).
- Render's free disk is wiped on restart, so an upload from HQ lasts until then. To make a build permanent, commit it as `server/firmware/ambulance.bin` or `server/firmware/trafficlight.bin`.
- The download is HTTPS but the server certificate is not verified (`setInsecure`), and anyone with `DEVICE_KEY` can read the firmware. Fine for a demo, not for production.
- A bad upload that boots and crashes cannot be fixed over the internet: reflash over USB.

## 3. Demo flow
1. Power the light: it appears in HQ (unplaced). Press Place, click the map where it stands (or Use my GPS next to it).
2. Power the ambulance unit outdoors/at a window. It appears as "awaiting approval": press Approve.
3. Walk toward the light with the unit. Screen shows PRIORITY, light holds green; after you pass it goes yellow, red, normal cycle.
4. HQ buttons override any light; Auto hands control back.

## Rules the server applies
- Trigger: inside radius (default 50 m, wider at speed: speed x 10 s, max 300 m), moving, heading toward the light.
- Stays green while you are inside; released after you pass or 10 s without a good GPS fix.
- GPS fixes with < 4 satellites, HDOP > 6, or impossible jumps are ignored.
- A parked unit near a light does not trigger it.
- Light loses the server for 15 s: back to its normal cycle.

## Tests
`cd server && pip install -r requirements.txt pytest httpx && pytest`

## Traffic light timing (HQ, no code)

The "Light timing" panel in HQ sets, for every light: the red, green and yellow times of the normal cycle, how many times
yellow blinks before the priority green (default 5) and before red after priority (default 3), and the blink speed.
`GET/PUT /api/settings/lights`, `POST /api/settings/lights/reset`. The server pushes the values to the lights, which save
them in flash and keep them through a power-off. After a server restart HQ shows what the lights report, so the lights'
own saved values are never overwritten by defaults; only pressing Save takes control. The `config.h` values are just the
first-boot defaults.
