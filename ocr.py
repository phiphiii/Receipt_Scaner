"""Optical character recognition (OCR) of a stitched receipt and parsing of the text into CSV.

Input is the stitched receipt image made by stitch.py (<session>/stitched/receipt_clean.png,
optionally also receipt_gray.png). The text is read with the Tesseract engine (Polish language
model) and the purchase lines are parsed into a table.

Steps:

1. Line layout: the text lines are found on the image and laid one under another with white gaps.
   Stitching can bring neighbouring lines very close together (paper slip shortens the image) and the
   name and price columns of one line can be shifted vertically (they can come from different frames),
   so a text block is divided into columns (name, amounts), every column is split into lines (empty
   rows, valleys of the ink profile or, for touching lines, the expected line pitch; large print such
   as "SUMA PLN" is never split) and the parts at the same height are joined into one line.
2. Several variants of the laid-out image are read (the original, thicker strokes, a slightly
   blurred image, a half-size image, a variant limited to digits, the grayscale image if present,
   and the page without re-layout for lines that did not need separation). Thermal print is thin and
   uneven, so every variant makes different single-character mistakes (e.g. 3 <-> 9, 6 <-> 0,
   5 <-> 9); a value that most variants agree on is much more reliable than any single reading.
3. Every reading of a purchase line is parsed ("NAME  QTY*PRICE= TOTAL VAT", the quantity may have
   a unit, e.g. "1szt*8,78= 8,78 A"). A reading counts as consistent when QTY * PRICE = TOTAL; the
   values are chosen by voting, consistent readings count twice. Lines with the same product and
   price (e.g. four identical milk cartons) vote together on the product name.
4. The VAT group (PTU) is taken from the letter at the end of the line and from the prefix of
   the product name ("A_", "C_"), both voted over all readings, because the single letter is
   often misread (C as 0, 6, ( or ©).
5. Discounts ("RABAT DO" + product name + negative amount, or "OPUST <product> -8,77 A" in one line)
   are linked to the product. The purchase lines end at the sums ("Suma Opustów", "Sprzed. opod.").
6. Check sums: the sum of the lines and discounts is compared with "SUMA PLN" (and with the payment
   minus the returnable packaging deposit), and the sums per VAT group with "Sprzed. opod. PTU X".
   The printed sums are misread too, so every combination of their most voted readings is tried;
   when the lines do not add up, up to MAX_SWAPPED_LINES lines are switched to another of their
   readings (or, for discounts and lines without a consistent reading, to a value with one commonly
   confused digit). The combination best supported by the votes of the variants is chosen and the
   changed lines are marked in the CSV.

Usage (Raspberry Pi or a regular computer):

    python3 ocr.py ~/receipt_scanner/captures/session_20261202_141124
    python3 ocr.py receipt_clean.png -o wynik/
    python3 ocr.py <session folder> --text     # also save the raw OCR text of every variant

Results (in <session>/ocr/ or the given folder):
    receipt.csv          purchase lines and discounts,
    receipt_summary.csv  header data (shop, date, ...) and check sums,
    receipt_ocr.txt      raw text of the first variant (and of all variants with --text).

Requires: Tesseract OCR with the Polish model (Raspberry Pi OS / Debian / Ubuntu:
`sudo apt install tesseract-ocr tesseract-ocr-pol`, macOS: `brew install tesseract tesseract-lang`),
opencv-python (or opencv-python-headless) and numpy. The tesseract program is called directly,
pytesseract is not needed.
"""

from __future__ import annotations

import argparse
import csv
import itertools
import re
import shutil
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from difflib import SequenceMatcher
from pathlib import Path

import cv2
import numpy as np

# --- Input / output ---
CLEAN_IMAGE_NAME = "receipt_clean.png"   # Black-and-white stitched receipt (stitch.py)
GRAY_IMAGE_NAME = "receipt_gray.png"     # Grayscale stitched receipt (stitch.py); used for extra variants if present
STITCHED_SUBDIR = "stitched"             # Folder with the stitched images inside the session folder
OUTPUT_SUBDIR = "ocr"                    # Output folder created inside the session folder
CSV_DELIMITER = ";"                      # Field separator; ";" with a decimal comma opens directly in Polish Excel
CSV_DECIMAL_COMMA = True                 # True: amounts written as 16,39; False: 16.39
CSV_ENCODING = "utf-8-sig"               # UTF-8 with BOM, so that Excel shows Polish characters correctly

# --- Tesseract ---
TESSERACT_CMD = "tesseract"              # Program name or full path
TESSERACT_LANG = "pol"                   # Language model ("pol" needs the tesseract-ocr-pol package)
TESSERACT_PSM = 6                        # Page segmentation mode 6: one uniform block of text (receipt column)
TESSERACT_TIMEOUT_S = 300                # Time limit of one tesseract run [s]
DIGITS_WHITELIST = "0123456789,*=-"      # Characters allowed in the digits-only variant

# --- Image variants (every variant is one full tesseract run; fewer variants = faster, less reliable) ---
# "gray" and "gray_half" use receipt_gray.png and are skipped when it is missing (e.g. only a PNG was given);
# "page" reads the page without re-layout (used only for lines that did not need separation)
OCR_VARIANTS = ("orig", "thick", "blur", "half", "digits", "gray", "gray_half", "page")
THICKEN_KERNEL_PX = 3                    # Kernel of the "thick" variant (erosion of white = thicker black strokes) [px]
BLUR_SIGMA_PX = 2.0                      # Gaussian blur of the "blur" variant [px]
MIN_IMAGE_WIDTH_PX = 1200                # Smaller images are enlarged first (tesseract needs ~30 px high letters) [px]

# --- Line layout (separation of touching lines before OCR) ---
# Stitching can bring neighbouring lines very close (paper slip shortens the image) and the name and price
# columns of one line can be shifted vertically against each other (they may come from different frames).
# Tesseract then merges or drops lines, so the lines are found first and re-laid with white gaps between them.
DESKEW_MAX_DEG = 3.0                     # Largest skew of the text lines that is searched for [°]
DESKEW_STEP_DEG = 0.1                    # Angle step of the skew search [°]
DESKEW_MIN_DEG = 1.0                     # Smaller skew is left as it is (rotating costs some sharpness) [°]
DESKEW_WORK_WIDTH_PX = 800               # Image width used for the skew search (faster) [px]
LAYOUT_INK_LEVEL = 128                   # Pixels darker than this are ink (0-255)
LAYOUT_ROW_INK_MIN = 0.002               # A row belongs to text if its ink share is above this
LAYOUT_MIN_LINE_PX = 8                   # Shorter ink runs are noise [px]
LAYOUT_SPLIT_FRACTION = 1.3              # Text blocks taller than this many line pitches are split into lines
LAYOUT_VALLEY_RATIO = 0.3                # A row with less ink than this fraction of the block median is a line gap
LAYOUT_COLUMN_GAP_FRACTION = 1.0         # Columns separated by more than this many line pitches are separate blocks
LAYOUT_SAME_LINE_FRACTION = 0.45         # Column blocks whose line centres differ by less than this many pitches
                                         # belong to the same receipt line
LAYOUT_LARGE_PRINT_FRACTION = 0.6        # Characters taller than this fraction of a text part = one line of large print
LAYOUT_PAD_FRACTION = 0.15               # Margin added above and below every line (at most half the gap) [line pitches]
LAYOUT_GAP_PX = 40                       # White gap inserted between the re-laid lines [px]
PREFIXED_NAMES_SHARE = 0.2              # Share of names read with "X_" above which all names are treated as prefixed
NAME_GROUP_SIMILARITY = 0.6              # Minimum similarity of names of lines that vote together on the name (0-1)

# --- Check sums ---
MAX_SWAPPED_LINES = 3                    # Largest number of lines whose reading is changed to match a printed sum (1-3)
SWAP_PENALTY = 0.5                       # Score penalty per changed line when several combinations match the sum
CONFUSION_VOTE = 0.5                     # Votes given to a value that no variant read but that differs by one
                                         # commonly confused digit (used only to match a printed sum)
REMAINDER_SCORE = -3.0                   # Score of setting the only unreadable line to the rest of the printed sum
CARD_PAYMENT_VOTE = 2                    # Votes of one reading of a card payment amount for the total (other readings: 1)
PRICE_AS_TOTAL_VOTE = 0.5               # Votes of a price reading as the total of a line with quantity 1 (no consistent reading)
TAX_MATCH_VOTE = 2                       # Votes of one reading of the VAT amount ("PTU A 23% 1,01") for a group sale
NAME_MIN_WORD = 4                        # Letters of the shortest word that makes a real product name (shorter = OCR noise)
SAME_PRODUCT_SIMILARITY = 0.9            # Lines with names at least this similar (0-1) and the same VAT are one product
SAME_PRODUCT_VOTE = 2                    # Extra votes for the price of the other lines of one product (= one consistent reading)
SURE_AGREEMENT = 0.5                     # A line read consistently by at least this share of variants is sure of its price
                                         # (or a total) whose VAT at that rate gives exactly this amount
# Digits that the receipt font makes easy to confuse (measured on test receipts: 5/9, 3/9, 0/6, 3/8, 1/7)
DIGIT_CONFUSIONS = {"0": "68", "1": "7", "3": "89", "5": "69", "6": "058", "7": "1", "8": "036", "9": "35"}

# Characters that the VAT group letter (or the first letter of the product name) is misread as.
# Only letters A and C are mapped from look-alikes; letters B, D-G are accepted only when read directly.
VAT_LOOKALIKES = {
    "A": "AĄ4hŁKśŚÄŃRM",
    "C": "CcĆć([©0OoG6LUu",
}
VAT_LETTERS = "ABCDEFG"

AMOUNT = r"\d{1,4}\s?[,.]\s?\d{2}"
# Quantity (with an optional unit, e.g. "1szt", "0,456kg"; a leading 1 is often read as I, l, T, i, f or |),
# "*" (also read as x, +, :), unit price, "=" (also read as z, :, 7 or lost), total and the VAT letter.
QTY_ONE_LOOKALIKES = "IlTif|!J"
ITEM_RE = re.compile(
    r"(?:^|(?<=\s))(?P<qty>[\dIlTif|!J]\d{0,2}(?:[,.]\d{1,3})?)\s*(?P<unit>[a-zA-Z]{1,3}\.?)??\s*[*x×:+«]{1,2}\s*"
    r"(?P<price>\d{1,4}\s?[,.]\s?\d{2})\d?\s*[=\-:zZ7]*\s*"
    r"(?P<total>\d{1,4}\s?[,. ]\s?\d{2})(?!\d{2})\d?\s*(?P<vat>\S?)\s*$")
# Rossmann prints the decimal comma so thin that it is often lost: "DOLINAN. PREMIUM BL 2 x4 19 8 38B"
SPACED_ITEM_RE = re.compile(r"(?:^|(?<=\s))(?P<qty>[\dIlTif|!J]\d{0,2})\s*[x×*]\s*(?P<p1>\d{1,4})\s(?P<p2>\d{2})\s+"
                            r"(?P<t1>\d{1,4})[ ,.](?P<t2>\d{2})(?P<rest>\d?\s*\S?\s*)$")
# Kaufland prints a one-letter marker between the name and the quantity ("MlekpolSalami t 1SZT x5,99",
# "ShebaKarmaKot60g i 2SZT", "PepsiMax 2L H 3SZT"); it is not part of the product name
NAME_MARKER_RE = re.compile(r"\s+_?[tiH1]$")
DISCOUNT_WORD_RE = re.compile(r"^\W{0,2}\S?(?:OPUST|PUST|RABAT|ABAT)\S?\s+", re.IGNORECASE)
DISCOUNT_RE = re.compile(r"-\s?(?P<amount>\d{1,4}\s?[,.]?\s?\d{2})\d?\s*(?P<vat>\S?)\s*$")
DISCOUNT_LABEL_RE = re.compile(r"^\W{0,2}[A-Z]{1,2}[A-Z\W\d]{1,4}\s+D[OU0Q]\W*$")
# Fuel receipts (ORLEN) are printed with thin dots that tesseract often loses: "24 44x7 51" is 24,44*7,51
# Purchase line whose total is faded: "C_SUPER STICKS PALU 1szt*6,99= " (total = quantity * price)
PARTIAL_ITEM_RE = re.compile(r"(?:^|(?<=\s))(?P<qty>[\dIl|]\d{0,2}(?:[,.]\d{1,3})?)\s*(?:szt\.?)?\s*[*x×+]\s*"
                             r"(?P<price>\d{1,4}[,.]\d{2})\s*=?\W{0,4}$")
# Start of the quantity part of a purchase line ("1szt*", "lszt+", "2 szt."), used when nothing else was read
QTY_START_RE = re.compile(r"\s[\dIl|]?\s?szt|\s[\dIl|]\d{0,2}(?:[,.]\d{1,3})?\s*[*x×]")
FUEL_QTY_PRICE_RE = re.compile(r"(?P<q1>\d{1,3})\s?[ ,.]\s?(?P<q2>\d{2,3})\s*[*x×a+s»]\s*"
                               r"(?P<p1>\d{1,2})\s?[ ,.]\s?(?P<p2>\d{2})\s*$")
FUEL_TOTAL_RE = re.compile(r"(?P<t1>\d{1,4})\s?[ ,._]\s?(?P<t2>\d{2})(?P<vat>\d|[A-Za-z])?\s*$")
# Long fuel name on its own line and "24 44x7 51 183 54B" (quantity, price and total) on the next one
FUEL_LINE_RE = re.compile(FUEL_QTY_PRICE_RE.pattern.removesuffix(r"\s*$") + r"\s+" + FUEL_TOTAL_RE.pattern)
# A discount named on its own line ("OBNIŻKA -2.93B", "Rabat -2,93"); the minus is often lost.
# "SUMA OBNIŻEK" (sum of the discounts) does not match: it ends with "-EK", not "-KA"
NAMED_DISCOUNT_RE = re.compile(r"BN\S{0,2}\s?[ZŻ]KA\b|\bRABAT\b", re.IGNORECASE)
# Weight in a product name with the "G" (grams) read as "6": "FIX KNORR 396" -> "39G", "BOCZEK 1506" -> "150G".
# A number of 2-4 digits ending with 6, standing alone (not part of "0,5L", "6X1,5L", "12%") and not
# followed by a unit, gets the last 6 replaced by G
GRAMS_AS_6_RE = re.compile(r"(?<![\w,.])([1-9]\d{0,2})6(?![\w,.%])(?!\s*(?:G|KG|DAG|ML|L|SZT|X)\b)", re.IGNORECASE)
# Other units in a product name misread the same way (the thin "L" is read as "1", "I" or "|"):
# a volume with decimals "0,51" / "1,51" / "0,331" -> "0,5L" / "1,5L" / "0,33L" (a misread L after the decimals),
# "1I" / "2|" -> "1L" / "2L", "500M1" -> "500ML", "1K6" -> "1KG", "25DA6" -> "25DAG". Plain integers ("11")
# and volumes ending with 0 ("1,01" is not "1,0L") are left alone, because the litre and the number can not
# be told apart there
UNIT_FIXES = [
    (re.compile(r"(?<![\w,.])(\d{1,2}[,.]\d?[1-9])[1Il|](?![\w,.%])"), r"\1L"),
    (re.compile(r"(?<![\w,.])([1-9]\d{0,2})[I|](?![\w,.%])"), r"\1L"),
    (re.compile(r"(?<![\w,.])(\d{1,4}\s?)M[1I|](?!\w)", re.IGNORECASE), r"\1ML"),
    (re.compile(r"(?<![\w,.])(\d{1,4}(?:[,.]\d{1,3})?\s?)K[6Ģ](?!\w)", re.IGNORECASE), r"\1KG"),
    (re.compile(r"(?<![\w,.])(\d{1,3}\s?)DA6(?!\w)", re.IGNORECASE), r"\1DAG"),
]
# Lines whose date is not the purchase date ("Zwrot towaru do dnia: 2026-12-18" on H&M receipts)
DATE_SKIP_RE = r"zwrot|[zż]wrot|do\s+dnia|wa[zż]n|termin"
# VAT amount of one group: "PTU A 23% 1,01" (Rossmann, H&M), "Kwota PTU A 23,00% 4,93" (Carrefour)
TAX_RATE_RE = re.compile(r"P[TI]U\s*(?P<vat>\S)\s+(?P<rate>\d{1,2})(?:[,.]\d{1,2})?\s*%(?P<rest>.*)$")
# Returnable packaging deposit ("KAUCJA BUTELKA PET", "OPAKOWANIA ZWROTNE SUMA 2,00"): not part of the purchase,
# so it is a separate line type ("kaucja") that is not counted in the sum of the receipt
DEPOSIT_RE = r"KA[UV]C[JI]|OPAK\S*\s+Z\S?ROTN|Z.ROTNE\s+SUM"
# A summary of the deposit lines ("Suma kaucji 1,50", "Kaucja pobrana 1,50"): used instead of the single lines
DEPOSIT_SUM_RE = r"SUM|RAZEM|[LŁ][AĄ]CZN|POBRAN"
# Deposit paid out to the customer for returned packaging (negative amount)
DEPOSIT_RETURN_RE = r"ZWROT\S*\s+KAUC|WYDAN\S*\s+KAUC|ZWR[OÓ]CON"
# Payment and total lines that can mention the deposit ("DO ZAPŁATY z kaucją") but are not deposit lines
NOT_DEPOSIT_RE = r"ZAP.ATY|KART|GOT[OÓ]WK|P.ATNO|SUMA\s*PLN|RESZT"
# Known shops: there is no built-in list, the shops come only from this file in the captures folder.
# webapp.py adds a shop when the user corrects its name on the receipt page. One shop per line:
# "Name" or "Name ; misread header text ; ..." (the misread texts are other spellings of the same shop)
LEARNED_SHOPS_FILE = "sklepy.txt"
LEARNED_SHOP_SIMILARITY = 0.8            # Minimum similarity (0-1) of header words to a learned shop name


@dataclass
class ReceiptLine:
    """One line of the receipt with the readings from all variants."""

    top: float
    bottom: float
    readings: dict[str, str] = field(default_factory=dict)

    @property
    def text(self) -> str:
        """Reading of the first variant that read the line (used for labels and logs)."""
        for name in OCR_VARIANTS:
            if name in self.readings and name != "digits":
                return self.readings[name]
        return next(iter(self.readings.values()), "")


@dataclass
class Item:
    """Purchase line or discount parsed from the receipt."""

    kind: str                                  # "pozycja", "rabat" or "kaucja" (deposit, not counted in the sum)
    name: str
    qty: Decimal | None
    price: Decimal | None
    total: Decimal
    vat: str
    line: ReceiptLine
    votes: dict[Decimal, float] = field(default_factory=dict)  # value -> votes of the readings (for the sum check)
    price_alternatives: dict[Decimal, Decimal] = field(default_factory=dict)  # total -> unit price
    name_candidates: list[str] = field(default_factory=list)
    raw_names: list[str] = field(default_factory=list)  # names as read (with the VAT prefix)
    agreement: float = 0.0                     # share of variants that agree with the chosen value
    notes: list[str] = field(default_factory=list)
    target: int | None = None                  # for discounts: index (1-based) of the product
    consistent: bool = False                   # some reading satisfies QTY * PRICE = TOTAL
    unread: bool = False                       # only the name was read: quantity, price and total left empty

    @property
    def alternatives(self) -> list[Decimal]:
        """Other values read for this line, most voted first."""
        return sorted((v for v in self.votes if v != self.total), key=lambda v: -self.votes[v])


# ----------------------------------------------------------------------------------------------
# Tesseract
# ----------------------------------------------------------------------------------------------

def tesseract_available() -> bool:
    """Checks that the tesseract program and the language model are installed."""
    if shutil.which(TESSERACT_CMD) is None:
        return False
    out = subprocess.run([TESSERACT_CMD, "--list-langs"], capture_output=True, text=True)
    return TESSERACT_LANG in (out.stdout + out.stderr).split()


def run_tesseract(image: np.ndarray, whitelist: str | None = None) -> list[tuple[float, float, str]]:
    """Runs tesseract on an image and returns its text lines as (top, bottom, text)."""
    ok, buffer = cv2.imencode(".png", image)
    if not ok:
        raise RuntimeError("nie udało się zakodować obrazu")
    cmd = [TESSERACT_CMD, "stdin", "stdout", "-l", TESSERACT_LANG, "--psm", str(TESSERACT_PSM),
           "-c", "preserve_interword_spaces=1"]
    if whitelist:
        cmd += ["-c", f"tessedit_char_whitelist={whitelist}"]
    cmd.append("tsv")
    result = subprocess.run(cmd, input=buffer.tobytes(), capture_output=True, timeout=TESSERACT_TIMEOUT_S)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.decode(errors="replace").strip())

    lines: dict[tuple[int, int, int], list[tuple[int, int, int, str]]] = {}
    for row in result.stdout.decode("utf-8", errors="replace").splitlines()[1:]:
        parts = row.split("\t")
        if len(parts) < 12 or parts[0] != "5":       # level 5 = word
            continue
        text = parts[11].strip()
        if not text:
            continue
        key = (int(parts[2]), int(parts[3]), int(parts[4]))     # block, paragraph, line
        left, top, height = int(parts[6]), int(parts[7]), int(parts[9])
        lines.setdefault(key, []).append((left, top, top + height, text))

    out = []
    for words in lines.values():
        words.sort()
        out.append((float(np.median([w[1] for w in words])), float(np.median([w[2] for w in words])),
                    " ".join(w[3] for w in words)))
    return out


def runs(mask: np.ndarray, min_len: int = 1) -> list[tuple[int, int]]:
    """Runs of True values as (start, end) pairs."""
    padded = np.r_[False, mask.astype(bool), False]
    edges = np.flatnonzero(padded[1:] != padded[:-1])
    return [(int(a), int(b)) for a, b in zip(edges[::2], edges[1::2]) if b - a >= min_len]


def widen(spans: list[tuple[int, int]], pad: int, limit: int) -> list[tuple[int, int]]:
    """Extends every span by up to pad on both sides, but at most to the middle of the gap to its neighbours.

    Rows with very little ink (comma tails, the bottom of descenders, accents) fall below the ink threshold;
    without the margin they would be cut off and e.g. "1,09" would lose its comma.
    """
    out = []
    for i, (a, b) in enumerate(spans):
        low = (spans[i - 1][1] + a) // 2 if i > 0 else 0
        high = (b + spans[i + 1][0]) // 2 if i + 1 < len(spans) else limit
        out.append((max(low, a - pad), min(high, b + pad)))
    return out


def is_large_print(ink: np.ndarray) -> bool:
    """True when the characters of the part are as tall as the part (one line of large print, e.g. "SUMA PLN"),
    False when they are clearly shorter (several lines of normal print that touch each other)."""
    count, _, stats, _ = cv2.connectedComponentsWithStats(ink.astype(np.uint8), connectivity=8)
    heights = [stats[i, cv2.CC_STAT_HEIGHT] for i in range(1, count) if stats[i, cv2.CC_STAT_AREA] >= 30]
    return bool(heights) and float(np.median(heights)) > LAYOUT_LARGE_PRINT_FRACTION * ink.shape[0]


def split_block_rows(ink: np.ndarray, pitch: float) -> list[tuple[int, int]]:
    """Splits one column block (ink image) into text lines.

    Lines are cut at empty rows and at deep valleys of the row-ink profile; a part that is still too tall
    (lines that touch or overlap) is divided into round(height / pitch) lines at the least-ink rows near the
    expected cuts, unless it is one line of large print.
    """
    profile = ink.mean(axis=1)
    smooth = np.convolve(profile, np.ones(3) / 3, "same")
    out = []
    for a, b in widen(runs(smooth > 2 * LAYOUT_ROW_INK_MIN, 6), int(LAYOUT_PAD_FRACTION * pitch), len(profile)):
        cuts = [a]
        if b - a >= LAYOUT_SPLIT_FRACTION * pitch:
            median = np.median(smooth[a:b])
            w = max(2, int(0.3 * pitch))
            for y in range(a + w, b - w):
                if (smooth[y] < LAYOUT_VALLEY_RATIO * median and smooth[y] == smooth[y - w:y + w + 1].min()
                        and y - cuts[-1] >= 0.6 * pitch):
                    cuts.append(y)
        cuts.append(b)
        for p0, p1 in zip(cuts[:-1], cuts[1:]):
            n = int(round((p1 - p0) / pitch))
            if p1 - p0 < LAYOUT_SPLIT_FRACTION * pitch or n < 2 or is_large_print(ink[p0:p1]):
                out.append((p0, p1))
                continue
            step = (p1 - p0) / n
            inner = [p0]
            for k in range(1, n):
                centre, r = int(p0 + k * step), int(0.25 * step)
                inner.append(centre - r + int(np.argmin(smooth[centre - r:centre + r + 1])))
            inner.append(p1)
            out += list(zip(inner[:-1], inner[1:]))
    return out


def find_layout(gray: np.ndarray) -> list[list[tuple[int, int, int, int]]]:
    """Finds the text lines of the receipt; every line is a list of parts (top, bottom, x0, x1).

    Rows with ink form text blocks. A block taller than one line is divided into column blocks (name,
    amounts) at wide white columns, every column block is split into lines separately, and the parts whose
    centres are at the same height are joined into one receipt line.
    """
    ink = (gray < LAYOUT_INK_LEVEL).astype(np.float32)
    width = gray.shape[1]
    blocks = runs(ink.mean(axis=1) > LAYOUT_ROW_INK_MIN, LAYOUT_MIN_LINE_PX)
    if not blocks:
        return []
    heights = np.array([b - a for a, b in blocks])
    median = float(np.median(heights))
    typical = heights[(heights > 0.6 * median) & (heights < 1.25 * median)]
    pitch = float(np.median(typical)) if len(typical) else median

    lines = []
    for a, b in widen(blocks, int(LAYOUT_PAD_FRACTION * pitch), gray.shape[0]):
        if b - a < LAYOUT_SPLIT_FRACTION * pitch:
            lines.append([(a, b, 0, width)])
            continue
        columns: list[tuple[int, int]] = []
        for x0, x1 in runs(ink[a:b].max(axis=0) > 0):
            if columns and x0 - columns[-1][1] < LAYOUT_COLUMN_GAP_FRACTION * pitch:
                columns[-1] = (columns[-1][0], x1)
            else:
                columns.append((x0, x1))
        parts = []
        for index, (x0, x1) in enumerate(columns):
            for top, bottom in split_block_rows(ink[a:b, x0:x1], pitch):
                parts.append(((top + bottom) / 2 + a, index, (top + a, bottom + a, x0, x1)))
        parts.sort()
        rows: list[list] = []                       # [centre, used column indexes, parts]
        for centre, index, part in parts:
            for row in rows:
                if abs(row[0] - centre) < LAYOUT_SAME_LINE_FRACTION * pitch and index not in row[1]:
                    row[1].add(index)
                    row[2].append(part)
                    break
            else:
                rows.append([centre, {index}, [part]])
        lines += [row[2] for row in sorted(rows, key=lambda r: r[0])]
    return lines


def relayout(image: np.ndarray, layout: list[list[tuple[int, int, int, int]]]) -> tuple[np.ndarray, list[tuple[int, int]]]:
    """Places the lines one under another with white gaps; returns the image and the line positions in it."""
    width = image.shape[1]
    gap = np.full((LAYOUT_GAP_PX, width), 255, np.uint8)
    pieces, positions, y = [gap], [], LAYOUT_GAP_PX
    for parts in layout:
        height = max(bottom - top for top, bottom, _, _ in parts)
        strip = np.full((height, width), 255, np.uint8)
        for top, bottom, x0, x1 in parts:
            strip[:bottom - top, x0:x1] = image[top:bottom, x0:x1]
        pieces += [strip, gap]
        positions.append((y, y + height))
        y += height + LAYOUT_GAP_PX
    return np.vstack(pieces), positions


def make_variants(gray: np.ndarray, gray_photo: np.ndarray | None) -> list[tuple[str, np.ndarray, float, str | None]]:
    """Prepares the image variants: (name, image, scale relative to the input, character whitelist)."""
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (THICKEN_KERNEL_PX, THICKEN_KERNEL_PX))
    builders = {
        "orig": lambda: (gray, 1.0, None),
        "thick": lambda: (cv2.erode(gray, kernel), 1.0, None),
        "blur": lambda: (cv2.GaussianBlur(gray, (0, 0), BLUR_SIGMA_PX), 1.0, None),
        "half": lambda: (cv2.resize(gray, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA), 0.5, None),
        "digits": lambda: (gray, 1.0, DIGITS_WHITELIST),
        "gray": lambda: (gray_photo, 1.0, None),
        "gray_half": lambda: (cv2.resize(gray_photo, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA), 0.5, None),
    }
    variants = []
    for name in OCR_VARIANTS:
        if name == "page" or (name.startswith("gray") and gray_photo is None):
            continue
        image, scale, whitelist = builders[name]()
        variants.append((name, image, scale, whitelist))
    return variants


def read_lines(gray: np.ndarray, gray_photo: np.ndarray | None = None,
               raw_text: dict[str, str] | None = None) -> list[ReceiptLine]:
    """Finds the lines, reads all image variants and collects the readings of every receipt line."""
    layout = find_layout(gray)
    if not layout:
        return []
    laid, positions = relayout(gray, layout)
    laid_photo = relayout(gray_photo, layout)[0] if gray_photo is not None else None
    starts = np.array([top for top, _ in positions])

    lines = [ReceiptLine(min(p[0] for p in parts), max(p[1] for p in parts)) for parts in layout]
    for name, image, scale, whitelist in make_variants(laid, laid_photo):
        print(f"[INFO] OCR: wariant {name}...")
        found = run_tesseract(image, whitelist)
        if raw_text is not None:
            raw_text[name] = "\n".join(text for _, _, text in sorted(found))
        for top, bottom, text in found:
            centre = (top + bottom) / 2 / scale
            index = int(np.searchsorted(starts, centre, side="right")) - 1
            if index < 0:
                continue
            line = lines[index]
            previous = line.readings.get(name)
            line.readings[name] = f"{previous} {text}" if previous else text

    # Extra variant: the page as it is (without re-layout). It gives independent readings, but only lines
    # that were found as whole single lines (not split from touching lines) can be matched to it reliably.
    if "page" in OCR_VARIANTS:
        print("[INFO] OCR: wariant page...")
        found = run_tesseract(gray)
        if raw_text is not None:
            raw_text["page"] = "\n".join(text for _, _, text in sorted(found))
        single = [i for i, parts in enumerate(layout) if len(parts) == 1 and parts[0][3] - parts[0][2] == gray.shape[1]]
        for top, bottom, text in found:
            centre = (top + bottom) / 2
            for i in single:
                if lines[i].top <= centre < lines[i].bottom:
                    previous = lines[i].readings.get("page")
                    lines[i].readings["page"] = f"{previous} {text}" if previous else text
                    break
    return [line for line in lines if line.readings]


# ----------------------------------------------------------------------------------------------
# Parsing helpers
# ----------------------------------------------------------------------------------------------

def to_decimal(text: str) -> Decimal | None:
    """Converts an amount such as "16,39", "16, 39" or "44 99" to Decimal."""
    digits = re.sub(r"\D", "", text)
    if len(digits) < 3:
        return None
    return Decimal(f"{digits[:-2]}.{digits[-2:]}")


def to_quantity(text: str) -> Decimal:
    """Converts a quantity such as "1", "I" (misread 1) or "0,456" to Decimal."""
    if text and text[0] in QTY_ONE_LOOKALIKES:
        text = "1" + text[1:]
    return Decimal(text.replace(",", "."))


def money(value: Decimal) -> Decimal:
    """Rounds to 0.01 (as on the receipt)."""
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def vat_votes(char: str) -> str | None:
    """Maps a (possibly misread) character to a VAT group letter."""
    if not char:
        return None
    for letter, lookalikes in VAT_LOOKALIKES.items():
        if char in lookalikes:
            return letter
    upper = char.upper()
    return upper if upper in VAT_LETTERS else None


def name_prefix_char(name: str) -> str:
    """First character of a product name if the name has the "X_" prefix (VAT group of the product)."""
    name = name.strip()
    if len(name) >= 2 and name[1] in "_- ":
        return name[0]
    return ""


def fix_grams(name: str) -> str:
    """Restores the units of a product name misread as digits: "FIX KNORR 396" -> "39G" (GRAMS_AS_6_RE),
    "COLA 0,51" -> "0,5L", "500M1" -> "500ML", "1K6" -> "1KG" (UNIT_FIXES)."""
    for pattern, replacement in UNIT_FIXES:
        name = pattern.sub(replacement, name)
    return GRAMS_AS_6_RE.sub(lambda m: m.group(1) + "G", name)


def clean_name(name: str, prefixed: bool = False) -> str:
    """Removes the "X_" VAT prefix, stray symbols at the ends and double spaces.

    prefixed: the shop prints the VAT prefix before every name, so a misread prefix ("CZMLEKO", "4JNAPÓJ":
    the underscore touching the next letter is read as J or Z) is removed as well.
    """
    name = name.strip(" |.,;:'\"”“»«„")
    name = re.sub(r"[\s_\-.]+$", "", name)            # "1,5L __" (dashes of the next line)
    name = DISCOUNT_WORD_RE.sub("", name)             # "OPUST A_NAPÓJ ..." -> "A_NAPÓJ ..."
    name = NAME_MARKER_RE.sub("", name).rstrip()      # "MlekpolSalami t" -> "MlekpolSalami"
    stripped = re.sub(r"^\S{0,2}_\s?", "", name)      # "A_", "kŁ_", "_" (VAT prefix, possibly misread)
    if stripped != name:
        return re.sub(r"\s{2,}", " ", fix_grams(stripped)).strip()
    if len(name) >= 2 and name[1] in "- " and name[0] in "".join(VAT_LOOKALIKES.values()) + VAT_LETTERS:
        name = name[2:]                                 # "4 MC ..." (underscore lost)
    elif len(name) >= 3 and name[0] in "AC" and name[1:3] == "MC":   # "AMC KPL..." (lost underscore)
        name = name[1:]
    elif prefixed:
        name = re.sub(r"^[^\s_]?[JZ\]|](?=[A-ZĄĆĘŁŃÓŚŹŻ]{2})", "", name)
    return re.sub(r"\s{2,}", " ", fix_grams(name)).strip()


def majority(values: list, default=None):
    """Most common value (ties: the first one in the list)."""
    if not values:
        return default
    counts = Counter(values)
    best = max(counts.values())
    return next(v for v in values if counts[v] == best)


def similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def consensus(candidates: list[str]) -> str:
    """Character-level vote over several readings of the same text.

    The reading most similar to all others is the pivot; every reading is aligned to it and votes for
    the character at each pivot position (a character replaced 1:1 counts as a vote for the other
    character). OCR mistakes are mostly single characters (e.g. TOR3A, TORBĄ, TORBA), so the vote per
    position fixes them even when no reading is fully correct.
    """
    candidates = [c for c in candidates if c]
    if len(candidates) <= 2:
        return majority(candidates, "")
    # The pivot has the most common length (a dropped or extra character is the rarer mistake)
    lengths = Counter(len(c) for c in candidates)
    modal = [c for c in candidates if lengths[len(c)] == max(lengths.values())]
    pivot = max(modal, key=lambda c: sum(similarity(c, o) for o in candidates))
    votes: list[Counter] = [Counter() for _ in pivot]
    for cand in candidates:
        for tag, i1, i2, j1, j2 in SequenceMatcher(None, pivot, cand, autojunk=False).get_opcodes():
            if tag == "equal" or (tag == "replace" and i2 - i1 == j2 - j1):
                for k in range(i2 - i1):
                    votes[i1 + k][cand[j1 + k]] += 1
    out = []
    for k, counter in enumerate(votes):
        best = max(counter.values()) if counter else 0
        # ties: the pivot's character; positions that most readings skip are dropped
        if best * 2 < len(candidates) and counter[pivot[k]] < best:
            out.append(pivot[k])
        else:
            out.append(pivot[k] if counter[pivot[k]] == best else counter.most_common(1)[0][0])
    return re.sub(r"\s{2,}", " ", "".join(out)).strip()


def normalize(text: str) -> str:
    """Joins amounts split by OCR ("44, 99" -> "44,99") and normalizes dashes."""
    text = text.replace("—", "-").replace("–", "-")
    text = re.sub(r"^[\s|\[\]]+|[\s|\[\]]+$", "", text)     # image border read as "|" or "["
    return re.sub(r"(\d)\s*,\s+(\d{2})(?!\d)", r"\1,\2", text)


# ----------------------------------------------------------------------------------------------
# Receipt structure
# ----------------------------------------------------------------------------------------------

def find_line(lines: list[ReceiptLine], pattern: str, start: int = 0) -> int | None:
    """Index of the first line (from start) whose reading in any variant matches the pattern."""
    regex = re.compile(pattern, re.IGNORECASE)
    for i in range(start, len(lines)):
        if any(regex.search(text) for name, text in lines[i].readings.items() if name != "digits"):
            return i
    return None


def amounts_in(line: ReceiptLine, regex: str = AMOUNT) -> list[Decimal]:
    """Last amount of every reading of the line."""
    values = []
    for text in line.readings.values():
        found = re.findall(regex, normalize(text))
        if found:
            value = to_decimal(found[-1])
            if value is not None:
                values.append(value)
    return values


def parse_item(line: ReceiptLine) -> Item | None:
    """Parses a purchase line "NAME QTY*PRICE= TOTAL VAT" by voting over all readings."""
    parsed = []
    for variant, text in line.readings.items():
        match = ITEM_RE.search(normalize(text))
        if not match:
            spaced = SPACED_ITEM_RE.search(normalize(text))
            if spaced:
                # "2 x4 19 8 38B" -> "2 x4,19 8,38B" (decimal commas lost in the thin print)
                text = (f"{normalize(text)[:spaced.start()]}{spaced['qty']} x{spaced['p1']},{spaced['p2']} "
                        f"{spaced['t1']},{spaced['t2']}{spaced['rest']}")
                match = ITEM_RE.search(text)
        if not match:
            continue
        try:
            qty = to_quantity(match["qty"])
        except ArithmeticError:
            continue
        price, total = to_decimal(match["price"]), to_decimal(match["total"])
        if price is None or total is None:
            continue
        name = text[:match.start("qty")] if variant != "digits" else ""
        vat = match["vat"] if variant != "digits" else ""
        parsed.append((variant, qty, price, total, name, vat))
    if not parsed:
        return None

    # Every reading votes for its total; a consistent reading (QTY * PRICE = TOTAL) gets a double vote
    consistent = [p for p in parsed if money(p[1] * p[2]) == p[3]]
    votes: dict[Decimal, float] = Counter()
    for p in parsed:
        votes[p[3]] += 2 if p in consistent else 1
    # Ties: a total with a consistent reading wins, then the first reading
    total = max(votes, key=lambda v: (votes[v], any(p[3] == v for p in consistent), -[p[3] for p in parsed].index(v)))
    qty = majority([p[1] for p in consistent if p[3] == total] or [p[1] for p in parsed])
    price_alternatives = {}
    for value in votes:
        prices = [p[2] for p in consistent if p[3] == value]
        price_alternatives[value] = majority(prices) if prices else (money(value / qty) if qty else value)
    price = price_alternatives[total]
    if consistent:
        # Only consistent readings are plausible alternatives: when every reading shows 1*25,50, a total
        # read as 25,90 is a misread total and must not be used to "fix" the sum
        votes = Counter({v: n for v, n in votes.items() if v == total or any(p[3] == v for p in consistent)})
        # A different price read with quantity 1 ("1 x27 99 27,39" next to "1 x27 39 27,39") is still a weak
        # alternative of the total for the sum check: here both numbers were misread the same way
        for p in parsed:
            if p[1] == 1 and p[2] not in votes:
                votes[p[2]] = PRICE_AS_TOTAL_VOTE
                price_alternatives[p[2]] = p[2]
    else:
        # "1 x5,39 5,38": with quantity 1 the total equals the price, so a price reading is a plausible
        # total for the sum check (the larger total digits are not always read better)
        for p in parsed:
            if p[1] == 1 and p[2] != total:
                votes[p[2]] += PRICE_AS_TOTAL_VOTE
                price_alternatives.setdefault(p[2], p[2])

    vats = [vat_votes(p[5]) for p in parsed] + [vat_votes(name_prefix_char(p[4])) for p in parsed]
    item = Item(kind="pozycja", name="", qty=qty, price=price, total=total,
                vat=majority([v for v in vats if v], ""), line=line,
                votes=dict(votes), price_alternatives=price_alternatives,
                name_candidates=[clean_name(p[4]) for p in parsed if p[4].strip()],
                raw_names=[p[4] for p in parsed if p[4].strip()])
    item.agreement = sum(1 for p in parsed if p[3] == total) / len(line.readings)
    item.consistent = bool(consistent)
    if not consistent:
        item.notes.append("ilość×cena≠wartość w odczytach")
    return item


def parse_discount(line: ReceiptLine) -> Item | None:
    """Parses a discount amount line "NAME -AMOUNT VAT" (follows a "RABAT DO" line)."""
    parsed = []
    for variant, text in line.readings.items():
        match = DISCOUNT_RE.search(normalize(text))
        if not match:
            continue
        amount = to_decimal(match["amount"])
        if amount is None:
            continue
        name = text[:match.start()] if variant != "digits" else ""
        vat = match["vat"] if variant != "digits" else ""
        parsed.append((variant, amount, name, vat))
    if not parsed:
        return None
    votes: dict[Decimal, float] = Counter(-p[1] for p in parsed)
    amount = -majority([p[1] for p in parsed])
    vats = [vat_votes(p[3]) for p in parsed] + [vat_votes(name_prefix_char(p[2])) for p in parsed]
    item = Item(kind="rabat", name="", qty=None, price=None, total=amount,
                vat=majority([v for v in vats if v], ""), line=line, votes=dict(votes),
                name_candidates=[clean_name(p[2]) for p in parsed if p[2].strip()],
                raw_names=[p[2] for p in parsed if p[2].strip()])
    item.agreement = sum(1 for p in parsed if -p[1] == amount) / len(line.readings)
    return item


def parse_partial_item(line: ReceiptLine) -> Item | None:
    """Purchase line with a faded total or price, read as far as possible instead of being dropped.

    "NAME 1szt*6,99=" (total not read) gets the total QTY * PRICE. A line with a product name and the
    start of the quantity part ("C_SUPER STICKS PALU 1szt*6,,") but no readable price becomes a line
    with the name only: quantity, price and total stay empty for the user to fill in on the web page.
    """
    parsed, names = [], []
    for variant, text in line.readings.items():
        if variant == "digits":
            continue
        text = normalize(text)
        match = PARTIAL_ITEM_RE.search(text)
        if match:
            try:
                qty = to_quantity(match["qty"])
            except ArithmeticError:
                qty = None
            price = to_decimal(match["price"])
            if qty and price is not None:
                parsed.append((qty, price, text[:match.start()]))
                continue
        start = QTY_START_RE.search(text)
        if start and re.search(r"[A-Za-zĄ-Żą-ż]{3}", text[:start.start()]):
            names.append(text[:start.start()])
    if parsed:
        qty = majority([p[0] for p in parsed])
        price = majority([p[1] for p in parsed if p[0] == qty])
        total = money(qty * price)
        raw = [p[2] for p in parsed if p[2].strip()]
        item = Item(kind="pozycja", name="", qty=qty, price=price, total=total, line=line, votes={total: 1},
                    vat=majority([v for v in (vat_votes(name_prefix_char(n)) for n in raw) if v], ""),
                    price_alternatives={total: price}, name_candidates=[clean_name(n) for n in raw], raw_names=raw)
        item.agreement = sum(1 for p in parsed if p[0] == qty and p[1] == price) / len(line.readings)
        item.consistent = True
        item.notes.append("wartość nieczytelna, wyliczona jako ilość×cena")
        return item
    if len(names) * 2 < len([n for n in line.readings if n != "digits"]):
        return None                    # a name in less than half of the readings: probably not a product
    item = Item(kind="pozycja", name="", qty=None, price=None, total=Decimal("0"), line=line,
                vat=majority([v for v in (vat_votes(name_prefix_char(n)) for n in names) if v], ""),
                name_candidates=[clean_name(n) for n in names], raw_names=names)
    item.unread = True
    item.notes.append("cena nieczytelna: uzupełnij ilość, cenę i wartość")
    return item


def parse_named_discount(line: ReceiptLine) -> Item | None:
    """Parses a discount line with its own label and amount ("OBNIŻKA -2.93B"), minus read or not."""
    if not any(NAMED_DISCOUNT_RE.search(t) for n, t in line.readings.items() if n != "digits"):
        return None
    amounts = [abs(v) for v in amounts_in(line)]
    if not amounts:
        return None
    amount = -majority(amounts)
    item = Item(kind="rabat", name="", qty=None, price=None, total=amount, vat="", line=line,
                votes=dict(Counter(-v for v in amounts)))
    item.agreement = sum(1 for v in amounts if -v == amount) / len(line.readings)
    return item


def fuel_consistent(qty_price: re.Match, total: re.Match) -> bool:
    """True if QTY * PRICE rounds to TOTAL for a fuel line read without decimal dots."""
    qty = Decimal(f"{qty_price['q1']}.{qty_price['q2']}")
    price = Decimal(f"{qty_price['p1']}.{qty_price['p2']}")
    return abs(qty * price - Decimal(f"{total['t1']}.{total['t2']}")) <= Decimal("0.01")


def parse_fuel_item(first: ReceiptLine, second: ReceiptLine) -> Item | None:
    """Parses "NAME 24 44x7 51" with the total ("183.54B") on the next line, decimal dots possibly lost.

    Every reading is rewritten as "NAME 24,44*7,51= 183,54 B" and parsed by parse_item. Because the
    pattern is loose, the line is accepted only when some reading is consistent (QTY * PRICE = TOTAL).
    """
    joined = ReceiptLine(first.top, second.bottom)
    for name in set(first.readings) & set(second.readings):
        total = FUEL_TOTAL_RE.search(normalize(second.readings[name]))
        if not total:
            continue
        text = first.readings[name]
        # "]" is either a misread "1" ("7 5]") or the frame of the image after the price ("7 51]")
        for head in (text.replace("]", "1").rstrip(" |["), text.rstrip(" |[]")):
            match = FUEL_QTY_PRICE_RE.search(head)
            if match:
                joined.readings[name] = fuel_reading(head[:match.start()], match, total)
                if fuel_consistent(match, total):
                    break
    item = parse_item(joined) if joined.readings else None
    return item if item is not None and item.consistent else None


def fuel_reading(name: str, qty_price: re.Match, total: re.Match) -> str:
    """Fuel line rewritten as "NAME 24,44*7,51= 183,54 B" for parse_item."""
    vat = total["vat"] if total["vat"] and not total["vat"].isdigit() else ""
    return (f"{name}{qty_price['q1']},{qty_price['q2']}*{qty_price['p1']},{qty_price['p2']}"
            f"= {total['t1']},{total['t2']} {vat}").strip()


def parse_fuel_line(line: ReceiptLine) -> Item | None:
    """Parses "24 44x7 51 183 54B": a fuel name so long that quantity, price and total went to the next line.

    The name is taken from the line above (like any purchase line without a name); accepted only when some
    reading is consistent (QTY * PRICE = TOTAL), because the pattern without decimal dots is loose.
    """
    fixed = ReceiptLine(line.top, line.bottom)
    for name, text in line.readings.items():
        match = FUEL_LINE_RE.search(normalize(text).replace("]", "1"))
        if match:
            fixed.readings[name] = fuel_reading(normalize(text)[:match.start()], match, match)
    item = parse_item(fixed) if fixed.readings else None
    return item if item is not None and item.consistent else None


def parse_deposit(line: ReceiptLine) -> Item | None:
    """Parses a returnable packaging deposit line ("KAUCJA BUTELKA PET 3*0,50= 1,50", "Kaucja 0,50").

    The deposit is paid back when the packaging is returned, so it is not part of the purchase: the line
    gets the type "kaucja" and is left out of the sum of the receipt and of the sum check.
    """
    item = parse_item(line)
    if item is None:
        amounts = [abs(v) for v in amounts_in(line)]
        if not amounts:
            return None
        value = majority(amounts)
        names = []
        for name, text in line.readings.items():
            found = re.search(AMOUNT, normalize(text)) if name != "digits" else None
            if found and text[:found.start()].strip():
                names.append(normalize(text)[:found.start()])
        item = Item(kind="kaucja", name="", qty=None, price=None, total=value, vat="", line=line,
                    votes=dict(Counter(amounts)), name_candidates=[clean_name(n) for n in names], raw_names=names)
        item.agreement = sum(1 for v in amounts if v == value) / len(line.readings)
    item.kind, item.vat = "kaucja", ""
    if find_line([line], DEPOSIT_RETURN_RE) is not None and item.total > 0:
        item.total = -item.total                  # deposit paid out for returned packaging
    return item


def footer_deposits(footer: list[ReceiptLine], head: list[ReceiptLine]) -> list[Item]:
    """Deposit lines printed outside the purchase lines (non-fiscal printout before or after the receipt).

    "OPAKOWANIA ZWROTNE SUMA" (Carrefour) is the sum of the returnable packaging and is used alone. Otherwise
    every line with "KAUCJA" and an amount is a deposit line, unless a summary ("Suma kaucji", "Kaucja
    pobrana") is printed: then only the summary is used, so that no deposit is counted twice.
    """
    for lines in (footer, head):
        index = find_line(lines, r"ZWROTNE\s+SUM|Z.ROTNE\s+SUM")
        if index is not None and amounts_in(lines[index]):
            item = parse_deposit(lines[index])
            item.total = deposit_amount(lines, index)
            item.qty = item.price = None
            return [item]
    found = [line for line in footer if find_line([line], DEPOSIT_RE) is not None
             and find_line([line], NOT_DEPOSIT_RE) is None and amounts_in(line)]
    summary = [line for line in found if find_line([line], DEPOSIT_SUM_RE) is not None]
    items = [parse_deposit(line) for line in (summary[:1] or found)]
    return [it for it in items if it is not None]


def same_product_prices(items: list[Item]) -> None:
    """Uses the price of the other lines of the same product for a line that is not sure of its own.

    Four cartons of the same milk cost the same, so when one line has no consistent reading (or none at all,
    faded print) the price read consistently on the other lines with the same name and VAT group gets
    the most votes (SAME_PRODUCT_VOTE more than its best reading), so the line takes it. A line read consistently by
    most variants keeps its own price: the same name can have different prices (DEALZ: "PEPSI MAX" 1 l three
    times and 0,33 l once). A consistent line read by few variants takes the price only when one of its
    readings showed it. The sum check later can still change the value.
    """
    products = [it for it in items if it.kind == "pozycja"]
    # Names as read on each line: choose_names gives an unread line the name of a similar product
    # ("ALOUETTE PREMIUM" next to "ALOUETTE RĘCZNIK"), which must not make them one product here
    own = {id(it): consensus(it.name_candidates) or it.name for it in products}
    for item in products:
        if item.consistent and item.agreement >= SURE_AGREEMENT and not item.unread:
            continue
        sure = [it for it in products if it is not item and it.consistent and not it.unread
                and it.agreement >= SURE_AGREEMENT and (it.vat == item.vat or not it.vat or not item.vat)
                and similarity(own[id(it)], own[id(item)]) >= SAME_PRODUCT_SIMILARITY]
        prices = Counter(it.price for it in sure)
        if not prices:
            continue
        (price, count), *rest = prices.most_common()
        if rest and rest[0][1] == count:
            continue                               # the other lines disagree: no price to take
        if item.unread:
            item.qty, item.price, item.total = Decimal(1), price, price
            item.votes, item.price_alternatives = {price: SAME_PRODUCT_VOTE}, {price: price}
            item.unread = False
            item.notes = [n for n in item.notes if not n.startswith("cena nieczytelna: uzupełnij")]
            item.notes.append(f"cena nieczytelna, przyjęta z pozycji o tej samej nazwie ({fmt(price)}): sprawdź ilość")
            continue
        qty = item.qty or Decimal(1)
        value = money(qty * price)
        if value == item.total:
            if not item.consistent:
                # The other lines of the product confirm the value: no digit-confusion "fix" of the sum check
                item.votes = {**item.votes, value: item.votes.get(value, 0) + SAME_PRODUCT_VOTE}
                item.consistent = True
            continue
        if item.consistent and value not in item.votes:
            continue                               # a sure reading of a different price is kept
        votes = dict(item.votes)
        if item.consistent:
            votes[value] += SAME_PRODUCT_VOTE * min(count, 2)
        else:
            # No reading of the line agrees with itself: the price of the same product wins (often all
            # variants make the same mistake, e.g. 3,93 instead of 3,99); the old value stays an alternative
            votes[value] = max(votes.values(), default=0) + SAME_PRODUCT_VOTE
        item.votes = votes
        item.price_alternatives[value] = price
        if votes[value] > votes.get(item.total, 0):
            item.notes.append(f"cena przyjęta z pozycji o tej samej nazwie (odczyt {fmt(item.total)} → {fmt(value)})")
            item.total, item.price, item.qty = value, price, qty


def is_discount_label(line: ReceiptLine) -> bool:
    """True for the "RABAT DO" line (possibly misread, e.g. "RAŻM1 DO", "KABAT DU")."""
    votes = 0
    for name, text in line.readings.items():
        if name == "digits":
            continue
        text = text.strip()
        if re.search(r"R?[A-Z]BA\S?\s*D[OU0]|RABAT", text, re.IGNORECASE) or DISCOUNT_LABEL_RE.match(text):
            votes += 1
    return votes >= 1 and not amounts_in(line, r"\d+[,.]\d{2}")


def has_word(name: str) -> bool:
    """True if the name has a word of at least NAME_MIN_WORD letters (not just OCR noise like "l", "Naa")."""
    return re.search(rf"[A-Za-zĄ-Żą-ż]{{{NAME_MIN_WORD},}}", name or "") is not None


def choose_names(items: list[Item]) -> None:
    """Chooses the product names.

    Lines with the same product and price (e.g. four identical milk cartons) vote together on the name.
    Then every discount is linked to its product and its readings of the name join that vote.
    """
    products = [it for it in items if it.kind == "pozycja"]
    raw = [DISCOUNT_WORD_RE.sub("", n.strip(" |")) for it in products for n in it.raw_names]
    if raw and sum(1 for n in raw if re.match(r"^\S?_", n)) >= PREFIXED_NAMES_SHARE * len(raw):
        for item in items:
            item.name_candidates = [clean_name(n, prefixed=True) for n in item.raw_names]
    for item in items:
        item.name = consensus(item.name_candidates)

    groups: list[list[Item]] = []
    for item in products:
        for group in groups:
            ref = group[0]
            if (ref.price == item.price or item.unread) and ref.vat == item.vat and similarity(item.name, ref.name) >= NAME_GROUP_SIMILARITY:
                group.append(item)
                break
        else:
            groups.append([item])
    for group in groups:
        name = consensus([c for it in group for c in it.name_candidates])
        for item in group:
            item.name = name

    for item in items:
        if item.kind != "rabat":
            continue
        # The discount refers to the product above it with the most similar name; among equal names
        # (the same product bought several times) the closest one is chosen
        scores = {idx: similarity(item.name, product.name) for idx, product in enumerate(items)
                  if product.kind == "pozycja" and product.line.top < item.line.top}
        best_score = max(scores.values(), default=0.0)
        best = max((idx for idx, sc in scores.items() if sc == best_score), default=None)
        if best is not None and best_score >= NAME_GROUP_SIMILARITY:
            item.target = best
        elif scores:
            # A discount without the product name (e.g. ORLEN "Rabat obniżek -2,93") refers to the line above
            item.target = max(scores, key=lambda idx: items[idx].line.top)
        else:
            item.notes.append("nie znaleziono pozycji, której dotyczy rabat")
        if item.target is not None and not item.vat:
            item.vat = items[item.target].vat
        elif item.target is not None and not items[item.target].vat:
            # "5,998": the VAT letter of the product read as a digit, the discount below shows it ("-0,26B")
            items[item.target].vat = item.vat

    for group in groups:
        discounts = [it for it in items if it.kind == "rabat" and it.target is not None and items[it.target] in group]
        # Only a discount that repeats the product name votes on it: "OPUST Kupon XTRA -0,26" (Kaufland)
        # names the coupon, and its readings would outvote the product's own name
        voters = [it for it in discounts if similarity(consensus(it.name_candidates), group[0].name) >= NAME_GROUP_SIMILARITY]
        name = consensus([c for it in group + voters for c in it.name_candidates])
        # A discount without a name ("OBNIŻKA") or with only noise for a name ("l", "i": the amount
        # "-2,33 A" printed below the label, DEALZ) gets the product's name
        nameless = [it for it in discounts if not has_word(consensus(it.name_candidates))]
        for item in group + voters + nameless:
            item.name = name


def confusions(value: Decimal) -> list[Decimal]:
    """Values that differ from the given one by one digit that the receipt font makes easy to misread."""
    text = f"{abs(value):.2f}"
    out = []
    for i, digit in enumerate(text):
        for other in DIGIT_CONFUSIONS.get(digit, ""):
            candidate = Decimal(text[:i] + other + text[i + 1:])
            out.append(-candidate if value < 0 else candidate)
    return out


def fix_options(items: list[Item]) -> list[tuple[int, Decimal, Decimal, float]]:
    """All possible changes of single lines: (line index, new value, change of the sum, score).

    The score is the votes of the new value minus the votes of the current one, minus SWAP_PENALTY. Besides
    the other readings of the line, values with one commonly confused digit (5/9, 3/8, 0/6...) are allowed
    with CONFUSION_VOTE votes for discounts and for purchase lines without a consistent reading, because
    sometimes all variants make the same mistake.
    """
    options = []
    for index, item in enumerate(items):
        values = {v: item.votes[v] for v in item.alternatives}
        if item.kind == "rabat" or not item.consistent:
            # A purchase line read as QTY*PRICE=TOTAL would need the same mistake in two numbers
            for v in confusions(item.total):
                values.setdefault(v, CONFUSION_VOTE)
        for value, votes in values.items():
            options.append((index, value, value - item.total, votes - item.votes.get(item.total, 0) - SWAP_PENALTY))
    return options


def best_fix(items: list[Item], target: Decimal) -> tuple[float, list[tuple[Item, Decimal]]] | None:
    """Finds the most likely change of readings that makes the sum of the items equal to the target.

    Up to MAX_SWAPPED_LINES (at most 3) lines are changed (see fix_options); of all matching combinations
    the one with the highest score wins, i.e. the one best supported by the OCR variants. Returns
    (score, changes), (0, []) when the sum already matches and None when no combination matches.
    """
    need = target - sum((it.total for it in items), Decimal("0"))
    if need == 0:
        return 0.0, []
    if any(it.unread for it in items):
        # The missing totals of unread lines explain the difference: changing other lines would only
        # spoil correct readings (the user fills the unread lines in on the web page)
        return None
    options = fix_options(items)
    by_delta: dict[Decimal, list] = {}
    for option in options:
        by_delta.setdefault(option[2], []).append(option)
    best: tuple[float, list] | None = None

    def consider(chosen: list) -> None:
        nonlocal best
        if len({o[0] for o in chosen}) < len(chosen):
            return                                   # one line changed twice
        score = sum(o[3] for o in chosen)
        if best is None or score > best[0]:
            best = (score, chosen)

    for option in by_delta.get(need, []):
        consider([option])
    if MAX_SWAPPED_LINES >= 2:
        for i, first in enumerate(options):
            for second in by_delta.get(need - first[2], []):
                if second[0] > first[0]:
                    consider([first, second])
    if MAX_SWAPPED_LINES >= 3:
        for i, first in enumerate(options):
            for second in options[i + 1:]:
                if second[0] <= first[0]:
                    continue
                for third in by_delta.get(need - first[2] - second[2], []):
                    if third[0] > second[0]:
                        consider([first, second, third])
    if best is None:
        # One purchase line without any consistent reading (e.g. "910,993*0,03= 27,50"): its total is the
        # rest of the printed sum, as long as all the other lines agree with their readings
        broken = [it for it in items if it.kind == "pozycja" and not it.consistent]
        if len(broken) == 1 and all(it.consistent or it.kind == "rabat" for it in items if it is not broken[0]):
            value = broken[0].total + need
            if value > 0:
                return REMAINDER_SCORE, [(broken[0], value)]
        return None
    return best[0], [(items[o[0]], o[1]) for o in best[1]]


def choose_targets(items: list[Item], letters: list[str], group_votes: dict[str, Counter],
                   total_votes: Counter) -> tuple[Decimal | None, dict[str, Decimal], list[tuple[Item, Decimal, str]]]:
    """Chooses the printed sums and the line corrections that agree with each other best.

    The printed values are misread too (e.g. 104,83 instead of 104,89), so every combination of the most
    voted readings of the total and of the sales per VAT group is tried. A combination must be consistent
    (the groups add up to the total) and every group must be reachable from its lines with at most
    MAX_SWAPPED_LINES changes. Its score is the votes of the printed readings plus the scores of the line
    changes; a group whose line was not read is derived from the total and the other groups.
    Returns the total, the group sums and the changes (item, new value, reason).
    """
    totals = [v for v, _ in total_votes.most_common(3)] or [None]
    known = [g for g in letters if group_votes.get(g)]
    unknown = [g for g in letters if g not in known]
    best: tuple[float, Decimal | None, dict[str, Decimal], list] | None = None
    for total in totals:
        candidates = {g: [v for v, _ in group_votes[g].most_common(3)] for g in known}
        if total is not None and letters == known and len(known) == 1 and total not in candidates[known[0]]:
            # One VAT group: its sales equal the total, so a misread group sum must not block the check
            candidates[known[0]].append(total)
        for values in itertools.product(*[candidates[g] for g in known]):
            groups = dict(zip(known, values))
            score = float(total_votes[total]) if total is not None else 0.0
            score += sum(group_votes[g][v] for g, v in groups.items())
            if total is not None and len(unknown) == 1 and letters:
                groups[unknown[0]] = total - sum(groups.values(), Decimal("0"))
            if total is not None and len(groups) == len(letters) and letters and sum(groups.values()) != total:
                continue
            changes, valid = [], True
            for g, target in groups.items():
                fix = best_fix([it for it in items if it.vat == g], target)
                if fix is None:
                    valid = False
                    break
                score += fix[0]
                changes += [(it, v, f"sprzedaży PTU {g}") for it, v in fix[1]]
            if valid and total is not None and len(groups) < len(letters):
                rest = [it for it in items if it.vat not in groups]
                fix = best_fix(rest, total - sum((it.total for it in items if it.vat in groups), Decimal("0"))
                               - sum((v - it.total for it, v, _ in changes), Decimal("0")))
                valid = fix is not None
                if valid:
                    score += fix[0]
                    changes += [(it, v, "sumy") for it, v in fix[1]]
            if valid and (best is None or score > best[0]):
                best = (score, total, groups, changes)
    if best is None:            # nothing consistent: report the most voted readings, change no line
        groups = {g: group_votes[g].most_common(1)[0][0] for g in known}
        total = totals[0]
        items_sum = sum((it.total for it in items), Decimal("0"))
        close = [t for t in totals if t is not None and total_votes[t] * 2 >= total_votes[total]]
        if total is not None and close:
            # Of the well supported readings the one nearest to the sum of the lines: Rossmann "KARTA VISA B
            # 111,38" read as 141,38 in every variant, while "SUMA PLN 111,38" and the lines (114,74) agree
            total = min(close, key=lambda t: (abs(t - items_sum), -total_votes[t]))
        if letters and len(groups) == len(letters):
            # prefer a total reading that agrees with the printed sales per VAT group
            group_total = sum(groups.values(), Decimal("0"))
            total = next((t for t in totals if t == group_total), total)
        return total, groups, []
    return best[1], best[2], best[3]


def apply_changes(changes: list[tuple[Item, Decimal]], reason: str) -> None:
    """Applies the readings chosen by choose_targets and notes the change in the CSV."""
    for item, value in changes:
        item.notes.append(f"poprawione wg {reason} (odczyt {fmt(item.total)} → {fmt(value)})")
        item.total = value
        if item.kind == "pozycja":
            if value in item.price_alternatives:
                item.price = item.price_alternatives[value]
            elif item.qty:
                item.price = money(value / item.qty)


def fmt(value: Decimal | None) -> str:
    """Formats an amount for the CSV file."""
    if value is None:
        return ""
    text = f"{value:.2f}" if value == money(value) else f"{value.normalize()}"
    return text.replace(".", ",") if CSV_DECIMAL_COMMA else text


def fmt_qty(value: Decimal | None) -> str:
    if value is None:
        return ""
    text = f"{value.normalize():f}"
    return text.replace(".", ",") if CSV_DECIMAL_COMMA else text


# ----------------------------------------------------------------------------------------------
# Whole receipt
# ----------------------------------------------------------------------------------------------

@dataclass
class Receipt:
    items: list[Item]
    header: dict[str, str]
    checks: dict[str, str]


def vote_regex(lines: list[ReceiptLine], pattern: str, group: int = 1) -> str:
    """Most common match of the pattern in all readings of the given lines."""
    regex = re.compile(pattern)
    found = [m.group(group) for line in lines for t in line.readings.values() for m in [regex.search(t)] if m]
    return majority(found, "")


def latest_receipt_date(path: Path) -> date:
    """Latest possible purchase date: the scan date from the session folder name (session_YYYYMMDD_...),
    else today. A receipt cannot be printed after it was scanned."""
    for part in reversed(path.resolve().parts):
        match = re.match(r"session_(\d{4})(\d{2})(\d{2})_", part)
        if match:
            try:
                return date(*map(int, match.groups()))
            except ValueError:
                break
    return date.today()


def to_date(text: str) -> date | None:
    """Date from "2026-12-04" or "13-11-2026" / "13.11.2026"; None when it is not a valid date."""
    parts = re.split(r"[-.]", text)
    if len(parts) != 3:
        return None
    year, month, day = parts if len(parts[0]) == 4 else parts[::-1]
    try:
        return date(int(year), int(month), int(day))
    except ValueError:
        return None


def receipt_date(lines: list[ReceiptLine], latest: date | None = None) -> str:
    """Date of the receipt as YYYY-MM-DD; printed as 2026-12-04 (Carrefour) or 13-11-2026 / 13.11.2026.

    The purchase date is printed together with the time ("2026-11-18 12:58"), so such a date wins. Other
    dates, e.g. the return deadline "Zwrot towaru do dnia: 2026-12-18" (H&M), are used only without it.
    A date after `latest` (the scan date) is impossible: other readings are tried first, and when all of
    them are in the future, the year is misread ("2076" instead of "2026"), so the latest year that does not
    put the date in the future is used.
    """
    latest = latest or date.today()
    time = r"\s*[0-2]\d[:.;,' -]?[0-5]\d\b"
    others = [line for line in lines if find_line([line], DATE_SKIP_RE) is None]
    future: date | None = None
    for subset, after in ((lines, time), (others, "")):
        for pattern in (r"\b(20\d\d-[01]\d-[0-3]\d)\b", r"\b([0-3]\d[-.][01]\d[-.]20\d\d)\b"):
            regex = re.compile(pattern + after)
            found = [m.group(1) for line in subset for t in line.readings.values() for m in [regex.search(t)] if m]
            for text, _ in Counter(found).most_common():
                value = to_date(text)
                if value is None:
                    continue
                if value <= latest:
                    return value.isoformat()
                future = future or value
    if future is None:
        return ""
    for year in (latest.year, latest.year - 1):
        try:
            fixed = future.replace(year=year)
        except ValueError:                    # 29 February
            continue
        if fixed <= latest:
            print(f"[UWAGA] Data {future.isoformat()} jest z przyszłości (skan {latest.isoformat()}): "
                  f"przyjęto {fixed.isoformat()}.")
            return fixed.isoformat()
    return ""


def receipt_time(lines: list[ReceiptLine], end: int) -> str:
    """Time of the purchase (HH:MM): from the footer, else from any line, else written after the date with
    a misread separator ("13-11-2026 14.22")."""
    found = (vote_regex(lines[end:], r"\b([0-2]\d:[0-5]\d)\b") or vote_regex(lines, r"\b([0-2]\d:[0-5]\d)\b")
             or vote_regex(lines, r"20\d\d\s+([0-2]\d[-.;,' ][0-5]\d)\b"))
    return re.sub(r"\D", ":", found) if found else ""


QTY_PRICE_RE = re.compile(r"(?:^|\s)[\dIl|]\d{0,2}(?:[,.]\d{1,3})?\s*[a-zA-Z]{0,3}\.?\s*[*x×]\s*\d{1,4}[,.]\d{2}\s*=?\s*$")


def has_qty_price(line: ReceiptLine) -> bool:
    """True when most readings end with "QTY*PRICE" without the total (the total is on the next line)."""
    texts = [normalize(t) for name, t in line.readings.items() if name != "digits"]
    return bool(texts) and sum(1 for t in texts if QTY_PRICE_RE.search(t)) * 2 >= len(texts)


def join_lines(first: ReceiptLine, second: ReceiptLine) -> ReceiptLine:
    """One line made of two consecutive lines (every variant's readings joined with a space)."""
    joined = ReceiptLine(first.top, second.bottom)
    for name in set(first.readings) | set(second.readings):
        # Only the amount (and VAT letter) at the end of the second line is kept: words printed before it
        # (e.g. "BRUTTO") would break the "QTY*PRICE TOTAL" pattern
        tail = re.search(r"-?" + AMOUNT + r"\D{0,3}$", normalize(second.readings.get(name, "")))
        joined.readings[name] = f"{first.readings.get(name, '')} {tail.group(0) if tail else ''}".strip()
    return joined


def deposit_amount(footer: list[ReceiptLine], index: int) -> Decimal:
    """Returnable packaging sum, negative when the packaging was returned ("OPAKOWANIA ZWROTNE SUMA -40,00").

    The minus is often lost by tesseract, so a returned deposit is also recognised by the minus in most
    readings or by a "Wydanie kaucji" (deposit paid out) line in the footer.
    """
    value = abs(majority(amounts_in(footer[index]), Decimal("0")))
    texts = [normalize(t) for t in footer[index].readings.values() if t.strip()]
    minus = sum(1 for t in texts if re.search(r"-\s?" + AMOUNT + r"\D{0,3}$", t))
    returned = minus * 2 >= max(len(texts), 1) or find_line(footer, r"Wydan\S*\s+kauc") is not None
    return -value if returned else value


def add_tax_votes(footer: list[ReceiptLine], items: list[Item], group_votes: dict[str, Counter],
                  total_votes: Counter) -> None:
    """Votes for the group sales (and totals) whose VAT matches the printed VAT amount ("PTU A 23% 1,01").

    The VAT is printed in the small font and checks the sale: 5,39 at 23% gives 1,01, while the misread 3,39
    gives 0,63 (Rossmann: the large "SUMA PLN" is read as 3,39). Every reading of the VAT amount that equals
    the VAT of a candidate gives it TAX_MATCH_VOTE. With one VAT group the total of the receipt is that
    sale, so the totals, the sum of the purchase lines and "SUMA PTU" take part too.
    """
    rates: dict[str, Counter] = {}
    taxes: dict[str, Counter] = {}
    # With one VAT group on the receipt a misread group letter of the VAT line ("PTU 6 23% 1.01" next to
    # "PTU A 23% 1.01", Rossmann) is that group, otherwise it would look like a second group
    known = {it.vat for it in items if it.vat} | {g for g, v in group_votes.items() if v}
    only = next(iter(known)) if len(known) == 1 else None
    for line in footer:
        for text in line.readings.values():
            match = TAX_RATE_RE.search(normalize(text))
            letter = vat_votes(match.group("vat")) if match else None
            letter = only if letter and only else letter
            amounts = re.findall(AMOUNT, match.group("rest")) if match else []
            if letter and amounts and to_decimal(amounts[-1]) is not None:
                rates.setdefault(letter, Counter())[int(match.group("rate"))] += 1
                taxes.setdefault(letter, Counter())[to_decimal(amounts[-1])] += 1
    if len(rates) == 1:
        letter = next(iter(rates))
        # "SUMA PTU 1.01", also read as "SUKA PTU" or "GUMA PTU"
        tax_sum = find_line(footer, r"[SG]U[MK]A\s*PTU|Podatek\s*PTU")
        if tax_sum is not None:
            taxes[letter].update(amounts_in(footer[tax_sum]))
    single = len(rates) == 1 and {g for g, v in group_votes.items() if v} <= set(rates)
    for letter, rate_votes in rates.items():
        rate = Decimal(rate_votes.most_common(1)[0][0])
        if rate <= 0 or (letter not in group_votes and not single):
            continue
        sales = group_votes.setdefault(letter, Counter())
        candidates = set(sales)
        if single:
            candidates |= set(total_votes) | {sum((it.total for it in items), Decimal("0"))}
        for value in candidates:
            if value <= 0:
                continue
            tax = (value * rate / (100 + rate)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            bonus = TAX_MATCH_VOTE * taxes[letter][tax]
            if bonus:
                sales[value] += bonus
                if single:
                    total_votes[value] += bonus


def load_learned_shops(session_or_image: Path) -> list[str]:
    """Shop names learned from the user's corrections (LEARNED_SHOPS_FILE in the captures folder)."""
    path = session_or_image.resolve()
    for folder in [path, *path.parents][:4]:
        file = folder / LEARNED_SHOPS_FILE
        if file.is_file():
            try:
                names = file.read_text(encoding="utf-8").splitlines()
            except OSError:
                return []
            return [n.strip() for n in names if n.strip(" ;")]
    return []


def learned_shop(lines: list[ReceiptLine], shops: list[str]) -> str | None:
    """Learned shop name found in the header lines: any run of words similar to the name (or to one of its
    misread spellings saved after ";") in any reading."""
    best, best_score = None, LEARNED_SHOP_SIMILARITY
    for entry in shops:
        spellings = [part.strip() for part in entry.split(";") if part.strip()]
        if not spellings:
            continue
        shop = spellings[0]
        for target in (spelling.upper() for spelling in spellings):
            size = len(target.split())
            for line in lines:
                for name, text in line.readings.items():
                    if name == "digits":
                        continue
                    words = text.upper().split()
                    for i in range(max(1, len(words) - size + 1)):
                        score = similarity(" ".join(words[i:i + size]), target)
                        if score >= best_score and (best is None or score > best_score or len(shop) > len(best)):
                            best, best_score = shop, score
    return best


def parse_receipt(lines: list[ReceiptLine], latest: date | None = None, shops: list[str] | None = None) -> Receipt:
    """Turns the grouped OCR lines into purchase lines, header data and check sums."""
    # Start of the purchase lines: "PARAGON FISKALNY". "NIEFISKALNY" must not match: a non-fiscal printout
    # (e.g. "BŁĘDNE DANE", returnable packaging) can be printed before or after the receipt.
    start = find_line(lines, r"P\S?R\S?G\S?[NŃH]\s*F|(?<![A-ZĄĆĘŁŃÓŚŹŻ])FISKALNY")
    if start is None:
        start = next((i - 1 for i, line in enumerate(lines) if parse_item(line)), 0)
    # End of the purchase lines: the sums ("Suma Opustów" on Carrefour receipts, then the sales per VAT group)
    end = find_line(lines, r"Sprz.d\S*\s*o.od|\b[ou]p[o0]dat\S*\s*k?owan|\bo.od\S*\s*P\S{1,3}\s|SUMA\s*PLN|Podatek\s*PTU|"
                           r"^\W?[S$5][uv][mnhk][ao]\s+\S*[oó][wu]\b|OPUSTY\s+\S{0,2}\S?CZNIE|SUMA\s*PTU|^\W?PTU\s+\S\s+\d{1,2}(?:[,.]\d{1,2})?\s*%",
                     start + 1)
    if end is None:
        end = len(lines)

    head = lines[:start + 1]
    # The shop name is the line above the first address line (postal code); lines above it can be an
    # advertisement printed at the top of the receipt (e.g. "WRÓĆ DO CARREFOUR z tym kuponem")
    address = find_line(head, r"\b\d{2}-\d{3}\b")
    shop = address - 1 if address else 0
    street = r"^\W*(?:ul|al|os|pl)\b\.?\s"
    if shop > 0 and find_line([head[shop]], street) is not None:
        shop -= 1                       # "Rossmann … / ul. Nieborowska 10 / 80-034 Gdańsk": street above the code
    header = {
        # Known shops come only from the user's file (LEARNED_SHOPS_FILE), otherwise the line as read
        "sklep": learned_shop(head[:(address or shop) + 1], shops or []) or (head[shop].text.strip(" |") if head else ""),
        "adres": ", ".join(line.text.strip(" |") for line in head[shop + 1:(address or shop + 1) + 1]),
        # "NIP 937-00-08-168"; on ORLEN receipts the "N" is often read as "U" and the dashes as spaces
        "nip": re.sub(r"\s", "", vote_regex(head[shop:], r"\b[NU]I?P[.:]?\s*(\d{3}\s?-?\s?\d{2}\s?-?\s?\d{2}\s?-?\s?\d{3})\b")),
        "data": receipt_date(lines, latest),
        "godzina": receipt_time(lines, end),
        "nr_wydruku": vote_regex(head[shop:], r"wydr\.?\s*(\d+)"),
    }

    items: list[Item] = []
    expect_discount = False
    region = lines[start + 1:end]
    pending: ReceiptLine | None = None          # unparsed text line above (name printed on its own line)
    i = 0
    while i < len(region):
        line = region[i]
        i += 1
        if is_discount_label(line):
            expect_discount = True
            pending = None
            continue
        if not expect_discount and find_line([line], DEPOSIT_RE) is not None and find_line([line], NOT_DEPOSIT_RE) is None:
            item = parse_deposit(line)
            if item is not None:
                pending = None
                items.append(item)
                continue
        item = parse_discount(line) if expect_discount else parse_item(line)
        if item is None and not expect_discount and i < len(region) and has_qty_price(line):
            # "NAME  24,44*7,51" with the total on the next line (long fuel names, e.g. ORLEN)
            joined = join_lines(line, region[i])
            item = parse_item(joined)
            if item is not None and not item.consistent:
                # "24 44x7.51" read as quantity 44 (decimal dot of the quantity lost): the fuel pattern is better
                item = parse_fuel_item(line, region[i]) or item
            if item is not None:
                i += 1
        if item is None and not expect_discount:
            item = parse_fuel_line(line)
        if item is None and not expect_discount and i < len(region):
            item = parse_fuel_item(line, region[i])
            if item is not None:
                i += 1
        if item is None and not expect_discount:
            item = parse_discount(line) if find_line([line], r"-\s?\d") is not None else None
        if item is None and not expect_discount:
            item = parse_named_discount(line)
        if item is None and not expect_discount:
            item = parse_partial_item(line)
        if item is not None and item.kind == "rabat" and any(NAMED_DISCOUNT_RE.search(n) for n in item.raw_names):
            # "OBNIŻKA -2.93B": the label is not a product name and must not vote on the product's name
            item.name_candidates, item.raw_names = [], []
        expect_discount = False
        if item is None:
            if re.search(r"\d,\d\d", line.text):
                print(f"[UWAGA] Nie rozpoznano wiersza: {line.text}")
            pending = line if re.search(r"[A-Za-zĄ-Żą-ż]{3}", line.text) else None
            continue
        if item.kind == "pozycja" and pending is not None and not has_word(consensus(item.name_candidates)):
            # The name was printed on the line above the quantity and price; what is left of the name on the
            # quantity line is noise ("Naa 1* 4,50 4,50A" under "NAPOJ GAZOWANY ZERO PEPSI MAX", DEALZ)
            item.name_candidates = [clean_name(t) for t in pending.readings.values() if t.strip()]
            item.raw_names = [t for t in pending.readings.values() if t.strip()]
        pending = None
        items.append(item)
    footer = lines[end:]
    if not any(it.kind == "kaucja" for it in items):
        items += footer_deposits(footer, lines[:start])
    choose_names(items)
    same_product_prices(items)
    deposits = [it for it in items if it.kind == "kaucja"]
    deposit = sum((it.total for it in deposits), Decimal("0"))
    all_items, items = items, [it for it in items if it.kind != "kaucja"]

    # Sales per VAT group ("Sprzed. opod. PTU A 104,89"): votes of all readings for every group letter
    group_votes: dict[str, Counter] = {}
    seen_letters: set[str] = set()              # group letters also from lines whose amount was not read
    for line in footer:
        letters_read = []
        for text in line.readings.values():
            # "Sprzed. opod. PTU A 104,89" (Carrefour) or "Sprzedaż opodatkowana B 180,61" (ORLEN)
            match = re.search(r"[ou]pod\S*(?:\s+k?owana)?\s+(?:P\S{1,3}\s+)?(\S)(?:\s|:|$)", text, re.IGNORECASE)
            if match and vat_votes(match.group(1)):
                letters_read.append(vat_votes(match.group(1)))
        if letters_read:
            seen_letters.add(majority(letters_read))
        if letters_read and amounts_in(line):
            group_votes.setdefault(majority(letters_read), Counter(amounts_in(line)))
    if len(group_votes) == 1 or (not group_votes and len(seen_letters) == 1):
        # Only one VAT group on the receipt: a line whose VAT letter was not read belongs to it
        # (ORLEN: "Sprzedaż opodatkowana B: 180 61" with the decimal dot lost, the letter is still read)
        only = next(iter(group_votes or seen_letters))
        for item in items:
            item.vat = item.vat or only
    letters = sorted({it.vat for it in items if it.vat} | set(group_votes))

    # Printed total: "SUMA PLN" (large font, often misread; without the deposit), the payment minus the
    # deposit ("DO ZAPŁATY" includes it, e.g. "OPAKOWANIA ZWROTNE SUMA 2,00") and the sum of the sales per VAT group
    total_votes: Counter = Counter()
    # "SUMA PLN" in large print, also read as "SUHĄ PL 111,38" or "9UHA PLN" (Rossmann)
    suma = find_line(footer, r"S[UV]\S{1,2}:?\s*P\S?N\b|[UV]MA[\W_]*P[LŁ]N\b|^\W?[S$59][UV][A-ZĄ-Ż]{1,3}\s+P[LŁ]N?\s+\d")
    if suma is not None:
        total_votes.update(amounts_in(footer[suma]))
    # Payment line: the first matching line with an amount ("ROZLICZENIE PŁATNOŚCI" above it has none)
    paid = next((i for i, line in enumerate(footer) if amounts_in(line)
                 and find_line([line], r"P.atno|KARTA|GOT[OÓ]WKA|ZAP.ATY|VISA|MASTERCARD") is not None), None)
    if paid is not None:
        # A total can not be zero or negative (a misread deposit sign would give e.g. 0,74 - 40,00).
        # A card payment is exactly the total and printed in the small font, which is read better than
        # the large "SUMA PLN" (Rossmann: 5,39 read as 3,39), so it gets more votes; cash can include change
        card = find_line([footer[paid]], r"KARTA|VISA|MASTERCARD|DEBIT|MAESTRO") is not None
        for v in amounts_in(footer[paid]):
            if v - deposit > 0:
                total_votes[v - deposit] += CARD_PAYMENT_VOTE if card else 1
    add_tax_votes(footer, items, group_votes, total_votes)
    if letters and all(group_votes.get(g) for g in letters):
        total_votes[sum((group_votes[g].most_common(1)[0][0] for g in letters), Decimal("0"))] += 2

    printed_total, group_sums, changes = choose_targets(items, letters, group_votes, total_votes)
    for item, value, reason in changes:
        apply_changes([(item, value)], reason)
    changed = len(changes)
    checks: dict[str, str] = {}
    for letter in letters:
        group_sum = sum((it.total for it in items if it.vat == letter), Decimal("0"))
        printed = group_sums.get(letter)
        checks[f"sprzedaz_{letter}_z_pozycji"] = fmt(group_sum)
        checks[f"sprzedaz_{letter}_wydrukowana"] = fmt(printed)
        checks[f"sprzedaz_{letter}_zgodna"] = ("brak odczytu" if printed is None else
                                               "tak" if printed == group_sum else "nie")
    items_sum = sum((it.total for it in items), Decimal("0"))

    if deposits:
        checks["kaucja"] = fmt(deposit)       # not counted in the sum of the receipt
    checks = {
        "suma_wydrukowana": fmt(printed_total),
        "suma_pozycji": fmt(items_sum),
        "suma_zgodna": "tak" if printed_total == items_sum else "nie",
        "poprawione_wiersze": str(changed),
        **checks,
    }
    tax = find_line(footer, r"Podatek\s*PTU|SUMA\s*PTU")
    if tax is not None and amounts_in(footer[tax]):
        checks["podatek_ptu"] = fmt(majority(amounts_in(footer[tax])))
    return Receipt(all_items, header, checks)


def write_csv(receipt: Receipt, output_dir: Path) -> tuple[Path, Path]:
    """Writes receipt.csv (lines) and receipt_summary.csv (header and checks)."""
    output_dir.mkdir(parents=True, exist_ok=True)
    items_path = output_dir / "receipt.csv"
    with items_path.open("w", newline="", encoding=CSV_ENCODING) as f:
        writer = csv.writer(f, delimiter=CSV_DELIMITER)
        writer.writerow(["lp", "typ", "nazwa", "ilosc", "cena_jedn", "wartosc", "ptu", "dotyczy_lp", "zgodnosc_odczytow", "uwagi",
                         "kategoria"])
        numbers: dict[int, int] = {}
        for idx, item in enumerate(receipt.items):
            numbers[idx] = len(numbers) + 1
            writer.writerow([
                numbers[idx], item.kind, item.name, fmt_qty(item.qty), fmt(item.price),
                "" if item.unread else fmt(item.total),
                item.vat, numbers.get(item.target, "") if item.target is not None else "",
                f"{round(100 * item.agreement)}%", "; ".join(item.notes),
                "",                               # category: chosen by the user on the web page (webapp.py)
            ])
    summary_path = output_dir / "receipt_summary.csv"
    with summary_path.open("w", newline="", encoding=CSV_ENCODING) as f:
        writer = csv.writer(f, delimiter=CSV_DELIMITER)
        writer.writerow(["pole", "wartosc"])
        for key, value in {**receipt.header, **receipt.checks}.items():
            writer.writerow([key, value])
    return items_path, summary_path


def load_image(path: Path) -> np.ndarray | None:
    """Loads the receipt image as grayscale, enlarging it when it is too small for tesseract."""
    gray = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
    if gray is None:
        return None
    if gray.shape[1] < MIN_IMAGE_WIDTH_PX:
        scale = MIN_IMAGE_WIDTH_PX / gray.shape[1]
        gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    return gray


def estimate_skew(gray: np.ndarray) -> float:
    """Angle [°] by which the image must be rotated so that the text lines are horizontal.

    A slanted receipt (paper fed at a small angle) puts the right end of a line at the height of the
    next line, e.g. "1 x5,39 5,39A" next to "PARAGON FISKALNY" instead of next to the product name.
    The angle with the sharpest row profile of ink (largest variance of the row sums) is chosen.
    """
    scale = min(1.0, DESKEW_WORK_WIDTH_PX / gray.shape[1])
    small = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    ink = (small < LAYOUT_INK_LEVEL).astype(np.float32)
    h, w = ink.shape
    best_angle, best_score = 0.0, -1.0
    for angle in np.arange(-DESKEW_MAX_DEG, DESKEW_MAX_DEG + 1e-9, DESKEW_STEP_DEG):
        matrix = cv2.getRotationMatrix2D((w / 2, h / 2), float(angle), 1.0)
        rotated = cv2.warpAffine(ink, matrix, (w, h), flags=cv2.INTER_NEAREST, borderValue=0)
        score = float(np.var(rotated.sum(axis=1)))
        if score > best_score:
            best_angle, best_score = float(angle), score
    return best_angle


def rotate_image(gray: np.ndarray, angle: float) -> np.ndarray:
    """Rotates the image about its centre, keeping its size and filling the corners with white."""
    h, w = gray.shape
    matrix = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
    return cv2.warpAffine(gray, matrix, (w, h), flags=cv2.INTER_CUBIC, borderValue=255)


def ocr_receipt(input_path: Path, output_dir: Path | None = None, save_text: bool = False) -> Path | None:
    """OCR of one receipt image (or a session folder); returns the path of receipt.csv or None."""
    if input_path.is_dir():
        session = input_path
        image_path = input_path / STITCHED_SUBDIR / CLEAN_IMAGE_NAME
        if not image_path.exists():
            image_path = input_path / CLEAN_IMAGE_NAME
        default_output = session / OUTPUT_SUBDIR
    else:
        image_path = input_path
        default_output = input_path.parent / OUTPUT_SUBDIR
    output_dir = output_dir or default_output

    if not tesseract_available():
        print(f"[UWAGA] Brak programu {TESSERACT_CMD} lub modelu języka '{TESSERACT_LANG}' "
              "(sudo apt install tesseract-ocr tesseract-ocr-pol).")
        return None
    gray = load_image(image_path)
    if gray is None:
        print(f"[UWAGA] Nie można wczytać obrazu: {image_path}")
        return None
    gray_path = image_path.with_name(GRAY_IMAGE_NAME)
    gray_photo = load_image(gray_path) if gray_path != image_path and gray_path.exists() else None
    if gray_photo is not None and gray_photo.shape != gray.shape:
        gray_photo = None                     # not the same stitching result, line positions would not match

    angle = estimate_skew(gray)
    if abs(angle) >= DESKEW_MIN_DEG:
        print(f"[INFO] Paragon jest przekrzywiony o {angle:.1f}°, obraz zostaje wyprostowany.")
        gray = rotate_image(gray, angle)
        gray_photo = rotate_image(gray_photo, angle) if gray_photo is not None else None

    raw_text: dict[str, str] = {}
    lines = read_lines(gray, gray_photo, raw_text)
    receipt = parse_receipt(lines, latest_receipt_date(image_path), load_learned_shops(input_path))
    items_path, summary_path = write_csv(receipt, output_dir)
    with (output_dir / "receipt_ocr.txt").open("w", encoding="utf-8") as f:
        for name, text in raw_text.items():
            if save_text or name == OCR_VARIANTS[0]:
                f.write(f"===== {name} =====\n{text}\n\n")

    products = [it for it in receipt.items if it.kind == "pozycja"]
    discounts = [it for it in receipt.items if it.kind == "rabat"]
    if receipt.checks.get("kaucja"):
        print(f"[INFO] Kaucja {receipt.checks['kaucja']} (nie jest wliczana do sumy).")
    print(f"[INFO] Odczytano {len(products)} pozycji i {len(discounts)} rabatów, "
          f"suma pozycji {receipt.checks['suma_pozycji']}, na paragonie {receipt.checks['suma_wydrukowana'] or '?'}.")
    if receipt.checks["suma_zgodna"] != "tak":
        print("[UWAGA] Suma pozycji nie zgadza się z sumą na paragonie: sprawdź wiersze oznaczone w CSV.")
    for item in receipt.items:
        for note in item.notes:
            print(f"[UWAGA] {item.name}: {note}")
    print(f"[INFO] Zapisano {items_path} i {summary_path.name}.")
    return items_path


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description="OCR sklejonego paragonu i zapis pozycji do pliku CSV")
    parser.add_argument("input", type=Path,
                        help=f"folder sesji (z {STITCHED_SUBDIR}/{CLEAN_IMAGE_NAME}) albo plik obrazu paragonu")
    parser.add_argument("-o", "--output", type=Path, default=None,
                        help=f"folder wyjściowy (domyślnie <folder sesji>/{OUTPUT_SUBDIR})")
    parser.add_argument("--text", action="store_true", help="zapisz surowy tekst OCR wszystkich wariantów")
    args = parser.parse_args(argv)
    if not args.input.exists():
        print(f"[UWAGA] Nie ma takiego pliku ani folderu: {args.input}")
        return 1
    return 0 if ocr_receipt(args.input, args.output, args.text) else 1


if __name__ == "__main__":
    sys.exit(main())
