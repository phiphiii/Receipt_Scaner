# Receipt scanner

A receipt scanner prototype built on a Raspberry Pi 4. The device pulls in an inserted receipt,
photographs it piece by piece, stitches the photos into one image, reads the text with Tesseract
(OCR) and saves the purchased items to CSV files. The results are reviewed and corrected on the
device's web page, which also shows a summary of expenses by month and by category.
All data stays locally on the Raspberry Pi's memory card.

The user interface and the program messages are in Polish, because the scanner is designed for
Polish receipts.

## Table of contents

- [Repository structure](#repository-structure)
- [Hardware](#hardware)
- [Required software](#required-software)
- [Preparing the Raspberry Pi and the camera](#preparing-the-raspberry-pi-and-the-camera)
- [Installation and start-up](#installation-and-start-up)
- [Working on a computer without the device](#working-on-a-computer-without-the-device)
- [Calibration](#calibration)
- [Rules for code changes](#rules-for-code-changes)
- [User guide (short)](#user-guide-short)

## Repository structure

| Path | Contents |
|---|---|
| `scanner.py` | scanning control program: IR sensor, stepper motor, LED lighting and camera; after a session it runs stitching and OCR |
| `stitch.py` | stitching the frames of a session into one receipt image |
| `preprocess.py` | cleaning single frames (paper cropping, brightness equalization, binarization, removal of print showing through) |
| `ocr.py` | reading the stitched receipt with Tesseract (`pol` model) and saving to CSV |
| `webapp.py` | the device's web page (Flask, port 8000) |
| `templates/`, `static/` | HTML templates of the subpages and the style sheet |
| `receipt-web.service`, `install_web_service.sh` | `systemd` service that starts the web page when the RPi boots and the script that installs it |
| `test_ocr.py` | accuracy and time test of reading the scanned receipts |
| `requirements.txt` | Python libraries |

All programs are in the root folder, because they import each other (`scanner.py` calls
`stitch.py` and `ocr.py` after a session, and the web page starts `scanner.py`).

## Hardware

| Component | Connection (BCM numbering) |
|---|---|
| 28BYJ-48 stepper motor + ULN2003 driver | 5 V supply; IN1 = 17, IN2 = 27, IN3 = 22, IN4 = 23; 4096 half-steps per shaft revolution |
| Reflective IR sensor (TCRT5000) | **3.3 V** supply (at 5 V the sensor output could damage the GPIO); signal on 24, high state = receipt |
| 5 V COB LED strip | plus from the RPi 5 V pin, ground switched by a MOSFET module (low-side switch) controlled from pin 18 |
| Camera with the IMX519 sensor | CSI connector, handled by `picamera2`; focus set manually (approx. 6 cm from the receipt) |

The pin numbers are the constants `STEPPER_PINS`, `IR_PIN` and `LED_PIN` at the top of `scanner.py`.
The IR sensor sensitivity is set with the potentiometer on its module.

## Required software

On the Raspberry Pi:

- Raspberry Pi OS with the `libcamera` library,
- Git,
- Python 3 with libraries from the system packages:
  ```bash
  sudo apt install python3-opencv python3-numpy python3-pil python3-picamera2 python3-rpi.gpio python3-flask
  ```
  install `picamera2` and `RPi.GPIO` only from `apt`: the `pip` versions do not work with the
  system camera and GPIO drivers,
- Tesseract with the Polish model (without it the scanner saves and stitches the photos, but does
  not read them):
  ```bash
  sudo apt install tesseract-ocr tesseract-ocr-pol
  ```

On a computer (for work on stitching, OCR and the web page): Python 3,
`pip install -r requirements.txt` and Tesseract with the Polish model
(macOS: `brew install tesseract tesseract-lang`).

## Preparing the Raspberry Pi and the camera

The IMX519 camera is not detected automatically. Set in `/boot/firmware/config.txt`:

```ini
camera_auto_detect=0
dtoverlay=imx519
```

After rebooting the RPi, check the camera with `rpicam-hello --list-cameras`. If the camera is not
found, check the orientation and seating of the ribbon cable in the connector.

## Installation and start-up

```bash
git clone https://github.com/phiphiii/Receipt_Scaner.git
cd Receipt_Scaner
./install_web_service.sh          # web page as a systemd service, starts with the system
```

The script prints the page address, `http://<RPi address>:8000`. Web page logs:
`journalctl -u receipt-web.service -f`.

The scanner is started from the web page (**Skanowanie** tab) or from the console:

```bash
python3 scanner.py                       # loop: every inserted receipt is a separate session
python3 scanner.py --once                # one receipt, then the program ends
python3 scanner.py --once --wait-timeout 120   # wait for a receipt for at most 120 s
```

Exit codes: 0 OK, 2 no receipt, 3 the receipt did not reach the camera, 4 interrupted (SIGTERM).

The data is saved in `~/receipt_scanner/captures/session_YYYYMMDD_HHMMSS/`:

| File | Contents |
|---|---|
| `frame_NNNN.jpg` | consecutive photos of the receipt |
| `czasy.csv` | times of the session stages and the number of photos |
| `stitched/receipt_gray.png`, `stitched/receipt_clean.png` | stitched receipt (grayscale and black-and-white) |
| `ocr/receipt.csv`, `ocr/receipt_summary.csv` | items, and the header with the totals (semicolon, decimal comma, opens in Polish Excel) |
| `ocr/receipt_ocr.txt` | raw text from Tesseract |
| `ocr/wzorzec.csv`, `ocr/wzorzec_summary.csv` | reference checked manually on the web page (for `test_ocr.py`) |
| `czytelnosc.txt` | print legibility rating saved on the web page |

The data folder of the web page is set by the `RECEIPTS_DIR` variable, the port by `RECEIPTS_PORT`.

Updating the code on the RPi:

```bash
git pull
sudo systemctl restart receipt-web.service
```

After a change in `ocr.py` there is no need to scan again: the **Odczytaj paragon ponownie**
(read the receipt again) button on the receipt subpage reads the saved image with the new version
of the program.

## Working on a computer without the device

`stitch.py`, `ocr.py`, `preprocess.py`, `test_ocr.py` and `webapp.py` do not use the GPIO or the
camera, so they run on a regular computer with a copy of a session folder from the RPi:

```bash
python3 stitch.py <session folder> --debug                   # stitching + map of where the fragments come from
python3 ocr.py <session folder> -o <output folder> --text    # reading + raw text of all variants
RECEIPTS_DIR=<copy of captures> python3 webapp.py            # web page at http://localhost:8000
python3 test_ocr.py <copy of captures> --szczegoly           # OCR test against the references
```

Scanning from the web page does not work on a computer (no sensor, motor or camera); the rest
of the page works as on the RPi.

`test_ocr.py` reads again the receipts marked as checked on the web page and compares the result
with the reference (report in `test_ocr_raport.csv`). Run it before and after a change in `ocr.py`:
a worse result on any receipt means that the fix breaks another receipt layout.
Do not run several readings at once: Tesseract uses all cores and the following readings exceed
the time limit.

## Calibration

Parameters that depend on the particular device are constants at the top of `scanner.py`,
marked with the `TO CALIBRATE` comment:

| Parameter | How to choose it |
|---|---|
| `LENS_POSITION` | take test photos with the lighting on for several lens positions (e.g. `rpicam-still --lens-position <dioptres> -o test.jpg`); set the value with the sharpest text (approx. 16.7 dioptres for approx. 6 cm) |
| `EXPOSURE_TIME_US`, `ANALOGUE_GAIN` | bright paper, print not overexposed |
| `PAPER_BRIGHTNESS_MIN` | threshold between the brightness of the paper and the background behind the receipt |
| `INITIAL_FEED_STEPS` | distance from the IR sensor to the camera frame |
| `STEPS_PER_CHUNK` | feed between photos; smaller than the frame height, so that the frames overlap |
| `TAIL_CHUNKS_AFTER_LOSS` | approx. `INITIAL_FEED_STEPS / STEPS_PER_CHUNK` |
| `EJECT_STEPS` | after the session the receipt must leave the guide completely |

`STEP_DELAY` should not go below approx. 0.001 s, because the motor loses steps.

## Rules for code changes

- **Sequential control:** the motor never runs at the same time as the LED and the camera.
  Running them together caused voltage drops (*Low voltage warning*) and heating of the RPi, and
  a photo taken in motion is blurred.
- The camera is configured once at start-up and only switched on and off for each photo
  (do not create `Picamera2()` again for every frame).
- The `finally` blocks always switch off the motor coils and the LED, also after Ctrl+C and after
  an interruption from the web page.
- `scanner.py` does not run outside the RPi; after changes check at least the syntax
  (`python3 -m py_compile scanner.py`) and test the behaviour on the device.
- Docstrings and comments in the code in English, `print` messages in Polish, parameters as
  UPPERCASE constants at the top of the file with a comment and a unit.

## User guide (short)

1. Connect the RPi power supply. The web page starts by itself; open `http://<RPi address>:8000`
   on a computer or phone in the same local network.
2. In the **Skanowanie** (scanning) tab click **Skanuj paragon** (scan receipt) and within 120 s
   insert the receipt (up to 80 mm wide, flat, without creases) **print side down**. Let go of it
   when the rollers start pulling it in, and after it is ejected take it out on the other side.
3. After stitching and reading (usually several tens of seconds) the page goes to the receipt
   subpage by itself. Compare the result with the paper receipt: first the highlighted rows (least
   certain reading) and the **do sprawdzenia** (to check) tag (sum of the items different from the
   receipt total). Correct the fields, assign categories, choose the print legibility and click
   **Zapisz** (save).
4. The summary of expenses by month and category is in the **Paragony** (receipts) tab.
5. Receipts are deleted to the **Kosz** (bin) tab, from where they can be restored or deleted
   permanently (this cannot be undone).

| Message | What to do |
|---|---|
| Nie wykryto paragonu w ciągu 120 s (no receipt detected within 120 s) | insert the receipt and click **Skanuj paragon** again |
| Paragon nie dojechał do kamery (the receipt did not reach the camera) | the receipt jammed or the rollers slip; take it out, straighten it and scan it again |
| Zdjęcia zapisane, ale sklejanie lub OCR się nie udały (photos saved, but stitching or OCR failed) | details in the scanning log on the web page |
| Skaner zajęty (scanner busy) | `scanner.py` is already running outside the web page (e.g. from the console); wait until it ends |
| Skanowanie przerwane (scanning interrupted) | take out by hand the receipt that stayed in the feeder |

**Safety:** do not put fingers or other objects into the slot during scanning, do not pull the
receipt out by force (first **Przerwij skanowanie**, stop scanning) and do not disconnect the
power during scanning and reading.
