/* =============================================================================
   CORROSION MONITORING ROBOT  -  ESP32-CAM FIRMWARE (Wi-Fi bridge + camera)
   =============================================================================

   ROLE OF THIS BOARD
   The ESP32-CAM is the robot's "middleman". It does three jobs:
     1. Takes pictures with its camera and sends them to the laptop over Wi-Fi.
     2. Passes driving and servo commands from the laptop down to the Arduino
        Nano, which actually drives the motors and servos.
     3. Collects sensor readings from the Nano and passes them up to the laptop.

       [ Laptop / PC app ]  <--- Wi-Fi (HTTP) --->  [ ESP32-CAM ]  <--- I2C --->  [ Arduino Nano ]
         OpenCV rust check                            camera + bridge               motors, servos, sensors

   BOARD SETTINGS (Arduino IDE)
     Board : "AI Thinker ESP32-CAM"
     Core  : ESP32 Arduino core 3.x
     PSRAM : Enabled  (extra memory used to hold camera images)

   HTTP API  (the laptop talks to the robot through these web addresses, port 80)
     /capture                         -> returns one JPEG image
     /data                            -> returns the Nano's sensor readings as JSON
     /cmd?l=-100..100&r=-100..100     -> sets left / right motor speeds
         &s1=0..180&s2=..&s3=..       -> sets the three lift-servo angles
                                         (any subset of these values may be sent)

   WIRING NOTES
     I2C to the Nano: SDA = GPIO14, SCL = GPIO2, through a logic level shifter
     (the ESP32 works at 3.3 V, the Nano at 5 V; the shifter protects the ESP32).
     GPIO2 is a "boot-strap" pin: its voltage at power-up decides the boot mode,
     so the SCL wire must be unplugged while uploading code.
   ============================================================================= */


/* =============================================================================
   1. LIBRARIES
   ============================================================================= */
#include "esp_camera.h"   // Espressif camera driver: set up the camera, grab frames
#include <WiFi.h>         // Connect the ESP32 to a Wi-Fi network
#include <WebServer.h>    // Run a small web server so the laptop can send requests
#include <Wire.h>         // I2C communication with the Arduino Nano


/* =============================================================================
   2. USER SETTINGS
   ============================================================================= */
// Wi-Fi network the robot joins. Replace with your own before uploading.
const char* WIFI_SSID = "YOUR_WIFI_NAME";
const char* WIFI_PASS = "YOUR_WIFI_PASSWORD";

// Timing values (milliseconds). Same values as the original code, now named.
const unsigned long HEARTBEAT_MS     = 200;    // how often we talk to the Nano
const unsigned long CMD_TIMEOUT_MS   = 1000;   // stop motors if laptop silent this long
const unsigned long WIFI_TIMEOUT_MS  = 20000;  // restart if Wi-Fi not joined in 20 s


/* =============================================================================
   3. PIN DEFINITIONS
   ============================================================================= */
// --- I2C link to the Nano ---
#define SDA_PIN    14     // I2C data line
#define SCL_PIN     2     // I2C clock line (boot-strap pin: unplug when uploading)
#define NANO_ADDR  0x08   // The Nano's I2C address (must match the Nano's code)

// --- Camera pins: fixed by the AI-Thinker ESP32-CAM board layout ---
#define PWDN_GPIO_NUM   32   // Power-down pin: turns the camera sensor on/off
#define RESET_GPIO_NUM  -1   // -1 = no reset pin wired on this board
#define XCLK_GPIO_NUM    0   // Master clock the ESP32 supplies to the camera
#define SIOD_GPIO_NUM   26   // Camera's own control bus (SCCB) data line
#define SIOC_GPIO_NUM   27   // Camera's own control bus (SCCB) clock line
#define Y9_GPIO_NUM     35   // Y2..Y9 = the 8 parallel data lines carrying
#define Y8_GPIO_NUM     34   //          image bytes from the camera
#define Y7_GPIO_NUM     39
#define Y6_GPIO_NUM     36
#define Y5_GPIO_NUM     21
#define Y4_GPIO_NUM     19
#define Y3_GPIO_NUM     18
#define Y2_GPIO_NUM      5
#define VSYNC_GPIO_NUM  25   // Vertical sync: signals the start of a new frame
#define HREF_GPIO_NUM   23   // Horizontal reference: signals a valid image row
#define PCLK_GPIO_NUM   22   // Pixel clock: one pulse per byte of image data


/* =============================================================================
   4. DATA PACKETS SHARED WITH THE NANO
   -----------------------------------------------------------------------------
   "packed" tells the compiler not to insert padding bytes between fields, so
   the packet is exactly the same size and layout on the ESP32 and the Nano.
   Both chips store multi-byte numbers in the same order (little-endian), so the
   raw bytes can be copied straight across I2C. The Nano's code MUST declare
   identical structs.
   ============================================================================= */

// Sensor packet: Nano -> ESP32   (7 bytes)
struct __attribute__((packed)) Reading {
  int16_t  t10;    // temperature x 10, e.g. 273 = 27.3 degC (integers avoid sending floats)
  int16_t  h10;    // relative humidity x 10, e.g. 815 = 81.5 %
  uint16_t cond;   // raw probe reading (0..65535) - name it to match the report
  uint8_t  dhtOk;  // 1 = temperature/humidity sensor read OK, 0 = failed
};

// Command packet: ESP32 -> Nano   (5 bytes)
struct __attribute__((packed)) Command {
  int8_t  left;      // left-side motor speed, -100 (full reverse) .. +100 (full forward)
  int8_t  right;     // right-side motor speed, same range
  uint8_t servo[3];  // angles for the three lift servos, 0..180 degrees
};


/* =============================================================================
   5. GLOBAL VARIABLES
   ============================================================================= */
Reading reading = {0, 0, 0, 0};          // latest sensor values (start at zero)
Command cmd     = {0, 0, {90, 90, 90}};  // motors stopped, servos centred at 90 deg
bool nanoOk = false;                     // true when the last I2C exchange succeeded
unsigned long lastHttpCmdMs = 0;         // time (ms) of the last /cmd from the laptop

WebServer server(80);                    // web server on port 80 (standard HTTP port)


/* =============================================================================
   6. I2C LINK TO THE NANO
   ============================================================================= */

// Send the current command packet to the Nano.
void sendCommand() {
  Wire.beginTransmission(NANO_ADDR);           // start a message addressed to the Nano
  Wire.write((uint8_t*)&cmd, sizeof(cmd));     // queue the 5 raw bytes of the command
  nanoOk = (Wire.endTransmission() == 0);      // send; 0 = Nano acknowledged = link OK
}

// Ask the Nano for its latest sensor packet.
void readSensors() {
  // Request exactly 7 bytes; requestFrom returns how many actually arrived.
  if (Wire.requestFrom((uint8_t)NANO_ADDR, (uint8_t)sizeof(Reading)) == sizeof(Reading)) {
    Wire.readBytes((uint8_t*)&reading, sizeof(reading));  // copy bytes into 'reading'
  } else {
    nanoOk = false;   // wrong byte count = link problem; keep old values, flag it
  }
}


/* =============================================================================
   7. HTTP REQUEST HANDLERS  (what happens when the laptop visits each address)
   ============================================================================= */

// GET /capture  ->  send one JPEG photo
void handleCapture() {
  camera_fb_t* fb = esp_camera_fb_get();       // grab a frame buffer (the image in memory)
  if (!fb) {                                   // NULL = camera failed to give an image
    server.send(500, "text/plain", "camera error");  // 500 = server error code
    return;
  }
  server.sendHeader("Cache-Control", "no-store");  // stop the laptop reusing an old image
  server.setContentLength(fb->len);            // tell the laptop how many bytes to expect
  server.send(200, "image/jpeg", "");          // 200 = OK; send headers only, no body yet
  server.client().write(fb->buf, fb->len);     // now stream the raw JPEG bytes directly
  esp_camera_fb_return(fb);                    // give the buffer back so it can be reused
}

// GET /data  ->  send sensor readings as JSON
void handleData() {
  char buf[200];                               // text buffer for the JSON reply
  snprintf(buf, sizeof(buf),                   // build the JSON safely (never overflows buf)
           "{\"temp\":%.1f,\"hum\":%.1f,\"cond\":%u,\"dht_ok\":%u,\"nano_ok\":%u,\"servo\":[%u,%u,%u]}",
           reading.t10 / 10.0,                 // undo the x10 scaling -> e.g. 27.3
           reading.h10 / 10.0,                 // -> e.g. 81.5
           (unsigned)reading.cond,             // raw probe value
           (unsigned)reading.dhtOk,            // 1/0 sensor health flag
           (unsigned)nanoOk,                   // 1/0 I2C link health flag
           (unsigned)cmd.servo[0],             // current servo angles, so the
           (unsigned)cmd.servo[1],             // dashboard can display them
           (unsigned)cmd.servo[2]);
  server.send(200, "application/json", buf);   // reply with the JSON text
}

// GET /cmd?l=..&r=..&s1=..&s2=..&s3=..  ->  update motor/servo command
void handleCmd() {
  // Only change values that were actually sent; constrain() clamps out-of-range
  // input so a bad request cannot command an impossible speed or angle.
  if (server.hasArg("l")) cmd.left  = constrain(server.arg("l").toInt(), -100, 100);
  if (server.hasArg("r")) cmd.right = constrain(server.arg("r").toInt(), -100, 100);

  for (int i = 0; i < 3; i++) {                // check s1, s2, s3 in turn
    String k = "s" + String(i + 1);            // build the argument name "s1", "s2", "s3"
    if (server.hasArg(k)) cmd.servo[i] = constrain(server.arg(k).toInt(), 0, 180);
  }

  lastHttpCmdMs = millis();                    // record when the laptop last spoke
  sendCommand();                               // forward to the Nano immediately
  server.send(200, "text/plain", "ok");        // confirm to the laptop
}


/* =============================================================================
   8. CAMERA SETUP
   ============================================================================= */
bool startCamera() {
  camera_config_t config = {};                 // settings structure, all fields zeroed

  // Clock generator used to produce the camera's master clock (XCLK)
  config.ledc_channel = LEDC_CHANNEL_0;
  config.ledc_timer   = LEDC_TIMER_0;

  // Map the camera's signals to the pins defined in Section 3
  config.pin_d0 = Y2_GPIO_NUM;  config.pin_d1 = Y3_GPIO_NUM;
  config.pin_d2 = Y4_GPIO_NUM;  config.pin_d3 = Y5_GPIO_NUM;
  config.pin_d4 = Y6_GPIO_NUM;  config.pin_d5 = Y7_GPIO_NUM;
  config.pin_d6 = Y8_GPIO_NUM;  config.pin_d7 = Y9_GPIO_NUM;
  config.pin_xclk     = XCLK_GPIO_NUM;
  config.pin_pclk     = PCLK_GPIO_NUM;
  config.pin_vsync    = VSYNC_GPIO_NUM;
  config.pin_href     = HREF_GPIO_NUM;
  config.pin_sccb_sda = SIOD_GPIO_NUM;
  config.pin_sccb_scl = SIOC_GPIO_NUM;
  config.pin_pwdn     = PWDN_GPIO_NUM;
  config.pin_reset    = RESET_GPIO_NUM;

  // Image settings
  config.xclk_freq_hz = 20000000;              // 20 MHz master clock (standard for OV2640)
  config.pixel_format = PIXFORMAT_JPEG;        // camera compresses to JPEG itself (small files)
  config.frame_size   = FRAMESIZE_VGA;         // 640 x 480 pixels
  config.jpeg_quality = 12;                    // 0..63, LOWER = better quality, bigger file
  config.fb_count     = 2;                     // two frame buffers: one fills while one is sent
  config.fb_location  = CAMERA_FB_IN_PSRAM;    // store images in the extra PSRAM memory
  config.grab_mode    = CAMERA_GRAB_LATEST;    // always hand out the newest frame, drop stale ones

  return esp_camera_init(&config) == ESP_OK;   // true if the camera started successfully
}


/* =============================================================================
   9. SETUP  (runs once at power-up)
   ============================================================================= */
void setup() {
  Serial.begin(115200);                        // USB serial monitor for debug messages

  // --- I2C link to the Nano ---
  // Uses I2C port 0. The camera driver uses its own separate I2C port for the
  // sensor, so the two do not interfere.
  Wire.begin(SDA_PIN, SCL_PIN);                // start I2C on GPIO14 / GPIO2
  Wire.setClock(100000);                       // 100 kHz "standard mode": reliable over a level shifter
  Wire.setTimeOut(50);                         // give up on a stuck I2C transfer after 50 ms

  // --- Camera ---
  if (!startCamera()) {                        // if the camera fails to start...
    Serial.println("Camera init failed - restarting");
    delay(2000);                               // ...wait 2 s so the message can be read
    ESP.restart();                             // ...then reboot and try again
  }

  // --- Wi-Fi ---
  WiFi.mode(WIFI_STA);                         // "station" mode: join an existing network
  WiFi.setSleep(false);                        // disable power saving -> faster, steadier replies
  WiFi.begin(WIFI_SSID, WIFI_PASS);            // start connecting
  Serial.print("Connecting");

  unsigned long t0 = millis();                 // remember when we started trying
  while (WiFi.status() != WL_CONNECTED) {      // keep waiting until connected
    delay(300);
    Serial.print(".");                         // progress dots on the serial monitor
    if (millis() - t0 > WIFI_TIMEOUT_MS) ESP.restart();  // 20 s without success -> reboot
  }
  Serial.print("\nDashboard IP: ");
  Serial.println(WiFi.localIP());              // the address the PC app must connect to

  // --- Web server: link each address to its handler function ---
  server.on("/capture", handleCapture);
  server.on("/data",    handleData);
  server.on("/cmd",     handleCmd);
  server.begin();                              // start listening for requests
}


/* =============================================================================
   10. MAIN LOOP  (runs continuously)
   -----------------------------------------------------------------------------
   Uses millis() timing instead of delay(), so the board never freezes and can
   answer web requests while also keeping the Nano link alive.
   ============================================================================= */
void loop() {
  server.handleClient();                       // answer any pending web request from the laptop

  static unsigned long tLink = 0;              // 'static' = keeps its value between loops
  if (millis() - tLink >= HEARTBEAT_MS) {      // every 200 ms...
    tLink = millis();

    // FAIL-SAFE 1: if the robot is moving but the laptop has gone quiet for
    // more than 1 s (Wi-Fi drop, PC app crash), stop both motors.
    if ((cmd.left || cmd.right) && millis() - lastHttpCmdMs > CMD_TIMEOUT_MS) {
      cmd.left  = 0;
      cmd.right = 0;
    }

    // HEARTBEAT: resend the command every 200 ms even if nothing changed.
    // FAIL-SAFE 2 lives in the Nano's code: if these messages stop arriving
    // (e.g. the ESP32 crashes), the Nano should stop the motors by itself.
    sendCommand();
    readSensors();                             // refresh sensor values for /data
  }
}
