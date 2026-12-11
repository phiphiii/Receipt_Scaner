"""Stitching of the receipt frames of one scanning session into a single image.

The scanner takes many more photos than strictly needed: the receipt advances by a fixed number
of motor steps between photos (STEPS_PER_CHUNK in scanner.py), which is only about a quarter of
the frame height, so every line of the receipt is visible on 3-4 consecutive frames. Simply
putting all frames one under another would therefore repeat every line several times.

Steps:

1. Preparation of each raw frame (frame_NNNN.jpg): brightness equalization (preprocess.equalize_brightness) and a paper mask. The raw frames are
   used instead of the clean/ folder, because preprocess.py crops and deskews every frame
   separately, so the clean frames do not share a common geometry. The direction of movement
   is detected (FEED_DIRECTION) and the frames are rotated by 180° when the receipt moves up.
2. Registration (displacement estimation) of every pair of consecutive frames. The displacement
   is measured on the image itself and not on the step count, because the paper slips on the
   roller (measured shifts vary by +-10%). Text matching is avoided on purpose: the receipt
   contains genuinely repeated lines (e.g. four identical "C_MLEKO UHT WYDOJON" lines) and the line
   pitch is periodic, so a small template could match one line higher or lower. Instead a large 2D
   template (several lines including the price column, background print and paper edges) is
   matched, and the result is checked against the typical displacement of the whole session
   (median of the unambiguous pairs): a match that differs by about one line pitch from it is
   treated as an alias. The match is then refined to sub-pixel accuracy (ECC algorithm,
   cv2.findTransformECC, translation only).
3. All frames are placed on a common canvas. The canvas is rotated so that the feed direction is
   vertical (the camera is slightly rotated against the guide, about 1° on the test sessions).
4. The canvas is divided into text lines (cuts in the white gaps between lines) and every line
   into column blocks (cuts in white columns). For each block, every frame that fully covers it
   is a candidate, and the frame with the sharpest image of that block (highest gradient energy,
   reduced by glare) is chosen. Every canvas pixel is copied from exactly one frame, so nothing
   is duplicated, while lines that are repeated on the receipt itself stay repeated, because their
   position follows from the registration and not from their content.
5. Every frame is binarized separately in its own geometry with the functions of preprocess.py
   (binarize, remove_non_text), and the binary images are stitched with exactly the same block
   choices as the grayscale ones. Binarizing the long stitched image as a whole gave worse
   results: its global (Otsu) threshold was pulled down by the dark background at the receipt
   ends and the faint, slightly blurred product names on the left side disappeared.

Usage (Raspberry Pi or a regular computer):

    python3 stitch.py ~/receipt_scanner/captures/session_20261202_141124
    python3 stitch.py <session folder> --debug     # also a map of the chosen frames

Results are written to <session folder>/stitched/.

Requires: opencv-python (or opencv-python-headless) and numpy.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np

import preprocess

# --- Input ---
FRAME_GLOB = "frame_*.jpg"       # Frames saved by scanner.py
OUTPUT_SUBDIR = "stitched"       # Output folder created inside the session folder

# --- Registration (displacement between consecutive frames) ---
# The algorithm works on frames in which the receipt moves DOWN the image (new content enters at the
# top) and the text is upright. Frames saved by scanner.py on the RPi show the opposite (the receipt
# moves UP and the text is upside down), while an earlier session showed this orientation, so the
# direction is detected from the frames and, if needed, all frames are rotated by 180° first.
FEED_DIRECTION = "auto"          # "auto" (detected), "down" (frames used as saved) or "up" (frames rotated by 180°)
REG_DOWNSCALE = 2                # Image reduction for registration (speed); the result is refined anyway
REG_SIDE_MARGIN_PX = 160         # Columns cut off on both sides of the template; allows horizontal drift [px]
FIRST_PASS_MAX_SHIFT = 0.60      # Largest shift searched in the first, unguided pass [fraction of frame height]
MIN_SHIFT_PX = 40                # Smallest accepted shift: excludes static objects (dust on the acrylic) [px]
EXPECTED_SHIFT_PX = 345          # Typical shift per STEPS_PER_CHUNK = 1024 half-steps, used only when no pair
                                 # can be matched reliably (measured: 316-372 px, mean 345 px)
LINE_PITCH_PX = 125              # Distance between receipt text lines on the frame [px]; aliases of the match
                                 # appear at multiples of it (measured 123-127 px)
PRIOR_TOLERANCE_PX = 60          # Allowed deviation from the session median shift (about half a line pitch) [px]
MIN_MATCH_SCORE = 0.35           # Minimum normalized correlation of an accepted match
AMBIGUITY_MARGIN = 0.08          # A match is unambiguous if it beats the best match more than
                                 # LINE_PITCH_PX / 2 away by at least this much
SLIP_ACCEPT_MARGIN = 0.10        # A match outside the tolerance window is accepted (as real slip) only if it beats
                                 # the best match inside the window by at least this much
ECC_ITERATIONS = 60              # Sub-pixel refinement (ECC): maximum number of iterations
ECC_EPSILON = 1e-4               # Sub-pixel refinement (ECC): convergence threshold
ECC_MAX_CORRECTION_PX = 12       # Refinements that move the match further than this are rejected [px]

# --- Frame quality ---
FRAME_EDGE_MARGIN_PX = 12        # Pixels at the frame border that are never used [px]
PAPER_ERODE_PX = 9               # Erosion of the paper mask (dark paper edge is not used) [px]
GLARE_PENALTY = 4.0              # Sharpness score is multiplied by (1 - GLARE_PENALTY * glare share of the block)
INK_LEVEL = 170                  # Equalized pixels darker than this count as ink (0-255) when cutting lines/columns

# --- Division into lines and column blocks ---
GAP_INK_MAX = 0.003              # A canvas row/column is a gap when its ink share is below this
MIN_SEGMENT_PX = 30              # Shortest line segment; shorter ones are merged with the neighbour [px]
MAX_SEGMENT_PX = 320             # Longer segments (no gap found) are cut at the row with the least ink [px]
COLUMN_BLOCKS = 3                # Number of column blocks per line chosen independently (1 = whole lines)
COLUMN_CUT_SEARCH_PX = 220       # Search range around the nominal block border for a white column [px]
MIN_COVERAGE = 0.995             # A frame is a candidate for a block only if it covers this share of the block,
COVERAGE_SLACK = 0.02            # or, when no frame does, at most this much less than the best-covering frame

# --- Calibration (from the test receipt measured with a ruler) ---
PX_PER_MM = 30.9                 # Scale of the frames: approx. 30.9 px per 1 mm of paper (TO CALIBRATE when the
                                 # camera distance changes); used only for the reported receipt length.
                                 # Measured on session_20261202_141124: 5476 px between the lines "PARAGON FISKALNY"
                                 # and "SUMA PLN" = 177 mm on the ruler; stitched length 261 mm vs 262 mm measured


@dataclass
class Frame:
    """One prepared frame of the session."""

    name: str
    gray: np.ndarray                  # Raw grayscale frame (used for glare)
    flat: np.ndarray                  # Brightness-equalized frame, paper ~255, ink dark
    valid: np.ndarray                 # 255 where the pixel may be used (paper, not at the frame border)
    reg: np.ndarray                   # Downscaled float image for registration (ink bright, background mid-gray)
    binary: np.ndarray                # Black-and-white frame (black text on white), as in preprocess.py


@dataclass
class PairMatch:
    """Registration result of a pair of consecutive frames."""

    warp: np.ndarray                  # 3x3: point in the previous frame -> point in the next frame
    score: float
    note: str


def prepare_frame(path: Path) -> Frame | None:
    """Loads one frame and prepares the equalized image, the usable-area mask and the registration image."""
    image = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if image is None:
        return None
    gray = preprocess.to_gray(image)
    flat = preprocess.equalize_brightness(gray)

    blurred = cv2.GaussianBlur(gray, (0, 0), 3)
    paper = (blurred > preprocess.PAPER_BRIGHTNESS_MIN).astype(np.uint8) * 255
    # Close gaps left by large dark print (e.g. the bar code), then shrink away from the paper edge.
    paper = cv2.morphologyEx(paper, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (61, 61)))
    paper = cv2.erode(paper, cv2.getStructuringElement(cv2.MORPH_RECT, (PAPER_ERODE_PX, PAPER_ERODE_PX)))
    valid = paper.copy()
    m = FRAME_EDGE_MARGIN_PX
    valid[:m, :] = 0
    valid[-m:, :] = 0
    valid[:, :m] = 0
    valid[:, -m:] = 0

    # Registration image: ink bright, paper dark, background (no paper) mid-gray so that the
    # paper edge itself is a feature that moves together with the receipt.
    reg = (255.0 - flat.astype(np.float32))
    reg[paper == 0] = 128.0
    s = REG_DOWNSCALE
    reg = cv2.resize(reg, (gray.shape[1] // s, gray.shape[0] // s), interpolation=cv2.INTER_AREA)

    # Binarization in the frame geometry (same steps as preprocess.clean_receipt_image,
    # without cropping and deskewing, which are done for the whole canvas instead).
    ink = preprocess.binarize(flat, preprocess.improve_contrast(flat))
    ink = preprocess.remove_non_text(ink, flat)
    binary = cv2.bitwise_not(ink)
    return Frame(path.stem, gray, flat, valid, reg, binary)


def match_candidates(prev: np.ndarray, nxt: np.ndarray, dy_min: int, dy_max: int
                     ) -> list[tuple[float, int, int]]:
    """Searches for vertical shifts dy in [dy_min, dy_max] (registration scale) of prev in nxt.

    The template is the top part of the previous frame (all rows that stay visible for the largest
    searched shift), without REG_SIDE_MARGIN_PX columns on both sides, so that horizontal drift can
    be measured as well. Returns peaks (score, dy, dx) sorted by score, at least half a line pitch apart.
    """
    h, w = prev.shape
    m = REG_SIDE_MARGIN_PX // REG_DOWNSCALE
    dy_min = max(0, dy_min)
    dy_max = min(dy_max, h - 20)
    if dy_max <= dy_min:
        return []
    template = prev[:h - dy_max, m:w - m]
    search = nxt[dy_min:, :]
    result = cv2.matchTemplate(search, template, cv2.TM_CCOEFF_NORMED)  # rows: dy - dy_min, cols: dx + m
    best_per_row = result.max(axis=1)
    best_col = result.argmax(axis=1)

    peaks = []
    order = np.argsort(best_per_row)[::-1]
    min_distance = max(1, LINE_PITCH_PX // (2 * REG_DOWNSCALE))
    for row in order:
        if all(abs(int(row) - p[1]) >= min_distance for p in peaks):
            peaks.append((float(best_per_row[row]), int(row), int(best_col[row])))
        if len(peaks) >= 5:
            break
    return [(score, row + dy_min, col - m) for score, row, col in peaks]


def refine_ecc(prev: np.ndarray, nxt: np.ndarray, dx: float, dy: float) -> np.ndarray | None:
    """Refines a translation (registration scale) to sub-pixel accuracy with ECC.

    Only translation is estimated: tests with a rotation model gave small (0.1-0.6°) rotations of
    the same sign for every pair, caused by lens distortion rather than by paper movement, which
    added up to several degrees along the receipt. The constant tilt of the camera is handled once
    for the whole canvas instead (see build_canvas_transforms).

    Returns a 2x3 warp (point in prev -> point in nxt) or None when ECC fails or moves too far.
    """
    h, w = prev.shape
    warp = np.array([[1, 0, dx], [0, 1, dy]], dtype=np.float32)
    mask = np.zeros(prev.shape, np.uint8)
    top = 0
    bottom = int(h - max(dy, 0)) - 2
    if bottom - top < 40:
        return None
    mask[top:bottom, :] = 255
    criteria = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, ECC_ITERATIONS, ECC_EPSILON)
    try:
        _, warp = cv2.findTransformECC(prev, nxt, warp, cv2.MOTION_TRANSLATION, criteria, mask, 5)
    except cv2.error:
        return None
    limit = ECC_MAX_CORRECTION_PX / REG_DOWNSCALE
    if abs(warp[0, 2] - dx) > limit or abs(warp[1, 2] - dy) > limit:
        return None
    return warp


def to_full_scale(warp2x3: np.ndarray) -> np.ndarray:
    """Converts a registration-scale 2x3 warp to a full-resolution 3x3 matrix."""
    s = REG_DOWNSCALE
    scale = np.diag([s, s, 1.0])
    full = np.vstack([warp2x3.astype(np.float64), [0, 0, 1]])
    return scale @ full @ np.linalg.inv(scale)


def translation(dx: float, dy: float) -> np.ndarray:
    """3x3 translation matrix."""
    return np.array([[1, 0, dx], [0, 1, dy], [0, 0, 1]], dtype=np.float64)


def rotate_frame_180(frame: Frame) -> None:
    """Rotates all images of a prepared frame by 180° (in place)."""
    for name in ("gray", "flat", "valid", "reg", "binary"):
        setattr(frame, name, np.ascontiguousarray(getattr(frame, name)[::-1, ::-1]))


def detect_feed_up(frames: list[Frame]) -> bool:
    """True when the receipt moves UP the saved frames (they then have to be rotated by 180°).

    Each pair of consecutive frames is matched for both directions of movement; the direction
    with the higher total correlation wins.
    """
    h = frames[0].reg.shape[0]
    lo, hi = MIN_SHIFT_PX // REG_DOWNSCALE, int(h * FIRST_PASS_MAX_SHIFT)
    down = up = 0.0
    for prev, nxt in zip(frames, frames[1:]):
        d = match_candidates(prev.reg, nxt.reg, lo, hi)
        u = match_candidates(nxt.reg, prev.reg, lo, hi)
        down += d[0][0] if d else 0.0
        up += u[0][0] if u else 0.0
    return up > down


def register_frames(frames: list[Frame]) -> list[PairMatch]:
    """Registers every pair of consecutive frames (see the module docstring, step 2)."""
    s = REG_DOWNSCALE
    h = frames[0].reg.shape[0]
    first_max = int(h * FIRST_PASS_MAX_SHIFT)
    min_shift = MIN_SHIFT_PX // s

    # Pass 1: unguided search, only unambiguous results are used to find the typical shift.
    first = []
    for prev, nxt in zip(frames, frames[1:]):
        first.append(match_candidates(prev.reg, nxt.reg, min_shift, first_max))
    confident = [c[0] for c in first
                 if c and c[0][0] >= MIN_MATCH_SCORE and (len(c) < 2 or c[0][0] - c[1][0] >= AMBIGUITY_MARGIN)]
    if confident:
        prior_dy = float(np.median([c[1] for c in confident]))
        prior_dx = float(np.median([c[2] for c in confident]))
        print(f"[INFO] Typowe przesunięcie między klatkami: {prior_dy * s:.0f} px "
              f"(z {len(confident)} jednoznacznych par z {len(first)}).")
    else:
        prior_dy, prior_dx = EXPECTED_SHIFT_PX / s, 0.0
        print(f"[UWAGA] Brak jednoznacznych dopasowań, przyjęto przesunięcie {EXPECTED_SHIFT_PX} px.")

    # Pass 2: search inside the tolerance window around the typical shift (larger template, so
    # more lines take part in the comparison); a better match outside the window is accepted
    # only with a clear advantage (real slip of the paper on the roller).
    tol = PRIOR_TOLERANCE_PX // s
    matches = []
    for idx, (prev, nxt) in enumerate(zip(frames, frames[1:])):
        window = match_candidates(prev.reg, nxt.reg, int(prior_dy) - tol, int(prior_dy) + tol)
        best_global = first[idx][0] if first[idx] else None
        note = ""
        chosen = window[0] if window else None
        if best_global is not None and abs(best_global[1] - prior_dy) > tol:
            if chosen is None or best_global[0] - chosen[0] >= SLIP_ACCEPT_MARGIN:
                chosen = best_global
                note = "poza typowym zakresem (poślizg?)"
        if chosen is None or chosen[0] < MIN_MATCH_SCORE:
            warp = translation(prior_dx * s, prior_dy * s)
            matches.append(PairMatch(warp, chosen[0] if chosen else 0.0,
                                     "słabe dopasowanie, przyjęto typowe przesunięcie"))
            continue
        score, dy, dx = chosen
        refined = refine_ecc(prev.reg, nxt.reg, float(dx), float(dy))
        if refined is None:
            warp = translation(dx * s, dy * s)
            note = (note + ", " if note else "") + "bez dokładnego dopasowania"
        else:
            warp = to_full_scale(refined)
        matches.append(PairMatch(warp, score, note))
    return matches


def build_canvas_transforms(frames: list[Frame], matches: list[PairMatch]
                            ) -> tuple[list[np.ndarray], tuple[int, int], float]:
    """Computes, for each frame, the 3x3 map canvas point -> frame point, and the canvas size.

    The global coordinates are those of the first frame, rotated so that the feed direction is vertical.
    """
    chain = [np.eye(3)]
    for match in matches:
        chain.append(match.warp @ chain[-1])          # point in frame 1 -> point in frame k

    # Feed direction: the frame window moves against the content displacement.
    total = chain[-1] @ np.array([0.0, 0.0, 1.0])
    angle = float(np.arctan2(total[0], total[1])) if len(frames) > 1 else 0.0
    c, s = np.cos(angle), np.sin(angle)
    rot = np.array([[c, -s, 0], [s, c, 0], [0, 0, 1]], dtype=np.float64)

    h, w = frames[0].flat.shape
    corners = np.array([[0, 0, 1], [w, 0, 1], [0, h, 1], [w, h, 1]], dtype=np.float64).T
    points = []
    for m in chain:
        points.append(rot @ np.linalg.inv(m) @ corners)
    points = np.hstack(points)
    x_min, y_min = np.floor(points[0].min()), np.floor(points[1].min())
    x_max, y_max = np.ceil(points[0].max()), np.ceil(points[1].max())
    to_canvas = translation(-x_min, -y_min) @ rot
    size = (int(x_max - x_min), int(y_max - y_min))
    maps = [m @ np.linalg.inv(to_canvas) for m in chain]   # canvas point -> frame point
    return maps, size, float(np.degrees(angle))


@dataclass
class Strip:
    """A frame warped onto a horizontal band [y0, y1) of the canvas."""

    y0: int
    y1: int
    flat: np.ndarray
    valid: np.ndarray
    glare: np.ndarray
    binary: np.ndarray


def warp_strip(frame: Frame, canvas_to_frame: np.ndarray, canvas_size: tuple[int, int]) -> Strip:
    """Warps one frame onto the band of the canvas that it covers."""
    width, height = canvas_size
    h, w = frame.flat.shape
    corners = np.array([[0, 0, 1], [w, 0, 1], [0, h, 1], [w, h, 1]], dtype=np.float64).T
    ys = (np.linalg.inv(canvas_to_frame) @ corners)[1]
    y0 = max(0, int(np.floor(ys.min())))
    y1 = min(height, int(np.ceil(ys.max())))
    m = (canvas_to_frame @ translation(0, y0))[:2].astype(np.float32)
    size = (width, y1 - y0)
    flags = cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP
    flat = cv2.warpAffine(frame.flat, m, size, flags=flags, borderValue=255)
    valid = cv2.warpAffine(frame.valid, m, size, flags=cv2.INTER_NEAREST | cv2.WARP_INVERSE_MAP, borderValue=0)
    gray = cv2.warpAffine(frame.gray, m, size, flags=flags, borderValue=0)
    glare = (gray >= preprocess.GLARE_BRIGHTNESS_MIN).astype(np.uint8)
    binary = cv2.warpAffine(frame.binary, m, size, flags=flags, borderValue=255)
    binary = np.where(binary < 128, 0, 255).astype(np.uint8)
    return Strip(y0, y1, flat, valid, glare, binary)


def ink_profile(strips: list[Strip], height: int, width: int, axis_rows: bool,
                y_range: tuple[int, int] | None = None) -> np.ndarray:
    """Average share of ink per canvas row (axis_rows=True) or per column inside y_range."""
    total = np.zeros(height if axis_rows else width, np.float64)
    count = np.zeros_like(total)
    for strip in strips:
        if y_range is None:
            a, b = strip.y0, strip.y1
        else:
            a, b = max(strip.y0, y_range[0]), min(strip.y1, y_range[1])
            if b <= a:
                continue
        flat = strip.flat[a - strip.y0:b - strip.y0]
        valid = strip.valid[a - strip.y0:b - strip.y0] > 0
        ink = (flat < INK_LEVEL) & valid
        if axis_rows:
            n = valid.sum(axis=1)
            total[a:b] += ink.sum(axis=1) / np.maximum(n, 1)
            count[a:b] += n > 0
        else:
            n = valid.sum(axis=0)
            total += ink.sum(axis=0) / np.maximum(n, 1)
            count += n > 0
    return total / np.maximum(count, 1)


def gap_cuts(profile: np.ndarray, min_len: int, max_len: int) -> list[int]:
    """Cut positions in the middle of gap runs (profile <= GAP_INK_MAX); long runs without a gap
    are cut at the position with the least ink."""
    smooth = np.convolve(profile, np.ones(5) / 5, mode="same")
    is_gap = smooth <= GAP_INK_MAX
    cuts = [0]
    i, n = 0, len(profile)
    while i < n:
        if is_gap[i]:
            j = i
            while j < n and is_gap[j]:
                j += 1
            mid = (i + j) // 2
            if mid - cuts[-1] >= min_len:
                cuts.append(mid)
            i = j
        else:
            i += 1
    if n - cuts[-1] < min_len and len(cuts) > 1:
        cuts.pop()
    cuts.append(n)

    # Split segments that are too long (no white gap, e.g. dense print or the bar code).
    result = [cuts[0]]
    for a, b in zip(cuts, cuts[1:]):
        while b - a > max_len:
            lo, hi = a + min_len, a + max_len
            cut = lo + int(np.argmin(smooth[lo:hi]))
            result.append(cut)
            a = cut
        result.append(b)
    return result


def column_cuts(profile: np.ndarray, blocks: int) -> list[int]:
    """Block borders placed in the whitest column near the nominal positions."""
    width = len(profile)
    smooth = np.convolve(profile, np.ones(9) / 9, mode="same")
    cuts = [0]
    for k in range(1, blocks):
        nominal = k * width // blocks
        lo = max(cuts[-1] + 1, nominal - COLUMN_CUT_SEARCH_PX)
        hi = min(width - 1, nominal + COLUMN_CUT_SEARCH_PX)
        if hi <= lo:
            continue
        # Prefer the column with the least ink; among equal ones the one closest to the nominal position.
        window = smooth[lo:hi]
        best = np.flatnonzero(window <= window.min() + 1e-9)
        cuts.append(lo + int(best[np.argmin(np.abs(best + lo - nominal))]))
    cuts.append(width)
    return cuts


def sharpness(flat: np.ndarray, valid: np.ndarray) -> float:
    """Gradient energy (Tenengrad) of an equalized block over its usable pixels: higher = sharper print."""
    smooth = cv2.GaussianBlur(flat, (3, 3), 0)
    gx = cv2.Sobel(smooth, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(smooth, cv2.CV_32F, 0, 1, ksize=3)
    # Shrink the usable area so that the border between paper and background is not counted as an edge.
    inner = cv2.erode(valid, np.ones((5, 5), np.uint8)) > 0
    if not inner.any():
        return 0.0
    return float(np.mean((gx * gx + gy * gy)[inner]))


@dataclass
class Block:
    """Canvas block filled from a single frame."""

    y0: int
    y1: int
    x0: int
    x1: int
    frame: int = -1                                # Chosen (best) frame
    scores: dict[int, float] | None = None         # Sharpness score of every candidate frame
    order: list[int] = field(default_factory=list)  # Overlapping frames from the worst to the best


def plan_blocks(strips: list[Strip], canvas_size: tuple[int, int]) -> list[Block]:
    """Divides the canvas into line segments and column blocks."""
    width, height = canvas_size
    rows = ink_profile(strips, height, width, axis_rows=True)
    blocks = []
    cuts = gap_cuts(rows, MIN_SEGMENT_PX, MAX_SEGMENT_PX)
    for y0, y1 in zip(cuts, cuts[1:]):
        if COLUMN_BLOCKS > 1:
            cols = ink_profile(strips, height, width, axis_rows=False, y_range=(y0, y1))
            xcuts = column_cuts(cols, COLUMN_BLOCKS)
        else:
            xcuts = [0, width]
        for x0, x1 in zip(xcuts, xcuts[1:]):
            blocks.append(Block(y0, y1, x0, x1))
    return blocks


def choose_frames(blocks: list[Block], strips: list[Strip]) -> None:
    """For every block chooses the frame with the sharpest, glare-free view of it.

    Candidates are the frames that cover the block (almost) as completely as the best-covering
    frame; at the side edges of the canvas and at the receipt ends no frame covers a block fully,
    because of the horizontal drift and the paper edges. block.order lists all overlapping frames
    from the worst to the best, so that compose() can fill pixels that the best frame does not cover.
    """
    for block in blocks:
        area = (block.y1 - block.y0) * (block.x1 - block.x0)
        covers = {}
        for k, strip in enumerate(strips):
            a, b = max(block.y0, strip.y0), min(block.y1, strip.y1)
            if b <= a:
                continue
            valid = strip.valid[a - strip.y0:b - strip.y0, block.x0:block.x1]
            covers[k] = float(np.count_nonzero(valid)) / area
        block.scores = {}
        if not covers or max(covers.values()) == 0:
            block.order = []
            continue
        needed = min(MIN_COVERAGE, max(covers.values()) - COVERAGE_SLACK)
        for k, cover in covers.items():
            strip = strips[k]
            if cover < needed or strip.y0 > block.y0 or strip.y1 < block.y1:
                continue
            a, b = block.y0 - strip.y0, block.y1 - strip.y0
            flat = strip.flat[a:b, block.x0:block.x1]
            valid = strip.valid[a:b, block.x0:block.x1]
            glare = float(np.mean(strip.glare[a:b, block.x0:block.x1][valid > 0])) if valid.any() else 0.0
            block.scores[k] = sharpness(flat, valid) * max(0.0, 1.0 - GLARE_PENALTY * glare)
        # Worst to best: frames that are not candidates (smaller cover) first, then by sharpness.
        block.order = sorted(covers, key=lambda k: (k in block.scores, block.scores.get(k, covers[k])))
        block.frame = block.order[-1]


def compose(blocks: list[Block], strips: list[Strip], canvas_size: tuple[int, int]
            ) -> tuple[np.ndarray, np.ndarray]:
    """Copies every block from its chosen frame.

    Returns the grayscale canvas (pixels outside the paper stay black) and the black-and-white
    canvas (pixels outside the paper are white, as expected by OCR).
    """
    width, height = canvas_size
    canvas = np.zeros((height, width), np.uint8)
    binary = np.full((height, width), 255, np.uint8)
    for block in blocks:
        # The best frame is painted last; the others only fill pixels that it does not cover.
        for k in block.order:
            strip = strips[k]
            a, b = max(block.y0, strip.y0), min(block.y1, strip.y1)
            rows_src = slice(a - strip.y0, b - strip.y0)
            valid = strip.valid[rows_src, block.x0:block.x1] > 0
            canvas[a:b, block.x0:block.x1][valid] = strip.flat[rows_src, block.x0:block.x1][valid]
            binary[a:b, block.x0:block.x1][valid] = strip.binary[rows_src, block.x0:block.x1][valid]
    return canvas, binary


def paper_bounds(canvas: np.ndarray) -> tuple[slice, slice]:
    """Rows and columns of the canvas that contain paper (used to trim the empty border)."""
    rows = np.flatnonzero(canvas.max(axis=1) > 0)
    cols = np.flatnonzero(canvas.max(axis=0) > 0)
    if rows.size == 0 or cols.size == 0:
        return slice(None), slice(None)
    return slice(rows[0], rows[-1] + 1), slice(cols[0], cols[-1] + 1)


def receipt_length_px(canvas: np.ndarray) -> int:
    """Length of the paper along the feed direction (rows that contain mostly paper)."""
    rows = np.flatnonzero((canvas > 0).mean(axis=1) >= 0.5)
    return int(rows[-1] - rows[0] + 1) if rows.size else 0


def debug_map(canvas: np.ndarray, blocks: list[Block], frames: list[Frame]) -> np.ndarray:
    """Color overlay showing which frame every block was taken from."""
    view = cv2.cvtColor(canvas, cv2.COLOR_GRAY2BGR)
    overlay = view.copy()
    rng = np.random.default_rng(7)
    colors = [tuple(int(v) for v in rng.integers(60, 255, 3)) for _ in frames]
    for block in blocks:
        if block.frame < 0:
            continue
        cv2.rectangle(overlay, (block.x0, block.y0), (block.x1 - 1, block.y1 - 1), colors[block.frame], -1)
    view = cv2.addWeighted(overlay, 0.25, view, 0.75, 0)
    for block in blocks:
        if block.frame < 0:
            continue
        cv2.rectangle(view, (block.x0, block.y0), (block.x1 - 1, block.y1 - 1), (0, 0, 255), 1)
        label = frames[block.frame].name.replace("frame_", "")
        cv2.putText(view, label, (block.x0 + 4, block.y0 + min(26, block.y1 - block.y0 - 2)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 255), 2)
    return view


def stitch_session(session_dir: Path, output_dir: Path | None = None, with_debug: bool = False) -> Path | None:
    """Stitches all frames of a session folder; returns the path of the cleaned result."""
    paths = sorted(session_dir.glob(FRAME_GLOB))
    frames = []
    for path in paths:
        frame = prepare_frame(path)
        if frame is None:
            print(f"[UWAGA] Nie można wczytać {path.name}")
            continue
        if np.mean(frame.valid > 0) < preprocess.PAPER_MIN_AREA_FRACTION / 2:
            print(f"[INFO] {path.name}: pominięto (brak paragonu w kadrze)")
            continue
        frames.append(frame)
    if len(frames) < 1:
        print(f"[UWAGA] Brak klatek z paragonem w {session_dir}")
        return None
    # Orientation: the receipt must move down the frames and the text must be upright
    feed_up = FEED_DIRECTION == "up" or (FEED_DIRECTION == "auto" and len(frames) > 1 and detect_feed_up(frames))
    if feed_up:
        for frame in frames:
            rotate_frame_180(frame)
        print("[INFO] Paragon przesuwa się w górę kadru: klatki obrócono o 180°.")
    else:
        print("[INFO] Paragon przesuwa się w dół kadru: klatki bez obrotu.")

    output_dir = output_dir or session_dir / OUTPUT_SUBDIR
    output_dir.mkdir(parents=True, exist_ok=True)

    # 1-2. Registration of consecutive frames
    matches = register_frames(frames)
    for (prev, nxt), match in zip(zip(frames, frames[1:]), matches):
        dx, dy = match.warp[0, 2], match.warp[1, 2]
        rot = np.degrees(np.arctan2(match.warp[1, 0], match.warp[0, 0]))
        note = f"  [UWAGA] {match.note}" if match.note else ""
        print(f"[INFO] {prev.name} -> {nxt.name}: przesunięcie {dy:6.1f} px "
              f"(w poziomie {dx:+5.1f} px, obrót {rot:+.2f}°), zgodność {match.score:.2f}{note}")

    weak = sum(1 for m in matches if m.score < MIN_MATCH_SCORE)
    if weak > len(matches) // 3:
        print(f"[UWAGA] {weak} z {len(matches)} par klatek dopasowano słabo: sklejony obraz może być błędny "
              "(sprawdź ostrość, odblaski i to, czy paragon przesuwał się równo).")

    # 3. Common canvas
    maps, canvas_size, angle = build_canvas_transforms(frames, matches)
    print(f"[INFO] Kierunek przesuwu odchylony od pionu kadru o {angle:+.2f}°, płótno {canvas_size[0]}x{canvas_size[1]} px.")
    strips = [warp_strip(f, m, canvas_size) for f, m in zip(frames, maps)]
    for frame in frames:
        frame.gray = frame.flat = frame.valid = frame.reg = frame.binary = None  # free memory (Raspberry Pi)

    # 4. Lines, column blocks and the sharpest frame for each block
    blocks = plan_blocks(strips, canvas_size)
    choose_frames(blocks, strips)
    canvas, binary = compose(blocks, strips, canvas_size)
    used = sorted({b.frame for b in blocks if b.frame >= 0})
    print(f"[INFO] {len(blocks)} fragmentów z {len(used)} klatek "
          f"({', '.join(frames[k].name.replace('frame_', '') for k in used)}).")

    if with_debug:
        cv2.imwrite(str(output_dir / "receipt_map.jpg"), debug_map(canvas, blocks, frames),
                    [cv2.IMWRITE_JPEG_QUALITY, 85])
    del strips

    # 5. Results: grayscale (for viewing / OCR engines that prefer gray) and black-and-white
    rows, cols = paper_bounds(canvas)
    canvas, binary = canvas[rows, cols], binary[rows, cols]
    gray_path = output_dir / "receipt_gray.png"
    clean_path = output_dir / "receipt_clean.png"
    cv2.imwrite(str(gray_path), canvas)
    cv2.imwrite(str(clean_path), binary)
    length = receipt_length_px(canvas)
    print(f"[INFO] Zapisano {gray_path.name} i {clean_path.name} w {output_dir} "
          f"({canvas.shape[1]}x{canvas.shape[0]} px, długość paragonu ok. {length / PX_PER_MM / 10:.1f} cm).")
    return clean_path


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description="Sklejanie zdjęć paragonu z jednej sesji skanowania")
    parser.add_argument("session", type=Path, help="folder sesji (session_RRRRMMDD_GGMMSS) ze zdjęciami frame_NNNN.jpg")
    parser.add_argument("-o", "--output", type=Path, default=None,
                        help=f"folder wyjściowy (domyślnie <folder sesji>/{OUTPUT_SUBDIR})")
    parser.add_argument("--debug", action="store_true", help="zapisz też mapę, z której klatki pochodzi każdy fragment")
    args = parser.parse_args(argv)
    if not args.session.is_dir():
        print(f"[UWAGA] To nie jest folder sesji: {args.session}")
        return 1
    return 0 if stitch_session(args.session, args.output, args.debug) else 1


if __name__ == "__main__":
    sys.exit(main())
