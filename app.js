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
  topic: "all",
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
  topics: $("topics"),
  companyList: $("company-list"),
  sheetList: $("sheet-list"),
  sourcesBtn: $("sources-btn"),
  sheet: $("sources-sheet"),
  intro: $("intro"),
  tabs: $("tabs"),
  tabBlogs: $("tab-blogs"),
  tabPapers: $("tab-papers"),
  nBlogs: $("n-blogs"),
  nPapers: $("n-papers"),
  viewBlogs: $("view-blogs"),
  viewPapers: $("view-papers"),
  viewPaper: $("view-paper"),
  paperList: $("paper-list"),
  pcount: $("pcount"),
};

function esc(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function safeUrl(url) {
  return /^https?:\/\//i.test(url || "") ? url : "";
}

const plural = (n, word, many = `${word}s`) => `${n} ${n === 1 ? word : many}`;

function relativeTime(iso) {
  if (!iso) return "";
  const mins = Math.round((Date.now() - Date.parse(iso)) / 60000);
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins}m ago`;
  const hours = Math.round(mins / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.round(hours / 24);
  if (days < 14) return `${days}d ago`;
  return new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

function authorLine(authors, max = 3) {
  const list = authors || [];
  if (list.length <= max) return list.join(", ");
  return `${list.slice(0, max).join(", ")} and ${list.length - max} more`;
}

/* ------------------------------------------------------------------ blogs */

const sourceById = (id) => state.sources.find((s) => s.id === id);
const genreLabel = (id) => state.genres.find((g) => g.id === id)?.label || id;

function filteredPosts() {
  const q = state.query.trim().toLowerCase();
  return state.posts.filter((post) => {
    if (state.genre !== "all" && !(post.tags || []).includes(state.genre)) return false;
    if (state.company !== "all" && post.sourceId !== state.company) return false;
    if (!q) return true;
    const source = sourceById(post.sourceId);
    return `${post.title} ${source?.name || ""} ${source?.blog || ""}`.toLowerCase().includes(q);
  });
}

function pill(label, pressed, onClick, count) {
  const btn = document.createElement("button");
  btn.className = "pill";
  btn.type = "button";
  btn.setAttribute("aria-pressed", String(pressed));
  btn.innerHTML = `${esc(label)}${count != null ? `<span class="n">${count}</span>` : ""}`;
  btn.addEventListener("click", onClick);
  return btn;
}

function renderFilters() {
  const ids = ["all", ...GENRE_ORDER.filter((id) => state.genres.some((g) => g.id === id))];
  els.filters.replaceChildren(
    ...ids.map((id) =>
      pill(id === "all" ? "All topics" : genreLabel(id), state.genre === id, () => {
        state.genre = id;
        renderBlogs();
      }),
    ),
  );
}

function renderCompanies() {
  const counts = new Map();
  for (const post of state.posts) counts.set(post.sourceId, (counts.get(post.sourceId) || 0) + 1);
  const rows = state.sources
    .map((source) => ({ source, count: counts.get(source.id) || 0 }))
    .filter((r) => r.count > 0)
    .sort((a, b) => a.source.name.localeCompare(b.source.name));

  const button = (label, count, pressed, next) => {
    const li = document.createElement("li");
    const b = document.createElement("button");
    b.className = "company";
    b.type = "button";
    b.setAttribute("aria-pressed", String(pressed));
    b.innerHTML = `<span>${esc(label)}</span><span class="n">${count}</span>`;
    b.addEventListener("click", () => {
      state.company = next;
      els.sheet.close();
      renderBlogs();
    });
    li.appendChild(b);
    return li;
  };

  for (const root of [els.companyList, els.sheetList]) {
    root.replaceChildren(
      button("All companies", state.posts.length, state.company === "all", "all"),
      ...rows.map(({ source, count }) =>
        button(source.name, count, state.company === source.id, state.company === source.id ? "all" : source.id),
      ),
    );
  }
  const company = sourceById(state.company);
  els.sourcesBtn.textContent = company ? company.name : "Companies";
}

function renderFeed() {
  const posts = filteredPosts();
  const company = sourceById(state.company);
  const bits = [plural(posts.length, "post")];
  if (state.genre !== "all") bits.push(`in ${genreLabel(state.genre)}`);
  if (company) bits.push(`from ${company.name}`);
  els.count.textContent = bits.join(" ");

  if (!posts.length) {
    els.feed.innerHTML = '<p class="empty">No posts match. Clear the topic or company filter, or search for something else.</p>';
    return;
  }
  els.feed.innerHTML = posts
    .map((post) => {
      const source = sourceById(post.sourceId);
      return `<a class="item" href="${esc(safeUrl(post.url))}" target="_blank" rel="noopener noreferrer">
        <p class="source">${esc(source?.name || post.sourceId)}${source?.recommended ? '<span class="rec">Recommended</span>' : ""}</p>
        <h3>${esc(post.title)}</h3>
        ${post.excerpt ? `<p class="excerpt">${esc(post.excerpt)}</p>` : ""}
        <p class="facts"><span>${relativeTime(post.publishedAt)}</span></p>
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

function topicsInOrder() {
  const seen = new Map();
  for (const p of [...state.papers].sort((a, b) => (a.order || 0) - (b.order || 0))) {
    const t = p.topic || "Other";
    seen.set(t, (seen.get(t) || 0) + 1);
  }
  return [...seen.entries()];
}

function renderTopics() {
  const topics = topicsInOrder();
  els.topics.hidden = topics.length < 2;
  els.topics.replaceChildren(
    pill("All papers", state.topic === "all", () => setTopic("all"), state.papers.length),
    ...topics.map(([t, n]) => pill(t, state.topic === t, () => setTopic(t), n)),
  );
}

function setTopic(t) {
  state.topic = t;
  renderTopics();
  renderPaperList();
}

function paperItem(p) {
  const facts = [
    p.published ? `<span>${esc(p.published.slice(0, 4))}</span>` : "",
    `<span>${p.readingMinutes} min paper</span>`,
    p.figures ? `<span>${plural(p.figures, "figure")}</span>` : "",
    p.algorithms ? `<span>${plural(p.algorithms, "algorithm")}</span>` : "",
  ].join("");
  return `<a class="item" href="#paper/${encodeURIComponent(p.slug)}">
    ${p.authors?.length ? `<p class="source">${esc(authorLine(p.authors, 2))}</p>` : ""}
    <h3>${esc(p.title)}</h3>
    ${p.tldr ? `<p class="excerpt">${esc(p.tldr)}</p>` : ""}
    <p class="facts">${facts}</p>
  </a>`;
}

function renderPaperList() {
  const q = state.paperQuery.trim().toLowerCase();
  const list = [...state.papers]
    .sort((a, b) => (a.order || 0) - (b.order || 0))
    .filter((p) => state.topic === "all" || (p.topic || "Other") === state.topic)
    .filter(
      (p) =>
        !q ||
        `${p.title} ${(p.authors || []).join(" ")} ${p.tldr} ${p.topic || ""} ${(p.tags || []).join(" ")}`
          .toLowerCase()
          .includes(q),
    );

  els.pcount.textContent = q || state.topic !== "all" ? plural(list.length, "paper") : "";
  if (!state.papers.length) {
    els.paperList.innerHTML =
      '<p class="empty">No papers yet. Add an arXiv id to <code>data/papers/queue.txt</code> and the next build digests it.</p>';
    return;
  }
  if (!list.length) {
    els.paperList.innerHTML = '<p class="empty">No paper matches. Try an author, a system name, or another topic.</p>';
    return;
  }
  const groups = new Map();
  for (const p of list) {
    const t = p.topic || "Other";
    if (!groups.has(t)) groups.set(t, []);
    groups.get(t).push(p);
  }
  els.paperList.innerHTML = [...groups.entries()]
    .map(
      ([t, ps]) => `<section class="topic" aria-label="${esc(t)}">
        <div class="topic-head"><h2>${esc(t)}</h2><span class="fine">${plural(ps.length, "paper")}</span></div>
        ${ps.map(paperItem).join("")}
      </section>`,
    )
    .join("");
}

/* ------------------------------------------------------------ paper page */

const quoteList = (items) => `<ul class="quotes">${items.map((t) => `<li>${esc(t)}</li>`).join("")}</ul>`;

function section(id, title, hint, body) {
  return `<section class="section grid" id="${id}" aria-labelledby="${id}-h">
    <h2 id="${id}-h">${title}</h2>
    ${hint ? `<p class="hint">${hint}</p>` : ""}
    ${body}
  </section>`;
}

function sources(quotes) {
  if (!quotes?.length) return "";
  return `<details class="disclose sources"><summary>From the paper (${quotes.length})</summary><ul class="mentions">${quotes
    .map((q) => `<li>${esc(q.text)}<span class="where">${esc(q.section)}</span></li>`)
    .join("")}</ul></details>`;
}

function explained(item) {
  return `<div class="explained"><p>${esc(item.text)}</p>${sources(item.quotes)}</div>`;
}

const codeText = (lines) => lines.map((l) => `${"  ".repeat(l.indent)}${l.text}`).join("\n");

function renderPaper(p, x) {
  const base = paperBase(p.slug);
  const parts = [];
  const toc = [];
  const add = (id, label, html) => {
    parts.push(html);
    toc.push({ id, label });
  };
  x = x || {};
  const algoNotes = new Map((x.algorithms || []).map((a) => [a.name, a]));
  const figNotes = new Map((x.figures || []).map((f) => [f.label, f]));

  if (x.summary?.length || x.whyItMatters?.length) {
    let body = (x.summary || []).map(explained).join("");
    if (x.whyItMatters?.length) body += `<h3>Why it matters</h3>${x.whyItMatters.map(explained).join("")}`;
    add(
      "plain",
      "In plain English",
      section("plain", "In plain English", "Written by Gemini from the paper's text, then checked against it. Open a source to see the sentences it rests on.", body),
    );
  }

  if (p.problem?.length) add("problem", "The problem", section("problem", "The problem", "What the paper says is broken or hard.", quoteList(p.problem)));

  if (p.coreIdea?.length || p.contributions?.length) {
    let body = p.coreIdea?.length ? quoteList(p.coreIdea) : "";
    if (p.contributions?.length) body += `<h3>What it contributes</h3>${quoteList(p.contributions)}`;
    add("idea", "Core idea", section("idea", "Core idea", "The paper's own statement of what it does differently.", body));
  }

  if (p.howItWorks?.length || p.methodMap) {
    const steps = p.howItWorks || [];
    const map = p.methodMap
      ? `<figure class="diagram wide"><img src="${base}${p.methodMap}" alt="The method as a pipeline of sections: ${esc(
          (p.methodSteps || []).map((s) => s.title).join(", "),
        )}" loading="lazy" /></figure>`
      : "";
    const plain = x.steps?.length
      ? `<ol class="steps explained-steps">${x.steps
          .map((s) => `<li><h3>${esc(s.title)}</h3><div><p>${esc(s.text)}</p>${sources(s.quotes)}</div></li>`)
          .join("")}</ol>`
      : "";
    let list = steps.length
      ? `<ol class="steps${steps.length > 6 && !plain ? " collapsed" : ""}" id="steps">${steps
          .map(
            (h) =>
              `<li><h3>${h.number ? `<span class="num">§${esc(h.number)}</span>` : ""}${esc(h.section)}</h3><p>${esc(h.text)}</p></li>`,
          )
          .join("")}</ol>${
          steps.length > 6
            && !plain
            ? `<p class="more"><button class="btn btn-quiet" type="button" data-expand="steps">Show all ${steps.length} sections</button></p>`
            : ""
        }`
      : "";
    if (plain && list) list = `<details class="disclose own-words"><summary>The paper's own words, section by section</summary>${list}</details>`;
    add(
      "how",
      "How it works",
      section(
        "how",
        "How it works",
        plain
          ? "The method mapped from the paper's own sections, then explained step by step."
          : "The method mapped from the paper's own sections, then the key sentence from each one.",
        map + plain + list,
      ),
    );
  }

  if (p.algorithms?.length) {
    const body = p.algorithms
      .map((a) => {
        const facts = [
          `<span>Page ${a.page}</span>`,
          `<span>${plural(a.lines.length, "line")}</span>`,
          a.loops ? `<span>${plural(a.loops, "loop")}</span>` : "",
          a.branches ? `<span>${plural(a.branches, "branch", "branches")}</span>` : "",
        ].join("");
        return `<div class="algo">
          <h3>${esc(a.name)}</h3>
          <p class="facts">${facts}</p>
          ${a.caption ? `<p class="caption">${esc(a.caption)}</p>` : ""}
          ${algoNotes.has(a.name) ? `<div class="intuition"><p class="intuition-label">The idea</p>${explained(algoNotes.get(a.name))}</div>` : ""}
          <figure class="diagram"><img src="${base}${a.diagram}" alt="Structure of ${esc(a.name)}, with loops and branches drawn as nested blocks" loading="lazy" /></figure>
          <details class="disclose"><summary>Show the extracted pseudocode</summary><pre><code>${esc(codeText(a.lines))}</code></pre></details>
        </div>`;
      })
      .join("");
    add(
      "algorithms",
      "Algorithms",
      section("algorithms", "Algorithms", "Pseudocode and listings lifted from the PDF. Loops are drawn as teal frames and branches as dashed ones.", body),
    );
  }

  if (p.benefits?.length) add("benefits", "Benefits", section("benefits", "Benefits", "What the paper claims this design buys you.", quoteList(p.benefits)));

  if (p.limitations?.length)
    add("limits", "Limits", section("limits", "Limits and trade-offs", "The costs, assumptions, and open problems the paper admits to.", quoteList(p.limitations)));

  if (p.figures?.length) {
    const figs = p.figures
      .map((f) => {
        const mentions = f.mentions || [];
        const labels = (f.labels || []).slice(0, 14);
        return `<figure class="fig wide" id="fig-${esc(f.image.replace(/\.png$/, ""))}">
          <a class="figure-frame" href="${base}${f.image}" target="_blank" rel="noopener" aria-label="Open ${esc(f.label)} full size">
            <img src="${base}${f.image}" width="${f.width}" height="${f.height}" alt="${esc(`${f.label}: ${f.caption}`)}" loading="lazy" />
          </a>
          <figcaption>
            <p class="cap"><strong>${esc(f.label)}</strong>${esc(f.caption)}</p>
            <p class="facts"><span>Page ${f.page}</span><span>${esc(f.type[0].toUpperCase() + f.type.slice(1))}</span></p>
            ${figNotes.has(f.label) ? `<div class="takeaway">${explained(figNotes.get(f.label))}</div>` : ""}
            ${labels.length ? `<p class="labels">Labelled: ${labels.map(esc).join(", ")}</p>` : ""}
            ${
              mentions.length
                ? `<details class="disclose"><summary>Where the paper discusses it (${mentions.length})</summary><ul class="mentions">${mentions
                    .map((m) => `<li>${esc(m.text)}<span class="where">${esc(m.section)}</span></li>`)
                    .join("")}</ul></details>`
                : ""
            }
          </figcaption>
        </figure>`;
      })
      .join("");
    add(
      "figures",
      "Figures",
      section("figures", "Figures and tables", "Cropped from the PDF, each with the sentences that refer to it.", figs),
    );
  }

  if (p.keyTerms?.length) {
    const dl = p.keyTerms.map((t) => `<dt>${esc(t.term)}</dt><dd>${esc(t.meaning)}</dd>`).join("");
    add("terms", "Key terms", section("terms", "Key terms", "Abbreviations the paper defines, most used first.", `<dl class="terms">${dl}</dl>`));
  }

  if (p.outline?.length) {
    const items = p.outline
      .map(
        (o) =>
          `<li class="lvl${Math.min(3, o.level)}"><span class="num">${esc(o.number)}</span><span>${esc(o.title)}</span><span class="role">${esc(o.role)}</span></li>`,
      )
      .join("");
    add(
      "outline",
      "Outline",
      section("outline", "Outline", "", `<details class="disclose"><summary>Show all ${plural(p.outline.length, "section")}</summary><ul class="outline">${items}</ul></details>`),
    );
  }

  const topicLine = [p.topic, ...(p.tags || []).slice(0, 2).map((t) => t.replaceAll("-", " "))].filter(Boolean);
  const facts = [
    p.published ? `<span>Published ${esc(p.published)}</span>` : "",
    `<span>${plural(p.pages, "page")}</span>`,
    `<span>About ${p.readingMinutes} min to read in full</span>`,
  ].join("");
  const links = [
    safeUrl(p.url) ? `<a class="btn" href="${esc(p.url)}" target="_blank" rel="noopener noreferrer">Read the paper</a>` : "",
    safeUrl(p.pdf) && p.pdf !== p.url ? `<a class="btn btn-ghost" href="${esc(p.pdf)}" target="_blank" rel="noopener noreferrer">Open PDF</a>` : "",
  ].join("");
  const tocLinks = toc.map((t) => `<li><a href="#paper/${encodeURIComponent(p.slug)}/${t.id}" data-target="${t.id}">${t.label}</a></li>`).join("");

  els.viewPaper.innerHTML = `
    <nav class="toc-gutter" aria-label="On this page"><p class="gutter-title">On this page</p><ol>${tocLinks}</ol></nav>
    <a class="back" href="#papers">← All papers</a>
    <header class="paper-head">
      ${topicLine.length ? `<p class="topic-line">${esc(topicLine.join(", "))}</p>` : ""}
      <h1>${esc(p.title)}</h1>
      ${p.authors?.length ? `<p class="authors">${esc(authorLine(p.authors, 8))}</p>` : ""}
      <p class="facts">${facts}</p>
      ${links ? `<div class="actions">${links}</div>` : ""}
    </header>
    ${p.tldr?.length ? `<p class="standfirst">${esc(p.tldr.join(" "))}</p>` : ""}
    <p class="fine standfirst-note">${
      x.summary?.length || x.steps?.length
        ? "Explanations are written by Gemini and checked against the paper. Everything else is quoted from it."
        : "Every sentence in this digest is quoted from the paper."
    }</p>
    ${toc.length > 2 ? `<details class="toc-inline"><summary>On this page</summary><ol>${tocLinks}</ol></details>` : ""}
    ${parts.join("")}
    <p class="paper-end fine">Digested from the PDF by fixed rules.${
      x.model
        ? ` Explanations by ${esc(x.model)}; the checker kept ${x.checks?.kept ?? 0} and removed ${x.checks?.dropped ?? 0} that it couldn't trace to the paper.`
        : ""
    } <a href="${base}paper.json" target="_blank" rel="noopener">Raw digest (JSON)</a></p>
  `;
  document.title = `${p.title} · Reads`;

  els.viewPaper.querySelector("[data-expand]")?.addEventListener("click", (e) => {
    $(e.currentTarget.dataset.expand)?.classList.remove("collapsed");
    e.currentTarget.parentElement.remove();
  });
  watchSections();
}

let observer;
function watchSections() {
  observer?.disconnect();
  const links = [...els.viewPaper.querySelectorAll(".toc-gutter a")];
  if (!links.length || !("IntersectionObserver" in window)) return;
  const mark = (id) => links.forEach((a) => a.setAttribute("aria-current", String(a.dataset.target === id)));
  observer = new IntersectionObserver(
    (entries) => {
      const visible = entries.filter((e) => e.isIntersecting).sort((a, b) => a.boundingClientRect.top - b.boundingClientRect.top);
      if (visible[0]) mark(visible[0].target.id);
    },
    { rootMargin: "-20% 0px -65% 0px" },
  );
  els.viewPaper.querySelectorAll(".section").forEach((s) => observer.observe(s));
}

async function loadPaper(slug) {
  if (state.paperCache.has(slug)) return state.paperCache.get(slug);
  const [res, xres] = await Promise.all([
    fetch(`${paperBase(slug)}paper.json`),
    fetch(`${paperBase(slug)}explain.json`).catch(() => null),
  ]);
  if (!res.ok) throw new Error("This paper isn't in the reading list. It may have been renamed.");
  const p = await res.json();
  let x = null;
  try {
    if (xres?.ok) x = await xres.json();
  } catch {
    x = null;
  }
  const both = { p, x };
  state.paperCache.set(slug, both);
  return both;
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
        const { p, x } = await loadPaper(slug);
        renderPaper(p, x);
        els.viewPaper.dataset.slug = slug;
      } catch (err) {
        els.viewPaper.innerHTML = `<a class="back" href="#papers">← All papers</a><p class="empty">${esc(err.message)}</p>`;
        els.viewPaper.dataset.slug = "";
        return;
      }
    }
    if (anchor) document.getElementById(anchor)?.scrollIntoView();
    else if (current !== slug) window.scrollTo(0, 0);
    return;
  }
  observer?.disconnect();
  document.title = hash === "papers" ? "Papers · Utsav Singh" : "Reads · Utsav Singh";
  if (hash === "papers") {
    show("papers");
    renderTopics();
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
    if (!sourcesRes?.ok) throw new Error("The list of blogs didn't load. Refresh the page to try again.");
    const catalog = await sourcesRes.json();
    state.sources = catalog.sources || [];
    state.genres = catalog.genres || [];
    if (postsRes?.ok) {
      const bundle = await postsRes.json();
      state.posts = bundle.posts || [];
      state.generatedAt = bundle.generatedAt;
    }
    const updated = state.generatedAt ? `, updated ${relativeTime(state.generatedAt)}` : "";
    els.status.textContent = `Posts from ${plural(state.sources.length, "engineering blog")}${updated}.`;
    els.nBlogs.textContent = state.posts.length || "";
    els.nPapers.textContent = state.papers.length || "";
    if (!state.posts.length) {
      els.feed.innerHTML = '<p class="empty">Posts haven\'t been fetched yet. They refresh every six hours.</p>';
      els.count.textContent = "";
    }
    renderBlogs();
  } catch (err) {
    els.feed.innerHTML = `<p class="empty">${esc(err.message)}</p>`;
    els.count.textContent = "";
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
