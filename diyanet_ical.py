#!/usr/bin/env python3
"""
Diyanet prayer times -> iCalendar subscription feed.

Uses the Awqat Salah API (https://awqatsalah.diyanet.gov.tr) to pull prayer
times for one city/district and writes an .ics file that the iOS Calendar app
(or any calendar) can subscribe to.

Standard library only; Python 3.9+.

Commands
  find-city   Interactively look up the Diyanet city ID for your location
  update      Fetch the next ~30 days from the API, merge into the cache, write the .ics
  build       Rebuild the .ics from the cache only (no API calls)
  serve       Serve the .ics over HTTP and refresh it automatically

Data sources (SOURCE):
  ezanvakti  https://ezanvakti.emushaf.net, a free mirror of Diyanet times, no login (default)
  awqat      the official https://awqatsalah.diyanet.gov.tr API, needs an account

Configuration comes from environment variables (or a .env file next to this script):
  SOURCE                        ezanvakti | awqat  (default ezanvakti)
  CITY_ID                       city/district ID for that source (from find-city)
  CITY_NAME                     name shown in the calendar (optional)
  AWQAT_EMAIL, AWQAT_PASSWORD   Awqat Salah account (only for SOURCE=awqat)
  TIMEZONE                      IANA zone of that city, e.g. Europe/Brussels (recommended;
                                without it the computer's own zone is used)
  LANGUAGE                      en | tr          (default en)
  EVENT_MINUTES                 event length      (default 20)
  ALARM_MINUTES                 alert N minutes before; empty = no alert (default empty)
  INCLUDE_SUNRISE               1 | 0            (default 1)
  OUTPUT                        .ics path         (default public/prayer-times.ics)
  CACHE                         cache path        (default data/prayer-times.json)
  KEEP_PAST_DAYS                days of history kept in the feed (default 14)
"""
from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore

BASE_URL = "https://awqatsalah.diyanet.gov.tr"
HERE = Path(__file__).resolve().parent
USER_AGENT = "diyanet-prayer-ical/1.0"

PRAYERS = [
    # (api field, english, turkish, is_prayer)
    ("fajr", "Fajr", "İmsak", True),
    ("sunrise", "Sunrise", "Güneş", False),
    ("dhuhr", "Dhuhr", "Öğle", True),
    ("asr", "Asr", "İkindi", True),
    ("maghrib", "Maghrib", "Akşam", True),
    ("isha", "Isha", "Yatsı", True),
]


# --------------------------------------------------------------------------- config

def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


def env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def resolve(path_str: str) -> Path:
    p = Path(path_str)
    return p if p.is_absolute() else HERE / p


# --------------------------------------------------------------------------- API client

class ApiError(RuntimeError):
    pass


class AwqatClient:
    def __init__(self, email: str, password: str):
        self.email = email
        self.password = password
        self.token: str | None = None

    def _request(self, method: str, path: str, body: dict | None = None, auth: bool = True):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(BASE_URL + path, data=data, method=method)
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", USER_AGENT)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if auth:
            if not self.token:
                self.login()
            req.add_header("Authorization", f"Bearer {self.token}")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            if e.code == 429:
                raise ApiError(f"Quota exceeded for {path} (HTTP 429). Try again tomorrow. {detail}")
            raise ApiError(f"HTTP {e.code} for {path}: {detail}") from None
        except urllib.error.URLError as e:
            raise ApiError(f"Network error for {path}: {e.reason}") from None
        if isinstance(payload, dict) and payload.get("success") is False:
            raise ApiError(f"API error for {path}: {payload.get('message')}")
        return payload.get("data") if isinstance(payload, dict) and "data" in payload else payload

    def login(self) -> None:
        data = self._request("POST", "/Auth/Login",
                             {"email": self.email, "password": self.password}, auth=False)
        token = (data or {}).get("accessToken")
        if not token:
            raise ApiError("Login succeeded but no accessToken was returned")
        self.token = token

    def countries(self):
        return self._request("GET", "/api/Place/Countries")

    def states(self, country_id: int):
        return self._request("GET", f"/api/Place/States/{country_id}")

    def cities(self, state_id: int):
        return self._request("GET", f"/api/Place/Cities/{state_id}")

    def city_detail(self, city_id: int):
        return self._request("GET", f"/api/Place/CityDetail/{city_id}")

    def monthly(self, city_id: int):
        return self._request("GET", f"/api/PrayerTime/Monthly/{city_id}")


class EzanVaktiClient:
    """ezanvakti.emushaf.net: same Diyanet data, no authentication.

    Its responses use Turkish field names; this maps them to the Awqat Salah
    names so the rest of the program handles both sources the same way.
    Its time-zone fields always describe Turkey, so they are ignored: the times
    themselves are local wall-clock times for the chosen place.
    """
    BASE = "https://ezanvakti.emushaf.net"

    def _get(self, path: str):
        req = urllib.request.Request(self.BASE + path, headers={
            "Accept": "application/json", "User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise ApiError(f"HTTP {e.code} for {path}") from None
        except urllib.error.URLError as e:
            raise ApiError(f"Network error for {path}: {e.reason}") from None

    @staticmethod
    def _places(rows, prefix):
        return [{"id": r[f"{prefix}ID"], "name": r.get(f"{prefix}Adi"),
                 "code": r.get(f"{prefix}AdiEn")} for r in rows or []]

    def countries(self):
        return self._places(self._get("/ulkeler"), "Ulke")

    def states(self, country_id: int):
        return self._places(self._get(f"/sehirler/{country_id}"), "Sehir")

    def cities(self, state_id: int):
        return self._places(self._get(f"/ilceler/{state_id}"), "Ilce")

    def city_detail(self, city_id: int):
        return None  # not offered by this API; use CITY_NAME

    def monthly(self, city_id: int):
        return [{
            "fajr": r.get("Imsak"), "sunrise": r.get("Gunes"), "dhuhr": r.get("Ogle"),
            "asr": r.get("Ikindi"), "maghrib": r.get("Aksam"), "isha": r.get("Yatsi"),
            "hijriDateLong": r.get("HicriTarihUzun"),
            "gregorianDateShortIso8601": r.get("MiladiTarihKisaIso8601") or r.get("MiladiTarihKisa"),
            "greenwichMeanTimeZone": None,
        } for r in self._get(f"/vakitler/{city_id}") or []]


def make_client():
    source = (env("SOURCE", "ezanvakti") or "ezanvakti").lower()
    if source == "ezanvakti":
        return EzanVaktiClient()
    if source != "awqat":
        sys.exit(f"Unknown SOURCE '{source}' (use ezanvakti or awqat).")
    email, password = env("AWQAT_EMAIL"), env("AWQAT_PASSWORD")
    if not email or not password:
        sys.exit("Set AWQAT_EMAIL and AWQAT_PASSWORD (in .env or the environment).")
    return AwqatClient(email, password)


# --------------------------------------------------------------------------- parsing

def parse_day(entry: dict) -> date:
    """Get the Gregorian date of one PrayerTime entry."""
    long_iso = entry.get("gregorianDateLongIso8601")
    if long_iso:
        return date.fromisoformat(long_iso[:10])
    short = entry.get("gregorianDateShortIso8601") or entry.get("gregorianDateShort")
    if short:
        for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(short, fmt).date()
            except ValueError:
                pass
    raise ValueError(f"Cannot find a date in entry: {entry}")


def normalize(entries: list[dict]) -> dict[str, dict]:
    """API entries -> {'YYYY-MM-DD': {fajr:..., ..., gmtOffset, hijri}}"""
    out: dict[str, dict] = {}
    for e in entries or []:
        day = parse_day(e)
        rec = {field: e.get(field) for field, *_ in PRAYERS}
        rec["gmtOffset"] = e.get("greenwichMeanTimeZone")
        rec["hijri"] = e.get("hijriDateLong")
        out[day.isoformat()] = rec
    return out


# --------------------------------------------------------------------------- cache

def load_cache(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"cityId": None, "cityName": None, "days": {}}


def save_cache(path: Path, cache: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def prune(cache: dict, keep_past_days: int) -> None:
    cutoff = (date.today() - timedelta(days=keep_past_days)).isoformat()
    cache["days"] = {d: v for d, v in cache["days"].items() if d >= cutoff}


# --------------------------------------------------------------------------- iCalendar

def ics_escape(text: str) -> str:
    return (text.replace("\\", "\\\\").replace(";", "\\;")
                .replace(",", "\\,").replace("\n", "\\n"))


def fold(line: str) -> str:
    """Fold lines to 75 octets as required by RFC 5545."""
    raw = line.encode("utf-8")
    if len(raw) <= 75:
        return line
    parts, current = [], b""
    for ch in line:
        b = ch.encode("utf-8")
        limit = 75 if not parts else 74
        if len(current) + len(b) > limit:
            parts.append(current.decode("utf-8"))
            current = b""
        current += b
    parts.append(current.decode("utf-8"))
    return "\r\n ".join(parts)


def to_utc(day: date, hhmm: str, tz_name: str | None, gmt_offset) -> datetime:
    hour, minute = (int(x) for x in hhmm.strip()[:5].split(":"))
    local = datetime(day.year, day.month, day.day, hour, minute)
    if tz_name and ZoneInfo is not None:
        return local.replace(tzinfo=ZoneInfo(tz_name)).astimezone(timezone.utc)
    if gmt_offset in (None, ""):
        return local.astimezone(timezone.utc)  # naive -> this computer's own zone
    return (local - timedelta(hours=float(gmt_offset))).replace(tzinfo=timezone.utc)


def build_ics(cache: dict, *, tz_name: str | None, lang: str, minutes: int,
              alarm: int | None, include_sunrise: bool) -> str:
    city = cache.get("cityName") or f"City {cache.get('cityId')}"
    title = f"Namaz Vakitleri – {city}" if lang == "tr" else f"Prayer Times – {city}"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    fmt = "%Y%m%dT%H%M%SZ"

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//diyanet-prayer-ical//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{ics_escape(title)}",
        "X-WR-CALDESC:" + ics_escape("Source: Diyanet İşleri Başkanlığı (awqatsalah.diyanet.gov.tr)"),
        "REFRESH-INTERVAL;VALUE=DURATION:PT12H",
        "X-PUBLISHED-TTL:PT12H",
    ]
    if tz_name:
        lines.append(f"X-WR-TIMEZONE:{tz_name}")

    for day_str in sorted(cache["days"]):
        rec = cache["days"][day_str]
        day = date.fromisoformat(day_str)
        for field, en, tr, is_prayer in PRAYERS:
            if not is_prayer and not include_sunrise:
                continue
            hhmm = rec.get(field)
            if not hhmm:
                continue
            start = to_utc(day, hhmm, tz_name, rec.get("gmtOffset"))
            length = minutes if is_prayer else 0
            end = start + timedelta(minutes=length)
            name = tr if lang == "tr" else en
            uid = hashlib.sha1(f"{cache.get('cityId')}-{day_str}-{field}".encode()).hexdigest()
            desc = f"{name} {hhmm} · {city}"
            if rec.get("hijri"):
                desc += f"\n{rec['hijri']}"
            lines += [
                "BEGIN:VEVENT",
                f"UID:{uid}@diyanet-prayer-ical",
                f"DTSTAMP:{stamp}",
                f"DTSTART:{start.strftime(fmt)}",
                f"DTEND:{end.strftime(fmt)}",
                f"SUMMARY:{ics_escape(name)}",
                f"DESCRIPTION:{ics_escape(desc)}",
                f"LOCATION:{ics_escape(city)}",
                "TRANSP:TRANSPARENT",
                "CATEGORIES:" + ("Prayer" if is_prayer else "Sun"),
            ]
            if alarm is not None and is_prayer:
                lines += [
                    "BEGIN:VALARM",
                    "ACTION:DISPLAY",
                    f"DESCRIPTION:{ics_escape(name)}",
                    f"TRIGGER:-PT{alarm}M",
                    "END:VALARM",
                ]
            lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(fold(l) for l in lines) + "\r\n"


# --------------------------------------------------------------------------- commands

def settings() -> dict:
    alarm = env("ALARM_MINUTES")
    return dict(
        tz_name=env("TIMEZONE"),
        lang=(env("LANGUAGE", "en") or "en").lower(),
        minutes=int(env("EVENT_MINUTES", "20")),
        alarm=int(alarm) if alarm else None,
        include_sunrise=env("INCLUDE_SUNRISE", "1") not in ("0", "false", "no"),
    )


def write_ics(cache: dict) -> Path:
    out = resolve(env("OUTPUT", "public/prayer-times.ics"))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(build_ics(cache, **settings()), encoding="utf-8", newline="")
    return out


def cmd_build(_args) -> None:
    cache = load_cache(resolve(env("CACHE", "data/prayer-times.json")))
    if not cache["days"]:
        sys.exit("Cache is empty; run `update` first.")
    out = write_ics(cache)
    print(f"Wrote {out} ({len(cache['days'])} days)")


def cmd_update(_args) -> None:
    city_id = env("CITY_ID") or env("AWQAT_CITY_ID")
    if not city_id:
        sys.exit("Set CITY_ID (find it with `find-city`).")
    cache_path = resolve(env("CACHE", "data/prayer-times.json"))
    cache = load_cache(cache_path)
    if str(cache.get("cityId")) != str(city_id):
        cache = {"cityId": city_id, "cityName": None, "days": {}}

    client = make_client()
    if env("CITY_NAME"):
        cache["cityName"] = env("CITY_NAME")
    elif not cache.get("cityName"):
        try:
            detail = client.city_detail(int(city_id)) or {}
            name = detail.get("name") or ""
            parent = detail.get("city") or ""
            cache["cityName"] = f"{name}, {parent}".strip(", ").title() or None
        except ApiError as e:
            print(f"warning: could not read city name: {e}", file=sys.stderr)

    fresh = normalize(client.monthly(int(city_id)))
    if not fresh:
        sys.exit("API returned no prayer times.")
    cache["days"].update(fresh)
    cache["updatedAt"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    prune(cache, int(env("KEEP_PAST_DAYS", "14")))
    save_cache(cache_path, cache)
    out = write_ics(cache)
    days = sorted(cache["days"])
    print(f"Fetched {len(fresh)} days for {cache['cityName'] or city_id}; "
          f"feed covers {days[0]} → {days[-1]}. Wrote {out}")


def _pick(items: list[dict], label: str) -> dict:
    if len(items) == 1:
        print(f"\n{label}: {items[0].get('name')} (only option)")
        return items[0]
    while True:
        query = input(f"\nSearch {label} (part of the name): ").strip().upper()
        hits = [i for i in items if query in (i.get("name") or "").upper()
                or query in (i.get("code") or "").upper()]
        if not hits:
            print("  no match, try again")
            continue
        if len(hits) == 1:
            print(f"  → {hits[0].get('name')}  (id {hits[0].get('id')})")
            return hits[0]
        for n, item in enumerate(hits[:40], 1):
            print(f"  {n:>2}. {item.get('name')}  (id {item.get('id')})")
        if len(hits) > 40:
            print(f"  … {len(hits) - 40} more, refine your search")
        choice = input("Number (or Enter to search again): ").strip()
        if choice.isdigit() and 1 <= int(choice) <= min(len(hits), 40):
            return hits[int(choice) - 1]


def cmd_find_city(_args) -> None:
    client = make_client()
    if isinstance(client, AwqatClient):
        print("Note: every list call counts against your daily API quota.")
    country = _pick(client.countries(), "country")
    state = _pick(client.states(int(country["id"])), "state / province (il)")
    city = _pick(client.cities(int(state["id"])), "city / district (ilçe)")
    print(f"\nSelected: {city['name']}, {state['name']}, {country['name']}")
    print(f"Put this in your .env:\n\n  CITY_ID={city['id']}\n"
          f"  CITY_NAME={city['name'].strip().title()}\n")


def cmd_serve(args) -> None:
    cache_path = resolve(env("CACHE", "data/prayer-times.json"))
    out = resolve(env("OUTPUT", "public/prayer-times.ics"))
    refresh_days = args.refresh_days

    def refresher():
        while True:
            cache = load_cache(cache_path)
            last = max(cache["days"]) if cache["days"] else ""
            horizon = (date.today() + timedelta(days=refresh_days)).isoformat()
            try:
                if last < horizon:
                    cmd_update(None)
                else:
                    write_ics(cache)  # refresh DTSTAMP / prune view
            except (ApiError, SystemExit) as e:
                print(f"refresh failed: {e}", file=sys.stderr)
            time.sleep(6 * 3600)

    threading.Thread(target=refresher, daemon=True).start()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?")[0] not in ("/", "/prayer-times.ics") or not out.exists():
                self.send_error(404)
                return
            body = out.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/calendar; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "max-age=3600")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *a):
            print("[serve]", fmt % a)

    server = http.server.ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Serving http://{args.host}:{args.port}/prayer-times.ics")
    server.serve_forever()


def main() -> None:
    load_dotenv(HERE / ".env")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("find-city").set_defaults(fn=cmd_find_city)
    sub.add_parser("update").set_defaults(fn=cmd_update)
    sub.add_parser("build").set_defaults(fn=cmd_build)
    s = sub.add_parser("serve")
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=8080)
    s.add_argument("--refresh-days", type=int, default=10,
                   help="fetch again when fewer than this many future days are cached")
    s.set_defaults(fn=cmd_serve)
    args = p.parse_args()
    try:
        args.fn(args)
    except ApiError as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
