# Diyanet prayer times → iPhone Calendar

Pulls Diyanet prayer times for your city and publishes them as an iCalendar (`.ics`)
feed that the iOS Calendar app can subscribe to. Single Python file, no dependencies
(Python 3.9+).

## Data sources

| `SOURCE` | API | Login | Notes |
|---|---|---|---|
| `ezanvakti` (default) | <https://ezanvakti.emushaf.net> | none | Free community mirror of the Diyanet times. Works right away. |
| `awqat` | <https://awqatsalah.diyanet.gov.tr> | account needed | Official Diyanet API. Small daily quota. Apply with the form in this folder. |

Both return the same Diyanet times (about 30 days ahead per call). Their city IDs come
from different lists, so run `find-city` again if you switch sources.

## 1. Configure

```bash
cp .env.example .env
```

Find your location's ID:

```bash
python3 diyanet_ical.py find-city
```

Search country → state/province → city/district, then copy the printed `CITY_ID`
and `CITY_NAME` into `.env`. Set `TIMEZONE` (for example `Europe/Brussels`) so
daylight saving is handled correctly.

For the official API, also set `SOURCE=awqat`, `AWQAT_EMAIL` and `AWQAT_PASSWORD`.

## 2. Generate the feed

```bash
python3 diyanet_ical.py update
```

This writes `public/prayer-times.ics` and caches the data in `data/prayer-times.json`.
`build` regenerates the file from the cache without any API call, which is handy after
changing `LANGUAGE`, `ALARM_MINUTES`, and so on.

## 3. Host it so your iPhone can subscribe

iOS needs a URL it can reach. Pick one:

### Option A: GitHub Actions (recommended, nothing to keep running)

1. Push this folder to a GitHub repo.
2. Under Settings → Secrets and variables → Actions, add these **Variables**:
   `CITY_ID`, `CITY_NAME`, `TIMEZONE`, and optionally `SOURCE`, `LANGUAGE`,
   `ALARM_MINUTES`. For `SOURCE=awqat`, also add the **Secrets** `AWQAT_EMAIL`
   and `AWQAT_PASSWORD`.
3. Go to Actions → *Update prayer times* and click **Run workflow** once. After that
   it runs every 5 days.
4. Your feed URL is
   `https://raw.githubusercontent.com/<user>/<repo>/main/public/prayer-times.ics`

The feed has to be readable without a login, so the repo must be public (or served
through GitHub Pages). Anyone with the link can see the town you picked.

### Option B: Run it yourself (Mac, Raspberry Pi, server)

```bash
python3 diyanet_ical.py serve --port 8080
```

It serves `http://<host>:8080/prayer-times.ics` and fetches new times automatically
when fewer than 10 future days are cached. It's only reachable from outside your home
network if you expose it (for example with Tailscale or a reverse proxy).

## 4. Subscribe on iPhone

Settings → Apps → Calendar → Calendar Accounts → Add Account → Other →
**Add Subscribed Calendar** → paste the URL → Next → Save.

- If you set `ALARM_MINUTES`, turn **Remove Alerts** off so you get notifications.
- If you subscribe on a Mac instead (Calendar → File → New Calendar Subscription,
  location iCloud), it syncs to all your Apple devices.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `LANGUAGE` | `en` | `en` names (Fajr…) or `tr` (İmsak, Güneş, Öğle, İkindi, Akşam, Yatsı) |
| `EVENT_MINUTES` | `20` | Length of each prayer event (sunrise is a point in time) |
| `ALARM_MINUTES` | none | Alert N minutes before each prayer |
| `INCLUDE_SUNRISE` | `1` | Include the Güneş/Sunrise event |
| `KEEP_PAST_DAYS` | `14` | How many past days stay in the feed |
| `OUTPUT` / `CACHE` | `public/…ics` / `data/…json` | File locations |
