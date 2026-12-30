#!/usr/bin/env python3
"""Live weather, warnings, forecast and history for any DWD weather station in Germany.

Run:   python3 weather.py            (opens http://localhost:8420 in your browser)
       python3 weather.py --port 9000 --no-browser
       python3 weather.py --host 0.0.0.0    (lets other devices in your network use it)

With Docker: see compose.yaml.

Needs Python 3.9 or newer and an internet connection, nothing else.

Data:  Deutscher Wetterdienst (DWD) open data
       - live readings, warnings, forecast and radar through https://brightsky.dev
       - snow depth and daily history from https://opendata.dwd.de, with sunshine from
         satellite data where a station does not measure it
       GeoNames (https://www.geonames.org, CC BY 4.0): where towns and postal codes are
Downloads are kept in the "cache" folder next to this file; it is safe to delete.
"""
import argparse
import calendar
import base64
import csv
import datetime as dt
import gzip
import http.client
import io
import json
import math
import os
import re
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zipfile
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
CACHE = Path(os.environ.get("WEATHER_CACHE", HERE / "cache"))
CDC = "https://opendata.dwd.de/climate_environment/CDC/observations_germany/climate"
DWD = CDC + "/daily/kl"
DERIVED = "https://opendata.dwd.de/climate_environment/CDC/derived_germany/climate/hourly/duett/sunshine_duration"
REPORTS = "https://opendata.dwd.de/weather/weather_reports"
BRIGHTSKY = "https://api.brightsky.dev"

HOUR, DAY = 3600, 86400

STATES = (
    "Baden-Württemberg|Bayern|Berlin|Brandenburg|Bremen|Hamburg|Hessen|"
    "Mecklenburg-Vorpommern|Niedersachsen|Nordrhein-Westfalen|Rheinland-Pfalz|"
    "Saarland|Sachsen-Anhalt|Sachsen|Schleswig-Holstein|Thüringen"
)
STATION_LINE = re.compile(
    r"^(\d{5}) (\d{8}) (\d{8})\s+(-?\d+)\s+([\d.]+)\s+([\d.]+)\s+(.+?)\s+(" + STATES + r")(?:\s|$)"
)

# DWD column -> our name. Gusts arrive in m/s and are converted to km/h.
COLUMNS = {
    "TXK": "high", "TNK": "low", "TMK": "mean",
    "RSK": "rain", "FX": "gust", "SDK": "sun", "SHK_TAG": "snow",
}


class NotFound(Exception):
    code = "not_found"


class NoTemperatures(NotFound):
    code = "no_temperatures"  # the page has its own text for this, in each language


# ---------------------------------------------------------------- downloading

def download(url):
    request = urllib.request.Request(url, headers={"User-Agent": "weather-station-viewer/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            return response.read()
    except http.client.HTTPException as error:  # for example an answer that breaks off
        raise OSError("%s: %r" % (url, error)) from error


def cached_download(url, name, max_age):
    """Return the file at url, reusing the copy on disk while it is young enough.

    If the download fails, an older copy is better than nothing.
    """
    path = CACHE / name
    if path.exists() and time.time() - path.stat().st_mtime < max_age:
        return path.read_bytes()
    try:
        data = download(url)
    except OSError:
        if path.exists():
            return path.read_bytes()
        raise
    try:
        CACHE.mkdir(exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=CACHE)
        with os.fdopen(handle, "wb") as out:
            out.write(data)
        os.replace(temporary, path)
    except OSError as error:  # still works without the cache, only slower
        print("Cannot save to %s: %s" % (CACHE, error), file=sys.stderr, flush=True)
    return data


# ------------------------------------------------------------------- stations

def parse_day(text):
    return dt.date(int(text[:4]), int(text[4:6]), int(text[6:8]))


_stations = (0, {})


def all_stations():
    """Every station in DWD's daily archive, keyed by its five-digit id.

    "active" marks the ones that measure temperature today. The others are only
    used to look further back, see earlier_station().
    """
    global _stations
    read_at, stations = _stations
    if time.time() - read_at > HOUR:
        try:
            stations = read_stations()
        except OSError:
            if not stations:
                raise
        _stations = (time.time(), stations)
    return stations


def read_stations():
    text = cached_download(
        DWD + "/recent/KL_Tageswerte_Beschreibung_Stationen.txt", "stations.txt", DAY
    ).decode("latin1")
    # Some stations only measure wind. This list tells us who has a thermometer.
    listing = cached_download(
        CDC + "/hourly/air_temperature/recent/", "temperature.html", DAY).decode("latin1")
    thermometer = set(re.findall(r"stundenwerte_TU_(\d{5})_akt\.zip", listing))
    thermometer &= recent_files()

    found = {}
    for line in text.splitlines():
        match = STATION_LINE.match(line)
        if match:
            sid, first, last, height, lat, lon, name, state = match.groups()
            found[sid] = {
                "id": sid, "name": name, "state": state, "height": int(height),
                "lat": float(lat), "lon": float(lon),
                "first": parse_day(first), "last": parse_day(last),
            }
    if not found:
        raise ValueError("The DWD station list could not be read.")
    # The last value of a closed station lags behind the others.
    newest = max(s["last"] for s in found.values())
    for sid, station in found.items():
        station["active"] = sid in thermometer and (newest - station["last"]).days <= 30
    return found


def recent_files():
    """Ids of the stations with values from the last months."""
    listing = cached_download(DWD + "/recent/", "recent.html", DAY).decode("latin1")
    return set(re.findall(r"tageswerte_KL_(\d{5})_akt\.zip", listing))


def load_stations():
    return {sid: s for sid, s in all_stations().items() if s["active"]}


def get_station(sid):
    station = load_stations().get(sid)
    if not station:
        raise NotFound("There is no active station with the id %s." % sid)
    return station


def distance(a, b):
    """Kilometres between two places."""
    lat1, lat2 = math.radians(a["lat"]), math.radians(b["lat"])
    half = (math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2)
            * math.sin(math.radians(b["lon"] - a["lon"]) / 2) ** 2)
    return 12742 * math.asin(math.sqrt(half))


# --------------------------------------------------------- towns and villages

GEONAMES = "https://download.geonames.org/export"
# The first two digits of a district's official number stand for its state.
NUMBERED_STATES = (
    "Schleswig-Holstein|Hamburg|Niedersachsen|Bremen|Nordrhein-Westfalen|Hessen|"
    "Rheinland-Pfalz|Baden-Württemberg|Bayern|Saarland|Berlin|Brandenburg|"
    "Mecklenburg-Vorpommern|Sachsen|Sachsen-Anhalt|Thüringen"
).split("|")
ABANDONED = {"PPLQ", "PPLH", "PPLW", "PPLCH"}
BETTER_NAMES = {
    "Munich": "München", "Nuremberg": "Nürnberg", "Ibbenbueren": "Ibbenbüren",
    "Universitäts- und Hansestadt Greifswald": "Greifswald",
}
# "Neustadt" should also find "Neustadt an der Donau", "Halle" also "Halle (Saale)".
ADDITION = re.compile(r" \(|/| (?:am|an|auf|bei|im|in|ob|unter|vor) ")
UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue"})


def plain(text):
    """Lower case letters and digits only, so that spelling details do not matter."""
    text = unicodedata.normalize("NFD", text.lower().replace("ß", "ss"))
    text = re.sub("[^a-z0-9]+", " ", re.sub("[\u0300-\u036f]", "", text)).strip()
    return re.sub(r"\bst (?=.)", "sankt ", text)


def searchable(names):
    """All names in one text: "| koln | koeln |"."""
    forms = [plain(form) for name in names for form in (name, name.lower().translate(UMLAUTS))]
    return "| " + " | ".join(dict.fromkeys(filter(None, forms))) + " |"


def geonames(path, name):
    """The rows of a GeoNames file."""
    data = cached_download(GEONAMES + path, name, 180 * DAY)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive, archive.open("DE.txt") as lines:
            for line in io.TextIOWrapper(lines, "utf-8"):
                yield line.rstrip("\n").split("\t")
    except (zipfile.BadZipFile, KeyError):
        (CACHE / name).unlink(missing_ok=True)  # do not keep a broken file for months
        raise


def read_places():
    """Every town, village and district of a town, largest first, and every postal code."""
    rows, districts = [], {}
    for row in geonames("/dump/DE.zip", "places.zip"):
        if row[7] == "ADM3":
            number, name = row[12], row[1].split(",")[0]
            state = NUMBERED_STATES[int(number[:2]) - 1]
            districts[number] = (name, state, searchable([name + " " + state]))
        elif row[6] == "P" and row[7] not in ABANDONED:
            rows.append((row[1], row[3], row[4], row[5], row[7], row[12], int(row[14])))

    places = []
    for name, others, lat, lon, kind, number, people in rows:
        if number not in districts:
            continue
        name = BETTER_NAMES.get(name, name)
        district, state, around = districts[number]
        places.append((
            people / 10 if kind == "PPLX" else people,  # part of a town: the town itself matters more
            searchable([name, ADDITION.split(name)[0]]), around,
            # Capitals only are airport codes.
            searchable(o for o in others.split(",") if not o.isupper()) if people >= 1000 else "",
            {"name": name, "district": district, "state": state, "lat": float(lat), "lon": float(lon)},
        ))
    places.sort(key=lambda place: -place[0])

    codes = {}
    for row in geonames("/zip/DE.zip", "postcodes.zip"):
        if row[8] in districts:
            codes.setdefault(row[1], []).append(row)
    for code, found in codes.items():
        # Rows without an accuracy are mostly companies that have their own postal code.
        found = [row for row in found if row[11]] or found
        codes[code] = [{
            "name": code + " " + row[2], "district": districts[row[8]][0], "state": districts[row[8]][1],
            "lat": float(row[9]), "lon": float(row[10]),
        } for row in found]
    if not places or not codes:
        raise ValueError("The list of places could not be read.")
    return places, codes


_places = None
_places_retry = 0
_places_lock = threading.Lock()


def load_places():
    global _places, _places_retry
    with _places_lock:
        if not _places:
            if time.time() < _places_retry:
                raise OSError("The list of places is not available.")
            _places_retry = time.time() + 60
            _places = read_places()
        return _places


def prepare_places():
    """Load the places while nobody is waiting for them yet."""
    try:
        load_places()
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as error:
        print("The search only knows station names for now: %r" % error, file=sys.stderr, flush=True)


def find_places(typed, most=8):
    """The places somebody may mean, most likely first."""
    key = plain(typed[:80])
    if len(key) < 2:
        return []
    places, codes = load_places()
    if key.isdigit():
        return codes.get(key, [])[:most]
    first, *others = [" " + word for word in key.split()]
    for fits in (
        lambda people, names, around, foreign: "| " + key + " |" in names,
        # "Munich", "Cologne"; small places have too many odd names
        lambda people, names, around, foreign: people >= 100000 and "| " + key + " |" in foreign,
        lambda people, names, around, foreign: "| " + key in names,
        # "Neustadt Hessen", "Frankfurt Oder"
        lambda people, names, around, foreign: first in names and all(w in names or w in around for w in others),
        lambda people, names, around, foreign: "| " + key in foreign,
    ):
        found = {}
        for *details, place in places:
            if fits(*details):
                found.setdefault((place["name"], place["district"]), place)
                if len(found) == most:
                    break
        if found:
            return list(found.values())
    return []


# --------------------------------------------------------------- live readings

def brightsky(path, query):
    """Ask Bright Sky; None means it has nothing for this station."""
    try:
        return json.loads(download(BRIGHTSKY + path + "?" + urllib.parse.urlencode(query)))
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise


def measured_hours(answer):
    """The hourly values without forecasts, which Bright Sky uses to fill what is not measured yet."""
    forecasts = {s["id"] for s in answer["sources"] if s["observation_type"] == "forecast"}
    hours = []
    for hour in answer["weather"]:
        if hour["source_id"] in forecasts:
            continue
        for field, source in (hour.get("fallback_source_ids") or {}).items():
            if source in forecasts:
                hour[field] = None
        hours.append(hour)
    return hours


def live(sid):
    get_station(sid)
    found = {}  # the snow depth comes from another server, which must not hold up the rest
    asking = threading.Thread(target=lambda: found.update(snow=snow(sid)), daemon=True)
    asking.start()
    query = {"dwd_station_id": sid, "tz": "Europe/Berlin"}
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    answer = brightsky("/current_weather", query)
    current = answer and answer["weather"]
    answer = brightsky("/weather", dict(  # since yesterday's midnight
        query, date=(now - dt.timedelta(hours=50)).isoformat(), last_date=now.isoformat()))
    hours = measured_hours(answer) if answer else []

    # A few stations, such as Zugspitze, send temperature only once an hour.
    if not current or current["temperature"] is None:
        newest = next((h for h in reversed(hours) if h["temperature"] is not None), None)
        if newest:
            current = dict(newest)
            for field in ("wind_speed", "wind_direction", "wind_gust_speed", "precipitation", "sunshine"):
                current[field + "_60"] = newest[field]
    asking.join(5)
    depth = found.get("snow")
    depths = depth.pop("depths") if depth else {}
    return {
        "current": current,
        "hours": [{"time": h["timestamp"], "temperature": h["temperature"]} for h in hours
                  if dt.datetime.fromisoformat(h["timestamp"]) >= now - dt.timedelta(hours=24)],
        "snow": depth,
        "day": day_so_far(answer["weather"][-1]["timestamp"], hours, depths, now) if answer and answer["weather"] else None,
    }


def day_so_far(german_time, hours, depths, now):
    """Rain and snow since midnight in German time, and the rain of the whole day before."""
    midnight = now.astimezone(dt.datetime.fromisoformat(german_time).tzinfo).replace(hour=0, minute=0, second=0)
    today = midnight.date()
    since = [t for t in depths if t > midnight]
    before = next((depths[t] for t in (midnight, midnight - dt.timedelta(hours=1)) if t in depths), None)
    return {
        "date": today,
        "rain": rain_of(today, hours),
        "yesterday": rain_of(today - dt.timedelta(days=1), hours),
        "snow": {"time": max(since).isoformat(), "from": before, "to": depths[max(since)]}
                if since and before is not None else None,
    }


def rain_of(day, hours):
    """The rain that was measured on a day, melted snow included, or None."""
    fell = {}
    for hour in hours:
        end = dt.datetime.fromisoformat(hour["timestamp"])  # the values describe the hour before
        if (end - dt.timedelta(hours=1)).date() == day and hour["precipitation"] is not None:
            fell[end] = hour
    if not fell:
        return None
    kinds = {h["condition"] for h in fell.values() if h["precipitation"]} & {"rain", "sleet", "snow"}
    return {
        "sum": round(sum(h["precipitation"] for h in fell.values()), 1),
        "until": max(fell).isoformat(),
        "hours": len(fell),
        "snow": None if kinds <= {"rain"} else "all" if kinds == {"snow"} else "some",
    }


def report_names():
    """What DWD calls its stations in the hourly reports: {id: name}."""
    table = cached_download(REPORTS + "/stationlist_synoptic_germany.csv", "reports.csv", DAY).decode("utf-8")
    return {row["#ID"].zfill(5): row["Kennung"] for row in csv.DictReader(io.StringIO(table), delimiter=";")}


def hourly_snow(sid):
    """The snow depths in the reports of the last 24 hours: {time: cm}. Many stations measure only at 06:00 UTC."""
    name = report_names().get(sid)
    if not name:
        return {}
    name = name.ljust(5, "_")
    try:
        table = cached_download("%s/poi/%s-BEOB.csv" % (REPORTS, name), "report_%s.csv" % name, 10 * 60)
    except urllib.error.HTTPError as error:
        if error.code == 404:  # a few stations are not in the reports
            return {}
        raise
    rows = list(csv.reader(io.StringIO(table.decode("latin1")), delimiter=";"))
    column = rows[0].index("total_snow_depth")
    depths = {}
    for row in rows[3:]:  # after the names, the units and the German names
        if len(row) > column and re.fullmatch(r"\d+(,\d+)?", row[column]):
            taken = dt.datetime.strptime(row[0] + row[1], "%d.%m.%y%H:%M").replace(tzinfo=dt.timezone.utc)
            depths[taken] = float(row[column].replace(",", "."))
    return depths


def daily_snow(sid):
    """The snow depths in the daily values, which are measured at 06:00 UTC and published a day later: {time: cm}."""
    if sid not in recent_files():
        return {}
    return {dt.datetime.combine(day, dt.time(6), dt.timezone.utc): values["snow"]
            for day, values in parse_daily(recent_archive(sid)).items() if values["snow"] is not None}


def snow(sid):
    """The newest snow depth of the last three days, and the one a day before it.

    None if there is none. That must not keep the other readings from being shown, so errors end here.
    """
    now, day = dt.datetime.now(dt.timezone.utc), dt.timedelta(days=1)
    depths, newest, before = {}, None, None
    for source in (hourly_snow, daily_snow):
        try:
            depths = {**source(sid), **depths}
        except (OSError, ValueError, KeyError, IndexError, zipfile.BadZipFile) as error:
            print("No snow depth from %s for %s: %r" % (source.__name__, sid, error), file=sys.stderr, flush=True)
        newest = max((t for t in depths if now - 3 * day <= t <= now), default=None)
        before = newest and min((t for t in depths if abs(newest - day - t) <= day / 8),
                                key=lambda t: abs(newest - day - t), default=None)
        if before:
            break
    if not newest:
        return None
    return {"time": newest.isoformat(), "depth": depths[newest], "before": depths[before] if before else None,
            "depths": {t: depth for t, depth in depths.items() if now - 2 * day <= t <= now}}


# ------------------------------------------------------------------- warnings

LEVELS = {"minor": 1, "moderate": 2, "severe": 3, "extreme": 4}
# DWD's English text gives the heights a warning is for: "> 800 m", "< 600 m" or "400-800 m".
HEIGHTS = re.compile(r"Height range: ([<>]?) ?(\d+)(?: ?- ?(\d+))? m")


def official_warnings(sid):
    """DWD's warnings for the municipality the station is in, the ones that matter there first.

    A municipality can reach far up a mountain, so some of its warnings are only
    for places higher (or lower) than the station. "elsewhere" says which.
    """
    station = get_station(sid)
    answer = brightsky("/alerts", {"lat": station["lat"], "lon": station["lon"], "tz": "Europe/Berlin"})
    if not answer:  # lighthouses at sea do not belong to any municipality
        return {"area": None, "warnings": []}
    found = []
    for alert in answer["alerts"]:
        if alert["status"] != "actual" or alert["response_type"] == "allclear":
            continue
        above = below = None
        heights = HEIGHTS.search(alert["description_en"] or "")
        if heights:
            sign, first, second = heights.groups()
            above = int(first) if sign != "<" else None
            below = int(second or first) if sign == "<" or second else None
        # Weather does not stop at an exact height, so a station just outside still counts.
        elsewhere = ("higher" if above is not None and station["height"] < above - 50
                     else "lower" if below is not None and station["height"] > below + 50 else None)
        found.append({
            "id": alert["id"], "level": LEVELS.get(alert["severity"], 1),
            "health": alert["category"] == "health", "early": alert["urgency"] == "future",
            "from": alert["onset"], "to": alert["expires"],
            "above": above, "below": below, "elsewhere": elsewhere,
            "de": {"event": alert["event_de"], "text": alert["description_de"], "advice": alert["instruction_de"]},
            "en": {"event": alert["event_en"], "text": alert["description_en"], "advice": alert["instruction_en"]},
        })
    found.sort(key=lambda w: (w["elsewhere"] is not None, -w["level"], w["from"], w["id"]))
    return {"area": answer["location"]["name"], "warnings": found}


# ------------------------------------------------------------------- forecast

def forecast(sid):
    """What to expect today and on the next days, from DWD's hourly forecast."""
    station = get_station(sid)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    query = {"tz": "Europe/Berlin", "date": (now - dt.timedelta(hours=24)).isoformat(),
             "last_date": (now + dt.timedelta(days=12)).isoformat()}
    answer = brightsky("/weather", dict(query, dwd_station_id=sid))
    source = answer and forecast_source(answer)
    if not source:  # take the nearest place that has one
        answer = brightsky("/weather", dict(query, lat=station["lat"], lon=station["lon"], max_dist=20000))
        source = answer and forecast_source(answer)
    if not source or abs(source["height"] - station["height"]) > 300:
        return {"days": []}

    points, sums, today = {}, {}, None
    times = {dt.datetime.fromisoformat(hour["timestamp"]): hour for hour in answer["weather"]}
    for at, hour in times.items():  # in German time
        if at <= now:
            today = at.date()
        points.setdefault(at.date(), []).append((at.hour, hour))
        # Rain, gusts and probabilities describe the hours before the time they are given for.
        sums.setdefault((at - dt.timedelta(hours=1)).date(), []).append(hour)
    days = []
    for day, hours in points.items():
        temperatures = [h["temperature"] for _, h in hours if h["temperature"] is not None]
        if (today and day < today) or len(temperatures) < 20:  # only a part of the day is known
            continue
        before = sums.get(day, [])
        rain = [h["precipitation"] for h in before if h["precipitation"] is not None]
        gusts = [h["wind_gust_speed"] for h in before if h["wind_gust_speed"] is not None]
        chances = [h[key] for h in before for key in ("precipitation_probability", "precipitation_probability_6h")
                   if h[key] is not None]
        days.append({
            "date": day, "today": day == today,
            "low": min(temperatures), "high": max(temperatures),
            "rain": round(sum(rain), 1) if rain else None,
            "chance": max(chances, default=None), "gust": max(gusts, default=None),
            "icon": day_icon([h for at, h in hours if 6 <= at <= 21], before, sum(rain)),
            "hours": coming_hours(times, day, now),
        })
        if day == today:  # hour by hour, to add what is still missing to what was measured
            days[-1]["rains"] = [{"until": h["timestamp"], "rain": h["precipitation"]} for h in before]
    return {"days": days, "km": round(distance(station, source), 1),
            "higher": round(source["height"] - station["height"])}


def coming_hours(times, day, now):
    """A day hour by hour, without the hours that are already over."""
    hours = []
    for at, hour in times.items():
        end = at + dt.timedelta(hours=1)
        if at.date() != day or end <= now or end not in times:
            continue
        during = times[end]  # rain, gusts and the symbol describe the hour before their time
        hours.append({
            "time": hour["timestamp"], "temperature": hour["temperature"], "wind": hour["wind_speed"],
            "icon": during["icon"], "rain": during["precipitation"],
            "chance": during["precipitation_probability"], "gust": during["wind_gust_speed"],
        })
    return hours


def forecast_source(answer):
    return next((s for s in answer["sources"] if s["observation_type"] == "forecast"), None)


def day_icon(daytime, hours, rain):
    """One word for the weather of a whole day, in the way Bright Sky names it for an hour."""
    icons = [h["icon"] for h in hours]
    for rare in ("thunderstorm", "hail"):
        if rare in icons:
            return rare
    if rain >= 1:
        kinds = [h["condition"] for h in hours if h["precipitation"] and h["condition"] in ("rain", "sleet", "snow")]
        return max(("rain", "sleet", "snow"), key=kinds.count)
    if 2 * sum(1 for h in daytime if h["icon"] == "fog") > len(daytime):
        return "fog"
    clouds = [h["cloud_cover"] for h in daytime if h["cloud_cover"] is not None]
    if not clouds:
        return None
    cover = sum(clouds) / len(clouds)
    return "cloudy" if cover >= 80 else "partly-cloudy-day" if cover >= 25 else "clear-day"


# -------------------------------------------------------------------- history

def parse_daily(zip_bytes):
    """Read the daily table out of a DWD zip file: {date: {name: value or None}}."""
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
        name = next((n for n in archive.namelist() if n.startswith("produkt_klima_tag")), None)
        if name is None:  # some files only describe the station and hold no values
            return {}
        lines = archive.read(name).decode("latin1").splitlines()
    header = [h.strip() for h in lines[0].split(";")]
    date_at = header.index("MESS_DATUM")
    wanted = [(header.index(col), key) for col, key in COLUMNS.items()]
    days = {}
    for line in lines[1:]:
        cells = line.split(";")
        if len(cells) < len(header):
            continue
        values = {}
        for index, key in wanted:
            number = float(cells[index])
            if number <= -999:  # DWD's marker for "not measured"
                number = None
            elif key == "gust":
                number = round(number * 3.6, 1)
            values[key] = number
        days[parse_day(cells[date_at].strip())] = values
    return days


def recent_archive(sid):
    return cached_download("%s/recent/tageswerte_KL_%s_akt.zip" % (DWD, sid), "recent_%s.zip" % sid, HOUR)


# DWD has removed the sunshine sensors of many stations. Since April 2024 it works out the sunshine
# at the place of nearly every station from satellite images and ground measurements instead.
DERIVED_SINCE = dt.date(2024, 4, 1)


def derived_place(station):
    """The number under which DWD publishes the derived sunshine for the place of a station, or None."""
    text = cached_download(DERIVED + "/recent/sd_duett_Beschreibung_Stationen.txt", "sunshine.txt", 7 * DAY)
    best = (1, None)  # not further away than 1 km
    for line in text.decode("latin1").splitlines():
        match = STATION_LINE.match(line)
        if match:
            place = {"lat": float(match[5]), "lon": float(match[6])}
            best = min(best, (distance(station, place), match[1]), key=lambda b: b[0])
    return best[1]


def derived_sunshine(station):
    """The hours of sunshine of each day from satellite data: {date: hours}."""
    place = derived_place(station)
    if not place:
        return {}
    listing = cached_download(DERIVED + "/historical/", "sunshine.html", DAY).decode("latin1")
    names = set(re.findall(r"stundenwerte_duett_SD_%s_\d+_\d+_hist\.zip" % place, listing))
    archives = [cached_download(DERIVED + "/historical/" + name, name, 30 * DAY) for name in sorted(names)]
    for old in CACHE.glob("stundenwerte_duett_SD_%s_*_hist.zip" % place):
        if names and old.name not in names:
            old.unlink(missing_ok=True)
    archives.append(cached_download(
        "%s/recent/stundenwerte_duett_SD_%s_akt.zip" % (DERIVED, place), "sunshine_%s.zip" % place, HOUR))
    minutes = {}
    for data in archives:  # the recent file overlaps with the archive
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            name = next(n for n in archive.namelist() if n.startswith("produkt"))
            rows = [line.split(";") for line in archive.read(name).decode("latin1").splitlines()]
        value_at = [h.strip() for h in rows[0]].index("SD_DUETT")
        for cells in rows[1:]:
            if len(cells) > value_at and float(cells[value_at]) >= 0:
                minutes[cells[1].strip()] = float(cells[value_at])
    days = {}
    for hour, value in minutes.items():
        days.setdefault(hour[:8], []).append(value)
    # Single hours are missing now and then. With more than two the day would look too dark.
    return {parse_day(day): round(sum(values) / 60, 2) for day, values in days.items() if len(values) >= 22}


KEEP_IN_MEMORY = 10  # stations; a long record takes some 15 MB
_days = {}
_days_lock = threading.Lock()


def daily_values(sid):
    """Every daily value on record for a station since its first temperature, oldest first."""
    with _days_lock:
        kept = _days.pop(sid, None)
        if kept and time.time() - kept[0] < HOUR:
            _days[sid] = kept  # now the most recently used
            return kept[1]

    days = parse_daily(recent_archive(sid)) if sid in recent_files() else {}
    listing = cached_download(DWD + "/historical/", "historical.html", DAY).decode("latin1")
    # New stations have no archive file yet. Archived values win, they are fully checked.
    names = set(re.findall(r"tageswerte_KL_%s_\d+_\d+_hist\.zip" % sid, listing))
    for name in sorted(names):
        days.update(parse_daily(cached_download(DWD + "/historical/" + name, name, 30 * DAY)))
    for old in CACHE.glob("tageswerte_KL_%s_*_hist.zip" % sid):
        if names and old.name not in names:  # DWD renames the archive every year
            old.unlink(missing_ok=True)

    # Rain was often measured long before temperature; start where temperature starts.
    first = min((d for d, v in days.items() if v["high"] is not None or v["low"] is not None), default=None)
    days = {d: days[d] for d in sorted(days) if d >= first} if first else {}

    read_at = time.time()
    gaps = [d for d, v in days.items() if d >= DERIVED_SINCE and v["sun"] is None]
    if gaps:
        try:
            sunshine = derived_sunshine(all_stations()[sid])
        except (OSError, ValueError, KeyError, IndexError, StopIteration, zipfile.BadZipFile) as error:
            print("No derived sunshine for %s: %r" % (sid, error), file=sys.stderr, flush=True)
            sunshine = {}
            read_at -= HOUR - 300  # try again in five minutes
        for day in gaps:
            if day in sunshine:
                days[day].update(sun=sunshine[day], derived=True)
    with _days_lock:
        _days[sid] = (read_at, days)
        while len(_days) > KEEP_IN_MEMORY:
            del _days[next(iter(_days))]
    return days


# A former station counts as a stand-in when it was this close.
NEAR_KM, NEAR_HEIGHT, WORTHWHILE = 10, 50, 5 * 365


def earlier_station(station, first):
    """The nearest former station that adds at least five years of temperatures before first."""
    near = [s for s in all_stations().values()
            if not s["active"] and (first - s["first"]).days >= WORTHWHILE
            and abs(s["height"] - station["height"]) <= NEAR_HEIGHT and distance(s, station) <= NEAR_KM]
    for other in sorted(near, key=lambda s: distance(s, station)):
        days = daily_values(other["id"])
        if sum(1 for d, v in days.items() if d < first and v["high"] is not None) >= WORTHWHILE:
            return other, days
    return None, {}


def compare(own, other):
    """How much warmer the other station was, on the days when both measured."""
    both = [d for d in own if d in other and None not in
            (own[d]["high"], own[d]["low"], other[d]["high"], other[d]["low"])]
    if len(both) < 180:
        return None
    return {
        "from": both[0], "to": both[-1],
        "high": mean(other[d]["high"] - own[d]["high"] for d in both),
        "low": mean(other[d]["low"] - own[d]["low"] for d in both),
    }


def places(sid):
    """When DWD opened a station, and when it was moved by more than 200 m."""
    with zipfile.ZipFile(io.BytesIO(recent_archive(sid))) as archive:
        name = next((n for n in archive.namelist() if re.match(r"Metadaten_Geographie.*\.txt$", n)), None)
        lines = archive.read(name).decode("latin1").splitlines()[1:] if name else []
    stays = []
    for line in lines:
        cells = [c.strip() for c in line.split(";")]
        if len(cells) > 5 and re.fullmatch(r"\d{8}", cells[4]):
            stays.append({"lat": float(cells[2]), "lon": float(cells[3]), "date": parse_day(cells[4])})
    stays.sort(key=lambda s: s["date"])
    moves = [{"date": b["date"], "km": round(distance(a, b), 1)} for a, b in zip(stays, stays[1:])]
    return {"opened": stays[0]["date"] if stays else None, "moves": [m for m in moves if m["km"] >= 0.2]}


def years_before(day, years):
    try:
        return day.replace(year=day.year - years)
    except ValueError:  # 29 February
        return day.replace(year=day.year - years, day=28)


def period(name, first, last):
    if name == "30d":
        start, end = last - dt.timedelta(days=29), last
    elif name == "12m":
        start, end = years_before(last, 1) + dt.timedelta(days=1), last
    elif name == "10y":
        # Begin with a whole month, because this period is shown month by month.
        start = (years_before(last, 10).replace(day=1) + dt.timedelta(days=32)).replace(day=1)
        end = last
    elif re.fullmatch(r"\d{4}", name) and first.year <= int(name) <= last.year:
        start, end = dt.date(int(name), 1, 1), dt.date(int(name), 12, 31)
    elif name == "all":
        start, end = first, last
    else:
        raise NotFound("Unknown period: %s" % name)
    return max(start, first), min(end, last)


def record(days, key, pick):
    """The extreme value of one measurement, the latest day it occurred, and how often."""
    values = [(v[key], day) for day, v in days.items() if v[key] is not None]
    if not values:
        return None
    best = pick(value for value, _ in values)
    dates = [day for value, day in values if value == best]
    return {"value": best, "date": dates[-1], "times": len(dates),
            "days": len(values), "since": values[0][1]}


def mean(values):
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 1) if values else None


def summarise(label, expected, rows):
    """Condense the days of one chart step (a day, a month or a year) into one row."""
    highs = [r["high"] for r in rows if r["high"] is not None]
    lows = [r["low"] for r in rows if r["low"] is not None]
    rain = [r["rain"] for r in rows if r["rain"] is not None]
    enough = 0.9 * expected
    means = [r["mean"] for r in rows if r["mean"] is not None]
    return {
        "t": label,
        "high": max(highs) if highs else None,
        "low": min(lows) if lows else None,
        # Averages and sums are misleading when many days are missing.
        "mean": mean(means) if means and len(means) >= enough else None,
        "rain": round(sum(rain), 1) if rain and len(rain) >= enough else None,
        "days": max(len(highs), len(lows)),
        "rain_days": len(rain),
        "expected": expected,
    }


def series(days, start, end):
    length = (end - start).days + 1
    if length <= 400:
        step, size = "day", 10
    elif length <= 12 * 366:
        step, size = "month", 7
    else:
        step, size = "year", 4
    # Begin at the start of the first month or year, so that a station which opened
    # in August is known to miss seven months and does not pass for a dry year.
    if step != "day":
        start = start.replace(day=1)
    if step == "year":
        start = start.replace(month=1)
    # Walk the calendar, not the data, so that gaps stay visible as gaps.
    groups, day = {}, start
    while day <= end:
        group = groups.setdefault(day.isoformat()[:size], [0, []])
        group[0] += 1
        if day in days:
            group[1].append(days[day])
        day += dt.timedelta(days=1)
    return step, [summarise(label, n, rows) for label, (n, rows) in groups.items()]


MONTH_LENGTHS = [28.25 if month == 2 else calendar.monthrange(2001, month)[1] for month in range(1, 13)]


def months(days):
    table = []
    for month in range(1, 13):
        part = {day: v for day, v in days.items() if day.month == month}
        rain = [v["rain"] for v in part.values() if v["rain"] is not None]
        table.append({
            "month": month,
            "high": mean(v["high"] for v in part.values()),
            "low": mean(v["low"] for v in part.values()),
            "highest": record(part, "high", max),
            "lowest": record(part, "low", min),
            "rain": round(sum(rain) / len(rain) * MONTH_LENGTHS[month - 1]) if rain else None,
        })
    return table


def rain_by_month(days):
    """The rain of every year and its months, with how many days are missing in each month.

    There is no sum where more than a tenth of the days is missing. Months that are yet to come are None.
    """
    last, fell = next(reversed(days)), {}
    for day, values in days.items():
        if values["rain"] is not None:
            fell.setdefault((day.year, day.month), []).append(values["rain"])
    years = []
    for year in range(next(iter(days)).year, last.year + 1):
        months, found, expected = [], [], 0
        for month in range(1, 13):
            if (year, month) > (last.year, last.month):
                months.append(None)
                continue
            length = last.day if (year, month) == (last.year, last.month) else calendar.monthrange(year, month)[1]
            rain = fell.get((year, month), [])
            months.append({"rain": round(sum(rain), 1) if len(rain) >= 0.9 * length else None,
                           "missing": length - len(rain)})
            found += rain
            expected += length
        years.append({"year": year, "months": months,
                      "rain": round(sum(found), 1) if len(found) >= 0.9 * expected else None})
    return years


SPECIAL_DAYS = {  # as DWD defines them
    "hot": ("high", lambda value: value >= 30),
    "summer": ("high", lambda value: value >= 25),
    "frost": ("low", lambda value: value < 0),
    "ice": ("high", lambda value: value < 0),
}


def special_days(days):
    """How many hot, summer, frost and ice days every year had, and how many each month usually has.

    There is no number for a year in which more than a tenth of the days is missing.
    """
    first, last = next(iter(days)), next(reversed(days))
    measured, found = {}, {}
    for day, values in days.items():
        for key in ("high", "low"):
            if values[key] is not None:
                for when in (day.year, "%02d" % day.month):
                    measured[key, when] = measured.get((key, when), 0) + 1
        for kind, (key, belongs) in SPECIAL_DAYS.items():
            if values[key] is not None and belongs(values[key]):
                for when in (day.year, "%02d" % day.month):
                    found[kind, when] = found.get((kind, when), 0) + 1
    years = []
    for year in range(first.year, last.year + 1):
        expected = (min(last, dt.date(year, 12, 31)) - dt.date(year, 1, 1)).days + 1
        row = {"year": year, "expected": expected,
               "highs": measured.get(("high", year), 0), "lows": measured.get(("low", year), 0)}
        for kind, (key, _) in SPECIAL_DAYS.items():
            enough = measured.get((key, year), 0) >= 0.9 * expected
            row[kind] = found.get((kind, year), 0) if enough else None
        years.append(row)
    usual = {}
    for kind, (key, _) in SPECIAL_DAYS.items():
        usual[kind] = [round(found.get((kind, "%02d" % m), 0) / measured[key, "%02d" % m] * MONTH_LENGTHS[m - 1], 2)
                       if (key, "%02d" % m) in measured else None for m in range(1, 13)]
    return {"years": years, "usual": usual}


def usual_months(measured, found, digits):
    """What each of the twelve months has on average, from the measured days and the sum of each of them."""
    return [round(found[m] / measured[m] * MONTH_LENGTHS[m], digits) if measured[m] else None for m in range(12)]


def usual_sunshine(days):
    """The usual hours of sunshine of each month. With less than five years nobody knows what is usual."""
    measured, found = [0] * 12, [0] * 12
    for day, values in days.items():
        if values["sun"] is not None:
            measured[day.month - 1] += 1
            found[day.month - 1] += values["sun"]
    return usual_months(measured, found, 0) if sum(measured) >= 0.9 * 5 * 365 and all(measured) else None


def totals(days, start, end):
    """Rain, sunshine and special days of a period.

    "sum" is missing if more than a tenth of the days is. "year" is what an average year of the period had.
    It is put together from its months, so that a gap in winter does not make a year look warm.
    """
    expected = (end - start).days + 1
    result = {}
    for kind, (key, belongs) in {"rain": ("rain", None), "sun": ("sun", None), **SPECIAL_DAYS}.items():
        measured, found, since, until = [0] * 12, [0] * 12, None, None
        for day, values in days.items():
            value = values[key]
            if value is not None:
                since, until = since or day, day
                measured[day.month - 1] += 1
                found[day.month - 1] += belongs(value) if belongs else value
        result[kind] = {
            "sum": round(sum(found), 1) if sum(measured) >= 0.9 * expected else None,
            "days": sum(measured), "since": since, "until": until,
            "derived": sum(1 for v in days.values() if v.get("derived")) if kind == "sun" else 0,
            "year": round(sum(usual_months(measured, found, 2 if belongs else 0)), 2) if all(measured) else None,
        }
    return {"expected": expected, **result}


def measured_between(days):
    """The first and the last day with a value of each kind, because not everything was measured all the time."""
    found = {}
    for key in ("high", "low", "rain", "gust", "snow", "sun"):
        first = next((day for day in days if days[day][key] is not None), None)
        found[key] = first and [first, next(day for day in reversed(days) if days[day][key] is not None)]
    return found


def summer_days(start, end):
    """How many days of a period are between May and September."""
    return sum(max(0, (min(end, dt.date(year, 9, 30)) - max(start, dt.date(year, 5, 1))).days + 1)
               for year in range(start.year, end.year + 1))


def missing_days(days, start, end, long):
    """For which values days are missing, as {key: [missing, all]}.

    A long period counts from the first to the last value, and only if more than one day in twenty is
    missing: hardly any station has measured for decades without a gap.
    """
    found = {}
    for key, between in measured_between(days).items():
        if not between:
            continue
        first, last = between if long else (start, end)
        length = expected = (last - first).days + 1
        measured = [day for day, values in days.items() if values[key] is not None]
        if key == "snow":  # many stations do not report it in summer
            measured = [day for day in measured if not 5 <= day.month <= 9]
            expected -= summer_days(first, last)
        missing = expected - len(measured)
        if missing > (0.05 * expected if long else 0):
            found[key] = [missing, length]
    return found


def history(sid, period_name, today, extend=True):
    station = get_station(sid)
    days = daily_values(sid)
    if not days:
        raise NoTemperatures("DWD has no daily temperatures on record for this station.")
    own_first = first = next(iter(days))
    other, other_days = earlier_station(station, own_first)
    earlier = None
    if other:
        before = {d: v for d, v in other_days.items() if d < own_first}
        earlier = {
            "name": other["name"], "km": round(distance(station, other), 1),
            "higher": other["height"] - station["height"],
            "first": next(iter(before)), "last": next(reversed(before)),
            "difference": compare(days, other_days), "used": extend,
        }
        if extend:
            first = earlier["first"]
            days = {**before, **days}
    last = next(reversed(days))
    start, end = period(period_name, first, last)
    chosen = {day: v for day, v in days.items() if start <= day <= end}
    step, rows = series(chosen, start, end)
    same_day = {day: v for day, v in days.items() if (day.month, day.day) == today}
    sunniest = record(chosen, "sun", max)
    if sunniest:
        sunniest["derived"] = bool(chosen[sunniest["date"]].get("derived"))
    return {
        "station": station,
        "first": first, "last": last,
        "own_first": own_first, "earlier": earlier, "places": places(sid),
        "from": start, "to": end,
        "records": {
            "high": record(chosen, "high", max),
            "low": record(chosen, "low", min),
            "rain": record(chosen, "rain", max),
            "gust": record(chosen, "gust", max),
            "snow": record(chosen, "snow", max),
            "sun": sunniest,
        },
        "totals": totals(chosen, start, end), "usual_sun": usual_sunshine(days),
        "measured": measured_between(days), "missing": missing_days(chosen, start, end, step != "day"),
        "step": step, "series": rows,
        "months": months(days),
        "rain_years": rain_by_month(days),
        "special_days": special_days(days),
        "today": {
            "high": record(same_day, "high", max),
            "low": record(same_day, "low", min),
            "usual_high": mean(v["high"] for v in same_day.values()),
            "usual_low": mean(v["low"] for v in same_day.values()),
        },
    }


# ----------------------------------------------------------------- rain radar

RADAR_WIDTH, RADAR_HEIGHT = 1100, 1200  # DWD's grid has one value per square kilometre
RADAR_REACH = 150  # km around the station
RADAR_AGE = 120  # seconds; there is a new picture every five minutes
RAIN_STEPS = (1, 5, 21, 42, 84, 417)  # in 0.01 mm per five minutes: 0.1, 0.6, 2.5, 5, 10 and 50 mm per hour


def radar_grid(lat, lon):
    """Where a place is on DWD's radar grid: x and y in km, with whole numbers in the middle of a cell.

    The grid is a polar stereographic map, true to scale at 60 degrees north.
    """
    a, b = 6378137.0, 6356752.314140356
    e = math.sqrt(1 - b * b / (a * a))

    def t(degrees):
        phi = math.radians(degrees)
        return math.tan(math.pi / 4 - phi / 2) / ((1 - e * math.sin(phi)) / (1 + e * math.sin(phi))) ** (e / 2)

    true = math.radians(60)
    scale = a * math.cos(true) / math.sqrt(1 - (e * math.sin(true)) ** 2) / t(60)
    r, angle = scale * t(lat), math.radians(lon - 10)
    return (543196.83521776402 + r * math.sin(angle)) / 1000, (r * math.cos(angle) - 3622588.8619310018) / 1000


# The strength of rain for every value below 256, for bytes.translate()
_STRENGTHS = bytes(48 + sum(value >= step for step in RAIN_STEPS) for value in range(256))


def rain_strengths(raw):
    """Turn the radar's values (two bytes each, low byte first) into one digit each, from 0 for dry to 6."""
    low, high = raw[0::2], raw[1::2]
    digits = bytearray(low.translate(_STRENGTHS))
    for match in re.finditer(rb"[^\0]", high):  # only very heavy rain needs the second byte
        at = match.start()
        digits[at] = 48 + sum(high[at] * 256 + low[at] >= step for step in RAIN_STEPS)
    return bytes(digits)


_radar = {}
_radar_lock = threading.Lock()


def radar(sid, area):
    """The rain from an hour ago until two hours ahead, around the station or in all of Germany."""
    station = get_station(sid)
    if area not in ("station", "germany"):
        raise NotFound("Unknown area: %s" % area)
    key = sid if area == "station" else area
    with _radar_lock:
        for old in [k for k, (read_at, _) in _radar.items() if time.time() - read_at > RADAR_AGE]:
            del _radar[old]
        if key in _radar:
            return _radar[key][1]
    answer = read_radar(station if area == "station" else None)
    with _radar_lock:
        _radar[key] = (time.time(), answer)
    return answer


def read_radar(station):
    now = dt.datetime.now(dt.timezone.utc).replace(second=0, microsecond=0)
    query = {"format": "compressed", "date": (now - dt.timedelta(minutes=62)).isoformat(),
             "last_date": (now + dt.timedelta(minutes=122)).isoformat()}
    if station:
        query.update(lat=station["lat"], lon=station["lon"], distance=RADAR_REACH * 1000)
    answer = brightsky("/radar", query)
    if not answer or not answer["radar"]:
        raise NotFound("There is no radar picture.")
    top, left, bottom, right = answer.get("bbox") or (0, 0, RADAR_HEIGHT - 1, RADAR_WIDTH - 1)
    width, height = right - left + 1, bottom - top + 1
    step = 1 if station else 2  # all of Germany is shown smaller, so every other value will do
    frames = answer["radar"]
    if not station:
        # Every ten minutes, counted from the newest picture that was measured.
        newest = max(i for i, frame in enumerate(frames) if frame["source"].endswith(frame["timestamp"]))
        frames = frames[newest % 2::2]
    result = {"left": left, "top": top, "width": len(range(0, width, step)), "height": len(range(0, height, step)),
              "step": step, "frames": []}
    if station:
        x, y = radar_grid(station["lat"], station["lon"])
        result.update(x=round(x, 2), y=round(y, 2))
    for frame in frames:
        raw = zlib.decompress(base64.b64decode(frame["precipitation_5"]))
        if len(raw) != 2 * width * height:
            raise ValueError("The radar picture has an unexpected size.")
        digits = rain_strengths(raw)
        if step > 1:
            digits = b"".join(digits[row * width:(row + 1) * width:step] for row in range(0, height, step))
        shown = {"time": frame["timestamp"], "ahead": not frame["source"].endswith(frame["timestamp"]),
                 "cells": digits.decode()}
        if station:  # mm per hour, averaged over the nine square kilometres around the station
            column, row = round(x) - left, round(y) - top
            around = [2 * (r * width + c) for r in range(row - 1, row + 2) for c in range(column - 1, column + 2)
                      if 0 <= r < height and 0 <= c < width]
            shown["here"] = round(sum(raw[i] + 256 * raw[i + 1] for i in around) / len(around) * 0.12, 2)
        result["frames"].append(shown)
    return result


# ----------------------------------------------------------------- comparison

# What a typical year is described with: which daily value counts, and how.
TYPICAL = {
    "high": ("high", None), "low": ("low", None), "mean": ("mean", None),
    "rain": ("rain", None), "sun": ("sun", None),
    "frost": ("low", lambda v: v < 0), "summer": ("high", lambda v: v >= 25), "hot": ("high", lambda v: v >= 30),
    "wet": ("rain", lambda v: v >= 1), "snow": ("snow", lambda v: v >= 1),
}


def side_by_side(sid, other_sid):
    """Two stations over the same time, so that a longer record does not win by its length alone."""
    stations = [get_station(sid), get_station(other_sid)]
    records = [daily_values(s["id"]) for s in stations]
    if not all(records):
        raise NoTemperatures("DWD has no daily temperatures on record for one of these stations.")
    first, last = max(next(iter(r)) for r in records), min(next(reversed(r)) for r in records)
    shared = [day for day in records[0] if first <= day <= last and day in records[1]]
    sides = [{"station": s, "records": {}, "typical": {}} for s in stations]

    for key, pick in (("high", max), ("low", min), ("rain", max), ("gust", max), ("snow", max), ("sun", max)):
        # Gusts or sunshine often came later than temperature, and not at both stations at once.
        starts = [next((d for d, v in r.items() if d >= first and v[key] is not None), None) for r in records]
        for side, values in zip(sides, records):
            side["records"][key] = None if None in starts else record(
                {d: v for d, v in values.items() if max(starts) <= d <= last}, key, pick)

    for name, (key, counts) in TYPICAL.items():
        # Averages only use days when both measured: a gap in a cold winter would make a station look warm.
        both = [d for d in shared if records[0][d][key] is not None and records[1][d][key] is not None]
        for side, values in zip(sides, records):
            by_month = [[] for _ in range(12)]
            for day in both:
                value = values[day][key]
                by_month[day.month - 1].append(counts(value) if counts else value)
            if min(map(len, by_month)) < 60:  # less than about two years
                side["typical"][name] = None
                continue
            averages = [sum(month) / len(month) for month in by_month]
            total = sum(a * length for a, length in zip(averages, MONTH_LENGTHS))
            side["typical"][name] = round(total if counts or key in ("rain", "sun") else total / 365.25, 1)
            if name == "mean":
                side["months"] = [round(a, 1) for a in averages]
    derived = any(v.get("derived") for r in records for d, v in r.items() if first <= d <= last)
    return {"from": first, "to": last, "km": round(distance(*stations), 1), "derived": derived, "sides": sides}


# ----------------------------------------------------------------- web server

# For phones that save the page to the home screen.
APP_NAMES = {"de": "Wetterstationen", "en": "Weather stations"}


def manifest(language):
    name = APP_NAMES.get(language, APP_NAMES["en"])
    return {
        "name": name, "short_name": name, "start_url": "/", "display": "browser",
        "icons": [{"src": "/icon.png", "sizes": "512x512", "type": "image/png", "purpose": purpose}
                  for purpose in ("any", "maskable")],
    }


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        try:
            if url.path == "/":
                return self.reply(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
            if url.path == "/icon.png":
                return self.reply(200, (HERE / "icon.png").read_bytes(), "image/png")
            if url.path == "/manifest.webmanifest":
                return self.reply(200, json.dumps(manifest(query.get("lang"))).encode(), "application/manifest+json")
            if url.path == "/api/stations":
                stations = sorted(load_stations().values(), key=lambda s: s["name"])
                return self.reply_json(200, stations)
            if url.path == "/api/places":
                return self.reply_json(200, find_places(query.get("q", "")))
            if url.path == "/api/live":
                return self.reply_json(200, live(query.get("id", "")))
            if url.path == "/api/warnings":
                return self.reply_json(200, official_warnings(query.get("id", "")))
            if url.path == "/api/forecast":
                return self.reply_json(200, forecast(query.get("id", "")))
            if url.path == "/api/radar":
                return self.reply_json(200, radar(query.get("id", ""), query.get("area", "station")))
            if url.path == "/map.json":
                return self.reply(200, (HERE / "map.json").read_bytes(), "application/json")
            if url.path == "/api/compare":
                return self.reply_json(200, side_by_side(query.get("id", ""), query.get("with", "")))
            if url.path == "/api/history":
                match = re.fullmatch(r"(\d\d)-(\d\d)", query.get("today", ""))
                now = dt.date.today()
                today = (int(match[1]), int(match[2])) if match else (now.month, now.day)
                return self.reply_json(
                    200, history(query.get("id", ""), query.get("period", "all"), today,
                                 query.get("extend") != "no"))
            self.reply_json(404, {"error": "Page not found."})
        except NotFound as error:
            self.reply_json(404, {"error": str(error), "code": error.code})
        except (BrokenPipeError, ConnectionResetError):
            pass  # the browser went away
        except OSError as error:
            print("Download failed: %s" % error, file=sys.stderr, flush=True)
            self.reply_json(502, {"error": "The weather service did not answer.", "code": "no_answer"})
        except (ValueError, KeyError, zipfile.BadZipFile) as error:
            print("Unexpected data: %r" % error, file=sys.stderr, flush=True)
            self.reply_json(502, {"error": "The weather service sent unreadable data.", "code": "bad_data"})

    def reply_json(self, status, data):
        self.reply(status, json.dumps(data, default=str).encode(), "application/json")

    def reply(self, status, body, kind):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        if len(body) > 20000 and kind != "image/png" and "gzip" in self.headers.get("Accept-Encoding", ""):
            body = gzip.compress(body, 5)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description="Weather for any DWD station in Germany.")
    parser.add_argument("--host", default="127.0.0.1", help="0.0.0.0 allows other devices to connect")
    parser.add_argument("--port", type=int, default=8420)
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser window")
    options = parser.parse_args()
    try:
        server = ThreadingHTTPServer((options.host, options.port), Handler)
    except OSError as error:
        sys.exit("Port %d cannot be opened (%s). Try: python3 weather.py --port %d"
                 % (options.port, error.strerror, options.port + 1))
    address = "http://localhost:%d" % options.port
    print("Weather is running at %s  (press Ctrl+C to stop)" % address, flush=True)
    threading.Thread(target=prepare_places, daemon=True).start()
    if not options.no_browser:
        webbrowser.open(address)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()


if __name__ == "__main__":
    main()
