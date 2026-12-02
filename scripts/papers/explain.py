#!/usr/bin/env python3
"""Plain-English explanations for EnggReads paper digests, grounded and checked.

The extractive digest (digest.py) stays the source of truth. This step asks
Gemini to explain what the digest found — the overall idea, how the method
works, the intuition behind each algorithm, and what each figure shows — but
every sentence it writes must cite the paper sentences it rests on, by ID.

A checker then drops anything that:
  * cites no source, or a source ID that doesn't exist,
  * uses a number that isn't in the sentences it cites,
  * names a technical term (CamelCase, ACRONYM, hyphenated-name) that never
    appears in the paper,
  * refers to a figure or algorithm the digest doesn't have.

Only checked explanations and the quotes they cite are saved, to
data/papers/<slug>/explain.json. The paper's full text is used in memory only
and never committed.

Usage:
  GEMINI_API_KEY=... python scripts/papers/explain.py            # all papers that need it
  GEMINI_API_KEY=... python scripts/papers/explain.py --only lora,zero
  python scripts/papers/explain.py --force                       # redo everything
Env:
  GEMINI_API_KEY   required (free key from Google AI Studio)
  GEMINI_MODEL     optional; otherwise the newest stable "gemini-X.Y-flash" is used
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import digest as D  # noqa: E402

import pymupdf  # noqa: E402

EXPLAIN_VERSION = 1
API = "https://generativelanguage.googleapis.com/v1beta"
CACHE = D.ROOT / ".cache" / "papers"
MAX_SOURCE_CHARS = 110_000  # ~28k tokens: plenty of room inside free-tier limits
PAUSE = 7.0  # seconds between papers, to stay under free-tier requests/minute

SKIP_ROLES = {"front", "meta", "references", "ack", "appendix", "related"}
ROLE_PRIORITY = {"abstract": 0, "intro": 1, "method": 2, "background": 3, "conclusion": 4,
                 "limitations": 5, "evaluation": 6}


# ---------------------------------------------------------------------------
# Source material, with stable IDs
# ---------------------------------------------------------------------------

def load_pdf(paper: dict) -> bytes:
    cached = CACHE / f"{paper['slug']}.pdf"
    if cached.exists():
        return cached.read_bytes()
    url = paper.get("pdf") or paper.get("url")
    if not url:
        raise RuntimeError("no PDF link in paper.json")
    if paper.get("arxiv"):
        url = f"https://arxiv.org/pdf/{paper['arxiv']}"
    data = D.http_get(url)
    CACHE.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(data)
    return data


def build_source(paper: dict, pdf: bytes) -> tuple[list[dict], str]:
    """Number every usable sentence. Returns (snippets, prompt text)."""
    doc = pymupdf.open(stream=pdf, filetype="pdf")
    layout = D.classify(doc, D.read_lines(doc))
    sections = D.build_sections(layout)

    rows: list[dict] = []
    if paper.get("abstract") and not any(s.role == "abstract" for s in sections):
        for t in D.sentences(paper["abstract"]):
            rows.append({"section": "Abstract", "role": "abstract", "text": t})
    for s in sections:
        if s.role in SKIP_ROLES:
            continue
        label = f"§{s.number} {s.title}".strip() if s.number else s.title
        for p in s.paragraphs:
            for t in D.sentences(p):
                if D.words(t) >= 4:
                    rows.append({"section": label, "role": s.role, "text": t})

    # Keep within budget: drop lowest-priority sections' sentences from the end first.
    def size(rs):
        return sum(len(r["text"]) + 24 for r in rs)
    if size(rows) > MAX_SOURCE_CHARS:
        order = sorted(range(len(rows)), key=lambda i: (ROLE_PRIORITY.get(rows[i]["role"], 7), i))
        keep, total = set(), 0
        for i in order:
            total += len(rows[i]["text"]) + 24
            if total > MAX_SOURCE_CHARS:
                break
            keep.add(i)
        rows = [r for i, r in enumerate(rows) if i in keep]

    snippets = []
    for i, r in enumerate(rows, 1):
        snippets.append({"id": f"S{i}", **r})
    for a_i, a in enumerate(paper.get("algorithms", []), 1):
        code = "\n".join(f"{'  ' * l['indent']}{l['text']}" for l in a["lines"])
        snippets.append({"id": f"ALG{a_i}", "section": a["name"], "role": "algorithm",
                         "text": f"{a['name']}: {a.get('caption', '')}\n{code}"})
    for f in paper.get("figures", []):
        fid = "FIG-" + re.sub(r"\W+", "", f["label"])
        text = f"{f['label']}: {f['caption']}"
        if f.get("labels"):
            text += f"\nLabels drawn in it: {', '.join(f['labels'][:30])}"
        snippets.append({"id": fid, "section": f["label"], "role": "figure", "text": text})
        for m_i, m in enumerate(f.get("mentions", []), 1):
            snippets.append({"id": f"{fid}-M{m_i}", "section": m["section"], "role": "figure-mention", "text": m["text"]})

    lines = []
    current = None
    for sn in snippets:
        if sn["section"] != current:
            current = sn["section"]
            lines.append(f"\n## {current}")
        lines.append(f"[{sn['id']}] {sn['text']}")
    return snippets, "\n".join(lines)


# ---------------------------------------------------------------------------
# Gemini
# ---------------------------------------------------------------------------

def api(path: str, key: str, body: dict | None = None, timeout: int = 180) -> dict:
    req = urllib.request.Request(
        f"{API}/{path}",
        data=json.dumps(body).encode() if body is not None else None,
        headers={"x-goog-api-key": key, "Content-Type": "application/json"},
        method="POST" if body is not None else "GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def candidate_models(key: str) -> list[str]:
    """Free-tier quotas are per model, so keep every usable Flash model as a fallback.

    Order: GEMINI_MODEL if set, then gemini-X.Y-flash newest first, then
    gemini-X.Y-flash-lite newest first, then the -latest aliases.
    """
    models, token = [], None
    while True:
        res = api(f"models?pageSize=200{f'&pageToken={token}' if token else ''}", key)
        models += res.get("models", [])
        token = res.get("nextPageToken")
        if not token:
            break
    flash, lite = [], []
    names = set()
    for m in models:
        if "generateContent" not in m.get("supportedGenerationMethods", []):
            continue
        name = m.get("name", "").removeprefix("models/")
        names.add(name)
        found = re.fullmatch(r"gemini-(\d+(?:\.\d+)?)-flash(-lite)?", name)
        if found:
            version = tuple(int(x) for x in found.group(1).split("."))
            (lite if found.group(2) else flash).append((version, name))
    order = [n for _, n in sorted(flash, reverse=True)] + [n for _, n in sorted(lite, reverse=True)]
    order += [a for a in ("gemini-flash-latest", "gemini-flash-lite-latest") if a in names]
    pinned = os.environ.get("GEMINI_MODEL", "").removeprefix("models/").strip()
    if pinned:
        order = [pinned] + [n for n in order if n != pinned]
    if not order:
        raise RuntimeError("no Gemini Flash model is available to this key; set GEMINI_MODEL")
    return order


class OutOfModels(Exception):
    """Every model is out of free quota or unavailable for this run."""


ITEM = {"type": "OBJECT", "properties": {
    "text": {"type": "STRING"},
    "evidence": {"type": "ARRAY", "items": {"type": "STRING"}},
}, "required": ["text", "evidence"]}

SCHEMA = {"type": "OBJECT", "properties": {
    "summary": {"type": "ARRAY", "items": ITEM},
    "whyItMatters": {"type": "ARRAY", "items": ITEM},
    "steps": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
        "title": {"type": "STRING"}, **ITEM["properties"]}, "required": ["title", "text", "evidence"]}},
    "algorithms": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
        "name": {"type": "STRING"}, **ITEM["properties"]}, "required": ["name", "text", "evidence"]}},
    "figures": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
        "label": {"type": "STRING"}, **ITEM["properties"]}, "required": ["label", "text", "evidence"]}},
}, "required": ["summary", "whyItMatters", "steps", "algorithms", "figures"]}

INSTRUCTIONS = """You explain research papers to a software engineer who knows the basics of
systems and ML but has not read this paper. Use plain, concrete English. Explain mechanisms
(what happens, in what order, and why it works), not hype.

Rules — breaking any of them gets your sentence deleted:
1. Use ONLY the numbered source sentences below. Do not add facts from memory, even true ones.
2. Every item's "evidence" lists the IDs (like "S12", "ALG1", "FIG-Figure3") of the source
   sentences that support it. Cite only IDs that appear below.
3. Every number you write must appear in the sentences you cite.
4. Do not quote long passages; explain in your own words. 1-3 sentences per item.
5. If the source does not support an explanation, leave it out. Empty lists are fine.

Return JSON:
- summary: 2-3 items. What the paper does and the core idea, as a newcomer should hear it first.
- whyItMatters: 1-3 items. The concrete problem it removes or the gain it claims.
- steps: 3-7 items in the order the method works. "title" is a short name for the step.
- algorithms: one item per algorithm listed (use its exact name, e.g. "Algorithm 1"): the
  intuition behind it, i.e. what it is trying to do and the key trick.
- figures: one item per figure or table worth explaining (use its exact label, e.g.
  "Figure 3"): what the reader should take away from it."""


def call_gemini(key: str, pool: dict, paper: dict, source: str) -> tuple[dict, str]:
    """Try models in order; skip ones that are overloaded or out of quota. Returns (json, model)."""
    prompt = (f"{INSTRUCTIONS}\n\nPaper: {paper['title']}\n"
              f"Algorithms in the digest: {', '.join(a['name'] for a in paper.get('algorithms', [])) or 'none'}\n"
              f"Figures in the digest: {', '.join(f['label'] for f in paper.get('figures', [])) or 'none'}\n"
              f"\n# Source sentences\n{source}")
    for model in pool["order"]:
        if model in pool["out"]:
            continue
        body = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json", "responseSchema": SCHEMA},
        }
        for attempt in range(2):
            try:
                res = api(f"models/{model}:generateContent", key, body, timeout=150)
            except urllib.error.HTTPError as err:
                detail = err.read().decode(errors="replace")
                short = re.sub(r"\s+", " ", detail)[:700]
                if err.code == 400 and "responseSchema" in body["generationConfig"] and "schema" in detail.lower():
                    body["generationConfig"].pop("responseSchema")  # JSON mode without a schema
                    continue
                if err.code == 503 and attempt == 0:
                    log(f"  {model}: overloaded, retrying once in 15s")
                    time.sleep(15)
                    continue
                if err.code == 429 and ("PerMinute" in detail or "per minute" in detail.lower()) and attempt == 0:
                    log(f"  {model}: per-minute limit, waiting 60s")
                    time.sleep(60)
                    continue
                log(f"  {model}: giving up on this model for the run ({err.code}) {short}")
                pool["out"].add(model)
                break
            except (TimeoutError, OSError) as err:
                log(f"  {model}: {err}; trying the next model")
                pool["out"].add(model)
                break
            parts = res.get("candidates", [{}])[0].get("content", {}).get("parts", [])
            text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
            try:
                return json.loads(text), model
            except ValueError:
                log(f"  {model}: returned unreadable JSON; trying the next model")
                break
    raise OutOfModels("every Gemini model is out of free quota or unavailable right now")


def log(msg: str) -> None:
    print(msg, flush=True)


# ---------------------------------------------------------------------------
# The checker
# ---------------------------------------------------------------------------

NUMBER = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)*")
TERM = re.compile(r"\b(?:[A-Z]{2,}[A-Za-z0-9]*|[A-Z][a-z]+[A-Z][A-Za-z0-9]*|[A-Za-z]+-\d+[A-Za-z0-9]*)\b")
COMMON_TERMS = {"API", "CPU", "GPU", "I/O", "IO", "JSON", "SQL", "OS", "RAM", "US", "UK", "AI", "ML", "OK"}


def normal(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("’", "'").lower())


def check(raw: dict, snippets: list[dict], paper: dict) -> tuple[dict, dict]:
    by_id = {s["id"]: s for s in snippets}
    whole = normal(" ".join(s["text"] for s in snippets) + " " + paper["title"] + " " + paper.get("abstract", ""))
    algo_names = {a["name"].lower(): a["name"] for a in paper.get("algorithms", [])}
    fig_labels = {re.sub(r"\s+", " ", f["label"].lower()): f["label"] for f in paper.get("figures", [])}
    stats = {"kept": 0, "dropped": 0, "reasons": {}}

    def drop(reason: str):
        stats["dropped"] += 1
        stats["reasons"][reason] = stats["reasons"].get(reason, 0) + 1

    def ok(item: dict) -> dict | None:
        text = re.sub(r"\s+", " ", str(item.get("text", ""))).strip()
        ids = [i.strip().strip("[]") for i in item.get("evidence", []) if isinstance(i, str)]
        ids = list(dict.fromkeys(i for i in ids if i))
        if not text or D.words(text) > 90:
            drop("empty or too long")
            return None
        if not ids:
            drop("no evidence")
            return None
        if any(i not in by_id for i in ids):
            drop("unknown evidence id")
            return None
        cited = normal(" ".join(by_id[i]["text"] for i in ids))
        cited_digits = re.sub(r"[,\s]", "", cited)
        for n in NUMBER.findall(text):
            if n.replace(",", "") not in cited_digits:
                drop("number not in cited sources")
                return None
        for term in TERM.findall(text):
            if term in COMMON_TERMS:
                continue
            if term.lower() not in whole:
                drop("term not in paper")
                return None
        stats["kept"] += 1
        return {
            "text": text,
            "quotes": [{"id": i, "section": by_id[i]["section"], "text": by_id[i]["text"][:600]} for i in ids],
        }

    out = {"summary": [], "whyItMatters": [], "steps": [], "algorithms": [], "figures": []}
    for key, limit in (("summary", 3), ("whyItMatters", 3)):
        for item in (raw.get(key) or [])[:limit]:
            good = ok(item)
            if good:
                out[key].append(good)
    for item in (raw.get("steps") or [])[:8]:
        title = re.sub(r"\s+", " ", str(item.get("title", ""))).strip()[:80]
        good = ok(item)
        if good and title:
            out["steps"].append({"title": title, **good})
    for item in raw.get("algorithms") or []:
        name = algo_names.get(str(item.get("name", "")).strip().lower())
        if not name:
            drop("unknown algorithm")
            continue
        good = ok(item)
        if good:
            out["algorithms"].append({"name": name, **good})
    for item in raw.get("figures") or []:
        label = fig_labels.get(re.sub(r"\s+", " ", str(item.get("label", "")).strip().lower()))
        if not label:
            drop("unknown figure")
            continue
        good = ok(item)
        if good:
            out["figures"].append({"label": label, **good})
    return out, stats


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------

def needs_explaining(paper: dict, path: Path, force: bool) -> bool:
    if force or not path.exists():
        return True
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return True
    return old.get("explainVersion") != EXPLAIN_VERSION or old.get("digestVersion") != paper.get("digestVersion")


def upgradable(out_path: Path, pool: dict) -> list[str]:
    """Models ranked above the one that wrote the current explanation (empty if it's the best)."""
    try:
        old = json.loads(out_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    order = pool["order"]
    rank = order.index(old.get("model")) if old.get("model") in order else len(order)
    tried = set(old.get("upgradeTried", []))  # better models that already lost to this explanation
    return [m for m in order[:rank] if m not in tried]


def explain_one(key: str, pool: dict, slug: str, force: bool, upgrade: bool = False) -> str:
    paper_path = D.PAPERS_DIR / slug / "paper.json"
    out_path = D.PAPERS_DIR / slug / "explain.json"
    paper = json.loads(paper_path.read_text(encoding="utf-8"))
    use = pool
    old_kept = None
    if not needs_explaining(paper, out_path, force):
        better = upgradable(out_path, pool) if upgrade else []
        if not [m for m in better if m not in pool["out"]]:
            return "current"
        use = {"order": better, "out": pool["out"]}  # shares the run's list of spent models
        old_kept = json.loads(out_path.read_text(encoding="utf-8")).get("checks", {}).get("kept", 0)
    snippets, source = build_source(paper, load_pdf(paper))
    raw, model = call_gemini(key, use, paper, source)
    checked, stats = check(raw, snippets, paper)
    if old_kept is not None and stats["kept"] < 0.6 * old_kept:
        old = json.loads(out_path.read_text(encoding="utf-8"))
        old["upgradeTried"] = sorted(set(old.get("upgradeTried", [])) | {model})
        out_path.write_text(json.dumps(old, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return f"kept the existing explanation ({model} passed only {stats['kept']} checks vs {old_kept})"
    result = {
        "explainVersion": EXPLAIN_VERSION,
        "digestVersion": paper.get("digestVersion"),
        "model": model,
        "checks": stats,
        **checked,
    }
    out_path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    index = D.load_index()
    for p in index["papers"]:
        if p["slug"] == slug:
            p["explained"] = bool(checked["summary"] or checked["steps"])
    D.INDEX.write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return f"{model}: kept {stats['kept']}, dropped {stats['dropped']} {stats['reasons'] or ''}".strip()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", default="", help="comma-separated slugs")
    ap.add_argument("--force", action="store_true", help="redo even current explanations")
    ap.add_argument("--limit", type=int, default=0, help="explain at most N papers this run")
    ap.add_argument("--max-minutes", type=float, default=40, help="stop starting new papers after this long")
    ap.add_argument("--upgrade", action="store_true",
                    help="also redo explanations written by a weaker model, using only better models")
    args = ap.parse_args()

    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        print("GEMINI_API_KEY is not set; skipping explanations (the extractive digests are unaffected).")
        return 0
    pool = {"order": candidate_models(key), "out": set()}
    log(f"models, in order: {', '.join(pool['order'])}")

    slugs = [p["slug"] for p in sorted(D.load_index()["papers"], key=lambda p: p.get("order", 0))]
    if args.only:
        wanted = {s.strip() for s in args.only.split(",") if s.strip()}
        slugs = [s for s in slugs if s in wanted]
    started = time.monotonic()
    done = failed = 0
    upgrading = args.upgrade
    for slug in slugs:
        if args.limit and done >= args.limit:
            break
        if (time.monotonic() - started) / 60 > args.max_minutes:
            log(f"stopping after {args.max_minutes} minutes; the rest are picked up next run")
            break
        try:
            note = explain_one(key, pool, slug, args.force, upgrade=upgrading)
        except OutOfModels as err:
            if not needs_explaining(json.loads((D.PAPERS_DIR / slug / "paper.json").read_text(encoding="utf-8")),
                                    D.PAPERS_DIR / slug / "explain.json", args.force):
                log(f"  no better model is free right now; keeping existing explanations from here on")
                upgrading = False
                continue
            log(f"stopping: {err}. The rest are picked up on a later run, after quotas reset.")
            break
        except Exception as err:  # one bad paper shouldn't stop the rest
            failed += 1
            log(f"  failed: {slug}: {err}")
            continue
        if note == "current":
            continue
        done += 1
        log(f"explained {slug} with {note}")
        time.sleep(PAUSE)
    log(f"done: {done} explained, {failed} failed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
