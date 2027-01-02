# Ulhasnagar traffic collector

Collects road-segment speeds for the Ulhasnagar corridor every hour and stores
them, **with your PC switched off**. It runs on GitHub's servers on a schedule, writes
one CSV file per day back into the repository, and emails you if collection stops.

Free, no server to rent, no card needed.

---

## Which TomTom product this uses

**The REST API — Traffic API v4, Flow Segment Data.** Not an SDK.

```
GET https://api.tomtom.com/traffic/services/4/flowSegmentData/absolute/{zoom}/json
      ?key=YOUR_KEY&point={lat},{lon}&unit=kmph&thickness=1
```

One call per segment, returning `currentSpeed`, `freeFlowSpeed`, `currentTravelTime`,
`freeFlowTravelTime`, `confidence`, `roadClosure`, `frc` and the segment's coordinates.
That JSON is exactly what the `traffic_readings` table stores.

Why not the SDK: TomTom's SDKs (Maps SDK for JavaScript, Android, iOS) are for drawing maps and
navigation inside an app. A collector is a headless server job that must write rows to disk, and
the REST endpoint does that in ~40 lines of Python. TomTom publishes no official Python SDK —
the community `tomtom-apis` package exists but does not cover every traffic endpoint.

Where the SDK would come in: only if you wanted TomTom map tiles and its traffic overlay in the
web dashboard. Our dashboard uses MapLibre + OpenFreeMap instead, so you never need it.

Note on versions: TomTom's docs flag v4 as the classic Traffic API and point to a newer
Orbis-based Traffic API for new integrations. v4 Flow Segment Data is still documented and is
the endpoint that answers "what is the speed on the road nearest this point". If TomTom retires
it, only `DEFAULT_BASE` and `parse_flow()` in `collect.py` change — the storage, the schedule
and the schema stay as they are.

---

## Why this design

| Requirement | How it is met |
| --- | --- |
| Runs with the PC off | GitHub Actions scheduled workflow (`cron: "7 * * * *"`, hourly) |
| No server to manage | GitHub-hosted runner, ephemeral, nothing to patch |
| Free | Public repo = unlimited Actions minutes; private repo = 2,000 min/month (a pass takes ~1 min, 24 passes/day ≈ 720 min/month) |
| Survives a failed run | Every pass is independent; the next one is an hour later; failed attempts are logged as rows with an `error` column |
| Never exceeds the API quota | TomTom's free allowance for Flow Segment Data is **20,000 requests per month**. 25 segments × hourly = 600/day = 18,000–18,600/month, plus a `--max-requests` hard cap |
| Tells you when it breaks | A second workflow checks 24-hour coverage daily and fails loudly → GitHub emails you |
| Data is not lost | CSV is committed to the repo (versioned, downloadable), or use Postgres for a real database |

**Alternative rejected:** a free web-service host (Render, Railway, Fly) — those sleep, restart, or bill. A cron-triggered workflow is the only genuinely free, genuinely unattended option for a student project.

---

## Repo layout

```
bootstrap.py                   one-command setup: OSM -> 25 segments + preview map
collect.py                     one collection pass (the core script)
store.py                       CSV or Postgres storage, with dedupe
schema.sql                     Postgres tables + a clean modelling view
requirements.txt
config/segments.example.csv    the format to produce (1 dummy row)
scripts/make_segments.py       OSM GeoJSON  ->  config/segments.csv
scripts/report_gaps.py         coverage / gap report, used by the health job
scripts/check_coverage.py      does TomTom actually have data on your roads? (run after --probe)
scripts/enrich.py              weather (Open-Meteo) + holiday calendar for every hour we hold
scripts/train.py               weekly retrain: features -> model -> evaluate -> promote if better
models/                        the live model (model.joblib) and its score (metrics.json)
.github/workflows/train.yml    the weekly retrain workflow
.github/workflows/collect.yml  the hourly schedule
.github/workflows/health.yml   the daily coverage alarm
data/readings/YYYY-MM-DD.csv   output, one file per IST day, committed by the workflow
```

---

## Weather and holidays

`scripts/enrich.py` fills two tables from the readings already in the repo:

    data/weather/weather_hourly.csv   one row per hour (IST): temperature, precipitation, rain,
                                      humidity, wind, visibility, weather code, source
    data/calendar/holidays.csv        public holidays for Maharashtra (holidays package)

It is idempotent — it fetches only the hours that are missing, so it can run daily.
Older days come from the Open-Meteo archive (ERA5); the last few days, which the archive
lags, come from the forecast API's past_days. The `source` column says which.

To add your own dates (local festivals, exam days, bandhs) create
`data/calendar/local_events.csv` with two columns, `date,name`, and they are merged in.

---

## Retraining

`scripts/train.py` trains a 1-hour-ahead congestion model on everything in
`data/readings/`, scores it on the most recent week the model has never seen,
and compares it with the model that is live:

    model MAE 0.0412 | baseline MAE 0.0580 | skill +29.0%

* It refuses to train on less than 21 days of data (`--min-days`).
* It splits by time: last 7 days = test, the 7 before that = validation, the rest = train.
* **Champion rule:** the new model replaces `models/model.joblib` only if its
  held-out skill is at least 1% better than the live model's (`--min-gain`).
  Otherwise the old model stays and the job says so.
* The baseline is the seasonal-naive average for that segment, weekday and hour —
  the same baseline the proposal compares against.

Run it by hand any time:

```bash
python scripts/train.py
python scripts/train.py --force        # promote even if it did not improve
```

The workflow `train-model` runs it; add a cron-job.org job (Sunday 04:00 IST) on
`.../workflows/train.yml/dispatches` with the same headers and `{"ref":"main"}`.

---

## Quickstart — five commands, about 15 minutes

Run these on your laptop, from the folder you unzipped.

```bash
# 1. build the corridor: asks OpenStreetMap, scores the roads, picks 25, writes the config
python bootstrap.py

# 2. look at what it picked — a small map you open in any browser
start config/segments_preview.html          # macOS: open ...   Linux: xdg-open ...

# 3. confirm the TomTom key works for ONE segment
export TOMTOM_API_KEY=your_key              # Windows: set TOMTOM_API_KEY=your_key
python collect.py --probe

# 4. push to a new PUBLIC GitHub repo (unlimited Actions minutes)
git init -b main && git add -A && git commit -m "traffic collector" && git push -u origin main

# 5. on GitHub: Settings -> Secrets and variables -> Actions -> New secret
#      name TOMTOM_API_KEY, value your key
#    then Actions -> collect-traffic -> Run workflow
```

Step 5 is the only part that cannot be scripted from here — GitHub needs your login.
After it, the collector runs at :07 past every hour whether your laptop is on or not.

`bootstrap.py` asks Overpass (OpenStreetMap) for every primary / secondary / tertiary /
unclassified road inside the Ulhasnagar box 19.19–19.255 N, 73.145–73.180 E, scores each one
by road class, length, whether it has a name, and whether the name mentions Kalyan, Badlapur
or Ulhasnagar, then picks the best 25 with two guards: at most 3 per ~330 m cell (so they
spread along the corridor) and a class quota of 8 primary / 8 secondary / 6 tertiary /
3 unclassified (so you get the highway spine and the bazaar streets, not 25 highway pieces).
It prints the class mix, the monthly request budget, and writes `config/segments_preview.html`.

Useful flags: `--count 25`, `--bbox "s,w,n,e"`, `--geojson your_export.geojson` (skip Overpass),
`--no-probe`.

---

## Setup in detail (the same thing, by hand)

Use this if `bootstrap.py` fails or you want to choose the segments yourself.


### 1. Create the repository

Public repository (unlimited free Actions minutes), named for example `ulhasnagar-traffic`.
Upload this folder's contents to it, keeping the `.github/workflows/` path intact.

### 2. Get a TomTom API key

Sign up at TomTom's developer portal, create a key, and copy it. Keep the free plan.
Read the current free-tier terms while you are there and screenshot them for your report appendix.

### 3. Add the key as a repository secret

Repository → **Settings → Secrets and variables → Actions → New repository secret**

* Name: `TOMTOM_API_KEY`
* Value: your key

A secret is not visible in the code or the logs, so this is safe even in a public repo.
Never paste the key into a file.

### 4. Produce `config/segments.csv`

Skip this if `bootstrap.py` already wrote it. Otherwise export the corridor from JOSM / QGIS /
Overpass Turbo as GeoJSON, then:

```bash
python scripts/make_segments.py --geojson ulhasnagar.geojson --out config/segments.csv
```

It keeps `highway = primary/secondary/tertiary/unclassified`, drops stubs under 80 m,
computes the midpoint of each way (the point the API needs), and warns if you are outside
the 25-segment target (20–25 is the safe range). Commit the result.

### 5. Check the API actually answers, once, locally

```bash
pip install -r requirements.txt
export TOMTOM_API_KEY=your_key        # Windows: set TOMTOM_API_KEY=your_key
python collect.py --probe
```

`--probe` fetches **one** segment and prints the raw JSON plus the parsed row. Confirm you
see `currentSpeed`, `freeFlowSpeed` and a sensible `congestion_index`. If the field names
differ from what this script expects, the parser will say so — send me the output and it is
a two-line fix.

Then a real single pass:

```bash
python collect.py --once --limit 3     # 3 segments, writes data/readings/<today>.csv
```

`--probe` also prints the coordinates TomTom returned. Compare them with the OSM way you
exported: if they sit on a different, bigger road, your zoom is too low for that street —
`python collect.py --probe --zoom 16` and probe again. The default is 14, chosen because
TomTom's docs note that lower zoom levels hide lower-importance roads, which is exactly the
Camp 4 bazaar street you care about.

### 6. Turn the schedule on

Commit and push. Then: **Actions → collect-traffic → Run workflow** to trigger the first
pass by hand, and confirm a new file appears under `data/readings/`.

That is it. From here it runs at :07 past every hour, whether your laptop is on or not.

---

## What you will see

* `data/readings/2026-12-21.csv` — one file per IST day, appended every pass, committed automatically.
* 15 columns: `segment_id, name, osm_way_id, observed_at_utc, observed_at_ist, current_speed_kmh, free_flow_speed_kmh, current_travel_time_s, free_flow_travel_time_s, confidence, road_closed, frc, congestion_index, http_status, error`.
* Failed requests are written too, with `error` filled in and speeds empty. That is deliberate: gaps stay visible instead of silently disappearing.
* Duplicate rows are impossible — both stores key on `(segment_id, observed_at_utc)`.

Daily sanity check by hand:

```bash
python scripts/report_gaps.py --hours 24 --min-coverage 0.85
```

---

## Optional: switch to Postgres

CSV is enough for ten weeks (about 168,000 rows, roughly 20 MB). Switch when you build the
web app, or if you would rather not have thousands of commits.

1. Create a free Supabase project, copy the connection string (Session pooler, `sslmode=require`).
2. Run `schema.sql` in the Supabase SQL editor.
3. Add it as a repository secret named `DATABASE_URL`.
4. Nothing else changes — `store.py` picks Postgres automatically. To keep CSV as well, run
   the collector twice with and without the variable; most teams just switch.

Note: in Postgres mode nothing is committed to the repo. GitHub disables scheduled
workflows in repositories with **60 days of no activity**, so add a monthly dummy commit
(or leave CSV mode on).

---

## Free-tier arithmetic

| Item | Budget | This project |
| --- | --- | --- |
| TomTom Flow Segment Data | 20,000 requests / month | 600/day = 18,000–18,600/month (25 segments × hourly) |
| Headroom | 20,000 − 18,600 | ~1,400 requests a month for retries and `--probe` |
| Actions minutes, public repo | unlimited | ~24 passes × 1 min ≈ 24 min/day |
| Actions minutes, private repo | 2,000/month | ~720/month — fits, but public is safer |
| Repository size | soft 1 GB | ~5 MB of CSV for the full 10-week collection |

**The allowance is monthly, not daily.** It resets at the start of the billing cycle and is
shared across every API key on the account. Past it, requests return HTTP 429 and are blocked
(they are not billed) until the reset — the free plan has no card attached, so there is no
surprise invoice.

**If you want finer sampling**, the only route is a paid prepaid package (Pay As You Grow) or
fewer segments: 50 segments every 2 hours costs the same 600 requests a day as 25 segments hourly.

---

## Watch-outs

1. **Cron is not a clock.** GitHub delays scheduled runs under load, sometimes by 5–20 minutes, and drops them occasionally. That is why the script records the *actual* timestamp (`observed_at_utc`) rather than assuming the scheduled one — and why the schedule sits at :07/:37, away from the top of the hour where the queue is worst.
2. **60-day inactivity disables schedules.** CSV mode commits every pass, which keeps the repo active for free.
3. **Quota is per account, per month.** Every key on the account draws from the same 20,000. A local test run spends the same allowance as a scheduled pass, so keep `--limit` small while testing. The `429` path stops the pass cleanly and exits 0 so the workflow is not marked failed.
4. **Never commit the key.** Use the secret. If you ever paste a key into a file, rotate it.
5. **A red X is information, not failure.** If more than 20% of requests fail in a pass, the job exits 1 so GitHub emails you. Open the log — the reason is in the error column.
6. **Segment coordinates are midpoints, not junctions.** If two segments share a midpoint, the API returns the same road twice. `make_segments.py` dedupes by OSM way, and you should eyeball the map once.
7. **Public repo, private data?** Everything here is aggregated road speed — no personal data, nothing to hide. Keep the report and the dataset public; it makes the project reproducible.

---

## Local use (optional)

```bash
python collect.py --once                    # one pass
python collect.py --loop --interval 3600    # every 60 minutes while the PC is on
python collect.py --dry-run                 # show the plan, make no requests
python collect.py --probe                   # inspect one raw API response
python collect.py --once --limit 3 --max-requests 5
python collect.py --probe --zoom 16          # resolve a small street more precisely
```

Run `python collect.py --help` for all flags.

---

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `TOMTOM_API_KEY is not set` | secret missing or misnamed | re-check the secret name exactly |
| `authentication failed` | wrong or revoked key | regenerate the key, update the secret |
| `quota exceeded (HTTP 429)` | monthly allowance used | wait for the reset (start of the billing cycle); check no other key on the account is spending it |
| `unexpected response shape` | API path or plan changed | run `--probe`, compare field names, adjust `parse_flow()` |
| Speeds look like a different road | zoom too low for a tertiary street | `--probe --zoom 16`, compare returned coordinates with your OSM way; if every zoom gives the same far-away road, run `python scripts/check_coverage.py` |
| Workflow runs but no new rows | all segments identical or file not committed | check the job log; confirm `permissions: contents: write` |
| Coverage alarm fires | schedule stopped, or quota, or all 403s | open the health job log, then the collector log |
| Every segment returns the same far-away road | no TomTom flow coverage at your points | `python scripts/check_coverage.py` — it probes all 25 segments plus a control point in Mumbai and tells you which of the two it is |

---

## What was and was not tested

Tested end-to-end against a local stub of the API: response parsing, congestion-index maths,
CSV writing, duplicate rejection, error rows, the failure-rate exit code, the coverage report,
and the GeoJSON → segments converter.

Not tested, because this environment cannot reach those hosts: a live TomTom call, a live
Postgres insert, and the GitHub Actions runners themselves. Step 5 (`--probe`) is the 30-second
check that closes that gap — run it before you rely on the schedule.
