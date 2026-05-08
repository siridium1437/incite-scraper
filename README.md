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

**2. Mirror from preset seeds**

```bash
python -m incite_scraper mirror --portal iris --max-pages 400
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

Mirrors write captured responses under each portal’s `mirror_dir` (or `--out`) plus **`manifest.json`**.

Never commit `sessions/`, `auth-state.json`, or `mirror_output/`.

## GitHub

Remote example: `git@github.com:siridium1437/incite-scraper.git`
