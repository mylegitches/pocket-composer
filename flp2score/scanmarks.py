"""Repeat signs on scanned pages: segno, coda, "To Coda", "D.S. al Coda", "D.C.", "Fine".

The note reader (homr) skips them, so a scanned chart would play straight through. We read the words with
the OCR the part finder already uses, find the segno and coda signs by their shape, work out which bar of
which staff each one belongs to, and write them into the page's OMR measures as MusicXML directions.
jumps.py later turns those into MuseScore's real markers and jumps.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from difflib import SequenceMatcher
from pathlib import Path

import cv2
import numpy as np

# key -> what gets written into the MusicXML (jumps._key reads it back)
WORDS = {"tocoda": "To Coda", "fine": "Fine", "dsalcoda": "D.S. al Coda", "dsalfine": "D.S. al Fine",
         "ds": "D.S.", "dcalcoda": "D.C. al Coda", "dcalfine": "D.C. al Fine", "dc": "D.C."}
_CANON = {"DSALCODA": "dsalcoda", "DALSEGNOALCODA": "dsalcoda", "DSALFINE": "dsalfine", "DALSEGNOALFINE": "dsalfine",
          "DCALCODA": "dcalcoda", "DACAPOALCODA": "dcalcoda", "DCALFINE": "dcalfine", "DACAPOALFINE": "dcalfine",
          "DALSEGNO": "ds", "DACAPO": "dc", "TOCODA": "tocoda", "CODA": "coda", "FINE": "fine"}
INK = 140


def word_key(text: str) -> str | None:
    """What an OCR'd line means as a repeat sign. Tolerates the usual misreads (D.5. AL LoDA, C00A)."""
    raw = text.upper()
    if re.fullmatch(r"\W*D\s*\.\s*[S5$]\s*\.?\W*", raw):
        return "ds"
    if re.fullmatch(r"\W*D\s*\.\s*C\s*\.?\W*", raw):
        return "dc"
    t = re.sub(r"[^A-Z]", "", raw.translate(str.maketrans({"5": "S", "$": "S", "0": "O", "6": "S"})))
    if not 4 <= len(t) <= 16:
        return None
    best, score = None, 0.0
    for canon, key in _CANON.items():
        for cand in {t, t[1:], t[:-1]} if len(t) > len(canon) else {t}:  # a stray sign glued to an end
            r = SequenceMatcher(None, cand, canon).ratio()
            if r > score:
                best, score = key, r
    need = {"coda": 0.74 if len(t) <= 6 else 0.86, "fine": 0.8 if len(t) <= 6 else 0.86}.get(best, 0.74)
    return best if score >= need else None


# --- staves and bars -------------------------------------------------------------------------------

def _staff_boxes(staff_file: Path, shape: tuple[int, int]) -> list[tuple[float, float, float, float]]:
    h, w = shape
    boxes = []
    for line in staff_file.read_text().splitlines():
        parts = line.split()
        if len(parts) == 5:
            _, cx, cy, bw, bh = map(float, parts)
            boxes.append((cx * w - bw * w / 2, cy * h - bh * h / 2, cx * w + bw * w / 2, cy * h + bh * h / 2))
    return boxes


class Staff:
    """One staff on the page: its lines and bar lines, found in homr's (tilt-inflated) box.

    A scan is rarely quite straight, so the staff is straightened first (each column shifted up or down
    by the tilt); the bar lines are found in that straightened strip. x positions stay page positions."""

    def __init__(self, ink: np.ndarray, box: tuple[float, float, float, float]):
        H, W = ink.shape
        x1, y1, x2, y2 = box
        self.ok = False
        sp0 = (y2 - y1) / 4
        l, r = int(max(0, x1)), int(min(W, x2))
        if r - l < 50 or y2 - y1 < 20:
            return
        # The tilt: where the top staff line is in a few vertical strips across the staff.
        top0, bot0 = int(max(0, y1 - sp0)), int(min(H, y2 + sp0))
        pts = []
        for k in range(10):
            a, b = l + (r - l) * k // 10, l + (r - l) * (k + 1) // 10
            rows = np.where(ink[top0:bot0, a:b].mean(axis=1) > 0.5)[0]
            if len(rows):
                pts.append(((a + b) / 2, top0 + rows[0], top0 + rows[-1]))
        if len(pts) < 3:
            return
        xs = np.array([p[0] for p in pts])
        mids = np.array([(p[1] + p[2]) / 2 for p in pts])
        self.slope = float(np.median([(mids[j] - mids[i]) / (xs[j] - xs[i])
                                      for i in range(len(xs)) for j in range(i + 1, len(xs))]))
        if abs(self.slope) > 0.05:
            self.slope = 0.0
        self.xc = (l + r) / 2
        # Straightened strip: rows y0.. of the page, each column shifted by the tilt at that column.
        pad = int(4 * sp0 + abs(self.slope) * (r - l) / 2) + 2
        self.y0 = int(np.median(mids)) - int(2 * sp0) - pad
        h = int(4 * sp0) + 2 * pad
        strip = np.zeros((h, W), dtype=bool)
        for x in range(l, r):
            sy = self.y0 + int(round(self.slope * (x - self.xc)))
            a, b = max(0, sy), min(H, sy + h)
            if b > a:
                strip[a - sy:b - sy, x] = ink[a:b, x]
        mid = strip[:, l + (r - l) // 5: r - (r - l) // 5]
        rows = np.where(mid.mean(axis=1) > 0.35)[0]
        if len(rows) < 5:
            return
        self.top, self.bottom = int(rows[0]), int(rows[-1])  # in the strip
        self.sp = (self.bottom - self.top) / 4
        if self.sp < 4:
            return
        cols = np.where(strip[self.top:self.bottom + 1].mean(axis=0) > 0.12)[0]
        self.left, self.right = (int(cols[0]), int(cols[-1])) if len(cols) else (l, r)
        self.strip = strip
        self.bars = self._barlines(strip)
        self.ok = True

    def top_at(self, x: float) -> float:
        """Page y of the top line at page x."""
        return self.y0 + self.top + self.slope * (x - self.xc)

    def bottom_at(self, x: float) -> float:
        return self.y0 + self.bottom + self.slope * (x - self.xc)

    def _barlines(self, ink: np.ndarray) -> list[int]:
        sp, t, b = self.sp, self.top, self.bottom
        H, W = ink.shape
        band = ink[t:b + 1, self.left:self.right + 1]
        # A hand-drawn bar line leans a little: let each row's ink count within +-2 px.
        wide = cv2.dilate(band.astype(np.uint8), np.ones((1, 5), np.uint8))
        full = wide.mean(axis=0) >= 0.9

        def run(y: int, x: int) -> int:
            """Length of the ink run through (x, y), along the row."""
            row = ink[y]
            l = r = x
            while l > 0 and row[l - 1]:
                l -= 1
            while r < W - 1 and row[r + 1]:
                r += 1
            return r - l + 1 if row[x] else 0

        def x_at(y: int, x: int) -> int:  # the ink column nearest x on this row (lean)
            for d in (0, -1, 1, -2, 2):
                if 0 <= x + d < W and ink[y, x + d]:
                    return x + d
            return x

        def reach(x: int, y: int, step: int) -> int:
            """How far ink carries on straight up/down from (x, y)."""
            n = 0
            while 0 <= y < H and ink[y, max(0, x - 2):x + 3].any():
                n += 1
                y += step
            return n

        def tip(x: int, y: int, step: int) -> bool:
            """Does the line carry on past the staff into a note head or beam (a stem)? A bar line may
            overshoot a little, into nothing or a tie."""
            n = reach(x, y, step)
            if n <= 0.6 * sp:
                return False
            end = y + step * n
            y1, y2 = sorted((end - step * int(0.8 * sp), end + step * int(0.2 * sp)))
            win = ink[max(0, y1):max(0, y2), max(0, int(x - 1.5 * sp)):int(x + 1.5 * sp)].astype(float)
            if not win.size:
                return False
            c = int(1.5 * sp)
            win[:, max(0, c - 3):c + 4] = 0  # the line itself
            return win.mean() > 0.18

        out: list[int] = []
        for c in np.where(full)[0]:
            x = self.left + int(c)
            if out and x - out[-1] <= max(2, 0.9 * sp):
                continue  # same (thick or double) bar line
            if tip(x, t - 1, -1) or tip(x, b + 1, 1):
                continue  # a stem running on past the staff to its note or beam, not a bar line
            # No note head on it: in the spaces between the lines the stroke stays thin. A head shows on
            # several sampled rows; a tie or flag brushing the line on one. (A run longer than a few spaces
            # is a staff line the scan's tilt put on this row.)
            rows = [int(t + (k + f) * sp) for k in range(4) for f in (0.25, 0.4, 0.5, 0.6, 0.75)]
            rows += [int(t - 0.3 * sp), int(t - 0.5 * sp), int(b + 0.3 * sp), int(b + 0.5 * sp)]
            head = sum(1 for y in rows if 0.55 * sp < run(y, x_at(y, x)) < 3 * sp) >= 3
            if head:
                continue
            out.append(x)
        return [x for x in out if self.left + 2 * sp < x < self.right - 1.2 * sp]


# --- the signs themselves --------------------------------------------------------------------------

def _holes(comp: np.ndarray) -> list[tuple[float, float, float, tuple[int, int, int, int]]]:
    """(cx, cy, area, bounding box) of each enclosed hole in a component mask."""
    contours, hier = cv2.findContours(comp.astype(np.uint8), cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    out = []
    if hier is None:
        return out
    for c, h in zip(contours, hier[0]):
        if h[3] >= 0:  # has a parent: a hole
            a = cv2.contourArea(c)
            if a > 4:
                m = cv2.moments(c)
                if m["m00"]:
                    out.append((m["m10"] / m["m00"], m["m01"] / m["m00"], a, cv2.boundingRect(c)))
    return out


def _symbols(ink: np.ndarray, staves: list[Staff]) -> list[tuple[str, float, float]]:
    """Segno and coda signs outside the staves: (key, x, y) on the page."""
    mask = ink.copy()
    mask = mask.astype(np.uint8)
    for s in staves:  # blank the staves themselves so notes don't join the signs
        poly = np.array([[s.left, s.top_at(s.left) - 0.4 * s.sp], [s.right, s.top_at(s.right) - 0.4 * s.sp],
                         [s.right, s.bottom_at(s.right) + 0.4 * s.sp], [s.left, s.bottom_at(s.left) + 0.4 * s.sp]])
        cv2.fillPoly(mask, [poly.astype(np.int32)], 0)
    sp = float(np.median([s.sp for s in staves]))
    n, labels, stats, cents = cv2.connectedComponentsWithStats(mask, connectivity=8)
    small = [i for i in range(1, n) if 0.25 * sp <= stats[i, 2] <= 1.2 * sp and 0.25 * sp <= stats[i, 3] <= 1.2 * sp
             and stats[i, 4] >= 0.55 * stats[i, 2] * stats[i, 3]]  # filled dots
    found = []
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if not (1.6 * sp <= h <= 5.5 * sp and 1.0 * sp <= w <= 5.5 * sp):
            continue
        comp = labels[y:y + h, x:x + w] == i
        holes = _holes(comp)
        big = [hh for hh in holes if hh[2] > 0.02 * w * h]
        # Coda: a ring with a cross through it -> holes side by side (and often above/below too).
        if 0.6 <= w / h <= 1.6 and 3 <= len(big) <= 4:
            # 3-4 quarters of a ring: two side by side and two stacked
            side = any(abs(a[1] - b[1]) < 0.2 * h and abs(a[0] - b[0]) > 0.12 * w for a in big for b in big if a is not b)
            stack = any(abs(a[0] - b[0]) < 0.2 * w and abs(a[1] - b[1]) > 0.12 * h for a in big for b in big if a is not b)
            ring = sum(hh[2] for hh in big) / (w * h)
            hx1 = min(hh[3][0] for hh in big); hx2 = max(hh[3][0] + hh[3][2] for hh in big)
            hy1 = min(hh[3][1] for hh in big); hy2 = max(hh[3][1] + hh[3][3] for hh in big)
            arms = (h - (hy2 - hy1)) / h >= 0.3 or (w - (hx2 - hx1)) / w >= 0.3  # the cross sticks out of the ring
            if side and stack and arms and 0.1 <= ring <= 0.6:
                found.append(("coda", x + w / 2, y + h / 2))
                continue
        # Segno: a tall S stroke (the slash may close a loop or two) with a dot on each side of it.
        if 2.6 * sp <= h and 0.35 <= w / h <= 1.1 and len(big) <= 2 and area < 0.4 * w * h:
            dots = [j for j in small if y + 0.2 * h <= cents[j][1] <= y + 0.9 * h
                    and x - 0.3 * w <= cents[j][0] <= x + 1.3 * w]
            left = [j for j in dots if cents[j][0] < x + w / 2]
            right = [j for j in dots if cents[j][0] > x + w / 2]
            if len(left) == 1 and len(right) == 1:
                found.append(("segno", x + w / 2, y + h / 2))
    return found


def _staff_for(staves: list[Staff], x: float, y_top: float, y_bot: float) -> int | None:
    """The staff a sign written above (or, failing that, just below) belongs to."""
    best, gap = None, 1e9
    for i, s in enumerate(staves):
        top = s.top_at(x)
        if y_bot <= top + s.sp:  # above this staff
            g = top - y_bot
            if g < 7 * s.sp and g < gap:
                best, gap = i, g
    if best is None:
        for i, s in enumerate(staves):
            bottom = s.bottom_at(x)
            if y_top >= bottom - s.sp and y_top - bottom < 4 * s.sp:
                return i
    return best


class Page:
    """What detect found on one page: the staves (top to bottom, as homr lists them) and the signs."""

    def __init__(self, staves: list[Staff], marks: list[tuple[int, float, str]]):
        self.staves = staves
        self.marks = marks  # (staff index, page x, key)


def detect(page_png: Path, staff_file: Path, ocr) -> Page | None:
    """Find the repeat signs on a page (staff_file: homr's staff boxes for it)."""
    if not staff_file.exists():
        return None
    img = cv2.imread(str(page_png), cv2.IMREAD_GRAYSCALE)
    if img is None:
        return None
    ink = img < INK
    staves = [Staff(ink, b) for b in _staff_boxes(staff_file, img.shape)]
    if not staves or not all(s.ok for s in staves):
        return None
    marks: list[tuple[str, float, float, float]] = []  # key, x, y top, y bottom
    result, _ = ocr(np.ascontiguousarray(cv2.cvtColor(img, cv2.COLOR_GRAY2RGB)))
    for box, text, *_ in result or []:
        k = word_key(text)
        if k:
            xs, ys = [p[0] for p in box], [p[1] for p in box]
            marks.append((k, (min(xs) + max(xs)) / 2, min(ys), max(ys)))
    sp = float(np.median([s.sp for s in staves]))
    for k, x, y in _symbols(ink, staves):
        if k == "coda" and any(m[0] == "tocoda" and abs(m[1] - x) < 12 * sp and abs((m[2] + m[3]) / 2 - y) < 3 * sp
                               for m in marks):
            continue  # the sign that goes with a "To Coda"
        marks.append((k, x, y - sp, y + sp))
    out = []
    for k, x, yt, yb in marks:
        si = _staff_for(staves, x, yt, yb)
        if si is not None:
            out.append((si, x, k))
    return Page(staves, out)


# --- into the OMR measures -------------------------------------------------------------------------

def _direction(key: str) -> ET.Element:
    d = ET.Element("direction", placement="above")
    dt = ET.SubElement(d, "direction-type")
    if key in ("segno", "coda"):
        ET.SubElement(dt, key)
    else:
        ET.SubElement(dt, "words").text = WORDS[key]
    return d


def _bounds(staff: Staff, system: list[ET.Element], fifths: int) -> list[float]:
    """Page x of the bar lines between homr's measures of one line of music.

    Each bar's width is guessed from what's in it (a bit per note or rest, plus the clef and key at the
    start of the line), and each guess moves to a bar line found on the page when there's one close by."""
    sp = staff.sp
    widths = []
    for j, m in enumerate(system):
        events = sum(1 for n in m.findall("note") if n.find("chord") is None)
        w = 1.0 + events
        if j == 0:
            w += (3.5 + 0.9 * abs(fifths)) / 2.5  # clef and key, in note widths (~2.5 spaces a note)
        if m.find("attributes/time") is not None:
            w += 0.8
        widths.append(w)
    total = sum(widths)
    span = staff.right - staff.left
    est, acc = [], 0.0
    for w in widths[:-1]:
        acc += w
        est.append(staff.left + span * acc / total)
    found = sorted(staff.bars)
    out, used = [], set()
    avg = span / max(1, len(system))
    for e in est:
        near = [b for b in found if b not in used and abs(b - e) <= max(2.5 * sp, 0.35 * avg)
                and (not out or b > out[-1])]
        if near:
            b = min(near, key=lambda b: abs(b - e))
            used.add(b)
            out.append(float(b))
        else:
            out.append(max(e, out[-1] + 1) if out else e)
    return out


def apply(measures: list[ET.Element], page: Page | None, log=print) -> int:
    """Write the page's signs into its OMR measures (in place). -> how many were placed."""
    if not page or not page.marks:
        return 0
    systems: list[list[ET.Element]] = []
    for m in measures:
        if not systems or m.find("print[@new-system='yes']") is not None:
            systems.append([])
        systems[-1].append(m)
    if len(systems) != len(page.staves):
        log(f"    repeat signs: {len(systems)} lines of music read but {len(page.staves)} staves found; skipped")
        return 0
    fifths = next((int(k.findtext("fifths") or 0) for m in measures for k in m.findall("attributes/key")), 0)
    placed, seen = 0, set()
    for si, x, key in page.marks:
        system = systems[si]
        i = sum(1 for b in _bounds(page.staves[si], system, fifths) if b < x)
        if (si, i, key) in seen:
            continue
        seen.add((si, i, key))
        m = system[i]
        idx = next((k for k, c in enumerate(m) if c.tag not in ("print", "attributes", "direction")), len(m))
        m.insert(idx, _direction(key))
        placed += 1
        log(f"    {WORDS.get(key, key.capitalize())}: line {si + 1}, bar {i + 1} of {len(system)}")
    return placed


# --- time signatures -------------------------------------------------------------------------------
# homr often reads a printed 4/4 as 2/2 (and sometimes 3/4 where nothing is printed). The digits are
# easy to find: two big digits stacked in the staff, one in each half.

def _read_digit(crop: np.ndarray, ocr) -> str:
    crop = (~crop.astype(bool)).astype(np.uint8) * 255
    pad = max(8, crop.shape[0] // 3)
    crop = cv2.copyMakeBorder(crop, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=255)
    if crop.shape[0] < 64:
        f = 64 / crop.shape[0]
        crop = cv2.resize(crop, None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC)
    result, _ = ocr(np.ascontiguousarray(cv2.cvtColor(crop, cv2.COLOR_GRAY2RGB)), use_det=False, use_cls=False)
    text = "".join(str(r[0]) for r in (result or [])).strip()
    text = text.translate(str.maketrans({"A": "4", "a": "4", "l": "1", "I": "1", "O": "0", "o": "0", "S": "5",
                                         "s": "5", "G": "6", "b": "6", "Z": "2", "z": "2", "q": "9", "g": "9"}))
    return text if re.fullmatch(r"\d{1,2}", text) else ""


def time_signatures(page_png: Path, staff_file: Path, ocr) -> list[tuple[int, float, int, int]]:
    """Printed time signatures on a page: (staff index, page x, beats, beat type), top to bottom."""
    if not staff_file.exists():
        return []
    img = cv2.imread(str(page_png), cv2.IMREAD_GRAYSCALE)
    if img is None:
        return []
    ink = img < INK
    staves = [Staff(ink, b) for b in _staff_boxes(staff_file, img.shape)]
    found = []
    for si, s in enumerate(staves):
        if not s.ok:
            continue
        sp, t = s.sp, s.top
        band = s.strip[max(0, int(t - 0.3 * sp)):int(s.bottom + 0.3 * sp) + 1].astype(np.uint8)
        y0 = max(0, int(t - 0.3 * sp))
        # Take the staff lines out where nothing crosses them, so the digits stand alone. Photos bend the
        # lines, so this goes column by column: a short run of ink near a line, white above and below.
        clean = band.copy()
        H_ = len(band)
        thick = max(2, int(0.3 * sp))
        for kline in range(5):
            yl = t - y0 + kline * sp
            lo, hi = max(0, int(yl - 0.45 * sp)), min(H_, int(yl + 0.45 * sp) + 1)
            for x in range(s.left, s.right + 1):
                col = band[lo:hi, x]
                y = 0
                while y < len(col):
                    if not col[y]:
                        y += 1
                        continue
                    e = y
                    while e + 1 < len(col) and col[e + 1]:
                        e += 1
                    ya, yb = lo + y, lo + e
                    if e - y + 1 <= thick and (ya == 0 or not band[ya - 1, x]) and (yb + 1 >= H_ or not band[yb + 1, x]):
                        clean[ya:yb + 1, x] = 0
                    y = e + 1
        k = max(3, int(0.25 * sp))
        grouped = cv2.morphologyEx(clean, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (1, k)))
        n, lab, st, cen = cv2.connectedComponentsWithStats(grouped, connectivity=8)
        mid = int(round(t - y0 + 2 * sp))  # the middle line, between the two digits
        pairs: list[tuple[float, np.ndarray, np.ndarray]] = []
        halves: dict[int, list[int]] = {0: [], 1: []}
        for i in range(1, n):
            x, y, w, h, area = st[i]
            if not 0.5 * sp <= w <= 2.4 * sp:
                continue
            cy = y0 + y + h / 2 - t  # from the top line, in the straightened strip
            mask = grouped[y:y + h, x:x + w] * (lab[y:y + h, x:x + w] == i)
            if 2.6 * sp <= h <= 4.6 * sp and 1.5 * sp <= cy <= 2.5 * sp:
                # both digits in one piece (they touch across the middle line): split it there
                cut = mid - y
                if 0.8 * sp < cut < h - 0.8 * sp:
                    pairs.append((x + w / 2, mask[:cut], mask[cut:]))
            elif 1.2 * sp <= h <= 2.4 * sp:
                half = 0 if 0.4 * sp <= cy <= 1.6 * sp else 1 if 2.4 * sp <= cy <= 3.6 * sp else None
                if half is not None:
                    halves[half].append(i)
        for i in halves[0]:
            for j in halves[1]:
                if abs(cen[i][0] - cen[j][0]) <= 0.7 * sp:
                    m_ = lambda c: grouped[st[c][1]:st[c][1] + st[c][3], st[c][0]:st[c][0] + st[c][2]] * (
                        lab[st[c][1]:st[c][1] + st[c][3], st[c][0]:st[c][0] + st[c][2]] == c)
                    pairs.append(((cen[i][0] + cen[j][0]) / 2, m_(i), m_(j)))
        for x, top_m, bot_m in pairs:
            # trim blank rows so each digit fills its crop
            top_m = top_m[np.any(top_m, axis=1)] if top_m.any() else top_m
            bot_m = bot_m[np.any(bot_m, axis=1)] if bot_m.any() else bot_m
            top, bot = _read_digit(top_m, ocr), _read_digit(bot_m, ocr)
            if top and bot and int(bot) in (2, 4, 8, 16) and 1 <= int(top) <= 16:
                found.append((si, float(x), int(top), int(bot)))
    return found


def fix_time_signatures(measures: list[ET.Element], printed: list[tuple[int, float, int, int]], log=print) -> int:
    """Where homr read a time signature that has the same length as one printed on the page but is
    written differently (2/2 for a printed 4/4), use the printed one. -> how many were changed."""
    changed = 0
    for m in measures:
        for t in m.findall("attributes/time"):
            beats, typ = int(t.findtext("beats") or 4), int(t.findtext("beat-type") or 4)
            same = [(b, ty) for _, _, b, ty in printed if b * typ == beats * ty and (b, ty) != (beats, typ)]
            if same and not any((b, ty) == (beats, typ) for _, _, b, ty in printed):
                b, ty = same[0]
                t.find("beats").text, t.find("beat-type").text = str(b), str(ty)
                for k in ("symbol",):
                    t.attrib.pop(k, None)
                log(f"    time signature read as {beats}/{typ}; the page says {b}/{ty}")
                changed += 1
    return changed


# --- bar numbers -----------------------------------------------------------------------------------
# Band and school charts print a bar number under every bar (or every line). They tell us how many bars each
# stretch really has: where homr read a printed multi-bar rest ("4") as one bar, or dropped / added a bar.

_DIGITS = str.maketrans({"O": "0", "o": "0", "l": "1", "I": "1", "S": "5", "s": "5", "B": "8", "Z": "2", "z": "2"})


def bar_numbers(page_png: Path, staff_file: Path, ocr) -> Page | None:
    """Numbers printed just under each staff: Page with marks (staff index, page x, number)."""
    if not staff_file.exists():
        return None
    img = cv2.imread(str(page_png), cv2.IMREAD_GRAYSCALE)
    if img is None:
        return None
    ink = img < INK
    staves = [Staff(ink, b) for b in _staff_boxes(staff_file, img.shape)]
    if not staves or not all(s.ok for s in staves):
        return None
    marks = []
    for si, s in enumerate(staves):
        sp = s.sp
        y1 = int(s.y0 + s.bottom + 0.3 * sp)
        y2 = int(s.y0 + s.bottom + 3.2 * sp)
        x0 = max(0, s.left - int(2 * sp))
        band = img[max(0, y1):max(0, y2), x0:s.right + int(sp)]
        if band.size == 0:
            continue
        big = cv2.resize(band, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
        result, _ = ocr(np.ascontiguousarray(cv2.cvtColor(big, cv2.COLOR_GRAY2RGB)))
        for box, text, *_ in result or []:
            t = str(text).translate(_DIGITS).strip()
            if re.fullmatch(r"\d{1,3}", t) and 0 < int(t) < 1000:
                marks.append((si, x0 + min(p[0] for p in box) / 2, int(t)))
    return Page(staves, marks)


def _increasing(points: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Longest run of (measure index, number) pairs where both go up and the numbers never run ahead of the
    measures by less than they should (a number can't be smaller than one before it): drops OCR misreads."""
    pts = sorted(points)
    best: list[list[tuple[int, int]]] = []
    for i, (g, n) in enumerate(pts):
        chain = [(g, n)]
        for prev in best:
            pg, pn = prev[-1]
            if pg < g and pn < n and len(prev) + 1 > len(chain):
                chain = prev + [(g, n)]
        best.append(chain)
    return max(best, key=len) if best else []


def fit_bar_numbers(pages: list[list[ET.Element]], numbered: list[Page | None], log=print) -> None:
    """Make the bar counts agree with the printed bar numbers (in place, across all of a part's pages).

    Where the page says more bars than homr read, the whole-bar rest between them becomes a multi-bar rest;
    where homr has more, empty bars between them are dropped."""
    flat: list[tuple[int, ET.Element]] = []  # (page index, measure)
    anchors: list[tuple[int, int]] = []  # (flat index, printed number)
    for pi, (measures, page) in enumerate(zip(pages, numbered)):
        base = len(flat)
        flat += [(pi, m) for m in measures]
        if not page or not page.marks:
            continue
        systems: list[list[int]] = []
        for i, m in enumerate(measures):
            if not systems or m.find("print[@new-system='yes']") is not None:
                systems.append([])
            systems[-1].append(i)
        if len(systems) != len(page.staves):
            continue
        fifths = next((int(k.findtext("fifths") or 0) for m in measures for k in m.findall("attributes/key")), 0)
        for si, idx in enumerate(systems):
            # The first number on a line belongs to the line's first bar (no guessing from x positions).
            first_end = _bounds(page.staves[si], [measures[i] for i in idx], fifths)
            first_end = first_end[0] if first_end else page.staves[si].right
            on_line = sorted((x, n) for s_, x, n in page.marks if s_ == si)
            if on_line and on_line[0][0] < first_end:
                anchors.append((base + idx[0], on_line[0][1]))
    chain = _increasing(anchors)
    if len(chain) < 2:
        return

    def span(m: ET.Element) -> int:
        mr = m.find("attributes/measure-style/multiple-rest")
        return max(1, int(mr.text)) if mr is not None and (mr.text or "").isdigit() else 1

    def is_rest(m: ET.Element) -> bool:
        notes = m.findall("note")
        return bool(notes) and all(n.find("rest") is not None for n in notes)

    drop: set[int] = set()
    for (g1, n1), (g2, n2) in zip(chain, chain[1:]):
        have = sum(span(flat[g][1]) for g in range(g1, g2))
        need = n2 - n1
        if need > have + 24 or need * 3 < have:
            continue  # a misread number, not a real gap
        if need > have:
            rests = [g for g in range(g1, g2) if is_rest(flat[g][1])]
            if not rests:
                continue
            g = max(rests, key=lambda g: span(flat[g][1]))  # the printed multi-bar rest homr read as one bar
            m = flat[g][1]
            new = span(m) + need - have
            a = m.find("attributes")
            if a is None:
                a = ET.Element("attributes")
                m.insert(next((k for k, c in enumerate(m) if c.tag == "note"), 0), a)
            for ms in a.findall("measure-style"):
                a.remove(ms)
            ET.SubElement(ET.SubElement(a, "measure-style"), "multiple-rest").text = str(new)
            log(f"    bars {n1}–{n2 - 1}: the page has {need} bars, {have} were read; a rest becomes {new} bars")
        elif need < have:
            # (not a bar that carries a time/key/clef change, a sign or a repeat: that would be lost with it)
            extra = [g for g in range(g1, g2) if is_rest(flat[g][1]) and span(flat[g][1]) == 1 and g != g1
                     and not any(flat[g][1].find(t) is not None for t in ("attributes", "direction", "barline"))]
            for g in extra[: have - need]:
                drop.add(g)
            if extra:
                log(f"    bars {n1}–{n2 - 1}: the page has {need} bars, {have} were read; "
                    f"{min(len(extra), have - need)} extra empty bar(s) dropped")
    for g in sorted(drop, reverse=True):
        pi, m = flat[g]
        if m in pages[pi]:
            # keep a line break that starts on the dropped bar
            pr = m.find("print")
            nxt = pages[pi].index(m) + 1
            if pr is not None and nxt < len(pages[pi]) and pages[pi][nxt].find("print") is None:
                pages[pi][nxt].insert(0, pr)
            pages[pi].remove(m)
