# Pi Dashboard

A free, self-hosted [DAKboard](https://dakboard.com) replacement for a Raspberry Pi (or any computer) that shows a calendar, a photo slideshow, weather, stock quotes, and a clock on a TV or monitor.

The Pi runs a small Python web server and boots into Chromium in kiosk mode, pointed at a page on localhost. There is no subscription, no cloud account, and no required Python packages — the server uses the Python 3.10+ standard library only.

## What you get

- **Calendar** from one or more public iCal/ICS URLs (Google, Apple, Outlook “secret” iCal addresses all work). Recurring events, all-day events, and per-calendar colors are supported.
- **Photos** rotating from a local folder and/or [Google Photos shared album links](https://photos.app.goo.gl), served locally (album images can be cached on disk), with a cross-fade.
- **Weather** and a short forecast from [Open-Meteo](https://open-meteo.com) (no API key). Configured by latitude/longitude, °F or °C.
- **Stock prices** and daily change from Yahoo Finance, falling back to [Stooq](https://stooq.com) if Yahoo is unreachable.
- **Clock and date** in your timezone, 12- or 24-hour.
- The default look is a dark navy chalkboard (handwritten font, rolling four-week calendar, photo in a framed panel on the left) meant to sit on a 1920×1080 TV. A previous glass-on-photo layout is still available as a theme. The cursor hides itself after a couple of seconds. You can change almost everything from a settings page on your phone.

The server caches upstream data so the Pi does not hammer the APIs. If a fetch fails, the last good data is shown and marked stale.

## Requirements

- Raspberry Pi 3 or newer recommended (1 GB RAM minimum), or any Linux box
- Python 3.10 or later (`python3 --version`)
- Network access for calendars, weather, and stocks
- For kiosk mode on a Pi: Raspberry Pi OS with desktop (Bookworm or later), and Chromium (`sudo apt install chromium`)

No `pip` packages are required. `requirements.txt` is included only as a marker.

## Quick start (try it first)

```bash
cd pi-dashboard
python3 server.py
```

Then open [http://127.0.0.1:8080/](http://127.0.0.1:8080/) on the Pi or another device on the same network (`http://<pi-hostname>:8080/`).

The default config uses the public US Holidays calendar, Chicago weather, a ticker, and the (initially empty) `photos/` folder. Change those before you rely on it day to day, and drop some pictures into `photos/` or add a shared album link in Settings.

## Configure

Edit `config.json` (a copy is in `config.example.json`). Relative paths are resolved from the directory that contains the config file.

```json
{
  "port": 8080,
  "bind": "0.0.0.0",
  "timezone": "America/Chicago",
  "clock_format": "12",
  "calendars": [
    {
      "name": "Family",
      "url": "https://calendar.google.com/calendar/ical/xxxxx/private-xxxxx/basic.ics",
      "color": "#e8b44c"
    },
    {
      "name": "US Holidays",
      "url": "https://calendar.google.com/calendar/ical/en.usa%23holiday%40group.v.calendar.google.com/public/basic.ics",
      "color": "#7eb8da"
    }
  ],
  "photos": {
    "folder": "photos",
    "interval_seconds": 30
  },
  "weather": {
    "latitude": 41.8781,
    "longitude": -87.6298,
    "location_name": "Chicago",
    "units": "F"
  },
  "stocks": {
    "tickers": ["AAPL", "MSFT", "GOOG", "AMZN", "SPY"]
  },
  "refresh": {
    "calendar_seconds": 900,
    "weather_seconds": 900,
    "stocks_seconds": 300,
    "photos_seconds": 60
  },
  "calendar_days_ahead": 45,
  "calendar_days_back": 1
}
```

### Calendars

Use the calendar’s **secret iCal URL**, not the HTML page:

- **Google Calendar**: Settings and sharing → Integrate calendar → “Secret address in iCal format”
- **Apple iCloud**: Calendar → Sharing → Public calendar, or a CalDAV ICS export
- **Outlook / Microsoft 365**: Calendar settings → Shared calendars → Publish a link (ICS)

All-day and recurring events (including rules like “4th Thursday in November”) are expanded on the server. Time zones in the ICS are honored when they are IANA names (`America/Chicago`) or common Windows names.

### Photos

You can mix a local folder with one or more **Google Photos shared albums**. Put `.jpg`, `.jpeg`, `.png`, `.gif`, `.webp`, or `.bmp` files in a folder on the Pi, and/or paste a share link in Settings.

```json
"photos": {
  "folder": "photos",
  "interval_seconds": 30,
  "cache_images": true,
  "cache_folder": "cache/google-photos",
  "album_refresh_seconds": 3600,
  "image_size": "w1920-h1080",
  "sources": [
    { "type": "local", "name": "Local", "folder": "photos" },
    { "type": "google_shared_album", "name": "Family", "url": "https://photos.app.goo.gl/xxxxxxxx" }
  ]
}
```

A relative folder path such as `"photos"` is next to `config.json`. The slideshow interval is in seconds.

#### Google Photos shared albums

The official Google Photos Library API stopped allowing apps to read a personal photo library in **March 2025**. Pi Dashboard does **not** use that API. The supported method (the same idea DAKboard uses) is a *shared album link*:

1. In the Google Photos app or website, open the album.
2. Tap **Share** → **Create link** (anyone with the link can view).
3. Paste `https://photos.app.goo.gl/…` or `https://photos.google.com/share/…` into **Settings → Photos**, or into `photos.sources`.
4. Press **Test album**. The page reports the total number of photos in the album.

The share page Google returns only contains about the first 300 photos. The dashboard reads the paging token and the album id / key from that page, then calls the same PhotosUi `batchexecute` paging request the website uses when you scroll, following the tokens until none are left. Limits: at most 20,000 photos, a short polite pause between pages, a timeout per request, and retries for temporary network errors. The full list is cached for `photos.album_refresh_seconds` (default 1 hour) and refreshed in the background, so the slideshow is not held up. The first page is shown while the rest loads. If paging fails, the photos already found are kept and the warning is logged once.

**Settings → Photos → Test album** reports the total number of photos loaded (and the number of pages), plus a warning if the rest could not be loaded.

The slideshow plays photos in a shuffled order across the whole album, and only keeps an index list in memory. With `cache_images` on, an album image is downloaded to `cache/google-photos/` only when the slideshow shows it; the dashboard never downloads every photo of a large album.

The server fetches the public share page, reads the `lh3.googleusercontent.com` image URLs, and requests them at `=w1920-h1080` (configurable via `image_size`). If `cache_images` is true (the default), each image the slideshow shows is also saved under `cache/google-photos/` so the slideshow can keep running if the network drops briefly.

If `sources` is omitted, the server falls back to the single `photos.folder` directory, so older config files keep working.

Private “library” or signed-in-only album URLs will not work — the album has to be shared with a link.

### Weather

Look up your coordinates (Google Maps, or [open-meteo.com](https://open-meteo.com)). `units` is `"F"` or `"C"`.

### Stocks

Use Yahoo-style tickers (`MRGE`, `AAPL`, `BRK-B`, `^GSPC`). The default ticker is `MRGE`. The server tries the Yahoo Finance chart API first, then the public Nasdaq quote API, then Stooq CSV. OTC names such as MRGE are available from Yahoo even when Nasdaq has no listing. Quotes are delayed market data — not for trading. The quotes strip sits directly under the clock by default.

### Timezone and clock

`timezone` must be an [IANA name](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones). `clock_format` is `"12"` or `"24"`.

### Layout

A `layout` object controls the on-screen design:

| Key | Default | Meaning |
| --- | --- | --- |
| `theme` | `chalkboard` | `chalkboard` (DAKboard-style board) or `glass` (photo background with overlay cards) |
| `font` | `Architects Daughter` | Bundled chalk font, or `system` for a regular sans |
| `show.clock/photo/weather/calendar/stocks` | `true` | Hide any panel |
| `calendar_weeks` | `4` | How many weeks the chalkboard calendar shows, starting at the current week |
| `week_start` | `sunday` | `sunday` or `monday` |
| `left_column_width_percent` | `30` | Width of the clock / photo / weather column |
| `photo_fit` | `cover` | `cover` (fill the frame) or `contain` (show the whole image) |
| `stocks_position` | `under_clock` | `under_clock`, `under_weather`, `left_bottom`, or `bottom` |

The server automatically expands the calendar fetch window so every visible week has event data (`calendar_days_ahead` is still honored if it is larger).

Calendar `url` values can be an `https://…ics` feed or a file path on the Pi, such as `calendars/family.ics`.

### Settings page (phone or computer)

Open **http://&lt;pi-ip&gt;:8080/settings** on a phone or PC on the same network (or http://127.0.0.1:8080/settings on the Pi). From there you can:

- Add or remove calendars (name, ICS URL or local file, color)
- Change the photo folder and slideshow interval, **add Google Photos shared album links** (with a Test button that shows the photo count), **upload photos from the browser**, and delete local photos from a collapsed list of file names. Since 1.5.1 the settings page shows no photo thumbnails: under **Loaded photos** each saved source gets one compact text line with its name, total photo count and status or warning (for example "showing first 600, could not load the rest"). It only asks the Pi for `/api/photos/summary`, which has counts but no photo list or image links, so a large album doesn't make the settings page long or make it download images
- Search for a city (Open-Meteo geocoding) and set latitude, longitude, label, and units
- Edit tickers, clock format, timezone, and refresh intervals
- Change every layout option above
- Set or remove an optional settings password
- Turn on or off the optional weekday 9:30 AM Eastern market-open trigger (disabled by default; see below)
- Check for, install and roll back software updates (see Updating)
- Download a settings backup, restore one, or go back to an earlier saved version (see Backup and restore your settings)

Save writes `config.json` atomically and keeps a `config.json.bak` backup. The dashboard page checks for config changes every few seconds and reloads itself. Changing `port` or `bind` still needs a service restart (`sudo systemctl restart pi-dashboard`).

Set `settings_password` in config (or on the settings page) to require a login. Leave it blank for no password — fine on a trusted home LAN, not on a public network.

After editing the config file by hand, restart the server (`sudo systemctl restart pi-dashboard` if you used the installer). Changes made in the settings page apply immediately.

## Install on a Raspberry Pi (kiosk)

This assumes Raspberry Pi OS with desktop, Bookworm or later. Current images use **Wayland + labwc**. Older Bookworm images on Pi 4/5 used **wayfire**. The installer covers both, and also writes an X11/LXDE fallback.

1. Copy this folder onto the Pi, for example `/home/YOU/pi-dashboard` (from a release zip, or `git clone https://github.com/Maldewka/pi-dashboard`). A fresh install copies `config.example.json` to `config.json` for you.
2. Put your photos in `photos/` and edit `config.json`.
3. Make sure Chromium is installed:

   ```bash
   sudo apt update
   sudo apt install -y chromium
   ```

   On some older images the package is still named `chromium-browser`.

4. Optional, for X11 cursor hiding only:

   ```bash
   sudo apt install -y unclutter
   ```

   Under Wayland the page hides the cursor itself.

5. Run the installer as the desktop user (sudo will be requested):

   ```bash
   cd /home/YOU/pi-dashboard
   chmod +x install.sh kiosk/chromium-kiosk.sh
   ./install.sh
   ```

   The script will:

   - Install and enable a `pi-dashboard` systemd service
   - Install the one-click updater: a root-owned helper, a sudoers rule for three fixed commands, and an on-demand `pi-dashboard-update` unit (see Updating)
   - Install a `greenline-trigger` systemd timer (left **disabled**) and enable `systemd-timesyncd` (or leave `chrony` alone if it is already keeping time)
   - Try to set desktop auto-login and turn off screen blanking via `raspi-config`
   - Comment out `swayidle` in labwc autostart (that is what blanks the screen on Wayland)
   - Add `~/.config/labwc/autostart` so Chromium opens the dashboard full-screen
   - Update `~/.config/wayfire.ini` if Wayfire is present (`dpms_timeout = -1` plus autostart)
   - Write an X11/LXDE autostart and a `~/.config/autostart/*.desktop` fallback

6. In `sudo raspi-config`, confirm:

   - **System Options → Boot / Auto Login → Desktop autologin**
   - **Display Options → Screen Blanking → No**
   - **Advanced Options → Wayland → Labwc** (the current default)

7. Reboot:

   ```bash
   sudo reboot
   ```

Useful installer flags: `./install.sh --no-kiosk` (service only), `./install.sh --no-service` (kiosk only), `./install.sh --uninstall`.

To start the kiosk by hand without rebooting:

```bash
/home/YOU/pi-dashboard/kiosk/chromium-kiosk.sh
```

## Updating

### One-click updates (from version 1.4.0 on)

Open **Settings → Software update** (`http://<pi>:8080/settings`):

- **Check for updates** asks the GitHub Releases of `Maldewka/pi-dashboard` (public repo, no login or token) for the latest release and shows its version and notes. A quiet check also runs once a day and only shows an **Update available** badge. Nothing is ever installed on its own.
- **Install update** downloads the release zip (or the tag's zipball), checks that it is a valid Pi Dashboard tree whose `server.py` reports the release's version, keeps a copy of the current code in `~/pi-dashboard.prev`, swaps the new files in, refreshes the dashboard's systemd unit and restarts the service. The page shows progress, reconnects when the dashboard is back, and shows the new version.
- If the new version does not answer `/api/health` with the right version within 30 seconds, it is **rolled back automatically** and the page tells you why.
- **Roll back to previous version** puts `~/pi-dashboard.prev` back (and removes files the update added) any time after an update.

What an update never touches: `config.json`, `config.json.bak`, `cache/`, `photos/`, `calendars/`, `.git/`, any photo or calendar folder your config points at inside the install directory, and anything you list in `config.json`:

```json
"update": {
  "repo": "Maldewka/pi-dashboard",
  "check_daily": true,
  "preserve": ["my-notes.txt", "extra-data"]
}
```

`repo` can point at a fork, `check_daily: false` turns off the daily check, and `preserve` adds files or folders (relative to the install directory) that must never be overwritten. A release asset named `*.zip` is preferred; if a release has none, GitHub's source zip for the tag is used. Downloads are only accepted from GitHub hosts over HTTPS, and a checksum GitHub publishes for an asset is verified when present.

How it works, and why it needs no password:

- `install.sh` installs a root-owned helper at `/usr/local/sbin/pi-dashboard-update-helper` and a sudoers drop-in `/etc/sudoers.d/pi-dashboard-update` that lets your user run exactly three commands with no password: `pi-dashboard-update-helper start-update`, `... restart` and `... refresh-units`. No other sudo is granted. The helper takes no other input; it refreshes only the two dashboard unit files, and only when they match a strict allow-list (always your user, never root).
- The update itself runs in its own short-lived `pi-dashboard-update.service`, so restarting the dashboard cannot kill it. Progress is in the Settings page, and `journalctl -u pi-dashboard-update` has the details.
- The update buttons are POST-only, need the settings password if you set one, and reject cross-site requests.
- The main service no longer sets `NoNewPrivileges`, because `sudo` cannot work under it.
- If a release changes the helper itself, the page tells you to run `./install.sh --no-kiosk` once more (the helper is only replaced by the installer, never by an update).
- `bin/greenline-trigger` is also copied to a root-owned location by the installer, so after an update that changes it, re-run `./install.sh --no-kiosk` too.

### Installing 1.4.0 the first time (manual)

Version 1.4.0 adds the updater, so the **first** install of it is still manual. After that, updates are one click.

On a computer that can reach the Pi (same Wi-Fi, Pi fully booted):

```bash
scp pi-dashboard.zip YOU@PI_HOSTNAME:~/
```

Then on the Pi:

```bash
# Safety copy of your live settings (the zip does not contain config.json or photos, but be safe)
cp ~/pi-dashboard/config.json ~/pi-dashboard-config.json.bak

cd ~
unzip -o pi-dashboard.zip

cd ~/pi-dashboard
chmod +x install.sh updater.py kiosk/chromium-kiosk.sh bin/greenline-trigger bin/pi-dashboard-update-helper
./install.sh --no-kiosk
sudo systemctl restart pi-dashboard
```

`./install.sh --no-kiosk` installs the updater helper, the sudoers rule and the units without rewriting desktop autostart (use a plain `./install.sh` if you also want the kiosk files refreshed). Then open **Settings → Software update**; it should show version 1.4.0. The market-open timer stays disabled across upgrades.

### Publishing a release (maintainers)

Bump `VERSION` in `server.py`, commit, then run `scripts/release.sh`. It runs the tests, builds `dist/pi-dashboard-<version>.zip` from the committed files only (no `config.json`, photos or calendars can leak in), checks the zip, pushes, and creates the GitHub release `v<version>` with the zip attached. `scripts/release.sh --build-only` just builds the zip.

## Seasonal themes

The dashboard can change its colours, the big clock font and small decorations with the season or holiday.

**Settings → Seasonal themes**

- **Seasonal theme**: *Auto (by date)* (default, including for existing installs), *Off* (the default look) or one fixed theme.
- **Clock font**: *Theme display font* uses the theme's decorative font on the big clock and the big weather temperature only, or *Plain Nunito*.
- **Show decorations** and **Animate them** (turn animation off for a still decoration; the browser's reduced-motion setting is also respected).
- Preview swatches show each theme's background, clock font, date range and contrast ratio. Click a swatch to select that theme.
- **Edit date ranges** lets you change the windows. They live in `config.json` under `layout.seasonal`.

| Theme | Auto dates (dashboard timezone) |
|---|---|
| Christmas | Dec 1 – Dec 26 |
| Winter | Dec 27 – Feb 29, except Valentine's |
| Valentine's | Feb 1 – Feb 14 |
| Spring | Mar 1 – May 31, except St. Patrick's and Easter |
| St. Patrick's | Mar 10 – Mar 17 |
| Easter | Palm Sunday – Easter Monday (Easter is computed each year) |
| Summer | Jun 1 – Aug 31, except the 4th of July week |
| 4th of July | Jul 1 – Jul 7 |
| Fall | Sep 1 – Nov 30, except Halloween and Thanksgiving |
| Halloween | Oct 1 – Oct 31 |
| Thanksgiving | Monday of Thanksgiving week – the Sunday after (Thanksgiving = 4th Thursday of November) |

Holidays take priority over seasons, in this order: Christmas, Halloween, Thanksgiving, July 4th, Valentine's, St. Patrick's, Easter. The order is editable in `layout.seasonal.holiday_order`.

The seasonal setting is separate from **Display → Theme** (Chalkboard / Glass layout), so choosing a seasonal theme never changes your layout.

**Readability.** Every seasonal palette is a dark background with light text. Body text, calendar events and small labels always use the bundled Nunito font; decorative fonts are only used on the big clock and big temperature. Calendar event chips use each calendar's own colour, and the chip text switches between white and black, whichever contrasts more. In the Glass layout, where photos fill the background, a dark scrim sits between the photo and the text. `tests/test_seasonal.py` checks WCAG AA contrast (4.5:1 normal text, 3:1 large text) for every palette and fails if any pair is below it.

Decorations are drawn behind the content and masked to strips where no text is drawn (the top edge for Christmas lights, the bottom strip under the calendar for leaves, bats, snow and so on), at low opacity. They are plain CSS, with no canvas or heavy JavaScript.

Fonts are bundled in `static/fonts/` (about 244 KB total, latin subset, woff2) so the dashboard works offline: Nunito SemiBold/Bold (body), Mountains of Christmas, Satisfy, Cinzel SemiBold, Bungee (big clock), plus the existing Architects Daughter. Licences are in the same folder (SIL Open Font License or Apache 2.0).

The TV picks up a theme change within a few seconds, the same way it reloads after other settings changes, and Auto switches at midnight in the dashboard timezone without a manual reload.

## Backup and restore your settings

**Before reflashing the SD card or reinstalling, download a backup.** In **Settings → Backup and restore settings** press **Download backup**. You get one file, `pi-dashboard-backup-YYYYMMDD.zip`, containing your `config.json` and any local calendar (`.ics`) files your settings point at. Tick **Include local photos** to add your local photo folders too (they can be large, so it is off by default). The backup contains your settings password if you set one, so keep the file private.

After reinstalling, open Settings → Backup and restore settings, choose the file, and the page checks it and shows a summary (what is inside, which new settings will get defaults). Press **Restore backup** and confirm. The current settings are saved first as `config.json.bak` and in the earlier-saves list, then the backup is applied. Existing calendar or photo files are never overwritten: if a file with the same name but different content is already there, the backup copy is saved next to it and the restored settings point at that copy. A backup from an older or newer version is merged with the defaults, so missing settings get their defaults. A plain `config.json` file can also be restored.

**Earlier saved settings:** every time settings are saved, the previous `config.json` is kept in `.snapshots/` (the last 10). The list under the backup card lets you restore any of them. Software updates never touch that folder.

The backup and restore buttons use the same protection as saving settings: POST only, same-origin, and the settings password if one is set.

## Chromium and the kiosk

The kiosk needs Chromium. When kiosk setup is enabled and Chromium is missing, `install.sh` now installs it with `apt-get install -y chromium` (falling back to `chromium-browser`) and tells you if that fails. The one-click updater cannot run `apt`, so if Chromium is missing the Settings → Software update card says so and shows `sudo apt install -y chromium`.

On some desktops both the labwc autostart and `~/.config/autostart/pi-dashboard-kiosk.desktop` start the kiosk at login. `kiosk/chromium-kiosk.sh` now takes a lock, so a second copy exits quietly instead of opening a second browser.

## Market-open trigger (optional)

A weekday **9:30 AM America/New_York** (8:30 AM Central) oneshot can POST to the paper-trading dashboard when you are ready to arm it. It is **setup only and ships disabled**. The installer does not enable the timer, does not create a secret, and does not connect to a broker. The trigger endpoint may return 404 until it is built; that is expected.

To arm it later:

1. Create the secret file as root. The installer never asks for this and the token must never appear in logs, chats, or command-line arguments:

   ```bash
   sudo install -d -m 700 /etc/greenline
   sudo install -m 600 /dev/null /etc/greenline/secret
   sudo nano /etc/greenline/secret
   ```

   Put the bearer token on a single line and save. Confirm the file mode is `600` and the directory is `700`.

2. Turn the config flag on, either in **Settings → Market open trigger**, or in `config.json`:

   ```json
   "greenline_trigger": { "enabled": true }
   ```

   The settings checkbox only stores that flag. This project has no privileged helper, so enabling the flag does not start the timer by itself.

3. Enable the timer once:

   ```bash
   sudo systemctl enable --now greenline-trigger.timer
   ```

4. Check the setup (GET only, no trade):

   ```bash
   sudo greenline-trigger --test
   ```

   That reports whether the secret file is present (`yes`/`no` only), whether the endpoint host responds to a GET (a 404 counts as reachable), and whether the clock is NTP-synchronized (`timedatectl`).

The job POSTs `{"source":"deck-board-pi"}` to `https://paper-trading-dashboard-one.vercel.app/api/greenline/trigger` with a 20-second timeout. It retries every 5 seconds for up to 60 seconds only on network errors or 5xx responses, then gives up. A 4xx response (including 404) is logged once and not retried. Each attempt writes one journal line. The process always exits 0.

```bash
sudo systemctl status greenline-trigger.timer
sudo journalctl -u greenline-trigger.service
```

Set `greenline_trigger.enabled` back to false, or `sudo systemctl disable --now greenline-trigger.timer`, to turn it off again. The Pi’s clock is kept in sync with `systemd-timesyncd` (or chrony, if that is already running).

## Running and logs

```bash
sudo systemctl status pi-dashboard
sudo journalctl -u pi-dashboard -f
sudo systemctl restart pi-dashboard
```

The server listens on `bind` and `port` from the config (default `0.0.0.0:8080`). Override on the command line if you like:

```bash
python3 server.py --config /path/to/config.json --port 8080
```

## HTTP API

All JSON, cached on the server.

| Path | Purpose |
| --- | --- |
| `/` | Dashboard page |
| `/settings` | Settings GUI (phone/PC) |
| `/api/settings` | Full config for the settings page (auth if a password is set) |
| `/api/auth` / `/api/login` / `/api/logout` | Optional settings password |
| `/api/geocode?q=` | City search (Open-Meteo) |
| `/api/health` | Liveness and version |
| `GET /api/update/status` | Update state, last check, rollback availability (auth if a password is set) |
| `POST /api/update/check` \| `install` \| `rollback` | Updater actions; POST-only, same-origin, auth if a password is set |
| `/api/config` | Public settings (timezone, intervals — not calendar URLs) |
| `/api/calendar` | Expanded events in the configured window |
| `/api/weather` | Current conditions and daily forecast |
| `/api/stocks` | Price and daily change for each ticker |
| `/api/photos` | List of slideshow images from all sources |
| `POST /api/photos/test` | Probe a shared album link; returns `{count, title}` (auth if a password is set) |
| `/photos/<file>` | A photo from the configured local folder (path-traversal safe) |
| `/album-cache/<id>` | A cached Google Photos image (downloaded on first request) |

## File layout

```
pi-dashboard/
  server.py                 # HTTP server, caching, weather/stock clients, settings API
  google_photos.py          # Shared-album page parser (no official Photos API)
  icalutil.py               # iCal / RRULE parser (stdlib)
  config.json               # Your settings (edit this or use /settings)
  config.example.json       # Same defaults, kept as a template
  requirements.txt          # Empty — no third-party packages
  install.sh                # systemd + kiosk setup
  README.md
  static/index.html         # Dashboard UI
  static/settings.html      # Settings GUI
  static/chalkboard.jpg     # Bundled chalkboard texture
  static/fonts/             # Bundled fonts + licences (Architects Daughter, Nunito, display fonts)
  static/seasonal.css       # Seasonal palettes, display fonts and decorations
  seasonal.py               # Seasonal theme date ranges (Auto mode) and palettes
  contrast.py               # WCAG contrast helpers used by the contrast tests
  updater.py                # One-click updater (GitHub Releases), runner + helpers
  backup.py                 # Settings backup/restore and local snapshots
  bin/greenline-trigger     # Optional market-open trigger (disabled by default)
  bin/pi-dashboard-update-helper  # Root helper for updates (3 fixed verbs, via sudoers)
  scripts/release.sh        # Build the release zip and publish a GitHub release
  photos/                   # Default slideshow folder (your pictures; never overwritten by updates)
  cache/google-photos/      # Optional on-disk cache of album images
  tests/                    # Unit tests (`python3 -m unittest discover -s tests`)
  calendars/                # Optional local .ics files (never overwritten by updates)
  systemd/                  # pi-dashboard, pi-dashboard-update and greenline-trigger units
  kiosk/chromium-kiosk.sh   # Full-screen Chromium launcher
  kiosk/x11-autostart       # LXDE/Openbox snippet
```

## Troubleshooting

**Blank or black screen after boot.** Confirm the service is up (`systemctl status pi-dashboard`) and visit `http://127.0.0.1:8080/` in a regular browser window. If the page loads, the kiosk autostart is the problem: check `~/.config/labwc/autostart` for a `chromium-kiosk.sh` line, and that you are set to desktop auto-login.

**Screen goes dark after a few minutes.** On labwc, screen blanking is `swayidle` in `~/.config/labwc/autostart` or `/etc/xdg/labwc/autostart`. The installer comments those lines out. Also set **Display Options → Screen Blanking → No** in `raspi-config`. Run raspi-config from a graphical terminal if you can — from a raw TTY it can mis-detect the compositor. On Wayfire, `dpms_timeout = -1` under `[idle]` in `~/.config/wayfire.ini`. On X11: `xset s off; xset -dpms; xset s noblank`.

**Chromium not found.** Install `chromium` (current Raspberry Pi OS) or `chromium-browser` (older images). The kiosk script looks for `chromium`, `chromium-browser`, and `google-chrome`.

**“Chrome didn’t shut down correctly.”** The kiosk script uses a dedicated `--user-data-dir` and rewrites crash flags. If it still appears, delete `~/.config/pi-dashboard-chromium` and reboot.

**Calendar is empty or missing events.** The URL must be a raw `.ics` feed, not a `calendar.google.com/calendar/u/0?...` HTML link. Recurring events are expanded only inside `calendar_days_ahead`. If a private Google “secret address” 404s, regenerate it in calendar settings. Check `journalctl -u pi-dashboard` for fetch errors; `/api/calendar` also includes an `errors` array.

**Weather is wrong.** Set `latitude`, `longitude`, `timezone`, and `units` in `config.json`. Open-Meteo does not need a key; if it fails, the Pi likely has no outbound HTTPS.

**Stocks missing or stuck.** Yahoo sometimes rate-limits a burst of requests (HTTP 429). The server retries, then falls back to Nasdaq's public quote API and finally Stooq. Stooq may show a browser-check page from some networks. Use Yahoo ticker syntax (`BRK-B` not `BRK.B`). Indexes often need a caret prefix (`^GSPC`). Data is delayed.

**Photos do not appear.** Check the folder path (relative to `config.json`), file extensions, and permissions for the user running the service. Hidden files (names starting with `.`) are skipped. `/api/photos` lists what the server can see.

**Google Photos album is empty or errors.** The link must be a *shared album* created with Share → Create link (`photos.app.goo.gl/…` or `photos.google.com/share/…`). A personal library URL or an album that is not shared will not work — Google no longer lets third-party apps read a private library (March 2025). Press Test album on the settings page; the error message is also in `/api/photos`. Large albums are loaded in full: the dashboard follows the same paging the Google Photos website uses when you scroll, so albums with thousands of photos (back to 2017, for example) are included. If paging fails part-way, the photos already found stay in the slideshow and Test album shows a warning such as "showing first 600, could not load the rest". If images show once then vanish while offline, confirm `cache_images` is enabled and that `cache/google-photos/` is writable.

**Wrong clock.** The browser displays time in `timezone` from the config, not the Pi’s local zone — but you should still set the Pi’s timezone (`sudo raspi-config` or `timedatectl`) so ICS timestamps and logs stay consistent.

**Port already in use.** Change `"port"` in `config.json` and restart. The kiosk script reads the port from that file.

**Wayland vs X11.** Current Raspberry Pi OS (Bookworm 2024-10 and later, and Trixie) uses Wayland/labwc. `unclutter`, `xset`, and `DISPLAY=:0` do nothing there. If you have switched back to X11 in raspi-config, the LXDE/autostart entries and `unclutter` apply instead.

## License

This project is provided as-is for personal use. Weather data is from Open-Meteo; market data is from Yahoo Finance / Stooq and may be delayed or incomplete.
