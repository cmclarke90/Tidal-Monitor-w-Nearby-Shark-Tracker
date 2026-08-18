# PyPortal tide + shark tracker display
# Tide card: next high/low tide for a NOAA station, refreshed periodically.
# Shark card: nearest OCEARCH-tracked shark to a home location, refreshed
# once daily. Toggle between the two by touching the side button.
# Default tide station: 8661070 (Springmaid Pier, Myrtle Beach, SC)
#
# The shark data itself is NOT fetched from OCEARCH/Mapotic directly -
# that host serves an ECDSA ("elliptic curve") TLS certificate via
# Cloudflare, and the PyPortal's ESP32 co-processor's embedded TLS stack
# can't complete a handshake with it (confirmed: NOAA and Adafruit IO,
# both plain RSA certificates, work fine on this same hardware). Instead
# a small scheduled GitHub Action fetches/filters the feed and commits a
# tiny JSON file to a repo; the PyPortal reads that file from
# raw.githubusercontent.com, which uses a plain RSA certificate. See
# SHARKS_URL below - it needs to point at your own repo's raw file URL.

import gc
import json
import os
import time

import adafruit_connection_manager
import adafruit_ntp
import adafruit_requests
import adafruit_touchscreen
import board
import busio
import displayio
import sdcardio
import storage
import supervisor
import terminalio

from adafruit_display_text import label
from adafruit_esp32spi import adafruit_esp32spi
from digitalio import DigitalInOut


# Tide predictions barely change; refetch from NOAA infrequently. The
# display redraw is a pure local computation against the cached data
# (no network), so it can run often without cost - that's what keeps a
# rising/falling flip showing up quickly, not the NOAA fetch cadence.
FETCH_REFRESH_SECONDS = 6 * 60 * 60
DISPLAY_REFRESH_SECONDS = 60

# How many days forward (from today) to request tide predictions for.
# NOAA's date=today parameter only ever returns a single calendar day
# regardless of any range param passed alongside it (confirmed live) -
# explicit begin_date/end_date is what actually gives a multi-day window,
# so find_next_events() can always find a next event even late in the
# day, instead of running out and showing "--:--".
NOAA_RANGE_DAYS = 4

# The shark relay file is tiny and only updates once a day at the source
# (the GitHub Action's own schedule), so there's no benefit to checking
# more often. A failed attempt retries sooner than a successful one
# waits before trying again.
SHARK_FETCH_REFRESH_SECONDS = 24 * 60 * 60
SHARK_RETRY_SECONDS = 30 * 60
SD_CACHE_PATH = "/sd/sharks_nearest.json"

# Both the tide and shark fetches are due at the same instant on every
# single boot (nothing has happened yet), which meant two HTTPS
# connections to two different hosts landed back to back with no gap.
# The ESP32 co-processor seems to need a moment to settle after closing
# one connection before it can reliably open another - this is a wait
# before the shark fetch will proceed if any network activity happened
# too recently.
NETWORK_SETTLE_SECONDS = 5

# Touch is polled far more often than either card refreshes, so the
# toggle button feels responsive.
TOUCH_POLL_SECONDS = 0.2

WIFI_SSID = os.getenv("CIRCUITPY_WIFI_SSID")
WIFI_PASSWORD = os.getenv("CIRCUITPY_WIFI_PASSWORD")

TIDE_STATION_ID = os.getenv("TIDE_STATION_ID") or "8661070"
STATION_LABEL = os.getenv("STATION_LABEL") or "Myrtle Beach, SC"

# raw.githubusercontent.com URL to the small JSON file the GitHub Action
# relay produces. Left blank until configured in settings.toml - the
# shark card just shows "not configured" rather than trying (and
# failing) to fetch from nothing.
SHARKS_URL = os.getenv("SHARKS_URL") or ""

BLACK = 0x000000
WHITE = 0xFFFFFF
YELLOW = 0xF6C945
ORANGE = 0xFF8A3D
GRAY = 0x9A9A9A
RED = 0xFF4040
GREEN = 0x2ECC71

WEEKDAY_NAMES = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")
MONTH_NAMES = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)


def validate_settings():
    required = {
        "CIRCUITPY_WIFI_SSID": WIFI_SSID,
        "CIRCUITPY_WIFI_PASSWORD": WIFI_PASSWORD,
    }
    missing = [name for name, value in required.items() if not value]

    if missing:
        raise RuntimeError(
            "Missing settings.toml values: " + ", ".join(missing)
        )


def predictions_url(begin, end):
    return (
        "https://api.tidesandcurrents.noaa.gov/api/prod/datagetter"
        "?product=predictions&application=pyportal_tide_display"
        f"&station={TIDE_STATION_ID}&begin_date={begin}&end_date={end}"
        "&datum=MLLW&time_zone=lst_ldt&units=english"
        "&interval=hilo&format=json"
    )


def format_yyyymmdd(t):
    return f"{t.tm_year:04d}{t.tm_mon:02d}{t.tm_mday:02d}"


def add_days(t, days):
    # Same naive time.mktime()/time.localtime() trick local_now() uses
    # for the DST offset, just adding whole days instead of hours.
    epoch = time.mktime(t) + days * 86400
    return time.localtime(epoch)


def day_of_week(year, month, day):
    # Sakamoto's algorithm. Returns 0=Sunday .. 6=Saturday. Used instead
    # of struct_time.tm_wday, which adafruit_ntp does not populate.
    offsets = (0, 3, 2, 5, 0, 3, 5, 1, 4, 6, 2, 4)
    adjusted_year = year - 1 if month < 3 else year
    return (
        adjusted_year
        + adjusted_year // 4
        - adjusted_year // 100
        + adjusted_year // 400
        + offsets[month - 1]
        + day
    ) % 7


def nth_sunday(year, month, n):
    day = 1
    while day_of_week(year, month, day) != 0:
        day += 1
    return day + (n - 1) * 7


def is_eastern_dst(utc):
    # US Eastern DST: starts 2:00 AM EST (07:00 UTC) on the second Sunday
    # in March, ends 2:00 AM EDT (06:00 UTC) on the first Sunday in
    # November. Myrtle Beach is always Eastern time, so this is hardcoded
    # rather than built as a general timezone lookup.
    if utc.tm_mon < 3 or utc.tm_mon > 11:
        return False
    if 3 < utc.tm_mon < 11:
        return True

    if utc.tm_mon == 3:
        start_day = nth_sunday(utc.tm_year, 3, 2)
        if utc.tm_mday > start_day:
            return True
        if utc.tm_mday < start_day:
            return False
        return utc.tm_hour >= 7

    end_day = nth_sunday(utc.tm_year, 11, 1)
    if utc.tm_mday < end_day:
        return True
    if utc.tm_mday > end_day:
        return False
    return utc.tm_hour < 6


def local_now():
    # NTP is kept at tz_offset=0 (see below) so ntp.datetime is UTC.
    # time.mktime/time.localtime treat struct_time fields as naive
    # calendar values with no implicit timezone (the same trick
    # adafruit_ntp itself uses internally for tz_offset), so this is a
    # safe way to shift UTC to Eastern local time.
    utc = ntp.datetime
    offset_hours = -4 if is_eastern_dst(utc) else -5
    local_epoch = time.mktime(utc) + offset_hours * 3600
    return time.localtime(local_epoch)


def format_clock(hour, minute, compact=False):
    suffix = "am" if hour < 12 else "pm"
    hour12 = hour % 12 or 12

    if compact:
        return f"{hour12}:{minute:02d}{suffix}"

    return f"{hour12}:{minute:02d} {suffix}"


def format_date(now):
    weekday = WEEKDAY_NAMES[day_of_week(now.tm_year, now.tm_mon, now.tm_mday)]
    month = MONTH_NAMES[now.tm_mon - 1]
    return f"{weekday} {month} {now.tm_mday}"


def parse_event_time(event):
    _, time_part = event["t"].split(" ")
    hour_str, minute_str = time_part.split(":")
    return int(hour_str), int(minute_str)


def format_event_time(event):
    if event is None:
        return "--:--"

    hour, minute = parse_event_time(event)
    return format_clock(hour, minute, compact=True)


def event_day_suffix(event, now):
    # "" if the event falls on today's calendar date, otherwise a space
    # plus the event's weekday abbreviation (e.g. " WED") - reuses
    # day_of_week()/WEEKDAY_NAMES already used for the footer date rather
    # than adding a separate day-offset calculation.
    if event is None:
        return ""

    event_date = event["t"][:10]
    now_date = f"{now.tm_year:04d}-{now.tm_mon:02d}-{now.tm_mday:02d}"

    if event_date == now_date:
        return ""

    year, month, day = int(event_date[0:4]), int(event_date[5:7]), int(event_date[8:10])
    return " " + WEEKDAY_NAMES[day_of_week(year, month, day)].upper()


def find_next_events(data, now_str):
    next_high = None
    next_low = None

    for event in data:
        if event["t"] <= now_str:
            continue

        if event["type"] == "H" and next_high is None:
            next_high = event
        elif event["type"] == "L" and next_low is None:
            next_low = event

        if next_high is not None and next_low is not None:
            break

    return next_high, next_low


def tide_direction(next_high, next_low):
    # True = rising (next event is a high tide), False = falling,
    # None = no upcoming prediction data yet.
    if next_high is None and next_low is None:
        return None

    if next_low is None or (
        next_high is not None and next_high["t"] < next_low["t"]
    ):
        return True

    return False


def format_last_ping(entry):
    age_days = entry.get("age_days")

    if isinstance(age_days, int):
        if age_days <= 0:
            return "ping: today"
        if age_days == 1:
            return "ping: 1 day ago"
        return f"ping: {age_days} days ago"

    last_move = entry.get("last_move")
    if not last_move or len(last_move) < 10:
        return "unknown ping"
    return f"ping: {last_move[:10]}"


print()
print("=" * 48)
print("PyPortal tide + shark display starting")
print("=" * 48)

validate_settings()

print("Tide station:", STATION_LABEL, f"({TIDE_STATION_ID})")
print("Tide fetch interval:", FETCH_REFRESH_SECONDS, "seconds")
print("Tide display refresh:", DISPLAY_REFRESH_SECONDS, "seconds")
print("Shark relay URL:", SHARKS_URL or "(not configured)")
print("Shark fetch interval:", SHARK_FETCH_REFRESH_SECONDS, "seconds")
print("Free memory:", gc.mem_free(), "bytes")


# The PyPortal TFT is initialized by CircuitPython.
try:
    display = board.DISPLAY
except AttributeError:
    display = supervisor.runtime.display

font_box = terminalio.FONT.get_bounding_box()
font_width = font_box[0]
font_height = font_box[1]

LOCATION_SCALE = 2
TITLE_SCALE = 2
FOOTER_SCALE = 2
TOGGLE_SCALE = 1
INNER_GAP = 2
GROUP_GAP = 5
CARET_GAP = 6
TOP_MARGIN = 8
BOTTOM_MARGIN = 8

# Choose the largest value scale that fits both the display height and
# a seven-character time value such as "12:15pm".
fixed_height = (
    TOP_MARGIN
    + BOTTOM_MARGIN
    + (LOCATION_SCALE * font_height)
    + (3 * GROUP_GAP)
    + (2 * INNER_GAP)
    + (2 * TITLE_SCALE * font_height)
    + (FOOTER_SCALE * font_height)
)

height_scale = (
    (display.height - fixed_height) // (2 * font_height)
)

width_scale = (
    (display.width - 20) // (7 * font_width)
)

VALUE_SCALE = max(
    3,
    min(7, height_scale, width_scale),
)

# Shark names vary in length, so their hero text gets its own (usually
# smaller) scale, budgeted for ~14 characters instead of 7.
shark_name_width_scale = (display.width - 20) // (14 * font_width)
SHARK_NAME_SCALE = max(2, min(VALUE_SCALE, shark_name_width_scale))

location_height = LOCATION_SCALE * font_height
title_height = TITLE_SCALE * font_height
value_height = VALUE_SCALE * font_height
footer_height = FOOTER_SCALE * font_height
shark_name_height = SHARK_NAME_SCALE * font_height

LOCATION_Y = TOP_MARGIN

# TOP/BOTTOM, not HIGH/LOW - whichever tide event is chronologically
# soonest occupies the top slot, so these are just position constants.
TOP_TITLE_Y = LOCATION_Y + location_height + GROUP_GAP
TOP_VALUE_Y = TOP_TITLE_Y + title_height + INNER_GAP
TOP_BOTTOM = TOP_VALUE_Y + value_height

# Exactly five pixels between the two blocks.
BOTTOM_TITLE_Y = TOP_BOTTOM + GROUP_GAP
BOTTOM_VALUE_Y = BOTTOM_TITLE_Y + title_height + INNER_GAP
BOTTOM_BOTTOM = BOTTOM_VALUE_Y + value_height

# Exactly five pixels between the bottom block and the status line.
STATUS_Y = BOTTOM_BOTTOM + GROUP_GAP

SHARK_HEADER_Y = TOP_MARGIN
SHARK_NAME_Y = SHARK_HEADER_Y + location_height + GROUP_GAP
SHARK_NAME_BOTTOM = SHARK_NAME_Y + shark_name_height
SHARK_SUBTITLE_Y = SHARK_NAME_BOTTOM + GROUP_GAP
SHARK_SUBTITLE_BOTTOM = SHARK_SUBTITLE_Y + title_height
SHARK_STATUS_Y = SHARK_SUBTITLE_BOTTOM + GROUP_GAP

# Touch target for the view-toggle button: right edge, vertically
# centered (the case's cutout makes the corners hard to reach). Generous
# on purpose - a resistive touchscreen with a small side label is hard to
# hit precisely, so the hit box is much bigger than the visible text.
TOGGLE_HIT_X_MIN = display.width * 0.8
TOGGLE_HIT_Y_MIN = display.height * 0.35
TOGGLE_HIT_Y_MAX = display.height * 0.65


def text_width(text, scale):
    return len(text) * font_width * scale


def centered_label(text, color, scale, top_y):
    item = label.Label(
        terminalio.FONT,
        text=text,
        color=color,
        scale=scale,
    )
    item.anchor_point = (0.5, 0.0)
    item.anchored_position = (
        display.width // 2,
        top_y,
    )
    return item


def left_label(text, color, scale, x, top_y):
    item = label.Label(
        terminalio.FONT,
        text=text,
        color=color,
        scale=scale,
    )
    item.anchor_point = (0.0, 0.0)
    item.anchored_position = (x, top_y)
    return item


def side_button(text):
    item = label.Label(
        terminalio.FONT,
        text=text,
        color=GRAY,
        scale=TOGGLE_SCALE,
    )
    item.anchor_point = (1.0, 0.5)
    item.anchored_position = (display.width - 4, display.height // 2)
    return item


def make_background():
    bitmap = displayio.Bitmap(display.width, display.height, 1)
    palette = displayio.Palette(1)
    palette[0] = BLACK
    return displayio.TileGrid(bitmap, pixel_shader=palette)


# --- Tide card ---

tide_group = displayio.Group()
tide_group.append(make_background())

# Location + caret read as one centered line, but each is its own label
# (a Label only renders in a single color), so their x positions are
# computed from font metrics and left-anchored side by side.
location_width = text_width(STATION_LABEL, LOCATION_SCALE)
caret_width = text_width("^", LOCATION_SCALE)
combo_width = location_width + CARET_GAP + caret_width
combo_start_x = (display.width - combo_width) // 2

location_label = left_label(
    STATION_LABEL, GRAY, LOCATION_SCALE, combo_start_x, LOCATION_Y,
)
caret_label = left_label(
    "?", GRAY, LOCATION_SCALE,
    combo_start_x + location_width + CARET_GAP, LOCATION_Y,
)
# "HIGH TIDE"/"LOW TIDE" and YELLOW/ORANGE are just initial placeholders -
# update_display() sets both text and color on every redraw based on
# whichever event is actually soonest.
top_title = centered_label("HIGH TIDE", YELLOW, TITLE_SCALE, TOP_TITLE_Y)
top_value = centered_label("-----", WHITE, VALUE_SCALE, TOP_VALUE_Y)
bottom_title = centered_label("LOW TIDE", ORANGE, TITLE_SCALE, BOTTOM_TITLE_Y)
bottom_value = centered_label("-----", WHITE, VALUE_SCALE, BOTTOM_VALUE_Y)
status = centered_label("starting", GRAY, FOOTER_SCALE, STATUS_Y)
tide_toggle = side_button("sharks")

tide_group.append(location_label)
tide_group.append(caret_label)
tide_group.append(top_title)
tide_group.append(top_value)
tide_group.append(bottom_title)
tide_group.append(bottom_value)
tide_group.append(status)
tide_group.append(tide_toggle)

# --- Shark card ---

shark_group = displayio.Group()
shark_group.append(make_background())

shark_header = centered_label("NEAREST SHARK", GRAY, LOCATION_SCALE, SHARK_HEADER_Y)
shark_name = centered_label("-----", WHITE, SHARK_NAME_SCALE, SHARK_NAME_Y)
shark_subtitle = centered_label("", YELLOW, TITLE_SCALE, SHARK_SUBTITLE_Y)
shark_status = centered_label("starting", GRAY, FOOTER_SCALE, SHARK_STATUS_Y)
shark_toggle = side_button("tides")

shark_group.append(shark_header)
shark_group.append(shark_name)
shark_group.append(shark_subtitle)
shark_group.append(shark_status)
shark_group.append(shark_toggle)

current_view = "tide"
display.root_group = tide_group

print()
print("Display:", display.width, "x", display.height)
print("Font:", font_width, "x", font_height)
print("Value scale:", VALUE_SCALE)
print("Shark name scale:", SHARK_NAME_SCALE)


def show_status(text, color=GRAY):
    status.text = str(text)
    status.color = color


def show_shark_status(text, color=GRAY):
    shark_status.text = str(text)
    shark_status.color = color


def redraw_shark_view():
    if not SHARKS_URL:
        shark_name.text = "-----"
        shark_subtitle.text = ""
        show_shark_status("not configured")
        return

    if not nearest_sharks:
        shark_name.text = "-----"
        shark_subtitle.text = ""
        show_shark_status("no data yet")
        return

    nearest = nearest_sharks[0]
    shark_name.text = nearest["name"].upper()
    shark_subtitle.text = (
        f"{nearest['species']} - {round(nearest['distance'])} mi"
    )
    show_shark_status(format_last_ping(nearest))


# PyPortal Wi-Fi uses the onboard ESP32 coprocessor over SPI.
esp32_cs = DigitalInOut(board.ESP_CS)
esp32_ready = DigitalInOut(board.ESP_BUSY)
esp32_reset = DigitalInOut(board.ESP_RESET)

spi = busio.SPI(
    board.SCK,
    board.MOSI,
    board.MISO,
)

sd_ready = False

try:
    sd_card = sdcardio.SDCard(spi, board.SD_CS)
    storage.mount(storage.VfsFat(sd_card), "/sd")
    sd_ready = True
    print("SD card mounted at /sd")
except Exception as error:
    print("SD card mount failed:", error)
    print("Shark card cache will be unavailable this boot.")

radio = adafruit_esp32spi.ESP_SPIcontrol(
    spi,
    esp32_cs,
    esp32_ready,
    esp32_reset,
)


def connect_wifi():
    if radio.is_connected:
        return

    show_status("connecting")

    print()
    print("Connecting to Wi-Fi:", WIFI_SSID)

    last_error = None

    for attempt in range(1, 4):
        try:
            print("Attempt:", attempt)

            radio.connect_AP(
                WIFI_SSID,
                WIFI_PASSWORD,
            )
            break

        except RuntimeError as error:
            last_error = error
            print("Connection failed:", error)
            time.sleep(5)

    if not radio.is_connected:
        raise RuntimeError(
            f"Could not connect to Wi-Fi: {last_error}"
        )

    print("Wi-Fi connected")

    try:
        print(
            "Signal strength:",
            radio.ap_info.rssi,
            "dBm",
        )
    except AttributeError:
        pass


last_network_activity = None


def mark_network_activity():
    global last_network_activity
    last_network_activity = time.monotonic()


def network_settled():
    return (
        last_network_activity is None
        or (time.monotonic() - last_network_activity) >= NETWORK_SETTLE_SECONDS
    )


def recover_radio():
    # A hard reset of just the ESP32 co-processor (its reset pin, not the
    # shared SPI bus or any pin objects) - a known way to clear it out of
    # a wedged "not responding" state after a failed request. Safe to
    # call any time; connect_wifi() re-associates on the next attempt.
    print("Resetting ESP32 co-processor...")
    try:
        radio.reset()
    except Exception as error:
        print("Radio reset failed:", error)


connect_wifi()

pool = adafruit_connection_manager.get_radio_socketpool(
    radio
)

ssl_context = (
    adafruit_connection_manager.get_radio_ssl_context(
        radio
    )
)

requests = adafruit_requests.Session(
    pool,
    ssl_context,
)

# Always sync in UTC; local_now() applies the correct US Eastern
# offset (EDT or EST) itself, so it stays correct across the DST
# transitions without any settings.toml changes.
ntp = adafruit_ntp.NTP(
    pool,
    tz_offset=0,
    cache_seconds=3600,
)

# Touchscreen pins are independent of the SPI bus above. Calibration is a
# commonly cited starting point for the classic PyPortal's default
# (270-degree) rotation - it may need tuning against the physical screen.
ts = adafruit_touchscreen.Touchscreen(
    board.TOUCH_XL, board.TOUCH_XR,
    board.TOUCH_YD, board.TOUCH_YU,
    calibration=((5200, 59000), (5800, 57000)),
    size=(display.width, display.height),
)

nearest_sharks = []

if sd_ready:
    try:
        with open(SD_CACHE_PATH, "r") as cache_file:
            nearest_sharks = json.load(cache_file)
        print("Loaded cached shark data:", len(nearest_sharks), "entries")
    except (OSError, ValueError):
        print("No cached shark data yet")

show_status("ready")


def get_predictions(now):
    connect_wifi()

    begin = format_yyyymmdd(now)
    end = format_yyyymmdd(add_days(now, NOAA_RANGE_DAYS))
    url = predictions_url(begin, end)

    print()
    print("Requesting tide predictions")
    print("Station:", TIDE_STATION_ID)
    print("URL:", url)

    response = None

    try:
        response = requests.get(url)

        print("HTTP status:", response.status_code)

        if response.status_code != 200:
            raise RuntimeError(
                f"NOAA API: HTTP {response.status_code}"
            )

        payload = response.json()

    finally:
        if response is not None:
            response.close()
        mark_network_activity()

    if "error" in payload:
        raise RuntimeError(
            "NOAA API: "
            + payload["error"].get("message", "unknown error")
        )

    data = payload.get("predictions")

    if not data:
        raise RuntimeError(
            "NOAA API: response contains no predictions"
        )

    print("Predictions received:", len(data))

    return data


predictions = []
last_fetch_monotonic = None


def update_display():
    global predictions, last_fetch_monotonic

    print()
    print("-" * 48)
    print("Beginning tide update")
    print("Uptime:", time.monotonic(), "seconds")

    gc.collect()
    print("Free memory before update:", gc.mem_free())

    # Computed up front (rather than after the fetch, as before) since
    # the fetch itself now needs "today" to build begin_date/end_date.
    now = local_now()
    now_str = (
        f"{now.tm_year:04d}-{now.tm_mon:02d}-{now.tm_mday:02d} "
        f"{now.tm_hour:02d}:{now.tm_min:02d}"
    )

    need_fetch = (
        last_fetch_monotonic is None
        or (time.monotonic() - last_fetch_monotonic)
        >= FETCH_REFRESH_SECONDS
    )

    if need_fetch:
        show_status("loading tides")
        predictions = get_predictions(now)
        last_fetch_monotonic = time.monotonic()

    next_high, next_low = find_next_events(predictions, now_str)
    direction = tide_direction(next_high, next_low)

    # Whichever event is chronologically soonest occupies the top slot -
    # direction already tells us that: True means the next event is a
    # high (so it goes on top), False means the next event is a low.
    if direction is False:
        top_event, top_label, top_color = next_low, "LOW TIDE", ORANGE
        bottom_event, bottom_label, bottom_color = next_high, "HIGH TIDE", YELLOW
    else:
        top_event, top_label, top_color = next_high, "HIGH TIDE", YELLOW
        bottom_event, bottom_label, bottom_color = next_low, "LOW TIDE", ORANGE

    top_title.text = top_label + event_day_suffix(top_event, now)
    top_title.color = top_color
    top_value.text = format_event_time(top_event)

    bottom_title.text = bottom_label + event_day_suffix(bottom_event, now)
    bottom_title.color = bottom_color
    bottom_value.text = format_event_time(bottom_event)

    if direction is True:
        caret_label.text = "^"
        caret_label.color = GREEN
        direction_text = "rising"
    elif direction is False:
        caret_label.text = "v"
        caret_label.color = RED
        direction_text = "falling"
    else:
        caret_label.text = "?"
        caret_label.color = GRAY
        direction_text = "no data"

    last_update = f"{format_date(now)} - {format_clock(now.tm_hour, now.tm_min)}"
    show_status(last_update)

    gc.collect()

    print()
    print("Display updated successfully")
    print("Next high:", format_event_time(next_high))
    print("Next low:", format_event_time(next_low))
    print("Direction:", direction_text)
    print("Updated at:", last_update)
    print("Free memory after update:", gc.mem_free())
    print("-" * 48)


def fetch_sharks():
    # A normal small-payload GET+JSON parse, same shape as get_predictions()
    # above - the heavy lifting (fetching the real 400+KB OCEARCH feed,
    # filtering to sharks, computing distance) already happened in the
    # GitHub Action that produced this file. All the PyPortal does is read
    # a handful of pre-computed entries.
    connect_wifi()

    print()
    print("Requesting shark data")
    print("URL:", SHARKS_URL)

    response = None

    try:
        response = requests.get(SHARKS_URL)

        print("HTTP status:", response.status_code)

        if response.status_code != 200:
            raise RuntimeError(
                f"Shark relay: HTTP {response.status_code}"
            )

        data = response.json()

    finally:
        if response is not None:
            response.close()
        mark_network_activity()

    print("Nearest sharks received:", len(data))
    for entry in data:
        print(
            " -", entry["name"], entry["species"],
            f"{entry['distance']:.1f} mi",
        )

    if sd_ready:
        try:
            with open(SD_CACHE_PATH, "w") as f:
                json.dump(data, f)
        except OSError as error:
            print("Could not write shark cache to SD:", error)

    return data


last_shark_success = None
last_shark_attempt = None


def shark_fetch_due():
    if not SHARKS_URL:
        return False
    if not network_settled():
        return False
    if last_shark_attempt is None:
        return True
    interval = (
        SHARK_FETCH_REFRESH_SECONDS
        if last_shark_success == last_shark_attempt
        else SHARK_RETRY_SECONDS
    )
    return (time.monotonic() - last_shark_attempt) >= interval


def update_sharks():
    global last_shark_success, last_shark_attempt, nearest_sharks

    if not shark_fetch_due():
        return

    last_shark_attempt = time.monotonic()

    print()
    print("-" * 48)
    print("Beginning shark tracker update")
    gc.collect()
    print("Free memory before update:", gc.mem_free())

    try:
        nearest_sharks = fetch_sharks()
        last_shark_success = last_shark_attempt
        print("Shark update complete")
        if current_view == "shark":
            redraw_shark_view()

    except Exception as error:
        print("SHARK UPDATE ERROR")
        print("Type:", type(error).__name__)
        print("Message:", error)
        if current_view == "shark":
            show_shark_status("update failed", RED)
        if isinstance(error, TimeoutError):
            recover_radio()

    gc.collect()
    print("Free memory after update:", gc.mem_free())
    print("-" * 48)


touch_active = False


def check_touch():
    global touch_active, current_view

    point = ts.touch_point

    if point is None:
        touch_active = False
        return

    if touch_active:
        return

    touch_active = True
    x, y, _pressure = point

    if x >= TOGGLE_HIT_X_MIN and TOGGLE_HIT_Y_MIN <= y <= TOGGLE_HIT_Y_MAX:
        current_view = "shark" if current_view == "tide" else "tide"
        display.root_group = shark_group if current_view == "shark" else tide_group
        if current_view == "shark":
            redraw_shark_view()


redraw_shark_view()

last_tide_redraw = None


def tide_due():
    return (
        last_tide_redraw is None
        or (time.monotonic() - last_tide_redraw) >= DISPLAY_REFRESH_SECONDS
    )


while True:
    try:
        if tide_due():
            # Stamp the attempt before calling update_display(), not
            # after - otherwise a failed attempt never advances
            # last_tide_redraw, and tide_due() stays true on every single
            # loop tick forever instead of backing off.
            last_tide_redraw = time.monotonic()
            update_display()

        update_sharks()

    except Exception as error:
        print()
        print("MAIN LOOP ERROR")
        print("Type:", type(error).__name__)
        print("Message:", error)

        show_status("error", RED)

    check_touch()
    time.sleep(TOUCH_POLL_SECONDS)
