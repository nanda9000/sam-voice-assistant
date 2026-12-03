"""
Live information feeds for Sam: PC performance, weather, local news and projects.

Each feed refreshes itself on a background thread. `LiveContext.snapshot()` gives
the data for the HUD screen; `LiveContext.summary()` gives a compact text version
that is handed to the language model so Sam can answer questions about it.
"""

import os
import socket
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote

import psutil
import requests

HTTP_HEADERS = {"User-Agent": "Sam-Assistant/0.1"}


def _every(seconds: float, fn):
    """Run fn now and then every `seconds` on a daemon thread, never crashing."""
    def loop():
        while True:
            try:
                fn()
            except Exception as e:  # network down etc. - just try again later
                print(f"[feed] {fn.__qualname__}: {e}")
            time.sleep(seconds)
    threading.Thread(target=loop, daemon=True).start()


def _ago(dt: datetime) -> str:
    mins = int((datetime.now(timezone.utc) - dt).total_seconds() // 60)
    if mins < 1:
        return "just now"
    if mins < 60:
        return f"{mins} min ago"
    if mins < 60 * 24:
        return f"{mins // 60} hr ago"
    return f"{mins // 1440} d ago"


# ------------------------------------------------------------------- system --
class SystemMonitor:
    def __init__(self):
        self.data: dict = {"host": socket.gethostname().upper()}
        self._gpu = None
        self._last_net = psutil.net_io_counters()
        self._last_t = time.time()
        psutil.cpu_percent(None)
        self._start_gpu_reader()
        _every(1.0, self._update)
        _every(3.0, self._update_procs)

    def _start_gpu_reader(self):
        """Windows GPU load from performance counters (works for AMD, Intel and NVIDIA)."""
        script = (
            "while($true){try{$s=(Get-Counter '\\GPU Engine(*engtype_3D)\\Utilization Percentage' "
            "-ErrorAction Stop).CounterSamples|Measure-Object CookedValue -Sum;"
            "[Console]::WriteLine([int][Math]::Min(100,$s.Sum))}catch{[Console]::WriteLine(-1)};"
            "Start-Sleep -Milliseconds 800}"
        )

        def reader():
            try:
                p = subprocess.Popen(
                    ["powershell", "-NoProfile", "-Command", script],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                for line in p.stdout:
                    v = int(line.strip() or -1)
                    self._gpu = v if v >= 0 else None
            except Exception as e:
                print(f"[feed] gpu: {e}")

        threading.Thread(target=reader, daemon=True).start()

    def _update(self):
        now = time.time()
        net = psutil.net_io_counters()
        dt = max(now - self._last_t, 0.001)
        down = (net.bytes_recv - self._last_net.bytes_recv) / dt
        up = (net.bytes_sent - self._last_net.bytes_sent) / dt
        self._last_net, self._last_t = net, now

        vm = psutil.virtual_memory()
        disk = psutil.disk_usage(os.environ.get("SystemDrive", "C:") + "\\")
        bat = psutil.sensors_battery()
        self.data.update({
            "cpu": psutil.cpu_percent(None),
            "ram": vm.percent,
            "ram_used_gb": round(vm.used / 1e9, 1),
            "ram_total_gb": round(vm.total / 1e9, 1),
            "gpu": self._gpu,
            "disk": disk.percent,
            "disk_free_gb": round(disk.free / 1e9),
            "net_down": down,
            "net_up": up,
            "battery": round(bat.percent) if bat else None,
            "plugged": bat.power_plugged if bat else None,
            "uptime": int(now - psutil.boot_time()),
            "cores": psutil.cpu_count(),
        })

    def _update_procs(self):
        cores = psutil.cpu_count() or 1
        totals: dict[str, list[float]] = {}
        for p in psutil.process_iter(["name", "cpu_percent", "memory_info"]):
            name = p.info["name"] or "?"
            if name in ("System Idle Process", "Idle"):
                continue
            mem = p.info["memory_info"].rss if p.info["memory_info"] else 0
            t = totals.setdefault(name, [0.0, 0.0])
            t[0] += (p.info["cpu_percent"] or 0) / cores
            t[1] += mem / 1e6
        top = sorted(totals.items(), key=lambda kv: (kv[1][0], kv[1][1]), reverse=True)[:5]
        self.data["procs"] = [{"name": n, "cpu": round(c, 1), "mem": int(m)} for n, (c, m) in top]
        self.data["proc_count"] = len(psutil.pids())

    def summary(self) -> str:
        d = self.data
        if "cpu" not in d:
            return "System stats are still loading."
        parts = [
            f"CPU {d['cpu']:.0f}% ({d['cores']} threads)",
            f"RAM {d['ram']:.0f}% ({d['ram_used_gb']} of {d['ram_total_gb']} GB)",
            f"GPU {d['gpu']}%" if d.get("gpu") is not None else "GPU load unknown",
            f"disk C {d['disk']:.0f}% full ({d['disk_free_gb']} GB free)",
            f"download {d['net_down'] / 1e6:.1f} MB/s, upload {d['net_up'] / 1e3:.0f} KB/s",
        ]
        if d.get("battery") is not None:
            parts.append(f"battery {d['battery']}% ({'charging' if d['plugged'] else 'on battery'})")
        h, m = divmod(d["uptime"] // 60, 60)
        parts.append(f"uptime {h}h {m}m")
        if d.get("procs"):
            parts.append("busiest programs: " + ", ".join(f"{p['name']} {p['cpu']}% CPU {p['mem']} MB" for p in d["procs"][:3]))
        return "; ".join(parts) + "."


# ------------------------------------------------------------------ location --
def resolve_location(name: str = "") -> dict:
    """Return {city, country, cc, lat, lon}. Uses the given city name, else IP lookup."""
    if name:
        r = requests.get("https://geocoding-api.open-meteo.com/v1/search",
                         params={"name": name, "count": 1}, headers=HTTP_HEADERS, timeout=10).json()
        if r.get("results"):
            g = r["results"][0]
            return {"city": g["name"], "country": g.get("country", ""), "cc": g.get("country_code", "US"),
                    "lat": g["latitude"], "lon": g["longitude"]}
    for url in ("https://ipapi.co/json/", "https://ipwho.is/"):
        try:
            j = requests.get(url, headers=HTTP_HEADERS, timeout=8).json()
            city = j.get("city")
            if city:
                return {"city": city, "country": j.get("country_name") or j.get("country", ""),
                        "cc": j.get("country_code", "US"), "lat": j["latitude"], "lon": j["longitude"]}
        except Exception:
            continue
    return {}


# ------------------------------------------------------------------- weather --
WMO = {
    0: ("Clear sky", "clear"), 1: ("Mainly clear", "clear"), 2: ("Partly cloudy", "partly"),
    3: ("Overcast", "cloudy"), 45: ("Fog", "fog"), 48: ("Freezing fog", "fog"),
    51: ("Light drizzle", "rain"), 53: ("Drizzle", "rain"), 55: ("Heavy drizzle", "rain"),
    56: ("Freezing drizzle", "rain"), 57: ("Freezing drizzle", "rain"),
    61: ("Light rain", "rain"), 63: ("Rain", "rain"), 65: ("Heavy rain", "rain"),
    66: ("Freezing rain", "rain"), 67: ("Freezing rain", "rain"),
    71: ("Light snow", "snow"), 73: ("Snow", "snow"), 75: ("Heavy snow", "snow"), 77: ("Snow grains", "snow"),
    80: ("Light showers", "rain"), 81: ("Showers", "rain"), 82: ("Heavy showers", "rain"),
    85: ("Snow showers", "snow"), 86: ("Heavy snow showers", "snow"),
    95: ("Thunderstorm", "storm"), 96: ("Thunderstorm with hail", "storm"), 99: ("Thunderstorm with hail", "storm"),
}
COMPASS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]


class WeatherFeed:
    def __init__(self, loc: dict):
        self.loc = loc
        self.data: dict = {}
        if loc:
            _every(15 * 60, self._update)

    def _update(self):
        r = requests.get("https://api.open-meteo.com/v1/forecast", headers=HTTP_HEADERS, timeout=15, params={
            "latitude": self.loc["lat"], "longitude": self.loc["lon"], "timezone": "auto",
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,"
                       "wind_speed_10m,wind_direction_10m,is_day",
            "hourly": "temperature_2m,weather_code,precipitation_probability",
            "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,sunrise,sunset",
            "forecast_days": 2,
        }).json()
        c = r["current"]
        text, icon = WMO.get(c["weather_code"], ("Unknown", "cloudy"))
        # next 5 hours starting from the current hour
        times = r["hourly"]["time"]
        now_hour = c["time"][:13]
        i0 = next((i for i, t in enumerate(times) if t[:13] == now_hour), 0)
        hours = []
        for i in range(i0 + 1, min(i0 + 6, len(times))):
            hours.append({
                "time": datetime.fromisoformat(times[i]).strftime("%I %p").lstrip("0"),
                "temp": round(r["hourly"]["temperature_2m"][i]),
                "icon": WMO.get(r["hourly"]["weather_code"][i], ("", "cloudy"))[1],
            })
        aqi = None
        try:
            aqi = requests.get("https://air-quality-api.open-meteo.com/v1/air-quality", headers=HTTP_HEADERS,
                               timeout=10, params={"latitude": self.loc["lat"], "longitude": self.loc["lon"],
                                                   "current": "european_aqi"}).json()["current"]["european_aqi"]
        except Exception:
            pass
        d = r["daily"]
        self.data = {
            "city": self.loc["city"],
            "temp": round(c["temperature_2m"]), "feels": round(c["apparent_temperature"]),
            "humidity": c["relative_humidity_2m"], "text": text,
            "icon": icon if c.get("is_day", 1) or icon not in ("clear", "partly") else icon + "-night",
            "wind": round(c["wind_speed_10m"]), "wind_dir": COMPASS[round(c["wind_direction_10m"] / 45) % 8],
            "high": round(d["temperature_2m_max"][0]), "low": round(d["temperature_2m_min"][0]),
            "rain": d["precipitation_probability_max"][0],
            "tomorrow": {"high": round(d["temperature_2m_max"][1]), "low": round(d["temperature_2m_min"][1]),
                         "rain": d["precipitation_probability_max"][1]},
            "sunset": d["sunset"][0][11:16], "sunrise": d["sunrise"][1][11:16],
            "aqi": aqi, "hours": hours, "updated": datetime.now().strftime("%H:%M"),
        }

    def summary(self) -> str:
        w = self.data
        if not w:
            return "Weather is unavailable right now."
        hrs = ", ".join(f"{h['time']} {h['temp']}°C" for h in w["hours"])
        return (f"In {w['city']}: {w['text']}, {w['temp']}°C (feels like {w['feels']}°C), humidity {w['humidity']}%, "
                f"wind {w['wind']} km/h {w['wind_dir']}, today's high {w['high']}° low {w['low']}°, "
                f"rain chance {w['rain']}%, air quality index {w['aqi']}. Next hours: {hrs}. "
                f"Tomorrow: high {w['tomorrow']['high']}° low {w['tomorrow']['low']}°, rain chance {w['tomorrow']['rain']}%. "
                f"Sunset {w['sunset']}.")


# ---------------------------------------------------------------------- news --
class NewsFeed:
    """Local headlines from Google News RSS for the detected city."""

    def __init__(self, loc: dict):
        self.loc = loc
        self.items: list[dict] = []
        if loc:
            _every(15 * 60, self._update)

    def _update(self):
        cc = (self.loc.get("cc") or "US").upper()
        url = (f"https://news.google.com/rss/search?q={quote(self.loc['city'] + ' when:2d')}"
               f"&hl=en-{cc}&gl={cc}&ceid={cc}:en")
        root = ET.fromstring(requests.get(url, headers=HTTP_HEADERS, timeout=15).content)
        items = []
        for it in root.iter("item"):
            title = it.findtext("title", "")
            source = it.findtext("source", "")
            title = title.removeprefix("Video | ")
            if source and title.endswith(" - " + source):
                title = title[: -len(source) - 3]
            try:
                dt = parsedate_to_datetime(it.findtext("pubDate"))
            except Exception:
                dt = datetime.now(timezone.utc)
            items.append({"title": title.strip(), "source": source, "dt": dt, "link": it.findtext("link", "")})
        items.sort(key=lambda x: x["dt"], reverse=True)
        self.items = [{"title": i["title"], "source": i["source"], "age": _ago(i["dt"]), "link": i["link"]}
                      for i in items[:12]]

    def summary(self) -> str:
        if not self.items:
            return "No local news loaded."
        return " | ".join(f"{n['title']} ({n['source']}, {n['age']})" for n in self.items[:8])


# ------------------------------------------------------------------ projects --
SKIP_DIRS = {".venv", "venv", "__pycache__", ".git", "node_modules", ".idea", ".vscode", "dist", "build",
             ".sam_ui_profile", ".claude"}
LANG = {".py": "Python", ".js": "JavaScript", ".ts": "TypeScript", ".html": "HTML", ".css": "CSS",
        ".java": "Java", ".c": "C", ".cpp": "C++", ".cs": "C#", ".go": "Go", ".rs": "Rust",
        ".php": "PHP", ".rb": "Ruby", ".kt": "Kotlin", ".swift": "Swift", ".ipynb": "Notebook", ".bat": "Batch"}


class ProjectScanner:
    def __init__(self, dirs: list[Path]):
        self.dirs = [Path(d) for d in dirs]
        self.items: list[dict] = []
        _every(60, self._update)

    def _scan(self, root: Path) -> dict | None:
        if not root.is_dir():
            return None
        files = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
            for f in filenames:
                p = Path(dirpath) / f
                try:
                    files.append((p, p.stat().st_mtime, p.stat().st_size))
                except OSError:
                    pass
            if len(files) > 3000:
                break
        if not files:
            return None
        files.sort(key=lambda x: x[1], reverse=True)
        last = files[0][1]
        langs: dict[str, int] = {}
        for p, _, _ in files:
            if p.suffix.lower() in LANG:
                langs[LANG[p.suffix.lower()]] = langs.get(LANG[p.suffix.lower()], 0) + 1
        readme = ""
        for name in ("README.md", "README.txt", "readme.md"):
            rp = root / name
            if rp.exists():
                readme = rp.read_text(encoding="utf-8", errors="ignore")[:600]
                break
        age_days = (time.time() - last) / 86400
        return {
            "name": root.name,
            "path": str(root),
            "files": len(files),
            "recent": [{"name": str(p.relative_to(root)).replace("\\", "/"),
                        "edited": _ago(datetime.fromtimestamp(m, timezone.utc))} for p, m, _ in files[:8]],
            "langs": sorted(langs, key=langs.get, reverse=True)[:3],
            "last_edit": _ago(datetime.fromtimestamp(last, timezone.utc)),
            "status": "ACTIVE" if age_days < 3 else "IDLE",
            "readme": readme,
        }

    def _update(self):
        found = [p for p in (self._scan(d) for d in self.dirs) if p]
        found.sort(key=lambda p: p["status"] != "ACTIVE")
        self.items = found

    def summary(self) -> str:
        if not self.items:
            return "No projects found."
        out = []
        for p in self.items:
            recent = ", ".join(f"{f['name']} ({f['edited']})" for f in p["recent"][:6])
            s = (f"Project '{p['name']}' at {p['path']}: {p['status'].lower()}, {p['files']} files, "
                 f"languages {', '.join(p['langs']) or 'n/a'}, last edited {p['last_edit']}. Recently edited: {recent}.")
            if p["readme"]:
                s += " README says: " + " ".join(p["readme"].split())[:400]
            out.append(s)
        return "\n".join(out)


# ------------------------------------------------------------------ combined --
class LiveContext:
    def __init__(self, location: str, project_dirs: list[Path]):
        self.system = SystemMonitor()
        self.loc = {}
        self.weather = WeatherFeed({})
        self.news = NewsFeed({})
        self.projects = ProjectScanner(project_dirs)

        def init_location():
            self.loc = resolve_location(location)
            if self.loc:
                print(f"Location: {self.loc['city']}, {self.loc['country']}")
                self.weather = WeatherFeed(self.loc)
                self.news = NewsFeed(self.loc)
            else:
                print("Couldn't detect location - set LOCATION in sam.py for weather and news.")

        threading.Thread(target=init_location, daemon=True).start()

    def snapshot(self) -> dict:
        return {
            "sys": self.system.data,
            "weather": self.weather.data,
            "news": self.news.items,
            "projects": [{k: v for k, v in p.items() if k != "readme"} for p in self.projects.items],
            "location": self.loc,
        }

    TOPICS = {
        "system": r"\b(pc|computer|laptop|machine|system|cpu|processor|ram|memory|gpu|graphics|disk|drive|storage|"
                  r"space|battery|charge|charging|power|performance|performing|slow|fast|lag|program|programs|app|apps|"
                  r"process|processes|running|network|internet|wifi|download|upload|uptime|usage|using)\b",
        "weather": r"\b(weather|temperature|degrees|rain|raining|cold|hot|warm|outside|umbrella|wind|windy|sun|sunny|"
                   r"forecast|snow|humid|humidity|sunset|sunrise|air|jacket|coat|cloud|cloudy|storm|tomorrow)\b",
        "news": r"\b(news|headline|headlines|happening|story|stories|events|going on|today)\b",
        "projects": r"\b(project|projects|working on|work|code|coding|file|files|folder|build|building|readme|"
                    r"progress|status|sam)\b",
    }

    def summary(self, question: str = "") -> str:
        """Live info for the model. Only topics the question touches are included in full,
        which keeps prompts short so replies start faster."""
        import re
        q = question.lower()
        wanted = {t for t, pat in self.TOPICS.items() if re.search(pat, q)}
        parts = [f"Current date and time: {datetime.now().strftime('%A %d %B %Y, %I:%M %p')}."]
        if "system" in wanted:
            parts.append(f"PC PERFORMANCE: {self.system.summary()}")
        if "weather" in wanted:
            parts.append(f"WEATHER: {self.weather.summary()}")
        if "news" in wanted:
            parts.append(f"LOCAL NEWS HEADLINES: {self.news.summary()}")
        if "projects" in wanted:
            parts.append(f"USER'S PROJECTS:\n{self.projects.summary()}")
        if len(wanted) < 2:  # short overview of everything else, so general questions still work
            d, w = self.system.data, self.weather.data
            brief = []
            if "cpu" in d and "system" not in wanted:
                brief.append(f"PC: CPU {d['cpu']:.0f}%, RAM {d['ram']:.0f}%")
            if w and "weather" not in wanted:
                brief.append(f"weather in {w['city']}: {w['text']}, {w['temp']}°C")
            if self.projects.items and "projects" not in wanted:
                brief.append("projects: " + ", ".join(p["name"] for p in self.projects.items))
            if brief:
                parts.append("OVERVIEW: " + "; ".join(brief) + ".")
        return "\n".join(parts)
