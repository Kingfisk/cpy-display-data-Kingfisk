# pyright: reportMissingImports=false
import json
import os
import time

import adafruit_connection_manager
import adafruit_requests
import board
import busio
import displayio
import terminalio
from adafruit_bitmap_font import bitmap_font
from adafruit_esp32spi import adafruit_esp32spi
from adafruit_display_text import label
from digitalio import DigitalInOut

LATITUDE = 55.605
LONGITUDE = 13.0038
WEATHER_CACHE_PATH = "/weather_latest.json"
WEATHER_CACHE_PATH_FALLBACK = "/sd/weather_latest.json"
WEATHER_CACHE_PATH_BACKUP = "/weather_latest_prev.json"
WEATHER_CACHE_PATH_FALLBACK_BACKUP = "/sd/weather_latest_prev.json"
CHECK_INTERVAL_SECONDS = 300
BOOT_CACHE_HOLD_SECONDS = 2
BOOT_STARTUP_PAUSE_SECONDS = 0.3
WEATHER_URL = (
    "https://api.open-meteo.com/v1/forecast"
    "?latitude={lat}&longitude={lon}"
    "&current=temperature_2m,rain,snowfall,weather_code,wind_speed_10m,precipitation,showers,apparent_temperature"
    "&daily=sunset,sunrise,temperature_2m_max,temperature_2m_min,rain_sum,showers_sum,snowfall_sum,precipitation_sum,precipitation_probability_max"
    "&timezone=auto&forecast_days=1&wind_speed_unit=ms"
).format(lat=LATITUDE, lon=LONGITUDE)

ssid = os.getenv("CIRCUITPY_WIFI_SSID")
password = os.getenv("CIRCUITPY_WIFI_PASSWORD")

esp32_cs = DigitalInOut(board.ESP_CS)
esp32_ready = DigitalInOut(board.ESP_BUSY)
esp32_reset = DigitalInOut(board.ESP_RESET)

if "SCK1" in dir(board):
    spi = busio.SPI(board.SCK1, board.MOSI1, board.MISO1)
else:
    spi = busio.SPI(board.SCK, board.MOSI, board.MISO)

esp = None
requests = None

# Detect if filesystem is writable (USB mass storage mounted may be read-only)
FILESYSTEM_WRITABLE = True
try:
    with open("/.write_test", "w", encoding="utf-8") as _f:
        _f.write("ok")
    os.remove("/.write_test")
except OSError as error:
    FILESYSTEM_WRITABLE = False
    print("Filesystem not writable:", error)

splash = displayio.Group()
board.DISPLAY.root_group = splash

MONTHS = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"]
FONT_GLYPHS = " ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789:-./%+()ö"

WEATHER_FONT = terminalio.FONT
for font_path in ("/Font/Bungee-Regular-17-17-cpy.bdf", "/Font/Bungee-Regular-17-17.bdf"):
    try:
        WEATHER_FONT = bitmap_font.load_font(font_path)
        # Preload common glyphs once so label creation is fast during boot.
        WEATHER_FONT.load_glyphs(FONT_GLYPHS.encode("utf-8"))
        print("Loaded font:", font_path)
        break
    except (OSError, ValueError) as error:
        print("Font load miss at {}: {}".format(font_path, error))

title_label = label.Label(WEATHER_FONT, text="Malm\xf6 Weather", color=0xFFFFFF, x=10, y=20)
date_label  = label.Label(WEATHER_FONT, text="--", color=0xFFFFFF, x=10, y=35)
temp_label  = label.Label(WEATHER_FONT, text="Now: --", color=0xFFFFFF, x=10, y=50)
hi_lo_label = label.Label(WEATHER_FONT, text="H: -- L: --", color=0xFFFFFF, x=10, y=70)
sun_label = label.Label(WEATHER_FONT, text="Sun: -- / --", color=0xFFFFFF, x=10, y=90)
feels_label = label.Label(WEATHER_FONT, text="Feels: --", color=0xFFFFFF, x=10, y=110)
rain_label = label.Label(WEATHER_FONT, text="Rain: -- PoP: --", color=0xFFFFFF, x=10, y=130)
condition_label = label.Label(WEATHER_FONT, text="Cond: --", color=0xFFFFFF, x=10, y=150)
wind_label = label.Label(WEATHER_FONT, text="Wind: --", color=0xFFFFFF, x=10, y=170)
updated_label = label.Label(WEATHER_FONT, text="Updated: --", color=0xFFFFFF, x=10, y=190)
status_label = label.Label(WEATHER_FONT, text="Status: --", color=0xFFFFFF, x=10, y=210)

splash.append(title_label)
splash.append(date_label)
splash.append(temp_label)
splash.append(hi_lo_label)
splash.append(sun_label)
splash.append(feels_label)
splash.append(rain_label)
splash.append(condition_label)
splash.append(updated_label)
splash.append(wind_label)
splash.append(status_label)


def set_status(message):
    short = str(message)[:18]
    status_label.text = "Status: {}".format(short)
    print("STATUS:", short)


def read_weather_cache():
    def stat_mtime(stat_result):
        # CircuitPython may return tuple-style stat results without attribute access.
        mtime = getattr(stat_result, "st_mtime", None)
        if mtime is not None:
            return mtime
        if isinstance(stat_result, tuple) and len(stat_result) > 8:
            return stat_result[8]
        return 0

    # Prefer the newest available cache among primary/fallback and backups.
    candidates = []
    for path in (
        WEATHER_CACHE_PATH,
        WEATHER_CACHE_PATH_BACKUP,
        WEATHER_CACHE_PATH_FALLBACK,
        WEATHER_CACHE_PATH_FALLBACK_BACKUP,
    ):
        try:
            stat = os.stat(path)
            with open(path, "r", encoding="utf-8") as cache_file:
                candidates.append((stat_mtime(stat), json.load(cache_file), path))
        except (OSError, ValueError) as error:
            print("Cache read miss at {}: {}".format(path, error))
            continue

    if not candidates:
        raise RuntimeError("No weather cache available")

    newest = max(candidates, key=lambda item: item[0])
    print("Using cache from {}".format(newest[2]))
    return newest[1]


def save_weather_cache(data):
    def try_save(path):
        tmp_path = path + ".tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as cache_file:
                json.dump(data, cache_file)
            try:
                os.remove(path)
            except OSError:
                pass
            os.rename(tmp_path, path)
            return path
        except (OSError, ValueError) as error:
            print("Cache save error at {}: {}".format(path, error))
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            return None

    def save_pair(primary_path, backup_path):
        primary_saved = try_save(primary_path)
        backup_saved = try_save(backup_path)
        return primary_saved, backup_saved

    # Always try primary first; mount mode can change after boot.
    saved_path = None
    primary_saved, _backup_saved = save_pair(WEATHER_CACHE_PATH, WEATHER_CACHE_PATH_BACKUP)
    saved_path = primary_saved

    if not saved_path:
        fallback_saved, _fallback_backup_saved = save_pair(
            WEATHER_CACHE_PATH_FALLBACK, WEATHER_CACHE_PATH_FALLBACK_BACKUP
        )
        saved_path = fallback_saved

    return saved_path


def init_network():
    global esp, requests
    if esp is not None and requests is not None:
        return
    esp = adafruit_esp32spi.ESP_SPIcontrol(spi, esp32_cs, esp32_ready, esp32_reset)
    pool = adafruit_connection_manager.get_radio_socketpool(esp)
    ssl_context = adafruit_connection_manager.get_radio_ssl_context(esp)
    requests = adafruit_requests.Session(pool, ssl_context)


def ensure_wifi():
    init_network()
    if not ssid or not password:
        raise RuntimeError("Missing CIRCUITPY_WIFI_SSID or CIRCUITPY_WIFI_PASSWORD in settings.toml")
    if not esp.is_connected:
        set_status("Wi-Fi connecting")
        last_error = None
        for _ in range(10):
            try:
                esp.connect_AP(ssid, password)
                break
            except OSError as error:
                last_error = error
                print("Retrying Wi-Fi:", error)
                time.sleep(0.3)
        if not esp.is_connected:
            raise RuntimeError("Wi-Fi failed: {}".format(last_error))
    return esp.pretty_ip(esp.ipv4_address)


def fetch_weather():
    ip = ensure_wifi()
    print("Wi-Fi OK, IP:", ip)
    set_status("Fetching weather")
    response = requests.get(WEATHER_URL, timeout=10)
    if hasattr(response, "status_code") and response.status_code != 200:
        code = response.status_code
        response.close()
        raise RuntimeError("HTTP {}".format(code))
    data = response.json()
    response.close()
    return data


def render_weather(weather_data):
    current = weather_data.get("current", {})
    daily = weather_data.get("daily", {})

    # Prefer API timestamp for date because board RTC may start at year 2000 before sync.
    updated_time = current.get("time", "")
    if isinstance(updated_time, str) and len(updated_time) >= 10:
        parts = updated_time[:10].split("-")
        if len(parts) == 3:
            date_label.text = "{} {} {}".format(int(parts[2]), MONTHS[int(parts[1]) - 1], parts[0])
        else:
            date_label.text = updated_time[:10]
    else:
        now = time.localtime()
        date_label.text = "{} {} {}".format(now.tm_mday, MONTHS[now.tm_mon - 1], now.tm_year)

    temperature = current.get("temperature_2m", 0.0)
    apparent = current.get("apparent_temperature", 0.0)
    wind_speed = current.get("wind_speed_10m", 0.0)
    cur_precip = current.get("precipitation", 0.0)
    cur_rain = current.get("rain", 0.0)
    cur_showers = current.get("showers", 0.0)
    cur_snowfall = current.get("snowfall", 0.0)
    weather_code = current.get("weather_code", -1)
    updated_time = current.get("time")

    temp_label.text = "Now: {:.1f}C".format(temperature)
    feels_label.text = "Feels: {:.1f}C  Prec: {:.1f}mm".format(apparent, cur_precip)

    if daily:
        daily_times = daily.get("time", [])
        
        # Find today's index by matching dates, use last available day if today not in forecast
        today_index = 0
        if daily_times:
            today_str = time.localtime()
            today_date = "{:04d}-{:02d}-{:02d}".format(today_str.tm_year, today_str.tm_mon, today_str.tm_mday)
            try:
                today_index = daily_times.index(today_date)
                print("DEBUG: Found today {} at index {}".format(today_date, today_index))
            except ValueError:
                # Today not in forecast array, use the last available forecast day
                today_index = len(daily_times) - 1
                print("DEBUG: Today {} NOT found, using last forecast day index {}".format(today_date, today_index))
        
        # Safely get values with bounds checking
        try:
            print("DEBUG: accessing index {} from daily arrays".format(today_index))
            high = daily.get("temperature_2m_max", [0.0])[today_index]
            low = daily.get("temperature_2m_min", [0.0])[today_index]
            sunrise = daily.get("sunrise", ["--"])[today_index]
            sunset = daily.get("sunset", ["--"])[today_index]
            rain_sum = daily.get("rain_sum", [0.0])[today_index]
            showers_sum = daily.get("showers_sum", [0.0])[today_index]
            snowfall_sum = daily.get("snowfall_sum", [0.0])[today_index]
            pop = daily.get("precipitation_probability_max", [0])[today_index]
        except IndexError as e:
            print("DEBUG: IndexError - {}".format(e))
            high, low, sunrise, sunset, rain_sum, showers_sum, snowfall_sum, pop = 0.0, 0.0, "--", "--", 0.0, 0.0, 0.0, 0

        hi_lo_label.text = "H: {:.0f}C  L: {:.0f}C".format(high, low)
        sun_label.text = "Sun: {} / {}".format(sunrise[-5:], sunset[-5:])
        total_precip = rain_sum + showers_sum + snowfall_sum
        rain_label.text = "Rain: {:.1f}mm PoP:{}%".format(total_precip, pop)
        wind_label.text = "Wind: {:.1f}m/s".format(wind_speed)
        print("DEBUG: Total precip: {:.1f}mm, PoP:{}%".format(total_precip, pop))
    else:
        hi_lo_label.text = "H: -- L: --"
        sun_label.text = "Sun: -- / --"
        rain_label.text = "Rain: -- PoP:--"
        wind_label.text = "Wind: --"

    CONDITION_MAP = {
        0: "Clear",
        1: "Mainly clr",
        2: "Partly cld",
        3: "Cloudy",
        45: "Fog",
        48: "Rime fog",
        51: "Drizzle",
        53: "Drizzle",
        55: "Drizzle",
        56: "Frz drzl",
        57: "Frz drzl",
        61: "Rain",
        63: "Rain",
        65: "Rain",
        66: "Frz rain",
        67: "Frz rain",
        71: "Snow",
        73: "Snow",
        75: "Snow",
        77: "Snow grn",
        80: "Shwrs",
        81: "Shwrs",
        82: "Shwrs",
        85: "Snow sh",
        86: "Snow sh",
        95: "Thunder",
        96: "Thun+hail",
        99: "Thun+hail",
    }
    condition_label.text = "Cond: {}".format(CONDITION_MAP.get(weather_code, "--"))

    if isinstance(updated_time, str) and len(updated_time) >= 16:
        updated_label.text = "Updated: {}".format(updated_time[11:16])
        return updated_time[11:16]
    if updated_time:
        updated_label.text = "Updated: {}".format(updated_time)
        return str(updated_time)

    updated_label.text = "Updated: --"
    return "--"


def try_render_cached():
    try:
        cached = read_weather_cache()
        t = render_weather(cached)
        print("Rendered cached weather")
        return True, t
    except Exception as error:
        print("Cache read error:", error)
        return False, "--"


first_cycle = True

while True:
    had_cache, cached_time = try_render_cached()
    if first_cycle:
        if had_cache:
            set_status("Cache {}".format(cached_time))
            # Keep cached data on screen briefly so reset always shows last known values.
            time.sleep(BOOT_CACHE_HOLD_SECONDS)
        else:
            set_status("No cache")
        time.sleep(BOOT_STARTUP_PAUSE_SECONDS)

    try:
        fresh = fetch_weather()
        set_status("Saving cache")
        saved_path = save_weather_cache(fresh)
        if saved_path:
            print("Fetched and cached fresh weather to", saved_path)
        else:
            print("Fetched fresh weather; cache not saved")
        fresh_time = render_weather(fresh)
        if saved_path:
            suffix = " (SD)" if "sd" in saved_path else ""
            set_status("Live {}{}".format(fresh_time, suffix))
        else:
            set_status("Live {} (NS)".format(fresh_time))
        print("Rendered fresh weather")
    except Exception as error:
        print("Weather fetch/update error:", error)
        set_status("Err: {}".format(error))
        if not had_cache and first_cycle:
            date_label.text = "--"
            temp_label.text = "Now: --"
            feels_label.text = "Feels: --  Prec: --"
            hi_lo_label.text = "H: -- L: --"
            sun_label.text = "Sun: -- / --"
            rain_label.text = "Rain: -- PoP:--"
            wind_label.text = "Wind: --"
            condition_label.text = "Cond: --"
            updated_label.text = "Updated: --"

    first_cycle = False
    time.sleep(CHECK_INTERVAL_SECONDS)
