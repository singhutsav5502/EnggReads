#!/usr/bin/env python3
"""Deterministic research-paper digester for EnggReads.

Reads a paper (arXiv id, PDF URL, or local PDF) and writes a structured,
*extractive* digest: no LLM, no randomness. The same PDF always produces the
same output. Every sentence in the digest is lifted verbatim from the paper and
picked by fixed scoring rules, so nothing is invented.

Output, under data/papers/<slug>/:
  paper.json        the digest (TL;DR, problem, core idea, how it works,
                    algorithms, benefits, limitations, key terms, figures)
  fig-*.png         figures and tables cropped from the PDF
  algo-*.svg        a structure diagram generated from each algorithm block
  map.svg           "method at a glance": the method sections as a pipeline

and updates data/papers/index.json.

Usage:
  python scripts/papers/digest.py 1706.03762
  python scripts/papers/digest.py https://arxiv.org/abs/1706.03762
  python scripts/papers/digest.py paper.pdf --slug dynamo --url https://...
  python scripts/papers/digest.py --queue          # everything in queue.txt
  python scripts/papers/digest.py --queue --force  # re-digest all of them
"""

from __future__ import annotations

import argparse
import html
import json
import re
import statistics
import sys
import unicodedata
import urllib.request
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree as ET

import pymupdf

DIGEST_VERSION = 2
ROOT = Path(__file__).resolve().parents[2]
PAPERS_DIR = ROOT / "data" / "papers"
QUEUE = PAPERS_DIR / "queue.txt"
INDEX = PAPERS_DIR / "index.json"
UA = "EnggReads-paper-digest/1.0 (+https://utsv.work/reads/)"
FIG_DPI = 170
MAX_FIGURES = 24

# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------

LIGATURES = {
    "\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi", "\ufb04": "ffl",
    "\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"', "\u00a0": " ",
    "\u2013": "–", "\u2014": "—", "\u2212": "-",
}


def clean(text: str) -> str:
    for k, v in LIGATURES.items():
        text = text.replace(k, v)
    text = unicodedata.normalize("NFKC", text)
    return re.sub(r"\s+", " ", text).strip()


def join_lines(lines: list[str]) -> str:
    out = ""
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if out.endswith("-") and len(out) > 1 and out[-2].isalpha() and line[:1].islower():
            out = out[:-1] + line  # de-hyphenate "distri-\nbuted"
        elif out:
            out += " " + line
        else:
            out = line
    return clean(out)


ABBREV = r"(?:e\.g|i\.e|et al|etc|vs|Fig|Figs|Eq|Eqs|Sec|Secs|Tab|cf|resp|approx|No|Ref|Refs|Dr|Mr|Ms|St)"
_SENT_SPLIT = re.compile(r"(?<=[.!?])[\"')\]]?\s+(?=[A-Z(\[\"'])")


def sentences(text: str) -> list[str]:
    protected = re.sub(ABBREV + r"\.", lambda m: m.group(0).replace(".", "\u2024"), text)
    protected = re.sub(r"(\d)\.(\d)", "\\1\u2024\\2", protected)
    protected = re.sub(r"\b([A-Z])\.(?=\s?[A-Z]\.)", "\\1\u2024", protected)
    parts = _SENT_SPLIT.split(protected)
    return [p.replace("\u2024", ".").strip() for p in parts if p.strip()]


CITATION = re.compile(r"\s*\[\s*\d+[a-z]?(?:\s*[,–\-]\s*\d+[a-z]?)*\s*\]")


def tidy(text: str) -> str:
    """Drop numeric citation markers and PDF spacing artefacts; the words stay the paper's."""
    text = CITATION.sub("", text)
    text = re.sub(r"\s+([,.;:!?)\]])", r"\1", text)
    text = re.sub(r"([(\[])\s+", r"\1", text)
    text = re.sub(r"§\s+(\d)", r"§\1", text)
    return re.sub(r"\s{2,}", " ", text).strip()


def words(text: str) -> int:
    return len(text.split())


def slugify(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")
    return text[:60].rstrip("-") or "paper"


# ---------------------------------------------------------------------------
# PDF layout model
# ---------------------------------------------------------------------------

MONO_FONT = re.compile(r"(courier|mono|cmtt|consol|menlo|typewriter|inconsolata|sfmono|nimbusmon)", re.I)


@dataclass
class Line:
    page: int
    x0: float
    y0: float
    x1: float
    y1: float
    text: str
    size: float
    bold: bool
    mono: bool
    block: int
    role: str = "body"
    top: float = 0.0  # largest span size; small-caps headings hide behind a smaller dominant size  # body | heading | caption | code | furniture | title

    @property
    def rect(self) -> pymupdf.Rect:
        return pymupdf.Rect(self.x0, self.y0, self.x1, self.y1)


def read_lines(doc: pymupdf.Document) -> list[Line]:
    """Every text line, with same-baseline fragments merged (e.g. "2.1" + "Types")."""
    out: list[Line] = []
    for pno, page in enumerate(doc):
        raw = page.get_text("dict", flags=pymupdf.TEXT_PRESERVE_WHITESPACE)
        for bno, block in enumerate(raw["blocks"]):
            if block.get("type") != 0:
                continue
            merged: list[dict] = []
            for line in block["lines"]:
                spans = [s for s in line["spans"] if s["text"].strip()]
                if not spans:
                    continue
                x0, y0, x1, y1 = line["bbox"]
                if merged and abs(merged[-1]["y1"] - y1) < 1.5 and x0 >= merged[-1]["x1"] - 1:
                    merged[-1]["spans"] += spans
                    merged[-1]["x1"] = max(merged[-1]["x1"], x1)
                    merged[-1]["y0"] = min(merged[-1]["y0"], y0)
                    continue
                merged.append({"x0": x0, "y0": y0, "x1": x1, "y1": y1, "spans": spans})
            for m in merged:
                spans = m["spans"]
                text = ""
                prev = None
                for sp in spans:
                    t = sp["text"]
                    if prev is not None and t and not t[0].isspace() and not text.endswith(" "):
                        gap = sp["bbox"][0] - prev["bbox"][2]
                        if gap > 0.18 * min(sp["size"], prev["size"]):
                            text += " "
                    text += t
                    prev = sp
                text = clean(text)
                if not text:
                    continue
                chars = Counter()
                bold_chars = mono_chars = 0
                for s in spans:
                    n = len(s["text"].strip())
                    chars[round(s["size"], 1)] += n
                    if s["flags"] & 16 or re.search(r"bold|black|heavy|cmbx|semibold", s["font"], re.I):
                        bold_chars += n
                    if MONO_FONT.search(s["font"]):
                        mono_chars += n
                total = max(1, sum(chars.values()))
                out.append(Line(
                    page=pno, x0=m["x0"], y0=m["y0"], x1=m["x1"], y1=m["y1"], text=text,
                    size=chars.most_common(1)[0][0], bold=bold_chars / total > 0.6,
                    mono=mono_chars / total > 0.6, block=bno, top=max(chars),
                ))
    return out


KNOWN_SECTIONS = re.compile(
    r"^(abstract|introduction|background|motivation|related work|preliminaries|overview|"
    r"design|architecture|system design|approach|method|methods|methodology|model|"
    r"implementation|evaluation|experiments?|results|discussion|limitations|"
    r"conclusions?|future work|acknowledge?ments?|references|bibliography|appendix.*|"
    r"categories and subject descriptors|general terms|keywords|index terms|ccs concepts)$",
    re.I,
)
NUMBERED = re.compile(r"^((?:\d+|[A-Z])(?:\.\d+){0,3})\.?\s+([A-Za-z][^.?!]*[A-Za-z)\]&]\.?)$")
CAPTION = re.compile(r"^(Figure|Fig\.?|Table|Algorithm|Listing)\s*(\d+|[IVX]+)\s*[:.|]?\s*(.*)$", re.I)


@dataclass
class Layout:
    lines: list[Line]
    body_size: float
    page_w: float
    page_h: float
    title: str


def classify(doc: pymupdf.Document, lines: list[Line]) -> Layout:
    sizes = Counter()
    for ln in lines:
        sizes[ln.size] += len(ln.text)
    body = sizes.most_common(1)[0][0] if sizes else 10.0
    pw, ph = doc[0].rect.width, doc[0].rect.height

    # Running headers / footers: same text (digits stripped) near the edge on 3+ pages.
    edge = defaultdict(set)
    for ln in lines:
        if ln.y1 < ph * 0.08 or ln.y0 > ph * 0.92:
            edge[re.sub(r"\d+", "#", ln.text.lower())].add(ln.page)
    for ln in lines:
        key = re.sub(r"\d+", "#", ln.text.lower())
        near_edge = ln.y1 < ph * 0.08 or ln.y0 > ph * 0.92
        if near_edge and (len(edge[key]) >= 3 or re.fullmatch(r"[\d\s\-–—]+|page \d+.*", ln.text.lower())):
            ln.role = "furniture"
        elif re.fullmatch(r"arXiv:\S+.*\d{4}", ln.text):
            ln.role = "furniture"

    # Title: the biggest text in the top 40% of page one.
    first = [l for l in lines if l.page == 0 and l.role != "furniture" and l.y0 < ph * 0.4]
    title = ""
    if first:
        top = max(l.size for l in first)
        if top > body * 1.2:
            parts = []
            for l in first:
                if abs(l.size - top) < 0.6:
                    parts.append(l)
                elif parts:
                    break  # the title is one consecutive run ("Abstract" set at title size is not title)
            title = clean(" ".join(l.text for l in parts))
            for l in parts:
                l.role = "title"
            # Byline: everything between the title and the abstract / first section.
            after = False
            for l in lines:
                if l.page != 0:
                    break
                if l.role == "title":
                    after = True
                    continue
                if not after or l.role == "furniture":
                    continue
                if re.match(r"^(abstract|1\.?\s+introduction|introduction)\b", l.text, re.I) or words(l.text) >= 16:
                    break
                if words(l.text) >= 7 and abs(l.size - body) < 0.6 and not re.search(r"@|universit|institut", l.text, re.I):
                    break  # prose has started (narrow columns never reach 16 words a line)
                l.role = "byline"

    for ln in lines:
        if ln.role != "body":
            continue
        if CAPTION.match(ln.text) and (ln.bold or ln.x0 > 0 or True):
            # A caption starts a line; inline "Figure 3 shows" is prose, so require
            # a separator after the number or caption-ish font.
            m = CAPTION.match(ln.text)
            rest = ln.text[m.end(2):m.end(2) + 2]
            if re.match(r"\s*[:.|]", rest) or ln.size < body - 0.4 or ln.bold:
                ln.role = "caption"
                continue
        if ln.mono and ln.size <= body + 0.5:
            ln.role = "code"
            continue
        t = ln.text
        short = len(t) <= 90 and not t.endswith((",", ";"))
        letters = re.sub(r"[^A-Za-z]", "", t)
        caps = len(letters) >= 3 and letters.isupper()
        hsize = max(ln.size, ln.top) if caps or ln.top - ln.size > 1.5 else ln.size
        bigger = hsize >= body + 0.9
        numbered = NUMBERED.match(t)
        known = KNOWN_SECTIONS.match(re.sub(r"^[\dIVX.]+\s*", "", t).strip(" .:"))
        if short and (
            (bigger and (ln.bold or numbered or known or hsize >= body + 1.5))
            or (ln.bold and known)
            or (ln.bold and numbered and ln.size >= body - 0.2 and not t.endswith(":")
                and len(numbered.group(1)) <= 7 and words(numbered.group(2)) <= 12)
        ):
            if numbered and re.match(r"^\d+(\.\d+)?$", t):
                continue  # a lone number (table cell, axis tick)
            ln.role = "heading"
    heads = [l for l in lines if l.role == "heading"]
    if sum(1 for l in heads if NUMBERED.match(l.text)) >= 3:
        for l in heads:
            if not NUMBERED.match(l.text) and not KNOWN_SECTIONS.match(l.text.strip(" .:")):
                l.role = "body" if words(l.text) > 3 else "label"
    for l in lines:
        nm = NUMBERED.match(l.text)
        if l.role == "heading" and nm and not nm.group(2)[:1].isupper():
            l.role = "label"
        if l.role == "heading" and (l.text.endswith("?") or re.search(r"[a-z]\. [A-Z]", l.text) or l.text[:1].islower()):
            l.role = "label"
    cut = next((i for i, l in enumerate(lines) if l.role == "heading" and i > len(lines) * 0.3
                and re.match(r"^([\dIVX.]+\s*)?(references|bibliography|works cited)\b", l.text, re.I)), None)
    if cut is not None:
        for l in lines[cut + 1:]:
            l.role = "furniture"
    return Layout(lines=lines, body_size=body, page_w=pw, page_h=ph, title=title)


# ---------------------------------------------------------------------------
# Sections and paragraphs
# ---------------------------------------------------------------------------

ROLE_RULES = [
    ("abstract", r"abstract"),
    ("meta", r"categories and subject|general terms|keywords|index terms|ccs concepts"),
    ("references", r"references|bibliography"),
    ("ack", r"acknowledg"),
    ("appendix", r"appendix|supplementary|exercises"),
    ("related", r"related work|prior work|previous work|literature"),
    ("limitations", r"limitation|threats to validity|future work"),
    ("conclusion", r"conclusion|concluding|summary|discussion"),
    ("evaluation", r"evaluation|experiment|results\b|benchmark|measurement|empirical validation|"
                   r"empirical (results|study)|^performance\b|performance (evaluation|results|analysis|comparison)|"
                   r"^(experimental )?analysis$|lessons|experience|ablation|case stud"),
    ("intro", r"introduction|motivation"),
    ("background", r"background|preliminar|problem|setting|requirements|assumptions|"
                   r"notation|definitions"),
    ("method", r"."),  # anything else in the body of a paper is how it works
]


SMALL = {"a", "an", "and", "as", "at", "by", "for", "in", "of", "on", "or", "the", "to", "vs", "via", "with"}


def display_title(t: str) -> str:
    if not t.isupper() or len(t) <= 4:
        return t
    out = []
    for i, w in enumerate(t.lower().split()):
        out.append(w if (i and w in SMALL) else w[:1].upper() + w[1:])
    return " ".join(out)


def section_role(title: str) -> str:
    t = title.lower()
    for role, pat in ROLE_RULES:
        if re.search(pat, t):
            return role
    return "method"


@dataclass
class Section:
    title: str
    number: str
    level: int
    role: str
    page: int
    paragraphs: list[str] = field(default_factory=list)
    children: list["Section"] = field(default_factory=list)


def build_sections(layout: Layout) -> list[Section]:
    sections: list[Section] = []
    current = Section("Front matter", "", 1, "front", 0)
    sections.append(current)
    buf: list[str] = []
    last: Line | None = None

    def flush():
        nonlocal buf
        if buf:
            text = tidy(join_lines(buf))
            if words(text) >= 4:
                current.paragraphs.append(text)
        buf = []

    for ln in layout.lines:
        if ln.role in ("furniture", "title", "byline", "caption", "code", "label"):
            if ln.role in ("caption", "code"):
                flush()
                last = None
            continue
        if ln.role == "heading":
            flush()
            m = NUMBERED.match(ln.text)
            number, title = (m.group(1), m.group(2)) if m else ("", ln.text)
            title = display_title(title.strip(" .:"))
            level = number.count(".") + 1 if number else (1 if max(ln.size, ln.top) >= layout.body_size + 0.9 else 2)
            current = Section(title, number, level, section_role(title), ln.page)
            # Children inherit the parent's role unless their own title is decisive.
            if level > 1:
                parent = next((s for s in reversed(sections) if s.level < level), None)
                same_major = parent is not None and (not number or not parent.number
                                                     or number.split(".")[0] == parent.number.split(".")[0])
                if parent and same_major and current.role == "method" and parent.role not in ("front",):
                    current.role = parent.role
            sections.append(current)
            last = None
            continue
        # New paragraph on: new block, a vertical gap, or an indented first line.
        if last is not None:
            gap = ln.y0 - last.y1
            new_par = (
                ln.page != last.page and buf and buf[-1].rstrip().endswith((".", ":", "?"))
            ) or (ln.page == last.page and ln.block != last.block and (gap > 2 or ln.x0 > last.x1)) or gap > layout.body_size * 0.9
            if new_par:
                flush()
        if ln.size < layout.body_size - 1.6 and words(ln.text) < 6:
            continue  # stray figure labels / footnote markers outside a figure
        buf.append(ln.text)
        last = ln
    flush()

    # Abstract with no heading (common on arXiv): pull "Abstract—..." out of front matter.
    if not any(s.role == "abstract" for s in sections):
        front = sections[0]
        for i, p in enumerate(front.paragraphs):
            m = re.match(r"^abstract\s*[—:\-.]?\s*(.+)", p, re.I)
            if m:
                abs_sec = Section("Abstract", "", 1, "abstract", 0, [m.group(1)] + front.paragraphs[i + 1:i + 2])
                sections.insert(1, abs_sec)
                del front.paragraphs[i:i + 2]
                break

    if not any(s.role == "abstract" for s in sections):
        front = sections[0]
        for i, p in enumerate(front.paragraphs):
            if words(p) >= 40:
                sections.insert(1, Section("Abstract", "", 1, "abstract", 0, [p]))
                del front.paragraphs[i]
                break

    # Cut everything from References on.
    for i, s in enumerate(sections):
        if s.role == "references" and i > 2:
            sections = sections[:i]
            break
    return [s for s in sections if s.paragraphs or s.role == "abstract"]


# ---------------------------------------------------------------------------
# Sentence scoring (fixed cue lists, fixed weights, ties broken by position)
# ---------------------------------------------------------------------------

CUES = {
    "problem": [
        (r"\b(problem|challenge|challenging|difficult|difficulty|bottleneck|expensive|costly|slow|complex|complexity|obscure|tedious|error-prone|brittle)\b", 2),
        (r"\b(however|unfortunately|but)\b", 1.5),
        (r"\b(existing|current|traditional|prior|conventional) (systems?|approach|methods?|solutions?|work|techniques?)", 2.5),
        (r"\b(lack|fail|suffer|limit|cannot|can't|unable|struggle|does not scale|hard to)\w*", 2),
        (r"\b(need|require|must|demand)\w*\b", 1),
    ],
    "core": [
        (r"\b(we|this paper|this work|in this paper,? we)\s+(propose|present|introduce|describe|design|develop|build|implement|show|demonstrate)\w*", 4),
        (r"\b(key|main|core|central|basic) (idea|insight|observation|contribution|technique|abstraction)", 4),
        (r"\b(our|the proposed) (approach|system|method|algorithm|design|model|framework|technique)\b", 2.5),
        (r"\b(called|named|dubbed)\b", 1.5),
        (r"\b(novel|new)\b", 1),
        (r"\b(by|through|via) (using|combining|leveraging|exploiting|replacing|treating)\b", 1.5),
    ],
    "how": [
        (r"\b(each|every)\b", 1.5),
        (r"\b(when|whenever|once|after|before|until|then|first|next|finally)\b", 1.2),
        (r"\b(consists? of|is composed of|is responsible for|maintains?|stores?|sends?|receives?|"
         r"assigns?|partitions?|replicates?|computes?|maps?|selects?|uses|routes?|forwards?|"
         r"encodes?|decodes?|attends?|updates?|merges?|splits?)\b", 1.5),
        (r"\b(the|a) (key|main) (step|component|mechanism)", 2),
        (r"\b(is|are) (called|defined as|referred to as)\b", 1.5),
    ],
    "benefit": [
        (r"\b(improv|reduc|outperform|faster|speed-?up|lower|higher|better|increas|"
         r"decreas|sav|scale|scalab|efficien|achiev|enabl|allow|simplif|eliminat|guarantee|"
         r"easy|easier|automatic|transparent|hides?|robust|fault[- ]toleran|tolerat|resilien|"
         r"highly available|availability|successful|cheap|inexpensive|commodity|without (any )?(loss|downtime))\w*", 2),
        (r"\b\d+(\.\d+)?\s?(%|x|×|times|ms|µs|us|gb|tb|qps)\b|\border of magnitude\b", 1.5),
        (r"\b(state[- ]of[- ]the[- ]art|sota|significantly|substantially|dramatically)\b", 2),
        (r"\b(compared (to|with)|than|over the baseline|relative to)\b", 1),
        (r"\b(in production|deployed|used (by|at|in)|has been used|serves?|thousands of|millions of|hundreds of)\b", 1.5),
    ],
    "limitation": [
        (r"\b(limitation|drawback|downside|caveat|trade-?off|cost of)\w*", 3),
        (r"\b(future work|we plan|remains? (open|an open)|left for future|not yet|does not|do not|cannot)\b", 2),
        (r"\b(assum\w+|only (works|applies|supports)|restricted to)\b", 1.5),
        (r"\b(overhead|worse|degrad\w+|sensitive to)\b", 1.5),
    ],
}

ROLE_BONUS = {
    "problem": {"abstract": 2, "intro": 2, "background": 1.5},
    "core": {"abstract": 3, "intro": 2, "method": 1, "conclusion": 1},
    "how": {"method": 2, "background": 0.5},
    "benefit": {"abstract": 2.5, "evaluation": 1, "conclusion": 2.5, "intro": 1.5},
    "limitation": {"limitations": 3, "conclusion": 2, "evaluation": 1, "method": 0.5},
}

BAD_SENT = re.compile(r"(\bwww\.|https?://|@|\bpp\.\s*\d|proceedings|copyright|permission to make)", re.I)


@dataclass
class Sent:
    text: str
    role: str
    section: str
    pos: int


def all_sentences(sections: list[Section]) -> list[Sent]:
    out: list[Sent] = []
    pos = 0
    for s in sections:
        if s.role in ("front", "meta", "references", "ack", "appendix", "related"):
            continue
        for p in s.paragraphs:
            for t in sentences(p):
                pos += 1
                n = words(t)
                if 7 <= n <= 70 and not BAD_SENT.search(t) and t[0].isupper():
                    out.append(Sent(t, s.role, s.title, pos))
    return out


SYSTEM_NAME: list[str] = []
META_NAV = re.compile(r"^(before|in this section|in the (next|following|previous) section|in section|"
                      r"while we|as (shown|seen) in|a few things|note that|recall that|we now|next,|"
                      r"there are a number of places)\b", re.I)


def score(sent: Sent, kind: str) -> float:
    total = 0.0
    low = sent.text.lower()
    if META_NAV.match(sent.text):
        return 0.0
    for pat, w in CUES[kind]:
        if re.search(pat, low):
            total += w
    if total == 0:
        return 0.0
    if kind == "benefit" and not re.search(CUES["benefit"][0][0], low):
        return 0.0  # a number alone is a measurement, not a benefit
    total += ROLE_BONUS[kind].get(sent.role, 0)
    digits = len(re.findall(r"\d+", sent.text))
    if digits > 8:
        total -= 3.0  # flattened table rows
    if re.search(r"\b(seconds into|after \d+ seconds|each machine had|we ran|was run on|consist(s|ed) of approximately)\b", low):
        total -= 2.5  # experimental set-up and narration
    if kind == "benefit":
        if any(n.lower() in low for n in SYSTEM_NAME) or re.search(r"\b(our (system|approach|design|implementation|method)|we (show|achieve|provide|enable))\b", low):
            total += 2.5
        if re.match(r"^(however|moreover|also|but|since|because)\b", low):
            total -= 1.5
    n = words(sent.text)
    if n > 45:
        total -= 1.0
    return total


def pick(sents: list[Sent], kind: str, k: int, floor: float, used: set[str],
         roles: set[str] | None = None) -> list[Sent]:
    scored = [
        (score(s, kind), s) for s in sents
        if s.text not in used and (roles is None or s.role in roles)
    ]
    scored = [(v, s) for v, s in scored if v >= floor]
    scored.sort(key=lambda vs: (-vs[0], vs[1].pos))
    chosen = sorted([s for _, s in scored[:k]], key=lambda s: s.pos)
    used.update(s.text for s in chosen)
    return chosen


# ---------------------------------------------------------------------------
# Algorithms (pseudocode) and code listings
# ---------------------------------------------------------------------------

CODE_WORD = re.compile(
    r"^(\d+[:.]?\s+)?(for|for each|foreach|while|repeat|until|if|else|elif|else if|then|"
    r"return|function|procedure|def|end|begin|do|input|output|require|ensure|initialize|"
    r"let|switch|case|break|continue|yield|send|receive|upon|on)\b|←|:=|\+\+|==|\{|\}|\(\)\s*$",
    re.I,
)


@dataclass
class Algo:
    name: str
    caption: str
    page: int
    lines: list[tuple[int, str]]  # (indent level, text)
    rect: pymupdf.Rect | None = None


def group_rect(group: list[Line]) -> pymupdf.Rect:
    r = pymupdf.Rect(group[0].rect)
    for l in group[1:]:
        r |= l.rect
    return r


def indent_levels(group: list[Line]) -> list[tuple[int, str]]:
    xs = sorted({round(l.x0) for l in group})
    base = xs[0]
    step = 9.0
    gaps = [b - a for a, b in zip(xs, xs[1:]) if b - a >= 4]
    if gaps:
        step = max(6.0, min(gaps))
    out = []
    for l in group:
        text = re.sub(r"^\d+[:.]\s*", "", l.text) if re.match(r"^\d+:\s", l.text) else l.text
        text = re.sub(r"\s+([,;:)\]⟩}])", r"\1", text)
        text = re.sub(r"([(\[⟨{])\s+", r"\1", text)
        text = re.sub(r"(\w)\s+\(", r"\1(", text)
        out.append((min(8, int(round((l.x0 - base) / step))), text))
    return out


def find_algorithms(layout: Layout) -> list[Algo]:
    algos: list[Algo] = []
    lines = layout.lines
    taken: set[int] = set()
    # 1) Captioned "Algorithm N" blocks: gather code-like lines that follow.
    for i, ln in enumerate(lines):
        m = CAPTION.match(ln.text)
        if ln.role != "caption" or not m or not m.group(1).lower().startswith("algorithm"):
            continue
        group: list[Line] = []
        j = i + 1
        while j < len(lines) and lines[j].page == ln.page:
            nxt = lines[j]
            if nxt.role in ("heading", "caption"):
                break
            prose = (nxt.role == "body" and words(nxt.text) > 14 and not CODE_WORD.search(nxt.text)
                     and nxt.x1 - nxt.x0 > layout.page_w * 0.38)
            if prose and len(group) >= 3:
                break
            if group and nxt.y0 - group[-1].y1 > layout.body_size * 2.2:
                break
            group.append(nxt)
            j += 1
        if len(group) >= 2:
            taken.update(range(i + 1, j))
            algos.append(Algo(f"Algorithm {m.group(2)}", clean(m.group(3)), ln.page, indent_levels(group), group_rect(group)))
    # 2) Monospace listings (3+ consecutive lines).
    run: list[int] = []
    for i, ln in enumerate(lines + [None]):  # type: ignore[list-item]
        if ln is not None and ln.role == "code" and i not in taken and (not run or lines[run[-1]].page == ln.page):
            run.append(i)
            continue
        codeish = len(run) >= 3 and any(
            CODE_WORD.search(lines[k].text) or re.search(r"[;{}]|\w\(|//|#include|\bdef\b", lines[k].text) for k in run)
        if codeish:
            group = [lines[k] for k in run]
            cap = nearest_caption(layout, group)
            name = f"Listing {len(algos) + 1}"
            caption = ""
            m = CAPTION.match(cap.text) if cap is not None else None
            if m and (m.group(1).lower().startswith(("algorithm", "listing"))
                      or re.search(r"code|pseudo|program|algorithm|procedure|listing", m.group(3), re.I)):
                name, caption = f"{m.group(1).title().rstrip('.')} {m.group(2)}", clean(m.group(3))
            else:
                head = section_before(layout, group[0])
                caption = f"Code in §{head}" if head else ""
            algos.append(Algo(name, caption, group[0].page, indent_levels(group), group_rect(group)))
        run = [i] if ln is not None and ln.role == "code" and i not in taken else []
    return algos


def algos_from_figures(layout: Layout, figs: list["Figure"]) -> list[Algo]:
    """Pseudocode typeset as a figure: read the lines inside the figure's crop."""
    out = []
    for f in figs:
        if figure_kind(f) != "pseudocode":
            continue
        inside = [l for l in layout.lines if l.page == f.page and l.role not in ("furniture", "caption")
                  and f.rect.contains(pymupdf.Point((l.x0 + l.x1) / 2, (l.y0 + l.y1) / 2))]
        if len(inside) < 3:
            continue
        mid = (f.rect.x0 + f.rect.x1) / 2
        left = [l for l in inside if l.x1 <= mid + 6]
        right = [l for l in inside if l.x0 >= mid - 6]
        if left and right and len(left) + len(right) == len(inside) and len(left) >= 3 and len(right) >= 3:
            panes = [sorted(left, key=lambda l: (l.y0, l.x0)), sorted(right, key=lambda l: (l.y0, l.x0))]
        else:
            panes = [sorted(inside, key=lambda l: (round(l.y0), l.x0))]
        rows: list[tuple[int, str]] = []
        for pane in panes:
            rows += indent_levels(pane)
        label = f"{'Table' if f.kind == 'table' else 'Figure'} {f.number}"
        out.append(Algo(label, f.caption, f.page, rows, f.rect))
    return out


def merge_algos(found: list[Algo], from_figs: list[Algo]) -> list[Algo]:
    keep = [a for a in found if not any(
        a.page == b.page and a.rect is not None and b.rect is not None and a.rect.intersects(b.rect)
        for b in from_figs)]
    seen, out = set(), []
    for a in sorted(keep + from_figs, key=lambda a: (a.page, a.rect.y0 if a.rect else 0)):
        key = (a.name, a.caption)
        if key in seen:
            continue
        seen.add(key)
        out.append(a)
    return out[:10]


def section_before(layout: Layout, target: Line) -> str:
    title = ""
    for l in layout.lines:
        if l is target:
            break
        if l.role == "heading":
            title = l.text
    return title


def nearest_caption(layout: Layout, group: list[Line]) -> Line | None:
    top, bottom, page = group[0].y0, group[-1].y1, group[0].page
    best, dist = None, 1e9
    for l in layout.lines:
        if l.page == page and l.role == "caption":
            d = min(abs(l.y0 - bottom), abs(top - l.y1))
            if d < dist and d < 60:
                best, dist = l, d
    return best


# ---------------------------------------------------------------------------
# Figures and tables
# ---------------------------------------------------------------------------

@dataclass
class Figure:
    kind: str  # figure | table
    number: str
    caption: str
    page: int
    rect: pymupdf.Rect
    labels: list[str]


def caption_lines(layout: Layout, idx: int) -> list[Line]:
    """The caption line plus continuation lines directly below it in the same column."""
    ln = layout.lines[idx]
    group = [ln]
    for nxt in layout.lines[idx + 1: idx + 10]:
        prev = group[-1]
        if nxt.page != ln.page or nxt.role in ("heading", "caption", "furniture"):
            break
        overlaps = nxt.x0 < ln.x1 + 2 and nxt.x1 > ln.x0 - 40
        if not overlaps or not (-2 < nxt.y0 - prev.y1 < ln.size * 0.9):
            break
        if abs(nxt.size - ln.size) > 0.8:
            break
        group.append(nxt)
    return group


def caption_text(layout: Layout, idx: int) -> str:
    text = join_lines([l.text for l in caption_lines(layout, idx)])
    return re.sub(CAPTION, lambda m: m.group(3), text, count=1).strip()


def page_columns(lines: list[Line], pw: float, body: float) -> bool:
    """True when the page is laid out in two columns."""
    prose = [l for l in lines if l.role == "body" and abs(l.size - body) < 0.6 and words(l.text) >= 6]
    if not prose:
        return False
    narrow = sum(1 for l in prose if l.x1 < pw * 0.56 or l.x0 > pw * 0.44)
    return narrow / len(prose) > 0.6


def find_figures(doc: pymupdf.Document, layout: Layout) -> list[Figure]:
    figures: list[Figure] = []
    seen: set[tuple[str, str]] = set()
    by_page: dict[int, list[Line]] = defaultdict(list)
    for l in layout.lines:
        by_page[l.page].append(l)
    graphics_cache: dict[int, list[pymupdf.Rect]] = {}

    def graphics(pno: int) -> list[pymupdf.Rect]:
        if pno not in graphics_cache:
            page = doc[pno]
            rects = []
            for d in page.get_drawings():
                r = d["rect"]
                if r.width < 1 and r.height < 1:
                    continue
                if r.width > layout.page_w * 0.95 and r.height > layout.page_h * 0.9:
                    continue  # page border
                r = pymupdf.Rect(r)
                if r.height < 1:  # hairlines are zero-area rects, which never "intersect"
                    r.y0, r.y1 = r.y0 - 0.6, r.y1 + 0.6
                if r.width < 1:
                    r.x0, r.x1 = r.x0 - 0.6, r.x1 + 0.6
                rects.append(r)
            for info in page.get_image_info():
                rects.append(pymupdf.Rect(info["bbox"]))
            graphics_cache[pno] = rects
        return graphics_cache[pno]

    frames_cache: dict[int, list[pymupdf.Rect]] = {}

    def frames(pno: int) -> list[pymupdf.Rect]:
        """Boxes drawn as separate line segments (LaTeX \\fbox, framed figures)."""
        if pno not in frames_cache:
            segs = [g for g in graphics(pno) if (g.width < 2.5 or g.height < 2.5) and max(g.width, g.height) > 40]
            comps: list[list[pymupdf.Rect]] = []
            for sg in segs:
                grown = pymupdf.Rect(sg.x0 - 3, sg.y0 - 3, sg.x1 + 3, sg.y1 + 3)
                hit = [c for c in comps if any(grown.intersects(x) for x in c)]
                merged = [sg]
                for c in hit:
                    merged += c
                    comps.remove(c)
                comps.append(merged)
            out = []
            for c in comps:
                if len(c) >= 3:
                    r = pymupdf.Rect(c[0])
                    for x in c[1:]:
                        r |= x
                    out.append(r)
            frames_cache[pno] = out
        return frames_cache[pno]

    for idx, ln in enumerate(layout.lines):
        if ln.role != "caption":
            continue
        m = CAPTION.match(ln.text)
        kind_word = m.group(1).lower()
        if kind_word.startswith(("algorithm", "listing")):
            continue
        kind = "table" if kind_word.startswith("tab") else "figure"
        key = (kind, m.group(2))
        if key in seen:
            continue
        pno = ln.page
        pw = layout.page_w
        lines = by_page[pno]

        # Which horizontal band does the figure use? Full width if the caption is wide
        # or centred across the page, else the caption's column.
        cap_lines = caption_lines(layout, idx)
        cx0 = min(l.x0 for l in cap_lines)
        cx1 = max(l.x1 for l in cap_lines)
        two_col = page_columns(lines, pw, layout.body_size)
        if not two_col or (cx0 < pw * 0.42 and cx1 > pw * 0.58):
            band = (0.0, pw)
        elif (cx0 + cx1) / 2 < pw / 2:
            band = (0.0, pw * 0.5 + 2)
        else:
            band = (pw * 0.5 - 2, pw)
        col_w = statistics.median([l.x1 - l.x0 for l in lines if l.role == "body" and words(l.text) >= 8] or [pw * 0.4])

        def in_band(r) -> bool:
            return r.x1 > band[0] + 2 and r.x0 < band[1] - 2

        def is_prose(l: Line) -> bool:
            return (
                l.role in ("body", "heading") and abs(l.size - layout.body_size) < 0.6
                and words(l.text) >= 8 and (l.x1 - l.x0) > col_w * 0.7
                and l.x0 >= band[0] - 2 and l.x1 <= band[1] + 2
            )

        def framed(direction: int) -> pymupdf.Rect | None:
            """A drawn box hugging the caption is the figure's own frame: trust it."""
            cap_top = min(l.y0 for l in cap_lines)
            cap_bot = max(l.y1 for l in cap_lines)
            boxes = [g for g in graphics(pno) + frames(pno) if g.width > 80 and g.height > 40 and in_band(g)
                     and g.x0 >= band[0] - 4 and g.x1 <= band[1] + 4
                     and ((direction < 0 and -2 <= cap_top - g.y1 <= 30) or (direction > 0 and -2 <= g.y0 - cap_bot <= 30))]
            if not boxes:
                return None
            r = pymupdf.Rect(boxes[0])
            for g in boxes[1:]:
                r |= g
            # A frame drawn round the caption too would swallow it: keep only the side we want.
            if direction < 0:
                r.y1 = min(r.y1, cap_top - 0.5)
            else:
                r.y0 = max(r.y0, cap_bot + 0.5)
            return r if r.height > 30 else None

        def region(direction: int) -> pymupdf.Rect | None:
            framed_rect = framed(direction)
            if framed_rect is not None:
                return framed_rect
            cap_top = min(l.y0 for l in cap_lines)
            cap_bot = max(l.y1 for l in cap_lines)
            if direction < 0:
                barrier_lines = [l for l in lines if in_band(l.rect) and l.y1 <= cap_top + 1 and (is_prose(l) or l.role == "caption")]
                limit = max((l.y1 for l in barrier_lines), default=layout.page_h * 0.06)
                lo, hi = limit, cap_top
            else:
                barrier_lines = [l for l in lines if in_band(l.rect) and l.y0 >= cap_bot - 1 and (is_prose(l) or l.role in ("caption", "heading"))]
                limit = min((l.y0 for l in barrier_lines), default=layout.page_h * 0.94)
                lo, hi = cap_bot, limit
            if hi - lo < 18:
                return None
            zone = pymupdf.Rect(band[0], lo, band[1], hi)
            parts = [g for g in graphics(pno) if g.intersects(zone) and in_band(g)]
            parts += [l.rect for l in lines if l.rect.intersects(zone) and l.role not in ("furniture", "caption")
                      and not is_prose(l) and l.x0 >= band[0] - 2 and l.x1 <= band[1] + 2]
            if not parts:
                return None
            r = pymupdf.Rect(parts[0])
            for p in parts[1:]:
                r |= p
            r &= zone
            has_graphics = any(g.intersects(zone) for g in graphics(pno))
            if not has_graphics and kind == "figure" and r.height < 40:
                return None
            return r if r.height >= 14 and r.width >= 30 else None

        order = (1, -1) if kind == "table" else (-1, 1)
        rect, side = region(order[0]), order[0]
        if rect is None:
            rect, side = region(order[1]), order[1]
        if rect is None:
            continue
        cap_top = min(l.y0 for l in cap_lines)
        cap_bot = max(l.y1 for l in cap_lines)
        rect = pymupdf.Rect(rect.x0 - 4, rect.y0 - 4, rect.x1 + 4, rect.y1 + 4) & doc[pno].rect
        if side < 0:
            rect.y1 = min(rect.y1, cap_top - 0.5)
        else:
            rect.y0 = max(rect.y0, cap_bot + 0.5)
        labels = []
        for w in doc[pno].get_text("words", clip=rect):
            t = clean(w[4]).strip(".,:;()[]")
            if len(t) >= 2 and not re.fullmatch(r"[\d.,%\-–]+", t) and t not in labels:
                labels.append(t)
        seen.add(key)
        figures.append(Figure(kind, m.group(2), caption_text(layout, idx), pno, rect, labels[:40]))
    figures += uncaptioned_diagrams(doc, layout, figures, graphics)
    return figures[:MAX_FIGURES]


def uncaptioned_diagrams(doc, layout: Layout, figures: list[Figure], graphics) -> list[Figure]:
    """Drawings big enough to be a diagram that no caption claimed (older papers often have none)."""
    found: list[Figure] = []
    last_page = max((l.page for l in layout.lines if l.role != "furniture"), default=doc.page_count - 1)
    for pno in range(min(doc.page_count, last_page + 1)):
        rects = [r for r in graphics(pno)
                 if not (r.height < 2.5 and r.width > layout.page_w * 0.5) and not (r.width < 2.5 and r.height > layout.page_h * 0.5)]
        clusters: list[list[pymupdf.Rect]] = []
        for r in sorted(rects, key=lambda r: (r.y0, r.x0)):
            grown = pymupdf.Rect(r.x0 - 12, r.y0 - 12, r.x1 + 12, r.y1 + 12)
            hit = [c for c in clusters if any(grown.intersects(x) for x in c)]
            merged = [r]
            for c in hit:
                merged += c
                clusters.remove(c)
            clusters.append(merged)
        claimed = [pymupdf.Rect(f.rect.x0 - 10, f.rect.y0 - 10, f.rect.x1 + 10, f.rect.y1 + 10) for f in figures + found if f.page == pno]
        for c in sorted(clusters, key=lambda c: (min(r.y0 for r in c), min(r.x0 for r in c))):
            box = pymupdf.Rect(c[0])
            for r in c[1:]:
                box |= r
            if len(c) < 5 or box.width < 110 or box.height < 55 or any(box.intersects(x) for x in claimed):
                continue
            prose_inside = [l for l in layout.lines if l.page == pno and l.role == "body" and words(l.text) >= 10 and box.contains(l.rect)]
            if prose_inside:
                continue  # a boxed paragraph or a table of text, not a diagram
            for l in layout.lines:  # pull in labels that sit just outside the strokes
                if l.page == pno and l.role not in ("furniture", "caption") and words(l.text) <= 6:
                    near = pymupdf.Rect(box.x0 - 30, box.y0 - 16, box.x1 + 30, box.y1 + 16)
                    if near.contains(l.rect):
                        box |= l.rect
            box = pymupdf.Rect(box.x0 - 4, box.y0 - 4, box.x1 + 4, box.y1 + 4) & doc[pno].rect
            labels = []
            for w in doc[pno].get_text("words", clip=box):
                t = clean(w[4]).strip(".,:;()[]")
                if len(t) >= 2 and not re.fullmatch(r"[\d.,%\-–]+", t) and t not in labels:
                    labels.append(t)
            anchor = Line(pno, box.x0, box.y0, box.x1, box.y1, "", 0, False, False, -1)
            head = ""
            for l in layout.lines:
                if (l.page, l.y0) > (pno, box.y0):
                    break
                if l.role == "heading":
                    head = l.text
            n = len(found) + 1
            found.append(Figure("diagram", f"d{n}", f"Uncaptioned diagram in §{head}" if head else "Uncaptioned diagram",
                                pno, box, labels[:40]))
            if len(found) >= 8:
                return found
    return found


FIG_KIND = [
    ("pseudocode", r"pseudo[- ]?code|listing|procedure|code for|^algorithm \d"),
    ("results", r"latency|throughput|performance|accuracy|loss\b|speed-?up|running time|runtime|perplexity|cdf|"
                r"distribution|comparison|\bvs\.?\b|versus|percent|%|\brate\b|cost|error|scaling|benchmark|"
                r"breakdown|over time|as a function of|curves?\b|results?\b"),
    ("flow", r"flow|sequence|protocol|message|interaction|timeline|lifecycle|steps|execution|workflow"),
    ("architecture", r"architecture|overview|design|system|components?|pipeline|structure|stack|topology|layout|model\b"),
    ("example", r"example|illustrat|sample|instance"),
]


def figure_kind(fig: Figure) -> str:
    if fig.kind == "table":
        return "table"
    if fig.kind == "diagram":
        return "diagram"
    low = fig.caption.lower()
    for name, pat in FIG_KIND:
        if re.search(pat, low):
            return name
    return "diagram"


def mentions(sections: list[Section], fig: Figure) -> list[dict]:
    if fig.kind == "diagram":
        return []
    word = r"(?:Figure|Fig\.?|Figs\.?)" if fig.kind == "figure" else r"(?:Table|Tab\.)"
    pat = re.compile(word + r"\s*" + re.escape(fig.number) + r"(?![\d])", re.I)
    out = []
    for s in sections:
        for p in s.paragraphs:
            for t in sentences(p):
                if pat.search(t) and 5 <= words(t) <= 80:
                    out.append({"section": s.title, "text": t})
    seen = set()
    uniq = []
    for m in out:
        if m["text"] not in seen:
            seen.add(m["text"])
            uniq.append(m)
    return uniq[:4]


# ---------------------------------------------------------------------------
# Generated diagrams (deterministic SVG)
# ---------------------------------------------------------------------------

INK, SOFT, LINE, ACCENT, PAPER, DEEP = "#12151a", "#3a4250", "#d4cec0", "#0a7c8c", "#fffcf6", "#e8e3d6"
SVG_FONT = "IBM Plex Sans, system-ui, sans-serif"
MONO = "IBM Plex Mono, ui-monospace, monospace"


def esc(t: str) -> str:
    return html.escape(t, quote=True)


def wrap(text: str, width: int) -> list[str]:
    out, cur = [], ""
    for w in text.split():
        if len(cur) + len(w) + 1 > width and cur:
            out.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    if cur:
        out.append(cur)
    return out or [""]


LOOP = re.compile(r"^(for|for each|foreach|while|repeat|loop|do)\b", re.I)
BRANCH = re.compile(r"^(if|else if|elif|else|switch|case|upon|on receiv|when)\b", re.I)
END = re.compile(r"^(end\b|end(for|while|if|procedure|function)|until\b|\}|fi$|od$)", re.I)


def arrowhead(x: float, y: float, direction: str, colour: str = ACCENT) -> str:
    pts = {
        "right": [(x, y), (x - 7, y - 4), (x - 7, y + 4)],
        "left": [(x, y), (x + 7, y - 4), (x + 7, y + 4)],
        "down": [(x, y), (x - 4, y - 7), (x + 4, y - 7)],
    }[direction]
    return f'<polygon points="{" ".join(f"{a:.1f},{b:.1f}" for a, b in pts)}" fill="{colour}"/>'


def algo_svg(algo: Algo) -> str:
    """Nested-block structure diagram: loops and branches become framed groups."""
    rows = [(lvl, t) for lvl, t in algo.lines if not END.match(t.strip())][:34]
    width = 640
    y = 16
    parts = []
    stack: list[tuple[int, float, str]] = []  # (level, y_start, kind)

    def close(to_level: int):
        nonlocal y
        while stack and stack[-1][0] >= to_level:
            lvl, y0, kind = stack.pop()
            x = 14 + lvl * 22
            colour = ACCENT if kind == "loop" else SOFT
            parts.insert(0, (
                f'<rect x="{x}" y="{y0:.0f}" width="{width - x - 14}" height="{y - y0 + 4:.0f}" rx="6" '
                f'fill="{ACCENT if kind == "loop" else INK}" fill-opacity="{0.06 if kind == "loop" else 0.03}" '
                f'stroke="{colour}" stroke-width="1.2" stroke-dasharray="{"" if kind == "loop" else "4 3"}"/>'
            ))
            if kind == "loop":
                ay = y - 4
                parts.append(
                    f'<path d="M{width - 34} {ay:.0f} c14 0 14 -22 0 -22" fill="none" stroke="{ACCENT}" stroke-width="1.4"/>'
                    + arrowhead(width - 34, ay - 22, "left")
                )
            y += 8

    for lvl, text in rows:
        close(lvl)  # a row at level L ends every open group at level >= L
        stripped = text.strip()
        kind = "loop" if LOOP.match(stripped) else "branch" if BRANCH.match(stripped) else "step"
        x = 14 + lvl * 22
        lines = wrap(stripped, max(24, int((width - x - 60) / 7.2)))
        h = 12 + 16 * len(lines)
        if kind in ("loop", "branch"):
            stack.append((lvl, y, kind))
            label_y = y + 18
            tag = "loop" if kind == "loop" else "branch"
            parts.append(
                f'<text x="{x + 10}" y="{label_y}" font-family="{MONO}" font-size="12" fill="{ACCENT if kind == "loop" else SOFT}" font-weight="600">'
                + "".join(f'<tspan x="{x + 10}" dy="{0 if i == 0 else 16}">{esc(l)}</tspan>' for i, l in enumerate(lines))
                + "</text>"
            )
            parts.append(f'<text x="{width - 24}" y="{label_y}" text-anchor="end" font-family="{SVG_FONT}" font-size="10" fill="{SOFT}" letter-spacing="0.06em">{tag.upper()}</text>')
            y += h + 4
        else:
            bx = x + 8
            parts.append(f'<rect x="{bx}" y="{y}" width="{width - bx - 22}" height="{h}" rx="4" fill="{PAPER}" stroke="{LINE}"/>')
            parts.append(
                f'<text x="{bx + 10}" y="{y + 18}" font-family="{MONO}" font-size="12" fill="{INK}">'
                + "".join(f'<tspan x="{bx + 10}" dy="{0 if i == 0 else 16}">{esc(l)}</tspan>' for i, l in enumerate(lines))
                + "</text>"
            )
            y += h + 6
    close(0)
    height = int(y + 10)
    defs = (f'<defs><marker id="ah" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">'
            f'<path d="M0 0L10 5L0 10z" fill="{ACCENT}"/></marker></defs>')
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" '
            f'aria-label="{esc(algo.name)} structure">{defs}<rect width="100%" height="100%" fill="#f4f1ea"/>'
            + "".join(parts) + "</svg>")


def map_svg(steps: list[dict]) -> str:
    """Method sections as a numbered pipeline that snakes across rows of three."""
    per_row, box_w, box_h, gap_x, gap_y = 3, 200, 104, 36, 32
    rows = (len(steps) + per_row - 1) // per_row
    cols = min(per_row, len(steps))
    width = cols * box_w + (cols - 1) * gap_x + 32
    height = rows * box_h + (rows - 1) * gap_y + 32

    def pos(i: int) -> tuple[float, float]:
        r, c = divmod(i, per_row)
        if r % 2 == 1:
            c = per_row - 1 - c
        return 16 + c * (box_w + gap_x), 16 + r * (box_h + gap_y)

    parts = []
    for i, step in enumerate(steps):
        x, y = pos(i)
        parts.append(f'<rect x="{x}" y="{y}" width="{box_w}" height="{box_h}" rx="8" fill="{PAPER}" stroke="{INK}" stroke-width="1.2"/>')
        parts.append(f'<circle cx="{x + 18}" cy="{y + 19}" r="10" fill="{ACCENT}"/>'
                     f'<text x="{x + 18}" y="{y + 23}" text-anchor="middle" font-family="{SVG_FONT}" font-size="11" font-weight="600" fill="#fff">{i + 1}</text>')
        title_lines = wrap(step["title"], 22)[:2]
        ty = y + 24
        for j, t in enumerate(title_lines):
            parts.append(f'<text x="{x + 36 if j == 0 else x + 12}" y="{ty}" font-family="{SVG_FONT}" font-size="13" font-weight="600" fill="{INK}">{esc(t)}</text>')
            ty += 17
        subs = step.get("subsections", [])
        sub_lines = wrap(" · ".join(subs), 32)[: (3 if len(title_lines) == 1 else 2)]
        if sub_lines and len(wrap(" · ".join(subs), 32)) > len(sub_lines):
            sub_lines[-1] = sub_lines[-1].rstrip(" ·") + " …"
        sy = ty + 4
        for t in sub_lines:
            parts.append(f'<text x="{x + 12}" y="{sy}" font-family="{SVG_FONT}" font-size="10.5" fill="{SOFT}">{esc(t)}</text>')
            sy += 14
        if step.get("number"):
            parts.append(f'<text x="{x + box_w - 10}" y="{y + box_h - 9}" text-anchor="end" font-family="{MONO}" font-size="10" fill="{SOFT}">§{esc(step["number"])}</text>')
        if i + 1 < len(steps):
            nx, ny = pos(i + 1)
            if ny == y:
                ay = y + box_h / 2
                if nx > x:
                    parts.append(f'<line x1="{x + box_w + 4}" y1="{ay}" x2="{nx - 6}" y2="{ay}" stroke="{ACCENT}" stroke-width="1.6"/>' + arrowhead(nx - 3, ay, "right"))
                else:
                    parts.append(f'<line x1="{x - 4}" y1="{ay}" x2="{nx + box_w + 6}" y2="{ay}" stroke="{ACCENT}" stroke-width="1.6"/>' + arrowhead(nx + box_w + 3, ay, "left"))
            else:
                cx = x + box_w / 2
                parts.append(f'<line x1="{cx}" y1="{y + box_h + 4}" x2="{cx}" y2="{ny - 6}" stroke="{ACCENT}" stroke-width="1.6"/>' + arrowhead(cx, ny - 3, "down"))
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" '
            f'aria-label="Method at a glance"><rect width="100%" height="100%" fill="#f4f1ea"/>' + "".join(parts) + "</svg>")


# ---------------------------------------------------------------------------
# Key terms: "long form (ACRONYM)" definitions
# ---------------------------------------------------------------------------

ACRO = re.compile(r"\b((?:[A-Z]?[a-z]+[- ]){1,6}[A-Za-z]+)\s+\(([A-Z][A-Za-z]*[A-Z]s?)\)")


def key_terms(sections: list[Section]) -> list[dict]:
    found: dict[str, str] = {}
    counts = Counter()
    text = " ".join(p for s in sections for p in s.paragraphs)
    for m in ACRO.finditer(text):
        long, short = m.group(1).strip(), m.group(2)
        letters = re.sub(r"s$", "", short).lower()
        ws = long.split()
        # Trim leading words until initials line up with the acronym.
        for start in range(len(ws)):
            initials = "".join(w[0].lower() for w in re.split(r"[- ]", " ".join(ws[start:])) if w)
            if initials == letters or (initials.startswith(letters[:1]) and len(ws) - start == len(letters)):
                found.setdefault(short, " ".join(ws[start:]))
                break
    for short in found:
        counts[short] = len(re.findall(r"\b" + re.escape(short) + r"\b", text))
    ranked = sorted(found, key=lambda s: (-counts[s], s))
    return [{"term": s, "meaning": found[s], "uses": counts[s]} for s in ranked[:12]]


# ---------------------------------------------------------------------------
# Contributions lists ("Our contributions are: ...")
# ---------------------------------------------------------------------------

def contributions(sections: list[Section]) -> list[str]:
    for s in sections:
        if s.role not in ("intro", "abstract", "front"):
            continue
        for i, p in enumerate(s.paragraphs):
            if re.search(r"\bcontributions?\b|\bin summary\b|\bwe make the following\b", p, re.I):
                items = []
                for q in s.paragraphs[i + 1:i + 8]:
                    if re.match(r"^([•◦▪\-–*]|\(?\d+\)|\(?[a-z]\))\s+", q) or re.match(r"^(We|Our|A|An|The)\b", q):
                        items.append(re.sub(r"^([•◦▪\-–*]|\(?\d+\)|\(?[a-z]\))\s+", "", q))
                    else:
                        break
                bullets = [b for b in items if 6 <= words(b) <= 90]
                if len(bullets) >= 2:
                    return [first_sentences(b, 2) for b in bullets[:6]]
                inline = re.split(r"\s(?:\(\d+\)|\(?[ivx]+\))\s", p)
                if len(inline) >= 3:
                    return [clean(x).rstrip(";,. ") for x in inline[1:7] if words(x) >= 4]
                for t in sentences(p):
                    if re.search(r"\bcontributions? (of this (work|paper)|are|is)\b", t, re.I) and 8 <= words(t) <= 70:
                        return [t]
    return []


def first_sentences(text: str, n: int) -> str:
    return " ".join(sentences(text)[:n])


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------

ARXIV_ID = re.compile(r"(?:arxiv\.org/(?:abs|pdf)/|^arxiv:|^)(\d{4}\.\d{4,5}|[a-z\-]+(?:\.[A-Z]{2})?/\d{7})(v\d+)?(?:\.pdf)?$", re.I)


def http_get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def arxiv_meta(arxiv_id: str) -> dict:
    xml = http_get(f"https://export.arxiv.org/api/query?id_list={arxiv_id}")
    return parse_arxiv_atom(xml)


def parse_arxiv_atom(xml: bytes) -> dict:
    ns = {"a": "http://www.w3.org/2005/Atom", "x": "http://arxiv.org/schemas/atom"}
    root = ET.fromstring(xml)
    entry = root.find("a:entry", ns)
    if entry is None:
        return {}
    get = lambda tag: clean(entry.findtext(tag, default="", namespaces=ns))
    return {
        "title": get("a:title"),
        "abstract": get("a:summary"),
        "authors": [clean(a.findtext("a:name", default="", namespaces=ns)) for a in entry.findall("a:author", ns)],
        "published": get("a:published")[:10],
        "categories": [c.get("term") for c in entry.findall("a:category", ns) if c.get("term")],
    }


def resolve(source: str) -> tuple[bytes, dict]:
    """Return (pdf bytes, metadata) for an arXiv id/URL, a PDF URL, or a local path."""
    m = ARXIV_ID.search(source.strip())
    if m and not Path(source).exists():
        aid = m.group(1)
        meta = {}
        try:
            meta = arxiv_meta(aid)
        except Exception as err:  # metadata is a nicety; the PDF is what matters
            print(f"  arXiv metadata failed: {err}", file=sys.stderr)
        pdf = http_get(f"https://arxiv.org/pdf/{aid}")
        meta.update({"arxiv": aid, "url": f"https://arxiv.org/abs/{aid}", "pdf": f"https://arxiv.org/pdf/{aid}"})
        meta.setdefault("slug", slugify(aid))
        return pdf, meta
    if re.match(r"^https?://", source):
        return http_get(source), {"url": source, "pdf": source}
    path = Path(source).expanduser()
    return path.read_bytes(), {}


# ---------------------------------------------------------------------------
# The digest
# ---------------------------------------------------------------------------

def digest(pdf_bytes: bytes, meta: dict, out_dir: Path) -> dict:
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    layout = classify(doc, read_lines(doc))
    sections = build_sections(layout)
    sents = all_sentences(sections)
    used: set[str] = set()
    head = (meta.get("title") or layout.title or "").split(":")[0].strip()
    SYSTEM_NAME[:] = [head] if 0 < words(head) <= 3 else []

    abstract_sec = next((s for s in sections if s.role == "abstract"), None)
    abstract = " ".join(abstract_sec.paragraphs) if abstract_sec and abstract_sec.paragraphs else meta.get("abstract", "")
    abs_sents = [s for s in sentences(abstract) if words(s) >= 5]

    tldr = []
    if abs_sents:
        tldr.append(abs_sents[0])
        core_in_abs = [s for s in abs_sents[1:] if score(Sent(s, "abstract", "", 0), "core") >= 4]
        if core_in_abs:
            tldr.append(core_in_abs[0])
        elif len(abs_sents) > 1 and words(abs_sents[0]) < 30:
            tldr.append(abs_sents[1])
    used.update(tldr)

    core = pick(sents, "core", 4, 5.0, used)
    problem = pick(sents, "problem", 3, 4.5, used, {"abstract", "intro", "background"})
    benefits = pick(sents, "benefit", 6, 5.0, used, {"abstract", "intro", "evaluation", "conclusion", "method"})
    limits = pick(sents, "limitation", 4, 4.0, used, {"limitations", "conclusion", "evaluation", "method", "background"})

    # How it works: one best sentence per method section, in paper order.
    how = []
    method_secs = [s for s in sections if s.role == "method"]
    for s in method_secs:
        local = [x for x in sents if x.section == s.title and x.text not in used]
        if not local:
            continue
        ranked = sorted(local, key=lambda x: (-(score(x, "how") + score(x, "core") * 0.5), x.pos))
        best = ranked[0]
        if score(best, "how") + score(best, "core") * 0.5 < 2.5:
            best = local[0]  # a section's opening sentence is its thesis
        used.add(best.text)
        how.append({"section": s.title, "number": s.number, "text": best.text})
    how = how[:12]

    figs = find_figures(doc, layout)
    algos = merge_algos(find_algorithms(layout), algos_from_figures(layout, figs))

    out_dir.mkdir(parents=True, exist_ok=True)
    for old in list(out_dir.glob("fig-*.png")) + list(out_dir.glob("algo-*.svg")) + list(out_dir.glob("map.svg")):
        old.unlink()

    fig_out = []
    for fig in figs:
        prefix = {"table": "t", "diagram": ""}.get(fig.kind, "f")
        name = f"fig-{prefix}{fig.number}.png"
        pix = doc[fig.page].get_pixmap(clip=fig.rect, dpi=FIG_DPI)
        pix.save(out_dir / name)
        kind = figure_kind(fig)
        ms = mentions(sections, fig)
        fig_out.append({
            "kind": fig.kind,
            "number": fig.number,
            "label": {"table": f"Table {fig.number}", "diagram": f"Diagram {fig.number[1:]}"}.get(fig.kind, f"Figure {fig.number}"),
            "caption": fig.caption,
            "type": kind,
            "page": fig.page + 1,
            "image": name,
            "width": pix.width,
            "height": pix.height,
            "labels": fig.labels if kind in ("architecture", "flow", "diagram", "example") else [],
            "mentions": ms,
        })

    algo_out = []
    for i, a in enumerate(algos, 1):
        name = f"algo-{i}.svg"
        (out_dir / name).write_text(algo_svg(a), encoding="utf-8")
        algo_out.append({
            "name": a.name,
            "caption": a.caption,
            "page": a.page + 1,
            "lines": [{"indent": lvl, "text": t} for lvl, t in a.lines],
            "diagram": name,
            "loops": sum(1 for _, t in a.lines if LOOP.match(t.strip())),
            "branches": sum(1 for _, t in a.lines if BRANCH.match(t.strip())),
        })

    def with_subs(top_level: int) -> list[dict]:
        out = []
        for s in method_secs:
            if s.level == top_level:
                out.append({"title": s.title, "number": s.number, "subsections": []})
            elif s.level == top_level + 1 and out:
                out[-1]["subsections"].append(s.title)
        return out

    steps = with_subs(1)
    if len(steps) <= 1:
        steps = with_subs(2)
    steps = steps[:9]
    has_map = len(steps) >= 2
    if has_map:
        (out_dir / "map.svg").write_text(map_svg(steps), encoding="utf-8")

    title = meta.get("title") or layout.title or (doc.metadata or {}).get("title") or "Untitled paper"
    authors = meta.get("authors") or authors_from_front(layout, title)
    word_count = sum(words(p) for s in sections for p in s.paragraphs)

    result = {
        "digestVersion": DIGEST_VERSION,
        "slug": meta.get("slug") or slugify(title),
        "title": clean(title),
        "authors": authors,
        "published": meta.get("published", ""),
        "categories": meta.get("categories", []),
        "url": meta.get("url", ""),
        "pdf": meta.get("pdf", ""),
        "arxiv": meta.get("arxiv", ""),
        "pages": doc.page_count,
        "readingMinutes": max(1, round(word_count / 230)),
        "abstract": abstract,
        "tldr": tldr,
        "problem": [s.text for s in problem],
        "coreIdea": [s.text for s in core],
        "contributions": contributions(sections),
        "howItWorks": how,
        "methodMap": "map.svg" if has_map else "",
        "methodSteps": steps if has_map else [],
        "algorithms": algo_out,
        "benefits": [s.text for s in benefits],
        "limitations": [s.text for s in limits],
        "keyTerms": key_terms(sections),
        "figures": fig_out,
        "outline": [
            {"title": s.title, "number": s.number, "level": s.level, "role": s.role}
            for s in sections if s.role not in ("front",)
        ],
    }
    return result


def authors_from_front(layout: Layout, title: str) -> list[str]:
    names: list[str] = []
    kept = []
    for l in layout.lines:
        if l.page > 0:
            break
        if l.role != "byline":
            continue
        if re.search(r"@|https?:|www\.|universit|institut|\binc\b|\.com|\blab|college|school|department|"
                     r"\b(19|20)\d\d\b|corporation|research|january|february|march|april|may |june|july|"
                     r"august|september|october|november|december", l.text, re.I):
            continue
        kept.append(l.text)
    # A wrapped author list continues on the next line after a trailing comma or "and".
    merged: list[str] = []
    for t in kept:
        dangling = merged and "," in merged[-1] and len(merged[-1].rsplit(",", 1)[1].split()) == 1
        if merged and (re.search(r"(,|\band)\s*$", merged[-1]) or dangling):
            merged[-1] += " " + t
        else:
            merged.append(t)
    for line in merged:
        if re.search(r"\d{4,}", line):
            continue  # postcodes, phone numbers
        line = re.sub(r"[\d*†‡§¶]+(?=\s|,|$)", "", line)
        for n in re.split(r",|\band\b|;|\s{3,}", line):
            n = n.strip(" .")
            if re.fullmatch(r"[A-Z][\w.'\-]*(?: (?:van|von|de|der|da|di|le)?\s?[A-Z][\w.'\-]*){1,3}", n) and len(n) > 3 \
                    and not re.search(r"\b(Inc|Corp|Ltd|ASA|LLC|Labs?|Group|Search|Transfer|Science|Computer|Department|Research)\b", n):
                names.append(" ".join(w.capitalize() if len(w) > 2 else w for w in n.split()) if n.isupper() else n)
    return names[:20]


# ---------------------------------------------------------------------------
# Index + CLI
# ---------------------------------------------------------------------------

def load_index() -> dict:
    if INDEX.exists():
        return json.loads(INDEX.read_text(encoding="utf-8"))
    return {"papers": []}


def save_paper(result: dict, added: str) -> None:
    out_dir = PAPERS_DIR / result["slug"]
    index = load_index()
    existing = {p["slug"]: p for p in index["papers"]}
    prev = existing.get(result["slug"], {})
    result["addedAt"] = prev.get("addedAt") or added
    (out_dir / "paper.json").write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    existing[result["slug"]] = {
        "slug": result["slug"],
        "title": result["title"],
        "authors": result["authors"][:6],
        "published": result["published"],
        "addedAt": result["addedAt"],
        "tldr": result["tldr"][0] if result["tldr"] else "",
        "readingMinutes": result["readingMinutes"],
        "figures": len(result["figures"]),
        "algorithms": len(result["algorithms"]),
        "url": result["url"],
        "tags": result.get("tags", []),
        "topic": result.get("topic", ""),
        "order": result.get("order", 0),
    }
    papers = sorted(existing.values(), key=lambda p: (p["addedAt"], p["slug"]), reverse=True)
    INDEX.write_text(json.dumps({"papers": papers}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def retag(slug: str, tags: list[str], topic: str, order: int) -> None:
    """Keep index.json in step with queue.txt for papers that are already digested."""
    index = load_index()
    changed = False
    for p in index["papers"]:
        if p["slug"] == slug:
            for k, v in (("tags", tags), ("topic", topic), ("order", order)):
                if p.get(k) != v:
                    p[k] = v
                    changed = True
    if changed:
        INDEX.write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def parse_queue() -> list[dict]:
    """queue.txt: one paper per line — `source [slug=...] [tags=a,b] [added=YYYY-MM-DD]`."""
    items = []
    if not QUEUE.exists():
        return items
    topic = ""
    for raw in QUEUE.read_text(encoding="utf-8").splitlines():
        heading = re.match(r"^\s*\[(.+?)\]\s*$", raw)
        if heading:  # "[Distributed systems]" starts a topic group
            topic = heading.group(1).strip()
            continue
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        item = {"source": parts[0], "topic": topic, "order": len(items) + 1}
        for p in parts[1:]:
            if "=" in p:
                k, v = p.split("=", 1)
                item[k] = v
        items.append(item)
    return items


_last_arxiv = 0.0


def run_one(source: str, slug: str | None, url: str | None, tags: list[str], added: str, force: bool,
            topic: str = "", order: int = 0) -> bool:
    global _last_arxiv
    m = ARXIV_ID.search(source.strip())
    is_arxiv = bool(m) and not Path(source).exists()
    guess = slug or (slugify(m.group(1)) if is_arxiv else None)
    existing = PAPERS_DIR / guess / "paper.json" if guess else None
    current = False
    if existing and existing.exists():
        try:
            current = json.loads(existing.read_text(encoding="utf-8")).get("digestVersion") == DIGEST_VERSION
        except ValueError:
            current = False
    if current and not force:
        retag(guess, tags, topic, order)
        print(f"skip {source} (already digested as {guess})")
        return True
    if is_arxiv:  # arXiv asks for a few seconds between automated requests
        import time
        wait = 3.5 - (time.monotonic() - _last_arxiv)
        if wait > 0:
            time.sleep(wait)
        _last_arxiv = time.monotonic()
    print(f"digest {source}")
    pdf, meta = resolve(source)
    # Keep the PDF (uncommitted) so explain.py doesn't download it again in the same run.
    cache = ROOT / ".cache" / "papers"
    cache.mkdir(parents=True, exist_ok=True)
    (cache / f"{slug or meta.get('slug') or guess or 'paper'}.pdf").write_bytes(pdf)
    if slug:
        meta["slug"] = slug
    if url:
        meta["url"] = url
        meta.setdefault("pdf", url)
    tmp = PAPERS_DIR / ".work"
    result = digest(pdf, meta, tmp)
    result["tags"] = tags
    result["topic"] = topic
    result["order"] = order
    final = PAPERS_DIR / result["slug"]
    final.mkdir(parents=True, exist_ok=True)
    for old in final.iterdir():
        if old.is_file():
            old.unlink()
    for f in sorted(tmp.iterdir()):
        f.rename(final / f.name)
    tmp.rmdir()
    save_paper(result, added)
    print(f"  -> data/papers/{result['slug']}/  ({len(result['figures'])} figures, "
          f"{len(result['algorithms'])} algorithms, {len(result['howItWorks'])} method steps)")
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", nargs="?", help="arXiv id/URL, PDF URL, or local PDF path")
    ap.add_argument("--slug")
    ap.add_argument("--url", help="canonical link for the paper (for local PDFs)")
    ap.add_argument("--tags", default="", help="comma-separated tags")
    ap.add_argument("--added", default="", help="date added (YYYY-MM-DD); defaults to today")
    ap.add_argument("--queue", action="store_true", help="digest every entry in data/papers/queue.txt")
    ap.add_argument("--force", action="store_true", help="re-digest even if already present")
    args = ap.parse_args()

    from datetime import date
    today = args.added or date.today().isoformat()
    PAPERS_DIR.mkdir(parents=True, exist_ok=True)

    if args.queue:
        ok = True
        for item in parse_queue():
            try:
                run_one(item["source"], item.get("slug"), item.get("url"),
                        [t for t in item.get("tags", "").split(",") if t], item.get("added", today), args.force,
                        item.get("topic", ""), item["order"])
            except Exception as err:
                ok = False
                print(f"  failed: {item['source']}: {err}", file=sys.stderr)
        return 0 if ok else 1
    if not args.source:
        ap.error("give a source or --queue")
    run_one(args.source, args.slug, args.url, [t for t in args.tags.split(",") if t], today, True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
