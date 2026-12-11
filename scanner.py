from __future__ import annotations

import argparse
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import RPi.GPIO as GPIO
from picamera2 import Picamera2
from PIL import Image

try:
    # Stitching needs OpenCV; the scanner still works (photos only) when it is missing.
    from stitch import stitch_session
except ImportError as exc:
    stitch_session = None
    _STITCH_IMPORT_ERROR = exc

try:
    # OCR needs OpenCV and the tesseract program; the scanner still works without them.
    from ocr import ocr_receipt
except ImportError as exc:
    ocr_receipt = None
    _OCR_IMPORT_ERROR = exc

# --- Pin configuration (BCM) ---
STEPPER_PINS = [17, 27, 22, 23]  # IN1, IN2, IN3, IN4 -> ULN2003 (5V)
IR_PIN = 24                      # IR sensor (3.3V), HIGH = receipt detected
LED_PIN = 18                     # Low-side MOSFET -> 5V COB LED strip

# --- Motor half-step sequence ---
HALF_STEP_SEQ = [
    [1, 0, 0, 0],
    [1, 1, 0, 0],
    [0, 1, 0, 0],
    [0, 1, 1, 0],
    [0, 0, 1, 0],
    [0, 0, 1, 1],
    [0, 0, 0, 1],
    [1, 0, 0, 1],
]

# --- Feed parameters ---
# The 28BYJ-48 makes 4096 half-steps per full shaft revolution (360°):
# 512 = 45° (1/8 turn), 1024 = 90° (1/4 turn), 2048 = 180° (1/2 turn)
STEP_DELAY = 0.0015              # Delay between half-steps [s] (do not go below ~0.001 s, the motor skips steps)
INITIAL_FEED_STEPS = 2048        # Longer feed after detection: the receipt must travel from the IR sensor to the camera (TO CALIBRATE)
STEPS_PER_CHUNK = 1024           # Feed between photos; must be shorter than the frame height so that frames overlap
TAIL_CHUNKS_AFTER_LOSS = 2       # Chunks (with photos) after the IR signal is lost: the end of the receipt is still
                                 # between the sensor and the camera, approx. INITIAL_FEED_STEPS / STEPS_PER_CHUNK (TO CALIBRATE)
EJECT_STEPS = 6550               # Feed without photos at the end of a session: ejects the receipt from the guide
                                 # (6550 = approx. 1.6 shaft turns, approx. 10 s at STEP_DELAY = 0.0015 s) (TO CALIBRATE)
MAX_FRAMES = 150                 # Safeguard against a jammed receipt or a permanently active IR sensor
POSITION_STEP = 512              # Extra feed when a probe photo shows the receipt does not cover the frame yet (TO CALIBRATE)
MAX_POSITION_PROBES = 20         # Max. number of probe photos before the first saved photo (20 x 512 = 10240 half-steps)
TAIL_EXTRA_CHUNKS_MAX = 6        # Extra chunks (with photos) beyond TAIL_CHUNKS_AFTER_LOSS when the end of the receipt is not yet
                                 # visible in the photo (the paper slips and moves slower than the step count implies)

# --- Timing parameters ---
SETTLE_AFTER_MOVE = 0.10         # Pause after the motor stops, before the photo [s] (lets vibrations settle)
CAMERA_WARMUP = 0.25             # Exposure settling time after the camera and LED are turned on [s]
DETECT_CONFIRM_DELAY = 0.05      # Second IR reading after the first detection (filters out noise) [s]
LOOP_IDLE_DELAY = 0.05           # IR polling interval while idle [s]

# --- Camera parameters ---
IMAGE_SIZE = (2304, 1296)
LENS_POSITION = 1.0 / 0.06       # Manual focus [dioptres], approx. 16.7 for 6 cm; tune using FocusTest.py results
JPEG_QUALITY = 95                # JPEG save quality [%]
EXPOSURE_TIME_US = 10000         # Fixed exposure time [µs]; 4000 µs gave too dark photos (TO CALIBRATE)
ANALOGUE_GAIN = 2.0              # Fixed analogue sensor gain (TO CALIBRATE)

# --- Image analysis (receipt position in the frame) ---
# The receipt enters the frame from the top and moves down the image: the leading edge of the paper
# appears at the top first and moves down, and the trailing edge (end of the receipt) enters from the top.
# Lit thermal paper is almost white and the background behind the acrylic is dark, so a pixel counts
# as paper when its brightness exceeds a threshold.
ANALYSIS_DOWNSCALE = 8           # Image downscaling for analysis (every n-th pixel), speeds up computation
PAPER_BRIGHTNESS_MIN = 100       # Paper pixel brightness threshold on a 0-255 scale (TO CALIBRATE)
EDGE_BAND_FRACTION = 0.10        # Height of the band at the top/bottom edge of the frame checked for paper [fraction of frame]
CENTER_WIDTH_FRACTION = 0.60     # Analysed central part of the frame width (skips the side guides) [fraction of frame]
PAPER_PRESENT_MIN = 0.75         # Fraction of paper pixels in a band above which the band counts as covered by paper
PAPER_ABSENT_MAX = 0.20          # Fraction of paper pixels in a band below which the band counts as empty (background visible)

# --- Stitching after the session ---
STITCH_AFTER_SESSION = True      # After each session, stitch the frames into one receipt image (stitch.py);
                                 # runs with the motor, LED and camera off, takes some tens of seconds on the RPi
OCR_AFTER_SESSION = True         # After stitching, read the receipt (ocr.py, tesseract) and save <session>/ocr/receipt.csv;
                                 # runs with the motor, LED and camera off

EXIT_OK = 0                      # Exit code: receipt scanned (or loop ended with Ctrl+C)
EXIT_NO_RECEIPT = 2              # Exit code with --once/--wait-timeout: no receipt detected in time
EXIT_SESSION_FAILED = 3          # Exit code with --once: the receipt never reached the camera
EXIT_CANCELLED = 4               # Exit code after SIGTERM (scan cancelled from the web page)
TIMINGS_FILE = "czasy.csv"       # Durations of the session stages [s], saved in the session folder (read by webapp.py, test_ocr.py)

BASE_CAPTURE_DIR = Path.home() / "receipt_scanner" / "captures"

# Current phase of the half-step sequence; kept between moves so that the next move
# starts from the correct coil (no jerks and no skipped steps)
_step_phase = 0


def setup_gpio() -> None:
    """Initializes GPIO pins for stepper motor, IR sensor, and LED MOSFET."""
    GPIO.setmode(GPIO.BCM)
    GPIO.setwarnings(False)

    for pin in STEPPER_PINS:
        GPIO.setup(pin, GPIO.OUT)
        GPIO.output(pin, GPIO.LOW)

    GPIO.setup(LED_PIN, GPIO.OUT)
    GPIO.output(LED_PIN, GPIO.LOW)

    # Active-HIGH detection with internal pull-down resistor
    GPIO.setup(IR_PIN, GPIO.IN, pull_up_down=GPIO.PUD_DOWN)


def is_receipt_detected() -> bool:
    """Returns True when the IR sensor reports a receipt (HIGH)."""
    return GPIO.input(IR_PIN) == GPIO.HIGH


def release_stepper() -> None:
    """De-energizes all stepper motor coils to reduce heat and power draw."""
    for pin in STEPPER_PINS:
        GPIO.output(pin, GPIO.LOW)


def move_steps(steps: int, step_delay: float = STEP_DELAY) -> None:
    """Moves the stepper motor by a given number of half-steps, then stops it and releases coils."""
    global _step_phase
    seq_len = len(HALF_STEP_SEQ)
    try:
        for _ in range(steps):
            _step_phase = (_step_phase + 1) % seq_len
            pattern = HALF_STEP_SEQ[_step_phase]
            for pin, state in zip(STEPPER_PINS, pattern):
                GPIO.output(pin, GPIO.HIGH if state else GPIO.LOW)
            time.sleep(step_delay)
    finally:
        release_stepper()


def create_camera() -> Picamera2:
    """Opens and configures the camera once; streaming is started only for each capture."""
    picam = Picamera2()
    controls = {}
    # Fixed focus at approx. 6 cm (the IMX519 autofocus did not work reliably in tests)
    if "AfMode" in picam.camera_controls and "LensPosition" in picam.camera_controls:
        controls["AfMode"] = 0  # 0 = Manual
        controls["LensPosition"] = LENS_POSITION
    # Fixed exposure: auto exposure needs many frames to settle and overexposes the paper
    controls["AeEnable"] = False
    controls["ExposureTime"] = EXPOSURE_TIME_US
    controls["AnalogueGain"] = ANALOGUE_GAIN
    # In picamera2, BGR888 yields an array with channel order [R, G, B] (compatible with PIL)
    config = picam.create_still_configuration(
        main={"size": IMAGE_SIZE, "format": "BGR888"}, controls=controls
    )
    picam.configure(config)
    return picam


def capture_frame(picam: Picamera2) -> np.ndarray:
    """With the motor stopped: turns on LED and camera, captures one RGB frame, turns camera and LED off."""
    GPIO.output(LED_PIN, GPIO.HIGH)
    try:
        picam.start()
        try:
            time.sleep(CAMERA_WARMUP)
            return picam.capture_array("main")
        finally:
            picam.stop()
    finally:
        GPIO.output(LED_PIN, GPIO.LOW)


def save_frame(frame: np.ndarray, output_path: Path) -> None:
    """Saves an RGB frame as a JPEG file, rotated by 180° (the camera is mounted upside down).

    Only the saved file is rotated; the image analysis works on the raw frame.
    """
    Image.fromarray(frame[:, :, :3]).rotate(180).save(str(output_path), quality=JPEG_QUALITY)


def paper_bands(frame: np.ndarray) -> tuple[float, float]:
    """Returns the fraction of paper pixels in the top and bottom bands of the frame (central columns only)."""
    gray = frame[::ANALYSIS_DOWNSCALE, ::ANALYSIS_DOWNSCALE, :3].mean(axis=2)
    height, width = gray.shape
    margin = int(width * (1.0 - CENTER_WIDTH_FRACTION) / 2)
    gray = gray[:, margin:width - margin]
    band = max(1, int(height * EDGE_BAND_FRACTION))
    paper = gray > PAPER_BRIGHTNESS_MIN
    return float(paper[:band].mean()), float(paper[-band:].mean())


def receipt_fills_frame(frame: np.ndarray) -> bool:
    """True when the receipt covers the top band of the frame.

    Only the top band is checked: in tests the bottom band stayed at 0% paper even when
    the receipt was already in the frame (top band approx. 100%), so the session never started.
    """
    top, _ = paper_bands(frame)
    return top >= PAPER_PRESENT_MIN


def receipt_end_visible(frame: np.ndarray) -> bool:
    """True when the trailing edge of the receipt has entered the frame (top band shows background, not paper)."""
    top, _ = paper_bands(frame)
    return top <= PAPER_ABSENT_MAX


def position_receipt(picam: Picamera2) -> np.ndarray | None:
    """Feeds the receipt in small steps until a probe frame shows paper over the whole frame.

    Returns the accepted frame (to be saved as the first photo) or None if the receipt never arrived.
    """
    for probe in range(1, MAX_POSITION_PROBES + 1):
        if SETTLE_AFTER_MOVE > 0:
            time.sleep(SETTLE_AFTER_MOVE)
        frame = capture_frame(picam)
        top, bottom = paper_bands(frame)
        if receipt_fills_frame(frame):
            print(f"[INFO] Paragon w pozycji zdjęć (próba {probe}, papier: góra {top:.0%}, dół {bottom:.0%}).")
            return frame
        print(f"[INFO] Paragon jeszcze nie zakrywa kadru (papier: góra {top:.0%}, dół {bottom:.0%}), "
              f"dosuwanie o {POSITION_STEP} kroków.")
        move_steps(POSITION_STEP)
    return None


def wait_for_receipt(timeout: float = 0) -> bool:
    """Blocks until the IR sensor confirms a receipt in two consecutive readings.

    With timeout > 0 [s] it gives up after that time and returns False.
    """
    deadline = time.monotonic() + timeout if timeout > 0 else None
    while True:
        if is_receipt_detected():
            time.sleep(DETECT_CONFIRM_DELAY)
            if is_receipt_detected():
                return True
        if deadline is not None and time.monotonic() > deadline:
            return False
        time.sleep(LOOP_IDLE_DELAY)


def wait_for_clear() -> None:
    """Blocks until the IR sensor stops detecting paper (e.g. a jammed receipt is removed)."""
    if not is_receipt_detected():
        return
    print("[UWAGA] Czujnik IR nadal wykrywa papier. Usuń paragon z podajnika.")
    while is_receipt_detected():
        time.sleep(LOOP_IDLE_DELAY)


def run_session(picam: Picamera2) -> Path | None:
    """Scans one receipt: initial feed, move/stop/capture cycles, tail after IR loss, ejection.

    Returns the session folder, or None when the receipt never reached the camera.
    """
    session_dir = BASE_CAPTURE_DIR / datetime.now().strftime("session_%Y%m%d_%H%M%S")
    session_dir.mkdir(parents=True, exist_ok=True)
    print(f"[INFO] Wykryto paragon, start sesji: {session_dir}")

    # 1. Longer feed: the start of the receipt must travel from the IR sensor to the camera
    move_steps(INITIAL_FEED_STEPS)

    # 2. Probe photos (not saved): feed the receipt in small steps until it covers the whole
    #    frame. The receipt can slip on the roller and arrive later than the step count implies.
    frame = position_receipt(picam)
    if frame is None:
        print(f"[UWAGA] Paragon nie dojechał do kamery po {MAX_POSITION_PROBES} próbach "
              "(zacięcie lub poślizg?), przerwanie sesji.")
        move_steps(EJECT_STEPS)
        return None

    frame_idx = 0
    tail_chunks_left = TAIL_CHUNKS_AFTER_LOSS
    extra_chunks_left = TAIL_EXTRA_CHUNKS_MAX

    while True:
        # 3. Motor stopped: LED and camera on, photo, LED and camera off
        #    (the first photo is the accepted probe photo)
        if frame is None:
            if SETTLE_AFTER_MOVE > 0:
                time.sleep(SETTLE_AFTER_MOVE)
            frame = capture_frame(picam)
        frame_idx += 1
        frame_path = session_dir / f"frame_{frame_idx:04d}.jpg"
        save_frame(frame, frame_path)
        print(f"[INFO] Zapisano {frame_path.name}")

        if frame_idx >= MAX_FRAMES:
            print(f"[UWAGA] Osiągnięto limit {MAX_FRAMES} zdjęć, przerwanie sesji (zacięcie paragonu?).")
            break

        # 4. After the IR signal is lost, the end of the receipt is still in the guide before the camera,
        #    so extra chunks with photos are taken. A new detection (e.g. a brief signal drop
        #    on black print) restores the full number of tail chunks.
        #    The session ends when the trailing edge of the receipt is visible in the photo
        #    (background at the top of the frame); if the receipt moves slower than the step count
        #    implies, extra chunks are added (max. TAIL_EXTRA_CHUNKS_MAX).
        end_visible = receipt_end_visible(frame)
        frame = None
        if is_receipt_detected():
            tail_chunks_left = TAIL_CHUNKS_AFTER_LOSS
            extra_chunks_left = TAIL_EXTRA_CHUNKS_MAX
        elif end_visible:
            print("[INFO] Na zdjęciu widać koniec paragonu, zakończenie zdjęć.")
            break
        elif tail_chunks_left > 0:
            tail_chunks_left -= 1
        elif extra_chunks_left > 0:
            extra_chunks_left -= 1
            print("[INFO] Koniec paragonu jeszcze niewidoczny (wolny przesuw), dodatkowa porcja "
                  f"({TAIL_EXTRA_CHUNKS_MAX - extra_chunks_left}/{TAIL_EXTRA_CHUNKS_MAX}).")
        else:
            print("[UWAGA] Wykorzystano wszystkie porcje dobiegu, a końca paragonu nie widać na zdjęciu.")
            break

        # 5. Next feed chunk and motor stop
        move_steps(STEPS_PER_CHUNK)

    # 6. Extra steps without photos: eject the receipt from the guide
    move_steps(EJECT_STEPS)
    print(f"[INFO] Koniec sesji, zapisano {frame_idx} zdjęć.")
    return session_dir


def stitch_after_session(session_dir: Path | None, timings: dict[str, float]) -> None:
    """Stitches the frames of a finished session into one image (motor, LED and camera are off)."""
    if not STITCH_AFTER_SESSION or session_dir is None:
        return
    if stitch_session is None:
        print(f"[UWAGA] Sklejanie pominięte, brak modułu stitch/OpenCV ({_STITCH_IMPORT_ERROR}).")
        return
    print("[INFO] Sklejanie zdjęć w jeden obraz paragonu...")
    start = time.monotonic()
    try:
        result = stitch_session(session_dir)
    except Exception as exc:  # stitching must never stop the scanner
        print(f"[UWAGA] Błąd sklejania zdjęć: {exc}")
        return
    finally:
        timings["sklejanie"] = time.monotonic() - start
    if result is None:
        print("[UWAGA] Nie udało się skleić zdjęć tej sesji.")
        return
    ocr_after_session(session_dir, timings)


def ocr_after_session(session_dir: Path, timings: dict[str, float]) -> None:
    """Reads the stitched receipt and saves it as CSV (motor, LED and camera are off)."""
    if not OCR_AFTER_SESSION:
        return
    if ocr_receipt is None:
        print(f"[UWAGA] OCR pominięty, brak modułu ocr/OpenCV ({_OCR_IMPORT_ERROR}).")
        return
    print("[INFO] OCR paragonu i zapis do CSV...")
    start = time.monotonic()
    try:
        result = ocr_receipt(session_dir)
    except Exception as exc:  # OCR must never stop the scanner
        print(f"[UWAGA] Błąd OCR: {exc}")
        return
    finally:
        timings["ocr"] = time.monotonic() - start
    if result is None:
        print("[UWAGA] Nie udało się odczytać paragonu z tej sesji.")


def save_timings(session_dir: Path | None, timings: dict[str, float]) -> None:
    """Prints the stage durations and saves them to <session>/czasy.csv (stage;seconds, decimal comma)."""
    if session_dir is None or not session_dir.is_dir():
        return
    timings["razem"] = sum(timings.values())
    frames = len(list(session_dir.glob("frame_*.jpg")))
    text = ", ".join(f"{name} {value:.1f} s" for name, value in timings.items()).replace(".", ",")
    print(f"[INFO] Czasy ({frames} zdjęć): {text}.")
    try:
        with (session_dir / TIMINGS_FILE).open("w", encoding="utf-8-sig") as f:
            f.write("etap;sekundy\n")
            for name, value in timings.items():
                f.write(f"{name};{value:.1f}\n".replace(".", ","))
            f.write(f"zdjecia;{frames}\n")
    except OSError as exc:
        print(f"[UWAGA] Nie zapisano czasów: {exc}")


def _stop_on_sigterm(signum, frame) -> None:
    """SIGTERM (cancel from the web page, systemd stop) ends the program through the finally block,
    so the motor coils and the LED are always switched off."""
    raise SystemExit(EXIT_CANCELLED)


def main(argv: list[str] | None = None) -> int:
    """Main entry point waiting for receipt detection on the IR sensor.

    Without arguments the scanner works in a loop (receipt after receipt). With --once it scans
    one receipt and exits; webapp.py starts it this way from the "Skanuj paragon" button.
    """
    parser = argparse.ArgumentParser(description="Skaner paragonów (Raspberry Pi)")
    parser.add_argument("--once", action="store_true", help="zeskanuj jeden paragon i zakończ program")
    parser.add_argument("--wait-timeout", type=float, default=0,
                        help="maks. czas oczekiwania na paragon [s] (0 = bez limitu)")
    args = parser.parse_args(argv)
    signal.signal(signal.SIGTERM, _stop_on_sigterm)

    setup_gpio()
    picam = None
    exit_code = EXIT_OK

    try:
        picam = create_camera()
        while True:
            print("[INFO] Oczekiwanie na paragon (IR BCM 24 = HIGH)...")
            if not wait_for_receipt(args.wait_timeout):
                print(f"[UWAGA] Nie wykryto paragonu w ciągu {args.wait_timeout:.0f} s.")
                exit_code = EXIT_NO_RECEIPT
                break
            timings: dict[str, float] = {}
            start = time.monotonic()
            session_dir = run_session(picam)
            timings["skanowanie"] = time.monotonic() - start   # from detection to ejection
            stitch_after_session(session_dir, timings)
            save_timings(session_dir, timings)
            if args.once:
                if session_dir is None:
                    exit_code = EXIT_SESSION_FAILED
                if is_receipt_detected():
                    print("[UWAGA] Czujnik IR nadal wykrywa papier. Usuń paragon z podajnika.")
                break
            wait_for_clear()
    except KeyboardInterrupt:
        print("\n[INFO] Przerwano przez użytkownika.")
    finally:
        release_stepper()
        GPIO.output(LED_PIN, GPIO.LOW)
        if picam is not None:
            picam.close()
        GPIO.cleanup()
        print("[INFO] Wyłączono napęd, oświetlenie i kamerę, zwolniono GPIO.")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
