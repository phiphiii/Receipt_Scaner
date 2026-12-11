import time
from pathlib import Path
from picamera2 import Picamera2
import RPi.GPIO as GPIO

LED_PIN = 18
OUT_DIR = Path.home() / "receipt_scanner" / "focus_test"
OUT_DIR.mkdir(parents=True, exist_ok=True)

GPIO.setmode(GPIO.BCM)
GPIO.setwarnings(False)
GPIO.setup(LED_PIN, GPIO.OUT)
GPIO.output(LED_PIN, GPIO.LOW)

picam = Picamera2()
config = picam.create_still_configuration(
    main={"size": (2304, 1296)},
    controls={
        "AfMode": 0,           # 0 = Manual focus (bypasses the faulty AF and the AfState error)
        "ExposureTime": 4000,
        "AnalogueGain": 2.0,
    },
)
picam.configure(config)

try:
    GPIO.output(LED_PIN, GPIO.HIGH)
    picam.start()
    time.sleep(0.5)

    # For a ~6 cm distance the theoretical value is ~16.7 dioptres; test a wider macro range
    for pos in [8.0, 11.0, 14.0, 16.0, 17.0, 18.0, 20.0, 22.0, 25.0, 28.0]:
        picam.set_controls({"AfMode": 0, "LensPosition": pos})
        time.sleep(0.4)
        fname = OUT_DIR / f"lens_{pos:04.1f}.jpg"
        picam.capture_file(str(fname))
        print(f"Saved {fname.name}")
finally:
    GPIO.output(LED_PIN, GPIO.LOW)
    picam.stop()
    picam.close()
    GPIO.cleanup()