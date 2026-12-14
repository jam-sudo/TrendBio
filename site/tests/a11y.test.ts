import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync } from "node:fs";
import { editions, editionInfo } from "../src/lib/editions";
import AxeBuilder from "@axe-core/playwright";
import { preview } from "astro";
import { chromium, type Browser, type Page } from "playwright";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it } from "vitest";

describe("built site accessibility and responsive layout", () => {
  let server: Awaited<ReturnType<typeof preview>> | undefined;
  let browser: Browser | undefined;
  let page: Page;
  let unavailable: string | undefined;

  beforeAll(async () => {
    if (!existsSync(chromium.executablePath())) {
      try {
        execFileSync(process.execPath, ["node_modules/playwright/cli.js", "install", "chromium"], {
          timeout: 60_000, stdio: "pipe",
        });
      } catch (error) {
        unavailable = `Skipping browser checks: Chromium could not be installed; run npx playwright install chromium. ${String(error)}`;
        console.warn(unavailable);
        return;
      }
    }
    browser = await chromium.launch({ headless: true, executablePath: chromium.executablePath() });
    server = await preview({ server: { host: "127.0.0.1" }, logLevel: "error" });
  }, 90_000);

  beforeEach(async (context) => {
    if (unavailable) context.skip(unavailable);
    const browserContext = await browser!.newContext({ viewport: { width: 1280, height: 900 } });
    page = await browserContext.newPage();
  });

  afterEach(async () => { await page?.context().close(); });
  afterAll(async () => {
    await browser?.close();
    await server?.stop();
  });

  it.each(["dark", "light"].flatMap(theme => ["/", "/day/2026-11-01/", "/week/2026-W44/", "/topic/protein-design-binders-a1b2/", "/topics/", "/map/", "/archive/", "/about/", "/search/?q=Binder"].map(path => ({ theme, path }))))(
    "$path in $theme has zero WCAG A/AA violations and accessible landmarks", async ({ theme, path }) => {
      await page.addInitScript(theme => localStorage.setItem("trendbio-theme", theme), theme);
      const response = await page.goto(`http://127.0.0.1:${server!.port}${path}`);
      expect(response?.status()).toBe(200);
      await page.locator('input[type="search"]').waitFor({ state: "visible" });
      expect(await page.getByRole("search").count()).toBe(1);
      if (path.startsWith("/week/")) await page.locator("main details").evaluate(details => details.setAttribute("open", ""));
      const { violations } = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22a", "wcag22aa"]).analyze();
      console.log(`axe ${theme} ${path}: ${violations.length} WCAG 2.2 A/AA violations`);
      expect(violations).toEqual([]);
      expect(await page.locator('header nav a[href="/map/"]').textContent()).toBe("Map");
      for (const selector of ["header", "header nav[aria-label]", "main#main", "footer", "h1"]) {
        expect(await page.locator(selector).count(), selector).toBe(1);
      }
      await page.keyboard.press("Tab");
      expect(await page.locator("a[href='#main']").evaluate((link) => link === document.activeElement)).toBe(true);
      expect(await page.locator("a[href='#main']").evaluate((link) => getComputedStyle(link).outlineStyle)).toBe("solid");
      await page.keyboard.press("Enter");
      await page.waitForURL(url => url.hash === "#main", { timeout: 10_000 });
      expect(await page.evaluate(() => document.activeElement?.id === "main")).toBe(true);
      if (path === "/") expect(await page.locator(".helix").getAttribute("aria-hidden")).toBe("true");
      if (path.startsWith("/topic/")) expect(await page.locator(".sparkline").getAttribute("aria-label")).toBeTruthy();
    }, 30_000,
  );

  it("pauses hero motion from the keyboard and remembers the choice across fields", async () => {
    await page.emulateMedia({ reducedMotion: "no-preference" });
    await page.goto(`http://127.0.0.1:${server!.port}/`);
    await page.getByRole("button", { name: "Pause animation" }).focus();
    await page.keyboard.press("Enter");
    expect(await page.locator(".helix-flow").evaluate(el => getComputedStyle(el).animationPlayState)).toBe("paused");
    await page.goto(`http://127.0.0.1:${server!.port}/computer-information/`);
    const play = page.getByRole("button", { name: "Play animation" });
    expect(await play.isVisible()).toBe(true);
    await play.click();
    expect(await page.locator(".typing").first().evaluate(el => getComputedStyle(el).animationPlayState)).toBe("running");
    await page.emulateMedia({ reducedMotion: "reduce" });
    expect(await page.locator(".motion-toggle").isVisible()).toBe(false);
  });

  it("keeps hero animations opt-in to the no-preference media query", async () => {
    for (const path of ["/", "/physics/"]) {
      await page.goto(`http://127.0.0.1:${server!.port}${path}`);
      const unguarded = await page.evaluate(() => {
        function scan(rules: CSSRuleList, motionAllowed: boolean): string[] {
          return Array.from(rules).flatMap(rule => {
            if (rule instanceof CSSGroupingRule) {
              return scan(rule.cssRules, motionAllowed || (rule instanceof CSSMediaRule && rule.conditionText === "(prefers-reduced-motion: no-preference)"));
            }
            return !motionAllowed && rule instanceof CSSStyleRule && rule.style.animationName ? [rule.selectorText] : [];
          });
        }
        return Array.from(document.styleSheets).flatMap(sheet => scan(sheet.cssRules, false));
      });
      expect(unguarded).toEqual([]);
    }
  });

  it.each(editions)("renders a field-specific landing with motion and a still version for %s", async field => {
    await page.setViewportSize({ width: 320, height: 640 });
    await page.goto(`http://127.0.0.1:${server!.port}/${field}/`);
    const hero = page.locator(".hero");
    const art = hero.locator(`svg[data-field="${field}"]`);
    expect(await page.getByRole("heading", { level: 1 }).count()).toBe(1);
    expect(await hero.locator("h1").textContent()).toContain("What moved");
    expect(await hero.textContent()).toContain(editionInfo[field].stage === "Pilot" ? "Pilot editions on selected dates." : "today?");
    expect(await art.getAttribute("aria-hidden")).toBe("true");
    expect(await art.evaluate(svg => svg.getAnimations({ subtree: true }).length)).toBeGreaterThan(0);
    const box = (await art.boundingBox())!;
    expect(box.x + box.width / 2).toBeCloseTo(160, 1);
    expect(box.y + box.height).toBeLessThan(640);
    await page.emulateMedia({ reducedMotion: "reduce" });
    expect(await art.evaluate(svg => svg.getAnimations({ subtree: true }).length)).toBe(0);
  });

  it.each([
    { width: 1280, height: 800, maxY: 350 },
    { width: 390, height: 844, maxY: 390 },
    { width: 320, height: 640, maxY: 390 },
  ])("keeps the first research headline visible and helix proportional at $width", async ({ width, height, maxY }) => {
    await page.setViewportSize({ width, height });
    await page.goto(`http://127.0.0.1:${server!.port}/`);
    await page.evaluate(() => document.fonts.ready);
    expect(await page.locator("h1").count()).toBe(1);
    const picks = page.locator(".highlights .leaders");
    expect(await picks.locator("article").evaluateAll(cards => cards.map(card => card.dataset.rank))).toEqual(["1", "2", "3"]);
    expect(await picks.locator(".rank [aria-hidden]").allTextContents()).toEqual(["🥇", "🥈", "🥉"]);
    expect(await page.locator("#rankings h2").innerText()).toBe("Ranks 4–40");
    expect(await page.locator(".topic-list article").first().getAttribute("data-rank")).toBe("4");
    const ranks = await page.locator("article[data-rank]").evaluateAll(cards => cards.map(card => Number(card.dataset.rank)));
    expect(ranks).toEqual(Array.from({ length: 40 }, (_, i) => i + 1));
    expect(await picks.locator('a.topic-link[href^="/topic/"]').count()).toBe(3);
    expect(await picks.evaluate(list => list.scrollWidth <= list.clientWidth)).toBe(true);
    expect((await page.locator(".highlights .topic-link").first().boundingBox())!.y).toBeLessThanOrEqual(maxY);
    expect(await page.locator('.highlights a[href="#rankings"]').count()).toBe(1);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
    const helix = (await page.locator(".helix").boundingBox())!;
    expect(helix.width / helix.height).toBeCloseTo(320 / 120, 5);
    expect(helix.x + helix.width / 2).toBeCloseTo(width / 2, 1);
    expect(helix.height).toBe(width > 640 ? 72 : 36);
    const title = await page.locator("h1").evaluate(el => ({ height: el.clientHeight, line: parseFloat(getComputedStyle(el).lineHeight) }));
    if (width >= 390) expect(title.height / title.line).toBeCloseTo(width > 640 ? 1 : 2, 1);
    await page.emulateMedia({ reducedMotion: "no-preference" });
    expect(await page.locator(".helix-flow").evaluate(el => getComputedStyle(el).animationName)).toBe("helix-turn");
  });

  it.each([801, 1280, 1440])("aligns the Top 3 when headlines and statistics wrap at %i", async width => {
    await page.setViewportSize({ width, height: 1000 });
    await page.goto(`http://127.0.0.1:${server!.port}/`);
    await page.evaluate(() => document.fonts.ready);
    const cards = page.locator(".leaders article");
    await cards.nth(1).evaluate(card => {
      card.querySelector("h2")!.textContent = "Long research headline ".repeat(5);
      const row = card.querySelector(".stat-row")!;
      row.append(...Array.from(row.children, stat => stat.cloneNode(true)));
    });
    for (const selector of ["h2", ".summary", ".signal-line"]) {
      const tops = await cards.locator(selector).evaluateAll(elements => elements.map(el => el.getBoundingClientRect().top));
      expect(tops).toHaveLength(3);
      expect(Math.max(...tops) - Math.min(...tops), selector).toBeLessThan(1);
    }
    expect(await cards.evaluateAll(rows => rows.every(row => row.scrollWidth <= row.clientWidth))).toBe(true);
  });

  it.each(["/", "/week/2026-W44/", "/month/2026-11/"])("aligns ranking controls on %s", async path => {
    await page.goto(`http://127.0.0.1:${server!.port}${path}`);
    await page.evaluate(() => document.fonts.ready);
    const tabs = (await page.locator(".ranking-heading .period-links").boundingBox())!;
    const heading = (await page.locator(".ranking-heading h2").boundingBox())!;
    const link = (await page.locator(".ranking-heading > a").boundingBox())!;
    expect(tabs.x + tabs.width).toBeLessThan(heading.x);
    expect(heading.x + heading.width).toBeLessThan(link.x);
    expect(tabs.y + tabs.height / 2).toBeCloseTo(heading.y + heading.height / 2, 1);
    expect(link.y + link.height / 2).toBeCloseTo(heading.y + heading.height / 2, 1);
    await page.setViewportSize({ width: 390, height: 844 });
    const mobileTabs = (await page.locator(".ranking-heading .period-links").boundingBox())!;
    expect((await page.locator(".ranking-heading h2").boundingBox())!.y).toBeGreaterThan(mobileTabs.y + mobileTabs.height);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(390);
  });

  it.each([320, 390])("fits the header search below navigation without overflow at %ipx", async width => {
    await page.setViewportSize({ width, height: 900 });
    for (const path of ["/", "/day/2026-11-01/", "/topic/protein-design-binders-a1b2/", "/about/"]) {
      await page.goto(`http://127.0.0.1:${server!.port}${path}`);
      await page.evaluate(() => document.fonts.ready);
      const input = page.locator('input[type="search"]');
      const box = (await input.boundingBox())!;
      const nav = (await page.locator("header nav").boundingBox())!;
      expect(box.y).toBeGreaterThan(nav.y + nav.height);
      expect(box.width).toBe(Math.min(width - 32, 480));
      expect(box.x).toBeCloseTo((width - box.width) / 2);
      expect(box.height).toBeGreaterThanOrEqual(44);
      await input.focus();
      expect(await input.evaluate(el => getComputedStyle(el).outlineStyle)).toBe("solid");
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
    }
  });

  it("keeps weekly statistics visible and filters compact rows on mobile", async () => {
    await page.setViewportSize({ width: 375, height: 812 });
    await page.goto(`http://127.0.0.1:${server!.port}/week/2026-W44/`);
    await page.locator("main details summary").click();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(375);
    expect(await page.locator("details .stat-row").first().isVisible()).toBe(true);
    const chip = page.locator('[data-cat="tools-infra"]');
    await chip.click();
    const visible = page.locator("[data-topic-cats]:visible");
    expect(await visible.count()).toBeGreaterThan(0);
    expect(await visible.evaluateAll(rows => rows.every(row => row.getAttribute("data-topic-cats")!.split(" ").includes("tools-infra")))).toBe(true);
  });

  it.each(["dark", "light"].flatMap(theme => [320, 390].map(width => ({ theme, width }))))(
    "shows complete compact headlines and categories at $width px in $theme", async ({ theme, width }) => {
      await page.setViewportSize({ width, height: 900 });
      await page.addInitScript(theme => localStorage.setItem("trendbio-theme", theme), theme);
      for (const path of ["/", "/week/2026-W44/"]) {
        await page.goto(`http://127.0.0.1:${server!.port}${path}`);
        await page.locator("details[data-more-topics]").evaluateAll(elements => elements.forEach(el => el.setAttribute("open", "")));
        await page.evaluate(() => document.fonts.ready);
        const rows = await page.locator(".compact-row").evaluateAll(elements => elements.map(row => {
          const copy = row.querySelector(".compact-copy")!.getBoundingClientRect();
          const meta = row.querySelector(".compact-meta")!.getBoundingClientRect();
          return {
            copyBottom: copy.bottom, metaTop: meta.top,
            text: [...row.querySelectorAll(".compact-headline, .compact-category")].map(el => ({
              client: el.clientWidth, scroll: el.scrollWidth,
              height: el.clientHeight, scrollHeight: el.scrollHeight,
              overflow: getComputedStyle(el).textOverflow,
              wrap: getComputedStyle(el).whiteSpace,
              clamp: getComputedStyle(el).webkitLineClamp,
            })),
          };
        }));
        expect(rows).toHaveLength(35);
        for (const row of rows) {
          expect(row.metaTop).toBeGreaterThanOrEqual(row.copyBottom);
          for (const text of row.text) {
            expect(text.client).toBeGreaterThan(0);
            expect(text.scroll).toBeLessThanOrEqual(text.client);
            expect(text.scrollHeight).toBeLessThanOrEqual(text.height);
            expect(text.overflow).not.toBe("ellipsis");
            expect(text.wrap).toBe("normal");
            expect(text.clamp).toBe("none");
          }
        }
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
        expect((await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22a", "wcag22aa"]).analyze()).violations).toEqual([]);
      }
    }, 30_000,
  );

  it.each([640, 1280])("shows the entire compact headline at %ipx", async width => {
    await page.setViewportSize({ width, height: 900 });
    await page.goto(`http://127.0.0.1:${server!.port}/`);
    await page.locator("details[data-more-topics]").evaluate(el => el.setAttribute("open", ""));
    await page.evaluate(() => document.fonts.ready);
    const headlines = await page.locator(".compact-headline").evaluateAll(elements => elements.map(el => ({
      height: el.getBoundingClientRect().height,
      lineHeight: parseFloat(getComputedStyle(el).lineHeight),
      wrap: getComputedStyle(el).whiteSpace, width: el.clientWidth, scrollWidth: el.scrollWidth,
    })));
    expect(headlines).toHaveLength(35);
    for (const headline of headlines) {
      expect(headline.wrap).toBe("normal");
      expect(headline.height).toBeGreaterThanOrEqual(headline.lineHeight - 0.1);
      expect(headline.scrollWidth).toBeLessThanOrEqual(headline.width + 1);
    }
  });

  it.each([390, 1280])("fits synthesis hard limits without overflow at %ipx", async (width) => {
    const headline = "Protocol-matched benchmarks test whether learned molecular models outperform conventional models across diverse targets.";
    const summary = "New benchmarks compare molecular models with conventional methods using matched protocols, testing how training data and evaluation choices affect performance across targets and experimental conditions in protein design.";
    expect(headline.length).toBe(120);
    expect(summary.length).toBe(220);
    await page.setViewportSize({ width, height: 900 });
    const screenshots = "/tmp/trendbio-synthesis-layout";
    mkdirSync(screenshots, { recursive: true });
    await page.route("**/map/", async route => {
      const response = await route.fetch();
      const body = (await response.text()).replace(
        /(<script[^>]*id="topic-map-data"[^>]*>)([\s\S]*?)(<\/script>)/,
        (_, open, json, close) => {
          const map = JSON.parse(json);
          for (const point of map.points) point.headline = headline;
          return open + JSON.stringify(map) + close;
        },
      );
      await route.fulfill({ response, body });
    });
    for (const [name, path] of [["home", "/"], ["day", "/day/2026-11-01/"],
      ["topic", "/topic/protein-design-binders-a1b2/"], ["map", "/map/"]]) {
      await page.goto(`http://127.0.0.1:${server!.port}${path}`);
      await page.evaluate(() => document.fonts.ready);
      if (name === "map") {
        await page.waitForFunction(() => document.querySelector("canvas")!.width > 0);
        const point = await page.locator("#topic-map-data").evaluate(el => JSON.parse(el.textContent!).points[0]);
        const canvas = (await page.locator("canvas").boundingBox())!;
        await page.mouse.move(canvas.x + 24 + point.x * (canvas.width - 48), canvas.y + 24 + point.y * (canvas.height - 48));
        expect(await page.locator(".map-tooltip").isVisible()).toBe(true);
        expect(await page.locator(".map-tooltip strong").textContent()).toBe(headline);
        const tooltip = (await page.locator(".map-tooltip").boundingBox())!;
        expect(tooltip.x).toBeGreaterThanOrEqual(canvas.x);
        expect(tooltip.x + tooltip.width).toBeLessThanOrEqual(canvas.x + canvas.width);
        expect(tooltip.y + tooltip.height).toBeLessThanOrEqual(canvas.y + canvas.height);
      } else {
        await page.locator(".topic-card h2, .compact-headline, article.prose h1").evaluateAll(
          (elements, text) => elements.forEach(el => { el.textContent = text; }), headline,
        );
        await page.locator(".topic-card .summary").evaluateAll(
          (elements, text) => elements.forEach(el => { el.textContent = text; }), summary,
        );
        if (name !== "topic") {
          expect(await page.locator(".topic-card .summary").first().textContent()).toBe(summary);
          await page.locator("details[data-more-topics]").evaluateAll(elements => elements.forEach(el => el.setAttribute("open", "")));
          const rows = await page.locator(".compact-row").evaluateAll(elements => elements.map(el => ({
            names: !!el.querySelector(".tool-names"), height: el.getBoundingClientRect().height, client: el.clientHeight, scroll: el.scrollHeight,
          })));
          expect(rows.length).toBeGreaterThan(0);
          for (const row of rows) {
            if (row.names || width < 640) expect(row.height).toBeGreaterThanOrEqual(56);
            else expect(row.height).toBeGreaterThanOrEqual(40);
            expect(row.scroll).toBe(row.client);
          }
        }
      }
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
      const overflowing = await page.locator(".topic-card, .topic-card h2, .topic-card .summary, article.prose h1, .map-tooltip").evaluateAll(
        elements => elements.filter(el => el.clientWidth > 0 && (el.scrollWidth > el.clientWidth || el.scrollHeight > el.clientHeight)).map(el => el.className || el.tagName),
      );
      expect(overflowing).toEqual([]);
      await page.screenshot({ path: `${screenshots}/${name}-${width}.png`, fullPage: name !== "map" });
    }
  });

  it.each([320, 390, 1280])("keeps topic and paper links independently clickable with visible keyboard focus at %ipx", async width => {
    await page.setViewportSize({ width, height: 900 });
    await page.goto(`http://127.0.0.1:${server!.port}/`);
    for (const selector of [".topic-card", ".compact-row"]) {
      const row = page.locator(selector).filter({ has: page.locator(".tool-names") }).first();
      const main = row.locator(".topic-link");
      await main.focus();
      expect(await main.evaluate(el => getComputedStyle(el, "::after").outlineStyle)).toBe("solid");
      await page.keyboard.press("Tab");
      const paper = row.locator(".tool-names a").first();
      expect(await paper.evaluate(el => el === document.activeElement)).toBe(true);
      expect(await paper.evaluate(el => getComputedStyle(el).outlineStyle)).toBe("solid");
      await page.context().route("https://**/*", route => route.fulfill({ body: "Paper" }));
      const popupPromise = page.waitForEvent("popup");
      await paper.click();
      const popup = await popupPromise;
      await popup.waitForLoadState();
      expect(popup.url()).toBe(await paper.getAttribute("href"));
      expect(await popup.evaluate(() => window.opener)).toBeNull();
      await popup.close();
      const href = await main.getAttribute("href");
      await row.click({ position: { x: 3, y: 3 } });
      await page.waitForURL(url => url.pathname === href);
      await page.goto(`http://127.0.0.1:${server!.port}/`);
    }
  });

  it("switches themes from the keyboard and remembers the choice across pages", async () => {
    await page.emulateMedia({ colorScheme: "dark", reducedMotion: "reduce" });
    await page.goto(`http://127.0.0.1:${server!.port}/`);
    const toggle = page.locator("#theme-toggle");
    expect(await page.locator("html").getAttribute("data-theme")).toBe("dark");
    expect(await toggle.getAttribute("aria-label")).toBe("Switch to light theme");
    expect(await toggle.getAttribute("aria-pressed")).toBe("false");
    expect(await page.locator(".helix-flow").evaluate(el => getComputedStyle(el).animationName)).toBe("none");
    await toggle.focus();
    await page.keyboard.press("Enter");
    expect(await page.locator("html").getAttribute("data-theme")).toBe("light");
    expect(await toggle.getAttribute("aria-label")).toBe("Switch to dark theme");
    expect(await toggle.getAttribute("aria-pressed")).toBe("true");
    expect(await page.evaluate(() => localStorage.getItem("trendbio-theme"))).toBe("light");
    await page.locator('.nav-links a[href="/topics"]').click();
    await page.waitForURL(url => url.pathname === "/topics", { timeout: 10_000 });
    expect(await page.locator("html").getAttribute("data-theme")).toBe("light");
    await page.locator("#theme-toggle").focus();
    await page.keyboard.press("Space");
    expect(await page.locator("html").getAttribute("data-theme")).toBe("dark");
  });

  it("keeps research activity beside desktop findings and inline on small screens", async () => {
    for (const width of [960, 1366, 1440, 1920, 375]) {
      await page.setViewportSize({ width, height: 768 });
      await page.goto(`http://127.0.0.1:${server!.port}/topic/protein-design-binders-a1b2/`);
      await page.evaluate(() => document.fonts.ready);
      const column = (await page.locator("article.prose").boundingBox())!;
      const chart = (await page.locator(".sparkline").boundingBox())!;
      const findings = (await page.locator(".findings").boundingBox())!;
      const index = page.locator(".paper-index");
      if (width >= 960) {
        expect(chart.x).toBeGreaterThan(findings.x + findings.width);
        expect(findings.y).toBeLessThan(768);
        expect(await index.isVisible()).toBe(true);
        await index.locator("a").first().click();
        expect(await page.locator(".topic-text li:target").isVisible()).toBe(true);
      } else {
        expect(await index.isVisible()).toBe(false);
        expect(chart.x).toBe(column.x);
        expect(chart.width).toBe(column.width);
        expect(findings.y).toBeGreaterThan(chart.y + chart.height);
      }
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
      const bars = page.locator(".sparkline rect");
      const first = (await bars.first().boundingBox())!, last = (await bars.last().boundingBox())!;
      expect(first.x).toBeCloseTo(chart.x, 1);
      expect(last.x + last.width).toBeCloseTo(chart.x + chart.width, 1);
    }
  });

  it("stacks cards, wraps navigation and scrolls a single unwrapped chip row at 375px", async () => {
    await page.setViewportSize({ width: 375, height: 812 });
    await page.goto(`http://127.0.0.1:${server!.port}/`);
    const nav = await page.locator(".nav-links").boundingBox();
    expect(nav!.height).toBeLessThan(70);
    const title = (await page.locator("#hero-title").boundingBox())!;
    const art = (await page.locator(".hero-art").boundingBox())!;
    expect(art.y).toBeGreaterThan(title.y + title.height);
    const cards = page.locator("[data-topic-cats]");
    const first = (await cards.nth(0).boundingBox())!;
    const second = (await cards.nth(1).boundingBox())!;
    expect(first.width).toBeGreaterThan(300);
    expect(second.y).toBeGreaterThan(first.y + first.height);
    const chips = await page.locator("[data-category-chips]").evaluate((row) => ({
      scrollWidth: row.scrollWidth, clientWidth: row.clientWidth,
      overflow: getComputedStyle(row).overflowX, wrap: getComputedStyle(row).flexWrap,
      tops: [...row.children].filter(chip => !chip.hasAttribute("hidden")).map((chip) => chip.getBoundingClientRect().top),
    }));
    expect(chips.scrollWidth).toBeGreaterThan(chips.clientWidth);
    expect(chips.overflow).toBe("auto");
    expect(chips.wrap).toBe("nowrap");
    expect(new Set(chips.tops).size).toBe(1);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(375);
  });

  it.each([1200, 1280])("wraps category chips without clipping at %ipx", async (width) => {
    mkdirSync(".playwright-shots", { recursive: true });
    await page.setViewportSize({ width, height: 900 });
    for (const [name, path] of [["home", "/"], ["day", "/day/2026-11-01/"], ["map", "/map/"]]) {
      await page.goto(`http://127.0.0.1:${server!.port}${path}`);
      await page.evaluate(() => document.fonts.ready);
      const chips = await page.locator("[data-category-chips]").evaluate(row => ({
        wrap: getComputedStyle(row).flexWrap, scroll: row.scrollWidth, width: row.clientWidth,
        tops: [...row.children].filter(chip => !chip.hasAttribute("hidden")).map(chip => chip.getBoundingClientRect().top),
      }));
      expect(chips.wrap).toBe("wrap");
      expect(chips.scroll).toBe(chips.width);
      expect(new Set(chips.tops).size).toBeGreaterThan(1);
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
      await page.screenshot({ path: `.playwright-shots/e2e-${name}-${width}.png` });
    }
  });

  it("aligns calendar weekdays and keeps mobile cells compact", async () => {
    await page.goto(`http://127.0.0.1:${server!.port}/archive/`);
    const october = page.locator("#month-2026-10");
    const november = page.locator("#month-2026-11");
    const thursday = (await october.locator(".weekday").nth(3).boundingBox())!;
    const octoberFirst = (await october.locator('.missing:has(time[datetime="2026-10-01"])').boundingBox())!;
    expect(octoberFirst.x).toBe(thursday.x);
    const sunday = (await november.locator(".weekday").nth(6).boundingBox())!;
    const novemberFirst = page.locator('a[href="/day/2026-11-01/"]');
    expect((await novemberFirst.boundingBox())!.x).toBe(sunday.x);
    expect(await novemberFirst.locator(".headline").evaluate(el => getComputedStyle(el).webkitLineClamp)).toBe("2");
    for (const month of [october, november]) {
      const heights = await month.locator(".calendar-day").evaluateAll(cells => cells.map(cell => cell.getBoundingClientRect().height));
      expect(new Set(heights).size).toBe(1);
      expect(heights[0]).toBeGreaterThanOrEqual(112);
    }
    const partial = october.locator('a[href="/day/2026-10-29/"]');
    const partialBox = (await partial.boundingBox())!;
    const badge = (await partial.locator(".day-badge").boundingBox())!;
    const dayNumber = (await partial.locator("time").boundingBox())!;
    expect(badge.x).toBe(dayNumber.x);
    expect(partialBox.y + partialBox.height - badge.y - badge.height).toBeCloseTo(11, 0);
    const number = (await novemberFirst.locator("time").boundingBox())!;
    const icon = (await novemberFirst.locator("svg").boundingBox())!;
    expect(icon.x).toBeGreaterThan(number.x + number.width);
    expect(icon.y).toBeLessThan(number.y + number.height);
    await novemberFirst.focus();
    expect(await novemberFirst.evaluate(el => getComputedStyle(el).outlineStyle)).toBe("solid");
    await page.setViewportSize({ width: 375, height: 812 });
    expect(await page.locator(".headline:visible, .day-badge:visible, .quiet:visible").count()).toBe(0);
    expect(await page.locator(".mobile-note:visible").count()).toBe(2);
    expect(await novemberFirst.locator("svg:visible").count()).toBe(1);
    expect((await novemberFirst.boundingBox())!.height).toBeGreaterThanOrEqual(44);
    expect(await page.locator(".month-nav").evaluate(el => getComputedStyle(el).overflowX)).toBe("auto");
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(375);
    await novemberFirst.click();
    await page.waitForURL(url => url.pathname === "/day/2026-11-01/", { timeout: 10_000 });
  });

  it("aligns the first three ranks side by side and stacks the rest at 1280px", async () => {
    await page.goto(`http://127.0.0.1:${server!.port}/`);
    const cards = page.locator("[data-topic-cats]");
    const boxes = await cards.evaluateAll(rows => rows.slice(0, 5).map(row => row.getBoundingClientRect()));
    expect(boxes[0].y).toBe(boxes[1].y);
    expect(boxes[1].y).toBe(boxes[2].y);
    expect(boxes[0].x).toBeLessThan(boxes[1].x);
    expect(boxes[1].x).toBeLessThan(boxes[2].x);
    expect(boxes[3].width).toBe(boxes[4].width);
    expect(boxes[4].y).toBeGreaterThan(boxes[3].y + boxes[3].height);
  });

  it("saves multiple categories per edition and restores the full list", async () => {
    const home = `http://127.0.0.1:${server!.port}/`;
    await page.goto(home);
    const interests = page.locator("[data-interests]");
    await interests.locator("summary").click();
    for (const value of ["single-cell", "genomics"]) await interests.locator(`input[value="${value}"]`).check();
    await interests.getByRole("button", { name: "Apply & save" }).click();
    const saved = page.locator("[data-saved]");
    const matches = page.locator("[data-topic-cats]:visible");
    const categories = () => matches.evaluateAll(rows => rows.map(row => row.getAttribute("data-topic-cats")!.split(" ")));
    const filtered = await categories();
    expect(filtered.length).toBeGreaterThan(0);
    expect(filtered.every(row => row.includes("genomics") || row.includes("single-cell"))).toBe(true);
    await page.goto(home + "physics/");
    expect(await saved.isVisible()).toBe(false);
    await page.goto(home);
    expect(await saved.getAttribute("aria-pressed")).toBe("true");
    expect(await categories()).toEqual(filtered);
    expect(await page.locator("#rankings h2").innerText()).toBe("Filtered rankings");
    expect(await page.locator("[data-category-chips] + .highlights [data-rank='1']").isVisible()).toBe(true);
    await page.locator('[data-cat="all"]').click();
    expect(await page.locator(".highlights + #rankings").count()).toBe(1);
    expect(await matches.count()).toBe(20);
    await saved.click();
    expect(await categories()).toEqual(filtered);
    await interests.locator("summary").click();
    await interests.getByRole("button", { name: "Clear" }).click();
    await page.reload();
    expect(await saved.isVisible()).toBe(false);
    expect(await matches.count()).toBe(20);
  });

  it("updates chip pressed states and filters cards from the keyboard", async () => {
    await page.goto(`http://127.0.0.1:${server!.port}/`);
    const all = page.locator('[data-cat="all"]');
    await all.focus();
    await page.keyboard.press("ArrowRight");
    const selected = page.locator('[data-cat][aria-pressed="true"]');
    expect(await selected.count()).toBe(1);
    const category = await selected.getAttribute("data-cat");
    expect(category).not.toBe("all");
    expect(await all.getAttribute("aria-pressed")).toBe("false");
    expect(await selected.evaluate((chip) => chip === document.activeElement)).toBe(true);
    const visible = page.locator("[data-topic-cats]:visible");
    expect(await visible.count()).toBeGreaterThan(0);
    for (const card of await visible.all()) expect((await card.getAttribute("data-topic-cats"))!.split(/\s+/)).toContain(category);
    expect((await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22a", "wcag22aa"]).analyze()).violations).toEqual([]);
    await page.keyboard.press("Home");
    expect(await all.getAttribute("aria-pressed")).toBe("true");
    expect(await visible.count()).toBe(20);
  }, 30_000);

  it("opens compact rows natively and reveals a category present only in the collapsed rows", async () => {
    await page.goto(`http://127.0.0.1:${server!.port}/`);
    const details = page.locator('[data-more-topics]');
    expect(await page.locator('[data-topic-cats]:visible').count()).toBe(20);
    await details.locator('summary').focus();
    await page.keyboard.press('Enter');
    expect(await details.evaluate((el) => (el as HTMLDetailsElement).open)).toBe(true);
    expect(await details.locator('.open-label').isVisible()).toBe(true);
    expect(await details.locator('.closed-label').isVisible()).toBe(false);
    expect(await page.locator('[data-topic-cats]:visible').count()).toBe(40);
    for (const width of [1280, 375]) {
      await page.setViewportSize({ width, height: 900 });
      const heights = await page.locator('.compact-row:not(:has(.tool-names))').evaluateAll(rows => rows.map(row => row.getBoundingClientRect().height));
      expect(heights.length).toBeGreaterThanOrEqual(20);
      expect(heights.every(height => width < 640 ? height >= 56 : height === 40)).toBe(true);
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
    }
    expect((await new AxeBuilder({ page }).withTags(['wcag2a', 'wcag2aa']).analyze()).violations).toEqual([]);
    await details.locator('summary').focus();
    await page.keyboard.press('Space');
    expect(await details.evaluate((el) => (el as HTMLDetailsElement).open)).toBe(false);
    // Simulate a category whose only match is below the visible cutoff.
    await page.locator('[data-topic-cats]').evaluateAll(rows => rows.forEach((row, index) => {
      row.setAttribute('data-topic-cats', index === 20 ? 'industry' : 'genomics');
    }));
    const industry = page.locator('[data-cat="industry"]');
    expect(await industry.isEnabled()).toBe(true);
    await industry.click();
    expect(await details.evaluate((el) => (el as HTMLDetailsElement).open)).toBe(true);
    const visible = page.locator('[data-topic-cats]:visible');
    expect(await visible.count()).toBe(1);
    expect(await visible.locator('.rank').textContent()).toBe('Rank 21');
    expect(await visible.locator('.topic-link').getAttribute('href')).toBe('/topic/long-read-assembly-0021/');
    expect(await details.locator('summary').innerText()).toBe('Hide 1 topic');
    await details.locator('summary').click();
    expect(await details.locator('summary').innerText()).toBe('Show 1 more');
    await page.locator('[data-topic-cats]').evaluateAll(rows => rows.forEach((row, index) => {
      row.setAttribute('data-topic-cats', index === 0 ? 'industry' : 'genomics');
    }));
    await industry.click();
    expect(await details.isVisible()).toBe(false);
    await page.locator('[data-cat="all"]').click();
    expect(await details.locator('summary').innerText()).toBe('Show 20 more');
  }, 30_000);
});
