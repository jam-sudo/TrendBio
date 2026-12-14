import { execFileSync } from "node:child_process";
import { cpSync, existsSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { allTopics, industryItems, latestDay, loadDays } from "../src/lib/data";
import { growthContext } from "../src/lib/scoring";

const readPage = (path: string) => readFileSync(`dist/${path}`, "utf8");
const cards = (html: string) => [...html.matchAll(/<article\b[^>]*data-topic-cats="[^"]*"[^>]*>[\s\S]*?<\/article>/g)].map(([card]) => card);

it("reconstructs legacy growth baselines as of the issue and prefers stored provenance", () => {
  const entry = allTopics("computational")[0].history[0], signals = entry.signals;
  const date = "2026-11-13";
  const at = (date: string) => ({ ...entry, date, item_ids: ["paper"] });
  expect(growthContext(signals, date, [at(date), at("2026-11-02"), at("2026-12-01")])).toBe("vs field median");
  expect(growthContext(signals, date, [at(date), at("2026-10-30")])).toBe("vs 4-wk avg");
  expect(growthContext(signals, date, [at(date), at("2026-10-16")], 28)).toBe("vs field median");
  expect(growthContext(signals, date, [at(date), at("2026-10-16"), at("2026-09-18")], 28)).toBe("vs prior-window avg");
  expect(growthContext(signals, date, [])).toBe("vs baseline");
  expect(growthContext({ ...signals, rise_baseline: "field_median" }, date, [])).toBe("vs field median");
});

describe("built landing, day and archive pages", () => {
  it.each(["index.html", "day/2026-11-01/index.html", "topic/protein-design-binders-a1b2/index.html", "about/index.html", "search/index.html"])(
    "%s has one search form and no Search navigation link", path => {
      const html = readPage(path);
      const header = html.match(/<header\b[^>]*>[\s\S]*?<\/header>/)![0];
      expect(html.match(/<form\b[^>]*role="search"/g)).toHaveLength(1);
      expect(header.match(/<nav\b[^>]*>[\s\S]*?<\/nav>/)![0]).not.toContain('href="/search/"');
      if (path === "search/index.html") {
        expect(header).not.toContain('<form');
        return;
      }
      const form = header.match(/<form\b[^>]*>[\s\S]*?<\/form>/)![0];
      expect(form).toContain('action="/search/" method="get"');
      expect(form).toContain('name="q"');
      expect(form).toContain(path.startsWith("topic/") ? 'placeholder="Search topics"' : 'placeholder="Search topics, papers, tools"');
      expect(form).toContain('<label class="sr-only" for="header-search-query">Search topics</label>');
      expect(form.match(/<input\b[^>]*type="search"/g)).toHaveLength(1);
      expect(form.includes('name="field" value="computational"')).toBe(path !== "about/index.html");
      expect(header.indexOf(form)).toBeGreaterThan(header.indexOf('</nav>'));
      expect(html).not.toMatch(/\/pagefind\/|search-match/);
      const scriptPath = html.match(/<script type="module" src="([^"]+)"/)![1];
      const script = readPage(scriptPath.slice(1));
      expect(script).toContain('header-search-query');
      // Includes Vite's dynamic-import preload runtime.
      expect(Buffer.byteLength(script)).toBeLessThan(4600);
    },
  );

  it("bundles the search helper under a content-hashed URL instead of the public root", () => {
    expect(existsSync("dist/search-match.js")).toBe(false);
    expect(readdirSync("dist/_astro").filter(path => /^search-match\.[\w-]+\.js$/.test(path))).toHaveLength(1);
    expect(readPage("index.html")).not.toMatch(/\/pagefind\/|search-match/);
  });

  it("shows recent fixture industry evidence below the home and day rankings", () => {
    const day = latestDay("computational")!;
    const items = industryItems("computational", day.date);
    expect(items).toHaveLength(8);
    for (const path of ["index.html", `day/${day.date}/index.html`]) {
      const html = readPage(path);
      expect(html).toContain('id="from-industry-heading"');
      expect(html.indexOf('id="from-industry-heading"')).toBeGreaterThan(html.indexOf('Show 20 more'));
      for (const item of items) {
        expect(html).toContain(`href="${item.url}"`);
        expect(html).toContain(item.title);
        expect(html).toContain(item.summary!);
        expect(html).toContain(item.org!);
      }
    }
  });

  it("links forty leaderboard rows with twenty open and gives rank one a larger summary", () => {
    const html = readPage("index.html");
    const rendered = cards(html);
    const day = latestDay("computational")!;
    expect(rendered).toHaveLength(40);
    expect(html.match(/\bdata-topic-cats="/g)).toHaveLength(40);
    expect(rendered[0]).toMatch(/class="[^"]*\bfeatured\b/);
    expect(html).toContain('class="topic-list"');
    expect(rendered.slice(0, 5).every((row) => row.includes('topic-card'))).toBe(true);
    const details = html.match(/<details\b[^>]*data-more-topics[^>]*>[\s\S]*?<\/details>/)![0];
    expect(details).toContain('Show 20 more');
    expect(cards(details)).toHaveLength(20);
    expect(cards(html.replace(details, ""))).toHaveLength(20);
    expect(details).not.toMatch(/<details[^>]*\bopen\b/);
    day.ranked.forEach((topic, index) => {
      expect(rendered[index]).toContain(`href="/topic/${topic.slug}/"`);
      expect(rendered[index]).toContain(topic.headline);
      if (index < 5) expect(rendered[index]).toContain(topic.summary);
      else {
        expect(rendered[index]).toMatch(/class="compact-row(?: |")/);
        expect(rendered[index]).not.toContain(topic.summary);
      }
    });
  });

  it("renders the dated page without a hero and with the backfill notice", () => {
    const html = readPage("day/2026-10-30/index.html");
    expect(html).toMatch(/<h1[^>]*>[\s\S]*?2026-10-30[\s\S]*?<\/h1>/);
    expect(html).toContain("Code and industry signals are partial for backfilled days.");
    expect(html).not.toContain('class="hero"');
    expect(cards(html)).toHaveLength(5);
    expect(html.match(/<main\b[\s\S]*?<\/main>/)![0]).not.toMatch(/<details\b[^>]*data-more-topics/);
    expect(html).toContain("1 preprint · 1 published · 1 tool · 1 industry · ↑ 4.3× vs 4-wk avg");
    expect(html).toContain("4 preprints");
  });

  it("renders a quiet day without cards and preserves its backfill notice", () => {
    const html = readPage("day/2026-10-29/index.html");
    expect(html).toContain("Quiet day: no topic cleared the bar.");
    expect(html).toContain("Code and industry signals are partial for backfilled days.");
    expect(cards(html)).toHaveLength(0);
    expect(html).toContain("Some sources or summaries were unavailable for this run.");
  });

  it("renders monthly calendars with only the top topic and links to each full day", () => {
    const html = readPage("archive/index.html");
    const sections = [...html.matchAll(/<section\b[^>]*class="archive-month"[^>]*>[\s\S]*?<\/section>/g)].map(([section]) => section);
    expect(sections).toHaveLength(2);
    expect(sections[0]).toContain("November 2026");
    expect(sections[1]).toContain("October 2026");
    expect(sections[0].match(/<h2\b[^>]*>[\s\S]*?<\/h2>/)![0]).not.toContain("backfilled");
    expect(sections[1].match(/<h2\b[^>]*>[\s\S]*?<\/h2>/)![0]).toContain("partly backfilled");
    expect(html).toContain('href="#month-2026-11"');
    expect(html).toContain('href="#month-2026-10"');
    const cells = [...html.matchAll(/<a\b[^>]*href="\/day\/(\d{4}-\d{2}-\d{2})\/"[^>]*>[\s\S]*?<\/a>/g)];
    expect(cells.map(([, date]) => date)).toEqual(["2026-11-01", "2026-10-29", "2026-10-30", "2026-10-31"]);
    for (const day of loadDays("computational")) {
      const cell = cells.find(([, date]) => date === day.date)![0];
      const top = day.ranked.find(({ rank }) => rank === 1);
      expect(cell).toContain(`datetime="${day.date}"`);
      expect(cell).toContain('class="mobile-name sr-only"');
      expect(cell).toContain(top?.headline ?? "quiet");
      if (top) expect(cell).toMatch(/<svg[^>]*width="16"/);
      else expect(cell).toMatch(/class="badge quiet"[^>]*>QUIET<\/span>/);
      expect(cell.includes("PARTIAL")).toBe(day.run.status === "degraded");
      for (const topic of day.ranked.filter(({ rank }) => rank !== 1)) expect(cell).not.toContain(topic.headline);
    }
    expect(cells.find(([, date]) => date === "2026-10-30")![0]).not.toContain("BACKFILLED");
    expect(cells.find(([, date]) => date === "2026-10-29")![0]).toContain("PARTIAL");
    expect(html).not.toContain('href="/day/2026-10-28/"');
    expect(html).toContain('datetime="2026-10-28"');
    expect(html).not.toContain('href="/topic/');
    expect(html).not.toContain("<table");
    expect(readPage("index.html")).toMatch(/href="\/archive\/"[^>]*>Archive/);
  });

  it("renders degraded notices and signal count/rise boundaries on both landing and day pages", () => {
    const temporary = mkdtempSync(resolve(".landing-test-"));
    try {
      const data = join(temporary, "data");
      cpSync("../fixtures/data/computational/days", join(data, "computational/days"), { recursive: true });
      cpSync("../fixtures/data/computational/topics", join(data, "computational/topics"), { recursive: true });
      const day = latestDay("computational")!;
      day.run.status = "degraded";
      day.run.backfilled = true;
      day.ranked.find(({ rank }) => rank === 2)!.headline = "Unique November rank-two headline";
      day.ranked[0].signals = { preprint: 7, published: 2, code: 2, industry: 1, rise_ratio: 4, star_gain_7d: 0 };
      day.ranked[1].signals = { preprint: 1, published: 0, code: 1, industry: 0, rise_ratio: 1.49, star_gain_7d: 0 };
      day.ranked[2].signals = { preprint: 0, published: 0, code: 0, industry: 0, rise_ratio: 1.5, star_gain_7d: 0 };
      day.ranked[3].signals = { preprint: 0, published: 0, code: 0, industry: 0, rise_ratio: 0, star_gain_7d: 0 };
      writeFileSync(join(data, `computational/days/${day.date}.json`), JSON.stringify(day));
      const partial = loadDays("computational").find(({ date }) => date === "2026-10-31")!;
      partial.run.status = "degraded";
      partial.run.backfilled = false;
      writeFileSync(join(data, `computational/days/${partial.date}.json`), JSON.stringify(partial));
      const output = join(temporary, "dist");
      execFileSync(process.execPath, ["node_modules/.bin/astro", "build", "--outDir", output], {
        env: { ...process.env, TRENDBIO_DATA_ROOT: data },
      });
      const archive = readFileSync(join(output, "archive/index.html"), "utf8");
      const cell = archive.match(new RegExp(`<a\\b[^>]*href="/day/${day.date}/"[^>]*>[\\s\\S]*?</a>`))![0];
      expect(cell).toContain(day.ranked.find(({ rank }) => rank === 1)!.headline);
      expect(archive).not.toContain("Unique November rank-two headline");
      expect(cell).toContain("PARTIAL");
      expect(archive.match(/<a\b[^>]*href="\/day\/2026-10-31\/"[^>]*>[\s\S]*?<\/a>/)![0]).toContain("PARTIAL");
      expect(archive).not.toContain("BACKFILLED");
      const novemberHeading = archive.match(/<h2\b[^>]*id="heading-2026-11"[^>]*>[\s\S]*?<\/h2>/)![0];
      expect(novemberHeading).toContain("in progress");
      expect(novemberHeading).not.toContain("partly backfilled");
      for (const page of ["index.html", `day/${day.date}/index.html`]) {
        const html = readFileSync(join(output, page), "utf8");
        expect(html).toContain("Some sources or summaries were unavailable for this run.");
        expect(html).toContain("Code and industry signals are partial for backfilled days.");
        expect(html).not.toContain('id="from-industry-heading"');
        expect(html).not.toContain('id="from-code-heading"');
        const rendered = cards(html);
        expect(rendered[0]).toContain("7 preprints · 2 published · 2 tools · 1 industry · ↑ 4.0× vs field median");
        expect(rendered[1]).toContain("1 preprint · 1 tool");
        expect(rendered[1]).not.toMatch(/↑|0 published|0 industry/);
        expect(rendered[2]).toContain("↑ 1.5× vs field median");
        expect(rendered[2]).not.toMatch(/0 preprints|0 published|0 tools|0 industry/);
        expect(rendered[3]).not.toContain('class="signal-line"');
      }
    } finally {
      rmSync(temporary, { recursive: true, force: true });
    }
  });
});
