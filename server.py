#!/usr/bin/env python3
"""Public Robot Demo - zero-dependency Python stdlib API + static server.

No personal data is stored and no secrets are embedded in source code.
Optional model endpoints/keys are read from environment variables only.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import mimetypes
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent
STATIC_DIR = ROOT / "static"

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8000"))
DAILY_LIMIT = max(1, int(os.environ.get("RATE_LIMIT_PER_DAY", "60")))
GLOBAL_DAILY_LIMIT = max(1, int(os.environ.get("GLOBAL_RATE_LIMIT_PER_DAY", "5000")))
MAX_CACHE_ENTRIES = max(1, int(os.environ.get("MAX_CACHE_ENTRIES", "512")))
MAX_LIMITER_ENTRIES = max(1, int(os.environ.get("MAX_LIMITER_ENTRIES", "10000")))
MAX_CONCURRENT_REQUESTS = max(1, int(os.environ.get("MAX_CONCURRENT_REQUESTS", "64")))
UPSTREAM_TIMEOUT = min(60.0, max(1.0, float(os.environ.get("UPSTREAM_TIMEOUT", "8"))))
MODEL_GLOBAL_DAILY_LIMIT = max(1, int(os.environ.get("MODEL_GLOBAL_RATE_LIMIT_PER_DAY", "1000")))
MAX_CACHE_ENTRY_BYTES = max(1024, int(os.environ.get("MAX_CACHE_ENTRY_BYTES", "131072")))
TRUST_PROXY = os.environ.get("TRUST_PROXY", "0") == "1"

# Optional OpenAI-compatible endpoints. Never log or persist these values.
CHAT_API_URL = os.environ.get("ROBOT_CHAT_API_URL", "").strip()
CHAT_API_KEY = os.environ.get("ROBOT_CHAT_API_KEY", "").strip()
CHAT_MODEL = os.environ.get("ROBOT_CHAT_MODEL", "free-model-placeholder").strip()
TRANSLATE_API_URL = os.environ.get("ROBOT_TRANSLATE_API_URL", "").strip() or CHAT_API_URL
TRANSLATE_API_KEY = os.environ.get("ROBOT_TRANSLATE_API_KEY", "").strip() or CHAT_API_KEY
TRANSLATE_MODEL = os.environ.get("ROBOT_TRANSLATE_MODEL", CHAT_MODEL).strip()

MAX_BODY_BYTES = 16 * 1024
MAX_UPSTREAM_BYTES = 1024 * 1024
USER_AGENT = "public-robot-demo/1.0 (stdlib; open-source demo)"

ALLOWED_UPSTREAM_HOSTS = {
    "api.open-meteo.com",
    "geocoding-api.open-meteo.com",
    "timor.tech",
    "www.1823.gov.hk",
}

CITY_COORDS: dict[str, tuple[str, float, float]] = {
    "北京": ("北京", 39.9042, 116.4074),
    "beijing": ("北京", 39.9042, 116.4074),
    "上海": ("上海", 31.2304, 121.4737),
    "shanghai": ("上海", 31.2304, 121.4737),
    "广州": ("广州", 23.1291, 113.2644),
    "guangzhou": ("广州", 23.1291, 113.2644),
    "深圳": ("深圳", 22.5431, 114.0579),
    "shenzhen": ("深圳", 22.5431, 114.0579),
    "中国香港": ("中国香港", 22.3193, 114.1694),
    "香港": ("中国香港", 22.3193, 114.1694),
    "hong kong": ("中国香港", 22.3193, 114.1694),
    "中国澳门": ("中国澳门", 22.1987, 113.5439),
    "澳门": ("中国澳门", 22.1987, 113.5439),
    "macau": ("中国澳门", 22.1987, 113.5439),
    "中国台湾·台北": ("中国台湾·台北", 25.0330, 121.5654),
    "台北": ("中国台湾·台北", 25.0330, 121.5654),
    "taipei": ("中国台湾·台北", 25.0330, 121.5654),
    "东京": ("东京", 35.6762, 139.6503),
    "tokyo": ("东京", 35.6762, 139.6503),
    "伦敦": ("伦敦", 51.5072, -0.1276),
    "london": ("伦敦", 51.5072, -0.1276),
    "纽约": ("纽约", 40.7128, -74.0060),
    "new york": ("纽约", 40.7128, -74.0060),
}

WMO_CODES = {
    0: "晴", 1: "大部晴朗", 2: "局部多云", 3: "阴",
    45: "雾", 48: "雾凇",
    51: "小毛毛雨", 53: "毛毛雨", 55: "大毛毛雨",
    56: "冻毛毛雨", 57: "强冻毛毛雨",
    61: "小雨", 63: "中雨", 65: "大雨",
    66: "冻雨", 67: "强冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒",
    80: "小阵雨", 81: "阵雨", 82: "强阵雨",
    85: "小阵雪", 86: "强阵雪",
    95: "雷阵雨", 96: "雷阵雨伴小冰雹", 99: "雷阵雨伴大冰雹",
}

PHRASE_BOOK: dict[tuple[str, str], str] = {
    ("hello", "zh"): "你好",
    ("hi", "zh"): "嗨",
    ("thank you", "zh"): "谢谢",
    ("thanks", "zh"): "谢谢",
    ("good morning", "zh"): "早上好",
    ("goodbye", "zh"): "再见",
    ("你好", "en"): "Hello",
    ("谢谢", "en"): "Thank you",
    ("早上好", "en"): "Good morning",
    ("再见", "en"): "Goodbye",
    ("你好", "ja"): "こんにちは",
    ("谢谢", "ja"): "ありがとうございます",
}


class ResponseError(Exception):
    def __init__(self, status: int, message: str, extra: dict[str, Any] | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra or {}


class MemoryCache:
    """Small in-process TTL cache with stale-on-error fallback."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data: dict[str, tuple[float, Any]] = {}

    def get_or_fetch(self, key: str, ttl: float, fetcher: Callable[[], Any]) -> Any:
        now = time.monotonic()
        with self._lock:
            hit = self._data.get(key)
            if hit and hit[0] > now:
                return hit[1]
        try:
            value = fetcher()
            with self._lock:
                # Bound memory: drop expired first, then oldest-expiring entries.
                for k in [k for k, (exp, _) in self._data.items() if exp < now]:
                    self._data.pop(k, None)
                while len(self._data) >= MAX_CACHE_ENTRIES and self._data:
                    oldest = min(self._data, key=lambda k: self._data[k][0])
                    self._data.pop(oldest, None)
                try:
                    size = len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))
                except (TypeError, ValueError):
                    size = MAX_CACHE_ENTRY_BYTES + 1
                if size <= MAX_CACHE_ENTRY_BYTES:
                    self._data[key] = (now + ttl, value)
            return value
        except Exception:
            if hit:
                return hit[1]
            raise

    def prune(self) -> None:
        now = time.monotonic()
        with self._lock:
            for key in [k for k, (exp, _) in self._data.items() if exp < now]:
                self._data.pop(key, None)


class RateLimiter:
    """Per-IP daily counter kept in memory only; nothing is written to disk."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._lock = threading.Lock()
        self._counts: dict[str, tuple[str, int]] = {}

    @staticmethod
    def bucket(ip: str) -> str:
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return "invalid"
        if addr.version == 6:
            return str(ipaddress.ip_network(f"{addr}/64", strict=False).network_address) + "/64"
        return str(addr)

    def check(self, ip: str) -> tuple[bool, int, int]:
        ip = self.bucket(ip)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        reset_at = int((datetime.now(timezone.utc) + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        ).timestamp())
        with self._lock:
            for k in [k for k, (d, _) in self._counts.items() if d != today]:
                self._counts.pop(k, None)
            day, count = self._counts.get(ip, (today, 0))
            if day != today:
                count = 0
            if count >= self.limit:
                return False, 0, reset_at
            if ip not in self._counts and len(self._counts) >= MAX_LIMITER_ENTRIES:
                # Fail closed rather than grow memory without bound.
                return False, 0, reset_at
            count += 1
            self._counts[ip] = (today, count)
            return True, self.limit - count, reset_at

    def prune(self) -> None:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self._lock:
            for ip in [k for k, (day, _) in self._counts.items() if day != today]:
                self._counts.pop(ip, None)


class GlobalLimiter:
    """Whole-site daily cap so distributed IPs cannot drain upstream quotas."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._lock = threading.Lock()
        self._day = ""
        self._count = 0

    def check(self) -> bool:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self._lock:
            if self._day != today:
                self._day, self._count = today, 0
            if self._count >= self.limit:
                return False
            self._count += 1
            return True


CACHE = MemoryCache()
LIMITER = RateLimiter(DAILY_LIMIT)
GLOBAL_LIMITER = GlobalLimiter(GLOBAL_DAILY_LIMIT)
MODEL_GLOBAL_LIMITER = GlobalLimiter(MODEL_GLOBAL_DAILY_LIMIT)


class _WhitelistRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect off the upstream whitelist (SSRF guard)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        parsed = urllib.parse.urlparse(newurl)
        if parsed.scheme != "https" or parsed.hostname not in ALLOWED_UPSTREAM_HOSTS:
            raise ResponseError(502, "Upstream redirect blocked")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Model POSTs must not redirect (would risk leaking Authorization)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise ResponseError(502, "Model API redirect blocked")


def http_get_json(url: str, timeout: float = UPSTREAM_TIMEOUT) -> Any:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_UPSTREAM_HOSTS:
        raise ResponseError(400, "Unsupported upstream host")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        opener = urllib.request.build_opener(_WhitelistRedirectHandler)
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(MAX_UPSTREAM_BYTES + 1)
            if len(raw) > MAX_UPSTREAM_BYTES:
                raise ResponseError(502, "Upstream response too large")
            return json.loads(raw.decode("utf-8-sig"))
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        raise ResponseError(502, f"Upstream unavailable: {type(exc).__name__}") from None
    except (ValueError, UnicodeDecodeError):
        raise ResponseError(502, "Upstream returned invalid JSON") from None


def http_post_json(url: str, payload: dict[str, Any], api_key: str = "") -> Any:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ResponseError(400, "Invalid model API URL")
    if parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1"):
        raise ResponseError(400, "Model API URL must use HTTPS")
    headers = {"User-Agent": USER_AGENT, "Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
    )
    try:
        opener = urllib.request.build_opener(_NoRedirectHandler)
        with opener.open(req, timeout=UPSTREAM_TIMEOUT) as resp:
            raw = resp.read(MAX_UPSTREAM_BYTES + 1)
            if len(raw) > MAX_UPSTREAM_BYTES:
                raise ResponseError(502, "Model response too large")
            return json.loads(raw.decode("utf-8-sig"))
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        raise ResponseError(502, f"Model API unavailable: {type(exc).__name__}") from None
    except (ValueError, UnicodeDecodeError):
        raise ResponseError(502, "Model API returned invalid JSON") from None


def call_chat_model(url: str, api_key: str, model: str, messages: list[dict[str, str]]) -> str:
    data = http_post_json(url, {"model": model, "messages": messages, "temperature": 0.7}, api_key)
    try:
        return str(data["choices"][0]["message"]["content"]).strip()
    except (KeyError, IndexError, TypeError) as exc:
        raise ResponseError(502, "Unexpected model API response") from exc


def clean_text(value: Any, field: str, max_len: int = 2000) -> str:
    if not isinstance(value, str):
        raise ResponseError(400, f"Field '{field}' must be a string")
    text = value.strip()
    if not text:
        raise ResponseError(400, f"Field '{field}' is required")
    if len(text) > max_len:
        raise ResponseError(400, f"Field '{field}' exceeds {max_len} characters")
    return text


def handle_chat(body: dict[str, Any]) -> dict[str, Any]:
    message = clean_text(body.get("message"), "message")
    raw_history = body.get("history", [])
    if not isinstance(raw_history, list):
        raise ResponseError(400, "'history' must be a list")
    history: list[dict[str, str]] = []
    for item in raw_history[-10:]:
        if isinstance(item, dict) and item.get("role") in ("user", "assistant"):
            raw = item.get("content")
            if not isinstance(raw, str) or not raw.strip():
                continue
            # Truncate long assistant replies instead of failing the next turn.
            history.append({"role": item["role"], "content": raw.strip()[:1000]})

    if not CHAT_API_URL:
        return {
            "mode": "placeholder",
            "reply": (
                f"收到：「{message[:120]}」。\n\n"
                "当前运行在占位模式：未配置模型 API。设置环境变量 "
                "ROBOT_CHAT_API_URL（OpenAI 兼容 /chat/completions）、"
                "ROBOT_CHAT_MODEL 与可选的 ROBOT_CHAT_API_KEY 后即可接入真实模型。"
            ),
            "notice": "Placeholder reply; configure ROBOT_CHAT_API_URL to enable a real model.",
        }
    messages = [{"role": "system", "content": "You are a concise, friendly public demo assistant."}]
    messages.extend(history)
    messages.append({"role": "user", "content": message})
    return {"mode": "model", "reply": call_chat_model(CHAT_API_URL, CHAT_API_KEY, CHAT_MODEL, messages),
            "model": CHAT_MODEL}


def handle_translate(body: dict[str, Any]) -> dict[str, Any]:
    text = clean_text(body.get("text"), "text")
    target = clean_text(body.get("target", "en"), "target", 16).lower()
    if target not in ("zh", "en", "ja", "ko", "fr", "de", "es"):
        raise ResponseError(400, "Unsupported target language")

    if TRANSLATE_API_URL:
        prompt = (
            f"Translate the following text into {target}. "
            "Return only the translated text without explanation:\n\n" + text
        )
        translated = call_chat_model(
            TRANSLATE_API_URL, TRANSLATE_API_KEY, TRANSLATE_MODEL,
            [{"role": "user", "content": prompt}],
        )
        return {"mode": "model", "source_text": text, "target": target,
                "translated": translated, "model": TRANSLATE_MODEL}

    example = PHRASE_BOOK.get((text.lower(), target), PHRASE_BOOK.get((text, target)))
    if example:
        return {"mode": "placeholder", "source_text": text, "target": target,
                "translated": example, "example": True,
                "notice": "Built-in phrase example; configure a model API for general translation."}
    return {"mode": "placeholder", "source_text": text, "target": target,
            "translated": text, "example": False,
            "notice": "Placeholder fallback: configure ROBOT_TRANSLATE_API_URL (or ROBOT_CHAT_API_URL) "
                      "for real translation."}


def resolve_location(params: dict[str, list[str]]) -> tuple[str, float, float]:
    lat_raw = (params.get("lat") or [""])[0].strip()
    lon_raw = (params.get("lon") or [""])[0].strip()
    if lat_raw and lon_raw:
        try:
            lat, lon = float(lat_raw), float(lon_raw)
        except ValueError:
            raise ResponseError(400, "lat/lon must be numbers") from None
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ResponseError(400, "lat/lon out of range")
        return f"{lat:.4f}, {lon:.4f}", lat, lon

    city = (params.get("city") or ["北京"])[0].strip()
    if not city or len(city) > 80:
        raise ResponseError(400, "Invalid city parameter")
    key = city.lower()
    if key in CITY_COORDS:
        name, lat, lon = CITY_COORDS[key]
        return name, lat, lon

    def geocode() -> tuple[str, float, float]:
        url = ("https://geocoding-api.open-meteo.com/v1/search?name="
               + urllib.parse.quote(city) + "&count=1&language=zh&format=json")
        data = http_get_json(url)
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list) or not results:
            raise ResponseError(404, "City not found")
        item = results[0]
        if not isinstance(item, dict):
            raise ResponseError(502, "Unexpected geocoding response")
        name = str(item.get("name", city))
        country = str(item.get("country", ""))
        if country:
            name = f"{name}, {country}"
        try:
            return name, float(item["latitude"]), float(item["longitude"])
        except (KeyError, TypeError, ValueError):
            raise ResponseError(502, "Unexpected geocoding response") from None

    return CACHE.get_or_fetch("geocode:" + key, 86400, geocode)


def handle_weather(params: dict[str, list[str]]) -> dict[str, Any]:
    name, lat, lon = resolve_location(params)

    def fetch() -> dict[str, Any]:
        url = (
            "https://api.open-meteo.com/v1/forecast"
            f"?latitude={lat}&longitude={lon}"
            "&current=temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m"
            "&daily=temperature_2m_max,temperature_2m_min"
            "&timezone=auto&forecast_days=4"
        )
        return http_get_json(url)

    data = CACHE.get_or_fetch(f"weather:{lat:.3f},{lon:.3f}", 600, fetch)
    if not isinstance(data, dict):
        raise ResponseError(502, "Unexpected weather response")
    current = data.get("current") if isinstance(data.get("current"), dict) else {}
    daily = data.get("daily") if isinstance(data.get("daily"), dict) else {}
    code = current.get("weather_code")
    if not isinstance(code, int):
        code = None
    times = daily.get("time") if isinstance(daily.get("time"), list) else []
    maxes = daily.get("temperature_2m_max") if isinstance(daily.get("temperature_2m_max"), list) else []
    mins = daily.get("temperature_2m_min") if isinstance(daily.get("temperature_2m_min"), list) else []
    days = []
    for i, date in enumerate(times):
        days.append({
            "date": date,
            "max": maxes[i] if i < len(maxes) else None,
            "min": mins[i] if i < len(mins) else None,
        })
    return {
        "location": {"name": name, "latitude": lat, "longitude": lon,
                     "timezone": data.get("timezone", "auto")},
        "current": {
            "time": current.get("time"),
            "temperature": current.get("temperature_2m"),
            "apparent_temperature": current.get("apparent_temperature"),
            "humidity": current.get("relative_humidity_2m"),
            "wind_speed": current.get("wind_speed_10m"),
            "weather_code": code,
            "description": WMO_CODES.get(code, "未知天气"),
        },
        "daily": days,
        "units": {"temperature": "°C", "wind_speed": "km/h", "humidity": "%"},
        "source": "Open-Meteo",
        "source_url": "https://open-meteo.com/",
    }


def fallback_cn_holidays(year: int) -> list[dict[str, Any]]:
    """Minimal fixed-date Gregorian holidays used only if timor.tech is unreachable."""
    fixed = [("01-01", "元旦"), ("05-01", "劳动节"),
             ("10-01", "国庆节"), ("10-02", "国庆节"), ("10-03", "国庆节")]
    return [{"date": f"{year}-{md}", "name": name, "type": "holiday", "wage": 3} for md, name in fixed]


def handle_holidays(params: dict[str, list[str]]) -> dict[str, Any]:
    current_year = datetime.now(timezone.utc).year
    year_raw = (params.get("year") or [str(current_year)])[0].strip()
    try:
        year = int(year_raw)
    except ValueError:
        raise ResponseError(400, "year must be an integer") from None
    if not (2020 <= year <= current_year + 2):
        raise ResponseError(400, f"year must be between 2020 and {current_year + 2}")
    region = (params.get("region") or ["cn"])[0].strip().lower()
    if region not in ("cn", "hk"):
        raise ResponseError(400, "region must be 'cn' or 'hk'")

    if region == "cn":
        url = f"https://timor.tech/api/holiday/year/{year}/?type=Y&week=Y"

        def fetch_cn() -> dict[str, Any]:
            data = http_get_json(url)
            if not isinstance(data, dict) or data.get("code") != 0:
                raise ResponseError(502, "Upstream holiday data returned an error")
            return data

        fallback = False
        try:
            result = CACHE.get_or_fetch(f"holiday:cn:{year}", 43200, fetch_cn)
            holiday_map = result.get("holiday") if isinstance(result, dict) else None
            if not isinstance(holiday_map, dict):
                raise ResponseError(502, "Unexpected holiday response")
            items = []
            for key, value in sorted(holiday_map.items()):
                if not isinstance(value, dict):
                    continue
                is_holiday = bool(value.get("holiday"))
                name = str(value.get("name", ""))
                if name in ("周六", "周日") and value.get("wage") != 3:
                    kind = "weekend"
                elif is_holiday:
                    kind = "holiday"
                else:
                    kind = "workday"
                items.append({
                    "date": str(value.get("date") or f"{year}-{key}"),
                    "name": name,
                    "type": kind,
                    "wage": value.get("wage"),
                })
        except ResponseError:
            items = fallback_cn_holidays(year)
            fallback = True
        return {
            "region": "cn",
            "label": "中国大陆法定节假日",
            "year": year,
            "holidays": items,
            "source": "timor.tech (partial offline fallback)" if fallback else "timor.tech",
            "source_url": "https://timor.tech/api/holiday",
            "fallback": fallback,
            "notice": ("timor.tech 暂不可达，仅显示固定公历节日，调休与农历假期请以官方通知为准。"
                       if fallback else None),
        }

    url = "https://www.1823.gov.hk/common/ical/sc.json"

    def fetch_hk() -> list[dict[str, Any]]:
        data = http_get_json(url)
        calendars = data.get("vcalendar") if isinstance(data, dict) else None
        if not isinstance(calendars, list) or not calendars:
            raise ResponseError(502, "Unexpected 1823 holiday data")
        events = calendars[0].get("vevent", []) if isinstance(calendars[0], dict) else []
        if not isinstance(events, list):
            raise ResponseError(502, "Unexpected 1823 holiday data")
        items = []
        for event in events:
            if not isinstance(event, dict):
                continue
            dtstart = event.get("dtstart")
            raw_date = dtstart[0] if isinstance(dtstart, list) and dtstart else None
            if not isinstance(raw_date, str) or len(raw_date) < 8:
                continue
            iso = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
            if iso.startswith(f"{year}-"):
                items.append({"date": iso, "name": str(event.get("summary", "")),
                              "type": "holiday", "wage": None})
        return sorted(items, key=lambda x: x["date"])

    items = CACHE.get_or_fetch(f"holiday:hk:{year}", 86400, lambda: fetch_hk())
    return {
        "region": "hk",
        "label": "中国香港公众假期",
        "year": year,
        "holidays": items,
        "source": "1823 / data.gov.hk",
        "source_url": "https://data.gov.hk/sc-data/dataset/hk-effo-statistic-cal",
        "fallback": False,
        "notice": "1823 目前公开 2025–2027 年数据。" if year not in (2025, 2026, 2027) else None,
    }


SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'self'"
    ),
}


class DemoHandler(BaseHTTPRequestHandler):
    server_version = "PublicRobotDemo/1.0"
    protocol_version = "HTTP/1.1"
    timeout = 15  # drop slow/stalled connections (Slowloris)

    def log_message(self, format: str, *args: Any) -> None:
        # Deliberately omit client IP and request payload: no personal data logging.
        print(f"[demo] {self.command} {self.path.split('?', 1)[0]} -> {args[1] if len(args) > 1 else ''}")

    def send_json(self, status: int, payload: dict[str, Any], extra: dict[str, str] | None = None) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        for key, value in SECURITY_HEADERS.items():
            self.send_header(key, value)
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(raw)

    def send_file(self, relative: str) -> None:
        if not relative or relative.endswith("/"):
            relative += "index.html"
        target = (STATIC_DIR / relative).resolve()
        if not target.is_relative_to(STATIC_DIR.resolve()) or not target.is_file():
            raise ResponseError(404, "Not found")
        mime, _ = mimetypes.guess_type(str(target))
        raw = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        for key, value in SECURITY_HEADERS.items():
            self.send_header(key, value)
        if target.suffix == ".html":
            self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(raw)

    def client_ip(self) -> str:
        if TRUST_PROXY:
            # Only enable behind a trusted proxy that appends to X-Forwarded-For.
            # The rightmost entry is the one that proxy appended; earlier entries
            # are client-supplied and spoofable, so never trust the first value.
            forwarded = self.headers.get("X-Forwarded-For", "")
            candidate = forwarded.rsplit(",", 1)[-1].strip()[:64] if forwarded else ""
            try:
                return str(ipaddress.ip_address(candidate))
            except ValueError:
                pass
        return self.client_address[0]

    def read_json_body(self) -> dict[str, Any]:
        ctype = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            raise ResponseError(415, "Content-Type must be application/json")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ResponseError(400, "Invalid Content-Length") from None
        if length < 0 or length > MAX_BODY_BYTES:
            raise ResponseError(413, "Request body too large")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ResponseError(400, "Invalid JSON body") from None
        if not isinstance(body, dict):
            raise ResponseError(400, "JSON body must be an object")
        return body

    def dispatch(self, method: str) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        params = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
        if not path.startswith("/api/"):
            if method != "GET":
                raise ResponseError(405, "Method not allowed")
            self.send_file(urllib.parse.unquote(path.lstrip("/")))
            return

        if path == "/api/health" and method == "GET":
            self.send_json(200, {
                "status": "ok",
                "chat_mode": "model" if CHAT_API_URL else "placeholder",
                "chat_model": CHAT_MODEL if CHAT_API_URL else None,
                "translate_mode": "model" if TRANSLATE_API_URL else "placeholder",
                "rate_limit_per_day": DAILY_LIMIT,
            })
            return
        allowed, remaining, reset_at = LIMITER.check(self.client_ip())
        headers = {
            "X-RateLimit-Limit": str(DAILY_LIMIT),
            "X-RateLimit-Remaining": str(remaining),
            "X-RateLimit-Reset": str(reset_at),
        }
        if not allowed:
            self.send_json(429, {"error": "Daily request limit reached", "reset_at": reset_at}, headers)
            return
        if not GLOBAL_LIMITER.check():
            self.send_json(429, {"error": "Site daily request limit reached", "reset_at": reset_at}, headers)
            return

        if path in ("/api/chat", "/api/translate") and method == "POST" and not MODEL_GLOBAL_LIMITER.check():
            self.send_json(429, {"error": "Site daily model limit reached", "reset_at": reset_at}, headers)
            return
        if path == "/api/chat" and method == "POST":
            self.send_json(200, handle_chat(self.read_json_body()), headers)
            return
        if path == "/api/translate" and method == "POST":
            self.send_json(200, handle_translate(self.read_json_body()), headers)
            return
        if path == "/api/weather" and method == "GET":
            self.send_json(200, handle_weather(params), headers)
            return
        if path == "/api/holidays" and method == "GET":
            self.send_json(200, handle_holidays(params), headers)
            return
        raise ResponseError(404, "API endpoint not found")

    def do_GET(self) -> None:
        self.safe_dispatch("GET")

    def do_POST(self) -> None:
        self.safe_dispatch("POST")

    def safe_dispatch(self, method: str) -> None:
        try:
            self.dispatch(method)
        except ResponseError as exc:
            self.send_json(exc.status, {"error": exc.message, **exc.extra})
        except Exception:
            self.send_json(500, {"error": "Internal server error"})


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._slots = threading.BoundedSemaphore(MAX_CONCURRENT_REQUESTS)
        super().__init__(*args, **kwargs)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                )
            except OSError:
                pass
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def main() -> None:
    server = BoundedThreadingHTTPServer((HOST, PORT), DemoHandler)
    print(f"Public Robot Demo running at http://{HOST}:{PORT}  (Ctrl+C to stop)")
    print(f"Rate limit: {DAILY_LIMIT} API requests / IP / day (UTC); data kept in memory only")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
