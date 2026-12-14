import { readingParagraphs } from "../src/lib/reading-paragraphs";
import { execFileSync } from "node:child_process";
import { cpSync, existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { describe, expect, inject, it } from "vitest";
import { allTopics, rankedTopics, loadDay, loadItems, loadNote, loadTaxonomy, loadTopic } from "../src/lib/data";

const domain = "computational";
const slug = "protein-design-binders-a1b2";
const neverRankedSlug = "never-ranked-fixture-0000";
const topic = loadTopic(domain, slug)!;
const latest = topic.history.at(-1)!;
const items = loadItems(domain, latest.item_ids);
const readPage = (path: string) => readFileSync(`dist/${path}/index.html`, "utf8");
const section = (html: string, id: string) => html.match(new RegExp(`<section\\b[^>]*id="${id}"[^>]*>[\\s\\S]*?</section>`))?.[0] ?? "";
const headings = (html: string) => [...html.slice(html.indexOf("<main"), html.indexOf("</main>")).matchAll(/<h2\b[^>]*>(.*?)<\/h2>/g)].map((match) => match[1]);

describe("built topic pages", () => {
  it("shows ranks through twenty without medals outside the top three", () => {
    const html = readPage('topic/workflow-validation-0020');
    expect(html).toContain('#20 ·');
    expect(section(html, 'topic-history')).toContain('2026-11-01 · #20');
    expect(section(html, 'topic-history')).not.toMatch(/🥇|🥈|🥉/);
  });
  it("renders the note HTML and the specified content order", () => {
    const html = readPage(`topic/${slug}`);
    expect(html).toContain(loadNote(slug)!.trim());
    const content = [
      'href="/day/2026-11-01/"', "#2 · Structural bio &amp; protein design", topic.headline!,
      'class="signal-badges"', 'class="sparkline"', ...readingParagraphs(topic.synthesis!), "Editor's note", "Published papers",
      "Preprints", "Code &amp; tools", "Industry</h2>", "Related topics", "Topic history",
    ];
    const article = html.slice(html.indexOf("<article"));
    const positions = content.map((text) => article.indexOf(text));
    expect(positions.every((position) => position >= 0)).toBe(true);
    expect(positions).toEqual([...positions].sort((a, b) => a - b));
    const styles = [...html.matchAll(/<link[^>]*rel="stylesheet"[^>]*href="([^"]+)"/g)]
      .map(([, href]) => readFileSync(`dist${href}`, "utf8")).join("\n");
    expect(styles).toContain("max-width:720px");
  });

  it("renders 56 dated sparkline bars including unranked days and highlights the latest day", () => {
    const html = readPage(`topic/${slug}`);
    const svg = html.match(/<svg\b[^>]*class="sparkline"[\s\S]*?<\/svg>/)![0];
    const dates = [...svg.matchAll(/data-date="([^"]+)"/g)].map((match) => match[1]);
    expect(dates).toEqual(topic.history.slice(-56).map((entry) => entry.date));
    expect(svg).toContain('preserveAspectRatio="none"');
    expect(html).toContain("7-day item counts");
    expect(html).toContain(`Latest (${latest.date}): ${latest.count_7d}`);
    expect(svg).toContain('aria-label="7-day item counts from 2026-09-07 to 2026-11-01"');
    expect(svg.match(/class="today"/g)).toHaveLength(1);
    expect(svg).toMatch(/<rect[^>]*data-date="2026-11-01"[^>]*class="today"/);
  });

  it("groups evidence and links the published paper's preprint exactly once", () => {
    const html = readPage(`topic/${slug}`);
    expect(headings(html)).toEqual(["Research activity", "Source papers", "What the studies found", "Editor's note", "Published papers", "Preprints", "Code &amp; tools", "Industry", "Related topics", "Topic history"]);
    const published = items.find((item) => item.type === "published")!;
    const preprint = items.find((item) => item.id === published.preprint_id)!;
    expect(html.split(`href="${preprint.url}"`)).toHaveLength(2);
    expect(section(html, "published")).toMatch(new RegExp(`href="${preprint.url}"[^>]*>preprint</a>`));
    expect(section(html, "preprint")).not.toContain(preprint.url);
    expect(section(html, "published")).toContain(topic.item_one_liners[published.id]);
    expect(section(html, "published")).toContain("Synthetic Methods Journal");
    expect(section(html, "published")).toContain("Example Researcher et al.");
    expect(section(html, "preprint")).toContain("arXiv");
    expect(section(html, "code")).toContain("GitHub");
    expect(section(html, "code")).toContain("+120 ★ this week");
    expect(section(html, "code")).toContain("MIT");
    expect(section(html, "industry")).toContain("Example Research Tools");
    for (const item of items.filter((item) => item.id !== preprint.id)) {
      const evidence = section(html, item.type);
      expect(evidence).toContain(`href="${item.url}"`);
      expect(evidence).toContain(item.published_at);
      expect(evidence).toContain(topic.item_one_liners[item.id] ?? item.summary);
    }
  });

  it("lists only ranked history dates newest first and resolves related labels", () => {
    const html = readPage(`topic/${slug}`);
    const history = section(html, "topic-history");
    const ranked = topic.history.filter((entry) => entry.rank !== null).reverse();
    const published = ranked.filter(entry => loadDay(domain, entry.date)?.ranked.some(row => row.slug === slug));
    expect([...history.matchAll(/href="\/day\/([^/]+)\/papers\/#([^"]+)"/g)].map(match => [match[1], match[2]]))
      .toEqual(published.map(entry => [entry.date, slug]));
    for (const entry of ranked) expect(history).toContain(`datetime="${entry.date}"`);
    const related = section(html, "related-topics");
    expect(related.match(/<a\b/g)).toHaveLength(2);
    for (const relatedSlug of topic.related.slice(0, 3)) {
      expect(related).toContain(loadTopic(domain, relatedSlug)!.label);
    }
    expect(related).not.toContain(`href="/topic/${neverRankedSlug}/"`);
    expect(related).toMatch(new RegExp(`<li[^>]*>${loadTopic(domain, neverRankedSlug)!.label}</li>`));
  });

  it("warns about orphan notes without failing the build", () => {
    expect(inject("buildOutput")).toContain("orphan note: nonexistent-topic-zzzz");
    expect(inject("buildOutput")).toContain("[build] Complete!");
  });

  it("lists all twenty ranked topics with matching category filters", () => {
    const html = readPage("topics");
    const ranked = allTopics(domain).filter((entry) => entry.history.some((day) => day.rank !== null));
    expect(rankedTopics(domain)).toEqual(ranked);
    expect(rankedTopics("missing-domain")).toEqual([]);
    expect(html.match(/\bdata-topic-cats="/g)).toHaveLength(40);
    expect([...html.matchAll(/href="\/topic\/([^/]+)\/"/g)].map((match) => match[1]))
      .toEqual(ranked.map((entry) => entry.slug));
    for (const entry of ranked) {
      expect(html).toContain(`data-topic-cats="${[entry.category, ...entry.secondary_categories].join(" ")}"`);
      expect(html).toContain(entry.headline ?? entry.label);
      expect(html).toContain(`href="/topic/${entry.slug}/"`);
    }
    expect(html).toContain("data-category-chips");
    expect(html.match(/datetime="2026-11-01"/g)).toHaveLength(40);
    expect(html).not.toContain(neverRankedSlug);
    expect(html).not.toContain(loadTopic(domain, neverRankedSlug)!.label);
    expect(existsSync(`dist/topic/${neverRankedSlug}`)).toBe(true);
    for (const category of loadTaxonomy(domain)) {
      const chip = html.match(new RegExp(`<button[^>]*data-cat="${category.slug}"[^>]*>`))![0];
      expect(chip.includes("disabled")).toBe(!ranked.some((entry) =>
        [entry.category, ...entry.secondary_categories].includes(category.slug)));
    }
  });

  it("handles unranked latest entries, never-ranked topics, short histories and empty evidence", () => {
    const temporary = mkdtempSync(resolve(".topic-test-"));
    try {
      const data = join(temporary, "data");
      cpSync("../fixtures/data", data, { recursive: true });
      const changed = structuredClone(topic);
      changed.synthesized_on = "2026-10-30";
      const published = items.find((item) => item.type === "published")!;
      const other = structuredClone(rankedTopics(domain).find((entry) => entry.slug !== slug)!);
      const laterPaper = loadItems(domain, other.history.at(-1)!.item_ids).find(item => item.type === "preprint")!;
      for (const date of ["2026-10-30", "2026-10-31"]) changed.history.find(entry => entry.date === date)!.item_ids.push(laterPaper.id);
      const olderPath = join(data, domain, "days", "2026-10-30.json");
      const older = JSON.parse(readFileSync(olderPath, "utf8"));
      Object.assign(older.ranked.find((row: { slug: string }) => row.slug === slug), {
        headline: "Archived calibration measurements", summary: "Earlier calibration used a separate reference.",
      });
      writeFileSync(olderPath, JSON.stringify(older));
      changed.history.push({ ...latest, date: "2026-11-02", rank: null,
        item_ids: [laterPaper.id], count_7d: 1,
        signals: { published: 1, preprint: 0, code: 0, industry: 0, star_gain_7d: 0, rise_ratio: 1.49 } });
      changed.related = [];
      changed.headline = null;
      changed.label = "auto label example";
      writeFileSync(join(data, domain, "topics", `${slug}.json`), JSON.stringify(changed));
      other.history = other.history.slice(-2).map((entry, index) => ({ ...entry,
        rank: index === 0 ? 3 : null, item_ids: [] }));
      other.history.reverse();
      other.headline = other.synthesis = null;
      other.related = [];
      writeFileSync(join(data, domain, "topics", `${other.slug}.json`), JSON.stringify(other));
      const returning = structuredClone(rankedTopics(domain).find((entry) =>
        entry.slug !== slug && entry.slug !== other.slug)!);
      const addedPaper = items.find((item) => item.type === "preprint" && item.id !== published.preprint_id)!;
      returning.history = [
        latest,
        { ...latest, date: "2026-10-31", rank: null },
        { ...latest, date: "2026-10-30", item_ids: [published.preprint_id!] },
      ];
      writeFileSync(join(data, domain, "topics", `${returning.slug}.json`), JSON.stringify(returning));
      const currentPath = join(data, domain, "days", "2026-11-01.json");
      const current = JSON.parse(readFileSync(currentPath, "utf8"));
      const row = current.ranked.find((row: { slug: string }) => row.slug === returning.slug);
      row.synthesis = "Two versions of the same study.\n\nAn independent comparison.";
      row.findings = [
        { heading: "One linked publication", body: "Two versions of the same study.", item_ids: [published.id] },
        { heading: "Replication", body: "An independent comparison.", item_ids: [addedPaper.id] },
      ];
      writeFileSync(currentPath, JSON.stringify(current));
      const output = join(temporary, "dist");
      execFileSync(process.execPath, ["node_modules/.bin/astro", "build", "--outDir", output], {
        env: { ...process.env, TRENDBIO_DATA_ROOT: data },
      });
      const reentry = readFileSync(join(output, `topic/${returning.slug}/index.html`), "utf8");
      const paperIndex = reentry.split('aria-label="Source papers"')[1].split("</nav>")[0];
      const sourceIds = [...paperIndex.matchAll(/href="#source-([^"]+)"/g)].map(match => decodeURIComponent(match[1]));
      expect(sourceIds).not.toContain(published.preprint_id);
      for (const id of [published.id, addedPaper.id]) {
        expect(sourceIds).toContain(id);
        expect(reentry).toContain(`aria-label="Source ${sourceIds.indexOf(id) + 1}: `);
      }
      expect(headings(reentry).slice(0, 5)).toEqual(["Research activity", "Source papers", "What the studies found", "Papers added since Oct 30, 2026", "Published papers"]);
      expect(section(reentry, "added")).toContain(addedPaper.url);
      expect(section(reentry, "added")).not.toContain(published.url);
      for (const page of [reentry, readFileSync(join(output, "day/2026-11-01/papers/index.html"), "utf8")]) {
        expect(page).toMatch(/<h3[^>]*>One linked publication<\/h3>/);
        expect(page).toMatch(/<h3[^>]*>Replication<\/h3>/);
        expect(page).toContain(`href="${addedPaper.url}" title="${addedPaper.title}"`);
        expect(page.split("An independent comparison.")).toHaveLength(2);
      }
      expect(section(reentry, "added").split(`href="${addedPaper.url}"`)).toHaveLength(2);
      const html = readFileSync(join(output, `topic/${slug}/index.html`), "utf8");
      expect(headings(html)).toEqual(["Research activity", "Source papers", "Editor's note", "Published papers", "Preprints", "Code &amp; tools", "Industry", "Papers in later updates", "Topic history"]);
      expect(html).toContain("#2 ·");
      expect(html).toContain('href="/day/2026-11-01/"');
      expect(section(html, "published")).toContain(published.url);
      expect(section(html, "later-papers")).toContain(laterPaper.url);
      expect(section(html, "later-papers")).toContain("2026-11-02");
      const citations = readFileSync(join(output, `topic/${slug}/citations.bib`), "utf8");
      expect(citations).toContain(published.url);
      expect(citations).not.toContain(laterPaper.url);
      const archive = JSON.parse(readFileSync(join(output, "archive-search.json"), "utf8"));
      expect(archive.find((record: { url: string }) => record.url === `/day/2026-10-30/papers/#${slug}`).content)
        .toContain("Archived calibration measurements\nEarlier calibration used a separate reference.");
      expect(archive.filter((record: { url: string; content: string }) => record.url.endsWith(`#${slug}`) && record.content.includes(laterPaper.title)))
        .toMatchObject([{ url: `/day/2026-10-31/papers/#${slug}`, filters: { field: ["computational"] } }]);
      expect(section(html, "topic-history")).not.toContain("2026-11-02");
      const short = readFileSync(join(output, `topic/${other.slug}/index.html`), "utf8");
      const archived = loadDay(domain, "2026-11-01")!.ranked.find(row => row.slug === other.slug)!;
      expect(short).toContain(`#${archived.rank} ·`);
      expect(short).toContain(archived.headline);
      const week = readFileSync(join(output, "week/2026-W44/index.html"), "utf8");
      const issued = loadDay(domain, "2026-11-01")!.ranked.find(row => row.slug === slug)!;
      expect(week).toContain(issued.headline);
      expect(week).not.toContain("Auto Label Example");
      expect(short).not.toContain('class="sparkline"');
      expect(short).not.toContain("Editor's note");
      expect(headings(short)).toEqual(["Research activity", "Topic history"]);
      expect(short).not.toContain("Export citations (BibTeX)");
      expect(existsSync(join(output, `topic/${other.slug}/citations.bib`))).toBe(false);
      expect(section(short, "topic-history")).toContain("/day/2026-10-31/");
      expect(section(short, "topic-history")).not.toContain("/day/2026-11-01/");
      expect(existsSync(join(output, `topic/${neverRankedSlug}`))).toBe(true);
      const index = readFileSync(join(output, "topics/index.html"), "utf8");
      const links = [...index.matchAll(/href="\/topic\/([^/]+)\/"/g)].map((match) => match[1]);
      expect(links.at(-1)).toBe(other.slug);
      expect(links).toHaveLength(40);
      expect(links).not.toContain(neverRankedSlug);
    } finally {
      rmSync(temporary, { recursive: true, force: true });
    }
  });
});

it("breaks long scientific prose at a sentence boundary without changing the text", () => {
  const sentence = "The comparison by Smith et al. reports a mean of 2.75 units across the groups.";
  const source = Array(9).fill(sentence).join(" ");
  const paragraphs = readingParagraphs(source);
  expect(paragraphs.length).toBeGreaterThan(1);
  expect(paragraphs.join(" ")).toBe(source);
  expect(paragraphs.every(part => part.endsWith("groups."))).toBe(true);
  expect(readingParagraphs(sentence)).toEqual([sentence]);
});
