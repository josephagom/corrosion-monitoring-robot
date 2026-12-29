# Mobile Corrosion Monitoring Robot

A low-cost, magnetic-wheeled robot that screens the outside of carbon steel pipes for corrosion. It looks for corrosion in three independent ways and shows the operator one status on a laptop dashboard.

Final-year project, B.Eng. Mechatronics Engineering, University of Port Harcourt, 2026.

![The finished robot (a) and its open chassis with the electronics and magnetic wheels (b)](docs/images/prototype.jpg)

## How it works

| Head | Sensor | What it shows | Raises an alarm when |
| --- | --- | --- | --- |
| Vision | ESP32-CAM | Rust-coloured area in the image | 8% or more of the frame is rust-coloured |
| Metal loss | Thin steel element in a voltage divider | Resistance rises as the element corrodes and thins | The reading moves 60 counts or more from its clean-metal baseline |
| Climate | DHT22 | Whether the surface is likely to be wet | Humidity is 80% RH or more, above 0 °C |

The dashboard counts the heads in alarm:

| Heads in alarm | Status |
| --- | --- |
| 0 | ALL CLEAR |
| 1 | WATCH |
| 2 | WARNING |
| 3 | CORROSION LIKELY |

I chose a simple count over a weighted score because the three heads measure very different things, and I had no data to tune weights with. It also means one faulty sensor can't push the status past WATCH.

## System

![System architecture: the robot's boards and sensors on the left, the laptop dashboard on the right](docs/images/architecture.png)

- **Arduino Nano:** drives the four gear motors and reads the DHT22 and the metal-loss element.
- **ESP32-CAM:** takes the pictures and links the robot to the laptop over Wi-Fi. It talks to the Nano over I²C through a logic level shifter.
- **Firmware (`firmware/`):** the ESP32-CAM sketch. The Nano sketch is not in this repository yet.
- **Laptop dashboard (`dashboard.py`):** detects rust, combines the three heads, plots trends and sends drive commands.
- **Body:** 3D-printed PLA chassis designed in SolidWorks, magnetic wheels, 3S lithium-ion pack.

![Inside the robot: electronics on the base plate (a), battery pack and DHT22 in the shell (b)](docs/images/internals.jpg)

## Dashboard

![Dashboard with live camera, gauges, trends and status banner](docs/images/dashboard.jpg)

*Captured without a DHT22 reading or a probe baseline, so two of the three heads show as not reporting.*

Rust detection converts each frame to HSV, keeps orange-brown pixels, removes speckle and reports the share of the frame that remains. If you put a Teachable Machine model named `keras_model.h5` beside the script, the vision head uses that model's rust probability instead. No trained model is included.

### Run it

You need Python 3 and the robot on the same Wi-Fi network.

```bash
pip install -r requirements.txt
python dashboard.py
```

Set `ESP_IP` at the top of `dashboard.py` to your ESP32-CAM's address. Without a robot, the dashboard still opens and shows as offline.

| Control | Action |
| --- | --- |
| Hold W, A, S, D | Drive |
| Space | Stop |
| Set on clean metal | Store the metal-loss baseline |

The ESP32-CAM serves three HTTP endpoints:

| Endpoint | Purpose |
| --- | --- |
| `/capture` | Returns one JPEG frame |
| `/data` | Returns JSON with `temp`, `hum`, `cond`, `dht_ok`, `nano_ok` and `servo` |
| `/cmd?l=70&r=70` | Sets left and right motor speed, from -100 to 100%. Also accepts `s1`, `s2` and `s3` servo angles, 0 to 180 |

## Firmware

`firmware/corrosion_robot_esp32cam/corrosion_robot_esp32cam.ino` runs on the ESP32-CAM. It serves the camera image and sensor data, and passes drive commands to the Nano.

1. In the Arduino IDE, choose the **AI Thinker ESP32-CAM** board (ESP32 core 3.x) and enable PSRAM.
2. Set `WIFI_SSID` and `WIFI_PASS` at the top of the sketch.
3. Unplug the I²C clock wire from GPIO2 while uploading, because that pin sets the boot mode.
4. Open the serial monitor at 115200 baud to see the robot's IP address.

If the robot is moving and hears nothing from the laptop for one second, the ESP32-CAM tells the motors to stop. The Nano must run a matching sketch at I²C address `0x08`, using the two data structures defined in this file.

## Results

**Tested on the prototype.** It passed all four functional tests:

- The dashboard connected to the robot and showed its readings.
- It drove forward and backward, turned both ways and stopped on command.
- Its magnetic wheels held it on a steel pipe.
- Every dashboard panel updated with live data.

**Calculated, not measured:**

| Quantity | Value |
| --- | --- |
| Smallest metal loss the element can resolve | about 0.2 µm |
| Metal loss that triggers the alarm | about 11 µm |
| Reading shift from a 1 °C change | about 0.23 µm equivalent |
| Magnetic force to hold a 0.8 kg robot on a vertical pipe | about 31 N |

## Limits

- Detection accuracy has not been measured, and there was no accelerated corrosion test.
- Colour thresholds can be fooled by brown paint, soil, shadow or poor light.
- A head with no data counts as "not in alarm", so a robot with every sensor offline would show ALL CLEAR.
- Powering the metal-loss element continuously would heat it and distort the reading, so it needs to be pulsed.
- It is a screening aid. It does not measure wall thickness or replace ultrasonic testing.

## Next steps

1. Show INCOMPLETE instead of ALL CLEAR when a sensor is missing, and log readings to a file.
2. Move the metal-loss circuit to a four-wire design with a 16-bit converter and a temperature sensor on the element.
3. Compare the element with weighed steel coupons in an accelerated corrosion test.
4. Train and test the image classifier on the robot's own camera.
