# product-monitor

[![Tests](https://github.com/griffffffin/product-monitor/actions/workflows/tests.yml/badge.svg)](https://github.com/griffffffin/product-monitor/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.14](https://img.shields.io/badge/python-3.14-blue.svg)](.python-version)

An asyncio-based Python scraper that watches five Hungarian secondhand marketplaces for specific products under a price ceiling, and emails a summary whenever something new shows up or an existing listing drops in price. Two optional *deal watchers* do the same for new-retail offers: coupon price boxes on xiaomiplanet.sk (checked every few minutes, since coupon stock can sell out fast) and the promotion pages of asuspromo.hu.

## Why this exists

I wanted to know the moment a specific used Xbox Series S, a particular laptop cooler, or a handful of out-of-print psychology/pedagogy textbooks turned up for sale somewhere in Hungary, without manually refreshing several different marketplace sites. This runs unattended on a Raspberry Pi via systemd and only emails when there's actually something worth looking at. It's the sibling project of [house-monitor](https://github.com/griffffffin/house-monitor) — same author, same Raspberry Pi, same Gmail account for notifications.

## What it does

- Scrapes 5 independent Hungarian marketplace sites — HardverApro, Vatera, Jófogás, Moly (a books-specific marketplace), and Vinted (a pan-European C2C marketplace; used here for books only) — each with its own page structure behind one common interface
- Filters by a per-search price ceiling and, optionally, search terms, a lower price bound (`min_price`), and exclusion terms (`exclude_terms`) that drop unwanted false matches
- Optionally looks into the listing's **description** too (`description` / `exclude_description`, see [Description filters](#description-filters))
- Emails every **new** listing, and every already reported one that got **cheaper** (and still fits the search), with the old and the new price
- Sends a single, grouped-by-site email per check cycle (every 3 hours by default) via Gmail SMTP, with the search terms in **bold** in the titles (HTML, with a plain-text version alongside)
- Persists seen listings to a JSON file in its state directory: batch-written, atomically replaced. A missing or unwritable state directory stops it at startup (exit code 78) — there is deliberately no fallback location, which would quietly lose the seen-listings history and re-email everything
- Checks its own scrapers once a day against the live sites (see [Self-check](#self-check-catching-a-silent-break)) and emails **only** when one is actually broken
- Optionally watches two new-retail deal sources on their own schedules — see [Deal watchers](#deal-watchers)

## What it doesn't do (honest limitations)

- No cross-platform duplicate detection: the same item listed on two sites triggers two separate emails, not one merged one.
- `matches_search_terms` does plain substring matching, not word-boundary matching — a single-letter search term like `"s"` would match almost anything containing that letter (e.g. "Xbox Series X" as well as "Series S"). This is a deliberately accepted looseness, not a bug — it's covered explicitly in `tests/test_parsing.py`, along with the trick of using one combined phrase term (e.g. `"series s"` instead of `"series"` + `"s"`) to get word-boundary-like precision back without any code change.
- Moly requires hand-picking the exact URL of each book you want to watch; there's no keyword search across Moly's whole catalog.
- Vinted is books-only here on purpose, with three hardcoded (not per-search) rules: (1) only the top three **condition** tiers pass — the two "new" tiers plus "Kiváló"/very good, mirroring Moly's fixed 5-star rule; (2) a **seller** hard gate — the seller must have a ≥4.5-star rating over at least 5 reviews (new/unproven sellers are skipped on purpose); (3) the stored/filtered price is the buyer-protection **total** (what you actually pay), not the bare listing price like the other sites. The seller check costs one extra item-page fetch per candidate (the catalog card carries no seller data), so it runs only on the few listings that already passed the cheap filters — and it caches its result per listing (7-day TTL) and paces the fetches, so in steady state it barely fetches at all. Vinted also sits behind DataDome bot protection, which — together with those extra fetches — makes it the most fragile, most rate-limit-prone scraper of the five; the daily self-check specifically watches it (including for renamed condition labels).
- The deal watchers only see what the source site has already published. The XiaomiPlanet watcher notices a new or re-published deal article within about a minute and a changed price box within a few minutes — but if a coupon's stock sells out faster than that, no polling interval saves it. Nothing faster was found: the site's Telegram channel cross-posts a few minutes later, and its sister price database (Deal Planet) mirrors the same prices with daily coupon checks.
- The unit tests run against static, hand-built fixtures — they verify parsing logic against a known structure, but by themselves they cannot catch a live site changing its markup out from under a scraper. That's not hypothetical: see the live smoke check section below.
- See `CLAUDE.md` for the current status of the quality pass this project is going through.

## Language note

Code, comments, and this README are in English. Log messages, exception text, and the notification emails themselves are in Hungarian — this is a personal tool for a Hungarian-speaking owner watching Hungarian marketplaces, and the emails need to be readable at a glance, not mentally translated first.

## Running it

```bash
pip install -r requirements.txt
```

(or `pip install -e .` — the project has proper `pyproject.toml` packaging metadata and exposes a `product-monitor` console script. Use an editable install: the config file, and for manual runs the state files, are looked up in the project root next to the `product_monitor/` package, so a copy installed into `site-packages` wouldn't find them. Production on the Pi doesn't pip-install either way, the systemd unit just invokes `python3 -m product_monitor.main` directly against the deployed package, with the dependencies from the system Python. `requirements.txt` pins exactly the versions the Pi's apt packages provide, so a dev venv runs what production runs, see [Pins = the Pi's packages](#pins--the-pis-packages))

For a manual run, set the following environment variables (see `.env.example`); as a systemd service the same five keys come from a credential file instead, see [Running as a service](#running-as-a-service):

```
SMTP_SERVER=smtp.gmail.com
SMTP_PORT=587
SENDER_EMAIL=you@example.com
SENDER_PASSWORD=your-app-password
RECIPIENT_EMAIL=you@example.com
```

Copy `product-monitor-config.example.json` to `product-monitor-config.json` (in the project root — it's found from the package's location, not from the working directory) and fill in what you actually want to watch:

```json
{
  "searches": [
    { "site": "Vatera", "search_terms": ["example", "product"], "max_price": 15000 }
  ],
  "check_interval": 10800,
  "cleanup_days": 60
}
```

Each entry in `searches` supports these fields:

| field | required | meaning |
|-------|----------|---------|
| `site` | yes | one of `HardverApro`, `Vatera`, `Jofogas`, `Moly`, `Vinted` |
| `search_terms` | yes* | all terms must appear in the title (substring, diacritic-/case-insensitive). Moly ignores it and matches by `url` instead |
| `max_price` | yes | upper price bound, in Ft |
| `min_price` | no | lower price bound, in Ft — useful when a cheap unrelated item substring-matches the term (e.g. searching `"n305"` also hits a cheap `"N3050"` Celeron) |
| `exclude_terms` | no | drop any listing whose title contains one of these (substring, same normalization as `search_terms`) — e.g. `["hz"]` to keep a `"155h"` CPU search from matching a `"155Hz"` monitor |
| `description` | no | terms looked up in the title **and** the description. A plain list: one of them is enough; a list of lists: one from every group. See [Description filters](#description-filters) |
| `exclude_description` | no | terms in the title or the description that speak against the listing |
| `url` | no** | override the generated search URL |

\* Moly needs `url`, not `search_terms`. \*\* Moly requires `url`; the others generate one from `search_terms`/`max_price` if omitted.

Vinted uses `search_terms` like the other keyword sites, but with three hardcoded (not configurable — see the limitations above) behaviours: it only accepts listings in the top three condition tiers, it only accepts sellers with a ≥4.5-star rating over ≥5 reviews, and the price it filters/reports is the buyer-protection total, not the listing price.

`min_price`, `exclude_terms` and the two description filters are optional and default to "no lower bound" / "exclude nothing" / "don't look". They only tighten which listings pass the filter, so adding them to an existing search doesn't re-notify or lose already-seen listings.

The requests to HardverApro and Moly go out one at a time, at least a second apart, as their robots.txt asks (`Crawl-delay: 1`); Vatera gets the same pace.

#### Description filters

```json
{
  "site": "Jofogas",
  "search_terms": ["póló"],
  "max_price": 5000,
  "description": [["kék"], ["L-es", "méret: L"]],
  "exclude_description": ["foltos"]
}
```

A blue ("kék") T-shirt in size L, not a stained ("foltos") one. What happens to a listing whose title and price fit:

| `description` | `exclude_description` | emailed? |
| --- | --- | --- |
| satisfied | not given | yes |
| not satisfied | not given | no |
| not given | none of its terms occurs | yes |
| not given | a term occurs | no |
| satisfied | none of its terms occurs | yes |
| not satisfied | a term occurs | no |
| not satisfied | none of its terms occurs | yes, with a "check the description" note: the listing doesn't say |
| satisfied | a term occurs | yes, with the same note: probably several items in one listing |

- **Comparison**: a substring search like `search_terms`, so `"L-es"` also finds "XL-es" and `"kék"` also finds "sötétkék" (and, since accents don't count, "termékek": short terms are loose). Case and accents don't matter, `"15 bar"` = "15bar", `"L-es"` = "L es". Punctuation separates: a comma, a slash, a line break or a dash with a space next to it. "X20, 15 bar" does not contain `"x20 15bar"`; "X20 (15 bar)" does.
- **Attributes count as description**: what the site shows as the listing's size, colour, brand or condition is searched as `Méret: L`-style lines.
- **Page loads**: Jófogás sends the whole description with the result list. On HardverApro, Vatera and Vinted it's on the listing's own page, which is loaded only if the title and the price fit, and not again for a week unless the title or the price changes (kept in memory, so a restart reads them once more). If a page can't be read, the listing isn't dropped: it stays unseen, and the next cycle tries again.
- **Moly doesn't support them**: its robots.txt disallows the pages of the copies. Using the fields there is a configuration error at startup.
- An already reported listing that got cheaper is judged again like a new one, and emailed only if it would be emailed as new.

Then:

```bash
python3 -m product_monitor.main
```

(or just `product-monitor`, if installed via `pip install -e .`)

It runs forever until it receives `SIGTERM`/`SIGINT` — in production that's a systemd service, see below. The signal stops it within seconds wherever the cycle is (an HTTP request, the daily check, the wait between cycles): the cycle is cancelled, a finished scrape's results are still recorded (saved and emailed), and the state is saved before it exits.

A manual run keeps its state (`seen-products.json`, `health-check-state.json`, `deal-state.json`) in the project root, so it is a development run: it never sees the service's state.

### Running as a service

Under systemd (detected by `INVOCATION_ID`) the monitor expects an unprivileged, sandboxed unit with a read-only code directory, and checks this at startup:

- **State**: `STATE_DIRECTORY` (systemd `StateDirectory=`) is mandatory — one absolute, existing, writable directory. It is the only place the monitor writes to: the three state files above, their `.tmp` files during an atomic save, and a `.backup-<time>` copy of an oversized database.
- **Mail settings**: a systemd credential named `smtp` (`ImportCredential=smtp` or `LoadCredential=smtp:…`), read from `$CREDENTIALS_DIRECTORY/smtp`. One `KEY=VALUE` per line with the same five keys as above; the value is taken literally (no quotes, no `$`/`\` escapes — a password with spaces or `#` is written as is), lines starting with `#` and empty lines are skipped, CRLF is fine, and any other key is ignored. Environment variables are not used in this mode.
- **Logging**: to stdout/stderr — point `StandardOutput=`/`StandardError=` at a file or the journal; the code doesn't open a log file of its own in this mode.

Exit codes: `0` clean shutdown, `1` unexpected crash, **`78` (`EX_CONFIG`) configuration error** — a missing/unwritable state directory, a missing credential or one without `SMTP_SERVER`/`SENDER_EMAIL`/`SENDER_PASSWORD`/`RECIPIENT_EMAIL`, or a missing/invalid config file. Every failing check is reported (key names only, never a value). Pair it with `RestartPreventExitStatus=78`, so a broken configuration leaves the unit failed instead of restarting it every minute.

To run just those startup checks and exit (0 or 78) — no network, no email, nothing written except a probe file that removes itself:

```bash
python3 -m product_monitor.main --check
```

### Deal watchers

An optional `deals` section adds watchers for *new-retail* offers. They aren't marketplace searches — they track editorial price boxes and promotion pages, prices are in EUR, and they keep their own state file (`deal-state.json`) — so they're configured separately. A missing section (or `"enabled": false`) turns each off.

```json
"deals": {
  "xiaomiplanet": {
    "enabled": true,
    "search_terms": ["redmi note"],
    "exclude_terms": ["13", "14"],
    "max_price_eur": 300,
    "min_price_eur": 120,
    "highlight_price_eur": 220
  },
  "asuspromo": { "enabled": true }
}
```

This example watches the current Redmi Note generations up to 300 € (the older 13 and 14 series excluded), with a 🔥 on anything at or under 220 €; the 120 € floor keeps out accessory variants, such as a charger listed inside a phone's box.

**XiaomiPlanet** ([xiaomiplanet.sk](https://xiaomiplanet.sk), a Slovak Xiaomi deals blog) embeds "price boxes" in its articles: one box per product, one panel per variant, each with the coupon-applied price, coupon code, shop, warehouse, an "updated" stamp and the price history. The watcher filters boxes by product title and emails every deal under `max_price_eur`, not only new lows — a dearer deal that follows a cheaper, missed one is still worth knowing about. A variant under the limit is emailed when it is first seen, when it comes back under the limit, when its price moves at least 2% either way since its last alert (smaller moves are exchange-rate drift), when its coupon code changes, when the site posts it again (a new or re-dated article carrying the box), and when the editors re-save its box (a new "updated" stamp) — the last two even at an unchanged price and code, since a restock of the same coupon looks exactly like that. Only a sub-2% price move with no new stamp stays silent. The very first run sends one summary of everything currently under the limit instead (subject: `XiaomiPlanet: N db`). It runs on its own loop, independent of the 3-hour cycle:

| field | default | meaning |
|-------|---------|---------|
| `search_terms` | — (required) | all must appear in the box's product title (substring, like the marketplace searches) |
| `exclude_terms` | `[]` | drop a box whose title contains one of these as a **whole word** — so `"13"` excludes "Note 13" but not "Note 130" |
| `max_price_eur` | `400` | alert limit, compared against the coupon-applied price (a card-payment surcharge, where the shop adds one, is shown in the email but not used for filtering) |
| `min_price_eur` | none | lower bound — a phone's box can carry an accessory variant (a 21 € charger) |
| `highlight_price_eur` | none | offers at or under this get a 🔥 in the email subject |
| `article_check_seconds` | `60` | how often the latest-articles list (~1.4 KB) is checked — catches a new or re-published deal article |
| `box_check_seconds` | `240` | how often each article carrying a tracked box is re-read (a box update doesn't touch its article's date, so only re-reading catches it) |

It reads the site's public WordPress REST API, not the HTML pages, because the REST responses are freshly rendered while the pages come from a cache. For a handful of tracked boxes that's a few thousand small requests a day — re-reading every minute would be several times that on a small blog, which is why the box check is slower than the article check.

**AsusPromo** ([asuspromo.hu](https://asuspromo.hu), ASUS Hungary's promotion page — trade-in programmes, bundles, coupons) runs in the regular 3-hour cycle and emails on any change: a new promotion (with the opening lines of its terms), a promotion page whose text changed (with the changed lines), a renamed tile, a tile that left or came back, and new text on the homepage itself. The site runs only a few promotions a year, typically for weeks, so there is nothing to filter. Promotion pages can carry a live stock counter ("Fennmaradó csomagok száma: …") that falls almost daily; it doesn't trigger an email on its own, but its current value is shown in every email. A change in numbers only (an unknown counter, or a date moved within the same month) is emailed at most once a day; any other text change goes out at once. An empty promotion list is a normal state; a page without the list at all (a bot-protection interstitial, or a redesign) is treated as an error, not as "no promotions" — and a promotion page that doesn't look like one is skipped, never reported as a change.

Each watcher is covered by the daily self-check when enabled.

## Sample output

Console output from a manual run - the format/timing is real (captured from an actual single-cycle run of the `product_monitor` package against the live sites, using a generic `"könyv"` (book) search term, not the owner's real configured searches, which are personal). Unlike house-monitor, product-monitor doesn't have a separate compact/`NOTICE`-level console format - a manual run prints the same full-detail lines you'd find in the log file. The real log messages are in Hungarian (see the Language note above); this image shows them translated to English for readability. The individual listing titles are placeholder/illustrative, not real sellers' listings - this project doesn't publish real scraped third-party content in its docs. Note the logger name (`product_monitor.scrapers.base`) reflects the real package structure, not a flat single-file layout:

![Console output from a manual run](docs/images/console-demo.png)

The email itself is grouped by site. The real emails are in Hungarian (the owner's language) - this is the same layout translated to English:

```
==============    Vatera (2 listings)    ==============

1. Sample Author - A Made-Up Novel Title
   Price: 3,000 Ft
   Link: https://www.vatera.hu/...

2. Sample Publisher - Illustrated Example Book
   Price: 450 Ft
   Link: https://www.vatera.hu/...
```

## Tests

```bash
python3 -m pytest tests/ -v
```

469 unit tests, no network calls or real email sends — price parsing, text normalization/matching, one dedicated fixture-based parsing test per site (all 5, plus Vinted's condition-vocabulary, seller-gate/cache, and session-token handling), the description filters (comparison, decision table, config errors, when a page is and isn't loaded), dedup/cleanup/save-load round-tripping, price drops, email body formatting, the daily self-check's failure/no-failure logic, retry, consecutive-failure gate, and once-a-day scheduling, and the deal watchers (price-box/promotion parsing against fixtures mirroring the live markup, the alert rules, carrier-article selection, first-run summary, promotion change tracking, state persistence across a restart), the startup gates (state directory, mail credential parsing, `--check` and exit code 78, no import-time side effects), the pinned-versions check (it has to fail on every kind of drift), the optional memory check (it may fail, but never take a cycle down with it), the IPv4-only HTTP session and its User-Agent, and stopping on `SIGTERM` within seconds in the middle of a cycle.

### Self-check: catching a silent break

A scraper that breaks doesn't crash — it just quietly returns nothing, forever, which looks exactly like a quiet market. So the running service checks itself: in the first cycle at or after `health_check_hour` (16:00 by default), it hits every site and verifies its scraper still finds listing cards there.

It emails you **only when something is actually wrong**:

| Result | Means | Email? |
| --- | --- | --- |
| Fetch/parse error | The site is unreachable, blocking, or erroring | Yes |
| 0 raw cards | The page loaded but no listings were found — selectors likely dead | Yes |
| 0 matches, raw cards fine | Nothing for sale right now — the normal quiet state | **No** |

If a search uses a description filter, the check also reads one listing's description on that site; not finding it is an error like the first row.

That last row is the whole point: a zero-results day is not an incident, and getting an email about it every evening would train you to ignore the ones that matter.

Two more guards keep the email trustworthy — the same lesson, applied to *transient* trouble. A failing site is **retried** a couple of times before it counts (a one-off broken pipe / timeout / connection reset is a network blip, not a broken scraper — a real selector break persists across retries). And a site only triggers an email after it fails **`health_check_min_consecutive` consecutive daily checks** (2 by default; the count is persisted across restarts). Together these killed a run of false-alarm emails from transient network hiccups: a genuine break, which keeps failing, still alerts — just a day later. Error lines also carry the exception type now (so a timeout reads `TimeoutError: …`, not a bare `ERROR:`). Configure with `health_check_enabled` / `health_check_hour` / `health_check_min_consecutive` (set the last to `1` for the old alert-immediately behaviour), or run the same check by hand at any time:

### Live smoke check

```bash
python3 scripts/live_smoke_check.py
```

Runs all 5 scrapers (plus the deal watchers' probes) for real, against the live sites, with no price/term filtering beyond a generic sanity search, and no email/database side effects. Reports a raw-card count and a matched count per site, so a broken selector (raw count drops to 0) is distinguishable from "genuinely nothing in stock right now" (matched count is 0 but raw isn't). Exits non-zero on a real failure. This is the same code the daily self-check above runs (`product_monitor/health_check.py`) — a bug in one can't hide a bug in the other.

Note on CI: the on-demand GitHub Actions run of this check (there's no scheduled one any more) happens on GitHub's hosted runners, whose IP ranges some of these sites block outright (a red run has already been a false alarm repeatedly, with all sites healthy from a home connection minutes later). Treat a failure there as a prompt to run the check yourself, not as proof of a break. The in-service daily self-check runs from the same network as the real scraper, so it doesn't have this problem — which is precisely why it exists.

This isn't a theoretical safeguard. In July 2026, jofogas.hu was rebuilt on a Next.js/React frontend, and the scraper's DOM selectors (`div.general-item`, `id="listid_*"`) stopped matching anything — silently. No exception, no error log, just permanently zero Jofogas results every cycle, for an unknown length of time. The static-fixture unit tests didn't catch it (the fixtures still matched the *old* structure they were written against); only running the live smoke check against the real site did. The fix — parsing the `__NEXT_DATA__` JSON blob the page now embeds its listing data in, instead of scraping the DOM — is in `product_monitor/scrapers/jofogas.py`; the incident is written up in full in `CLAUDE.md`.

### Dev tooling

```bash
pip install -r requirements-dev.txt
black product_monitor/ tests/ scripts/
ruff check product_monitor/ tests/ scripts/
mypy product_monitor/
```

...or via the `Makefile`:

```bash
make install-dev
make check   # test + lint + typecheck + format --check, all in one go
```

CI runs the test suite on one Python version, the one production runs (3.14, read from `.python-version`), with the pinned dependencies, after first checking that the installed versions really are the pinned ones; plus a separate lint job (formatting/lint/type-check). A second workflow runs the live smoke check on demand from the Actions tab (not on a schedule, see the note above).

Optionally, install the [pre-commit](https://pre-commit.com/) hooks to run the same checks automatically before every commit, instead of only in CI:

```bash
pip install pre-commit
pre-commit install
```

Dependency updates for the dev tools and the CI workflow's own actions are handled by [Dependabot](.github/dependabot.yml), which opens a PR automatically on a weekly schedule. These are reviewed manually, never auto-merged. The runtime pins are deliberately left out of it: they follow the Pi's apt packages, not PyPI (see below).

### Pins = the Pi's packages

Production runs the Raspberry Pi's `/usr/bin/python3` with its apt packages (`python3-aiohttp`, `python3-bs4`, ...), not a venv. `requirements.txt` pins exactly those versions, the transitive ones (`yarl`, `multidict`, `soupsieve`, ...) and `aiodns` included (aiohttp uses it by itself when it's installed: it makes c-ares the DNS resolver), and `.python-version` names that Python, so a dev venv and CI test what actually runs. When the Pi's packages change (an apt upgrade), this check notices — run it on the Pi with the system Python:

```bash
/usr/bin/python3 -s scripts/check_pinned_deps.py
```

It compares every pin with the installed version and the interpreter with `.python-version`, flags a package aiohttp would pick up by itself (aiodns, Brotli, ...) that is installed but not pinned, and exits non-zero on any difference (CI runs it too, against its own install). The fix is then to move the pins to the new versions (and run the tests and the live smoke check on them), not the other way round. Two limits: a Debian/Ubuntu-only change that keeps the upstream version (a security backport such as `+esm1`, a rebuild) has nothing pip could pin, so it doesn't show; and `multidict`/`propcache` at these versions have no prebuilt wheels for Python 3.14 on PyPI; pip builds them from source, which (checked on an x86 laptop) gives their pure-Python implementations, while the Pi runs their C extensions.

## Architecture

Split into a package (as of the 2026-07-03 modularization — originally a single ~1000-line script, `product-monitor.py`, the way house-monitor used to be):

```
product_monitor/
├── __init__.py          — re-exports the public API (SearchConfig, Advertisement, MonitorConfig, the scrapers, MultiMarketplaceMonitor, EMAIL_CONFIG)
├── config.py             — the startup gates (state directory, mail credential), paths derived from the package location (config file, manual-run log file), EMAIL_CONFIG
├── models.py              — SearchConfig / Advertisement / MonitorConfig dataclasses
├── description.py         — the description filters: text comparison, decision, cache of the downloaded descriptions
├── email_notifier.py      — EmailNotifier (Gmail SMTP, sent from a thread pool so it doesn't block the event loop)
├── scrapers/
│   ├── base.py             — BaseScraper (normalize_text/parse_price/matches_search_terms/create_advertisement, a prepare() hook and the paced page download, shared by all site scrapers)
│   ├── hardverapro.py, moly.py, vatera.py, jofogas.py, vinted.py — one file per site, each implements build_search_url() and process_ad_item()/fetch_advertisements(), and all but Moly fetch_description()
│   └── __init__.py          — re-exports the base class and all 5 site scrapers
├── deals/
│   ├── xiaomiplanet.py      — price-box parser + watcher (own fast loop, see Deal watchers)
│   ├── asuspromo.py         — promotion-page parser + watcher (regular cycle)
│   └── state.py              — deal-state.json (one section per watcher, atomic writes)
├── health_check.py         — the live self-check: hits every site, tells a broken scraper apart from an empty market (used by both the daily in-service check and scripts/live_smoke_check.py)
├── monitor.py              — MultiMarketplaceMonitor: loads config, runs all configured searches concurrently (bounded by a semaphore), dedupes against the seen-ads JSON file, sends one grouped notification email, cleans up old entries, runs the daily self-check, sleeps until the next cycle; also runs the deal watchers (XiaomiPlanet as a separate asyncio task)
└── main.py                  — entry point (`product_monitor.main:main`, also exposed as the `product-monitor` console script if installed): runs the startup gates (`preflight()`, also all that `--check` does), then the monitor

tests/                    — 469 unit tests, no network calls (see Tests above)
scripts/                  — live_smoke_check.py, the manual/CI entry point to health_check.py;
                            check_pinned_deps.py, installed versions vs. the pins (run on the Pi)
```

## A note on how this was built

This project was developed with heavy use of [Claude Code](https://claude.com/claude-code) as a pair-programming tool — the `.claude/` directory and `CLAUDE.md` in this repo are left in intentionally, as a record of that workflow.
