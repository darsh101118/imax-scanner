"""Alert on Discord when IMAX Sydney lists sessions for a film."""
import argparse, hashlib, json, logging, os, random, re, sys, time
from datetime import date, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).parent
load_dotenv(ROOT / ".env")
SYD = ZoneInfo("Australia/Sydney")
log = logging.getLogger("scanner")

def env(name, default=""):
    return os.getenv(name, "").strip() or default

def env_list(name, default=""):
    return [x.strip() for x in env(name, default).split(",") if x.strip()]

WEBHOOK = env("DISCORD_WEBHOOK_URL")
PING = env("PING", "@here")
BASE = env("BASE_URL", "https://www.eventcinemas.com.au").rstrip("/")
CINEMA = env("CINEMA_ID", "96")
QUERY = env("MOVIE_QUERY", "Beyond the Spider-Verse")
TARGETS = env_list("TARGET_DATES", "2027-06-16,2027-06-17,2027-06-18,2027-06-19,2027-06-20")
WATCH_FROM = env("WATCH_FROM", "2027-06-01")
INTERVAL = max(10, int(env("POLL_INTERVAL", "60")))
FORMATS = [f.lower() for f in env_list("FORMATS")]
DAYS = [d.lower()[:3] for d in env_list("DAYS")]
EARLIEST = env("EARLIEST")  # HH:MM, 24-hour
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/140.0 Safari/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Referer": f"{BASE}/cinema/imax-sydney",
    "X-Requested-With": "XMLHttpRequest",
}

class FetchError(Exception):
    def __init__(self, message, retry_after=0):
        super().__init__(message)
        self.retry_after = retry_after

def norm(text):
    return re.sub(r"[^a-z0-9]", "", str(text).lower())

def fetch(client, day):
    try:
        r = client.get(f"{BASE}/Cinemas/GetSessions",
                       params={"cinemaIds": CINEMA, "date": day})
    except httpx.HTTPError as e:
        raise FetchError(f"Network error: {type(e).__name__}")
    if r.status_code != 200:
        wait = r.headers.get("Retry-After", "")
        raise FetchError(f"HTTP {r.status_code}", int(wait) if wait.isdigit() else 0)
    try:
        data = r.json()["Data"]
        if not isinstance(data["Movies"], list):
            raise TypeError
    except (ValueError, KeyError, TypeError):
        raise FetchError("Unexpected response (not the expected JSON)")
    return data

def parse_start(raw):
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(SYD) if dt.tzinfo else dt.replace(tzinfo=SYD)

def sessions_from(data, query):
    for movie in data.get("Movies") or []:
        title = movie.get("Name") or ""
        if norm(query) not in norm(title):
            continue
        found = 0
        for cinema in movie.get("CinemaModels") or []:
            for s in cinema.get("Sessions") or []:
                found += 1
                url = s.get("BookingUrl") or ""
                url = urljoin(BASE, url) if url else f"{BASE}/cinema/imax-sydney"
                raw = s.get("StartTime") or ""
                key = str(s.get("Id") or hashlib.sha256(
                    f"{title}|{raw}|{url}".encode()).hexdigest()[:20])
                yield {"key": key, "title": title, "start": parse_start(raw), "raw": raw,
                       "format": s.get("ScreenTypeName") or "IMAX",
                       "seats": s.get("SeatsAvailable"), "url": url}
        if not found:
            log.warning("[WARN] '%s' is listed but no sessions were read. Check %s", title, BASE)

def wanted(s):
    if FORMATS and not any(f in f"{s['format']} {s['title']}".lower() for f in FORMATS):
        return False
    start = s["start"]
    if start is None:  # never drop a session just because its time is unreadable
        return True
    if DAYS and start.strftime("%a").lower() not in DAYS:
        return False
    return not EARLIEST or start.strftime("%H:%M") >= EARLIEST

def post(client, payload):
    if not WEBHOOK:
        log.error("[ERROR] DISCORD_WEBHOOK_URL is not set in .env")
        return False
    for _ in range(4):
        try:
            r = client.post(WEBHOOK, json=payload)
            if r.is_success:
                return True
            log.warning("[WARN] Discord returned HTTP %s", r.status_code)
            delay = float(r.headers.get("Retry-After", 2))
        except (httpx.HTTPError, ValueError) as e:
            log.warning("[WARN] Discord send failed: %s", type(e).__name__)
            delay = 2
        time.sleep(min(delay, 30))
    return False

def message(text, **extra):
    mention = PING if PING in ("@here", "@everyone") else ""
    return {"content": f"{mention} {text}".strip(),
            "allowed_mentions": {"parse": ["everyone"]}, **extra}

def alert(client, sessions):
    fields = []
    for s in sessions:
        when = s["start"].strftime("%a %d %b %Y, %I:%M %p %Z") if s["start"] else s["raw"] or "See link"
        seats = f" · {s['seats']} seats" if s["seats"] is not None else ""
        fields.append({"name": f"{when}"[:256],
                       "value": f"{s['format']}{seats}\n[**BOOK NOW**]({s['url']})"[:1024]})
    embed = {"title": sessions[0]["title"][:256], "url": sessions[0]["url"],
             "color": 0xE62429, "fields": fields}
    return post(client, message("🎟️ TICKETS LIVE at IMAX Sydney!", embeds=[embed]))

def load_seen(path):
    try:
        return set(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return set()
    except (ValueError, TypeError):
        log.warning("[WARN] %s was corrupt; starting fresh", path.name)
        return set()

def save_seen(path, seen):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(sorted(seen), indent=2), encoding="utf-8")
    tmp.replace(path)

def scan(client, dates, query):
    """Return (matching sessions, number of dates checked)."""
    today = datetime.now(SYD).date().isoformat()
    queue = [d for d in dates if d >= today]
    checked, found = set(), {}
    while queue:
        day = queue.pop(0)
        if day in checked:
            continue
        data = fetch(client, day)
        checked.add(day)
        for s in sessions_from(data, query):
            found[s["key"]] = s
        for d in data.get("Dates") or []:  # the cinema's on-sale calendar
            m = re.search(r"\d{4}-\d{2}-\d{2}", str(d))
            if m and m[0] >= WATCH_FROM and m[0] not in checked:
                queue.append(m[0])
        # Alert on what we have before a long sweep finishes
        yield list(found.values()), len(checked)
        time.sleep(random.uniform(0.5, 1.2))

def run(once=False):
    state = ROOT / "seen_sessions.json"
    seen, failures, warned = load_seen(state), 0, False
    log.info("[OK] Watching for '%s' every ~%ss", QUERY, INTERVAL)
    with httpx.Client(headers=HEADERS, timeout=15, follow_redirects=True) as site, \
         httpx.Client(timeout=15) as discord:
        while True:
            delay = INTERVAL * random.uniform(0.9, 1.1)
            try:
                matches, count = [], 0
                for matches, count in scan(site, TARGETS, QUERY):
                    new = sorted((s for s in matches if s["key"] not in seen and wanted(s)),
                                 key=lambda s: s["start"] or datetime.max.replace(tzinfo=SYD))
                    for i in range(0, len(new), 10):
                        batch = new[i:i + 10]
                        log.info("[ALERT] %d new session(s) found", len(batch))
                        if alert(discord, batch):  # only mark seen once delivered
                            seen.update(s["key"] for s in batch)
                            save_seen(state, seen)
                log.info("[OK] Checked %d date(s), %d matching session(s)", count, len(matches))
                failures, warned = 0, False
            except Exception as e:
                failures += 1
                backoff = min(600, INTERVAL * 2 ** min(failures, 6)) * random.uniform(0.75, 1.25)
                delay = max(backoff, getattr(e, "retry_after", 0))
                log.warning("[WARN] %s: backing off %.0fs",
                            e if isinstance(e, FetchError) else repr(e), delay)
                if failures >= 5 and not warned:
                    warned = post(discord, message(
                        f"⚠️ Scanner has failed {failures} times in a row. Check the website yourself."))
            if once:
                return
            time.sleep(delay)

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--test-alert", action="store_true", help="send a sample Discord alert")
    p.add_argument("--once", action="store_true", help="run one check and exit")
    p.add_argument("--probe", metavar="YYYY-MM-DD", help="print sessions for a date; no alerts")
    p.add_argument("--movie", default=QUERY, help="film to look for with --probe")
    a = p.parse_args()
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", handlers=[
        logging.StreamHandler(),
        RotatingFileHandler(ROOT / "scanner.log", maxBytes=1_000_000, backupCount=3,
                            encoding="utf-8")])
    logging.getLogger("httpx").setLevel(logging.WARNING)  # keeps the webhook URL out of logs
    if a.test_alert:
        sample = {"title": "TEST: Spider-Man: Beyond the Spider-Verse",
                  "start": datetime(2027, 6, 17, 18, 0, tzinfo=SYD), "raw": "",
                  "format": "IMAX (test, not real)", "seats": None,
                  "url": f"{BASE}/cinema/imax-sydney"}
        with httpx.Client(timeout=15) as c:
            sys.exit(0 if alert(c, [sample]) else 1)
    if a.probe:
        date.fromisoformat(a.probe)
        try:
            with httpx.Client(headers=HEADERS, timeout=15, follow_redirects=True) as c:
                data = fetch(c, a.probe)
        except FetchError as e:
            sys.exit(f"Probe failed: {e}")
        print("Films listed:", [m.get("Name") for m in data["Movies"]])
        for s in sessions_from(data, a.movie):
            print(s["start"], s["format"], s["seats"], s["url"])
        return
    if not WEBHOOK:
        sys.exit("Set DISCORD_WEBHOOK_URL in .env first")
    try:
        run(a.once)
    except KeyboardInterrupt:
        log.info("[OK] Stopped")

if __name__ == "__main__":
    main()
