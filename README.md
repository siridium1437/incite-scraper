# incite-scraper

Personal tooling to **archive pages you can already access** across Incite Tax / PRIME membership portals (and optional public marketing/help pages), before canceling services.

This repo contains **no credentials**. Session files live under `sessions/` or `./auth-state.json` and are gitignored.

## Ethics / Terms

Use only for content your subscription permits. Respect each site’s terms and rate limits. Prefer official downloads or exports when available. Do not automate Facebook aggressively—see `facebook_grow_your_wealth` in `portals.json`.

## Entry points (framework)

All targets are declared in **`incite_scraper/portals.json`**. Each portal has:

| Field | Meaning |
|--------|---------|
| `access` | `ready` — you can try now · `pending` — product/portals not yet available · `public` — no login · `manual` — archive outside this tool |
| `automate` | If `false`, CLI refuses `save-session` / `mirror` for that id |
| `requires_auth` | If `false`, `mirror` runs **without** saved cookies (`--no-session` implied) |

**Included URLs:** IRIS (`irisportal`, `iris.incitetax`, client-login landing), PRIME Learn (`learn.primecorporateservices.com` including `/login` + `/library`), Fundability (`prime.fundability.com`), estate plan portal (`estateplan.primecorporateservices.com`), Help Center, public Incite/PRIME resources, TaxDome/Guardian (manual placeholder), Facebook group (manual).

Your three not-yet-available areas are modeled as **`prime_learn`**, **`prime_fundability`**, and **`prime_estate_plan`** with `access: "pending"` until you have login access—then run `save-session` + `mirror` the same way as IRIS.

Copy and edit **`portals.json`** only if you need custom seeds; use **`--config /path/to/portals.json`** to point the CLI at your copy.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium
```

## CLI overview

```bash
# All portal ids, URLs, and session/mirror paths
python -m incite_scraper list-portals
```

### Authenticated portals (IRIS, PRIME Learn when you have access, etc.)

**1. Capture session** (browser opens — sign in, then press Enter in the terminal):

```bash
python -m incite_scraper save-session --portal iris
# Writes sessions/iris.json (see list-portals)
```

**2. Mirror from preset seeds (PDF by default)**

Each visited HTML page is **printed to PDF** via Playwright (`rendered_pdf`). Unless you pass **`--no-strip-chrome`**, it first tries to **dismiss cookie / privacy banners** (click **Accept**, **Allow all**, etc.; hide small fixed/sticky overlays whose text mentions cookies; inject CSS for OneTrust, Complianz, Cookie Law Info / WordPress `cli` / `cmplz`, and common chat widgets) so “By continuing…” boxes do not appear in the PDF. Then it **opens common foldables** (native `<details>`, Bootstrap accordions, Radix-style toggles, and **`aria-expanded="false"`** controls **outside** header/nav/sidebars—including **`a[role="button"]`** and in-page **`a[href^="#"]`** toggles). It avoids bare **`<a href="/…">`** toggles so clicks do not navigate away before the PDF is printed. Disable foldables with **`--no-expand-foldables`** if a site misbehaves.

**Content-focused crawling:** the link walker follows **`<a>` / `<area>`** only (no `<img src>`, `<iframe>`, or stray `<source>`), skips **static asset URLs** (`.png`, `.svg`, `.css`, `.js`, fonts, etc.), and skips **non-document HTTP responses** (images, JSON, CSS) so they are not turned into junk PDFs. **Direct video/audio** (e.g. linked `.mp4` files) is **not** opened with `page.goto` (that loads the browser player and `resp.body()` can buffer the whole file and look “hung”). Those URLs are downloaded with **`context.request`** instead (same cookies/session), with optional **HEAD** size checks, **`--media-body-timeout`** (default 180s) on the read, and **`--max-media-mb`** (default 400; use **`0`** for no size cap). After navigation, `video/*` / `audio/*` responses use the same path so large bodies are never pulled through the tab response.

URLs that **are** PDFs over HTTP are saved as-is (`native_pdf`). The crawler **walks links breadth-first** from the portal seeds: same-registrable-domain only unless you pass **`--no-same-site-only`**. Duplicate URLs are skipped; use **`--max-pages`** (default **400**) to cap total pages, and **`--max-depth`** to cap hops from seeds (omit for unlimited depth within that cap). The manifest may include **`skipped`** rows (`non_document_response`, `not_html_for_pdf`). Obvious static asset URLs are never enqueued or visited.

**Chevron / “sublink” rows (e.g. Help Center lists):** those are almost always normal **`<a href="…">`** targets. After each capture the tool **scrolls the page** (so lazy-mounted rows mount), then unions **BeautifulSoup-parsed HTML** with **live DOM** link harvesting (`a[href]`, `area[href]`, `[role="link"][href]`, including **open shadow roots**). New URLs are enqueued with **article/section-first priority** (paths containing `/articles/`, `/sections/`, etc.) so child articles are visited before unrelated hub pages when **`--max-pages`** is tight. Disable with **`--no-scroll-for-links`** or **`--no-link-priority`** if needed.

```bash
python -m incite_scraper mirror --portal iris --max-pages 600
python -m incite_scraper mirror --portal prime_help_center --no-session --max-pages 500
```

Stuck on “network idle” (live chat / analytics)? Use faster loads:

```bash
python -m incite_scraper mirror --portal prime_help_center --no-session \
  --wait-until domcontentloaded --timeout 120
```

**Long runs / “hanging”:** each page can take a while (foldables + `page.pdf()`). The tool prints **`[mirror k/N queue=Q] URL`** to **stderr** as it goes. Foldable expansion is **capped** and scoped to `main`/article so help-desk nav does not trigger hundreds of slow clicks. If a page is still pathological, use **`--no-expand-foldables`**, raise **`--pdf-timeout`** (seconds), or lower **`--expand-timeout`**. **`--quiet`** hides progress lines.

Legacy raw HTML capture (no PDF):

```bash
python -m incite_scraper mirror --portal iris --format html
```

Override output or seeds when needed:

```bash
python -m incite_scraper mirror --portal iris --state-file sessions/iris.json \
  --seeds https://irisportal.incitetax.com/dashboard \
  --out ./mirror_output/iris_custom
```

Legacy paths without `--portal` still default to IRIS and `./auth-state.json` / `./mirror_output`.

### Public portals (Help Center, marketing sites)

No login file required (cookies are not loaded):

```bash
python -m incite_scraper mirror --portal prime_help_center --max-pages 200
python -m incite_scraper mirror --portal incite_public --max-pages 150
```

### Email keywords for hidden URLs

TaxDome, Guardian Law, Fundability welcome mail, and one-off portal links often arrive by email. Search messages for senders such as `adminteam@incitetax.com`, `support@primecorporateservices.com`, `welcome@fundability.com`, etc., then add any discovered URLs to **`seeds`** (CLI) or **`portals.json`**.

## Output

Mirrors write **`.pdf`** files (or `.html` / other extensions with `--format html`) under each portal’s `mirror_dir` (or `--out`) plus **`manifest.json`**. Each manifest row includes `capture` (`rendered_pdf` | `native_pdf` | `http_body`), `depth`, and `url`.

Video or DRM streams are **not** converted to PDF; only what loads as a normal web document or direct PDF link is captured.

Never commit `sessions/`, `auth-state.json`, or `mirror_output/`.

## GitHub

Remote example: `git@github.com:siridium1437/incite-scraper.git`
