<p align="center">
  <picture>
    <source media="(prefers-color-scheme: light)" srcset="docs/readme/helix-light.svg">
    <img src="docs/readme/helix-dark.svg" width="320" alt="">
  </picture>
</p>

<h1 align="center">TrendBio</h1>

<p align="center">Daily biology and physics rankings and dated research editions across the sciences.</p>

<p align="center">
  <a href="https://trendbio.dev/">Read TrendBio</a>&ensp;·&ensp;<a href="https://trendbio.dev/feed.xml">Atom feed</a>&ensp;·&ensp;<a href="https://trendbio.dev/about">How it works</a>
</p>

<br>

<picture>
  <source media="(prefers-color-scheme: light)" srcset="docs/readme/home-light.png">
  <img src="docs/readme/home-dark.png" alt="The TrendBio home page: the helix, a search box, and the day's ranked research topics.">
</picture>

<br>

TrendBio publishes daily research rankings for CompBio, All Biology (beta) and Physics. Each edition groups new papers by research topic and writes a short synthesis for each ranked group. CompBio also tracks repositories and company posts. Its Top 40 archive begins on 1 November 2025.

Browse formal, natural and applied sciences, including Computer Science as a distinct field. The directory links to the daily editions and dated pilot rankings. [Science fields](https://trendbio.dev/fields/) · [All-science roadmap](docs/science-expansion-plan.en.md) · [Coverage of the 28 scientific and applied OECD fields](docs/science-expansion-plan.en.md#coverage-across-research-classifications)

All editions publish in English. Citations keep the original publication titles when an English title is unavailable. Previous Korean edition links open the corresponding English pages. Each public edition offers a daily Top 5 subscription and one feed for each category. [Browse the English feeds](https://trendbio.dev/about/)

Search covers CompBio, All Biology and Physics. Filter by field or category to find a topic and its supporting papers. When two editions rank the same paper on the same date, “Also covered in” links their rankings and lists the papers they share. [Search all editions](https://trendbio.dev/search/)

All Biology (beta) at `/biology/` has its own daily rankings, dated editions and evidence from bioRxiv and PubMed. CompBio remains the default at `/`. Run the beta with `python -m pipeline run --domain biology`.

The Physics edition at `/physics/` ranks arXiv preprints in quantum physics, optics, mesoscale and nanoscale physics, and cosmology. Each dated edition links its supporting papers. Run it locally with `python -m pipeline run --domain physics`. The daily workflow processes each edition independently and writes Physics results to `data/physics/`.

The on-demand Field pilot workflow covers Math & Stats, Earth & Environment, Chemistry, stellar and galactic astronomy, Computer Science, Engineering, Agriculture/Food/Veterinary Science, Medicine & Health, and Neuroscience. The [Neuroscience pilot](https://trendbio.dev/neuroscience/) ranks seven-day windows from bioRxiv and two PubMed journals. Each run stores its ranked topics, evidence, editorial checks and model spend in an Actions artifact that signed-in repository readers can download for 14 days. A second ZIP contains the dated English edition. Extract it and open `en.html` to read the rankings, summaries and research links offline. The broader Physics intake follows 47 arXiv subjects and two Physical Review journals. Its September reading copy records an earlier 18-subject trial. [Download the English pilot editions](docs/expansion-measurements/2026-11-20/reading-copies.md)

## How a day is made

<picture>
  <source media="(prefers-color-scheme: light)" srcset="docs/readme/pipeline-light.svg">
  <img src="docs/readme/pipeline-dark.svg" alt="Sources flow into eight stages: collect, dedupe, enrich, embed, cluster, score, select, synthesize; the result is committed and deployed.">
</picture>

| Source | Scope |
|---|---|
| bioRxiv | 7 categories, 2 of them keyword-filtered |
| arXiv | `q-bio.*`, plus keyword-filtered `cs.LG`, `cs.AI` and `stat.ML` |
| PubMed | 21 journals in full, 16 more keyword-filtered; copies of bioRxiv and medRxiv preprints dropped |
| GitHub | 20 watched repositories and 8 topic searches; stars and releases |
| RSS | 22 feeds: 18 company and institute blogs, 4 keyword-filtered news feeds |

| Stage | What happens |
|---|---|
| Dedupe | Preprint versions collapse into one item; preprints link to their published versions when known |
| Enrich | Claude Haiku judges relevance and writes a one-line summary; numbers are checked against the title and abstract |
| Cluster | SPECTER2 embeddings, complete linkage at cosine distance 0.10, at least 3 papers per topic |
| Attach | Code and industry items join their nearest topic at similarity ≥ 0.94, as evidence, never as paper counts |
| Score | rise 45 % · diversity 25 % · code velocity 15 % · volume 15 %, with a 5 % penalty for ranking yesterday |
| Select | 1 topic reserved per represented category, at most 8 per category, Top 40 |
| Synthesize | GPT-6.2 Sol for ranks 1–3 in each field and GPT-6.1 Terra from rank 4, both with medium reasoning. Claude by rank if unavailable, Haiku for backfilled history |

A topic keeps its page across days when a new cluster shares its recent papers (Jaccard ≥ 0.25) or sits on its centroid (similarity ≥ 0.95) within 10 days, so rank changes and history are real.

## The site

Full rows for the Top 5 and compact rows to 20, with rank changes and the tool names each topic mentions; forty on request. Every topic links its evidence, exports BibTeX and keeps a day-by-day history. Weekly and monthly rankings, a topic map and a year of archive pages sit beside it. Three side lists catch what clustering misses: **From code**, **From industry** and **Shared by researchers**, the last from Bluesky and display only. Search is instant and local (Pagefind), feeds are Atom (daily Top 5 and per category), times are US Eastern, and the theme follows yours.

Astro on Cloudflare Pages. Cloudflare Web Analytics counts page views without analytics cookies. Cloudflare may set a security cookie for bot protection.

## Schedule and cost

A [Cloudflare Worker](ops/daily-trigger/) starts the run at 06:05 UTC; GitHub's own schedule is the late-arriving backup and skips when a run already succeeded that UTC day with every core source; if bioRxiv, arXiv or PubMed failed, it redoes the day. Each completed field commits to its own data directory, then the site rebuilds.

Computational biology has averaged about USD 0.50 a day. Each field tracks its own spend against a USD 55 monthly threshold; past the ceiling, new syntheses fall back to Haiku and the day is marked degraded. From Bluesky only aggregate counts, paper IDs and per-host coverage are kept, never identities, post text or credentials.

## Run it yourself

Python 3.12 and Node 22. Set `ANTHROPIC_API_KEY` for live pipeline commands and `OPENAI_API_KEY` for daily topic summaries. `NCBI_API_KEY` and `GITHUB_TOKEN` are optional for higher rate limits.

```sh
pip install -e '.[dev]'
pytest -q
python -m pipeline run --dry-run

cd site
npm ci
npx playwright install --with-deps chromium
npm test
npm run dev                                       # synthetic fixtures
TRENDBIO_DATA_ROOT=../data npm run build          # the real year of data
```

## Repository map

```
config/     sources, scoring weights, category taxonomy
pipeline/   collect → dedupe → enrich → embed → cluster → score → synthesize
data/       the database: one JSON file per day, topic and item, committed by the pipeline
site/       the Astro site, rebuilt from data/ after every push and pipeline run
notes/      optional editor's notes, one Markdown file per topic slug
ops/        the Cloudflare trigger Worker and the Bluesky probe
tests/      pipeline tests and calibration evidence
docs/       design spec, implementation plans, operations guide
```

## Documentation

[Design spec](docs/superpowers/specs/2026-11-02-trendbio-design.md)&ensp;·&ensp;[Operations](docs/operations.md)&ensp;·&ensp;[Implementation plans](docs/superpowers/plans/)

## License

Code is [MIT](LICENSE). What the pipeline produces under `data/`, from headlines to rankings, is [CC BY 4.0](data/LICENSE), cited as TrendBio (trendbio.dev). Paper titles, abstracts and author names belong to their authors and publishers.

<p align="center"><sub>Headlines, summaries and syntheses are machine-generated and can be wrong; follow the evidence links before relying on a claim.</sub></p>
