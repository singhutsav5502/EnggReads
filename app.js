const GENRE_ORDER = [
  "recommended",
  "engineering",
  "internal",
  "infrastructure",
  "ai",
  "security",
  "data",
  "databases",
  "frontend",
  "backend",
  "devops",
  "reliability",
  "mobile",
  "culture",
];

const state = {
  sources: [],
  genres: [],
  posts: [],
  generatedAt: null,
  query: "",
  genre: "all",
  company: "all",
  papers: [],
  paperQuery: "",
  paperCache: new Map(),
};

const $ = (id) => document.getElementById(id);
const els = {
  filters: $("filters"),
  feed: $("feed"),
  count: $("count"),
  status: $("status"),
  q: $("q"),
  pq: $("pq"),
  companyList: $("company-list"),
  sheetList: $("sheet-list"),
  sourcesBtn: $("sources-btn"),
  sheet: $("sources-sheet"),
  intro: $("intro"),
  tabs: $("tabs"),
  tabBlogs: $("tab-blogs"),
  tabPapers: $("tab-papers"),
  viewBlogs: $("view-blogs"),
  viewPapers: $("view-papers"),
  viewPaper: $("view-paper"),
  paperList: $("paper-list"),
  pcount: $("pcount"),
};

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function safeUrl(url) {
  return /^https?:\/\//i.test(url || "") ? url : "";
}

function relativeTime(iso) {
  if (!iso) return "";
  const delta = Date.now() - Date.parse(iso);
  const mins = Math.round(delta / 60000);
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins}m ago`;
  const hours = Math.round(mins / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.round(hours / 24);
  if (days < 14) return `${days}d ago`;
  return new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

/* ------------------------------------------------------------------ blogs */

function sourceById(id) {
  return state.sources.find((s) => s.id === id);
}

function genreLabel(id) {
  return state.genres.find((g) => g.id === id)?.label || id;
}

function filtered() {
  const q = state.query.trim().toLowerCase();
  return state.posts.filter((post) => {
    const source = sourceById(post.sourceId);
    if (state.genre !== "all" && !(post.tags || []).includes(state.genre)) return false;
    if (state.company !== "all" && post.sourceId !== state.company) return false;
    if (!q) return true;
    const hay = `${post.title} ${source?.name || ""} ${source?.blog || ""}`.toLowerCase();
    return hay.includes(q);
  });
}

function renderFilters() {
  const ids = ["all", ...GENRE_ORDER.filter((id) => state.genres.some((g) => g.id === id))];
  els.filters.innerHTML = "";
  for (const id of ids) {
    const btn = document.createElement("button");
    btn.className = "filter";
    btn.type = "button";
    btn.setAttribute("aria-pressed", String(state.genre === id));
    btn.textContent = id === "all" ? "All" : genreLabel(id);
    btn.addEventListener("click", () => {
      state.genre = id;
      renderBlogs();
    });
    els.filters.appendChild(btn);
  }
}

function companyButton(label, count, pressed, onClick) {
  const btn = document.createElement("button");
  btn.className = "company";
  btn.type = "button";
  btn.setAttribute("aria-pressed", String(pressed));
  btn.innerHTML = `<span>${escapeHtml(label)}</span><span class="n">${count}</span>`;
  btn.addEventListener("click", () => {
    onClick();
    els.sheet.close();
    renderBlogs();
  });
  const li = document.createElement("li");
  li.appendChild(btn);
  return li;
}

function renderCompanies() {
  const counts = new Map();
  for (const post of state.posts) counts.set(post.sourceId, (counts.get(post.sourceId) || 0) + 1);
  const items = state.sources
    .map((source) => ({ source, count: counts.get(source.id) || 0 }))
    .filter((row) => row.count > 0)
    .sort((a, b) => a.source.name.localeCompare(b.source.name));

  for (const root of [els.companyList, els.sheetList]) {
    root.innerHTML = "";
    root.appendChild(
      companyButton("All", state.posts.length, state.company === "all", () => {
        state.company = "all";
      }),
    );
    for (const { source, count } of items) {
      const pressed = state.company === source.id;
      root.appendChild(
        companyButton(source.name, count, pressed, () => {
          state.company = pressed ? "all" : source.id;
        }),
      );
    }
  }
}

function renderFeed() {
  const posts = filtered();
  const company = sourceById(state.company);
  const genreBit = state.genre === "all" ? "all" : genreLabel(state.genre).toLowerCase();
  els.count.textContent = `${posts.length} pieces · ${genreBit} · ${company ? company.name : "all sources"}`;

  if (!posts.length) {
    els.feed.innerHTML = '<p class="empty">Nothing matches. Clear a filter or try another search.</p>';
    return;
  }
  els.feed.innerHTML = posts
    .map((post) => {
      const source = sourceById(post.sourceId);
      const rec = source?.recommended ? '<span class="mark">Recommended</span>' : "";
      return `<a class="card" href="${escapeHtml(safeUrl(post.url))}" target="_blank" rel="noopener noreferrer">
        <div class="meta"><span>${escapeHtml(source?.name || post.sourceId)}${rec}</span><span>${relativeTime(post.publishedAt)}</span></div>
        <h2>${escapeHtml(post.title)}</h2>
        ${post.excerpt ? `<p class="excerpt">${escapeHtml(post.excerpt)}</p>` : ""}
      </a>`;
    })
    .join("");
}

function renderBlogs() {
  renderFilters();
  renderCompanies();
  renderFeed();
}

/* ----------------------------------------------------------------- papers */

const paperBase = (slug) => `./data/papers/${encodeURIComponent(slug)}/`;

function renderPaperList() {
  const q = state.paperQuery.trim().toLowerCase();
  const list = state.papers.filter((p) =>
    !q ? true : `${p.title} ${(p.authors || []).join(" ")} ${p.tldr} ${(p.tags || []).join(" ")}`.toLowerCase().includes(q),
  );
  els.pcount.textContent = `${list.length} paper${list.length === 1 ? "" : "s"}`;
  if (!state.papers.length) {
    els.paperList.innerHTML =
      '<p class="empty">No papers yet. Add an arXiv id to <code>data/papers/queue.txt</code> and the next build digests it.</p>';
    return;
  }
  if (!list.length) {
    els.paperList.innerHTML = '<p class="empty">No paper matches that search.</p>';
    return;
  }
  els.paperList.innerHTML = list
    .map((p) => {
      const authors = (p.authors || []).slice(0, 3).join(", ") + ((p.authors || []).length > 3 ? " et al." : "");
      const chips = [
        `${p.readingMinutes} min paper`,
        p.figures ? `${p.figures} figure${p.figures === 1 ? "" : "s"}` : "",
        p.algorithms ? `${p.algorithms} algorithm${p.algorithms === 1 ? "" : "s"}` : "",
        ...(p.tags || []),
      ].filter(Boolean);
      return `<a class="card" href="#paper/${encodeURIComponent(p.slug)}">
        <div class="meta"><span>${escapeHtml(authors || "Paper")}</span><span>${escapeHtml(p.published || "")}</span></div>
        <h2>${escapeHtml(p.title)}</h2>
        ${p.tldr ? `<p class="excerpt">${escapeHtml(p.tldr)}</p>` : ""}
        <div class="chips">${chips.map((c) => `<span class="chip">${escapeHtml(c)}</span>`).join("")}</div>
      </a>`;
    })
    .join("");
}

function quoteList(items) {
  return `<ul class="quotes">${items.map((t) => `<li>${escapeHtml(t)}</li>`).join("")}</ul>`;
}

function block(id, title, hint, body) {
  return `<section class="block" id="${id}"><h2>${title}</h2>${hint ? `<p class="hint">${hint}</p>` : ""}${body}</section>`;
}

function codeText(lines) {
  return lines.map((l) => `${"  ".repeat(l.indent)}${l.text}`).join("\n");
}

function renderPaper(p) {
  const base = paperBase(p.slug);
  const sections = [];
  const toc = [];
  const add = (id, label, html) => {
    if (!html) return;
    sections.push(html);
    toc.push(`<a href="#paper/${encodeURIComponent(p.slug)}/${id}">${label}</a>`);
  };

  if (p.problem?.length)
    add("problem", "Problem", block("problem", "The problem", "What the paper says is broken or hard.", quoteList(p.problem)));

  if (p.coreIdea?.length || p.contributions?.length) {
    let body = p.coreIdea?.length ? quoteList(p.coreIdea) : "";
    if (p.contributions?.length) body += `<h3>Stated contributions</h3>${quoteList(p.contributions)}`;
    add("idea", "Core idea", block("idea", "Core idea", "The paper's own statement of what it does differently.", body));
  }

  if (p.howItWorks?.length || p.methodMap) {
    const map = p.methodMap
      ? `<div class="diagram"><img src="${base}${p.methodMap}" alt="The paper's method sections as a pipeline: ${escapeHtml(
          (p.methodSteps || []).map((s) => s.title).join(", "),
        )}" loading="lazy" /></div>`
      : "";
    const steps = (p.howItWorks || [])
      .map(
        (h) => `<li><h3>${h.number ? `<span class="meta">§${escapeHtml(h.number)}</span> ` : ""}${escapeHtml(h.section)}</h3><p>${escapeHtml(h.text)}</p></li>`,
      )
      .join("");
    add(
      "how",
      "How it works",
      block(
        "how",
        "How it works",
        "The method at a glance, built from the paper's section structure, then the key sentence from each part.",
        `${map}${steps ? `<ol class="steps">${steps}</ol>` : ""}`,
      ),
    );
  }

  if (p.algorithms?.length) {
    const body = p.algorithms
      .map((a) => {
        const stats = [`p. ${a.page}`, `${a.lines.length} lines`, a.loops ? `${a.loops} loop${a.loops === 1 ? "" : "s"}` : "", a.branches ? `${a.branches} branch${a.branches === 1 ? "" : "es"}` : ""]
          .filter(Boolean)
          .join(" · ");
        return `<div class="algo">
          <h3>${escapeHtml(a.name)}</h3>
          <p class="meta">${escapeHtml(stats)}</p>
          ${a.caption ? `<p>${escapeHtml(a.caption)}</p>` : ""}
          <div class="algo-views with-code">
            <div class="diagram"><img src="${base}${a.diagram}" alt="Structure of ${escapeHtml(a.name)}: loops and branches as nested blocks" loading="lazy" /></div>
            <details class="code" open><summary>Extracted pseudocode</summary><pre><code>${escapeHtml(codeText(a.lines))}</code></pre></details>
          </div>
        </div>`;
      })
      .join("");
    add(
      "algorithms",
      "Algorithms",
      block("algorithms", "Algorithms", "Pseudocode and listings lifted from the PDF. Loops are teal frames; branches are dashed.", body),
    );
  }

  if (p.benefits?.length)
    add("benefits", "Benefits", block("benefits", "Benefits", "Claims the paper makes about what this buys you.", quoteList(p.benefits)));

  if (p.limitations?.length)
    add("limits", "Limits", block("limits", "Limits and trade-offs", "Where the paper admits a cost, an assumption, or future work.", quoteList(p.limitations)));

  if (p.keyTerms?.length) {
    const dl = p.keyTerms.map((t) => `<dt>${escapeHtml(t.term)}</dt><dd>${escapeHtml(t.meaning)}</dd>`).join("");
    add("terms", "Terms", block("terms", "Key terms", "Abbreviations the paper defines, most used first.", `<dl class="terms">${dl}</dl>`));
  }

  if (p.figures?.length) {
    const figs = p.figures
      .map((f) => {
        const discussed = (f.mentions || [])
          .map((m) => `<li>${escapeHtml(m.text)} <span class="meta">— ${escapeHtml(m.section)}</span></li>`)
          .join("");
        const labels = (f.labels || []).slice(0, 16);
        return `<figure class="figure" id="fig-${escapeHtml(f.image)}">
          <a class="frame" href="${base}${f.image}" target="_blank" rel="noopener">
            <img src="${base}${f.image}" width="${f.width}" height="${f.height}" alt="${escapeHtml(`${f.label}: ${f.caption}`)}" loading="lazy" />
          </a>
          <figcaption>
            <p class="cap"><strong>${escapeHtml(f.label)}</strong>${escapeHtml(f.caption)}</p>
            <div class="chips"><span class="chip accent">${escapeHtml(f.type)}</span><span class="chip">p. ${f.page}</span>
            ${f.mentions?.length ? `<span class="chip">discussed ${f.mentions.length}×</span>` : ""}</div>
            ${labels.length ? `<p class="meta" style="margin-top:.6rem">Labelled parts</p><div class="chips">${labels.map((l) => `<span class="chip">${escapeHtml(l)}</span>`).join("")}</div>` : ""}
            ${discussed ? `<p class="meta" style="margin-top:.75rem">Where the paper discusses it</p><ul class="discussed">${discussed}</ul>` : ""}
          </figcaption>
        </figure>`;
      })
      .join("");
    add(
      "figures",
      "Figures",
      block("figures", "Figures and tables", "Cropped from the PDF, each paired with the sentences that refer to it.", `<div class="figures">${figs}</div>`),
    );
  }

  if (p.outline?.length) {
    const items = p.outline
      .map(
        (o) =>
          `<li class="lvl${Math.min(3, o.level)}"><span class="num">${escapeHtml(o.number)}</span>${escapeHtml(o.title)}<span class="role">${escapeHtml(o.role)}</span></li>`,
      )
      .join("");
    add("outline", "Outline", block("outline", "Outline", "Every section, tagged with the role the digester gave it.", `<ul class="outline">${items}</ul>`));
  }

  const authors = (p.authors || []).join(", ");
  const facts = [p.published, `${p.pages} pages`, `~${p.readingMinutes} min to read in full`].filter(Boolean).join(" · ");
  const links = [
    safeUrl(p.url) ? `<a class="btn small" href="${escapeHtml(p.url)}" target="_blank" rel="noopener noreferrer">Read the paper</a>` : "",
    safeUrl(p.pdf) && p.pdf !== p.url ? `<a class="btn btn-ghost small" href="${escapeHtml(p.pdf)}" target="_blank" rel="noopener noreferrer">PDF</a>` : "",
    `<a class="btn btn-ghost small" href="${base}paper.json" target="_blank" rel="noopener">Digest JSON</a>`,
  ].join("");

  els.viewPaper.innerHTML = `
    <a class="back" href="#papers">← All papers</a>
    <header class="paper-head rise">
      <p class="eyebrow">Paper digest</p>
      <h1>${escapeHtml(p.title)}</h1>
      ${authors ? `<p class="byline">${escapeHtml(authors)}</p>` : ""}
      <p class="meta">${escapeHtml(facts)}</p>
      <div class="paper-links">${links}</div>
    </header>
    ${p.tldr?.length ? `<p class="tldr">${escapeHtml(p.tldr.join(" "))}</p>` : ""}
    <nav class="toc" aria-label="On this page">${toc.join("")}</nav>
    ${sections.join("")}
  `;
  document.title = `${p.title} · Reads`;
}

async function loadPaper(slug) {
  if (state.paperCache.has(slug)) return state.paperCache.get(slug);
  const res = await fetch(`${paperBase(slug)}paper.json`);
  if (!res.ok) throw new Error("That paper isn't here.");
  const p = await res.json();
  state.paperCache.set(slug, p);
  return p;
}

/* ----------------------------------------------------------------- router */

function show(view) {
  els.viewBlogs.hidden = view !== "blogs";
  els.viewPapers.hidden = view !== "papers";
  els.viewPaper.hidden = view !== "paper";
  els.intro.hidden = view === "paper";
  els.tabs.hidden = view === "paper";
  els.tabBlogs.setAttribute("aria-selected", String(view === "blogs"));
  els.tabPapers.setAttribute("aria-selected", String(view !== "blogs"));
}

async function route() {
  const hash = decodeURIComponent(location.hash.replace(/^#/, ""));
  if (hash.startsWith("paper/")) {
    const [, slug, anchor] = hash.split("/");
    show("paper");
    const current = els.viewPaper.dataset.slug;
    if (current !== slug) {
      els.viewPaper.innerHTML = '<p class="empty">Loading the digest…</p>';
      try {
        renderPaper(await loadPaper(slug));
        els.viewPaper.dataset.slug = slug;
      } catch (err) {
        els.viewPaper.innerHTML = `<a class="back" href="#papers">← All papers</a><p class="empty">${escapeHtml(err.message)}</p>`;
        els.viewPaper.dataset.slug = "";
        return;
      }
    }
    if (anchor) document.getElementById(anchor)?.scrollIntoView();
    else if (current !== slug) window.scrollTo(0, 0);
    return;
  }
  document.title = "Reads · Utsav Singh";
  if (hash === "papers") {
    show("papers");
    renderPaperList();
  } else {
    show("blogs");
  }
}

/* ------------------------------------------------------------------- load */

async function load() {
  const [sourcesRes, postsRes, papersRes] = await Promise.all([
    fetch("./data/sources.json").catch(() => null),
    fetch("./data/posts.json").catch(() => null),
    fetch("./data/papers/index.json").catch(() => null),
  ]);

  if (papersRes?.ok) state.papers = (await papersRes.json()).papers || [];

  try {
    if (!sourcesRes?.ok) throw new Error("Could not load sources");
    const catalog = await sourcesRes.json();
    state.sources = catalog.sources || [];
    state.genres = catalog.genres || [];
    if (postsRes?.ok) {
      const bundle = await postsRes.json();
      state.posts = bundle.posts || [];
      state.generatedAt = bundle.generatedAt;
    }
    const bits = [`${state.sources.length} engineering blogs`, `${state.papers.length} papers`];
    if (state.generatedAt) bits.unshift(`Updated ${relativeTime(state.generatedAt)}`);
    els.status.textContent = bits.join(" · ");
    if (!state.posts.length) {
      els.feed.innerHTML = '<p class="empty">Feeds have not been fetched yet.</p>';
      els.count.textContent = "No posts yet";
    }
    renderBlogs();
  } catch (err) {
    els.feed.innerHTML = `<p class="empty">${escapeHtml(err.message)}</p>`;
    els.count.textContent = "Could not load the catalog";
  }
  await route();
}

els.q.addEventListener("input", () => {
  state.query = els.q.value;
  renderFeed();
});
els.pq.addEventListener("input", () => {
  state.paperQuery = els.pq.value;
  renderPaperList();
});
els.sourcesBtn.addEventListener("click", () => els.sheet.showModal());
window.addEventListener("hashchange", route);

load();
