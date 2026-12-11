"""Proof-read the notes homr read off a scanned page, with the configured AI endpoint (vision model).

homr is good at rhythm and slips on pitch (a note a line or space off, a rest where a note is). A vision model on
its own reads music poorly, but it is decent at spotting where a draft disagrees with the page. So the model gets
the page image and homr's draft, line by line and bar by bar, and returns corrections. Only safe ones are taken:

* the bar keeps exactly the same rhythm (same events, same lengths), so bar lengths never break;
* an event may change pitch, or a rest may become a note of the same length (and back);
* ties, articulations, dynamics and everything else on the bar stay as they were.

Anything else the model suggests is ignored. Pages are checked several at a time.
"""
from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from PIL import Image

from . import ai

STEPS = "CDEFGAB"
TYPES = {"whole": "1", "half": "2", "quarter": "4", "eighth": "8", "16th": "16", "32nd": "32"}
SYSTEM = ("You proof-read a transcription of a printed music part against a photo of the page. Fix only notes that "
          "clearly differ from the image and keep everything else exactly as given. Answer with JSON only.")
CLEF_HELP = {"G": "treble clef: lines from the bottom E4 G4 B4 D5 F5", "F": "bass clef: lines from the bottom G2 B2 D3 F3 A3",
             "C": "C clef: the clef's centre line is C4", "percussion": "percussion"}
EVENT = re.compile(r"^(r|[A-G](?:#|b|n)?\d)/(\d+)(\.*)(t?)$")


def _pitch(note: ET.Element) -> str:
    if note.find("rest") is not None:
        return "r"
    p = note.find("pitch")
    if p is None:
        return "?"
    alt = int(float(p.findtext("alter") or 0))
    return p.findtext("step", "C") + {-1: "b", 1: "#"}.get(alt, "") + p.findtext("octave", "4")


def _events(m: ET.Element) -> list[ET.Element]:
    """The first voice's notes and rests (chord tones and grace notes left out)."""
    out = []
    for el in m:
        if el.tag == "backup":
            break
        if el.tag == "note" and el.find("chord") is None and el.find("grace") is None:
            out.append(el)
    return out


def _token(note: ET.Element) -> str:
    return (_pitch(note) + "/" + TYPES.get(note.findtext("type") or "", "4") + "." * len(note.findall("dot"))
            + ("t" if note.find("time-modification") is not None else ""))


def _systems(measures: list[ET.Element]) -> list[list[ET.Element]]:
    out: list[list[ET.Element]] = []
    for m in measures:
        if not out or m.find("print[@new-system='yes']") is not None:
            out.append([])
        out[-1].append(m)
    return out


def _clef_key(measures: list[ET.Element]) -> tuple[str, int]:
    sign, fifths = "G", 0
    for m in measures[:1]:
        for a in m.findall("attributes"):
            if a.find("clef/sign") is not None:
                sign = a.findtext("clef/sign")
            if a.find("key/fifths") is not None:
                fifths = int(a.findtext("key/fifths") or 0)
    return sign, fifths


def _image(page: Path) -> bytes:
    im = Image.open(page).convert("L")
    s = 2000 / max(im.size)
    if s < 1:
        im = im.resize((round(im.width * s), round(im.height * s)), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def _prompt(systems: list[list[ET.Element]], sign: str, fifths: int, part: str) -> tuple[str, dict[str, ET.Element]]:
    bars: dict[str, ET.Element] = {}
    lines = []
    for li, sys_ in enumerate(systems, 1):
        row = []
        for bi, m in enumerate(sys_, 1):
            ev = _events(m)
            # A whole-bar rest is written with no length type (rest measure="yes"): there is nothing to
            # correct, and the draft would show it as a quarter rest.
            if not ev or any(n.findtext("type") not in TYPES for n in ev):
                continue
            key = f"{li}.{bi}"
            bars[key] = m
            row.append(f"    {key}: {' '.join(_token(n) for n in ev)}")
        if row:
            lines.append(f"  line {li}:\n" + "\n".join(row))
    prompt = f"""The image is one page of the {part or 'music'} part ({CLEF_HELP.get(sign, sign)}; key signature {fifths} fifths,
negative = flats). Below is a draft of every line on the page, bar by bar ("line.bar"), each event written as
pitch/length: pitch like F2, Bb2, C#3 (middle C = C4; the key signature is already applied; "n" = printed natural),
r = rest; length 1 2 4 8 16, "." dotted, "t" triplet.
{chr(10).join(lines)}
Check each bar against the image, note by note. Keep the same number of events and the same lengths; only correct
pitches, or a rest that is really a note (or the reverse). Return {{"bars": {{"line.bar": "corrected bar"}}}} listing
ONLY the bars you changed (an empty object if all are right)."""
    return prompt, bars


def _set_pitch(note: ET.Element, pitch: str) -> None:
    # The old printed accidental goes too (a sharp left on a corrected natural); MuseScore works them out again.
    for tag in ("pitch", "rest", "unpitched", "accidental"):
        for el in note.findall(tag):
            note.remove(el)
    idx = next((i for i, c in enumerate(note) if c.tag == "duration"), 0)
    if pitch == "r":
        note.insert(idx, ET.Element("rest"))
        return
    m = re.match(r"([A-G])(#|b|n)?(\d)", pitch)
    p = ET.Element("pitch")
    ET.SubElement(p, "step").text = m.group(1)
    if m.group(2) in ("#", "b"):
        ET.SubElement(p, "alter").text = "1" if m.group(2) == "#" else "-1"
    ET.SubElement(p, "octave").text = m.group(3)
    note.insert(idx, p)


def _apply(bar: ET.Element, fixed: str) -> bool:
    """Take a corrected bar only if it keeps the rhythm exactly. -> changed?"""
    ev = _events(bar)
    toks = str(fixed).split()
    new = [EVENT.match(t) for t in toks]
    if len(toks) != len(ev) or not all(new):
        return False
    old = [EVENT.match(_token(n)) for n in ev]
    if any(o is None or o.group(2, 3, 4) != n.group(2, 3, 4) for o, n in zip(old, new)):
        return False  # a rhythm change: not trusted
    changed = False
    for note, o, n in zip(ev, old, new):
        if n.group(1).replace("n", "") != o.group(1):
            if note.find("tie") is not None and n.group(1) == "r":
                continue  # don't turn a tied note into a rest
            _set_pitch(note, n.group(1).replace("n", ""))
            changed = True
    return changed


def check_page(cfg: dict, page_png: Path, measures: list[ET.Element], part: str = "") -> int:
    """Proof-read one page's OMR measures in place. -> how many bars were corrected."""
    sign, fifths = _clef_key(measures)
    if sign == "percussion":
        return 0
    systems = _systems(measures)
    prompt, bars = _prompt(systems, sign, fifths, part)
    if not bars:
        return 0
    reply = ai.ask(cfg, SYSTEM, prompt, [_image(page_png)], want_json=True, max_tokens=32000)
    data = ai.parse_json(reply)
    fixes = data.get("bars", data) if isinstance(data, dict) else {}
    done = 0
    for key, fixed in (fixes or {}).items():
        bar = bars.get(str(key).strip())
        if bar is not None and _apply(bar, fixed):
            done += 1
    return done


def check_pages(cfg: dict, jobs: list[tuple[int, Path, list[ET.Element], str]], log: Callable[[str], None],
                workers: int = 6) -> None:
    """jobs: (page number, page image, that page's OMR measures, part name). Pages are checked in parallel."""
    def one(job):
        n, png, measures, part = job
        try:
            return n, check_page(cfg, png, measures, part), None
        except Exception as e:  # never lose the page over the AI
            return n, 0, e

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for n, fixed, err in pool.map(one, jobs):
            if err:
                log(f"Page {n}: the AI couldn't proof-read it ({err})")
            elif fixed:
                log(f"Page {n}: the AI corrected {fixed} bar{'s' if fixed != 1 else ''}")
