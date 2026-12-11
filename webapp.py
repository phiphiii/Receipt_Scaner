#!/usr/bin/env python3
"""Simple web page for browsing and correcting scanned receipts (Flask).

The page reads the session folders written by scanner.py:

    ~/receipt_scanner/captures/session_YYYYMMDD_HHMMSS/
        frame_NNNN.jpg                 raw photos (scanner.py)
        stitched/receipt_gray.png      stitched photo of the whole receipt (stitch.py)
        stitched/receipt_clean.png     cleaned black-and-white receipt (stitch.py)
        ocr/receipt.csv                purchase lines and discounts (ocr.py)
        ocr/receipt_summary.csv        header data and check sums (ocr.py)

Pages:
    /                      monthly summary (sum per month and per category) and the list of
                           receipts grouped by month of purchase,
    /paragon/<session>     photo, cleaned photo and an editable list of items with categories,
    /paragon/<session>/usun  (POST) moves the receipt to the trash (captures/kosz/) after a confirmation,
    /kosz                  trash: read-only receipts, restore or delete permanently (one or all),
    /skanowanie            "Skanuj paragon": starts scanner.py --once and shows its progress,
    /paragon/<session>/ocr   (POST) runs ocr.py again on stitched/receipt_clean.png and overwrites
                             the CSV files (manual corrections and categories are lost).

Saving an edited receipt rewrites ocr/receipt.csv (same columns, ";" and decimal comma)
and updates the item sum in ocr/receipt_summary.csv. Before the first save, the
unchanged OCR result is copied to ocr/receipt_ocr_original.csv, so the OCR output
can still be compared with the corrected one.

The page only reads and writes files; it never touches GPIO, the motor or the camera,
so it can run all the time next to scanner.py.

Run by hand:   python3 webapp.py            (then open http://<RPi address>:8000)
Run on boot:   ./install_web_service.sh     (systemd unit receipt-web.service)
"""

from __future__ import annotations

import csv
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from pathlib import Path

from flask import Flask, abort, jsonify, redirect, render_template, request, send_file, url_for

try:
    from PIL import Image
except ImportError:                       # Pillow missing: full-size images are served instead of previews
    Image = None

_OCR_LOCK = threading.Lock()              # Only one OCR run at a time (it is heavy for the RPi CPU)


def run_ocr(session_path: Path) -> bool:
    """Runs ocr.py again on the stitched clean image; returns True when a new CSV was written.

    The import is lazy, so the page still starts when OpenCV or numpy are missing.
    """
    try:
        from ocr import ocr_receipt
    except ImportError as exc:
        print(f"[UWAGA] Ponowny odczyt niemożliwy, brak modułu ocr/OpenCV ({exc}).")
        return False
    with _OCR_LOCK:
        try:
            return ocr_receipt(session_path) is not None
        except Exception as exc:          # OCR errors must not stop the page
            print(f"[UWAGA] Błąd OCR dla {session_path.name}: {exc}")
            return False


# --- Configuration ---
BASE_CAPTURE_DIR = Path(os.environ.get("RECEIPTS_DIR", Path.home() / "receipt_scanner" / "captures"))
                                          # Same folder as BASE_CAPTURE_DIR in scanner.py; RECEIPTS_DIR overrides it
HOST = os.environ.get("RECEIPTS_HOST", "0.0.0.0")  # 0.0.0.0 = reachable from other devices in the local network
PORT = int(os.environ.get("RECEIPTS_PORT", "8000"))  # TCP port of the page (ports below 1024 would need root)

DATE_PATTERN = re.compile(r"^\d{4}-(0[1-9]|1[0-2])-\d{2}$")  # Receipt date from ocr.py (YYYY-MM-DD)
MONTH_NAMES = ["styczeń", "luty", "marzec", "kwiecień", "maj", "czerwiec", "lipiec",
               "sierpień", "wrzesień", "październik", "listopad", "grudzień"]
SESSION_PATTERN = re.compile(r"^session_\d{8}_\d{6}$")  # Accepted session folder names (also blocks path tricks)
STITCHED_SUBDIR = "stitched"              # Same as stitch.py OUTPUT_SUBDIR
OCR_SUBDIR = "ocr"                        # Same as ocr.py OUTPUT_SUBDIR
PREVIEW_SUBDIR = "web"                    # Cached preview images created by this page inside the session folder
ITEMS_CSV = "receipt.csv"
SUMMARY_CSV = "receipt_summary.csv"
ORIGINAL_ITEMS_CSV = "receipt_ocr_original.csv"  # Copy of the OCR result made before the first manual edit
REFERENCE_ITEMS_CSV = "wzorzec.csv"       # Lines checked by a person ("Paragon sprawdzony"), reference for test_ocr.py
REFERENCE_SUMMARY_CSV = "wzorzec_summary.csv"  # Header and sums of the checked receipt, reference for test_ocr.py
READABILITY_FILE = "czytelnosc.txt"       # Print readability chosen on the page, in the session folder (not overwritten by OCR)
READABILITY = {"czytelny": "czytelny", "lekko_wyblakly": "lekko wyblakły", "wyblakly": "wyblakły"}  # value -> label
TIMINGS_FILE = "czasy.csv"                # Stage durations saved by scanner.py (same as scanner.py TIMINGS_FILE)
TIMING_LABELS = {"skanowanie": "skanowanie", "sklejanie": "sklejanie", "ocr": "OCR", "razem": "razem"}

CSV_DELIMITER = ";"                       # Same as ocr.py
CSV_ENCODING = "utf-8-sig"                # Same as ocr.py (UTF-8 with BOM for Excel)
ITEM_COLUMNS = ["lp", "typ", "nazwa", "ilosc", "cena_jedn", "wartosc", "ptu",
                "dotyczy_lp", "zgodnosc_odczytow", "uwagi", "kategoria"]  # Column order of receipt.csv (ocr.py write_csv)
ITEM_KINDS = ["pozycja", "rabat", "kaucja"]  # Values of the "typ" column ("kaucja": deposit, not counted in sums)
DEPOSIT_KIND = "kaucja"                   # Returnable packaging deposit: paid back on return, so not an expense
CATEGORIES = [                            # Product categories offered in the "kategoria" column (empty = not assigned)
    "Jedzenie", "Napoje", "Słodycze", "Używki", "Detergenty i kosmetyki", "Zdrowie i apteka",
    "Narzędzia", "Artykuły papiernicze", "Dom i ogród", "Odzież i obuwie", "Elektronika",
    "Zwierzęta", "Torby i opakowania", "Inne",
]
CATEGORY_COLORS = {                       # Colour of each category in the spending bar on the main page
    "Jedzenie": "#00bcd4", "Napoje": "#4a90e2", "Słodycze": "#e57399", "Używki": "#9b6ad6",
    "Detergenty i kosmetyki": "#5cc8a8", "Zdrowie i apteka": "#e05a4f", "Narzędzia": "#a0825a",
    "Artykuły papiernicze": "#e8c547", "Dom i ogród": "#7cb342", "Odzież i obuwie": "#f08c3a",
    "Elektronika": "#7986cb", "Zwierzęta": "#c9a27e", "Torby i opakowania": "#8fa3ad", "Inne": "#b0b0b0",
    "Bez kategorii": "rgb(90,90,90)",
}
LOW_AGREEMENT_PCT = 60                    # Lines with lower OCR agreement [%] are highlighted for checking
EDITABLE_SUMMARY_FIELDS = ["sklep", "data", "godzina", "suma_wydrukowana"]  # Header fields editable on the page

MESSAGES = {                              # Messages shown after a redirect: key -> (style, text)
    "zapisano": ("ok", "Zapisano zmiany w pliku CSV."),
    "zapisano_wzorzec": ("ok", "Zapisano zmiany, paragon jest oznaczony jako sprawdzony (wzorzec do testu OCR)."),
    "odczytano": ("ok", "Paragon został odczytany ponownie, wartości z pliku CSV zastąpiono nowym wynikiem OCR."),
    "blad_ocr": ("err", "Ponowny odczyt nie powiódł się (brak Tesseracta/OpenCV albo błąd OCR), dane paragonu nie zostały zmienione."),
    "skaner_zajety": ("err", "Skaner już działa (uruchomiony ręcznie albo z innej karty), poczekaj na koniec skanowania."),
    "w_koszu": ("ok", "Przeniesiono do kosza: {n}. Paragony można przywrócić z kosza."),
    "nic_nie_wybrano": ("err", "Nie zaznaczono żadnego paragonu."),
    "przywrocono": ("ok", "Przywrócono z kosza: {n}."),
    "usunieto_na_stale": ("ok", "Usunięto na stałe: {n}."),
    "konflikt_nazwy": ("err", "Paragon o tej nazwie już istnieje w miejscu docelowym, nic nie zmieniono."),
    "brak_obrazu": ("err", "Brak oczyszczonego zdjęcia (stitched/receipt_clean.png), nie można odczytać paragonu ponownie."),
}

LEARNED_SHOPS_FILE = "sklepy.txt"         # Shops corrected by the user, read by ocr.py (same as ocr.py LEARNED_SHOPS_FILE)
SHOP_SPELLING_SIMILARITY = 0.8            # A misread name less similar (0-1) than this to the shop is saved as its spelling
TRASH_SUBDIR = "kosz"                     # Deleted receipts are moved here (captures/kosz/session_...) and can be restored

SCANNER_SCRIPT = Path(__file__).with_name("scanner.py")  # Started with --once by the "Skanuj paragon" button
SCAN_WAIT_TIMEOUT = 120                   # How long the scanner started from the page waits for a receipt [s]
SCAN_LOG_NAME = ".web_scan.log"           # Output of the scanner started from the page (inside BASE_CAPTURE_DIR)
SCAN_LOG_TAIL_LINES = 12                  # Number of last log lines shown on the scanning page
SCANNER_PROCESS_PATTERN = r"python3? .*scanner\.py"  # Pattern of a running scanner process (pgrep -f)

PREVIEW_WIDTH_PX = 900                    # Width of the preview images shown on the page [px]
PREVIEW_JPEG_QUALITY = 85                 # JPEG quality of the previews [%]

app = Flask(__name__)


# --- Number helpers (decimal comma as in the CSV) ---
def parse_amount(text: str) -> Decimal | None:
    """Parses '16,39', '16.39' or '-2,01'; returns None for an empty or invalid value."""
    text = (text or "").strip().replace(" ", "").replace(" ", "").replace(",", ".")
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def fmt_amount(value: Decimal | None) -> str:
    """Formats money with two decimals and a decimal comma, like ocr.py."""
    return "" if value is None else f"{value.quantize(Decimal('0.01')):.2f}".replace(".", ",")


def fmt_qty(value: Decimal | None) -> str:
    """Formats a quantity without trailing zeros (1, 0,512)."""
    if value is None:
        return ""
    text = f"{value.normalize():f}"
    return text.replace(".", ",")


# --- Reading session folders ---
@dataclass
class ReceiptInfo:
    """One session folder as shown in the receipt list."""
    session: str
    date: str
    time: str
    shop: str
    total: Decimal | None
    items: int
    sums_ok: str            # "tak", "nie" or "" (unknown)
    has_ocr: bool
    edited: bool
    reference: bool         # Checked by a person, has a reference for test_ocr.py
    readability: str        # Key of READABILITY ("czytelny" when not set)
    categories: list[tuple[str, Decimal]]  # Item sums per category (category_totals)

    @property
    def month(self) -> str:
        """Month of the purchase as YYYY-MM (date from the receipt, else from the scan)."""
        return self.date[:7]


def trash_dir() -> Path:
    """Folder with receipts moved to the trash (inside BASE_CAPTURE_DIR, not listed as a session)."""
    return BASE_CAPTURE_DIR / TRASH_SUBDIR


def session_dir(session: str, in_trash: bool = False) -> Path:
    """Returns the folder of a session (or of a session in the trash), or 404 for unknown or invalid names."""
    if not SESSION_PATTERN.match(session):
        abort(404)
    path = (trash_dir() if in_trash else BASE_CAPTURE_DIR) / session
    if not path.is_dir():
        abort(404)
    return path


def read_items(path: Path) -> list[dict[str, str]]:
    """Reads receipt.csv as a list of rows (dicts with all ITEM_COLUMNS)."""
    if not path.exists():
        return []
    with path.open(newline="", encoding=CSV_ENCODING) as f:
        rows = list(csv.DictReader(f, delimiter=CSV_DELIMITER))
    return [{col: (row.get(col) or "") for col in ITEM_COLUMNS} for row in rows]


def read_summary(path: Path) -> dict[str, str]:
    """Reads receipt_summary.csv (pole;wartosc) into an ordered dict."""
    if not path.exists():
        return {}
    with path.open(newline="", encoding=CSV_ENCODING) as f:
        rows = list(csv.reader(f, delimiter=CSV_DELIMITER))
    return {row[0]: (row[1] if len(row) > 1 else "") for row in rows[1:] if row}


def atomic_write_csv(path: Path, rows: list[list[str]]) -> None:
    """Writes a CSV through a temporary file, so a power cut never leaves half a file."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="", encoding=CSV_ENCODING) as f:
        csv.writer(f, delimiter=CSV_DELIMITER).writerows(rows)
    os.replace(tmp, path)


def items_total(items: list[dict[str, str]]) -> Decimal:
    """Sum of the 'wartosc' column (discounts are negative, deposits are left out)."""
    return sum((parse_amount(it["wartosc"]) or Decimal(0) for it in items if it["typ"] != DEPOSIT_KIND), Decimal(0))


def deposit_total(items: list[dict[str, str]]) -> Decimal | None:
    """Sum of the deposit lines, None when the receipt has none."""
    deposits = [parse_amount(it["wartosc"]) or Decimal(0) for it in items if it["typ"] == DEPOSIT_KIND]
    return sum(deposits, Decimal(0)) if deposits else None


def category_totals(items: list[dict[str, str]]) -> list[tuple[str, Decimal]]:
    """Sum per category; a discount counts in the category of the line it applies to, deposits are left out."""
    by_lp = {it["lp"]: it for it in items}
    totals: dict[str, Decimal] = {}
    for it in items:
        if it["typ"] == DEPOSIT_KIND:
            continue
        category = it.get("kategoria", "")
        if it["typ"] == "rabat" and not category:
            category = by_lp.get(it["dotyczy_lp"], {}).get("kategoria", "")
        value = parse_amount(it["wartosc"]) or Decimal(0)
        totals[category or "Bez kategorii"] = totals.get(category or "Bez kategorii", Decimal(0)) + value
    order = CATEGORIES + ["Bez kategorii"]
    return sorted(totals.items(), key=lambda kv: order.index(kv[0]))


def session_datetime(session: str) -> tuple[str, str]:
    """Date and time taken from the folder name session_YYYYMMDD_HHMMSS."""
    stamp = session.removeprefix("session_")
    return f"{stamp[0:4]}-{stamp[4:6]}-{stamp[6:8]}", f"{stamp[9:11]}:{stamp[11:13]}"


def receipt_info(path: Path) -> ReceiptInfo:
    """Builds the list entry of one session folder."""
    ocr_dir = path / OCR_SUBDIR
    items = read_items(ocr_dir / ITEMS_CSV)
    summary = read_summary(ocr_dir / SUMMARY_CSV)
    scan_date, scan_time = session_datetime(path.name)
    total = parse_amount(summary.get("suma_wydrukowana", "")) or parse_amount(summary.get("suma_pozycji", ""))
    if total is None and items:
        total = items_total(items)
    date = summary.get("data", "")
    if not DATE_PATTERN.match(date) or date > scan_date:  # missing, misread or future date ("2076"): use the scan date
        date = scan_date
    return ReceiptInfo(
        session=path.name,
        date=date,
        time=summary.get("godzina") or scan_time,
        shop=summary.get("sklep", ""),
        total=total,
        items=sum(1 for it in items if it["typ"] == "pozycja"),
        sums_ok=summary.get("suma_zgodna", ""),
        has_ocr=(ocr_dir / ITEMS_CSV).exists(),
        edited=(ocr_dir / ORIGINAL_ITEMS_CSV).exists(),
        reference=(ocr_dir / REFERENCE_ITEMS_CSV).exists(),
        readability=read_readability(path),
        categories=category_totals(items),
    )


def list_receipts(in_trash: bool = False) -> list[ReceiptInfo]:
    """All session folders (or all receipts in the trash), newest purchase first."""
    folder = trash_dir() if in_trash else BASE_CAPTURE_DIR
    if not folder.is_dir():
        return []
    sessions = [p for p in folder.iterdir() if p.is_dir() and SESSION_PATTERN.match(p.name)]
    receipts = [receipt_info(p) for p in sessions]
    return sorted(receipts, key=lambda r: (r.date, r.time, r.session), reverse=True)


@dataclass
class MonthSummary:
    """Receipts of one month with the monthly sum and the sum per category."""
    month: str                            # YYYY-MM
    receipts: list[ReceiptInfo]
    total: Decimal
    categories: dict[str, Decimal]

    @property
    def label(self) -> str:
        year, month = self.month.split("-")
        return f"{MONTH_NAMES[int(month) - 1]} {year}"


def group_by_month(receipts: list[ReceiptInfo]) -> list[MonthSummary]:
    """Groups receipts (already sorted newest first) by month of purchase."""
    months: dict[str, MonthSummary] = {}
    for r in receipts:
        m = months.setdefault(r.month, MonthSummary(r.month, [], Decimal(0), {}))
        m.receipts.append(r)
        m.total += r.total or Decimal(0)
        for name, value in r.categories:
            m.categories[name] = m.categories.get(name, Decimal(0)) + value
    return list(months.values())


def image_paths(path: Path) -> dict[str, Path | None]:
    """Photo of the receipt (stitched grayscale, else the first frame) and the cleaned image."""
    photo = path / STITCHED_SUBDIR / "receipt_gray.png"
    if not photo.exists():
        frames = sorted(path.glob("frame_*.jpg"))
        photo = frames[0] if frames else None
    clean = path / STITCHED_SUBDIR / "receipt_clean.png"
    return {"photo": photo, "clean": clean if clean.exists() else None}


def preview_of(source: Path, session_path: Path, name: str) -> Path:
    """Returns a cached, downscaled JPEG of an image (the stitched PNG can be several MB)."""
    if Image is None:
        return source
    preview = session_path / PREVIEW_SUBDIR / f"{name}.jpg"
    if preview.exists() and preview.stat().st_mtime >= source.stat().st_mtime:
        return preview
    try:
        preview.parent.mkdir(exist_ok=True)
        with Image.open(source) as img:
            img = img.convert("L")
            if img.width > PREVIEW_WIDTH_PX:
                height = round(img.height * PREVIEW_WIDTH_PX / img.width)
                img = img.resize((PREVIEW_WIDTH_PX, height), Image.LANCZOS)
            img.save(preview, "JPEG", quality=PREVIEW_JPEG_QUALITY)
        return preview
    except OSError:                       # read-only folder or broken image: fall back to the original file
        return source


# --- Saving an edited receipt ---
def rows_from_form(form, old_items: list[dict[str, str]]) -> tuple[list[dict[str, str]], list[str]]:
    """Reads the edited table from the form; returns the rows and a list of error messages.

    OCR agreement and notes are not editable: they are copied from the old line with the same number.
    """
    old = {it["lp"]: it for it in old_items}
    rows, errors = [], []
    for row_id in form.getlist("row"):
        if form.get(f"usun-{row_id}"):
            continue
        name = form.get(f"nazwa-{row_id}", "").strip()
        qty_text = form.get(f"ilosc-{row_id}", "")
        price_text = form.get(f"cena_jedn-{row_id}", "")
        total_text = form.get(f"wartosc-{row_id}", "")
        if not (name or qty_text.strip() or price_text.strip() or total_text.strip()):
            continue                      # empty new row
        kind = form.get(f"typ-{row_id}", "pozycja")
        kind = kind if kind in ITEM_KINDS else "pozycja"
        category = form.get(f"kategoria-{row_id}", "")
        qty, price, total = parse_amount(qty_text), parse_amount(price_text), parse_amount(total_text)
        label = name or f"wiersz {len(rows) + 1}"
        for text, value, field in ((qty_text, qty, "ilość"), (price_text, price, "cena"), (total_text, total, "wartość")):
            if text.strip() and value is None:
                errors.append(f"{label}: niepoprawna {field} „{text.strip()}”.")
        if total is None and qty is not None and price is not None:
            total = qty * price           # value left empty: computed from quantity x price
        # An empty value is allowed (faded print): the page asks for confirmation before saving
        if kind == "rabat" and total is not None and total > 0:
            total = -total                # discounts are stored as negative amounts
        prev = old.get(form.get(f"lp-{row_id}", ""), {})
        rows.append({
            "lp": form.get(f"lp-{row_id}", ""),
            "typ": kind,
            "nazwa": name,
            "ilosc": fmt_qty(qty),
            "cena_jedn": fmt_amount(price),
            "wartosc": fmt_amount(total),
            "ptu": form.get(f"ptu-{row_id}", "").strip().upper()[:1],
            "dotyczy_lp": form.get(f"dotyczy_lp-{row_id}", "").strip(),
            "zgodnosc_odczytow": prev.get("zgodnosc_odczytow", ""),
            "uwagi": prev.get("uwagi", ""),
            "kategoria": category if category in CATEGORIES else "",
        })
    return rows, errors


def renumber(rows: list[dict[str, str]]) -> None:
    """Numbers the lines 1..n again and keeps each discount pointing at the same product line."""
    new_numbers = {r["lp"]: str(i) for i, r in enumerate(rows, start=1) if r["lp"]}
    for i, r in enumerate(rows, start=1):
        r["lp"] = str(i)
        if r["typ"] != "rabat":
            r["dotyczy_lp"] = ""
        elif r["dotyczy_lp"]:
            r["dotyczy_lp"] = new_numbers.get(r["dotyczy_lp"], r["dotyczy_lp"])


def save_receipt(path: Path, rows: list[dict[str, str]], summary_updates: dict[str, str]) -> None:
    """Writes receipt.csv and updates the sums in receipt_summary.csv."""
    ocr_dir = path / OCR_SUBDIR
    ocr_dir.mkdir(exist_ok=True)
    renumber(rows)
    items_path = ocr_dir / ITEMS_CSV
    original = ocr_dir / ORIGINAL_ITEMS_CSV
    if items_path.exists() and not original.exists():
        original.write_bytes(items_path.read_bytes())  # keep the unchanged OCR result
    atomic_write_csv(items_path, [ITEM_COLUMNS] + [[r[c] for c in ITEM_COLUMNS] for r in rows])

    summary = read_summary(ocr_dir / SUMMARY_CSV)
    summary.update(summary_updates)
    total = items_total(rows)
    summary["suma_pozycji"] = fmt_amount(total)
    printed = parse_amount(summary.get("suma_wydrukowana", ""))
    summary["suma_zgodna"] = "" if printed is None else ("tak" if printed == total else "nie")
    summary["edytowano_recznie"] = "tak"
    atomic_write_csv(ocr_dir / SUMMARY_CSV, [["pole", "wartosc"]] + [[k, v] for k, v in summary.items()])


def learn_shop(name: str, misread: str = "") -> None:
    """Adds a shop name corrected by the user to LEARNED_SHOPS_FILE, so that the next OCR recognises it.
    The name the OCR read before the correction is kept after ";" when it differs a lot from the shop name
    (e.g. "H&M ; HóH Hennes 6 Hauritz"), because then the shop name alone would not match the header."""
    entries = [[part.strip() for part in line.split(";") if part.strip()] for line in read_learned_shops()]
    entries = [e for e in entries if e]
    names = [e[0].lower() for e in entries]
    misread = misread.replace(";", " ").strip()
    if misread.lower() in names:          # the old name was a learned shop too: not a misreading of this one
        misread = ""
    if misread and SequenceMatcher(None, misread.upper(), name.upper()).ratio() >= SHOP_SPELLING_SIMILARITY:
        misread = ""                      # similar enough, the shop name alone matches it
    if name.lower() in names:
        entry = entries[names.index(name.lower())]
        if not misread or misread.lower() in (p.lower() for p in entry):
            return
        entry.append(misread)
    else:
        entries.append([name] + ([misread] if misread else []))
    try:
        (BASE_CAPTURE_DIR / LEARNED_SHOPS_FILE).write_text("".join(" ; ".join(e) + "\n" for e in entries),
                                                           encoding="utf-8")
    except OSError:                       # read-only folder: the receipt is still saved
        pass


def read_learned_shops() -> list[str]:
    try:
        return (BASE_CAPTURE_DIR / LEARNED_SHOPS_FILE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []


def set_reference(path: Path, checked: bool) -> None:
    """Saves the current receipt as the reference for test_ocr.py, or removes the reference."""
    ocr_dir = path / OCR_SUBDIR
    pairs = ((ITEMS_CSV, REFERENCE_ITEMS_CSV), (SUMMARY_CSV, REFERENCE_SUMMARY_CSV))
    for source, target in pairs:
        if checked and (ocr_dir / source).exists():
            tmp = ocr_dir / (target + ".tmp")
            tmp.write_bytes((ocr_dir / source).read_bytes())
            os.replace(tmp, ocr_dir / target)
        elif not checked:
            (ocr_dir / target).unlink(missing_ok=True)


def read_readability(path: Path) -> str:
    """Print readability of the receipt (key of READABILITY); "czytelny" when not set."""
    try:
        value = (path / READABILITY_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return "czytelny"
    return value if value in READABILITY else "czytelny"


def save_readability(path: Path, value: str) -> None:
    if value not in READABILITY:
        return
    tmp = path / (READABILITY_FILE + ".tmp")
    tmp.write_text(value + "\n", encoding="utf-8")
    os.replace(tmp, path / READABILITY_FILE)


def read_timings(path: Path) -> str:
    """Stage durations from czasy.csv as text ("skanowanie 23,4 s, sklejanie 8,1 s, ..."), or ""."""
    timings = read_summary(path / TIMINGS_FILE)  # same two-column format as receipt_summary.csv
    parts = [f"{TIMING_LABELS[k]} {v} s" for k, v in timings.items() if k in TIMING_LABELS and v]
    if parts and timings.get("zdjecia"):
        parts.append(f"{timings['zdjecia']} zdjęć")
    return ", ".join(parts)


def page_message() -> tuple[str, str] | None:
    """Message selected by ?komunikat=..., with {n} replaced by ?n=... (number of receipts)."""
    message = MESSAGES.get(request.args.get("komunikat", ""))
    if message is None:
        return None
    count = request.args.get("n", "")
    return message[0], message[1].replace("{n}", count if count.isdigit() else "?")


# --- Trash ---
def move_to_trash(session: str) -> bool:
    """Moves a session folder to the trash; False when it cannot be moved."""
    path = session_dir(session)
    if our_scan_running() and scan_status()["session"] == session:
        return False                      # this receipt is being scanned right now
    target = trash_dir() / session
    if target.exists():
        return False
    trash_dir().mkdir(parents=True, exist_ok=True)
    os.replace(path, target)
    print(f"[INFO] Paragon {session} przeniesiony do kosza")
    return True


def restore_from_trash(session: str) -> bool:
    """Moves a session folder from the trash back to the receipt list."""
    path = session_dir(session, in_trash=True)
    target = BASE_CAPTURE_DIR / session
    if target.exists():
        return False
    os.replace(path, target)
    print(f"[INFO] Paragon {session} przywrócony z kosza")
    return True


def delete_forever(session: str) -> None:
    """Deletes a session folder from the trash permanently."""
    shutil.rmtree(session_dir(session, in_trash=True))
    print(f"[INFO] Paragon {session} usunięty na stałe")


# --- Scanning started from the page ---
_scan_lock = threading.Lock()
_scan_proc: subprocess.Popen | None = None  # Scanner started by this page (last run, also after it ended)
_scan_started = 0.0


def scan_log_path() -> Path:
    return BASE_CAPTURE_DIR / SCAN_LOG_NAME


def our_scan_running() -> bool:
    return _scan_proc is not None and _scan_proc.poll() is None


def other_scanner_running() -> bool:
    """True when scanner.py runs outside this page (started by hand, or before the page restarted)."""
    try:
        out = subprocess.run(["pgrep", "-f", SCANNER_PROCESS_PATTERN], capture_output=True, text=True).stdout
    except OSError:                       # no pgrep: cannot check, assume free
        return False
    pids = {int(p) for p in out.split()}
    if our_scan_running():
        pids.discard(_scan_proc.pid)
    return bool(pids)


def start_scan() -> bool:
    """Starts 'scanner.py --once' in the background; False when a scanner already runs."""
    global _scan_proc, _scan_started
    with _scan_lock:
        if our_scan_running() or other_scanner_running():
            return False
        BASE_CAPTURE_DIR.mkdir(parents=True, exist_ok=True)
        log = scan_log_path().open("w", encoding="utf-8")
        _scan_proc = subprocess.Popen(
            [sys.executable, "-u", str(SCANNER_SCRIPT), "--once", "--wait-timeout", str(SCAN_WAIT_TIMEOUT)],
            cwd=SCANNER_SCRIPT.parent, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        )
        log.close()                       # the child keeps its own handle
        _scan_started = time.monotonic()
        print(f"[INFO] Start skanowania ze strony (PID {_scan_proc.pid})")
        return True


def scan_stage(lines: list[str]) -> str:
    """Human-readable stage of the scan, taken from the last matching scanner message."""
    frames = sum(1 for line in lines if "Zapisano frame_" in line)
    for line in reversed(lines):
        if "Wyłączono napęd" in line:
            return "Zakończono"
        if "OCR paragonu" in line:
            return "Odczyt tekstu (OCR)…"
        if "Sklejanie" in line:
            return "Sklejanie zdjęć w jeden obraz…"
        if "Koniec sesji" in line or "Zapisano frame_" in line:
            return f"Skanowanie paragonu: {frames} zdj."
        if "start sesji" in line:
            return "Wykryto paragon, wciąganie do kamery…"
        if "Oczekiwanie na paragon" in line:
            return f"Włóż paragon do podajnika (czekam maks. {SCAN_WAIT_TIMEOUT} s)"
    return "Uruchamianie skanera i kamery…"


def scan_status() -> dict:
    """State of the scan started from the page, for the progress page."""
    try:
        lines = scan_log_path().read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    session = ""
    for line in lines:
        match = re.search(r"start sesji: .*?(session_\d{8}_\d{6})", line)
        if match:
            session = match.group(1)
    running = our_scan_running()
    exit_code = None if running or _scan_proc is None else _scan_proc.returncode
    result = ""
    if exit_code is not None:
        has_csv = bool(session) and (BASE_CAPTURE_DIR / session / OCR_SUBDIR / ITEMS_CSV).exists()
        result = {0: "ok" if has_csv else "bez_ocr", 2: "brak_paragonu", 3: "nieudana", 4: "anulowano",
                  -signal.SIGTERM: "anulowano"}.get(exit_code, "blad")  # codes from scanner.py EXIT_*
    return {
        "running": running,
        "started": _scan_proc is not None,
        "other": not running and other_scanner_running(),
        "stage": ("Zakończono" if exit_code is not None else scan_stage(lines)) if _scan_proc is not None else "",
        "elapsed": round(time.monotonic() - _scan_started) if _scan_proc is not None else 0,
        "exit_code": exit_code,
        "result": result,
        "session": session if session and (BASE_CAPTURE_DIR / session).is_dir() else "",
        "log": lines[-SCAN_LOG_TAIL_LINES:],
    }


# --- Routes ---
@app.context_processor
def navbar_state() -> dict:
    """Values shown in the navbar of every page: number of receipts in the trash, scan in progress."""
    folder = trash_dir()
    count = sum(1 for p in folder.iterdir() if p.is_dir() and SESSION_PATTERN.match(p.name)) if folder.is_dir() else 0
    return {"nav_trash_count": count, "nav_scanning": our_scan_running()}


@app.template_filter("pln")
def pln_filter(value: Decimal | None) -> str:
    """Amount for display: '203,43 zł' (non-breaking space)."""
    return "—" if value is None else f"{fmt_amount(value)} zł"


@dataclass
class CategoryShare:
    """One category in the spending breakdown: sum, share of all categories [%] and bar colour."""
    name: str
    total: Decimal
    percent: float
    color: str


def category_breakdown(categories: dict[str, Decimal]) -> list[CategoryShare]:
    """Categories sorted by sum (largest first) with their share of the positive sums."""
    order = CATEGORIES + ["Bez kategorii"]
    names = sorted(categories, key=lambda c: (-categories[c], order.index(c) if c in order else len(order)))
    whole = sum((max(v, Decimal(0)) for v in categories.values()), Decimal(0))
    return [CategoryShare(c, categories[c], float(100 * max(categories[c], Decimal(0)) / whole) if whole else 0.0,
                          CATEGORY_COLORS.get(c, "rgb(90,90,90)")) for c in names]


@app.route("/")
def index():
    receipts = list_receipts()
    grand_total = sum((r.total for r in receipts if r.total is not None), Decimal(0))
    months = group_by_month(receipts)
    all_categories: dict[str, Decimal] = {}
    for m in months:
        for name, value in m.categories.items():
            all_categories[name] = all_categories.get(name, Decimal(0)) + value
    # Breakdown shown under the month table: all months together, then each month
    breakdowns = [("razem", "Razem (wszystkie miesiące)", category_breakdown(all_categories))]
    breakdowns += [(m.month, m.label, category_breakdown(m.categories)) for m in months]
    max_month = max((m.total for m in months), default=Decimal(0))
    return render_template("index.html", receipts=receipts, grand_total=grand_total, base_dir=BASE_CAPTURE_DIR,
                           months=months, max_month=max_month, breakdowns=breakdowns,
                           message=page_message())


@app.route("/skanowanie", methods=["GET"])
def scan_page():
    return render_template("scan.html", status=scan_status(), wait_timeout=SCAN_WAIT_TIMEOUT,
                           other_scanner=not our_scan_running() and other_scanner_running(), message=page_message())


@app.route("/skanowanie/start", methods=["POST"])
def scan_start():
    if not start_scan() and not our_scan_running():
        return redirect(url_for("scan_page", komunikat="skaner_zajety"))
    return redirect(url_for("scan_page"))


@app.route("/skanowanie/status")
def scan_status_json():
    return jsonify(scan_status())


@app.route("/skanowanie/anuluj", methods=["POST"])
def scan_cancel():
    """Stops the scanner started from the page; its finally block switches the motor and LED off."""
    if our_scan_running():
        _scan_proc.send_signal(signal.SIGTERM)
    return redirect(url_for("scan_page"))


@app.route("/paragon/<session>", methods=["GET", "POST"])
def receipt(session: str):
    path = session_dir(session)
    ocr_dir = path / OCR_SUBDIR
    errors: list[str] = []
    if request.method == "POST":
        rows, errors = rows_from_form(request.form, read_items(ocr_dir / ITEMS_CSV))
        updates = {k: request.form.get(f"pole-{k}", "").strip() for k in EDITABLE_SUMMARY_FIELDS
                   if f"pole-{k}" in request.form}
        if "suma_wydrukowana" in updates and updates["suma_wydrukowana"]:
            value = parse_amount(updates["suma_wydrukowana"])
            if value is None:
                errors.append(f"Niepoprawna suma z paragonu „{updates['suma_wydrukowana']}”.")
            else:
                updates["suma_wydrukowana"] = fmt_amount(value)
        if updates.get("data"):
            if not DATE_PATTERN.match(updates["data"]):
                errors.append(f"Niepoprawna data „{updates['data']}” (format RRRR-MM-DD).")
            elif updates["data"] > session_datetime(session)[0]:
                errors.append(f"Data {updates['data']} jest późniejsza niż dzień skanowania "
                              f"{session_datetime(session)[0]}: paragon nie może być z przyszłości.")
        if not errors:
            old_shop = read_summary(ocr_dir / SUMMARY_CSV).get("sklep", "")
            if updates.get("sklep") and updates["sklep"] != old_shop:
                learn_shop(updates["sklep"], old_shop)
            save_receipt(path, rows, updates)
            save_readability(path, request.form.get("czytelnosc", ""))
            checked = request.form.get("wzorzec") == "1"
            set_reference(path, checked)
            return redirect(url_for("receipt", session=session, komunikat="zapisano_wzorzec" if checked else "zapisano"))
        items, summary = rows, {**read_summary(ocr_dir / SUMMARY_CSV), **updates}
    else:
        items = read_items(ocr_dir / ITEMS_CSV)
        summary = read_summary(ocr_dir / SUMMARY_CSV)

    for it in items:
        pct = it.get("zgodnosc_odczytow", "").rstrip("%")
        it["_low"] = pct.isdigit() and int(pct) < LOW_AGREEMENT_PCT
    images = image_paths(path)
    return render_template(
        "receipt.html",
        info=receipt_info(path), items=items, summary=summary, errors=errors,
        editable_fields=EDITABLE_SUMMARY_FIELDS, kinds=ITEM_KINDS, categories=CATEGORIES,
        category_totals=category_totals(items),
        items_sum=items_total(items), printed=parse_amount(summary.get("suma_wydrukowana", "")),
        deposit=deposit_total(items),
        has_photo=images["photo"] is not None, has_clean=images["clean"] is not None,
        message=page_message() if request.method == "GET" else None,
        timings=read_timings(path), readability=READABILITY,
        readability_selected=(request.form.get("czytelnosc") if request.method == "POST" else None) or read_readability(path),
    )


@app.route("/paragon/<session>/usun", methods=["POST"])
def delete_receipt(session: str):
    """Moves one receipt (the whole session folder) to the trash."""
    session_dir(session)
    if request.form.get("potwierdz") != session:
        abort(400)                        # the form must name the session it deletes
    if not move_to_trash(session):
        return redirect(url_for("receipt", session=session, komunikat="konflikt_nazwy"))
    return redirect(url_for("index", komunikat="w_koszu", n=1))


@app.route("/kosz/przenies", methods=["POST"])
def trash_selected():
    """Moves the receipts ticked on the list to the trash."""
    selected = [s for s in request.form.getlist("wybrane") if SESSION_PATTERN.match(s)]
    if not selected:
        return redirect(url_for("index", komunikat="nic_nie_wybrano"))
    moved = sum(1 for s in selected if (BASE_CAPTURE_DIR / s).is_dir() and move_to_trash(s))
    return redirect(url_for("index", komunikat="w_koszu", n=moved))


@app.route("/kosz")
def trash():
    receipts = list_receipts(in_trash=True)
    total = sum((r.total for r in receipts if r.total is not None), Decimal(0))
    return render_template("trash.html", receipts=receipts, total=total, message=page_message())


@app.route("/kosz/<session>")
def trash_receipt(session: str):
    """Read-only view of a receipt in the trash."""
    path = session_dir(session, in_trash=True)
    items = read_items(path / OCR_SUBDIR / ITEMS_CSV)
    summary = read_summary(path / OCR_SUBDIR / SUMMARY_CSV)
    images = image_paths(path)
    return render_template(
        "trash_receipt.html", info=receipt_info(path), items=items, summary=summary,
        category_totals=category_totals(items), items_sum=items_total(items), deposit=deposit_total(items),
        printed=parse_amount(summary.get("suma_wydrukowana", "")),
        has_photo=images["photo"] is not None, has_clean=images["clean"] is not None,
        message=page_message(),
    )


@app.route("/kosz/<session>/przywroc", methods=["POST"])
def trash_restore(session: str):
    if not restore_from_trash(session):
        return redirect(url_for("trash_receipt", session=session, komunikat="konflikt_nazwy"))
    return redirect(url_for("receipt", session=session, komunikat="przywrocono", n=1))


@app.route("/kosz/<session>/usun", methods=["POST"])
def trash_delete(session: str):
    session_dir(session, in_trash=True)
    if request.form.get("potwierdz") != session:
        abort(400)
    delete_forever(session)
    return redirect(url_for("trash", komunikat="usunieto_na_stale", n=1))


@app.route("/kosz/przywroc-wszystkie", methods=["POST"])
def trash_restore_all():
    restored = sum(1 for r in list_receipts(in_trash=True) if restore_from_trash(r.session))
    return redirect(url_for("trash", komunikat="przywrocono", n=restored))


@app.route("/kosz/usun-wszystkie", methods=["POST"])
def trash_delete_all():
    if request.form.get("potwierdz") != "wszystkie":
        abort(400)
    receipts = list_receipts(in_trash=True)
    for r in receipts:
        delete_forever(r.session)
    return redirect(url_for("trash", komunikat="usunieto_na_stale", n=len(receipts)))


@app.route("/kosz/<session>/obraz/<kind>")
def trash_image(session: str, kind: str):
    return send_image(session_dir(session, in_trash=True), kind)


@app.route("/paragon/<session>/ocr", methods=["POST"])
def rescan_receipt(session: str):
    """Reads the cleaned receipt image again with OCR and overwrites receipt.csv and receipt_summary.csv."""
    path = session_dir(session)
    if request.form.get("potwierdz") != session:
        abort(400)                        # the form must name the session it re-reads
    if image_paths(path)["clean"] is None:
        return redirect(url_for("receipt", session=session, komunikat="brak_obrazu"))
    print(f"[INFO] Ponowny odczyt OCR paragonu {path}")
    if not run_ocr(path):
        return redirect(url_for("receipt", session=session, komunikat="blad_ocr"))
    (path / OCR_SUBDIR / ORIGINAL_ITEMS_CSV).unlink(missing_ok=True)  # the new OCR result is the new original
    return redirect(url_for("receipt", session=session, komunikat="odczytano"))


@app.route("/paragon/<session>/obraz/<kind>")
def image(session: str, kind: str):
    return send_image(session_dir(session), kind)


def send_image(path: Path, kind: str):
    """Preview (or with ?pelny=1 the full image) of the photo or the cleaned image of a session."""
    images = image_paths(path)
    if kind not in images or images[kind] is None:
        abort(404)
    if request.args.get("pelny") == "1":
        return send_file(images[kind])
    return send_file(preview_of(images[kind], path, kind))


if __name__ == "__main__":
    print(f"[INFO] Paragony z folderu {BASE_CAPTURE_DIR}")
    print(f"[INFO] Strona dostępna pod adresem http://<adres RPi>:{PORT}")
    app.run(host=HOST, port=PORT, debug=False)
