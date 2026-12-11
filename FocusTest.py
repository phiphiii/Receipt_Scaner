import time
from pathlib import Path

from picamera2 import Picamera2
from libcamera import controls


# ==========================================
# CONFIGURATION
# ==========================================

IMAGE_SIZE = (4656, 3496)

OUTPUT_FILE = (
    Path.home()
    / "receipt_scanner"
    / "focus_test_16mp.jpg"
)

AF_TIMEOUT = 15.0
CAMERA_WARMUP = 2.0


# ==========================================
# MAIN CAMERA TEST
# ==========================================

def main():

    picam2 = Picamera2()
    camera_started = False

    try:

        print("\n================================")
        print("     TEST KAMERY IMX519")
        print("================================\n")

        # Resolution configuration
        config = picam2.create_still_configuration(
            main={
                "size": IMAGE_SIZE,
                "format": "RGB888"
            },
            buffer_count=2
        )

        picam2.configure(config)

        # Start the camera
        print("[INFO] Uruchamianie kamery...")

        picam2.start()
        camera_started = True

        time.sleep(CAMERA_WARMUP)

        # Autofocus configuration
        print("[INFO] Konfiguracja autofocusa...")

        picam2.set_controls({
            "AfMode": controls.AfModeEnum.Auto,
            "AfRange": controls.AfRangeEnum.Full
        })

        time.sleep(0.5)

        # Trigger autofocus
        print("[INFO] Uruchamianie autofocusa...")

        picam2.set_controls({
            "AfTrigger": controls.AfTriggerEnum.Start
        })

        print("[INFO] Oczekiwanie na ostrość...")

        start_time = time.monotonic()
        focused = False

        while time.monotonic() - start_time < AF_TIMEOUT:

            metadata = picam2.capture_metadata()
            state = metadata.get("AfState")

            if state == controls.AfStateEnum.Focused:

                print("[SUKCES] Ostrość ustawiona!")
                focused = True
                break

            elif state == controls.AfStateEnum.Failed:

                print("[BLAD] Autofocus nie znalazł ostrości.")
                break

            time.sleep(0.1)

        if not focused:
            print("[UWAGA] Autofocus nie potwierdził ostrości.")

        # Current metadata
        metadata = picam2.capture_metadata()

        print("\n========== WYNIKI ==========")

        print("AfState:", metadata.get("AfState"))
        print("LensPosition:", metadata.get("LensPosition"))
        print("ExposureTime:", metadata.get("ExposureTime"))
        print("AnalogueGain:", metadata.get("AnalogueGain"))

        print("============================\n")

        # Save the photo
        OUTPUT_FILE.parent.mkdir(
            parents=True,
            exist_ok=True
        )

        print("[INFO] Zapisywanie zdjęcia 16 MP...")

        picam2.capture_file(str(OUTPUT_FILE))

        print("[SUKCES] Zdjęcie zapisane:")
        print(OUTPUT_FILE)

    except Exception as error:

        print(f"[BLAD] {error}")

    finally:

        print("[INFO] Zamykanie kamery...")

        if camera_started:
            picam2.stop()

        picam2.close()

        print("[INFO] Kamera zamknięta.")


if __name__ == "__main__":
    main()
