# Utah Avy Weather Report

A Python script that builds mountain weather and avalanche PDF reports for three areas of the
Wasatch, twice a day, and publishes them by email and at fixed web links.

| Report | File | Forecast points | History stations |
|---|---|---|---|
| **Alta & Little Cottonwood** | `alta_weather_report_YYYYMMDD_HHMM.pdf` | Alta Base, Alta-Collins Top, Mount Superior | ALTA - BASE, COLLINS, TOP OF COLLINS, MOUNT BALDY, LCC - CARDIFF PEAK |
| **Park City & Deer Valley** | `pc_weather_report_YYYYMMDD_HHMM.pdf` | PC Base, PC Summit, PC Jupiter (at the PC - SUMMIT and PC - JUPITER stations) | PC - SUMMIT, PC - JUPITER, PC - LIMELITE, CV - TOMBSTONE, CV - DAYBREAK, CV - 9990, DV - BURNS, DV - EMPIRE PEAK |
| **Big Cottonwood Canyon** | `bcc_weather_report_YYYYMMDD_HHMM.pdf` | Spruces, Kessler, Flagstaff | SPRUCES, REYNOLDS PEAK, SOLITUDE HONEYCOMB PEAK |

## Latest reports

The newest reports are always at these links (updated after every scheduled run):

- Index page: <https://jmstrnthl.github.io/AvyWeatherReport/>
- Alta: <https://jmstrnthl.github.io/AvyWeatherReport/alta.pdf>
- Park City: <https://jmstrnthl.github.io/AvyWeatherReport/pc.pdf>
- Big Cottonwood: <https://jmstrnthl.github.io/AvyWeatherReport/bcc.pdf>
- PCMV - Hourly: <https://jmstrnthl.github.io/AvyWeatherReport/pcmv-hourly.pdf>
- Run status: <https://jmstrnthl.github.io/AvyWeatherReport/status.json>

**PCMV - Hourly** is a separate four-page report for PC - TRAMWAY (`PCMSTR`), PC - LIMELITE,
PC - SUMMIT and PC - JUPITER (lowest to highest), rebuilt about a quarter past every hour. The cover
is a topographic map with each station's current wind barb and temperature, and a table of
current readings. The other pages show every hourly reading of the last 24 hours: temperature with relative humidity; mean wind and gusts
with direction compasses and a 24-hour wind rose per station, all on one scale; and snow (Summit and Jupiter only, the others have no snow sensor):
total depth, new snow on the board (weather.gov's "Snow Interval", which returns to zero when
the board is cleared), and snowfall per hour, the board's gain since the hour before. Gains
under 0.15 in are sensor wobble and count as none; an hour when the board was cleared is blank. It is only on the website, never emailed, and saves nothing in `data/`.

## What's in a report

1. **Title page** – contents (click an entry to jump to that section), the status of every section, and the sources used.
2. **Avalanche forecast** – the Utah Avalanche Center (UAC) Salt Lake forecast: danger rose,
   forecast text, and each avalanche problem with its location rose.
3. **NWS Area Forecast Discussion** – Salt Lake City.
4. **Station map** (after the forecast discussion; the last page of the season report) – the area's weather stations and
   forecast points on shaded terrain with 40 ft contours (heavier every 200 ft, labeled every
   1,000 ft), the dashed 2.5 km NWS grid cell each forecast comes from, and a table of each
   location's ID, elevation, coordinates, grid cell and whether its forecast gets a report
   page or is archived. Terrain is from the AWS Terrain Tiles (USGS 3DEP-based, ~7 m),
   downloaded each run; station grid cells are looked up once and saved in
   `data/nws_cells.json`. The terrain is stored as one JPEG image (about 0.7 MB per page).
   Each station also shows its latest reading: a standard wind barb (pointing into the wind;
   knots: half barb 5, full barb 10, pennant 50) and the temperature, wind direction, speed
   and gust in its label (the legend has a barb key). Some stations reach weather.gov hours
   late; when a station's newest reading is over 3 hours old, the NWS API's latest
   observation is tried, and if nothing newer exists the old reading is drawn in gray with
   its time. Readings over 24 hours old are left off.
5. **NWS point forecasts** (one page per point) – a next-24-hours column on the left (with the
   steepest forecast warming marked) beside 7-day hourly charts (temperature, wind,
   precipitation chance, sky cover), and a daily summary table. Wind direction is drawn as
   small compass glyphs: the shaded wedge points where the wind comes from (north up). Gusts
   are shown when the forecast table includes them.
6. **Ensemble plumes** – University of Utah GEFS-downscaled "Utah Snow Ensemble" plume and the
   RRFS hourly snow ensemble plume for the area's plume site.
7. **Snow history** – 30 days of hourly snow depth and new snow per day (the gains on each
   station's new-snow board) from the stations with working snow sensors, plus the area's NCEI
   co-op observer (about a week late) when it can be downloaded.
8. **Station history** (one page per station) – 30-day daily temperature (box-and-whisker,
   colored by the day's steepest 2-hour warming), wind speed, a **Sky** panel (GOES-18 satellite,
   30 days: cloud thickness as optical depth τ, and sunlight reaching the ground as % of a
   clear-sky day with the daily total in kWh/m²), wind direction, and the last 24 hours of
   temperature, wind and gusts (with a direction wedge every 2 hours, like the forecast pages),
   sky, and a wind rose.
9. **Avalanches past 7 days** – UAC avalanches in the Salt Lake region by aspect and elevation,
   each avalanche colored by problem and faded by age, plus counts by type, problem, weak layer
   and trigger.

## How it runs

### Automatically (GitHub Actions, started by Google Apps Script)

`.github/workflows/daily-report.yml` builds the reports on GitHub's servers. GitHub's own
schedule starts runs hours late (often 7–10 hours), so a small **Google Apps Script**
(`apps_script/Code.gs`) starts the workflow instead. GitHub starts those runs within about
a minute.

| When (Mountain time) | What |
|---|---|
| Just after 5:30 AM | Website refresh only, no email (and the optional follow-on workflow, below) |
| 5:30 PM | Optional follow-on workflow only (below); the weather reports are left alone |
| Just after 7:30 AM and 7:30 PM | Reports built, published and emailed |
| All three | The script starts a run if that slot's reports aren't published yet (checks every 10 minutes; tries again after an hour, up to 3 times). Slot times and which ones email are set in `SLOTS` at the top of `Code.gs` |
| 15–20 minutes past every hour | PCMV - Hourly report only (`hourly-report.yml`, started by `hourlyTick`); website only |
| 20 minutes after a run with a failed section | One retry (email subject gets `(updated)`) |
| Anytime, from the web page | **Refresh now** button, shown when the reports are more than 7 hours old; updates the website (no email) |
| Every 3 hours (GitHub schedule) | Backup only: builds if nothing was published for more than 13 hours, otherwise stops within seconds |

**Optional follow-on workflow.** The script can also start a workflow in another repository
once per slot marked `follow: true`: after the 5:30 AM slot's reports are published (or an
hour after the slot if they never are), and at 5:30 PM, a follow-on-only slot
(`report: false`) that doesn't touch the weather reports. Set Script properties
`FOLLOW_REPO` (`owner/name`) and `FOLLOW_WORKFLOW` (its file name, e.g. `loading.yml`), and
give the token **Actions: Read and write** on that repository too. `checkSetup` reports
whether the token reaches it.

**Publishing.** Each GitHub Pages deployment replaces the whole site, so the daily and hourly
workflows each save their part as an artifact (`site-main`, `site-hourly`), and
`publish.yml` puts the newest of both online, one deployment at a time. The hourly
workflow's own schedule is a backup: it builds only if the hourly report is over 100
minutes old.

Use **Actions → Daily weather report → Run workflow** for a manual run (it always builds
and emails; the `email` and `subject_suffix` inputs change that).

Each run:
- emails the PDFs with the subject `YYYYMMDD Utah Avy Weather Report` (retries add
  `(updated)`);
- publishes the PDFs, `index.html` and `status.json` to GitHub Pages;
- commits new station readings and satellite sky data to `data/` ("Update station
  history"), so pull before working locally: `git pull`.

#### Setting up the Apps Script (once)

1. **GitHub token.** github.com → your picture → **Settings → Developer settings →
   Personal access tokens → Fine-grained tokens → Generate new token**.
   - Name: `avy-report-scheduler`; expiration: the longest offered (set a reminder to renew).
   - Repository access: **Only select repositories** → `AvyWeatherReport`.
   - Permissions → Repository permissions → **Actions: Read and write** (nothing else).
   - Generate, and copy the token (it is shown once).
2. **Script.** Go to <https://script.google.com> → **New project**, name it
   `Avy report scheduler`, replace the editor's contents with `apps_script/Code.gs`, and
   save.
3. **Token in the script's settings.** Project Settings (gear icon) → **Script properties →
   Add script property**: name `GITHUB_TOKEN`, value the token → **Save script properties**.
4. **Check.** Back in the editor, choose `checkSetup` in the function menu → **Run**. Google
   asks for permission the first time: **Review permissions** → your account → **Advanced →
   Go to Avy report scheduler** (it is your own script) → **Allow**. The log should say
   `token works`.
5. **Timer.** Choose `installTrigger` → **Run** (adds the every-10-minutes check, and the
   every-5-minutes check for the hourly report). Run it again if you update from a version
   without `hourlyTick`.
6. **Button.** **Deploy → New deployment** → type **Web app**; Execute as **Me**; Who has
   access **Anyone** → **Deploy**, and copy the **Web app URL**.
7. **Tell GitHub the button's address.** Repository **Settings → Secrets and variables →
   Actions → Variables → New repository variable**: name `REFRESH_URL`, value the Web app URL.
   The button appears on the page from the next run on.

After editing `Code.gs` later, paste it in again and use **Deploy → Manage deployments →
Edit → Version: New version** so the button uses the new code (the URL stays the same).
The script's settings at the top of `Code.gs` (report times, the 7-hour refresh limit,
whether the button sends email) can be changed there.

#### Contact form and download counts

The same web app handles the landing page's contact form and counts report downloads
(both appear only when `REFRESH_URL` is set):

- **Contact form:** "Send Comments, Questions, Requests to Jonah **HERE!**" opens
  `contact.html` (Name, Email, Subject, Comments). Submitting it calls `doPost`, which
  emails the message with the subject `Utah Weather Report Response - <subject>` and the sender's
  address as Reply-To. It goes to Script property `CONTACT_TO`, or to the script's own
  Google account if that isn't set, so the address never appears on the public page. A
  hidden field catches simple bots, and at most 10 messages an hour are sent. Google allows
  about 100 script emails a day on a personal account.
- **Download counts:** clicking a report on the landing page adds one to that report's
  count for the day (nothing about the visitor is kept). Run `downloadStats` from the
  function menu to see counts per day and in total. Direct links to the PDFs and the
  emailed copies aren't counted. GitHub Pages itself offers no download statistics.

After adding these, the script needs permission to send email: run `checkSetup` once and
approve the prompt. Then **Deploy → Manage deployments → Edit → Version: New version** so
the web app uses the new code.

#### Checking on it

- **Apps Script:** in the script editor, the **Executions** tab (list icon in the left
  sidebar) shows every 10-minute check and any errors. `checkSetup` (function menu → Run)
  re-checks the token and `status.json` without starting anything.
- **GitHub:** runs the script starts show in **Actions** as `workflow_dispatch` runs; the
  backup schedule's shows as `schedule` (most stop within seconds).
- **Button service:** opening the Web app URL in a browser shows the reports' age, e.g.
  `{"age_hours":1.4,"refresh_after_hours":7}` (this never starts a run).
- If reports stop arriving on time, check the Executions tab first: an expired or deleted
  token shows up there as `GitHub refused the run (401)`.

#### Renewing the GitHub token

The current token **expires December 6, 2027**. When it expires, the script can no longer
start runs (reports then only come from GitHub's 13-hour backup schedule). About a week
before:

1. github.com → **Settings → Developer settings → Personal access tokens → Fine-grained
   tokens** → `avy-report-scheduler` → **Regenerate token** (same repository and
   permissions), pick the longest expiration, and copy the new token.
2. In the Apps Script: Project Settings (gear icon) → **Script properties** → edit
   `GITHUB_TOKEN`, paste the new token → **Save script properties**.
3. Run `checkSetup` and look for `HTTP 200 (token works)`.
4. Update the expiry date above.

Nothing else changes: the timer, the Web app URL and `REFRESH_URL` stay the same.

**Repository secrets** (Settings → Secrets and variables → Actions):

| Secret | Needed for |
|---|---|
| `EMAIL_TO` | where to send the reports (comma-separate several) |
| `SMTP_USER` | the sending account, e.g. a Gmail address |
| `SMTP_PASSWORD` | that account's **app password** (Gmail: Google Account → Security → App passwords) |
| `SYNOPTIC_TOKEN` | optional; fallback source for station data |

Optional repository variables `SMTP_HOST` and `SMTP_PORT` for a non-Gmail sender
(defaults `smtp.gmail.com`, `465`), and `REFRESH_URL` (the Apps Script web app, for the
page's Refresh button).

### Locally

```powershell
pip install -r requirements.txt
$env:PLAYWRIGHT_BROWSERS_PATH = "$HOME\.playwright-browsers"
python -m playwright install chromium-headless-shell
```

Headless Chromium is used to read the weather.gov station pages, which are drawn by
JavaScript. The script uses `~/.playwright-browsers` automatically when it exists.

## Command-line options

```powershell
python weather_report.py [options]
```

| Option | What it does |
|---|---|
| *(none)* | Build all three daily reports into `reports/` |
| `--site alta` / `pc` / `bcc` | Build just one area (default `all`) |
| `--outdir FOLDER` | Where to write the PDFs (default `reports/` next to the script) |
| `--days N` | Station history window in days (default 30; weather.gov serves at most 30) |
| `--site-dir FOLDER` | Also write the web page: `alta.pdf`, `pc.pdf`, `bcc.pdf`, `index.html` and `status.json` (used by GitHub Pages) |
| `--hourly` | Build only the PCMV - Hourly report; with `--site-dir`, also write `pcmv-hourly.pdf` and `hourly.json` there |
| `--email-to ADDRESSES` | Email the PDFs to these comma-separated addresses (or set `EMAIL_TO`); needs `SMTP_USER` and `SMTP_PASSWORD` |
| `--email-subject-suffix TEXT` | Added to the email subject, e.g. `(updated)` |
| `--publish-dir FOLDER` | After a full run, copy the PDFs here and **delete every other file in it**. Defaults to the Ski Patrol Google Drive folder; `--publish-dir ""` turns it off |
| `--synoptic-token TOKEN` | Synoptic Data token (or set `SYNOPTIC_TOKEN`); only a fallback source |
| `--stid "NAME=ID"` | Override a station's ID, e.g. `--stid "ALTA - BASE=ATB"` (repeatable) |
| `--season` | Build **season history reports** instead of the daily reports (see below) |
| `--season-start MM-DD` | Season start for `--season` and `--sky-backfill` (default `10-23`; the most recent one is used) |
| `--refresh-url URL` | With `--site-dir`: the Apps Script web app behind the page's Refresh button (or env `REFRESH_URL`) |
| `--sky-units pct\|wm2` | Sky panel sunlight line: `pct` = % of a clear-sky day (default), `wm2` = W/m² (30-day: daylight average; 24-hour: hourly) |
| `--sky-backfill` | Download any missing GOES-18 sky hours back to the season start into `data/goes_sky.csv`, then exit (once per season; ~15–30 min) |

Examples:

```powershell
# all three daily reports, no Google Drive copy
python weather_report.py --publish-dir ""

# just Park City, into another folder
python weather_report.py --site pc --outdir C:\temp\reports --publish-dir ""

# what the GitHub workflow runs
python weather_report.py --publish-dir "" --site-dir _site
```

### Season history report

```powershell
git pull
python weather_report.py --season
python weather_report.py --season --site bcc
python weather_report.py --season --season-start 11-01
```

Writes `reports/<area>_season_report_<start>_<today>.pdf` for each area, covering the season
start to today, with **history only** (no forecasts):

- the snow page for the whole season (new snow from when the board readings were first saved);
- every station page, built from the saved station data in `data/` (no scraping), with the
  season-long charts only, including the Sky panel from the saved satellite data (run
  `--sky-backfill` once early in the season to fill it from the season start);
- **Avalanches This Season** – the season's UAC avalanches (aspect/elevation plots and counts);
- **Avalanche Activity by Week** – heatmaps of avalanches per week by problem, aspect and
  elevation band.

The station pages can only go back as far as the saved data, so `git pull` first to get the
readings GitHub has collected.

## Data and reliability

- **Retries:** every download is retried (3 more attempts after 10, 30 and 60 seconds),
  including pages that load but contain an error such as the NWS "Runtime Error" page.
- **Forecast fallback:** if a forecast.weather.gov table still fails, that point's forecast
  comes from the NWS API (api.weather.gov) instead; the page and `status.json` say so.
- **Station data:** weather.gov station pages first, then Synoptic (if a token is set), then
  the NWS API. Readings are saved to `data/obs_<ID>.csv` (up to 400 days) and merged in, so
  history builds up even when a source has less.
- **Satellite sky data:** per hour, one GOES-18 Cloud Optical Depth image (CONUS) and, while
  the sun is up, the matching Downward Shortwave Radiation (surface sunlight, full disk; read
  in small pieces with HTTP range requests) from NOAA's public AWS bucket. Clear-sky sunlight
  for each station and hour is computed from the sun's position and the station's elevation.
  Hourly τ, sunlight and clear-sky sunlight (W/m²) for every station are saved in
  `data/goes_sky.csv` for up to 400 days. Each run fills in any missing hours of the last 30
  days, so normally it downloads only the new ones; `--sky-backfill` fills the season.
  Both satellite values assume open, flat ground: they don't see canyon terrain shading.
- **Forecast archive:** the 7:30 AM run saves the forecast for 8 AM–8 PM and the 7:30 PM run
  for 8 PM–8 AM (13 hours each) for every forecast point to `data/forecast_archive.csv`, so
  together they form one continuous hourly record. Where two slots share an hour (8 AM,
  8 PM) the newer forecast replaces the older one. Each slot is saved once, by the first run
  in its window (7:30 AM–noon, 7:30 PM–midnight Mountain; a retry counts, later runs and
  Refresh-button runs don't). For Park City the archive also saves the forecast for each
  history station's own NWS grid cell (the three CV stations, DV - BURNS, DV - EMPIRE PEAK;
  no report pages), so forecast and observed wind can be compared station by station. The
  PC Summit and PC Jupiter report forecasts are already at those stations, so they're saved
  once, under the report point with the station's ID. Turn it on for another area with
  `archive_station_forecasts=True` in its `Site(...)`; a forecast point placed at a station
  gets `stid="<ID>"`. One row per forecast hour: `slot` (e.g. `2026-12-17 AM`), `issued`,
  `site`, `point`, `stid` (the station ID when the forecast is at a station, else blank),
  `lat`, `lon`, `elev_ft`, `source`, `valid`,
  `lead_h` (hours ahead), then the
  forecast values (temp, dew point, wind chill °F; wind, gust mph; wind direction; sky cover,
  precipitation chance, humidity %; rain/snow/thunder/freezing rain/sleet chance words).
  Kept 400 days. Not shown in the reports yet; it's for comparing forecasts with what the
  stations saw.
- **Sensor spikes** in station snow depth and 6-hour snowfall are filtered out (the page says
  how many).
- A section that still fails becomes an error page; the rest of the report builds normally.

## Configuration

Areas, forecast points, stations, plume sites, snow stations and NCEI co-ops are set in the
`SITES` block near the top of `weather_report.py`. Each area is one `Site(...)` entry, so
adding a forecast point or station is a one-line change.

## Sources

- Utah Avalanche Center forecast and observations explorer: <https://utahavalanchecenter.org>
- NWS Salt Lake City forecast discussion and point forecasts: <https://forecast.weather.gov>
- NWS API: <https://api.weather.gov>
- weather.gov station timeseries: <https://www.weather.gov/wrh/timeseries>
- University of Utah ensemble plumes: <https://weather.utah.edu>
- NCEI Access Data Service: <https://www.ncei.noaa.gov/access/services/data/v1>
- GOES-18 Cloud Optical Depth (ABI-L2-CODC) and Downward Shortwave Radiation (ABI-L2-DSRF),
  NOAA Open Data on AWS: `noaa-goes18` bucket
- Synoptic Data (optional): <https://synopticdata.com>

## Older version

The version built to run on a home PC (Windows Task Scheduler + Google Drive for Desktop) is
preserved as tag `local-pc-v1` and branch `local-pc`.
