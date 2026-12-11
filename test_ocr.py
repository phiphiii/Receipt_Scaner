"""Accuracy and timing test of ocr.py on receipts that were already scanned.

A receipt takes part in the test when it has a reference ("wzorzec"): its values checked by a person
and saved on the web page with the "Paragon sprawdzony" checkbox (webapp.py copies ocr/receipt.csv
to ocr/wzorzec.csv and ocr/receipt_summary.csv to ocr/wzorzec_summary.csv). Values that the person
could not read on the paper receipt are left empty in the reference and are not checked.

For every receipt the stitched image (stitched/receipt_clean.png) is read again with the current
ocr.py into a temporary folder (receipt.csv of the session is not changed), and the result is
compared with the reference:

    - header: shop, date, time and the printed total,
    - lines: every reference line is paired with the most similar OCR line (same amount and/or
      similar name); counted are correct amounts, quantities and unit prices, the similarity of the
      names (0-100%) and missing and extra lines,
    - check sum: whether the sum of the OCR lines equals the reference total.

The summary is printed for all receipts and, when some are marked as faded on the page
(<session>/czytelnosc.txt: czytelny / lekko_wyblakly / wyblakly), separately for every group, because
faded thermal print is read much worse and would hide changes on readable receipts.

The OCR time of every receipt is measured, and when the session has czasy.csv (saved by scanner.py),
the scanning and stitching times are reported as well.

Usage (Raspberry Pi or a computer with a copy of the captures folder):

    python3 test_ocr.py                               # all receipts with a reference in ~/receipt_scanner/captures
    python3 test_ocr.py <captures folder or sessions> # other folder or chosen sessions
    python3 test_ocr.py --wszystkie                   # also receipts without a reference (only times and check sums)
    python3 test_ocr.py --szczegoly                   # list every wrong value
    python3 test_ocr.py -o raport.csv                 # save the report (default: <captures>/test_ocr_raport.csv)

Run it when the scanner is idle: OCR uses all CPU cores, and two runs at once slow each other down.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import io
import re
import sys
import tempfile
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from pathlib import Path

# --- Configuration ---
BASE_CAPTURE_DIR = Path.home() / "receipt_scanner" / "captures"  # Same folder as scanner.py and webapp.py
SESSION_PATTERN = re.compile(r"^session_\d{8}_\d{6}$")
OCR_SUBDIR = "ocr"
STITCHED_SUBDIR = "stitched"
CLEAN_IMAGE_NAME = "receipt_clean.png"
ITEMS_CSV = "receipt.csv"
SUMMARY_CSV = "receipt_summary.csv"
REFERENCE_ITEMS_CSV = "wzorzec.csv"           # Reference lines checked by a person (webapp.py)
REFERENCE_SUMMARY_CSV = "wzorzec_summary.csv"  # Reference header and sums (webapp.py)
TIMINGS_FILE = "czasy.csv"                     # Stage durations saved by scanner.py
READABILITY_FILE = "czytelnosc.txt"            # Print readability chosen on the page (webapp.py)
READABILITY = {"czytelny": "czytelne", "lekko_wyblakly": "lekko wyblakłe", "wyblakly": "wyblakłe"}  # key -> group name
REPORT_NAME = "test_ocr_raport.csv"            # Default report file inside the captures folder
CSV_DELIMITER = ";"
CSV_ENCODING = "utf-8-sig"
MIN_PAIR_SCORE = 0.5                           # Minimal pairing score of a reference line and an OCR line (0-2)
NAME_OK_SIMILARITY = 0.9                       # Name similarity counted as a correct name [0-1]


# --- Reading files ---
def read_rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open(newline="", encoding=CSV_ENCODING) as f:
        return list(csv.DictReader(f, delimiter=CSV_DELIMITER))


def read_pairs(path: Path) -> dict[str, str]:
    """Reads a two-column CSV (pole;wartosc or etap;sekundy) into a dict."""
    if not path.exists():
        return {}
    with path.open(newline="", encoding=CSV_ENCODING) as f:
        rows = list(csv.reader(f, delimiter=CSV_DELIMITER))
    return {row[0]: (row[1] if len(row) > 1 else "") for row in rows[1:] if row}


def amount(text: str | None) -> Decimal | None:
    """'16,39' / '-2,01' / '1' -> Decimal; None for an empty or invalid value."""
    text = (text or "").strip().replace(" ", "").replace(",", ".")
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def seconds(text: str | None) -> float | None:
    value = amount(text)
    return float(value) if value is not None else None


def similarity(a: str, b: str) -> float:
    """Similarity of two names, ignoring case and repeated spaces (0-1)."""
    a, b = " ".join(a.upper().split()), " ".join(b.upper().split())
    if not a and not b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


# --- Comparison ---
@dataclass
class Result:
    session: str
    has_reference: bool
    readability: str = "czytelny"                             # Key of READABILITY
    ocr_seconds: float = 0.0
    scan_seconds: float | None = None
    stitch_seconds: float | None = None
    header_ok: dict[str, bool] = field(default_factory=dict)   # field -> correct (only fields filled in the reference)
    lines_ref: int = 0
    lines_ocr: int = 0
    lines_missing: int = 0
    lines_extra: int = 0
    amounts_ok: int = 0
    amounts_checked: int = 0
    qty_ok: int = 0
    qty_checked: int = 0
    price_ok: int = 0
    price_checked: int = 0
    names_ok: int = 0
    name_similarity: float = 0.0                              # Mean over the reference lines [0-1]
    sum_ok: bool | None = None                                # Sum of OCR lines equals the reference total
    ocr_failed: bool = False
    errors: list[str] = field(default_factory=list)          # Wrong values, for --szczegoly

    @property
    def checked(self) -> int:
        return len(self.header_ok) + self.amounts_checked + self.qty_checked + self.price_checked + self.lines_ref

    @property
    def correct(self) -> int:
        return (sum(self.header_ok.values()) + self.amounts_ok + self.qty_ok + self.price_ok + self.names_ok)

    @property
    def score(self) -> float | None:
        """Share of correct values among all checked values [0-1]."""
        return self.correct / self.checked if self.checked else None


def pair_lines(ref: list[dict[str, str]], ocr: list[dict[str, str]]) -> list[tuple[dict, dict | None]]:
    """Pairs every reference line with the most similar unused OCR line (amount + name similarity)."""
    used: set[int] = set()
    pairs = []
    for r in ref:
        best, best_score = None, MIN_PAIR_SCORE
        for i, o in enumerate(ocr):
            if i in used or o.get("typ", "") != r.get("typ", ""):
                continue
            score = similarity(r.get("nazwa", ""), o.get("nazwa", ""))
            ref_value = amount(r.get("wartosc"))
            if ref_value is not None and ref_value == amount(o.get("wartosc")):
                score += 1
            if score > best_score:
                best, best_score = i, score
        if best is not None:
            used.add(best)
        pairs.append((r, ocr[best] if best is not None else None))
    return pairs


def compare(result: Result, ref_items: list[dict], ref_summary: dict, items: list[dict], summary: dict) -> None:
    # Header: only fields filled in the reference are checked
    for key in ("sklep", "data", "godzina"):
        expected = ref_summary.get(key, "").strip()
        if expected:
            got = summary.get(key, "").strip()
            ok = similarity(expected, got) >= NAME_OK_SIMILARITY if key == "sklep" else expected == got
            result.header_ok[key] = ok
            if not ok:
                result.errors.append(f"{key}: jest „{got}”, powinno być „{expected}”")
    expected_total = amount(ref_summary.get("suma_wydrukowana"))
    if expected_total is not None:
        got_total = amount(summary.get("suma_wydrukowana"))
        result.header_ok["suma"] = got_total == expected_total
        if got_total != expected_total:
            result.errors.append(f"suma z paragonu: jest {summary.get('suma_wydrukowana') or '—'}, "
                                 f"powinno być {ref_summary.get('suma_wydrukowana')}")
        lines_total = sum((amount(it.get("wartosc")) or Decimal(0) for it in items), Decimal(0))
        result.sum_ok = lines_total == expected_total

    # Lines
    result.lines_ref, result.lines_ocr = len(ref_items), len(items)
    pairs = pair_lines(ref_items, items)
    similarities = []
    for ref, got in pairs:
        label = f"poz. {ref.get('lp', '?')} „{ref.get('nazwa', '')}”"
        if got is None:
            result.lines_missing += 1
            similarities.append(0.0)
            result.errors.append(f"{label}: brak w odczycie")
            for key, attr in (("wartosc", "amounts"), ("ilosc", "qty"), ("cena_jedn", "price")):
                if amount(ref.get(key)) is not None:
                    setattr(result, f"{attr}_checked", getattr(result, f"{attr}_checked") + 1)
            continue
        sim = similarity(ref.get("nazwa", ""), got.get("nazwa", ""))
        similarities.append(sim)
        if sim >= NAME_OK_SIMILARITY:
            result.names_ok += 1
        elif ref.get("nazwa", "").strip():
            result.errors.append(f"{label}: nazwa „{got.get('nazwa', '')}” ({sim:.0%})")
        for key, attr, title in (("wartosc", "amounts", "wartość"), ("ilosc", "qty", "ilość"),
                                 ("cena_jedn", "price", "cena")):
            expected = amount(ref.get(key))
            if expected is None:
                continue                  # not readable on the paper receipt: not checked
            setattr(result, f"{attr}_checked", getattr(result, f"{attr}_checked") + 1)
            if amount(got.get(key)) == expected:
                setattr(result, f"{attr}_ok", getattr(result, f"{attr}_ok") + 1)
            else:
                result.errors.append(f"{label}: {title} {got.get(key) or '—'}, powinno być {ref.get(key)}")
    result.lines_extra = len(items) - (len(pairs) - result.lines_missing)
    result.name_similarity = sum(similarities) / len(similarities) if similarities else 0.0


def read_readability(session: Path) -> str:
    try:
        value = (session / READABILITY_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return "czytelny"
    return value if value in READABILITY else "czytelny"


def test_session(session: Path, ocr_receipt, verbose: bool) -> Result:
    ocr_dir = session / OCR_SUBDIR
    result = Result(session.name, (ocr_dir / REFERENCE_ITEMS_CSV).exists(), read_readability(session))
    timings = read_pairs(session / TIMINGS_FILE)
    result.scan_seconds, result.stitch_seconds = seconds(timings.get("skanowanie")), seconds(timings.get("sklejanie"))

    with tempfile.TemporaryDirectory() as tmp:
        log = io.StringIO()
        start = time.monotonic()
        with contextlib.redirect_stdout(sys.stdout if verbose else log):
            try:
                items_path = ocr_receipt(session, output_dir=Path(tmp))
            except Exception as exc:      # one broken receipt must not stop the whole test
                print(f"[UWAGA] Błąd OCR: {exc}")
                items_path = None
        result.ocr_seconds = time.monotonic() - start
        if items_path is None:
            result.ocr_failed = True
            result.errors.append("OCR nie zwrócił wyniku: " + " ".join(log.getvalue().split())[-200:])
            return result
        items, summary = read_rows(Path(tmp) / ITEMS_CSV), read_pairs(Path(tmp) / SUMMARY_CSV)

    if result.has_reference:
        compare(result, read_rows(ocr_dir / REFERENCE_ITEMS_CSV), read_pairs(ocr_dir / REFERENCE_SUMMARY_CSV),
                items, summary)
    else:
        result.lines_ocr = len(items)
        result.sum_ok = {"tak": True, "nie": False}.get(summary.get("suma_zgodna", ""))
    return result


# --- Report ---
def pct(ok: int, total: int) -> str:
    return f"{ok}/{total} ({100 * ok / total:.0f}%)" if total else "—"


def fmt_s(value: float | None) -> str:
    return f"{value:.1f}".replace(".", ",") if value is not None else ""


def mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def print_report(results: list[Result], details: bool) -> None:
    for r in results:
        if r.ocr_failed:
            line = "BŁĄD OCR"
        elif r.has_reference:
            header = " ".join(f"{k}:{'ok' if v else 'ŹLE'}" for k, v in r.header_ok.items())
            line = (f"wynik {r.score:.0%} | {header} | kwoty {pct(r.amounts_ok, r.amounts_checked)}, "
                    f"nazwy {r.name_similarity:.0%}, brak {r.lines_missing}, nadmiar {r.lines_extra}"
                    if r.score is not None else "pusty wzorzec")
        else:
            line = f"bez wzorca | pozycji {r.lines_ocr}, suma zgodna: {'tak' if r.sum_ok else 'nie' if r.sum_ok is False else '?'}"
        times = f"OCR {fmt_s(r.ocr_seconds)} s"
        if r.scan_seconds is not None:
            times += f", skan {fmt_s(r.scan_seconds)} s"
        if r.stitch_seconds is not None:
            times += f", sklejanie {fmt_s(r.stitch_seconds)} s"
        faded = f" [{READABILITY[r.readability]}]" if r.readability != "czytelny" else ""
        print(f"{r.session}{faded}: {line} | {times}")
        if details:
            for error in r.errors:
                print(f"    - {error}")

    ref = [r for r in results if r.has_reference and not r.ocr_failed and r.score is not None]
    print()
    print(f"[INFO] Paragonów: {len(results)}, z wzorcem: {len(ref)}.")
    print_summary(ref, "wszystkie")
    groups = [(READABILITY[key], [r for r in ref if r.readability == key]) for key in READABILITY]
    if sum(1 for _, group in groups if group) > 1:   # faded receipts are reported separately
        for title, group in groups:
            print_summary(group, title)
    print()
    for title, values in (("OCR", [r.ocr_seconds for r in results if not r.ocr_failed]),
                          ("skanowanie", [r.scan_seconds for r in results if r.scan_seconds is not None]),
                          ("sklejanie", [r.stitch_seconds for r in results if r.stitch_seconds is not None])):
        if values:
            print(f"[INFO] Czas {title}: średnio {fmt_s(mean(values))} s, "
                  f"min {fmt_s(min(values))} s, maks {fmt_s(max(values))} s ({len(values)} paragonów)")


def print_summary(ref: list[Result], title: str) -> None:
    """Accuracy over a group of receipts with a reference (all, readable, slightly faded, faded)."""
    if not ref:
        return
    total_checked = sum(r.checked for r in ref)
    total_ok = sum(r.correct for r in ref)
    print()
    print(f"[INFO] Paragony {title} ({len(ref)}): poprawne wartości {pct(total_ok, total_checked)}")
    for name, ok, checked in (
        ("kwoty pozycji", sum(r.amounts_ok for r in ref), sum(r.amounts_checked for r in ref)),
        ("ilości", sum(r.qty_ok for r in ref), sum(r.qty_checked for r in ref)),
        ("ceny jednostkowe", sum(r.price_ok for r in ref), sum(r.price_checked for r in ref)),
        ("nazwy (≥90% podobieństwa)", sum(r.names_ok for r in ref), sum(r.lines_ref for r in ref)),
    ):
        print(f"[INFO]   {name}: {pct(ok, checked)}")
    for key, name in (("sklep", "sklep"), ("data", "data"), ("godzina", "godzina"), ("suma", "suma z paragonu")):
        values = [r.header_ok[key] for r in ref if key in r.header_ok]
        print(f"[INFO]   {name}: {pct(sum(values), len(values))}")
    sums = [r.sum_ok for r in ref if r.sum_ok is not None]
    print(f"[INFO]   suma pozycji = suma ze wzorca: {pct(sum(sums), len(sums))}")
    print(f"[INFO]   paragony bez żadnego błędu: {pct(sum(1 for r in ref if r.correct == r.checked), len(ref))}")


def save_report(results: list[Result], path: Path) -> None:
    header = ["sesja", "wzorzec", "druk", "wynik_pct", "sklep", "data", "godzina", "suma", "suma_pozycji_zgodna",
              "pozycje_wzorzec", "pozycje_ocr", "brakujace", "nadmiarowe", "kwoty_ok", "kwoty_spr", "ilosci_ok",
              "ilosci_spr", "ceny_ok", "ceny_spr", "nazwy_ok", "nazwy_podobienstwo_pct", "czas_ocr_s",
              "czas_skanowania_s", "czas_sklejania_s", "bledy"]
    yes_no = {True: "tak", False: "nie", None: ""}
    with path.open("w", newline="", encoding=CSV_ENCODING) as f:
        writer = csv.writer(f, delimiter=CSV_DELIMITER)
        writer.writerow(header)
        for r in results:
            writer.writerow([
                r.session, yes_no[r.has_reference], READABILITY[r.readability],
                fmt_s(100 * r.score) if r.score is not None else "",
                *(yes_no[r.header_ok.get(k)] for k in ("sklep", "data", "godzina", "suma")),
                yes_no[r.sum_ok], r.lines_ref, r.lines_ocr, r.lines_missing, r.lines_extra,
                r.amounts_ok, r.amounts_checked, r.qty_ok, r.qty_checked, r.price_ok, r.price_checked,
                r.names_ok, fmt_s(100 * r.name_similarity) if r.has_reference else "",
                fmt_s(r.ocr_seconds), fmt_s(r.scan_seconds), fmt_s(r.stitch_seconds),
                " | ".join(r.errors),
            ])


def find_sessions(paths: list[Path]) -> list[Path]:
    """Session folders given directly or found inside the given folders (the trash is skipped)."""
    sessions = []
    for path in paths:
        if SESSION_PATTERN.match(path.name) and path.is_dir():
            sessions.append(path)
        elif path.is_dir():
            sessions += sorted(p for p in path.iterdir() if p.is_dir() and SESSION_PATTERN.match(p.name))
    return sessions


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Test poprawności i czasu OCR na zeskanowanych paragonach")
    parser.add_argument("paths", nargs="*", type=Path, default=[BASE_CAPTURE_DIR],
                        help="folder captures albo foldery sesji (domyślnie ~/receipt_scanner/captures)")
    parser.add_argument("--wszystkie", action="store_true",
                        help="testuj też paragony bez wzorca (tylko czasy i zgodność sum)")
    parser.add_argument("--szczegoly", action="store_true", help="wypisz każdą błędną wartość")
    parser.add_argument("-v", "--verbose", action="store_true", help="pokaż komunikaty ocr.py")
    parser.add_argument("-o", "--output", type=Path, help=f"plik raportu CSV (domyślnie <captures>/{REPORT_NAME})")
    args = parser.parse_args(argv)

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        from ocr import ocr_receipt, tesseract_available
    except ImportError as exc:
        print(f"[UWAGA] Nie można zaimportować ocr.py ({exc}).")
        return 1
    if not tesseract_available():
        print("[UWAGA] Brak Tesseracta z modelem pol (sudo apt install tesseract-ocr tesseract-ocr-pol).")
        return 1

    sessions = [s for s in find_sessions(args.paths) if (s / STITCHED_SUBDIR / CLEAN_IMAGE_NAME).exists()]
    if not args.wszystkie:
        sessions = [s for s in sessions if (s / OCR_SUBDIR / REFERENCE_ITEMS_CSV).exists()]
    if not sessions:
        print("[UWAGA] Brak paragonów do testu. Zaznacz „Paragon sprawdzony” na stronie paragonu "
              "(po poprawieniu wartości) albo uruchom z --wszystkie.")
        return 1

    print(f"[INFO] Test OCR na {len(sessions)} paragonach (każdy trwa kilkadziesiąt sekund)...")
    results = []
    for i, session in enumerate(sessions, 1):
        print(f"[INFO] {i}/{len(sessions)} {session.name}...", flush=True)
        results.append(test_session(session, ocr_receipt, args.verbose))
    print()
    print_report(results, args.szczegoly)

    first = args.paths[0]
    if args.output is not None:
        output = args.output
    elif first.is_dir() and not SESSION_PATTERN.match(first.name):
        output = first / REPORT_NAME
    else:
        output = Path.cwd() / REPORT_NAME
    try:
        save_report(results, output)
        print(f"[INFO] Zapisano raport {output}")
    except OSError as exc:
        print(f"[UWAGA] Nie zapisano raportu: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
