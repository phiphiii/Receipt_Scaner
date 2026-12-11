"""Receipt photo cleaning (pre-processing before OCR).

Implements the preparation steps described in the thesis (chapter 2, sections
"Akwizycja i podstawowe przetwarzanie obrazu" and "Optyczne rozpoznawanie znaków (OCR)"):

1. Paper segmentation and cropping: the dark background behind the acrylic window
   (motor, wires, housing) is detected and cut off; frames without paper are skipped.
2. Brightness equalization: uneven LED lighting is removed by dividing the image by an
   estimate of the paper background.
3. Glare detection: saturated areas (reflections from thermal paper) are measured and
   reported, because text hidden under glare cannot be recovered.
4. Contrast improvement (CLAHE).
5. Alignment: small skew of the receipt is estimated from the text lines and corrected.
6. Binarization: text becomes black on a white background; faint print showing through
   from the back side of the receipt falls above the threshold and disappears.
7. Rejection of non-matching shapes: specks of dust/noise and large blobs that are not
   characters (background remnants at the borders) are removed, as well as blurred blobs
   with weak edges, i.e. darker print showing through from the back side.

The module does not depend on RPi.GPIO or picamera2, so it can be run both on the
Raspberry Pi and on a regular computer, e.g. on a session folder copied from the scanner:

    python3 preprocess.py ~/receipt_scanner/captures/session_20261125_175704
    python3 preprocess.py frame_0005.jpg --debug

Requires: opencv-python (or opencv-python-headless) and numpy.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np

# --- Paper segmentation ---
PAPER_BRIGHTNESS_MIN = 100       # Minimum brightness of a paper pixel, 0-255 scale; with the fixed exposure in
                                 # scanner.py the paper is ~140-200 and the background behind it ~5-30 (TO CALIBRATE)
SEGMENT_DOWNSCALE = 4            # Image reduction factor used for segmentation (speeds up computation)
PAPER_ROW_MIN_FRACTION = 0.5     # A row/column belongs to the paper if at least this fraction of it is paper
PAPER_MIN_AREA_FRACTION = 0.25   # Frames with less paper than this fraction of the image are skipped (empty frame)
CROP_MARGIN_PX = 8               # Extra pixels cut off inside the paper edge (removes the dark paper border) [px]

# --- Brightness equalization ---
BACKGROUND_KERNEL_PX = 41        # Size of the closing kernel that erases text to estimate paper brightness [px];
                                 # must be clearly larger than the stroke width of the characters

# --- Glare ---
GLARE_BRIGHTNESS_MIN = 250       # Pixels at least this bright (0-255) are treated as saturated glare
GLARE_WARN_FRACTION = 0.02       # Glare share of the paper area above which a warning is printed

# --- Contrast ---
CLAHE_CLIP_LIMIT = 2.0           # CLAHE contrast limit (higher = stronger local contrast)
CLAHE_TILE_GRID = (8, 8)         # Number of CLAHE tiles (columns, rows)

# --- Alignment (deskew) ---
DESKEW_MAX_ANGLE = 5.0           # Largest skew that is searched for and corrected [degrees]
DESKEW_ANGLE_STEP = 0.25         # Search step of the skew angle [degrees]

# --- Binarization ---
INK_RATIO_MIN = 0.55             # Bounds of the global ink threshold, as a fraction of the paper brightness after
INK_RATIO_MAX = 0.90             # equalization; the threshold itself is chosen by Otsu's method within these bounds.
                                 # Show-through from the back side is lighter than real print and stays above it (TO CALIBRATE)
ADAPTIVE_BLOCK_PX = 51           # Neighbourhood size of the adaptive threshold (odd number) [px]
ADAPTIVE_OFFSET = 8              # Offset of the adaptive threshold (higher = fewer pixels marked as ink)

# --- Noise / shape filtering ---
MIN_COMPONENT_AREA_PX = 12       # Ink blobs smaller than this are treated as dust/noise [px^2]
MAX_COMPONENT_HEIGHT_FRACTION = 0.6  # Blobs taller than this fraction of the image are not characters
BORDER_BLOB_MIN_AREA_PX = 2000   # Large blobs touching the crop border are background remnants [px^2]
SHOW_THROUGH_MAX_EDGE = 80       # Blobs whose strongest edge (Sobel magnitude on the equalized image) is below this
                                 # value are treated as print showing through from the back side: seen through the
                                 # paper it is blurred, while the real print has sharp edges (TO CALIBRATE; 0 = off)

OUTPUT_SUBDIR = "clean"          # Name of the output folder created inside the session folder
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff"}


@dataclass
class CleanResult:
    """Result of cleaning a single receipt photo."""

    binary: np.ndarray | None             # Final black-and-white image (None if the frame was skipped)
    gray: np.ndarray | None = None        # Cropped, equalized and deskewed grayscale image (OCR engines can use it too)
    skipped_reason: str | None = None     # Why the frame was skipped
    crop_box: tuple[int, int, int, int] | None = None  # (x0, y0, x1, y1) of the paper area in the input image
    skew_deg: float = 0.0                 # Applied rotation [degrees]
    glare_fraction: float = 0.0           # Share of saturated pixels inside the paper area
    debug: dict[str, np.ndarray] = field(default_factory=dict)


def to_gray(image: np.ndarray) -> np.ndarray:
    """Converts a BGR/RGB or grayscale image to 8-bit grayscale."""
    if image.ndim == 2:
        return image
    # Channel order does not matter much for receipts (white paper, black print),
    # so BGR conversion is used for both BGR (OpenCV) and RGB (picamera2) arrays.
    return cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)


def find_paper_box(gray: np.ndarray) -> tuple[tuple[int, int, int, int] | None, np.ndarray]:
    """Finds the bounding box of the receipt paper.

    Returns the box (x0, y0, x1, y1) in full-resolution coordinates, or None when
    there is too little paper in the frame, and the full-resolution paper mask.
    """
    h, w = gray.shape
    small = cv2.resize(gray, (w // SEGMENT_DOWNSCALE, h // SEGMENT_DOWNSCALE), interpolation=cv2.INTER_AREA)
    small = cv2.GaussianBlur(small, (5, 5), 0)
    paper = (small > PAPER_BRIGHTNESS_MIN).astype(np.uint8)

    # Close gaps left by the dark print so that the paper becomes one solid region.
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (15, 15))
    paper = cv2.morphologyEx(paper, cv2.MORPH_CLOSE, kernel)

    # Keep only the largest bright region (stray reflections elsewhere are ignored).
    count, labels, stats, _ = cv2.connectedComponentsWithStats(paper, connectivity=8)
    if count <= 1:
        return None, np.zeros_like(gray)
    largest = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
    paper = (labels == largest).astype(np.uint8)

    if paper.mean() < PAPER_MIN_AREA_FRACTION:
        return None, cv2.resize(paper * 255, (w, h), interpolation=cv2.INTER_NEAREST)

    # The receipt is a rectangle moving vertically, so the crop is limited to rows and
    # columns that are mostly paper (the background visible above/below the receipt edge is cut off).
    rows = np.flatnonzero(paper.mean(axis=1) >= PAPER_ROW_MIN_FRACTION)
    if rows.size == 0:
        return None, cv2.resize(paper * 255, (w, h), interpolation=cv2.INTER_NEAREST)
    # Columns are measured only within the paper rows; otherwise a receipt that covers
    # less than half of the frame height (first/last frame) would give no columns at all.
    cols = np.flatnonzero(paper[rows[0]:rows[-1] + 1].mean(axis=0) >= PAPER_ROW_MIN_FRACTION)
    if cols.size == 0:
        return None, cv2.resize(paper * 255, (w, h), interpolation=cv2.INTER_NEAREST)

    s = SEGMENT_DOWNSCALE
    x0 = min(cols[0] * s + CROP_MARGIN_PX, w - 1) if cols[0] > 0 else 0
    x1 = max((cols[-1] + 1) * s - CROP_MARGIN_PX, x0 + 1) if cols[-1] < paper.shape[1] - 1 else w
    y0 = min(rows[0] * s + CROP_MARGIN_PX, h - 1) if rows[0] > 0 else 0
    y1 = max((rows[-1] + 1) * s - CROP_MARGIN_PX, y0 + 1) if rows[-1] < paper.shape[0] - 1 else h
    mask = cv2.resize(paper * 255, (w, h), interpolation=cv2.INTER_NEAREST)
    return (int(x0), int(y0), int(x1), int(y1)), mask


def equalize_brightness(gray: np.ndarray) -> np.ndarray:
    """Removes uneven lighting by dividing the image by the estimated paper brightness."""
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (BACKGROUND_KERNEL_PX, BACKGROUND_KERNEL_PX))
    # Closing (dilate, then erode) replaces dark characters with the surrounding paper brightness.
    background = cv2.morphologyEx(gray, cv2.MORPH_CLOSE, kernel)
    background = cv2.GaussianBlur(background, (0, 0), BACKGROUND_KERNEL_PX / 2)
    background = np.maximum(background, 1)
    # Paper becomes ~255 everywhere; ink keeps its contrast relative to the local paper.
    flat = cv2.divide(gray, background, scale=255)
    return flat


def glare_fraction(gray: np.ndarray) -> float:
    """Returns the share of saturated (glare) pixels in the image."""
    return float(np.mean(gray >= GLARE_BRIGHTNESS_MIN))


def improve_contrast(gray: np.ndarray) -> np.ndarray:
    """Improves local contrast with CLAHE."""
    clahe = cv2.createCLAHE(clipLimit=CLAHE_CLIP_LIMIT, tileGridSize=CLAHE_TILE_GRID)
    return clahe.apply(gray)


def estimate_skew(ink: np.ndarray) -> float:
    """Estimates the text skew angle [degrees] using horizontal projection profiles.

    For each candidate angle the ink mask is rotated and the row sums are computed;
    when text lines are horizontal the profile has the sharpest peaks (largest variance).
    """
    # Guard: a very small (or empty) mask would give a zero target size and crash cv2.resize
    if ink.shape[0] < 4 or ink.shape[1] < 4:
        return 0.0
    small = cv2.resize(ink, (ink.shape[1] // 2, ink.shape[0] // 2), interpolation=cv2.INTER_AREA)
    if small.size == 0 or small.max() == 0:
        return 0.0
    h, w = small.shape
    center = (w / 2, h / 2)
    best_angle, best_score = 0.0, -1.0
    for angle in np.arange(-DESKEW_MAX_ANGLE, DESKEW_MAX_ANGLE + 1e-9, DESKEW_ANGLE_STEP):
        rot = cv2.getRotationMatrix2D(center, float(angle), 1.0)
        rotated = cv2.warpAffine(small, rot, (w, h), flags=cv2.INTER_NEAREST, borderValue=0)
        score = float(np.var(rotated.sum(axis=1, dtype=np.float64)))
        if score > best_score:
            best_angle, best_score = float(angle), score
    return best_angle


def rotate(image: np.ndarray, angle: float, border_value: int) -> np.ndarray:
    """Rotates the image around its centre by the given angle [degrees]."""
    if abs(angle) < 1e-6:
        return image
    h, w = image.shape[:2]
    rot = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
    return cv2.warpAffine(image, rot, (w, h), flags=cv2.INTER_LINEAR, borderValue=border_value)


def binarize(flat: np.ndarray, contrasted: np.ndarray) -> np.ndarray:
    """Returns an ink mask (255 = ink).

    A pixel is ink only if both conditions hold: it is clearly darker than the paper after
    brightness equalization (removes lighting gradients and the faintest show-through) and it is darker
    than its neighbourhood (adaptive threshold keeps thin strokes sharp).
    """
    otsu, _ = cv2.threshold(flat, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    threshold = float(np.clip(otsu, 255 * INK_RATIO_MIN, 255 * INK_RATIO_MAX))
    global_ink = flat < threshold
    adaptive_ink = cv2.adaptiveThreshold(
        contrasted, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV,
        ADAPTIVE_BLOCK_PX, ADAPTIVE_OFFSET,
    ) > 0
    return ((global_ink & adaptive_ink) * 255).astype(np.uint8)


def edge_strength(flat: np.ndarray, labels: np.ndarray, count: int) -> np.ndarray:
    """Returns, for every connected component, the strongest edge (gradient magnitude) at its border.

    Print showing through from the back side of the receipt is blurred by the paper,
    so its edges are much weaker than the edges of the real thermal print.
    """
    smooth = cv2.GaussianBlur(flat, (3, 3), 0)
    gx = cv2.Sobel(smooth, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(smooth, cv2.CV_32F, 0, 1, ksize=3)
    magnitude = cv2.magnitude(gx, gy)
    # Grow every label by one pixel, so that the edge pixels just outside the blob are included.
    grown = cv2.dilate(labels.astype(np.float32), np.ones((3, 3), np.uint8)).astype(np.int32)
    strongest = np.zeros(count, dtype=np.float32)
    np.maximum.at(strongest, grown.ravel(), magnitude.ravel())
    return strongest


def remove_non_text(ink: np.ndarray, flat: np.ndarray | None = None) -> np.ndarray:
    """Removes connected components that do not look like printed characters.

    When the equalized grayscale image is given, blurred blobs (show-through from
    the back side of the receipt) are removed as well.
    """
    h, w = ink.shape
    count, labels, stats, _ = cv2.connectedComponentsWithStats(ink, connectivity=8)
    edges = None
    if flat is not None and SHOW_THROUGH_MAX_EDGE > 0:
        edges = edge_strength(flat, labels, count)
    keep = np.zeros(count, dtype=bool)
    for i in range(1, count):
        x, y, cw, ch, area = stats[i]
        if area < MIN_COMPONENT_AREA_PX:
            continue                                  # dust, sensor noise
        if ch > MAX_COMPONENT_HEIGHT_FRACTION * h:
            continue                                  # vertical guide edge, shadow stripe
        touches_border = x == 0 or y == 0 or x + cw >= w or y + ch >= h
        if touches_border and area >= BORDER_BLOB_MIN_AREA_PX:
            continue                                  # remnant of the dark background
        if edges is not None and edges[i] < SHOW_THROUGH_MAX_EDGE:
            continue                                  # blurred print from the back side
        keep[i] = True
    return (keep[labels] * 255).astype(np.uint8)


def clean_receipt_image(image: np.ndarray, with_debug: bool = False) -> CleanResult:
    """Runs the full cleaning pipeline on one receipt photo (BGR/RGB or grayscale array)."""
    gray = to_gray(image)
    debug: dict[str, np.ndarray] = {}

    # 1. Segmentation and cropping
    box, paper_mask = find_paper_box(gray)
    if with_debug:
        debug["1_paper_mask"] = paper_mask
    if box is None:
        return CleanResult(binary=None, skipped_reason="brak paragonu w kadrze", debug=debug)
    x0, y0, x1, y1 = box
    crop = gray[y0:y1, x0:x1]

    # 3. Glare is measured on the original brightness (before equalization saturates the paper)
    glare = glare_fraction(crop)

    # 2. Brightness equalization
    flat = equalize_brightness(crop)
    # 4. Contrast improvement
    contrasted = improve_contrast(flat)
    if with_debug:
        debug["2_crop"] = crop
        debug["3_equalized"] = flat
        debug["4_contrast"] = contrasted

    # 6. Binarization (first pass, used for skew estimation)
    ink = binarize(flat, contrasted)

    # 5. Alignment: rotate the grayscale images and binarize again, so that
    #    thin strokes are not damaged by rotating an already binary image.
    skew = estimate_skew(ink)
    if abs(skew) >= DESKEW_ANGLE_STEP:
        flat = rotate(flat, skew, 255)
        contrasted = rotate(contrasted, skew, 255)
        ink = binarize(flat, contrasted)

    # 7. Rejection of non-matching shapes
    ink = remove_non_text(ink, flat)
    binary = cv2.bitwise_not(ink)                     # black text on white background for OCR
    if with_debug:
        debug["5_ink_raw"] = cv2.bitwise_not(binarize(flat, contrasted))
        debug["6_binary"] = binary

    return CleanResult(
        binary=binary, gray=contrasted, crop_box=box, skew_deg=skew,
        glare_fraction=glare, debug=debug,
    )


def list_images(path: Path) -> list[Path]:
    """Returns input images: a single file or all images in a folder (sorted by name)."""
    if path.is_file():
        return [path]
    return sorted(p for p in path.iterdir() if p.suffix.lower() in IMAGE_EXTENSIONS and p.is_file())


def process_path(input_path: Path, output_dir: Path | None, with_debug: bool) -> int:
    """Cleans every image found under input_path and writes PNG results; returns the number written."""
    images = list_images(input_path)
    if not images:
        print(f"[UWAGA] Nie znaleziono zdjęć w {input_path}")
        return 0
    if output_dir is None:
        base = input_path if input_path.is_dir() else input_path.parent
        output_dir = base / OUTPUT_SUBDIR
    output_dir.mkdir(parents=True, exist_ok=True)

    written = 0
    for img_path in images:
        image = cv2.imread(str(img_path), cv2.IMREAD_COLOR)
        if image is None:
            print(f"[UWAGA] Nie można wczytać {img_path.name}")
            continue
        result = clean_receipt_image(image, with_debug=with_debug)

        if with_debug:
            for name, dbg in result.debug.items():
                cv2.imwrite(str(output_dir / f"{img_path.stem}_{name}.png"), dbg)

        if result.binary is None:
            print(f"[INFO] {img_path.name}: pominięto ({result.skipped_reason})")
            continue

        cv2.imwrite(str(output_dir / f"{img_path.stem}.png"), result.binary)
        written += 1
        glare_note = ""
        if result.glare_fraction > GLARE_WARN_FRACTION:
            glare_note = f", [UWAGA] prześwietlenie lub odblaski na {result.glare_fraction:.1%} powierzchni papieru"
        print(f"[INFO] {img_path.name}: kadr {result.crop_box}, obrót {result.skew_deg:+.2f}°{glare_note}")

    print(f"[INFO] Zapisano {written} z {len(images)} zdjęć w {output_dir}")
    return written


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description="Oczyszczanie zdjęć paragonów przed OCR")
    parser.add_argument("input", type=Path, help="zdjęcie lub folder sesji (np. session_RRRRMMDD_GGMMSS)")
    parser.add_argument("-o", "--output", type=Path, default=None,
                        help=f"folder wyjściowy (domyślnie <folder sesji>/{OUTPUT_SUBDIR})")
    parser.add_argument("--debug", action="store_true", help="zapisuj też obrazy pośrednie każdego etapu")
    args = parser.parse_args(argv)

    if not args.input.exists():
        print(f"[UWAGA] Ścieżka nie istnieje: {args.input}")
        return 1
    process_path(args.input, args.output, args.debug)
    return 0


if __name__ == "__main__":
    sys.exit(main())
