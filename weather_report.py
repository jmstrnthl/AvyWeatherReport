#!/usr/bin/env python3
r"""
Comprehensive mountain weather reports -> three PDFs:
  reports/alta_weather_report_YYYYMMDD_HHMM.pdf   (Alta & Little Cottonwood)
  reports/pc_weather_report_YYYYMMDD_HHMM.pdf     (Park City & Deer Valley)
  reports/bcc_weather_report_YYYYMMDD_HHMM.pdf    (Big Cottonwood Canyon)
Locations, forecast points and stations for each report are set in SITES below.

Reliability: every download retries (see get(): 3 more attempts after 10/30/60 s, bad
pages such as NWS "Runtime Error" included). If a forecast.weather.gov table still
fails, that point's forecast comes from the NWS API instead (same values; the page says
so). Each run's per-section results go to status.json next to the web page, which the
workflow's catch-up runs use to rebuild only when something failed.

Forecast sections (scraped; the avalanche and AFD sections are shared by all reports):
  * Utah Avalanche Center - Salt Lake forecast (text + danger rose + problem graphics)
  * NWS Salt Lake City Area Forecast Discussion (AFD)
  * NWS point forecasts (Alta Base + Mount Superior / PC Base + PC Jupiter / Kessler +
    Spruces + Flagstaff): 7-day and next-24-hour charts plus a daily summary, built
    from the tabular ("digital") forecast pages
  * University of Utah GEFS downscaled ensemble plume (Alta-Collins / PCMR Summit /
    Silver Lake Brighton)
  * UAC avalanches reported in the Salt Lake region over the past 7 days

History sections:
  * Snow: 30 days of hourly snow depth and new snow per day from the stations with
    working snow sensors (Alta: COLLINS; Park City: PC - SUMMIT, PC - JUPITER,
    CV - DAYBREAK; Big Cottonwood: SPRUCES), plus the area's NCEI co-op observer
    (NCEI Access Data Service, days to weeks late) when it can be downloaded.
  * Mesonet stations (Alta: ALTA - BASE, COLLINS, TOP OF COLLINS, MOUNT BALDY,
    LCC - CARDIFF PEAK; Park City: DV - BURNS, DV - EMPIRE PEAK; Big Cottonwood:
    SOLITUDE HONEYCOMB PEAK, REYNOLDS PEAK, SPRUCES): 30-day daily
    temperature, wind speed and wind direction candlesticks, plus the last 24 hours of
    hourly temperature and wind/gusts and a 24-hour wind rose.
    Sources, tried in order per station:
      1. the weather.gov station timeseries page (https://www.weather.gov/wrh/timeseries),
         read with headless Chromium via Playwright, since the table is drawn by
         JavaScript. Full hourly data for up to 30 days (the page's limit is 720 h).
      2. Synoptic Data (MesoWest), when --synoptic-token / SYNOPTIC_TOKEN is set and
         works (7 days on the free plan).
      3. the public NWS API (api.weather.gov): ~7 days, roughly half the hours.
    Each run also saves what it gets in data/, and the charts merge it in.
    Setup for (1):  pip install playwright, then
        $env:PLAYWRIGHT_BROWSERS_PATH = "$HOME\.playwright-browsers"
        python -m playwright install chromium-headless-shell
    (the script uses ~/.playwright-browsers automatically when it exists)

Usage (see README.md for every option):
    python weather_report.py                 # all three daily reports, into reports/
    python weather_report.py --site pc       # just one area (alta, pc or bcc)
    python weather_report.py --season        # season history reports from saved data
    $env:SYNOPTIC_TOKEN = "xxxx"             # optional fallback data source

Requirements: see requirements.txt (requests, beautifulsoup4, pandas, numpy, matplotlib,
pillow, playwright, h5py)
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import os
import re
import shutil
import sys
import textwrap
import time
import traceback
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.patheffects as patheffects
import matplotlib.pyplot as plt
import matplotlib.transforms as mtransforms
import numpy as np
import pandas as pd
import requests
from bs4 import BeautifulSoup
from matplotlib.backends.backend_pdf import PdfFile, PdfPages, RendererPdf
from matplotlib.colors import BoundaryNorm, LinearSegmentedColormap, ListedColormap, Normalize
from PIL import Image

# --------------------------------------------------------------------------- config
TZ = ZoneInfo("America/Denver")
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; AltaWeatherReport/1.0)"}
TIMEOUT = 45

# Shared by both reports
UAC_URL = "https://utahavalanchecenter.org/forecast/salt-lake"
AFD_URL = ("https://forecast.weather.gov/product.php?site=SLC&issuedby=SLC&product=AFD"
           "&format=CI&version=1&glossary=1")
PLUME_PAGE = "https://weather.utah.edu/index.php"

NCEI_DATA = "https://www.ncei.noaa.gov/access/services/data/v1"

SYNOPTIC_BASE = "https://api.synopticdata.com/v2"
NWS_API = "https://api.weather.gov"
NWS_API_HEADERS = {"User-Agent": "(alta-weather-report, personal use)",
                   "Accept": "application/geo+json"}
WRH_TIMESERIES = "https://www.weather.gov/wrh/timeseries"
CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
# After a full run (both reports), the PDFs are copied here and every other file
# directly in this folder is deleted. Use --publish-dir "" to turn this off.
PUBLISH_DIR = r"G:\My Drive\02 Ski Patrol\01 WeatherReports"


@dataclass
class Point:
    """An NWS point forecast location. elev is the label shown in titles; the NWS
    page's own grid-cell elevation is read from the page and shown in the subtitle."""
    label: str
    elev: int
    lat: float
    lon: float
    stid: str = ""  # set when the point is at a history station (forecast archive key)

    @property
    def url(self) -> str:
        return (f"https://forecast.weather.gov/MapClick.php?lat={self.lat}&lon={self.lon}"
                "&unit=0&lg=english&FcstType=digital")


@dataclass
class Site:
    key: str
    title: str                  # title page heading
    file_prefix: str            # <prefix>_YYYYMMDD_HHMM.pdf
    points: list[Point]         # NWS point forecasts
    plume_station: str          # weather.utah.edu plume site code
    plume_name: str
    stations: list[tuple]       # (display name, elevation ft, station ID) for history
    history_label: str
    snow_stations: tuple = ()   # IDs (from stations) with snow sensors, for the snow page
    coop: tuple | None = None   # (name, GHCN-Daily ID) of the NCEI co-op on the snow page
    # also archive the NWS forecast for each station's own grid cell (no report pages), to
    # compare forecast with observed wind station by station
    archive_station_forecasts: bool = False


SITES = {
    "alta": Site(
        key="alta", title="Alta & Little Cottonwood", file_prefix="alta_weather_report",
        points=[Point("Alta Base", 8560, 40.5846, -111.6213),
                Point("Alta-Collins Top", 9400, 40.572, -111.631),
                Point("Mount Superior", 10318, 40.592, -111.667)],
        plume_station="CLN", plume_name="Alta-Collins",
        # Station IDs are the same on weather.gov, Synoptic/MesoWest and the NWS API.
        stations=[("ALTA - BASE", 8560, "ATB"),
                  ("ALTA - COLLINS", 9662, "CLN"),
                  ("ALTA - TOP OF COLLINS", 10443, "ALT"),
                  ("ALTA - MOUNT BALDY", 11066, "AMB"),
                  ("LCC - CARDIFF PEAK", 10059, "IFF")],
        history_label="Alta stations",
        snow_stations=("CLN",), coop=("Alta", "USC00420072")),
    "pc": Site(
        key="pc", title="Park City & Deer Valley", file_prefix="pc_weather_report",
        # Summit and Jupiter forecasts are at those weather stations (each in its own
        # NWS grid cell), so the forecast compares directly with the station's readings
        points=[Point("PC Base", 6697, 40.6461, -111.498),
                Point("PC Summit", 9300, 40.625, -111.530, stid="PCT"),
                Point("PC Jupiter", 10015, 40.60934, -111.55298, stid="PKC")],
        plume_station="PKC", plume_name="PCMR Summit",
        # Park City stations first, then Deer Valley
        stations=[("PC - SUMMIT", 9300, "PCT"),
                  ("PC - JUPITER", 10015, "PKC"),
                  ("PC - LIMELITE", 9040, "PCLML"),
                  ("CV - TOMBSTONE", 8927, "PCM05"),
                  ("CV - DAYBREAK", 9240, "PCM06"),
                  ("CV - 9990", 9990, "PCM04"),
                  ("DV - BURNS", 7333, "DVE"),
                  ("DV - EMPIRE PEAK", 9570, "EMPUT")],
        archive_station_forecasts=True,
        history_label="Park City / Deer Valley stations",
        # DV - BURNS also has a snow sensor, but its readings are too erratic to use
        snow_stations=("PCT", "PKC", "PCM06"), coop=("Park City", "USC00426644")),
    "bcc": Site(
        key="bcc", title="Big Cottonwood Canyon", file_prefix="bcc_weather_report",
        # forecasts and stations in increasing elevation
        points=[Point("Spruces", 7400, 40.643, -111.637),
                Point("Kessler", 9400, 40.626, -111.669),
                Point("Flagstaff", 10318, 40.599, -111.67)],
        plume_station="PKCU1", plume_name="Silver Lake Brighton",
        stations=[("SPRUCES", 7400, "SPC"),
                  ("REYNOLDS PEAK", 9400, "REY"),
                  ("SOLITUDE HONEYCOMB PEAK", 10488, "SOLHP")],
        history_label="Big Cottonwood stations",
        snow_stations=("SPC",), coop=("Silver Lake Brighton", "USC00427846")),
}

PAGE = (8.5, 11)  # portrait letter
LAND = (11, 8.5)  # landscape letter

# Palette (colorblind-safe)
C_WARM = "#d1495b"
C_COOL = "#2e86ab"
C_MEAN = "#1b3b5a"
C_GUST = "#e07a1f"
C_GRID = "#d9d9d9"
C_TEXT = "#222222"
C_MUTED = "#666666"

plt.rcParams.update({
    "font.size": 9,
    "axes.edgecolor": "#888888",
    "axes.grid": True,
    "grid.color": C_GRID,
    "grid.linewidth": 0.6,
    "axes.spines.top": False,
    "axes.spines.right": False,
})


RETRY_WAITS = (10, 30, 60)   # seconds to wait before each retry
_HTTP_CACHE: dict = {}       # good responses only, shared by every report and both passes
_DOWN_HOSTS: set = set()     # hosts that already failed every attempt during this run


class FetchError(RuntimeError):
    pass


def get(url: str, params: dict | None = None, validate=None, headers: dict | None = None,
        **kw) -> requests.Response:
    """GET with retries and a per-run cache.

    Retries timeouts, connection errors, HTTP 5xx/429 and responses that fail
    `validate(response)` (e.g. an NWS "Runtime Error" page served with status 200),
    waiting RETRY_WAITS between attempts. Other 4xx errors aren't retried. Only good
    responses are cached, so a bad page is never reused. Once a host has failed
    completely, later requests to it get a single quick retry so an outage can't stall
    the whole run."""
    key = (url, tuple(sorted((params or {}).items())))
    if key in _HTTP_CACHE:
        return _HTTP_CACHE[key]
    host = requests.utils.urlparse(url).netloc
    waits = (0,) + ((10,) if host in _DOWN_HOSTS else RETRY_WAITS)
    last = None
    for wait in waits:
        if wait:
            print(f"  retrying {url} in {wait}s ({last})", file=sys.stderr, flush=True)
            time.sleep(wait)
        try:
            r = requests.get(url, params=params, headers={**HEADERS, **(headers or {})},
                             timeout=TIMEOUT, **kw)
            if r.status_code >= 500 or r.status_code == 429:
                last = f"HTTP {r.status_code}"
                continue
            r.raise_for_status()  # other 4xx: a real error, not worth retrying
            if validate is not None and not validate(r):
                last = "unexpected page content"
                continue
            _HTTP_CACHE[key] = r
            return r
        except (requests.ConnectionError, requests.Timeout) as e:
            last = type(e).__name__
    _DOWN_HOSTS.add(host)
    raise FetchError(f"{url} failed after {len(waits)} attempts ({last})")


def soup_of(url: str, **kw) -> BeautifulSoup:
    r = get(url, **kw)
    r.encoding = r.apparent_encoding if not r.encoding or r.encoding.lower() == "iso-8859-1" else r.encoding
    return BeautifulSoup(r.text, "html.parser")


def fetch_image(url: str) -> Image.Image:
    return Image.open(io.BytesIO(get(url).content)).convert("RGB")


# --------------------------------------------------------------------------- PDF helpers
@dataclass
class Report:
    pdf: PdfPages
    toc: list = field(default_factory=list)
    page_no: int = 0
    generated: dt.datetime = field(default_factory=lambda: dt.datetime.now(TZ))
    label: str = "Weather report"
    jpeg_pages: list = field(default_factory=list)  # pages whose images are stored as JPEG

    def save(self, fig, section: str | None = None):
        self.page_no += 1
        if section:
            self.toc.append((section, self.page_no))
        fig.text(0.5, 0.012, f"{self.label}  ·  generated {self.generated:%a %b %d %Y %H:%M %Z}"
                              f"  ·  page {self.page_no}", ha="center", fontsize=7, color=C_MUTED)
        self.pdf.savefig(fig)
        plt.close(fig)


def header(fig, title: str, subtitle: str = ""):
    fig.text(0.06, 0.965, title, fontsize=15, weight="bold", color=C_TEXT, va="top")
    if subtitle:
        fig.text(0.06, 0.937, subtitle, fontsize=8.5, color=C_MUTED, va="top")


class Flow:
    """Lays text and images down portrait pages top to bottom, measuring each block as it
    renders and starting a new page when the next block won't fit above the footer."""
    TOP, BOTTOM, LEFT, RIGHT = 0.905, 0.05, 0.06, 0.94

    def __init__(self, rep: Report, title: str, source: str = "", section: str | None = None,
                 mono: bool = False):
        self.rep, self.title, self.source, self.section, self.mono = rep, title, source, section, mono
        self.fig, self.pages = None, 0
        self._new_page()

    def _new_page(self):
        if self.fig is not None:
            self._save()
        self.pages += 1
        self.fig = plt.figure(figsize=PAGE, dpi=72)
        first = self.pages == 1
        header(self.fig, self.title + ("" if first else " (cont.)"), self.source if first else "")
        self.y = self.TOP if first else 0.915
        # measure with the PDF renderer itself: the screen (Agg) renderer reports text about
        # 8% shorter than the PDF draws it, which let long pages run into the footer
        self.renderer = RendererPdf(PdfFile(io.BytesIO()), 72, PAGE[0] * 72, PAGE[1] * 72)

    def _save(self):
        self.rep.save(self.fig, self.section if self.pages == 1 else None)

    def _height(self, artist) -> float:
        return artist.get_window_extent(self.renderer).height / self.fig.bbox.height

    def space(self, frac: float):
        self.y -= frac

    def text(self, s: str, size: float = 7.8, weight: str = "normal", color: str = C_TEXT,
             width: int | None = None, gap: float = 0.004):
        """A paragraph (or preformatted block when mono). Splits across pages if needed."""
        width = width or (98 if self.mono else int(105 * 7.6 / size))
        lines = []
        for para in s.splitlines() or [""]:
            if self.mono:
                lines += textwrap.wrap(para, width, replace_whitespace=False,
                                       drop_whitespace=False) or [""]
            else:
                lines += textwrap.wrap(para, width) or [""]
        self.y -= gap
        while lines:
            t = self.fig.text(self.LEFT, self.y, "\n".join(lines), fontsize=size, weight=weight,
                              color=color, va="top", ha="left", linespacing=1.32,
                              family="monospace" if self.mono else "sans-serif", parse_math=False)
            h = self._height(t)
            if self.y - h >= self.BOTTOM:
                self.y -= h
                return
            t.remove()
            fit = int((self.y - self.BOTTOM) / (h / len(lines)))
            while fit >= 2 or (fit >= 1 and len(lines) == 1):
                part = self.fig.text(self.LEFT, self.y, "\n".join(lines[:fit]), fontsize=size,
                                     weight=weight, color=color, va="top", ha="left",
                                     linespacing=1.32, parse_math=False,
                                     family="monospace" if self.mono else "sans-serif")
                ph = self._height(part)
                if self.y - ph >= self.BOTTOM:  # estimate verified: it fits
                    self.y -= ph
                    lines = lines[fit:]
                    break
                part.remove()
                fit -= 1
            self._new_page()

    def heading(self, s: str):
        # keep a heading with at least a few lines of what follows
        if self.y - 0.08 < self.BOTTOM:
            self._new_page()
        self.text(s, size=9.5, weight="bold", gap=0.012)

    def image(self, img: Image.Image, max_h: float, caption: str = ""):
        aspect = img.height / img.width * PAGE[0] / PAGE[1]  # height per unit width, in fig fractions
        w = min(self.RIGHT - self.LEFT, max_h / aspect)
        h = w * aspect
        if self.y - h - 0.02 < self.BOTTOM:
            self._new_page()
        if caption:
            self.text(caption, size=7.5, color=C_MUTED, gap=0.006)
        ax = self.fig.add_axes([self.LEFT, self.y - h - 0.004, w, h])
        ax.imshow(img)
        ax.axis("off")
        self.y -= h + 0.01

    def finish(self):
        self._save()


def text_pages(rep: Report, title: str, text: str, source: str, mono: bool = False,
               section: str | None = None):
    """Flow long text over as many portrait pages as needed."""
    flow = Flow(rep, title, source, section, mono=mono)
    cleaned = re.sub(r"\n{3,}", "\n\n", text.strip("\n"))
    flow.text(cleaned, size=7.6, gap=0.0)
    flow.finish()


def image_page(rep: Report, title: str, images: list[Image.Image], source: str,
               section: str | None = None, landscape: bool = False, captions=None):
    fig = plt.figure(figsize=LAND if landscape else PAGE)
    header(fig, title, source)
    n = len(images)
    top, bottom = 0.90, 0.04
    h = (top - bottom) / n
    for i, img in enumerate(images):
        ax = fig.add_axes([0.04, top - (i + 1) * h + 0.01, 0.92, h - 0.02])
        ax.imshow(img)
        ax.axis("off")
        if captions and captions[i]:
            ax.set_title(captions[i], fontsize=8, color=C_MUTED, loc="left")
    rep.save(fig, section)


def error_page(rep: Report, title: str, err: str, section: str | None = None):
    fig = plt.figure(figsize=PAGE)
    header(fig, title, "This section couldn't be built")
    fig.text(0.06, 0.88, "\n".join(textwrap.wrap(err, 100)[:60]), fontsize=8, va="top",
             family="monospace", color=C_WARM, parse_math=False)
    rep.save(fig, section)


# --------------------------------------------------------------------------- forecast: UAC
def avalanche_section(rep: Report):
    s = soup_of(UAC_URL)
    main = s.find("main") or s.body
    text = main.get_text("\n", strip=True)

    start = text.find("Forecast for the")
    end = text.find("General Announcements")
    body = text[start:end if end > 0 else None] if start >= 0 else text
    # drop sponsor blurb
    body = re.sub(r"\nSponsor\n.*?(?=\nAvalanche Problem)", "\n", body, flags=re.S)
    # The UAC site serves U+FFFD in place of some punctuation: after a digit it is a
    # foot mark, elsewhere usually an em dash.
    body = re.sub("(?<=\\d)\ufffd", "'", body).replace("\ufffd", " – ")

    # page text is one token per line; rejoin into ("h", heading) / ("p", paragraph) items
    headings = {"Special Announcements", "Weather and Snow", "Recent Avalanches",
                "Additional Information", "Description"}
    skip_headings = {"Type", "Location", "Likelihood", "Size"}
    items, buf = [], []

    def flush():
        if buf:
            items.append(("p", re.sub(r"\s+([.,;:!?])", r"\1", " ".join(buf))))
            buf.clear()

    for ln in body.split("\n"):
        if ln in headings or ln in skip_headings or ln.startswith("Avalanche Problem #"):
            flush()
            if ln not in skip_headings:
                items.append(("h", ln))
        elif ln in {"Low", "Moderate", "Considerable", "High", "Extreme",
                    "Learn how to read the forecast", "here"}:
            continue
        else:
            buf.append(ln)
            if re.search(r"[.!?:]$", ln) and len(" ".join(buf)) > 60:
                flush()
    flush()

    # images: overall danger rose first, then one location rose per avalanche problem
    imgs = []
    for img in main.find_all("img"):
        src = img.get("src") or ""
        if "/files/forecast/" in src:
            try:
                imgs.append(fetch_image(requests.compat.urljoin(UAC_URL, src)))
            except Exception:
                imgs.append(None)
    rose, problem_imgs = (imgs[0] if imgs else None), imgs[1:]

    flow = Flow(rep, "Avalanche Forecast — Salt Lake Mountains",
                f"Utah Avalanche Center  ·  {UAC_URL}", section="Avalanche forecast (UAC)")
    if rose is not None:
        flow.image(rose, max_h=0.24, caption="Overall danger rose")
    problem, awaiting_type = 0, False
    for kind, txt in items:
        if kind == "h" and txt.startswith("Avalanche Problem #"):
            problem += 1
            flow.heading(f"Avalanche Problem #{problem}")
            awaiting_type = True
        elif kind == "h":
            flow.text(txt, size=8.2, weight="bold", gap=0.008) if txt == "Description" \
                else flow.heading(txt)
        elif awaiting_type:
            # the line right after "Avalanche Problem #N" is its type, e.g. "Persistent Weak
            # Layer": show it, then that problem's location rose, then the description
            flow.text(txt, size=9, weight="bold", color=C_WARM, gap=0.002)
            img = problem_imgs[problem - 1] if problem - 1 < len(problem_imgs) else None
            if img is not None:
                flow.image(img, max_h=0.16)
            awaiting_type = False
        else:
            flow.text(txt)
    flow.finish()


# --------------------------------------------------------------------------- avalanches past 7 days
UAC_EXPLORER = "https://utahavalanchecenter.org/observations-explorer"
UAC_AVY_API = "https://utahavalanchecenter.org/api/v2/avalanches"
AVY_REGION = "Salt Lake"

AVY_TYPES = ["Dry Loose", "Soft Slab", "Hard Slab", "Wet Loose", "Wet Slab", "Cornice Fall",
             "Glide", "Roof Avalanche"]
AVY_PROBLEMS = ["New Snow (NS)", "Persistent Weak Layer (PWL)", "Wind Drifted Snow", "Cornice",
                "Glide", "Normal Caution"]
AVY_LAYERS = ["New Snow (NS)", "Density Change", "Old Snow Interface", "Facets", "Depth Hoar",
              "Surface Hoar", "Graupel", "Wet Grains", "Ground Interface"]
AVY_TRIGGERS = ["Unknown", "Natural", "Skier", "Snowboarder", "Snowmobile", "Snow Bike",
                "Snow Shoe", "Explosive", "Hiker", "Snow Cat", "Vehicle", "Other"]
ASPECT_DEG = {"North": 0, "Northeast": 45, "East": 90, "Southeast": 135, "South": 180,
              "Southwest": 225, "West": 270, "Northwest": 315}
DEPTH_CMAP = LinearSegmentedColormap.from_list("depth", ["#86b6ef", "#3987e5", "#1c5cab", "#0d366b"])
DEPTH_NORM = Normalize(vmin=0, vmax=36, clip=True)  # crown depth, inches; 36"+ = darkest


def fetch_avalanches(days: int = 7, region: str = AVY_REGION):
    """Avalanches reported to the UAC in `region` over the past `days` days: the same data
    the observations explorer shows (and exports as CSV). Avalanches carry numeric location
    IDs, so the explorer page's region list maps "Salt Lake" to all the IDs inside it."""
    html = get(UAC_EXPLORER).text
    i = html.index('"regions":[') + len('"regions":')
    regions, _ = json.JSONDecoder().raw_decode(html, i)
    tids = set(next(g for g in regions if g["name"] == region and g["depth"] == 0)["tids"])
    end = dt.datetime.now(TZ).date()
    start = end - dt.timedelta(days=days)
    allav = get(UAC_AVY_API, params={"start_date": start.isoformat(),
                                     "end_date": end.isoformat()}).json()
    return [a for a in allav if set(a.get("region") or []) & tids], start, end


def _avy_label(value: str, options: list[str]) -> str:
    """Map a UAC value onto one of the listed labels, e.g. "Persistent Weak Layer" ->
    "Persistent Weak Layer (PWL)", "New Snow/Old Snow Interface" -> "Old Snow Interface"."""
    v = value.lower()
    for o in options:
        if v in (o.lower(), re.sub(r"\s*\(.*\)", "", o).lower()):
            return o
    for o in options:
        base = re.sub(r"\s*\(.*\)", "", o).lower()
        if base != "new snow" and base in v:
            return o
    if "new snow" in v:
        return next(o for o in options if o.startswith("New Snow"))
    return "Other" if "Other" in options else f"Other: {value}"


def _avy_tally(values, options):
    counts, unreported = {}, 0
    for v in values:
        vs = [x for x in (v if isinstance(v, list) else [v]) if x]
        if not vs:
            unreported += 1
        for x in vs:
            k = _avy_label(x, options)
            counts[k] = counts.get(k, 0) + 1
    extra = [k for k in counts if k not in options]
    return [(o, counts.get(o, 0)) for o in options + extra], unreported


# Problem colors for the per-avalanche plot. Fixed per problem (not by this week's
# ranking) so a color always means the same thing. These six were chosen so every pair
# stays distinct for normal vision (OKLab Delta E >= 15.6); under color blindness some
# pairs get close (worst ~7), so each problem also has its own marker shape. No seventh
# color clears that bar, so Normal Caution and any problem name not listed here share
# dark gray and are told apart by shape.
PROBLEM_STYLE = {
    "Persistent Weak Layer": ("#2a78d6", "o"),   # blue circle
    "Wind Drifted Snow": ("#e34948", "s"),       # red square
    "New Snow": ("#1baf7a", "^"),                # aqua triangle
    "Cornice": ("#eda100", "p"),                 # yellow pentagon
    "Glide": ("#008300", "v"),                   # green down-triangle
    "Normal Caution": ("#555555", "D"),          # dark gray diamond
    "Other problem": ("#555555", "X"),           # dark gray X
    "No problem reported": ("#8f8f8f", "o"),     # drawn as an unfilled ring
}
E_TOP, E_BOTTOM = 13000, 4000


def _aspect_axes(fig, rect, title):
    """Polar aspect/elevation axes: N at top, clockwise, 13,000 ft at the centre."""
    ax = fig.add_axes(rect, projection="polar")
    ax.set_theta_zero_location("N")
    ax.set_theta_direction(-1)
    ax.set_ylim(0, E_TOP - E_BOTTOM)
    ring_elevs = list(range(12000, E_BOTTOM - 1, -1000))
    ax.set_yticks([E_TOP - e for e in ring_elevs])
    ax.set_yticklabels([f"{e // 1000}k" if e % 2000 == 0 else "" for e in ring_elevs],
                       fontsize=6, color=C_MUTED)
    ax.set_rlabel_position(202.5)
    ax.set_xticks(np.deg2rad(list(ASPECT_DEG.values())),
                  ["N", "NE", "E", "SE", "S", "SW", "W", "NW"], fontsize=8.5)
    ax.tick_params(axis="x", pad=-1)
    ax.grid(color="#cfcfcf", lw=0.7)
    for e in (8000, 10000, 12000):  # emphasise every 2,000 ft
        ax.plot(np.linspace(0, 2 * np.pi, 200), [E_TOP - e] * 200, color="#a8a8a8", lw=1.1, zorder=1)
    ax.spines["polar"].set_color("#8c8c8c")
    ax.set_title(title, fontsize=10, weight="bold", pad=12)
    return ax


def _problem_of(a) -> str:
    probs = [p for p in (a.get("avalancheProblem") or []) if p]
    if not probs:
        return "No problem reported"
    first = probs[0]  # an avalanche listing several problems is shown by the first
    for name in PROBLEM_STYLE:  # tolerate small wording differences, e.g. "Cornice Fall"
        if name.lower() in first.lower() or first.lower() in name.lower():
            return name
    return "Other problem"


def avalanche_activity_section(rep: Report, days: int = 7, title: str | None = None,
                               section: str | None = None):
    """Avalanche page for the past `days` days (title/section override the wording, e.g.
    for the season report)."""
    av, start, end = fetch_avalanches(days)
    n = len(av)
    fig = plt.figure(figsize=LAND)
    header(fig, f"{title or f'Avalanches Past {days} Days'} — {AVY_REGION}",
           f"{n} avalanche{'s' if n != 1 else ''} reported to the Utah Avalanche Center, "
           f"{start:%b %d} – {end:%b %d %Y}  ·  {UAC_EXPLORER}")

    placed = [a for a in av if a.get("aspect") in ASPECT_DEG and a.get("elevation")
              and E_BOTTOM <= a["elevation"] <= E_TOP]
    unplotted = n - len(placed)

    # ---- plot 1: one dot per aspect x 1,000-ft band, area = count, color = mean depth
    ax = _aspect_axes(fig, [0.035, 0.47, 0.29, 0.375], "Avalanches by Aspect and Elevation")
    area, c_unknown = 60, "#c4c4c4"
    groups = {}
    for a in placed:
        band = min(int(a["elevation"] // 1000) * 1000, E_TOP - 1000)
        try:
            depth = float(a.get("depthKey") or 0)
        except ValueError:
            depth = 0
        g = groups.setdefault((a["aspect"], band), {"n": 0, "depths": []})
        g["n"] += 1
        if depth > 0:
            g["depths"].append(depth)
    for (asp, band), g in sorted(groups.items(), key=lambda kv: -kv[1]["n"]):
        r = E_TOP - (band + 500)
        color = DEPTH_CMAP(DEPTH_NORM(np.mean(g["depths"]))) if g["depths"] else c_unknown
        ax.scatter(np.deg2rad(ASPECT_DEG[asp]), r, s=area * g["n"], color=color, alpha=0.9,
                   edgecolor="white", lw=1.0, zorder=3)
        if g["n"] > 1:
            ax.text(np.deg2rad(ASPECT_DEG[asp]), r, str(g["n"]), ha="center", va="center",
                    fontsize=6.5, weight="bold", color="white" if g["depths"] else C_TEXT, zorder=4)
    # keys to the right of plot 1: dot size = count, color = average crown depth
    kx = 0.345
    fig.text(kx, 0.79, "Avalanches per dot", fontsize=7, weight="bold", color=C_TEXT)
    for i, k in enumerate((1, 2, 4)):
        y = 0.755 - i * 0.04
        fig.add_artist(plt.Line2D([kx + 0.012], [y], marker="o", ls="", markersize=np.sqrt(area * k),
                                  color="#9a9a9a", markeredgecolor="white", transform=fig.transFigure))
        fig.text(kx + 0.035, y, str(k), va="center", fontsize=7, color=C_TEXT)
    fig.text(kx, 0.62, "Avg crown depth", fontsize=7, weight="bold", color=C_TEXT)
    cax = fig.add_axes([kx + 0.004, 0.5, 0.012, 0.105])
    cb = fig.colorbar(plt.cm.ScalarMappable(norm=DEPTH_NORM, cmap=DEPTH_CMAP), cax=cax)
    cb.set_ticks([0, 12, 24, 36], labels=['0"', '12"', '24"', '36"+'])
    cb.ax.tick_params(labelsize=6, length=2, pad=1)
    cb.outline.set_linewidth(0.4)
    fig.add_artist(plt.Line2D([kx + 0.01], [0.475], marker="o", ls="", markersize=5, color=c_unknown,
                              transform=fig.transFigure))
    fig.text(kx + 0.022, 0.475, "unknown", va="center", fontsize=6.5, color=C_MUTED)

    # ---- plot 2: every avalanche as its own dot, colored/shaped by its problem
    bx = _aspect_axes(fig, [0.5, 0.47, 0.29, 0.375], "Each Avalanche by Problem")
    counts = {}
    slots = {}  # nudge avalanches at the same aspect and similar elevation apart

    def days_ago(a) -> int:
        try:
            d = dt.datetime.strptime(str(a.get("date")), "%Y%m%d").date()
        except ValueError:
            return days
        return max(0, min(days, (end - d).days))

    def age_alpha(age: int) -> float:  # reported today 1.0 ... `days` ago 0.2
        return 1.0 - 0.8 * age / days

    # oldest first, so each newer avalanche is drawn on top of older ones
    for rank, a in enumerate(sorted(placed, key=lambda a: (-days_ago(a), a["elevation"]))):
        prob = _problem_of(a)
        counts[prob] = counts.get(prob, 0) + 1
        key = (a["aspect"], round(a["elevation"] / 250))
        k = slots.get(key, 0)
        slots[key] = k + 1
        offset = (k + 1) // 2 * 7 * (1 if k % 2 else -1)  # 0, +7, -7, +14, ... degrees
        color, marker = PROBLEM_STYLE[prob]
        hollow = prob == "No problem reported"
        bx.scatter(np.deg2rad(ASPECT_DEG[a["aspect"]] + offset), E_TOP - a["elevation"], s=80,
                   marker=marker, facecolor="none" if hollow else color,
                   edgecolor=color if hollow else "white", lw=1.5 if hollow else 0.9,
                   alpha=age_alpha(days_ago(a)), zorder=3 + rank)
    handles = [plt.Line2D([], [], ls="", marker=PROBLEM_STYLE[p][1], markersize=7,
                          markerfacecolor="none" if p == "No problem reported" else PROBLEM_STYLE[p][0],
                          markeredgecolor=PROBLEM_STYLE[p][0] if p == "No problem reported" else "white",
                          label=f"{p} ({counts.get(p, 0)})")
               for p in PROBLEM_STYLE]
    fig.legend(handles=handles, loc="upper left", bbox_to_anchor=(0.805, 0.82), fontsize=7,
               frameon=False, title="Avalanche problem", title_fontsize=7.5, alignment="left",
               labelspacing=0.75, handletextpad=0.5)
    fig.text(0.81, 0.535, "Other problem = any problem not\nlisted above. An avalanche listing\n"
                          "several problems is shown by\nthe first one. Newest on top.",
             fontsize=6.3, color=C_MUTED, va="top")
    # age key: markers fade from today (opaque) to `days` ago
    fig.text(0.81, 0.47, "Reported (older = fainter):", fontsize=6.5, weight="bold",
             color=C_TEXT, va="center")
    for i, age in enumerate((0, 2, 4, days) if days <= 14 else (0, days // 3, 2 * days // 3, days)):
        x = 0.817 + i * 0.04
        fig.add_artist(plt.Line2D([x], [0.445], marker="o", ls="", markersize=6.5,
                                  color=PROBLEM_STYLE["Persistent Weak Layer"][0],
                                  markeredgecolor="white", alpha=age_alpha(age),
                                  transform=fig.transFigure))
        fig.text(x + 0.008, 0.445, "today" if age == 0 else f"{age}d", fontsize=6,
                 color=C_TEXT, va="center")

    if not av:
        for a_ in (ax, bx):
            a_.text(0, 0, "No avalanches reported", ha="center", va="center", fontsize=9, color=C_MUTED)
    note = "Rings: elevation, 13,000 ft at the centre to 4,000 ft at the edge"
    if unplotted:
        note += f"  ·  {unplotted} without aspect/elevation not shown"
    fig.text(0.42, 0.405, note, ha="center", fontsize=7, color=C_MUTED)

    # ---- four bar charts in a row along the bottom
    charts = [
        ("Avalanches by Type", _avy_tally([a.get("avalancheType") for a in av], AVY_TYPES)),
        ("Avalanches by Problem", _avy_tally([a.get("avalancheProblem") for a in av], AVY_PROBLEMS)),
        ("Avalanches by Weak Layer", _avy_tally([a.get("weakLayer") for a in av], AVY_LAYERS)),
        ("Avalanches by Trigger", _avy_tally([a.get("trigger") for a in av], AVY_TRIGGERS)),
    ]
    for (title, (rows, unreported)), x0 in zip(charts, (0.13, 0.375, 0.62, 0.865)):
        y0, h = 0.07, 0.27
        cx = fig.add_axes([x0, y0, 0.1, h])
        cx.set_axisbelow(True)
        labels = [r[0] for r in rows][::-1]
        vals = [r[1] for r in rows][::-1]
        top = max(vals + [1])
        cx.barh(labels, vals, color=C_COOL, height=0.65)
        for yi, v in enumerate(vals):
            if v:
                cx.text(v + top * 0.04, yi, str(v), va="center", fontsize=6, color=C_TEXT)
        cx.set_xlim(0, top * 1.25)
        cx.tick_params(axis="y", labelsize=6, length=0)
        cx.tick_params(axis="x", labelsize=5.5)
        cx.xaxis.get_major_locator().set_params(integer=True)
        cx.grid(axis="y", visible=False)
        fig.text(x0 - 0.115, y0 + h + 0.025, title, fontsize=8.8, weight="bold", color=C_TEXT)
        if unreported:
            cx.text(1.0, -0.12, f"{unreported} of {n} not reported", transform=cx.transAxes,
                    ha="right", fontsize=6, color=C_MUTED)
    rep.save(fig, section or f"Avalanches past {days} days (UAC)")


HEAT_PROBLEMS = ["New Snow", "Wind Drifted Snow", "Persistent Weak Layer", "Deep Persistent Slab",
                 "Wet Snow", "Cornice", "Glide", "Normal Caution"]
HEAT_ASPECTS = ["North", "Northeast", "East", "Southeast", "South", "Southwest", "West", "Northwest"]
HEAT_BANDS = [(12000, 99999, "12k+"), (11000, 12000, "11–12k"), (10000, 11000, "10–11k"),
              (9000, 10000, "9–10k"), (8000, 9000, "8–9k"), (7000, 8000, "7–8k"), (0, 7000, "<7k")]
HEAT_CMAP = LinearSegmentedColormap.from_list(
    "avy_heat", ["#cde2fb", "#86b6ef", "#3987e5", "#1c5cab", "#0d366b"])
HEAT_CMAP.set_bad("white")  # weeks with none stay white


def avalanche_heatmap_section(rep: Report, start: dt.date):
    """Weekly avalanche activity since `start`: total per week, then heatmaps by problem
    (each problem's share of the week's avalanches, count in the cell), by aspect and by
    1,000-ft elevation band (counts). Weeks are 7-day bins from `start`. Each avalanche
    counts once per panel (by its first-listed problem)."""
    end = dt.datetime.now(TZ).date()
    av, _, end = fetch_avalanches((end - start).days)
    n_weeks = (end - start).days // 7 + 1
    week_starts = [start + dt.timedelta(days=7 * i) for i in range(n_weeks)]

    def week_of(a):
        d = dt.datetime.strptime(str(a["date"]), "%Y%m%d").date()
        return min(max((d - start).days // 7, 0), n_weeks - 1)

    def problem_of(a):
        probs = [p for p in (a.get("avalancheProblem") or []) if p]
        if not probs:
            return "No problem reported"
        for name in HEAT_PROBLEMS:
            if name.lower() in probs[0].lower() or probs[0].lower() in name.lower():
                return name
        return probs[0]  # a problem name not listed above gets its own row

    def band_of(a):
        el = a.get("elevation")
        return next((lbl for lo, hi, lbl in HEAT_BANDS if lo <= el < hi), None) if el else None

    def grid(rows, key):
        g = pd.DataFrame(0, index=rows, columns=range(n_weeks))
        for a in av:
            k = key(a)
            if k is not None:
                if k not in g.index:
                    g.loc[k] = 0
                g.loc[k, week_of(a)] += 1
        return g

    extra = sorted({problem_of(a) for a in av} - set(HEAT_PROBLEMS) - {"No problem reported"})
    prob = grid(HEAT_PROBLEMS + extra + ["No problem reported"], problem_of)
    asp = grid(HEAT_ASPECTS, lambda a: a.get("aspect") if a.get("aspect") in HEAT_ASPECTS else None)
    asp.index = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
    elev = grid([b[2] for b in HEAT_BANDS], band_of)
    totals = pd.Series(0, index=range(n_weeks))
    for a in av:
        totals[week_of(a)] += 1
    shares = prob.div(totals.replace(0, np.nan), axis=1) * 100
    count_max = max(asp.to_numpy().max(), elev.to_numpy().max(), 1)

    def heat(ax, values, counts, title, vmax):
        data = values.to_numpy(float)
        im = ax.imshow(np.where(counts.to_numpy() > 0, data, np.nan), aspect="auto", cmap=HEAT_CMAP,
                       vmin=0, vmax=vmax, interpolation="nearest")
        for i in range(counts.shape[0]):
            for j in range(counts.shape[1]):
                if counts.iat[i, j]:
                    ax.text(j, i, str(counts.iat[i, j]), ha="center", va="center", fontsize=6.5,
                            color="white" if data[i, j] > vmax * 0.55 else C_TEXT)
        ax.set_yticks(range(len(values.index)), values.index, fontsize=7)
        ax.set_xticks(np.arange(-0.5, n_weeks, 1), minor=True)
        ax.set_yticks(np.arange(-0.5, len(values.index), 1), minor=True)
        ax.grid(which="minor", color="#e3e3e3", lw=0.6)
        ax.grid(which="major", visible=False)
        ax.tick_params(which="minor", length=0)
        ax.set_title(title, loc="left", fontsize=9.5, weight="bold")
        for sp in ax.spines.values():
            sp.set_visible(False)
        return im

    fig = plt.figure(figsize=PAGE)
    header(fig, f"Avalanche Activity by Week — {AVY_REGION}",
           f"{len(av)} avalanches reported to the UAC, {start:%b %d} – {end:%b %d %Y}, in 7-day bins "
           f"from {start:%b %d}")
    gs = fig.add_gridspec(4, 2, width_ratios=[40, 1], height_ratios=[1.3, len(prob), 8, len(HEAT_BANDS)],
                          hspace=0.32, wspace=0.03, left=0.2, right=0.9, top=0.89, bottom=0.07)
    ax0 = fig.add_subplot(gs[0, 0])
    ax1 = fig.add_subplot(gs[1, 0], sharex=ax0)
    ax2 = fig.add_subplot(gs[2, 0], sharex=ax0)
    ax3 = fig.add_subplot(gs[3, 0], sharex=ax0)

    ax0.bar(range(n_weeks), totals, color="#3987e5", width=0.75)
    for j, v in totals.items():
        ax0.text(j, v + max(totals.max(), 1) * 0.05, str(v), ha="center", va="bottom", fontsize=7)
    ax0.set_ylim(0, max(totals.max(), 1) * 1.35)
    ax0.set_yticks([])
    ax0.set_title("Avalanches per week", loc="left", fontsize=9.5, weight="bold")
    for sp in ("left", "top", "right"):
        ax0.spines[sp].set_visible(False)
    ax0.grid(False)

    im1 = heat(ax1, shares, prob, "By problem — share of the week's avalanches (count in cell)", 100)
    im2 = heat(ax2, asp, asp, "By aspect — avalanches", count_max)
    heat(ax3, elev, elev, "By elevation band — avalanches", count_max)

    labels = []
    for ws in week_starts:
        we = min(ws + dt.timedelta(days=6), end)
        labels.append(f"{ws:%b %d}\n–{we:%b %d}" + ("\n(so far)" if we < ws + dt.timedelta(days=6) else ""))
    # with many weeks, label every other one so the dates stay readable
    step = 1 if n_weeks <= 12 else 2
    ax3.set_xticks(range(0, n_weeks, step), labels[::step], fontsize=6.8 if n_weeks <= 12 else 6)
    for a in (ax0, ax1, ax2):
        plt.setp(a.get_xticklabels(), visible=False)
        a.tick_params(axis="x", length=0)

    for spec, im, lbl in ((gs[1, 1], im1, "% of week"), (gs[2:, 1], im2, "avalanches")):
        cb = fig.colorbar(im, cax=fig.add_subplot(spec))
        cb.set_label(lbl, fontsize=7)
        cb.ax.tick_params(labelsize=6.5)
        cb.outline.set_linewidth(0.4)
    fig.text(0.2, 0.025, "Each avalanche counts once per panel: by its first-listed problem, its aspect "
             "and its elevation. White = none that week.", fontsize=7, color=C_MUTED)
    rep.save(fig, "Avalanche activity by week (UAC)")


# --------------------------------------------------------------------------- forecast: AFD
def afd_section(rep: Report):
    s = soup_of(AFD_URL)
    pre = s.find("pre", class_="glossaryProduct") or s.find("pre")
    text = pre.get_text().strip("\n")
    text_pages(rep, "NWS Area Forecast Discussion — Salt Lake City", text, AFD_URL, mono=True,
               section="NWS forecast discussion (AFD)")


# --------------------------------------------------------------------------- forecast: NWS point
def parse_digital(soup: BeautifulSoup) -> pd.DataFrame:
    """Parse the NWS 'digital' tabular forecast into an hourly DataFrame."""
    rows_out: dict[str, list] = {}
    for table in soup.find_all("table"):
        trs = table.find_all("tr")
        if len(trs) < 15 or "Hour" not in table.get_text():
            continue
        block: dict[str, list] = {}
        for tr in trs:
            cells = [c.get_text(strip=True) for c in tr.find_all("td")]
            if len(cells) < 2:
                if block:
                    for k, v in block.items():
                        rows_out.setdefault(k, []).extend(v)
                    block = {}
                continue
            label = cells[0].replace("°", "").replace("�", "")
            label = re.sub(r"\s+", " ", label)
            block[label] = cells[1:]
        if block:
            for k, v in block.items():
                rows_out.setdefault(k, []).extend(v)
    if not rows_out:
        raise RuntimeError("Couldn't find the tabular forecast on the NWS page")
    n = min(len(v) for v in rows_out.values())
    df = pd.DataFrame({k: v[:n] for k, v in rows_out.items()})

    # build timestamps: date row carries forward
    now = dt.datetime.now(TZ)
    times, cur_date = [], None
    for d, h in zip(df["Date"], df[[c for c in df.columns if c.startswith("Hour")][0]]):
        if d:
            m, day = map(int, d.split("/"))
            yr = now.year + (1 if m < now.month - 6 else 0)
            cur_date = dt.date(yr, m, day)
        if cur_date is None:
            cur_date = now.date()
        times.append(dt.datetime.combine(cur_date, dt.time(int(h)), TZ))
    df.index = pd.DatetimeIndex(times)

    def num(col_start):
        cols = [c for c in df.columns if c.startswith(col_start)]
        return pd.to_numeric(df[cols[0]], errors="coerce") if cols else pd.Series(np.nan, index=df.index)

    out = pd.DataFrame({
        "temp": num("Temperature"), "dewpt": num("Dewpoint"), "chill": num("Wind Chill"),
        "wind": num("Surface Wind"), "gust": num("Gust"), "sky": num("Sky Cover"),
        "pop": num("Precipitation Potential"), "rh": num("Relative Humidity"),
    }, index=df.index)
    out["wdir"] = df.get("Wind Dir")
    for col in ["Rain", "Snow", "Thunder", "Freezing Rain", "Sleet"]:
        if col in df:
            out[col.lower().replace(" ", "_")] = df[col].replace("--", "")
    return out[~out.index.duplicated()].sort_index()


def _is_digital_table(r: requests.Response) -> bool:
    """True for a real tabular-forecast page (not e.g. an NWS "Runtime Error" page)."""
    return "Hour" in r.text and "Temperature" in r.text


def fetch_point_forecast_table(pt: Point) -> tuple[pd.DataFrame, int | None]:
    """All 7 days of the NWS tabular forecast for a point (the page shows 48 h at a
    time), plus the NWS grid-cell elevation printed on the page. Raises unless every
    48-hour page loads, so a partly failed table falls back to the NWS API."""
    frames, grid_elev = [], None
    for ah in (0, 48, 96, 144):
        r = get(pt.url + f"&AheadHour={ah}", validate=_is_digital_table)
        r.encoding = r.apparent_encoding if (r.encoding or "").lower() in ("", "iso-8859-1") else r.encoding
        soup = BeautifulSoup(r.text, "html.parser")
        if grid_elev is None:
            m = re.search(r"Elev\.?\s*([\d,]+)\s*ft", soup.get_text(" "))
            grid_elev = int(m.group(1).replace(",", "")) if m else None
        frames.append(parse_digital(soup))
    fc = pd.concat(frames)
    return fc[~fc.index.duplicated()].sort_index(), grid_elev


# NWS API weather "coverage" -> the abbreviations the tabular forecast uses
_COVERAGE = {"slight_chance": "SChc", "chance": "Chc", "likely": "Lkly", "definite": "Def",
             "occasional": "Ocnl", "isolated": "Iso", "scattered": "Sct", "numerous": "Num",
             "areas": "Areas", "patchy": "Patchy", "widespread": "Wide", "frequent": "Frq",
             "periods": "Pds", "brief": "Brf", "intermittent": "Inter"}
_WEATHER_COL = {"snow": "snow", "snow_showers": "snow", "blowing_snow": "snow",
                "rain": "rain", "rain_showers": "rain", "drizzle": "rain",
                "thunderstorms": "thunder", "freezing_rain": "freezing_rain",
                "freezing_drizzle": "freezing_rain", "sleet": "sleet", "ice_pellets": "sleet"}
_COMPASS16 = "N NNE NE ENE E ESE SE SSE S SSW SW WSW W WNW NW NNW".split()


def _iso_hours(duration: str) -> int:
    """ISO 8601 duration like PT3H, P2D or P4DT12H -> whole hours."""
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?", duration)
    if not m:
        return 1
    d, h, mins = (int(x) if x else 0 for x in m.groups())
    return max(1, d * 24 + h + (1 if mins else 0))


def _expand(layer: dict, hours: pd.DatetimeIndex) -> pd.Series:
    """Spread an NWS API grid layer ("from T for N hours: value") over hourly times."""
    out = pd.Series(np.nan, index=hours, dtype=object)
    for v in (layer or {}).get("values", []):
        start, dur = v["validTime"].split("/")
        t0 = pd.Timestamp(start).tz_convert(TZ)
        t1 = t0 + pd.Timedelta(hours=_iso_hours(dur))
        for t in hours[(hours >= t0) & (hours < t1)]:
            out.at[t] = v["value"]  # one cell at a time: values can be lists (weather)
    return out


def fetch_point_forecast_api(pt: Point) -> tuple[pd.DataFrame, int | None]:
    """The same NWS forecast for a point from the NWS API (api.weather.gov), shaped like
    the tabular forecast so the charts and daily summary don't change. The API runs on
    separate servers from forecast.weather.gov, so it's a useful fallback. Values match
    the table; the one visible difference is that the API always reports a gust, while
    the table only shows notable ones."""
    meta = get(f"{NWS_API}/points/{pt.lat},{pt.lon}", headers=NWS_API_HEADERS).json()
    grid = get(meta["properties"]["forecastGridData"], headers=NWS_API_HEADERS).json()["properties"]

    now = pd.Timestamp.now(tz=TZ).floor("h")
    hours = pd.date_range(now, now + pd.Timedelta(days=7) - pd.Timedelta(hours=1), freq="h")

    def num(name):
        return pd.to_numeric(_expand(grid.get(name), hours), errors="coerce")

    def f_from_c(s):
        return (s * 9 / 5 + 32).round()

    def mph(s):
        return (s / 1.609344).round()

    wdir = num("windDirection")
    fc = pd.DataFrame({
        "temp": f_from_c(num("temperature")), "dewpt": f_from_c(num("dewpoint")),
        "chill": f_from_c(num("windChill")), "wind": mph(num("windSpeed")),
        "gust": mph(num("windGust")), "sky": num("skyCover").round(),
        "pop": num("probabilityOfPrecipitation").round(), "rh": num("relativeHumidity").round(),
        "wdir": [(_COMPASS16[int((d % 360) / 22.5 + 0.5) % 16] if np.isfinite(d) else "")
                 for d in wdir],
    }, index=hours)
    # precipitation types, e.g. snow "SChc", in the tabular forecast's columns
    for col in set(_WEATHER_COL.values()):
        fc[col] = ""
    for t, conds in _expand(grid.get("weather"), hours).items():
        for c in conds if isinstance(conds, list) else []:
            col = _WEATHER_COL.get(c.get("weather") or "")
            if col and c.get("coverage"):
                fc.at[t, col] = _COVERAGE.get(c["coverage"], c["coverage"].title())
    fc = fc.dropna(subset=["temp"])
    if fc.empty:
        raise RuntimeError(f"NWS API returned no forecast values for {pt.label}")
    elev = (grid.get("elevation") or {}).get("value")
    return fc, (round(elev * 3.28084) if elev is not None else None)


def fetch_point_forecast(pt: Point) -> tuple[pd.DataFrame, int | None, str]:
    """The tabular forecast page first (after retries); the NWS API if it still fails.
    Returns (forecast, NWS grid elevation in ft, source)."""
    try:
        fc, elev = fetch_point_forecast_table(pt)
        return fc, elev, "forecast.weather.gov"
    except Exception as e:
        print(f"  forecast table failed for {pt.label} ({e}); trying the NWS API", file=sys.stderr)
    fc, elev = fetch_point_forecast_api(pt)
    return fc, elev, "NWS API"


# Forecast archive, kept to compare forecasts with what the stations saw. The 7:30 AM run
# saves the forecast for 8 AM-8 PM and the 7:30 PM run for 8 PM-8 AM, 13 hours each, so
# together they make one continuous hourly record. Where two slots share an hour (8 AM,
# 8 PM) the newer forecast replaces the older one. Each slot is saved once per point: by
# the first run in its window (the scheduled run, or its retry).
FC_ARCHIVE = os.path.join(CACHE_DIR, "forecast_archive.csv")
FC_SLOTS = [  # (name, runs from, runs until, first forecast hour) in Mountain time
    ("AM", dt.time(7, 30), dt.time(12, 0), dt.time(8, 0)),
    ("PM", dt.time(19, 30), dt.time(23, 59, 59), dt.time(20, 0)),
]
FC_SLOT_HOURS = 13
FC_KEEP_DAYS = 400
FC_COLS = ["temp", "dewpt", "chill", "wind", "gust", "wdir", "sky", "pop", "rh",
           "rain", "snow", "thunder", "freezing_rain", "sleet"]


def _fc_slot(issued: dt.datetime):
    """(slot, slot id) for a run at `issued`, or None outside the slot windows."""
    slot = next((s for s in FC_SLOTS if s[1] <= issued.time() <= s[2]), None)
    return (slot, f"{issued:%Y-%m-%d} {slot[0]}") if slot else None


def _fc_archive() -> pd.DataFrame:
    return pd.read_csv(FC_ARCHIVE, dtype=str) if os.path.exists(FC_ARCHIVE) else pd.DataFrame()


def _fc_saved(old: pd.DataFrame, site_key: str, label: str, slot_id: str) -> bool:
    return not old.empty and ((old["site"] == site_key) & (old["point"] == label)
                              & (old["slot"] == slot_id)).any()


def save_forecast_slot(site_key: str, pt: Point, fc: pd.DataFrame, source: str,
                       issued: dt.datetime, stid: str = ""):
    """Save this run's forecast for `pt` to data/forecast_archive.csv if the run falls in
    a slot window (see FC_SLOTS) and the slot isn't saved yet. One row per forecast hour;
    times are Mountain local with UTC offset. `stid` marks a station's own grid cell."""
    found = _fc_slot(issued)
    if found is None:
        return
    (name, _, _, first_hour), slot_id = found
    old = _fc_archive()
    if _fc_saved(old, site_key, pt.label, slot_id):
        return  # this slot is already saved
    mine = ((old["site"] == site_key) & (old["point"] == pt.label)) if not old.empty else None
    start = pd.Timestamp(dt.datetime.combine(issued.date(), first_hour, TZ))
    hours = pd.date_range(start, periods=FC_SLOT_HOURS, freq="h")
    got = fc.reindex(columns=FC_COLS)
    got = got[got.index.isin(hours)]  # hours already past when a late retry ran are absent
    if got.empty:
        return
    new = got.copy()
    new.insert(0, "lead_h", [int((t - pd.Timestamp(issued).floor("h")) / pd.Timedelta(hours=1))
                             for t in new.index])
    new.insert(0, "valid", [t.isoformat() for t in new.index])
    for k, v in reversed([("slot", slot_id), ("issued", issued.isoformat(timespec="minutes")),
                          ("site", site_key), ("point", pt.label), ("stid", stid),
                          ("lat", pt.lat), ("lon", pt.lon), ("elev_ft", pt.elev),
                          ("source", source)]):
        new.insert(0, k, v)
    new = new.reset_index(drop=True).astype(str).replace("nan", "")
    if mine is not None:  # the newer forecast wins for hours both slots cover
        old = old[~(mine & old["valid"].isin(new["valid"]))]
    out = pd.concat([old, new], ignore_index=True)
    out["_t"] = pd.to_datetime(out["valid"], utc=True)
    cutoff = pd.Timestamp(issued).tz_convert("UTC") - pd.Timedelta(days=FC_KEEP_DAYS)
    out = out[out["_t"] >= cutoff].sort_values(["site", "point", "_t"]).drop(columns="_t")
    os.makedirs(CACHE_DIR, exist_ok=True)
    out.to_csv(FC_ARCHIVE, index=False)
    print(f"  saved {len(new)} forecast hours for {pt.label} ({slot_id}) to {FC_ARCHIVE}",
          flush=True)


def archive_station_forecasts(site: Site, overrides: dict[str, str], issued: dt.datetime):
    """For sites with archive_station_forecasts: save the NWS forecast for each station's
    own grid cell to the forecast archive. Runs only in a slot window, fetches only
    stations whose slot isn't saved yet, and never affects the report."""
    found = _fc_slot(issued)
    if not site.archive_station_forecasts or found is None:
        return
    old = _fc_archive()
    in_report = {pt.stid for pt in site.points if pt.stid}  # saved by the report already
    for name, elev, sid in site.stations:
        sid = overrides.get(name, sid)
        if sid in in_report or _fc_saved(old, site.key, name, found[1]):
            continue
        try:
            lat, lon = _station_latlon(sid)
            pt = Point(name, elev, round(lat, 5), round(lon, 5))
            fc, _, source = fetch_point_forecast(pt)
            save_forecast_slot(site.key, pt, fc, source, issued, stid=sid)
        except Exception as e:
            print(f"  couldn't archive the forecast for station {name} ({sid}): {e}",
                  file=sys.stderr)


def point_forecast_section(rep: Report, pt: Point, section: str, site_key: str = ""):
    fc, grid_elev, source = fetch_point_forecast(pt)
    if site_key:
        try:
            save_forecast_slot(site_key, pt, fc, source, rep.generated, stid=pt.stid)
        except Exception as e:  # never let the archive break the report
            print(f"  couldn't save the forecast archive for {pt.label}: {e}", file=sys.stderr)
    title = f"NWS Point Forecast — {pt.label} (elev {pt.elev:,} ft)"
    where = f"{pt.lat}, {pt.lon}" + (f"  ·  NWS grid elevation {grid_elev:,} ft" if grid_elev else "")
    if source != "forecast.weather.gov":
        where += f"  ·  source: {source} (forecast table unavailable)"
    forecast_charts_page(rep, fc, title, where, section)
    return "ok" if source == "forecast.weather.gov" else f"ok ({source})"


def wind_dir_glyphs(ax, times, dirs, y: float = 0.9, size: float = 70):
    """Wind direction as small compass glyphs along the top of `ax` (y in axes fraction):
    a thin circle with a shaded 45-degree wedge pointing toward where the wind comes from
    (north up, like the wind rose). `dirs` are compass names (N, NNE, ...) or degrees.
    Calm or missing directions are left blank."""
    from matplotlib.markers import MarkerStyle
    from matplotlib.path import Path

    tr = mtransforms.blended_transform_factory(ax.transData, ax.transAxes)
    for t, d in zip(times, dirs):
        if isinstance(d, str):
            b = COMPASS.get(d.strip().upper())
        else:
            b = float(d) if d is not None and np.isfinite(d) else None
        if b is None:
            continue
        a1 = (90 - b - 22.5) % 360  # compass bearing (clockwise from N) -> math angle
        wedge = MarkerStyle(Path.wedge(a1, a1 + 45))
        ax.scatter([t], [y], transform=tr, marker="o", s=size, facecolors="none",
                   edgecolors="#9aa4ad", linewidths=0.6, zorder=6, clip_on=False)
        ax.scatter([t], [y], transform=tr, marker=wedge, s=size, color=C_MEAN, alpha=0.75,
                   linewidths=0, zorder=7, clip_on=False)


def forecast_charts_page(rep: Report, fc: pd.DataFrame, title: str, where: str, section: str):
    # left column: the next 24 hours in detail; right column: the whole 7-day forecast
    fig = plt.figure(figsize=PAGE)
    gs = fig.add_gridspec(4, 2, width_ratios=[1, 1.85], height_ratios=[3, 2.4, 1.6, 2],
                          hspace=0.22, wspace=0.19, left=0.075, right=0.975, top=0.89,
                          bottom=0.315)
    right = [fig.add_subplot(gs[0, 0])]   # next 24 hours (left)
    right += [fig.add_subplot(gs[i, 0], sharex=right[0]) for i in range(1, 4)]
    axes = [fig.add_subplot(gs[0, 1])]    # 7 days (right)
    axes += [fig.add_subplot(gs[i, 1], sharex=axes[0]) for i in range(1, 4)]
    header(fig, title,
           f"{where}  ·  {fc.index[0]:%a %b %d %H:%M} – {fc.index[-1]:%a %b %d %H:%M %Z}")
    fig.text(right[0].get_position().x0, 0.905, "Next 24 hours", fontsize=9.5, weight="bold",
             va="bottom")
    fig.text(axes[0].get_position().x0, 0.905, "7-day forecast", fontsize=9.5, weight="bold",
             va="bottom")
    next24_charts(right, fc.iloc[:24])
    ax = axes[0]
    ax.plot(fc.index, fc.temp, color=C_WARM, lw=1.8, label="Temperature")
    ax.plot(fc.index, fc.dewpt, color="#3a7d44", lw=1.1, label="Dew point")
    ax.plot(fc.index, fc.chill, color=C_COOL, lw=1.1, ls="--", label="Wind chill")
    ax.axhline(32, color="#999999", lw=0.8, ls=":")
    ax.set_ylabel("°F"); ax.legend(loc="upper left", ncol=3, fontsize=7.5, frameon=False)

    ax = axes[1]
    ax.plot(fc.index, fc.wind, color=C_MEAN, lw=1.6)
    has_gust = fc.gust.notna().any()
    if has_gust:
        ax.scatter(fc.index, fc.gust, color=C_GUST, marker="^", s=14, zorder=3)
    ymax = np.nanmax([fc.wind.max(), fc.gust.max() if has_gust else 0]) * 1.45 + 3
    ax.set_ylim(0, ymax)
    step = max(1, len(fc) // 14)   # about every 12 hours
    wind_dir_glyphs(ax, fc.index[::step], fc.wdir[::step], y=0.87, size=130)
    ax.set_ylabel("mph")
    ax.set_title("Wind (line)" + (", gusts (▲)" if has_gust else ", no gusts forecast")
                 + ", direction (wedge points where the wind comes from)", loc="left",
                 fontsize=7.5, color=C_MUTED)

    ax = axes[2]
    ax.bar(fc.index, fc["pop"], width=1 / 24, color=C_COOL, alpha=0.6, label="Precip. potential")
    ax.set_ylim(0, 100); ax.set_ylabel("%")
    ax.legend(loc="upper left", fontsize=7.5, frameon=False)

    ax = axes[3]
    ax.fill_between(fc.index, fc.sky, color="#9aa5b1", alpha=0.45, label="Sky cover")
    ax.plot(fc.index, fc.rh, color="#3a7d44", lw=1.2, label="Rel. humidity")
    ax.set_ylim(0, 100); ax.set_ylabel("%")
    ax.legend(loc="upper left", ncol=2, fontsize=7.5, frameon=False)
    ax.xaxis.set_major_locator(mdates.DayLocator(tz=TZ))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%a\n%b %d", tz=TZ))
    ax.xaxis.set_minor_locator(mdates.HourLocator(byhour=[6, 12, 18], tz=TZ))
    ax.tick_params(axis="x", labelsize=7.5)
    for a in axes:
        a.grid(True, which="major", axis="x", color="#bbbbbb")
    for a in axes + right:
        a.set_axisbelow(True)  # grid lines behind the bars and lines
    for a in axes[:-1]:
        plt.setp(a.get_xticklabels(), visible=False)
    draw_daily_summary(fig, fc, top=0.255)
    rep.save(fig, section)


def mark_steepest_rise(ax, temp: pd.Series):
    """Highlight the largest rise between two consecutive forecast hours: a shaded hour,
    a thick segment over the line, ringed end points and a "+N°F" label at the top of
    the shaded hour. Ties mark the first one; nothing is marked if it never warms."""
    rise = temp.diff()
    if not (rise > 0).any():
        return
    i = int(np.nanargmax(rise.to_numpy()))
    t0, t1 = temp.index[i - 1], temp.index[i]
    v0, v1 = temp.iloc[i - 1], temp.iloc[i]
    ax.axvspan(t0, t1, color="#ec8600", alpha=0.15, lw=0, zorder=1)
    ax.plot([t0, t1], [v0, v1], color="#d74700", lw=3, solid_capstyle="round", zorder=4)
    ax.scatter([t0, t1], [v0, v1], s=18, facecolor="white", edgecolor="#d74700", lw=1.2, zorder=5)
    # top of the shaded hour, or a little lower if the legend sits up there
    y = 0.72 if i < len(temp) / 2 else 0.965  # legend occupies the top-left half
    ax.text(t0 + (t1 - t0) / 2, y, f"+{v1 - v0:.0f}°F",
            transform=mtransforms.blended_transform_factory(ax.transData, ax.transAxes),
            ha="center", va="top", fontsize=6.5, color="#b83c00", weight="bold", zorder=6,
            path_effects=[patheffects.withStroke(linewidth=2.2, foreground="#fdebd8")])


def next24_charts(axes, fc: pd.DataFrame):
    """Hour-by-hour detail for the first 24 forecast hours: temperature, wind/gusts with
    direction, precipitation potential and sky cover, with values printed on the bars
    and points."""
    t = fc.index
    lbl = dict(fontsize=5.3, ha="center", color=C_TEXT)

    ax = axes[0]  # temperature (+ wind chill)
    ax.plot(t, fc.temp, color=C_WARM, lw=1.6, marker="o", ms=2.4, label="Temp")
    if fc.chill.notna().any():
        ax.plot(t, fc.chill, color=C_COOL, lw=1, ls="--", label="Wind chill")
    ax.axhline(32, color="#999999", lw=0.8, ls=":")
    lo = np.nanmin([fc.temp.min(), fc.chill.min()])
    hi = fc.temp.max()
    ax.set_ylim(lo - 3, hi + (hi - lo) * 0.35 + 4)
    for x, v in zip(t[::2], fc.temp[::2]):
        if np.isfinite(v):
            ax.text(x, v + 1, f"{v:.0f}", va="bottom", **lbl)
    ax.legend(loc="upper left", fontsize=6.5, frameon=False, ncol=2)
    mark_steepest_rise(ax, fc.temp)

    ax = axes[1]  # wind, gusts, direction
    ax.plot(t, fc.wind, color=C_MEAN, lw=1.5, marker="o", ms=2.2)
    has_gust = fc.gust.notna().any()
    if has_gust:
        ax.scatter(t, fc.gust, color=C_GUST, marker="^", s=12, zorder=3)
    ymax = np.nanmax([fc.wind.max(), fc.gust.max() if has_gust else 0, 4]) * 1.6 + 2
    ax.set_ylim(0, ymax)
    for x, v in zip(t[::2], fc.wind[::2]):
        if np.isfinite(v):
            ax.text(x, v + ymax * 0.04, f"{v:.0f}", va="bottom", **lbl)
    wind_dir_glyphs(ax, t[::2], fc.wdir[::2], y=0.86, size=110)
    ax.set_title("mph" + (", gusts ▲" if has_gust else ""), loc="left", fontsize=7,
                 color=C_MUTED)

    ax = axes[2]  # precipitation potential
    ax.bar(t, fc["pop"], width=0.8 / 24, color=C_COOL, alpha=0.6)
    for x, v in zip(t[::2], fc["pop"][::2]):  # every other bar
        if np.isfinite(v) and v > 0:
            ax.text(x, v + 3, f"{v:.0f}", va="bottom", **lbl)
    ax.set_ylim(0, 115)
    ax.set_yticks([0, 50, 100])
    ax.set_title("Precip. potential %", loc="left", fontsize=7, color=C_MUTED)

    ax = axes[3]  # sky cover
    ax.bar(t, fc.sky, width=0.8 / 24, color="#9aa5b1", alpha=0.6)
    for x, v in zip(t[::2], fc.sky[::2]):
        if np.isfinite(v):
            ax.text(x, v + 3, f"{v:.0f}", va="bottom", **lbl)
    ax.set_ylim(0, 115)
    ax.set_yticks([0, 50, 100])
    ax.set_title("Sky cover %", loc="left", fontsize=7, color=C_MUTED)

    ax.xaxis.set_major_locator(mdates.HourLocator(byhour=range(0, 24, 3), tz=TZ))
    ax.xaxis.set_minor_locator(mdates.HourLocator(tz=TZ))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H", tz=TZ))
    ax.set_xlim(t[0] - pd.Timedelta(minutes=40), t[-1] + pd.Timedelta(minutes=40))
    ax.set_xlabel(f"hour ({t[0]:%Z}), starting {t[0]:%a %H:%M}", fontsize=7)
    for a in axes:
        a.tick_params(axis="both", labelsize=6.5)
        a.grid(True, which="major", axis="x", color="#bbbbbb")
    for a in axes[:-1]:
        plt.setp(a.get_xticklabels(), visible=False)


PRECIP_COLS = [("rain", "Rain"), ("snow", "Snow"), ("thunder", "Thunder"),
               ("freezing_rain", "Frz rain"), ("sleet", "Sleet")]


def _draw_table(ax, header_row, rows, widths, fontsize=7, shade=None, bold=None):
    """Table that exactly fills `ax` (one equal-height row per line)."""
    ax.axis("off")
    tbl = ax.table(cellText=rows, colLabels=header_row, colWidths=widths, cellLoc="center",
                   bbox=[0, 0, 1, 1])
    tbl.auto_set_font_size(False)
    tbl.set_fontsize(fontsize)
    for (r, c), cl in tbl.get_celld().items():
        cl.set_edgecolor("#d4d4d4")
        cl.set_linewidth(0.4)
        if r == 0:
            cl.set_facecolor("#e8eef3")
            cl.set_text_props(weight="bold")
        else:
            if shade is not None and shade[r - 1]:
                cl.set_facecolor("#f3f5f7")
            if bold is not None and bold[r - 1] and c == 0:
                cl.set_text_props(weight="bold")
    return tbl


def _fmt(v, nd=0):
    return "" if v is None or (isinstance(v, float) and np.isnan(v)) else f"{v:.{nd}f}"


def daily_summary_rows(fc: pd.DataFrame) -> list[list[str]]:
    """One row per forecast day: high/low, max wind and gust, max PoP, mean sky cover
    and the precip types with their NWS chance wording."""
    daily = fc.groupby(fc.index.date).agg(
        high=("temp", "max"), low=("temp", "min"), wind_max=("wind", "max"),
        gust_max=("gust", "max"), pop_max=("pop", "max"), sky_mean=("sky", "mean"))
    rows = []
    for d, r in daily.iterrows():
        day = fc[fc.index.date == d]
        kinds = []
        for k, lbl in PRECIP_COLS:
            if k in day and day[k].astype(str).str.strip().ne("").any():
                vals = sorted(set(v for v in day[k] if v))
                kinds.append(f"{lbl.lower()} ({'/'.join(vals)})")
        rows.append([pd.Timestamp(d).strftime("%a %b %d"), _fmt(r.high), _fmt(r.low),
                     _fmt(r.wind_max), _fmt(r.gust_max) or "—", _fmt(r.pop_max),
                     _fmt(r.sky_mean), ", ".join(kinds) or "—"])
    return rows


def draw_daily_summary(fig, fc: pd.DataFrame, top: float):
    """Daily summary table across the page, starting just below figure height `top`."""
    rows = daily_summary_rows(fc)
    fig.text(0.06, top, "Daily summary", fontsize=10, weight="bold", va="top")
    h = 0.019 * (len(rows) + 1)
    ax = fig.add_axes([0.06, top - 0.022 - h, 0.89, h])
    _draw_table(ax, ["Day", "High °F", "Low °F", "Max wind", "Max gust", "Max PoP %",
                     "Sky %", "Precip type (chance)"], rows,
                [0.12, 0.08, 0.08, 0.09, 0.09, 0.1, 0.07, 0.37], fontsize=7.2)
    fig.text(0.06, top - 0.022 - h - 0.016,
             "Wind in mph. Precip chances use NWS wording: SChc = slight chance, Chc = chance, "
             "Lkly = likely, Ocnl = occasional, Def = definite.", fontsize=6.8, color=C_MUTED,
             va="top")


# --------------------------------------------------------------------------- forecast: plumes
# weather.utah.edu plume products: model code -> (page title, contents entry)
PLUME_MODELS = {
    "ensgefsds": ("Utah Snow Ensemble (GEFS downscaled) Plumes", "Ensemble plumes (U of U)"),
    "rrfsqsf": ("RRFS Hourly Snow Ensemble Plumes", "RRFS hourly snow plumes (U of U)"),
}


def _plume_images(html: str) -> list[str]:
    """Image paths the plume page lists in its images_vis array."""
    m = re.search(r"images_vis:\s*\[(.*?)\]", html, re.S)
    return re.findall(r'"([^"]+\.(?:png|gif|jpg))"', m.group(1)) if m else []


def plume_section(rep: Report, station: str, name: str, model: str = "ensgefsds"):
    title, section = PLUME_MODELS[model]
    # Without a runcode the page serves the latest run; we still read the run from the HTML.
    paths = _plume_images(get(PLUME_PAGE, params={"t": model, "d": "PL", "r": station}).text)
    if not paths:
        # try today's and the previous two days' runs explicitly
        for back in range(0, 3):
            day = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=back)
            for hh in ("18", "12", "06", "00"):
                rc = f"{day:%Y%m%d}{hh}"
                paths = _plume_images(get(PLUME_PAGE, params={"runcode": rc, "t": model, "d": "PL",
                                                              "r": station}).text)
                if paths:
                    break
            if paths:
                break
    if not paths:
        raise RuntimeError(f"No {model} plume images found on weather.utah.edu for {station}")
    imgs = [fetch_image(requests.compat.urljoin(PLUME_PAGE, p)) for p in paths]
    run = re.search(r"(\d{10})F\d+", paths[0])
    run_txt = f"run {run.group(1)[:8]} {run.group(1)[8:]}Z" if run else ""
    for i, img in enumerate(imgs):
        image_page(rep, f"{title} — {name}", [img],
                   f"University of Utah  ·  {run_txt}  ·  weather.utah.edu (t={model}, d=PL, r={station})",
                   section=section if i == 0 else None,
                   landscape=img.width > img.height)


# --------------------------------------------------------------------------- history: charts
# Box color on the station temperature charts: the day's steepest warming between
# consecutive 2-hour mean temperatures. Blue = slow, orange/red-orange = fast. Fixed
# scale so a color means the same rate on every page; 8 °F+ shows as the top color.
WARMING_CMAP = LinearSegmentedColormap.from_list("warming", [
    "#009cc1", "#2bb0c9", "#5fc3d0", "#8ad0c3", "#b1d3a6", "#cbc276", "#daa237", "#ec8600",
    "#d74700"])
WARMING_NORM = Normalize(vmin=0, vmax=8, clip=True)
WARMING_ALPHA = 0.75
C_WHISKER = "#3a3a3a"
_HALO = [patheffects.Stroke(linewidth=4, foreground="white"), patheffects.Normal()]


def steepest_warming(temp: pd.Series) -> pd.Series:
    """Per local calendar day: the largest rise between consecutive 2-hour mean
    temperatures (°F), 0 if the day only cooled. Binned on local clock time so the
    windows stay 00-02, 02-04, ... across daylight-saving changes."""
    s = temp.dropna()
    if s.empty:
        return pd.Series(dtype=float)
    s.index = s.index.tz_convert(TZ).tz_localize(None)
    step = s.resample("2h", origin="start_day").mean().diff().dropna()
    return step.groupby(step.index.normalize()).max().clip(lower=0)


def candlestick_temp(ax, daily: pd.DataFrame, title: str, width: float = 0.62):
    """Daily temperature. With hourly-derived columns (q1, q3, mean, steep) each day is a
    box-and-whisker: box = 25th-75th percentile, whiskers = low/high, dash = mean, box
    color = steepest 2-hour warming that day. With only high/low (NCEI daily data) each
    day is a plain high-low bar."""
    x = mdates.date2num(pd.to_datetime(daily.index))
    has_box = ({"q1", "q3", "mean"} <= set(daily.columns)
               and daily[["q1", "q3"]].notna().any().any())
    for xi, row in zip(x, daily.itertuples()):
        if np.isnan(row.high) or np.isnan(row.low):
            continue
        if has_box and not np.isnan(row.q1):
            steep = getattr(row, "steep", np.nan)
            color = WARMING_CMAP(WARMING_NORM(0 if np.isnan(steep) else steep))
            ax.vlines(xi, row.low, row.q1, color=C_WHISKER, lw=1.0, zorder=2)
            ax.vlines(xi, row.q3, row.high, color=C_WHISKER, lw=1.0, zorder=2)
            ax.hlines([row.low, row.high], xi - width * 0.22, xi + width * 0.22,
                      color=C_WHISKER, lw=1.0, zorder=2)  # whisker caps
            ax.bar(xi, max(row.q3 - row.q1, 0.3), bottom=row.q1, width=width, color=color,
                   alpha=WARMING_ALPHA, edgecolor=C_WHISKER, lw=0.6, zorder=3)
            ax.hlines(row.mean, xi - width * 0.62, xi + width * 0.62, color=C_MEAN, lw=2.0,
                      zorder=4, path_effects=_HALO)
        else:
            ax.bar(xi, row.high - row.low, bottom=row.low, width=0.62, color=C_WARM,
                   alpha=0.8, zorder=3)
        ax.text(xi, row.high + 0.8, f"{row.high:.0f}", ha="center", va="bottom", fontsize=5.5,
                color=C_MUTED)
        ax.text(xi, row.low - 0.8, f"{row.low:.0f}", ha="center", va="top", fontsize=5.5,
                color=C_MUTED)
    ax.axhline(32, color="#999999", lw=0.8, ls=":")
    ax.set_ylabel("°F")
    ax.set_title(title, loc="left", fontsize=10, weight="bold")
    lo, hi = np.nanmin(daily.low), np.nanmax(daily.high)
    if np.isfinite(lo) and np.isfinite(hi):
        ax.set_ylim(lo - 6, hi + (6 + 0.18 * (hi - lo) if has_box else 6))  # room for legend
    if has_box:
        # color key: small horizontal color bar in the top-left, mean-dash key beside it
        cax = ax.inset_axes([0.012, 0.9, 0.2, 0.035])
        cb = ax.figure.colorbar(plt.cm.ScalarMappable(norm=WARMING_NORM, cmap=WARMING_CMAP),
                                cax=cax, orientation="horizontal", alpha=WARMING_ALPHA)
        cb.set_ticks([0, 2, 4, 6, 8], labels=["0", "2", "4", "6", "8+"])
        cb.ax.tick_params(labelsize=6, length=2, pad=1)
        cb.outline.set_linewidth(0.4)
        ax.text(0.218, 0.918, "steepest 2-h warming (°F)", transform=ax.transAxes,
                fontsize=6.5, va="center", color=C_TEXT)
        from matplotlib.lines import Line2D
        ax.legend(handles=[Line2D([], [], color=C_MEAN, lw=2.0, label="Daily mean")],
                  loc="upper left", bbox_to_anchor=(0.5, 1.0), fontsize=7, frameon=False)


def date_axis(ax):
    lo, hi = ax.get_xlim()  # label every day / 2 days / week depending on the span
    span = hi - lo
    ax.xaxis.set_major_locator(mdates.DayLocator(interval=1 if span <= 16 else 2 if span <= 45 else 7))
    ax.xaxis.set_minor_locator(mdates.DayLocator())
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%b\n%d"))
    ax.tick_params(axis="x", labelsize=7)


C_WIND = "#5b8db8"
C_DIR = "#8e6bb8"


def _candle(ax, x, lo, q1, q3, hi, mean, color, width=0.62):
    """Box from q1 to q3, wick from lo to hi, dark line across the box at the mean."""
    ax.vlines(x, lo, hi, color=color, lw=1.1, zorder=2)
    ax.bar(x, max(q3 - q1, 0.3), bottom=q1, width=width, color=color, alpha=0.55,
           edgecolor=color, zorder=3)
    ax.hlines(mean, x - width * 0.62, x + width * 0.62, color=C_MEAN, lw=2.0, zorder=4)


def _mean_legend(ax, body_color, body_label, wick_label, extra=()):
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch
    handles = [Patch(facecolor=body_color, alpha=0.55, edgecolor=body_color, label=body_label),
               Line2D([], [], color=body_color, lw=1.1, label=wick_label),
               Line2D([], [], color=C_MEAN, lw=2.0, label="Daily mean"), *extra]
    ax.legend(handles=handles, loc="upper left", fontsize=7, frameon=False, ncol=len(handles))


def wind_chart(ax, daily: pd.DataFrame, title: str):
    x = mdates.date2num(pd.to_datetime(daily.index))
    for xi, r in zip(x, daily.itertuples()):
        if np.isfinite(r.mean):
            _candle(ax, xi, r.min, r.q1, r.q3, r.max, r.mean, C_WIND)
    extra = []
    if daily["gust"].notna().any():
        from matplotlib.lines import Line2D
        extra = [Line2D([], [], marker="^", ls="", color=C_GUST, label="Peak gust")]
    _mean_legend(ax, C_WIND, "25th–75th percentile", "Min–max (sustained)", extra)
    if daily["gust"].notna().any():
        ax.scatter(x, daily["gust"], marker="^", color=C_GUST, s=26, zorder=5)
        for xi, g in zip(x, daily["gust"]):
            if np.isfinite(g):
                ax.text(xi, g + 1, f"{g:.0f}", ha="center", fontsize=5.5, color=C_GUST)
    ax.set_ylim(0, np.nanmax([daily["gust"].max(), daily["max"].max(), 10]) * 1.25)
    ax.set_ylabel("mph")
    ax.set_title(title, loc="left", fontsize=10, weight="bold")


def _wrapped(lo, hi):
    """Split the span [lo, hi] (degrees, may run past 0 or 360) into pieces inside 0-360."""
    out = []
    for shift in (-360, 0, 360):
        a, b = max(lo + shift, 0), min(hi + shift, 360)
        if b > a:
            out.append((a, b))
    return out


def direction_chart(ax, daily: pd.DataFrame, title: str, width=0.62):
    x = mdates.date2num(pd.to_datetime(daily.index))
    for xi, r in zip(x, daily.itertuples()):
        if not np.isfinite(r.mean):
            continue
        for a, b in _wrapped(r.lo, r.hi):
            ax.vlines(xi, a, b, color=C_DIR, lw=1.1, zorder=2)
        for a, b in _wrapped(r.q1, r.q3):
            ax.bar(xi, max(b - a, 2), bottom=a, width=width, color=C_DIR, alpha=0.55,
                   edgecolor=C_DIR, zorder=3)
        ax.hlines(r.mean, xi - width * 0.62, xi + width * 0.62, color=C_MEAN, lw=2.0, zorder=4)
    ax.set_ylim(0, 430)  # headroom above N for the legend
    ax.set_yticks([0, 90, 180, 270, 360], ["N", "E", "S", "W", "N"])
    ax.set_yticks([45, 135, 225, 315], minor=True)
    ax.grid(True, which="minor", axis="y", color=C_GRID, lw=0.4, ls=":")
    ax.yaxis.tick_right()
    ax.yaxis.set_label_position("right")
    ax.spines["right"].set_visible(True)
    ax.spines["left"].set_visible(False)
    ax.set_ylabel("wind from")
    ax.set_title(title, loc="left", fontsize=10, weight="bold")
    _mean_legend(ax, C_DIR, "25th–75th percentile", "10th–90th percentile")


# --------------------------------------------------------------------------- history: snow
C_COOP_SNOW, C_STN_SNOW = "#2e86ab", "#e07a1f"  # co-op = blue, mesonet station = orange
def snow_qc(obs: pd.DataFrame) -> tuple[pd.Series, pd.Series, int, int]:
    """Station snow depth and 6-h snowfall with sensor spikes removed: depth more than 8 in
    from its 25-hour running median (catches glitches lasting several hours), and 6-h
    snowfall above 24 in. Returns (depth, snow6, depth readings removed, snowfall removed)."""
    depth = obs["depth"].astype(float).copy() if "depth" in obs else pd.Series(dtype=float)
    snow6 = obs["snow6"].astype(float).copy() if "snow6" in obs else pd.Series(dtype=float)
    med = depth.rolling(25, center=True, min_periods=6).median()
    bad_d = (depth - med).abs() > 8
    bad_s = snow6 > 24
    depth[bad_d] = np.nan
    snow6[bad_s] = np.nan
    return depth, snow6, int(bad_d.sum()), int(bad_s.sum())


def coop_snow(ghcnd: str, start: dt.date, end: dt.date) -> pd.DataFrame:
    """Daily new snow (SNOW) and snow depth (SNWD), inches, from the NCEI Access Data
    Service. Arrives days to weeks late."""
    data = get(NCEI_DATA, params={
        "dataset": "daily-summaries", "stations": ghcnd, "startDate": start.isoformat(),
        "endDate": end.isoformat(), "dataTypes": "SNOW,SNWD",
        "format": "json", "units": "standard"}).json()
    df = pd.DataFrame(data) if data else pd.DataFrame({"DATE": []})
    df.index = pd.to_datetime(df["DATE"])
    for c in ("SNOW", "SNWD"):
        df[c] = pd.to_numeric(df[c], errors="coerce") if c in df else np.nan
    return df[["SNOW", "SNWD"]].reindex(pd.date_range(start, end, freq="D"))


def snow_section(rep: Report, site: Site, days: int, obs_source=None):
    """Snow depth and new snow per day at the area's stations with snow sensors, with the
    NCEI co-op's daily readings as an extra when they can be had. obs_source: a function
    returning this run's fresh readings; without it (season report) only data/ is used."""
    end = dt.datetime.now(TZ).date()
    start = end - dt.timedelta(days=days)
    t0 = pd.Timestamp(start).tz_localize(TZ)
    fresh = obs_source() if obs_source else {}
    info = {sid: (name, elev) for name, elev, sid in site.stations}
    stations = []
    for sid in site.snow_stations:
        frames = [f for f in (load_saved_obs(sid), fresh.get(sid)) if f is not None and not f.empty]
        if not frames:
            continue
        obs = pd.concat(frames)
        obs = obs[~obs.index.duplicated(keep="last")].sort_index()
        obs = obs[obs.index >= t0]
        depth = snow_qc(obs)[0].dropna()
        board = obs["board"].astype(float) if "board" in obs else pd.Series(np.nan, index=obs.index)
        board = board.dropna()
        fall, cleared = board_snowfall(board)
        # A day whose board falls an inch or more at least twice without being cleared is a
        # jumping sensor, not snow (Spruces, early Dec 2026): leave its new snow out.
        drops = ((board.diff() <= -1) & ~cleared).groupby(board.index.normalize()).sum()
        bad = [d.tz_localize(None) for d in drops.index[drops >= 2]]
        fall = fall[~fall.index.normalize().tz_localize(None).isin(bad)].dropna()
        if depth.empty and fall.empty:
            continue
        for x in (depth, fall):
            x.index = x.index.tz_localize(None)
        stations.append((*info[sid], depth, fall, bad))
    if not stations:
        raise RuntimeError("no snow readings from " + ", ".join(site.snow_stations))

    coop, coop_note = None, ""
    if site.coop:
        try:
            coop = coop_snow(site.coop[1], start, end)
        except Exception as e:  # an extra: the page doesn't depend on it
            print(f"  NCEI co-op {site.coop[1]} unavailable: {e}", file=sys.stderr)
            coop_note = f"  NCEI's {site.coop[0]} readings couldn't be downloaded this time."
        else:
            if coop.isna().all().all():
                coop, coop_note = None, f"  NCEI has no {site.coop[0]} readings for these dates."
    coop_snowfall = coop is not None and coop.SNOW.notna().any()

    boards = [x for x in stations if len(x[3]) or x[4]]
    n = len(boards) + coop_snowfall
    fig, axes = plt.subplots(n + 1, 1, figsize=PAGE, sharex=True, squeeze=False, gridspec_kw=dict(
        height_ratios=[2.2] + [1.0] * n, hspace=0.42, left=0.08, right=0.95, top=0.87,
        bottom=0.10 if n > 2 else 0.30))
    header(fig, f"Snow — {site.title}, last {days} days",
           "Snow depth (hourly) and new snow per day, midnight to midnight, from the stations' snow sensors")
    axes = axes[:, 0]
    colors = [C_STN_SNOW, "#7a5ea8", "#5b8c3e", "#b5532a"]
    a0 = axes[0]
    for (name, elev, depth, *_), col in zip(stations, colors):
        if len(depth):
            # hourly grid, so stretches without readings show as gaps
            a0.plot(depth.resample("h").mean().interpolate(limit=6, limit_area="inside"),
                    color=col, lw=1.6,
                    label=f"{name}: {depth.iloc[-1]:.0f} in now")
    if coop is not None and coop.SNWD.notna().any():
        a0.plot(coop.index + pd.Timedelta(hours=12), coop.SNWD, color=C_COOP_SNOW, lw=0,
                marker="o", ms=4, label=f"{site.coop[0]} NCEI co-op (daily)")
    a0.set_ylabel("in")
    a0.set_ylim(0, a0.get_ylim()[1] * 1.22)
    a0.set_title("Snow depth", loc="left", fontsize=10, weight="bold")
    a0.legend(loc="upper left", fontsize=7.5, frameon=False, ncol=2)

    now = pd.Timestamp(dt.datetime.now(TZ).replace(tzinfo=None))
    daily = [f.groupby(f.index.normalize()).sum() for *_, f, _ in boards]
    if coop_snowfall:
        daily.append(coop.SNOW.dropna())
    top = max([d.max() for d in daily if len(d)] + [1]) * 1.3
    for i, (ax, d) in enumerate(zip(axes[1:], daily)):
        own = i < len(boards)
        if own:
            name, elev, _, fall, bad = boards[i]
            title = f"New snow per day: {name} ({elev:,} ft)"
            note = "  ·  ".join(f"{lab} {fall[fall.index > now - pd.Timedelta(hours=h)].sum():.1f} in"
                                for lab, h in (("24 h", 24), ("72 h", 72), ("7 days", 168))) \
                if len(fall) else "no new-snow readings"
            if len(fall) and fall.index[0] > pd.Timestamp(start) + pd.Timedelta(days=2):
                note += f"  ·  from {fall.index[0]:%b %d}"
            for day in bad:
                ax.axvspan(day, day + pd.Timedelta(days=1), color="#b0b0b0", alpha=0.35, lw=0)
        else:
            title = f"New snow per day: {site.coop[0]} NCEI co-op"
            note = f"latest reading {d.index.max():%b %d}"
        ax.set_axisbelow(True)
        ax.bar(d.index + pd.Timedelta(hours=12), d, width=0.8,
               color=colors[[x[0] for x in stations].index(name)] if own else C_COOP_SNOW)
        if days <= 45:
            for t, v in d.items():
                if v >= 0.25:
                    ax.annotate(f"{v:.1f}", (t + pd.Timedelta(hours=12), v), xytext=(0, 2),
                                textcoords="offset points", ha="center", fontsize=6.5)
        ax.set_ylim(0, top)
        ax.set_ylabel("in")
        ax.set_title(title, loc="left", fontsize=10, weight="bold")
        ax.set_title(note, loc="right", fontsize=8, color=C_TEXT)
    date_axis(axes[-1])
    axes[-1].set_xlim(pd.Timestamp(start), pd.Timestamp(end) + pd.Timedelta(days=1))
    fig.text(0.08, axes[-1].get_position().y0 - 0.035,
             "New snow adds up the hourly gains on each station's new-snow board. Settling, wind and "
             "sensor wobble\nmake it approximate, and snow that falls in the hour the board is cleared "
             "isn't counted.\n" + ("The NCEI co-op observer reports once a day; the data arrives about "
                                   "a week late." if coop is not None else coop_note.strip())
             + ("\nGray days: the sensor was jumping around, so new snow is left out."
                if any(x[4] for x in boards) else ""),
             fontsize=7.8, color=C_MUTED, va="top")
    rep.save(fig, "Snow history")


# --------------------------------------------------------------------------- history: Synoptic
def synoptic_timeseries(token: str, stids: list[str], days: int) -> dict[str, pd.DataFrame]:
    end = dt.datetime.now(dt.timezone.utc)
    start = (dt.datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
             - dt.timedelta(days=days)).astimezone(dt.timezone.utc)

    def fetch(start):
        return get(f"{SYNOPTIC_BASE}/stations/timeseries", params={
            "token": token, "stid": ",".join(stids), "start": f"{start:%Y%m%d%H%M}",
            "end": f"{end:%Y%m%d%H%M}", "vars": "air_temp,wind_speed,wind_gust,wind_direction",
            "units": "english,speed|mph", "obtimezone": "utc"}).json()

    js = fetch(start)
    if js.get("SUMMARY", {}).get("RESPONSE_CODE") == 403:
        # free accounts only get recent history; fall back to the last 7 days
        js = fetch(end - dt.timedelta(days=7) + dt.timedelta(minutes=10))
    if js.get("SUMMARY", {}).get("RESPONSE_CODE") != 1:
        raise RuntimeError(f"Synoptic timeseries error: {js.get('SUMMARY')}")
    frames = {}
    for st in js.get("STATION", []):
        obs = st.get("OBSERVATIONS", {})
        idx = pd.to_datetime(obs.get("date_time", []), utc=True).tz_convert(TZ)

        def pick(var):
            keys = sorted(k for k in obs if k.startswith(var + "_set_"))
            return pd.to_numeric(pd.Series(obs[keys[0]], index=idx), errors="coerce") if keys \
                else pd.Series(np.nan, index=idx)
        frames[st["STID"]] = pd.DataFrame({"temp": pick("air_temp"), "wind": pick("wind_speed"),
                                           "gust": pick("wind_gust"),
                                           "wdir": pick("wind_direction")}).sort_index()
    return frames


def load_saved_obs(stid: str) -> pd.DataFrame:
    """A station's saved observation history (data/obs_<STID>.csv), local time; empty if
    there's none. Used by the season report, which works from saved data only."""
    path = os.path.join(CACHE_DIR, f"obs_{stid}.csv")
    if not os.path.exists(path):
        return pd.DataFrame()
    df = pd.read_csv(path, index_col=0)
    df.index = pd.to_datetime(df.index, utc=True).tz_convert(TZ)
    return df.sort_index()


def merge_cache(stid: str, fresh: pd.DataFrame) -> pd.DataFrame:
    """Every run saves the observations it gets to data/obs_<STID>.csv and merges them
    with earlier runs, so a source with less history than the report window (Synoptic's
    free plan, the NWS API) still builds up the full window over time. The `src`
    column records where each reading came from."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = os.path.join(CACHE_DIR, f"obs_{stid}.csv")
    legacy = os.path.join(CACHE_DIR, f"synoptic_{stid}.csv")  # name used before Nov 2026
    if not os.path.exists(path) and os.path.exists(legacy):
        os.replace(legacy, path)
    frames = [fresh]
    if os.path.exists(path):
        old = pd.read_csv(path, index_col=0)
        old.index = pd.to_datetime(old.index, utc=True).tz_convert(TZ)
        frames.insert(0, old)
    allobs = pd.concat(frames)
    allobs = allobs[~allobs.index.duplicated(keep="last")].sort_index()
    allobs = allobs[allobs.index >= dt.datetime.now(TZ) - dt.timedelta(days=400)]
    out = allobs.copy()
    out.index = out.index.tz_convert("UTC")
    out.to_csv(path)
    return allobs


def daily_stats(df: pd.DataFrame, days: int) -> tuple[pd.DataFrame, pd.DataFrame]:
    day = df.index.tz_convert(TZ).normalize().tz_localize(None)
    # Drop partial days (e.g. the first day of the window starting late in the
    # evening): a day needs readings in at least 6 different hours. The NWS API
    # typically has 8-14 of 24 hours per day for these stations. Today is kept even
    # though it is partial.
    hours = pd.Series(df.index.tz_convert(TZ).hour, index=df.index).groupby(day).nunique()
    today_ts = pd.Timestamp(dt.datetime.now(TZ).date())
    keep = hours[(hours >= 6) | (hours.index == today_ts)].index
    df = df[day.isin(keep)]
    day = day[day.isin(keep)]
    g = df.groupby(day)
    t = pd.DataFrame({
        "high": g.temp.max(), "low": g.temp.min(), "mean": g.temp.mean(),
        "q1": g.temp.quantile(0.25), "q3": g.temp.quantile(0.75),
    })
    t["steep"] = steepest_warming(df["temp"]).reindex(t.index)  # box color
    w = pd.DataFrame({
        "mean": g.wind.mean(), "min": g.wind.min(), "max": g.wind.max(),
        "q1": g.wind.quantile(0.25), "q3": g.wind.quantile(0.75),
        "gust": g.gust.max(),  # NaN when the station sent no gust readings that day
    })
    if "wdir" not in df:
        df = df.assign(wdir=np.nan)
    groups = list(df.groupby(day))
    wd = pd.DataFrame([direction_stats(d) for _, d in groups], index=[k for k, _ in groups],
                      columns=["mean", "lo", "q1", "q3", "hi"])
    today = dt.datetime.now(TZ).date()
    rng = pd.date_range(today - dt.timedelta(days=days - 1), today, freq="D")
    return t.reindex(rng), w.reindex(rng), wd.reindex(rng)


def direction_stats(d: pd.DataFrame) -> list[float]:
    """Daily wind-direction summary that handles the wrap at north.

    mean: speed-weighted vector mean direction (0-360). The spread values are the
    10th/25th/75th/90th percentiles of each reading's offset from that mean, added
    back to the mean, so they can fall below 0 or above 360 (the plot wraps them).
    Calm readings (< 1 mph) are skipped because their direction is meaningless.
    """
    s = d.dropna(subset=["wdir"])
    if "wind" in s:
        s = s[s["wind"].fillna(0) >= 1]
    if len(s) < 3:
        return [np.nan] * 5
    rad = np.deg2rad(s["wdir"].to_numpy(float))
    wts = s["wind"].to_numpy(float) if "wind" in s else np.ones(len(s))
    mean = np.rad2deg(np.arctan2((wts * np.sin(rad)).sum(), (wts * np.cos(rad)).sum())) % 360
    rel = (s["wdir"].to_numpy(float) - mean + 180) % 360 - 180
    p10, p25, p75, p90 = np.percentile(rel, [10, 25, 75, 90])
    return [mean, mean + p10, mean + p25, mean + p75, mean + p90]


ROSE_BINS = [(1, 5), (5, 10), (10, 15), (15, 25), (25, np.inf)]
ROSE_COLORS = ["#c6dbef", "#9ecae1", "#6baed6", "#3182bd", "#08519c"]


def wind_rose(ax, obs: pd.DataFrame, hours: int = 24, compact: bool = False):
    """16-sector wind rose of the last `hours` of readings on polar axes `ax`. Bars are
    stacked by speed band and show % of readings; calm readings (< 1 mph) have no
    direction, so they're counted separately. compact: no title or speed legend."""
    ax.set_theta_zero_location("N")
    ax.set_theta_direction(-1)
    ax.set_xticks(np.deg2rad([0, 90, 180, 270]), ["N", "E", "S", "W"], fontsize=7)
    ax.tick_params(axis="x", pad=-2)
    ax.tick_params(axis="y", labelsize=5.5, colors=C_MUTED)
    if not compact:
        ax.set_title(f"Wind rose, last {hours} h", fontsize=9, weight="bold", pad=4)

    recent = last_hours(obs, hours)
    recent = recent.dropna(subset=["wind", "wdir"]) if "wdir" in recent else recent.iloc[0:0]
    n = len(recent)
    if n == 0:
        ax.text(0, 0, "no data", ha="center", va="center", fontsize=8, color=C_MUTED)
        ax.set_yticks([])
        return
    calm = (recent["wind"] < 1).sum()
    windy = recent[recent["wind"] >= 1]
    sector = ((windy["wdir"] + 11.25) % 360 // 22.5).astype(int)
    theta = np.deg2rad(np.arange(16) * 22.5)
    bottom = np.zeros(16)
    for (lo, hi), color in zip(ROSE_BINS, ROSE_COLORS):
        s = (windy["wind"] >= lo) & (windy["wind"] < hi)
        pct = np.bincount(sector[s], minlength=16) / n * 100
        ax.bar(theta, pct, width=np.deg2rad(22.5) * 0.9, bottom=bottom, color=color,
               edgecolor="white", linewidth=0.4,
               label=f"{lo}–{hi:.0f}" if np.isfinite(hi) else f"{lo}+")
        bottom += pct
    top = max(bottom.max(), 1)
    ax.set_ylim(0, top * 1.08)
    ticks = np.linspace(0, top, 3)[1:]
    ax.set_yticks(ticks, [f"{v:.0f}%" for v in ticks])
    ax.set_rlabel_position(135)
    if compact:
        ax.text(0.5, -0.17, f"{n} readings, calm {calm / n:.0%}", transform=ax.transAxes,
                ha="center", va="bottom", fontsize=6, color=C_MUTED)
        return
    # speed legend in the lower-left corner of the rose, readings/calm in the lower right
    ax.legend(title="mph", loc="lower left", bbox_to_anchor=(-0.42, -0.2), fontsize=6,
              title_fontsize=6.5, frameon=False, handlelength=0.9, handleheight=0.7,
              labelspacing=0.2, borderaxespad=0)
    ax.text(1.32, -0.2, f"{n} readings\ncalm {calm / n:.0%}", transform=ax.transAxes,
            ha="right", va="bottom", fontsize=6, color=C_MUTED)


def last_hours(obs: pd.DataFrame, hours: int = 24) -> pd.DataFrame:
    """Readings from the `hours` before the station's latest reading."""
    if obs.empty:
        return obs
    return obs[obs.index > obs.index.max() - pd.Timedelta(hours=hours)]


def recent_temp_chart(ax, obs: pd.DataFrame, hours: int = 24):
    r = last_hours(obs, hours).dropna(subset=["temp"])
    ax.set_title(f"Hourly temperature, last {hours} h", loc="left", fontsize=9, weight="bold")
    if r.empty:
        ax.text(0.5, 0.5, "no data", transform=ax.transAxes, ha="center", color=C_MUTED)
        return
    ax.plot(r.index, r.temp, color=C_WARM, lw=1.6, marker="o", ms=2.2)
    ax.axhline(32, color="#999999", lw=0.8, ls=":")
    lo, hi = r.temp.min(), r.temp.max()
    ax.set_ylim(lo - 3, hi + 4)
    ax.annotate(f"{r.temp.iloc[-1]:.0f}°", (r.index[-1], r.temp.iloc[-1]), xytext=(3, 3),
                textcoords="offset points", fontsize=7, color=C_WARM)
    ax.set_ylabel("°F")


def recent_wind_chart(ax, obs: pd.DataFrame, hours: int = 24):
    r = last_hours(obs, hours)
    ax.set_title(f"Hourly wind and gusts, last {hours} h", loc="left", fontsize=9, weight="bold")
    if r.empty or r.wind.isna().all():
        ax.text(0.5, 0.5, "no data", transform=ax.transAxes, ha="center", color=C_MUTED)
        return
    ax.plot(r.index, r.wind, color=C_WIND, lw=1.6, label="Wind")
    if r.gust.notna().any():
        ax.plot(r.index, r.gust, color=C_GUST, lw=1.4, alpha=0.55, label="Gust", zorder=3)
    # headroom on top for a row of direction wedges (every 2 hours; calm hours blank)
    ax.set_ylim(0, np.nanmax([r.wind.max(), r.gust.max(), 5]) * 1.75)
    if "wdir" in r:
        d = r["wdir"].where(r["wind"] > 0)
        every2 = d[d.index.hour % 2 == 0]
        wind_dir_glyphs(ax, every2.index, every2.to_numpy(float), y=0.88, size=60)
    ax.set_ylabel("mph")
    ax.legend(loc="upper left", bbox_to_anchor=(0, 0.8), fontsize=6.5, frameon=False, ncol=2)


def hour_axis(ax):
    ax.xaxis.set_major_locator(mdates.HourLocator(byhour=[0, 6, 12, 18], tz=TZ))
    ax.xaxis.set_minor_locator(mdates.HourLocator(interval=1, tz=TZ))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=TZ))
    ax.tick_params(axis="x", labelsize=6.5)
    ax.tick_params(axis="y", labelsize=7)


def nws_observations(stid: str, days: int, rh: bool = False) -> pd.DataFrame:
    """Observations from the public NWS API (api.weather.gov), no key needed.

    It keeps roughly the last 7 days and, for these mesonet stations, usually has
    readings for about half the hours of each day.
    """
    start = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    url, params, rows = (f"{NWS_API}/stations/{stid}/observations",
                         {"start": start.strftime("%Y-%m-%dT%H:%M:%SZ")}, [])
    for _ in range(30):  # follow pagination
        js = get(url, params=params, headers=NWS_API_HEADERS).json()
        feats = js.get("features", [])
        rows += [f["properties"] for f in feats]
        nxt = js.get("pagination", {}).get("next")
        if not feats or not nxt:
            break
        url, params = nxt, None

    def val(p, key):
        q = p.get(key) or {}
        v, unit = q.get("value"), q.get("unitCode", "")
        if v is None:
            return np.nan
        if unit.endswith("degC"):
            return v * 9 / 5 + 32
        if unit.endswith("km_h-1"):
            return v / 1.609344
        if unit.endswith("m_s-1"):
            return v * 2.236936
        return v

    idx = pd.to_datetime([p["timestamp"] for p in rows], utc=True).tz_convert(TZ)
    df = pd.DataFrame({"temp": [val(p, "temperature") for p in rows],
                       "wind": [val(p, "windSpeed") for p in rows],
                       "gust": [val(p, "windGust") for p in rows],
                       "wdir": [val(p, "windDirection") for p in rows]}, index=idx)
    if rh:
        df["rh"] = [val(p, "relativeHumidity") for p in rows]
    return df[~df.index.duplicated()].sort_index()


COMPASS = {d: i * 22.5 for i, d in enumerate(
    "N NNE NE ENE E ESE SE SSE S SSW SW WSW W WNW NW NNW".split())}
_WRH_CACHE: dict = {}

# Runs inside the page: returns the observation table as header + rows of text.
_TABLE_JS = """() => {
  const t = document.querySelector('#OBS_DATA');
  if (!t) return null;
  return Array.from(t.querySelectorAll('tr')).map(
    r => Array.from(r.querySelectorAll('th,td')).map(c => c.innerText.trim()));
}"""


def scrape_wrh(stids: list[str], days: int, rh: bool = False) -> dict[str, pd.DataFrame]:
    """Read the hourly observation table that weather.gov's station timeseries page
    (https://www.weather.gov/wrh/timeseries?site=<ID>) draws in the browser. The table
    is built by JavaScript, so this drives headless Chromium through Playwright.
    One visit per station per run: results are cached per station, so the snow page,
    the station pages and both PDF passes share them."""
    todo = [s for s in stids if (s, days) not in _WRH_CACHE]
    if not todo:
        return {s: _WRH_CACHE[(s, days)] for s in stids if _WRH_CACHE[(s, days)] is not None}
    # Chromium lives in ~/.playwright-browsers rather than Playwright's default
    # %LOCALAPPDATA%\ms-playwright, because new AppData folders created from inside
    # packaged Windows apps get virtualized and are invisible to Task Scheduler.
    home_browsers = os.path.join(os.path.expanduser("~"), ".playwright-browsers")
    if os.path.isdir(home_browsers):
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", home_browsers)
    from playwright.sync_api import sync_playwright

    # The page accepts at most 720 hours; asking for more silently returns only 72.
    hours = min(days * 24 + 24, 720)
    now = dt.datetime.now(TZ)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(user_agent=HEADERS["User-Agent"])
        for stid in todo:
            _WRH_CACHE[(stid, days)] = None
            for attempt in (1, 2):  # one retry after a short pause
                try:
                    page.goto(f"{WRH_TIMESERIES}?site={stid}&hourly=true&hours={hours}",
                              wait_until="networkidle", timeout=90_000)
                    page.wait_for_selector("#OBS_DATA tr:nth-child(3)", timeout=60_000)
                    rows = page.evaluate(_TABLE_JS)
                    _WRH_CACHE[(stid, days)] = _parse_wrh_table(rows, now, rh)
                    break
                except Exception as e:
                    print(f"  weather.gov scrape failed for {stid} (attempt {attempt}): {e}",
                          file=sys.stderr)
                    if attempt == 1:
                        time.sleep(15)
        browser.close()
    return {s: _WRH_CACHE[(s, days)] for s in stids if _WRH_CACHE.get((s, days)) is not None}


def _parse_wrh_table(rows: list[list[str]], now: dt.datetime, rh: bool = False) -> pd.DataFrame:
    hdr = [re.sub(r"\s+", " ", h) for h in rows[0]]

    def col(prefix):
        return next((i for i, h in enumerate(hdr) if h.startswith(prefix)), None)

    i_t, i_temp, i_dir, i_spd, i_gst = (col("Date/Time"), col("Temp."), col("Wind Direction"),
                                        col("Wind Speed"), col("Wind Gust"))
    i_depth, i_snow6 = col("Snow Depth"), col("Snowfall 6 Hour")  # only some stations
    i_rh, i_board = col("Relative Humidity"), col("Snow Interval")  # new-snow board
    if i_t is None or i_temp is None:
        raise RuntimeError(f"unexpected table columns: {hdr}")

    def num(s):
        try:
            return float(s)
        except (TypeError, ValueError):
            return np.nan

    recs = []
    for r in rows[1:]:
        if len(r) <= max(i for i in (i_t, i_temp, i_dir, i_spd) if i is not None):
            continue
        try:  # "Nov 21, 8:00 pm" (no year)
            ts = dt.datetime.strptime(f"{r[i_t]} {now.year}", "%b %d, %I:%M %p %Y")
        except ValueError:
            continue
        if ts > now.replace(tzinfo=None) + dt.timedelta(days=1):  # Dec rows seen in Jan
            ts = ts.replace(year=now.year - 1)
        spd, gst = np.nan, np.nan
        if i_spd is not None:
            m = re.match(r"\s*(\d+(?:\.\d+)?)\s*(?:G\s*(\d+(?:\.\d+)?))?", r[i_spd])
            if m:
                spd = float(m.group(1))
                gst = float(m.group(2)) if m.group(2) else np.nan
        if i_gst is not None and np.isnan(gst):
            gst = num(r[i_gst])
        wdir = COMPASS.get(r[i_dir].strip().upper(), np.nan) if i_dir is not None else np.nan
        if r[i_dir].strip().upper() == "VAR" if i_dir is not None else False:
            wdir = np.nan
        depth = num(r[i_depth]) if i_depth is not None and i_depth < len(r) else np.nan
        snow6 = num(r[i_snow6]) if i_snow6 is not None and i_snow6 < len(r) else np.nan
        hum = num(r[i_rh]) if i_rh is not None and i_rh < len(r) else np.nan
        board = num(r[i_board]) if i_board is not None and i_board < len(r) else np.nan
        recs.append((ts, num(r[i_temp]), spd, gst, wdir, depth, snow6, hum, board))
    df = pd.DataFrame(recs, columns=["time", "temp", "wind", "gust", "wdir", "depth",
                                     "snow6", "rh", "board"]).set_index("time")
    if not rh:
        df = df.drop(columns=["rh"])
    if df[["depth", "snow6"]].isna().all().all():
        df = df.drop(columns=["depth", "snow6"])  # station doesn't measure snow
    if df["board"].isna().all():
        df = df.drop(columns=["board"])
    df.index = df.index.tz_localize(TZ, ambiguous="NaT", nonexistent="shift_forward")
    df = df[df.index.notna()]
    return df[~df.index.duplicated()].sort_index()


_OBS_FETCHED: dict = {}  # per run: the station map and station pages share one download


def fetch_station_obs(stations_cfg: list[tuple], token: str | None, days: int,
                      overrides: dict[str, str]):
    key = (tuple(map(tuple, stations_cfg)), token, days, tuple(sorted(overrides.items())))
    if key not in _OBS_FETCHED:
        _OBS_FETCHED[key] = _fetch_station_obs(stations_cfg, token, days, overrides)
    return _OBS_FETCHED[key]


def _fetch_station_obs(stations_cfg: list[tuple], token: str | None, days: int,
                       overrides: dict[str, str]):
    """Fresh observations for every station, trying sources in order:
      1. the weather.gov timeseries page (full hourly history for the whole window),
      2. Synoptic, when a token is set and works (last 7 days on the free plan),
      3. the public NWS API (about 7 days, roughly half the hours).
    Returns (stations, {stid: df}, {stid: source label})."""
    stations = [{"name": n, "elev": el, "stid": overrides.get(n, sid)}
                for n, el, sid in stations_cfg]
    ids = [s["stid"] for s in stations]
    series, sources = {}, {}

    try:
        for stid, df in scrape_wrh(ids, days).items():
            if not df.empty:
                series[stid], sources[stid] = df, "weather.gov"
    except Exception as e:  # e.g. Playwright not installed
        print(f"  weather.gov scraping unavailable ({e})", file=sys.stderr)

    missing = [i for i in ids if i not in series]
    if missing and token:
        try:
            got = synoptic_timeseries(token, missing, days)
            for stid, df in got.items():
                if not df.empty:
                    series[stid], sources[stid] = df, "Synoptic"
        except Exception as e:
            print(f"  Synoptic unavailable ({e})", file=sys.stderr)

    for stid in [i for i in ids if i not in series]:
        try:
            series[stid], sources[stid] = nws_observations(stid, days), "NWS API"
        except Exception as e:
            print(f"  NWS API failed for {stid}: {e}", file=sys.stderr)
    return stations, series, sources


# --------------------------------------------------------------------------- GOES sky: cloud thickness + sunlight
GOES_BUCKET = "https://noaa-goes18.s3.amazonaws.com/"  # NOAA open data on AWS, no key
GOES_COD = "ABI-L2-CODC"   # Cloud Optical Depth, CONUS sector (first file of each hour used)
GOES_DSR = "ABI-L2-DSRF"   # Downward Shortwave Radiation at the surface, full disk
GOES_DAYS = 30             # each run fills in any missing hours of the last 30 days
GOES_KEEP_DAYS = 400       # saved hours are kept this long (season report, like station data)
GOES_CACHE = os.path.join(CACHE_DIR, "goes_sky.csv")
# cloud optical depth tau: < 3.6 thin, 3.6-23 medium, > 23 thick (ISCCP classes)
TAU_BOUNDS = [0, 1, 3.6, 10, 23, 60, 400]
TAU_CMAP = ListedColormap(["#e9ecef", "#cfd4da", "#adb5bd", "#7d8790", "#4f5861", "#262c33"])
TAU_NORM = BoundaryNorm(TAU_BOUNDS, TAU_CMAP.N)
TAU_ALPHA = 0.4
C_TAU, C_SUN = "#8a8a8a", "#666666"
SUN_MIN_DAY_HOURS = 8      # daily sunlight totals need at least this many daylight hours
SKY_UNITS = "pct"          # sunlight line: "pct" = % of clear sky, "wm2" = W/m2 (--sky-units)
_GOES: dict = {}           # this run's result, shared by every report


class RangeFile(io.RawIOBase):
    """Read-only file over HTTP Range requests, so h5py can open a large remote file and
    download only the pieces it reads (a few MB of a ~36 MB full-disk sunlight file)."""
    BLOCK = 1 << 20

    def __init__(self, url: str):
        self.url, self.pos, self.cache = url, 0, {}
        self.s = requests.Session()
        r = self.s.head(url, timeout=60)
        r.raise_for_status()
        self.size = int(r.headers["Content-Length"])

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, off, whence=0):
        self.pos = off if whence == 0 else self.pos + off if whence == 1 else self.size + off
        return self.pos

    def _block(self, n):
        if n not in self.cache:
            a = n * self.BLOCK
            r = self.s.get(self.url, headers={"Range": f"bytes={a}-{min(a + self.BLOCK, self.size) - 1}"},
                           timeout=120)
            r.raise_for_status()
            self.cache[n] = r.content
        return self.cache[n]

    def readinto(self, buf):
        n = min(len(buf), self.size - self.pos)
        if n <= 0:
            return 0
        out, pos, end = bytearray(), self.pos, self.pos + n
        while pos < end:
            blk = self._block(pos // self.BLOCK)
            off = pos % self.BLOCK
            take = min(len(blk) - off, end - pos)
            out += blk[off:off + take]
            pos += take
        buf[:n] = out
        self.pos = end
        return n


# Known station coordinates (lat, lon); others are looked up in the NWS API
STATION_LATLON = {
    "PKC": (40.60934, -111.55298),   # PC - JUPITER
    "PCT": (40.625, -111.530),       # PC - SUMMIT
    "PCLML": (40.64467, -111.54321),   # PC - LIMELITE
    "PCMSTR": (40.63729, -111.51999),  # PC - TRAMWAY
}


def _station_latlon(stid: str) -> tuple[float, float]:
    """Station coordinates: STATION_LATLON, else the NWS API (api.weather.gov/stations/<id>)."""
    if stid in STATION_LATLON:
        return STATION_LATLON[stid]
    js = get(f"{NWS_API}/stations/{stid}", headers=NWS_API_HEADERS).json()
    lon, lat = js["geometry"]["coordinates"][:2]
    return lat, lon


def _goes_xy(lat: float, lon: float, proj: dict) -> tuple[float, float]:
    """Geodetic lat/lon -> GOES fixed-grid scan angles (radians), per the GOES-R PUG."""
    r_eq, r_pol = proj["semi_major_axis"], proj["semi_minor_axis"]
    H = proj["perspective_point_height"] + r_eq
    lon0 = np.radians(proj["longitude_of_projection_origin"])
    lat, lon = np.radians(lat), np.radians(lon)
    e2 = (r_eq ** 2 - r_pol ** 2) / r_eq ** 2
    phi_c = np.arctan(r_pol ** 2 / r_eq ** 2 * np.tan(lat))
    rc = r_pol / np.sqrt(1 - e2 * np.cos(phi_c) ** 2)
    sx = H - rc * np.cos(phi_c) * np.cos(lon - lon0)
    sy = -rc * np.cos(phi_c) * np.sin(lon - lon0)
    sz = rc * np.sin(phi_c)
    return float(np.arcsin(-sy / np.sqrt(sx ** 2 + sy ** 2 + sz ** 2))), float(np.arctan(sz / sx))


def cos_zenith(t_utc: pd.DatetimeIndex, lat: float, lon: float) -> np.ndarray:
    """Cosine of the solar zenith angle (NOAA general solar position equations)."""
    doy = np.asarray(t_utc.dayofyear)
    hr = np.asarray(t_utc.hour + t_utc.minute / 60)
    g = 2 * np.pi / 365 * (doy - 1 + (hr - 12) / 24)
    eqt = 229.18 * (0.000075 + 0.001868 * np.cos(g) - 0.032077 * np.sin(g)
                    - 0.014615 * np.cos(2 * g) - 0.040849 * np.sin(2 * g))
    dec = (0.006918 - 0.399912 * np.cos(g) + 0.070257 * np.sin(g) - 0.006758 * np.cos(2 * g)
           + 0.000907 * np.sin(2 * g) - 0.002697 * np.cos(3 * g) + 0.00148 * np.sin(3 * g))
    ha = np.radians((hr * 60 + eqt + 4 * lon) / 4 - 180)
    la = np.radians(lat)
    return np.sin(la) * np.sin(dec) + np.cos(la) * np.cos(dec) * np.cos(ha)


def clear_sky(t_utc: pd.DatetimeIndex, lat: float, lon: float, elev_ft: float) -> np.ndarray:
    """Sunlight on open, flat ground under a cloudless sky, W/m2: Meinel direct beam with
    Laue's altitude correction, plus ~10% diffuse sky light."""
    cz = cos_zenith(t_utc, lat, lon)
    km = elev_ft * 0.3048 / 1000
    am = 1 / np.clip(cz, 0.02, None)
    dni = 1361 * ((1 - 0.14 * km) * 0.7 ** (am ** 0.678) + 0.14 * km)
    return np.where(cz > 0, 1.1 * dni * cz, 0.0)


def _goes_key(product: str, hour: dt.datetime) -> str | None:
    """First file of `hour` (UTC) for a GOES-18 product, or None if there is none yet."""
    prefix = f"{product}/{hour:%Y}/{hour.timetuple().tm_yday:03d}/{hour:%H}/"
    r = requests.get(GOES_BUCKET, params={"list-type": "2", "prefix": prefix, "max-keys": "1"},
                     timeout=60)
    r.raise_for_status()
    keys = re.findall(r"<Key>([^<]+)</Key>", r.text)
    return keys[0] if keys else None


def _goes_blocks(f, var: str, points: dict[str, tuple[float, float]]) -> dict[str, np.ndarray]:
    """The 3x3 pixel block of `var` around each point (fill values as NaN)."""
    p = f["goes_imager_projection"].attrs
    proj = {k: float(np.asarray(p[k]).ravel()[0]) for k in
            ("semi_major_axis", "semi_minor_axis", "perspective_point_height",
             "longitude_of_projection_origin")}
    xs, ys = f["x"], f["y"]
    xo, xsf = float(xs.attrs["add_offset"][0]), float(xs.attrs["scale_factor"][0])
    yo, ysf = float(ys.attrs["add_offset"][0]), float(ys.attrs["scale_factor"][0])
    sf = float(f[var].attrs["scale_factor"][0])
    fill = int(f[var].attrs["_FillValue"][0])
    out = {}
    for sid, (lat, lon) in points.items():
        x, y = _goes_xy(lat, lon, proj)
        i, j = round((y - yo) / ysf), round((x - xo) / xsf)
        v = f[var][i - 1:i + 2, j - 1:j + 2].astype(float)
        out[sid] = np.where(v == fill, np.nan, v * sf)
    return out


def _goes_retry(what: str, fn):
    last = None
    for attempt in range(3):
        try:
            return fn()
        except Exception as e:
            last = e
            time.sleep(5 * (attempt + 1))
    print(f"  GOES {what} failed: {last}", file=sys.stderr)
    raise FetchError(str(last))


def _goes_hour(hour: dt.datetime, points: dict, elevs: dict) -> dict | None:
    """One hour (UTC) at every point:
    <ID>_tau   mean cloud optical depth of the cloudy pixels in the 3x3 block (0 = clear)
    <ID>_sun   satellite sunlight reaching the ground, W/m2 (0 when the sun is down)
    <ID>_clear clear-sky sunlight for that spot and hour, W/m2 (for % of clear sky)
    None if the hour has no cloud file yet or downloads keep failing."""
    import h5py

    def tau():
        key = _goes_key(GOES_COD, hour)
        if not key:
            return None
        raw = requests.get(GOES_BUCKET + key, timeout=120)
        raw.raise_for_status()
        with h5py.File(io.BytesIO(raw.content), "r") as f:
            return _goes_blocks(f, "COD", points)

    try:
        blocks = _goes_retry(f"cloud {hour:%Y-%m-%d %H}Z", tau)
    except FetchError:
        return None
    if blocks is None:
        return None
    row = {}
    t = pd.DatetimeIndex([pd.Timestamp(hour)])
    for sid, v in blocks.items():
        cloudy = v > 0
        row[f"{sid}_tau"] = (float(np.nanmean(v[cloudy])) if cloudy.any()
                             else 0.0 if np.isfinite(v).any() else np.nan)
        c = float(clear_sky(t, *points[sid], elevs[sid])[0])
        row[f"{sid}_clear"] = c
        row[f"{sid}_sun"] = 0.0 if c == 0 else np.nan
    up = {sid: points[sid] for sid in points if row[f"{sid}_clear"] > 0}
    if up:
        def sun():
            key = _goes_key(GOES_DSR, hour)
            if not key:
                return {}
            with h5py.File(RangeFile(GOES_BUCKET + key), "r") as f:
                return _goes_blocks(f, "DSR", up)
        try:
            for sid, v in _goes_retry(f"sunlight {hour:%Y-%m-%d %H}Z", sun).items():
                row[f"{sid}_sun"] = float(np.nanmean(v)) if np.isfinite(v).any() else np.nan
        except FetchError:
            pass  # keep the cloud values; sunlight is retried on the next run while recent
    return row


def goes_sky(fetch: bool = True, days: int = GOES_DAYS) -> pd.DataFrame:
    """Hourly GOES-18 cloud thickness and sunlight for every station in every report, indexed
    in local time: every saved hour (up to GOES_KEEP_DAYS) in data/goes_sky.csv, after
    downloading any hours of the last `days` days it doesn't have yet.
    fetch=False: saved hours only, no downloads (season report)."""
    if "df" in _GOES:
        return _GOES["df"]
    stations = {sid: el for site in SITES.values() for _, el, sid in site.stations}
    cache = pd.DataFrame()
    if os.path.exists(GOES_CACHE):
        cache = pd.read_csv(GOES_CACHE, index_col=0)
        cache.index = pd.to_datetime(cache.index, utc=True)
    now = dt.datetime.now(dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
    hours = [now - dt.timedelta(hours=h) for h in range(1, days * 24 + 1)]
    new_station = any(f"{s}_tau" not in cache.columns for s in stations)

    def needed(h):
        ts = pd.Timestamp(h)
        if new_station or ts not in cache.index:
            return True
        if now - h > dt.timedelta(hours=12):
            return False  # sunlight that never came for an older hour isn't retried
        r = cache.loc[ts]
        return any(pd.isna(r.get(f"{s}_sun")) and r.get(f"{s}_clear", 0) > 0 for s in stations)

    todo = [h for h in hours if needed(h)]
    if todo and fetch:
        points = {}
        for sid in stations:
            try:
                points[sid] = _station_latlon(sid)
            except Exception as e:
                print(f"  no coordinates for {sid}: {e}", file=sys.stderr)
        elevs = {sid: stations[sid] for sid in points}
        t0 = time.time()
        import concurrent.futures as cf
        rows = {}
        with cf.ThreadPoolExecutor(8) as ex:
            for hour, vals in zip(todo, ex.map(lambda h: _goes_hour(h, points, elevs), todo)):
                if vals:
                    rows[pd.Timestamp(hour)] = vals
        print(f"  GOES: {len(rows)} of {len(todo)} new hours in {time.time() - t0:.0f}s",
              file=sys.stderr)
        if rows:
            fresh = pd.DataFrame.from_dict(rows, orient="index")
            cache = fresh.combine_first(cache) if not cache.empty else fresh
        cutoff = pd.Timestamp(now - dt.timedelta(days=GOES_KEEP_DAYS))
        cache = cache[cache.index >= cutoff].sort_index()
        os.makedirs(CACHE_DIR, exist_ok=True)
        cache.round(2).to_csv(GOES_CACHE)
    df = cache.copy()
    if not df.empty:
        df.index = df.index.tz_convert(TZ)
    _GOES["df"] = df
    _GOES.pop("error", None)
    return df


def goes_status() -> str:
    """Status line for the satellite sky data used on this run's station pages. Data whose
    newest hour is more than 4 hours old counts as failed (nothing new came in)."""
    if "error" in _GOES:
        return f"failed: {_GOES['error']}"
    df = _GOES.get("df")
    if df is None:
        return "not used"
    if df.empty:
        return "failed: no satellite data"
    age = (dt.datetime.now(TZ) - df.index.max()).total_seconds() / 3600
    return "ok" if age < 4 else f"failed: newest hour {age:.0f} h old"


def sky_daily(sky: pd.DataFrame, sid: str) -> pd.DataFrame:
    """Per local day: tau (mean cloud optical depth, days with >= 12 hours), pct (sunlight as
    % of clear sky), wm2 (mean sunlight over the daylight hours, W/m2) and kwh (sunlight
    total, kWh/m2), all over the day's daylight hours."""
    cols = [f"{sid}_tau", f"{sid}_sun", f"{sid}_clear"]
    if sky.empty or any(c not in sky for c in cols):
        return pd.DataFrame(columns=["tau", "pct", "wm2", "kwh"])
    tau = sky[f"{sid}_tau"].dropna()
    td = tau.index.normalize().tz_localize(None)
    out = pd.DataFrame({"tau": tau.groupby(td).mean()[tau.groupby(td).size() >= 12]})
    j = sky[[f"{sid}_sun", f"{sid}_clear"]].dropna()
    j = j[j[f"{sid}_clear"] > 0]
    jd = j.index.normalize().tz_localize(None)
    n = j.groupby(jd).size()
    g = j.groupby(jd).sum()[n >= SUN_MIN_DAY_HOURS]
    out = out.join(pd.DataFrame({"pct": 100 * g[f"{sid}_sun"] / g[f"{sid}_clear"],
                                 "wm2": g[f"{sid}_sun"] / n[g.index],
                                 "kwh": g[f"{sid}_sun"] / 1000}), how="outer")
    return out


def _sky_axes(ax, tau_top: float, sun_max: float = 0.0):
    """tau on the left axis (bars), sunlight on a right axis (line): % of clear sky, or
    W/m2 with --sky-units wm2 (axis from 0 to at least 600, past the largest value)."""
    ax.set_ylim(0, tau_top)
    ticks = [t for t in (0, 10, 23, 60) if t <= tau_top]
    ax.set_yticks(ticks, [f"{t:g}" for t in ticks])
    ax.set_ylabel("cloud τ", fontsize=7.5)
    ax.tick_params(axis="y", labelsize=6.5)
    ax.set_axisbelow(True)
    sa = ax.twinx()
    if SKY_UNITS == "wm2":
        top = max(600.0, float(np.ceil(sun_max * 1.25 / 100) * 100))
        sa.set_ylim(0, top)
        sa.set_yticks(np.arange(0, top + 1, 200 if top <= 1000 else 400))
        sa.set_ylabel("sun, W/m²", fontsize=7, color=C_SUN)
    else:
        sa.set_ylim(0, 135)
        sa.set_yticks([0, 50, 100], ["0%", "50%", "100%"])
        sa.set_ylabel("sun, % clear", fontsize=7, color=C_SUN)
    sa.tick_params(axis="y", labelsize=6.5, colors=C_SUN, length=2)
    sa.spines["right"].set_visible(True)
    sa.spines["right"].set_color(C_SUN)
    sa.grid(False)
    return sa


def _tau_colors(v):
    return [TAU_CMAP(TAU_NORM(x)) for x in v]


def sky_chart(ax, sky: pd.DataFrame, sid: str, period: str):
    """Daily sky panel under the wind chart: cloud optical depth tau as shaded bars,
    sunlight as % of clear sky (line) with the day's total in kWh/m2 above each point
    (numbers left off past ~5 weeks, where they would crowd: the season report)."""
    d = sky_daily(sky, sid)
    col = "wm2" if SKY_UNITS == "wm2" else "pct"
    tau = d["tau"].dropna()
    sa = _sky_axes(ax, max(30.0, float(tau.max()) * 1.25 if len(tau) else 30.0),
                   float(d[col].max()) if d[col].notna().any() else 0.0)
    top = sa.get_ylim()[1]
    if len(tau):
        ax.bar(mdates.date2num(tau.index), tau, width=0.8, color=_tau_colors(tau),
               alpha=TAU_ALPHA, lw=0, zorder=2)
    p = d.dropna(subset=[col])
    long = len(p) > 35
    if len(p):
        x = mdates.date2num(p.index)
        sa.plot(x, p[col], color=C_SUN, lw=1.2 if long else 1.6, marker="o",
                ms=2 if long else 3.2, zorder=3)
        if not long:
            for xi, v, k in zip(x, p[col], p["kwh"]):
                sa.text(xi, v + top * 0.05, f"{k:.1f}", ha="center", fontsize=5.5, color=C_SUN)
    ax.set_title(f"Sky (GOES-18), {period}", loc="left", fontsize=10, weight="bold")
    ax.text(1.0, 1.04, "bars: cloud \u03c4, darker = thicker  \u00b7  line: sun, "
                       + ("daylight avg W/m\u00b2" if SKY_UNITS == "wm2" else "% of clear sky")
                       + ("" if long else "  \u00b7  numbers: kWh/m\u00b2/day"),
            transform=ax.transAxes, ha="right", va="bottom", fontsize=6.8, color=C_MUTED)


def recent_sky_chart(ax, sky: pd.DataFrame, sid: str, obs: pd.DataFrame, hours: int = 24):
    """Hourly sky panel under the 24-hour wind chart: tau bars and sunlight % of clear sky
    (only with clear-sky sunlight >= 150 W/m2, i.e. the sun well up; gaps otherwise)."""
    recent = last_hours(obs, hours)
    tau_col, sun_col, clr_col = f"{sid}_tau", f"{sid}_sun", f"{sid}_clear"
    if recent.empty or sky.empty or tau_col not in sky:
        sa = _sky_axes(ax, 30.0)
    else:
        lo, hi = recent.index.min(), recent.index.max() + pd.Timedelta(hours=1)
        s = sky[(sky.index >= lo) & (sky.index <= hi)]
        tau = s[tau_col].dropna()
        if SKY_UNITS == "wm2":  # W/m2, 0 at night, so the line runs through the whole day
            line = s[sun_col]
        else:  # % of clear sky only with the sun well up (lower = too noisy)
            line = (100 * s[sun_col] / s[clr_col]).where(s[clr_col] >= 150)
        sa = _sky_axes(ax, max(30.0, float(tau.max()) * 1.25 if len(tau) else 30.0),
                       float(line.max()) if line.notna().any() else 0.0)
        ax.bar(tau.index, tau, width=1 / 24 * 0.9, color=_tau_colors(tau), alpha=TAU_ALPHA,
               lw=0, zorder=2)
        full = line.reindex(pd.date_range(lo.floor("h"), hi.floor("h"), freq="h"))
        sa.plot(full.index, full, color=C_SUN, lw=1.5, marker="o", ms=2.2, zorder=3)
    ax.set_title("Sky, last 24 h", loc="left", fontsize=9, weight="bold")


def station_section(rep: Report, site: Site, token: str | None, days: int,
                    overrides: dict[str, str], saved_only: bool = False,
                    period: str | None = None, recent_panels: bool = True):
    """Station history pages. saved_only: use only the saved data in data/ (no scraping or
    downloads; season report). period: page-title wording, default "last N days".
    recent_panels: include the last-24-hour column (left out of the season report)."""
    section = f"History: {site.history_label}"
    period = period or f"last {days} days"
    if saved_only:
        stations = [{"name": n, "elev": el, "stid": overrides.get(n, sid)}
                    for n, el, sid in site.stations]
        series = {s["stid"]: load_saved_obs(s["stid"]) for s in stations}
        series = {k: v for k, v in series.items() if not v.empty}
        sources = {k: "saved data" for k in series}
        if not series:
            raise RuntimeError(f"No saved station data in {CACHE_DIR}")
    else:
        stations, series, sources = fetch_station_obs(site.stations, token, days, overrides)
        if not series:
            raise RuntimeError("No station data from weather.gov, Synoptic or the NWS API")
        for stid, df in series.items():
            df["src"] = sources[stid]
        series = {stid: merge_cache(stid, df) for stid, df in series.items()}
    window_start = pd.Timestamp(dt.datetime.now(TZ).date() - dt.timedelta(days=days - 1)).tz_localize(TZ)
    sky = pd.DataFrame()
    try:
        sky = goes_sky(fetch=not saved_only)
    except Exception as e:  # satellite data is extra; never fail the station pages over it
        print(f"  GOES sky data unavailable: {e}", file=sys.stderr)
        _GOES["error"] = f"{type(e).__name__}"

    first = True
    for s in stations:
        title = f"{s['name']}  ({s['elev']:,} ft)"
        if not s["stid"] or s["stid"] not in series or series[s["stid"]].empty:
            error_page(rep, f"History: {title}",
                       f"No data returned for this station (ID: {s['stid'] or 'not found'}).",
                       section=section if first else None)
            first = False
            continue
        allobs = series[s["stid"]]
        obs = allobs[allobs.index >= window_start]
        srcs = (", ".join(sorted(obs["src"].dropna().unique())) if "src" in obs
                else sources.get(s["stid"], "?"))
        t, w, wd = daily_stats(obs, days)
        tau_col = f"{s['stid']}_tau"
        has_sky = (tau_col in sky
                   and sky.loc[sky.index >= window_start, tau_col].notna().any())

        # left column: 30-day daily charts (shared date axis), with the satellite sky panel
        # (cloud thickness + sunlight) under the wind chart
        # right column: last-24-hour temperature, wind/gust, sky, and the wind rose
        # (left out of the season report, which shows only the season-long charts)
        fig = plt.figure(figsize=LAND)
        heights = [2.7, 2.1, 1.55, 2.0] if has_sky else [3, 2.5, 2.2]
        if recent_panels:
            gs = fig.add_gridspec(len(heights), 2, width_ratios=[3.0, 1.0], height_ratios=heights,
                                  hspace=0.5 if has_sky else 0.4, wspace=0.24, left=0.06,
                                  right=0.945, top=0.86, bottom=0.07)
        else:
            gs = fig.add_gridspec(len(heights), 1, height_ratios=heights,
                                  hspace=0.5 if has_sky else 0.4, left=0.06,
                                  right=0.93, top=0.86, bottom=0.07)
        a1 = fig.add_subplot(gs[0, 0])
        a2 = fig.add_subplot(gs[1, 0], sharex=a1)
        asky = fig.add_subplot(gs[2, 0], sharex=a1) if has_sky else None
        a3 = fig.add_subplot(gs[-1, 0], sharex=a1)
        if recent_panels:
            b1 = fig.add_subplot(gs[0, 1])
            b2 = fig.add_subplot(gs[1, 1], sharex=b1)
            bsky = fig.add_subplot(gs[2, 1], sharex=b1) if has_sky else None
            b3 = fig.add_subplot(gs[-1, 1], projection="polar")

        have = t.high.notna().sum()
        header(fig, f"{title} — {period}",
               f"Station {s['stid']}  ·  data: {srcs}  ·  {len(obs):,} observations  ·  "
               f"{have} of {days} days with data  ·  daily = local calendar day ({TZ.key})")
        if have < days and not saved_only:
            fig.text(0.975, 0.89, "Older days come from saved earlier runs (data/ folder) when "
                                  "a source has less history", ha="right", fontsize=7.5, color=C_WARM)
        candlestick_temp(a1, t, "Daily temperature — box: 25th–75th pct, whiskers: low/high, "
                                "color: steepest 2-h warming")
        wind_chart(a2, w, "Daily wind speed")
        if has_sky:
            sky_chart(asky, sky[sky.index >= window_start], s["stid"], period)
            plt.setp(asky.get_xticklabels(), visible=False)
        direction_chart(a3, wd, "Daily wind direction")
        date_axis(a3)
        plt.setp(a1.get_xticklabels(), visible=False)
        plt.setp(a2.get_xticklabels(), visible=False)
        a3.set_xlim(mdates.date2num(t.index[0]) - 0.7, mdates.date2num(t.index[-1]) + 0.7)

        if recent_panels:
            recent_temp_chart(b1, allobs)
            recent_wind_chart(b2, allobs)
            hour_axis(b2)
            if has_sky:
                recent_sky_chart(bsky, sky, s["stid"], allobs)
                hour_axis(bsky)
                plt.setp(b2.get_xticklabels(), visible=False)
            b1.tick_params(axis="y", labelsize=7)
            plt.setp(b1.get_xticklabels(), visible=False)
            wind_rose(b3, allobs)

        rep.save(fig, section if first else None)
        first = False
    used = sorted(set(sources.values()))
    return "ok" if saved_only or used == ["weather.gov"] else f"ok ({', '.join(used)})"


# --------------------------------------------------------------------------- station map
TERRAIN_TILES = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium"  # AWS open data
TERRAIN_ZOOM = 14            # ~7 m per pixel here
NWS_CELLS = os.path.join(CACHE_DIR, "nws_cells.json")  # station -> grid cell, cell outlines
MAP_MIN_KM = 9               # narrowest map, so tight station clusters still show terrain
MAP_PAD_KM = 1.6
MAP_BOX = [0.06, 0.415, 0.88, 0.485]   # map axes on the page
MAP_DPI = 250   # terrain and contours are drawn as one image at this resolution
MAP_JPEG_QUALITY = 80
MAP_OBS_MAX_AGE = dt.timedelta(hours=3)    # older readings are drawn gray, with their time
MAP_OBS_SHOW_OLD = dt.timedelta(hours=24)  # older than this: no barb/temperature at all
MAP_GROUPS = {"PC": "Park City Mountain", "CV": "Canyons Village", "DV": "Deer Valley",
              "ALTA": "Alta", "LCC": "Little Cottonwood", "BCC": "Big Cottonwood"}
MAP_COLORS = ["#c0392b", "#2471a3", "#1e8449", "#8e44ad", "#b9770e"]


def _tile_xy(lon: float, lat: float, z: int) -> tuple[float, float]:
    n = 2 ** z
    return ((lon + 180) / 360 * n,
            (1 - np.arcsinh(np.tan(np.radians(lat))) / np.pi) / 2 * n)


def terrain(west: float, east: float, south: float, north: float, z: int = TERRAIN_ZOOM):
    """Elevation (ft) over a lon/lat box from the AWS Terrain Tiles (Terrarium PNGs).
    Returns (dem, lons, lats) with dem[row, col] at (lats[row], lons[col])."""
    x0, y0 = _tile_xy(west, north, z)
    x1, y1 = _tile_xy(east, south, z)
    rows = []
    for ty in range(int(y0), int(y1) + 1):
        row = []
        for tx in range(int(x0), int(x1) + 1):
            r = get(f"{TERRAIN_TILES}/{z}/{tx}/{ty}.png")
            a = np.asarray(Image.open(io.BytesIO(r.content)).convert("RGB")).astype(float)
            row.append(a[..., 0] * 256 + a[..., 1] + a[..., 2] / 256 - 32768)
        rows.append(np.hstack(row))
    dem = np.vstack(rows) * 3.28084
    n = 2 ** z
    px = (int(x0) * 256 + np.arange(dem.shape[1]) + 0.5) / 256 / n
    py = (int(y0) * 256 + np.arange(dem.shape[0]) + 0.5) / 256 / n
    lons = px * 360 - 180
    lats = np.degrees(np.arctan(np.sinh(np.pi * (1 - 2 * py))))
    return dem, lons, lats


def _smooth(a: np.ndarray, sigma: float = 1.2) -> np.ndarray:
    """Gaussian blur (separable), so 40 ft contours on the 7 m grid aren't jagged."""
    r = int(3 * sigma)
    k = np.exp(-0.5 * (np.arange(-r, r + 1) / sigma) ** 2)
    k /= k.sum()
    a = np.pad(a, r, mode="edge")
    a = np.apply_along_axis(lambda v: np.convolve(v, k, "valid"), 0, a)
    return np.apply_along_axis(lambda v: np.convolve(v, k, "valid"), 1, a)


def nws_cell(lat: float, lon: float) -> tuple[str, list]:
    """The NWS forecast grid cell ("SLC 112,168") for a point and the cell's outline
    (lon/lat ring). Saved in data/nws_cells.json, so each is looked up only once."""
    cache = json.load(open(NWS_CELLS)) if os.path.exists(NWS_CELLS) else {"points": {}, "cells": {}}
    key = f"{lat:.4f},{lon:.4f}"
    if key not in cache["points"]:
        pr = get(f"{NWS_API}/points/{key}", headers=NWS_API_HEADERS).json()["properties"]
        cache["points"][key] = f"{pr['gridId']} {pr['gridX']},{pr['gridY']}"
    cell = cache["points"][key]
    if cell not in cache["cells"]:
        office, xy = cell.split()
        g = get(f"{NWS_API}/gridpoints/{office}/{xy}", headers=NWS_API_HEADERS).json()
        cache["cells"][cell] = g["geometry"]["coordinates"][0]
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(NWS_CELLS, "w") as f:
        json.dump(cache, f, indent=0, sort_keys=True)
    return cell, cache["cells"][cell]


def _place_labels(ax, items, avoid):
    """Annotate (lon, lat, text, color) items, trying offsets around each marker until the
    label overlaps no earlier label, marker or the map edge."""
    fig = ax.figure
    renderer = fig.canvas.get_renderer()
    frame = ax.get_window_extent(renderer)
    halo = [patheffects.withStroke(linewidth=2.2, foreground="white")]
    taken = list(avoid)
    tries = [(8, 4), (8, -4), (-8, 4), (-8, -4), (0, 10), (0, -10), (14, 14), (-14, -14),
             (14, -14), (-14, 14), (22, 0), (-22, 0)]
    for lon, lat, text, color in items:
        best = None
        for ox, oy in tries:
            ann = ax.annotate(text, (lon, lat), xytext=(ox, oy), textcoords="offset points",
                              fontsize=6.6, weight="bold", color=color, path_effects=halo,
                              ha="left" if ox > 0 else "right" if ox < 0 else "center",
                              va="bottom" if oy > 0 else "top", zorder=6)
            bb = ann.get_window_extent(renderer).expanded(1.04, 1.08)
            inside = (bb.x0 >= frame.x0 and bb.x1 <= frame.x1 and bb.y0 >= frame.y0
                      and bb.y1 <= frame.y1)
            if inside and not any(bb.overlaps(t) for t in taken):
                best = ann
                break
            ann.remove()
        if best is None:  # nothing free: first choice
            best = ax.annotate(text, (lon, lat), xytext=tries[0], textcoords="offset points",
                               fontsize=6.6, weight="bold", color=color, path_effects=halo,
                               ha="left", va="bottom", zorder=6)
        taken.append(best.get_window_extent(renderer))


def _terrain_image(X0, X1, Y0, Y1, km_lon) -> np.ndarray:
    """Shaded terrain with 40 ft contours for the map box, drawn off-screen as one RGB
    image (vector contours would add megabytes; the page stores this as a JPEG)."""
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.colors import LightSource
    from matplotlib.figure import Figure
    dem, glon, glat = terrain(X0, X1, Y0, Y1)
    f = Figure(figsize=(MAP_BOX[2] * PAGE[0], MAP_BOX[3] * PAGE[1]), dpi=MAP_DPI)
    canvas = FigureCanvasAgg(f)
    ax = f.add_axes([0, 0, 1, 1])
    ax.axis("off")
    cmap = LinearSegmentedColormap.from_list(
        "terrain", ["#c9d8b6", "#e3e0c3", "#d9c9a8", "#c8b79c", "#f2efe9"])
    dx = (glon[-1] - glon[0]) / len(glon) * km_lon * 3280.84  # ft per pixel
    rgb = LightSource(azdeg=315, altdeg=40).shade(
        dem, cmap=cmap, blend_mode="soft", vert_exag=1.4, dx=dx, dy=dx,
        vmin=np.percentile(dem, 1), vmax=np.percentile(dem, 99.5) + 300)
    ax.imshow(rgb, extent=[glon[0], glon[-1], glat[-1], glat[0]], origin="upper",
              interpolation="bilinear", aspect="auto")
    LON, LAT = np.meshgrid(glon, glat)
    sm = _smooth(dem)
    lv = np.arange(np.floor(dem.min() / 1000) * 1000, dem.max() + 40, 40)
    ax.contour(LON, LAT, sm, levels=[v for v in lv if v % 200], colors="#6b5b45",
               linewidths=0.12, alpha=0.45)
    ax.contour(LON, LAT, sm, levels=[v for v in lv if v % 1000 and not v % 200],
               colors="#5a4a35", linewidths=0.35, alpha=0.7)
    cs = ax.contour(LON, LAT, sm, levels=[v for v in lv if not v % 1000], colors="#4a3a25",
                    linewidths=0.7, alpha=0.85)
    ax.clabel(cs, fmt=lambda v: f"{v:,.0f}", fontsize=5.5, inline_spacing=2, colors="#4a3a25")
    ax.set_xlim(X0, X1)
    ax.set_ylim(Y0, Y1)
    canvas.draw()
    return np.asarray(canvas.buffer_rgba())[..., :3].copy()


def _api_latest(stid: str) -> dict | None:
    """The station's latest observation from the NWS API (api.weather.gov), in °F/mph."""
    p = get(f"{NWS_API}/stations/{stid}/observations/latest",
            headers=NWS_API_HEADERS).json()["properties"]
    val = lambda k: (p.get(k) or {}).get("value")
    c, w, g, d = val("temperature"), val("windSpeed"), val("windGust"), val("windDirection")
    if c is None and w is None:
        return None
    return {"time": pd.Timestamp(p["timestamp"]).tz_convert(TZ),
            "temp": c * 9 / 5 + 32 if c is not None else None,
            "wind": w / 1.609344 if w is not None else None,
            "gust": g / 1.609344 if g is not None else None,
            "wdir": float(d) if d is not None else None}


def latest_reading(stid: str, now: dt.datetime, fresh: pd.DataFrame | None = None) -> dict | None:
    """The station's newest reading with a temperature or wind: from this run's download
    when given, else the saved data (data/obs_<ID>.csv). Some stations reach weather.gov
    hours late, so when that reading is over MAP_OBS_MAX_AGE old the NWS API's latest
    observation is tried too. The result is marked "old" past MAP_OBS_MAX_AGE; None past
    MAP_OBS_SHOW_OLD."""
    obs = fresh if fresh is not None and not fresh.empty else load_saved_obs(stid)
    rd = None
    if not obs.empty:
        cols = [c for c in ("temp", "wind") if c in obs]
        obs = obs.dropna(subset=cols, how="all") if cols else obs.iloc[0:0]
    if not obs.empty:
        r = obs.iloc[-1]
        num = lambda k: float(r[k]) if k in r and pd.notna(r[k]) else None
        rd = {"time": obs.index[-1], "temp": num("temp"), "wind": num("wind"),
              "gust": num("gust"), "wdir": num("wdir")}
    if rd is None or now - rd["time"] > MAP_OBS_MAX_AGE:
        try:
            api = _api_latest(stid)
            if api and (rd is None or api["time"] > rd["time"]):
                rd = api
        except Exception as e:
            print(f"  no NWS API reading for {stid}: {e}", file=sys.stderr)
    if rd is None or now - rd["time"] > MAP_OBS_SHOW_OLD:
        return None
    rd["old"] = now - rd["time"] > MAP_OBS_MAX_AGE
    return rd


def _wind_words(rd: dict) -> str:
    if rd["wind"] is None:
        return ""
    if rd["wind"] < 1:
        return "calm"
    d = _COMPASS16[int((rd["wdir"] % 360) / 22.5 + 0.5) % 16] + " " if rd["wdir"] is not None else ""
    g = f" G{rd['gust']:.0f}" if rd["gust"] is not None and rd["gust"] > rd["wind"] else ""
    return f"{d}{rd['wind']:.0f}{g} mph"


def station_map_section(rep: Report, site: Site, section: str = "Station map",
                        obs_source=None, cover: tuple | None = None):
    """Map page: the area's weather stations and forecast points on shaded terrain with
    40 ft contours, the NWS grid cell each forecast comes from, each station's latest
    wind and temperature, and a location table. obs_source: a function returning this
    run's fresh observations {stid: df} (the same download the station pages use), or
    None to use the saved data. cover: (title, table header, table rows) for the PCMV -
    Hourly cover: a larger, closer map without the forecast grid, over that table."""
    box = [0.06, 0.335, 0.88, 0.565] if cover else MAP_BOX
    stations = [(name, elev, sid, *_station_latlon(sid)) for name, elev, sid in site.stations]
    at_station = {pt.stid for pt in site.points if pt.stid}
    free_points = [pt for pt in site.points if not pt.stid]
    lats = [s[3] for s in stations] + [pt.lat for pt in free_points]
    lons = [s[4] for s in stations] + [pt.lon for pt in free_points]

    # map frame: everything plus padding, widened to the map box's shape
    lat0 = (min(lats) + max(lats)) / 2
    km_lat, km_lon = 111.32, 111.32 * np.cos(np.radians(lat0))
    w_km = max((max(lons) - min(lons)) * km_lon + 2 * MAP_PAD_KM, 6 if cover else MAP_MIN_KM)
    h_km = (max(lats) - min(lats)) * km_lat + 2 * MAP_PAD_KM
    shape = (box[2] * PAGE[0]) / (box[3] * PAGE[1])
    w_km, h_km = max(w_km, h_km * shape), max(h_km, w_km / shape)
    cx, cy = (min(lons) + max(lons)) / 2, lat0
    X0, X1 = cx - w_km / 2 / km_lon, cx + w_km / 2 / km_lon
    Y0, Y1 = cy - h_km / 2 / km_lat, cy + h_km / 2 / km_lat

    cells = {}
    rows = []
    groups = {}
    fresh = {}
    if obs_source is not None:
        try:
            fresh = obs_source()
        except Exception as e:
            print(f"  station map: no fresh readings ({e}); using saved data", file=sys.stderr)
    readings = {sid: latest_reading(sid, rep.generated, fresh.get(sid))
                for _, _, sid, _, _ in stations}
    times = [rd["time"] for rd in readings.values() if rd and not rd["old"]]
    any_old = any(rd and rd["old"] for rd in readings.values())
    if times:
        when = (f"{max(times):%H:%M %Z}" if min(times) == max(times)
                else f"{min(times):%H:%M}–{max(times):%H:%M %Z}")
        obs_note = (f"Wind barbs and temperatures: latest station readings ({when})"
                    + (" · gray: a station's last reading is older (time shown)" if any_old
                       else " · barb points into the wind; knots: half 5, full 10, pennant 50"))
    elif any_old:
        obs_note = ("Wind barbs and temperatures: no current station readings; gray shows "
                    "each station's last reading (time shown)")
    else:
        obs_note = "No recent station readings for wind barbs and temperatures"

    def group_color(name):
        g = name.split(" - ")[0] if " - " in name else ""
        if g not in groups:
            groups[g] = MAP_COLORS[len(groups) % len(MAP_COLORS)]
        return groups[g]

    fig = plt.figure(figsize=PAGE, dpi=MAP_DPI)  # images are stored at the figure's dpi
    if cover:
        fig.text(0.06, 0.955, cover[0], fontsize=15, weight="bold", color=C_TEXT)
        fig.text(0.06, 0.937, obs_note + "\nContours every 40 ft (heavier every 200 ft, labeled every "
                 "1,000 ft)", fontsize=7.2, color=C_MUTED, va="top")
    else:
        fig.text(0.06, 0.955, f"Station map — {site.title}", fontsize=15, weight="bold", color=C_TEXT)
        fig.text(0.06, 0.937, "Weather stations and NWS forecast points on shaded terrain · contours every "
                 "40 ft (heavier every 200 ft, labeled every 1,000 ft)\n"
                 "Dashed squares: the 2.5 km NWS forecast grid cells the forecasts come from "
                 "(NWS grid X,Y)\n" + obs_note, fontsize=7.2, color=C_MUTED, va="top")
    ax = fig.add_axes(box)
    ax.imshow(_terrain_image(X0, X1, Y0, Y1, km_lon), extent=[X0, X1, Y0, Y1],
              origin="upper", interpolation="none", zorder=0)

    labels = []
    barbs = []  # (lon, lat, bearing) so labels keep clear of the barbs
    for name, elev, sid, lat, lon in stations:
        cell = "—"
        try:
            if not cover:
                cell, ring = nws_cell(lat, lon)
                cells[cell] = ring
        except Exception as e:
            print(f"  no NWS grid cell for {sid}: {e}", file=sys.stderr)
            cell = "—"
        col = group_color(name)
        ax.scatter(lon, lat, marker="^", s=70, color=col, ec="white", lw=0.8, zorder=5)
        if sid in at_station:
            ax.scatter(lon, lat, marker="o", s=230, facecolors="none", ec="#111111", lw=1.0, zorder=4)
        rd = readings.get(sid)
        line = ""
        if rd:
            if rd["wind"] is not None:
                kt = rd["wind"] / 1.15078
                b = np.radians(rd["wdir"] if rd["wdir"] is not None else 0)
                u, v = -kt * np.sin(b), -kt * np.cos(b)  # vector the wind blows toward
                ax.barbs([lon], [lat], [u], [v], length=7.5, lw=0.9,
                         color="#9a9a9a" if rd["old"] else "#111111",
                         sizes=dict(emptybarb=0.18), zorder=5.5)
                barbs.append((lon, lat, b if kt >= 1 else None))
            line = "\n" + "  ".join(x for x in (
                f"{rd['temp']:.0f}°F" if rd["temp"] is not None else "", _wind_words(rd)) if x)
            if rd["old"]:
                line += f"\n(reading from {rd['time']:%I %p %a})".replace("from 0", "from ")
        labels.append((lon, lat, f"{name}\n{elev:,} ft{line}", col))
        rows.append((name, sid, f"{elev:,}", f"{lat:.4f}, {lon:.4f}", cell.split()[-1],
                     "report page + archive" if sid in at_station
                     else "archive" if site.archive_station_forecasts else "—"))
    for pt in free_points:
        try:
            cell, ring = nws_cell(pt.lat, pt.lon)
            cells[cell] = ring
        except Exception as e:
            print(f"  no NWS grid cell for {pt.label}: {e}", file=sys.stderr)
            cell = "—"
        ax.scatter(pt.lon, pt.lat, marker="o", s=60, color="white", ec="#111111", lw=1.2, zorder=5)
        labels.append((pt.lon, pt.lat, f"{pt.label} forecast\n{pt.elev:,} ft", "#111111"))
        rows.append((f"{pt.label} (forecast point)", "—", f"{pt.elev:,}",
                     f"{pt.lat:.4f}, {pt.lon:.4f}", cell.split()[-1], "report page + archive"))

    for cell, ring in cells.items():
        ax.add_patch(plt.Polygon(ring, closed=True, fill=False, ls=(0, (4, 3)), lw=0.8,
                                 ec="#333333", alpha=0.7, zorder=2))
        top = sorted(ring[:-1], key=lambda q: -q[1])[:2]
        ax.text((top[0][0] + top[1][0]) / 2, (top[0][1] + top[1][1]) / 2 - 0.0015,
                cell.split()[-1], fontsize=5.3, color="#333333", ha="center", va="top",
                alpha=0.85, zorder=2, clip_on=True,
                path_effects=[patheffects.withStroke(linewidth=1.5, foreground="white", alpha=0.7)])

    ax.set_xlim(X0, X1)
    ax.set_ylim(Y0, Y1)
    ax.set_aspect(1 / np.cos(np.radians(lat0)))
    ax.tick_params(labelsize=6, colors=C_MUTED)
    ax.xaxis.set_major_formatter(lambda v, _: f"{abs(v):.2f}°W")
    ax.yaxis.set_major_formatter(lambda v, _: f"{v:.2f}°N")
    halo = [patheffects.withStroke(linewidth=2.2, foreground="white")]
    km = 1 / km_lon  # 2 km scale bar, north arrow
    sx, sy = X0 + 0.04 * (X1 - X0), Y0 + 0.045 * (Y1 - Y0)
    for i in range(2):
        ax.add_patch(plt.Rectangle((sx + i * km, sy), km, 0.008 * (Y1 - Y0),
                                   fc="#222222" if i == 0 else "white", ec="#222222", lw=0.6, zorder=7))
    ax.text(sx, sy + 0.014 * (Y1 - Y0), "0", fontsize=5.5, ha="center", zorder=7, path_effects=halo)
    ax.text(sx + 2 * km, sy + 0.014 * (Y1 - Y0), "2 km  (1.2 mi)", fontsize=5.5, zorder=7,
            path_effects=halo)
    nx = X1 - 0.04 * (X1 - X0)
    ax.annotate("N", xy=(nx, Y1 - 0.05 * (Y1 - Y0)), xytext=(nx, Y1 - 0.14 * (Y1 - Y0)),
                ha="center", fontsize=8, weight="bold", zorder=7,
                arrowprops=dict(arrowstyle="-|>", color="#222222", lw=1.2))
    fig.canvas.draw()  # positions, so labels can avoid each other and the markers
    rend = fig.canvas.get_renderer()
    pt = fig.dpi / 72  # display pixels per point
    avoid = []
    for lon, lat, *_ in labels:
        x, y = ax.transData.transform((lon, lat))
        avoid.append(mtransforms.Bbox([[x - 5 * pt, y - 5 * pt], [x + 5 * pt, y + 5 * pt]]))
    for lon, lat, b in barbs:  # the staff runs from the station toward where wind comes from
        x, y = ax.transData.transform((lon, lat))
        L = 7.5 * pt if b is not None else 3 * pt
        ex, ey = (x + L * np.sin(b), y + L * np.cos(b)) if b is not None else (x, y)
        avoid.append(mtransforms.Bbox([[min(x, ex) - 3 * pt, min(y, ey) - 3 * pt],
                                       [max(x, ex) + 3 * pt, max(y, ey) + 3 * pt]]))
    _place_labels(ax, labels, avoid)

    lg = fig.add_axes([0.06, 0.255 if cover else 0.342, 0.88, 0.05])
    lg.axis("off")
    x, y1, y2 = 0.0, 0.78, 0.6 if cover else 0.22  # row 1: markers; row 2: wind barb key
    for g, col in ({} if cover else groups).items():
        lg.scatter([x + 0.01], [y1], marker="^", s=55, color=col, ec="white", lw=0.8)
        lg.text(x + 0.025, y1, f"{MAP_GROUPS.get(g, g) + ' s' if g else 'S'}tation",
                fontsize=6.8, va="center")
        x += 0.24
    if at_station:
        lg.scatter([x + 0.01], [y1], marker="o", s=150, facecolors="none", ec="#111111", lw=1)
        lg.text(x + 0.025, y1, "forecast page in the report", fontsize=6.8, va="center")
    # barb key: winds from the west, so each staff points left from its dot
    lg.text(0.0, y2, "Wind barbs (knots):", fontsize=6.8, va="center", weight="bold")
    x = 0.19
    for kt, txt in [(0, "calm"), (5, "5 kt (half barb)"), (10, "10 kt (full barb)"),
                    (25, "25 kt"), (50, "50 kt (pennant)")]:
        bx = x + (0.0 if kt == 0 else 0.035)
        lg.barbs([bx], [y2], [kt], [0], length=7.5, lw=0.9, color="#111111",
                 sizes=dict(emptybarb=0.18), clip_on=False)
        lg.text(bx + 0.012, y2, txt, fontsize=6.6, va="center")
        x += 0.07 if kt == 0 else 0.165 if kt in (5, 10) else 0.1
    lg.text(1.0, y2, "1 kt = 1.15 mph", fontsize=6.3, va="center", ha="right", color=C_MUTED)
    lg.set_xlim(0, 1)
    lg.set_ylim(0, 1)

    tb = fig.add_axes([0.06, 0.01 if cover else 0.1, 0.88, 0.24])
    tb.axis("off")
    xs = [0.0, 0.33, 0.43, 0.53, 0.72, 0.84]
    heads = ["Location", "ID", "Elev (ft)", "Lat, lon", "NWS grid cell", "Forecast saved as"]
    if cover:
        xs, heads, rows = [0.0, 0.2, 0.3, 0.39, 0.48, 0.57, 0.74, 0.86], cover[1], cover[2]
    for xx, h in zip(xs, heads):
        tb.text(xx, 0.96, h, fontsize=7.2, weight="bold", va="top")
    tb.plot([0, 1], [0.9, 0.9], color="#bbbbbb", lw=0.6)
    for i, r in enumerate(rows):
        for xx, v in zip(xs, r):
            tb.text(xx, 0.85 - i * 0.095, v, fontsize=6.8, va="top",
                    color=C_TEXT if xx == 0 else C_MUTED)
    tb.set_xlim(0, 1)
    tb.set_ylim(0, 1)
    fig.text(0.06, 0.04 if cover else 0.075,
             f"Terrain: AWS Terrain Tiles (USGS 3DEP-based), zoom {TERRAIN_ZOOM} (~7 m), lightly "
             "smoothed for contours." + ("" if cover else "  Grid cells: api.weather.gov."),
             fontsize=6, color=C_MUTED)
    rep.save(fig, section)
    rep.jpeg_pages.append(rep.page_no)


# --------------------------------------------------------------------------- title + contents
def title_page(rep: Report, site: Site, days: int, statuses: list[tuple[str, str]],
               subtitle: str = "Comprehensive weather report", window: str | None = None,
               sources: list[str] | None = None) -> list:
    """Title page(s): contents, source status and sources. Runs onto more pages when the
    list is too long; contents page numbers count every title page."""
    figs = [plt.figure(figsize=PAGE)]
    fig = figs[0]
    BOTTOM = 0.05
    fig.text(0.06, 0.90, site.title, fontsize=24, weight="bold", color=C_TEXT)
    fig.text(0.06, 0.862, subtitle, fontsize=15, color=C_MUTED)
    fig.text(0.06, 0.832, f"Generated {rep.generated:%A, %B %d %Y at %H:%M %Z}  ·  "
                          + (window or f"history window: last {days} days"), fontsize=9,
             color=C_MUTED)
    y = 0.78
    fig.text(0.06, y, "Contents", fontsize=12, weight="bold"); y -= 0.03
    page_refs = []  # filled in once the number of title pages is known
    for name, page in rep.toc:
        label = fig.text(0.08, y, name, fontsize=10)
        page_refs.append((label, fig.text(0.80, y, "", fontsize=10, ha="right",
                                          color=C_MUTED), page))
        y -= 0.024
    y -= 0.03
    fig.text(0.06, y, "Source status", fontsize=12, weight="bold"); y -= 0.03
    for name, st in statuses:
        fig.text(0.08, y, name, fontsize=9)
        fig.text(0.46, y, st, fontsize=9, color=C_COOL if st == "ok" else C_WARM)
        y -= 0.022
    y -= 0.03
    ids = "|".join(sid for _, _, sid in site.stations)
    srcs = sources or ([UAC_URL, f"{UAC_EXPLORER} (avalanches, {AVY_REGION})", AFD_URL]
            + [p.url for p in site.points]
            + [f"{PLUME_PAGE}?t={m}&d=PL&r={site.plume_station}" for m in PLUME_MODELS]
            + ([NCEI_DATA] if site.coop else [])
            + [f"{WRH_TIMESERIES}?site={ids}&hourly=true&hours=720",
               "https://api.synopticdata.com/v2 (fallback)",
               "https://api.weather.gov (station observations, fallback)",
               f"{GOES_BUCKET} (GOES-18 cloud optical depth {GOES_COD}, sunlight {GOES_DSR})",
               f"{TERRAIN_TILES} (station map terrain)"])
    if y - 0.025 - 0.018 * min(3, len(srcs)) < BOTTOM:  # don't strand the heading
        fig = plt.figure(figsize=PAGE); figs.append(fig); y = 0.93
    fig.text(0.06, y, "Sources", fontsize=12, weight="bold"); y -= 0.025
    for s in srcs:
        if y < BOTTOM:
            fig = plt.figure(figsize=PAGE); figs.append(fig); y = 0.93
            fig.text(0.06, y, "Sources (cont.)", fontsize=12, weight="bold"); y -= 0.025
        fig.text(0.08, y, s[:115], fontsize=6.8, color=C_MUTED, family="monospace"); y -= 0.018
    for label, txt, page in page_refs:
        txt.set_text(f"p. {page + len(figs)}")
        for t in (label, txt):  # clickable; link_contents() turns these into page jumps
            t.set_url(f"{TOC_LINK}{page + len(figs)}")
    return figs


TOC_LINK = "#report-page-"


def link_contents(path: str, jpeg_pages: list[int] = ()):
    """matplotlib can only write web links, so the contents entries are written as
    '#report-page-N' links and rewritten here into jumps to page N of the same PDF.
    Images on `jpeg_pages` (1-based) are re-stored as JPEG: matplotlib only writes
    lossless images, which for the shaded-terrain map is several MB."""
    try:
        from pypdf import PdfReader, PdfWriter
        from pypdf.generic import ArrayObject, NameObject
    except ImportError:
        print("pypdf not installed; contents entries won't be clickable", flush=True)
        return
    writer = PdfWriter(clone_from=PdfReader(path))
    pages, changed = writer.pages, 0
    for page in pages:
        for ref in page.get("/Annots") or []:
            annot = ref.get_object()
            uri = str(annot.get("/A", {}).get("/URI", ""))
            if not uri.startswith(TOC_LINK):
                continue
            n = int(uri[len(TOC_LINK):]) - 1
            if not 0 <= n < len(pages):
                continue
            del annot["/A"]
            annot[NameObject("/Dest")] = ArrayObject(
                [pages[n].indirect_reference, NameObject("/Fit")])
            changed += 1
    for n in jpeg_pages:
        for img in pages[n - 1].images:
            img.replace(img.image.convert("RGB"), quality=MAP_JPEG_QUALITY)
            changed += 1
    if changed:
        tmp = path + ".links.pdf"
        with open(tmp, "wb") as f:
            writer.write(f)
        os.replace(tmp, path)


# --------------------------------------------------------------------------- PCMV - Hourly
HOURLY_TITLE = "PCMV - Hourly"
HOURLY_PDF = "pcmv-hourly.pdf"      # fixed name on the website
HOURLY_HOURS = 25                   # readings shown: now and the 24 hours before
HOURLY_STATIONS = [("PC - TRAMWAY", 8640, "PCMSTR"), ("PC - LIMELITE", 9040, "PCLML"),
                   ("PC - SUMMIT", 9300, "PCT"), ("PC - JUPITER", 10015, "PKC")]  # low to high


def _hourly_obs() -> dict[str, pd.DataFrame]:
    """The last two days for each station, with humidity, one row per clock hour (hours
    without a reading are blank): weather.gov's table, else the NWS API."""
    ids = [sid for _, _, sid in HOURLY_STATIONS]
    try:
        got = {k: v for k, v in scrape_wrh(ids, 1, rh=True).items() if not v.empty}
    except Exception as e:
        print(f"  weather.gov scraping unavailable ({e})", file=sys.stderr)
        got = {}
    for sid in ids:
        if sid not in got:
            try:
                df = nws_observations(sid, 2, rh=True)
                if not df.empty:
                    got[sid] = df
            except Exception as e:
                print(f"  NWS API failed for {sid}: {e}", file=sys.stderr)
    out = {}
    for sid, df in got.items():
        df = df.copy()
        df.index = df.index.tz_convert("UTC").floor("h")
        df = df[~df.index.duplicated(keep="first")]  # the reading nearest the hour
        out[sid] = df.asfreq("h").tz_convert(TZ)
    return out


def _hourly_page(rep: Report, name: str, subtitle: str, obs: dict, hours: pd.DatetimeIndex, draw,
                 stations=HOURLY_STATIONS, footnote: str = "", max_step: float = 0.32, finish=None):
    """One portrait page with a panel per station, all on the same hours. draw(fig, rect,
    df) fills one panel and returns its bottom axes, or a note when there's nothing to draw.
    finish(fig), if given, runs once every panel is drawn and gets the footnote's space."""
    fig = plt.figure(figsize=PAGE)
    header(fig, f"{HOURLY_TITLE}: {name}", subtitle)
    top, bottom = 0.91, 0.05
    if footnote or finish:
        bottom += 0.035
    step = min((top - bottom) / max(len(stations), 1), max_step)
    if footnote:
        fig.text(0.07, top - len(stations) * step - 0.004, footnote, fontsize=7.8, color=C_MUTED, va="top")
    for i, (label, elev, sid) in enumerate(stations):
        y1 = top - i * step
        fig.text(0.07, y1 - 0.004, f"{label}  ({elev:,} ft)", fontsize=10.5, weight="bold",
                 color=C_TEXT, va="top")
        df = obs.get(sid)
        df = df.reindex(hours) if df is not None else pd.DataFrame()
        rect = [0.07, y1 - step + 0.030, 0.88, step - 0.056]
        note = draw(fig, rect, df, y1 - 0.004)
        if isinstance(note, str):
            fig.text(0.51, y1 - step / 2, note, ha="center", va="center", fontsize=9, color=C_MUTED)
            continue
        for ax in fig.axes:
            if ax.get_gid() == "new":
                ax.set_gid(None)
                ax.set_xlim(hours[0] - pd.Timedelta(minutes=40), hours[-1] + pd.Timedelta(minutes=40))
                ax.set_xticks(hours[::2] if len(hours) % 2 else hours[1::2])
                ax.xaxis.set_major_formatter(mdates.DateFormatter("%H", tz=TZ))
                ax.tick_params(labelsize=7, length=2)
                ax.tick_params(axis="x", labelbottom=ax is note)
                for h in hours[1:]:
                    if h.hour == 0:  # midnight
                        ax.axvline(h, color="#8a8a8a", lw=0.8, ls="--", zorder=1)
                        if ax is note:
                            ax.annotate(f"{h:%a %b} {h.day}", (h, 0), xycoords=("data", "axes fraction"),
                                        xytext=(3, 3), textcoords="offset points", fontsize=6.5,
                                        color=C_MUTED, zorder=9, path_effects=[
                                            patheffects.withStroke(linewidth=2, foreground="white")])
    if finish:
        finish(fig)
    rep.save(fig, section=name)


def _hour_values(ax, s: pd.Series, color, dy: float, fmt="{:.0f}", size=6.8):
    for t, v in s.dropna().items():
        ax.annotate(fmt.format(v), (t, v), xytext=(0, dy), textcoords="offset points", ha="center",
                    va="bottom" if dy > 0 else "top", fontsize=size, color=color, zorder=8,
                    path_effects=[patheffects.withStroke(linewidth=1.8, foreground="white")])


def _hourly_now(fig, y, text):
    fig.text(0.95, y, text, fontsize=8.5, color=C_TEXT, ha="right", va="top")


def _latest(df: pd.DataFrame, col: str):
    """(row, 'HH:MM') of the newest hour that has `col`."""
    r = df.dropna(subset=[col])
    return r.iloc[-1], f"{r.index[-1]:%H:%M}"


def _hourly_temp(fig, rect, df, y_top):
    if df.empty or df.temp.isna().all():
        return "No temperature readings in the last 24 hours"
    x, y, w, h = rect
    ax = fig.add_axes([x, y + h * 0.36, w, h * 0.64], gid="new")
    ax.plot(df.index, df.temp, color=C_WARM, lw=1.6, marker="o", ms=2.6)
    lo, hi = df.temp.min(), df.temp.max()
    pad = max(hi - lo, 8) * 0.22
    ax.set_ylim(lo - pad * 0.6, hi + pad * 1.4)
    if ax.get_ylim()[0] < 32 < ax.get_ylim()[1]:
        ax.axhline(32, color=C_COOL, lw=0.9, ls=":", zorder=1)
    _hour_values(ax, df.temp, C_WARM, 4)
    ax.set_ylabel("Temp °F", fontsize=7.5)
    ax2 = fig.add_axes([x, y, w, h * 0.29], gid="new")
    rh = df.rh if "rh" in df else pd.Series(np.nan, index=df.index)
    ax2.set_axisbelow(True)
    ax2.bar(rh.index, rh, width=0.7 / 24, color=C_COOL, alpha=0.35)
    ax2.set_ylim(0, 135)
    ax2.set_yticks([0, 50, 100])
    _hour_values(ax2, rh, "#1f6584", 1.5)
    ax2.set_ylabel("RH %", fontsize=7.5)
    r, at = _latest(df, "temp")
    now = f"{at}: {r.temp:.0f}°F"
    if "rh" in r and np.isfinite(r.rh):
        now += f", {r.rh:.0f}% RH"
    _hourly_now(fig, y_top, f"{now}   ·   24 h low {lo:.0f}°, high {hi:.0f}°")
    return ax2


def _hourly_wind(fig, rect, df, y_top):
    if df.empty or df.wind.isna().all():
        return "No wind readings in the last 24 hours"
    x, y, _, h = rect
    ax = fig.add_axes([x, y, 0.655, h], gid="new")
    wind_rose(fig.add_axes([0.765, y + 0.004, 0.185, h - 0.018], projection="polar"), df, compact=True)
    ax.plot(df.index, df.gust, color=C_GUST, lw=1.3, marker="o", ms=2.2, label="Gust")
    ax.plot(df.index, df.wind, color=C_WIND, lw=1.8, marker="o", ms=2.6, label="Mean wind")
    peak = np.nanmax([df.wind.max(), df.gust.max(), 10])
    ax.set_ylim(-peak * 0.12, peak * 1.42)  # room for value labels below and compasses above
    ax.set_yticks([t for t in ax.get_yticks() if 0 <= t <= peak * 1.1])
    _hour_values(ax, df.gust, "#a9540c", 4)
    _hour_values(ax, df.wind, "#2f6690", -4)
    wind_dir_glyphs(ax, df.index, df.wdir.where(df.wind > 0).to_numpy(float), y=0.93, size=75)
    ax.set_ylabel("mph", fontsize=7.5)
    r, at = _latest(df, "wind")
    now = f"{at}: "
    if np.isfinite(r.wdir) and r.wind > 0:
        now += list(COMPASS)[int(round(r.wdir / 22.5)) % 16] + " "
    now += f"{r.wind:.0f} mph" + (f", gust {r.gust:.0f}" if np.isfinite(r.gust) else "")
    if df.gust.notna().any():
        now += f"   ·   24 h peak gust {df.gust.max():.0f} at {df.gust.idxmax():%H:%M}"
    _hourly_now(fig, y_top, now)
    return ax


def _hourly_roses(fig):
    """Put the wind page's roses on one scale, set by the busiest direction of any station,
    and add their shared speed key."""
    roses = [a for a in fig.axes if a.name == "polar" and a.patches]
    if not roses:
        return
    top = max(20, *(a.get_ylim()[1] / 1.08 for a in roses))
    step = 10 if top <= 30 else 20 if top <= 80 else 25
    ring = int(np.ceil(top / step)) * step
    lim = ring if ring - top < step / 2 else top * 1.04
    ticks = [v for v in range(step, ring + 1, step) if v <= lim]
    for a in roses:
        a.set_ylim(0, lim)
        a.set_yticks(ticks, [f"{v}%" for v in ticks])
    fig.legend([plt.Rectangle((0, 0), 1, 1, color=c) for c in ROSE_COLORS],
               [f"{lo}–{hi:.0f}" if np.isfinite(hi) else f"{lo}+" for lo, hi in ROSE_BINS],
               title="Wind roses: share of the last 24 hourly readings from each direction, shaded by "
                     "mean wind (mph); all on the same scale",
               loc="lower center", bbox_to_anchor=(0.5, 0.03), ncol=len(ROSE_BINS), fontsize=7.5,
               title_fontsize=7.8, frameon=False)


BOARD_NOISE = 0.15     # the new-snow sensor wobbles about 0.1 in; smaller gains count as none
BOARD_CLEARED = 0.3    # a drop of at least this, to nearly nothing, means the board was cleared


def board_snowfall(board: pd.Series) -> tuple[pd.Series, pd.Series]:
    """(snowfall per hour, cleared?) from the hourly new-snow board readings. Snowfall is the
    gain since the hour before; blank for an hour when the board was cleared (what fell in it
    can't be told) or when either reading is missing."""
    gain = board.diff()
    cleared = (gain <= -BOARD_CLEARED + 1e-6) & (board <= 0.2 + 1e-6)
    fall = gain.where(gain >= BOARD_NOISE, 0.0).where(gain.notna() & ~cleared)
    return fall, cleared


def _hourly_depth(fig, rect, df, y_top):
    if df.empty:
        return "No readings in the last 24 hours"
    if "depth" not in df or df.depth.isna().all():
        return "No snow depth readings in the last 24 hours"
    x, y, w, h = rect
    ax = fig.add_axes([x, y + h * 0.64, w, h * 0.36], gid="new")
    lo, hi = df.depth.min(), df.depth.max()
    pad = max(hi - lo, 3) * 0.3
    ax.set_ylim(max(0, lo - pad), hi + pad)
    ax.fill_between(df.index, ax.get_ylim()[0], df.depth, color=C_COOL, alpha=0.15, lw=0)
    ax.plot(df.index, df.depth, color=C_COOL, lw=1.8, marker="o", ms=2.6)
    _hour_values(ax, df.depth, "#1f6584", 4, "{:.1f}", 6.4)
    ax.set_ylabel("Total depth, in", fontsize=7.5)

    board = df.board if "board" in df else pd.Series(np.nan, index=df.index)
    fall, cleared = board_snowfall(board)
    ax2 = fig.add_axes([x, y + h * 0.31, w, h * 0.27], gid="new")
    ax2.fill_between(df.index, 0, board, color=C_DIR, alpha=0.15, lw=0)
    ax2.plot(df.index, board, color=C_DIR, lw=1.6, marker="o", ms=2.4)
    ax2.set_ylim(0, max(board.max() if board.notna().any() else 0, 1) * 1.3)
    _hour_values(ax2, board, "#64418f", 4, "{:.1f}", 6.4)
    ax2.set_ylabel("New snow, in", fontsize=7.5)
    ax3 = fig.add_axes([x, y, w, h * 0.25], gid="new")
    ax3.set_axisbelow(True)
    ax3.bar(fall.index, fall, width=0.7 / 24, color=C_MEAN, alpha=0.8)
    ax3.set_ylim(0, max(fall.max() if fall.notna().any() else 0, 1) * 1.3)
    _hour_values(ax3, fall[fall > 0], C_MEAN, 1.5, "{:.1f}", 6.8)
    for t in cleared.index[cleared]:
        ax3.annotate("cleared", (t, 0), xytext=(0, 3), textcoords="offset points", rotation=90,
                     ha="center", va="bottom", fontsize=6, color=C_MUTED)
    ax3.set_ylabel("Snowfall, in/h", fontsize=7.5)
    if board.isna().all():
        for a in (ax2, ax3):
            a.text(0.5, 0.5, "no new-snow readings", transform=a.transAxes, ha="center", va="center",
                   fontsize=8, color=C_MUTED)
    d = df.depth.dropna()
    span = round((d.index[-1] - d.index[0]).total_seconds() / 3600)
    now = f"{d.index[-1]:%H:%M}: {d.iloc[-1]:.1f} in deep ({d.iloc[-1] - d.iloc[0]:+.1f} in {span} h)"
    if board.notna().any():
        now += f"  ·  {board.dropna().iloc[-1]:.1f} in new"
    if fall.max() > 0:
        now += f"  ·  peak {fall.max():.1f} in/h at {fall.idxmax():%H:%M}"
    _hourly_now(fig, y_top, now)
    return ax3


def _hourly_cover(rep: Report, obs: dict):
    """Cover page: the station map with each station's current wind and temperature."""
    fresh, rows = {}, []
    for name, elev, sid in HOURLY_STATIONS:
        df = obs.get(sid)
        if df is None:
            rows.append((name, f"{elev:,}", "no readings"))
            continue
        # Part of the newest hour can arrive late: if it has no wind yet, use the hour before
        df = df.dropna(subset=["temp", "wind"], how="all")
        if len(df) > 1 and pd.isna(df.wind.iloc[-1]) and pd.notna(df.wind.iloc[-2]):
            df = df.iloc[:-1]
        fresh[sid] = df
        if df.empty:
            rows.append((name, f"{elev:,}", "no readings"))
            continue
        r = df.iloc[-1]
        val = lambda k, f: f.format(r[k]) if k in r and pd.notna(r[k]) else "—"
        wind = "—"
        if pd.notna(r.wind):
            wind = _wind_words({"wind": r.wind, "gust": None if pd.isna(r.gust) else r.gust,
                                "wdir": None if pd.isna(r.wdir) else r.wdir})
        rows.append((name, f"{elev:,}", f"{df.index[-1]:%H:%M}", val("temp", "{:.0f}°F"),
                     val("rh", "{:.0f}%"), wind, val("depth", "{:.1f} in"), val("board", "{:.1f} in")))
    site = Site(key="hourly", title=HOURLY_TITLE, file_prefix="pcmv_hourly", points=[],
                plume_station="", plume_name="", stations=HOURLY_STATIONS, history_label="")
    station_map_section(rep, site, "Current conditions", lambda: fresh, cover=(
        f"{HOURLY_TITLE}: Current conditions",
        ["Station", "Elev (ft)", "Time", "Temp", "RH", "Wind", "Snow depth", "New snow"], rows))


def build_hourly(now: dt.datetime, outdir: str, site_dir: str = "") -> str:
    """The PCMV - Hourly PDF: a cover map, then temperature with humidity, wind, and snow depth for the last
    24 hours, a page each (snow: depth, new snow, snowfall per hour). site_dir: also write it there under its fixed name, with
    hourly.json (when it was built) for the web page's card."""
    obs = _hourly_obs()
    if not obs:
        sys.exit("No station returned any readings; hourly report not written")
    # Same hours for every station, ending at the newest reading of any of them
    end = min(max(df.index.max() for df in obs.values()), pd.Timestamp(now).floor("h"))
    hours = pd.date_range(end=end.tz_convert("UTC"), periods=HOURLY_HOURS, freq="h").tz_convert(TZ)
    span = f"Hourly readings, {hours[0]:%a %H:%M} to {hours[-1]:%a %H:%M %Z}"
    out = os.path.join(outdir, f"pcmv_hourly_{now:%Y%m%d_%H%M}.pdf")
    with PdfPages(out) as pdf:
        rep = Report(pdf, generated=now, label=HOURLY_TITLE)
        try:
            _hourly_cover(rep, obs)
        except Exception as e:  # e.g. terrain download down: the readings still go out
            traceback.print_exc()
            plt.close("all")
            error_page(rep, "Current conditions map", f"{type(e).__name__}: {e}")
        _hourly_page(rep, "Temperature and humidity",
                     f"{span}  ·  line: temperature  ·  bars: relative humidity", obs, hours, _hourly_temp)
        _hourly_page(rep, "Wind", f"{span}  ·  blue: mean wind  ·  orange: gust  ·  "
                     "compass wedge: where the wind comes from", obs, hours, _hourly_wind,
                     max_step=0.205, finish=_hourly_roses)
        # weather.gov only lists a depth column for stations with a snow sensor
        snow = [st for st in HOURLY_STATIONS if "depth" in obs.get(st[2], ())]
        none = [n for n, _, sid in HOURLY_STATIONS if sid in obs and "depth" not in obs[sid]]
        foot = ("New snow: the new-snow board's reading, back to zero when it is cleared.  Snowfall: "
                f"its gain since the hour\nbefore (under {BOARD_NOISE:.2f} in counts as none; blank for an "
                "hour when the board was cleared).")
        if none:
            foot += f"\nNo snow sensor data from {' or '.join(none)}."
        _hourly_page(rep, "Snow", f"{span}  ·  total depth, new snow and snowfall per hour",
                     obs, hours, _hourly_depth, snow, foot, max_step=0.43)
        pdf.infodict()["Title"] = HOURLY_TITLE
    link_contents(out, rep.jpeg_pages)  # stores the map as JPEG
    missing = [n for n, _, sid in HOURLY_STATIONS if sid not in obs]
    print(f"Wrote {out}" + (f" (no data: {', '.join(missing)})" if missing else ""))
    if site_dir:
        os.makedirs(site_dir, exist_ok=True)
        shutil.copy2(out, os.path.join(site_dir, HOURLY_PDF))
        with open(os.path.join(site_dir, "hourly.json"), "w", encoding="utf-8") as f:
            json.dump({"generated": now.isoformat(), "latest": end.isoformat(), "missing": missing}, f)
    return out


# --------------------------------------------------------------------------- main
def write_report(site: Site, sections: list, out: str, now: dt.datetime, doc_title: str,
                 make_title) -> list[tuple[str, str]]:
    """Run each (name, fn) section into a PDF with a title page listing the contents.
    matplotlib can't insert pages, so pass 1 collects the contents and pass 2 writes the
    final file; downloads are cached, so nothing is fetched twice. A failing section
    becomes an error page; the rest still build. Returns [(section, status)]."""
    def build(path, statuses_in=None, toc_in=None):
        statuses = []
        with PdfPages(path) as pdf:
            rep = Report(pdf, generated=now, label=doc_title)
            if toc_in is not None:
                rep.toc = toc_in
                for fig in make_title(rep, statuses_in):
                    rep.save(fig)
                rep.toc = []
            for name, fn in sections:
                print(f"- [{site.key}] {name} ...", flush=True)
                try:
                    statuses.append((name, fn(rep) or "ok"))
                except Exception as e:
                    traceback.print_exc()
                    error_page(rep, name, f"{type(e).__name__}: {e}", section=name)
                    statuses.append((name, f"failed: {type(e).__name__}"))
            d = pdf.infodict()
            d["Title"] = doc_title
            d["CreationDate"] = now
        build.jpeg_pages = rep.jpeg_pages
        return rep.toc, statuses

    tmp = out + ".tmp.pdf"
    toc, statuses = build(tmp)
    os.remove(tmp)
    build(out, statuses_in=statuses, toc_in=toc)
    link_contents(out, build.jpeg_pages)
    print(f"Wrote {out}\n")
    return statuses


def season_start_date(today: dt.date, mmdd: str = "10-23") -> dt.date:
    """Start of the current season: the most recent MM-DD on or before today."""
    m, d = map(int, mmdd.split("-"))
    start = dt.date(today.year, m, d)
    return start if start <= today else dt.date(today.year - 1, m, d)


def build_season_report(site: Site, start: dt.date, now: dt.datetime, outdir: str,
                        overrides: dict[str, str] | None = None) -> str:
    """Season-to-date history report for one area: the snow page, every station
    page and the season's avalanches, from `start` to today. Station data comes only from
    the saved files in data/ (no scraping), so it can run locally any time; the snow
    page's co-op readings and the avalanche page come from NCEI and the UAC. No forecasts.
    Writes reports/<area>_season_report_<start>_<today>.pdf and returns its path.

    Run it with:  python weather_report.py --season          (all three areas)
                  python weather_report.py --season --site pc
    """
    today = now.date()
    days = (today - start).days + 1  # calendar days in the season so far, today included
    period = f"season {start:%b %d} – {today:%b %d %Y}"
    out = os.path.join(outdir, f"{site.key}_season_report_{start:%Y%m%d}_{today:%Y%m%d}.pdf")
    sections = []
    if site.snow_stations:
        sections.append(("Snow history", lambda r: snow_section(r, site, days - 1)))
    sections.append((f"History: {site.history_label}",
                     lambda r: station_section(r, site, None, days, overrides or {},
                                               saved_only=True, period=period,
                                               recent_panels=False)))
    sections.append(("Avalanches this season (UAC)",
                     lambda r: avalanche_activity_section(
                         r, days - 1,
                         title=f"Avalanches This Season ({start:%b %d} – {today:%b %d})",
                         section="Avalanches this season (UAC)")))
    sections.append(("Avalanche activity by week (UAC)",
                     lambda r: avalanche_heatmap_section(r, start)))
    sections.append(("Station map", lambda r: station_map_section(r, site)))
    ids = "|".join(sid for _, _, sid in site.stations)
    srcs = ([f"data/obs_<ID>.csv (saved weather.gov station history: {ids})"]
            + ([NCEI_DATA] if site.coop else [])
            + [f"{UAC_EXPLORER} (avalanches, {AVY_REGION})", f"{TERRAIN_TILES} (station map terrain)"])
    write_report(site, sections, out, now, f"{site.title} season report",
                 lambda rep, st: title_page(rep, site, days, st, subtitle="Season history report",
                                            window=period, sources=srcs))
    return out


def build_report(site: Site, args, overrides: dict[str, str], now: dt.datetime,
                 outdir: str) -> tuple[str, list[tuple[str, str]]]:
    out = os.path.join(outdir, f"{site.file_prefix}_{now:%Y%m%d_%H%M}.pdf")
    sections = [
        ("Avalanche forecast (UAC)", lambda r: avalanche_section(r)),
        ("NWS forecast discussion", lambda r: afd_section(r)),
        ("Station map", lambda r: station_map_section(
            r, site, obs_source=lambda: fetch_station_obs(
                site.stations, args.synoptic_token, args.days, overrides)[1])),
    ]
    for pt in site.points:
        sections.append((f"NWS forecast: {pt.label}",
                         lambda r, pt=pt: point_forecast_section(
                             r, pt, f"NWS forecast: {pt.label} ({pt.elev:,} ft)", site.key)))
    sections.append(("Ensemble plumes (U of U)",
                     lambda r: plume_section(r, site.plume_station, site.plume_name)))
    sections.append(("RRFS hourly snow plumes (U of U)",
                     lambda r: plume_section(r, site.plume_station, site.plume_name, "rrfsqsf")))
    if site.snow_stations:
        sections.append(("Snow history", lambda r: snow_section(
            r, site, args.days, obs_source=lambda: fetch_station_obs(
                site.stations, args.synoptic_token, args.days, overrides)[1])))
    sections.append((f"History: {site.history_label}",
                     lambda r: station_section(r, site, args.synoptic_token, args.days, overrides)))
    # no pages of its own: reports how the station pages' satellite sky data came in; a
    # failure marks the run incomplete, so the catch-up run tries again
    sections.append(("Satellite sky (GOES-18)", lambda r: goes_status()))
    sections.append(("Avalanches past 7 days (UAC)", lambda r: avalanche_activity_section(r)))

    statuses = write_report(site, sections, out, now, f"{site.title} weather report",
                            lambda rep, st: title_page(rep, site, args.days, st))
    archive_station_forecasts(site, overrides, now)
    return out, statuses


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--site", choices=["all", *SITES], default="all",
                    help="which report to build (default: all)")
    ap.add_argument("--outdir", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "reports"),
                    help="folder for the PDFs (default: reports/ next to this script)")
    ap.add_argument("--publish-dir", default=PUBLISH_DIR,
                    help="after a full run, copy the PDFs here and delete every other file "
                         "in it (default: the Ski Patrol Google Drive folder; \"\" = off)")
    ap.add_argument("--site-dir", default="",
                    help="also write a small web page here: <key>.pdf (alta.pdf, pc.pdf) at fixed "
                         "names plus index.html linking them; used for GitHub Pages")
    ap.add_argument("--email-to", default=os.environ.get("EMAIL_TO"),
                    help="email the PDFs to these comma-separated addresses (or env EMAIL_TO); "
                         "needs SMTP_USER and SMTP_PASSWORD, see email_reports()")
    ap.add_argument("--email-subject-suffix", default="",
                    help='added to the email subject, e.g. "(updated)" for a catch-up run')
    ap.add_argument("--days", type=int, default=30, help="history window in days (default 30)")
    ap.add_argument("--synoptic-token", default=os.environ.get("SYNOPTIC_TOKEN"),
                    help="Synoptic Data API token (or env SYNOPTIC_TOKEN); fallback source only")
    ap.add_argument("--season", action="store_true",
                    help="instead of the daily reports, build season-to-date history reports "
                         "(snow, station history, avalanches) from the saved station data")
    ap.add_argument("--season-start", default="10-23",
                    help="season start as MM-DD (default 10-23); the most recent one is used")
    ap.add_argument("--refresh-url", default=os.environ.get("REFRESH_URL", ""),
                    help="web address of the Google Apps Script (apps_script/Code.gs); with "
                         "--site-dir, the page gets a Refresh button when reports are stale")
    ap.add_argument("--sky-units", choices=["pct", "wm2"], default="pct",
                    help="Sky panel sunlight line: pct = %% of clear sky (default), "
                         "wm2 = W/m2 (daily: daylight average; 24 h: hourly)")
    ap.add_argument("--hourly", action="store_true",
                    help="build only the 4-page PCMV - Hourly report (never emailed); with "
                         "--site-dir, also write it there for the web page")
    ap.add_argument("--sky-backfill", action="store_true",
                    help="download any missing GOES-18 sky hours back to the season start "
                         "(--season-start) into data/goes_sky.csv, then exit")
    ap.add_argument("--stid", action="append", default=[],
                    help="override a station ID, e.g. --stid 'ALTA - BASE=ATB' (repeatable)")
    args = ap.parse_args(argv)

    global SKY_UNITS
    SKY_UNITS = args.sky_units
    now = dt.datetime.now(TZ)
    os.makedirs(args.outdir, exist_ok=True)
    overrides = dict(s.split("=", 1) for s in args.stid)
    sites = list(SITES.values()) if args.site == "all" else [SITES[args.site]]

    if args.hourly:
        return [build_hourly(now, args.outdir, args.site_dir)]

    if args.sky_backfill:
        start = season_start_date(now.date(), args.season_start)
        df = goes_sky(days=(now.date() - start).days + 1)
        print(f"{GOES_CACHE}: {len(df)} hours, {df.index.min():%Y-%m-%d} to "
              f"{df.index.max():%Y-%m-%d %H:%M}")
        return []

    if args.season:
        start = season_start_date(now.date(), args.season_start)
        return [build_season_report(site, start, now, args.outdir, overrides) for site in sites]

    # All reports and both passes share downloads through get()'s cache.
    results = [build_report(site, args, overrides, now, args.outdir) for site in sites]
    outputs = [out for out, _ in results]
    statuses = {site.key: st for site, (_, st) in zip(sites, results)}

    if args.publish_dir and args.site == "all":
        publish(outputs, args.publish_dir)
    elif args.publish_dir:
        print(f"Not publishing: --site {args.site} builds only one report, and publishing "
              f"would delete the other one from {args.publish_dir}")
    complete = all(st.startswith("ok") for sts in statuses.values() for _, st in sts)
    failed = [f"{k}: {name}" for k, sts in statuses.items() for name, st in sts
              if not st.startswith("ok")]
    print("All sections ok" if complete else "Sections that failed: " + "; ".join(failed))
    if args.site_dir:
        build_site(outputs, args.site_dir, now, args.refresh_url)
        with open(os.path.join(args.site_dir, "status.json"), "w", encoding="utf-8") as f:
            json.dump({"generated": now.isoformat(), "complete": complete, "failed": failed,
                       "sections": {k: dict(sts) for k, sts in statuses.items()}}, f, indent=1)
    if args.email_to:
        email_reports(outputs, args.email_to, now, args.email_subject_suffix)
    return outputs


REFRESH_AFTER_HOURS = 7  # the page's "Refresh now" button shows when reports are older


def build_site(pdfs: list[str], site_dir: str, now: dt.datetime, refresh_url: str = ""):
    """Copy each report to a fixed name (alta.pdf, pc.pdf) and write index.html linking
    them, so a bookmarked link always gets the newest report. refresh_url: the Google
    Apps Script web app (apps_script/Code.gs); when set, the page shows a "Refresh now"
    button once the reports are more than REFRESH_AFTER_HOURS old."""
    import html as htmlmod

    os.makedirs(site_dir, exist_ok=True)
    rows = []
    for p in pdfs:
        if not os.path.isfile(p):
            continue
        site = next((s for s in SITES.values() if os.path.basename(p).startswith(s.file_prefix)), None)
        name = f"{site.key}.pdf" if site else os.path.basename(p)
        shutil.copy2(p, os.path.join(site_dir, name))
        title = site.title if site else name
        kb = os.path.getsize(p) // 1024
        # ?v= makes browsers fetch the new file instead of a cached copy
        rows.append(f'<a class="card" data-dl="{site.key if site else "other"}" href="{name}?v={now:%Y%m%d%H%M}">'
                    f'<span class="t">{htmlmod.escape(title)}</span>'
                    f'<span class="s">{name} · {kb:,} KB</span></a>')
    stamp = f"{now:%A, %B %d %Y at %H:%M %Z}".replace(" 0", " ")
    refresh_html = ""
    if refresh_url:
        refresh_html = f"""<div id="stale">
    <p id="age"></p>
    <button id="refresh" type="button">Refresh now</button>
    <div id="msg"></div>
  </div>
  <script>
  (function () {{
    var generated = new Date({json.dumps(now.isoformat())});
    var url = {json.dumps(refresh_url)};
    var hours = (Date.now() - generated.getTime()) / 3600000;
    if (hours < {REFRESH_AFTER_HOURS}) return;
    var box = document.getElementById("stale"), btn = document.getElementById("refresh"),
        msg = document.getElementById("msg");
    document.getElementById("age").textContent =
      "These reports are " + Math.floor(hours) + " hours old.";
    box.style.display = "block";
    btn.addEventListener("click", function () {{
      btn.disabled = true;
      msg.textContent = "Starting...";
      fetch(url + "?action=refresh")
        .then(function (r) {{ return r.json(); }})
        .then(function (d) {{ msg.textContent = d.message ||
          "Refresh requested. Reload this page in about 10 minutes."; }})
        .catch(function () {{ btn.disabled = false;
          msg.textContent = "Couldn't reach the refresh service. Try again in a minute."; }});
    }});
  }})();
  </script>"""
    # The hourly report is built by its own workflow, so its card reads its time from
    # hourly.json in the browser, and stays hidden if there is no hourly report
    hourly_html = f"""<a class="card" id="hourly" data-dl="hourly" href="{HOURLY_PDF}" style="display:none">
    <span class="t">{HOURLY_TITLE}</span><span class="s" id="hourly-when"></span></a>
  <script>
  fetch("hourly.json?t=" + Date.now()).then(function (r) {{ if (!r.ok) throw 0; return r.json(); }})
    .then(function (d) {{
      var a = document.getElementById("hourly"), g = new Date(d.generated);
      a.href = "{HOURLY_PDF}?v=" + g.getTime();
      document.getElementById("hourly-when").textContent =
        "Tramway, Limelite, Summit, Jupiter \u00b7 updated " + g.toLocaleString("en-US",
          {{ timeZone: "America/Denver", weekday: "short", hour: "numeric", minute: "2-digit" }});
      a.style.display = "";
    }}).catch(function () {{}});
  </script>"""
    contact_html = extra_js = ""
    if refresh_url:
        contact_html = ('<p class="contact">Send Comments, Questions, Requests to Jonah '
                        '<a class="btn" href="contact.html">HERE!</a></p>')
        # count report downloads (clicks on the cards; nothing about the visitor is kept)
        extra_js = f"""<script>
  (function () {{
    var url = {json.dumps(refresh_url)};
    document.querySelectorAll("a[data-dl]").forEach(function (a) {{
      a.addEventListener("click", function () {{
        try {{ fetch(url + "?action=dl&f=" + a.getAttribute("data-dl"),
                     {{ mode: "no-cors", keepalive: true }}); }} catch (e) {{}}
      }});
    }});
  }})();
  </script>"""
        write_contact_page(site_dir, refresh_url, SITE_STYLE)
    page = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Utah Avy Weather Reports</title>
<style>{SITE_STYLE}</style>
</head>
<body>
<main>
  <h1>Utah Avy Weather Reports</h1>
  <p class="when">Generated {htmlmod.escape(stamp)}</p>
  {refresh_html}
  {"".join(rows)}
  {hourly_html}
  {contact_html}
  <footer>Updated about 5:30 AM, 7:30 AM and 7:30 PM Mountain time; {HOURLY_TITLE} about a
  quarter past every hour. Sources: Utah Avalanche
  Center, NWS Salt Lake City, University of Utah, NCEI and weather.gov station observations.</footer>
</main>
{extra_js}
</body>
</html>
"""
    with open(os.path.join(site_dir, "index.html"), "w", encoding="utf-8") as f:
        f.write(page)
    print(f"Wrote web page to {site_dir}")


SITE_STYLE = """
  :root { --bg:#f6f7f9; --card:#ffffff; --text:#1d2430; --muted:#5d6675; --line:#dde2e8; --accent:#2e86ab; }
  @media (prefers-color-scheme: dark) {
    :root { --bg:#14181e; --card:#1d232b; --text:#e8ecf1; --muted:#9aa4b1; --line:#2c343e; --accent:#5fb3d6; }
  }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--text);
         font:16px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; }
  main { max-width:560px; margin:0 auto; padding:40px 16px; }
  h1 { font-size:1.5rem; margin:0 0 4px; }
  .when { color:var(--muted); margin:0 0 24px; font-size:.95rem; }
  .card { display:flex; flex-direction:column; gap:2px; padding:16px 18px; margin:0 0 12px;
          background:var(--card); border:1px solid var(--line); border-left:4px solid var(--accent);
          border-radius:8px; color:inherit; text-decoration:none; }
  .card:hover { border-color:var(--accent); }
  .t { font-weight:600; font-size:1.05rem; }
  .s { color:var(--muted); font-size:.85rem; }
  footer { color:var(--muted); font-size:.8rem; margin-top:28px; }
  #stale { display:none; margin:0 0 20px; padding:14px 16px; border-radius:8px;
           background:var(--card); border:1px solid var(--line); }
  #stale p { margin:0 0 10px; }
  #stale button { font:inherit; font-weight:600; padding:8px 16px; border-radius:6px;
                  border:0; background:var(--accent); color:#fff; cursor:pointer; }
  #stale button:disabled { opacity:.6; cursor:default; }
  #msg { color:var(--muted); font-size:.9rem; margin-top:10px; }
  .contact { margin:20px 0 0; }
  .btn { display:inline-block; font-weight:700; padding:6px 14px; margin-left:4px; border-radius:6px;
         background:var(--accent); color:#fff; text-decoration:none; }
  .btn:hover { filter:brightness(1.1); }
  form label { display:block; font-weight:600; font-size:.9rem; margin:14px 0 4px; }
  form input, form textarea { width:100%; font:inherit; padding:9px 10px; border-radius:6px;
         border:1px solid var(--line); background:var(--card); color:var(--text); }
  form textarea { min-height:160px; resize:vertical; }
  form button { font:inherit; font-weight:700; margin-top:16px; padding:9px 20px; border:0;
         border-radius:6px; background:var(--accent); color:#fff; cursor:pointer; }
  form button:disabled { opacity:.6; cursor:default; }
  .hp { position:absolute; left:-9999px; }
  #status { margin-top:12px; font-size:.95rem; }
  a.back { color:var(--accent); }
"""


def write_contact_page(site_dir: str, form_url: str, style: str):
    """contact.html: Name, Email, Subject and Comments, posted to the Apps Script web app
    (doPost in apps_script/Code.gs), which emails them. The recipient address lives in the
    script's properties, not on this public page."""
    page = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Contact - Utah Avy Weather Reports</title>
<style>{style}</style>
</head>
<body>
<main>
  <h1>Comments, Questions, Requests</h1>
  <p class="when">Goes straight to Jonah. <a class="back" href="./">Back to the reports</a></p>
  <form id="f" novalidate>
    <label for="name">Name</label>
    <input id="name" name="name" maxlength="100" required autocomplete="name">
    <label for="email">Email</label>
    <input id="email" name="email" type="email" maxlength="200" required autocomplete="email">
    <label for="subject">Subject</label>
    <input id="subject" name="subject" maxlength="150" required>
    <label for="comments">Comments</label>
    <textarea id="comments" name="comments" maxlength="5000" required></textarea>
    <div class="hp" aria-hidden="true"><label for="website">Leave empty</label>
      <input id="website" name="website" tabindex="-1" autocomplete="off"></div>
    <button id="send" type="submit">Submit</button>
    <div id="status" role="status"></div>
  </form>
</main>
<script>
(function () {{
  var url = {json.dumps(form_url)};
  var f = document.getElementById("f"), btn = document.getElementById("send"),
      st = document.getElementById("status");
  f.addEventListener("submit", function (ev) {{
    ev.preventDefault();
    var d = {{}};
    ["name", "email", "subject", "comments", "website"].forEach(function (k) {{
      d[k] = f.elements[k].value.trim(); }});
    if (!d.name || !d.email || !d.subject || !d.comments) {{
      st.textContent = "Please fill in all four boxes."; return; }}
    if (!/^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$/.test(d.email)) {{
      st.textContent = "Please check the email address."; return; }}
    btn.disabled = true; st.textContent = "Sending...";
    fetch(url, {{ method: "POST", body: JSON.stringify(d),
                  headers: {{ "Content-Type": "text/plain;charset=utf-8" }} }})
      .then(function (r) {{ return r.json(); }})
      .then(function (r) {{
        st.textContent = r.message || (r.ok ? "Sent. Thanks!" : "Couldn't send.");
        if (r.ok) f.reset(); else btn.disabled = false;
      }})
      .catch(function () {{ btn.disabled = false;
        st.textContent = "Couldn't reach the form service. Try again in a minute."; }});
  }});
}})();
</script>
</body>
</html>
"""
    with open(os.path.join(site_dir, "contact.html"), "w", encoding="utf-8") as fh:
        fh.write(page)


def email_reports(pdfs: list[str], to: str, now: dt.datetime, subject_suffix: str = ""):
    """Email the PDFs as attachments with the subject "YYYYMMDD Utah Avy Weather Report".

    SMTP settings come from environment variables (never from the repo):
      SMTP_HOST      default smtp.gmail.com
      SMTP_PORT      default 465 (SSL); 587 uses STARTTLS
      SMTP_USER      login, usually the sending address
      SMTP_PASSWORD  for Gmail, an app password (Google Account > Security > App passwords)
      EMAIL_FROM     optional, defaults to SMTP_USER
    `to` may hold several addresses separated by commas. Raises on failure so a
    scheduled run shows up as failed."""
    import smtplib
    from email.message import EmailMessage

    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT", "465"))
    user, password = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASSWORD")
    if not (user and password):
        raise RuntimeError("Email requested but SMTP_USER / SMTP_PASSWORD aren't set")
    recipients = [a.strip() for a in to.split(",") if a.strip()]

    msg = EmailMessage()
    suffix = subject_suffix.strip()
    msg["Subject"] = f"{now:%Y%m%d} Utah Avy Weather Report" + (f" {suffix}" if suffix else "")
    msg["From"] = os.environ.get("EMAIL_FROM", user)
    msg["To"] = ", ".join(recipients)
    names = [os.path.basename(p) for p in pdfs if os.path.isfile(p)]
    msg.set_content(
        f"Utah avalanche & mountain weather reports generated {now:%A, %B %d %Y at %H:%M %Z}.\n\n"
        + "\n".join(f"  - {n}" for n in names)
        + "\n\nSources: Utah Avalanche Center, NWS Salt Lake City, University of Utah, "
          "NCEI and weather.gov station observations.\n")
    for p in pdfs:
        if os.path.isfile(p):
            with open(p, "rb") as f:
                msg.add_attachment(f.read(), maintype="application", subtype="pdf",
                                   filename=os.path.basename(p))

    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=60) as s:
            s.login(user, password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=60) as s:
            s.starttls()
            s.login(user, password)
            s.send_message(msg)
    print(f"Emailed {len(names)} reports to {len(recipients)} recipient(s): {msg['Subject']}")


def publish(pdfs: list[str], dest: str):
    """Copy the new reports into `dest`, then delete every other file directly in it.
    Copying first means a failure never leaves the folder empty. Subfolders are left
    alone. On Google Drive, deleted files go to the Drive trash."""
    if not all(os.path.isfile(p) for p in pdfs):
        print(f"Not publishing: a report is missing, so {dest} was left as it was")
        return
    if not os.path.isdir(dest):
        print(f"Not publishing: {dest} doesn't exist (is Google Drive running?)")
        return
    keep = set()
    for p in pdfs:
        shutil.copy2(p, os.path.join(dest, os.path.basename(p)))
        keep.add(os.path.basename(p))
    removed = []
    for name in os.listdir(dest):
        path = os.path.join(dest, name)
        if name not in keep and os.path.isfile(path):
            try:
                os.remove(path)
                removed.append(name)
            except OSError as e:
                print(f"  couldn't delete {path}: {e}")
    print(f"Published {len(keep)} reports to {dest}"
          + (f"; deleted {len(removed)} old file(s): {', '.join(removed)}" if removed else ""))


if __name__ == "__main__":
    main()
