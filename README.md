# Receipt scanner

A receipt scanner prototype built on a Raspberry Pi 4. The device pulls in an inserted receipt,
photographs it piece by piece, stitches the photos into one image, reads the text with Tesseract
(OCR) and saves the purchased items to CSV files. The results are reviewed and corrected on the
device's web page, which also shows a summary of expenses by month and by category.
All data stays locally on the Raspberry Pi's memory card.

The prototype was built as part of a BSc thesis at the Gdańsk University of Technology. In a test
on 27 receipts from various shops, 90% of the compared fields of legible receipts were read
correctly (92–97% of item amounts, quantities and unit prices). Scanning, stitching and reading
one receipt takes about 2–3 minutes on the Raspberry Pi 4.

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
- [How the receipt is read](#how-the-receipt-is-read)
- [User guide (short)](#user-guide-short)
- [Known limitations](#known-limitations)

## Repository structure

| Path | Contents |
|---|---|
| `scanner.py` | scanning control program: IR sensor, stepper motor, LED lighting and camera; after a session it runs stitching and OCR |
| `stitch.py` | stitching the frames of a session into one receipt image |
| `preprocess.py` | cleaning single frames (paper cropping, brightness equalization, binarization, removal of print showing through) |
| `ocr.py` | reading the stitched receipt with Tesseract (`pol` model) and saving to CSV |
| `webapp.py` | the device's web page (Flask, port 8000) |
| `templates/`, `static/` | HTML templates of the subpages and the style sheet |
| `receipt-web.service`, `install_web_service.sh` | `systemd` service that starts the web page when the RPi boots, and the script that installs it |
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
| `ocr/receipt_ocr_original.csv` | OCR result from before the first manual edit on the web page |
| `ocr/wzorzec.csv`, `ocr/wzorzec_summary.csv` | reference checked manually on the web page (for `test_ocr.py`) |
| `czytelnosc.txt` | print legibility rating saved on the web page (`czytelny`, `lekko_wyblakly`, `wyblakly`) |
| `web/` | JPEG previews of the photos for the web page |

Other files in `captures/`:

| File | Contents |
|---|---|
| `kosz/session_…` | receipts deleted on the web page (the bin), not counted in the summaries |
| `sklepy.txt` | shop names learned from corrections on the web page (see below) |
| `.web_scan.log` | log of the last scan started from the web page |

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

## How the receipt is read

1. **Scanning** (`scanner.py`): the IR sensor detects the receipt, the feeder moves it in front of
   the camera, and photos are taken with the motor stopped and the LED on only for the exposure.
   Between photos the receipt moves by about a quarter of the frame height, so every line is on
   three or four frames.
2. **Stitching** (`stitch.py`): the shift between frames is measured on the images (template
   matching refined with ECC), because the paper slips on the rollers. For every block of a line
   the sharpest frame is chosen, and the clean black-and-white image is stitched from frames that
   were binarized separately (`preprocess.py`).
3. **OCR** (`ocr.py`): Tesseract (`tesseract … -l pol --psm 6 … tsv`, called as a program, without
   `pytesseract`) reads eight variants of the image (original, thicker, blurred, half size, digits
   only, two grayscale variants and the whole page). The values of each item are chosen by voting;
   a reading where quantity × price = value counts twice, and the name is chosen character by
   character. Discounts are assigned to their items.
4. **Sum check**: the sum of the items is compared with the printed total (`SUMA PLN`), the sales
   per VAT group and the tax amounts (`PTU A 23% 1,01`). If they do not match, other readings of
   at most three lines are tried. Every such change is described in the `uwagi` column.

Some receipt layouts need special handling, e.g. deposits for returnable packaging (`kaucja`,
not included in the item sum), fuel station receipts with the amounts on the next line, unit
letters read as digits (`BOCZEK 1506` → `BOCZEK 150G`) and repeated products with a doubtful
reading. The code contains no list of shop chains and no shop-specific rules. When a corrected
shop name is saved on the receipt subpage, it is added to `captures/sklepy.txt` together with the
misread spelling (`H&M ; HóH Hennes 6 Hauritz`); later receipts whose header matches a name or
spelling in the file (similarity ≥ 80%) get the name written by the user. A wrong entry is removed
by editing the file.

## User guide (short)

1. Hold the device in the air or put it over a bin or container: the receipt is ejected through
   the slot in the bottom wall and gets stuck on the legs when the device stands on a flat surface.
   Connect the RPi power supply. The web page starts by itself; open `http://<RPi address>:8000`
   on a computer or phone in the same local network.
2. In the **Skanowanie** (scanning) tab click **Skanuj paragon** (scan receipt) and within 120 s
   insert the receipt (up to 80 mm wide, flat, without creases, glued to two sheets of office
   paper, see [Known limitations](#known-limitations)) **print side down**. Let go of it
   when the rollers start pulling it in, and after it is ejected take it out on the other side.
3. After stitching and reading (usually several tens of seconds) the page goes to the receipt
   subpage by itself. Compare the result with the paper receipt: first the highlighted rows (least
   certain reading) and the **do sprawdzenia** (to check) tag (sum of the items different from the
   receipt total). Correct the fields, assign categories, choose the print legibility and click
   **Zapisz** (save). As the receipt total enter `SUMA PLN`, not `DO ZAPŁATY` (which includes the
   deposit). Check **Paragon sprawdzony** (checked receipt) to save the corrected data as a
   reference for `test_ocr.py`.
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

## Known limitations

- The feeder does not press the thin thermal paper firmly enough against the acrylic wall, so the
  receipt has to be glued to two sheets of office paper before scanning. Moving the rollers by
  about 1 mm or using a ring of a different rubber should fix it, but needs a new enclosure.
- There is too little space under the exit slot; the device has to be held up or put over a bin.
- The camera is moved away from the receipt (at least 60 mm) on a temporary cardboard mount.
- Processing takes about 140 s on average (about 60 s scanning, 40 s stitching, 40 s OCR).
  Almost all of the OCR time is spent in Tesseract on the eight image variants.
- Faded receipts are read poorly (34% of the fields in the test); scan receipts soon after
  shopping. The date, time and receipt total are read less reliably than the items, but a
  missing date or a wrong total is clearly visible on the receipt subpage.
