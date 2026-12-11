
from picamera2 import Picamera2

picam2 = Picamera2()

print("\n===== CAMERA PROPERTIES =====")
print(picam2.camera_properties)

print("\n===== CAMERA CONTROLS =====")
for name, values in picam2.camera_controls.items():
    print(f"{name}: {values}")

print("\n===== SENSOR MODES =====")
for mode in picam2.sensor_modes:
    print(mode)

picam2.close()
