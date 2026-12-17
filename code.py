#!/usr/bin/env python3
"""
Daily Weather + News email reporter.

- Weather: Open-Meteo (no API key). Location is set in the constants below.
- News: top 2 international and top 2 Indian headlines, each with a longer description
  taken from the RSS feed or the article page's own summary.
- Email: clean, table-based HTML with a plain-text fallback, sent via Gmail SMTP.

Credentials:
  * Terminal (PowerShell/VS Code): you are asked for them one by one.
  * GitHub Actions: read from environment variables (SENDER_EMAIL, SENDER_APP_PASSWORD,
    RECIPIENT_EMAIL) set from repository secrets.

Local preview without sending email:
    python task9.py --dry-run
"""

import argparse
import getpass
import os
import re
import smtplib
import ssl
import sys
import time
import traceback
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parsedate_to_datetime
from html import escape, unescape

import requests


# ----------------------------------------------------------------------------
# Settings (edit these)
# ----------------------------------------------------------------------------

PLACE_NAME = "My Location"
LATITUDE = 11.0168
LONGITUDE = 76.9558

INTERNATIONAL_FEEDS = [
    ("BBC News", "https://feeds.bbci.co.uk/news/world/rss.xml"),
    ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"),
]

INDIAN_FEEDS = [
    ("NDTV", "https://feeds.feedburner.com/ndtvnews-top-stories"),
    ("The Hindu", "https://www.thehindu.com/news/national/feeder/default.rss"),
]

NEWS_COUNT = 2            # headlines per section
MIN_DESC_CHARS = 350      # below this, the article page is checked for a longer summary (about 4 lines)
MAX_DESC_CHARS = 650      # descriptions are trimmed to about this length (about 7 lines)
REQUEST_TIMEOUT = 30
FETCH_ATTEMPTS = 3
USER_AGENT = "Mozilla/5.0 (compatible; DailyWeatherNewsReporter/1.0)"

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465

IST = timezone(timedelta(hours=5, minutes=30))
CONTENT_NS = "{http://purl.org/rss/1.0/modules/content/}encoded"

WMO_CODES = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Depositing rime fog",
    51: "Light drizzle", 53: "Moderate drizzle", 55: "Dense drizzle",
    56: "Light freezing drizzle", 57: "Dense freezing drizzle",
    61: "Slight rain", 63: "Moderate rain", 65: "Heavy rain",
    66: "Light freezing rain", 67: "Heavy freezing rain",
    71: "Slight snow", 73: "Moderate snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Slight rain showers", 81: "Moderate rain showers", 82: "Violent rain showers",
    85: "Slight snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm with slight hail", 99: "Thunderstorm with heavy hail",
}


def log(message):
    print(f"[{datetime.now(IST):%Y-%m-%d %H:%M:%S} IST] {message}", flush=True)


def is_interactive():
    """True when a person is at a terminal (not GitHub Actions)."""
    return sys.stdin is not None and sys.stdin.isatty() and not os.environ.get("GITHUB_ACTIONS")


# ----------------------------------------------------------------------------
# Credentials: ask in the terminal, or read from environment variables
# ----------------------------------------------------------------------------

def ask_text(prompt, default=""):
    while True:
        suffix = f" [{default}]" if default else ""
        value = input(f"{prompt}{suffix}: ").strip()
        if not value and default:
            return default
        if value:
            return value
        print("  This value is required.")


def ask_email(prompt, default=""):
    while True:
        value = ask_text(prompt, default)
        if "@" in value and "." in value.split("@")[-1]:
            return value
        print("  Enter a valid email address, for example name@gmail.com")


def ask_password(prompt):
    while True:
        value = getpass.getpass(f"{prompt} (hidden while typing): ").replace(" ", "").strip()
        if value:
            return value
        print("  This value is required.")


def get_credentials():
    """Returns (sender, app_password, recipients), or None if they are missing."""
    env_sender = os.environ.get("SENDER_EMAIL", "").strip()
    env_password = os.environ.get("SENDER_APP_PASSWORD", "").replace(" ", "").strip()
    env_recipients = os.environ.get("RECIPIENT_EMAIL", "").strip()

    if env_sender and env_password and env_recipients:
        recipients = [r.strip() for r in env_recipients.split(",") if r.strip()]
        return env_sender, env_password, recipients

    if not is_interactive():
        log("ERROR: SENDER_EMAIL, SENDER_APP_PASSWORD and RECIPIENT_EMAIL must be set.")
        return None

    print()
    print("=" * 60)
    print("Enter your email details (answer each question and press Enter)")
    print("=" * 60)
    sender = ask_email("1. Your Gmail address (sender)", env_sender)
    password = ask_password("2. Your Gmail App Password")
    recipients = []
    while not recipients or not all("@" in r for r in recipients):
        raw = ask_text("3. Receiver email (separate several with commas)", env_recipients)
        recipients = [r.strip() for r in raw.split(",") if r.strip()]
        if not recipients or not all("@" in r for r in recipients):
            print("  Enter a valid receiver email address.")
    print()
    return sender, password, recipients


# ----------------------------------------------------------------------------
# Weather
# ----------------------------------------------------------------------------

def fetch_weather(lat, lon):
    params = {
        "latitude": lat,
        "longitude": lon,
        "timezone": "auto",
        "forecast_days": 2,
        "wind_speed_unit": "kmh",
        "current": ",".join([
            "temperature_2m", "relative_humidity_2m", "apparent_temperature",
            "precipitation", "weather_code", "wind_speed_10m", "wind_gusts_10m", "is_day",
        ]),
        "hourly": ",".join([
            "temperature_2m", "apparent_temperature", "precipitation_probability",
            "precipitation", "weather_code", "wind_speed_10m", "wind_gusts_10m",
        ]),
        "daily": ",".join([
            "weather_code", "temperature_2m_max", "temperature_2m_min", "precipitation_sum",
            "precipitation_probability_max", "wind_gusts_10m_max", "uv_index_max",
            "sunrise", "sunset",
        ]),
    }
    last_error = None
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            resp = requests.get(OPEN_METEO_URL, params=params, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as exc:
            last_error = exc
            log(f"Weather attempt {attempt} of {FETCH_ATTEMPTS} failed: {exc}")
            if attempt < FETCH_ATTEMPTS:
                time.sleep(5 * attempt)
    raise last_error


def describe_code(code):
    try:
        return WMO_CODES.get(int(code), "Unknown")
    except (TypeError, ValueError):
        return "Unknown"


def summarize_weather(raw):
    cur = raw["current"]
    now = datetime.fromisoformat(cur["time"])
    hourly = raw["hourly"]
    daily = raw["daily"]

    times = [datetime.fromisoformat(t) for t in hourly["time"]]
    start = now.replace(minute=0, second=0, microsecond=0)
    end = start + timedelta(hours=12)

    hours = []
    for i, t in enumerate(times):
        if start <= t < end:
            hours.append({
                "time": t.strftime("%H:%M"),
                "temp": hourly["temperature_2m"][i],
                "feels": hourly["apparent_temperature"][i],
                "rain_chance": hourly["precipitation_probability"][i],
                "precip": hourly["precipitation"][i],
                "gust": hourly["wind_gusts_10m"][i],
                "condition": describe_code(hourly["weather_code"][i]),
            })

    return {
        "current": {
            "condition": describe_code(cur["weather_code"]),
            "temp": cur["temperature_2m"],
            "feels": cur["apparent_temperature"],
            "humidity": cur["relative_humidity_2m"],
            "wind": cur["wind_speed_10m"],
            "gust": cur["wind_gusts_10m"],
            "precip": cur["precipitation"],
        },
        "today": {
            "date": daily["time"][0],
            "condition": describe_code(daily["weather_code"][0]),
            "tmin": daily["temperature_2m_min"][0],
            "tmax": daily["temperature_2m_max"][0],
            "precip_total": daily["precipitation_sum"][0],
            "rain_chance": daily["precipitation_probability_max"][0],
            "gust_max": daily["wind_gusts_10m_max"][0],
            "uv_max": daily["uv_index_max"][0],
            "sunrise": str(daily["sunrise"][0])[-5:],
            "sunset": str(daily["sunset"][0])[-5:],
        },
        "hours": hours,
    }


# ----------------------------------------------------------------------------
# News: headlines and longer descriptions
# ----------------------------------------------------------------------------

def clean_text(value):
    """Remove HTML tags, decode entities and collapse whitespace."""
    value = unescape(re.sub(r"<[^>]+>", " ", value or ""))
    return " ".join(value.split())


def shorten(text, max_chars=MAX_DESC_CHARS):
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    sentence_end = cut.rfind(". ")
    if sentence_end > max_chars * 0.6:
        return cut[:sentence_end + 1]
    return cut.rsplit(" ", 1)[0] + "..."


def format_pubdate(raw_value):
    if not raw_value:
        return "-"
    try:
        dt = parsedate_to_datetime(raw_value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(IST).strftime("%d %b %Y, %H:%M IST")
    except (TypeError, ValueError):
        return raw_value


def fetch_feed(source_name, url, limit=10):
    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        root = ET.fromstring(resp.content)
    except (requests.RequestException, ET.ParseError) as exc:
        log(f"News feed unavailable ({source_name}): {exc}")
        return []

    items = []
    for item in root.iter("item"):
        title = clean_text(item.findtext("title"))
        link = (item.findtext("link") or "").strip()
        if not title or not link:
            continue
        # Prefer the fuller content:encoded text when the feed provides it.
        rss_text = max(
            [item.findtext("description") or "", item.findtext(CONTENT_NS) or ""],
            key=lambda t: len(clean_text(t)),
        )
        items.append({
            "title": title,
            "link": link,
            "source": source_name,
            "published": format_pubdate(item.findtext("pubDate")),
            "rss_text": rss_text,
        })
        if len(items) >= limit:
            break
    return items


def fetch_article_description(url):
    """Read the article's own summary (og/meta description) or its first paragraphs."""
    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=REQUEST_TIMEOUT)
        if not resp.ok:
            return ""
        page = resp.text
    except requests.RequestException:
        return ""

    candidates = []
    meta = re.search(
        r'<meta[^>]+(?:property|name)=["\'](?:og:description|twitter:description|description)["\'][^>]*>',
        page, re.I)
    if meta:
        content = re.search(r'content=["\'](.*?)["\']', meta.group(0), re.I | re.S)
        if content:
            candidates.append(clean_text(content.group(1)))

    paragraphs = [clean_text(p) for p in re.findall(r"<p[^>]*>(.*?)</p>", page, re.I | re.S)]
    paragraphs = [p for p in paragraphs if len(p) >= 60][:4]
    candidates.append(" ".join(paragraphs))

    return max(candidates, key=len, default="")


def build_description(item):
    description = clean_text(item["rss_text"])
    if len(description) < MIN_DESC_CHARS:
        page_description = fetch_article_description(item["link"])
        if len(page_description) > len(description):
            description = page_description
    if not description:
        description = "Description not available. Open the link to read the full story."
    return shorten(description)


def top_news(feeds, count=NEWS_COUNT):
    """Collect headlines in feed order, skip duplicate titles, and add descriptions."""
    collected, seen = [], set()
    for name, url in feeds:
        for item in fetch_feed(name, url):
            key = item["title"].lower()
            if key in seen:
                continue
            seen.add(key)
            item["description"] = build_description(item)
            collected.append(item)
            if len(collected) >= count:
                return collected
    return collected


# ----------------------------------------------------------------------------
# Email HTML (table-based, neutral colors, no emojis)
# ----------------------------------------------------------------------------

TABLE_STYLE = ('width="100%" cellpadding="8" cellspacing="0" '
               'style="border-collapse:collapse;font-family:Arial,Helvetica,sans-serif;'
               'font-size:14px;color:#333333;margin-bottom:16px;"')
TH = ('style="background-color:#e9ecef;color:#333333;text-align:left;'
      'border:1px solid #cfd4da;font-weight:bold;"')
TD = 'style="border:1px solid #cfd4da;vertical-align:top;background-color:#ffffff;color:#333333;"'
TD_LABEL = ('style="border:1px solid #cfd4da;vertical-align:top;width:34%;'
            'background-color:#f5f6f8;color:#333333;font-weight:bold;"')
HEADING = ('style="font-family:Arial,Helvetica,sans-serif;font-size:16px;color:#333333;'
           'margin:22px 0 8px 0;font-weight:bold;"')
LINK = 'style="color:#1f4e79;text-decoration:none;font-weight:bold;"'
DESC = 'style="margin-top:6px;color:#444444;font-size:13px;line-height:1.6;"'


def fmt(value, unit=""):
    if value is None or value == "":
        return "-"
    if isinstance(value, float):
        value = round(value, 1)
    return f"{value}{unit}"


def section_title(title):
    return f'<div {HEADING}>{escape(title)}</div>'


def kv_table(title, rows):
    body = "".join(
        f'<tr><td {TD_LABEL}>{escape(label)}</td><td {TD}>{value}</td></tr>'
        for label, value in rows
    )
    return f'{section_title(title)}<table {TABLE_STYLE}>{body}</table>'


def weather_html(weather, error):
    if weather is None:
        return kv_table("Weather", [("Status", f"Weather data unavailable: {escape(error or 'unknown error')}")])

    cur, today = weather["current"], weather["today"]
    current_rows = [
        ("Condition", escape(cur["condition"])),
        ("Temperature", fmt(cur["temp"], " C")),
        ("Feels like", fmt(cur["feels"], " C")),
        ("Humidity", fmt(cur["humidity"], " %")),
        ("Wind / gusts", f'{fmt(cur["wind"], " km/h")} / {fmt(cur["gust"], " km/h")}'),
        ("Precipitation now", fmt(cur["precip"], " mm")),
    ]
    today_rows = [
        ("Date", escape(today["date"])),
        ("Condition", escape(today["condition"])),
        ("Temperature range", f'{fmt(today["tmin"], " C")} to {fmt(today["tmax"], " C")}'),
        ("Total precipitation", fmt(today["precip_total"], " mm")),
        ("Maximum rain chance", fmt(today["rain_chance"], " %")),
        ("Maximum wind gust", fmt(today["gust_max"], " km/h")),
        ("UV index (max)", fmt(today["uv_max"])),
        ("Sunrise / sunset", f'{today["sunrise"]} / {today["sunset"]}'),
    ]

    hour_rows = "".join(
        f'<tr><td {TD}>{h["time"]}</td><td {TD}>{fmt(h["temp"], " C")}</td>'
        f'<td {TD}>{fmt(h["feels"], " C")}</td><td {TD}>{fmt(h["rain_chance"], " %")}</td>'
        f'<td {TD}>{fmt(h["precip"], " mm")}</td><td {TD}>{fmt(h["gust"], " km/h")}</td>'
        f'<td {TD}>{escape(h["condition"])}</td></tr>'
        for h in weather["hours"]
    ) or f'<tr><td {TD} colspan="7">No hourly data available</td></tr>'

    hourly_table = (
        f'{section_title("Next 12 hours")}<table {TABLE_STYLE}><tr>'
        f'<th {TH}>Time</th><th {TH}>Temp</th><th {TH}>Feels like</th>'
        f'<th {TH}>Rain chance</th><th {TH}>Precip</th><th {TH}>Gust</th>'
        f'<th {TH}>Condition</th></tr>{hour_rows}</table>'
    )

    return kv_table("Current conditions", current_rows) + kv_table("Today", today_rows) + hourly_table


def news_html(title, items):
    if not items:
        return kv_table(title, [("Status", "No headlines available right now")])
    rows = "".join(
        f'<tr><td {TD}>{n}</td>'
        f'<td {TD}><a href="{escape(it["link"], quote=True)}" {LINK}>{escape(it["title"])}</a>'
        f'<div {DESC}>{escape(it["description"])}</div></td>'
        f'<td {TD}>{escape(it["source"])}</td><td {TD}>{escape(it["published"])}</td></tr>'
        for n, it in enumerate(items, 1)
    )
    return (
        f'{section_title(title)}<table {TABLE_STYLE}><tr>'
        f'<th {TH}>No.</th><th {TH}>Headline and description</th><th {TH}>Source</th><th {TH}>Published</th>'
        f'</tr>{rows}</table>'
    )


def build_html(place, weather, weather_error, intl_news, indian_news, generated, report_date):
    return f"""<!DOCTYPE html>
<html>
<body style="margin:0;padding:16px;background-color:#ffffff;font-family:Arial,Helvetica,sans-serif;color:#333333;">
  <div style="font-size:18px;font-weight:bold;color:#333333;margin-bottom:4px;">Daily Weather and News Briefing</div>
  <div style="font-size:13px;color:#555555;margin-bottom:12px;">{escape(place)} | {escape(report_date)} | Generated {escape(generated)}</div>
  {weather_html(weather, weather_error)}
  {news_html("International news (top 2)", intl_news)}
  {news_html("Indian news (top 2)", indian_news)}
  <div style="font-size:11px;color:#666666;margin-top:18px;">
    Weather data: Open-Meteo (open-meteo.com). Headlines and descriptions come from public news sites; click a headline to read the full story.
  </div>
</body>
</html>"""


def build_text(place, weather, weather_error, intl_news, indian_news, generated, report_date):
    lines = ["DAILY WEATHER AND NEWS BRIEFING", f"{place} | {report_date} | Generated {generated}", ""]

    lines.append("WEATHER")
    if weather is None:
        lines.append(f"  Weather data unavailable: {weather_error or 'unknown error'}")
    else:
        cur = weather["current"]
        today = weather["today"]
        lines += [
            f"  Current: {cur['condition']}, {fmt(cur['temp'], ' C')} (feels like {fmt(cur['feels'], ' C')})",
            f"  Wind / gusts: {fmt(cur['wind'], ' km/h')} / {fmt(cur['gust'], ' km/h')}",
            f"  Today: {today['condition']}, {fmt(today['tmin'], ' C')} to {fmt(today['tmax'], ' C')}",
            f"  Rain chance (max): {fmt(today['rain_chance'], ' %')}",
            f"  Sunrise / sunset: {today['sunrise']} / {today['sunset']}",
        ]

    for title, items in (("INTERNATIONAL NEWS (TOP 2)", intl_news), ("INDIAN NEWS (TOP 2)", indian_news)):
        lines += ["", title]
        if not items:
            lines.append("  No headlines available right now")
        for n, it in enumerate(items, 1):
            lines += [
                f"  {n}. {it['title']} ({it['source']}, {it['published']})",
                f"     {it['description']}",
                f"     {it['link']}",
                "",
            ]
    return "\n".join(lines).rstrip() + "\n"


# ----------------------------------------------------------------------------
# Email
# ----------------------------------------------------------------------------

def send_email(sender, app_password, recipients, subject, html_body, text_body):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1])
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    context = ssl.create_default_context()
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=context, timeout=60) as server:
        server.login(sender, app_password)
        server.send_message(msg, to_addrs=recipients)


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------

def parse_args():
    parser = argparse.ArgumentParser(description="Daily weather and news email reporter")
    parser.add_argument("--dry-run", action="store_true",
                        help="Build the report and save it to report.html instead of sending email")
    return parser.parse_args()


def main():
    args = parse_args()
    now = datetime.now(IST)
    generated = now.strftime("%d %b %Y, %H:%M IST")
    report_date = now.strftime("%A, %d %B %Y")

    weather, weather_error = None, None
    try:
        weather = summarize_weather(fetch_weather(LATITUDE, LONGITUDE))
        log("Weather data fetched")
    except Exception as exc:
        weather_error = str(exc)
        log(f"Weather fetch failed: {exc}")

    intl_news = top_news(INTERNATIONAL_FEEDS)
    indian_news = top_news(INDIAN_FEEDS)
    log(f"Headlines: {len(intl_news)} international, {len(indian_news)} Indian")

    html_body = build_html(PLACE_NAME, weather, weather_error, intl_news, indian_news, generated, report_date)
    text_body = build_text(PLACE_NAME, weather, weather_error, intl_news, indian_news, generated, report_date)

    if args.dry_run:
        with open("report.html", "w", encoding="utf-8") as fh:
            fh.write(html_body)
        log("Dry run: report saved to report.html (no email sent)")
        return 0

    creds = get_credentials()
    if creds is None:
        return 1
    sender, app_password, recipients = creds

    subject = f"Daily Weather and News - {report_date}"
    try:
        send_email(sender, app_password, recipients, subject, html_body, text_body)
        log(f"Report emailed to {', '.join(recipients)}")
        return 0
    except smtplib.SMTPAuthenticationError:
        log("ERROR: Gmail rejected the login. Check the sender address and App Password.")
    except (smtplib.SMTPException, OSError) as exc:
        log(f"ERROR: email could not be sent: {exc}")
    except Exception as exc:
        log(f"ERROR: unexpected failure: {exc}")
        traceback.print_exc()
    return 1


if __name__ == "__main__":
    sys.exit(main())
    