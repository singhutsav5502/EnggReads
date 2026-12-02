# EnggReads

A quiet, mobile-first reading list of company **internal engineering** blogs — how teams actually build, operate, and scale systems (infra, SRE, platform, data pipelines, architecture, incident writeups) — plus **research papers, digested**.

Posts stay on each company's site. EnggReads indexes public RSS/Atom feeds.

Live at **[utsv.work/reads](https://utsv.work/reads/)**. The old `singhutsav5502.github.io/EnggReads/` URL redirects there.

## Paper digests

`scripts/papers/digest.py` reads a paper and writes a structured digest — **deterministically, with no LLM**. Every sentence in a digest is quoted from the paper and picked by fixed scoring rules, so nothing is invented, and the same PDF always produces byte-identical output.

For each paper it extracts:

- **TL;DR, problem, core idea, stated contributions** — sentences scored by cue phrases ("we propose", "the key idea", "however, existing…") and where they sit (abstract, intro, method).
- **How it works** — the method sections as a pipeline diagram (`map.svg`) plus the key sentence from each section.
- **Algorithms** — `Algorithm N` blocks, monospaced listings, and pseudocode typeset inside figures, with indentation recovered from the layout. Each gets a generated structure diagram (`algo-N.svg`): loops and branches as nested frames.
- **Benefits and limitations** — claims about what the design buys, and admitted costs, assumptions, and future work.
- **Key terms** — abbreviations the paper defines ("Service Level Agreement (SLA)").
- **Figures and tables** — cropped from the PDF (`fig-*.png`) using the caption, drawn frames, and column layout, then paired with every sentence that refers to them and the labels drawn inside them. Large uncaptioned diagrams are picked up too.

### Plain-English explanations (Gemini)

`scripts/papers/explain.py` adds an explanation layer on top of each digest: a plain-English summary, why it matters, the method step by step, the idea behind each algorithm, and what each figure shows. It's free on the Gemini API's free tier.

It stays honest by grounding and checking:

- Gemini sees the paper's sentences tagged with IDs (`S12`, `ALG1`, `FIG-Figure3`) and must cite the IDs behind every sentence it writes.
- A checker drops any explanation that cites nothing or a nonexistent ID, uses a number not found in its cited sentences, or names a term that never appears in the paper.
- Only checked explanations and the quotes they cite are committed, to `data/papers/<slug>/explain.json`. The paper's full text is used in memory only. Readers can open "From the paper" under any explanation to see its sources.
- Temperature 0, and results are cached until the digest or explainer version changes.

Setup: create a free key at [Google AI Studio](https://aistudio.google.com/apikey) and add it to this repo as the `GEMINI_API_KEY` Actions secret. With no key, the step is skipped and the site shows the extractive digest alone. The newest stable `gemini-X.Y-flash` model is picked automatically; set `GEMINI_MODEL` to pin one.

```bash
GEMINI_API_KEY=... python scripts/papers/explain.py                # papers that need it
GEMINI_API_KEY=... python scripts/papers/explain.py --only lora,zero
```

### Add a paper

Add a line to `data/papers/queue.txt` and push — the workflow digests anything new:

```text
1706.03762 tags=ml,transformers
https://arxiv.org/abs/2305.13245 tags=ml
https://example.com/paper.pdf slug=my-paper url=https://example.com/paper
```

Or run it locally:

```bash
pip install -r scripts/papers/requirements.txt
python scripts/papers/digest.py 1706.03762            # arXiv id or URL
python scripts/papers/digest.py paper.pdf --slug dynamo --url https://...
python scripts/papers/digest.py --queue               # everything in queue.txt
python scripts/papers/digest.py --queue --force       # re-digest after changing the rules
```

Output lands in `data/papers/<slug>/` and `data/papers/index.json`. `pymupdf` is pinned so digests stay byte-identical across machines.

## Local preview

```bash
python scripts/fetch-feeds.py
python -m http.server 8080
```

Open [http://localhost:8080](http://localhost:8080).

## Deploy

utsv.work is built from the [`thoughts`](https://github.com/singhutsav5502/thoughts) repo. Its deploy checks this repo out and copies the site into `/reads/` (`thoughts/scripts/stage-enggreads.sh`), and rebuilds every six hours.

This repo's `Fetch and deploy` workflow refreshes feeds every six hours, digests queued papers, commits the data, and publishes a redirect at the old github.io URL. To push changes to utsv.work immediately instead of on the next scheduled build, add a `THOUGHTS_DISPATCH_TOKEN` secret: a fine-grained token with *Contents: read and write* on `thoughts`.

## Add a blog

Edit `data/sources.json`:

```json
{
  "id": "acme",
  "name": "Acme",
  "blog": "Acme Engineering",
  "url": "https://engineering.acme.com",
  "feed": "https://engineering.acme.com/rss.xml",
  "tags": ["engineering", "infrastructure"]
}
```

Prefer an engineering-specific feed (for example `/engineering`) over a company-wide blog. Only add a source if recent posts are internals — how the team builds and operates systems — not product launches or research announcements.

Genre ids: `recommended`, `engineering`, `internal`, `infrastructure`, `ai`, `security`, `data`, `databases`, `frontend`, `backend`, `devops`, `reliability`, `mobile`, `culture`.

Set `"recommended": true` on a source to include it in the Recommended lane.
