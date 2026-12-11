"""Make written repeat signs play.

Scores often carry segno, coda, "To Coda" and "D.S. al Coda" as plain staff text or symbols (from a scan,
an import, or a copy-paste between parts). MuseScore draws them but plays straight through. This turns
them into MuseScore's real markers and jumps, on the top staff, and drops the copies on the other staves
(a real marker or jump belongs to the whole system and shows on every part anyway).
"""
from __future__ import annotations

import re
import shutil
import tempfile
import zipfile
from pathlib import Path

# MuseScore's own labels: a To Coda marker is "coda", the Coda sign itself is "codab".
MARKERS = {
    "segno": ("segno", "<sym>segno</sym>"),
    "coda": ("codab", "<sym>coda</sym>"),
    "tocoda": ("coda", "To Coda"),
    "fine": ("fine", "Fine"),
}
JUMPS = {  # text -> (jumpTo, playUntil, continueAt)
    "dsalcoda": ("segno", "coda", "codab"),
    "dsalfine": ("segno", "fine", ""),
    "ds": ("segno", "end", ""),
    "dcalcoda": ("start", "coda", "codab"),
    "dcalfine": ("start", "fine", ""),
    "dc": ("start", "end", ""),
}

_TEXT_EL = re.compile(r"(?P<indent>[ \t]*)<(?P<tag>StaffText|SystemText|Symbol)>(?P<body>.*?)</(?P=tag)>[ \t]*\n?", re.S)


def _key(body: str) -> str | None:
    """What a staff text or symbol means as a repeat sign, or None."""
    m = re.search(r"<text>(.*?)</text>", body, re.S)
    if m:
        txt = m.group(1)
    else:  # a bare <Symbol><name>segno</name>
        m = re.search(r"<name>(.*?)</name>", body)
        txt = f"<sym>{m.group(1)}</sym>" if m else ""
    syms = re.findall(r"<sym>(\w+)</sym>", txt)
    plain = re.sub(r"<[^>]+>", "", re.sub(r"<sym>.*?</sym>", "", txt)).strip().lower()
    if not plain and syms:
        s = syms[0].lower()
        if s in ("segno", "segnoserpent1", "segnoserpent2"):
            return "segno"
        if s in ("coda", "codasquare"):
            return "coda"
        return None
    t = re.sub(r"[\s.]", "", plain)
    if t == "tocoda":
        return "tocoda"
    if t in ("coda", "fine"):
        return t
    t = t.replace("dalsegno", "ds").replace("dacapo", "dc")
    return t if t in JUMPS else None


def _element(key: str, indent: str) -> str:
    i2 = indent + "  "
    if key in MARKERS:
        label, text = MARKERS[key]
        return (f"{indent}<Marker>\n{i2}<text>{text}</text>\n{i2}<label>{label}</label>\n"
                f"{i2}</Marker>\n")
    jump_to, until, cont = JUMPS[key]
    text = {"dsalcoda": "D.S. al Coda", "dsalfine": "D.S. al Fine", "ds": "D.S.",
            "dcalcoda": "D.C. al Coda", "dcalfine": "D.C. al Fine", "dc": "D.C."}[key]
    return (f"{indent}<Jump>\n{i2}<text>{text}</text>\n{i2}<jumpTo>{jump_to}</jumpTo>\n"
            f"{i2}<playUntil>{until}</playUntil>\n{i2}<continueAt>{cont}</continueAt>\n{i2}</Jump>\n")


def fix_mscx(text: str) -> tuple[str, int]:
    """-> (new mscx text, how many repeat signs became real ones). Leaves scores with real jumps alone."""
    if "<Jump>" in text or "<Marker>" in text:
        return text, 0
    m = re.search(r"<Score>.*</Score>", text, re.S)
    if not m:
        return text, 0
    score = m.group(0)
    staves = list(re.finditer(r"<Staff id=\"(\d+)\">(.*?)</Staff>", score, re.S))
    staves = [s for s in staves if "<Measure" in s.group(2)]  # skip the part-list <Staff> headers
    if not staves:
        return text, 0
    bar = re.compile(r"(?P<head>(?P<indent>[ \t]*)<Measure\b[^>]*>[ \t]*\n(?:[ \t]*<eid>[^<]*</eid>[ \t]*\n)?)"
                     r"(?P<body>.*?)(?P<tail>[ \t]*</Measure>)", re.S)

    # Pass 1: which signs each bar has, on any staff (often every part carries its own copy). A copy or two
    # can sit a bar off from the rest (text hung on the bar line); the bar most staves agree on wins.
    votes: dict[str, dict[int, int]] = {}
    for s in staves:
        for i, mm in enumerate(bar.finditer(s.group(2))):
            for mt in _TEXT_EL.finditer(mm.group("body")):
                k = _key(mt.group("body"))
                if k:
                    votes.setdefault(k, {}).setdefault(i, 0)
                    votes[k][i] += 1
    signs: dict[int, list[str]] = {}
    for k, by_bar in votes.items():
        bars = sorted(by_bar)
        groups = [[bars[0]]]
        for b in bars[1:]:
            if b - groups[-1][-1] <= 2:
                groups[-1].append(b)
            else:
                groups.append([b])
        # Parts read off a scan can disagree by more than a bar or two (a bar the note reader missed): a spot
        # only a few staves have is such a stray copy. A sign most staves carry is real, even a second one
        # (two D.S. in a medley); a single staff's signs are all kept.
        total = {id(g): sum(by_bar[b] for b in g) for g in groups}
        best = max(total.values())
        for g in groups:
            if total[id(g)] >= 0.75 * best:
                signs.setdefault(max(g, key=lambda b: (by_bar[b], -b)), []).append(k)
    made = sum(len(v) for v in signs.values())
    if not made:
        return text, 0

    # Pass 2: the texts come out of every staff; the real signs go in once, on the top staff, at bar
    # level (MuseScore ignores a Marker or Jump inside a voice).
    def rewrite(staff_body: str, top: bool) -> str:
        n = -1

        def one(mm: re.Match) -> str:
            nonlocal n
            n += 1
            body = _TEXT_EL.sub(lambda mt: "" if _key(mt.group("body")) else mt.group(0), mm.group("body"))
            add = "".join(_element(k, mm.group("indent") + "  ") for k in signs.get(n, [])) if top else ""
            return mm.group("head") + add + body + mm.group("tail")

        return bar.sub(one, staff_body)

    out, pos = [], 0
    for i, s in enumerate(staves):
        out.append(score[pos:s.start(2)])
        out.append(rewrite(s.group(2), i == 0))
        pos = s.end(2)
    out.append(score[pos:])
    return text[:m.start()] + "".join(out) + text[m.end():], made


_SIGN_TEXT = re.compile(rb"segno|coda|D\.\s?[SC]\.|dal segno|da capo|>\s*Fine\s*<", re.I)


def has_signs(path: Path) -> bool:
    """Cheap look for repeat signs in a score file, before paying for a MuseScore run."""
    try:
        if path.suffix.lower() in (".mscz", ".mxl"):
            with zipfile.ZipFile(path) as z:
                return any(_SIGN_TEXT.search(z.read(n)) for n in z.namelist()
                           if n.endswith((".mscx", ".xml", ".musicxml")) and "/" not in n.strip("/"))
        if path.suffix.lower() in (".mscx", ".musicxml", ".xml"):
            return bool(_SIGN_TEXT.search(path.read_bytes()))
    except (OSError, zipfile.BadZipFile, KeyError):
        pass
    return False


def playable(src: Path, work: Path) -> Path:
    """src, or a MuseScore copy of it in work/ whose written repeat signs really play."""
    if not has_signs(src):
        return src
    from . import export

    work.mkdir(parents=True, exist_ok=True)
    copy = work / f"{src.stem}.jumps.mscz"
    if src.suffix.lower() == ".mscz":
        shutil.copyfile(src, copy)
    else:
        export.convert(src, [copy])
        if not copy.is_file():
            return src
    return copy if fix_mscz(copy) else src


def fix_mscz(path: Path) -> int:
    """fix_mscx inside an .mscz, rewritten in place only if anything changed. -> signs made real."""
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        mscx = next((n for n in names if n.endswith(".mscx") and "/" not in n.strip("/")), None)
        if not mscx:
            return 0
        new, made = fix_mscx(z.read(mscx).decode("utf-8"))
        if not made:
            return 0
        with tempfile.NamedTemporaryFile(delete=False, suffix=".mscz", dir=path.parent) as tmp:
            tmp_path = Path(tmp.name)
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as out:
            for n in names:
                out.writestr(z.getinfo(n), new.encode("utf-8") if n == mscx else z.read(n))
    shutil.move(tmp_path, path)
    return made
