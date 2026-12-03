// Run from site/: node scripts/og.mjs.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { chromium } from 'playwright';

const mark = readFileSync(new URL('../public/favicon.svg', import.meta.url)).toString('base64');
const font = weight => readFileSync(new URL(`../node_modules/@fontsource/inconsolata/files/inconsolata-latin-${weight}-normal.woff2`, import.meta.url)).toString('base64');
const browser = await chromium.launch();
try {
  const page = await browser.newPage({ viewport: { width: 1200, height: 630 }, deviceScaleFactor: 1, colorScheme: 'dark' });
  await page.setContent(`<!doctype html><html lang="en"><meta charset="utf-8"><title>TrendBio preview</title>
<style>
${[400, 700].map(weight => `@font-face { font-family: Inconsolata; font-weight: ${weight}; src: url(data:font/woff2;base64,${font(weight)}); }`).join('\n')}
* { box-sizing: border-box; } body { margin: 0; min-height: 100vh; color-scheme: dark; background: #111; color: #fafafa; font-family: Inconsolata, monospace; display: grid; place-content: center; text-align: center; }
h1 { display: flex; align-items: center; justify-content: center; gap: 30px; font-size: 112px; line-height: 1; margin: 0 0 36px; letter-spacing: -3px; }
img { width: 120px; height: 120px; } p { margin: 0; font-size: 34px; color: #a1a1a1; }
</style><body><main><h1><img alt="" src="data:image/svg+xml;base64,${mark}">TrendBio</h1><p>What moved in computational biology</p></main></body></html>`);
  await page.evaluate(() => document.fonts.ready);
  await page.locator('img').evaluate(image => image.decode());
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 1200);
  const png = await page.screenshot({ path: new URL('../public/og.png', import.meta.url).pathname });
  assert.equal(png.readUInt32BE(16), 1200);
  assert.equal(png.readUInt32BE(20), 630);
  assert(png.length < 200_000, `Preview is too large: ${png.length} bytes`);
  console.log(`og.png: 1200×630, ${png.length} bytes`);

  await page.emulateMedia({ colorScheme: 'light' });
  await page.addStyleTag({ content: 'body { color-scheme: light; background: transparent; color: #151515; } h1 { margin: 0; padding: 12px 20px; } p { display: none; }' });
  await page.locator('h1').screenshot({ path: new URL('../public/brand/trendbio-wordmark.png', import.meta.url).pathname, omitBackground: true });

  await page.setViewportSize({ width: 1080, height: 1080 });
  await page.locator('img').evaluate(image => document.body.replaceChildren(image));
  await page.addStyleTag({ content: 'body { background: #eeece6; } img { width: 76vw; height: 76vw; }' });
  await page.screenshot({ path: new URL('../public/brand/trendbio-profile.png', import.meta.url).pathname });
} finally { await browser.close(); }
