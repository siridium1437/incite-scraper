# incite-scraper

Personal tooling to **archive pages you can already access** while logged into the Incite Tax **IRIS** portal ([irisportal.incitetax.com](https://irisportal.incitetax.com/login)), before canceling a membership.

This repo contains **no credentials**. Session data stays local and is gitignored.

## Ethics / Terms

Use only for content your subscription permits you to access. Respect Incite’s terms and rate limits. Prefer official downloads or exports when available.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium
```

## Usage

**1. Capture a logged-in session** (browser opens — complete IRIS sign-in, then press Enter in the terminal):

```bash
python -m incite_scraper save-session --state-file ./auth-state.json
```

Optional: `--start-url` overrides the default IRIS login URL.

**2. Mirror linked pages** (add more seed URLs after you find your dashboard, files, or library routes in the app):

```bash
python -m incite_scraper mirror --state-file ./auth-state.json --out ./mirror_output
```

Output: files under `mirror_output/` plus `manifest.json`.

Never commit `auth-state.json`, `.env`, or `mirror_output/` — they are listed in `.gitignore`.

## New GitHub repository

From this folder (replace `YOUR_USER` if needed):

```bash
git init
git add .
git commit -m "Initial commit: IRIS session export helper"
git branch -M main
git remote add origin git@github.com:siridium1437/incite-scraper.git
git push -u origin main
```

Or with GitHub CLI: `gh repo create siridium1437/incite-scraper --public --source=. --remote=origin --push`

## Related sites

- Marketing: [incitetax.com](https://incitetax.com/), [primecorporateservices.com](https://primecorporateservices.com/)
- Member portal: **IRIS** at `https://irisportal.incitetax.com`
# incite-scraper
