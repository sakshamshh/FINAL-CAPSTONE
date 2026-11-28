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
4. Open `https://<your-app>.onrender.com/`, enter the admin key.

Free Render sleeps when idle: open `/health` a minute before the demo.

## 2. Flash the ESP32s (Arduino IDE, board "ESP32 Dev Module")
Libraries: Adafruit GFX, Adafruit ILI9341, TinyGPSPlus, ArduinoJson **v7**, WebSockets (Markus Sattler).

Edit only `config.h` in each sketch: Wi-Fi list, `DEVICE_KEY` (same as Render), `OTA_PASSWORD`.
- `firmware/ambulance`: wiring is in the top comment of `ambulance.ino`.
- `firmware/trafficlight`: check `PIN_*` and `RELAY_ACTIVE_LOW`. At power-up it lights red, yellow, green for 0.7 s each; if that shows the reverse pattern, flip `RELAY_ACTIVE_LOW`.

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
