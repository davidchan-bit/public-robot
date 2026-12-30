#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
金融駕駛艙 V1.0 — M3 數據抓取腳本（免費數據源真實接入）

規格依據：m2-data-plan-v3.md（來源表 / 數據字典 / 異常規則 / GPT 裁決 A–H）
輸出 schema 跟 panel-data-v3.json 相同鍵，另加 "status" 字段；
數據項缺失時值設 null 並加 "missing": true，唔用舊值冒充新值。

用法：
  python3 fetch_panel_data.py
  python3 fetch_panel_data.py --simulate-fail yahoo   # 異常測試：模擬某源失敗
  python3 fetch_panel_data.py --out /tmp/x.json --state /tmp/s.json

只用 Python stdlib（urllib），唔裝新包。每源獨立 try/except，唔會全軍覆沒。
"""

import argparse
import csv
import html as html_mod
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_OUT = BASE_DIR / "panel-data-live.json"
DEFAULT_STATE = BASE_DIR / "fetch-state.json"
V3_PATH = BASE_DIR / "panel-data-v3.json"

HKT = ZoneInfo("Asia/Hong_Kong")
UTC = timezone.utc

UA = "Mozilla/5.0"  # Oracle 出口實測：完整 Chrome UA 觸發 Yahoo 429，簡 UA 正常
BROWSER_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.google.com/",
}

SOURCES = ["tradingview", "yahoo", "fred", "treasury", "stage2stocks", "gateio",
           "coingecko", "alternative_me", "farside", "ndx_constituents",
           "news_rss", "jin10_news"]

SIMULATE_FAIL = None  # 由 --simulate-fail 設定
TEST_MODE = False  # 測試注入模式（--simulate-fail 或 PANEL_TEST_MODE=1）；
# 測試模式下切換日誌寫 source-switch-log.test.jsonl、狀態寫 fetch-state.test.json，
# 絕不污染正式日誌/狀態（M5 裁決 B 修正，2026-12-19）


def switch_log_path():
    return BASE_DIR / ("source-switch-log.test.jsonl" if TEST_MODE
                       else "source-switch-log.jsonl")


# ---------------------------------------------------------------------------
# 基本工具
# ---------------------------------------------------------------------------

def now_hkt():
    return datetime.now(HKT)


def now_utc():
    return datetime.now(UTC)


def fmt_hkt(dt):
    return dt.strftime("%Y-%m-%d %H:%M HKT")


def fmt_pct(x):
    """+1.92% / -0.56% / 暫無數據"""
    if x is None:
        return "暫無數據"
    return f"{x:+.2f}%"


def r2(x):
    return None if x is None else round(float(x), 2)


def r1(x):
    return None if x is None else round(float(x), 1)


def fetch_text(url, source, timeout=20, headers=None):
    """抓取文字；--simulate-fail 指定嘅源直接拋錯（異常測試）。"""
    if SIMULATE_FAIL and source == SIMULATE_FAIL:
        raise RuntimeError(f"simulated failure (--simulate-fail {source})")
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        charset = resp.headers.get_content_charset() or "utf-8"
        return raw.decode(charset, "replace")


def fetch_json(url, source, timeout=20, headers=None):
    return json.loads(fetch_text(url, source, timeout=timeout, headers=headers))


def strip_tags(html_text):
    txt = re.sub(r"<script[^>]*>.*?</script>", " ", html_text, flags=re.S | re.I)
    txt = re.sub(r"<style[^>]*>.*?</style>", " ", txt, flags=re.S | re.I)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = html_mod.unescape(txt)
    return re.sub(r"\s+", " ", txt)


# 美國聯邦假日（FRED 不發布、美股休市）；stale_workdays 以實際工作日曆計（M4 補齊）
US_FEDERAL_HOLIDAYS = {
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 5, 25),
    date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7), date(2026, 10, 12),
    date(2026, 11, 11), date(2026, 11, 26), date(2026, 12, 25),
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 5, 31),
    date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6), date(2027, 10, 11),
    date(2027, 11, 11), date(2027, 11, 25), date(2027, 12, 24),
}


def workdays_between(data_date, fetched_date):
    """stale_workdays：data_date 之後至 fetched_date（含）之間嘅工作日數，
    以實際工作日曆計（週一至週五，扣除美國聯邦假日）。
    例：數據 12-17（四）、抓取 12-19（六）→ 1（12-18 五）。"""
    if data_date is None or fetched_date is None:
        return None
    n = 0
    d = data_date + timedelta(days=1)
    while d <= fetched_date:
        if d.weekday() < 5 and d not in US_FEDERAL_HOLIDAYS:
            n += 1
        d += timedelta(days=1)
    return n


# ---------------------------------------------------------------------------
# 狀態追蹤（status + fetch-state.json 持久化）
# ---------------------------------------------------------------------------

class StatusTracker:
    def __init__(self, state_path):
        self.state_path = Path(state_path)
        self.state = {}
        if self.state_path.exists():
            try:
                self.state = json.loads(self.state_path.read_text(encoding="utf-8"))
            except Exception:
                self.state = {}
        self.status = {}

    def record(self, source, ok, error=None, detail=None, data_date=None):
        fetched_at = now_hkt().isoformat(timespec="seconds")
        entry = self.state.get(source, {})
        if ok:
            entry["last_success_at"] = fetched_at
            if data_date:
                entry["last_data_date"] = str(data_date)
            self.state[source] = entry
        rec = {
            "ok": bool(ok),
            "fetched_at": fetched_at,
            "error": error,
            "last_success_at": entry.get("last_success_at"),
        }
        if detail:
            rec["detail"] = detail
        self.status[source] = rec
        return rec

    def save(self):
        self.state_path.write_text(
            json.dumps(self.state, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------------------------------------------------------------------------
# Yahoo 日線
# ---------------------------------------------------------------------------

_yahoo_cache = {}


def _parse_yahoo_chart(symbol, res):
    meta = res.get("meta") or {}
    tz_name = meta.get("exchangeTimezoneName") or "America/New_York"
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo("America/New_York")
    timestamps = res.get("timestamp") or []
    quote = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    closes = quote.get("close") or []
    volumes = quote.get("volume") or []
    bars = []
    for i, ts in enumerate(timestamps):
        c = closes[i] if i < len(closes) else None
        if c is None:
            continue
        d = datetime.fromtimestamp(ts, tz).date()
        v = volumes[i] if i < len(volumes) else None
        bars.append({"date": d, "close": float(c),
                     "volume": (int(v) if v is not None else None)})
    if len(bars) < 2:
        raise RuntimeError(f"Yahoo {symbol} 收市序列不足 2 根（{len(bars)}）")
    # 美股/指數：若最後一根係「今日」且未收市（16:05 ET 前），視為未完成 bar，剔除
    inst = (meta.get("instrumentType") or "").upper()
    if inst in ("EQUITY", "INDEX", "ETF"):
        now_ex = datetime.now(tz)
        if bars[-1]["date"] == now_ex.date() and (now_ex.hour, now_ex.minute) < (16, 5):
            if len(bars) >= 3:
                bars = bars[:-1]
    last, prev = bars[-1], bars[-2]
    pct = (last["close"] / prev["close"] - 1) * 100 if prev["close"] else None
    week = None
    if len(bars) >= 6 and bars[-6]["close"]:
        week = (last["close"] / bars[-6]["close"] - 1) * 100
    # 成交量：bar volume 喺 Yahoo feed 有時係取整值；meta.regularMarketVolume
    # 係該交易日常規時段精確成交股數（與 closelook 等公開日線逐股吻合）。
    # meta 交易日 == 最後一根 bar 日期時優先用 meta 值。
    volume, volume_kind = last["volume"], "bar"
    meta_vol = meta.get("regularMarketVolume")
    meta_ts = meta.get("regularMarketTime")
    if meta_vol and meta_ts:
        meta_date = datetime.fromtimestamp(meta_ts, tz).date()
        if meta_date == last["date"]:
            volume, volume_kind = int(meta_vol), "meta"
    out = {
        "symbol": symbol,
        "close": last["close"],
        "prev_close": prev["close"],
        "prev_date": prev["date"].isoformat(),
        "data_date": last["date"].isoformat(),
        "pct": pct,
        "week": week,
        "volume": volume,
        "volume_kind": volume_kind,
        "n_bars": len(bars),
    }
    return out


def yahoo_daily(symbol, timeout=20):
    """Yahoo chart API 日線。回傳 dict：
    {symbol, close, prev_close, prev_date, data_date, pct, week, volume}
    pct_1d 由收市序列計（close/前一交易日close-1），week 由 5 交易日前計。
    失敗拋錯，由呼叫方處理。結果有 cache，同一 symbol 唔重複抓。"""
    if symbol in _yahoo_cache:
        cached = _yahoo_cache[symbol]
        if isinstance(cached, Exception):
            raise cached
        return cached
    try:
        data = None
        last_err = None
        for host in ("query1", "query2", "query1"):
            url = (f"https://{host}.finance.yahoo.com/v8/finance/chart/"
                   + urllib.parse.quote(symbol, safe="")
                   + "?range=10d&interval=1d")
            try:
                data = fetch_json(url, "yahoo", timeout=timeout)
                break
            except Exception as e:
                last_err = e
                if "429" in str(e):
                    time.sleep(3)  # Oracle 出口限流較嚴，退避後換 host 重試
                    continue
                raise
        if data is None:
            raise last_err
        result = (data.get("chart") or {}).get("result")
        if not result:
            err = (data.get("chart") or {}).get("error")
            raise RuntimeError(f"Yahoo {symbol} 無結果: {err}")
        out = _parse_yahoo_chart(symbol, result[0])
        _yahoo_cache[symbol] = out
        return out
    except Exception as e:
        _yahoo_cache[symbol] = e
        raise
    finally:
        time.sleep(float(os.environ.get("FINANCE_YAHOO_DELAY", "0.05")))  # 禮貌限速；Oracle 出口設 0.6



def yahoo_spark_prefetch(symbols):
    """Yahoo spark 批量端點預抓（Oracle 出口逐隻 chart 易 429；批量 20 隻/請求）。
    成功填 _yahoo_cache；失敗 symbol 留俾逐隻路徑。回傳成功數。"""
    todo = [s for s in sorted(symbols) if s not in _yahoo_cache]
    done = 0
    for i in range(0, len(todo), 20):
        chunk = todo[i:i + 20]
        q = ",".join(urllib.parse.quote(x, safe="") for x in chunk)
        data = None
        for host in ("query1", "query2"):
            try:
                data = fetch_json(
                    f"https://{host}.finance.yahoo.com/v7/finance/spark"
                    f"?symbols={q}&range=10d&interval=1d", "yahoo", timeout=30)
                break
            except Exception:
                time.sleep(2)
        if not data:
            continue
        for item in (data.get("spark") or {}).get("result") or []:
            sym = item.get("symbol")
            resp = item.get("response") or []
            if not sym or not resp:
                continue
            try:
                _yahoo_cache[sym] = _parse_yahoo_chart(sym, resp[0])
                done += 1
            except Exception:
                pass
        time.sleep(float(os.environ.get("FINANCE_YAHOO_DELAY", "0.05")))
    return done


def yahoo_try(symbol, failed):
    """抓 Yahoo，失敗記入 failed 清單並回傳 None（唔中斷其他 symbol）。"""
    try:
        return yahoo_daily(symbol)
    except Exception as e:
        failed.append(f"{symbol}: {type(e).__name__} {e}")
        return None


# ---------------------------------------------------------------------------
# TradingView Scanner（主源，2026-12-24 David 批准轉換；非官方免 key 接口）
# 股票/指數/商品 close/change/volume/market_cap 以 TV 為主；Yahoo 作備源，
# 並補 TV 冇嘅交易日期、5 交易日周漲幅、prev_close。TV 失敗逐 symbol
# 自動跌返 Yahoo，唔會全頁冇數據。加密滾動24h/ETF流/廣度/新聞 TV 冇同
# 口徑，保留 Gate/Farside-TFTC/Stage2Stocks/金十原源。
# ---------------------------------------------------------------------------

TV_MAP = {
    "^IXIC": ["NASDAQ:IXIC"], "^NDX": ["NASDAQ:NDX"],
    "^SOX": ["NASDAQ:SOX"], "^GSPC": ["SP:SPX"], "^VIX": ["TVC:VIX"],
    "DX-Y.NYB": ["TVC:DXY"], "^TNX": ["TVC:US10Y"],
    "^FVX": ["TVC:US05Y"], "^DJI": ["DJ:DJI"], "^RUT": ["TVC:RUT"],
    "^GDAXI": ["XETR:DAX"], "^FTSE": ["TVC:UKX"],
    "^STOXX50E": ["STOXX:SX5E"], "^N225": ["TVC:NI225"],
    "^HSI": ["HSI:HSI"], "000001.SS": ["SSE:000001"],
    "^KS11": ["KRX:KOSPI"], "^NSEI": ["NSE:NIFTY"],
    "^GSPTSE": ["TSX:TSX"], "UKRN.DE": ["XETR:UKRN"],
    "CL=F": ["NYMEX:CL1!"], "BZ=F": ["ICEEUR:BRN1!"],
    "NG=F": ["NYMEX:NG1!"], "GC=F": ["COMEX:GC1!"],
    "SI=F": ["COMEX:SI1!"], "HG=F": ["COMEX:HG1!"],
    "ZC=F": ["CBOT:ZC1!"], "ZW=F": ["CBOT:ZW1!"],
    "ZS=F": ["CBOT:ZS1!"],
    # ^AXJO 澳洲 TV scanner 無對應 ticker，保留 Yahoo
}
TV_COLS = ["close", "change", "Perf.W", "volume", "market_cap_basic"]
TV_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) "
                   "AppleWebKit/537.36 Chrome/120 Safari/537.36"),
    "Origin": "https://www.tradingview.com",
    "Referer": "https://www.tradingview.com/",
    "Content-Type": "application/json",
}
_tv_cache = {}


def _tv_tickers(symbol):
    if symbol in TV_MAP:
        return TV_MAP[symbol]
    if symbol.startswith("^") or "=" in symbol or "." in symbol:
        return []
    return ["NASDAQ:" + symbol, "NYSE:" + symbol, "AMEX:" + symbol]


def tv_prefetch(symbols):
    """TV global scanner 批量預抓。回傳 (成功 symbol 數, 錯誤字串或 None)。"""
    if SIMULATE_FAIL == "tradingview":
        return 0, "simulated failure (--simulate-fail tradingview)"
    rev = {}
    for sym in sorted(symbols):
        for t in _tv_tickers(sym):
            rev.setdefault(t, sym)
    tickers = sorted(rev)
    errors = []
    for i in range(0, len(tickers), 150):
        chunk = tickers[i:i + 150]
        payload = {"symbols": {"tickers": chunk, "query": {"types": []}},
                   "columns": TV_COLS}
        try:
            req = urllib.request.Request(
                "https://scanner.tradingview.com/global/scan",
                data=json.dumps(payload).encode("utf-8"),
                headers=TV_HEADERS)
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as e:
            errors.append(f"{type(e).__name__} {e}")
            continue
        for row in data.get("data") or []:
            sym = rev.get(row.get("s"))
            vals = row.get("d") or []
            if not sym or sym in _tv_cache or len(vals) < 2:
                continue
            close, change = vals[0], vals[1]
            if close is None or change is None:
                continue
            _tv_cache[sym] = {
                "symbol": sym, "tv_ticker": row.get("s"),
                "close": float(close), "pct": float(change),
                "perf_w": (float(vals[2]) if len(vals) > 2
                           and vals[2] is not None else None),
                "volume": (int(vals[3]) if len(vals) > 3
                           and vals[3] is not None else None),
                "mcap": (float(vals[4]) if len(vals) > 4
                         and vals[4] is not None else None),
            }
    return len(_tv_cache), ("; ".join(errors) if errors else None)


def _last_us_trading_day():
    """TV 冇交易日期；Yahoo 都失敗時以美東收市時鐘推最近交易日。"""
    et = ZoneInfo("America/New_York")
    now = datetime.now(et)
    d = now.date()
    if (now.hour, now.minute) < (16, 5):
        d -= timedelta(days=1)
    while d.weekday() >= 5 or d in US_FEDERAL_HOLIDAYS:
        d -= timedelta(days=1)
    return d.isoformat()


def merge_tv_yahoo(symbol, yahoo):
    """TV 主源 + Yahoo 備源/補充。兩者皆無回 None。"""
    tv = _tv_cache.get(symbol)
    if tv is None:
        if yahoo is None:
            return None
        out = dict(yahoo)
        out["src_label"] = "Yahoo日線（TradingView備源切換）"
        out["source_primary"] = "yahoo"
        return out
    pct = tv["pct"]
    prev = tv["close"] / (1 + pct / 100.0) if pct != -100 else None
    out = {
        "symbol": symbol, "close": tv["close"], "pct": pct,
        "prev_close": prev,
        "prev_date": (yahoo or {}).get("prev_date"),
        "data_date": (yahoo or {}).get("data_date") or _last_us_trading_day(),
        # 周漲幅口徑：優先 Yahoo 5 交易日；Yahoo 失敗先用 TV Perf.W
        # （TV 週口徑，標籤註明，唔冒充 5 交易日）
        "week": ((yahoo or {}).get("week")
                 if (yahoo or {}).get("week") is not None
                 else tv.get("perf_w")),
        "volume": (tv["volume"] if tv["volume"] is not None
                   else (yahoo or {}).get("volume")),
        "volume_kind": ("tradingview" if tv["volume"] is not None
                        else (yahoo or {}).get("volume_kind")),
        "mcap": tv.get("mcap"),
        "tv_ticker": tv["tv_ticker"],
        "source_primary": "tradingview",
        "src_label": ("TradingView Scanner（非官方接口，主源）"
                      if yahoo is not None else
                      "TradingView Scanner（非官方接口，主源；Yahoo備源失敗）"),
    }
    return out


def yield_pct(y):
    """Yahoo ^TNX/^FVX 實盤以「息率×10」報價（49.79 = 4.979%）；
    本環境 feed 直接俾百分数值（4.979）。>20 視為 ×10 口徑，先除 10 轉百分数值。"""
    if y is None:
        return None
    return y / 10.0 if y > 20 else y


def fetch_yahoo_mcaps(symbols):
    """Yahoo quoteSummary price.marketCap（需 cookie+crumb）。
    回傳 {symbol: market_cap_usd}；失敗拋錯，上層退回 v3 靜態市值並標示。"""
    import http.cookiejar
    if SIMULATE_FAIL == "yahoo":
        raise RuntimeError("simulated failure (--simulate-fail yahoo)")
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))

    def _get(url, timeout=20):
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with opener.open(req, timeout=timeout) as r:
            return r.read().decode("utf-8", "replace")

    try:
        _get("https://fc.yahoo.com")
    except urllib.error.HTTPError:
        pass  # fc.yahoo.com 回 404 但會 set cookie，屬正常
    crumb = _get("https://query1.finance.yahoo.com/v1/test/getcrumb").strip()
    if not crumb:
        raise RuntimeError("Yahoo crumb 取得失敗")
    out = {}
    for sym in symbols:
        url = (f"https://query1.finance.yahoo.com/v10/finance/quoteSummary/"
               f"{urllib.parse.quote(sym, safe='')}?modules=price&crumb={crumb}")
        d = json.loads(_get(url))
        result = (d.get("quoteSummary") or {}).get("result") or []
        if not result:
            continue
        mc = ((result[0].get("price") or {}).get("marketCap") or {}).get("raw")
        if mc:
            out[sym] = float(mc)
        time.sleep(0.05)
    if not out:
        raise RuntimeError("Yahoo quoteSummary 市值全部缺失")
    return out


# ---------------------------------------------------------------------------
# FRED DGS2 + 財政部 par 後備（方案 §4 切換規則）
# ---------------------------------------------------------------------------

def fetch_h15_2y():
    """聯儲局 H.15 原始發布頁（FRED DGS2 上游來源，同一序列）。
    fred.stlouisfed.org 出口受阻時嘅真實替代路徑。回傳 [(date, value_percent), ...]。"""
    url = "https://www.federalreserve.gov/releases/h15/"
    text = fetch_text(url, "fred", timeout=25)
    cols = {}
    for m in re.finditer(r'id="col(\d)" class="colhead">(\d{4})<br>([A-Za-z]{3})<br>(\d{1,2})', text):
        cols[m.group(1)] = datetime.strptime(
            f"{m.group(2)} {m.group(3)} {m.group(4)}", "%Y %b %d").date()
    if len(cols) < 2:
        raise RuntimeError("H.15 表頭日期解析失敗")
    # Treasury constant maturities 區段嘅 2-year 行
    sec = text.find("Treasury constant maturities")
    if sec < 0:
        raise RuntimeError("H.15 未見 constant maturities 區段")
    m = re.search(r'>2-year</th>(.*?)</tr>', text[sec:], re.S)
    if not m:
        raise RuntimeError("H.15 未見 2-year 行")
    rows = []
    for cm in re.finditer(r'headers="[^"]*col(\d)"[^>]*>&nbsp;([0-9.]+)&nbsp;', m.group(1)):
        d = cols.get(cm.group(1))
        if d is not None:
            rows.append((d, float(cm.group(2))))
    if len(rows) < 2:
        raise RuntimeError(f"H.15 2Y 有效數據不足（{len(rows)} 行）")
    rows.sort(key=lambda x: x[0])
    return rows


def fetch_fred_dgs2():
    """FRED DGS2。主路徑 fredgraph.csv（免 key，試兩次）；
    fred.stlouisfed.org 出口受阻時改經聯儲局 H.15 原始發布路徑（同一序列）。
    回傳 (rows, path_label)。"""
    url = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS2"
    last_err = None
    for attempt in (1, 2):
        try:
            text = fetch_text(url, "fred", timeout=15)
            rows = []
            reader = csv.reader(io.StringIO(text))
            header = next(reader, None)
            if not header or len(header) < 2:
                raise RuntimeError("FRED CSV 表頭異常")
            for row in reader:
                if len(row) < 2:
                    continue
                d_str, v_str = row[0].strip(), row[1].strip()
                if not d_str or v_str in (".", ""):
                    continue
                try:
                    d = date.fromisoformat(d_str)
                    v = float(v_str)
                except ValueError:
                    continue
                rows.append((d, v))
            if len(rows) < 2:
                raise RuntimeError(f"FRED DGS2 有效數據不足（{len(rows)} 行）")
            rows.sort(key=lambda x: x[0])
            return rows, "fredgraph"
        except Exception as e:
            last_err = e
    # fredgraph 出口受阻：改經 H.15 原始發布路徑（同一 DGS2 序列）
    try:
        return fetch_h15_2y(), "h15"
    except Exception as e2:
        raise RuntimeError(
            f"FRED DGS2 抓取失敗: fredgraph {type(last_err).__name__} {last_err}; "
            f"H.15 {type(e2).__name__} {e2}")


def fetch_treasury_2y():
    """美國財政部 daily par yield XML 後備。回傳 [(date, BC_2YEAR), ...]。"""
    url = "https://home.treasury.gov/sites/default/files/interest-rates/yield.xml"
    text = fetch_text(url, "treasury", timeout=20)
    rows = []
    # XML 結構：G_NEW_DATE 內 BID_CURVE_DATE（01-DEC-26）+ G_BC_CAT/BC_2YEAR
    for m in re.finditer(r"<G_NEW_DATE>(.*?)</G_NEW_DATE>", text, re.S):
        block = m.group(1)
        dm = re.search(r"<BID_CURVE_DATE>([^<]+)</BID_CURVE_DATE>", block)
        vm = re.search(r"<BC_2YEAR>([^<]*)</BC_2YEAR>", block)
        if not dm or not vm or not vm.group(1).strip():
            continue
        try:
            d = datetime.strptime(dm.group(1).strip(), "%d-%b-%y").date()
            v = float(vm.group(1).strip())
        except ValueError:
            continue
        rows.append((d, v))
    if len(rows) < 2:
        raise RuntimeError(f"財政部 par XML 有效數據不足（{len(rows)} 行）")
    rows.sort(key=lambda x: x[0])
    return rows


def build_us2y(tracker):
    """2 年美債息：FRED 主源；失敗（連續兩次）或滯後逾 3 個工作日 → 財政部 par，標來源切換。"""
    fetched_d = now_hkt().date()
    fred_rows, fred_err, fred_path = None, None, None
    try:
        fred_rows, fred_path = fetch_fred_dgs2()
        tracker.record("fred", True, data_date=fred_rows[-1][0],
                       detail=f"路徑 {fred_path}")
    except Exception as e:
        fred_err = str(e)
        tracker.record("fred", False, error=fred_err)

    use_treasury, switch_reason = False, None
    if fred_rows is None:
        use_treasury, switch_reason = True, f"FRED 抓取失敗：{fred_err}"
    else:
        stale = workdays_between(fred_rows[-1][0], fetched_d)
        if stale is not None and stale > 3:
            use_treasury = True
            switch_reason = f"FRED 數據滯後 {stale} 個工作日（>3）"

    rows, src_name = None, None
    if use_treasury:
        try:
            rows = fetch_treasury_2y()
            src_name = "treasury"
            tracker.record("treasury", True, detail=f"後備啟用：{switch_reason}",
                           data_date=rows[-1][0])
        except Exception as e:
            tracker.record("treasury", False, error=f"{type(e).__name__} {e}")
            if fred_rows is not None:
                rows, src_name = fred_rows, "fred"  # 後備亦失敗，退回 FRED 舊數據並標滯後
    else:
        rows, src_name = fred_rows, "fred"
        tracker.record("treasury", True, detail="後備未啟用（FRED 正常）")

    item = {"code": "US2Y", "name": "2年美債息"}
    if rows is None:
        item.update({"close": None, "bp": None, "missing": True,
                     "src": "FRED DGS2 及財政部 par 均抓取失敗，暫無數據"})
        return item
    (d_last, v_last), (d_prev, v_prev) = rows[-1], rows[-2]
    bp = (v_last - v_prev) * 100  # 百分数值口徑：(4.81-4.71)*100 = +10bp
    stale = workdays_between(d_last, fetched_d)
    fetched_str = fetched_d.isoformat()
    if src_name == "treasury":
        src = (f"來源已切換：美國財政部 par；切換原因：{switch_reason}；"
               f"數據日期 {d_last.isoformat()}，抓取 {fetched_str}，滯後 {stale} 個工作日")
        bp_note = (f"change_bp=({v_last:g}−{v_prev:g})×100={bp:+.1f}bp"
                   f"（財政部 par 2Y，百分数值儲存；切換日保留來源註釋，兩來源方法口徑可能不同）")
    else:
        path_note = ("經聯儲局 H.15 原始發布路徑取得（fred.stlouisfed.org 出口受阻，同一序列）；"
                     if fred_path == "h15" else "")
        src = (f"FRED DGS2（{path_note}數據日期 {d_last.isoformat()}，抓取 {fetched_str}，"
               f"滯後 {stale} 個工作日）")
        bp_note = f"change_bp=({v_last:g}−{v_prev:g})×100={bp:+.1f}bp（FRED DGS2，百分数值儲存）"
    item.update({
        "close": r2(v_last), "prev_close": r2(v_prev),
        "prev_date": d_prev.isoformat(), "bp": r1(bp), "bp_note": bp_note,
        "src": src, "data_date": d_last.isoformat(), "fetched": fetched_str,
        "lag_workdays": stale, "stale_workdays": stale,
    })
    if src_name == "treasury":
        item["source_switched"] = True
        item["switch_reason"] = switch_reason
    # 切換日誌：來源與上次運行不同時寫入切換日誌（M4 補齊）；
    # 正式運行寫 source-switch-log.jsonl，測試注入寫 source-switch-log.test.jsonl
    # 並標 env=test-injection，兩者嚴格分離（M5 裁決 B 修正）
    prev_src = tracker.state.get("us2y_src")
    if prev_src is not None and prev_src != src_name:
        log_path = switch_log_path()
        entry = {"at": now_hkt().isoformat(timespec="seconds"), "item": "US2Y",
                 "from": prev_src, "to": src_name,
                 "reason": switch_reason or "主源恢復，自動切回",
                 "data_date": d_last.isoformat(),
                 "env": "test-injection" if TEST_MODE else "production"}
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        item["switch_logged"] = entry
    tracker.state["us2y_src"] = src_name
    return item


# ---------------------------------------------------------------------------
# Stage2Stocks 市場廣度（逐字段見方案 §1.1）
# ---------------------------------------------------------------------------

BREADTH_FIELDS = {
    "nyse_adv": "Stage2Stocks NYSE adv.（NYSE 上市普通股，當日有成交）",
    "nyse_dec": "Stage2Stocks NYSE dec.（同上 universe）",
    "nyse_net": "Stage2Stocks NYSE net = adv − dec",
    "allus_net": "Stage2Stocks All US net（NYSE+Nasdaq，股價≥$5 且日均成交額≥$1M 篩選）",
    "ad_ratio": "衍生計算 = nyse_adv / nyse_dec（非源站直接字段）",
}


def fetch_breadth():
    url = "https://us.stage2stocks.com/market-timing/advance-decline-line"
    text = strip_tags(fetch_text(url, "stage2stocks", timeout=25))
    m = re.search(r"NYSE today\s+([\d,]+)\s*/\s*([\d,]+)\s*advancers\s*/\s*decliners", text)
    if not m:
        raise RuntimeError("Stage2Stocks 頁面找不到 NYSE adv/dec（版式可能已變）")
    adv = int(m.group(1).replace(",", ""))
    dec = int(m.group(2).replace(",", ""))
    m_net = re.search(r"NYSE net\s+([+-]?[\d,]+)", text)
    net = int(m_net.group(1).replace(",", "")) if m_net else adv - dec
    m_all = re.search(r"All US today\s+([\d,]+)\s*/\s*([\d,]+)", text)
    if not m_all:
        raise RuntimeError("Stage2Stocks 頁面找不到 All US adv/dec")
    all_adv = int(m_all.group(1).replace(",", ""))
    all_dec = int(m_all.group(2).replace(",", ""))
    allus_net = all_adv - all_dec
    m_date = re.search(r"Data as of ([A-Z][a-z]{2} \d{1,2}, \d{4})", text)
    data_date = None
    if m_date:
        data_date = datetime.strptime(m_date.group(1), "%b %d, %Y").date().isoformat()
    return {"adv": adv, "dec": dec, "net": net, "allus_net": allus_net,
            "all_adv": all_adv, "all_dec": all_dec,
            "ad_ratio": round(adv / dec, 2) if dec else None,
            "data_date": data_date}


def build_breadth(tracker):
    item = {"code": "BREADTH", "name": "市場廣度 NYSE A/D",
            "src": "Stage2Stocks A/D Line（逐字段見方案§1.1）",
            "fields": BREADTH_FIELDS, "update": "美股收市後（約 17:30 ET 夜間運行）"}
    try:
        b = fetch_breadth()
        tracker.record("stage2stocks", True, data_date=b["data_date"],
                       detail=f"NYSE {b['adv']}/{b['dec']} net {b['net']:+d}，"
                              f"All-US {b['all_adv']}/{b['all_dec']} net {b['allus_net']:+d}")
        item.update({"adv": b["adv"], "dec": b["dec"], "net": b["net"],
                     "allus_net": b["allus_net"], "ad_ratio": b["ad_ratio"],
                     "data_date": b["data_date"]})
    except Exception as e:
        tracker.record("stage2stocks", False, error=f"{type(e).__name__} {e}")
        item.update({"adv": None, "dec": None, "net": None, "allus_net": None,
                     "ad_ratio": None, "missing": True,
                     "src": "Stage2Stocks 抓取失敗，暫無數據"})
    return item


# ---------------------------------------------------------------------------
# Gate.io / CoinGecko / alternative.me / Farside
# ---------------------------------------------------------------------------

def fetch_gate(pair):
    url = f"https://api.gateio.ws/api/v4/spot/tickers?currency_pair={pair}"
    data = fetch_json(url, "gateio", timeout=20)
    if not data:
        raise RuntimeError(f"Gate.io {pair} 回傳空")
    t = data[0]
    return {"last": float(t["last"]),
            "change_percentage": float(t["change_percentage"]),
            "base_volume": float(t["base_volume"]),
            "quote_volume": float(t["quote_volume"])}


STABLE_SYMBOLS = {
    "usdt", "usdc", "dai", "usde", "fdusd", "pyusd", "usds", "tusd", "usdd",
    "frax", "lusd", "gusd", "usdp", "eurc", "ustc", "usdx", "susde", "usdtb",
    "usd1", "rlusd", "usdg", "a7a5", "usdf", "usda", "gho", "crvusd", "usdm",
    "usd0", "usdn", "satusd", "ousd", "u", "bfusd",
}
STABLE_IDS = {"open-usd", "united-stables", "origin-dollar", "usd-coin",
              "tether", "dai", "ethena-usde"}
# 代幣化現金基金（市值熱力圖剔除，見方案 §3.5）
TOKENIZED_FUND_IDS = {
    "blackrock-usd-institutional-digital-liquidity-fund",
    "ondo-us-dollar-yield", "superstate-short-duration-us-government-securities-fund-ustb",
    "franklin-onchain-u-s-government-money-fund", "spiko-us-t-bills-money-market-fund",
    "hashnote-usyc", "openeden-tbill", "matrixdock-short-term-treasury-bill",
    "spiko-amundi-overnight-swap-fund-eur",
}
TOKENIZED_FUND_SYMBOLS = {"buidl", "ustb", "ousg", "usdy", "benji", "usyc",
                          "tbill", "stbt", "eursafo"}


def is_stable_or_fund(coin):
    """穩定幣/代幣化現金基金判定：符號/ID 清單 + 名稱啟發式（新幣漏網防線）。"""
    sym = (coin.get("symbol") or "").lower()
    cid = (coin.get("id") or "").lower()
    name = (coin.get("name") or "").lower()
    if sym in STABLE_SYMBOLS or cid in STABLE_IDS:
        return True
    if cid in TOKENIZED_FUND_IDS or sym in TOKENIZED_FUND_SYMBOLS:
        return True
    if "stable" in name:  # United Stables 等
        return True
    if "fund" in name and any(k in name for k in
                              ("overnight", "money market", "treasury", "t-bill", "liquidity")):
        return True
    return False
GOLD_TOKEN_SYMBOLS = {"xaut", "paxg"}


def fetch_coingecko():
    g = fetch_json("https://api.coingecko.com/api/v3/global", "coingecko", timeout=20)
    gd = g.get("data") or {}
    total_mcap_usd = (gd.get("total_market_cap") or {}).get("usd")
    btc_dom = (gd.get("market_cap_percentage") or {}).get("btc")
    mcap_chg24 = gd.get("market_cap_change_percentage_24h_usd")
    markets = fetch_json(
        "https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd"
        "&order=market_cap_desc&per_page=60&page=1&price_change_percentage=7d",
        "coingecko", timeout=25)
    if not isinstance(markets, list) or not markets:
        raise RuntimeError("CoinGecko markets 回傳異常")
    snapshot_utc = now_utc().strftime("%Y-%m-%d %H:%M")
    last_upd = [c.get("last_updated") for c in markets if c.get("last_updated")]
    return {"total_mcap_usd": total_mcap_usd, "btc_dom": btc_dom,
            "mcap_chg24": mcap_chg24, "markets": markets,
            "snapshot_utc": snapshot_utc,
            "last_updated_max": max(last_upd) if last_upd else None}


FNG_LABELS = {"Extreme Fear": "極度恐懼", "Fear": "恐懼", "Neutral": "中性",
              "Greed": "貪婪", "Extreme Greed": "極度貪婪"}


def fetch_fng():
    data = fetch_json("https://api.alternative.me/fng/?limit=1",
                      "alternative_me", timeout=20)
    rows = data.get("data") or []
    if not rows:
        raise RuntimeError("alternative.me 回傳空")
    r = rows[0]
    ts = int(r["timestamp"])
    d = datetime.fromtimestamp(ts, UTC).date().isoformat()
    return {"value": int(r["value"]),
            "label": FNG_LABELS.get(r.get("value_classification", ""),
                                    r.get("value_classification", "")),
            "classification_en": r.get("value_classification"),
            "data_date": d}


ETF_MANUAL_PATH = BASE_DIR / "btc-etf-manual.json"
ETF_MANUAL_MAX_STALE_DAYS = 5  # 人手錄入數據日期距抓取日逾 5 個曆日視為過期


def load_etf_manual():
    """人手錄入流程（M4 定案）：Farside 直連被 Cloudflare 403 封鎖時，
    每日排程 agent 經瀏覽器讀取 Farside 公開表，寫入 btc-etf-manual.json
    （含逐日 Total、分項、來源 URL、讀表時間、原文摘錄），本函數驗證後採用。
    驗證：結構完整、data_date 非未來、距抓取日 ≤5 個曆日（覆蓋週末+1 假日）、
    最新日分項加總與 Total 吻合（±0.2）。驗證失敗拋錯 → 暫無數據。"""
    if not ETF_MANUAL_PATH.exists():
        raise RuntimeError("人手錄入檔 btc-etf-manual.json 不存在")
    d = json.loads(ETF_MANUAL_PATH.read_text(encoding="utf-8"))
    rows = d.get("rows") or []
    if not rows:
        raise RuntimeError("人手錄入檔 rows 為空")
    parsed = []
    for r in rows:
        dd = date.fromisoformat(r["data_date"])
        parsed.append((dd, float(r["net_m"])))
    parsed.sort(key=lambda x: x[0])
    d_last, v_last = parsed[-1]
    today = now_hkt().date()
    if d_last > today:
        raise RuntimeError(f"人手錄入數據日期 {d_last} 為未來日期，拒用")
    if (today - d_last).days > ETF_MANUAL_MAX_STALE_DAYS:
        raise RuntimeError(
            f"人手錄入數據過期（數據日期 {d_last}，距今 {(today - d_last).days} 日 > {ETF_MANUAL_MAX_STALE_DAYS}）")
    comps = (rows[-1].get("components") or {})
    if comps:
        ssum = round(sum(float(v) for v in comps.values()), 1)
        if abs(ssum - v_last) > 0.2:
            raise RuntimeError(f"人手錄入分項加總 {ssum} 與 Total {v_last} 不符，拒用")
    streak = 1
    for _, v in reversed(parsed[:-1]):
        if (v > 0) == (v_last > 0) and v != 0:
            streak += 1
        else:
            break
    return {"data_date": d_last.isoformat(), "net_m": v_last, "streak": streak,
            "manual": True, "fetched_at": d.get("fetched_at"),
            "source_url": d.get("source_url", "https://farside.co.uk/btc/")}


def fetch_farside():
    """Farside BTC ETF 每日淨流。先試直連解析表格最近一日 Total（百萬美元）；
    直連失敗（如 Cloudflare 403）→ 人手錄入流程（load_etf_manual）；
    兩者皆失敗拋錯 → 上層標暫無數據，唔用舊值冒充。"""
    text = fetch_text("https://farside.co.uk/btc/", "farside", timeout=25,
                      headers=BROWSER_HEADERS)
    # 表格行：<tr><td>18 Dec 2026</td>...<td>(89.4)</td></tr>，Total 為最後一欄
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", text, re.S | re.I)
    parsed = []
    for row in rows:
        cells = [strip_tags(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S | re.I)]
        if len(cells) < 3:
            continue
        dm = re.match(r"^(\d{1,2} [A-Z][a-z]{2} \d{4})$", cells[0].strip())
        if not dm:
            continue
        total_raw = cells[-1].strip()
        if total_raw in ("", "-", "–"):
            continue
        neg = total_raw.startswith("(") and total_raw.endswith(")")
        num_str = total_raw.strip("()").replace(",", "")
        try:
            val = float(num_str)
        except ValueError:
            continue
        if neg:
            val = -val
        d = datetime.strptime(dm.group(1), "%d %b %Y").date()
        parsed.append((d, val))
    if not parsed:
        raise RuntimeError("Farside 頁面解析不到 ETF 淨流表格")
    parsed.sort(key=lambda x: x[0])
    d_last, v_last = parsed[-1]
    # 連續同方向日數
    streak = 1
    for _, v in reversed(parsed[:-1]):
        if (v > 0) == (v_last > 0) and v != 0:
            streak += 1
        else:
            break
    return {"data_date": d_last.isoformat(), "net_m": v_last, "streak": streak}


def fetch_tftc():
    """TFTC Commoner Bitcoin ETF Tracker（Data provided by SoSoValue）自動抓取。
    Oracle 定時腳本用：Farside 直連被封鎖時頂住，標籤如實寫 TFTC 來源。
    驗證：data_date 非未來、距今 ≤5 日、分項加總差 ≤0.05M、latest 與 data.json 一致。"""
    ua = {"User-Agent": "finance-panel/1.0 (+personal dashboard)",
          "Accept": "application/json"}
    latest = json.loads(fetch_text(
        "https://www.tftc.io/bitcoin-etf-flows/latest.json", "tftc",
        timeout=25, headers=ua))
    data = json.loads(fetch_text(
        "https://www.tftc.io/bitcoin-etf-flows/data.json", "tftc",
        timeout=25, headers=ua))
    session = latest["latestSession"]
    d_last = date.fromisoformat(session["date"])
    net_m = float(session["netFlowUsd"]) / 1e6
    per_sum_m = sum(float(v) for v in (session.get("perEtfUsd") or {}).values()) / 1e6
    today = now_hkt().date()
    if d_last > today:
        raise RuntimeError(f"TFTC 數據日期 {d_last} 為未來日期，拒用")
    if (today - d_last).days > ETF_MANUAL_MAX_STALE_DAYS:
        raise RuntimeError(f"TFTC 數據過期（{d_last}，距今 {(today - d_last).days} 日）")
    if abs(per_sum_m - net_m) > 0.05:
        raise RuntimeError(f"TFTC 分項加總 {per_sum_m:.4f}M 與淨流 {net_m:.4f}M 不符，拒用")
    days = sorted(data.get("days") or [], key=lambda x: x["date"])
    if not days or days[-1]["date"] != session["date"]:
        raise RuntimeError("TFTC latest 與 data.json 最新日不一致，拒用")
    vals = [float(d["netFlowUsd"]) / 1e6 for d in days]
    streak = 1
    for v in reversed(vals[:-1]):
        if (v > 0) == (net_m > 0) and v != 0:
            streak += 1
        else:
            break
    return {"data_date": d_last.isoformat(), "net_m": round(net_m, 4),
            "streak": streak, "tftc": True,
            "fetched_at": fmt_hkt(now_hkt()),
            "source_url": "https://www.tftc.io/bitcoin-etf-flows/latest.json"}


def fetch_etf_flow():
    """BTC ETF 資金流：Farside 直連優先；直連失敗改 TFTC 自動（標籤如實）；
    TFTC 亦失敗改人手錄入檔（驗證見 load_etf_manual）。"""
    try:
        return fetch_farside()
    except Exception as direct_err:
        try:
            tftc = fetch_tftc()
            tftc["direct_error"] = f"{type(direct_err).__name__} {direct_err}"
            return tftc
        except Exception as tftc_err:
            manual = load_etf_manual()
            manual["direct_error"] = (f"{type(direct_err).__name__} {direct_err}; "
                                      f"TFTC {type(tftc_err).__name__} {tftc_err}")
            return manual


# ---------------------------------------------------------------------------
# 納指100成分清單（全體升跌統計用）
# ---------------------------------------------------------------------------

def fetch_ndx_constituents():
    """Wikipedia List of NASDAQ-100 companies 成分表（QQQ 追蹤納指100；
    官方持倉檔 iShares/Invesco 均不可抓，改用此清單並如實標示來源）。"""
    url = "https://en.wikipedia.org/wiki/List_of_NASDAQ-100_companies"
    text = fetch_text(url, "ndx_constituents", timeout=25)
    i = text.find('id="constituents"')
    if i < 0:
        raise RuntimeError("Wikipedia 成分表錨點找不到")
    seg = text[i:i + 250000]
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", seg, re.S)
    tickers = []
    for r in rows[1:]:
        cells = [strip_tags(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", r, re.S)]
        if len(cells) >= 2 and re.fullmatch(r"[A-Z][A-Z0-9.]{0,6}", cells[0].strip()):
            tickers.append(cells[0].strip())
    # 去重保序
    seen, out = set(), []
    for t in tickers:
        if t not in seen:
            seen.add(t)
            out.append(t)
    if len(out) < 90:
        raise RuntimeError(f"成分清單數量異常（{len(out)}，預期約 101）")
    return out


# ---------------------------------------------------------------------------
# 新聞 RSS（文章級連結）
# ---------------------------------------------------------------------------

# (來源名, URL, 是否市場專門 feed)；非專門 feed 須過關鍵詞過濾，剔除個人理財類
NEWS_FEEDS = [
    ("WSJ", "https://feeds.a.dj.com/rss/RSSMarketsMain.xml", True),
    ("MarketWatch", "https://feeds.marketwatch.com/marketwatch/marketpulse/", True),
    ("MarketWatch", "https://feeds.marketwatch.com/marketwatch/topstories/", False),
    ("CNBC", "https://www.cnbc.com/id/100003114/device/rss/rss.html", False),
]
NEWS_KEYWORDS = [
    "stock", "nasdaq", "dow", "s&p", "wall street", "fed", "federal reserve",
    "earnings", "shares", "futures", "bitcoin", "crypto", "ethereum",
    "treasury", "yield", "bond", "inflation", "tariff", "oil", "gold",
    "semiconductor", "nvidia", "anthropic", "openai", "ipo", "invest",
    "trading", "etf", "rate cut", "rate hike", "rally", "selloff",
    "stock market", "economy", "gdp", "pce", "jobs report", "dollar", "yen",
]


_JIN10_TOKEN = None


def _jin10_token():
    """讀 Oracle 本地 token 檔（600），唔印出、唔入 log。"""
    global _JIN10_TOKEN
    if _JIN10_TOKEN:
        return _JIN10_TOKEN
    raw = open(os.environ.get("JIN10_TOKEN_FILE", "jin10-token.env"), encoding="utf-8").read().strip()
    token = ""
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            if k.strip().upper() in ("JIN10_TOKEN", "JIN10_API_KEY", "API_KEY", "TOKEN"):
                token = v.strip().strip('"').strip("'")
                break
        else:
            token = line.strip('"').strip("'")
    if not token:
        raise RuntimeError("jin10 token 檔無可用 token")
    _JIN10_TOKEN = token
    return token


def _jin10_call(tool, args):
    """直連 Jin10 MCP（mcp.jin10.com，Bearer token 讀本地 env 檔，唯讀）。"""
    import urllib.error, urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            raise RuntimeError("jin10 MCP endpoint redirected")

    opener = urllib.request.build_opener(_NoRedirect())
    state = {"session": None, "protocol": "2025-11-25", "seq": 0}

    def decode(payload, rid):
        msg = json.loads(payload)
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            raise RuntimeError("jin10 MCP invalid JSON-RPC")
        if msg.get("id") != rid:
            return None
        if "error" in msg:
            raise RuntimeError(f"jin10 MCP error: {str(msg['error'])[:200]}")
        if not isinstance(msg.get("result"), dict):
            raise RuntimeError("jin10 MCP no result")
        return msg["result"]

    def send(method, params, notification=False):
        state["seq"] += 1
        rid = None if notification else state["seq"]
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        if rid is not None:
            body["id"] = rid
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": state["protocol"],
                   "Authorization": "Bearer " + _jin10_token()}
        if state["session"]:
            headers["Mcp-Session-Id"] = state["session"]
        req = urllib.request.Request("https://mcp.jin10.com/mcp",
                                     data=json.dumps(body).encode(),
                                     headers=headers, method="POST")
        try:
            with opener.open(req, timeout=45) as resp:
                sess = resp.headers.get("Mcp-Session-Id")
                if sess:
                    state["session"] = sess
                if notification:
                    if resp.status == 202:
                        return None
                    raise RuntimeError("jin10 MCP notification not accepted")
                ctype = resp.headers.get_content_type()
                if ctype == "application/json":
                    result = decode(resp.read(), rid)
                    if result is None:
                        raise RuntimeError("jin10 MCP wrong request id")
                    return result
                if ctype != "text/event-stream":
                    raise RuntimeError(f"jin10 MCP unsupported content type {ctype}")
                data = []
                while True:
                    line = resp.readline()
                    if not line:
                        raise RuntimeError("jin10 MCP stream ended early")
                    line = line.rstrip(b"\r\n")
                    if line.startswith(b"data:"):
                        data.append(line[5:].lstrip(b" "))
                    elif not line and data:
                        result = decode(b"\n".join(data), rid)
                        data.clear()
                        if result is not None:
                            return result
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"jin10 {tool} HTTP {e.code}") from None

    init = send("initialize", {"protocolVersion": state["protocol"],
                               "capabilities": {},
                               "clientInfo": {"name": "finance-panel", "version": "1"}})
    proto = init.get("protocolVersion")
    if proto in ("2025-11-25", "2025-06-18", "2025-03-26"):
        state["protocol"] = proto
    send("notifications/initialized", {}, notification=True)
    env = send("tools/call", {"name": tool, "arguments": args})
    if env.get("isError"):
        raise RuntimeError(f"jin10 {tool} tool error: {str(env)[:200]}")
    text = env["content"][0]["text"]
    return json.loads(text)


def fetch_jin10_news():
    """金十數據新聞（中文，文章級連結 xnews.jin10.com/details/<id>）。"""
    fetched_str = f"抓取 {fmt_hkt(now_hkt())}"
    raw_items = []
    calls = [("list_flash", {}), ("list_news", {})]
    errors = []
    for tool, args in calls:
        try:
            data = _jin10_call(tool, args)
            raw_items.extend((data.get("data") or {}).get("items") or [])
        except Exception as e:
            errors.append(f"{tool}: {type(e).__name__} {e}")
    if not raw_items:
        raise RuntimeError("金十新聞全部失敗: " + "; ".join(errors))
    seen, out = set(), []
    for it in raw_items:
        title = (it.get("title") or it.get("content") or "").strip()
        url = (it.get("url") or "").strip()
        tstr = (it.get("time") or "").strip()
        if not title or not url.startswith("http"):
            continue
        key = it.get("id") or url
        if key in seen:
            continue
        seen.add(key)
        try:
            pub_dt = datetime.fromisoformat(tstr)
            if pub_dt.tzinfo is None:
                pub_dt = pub_dt.replace(tzinfo=HKT)
        except Exception:
            continue
        if now_utc() - pub_dt.astimezone(UTC) > timedelta(hours=72):
            continue
        out.append({"src": "金十數據", "title": html_mod.unescape(title),
                    "title_orig": "", "translated": False,
                    "intro": html_mod.unescape((it.get("introduction") or "").strip()),
                    "url": url, "pub_dt": pub_dt, "fetched": fetched_str})
    if not out:
        raise RuntimeError("金十新聞無 72 小時內合規條目")
    out.sort(key=lambda x: x["pub_dt"], reverse=True)
    return out[:6], errors


# 金融術語對照（M5 GPT 裁決 E 修正：market cap 與 valuation 不得混譯）
NEWS_GLOSSARY = {
    "market cap": "市值", "market capitalization": "市值",
    "valuation": "估值", "soars": "急升", "surge": "飆升",
    "close above": "收盤突破", "cybersecurity stocks": "網絡安全股",
    "contra-AI trade": "逆向 AI 交易", "guide to investing": "投資指南",
}


def _apply_glossary(zh, orig):
    """譯後術語校正（與 NEWS_GLOSSARY 一致，M5 裁決 E 修正）：
    market cap 不得以「估值」代「市值」；contra-AI trade 統一「逆向 AI 交易」
    （模型曾譯「對衡AI交易」，須強制校正）；cybersecurity stocks 統一「網絡安全股」。"""
    low = orig.lower().replace("\u2019", "'").replace("\u2018", "'")
    if "market cap" in low:
        zh = zh.replace("估值", "市值")
        zh = zh.replace("市值突破2兆美元市值", "市值突破2兆美元")
        zh = zh.replace("市值突破 2 兆美元市值", "市值突破 2 兆美元")
    if "contra-ai trade" in low or "contra ai trade" in low:
        zh = re.sub(r"對衡\s*AI\s*交易|對衡交易", "逆向 AI 交易", zh)
        zh = zh.replace("逆向AI交易", "逆向 AI 交易")
    if "cybersecurity stocks" in low:
        zh = zh.replace("網路安全股", "網絡安全股")
    return zh


def translate_titles(titles):
    """英文標題批量翻譯成繁體中文（OpenRouter 免費模型，關閉推理）。

    回傳 (譯文 list 或 None, 錯誤訊息)。失敗時呼叫方保留原文標題並標示，
    絕不編造譯文。
    """
    import subprocess
    if not titles:
        return [], ""
    numbered = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(titles))
    body = {
        "model": "nvidia/nemotron-3.5-lightning:free",
        "reasoning": {"enabled": False},
        "messages": [{"role": "user", "content":
                      "Translate each financial headline below into Traditional Chinese. "
                      "Glossary (must follow): market cap / market capitalization = 市值 (never 估值); "
                      "valuation = 估值; cybersecurity stocks = 網絡安全股; "
                      "contra-AI trade = 逆向 AI 交易. "
                      "Keep company names, numbers and proper nouns accurate; do not add "
                      "commentary. Output ONLY a JSON array of strings in the same order.\n"
                      + numbered}],
        "max_tokens": 1200,
    }
    client = os.path.expanduser("~/workspace/custom-connectors/custom.openrouter/bin/chat.py")
    translate_url = os.environ.get("FINANCE_TRANSLATE_URL", "").strip()
    try:
        if translate_url:
            # Oracle 本地免費模型閘道（OpenAI-compatible）；model 由 env 指定
            body = dict(body)
            body["model"] = os.environ.get("FINANCE_TRANSLATE_MODEL", body.get("model"))
            body.pop("reasoning", None)
            body["stream"] = False
            req = urllib.request.Request(
                translate_url, data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=120) as _r:
                resp = json.loads(_r.read().decode("utf-8"))
        elif os.path.exists(client):
            r = subprocess.run([sys.executable, client], input=json.dumps(body),
                               capture_output=True, text=True, timeout=180)
            if r.returncode != 0:
                return None, f"翻譯 rc={r.returncode}: {(r.stderr or '')[:200]}"
            resp = json.loads(r.stdout)
        else:
            return None, "翻譯未配置（無 FINANCE_TRANSLATE_URL 且無 VM connector），保留原文標題"
        content = resp["choices"][0]["message"]["content"]
        m = re.search(r"\[.*\]", content, re.S)
        arr = json.loads(m.group(0)) if m else None
        if not isinstance(arr, list) or len(arr) != len(titles):
            return None, "翻譯回傳格式不符（數量不一致）"
        out = []
        for zh, orig in zip(arr, titles):
            zh = _apply_glossary(str(zh).strip(), orig)
            # 譯文須含中文且非空，否則該條保留原文
            out.append(zh if zh and re.search(r"[\u4e00-\u9fff]", zh) else orig)
        return out, ""
    except Exception as e:
        return None, f"翻譯失敗 {type(e).__name__} {e}"


def fetch_news():
    fetched_str = f"抓取 {fmt_hkt(now_hkt())}"
    items, errors = [], []
    for src_name, url, markets_feed in NEWS_FEEDS:
        try:
            text = fetch_text(url, "news_rss", timeout=20)
            root = ET.fromstring(text)
            for it in root.iter("item"):
                title = (it.findtext("title") or "").strip()
                link = (it.findtext("link") or "").strip()
                pub = (it.findtext("pubDate") or "").strip()
                if not title or not link.startswith("http"):
                    continue
                low = title.lower()
                if not markets_feed and not any(k in low for k in NEWS_KEYWORDS):
                    continue  # 非市場專門 feed：過濾財經相關，剔除個人理財類
                try:
                    pub_dt = parsedate_to_datetime(pub)
                    if pub_dt.tzinfo is None:
                        pub_dt = pub_dt.replace(tzinfo=UTC)
                except Exception:
                    continue  # 無發布時間嘅新聞唔合規格，跳過
                # 新鮮度守衛：逾 72 小時舊聞跳過（WSJ feed 已停更至 2025-01）
                if now_utc() - pub_dt > timedelta(hours=72):
                    continue
                items.append({"src": src_name, "title": html_mod.unescape(title),
                              "url": link, "pub_dt": pub_dt, "pub_raw": pub,
                              "fetched": fetched_str})
        except Exception as e:
            errors.append(f"{src_name}: {type(e).__name__} {e}")
    rss_ok = bool(items)
    items.sort(key=lambda x: x["pub_dt"] or datetime.min.replace(tzinfo=UTC),
               reverse=True)
    seen, picked = set(), []
    for it in items:
        key = re.sub(r"\W+", "", it["title"].lower())[:60]
        if key in seen:
            continue
        seen.add(key)
        picked.append(it)
        if len(picked) >= 5:
            break
    # 英文標題翻譯（原文保留於 title_orig；翻譯失敗保留原文並標示）
    trans_err = ""
    if picked:
        zh_list, trans_err = translate_titles([it["title"] for it in picked])
    else:
        zh_list = []
    rss_out = []
    for i, it in enumerate(picked):
        orig = it["title"]
        zh = zh_list[i] if zh_list else orig
        translated = bool(zh_list) and zh != orig
        rss_out.append({"src": it["src"], "title": zh,
                        "title_orig": orig if translated else "",
                        "translated": translated, "intro": "",
                        "url": it["url"], "pub_dt": it["pub_dt"],
                        "fetched": it["fetched"]})
    # 金十中文新聞（優先併列；獨立失敗唔影響 RSS）
    jin10_out, jin10_errors, jin10_ok = [], [], False
    try:
        jin10_out, jin10_errors = fetch_jin10_news()
        jin10_ok = True
    except Exception as e:
        jin10_errors = [f"{type(e).__name__} {e}"]
    merged = rss_out + jin10_out
    if not merged:
        raise RuntimeError("新聞全部失敗（RSS: " + "; ".join(errors) +
                           "；金十: " + "; ".join(jin10_errors) + "）")
    merged.sort(key=lambda x: x["pub_dt"], reverse=True)
    out = []
    for it in merged[:10]:
        t = it["pub_dt"].astimezone(HKT).strftime("%Y-%m-%d %H:%M HKT")
        out.append({"src": it["src"], "time": t, "title": it["title"],
                    "title_orig": it.get("title_orig", ""),
                    "translated": it.get("translated", False),
                    "intro": it.get("intro", ""),
                    "url": it["url"], "fetched": it["fetched"]})
    meta = {"rss_ok": rss_ok, "rss_errors": errors, "rss_count": len(rss_out),
            "jin10_ok": jin10_ok, "jin10_errors": jin10_errors,
            "jin10_count": len(jin10_out), "trans_err": trans_err,
            "translated_count": sum(1 for x in rss_out if x["translated"])}
    return out, meta


# ---------------------------------------------------------------------------
# 靜態設定（跟 v3 對齊：名稱 / 權重 / 分檔 / 權重來源日期）
# ---------------------------------------------------------------------------

# key_indicators Yahoo 指數：code -> (symbol, name)
KEY_YAHOO = [
    ("IXIC", "^IXIC", "納指綜合"),
    ("NDX", "^NDX", "納指100"),
    ("SOX", "^SOX", "費城半導體"),
    ("SPX", "^GSPC", "標普500"),
    ("VIX", "^VIX", "VIX恐慌指數"),
    ("DXY", "DX-Y.NYB", "美元指數"),
]

# 自選股由 config.json 定制；範例只作格式示範，唔係任何人嘅自選清單。
def _load_watch_stocks():
    cfg_path = os.environ.get("FINANCE_CONFIG", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config.json"))
    try:
        cfg = json.loads(open(cfg_path, encoding="utf-8").read())
        rows = cfg.get("watchlist", [])
        out = [(str(r["symbol"]).upper(), str(r.get("name", r["symbol"])), r.get("market_cap_weight")) for r in rows if r.get("symbol")]
        if out:
            return out
    except Exception:
        pass
    return [("AAPL", "Apple (example)", None), ("MSFT", "Microsoft (example)", None)]

WATCH_STOCKS = _load_watch_stocks()
MCAP_STATIC_NOTE = "市值權重由使用者設定或即時來源補充；缺失時唔作估算"

# global_indices：code -> (symbol, name, region, weight, tier)
GLOBAL_MAP = [
    ("SPX", "^GSPC", "標普500", "美國", 100, "一檔（核心）"),
    ("IXIC", "^IXIC", "納指綜合", "美國", 80, "一檔（核心）"),
    ("DJI", "^DJI", "道瓊斯", "美國", 60, "二檔"),
    ("RUT", "^RUT", "羅素2000", "美國", 30, "三檔"),
    ("DAX", "^GDAXI", "德國DAX", "歐洲", 50, "二檔"),
    ("FTSE", "^FTSE", "英國富時100", "歐洲", 45, "三檔"),
    ("SX5E", "^STOXX50E", "歐洲斯托克50", "歐洲", 55, "二檔"),
    ("N225", "^N225", "日經225", "亞洲", 55, "二檔"),
    ("HSI", "^HSI", "恒生指數", "亞洲", 45, "三檔"),
    ("SSE", "000001.SS", "上證綜指", "亞洲", 50, "二檔"),
    ("KOSPI", "^KS11", "韓國KOSPI", "亞洲", 30, "三檔"),
    ("NIFTY", "^NSEI", "印度Nifty 50", "亞洲", 40, "三檔"),
    ("ASX200", "^AXJO", "澳洲ASX 200", "亞洲", 35, "三檔"),
    ("TSX", "^GSPTSE", "加拿大TSX", "美洲", 30, "三檔"),
    ("ARGT", "ARGT", "阿根廷（ETF代理）", "美洲", 15, "四檔"),
    ("UKRN", "UKRN.DE", "烏克蘭（ETF代理）", "歐洲", 10, "四檔"),
    ("TSM", "TSM", "台積電TSM（ADR）", "亞洲", 40, "三檔"),
]

# commodities：code -> (symbol, name, group, weight)
COMMODITY_MAP = [
    ("WTI", "CL=F", "WTI原油", "能源", 100),
    ("BRENT", "BZ=F", "布倫特原油", "能源", 90),
    ("NG", "NG=F", "天然氣", "能源", 40),
    ("GOLD", "GC=F", "黃金", "金屬", 100),
    ("SILVER", "SI=F", "白銀", "金屬", 50),
    ("COPPER", "HG=F", "銅", "金屬", 60),
    ("CORN", "ZC=F", "玉米", "農產品", 40),
    ("WHEAT", "ZW=F", "小麥", "農產品", 40),
    ("SOY", "ZS=F", "大豆", "農產品", 50),
]

# NDX top30 靜態權重（InsiderFinance 2026-12-18，v3 權重）
NDX_TOP30_WEIGHTS = [
    ("AAPL", 7.49), ("NVDA", 5.14), ("MSFT", 5.13), ("AMZN", 4.39),
    ("AVGO", 4.30), ("MU", 3.66), ("AMD", 3.64), ("META", 3.60),
    ("TSLA", 3.48), ("SPCX", 3.48), ("WMT", 2.96), ("ANT", 2.80),
    ("GOOGL", 2.57), ("GOOG", 2.40), ("CSCO", 2.26), ("PLTR", 2.08),
    ("COST", 1.99), ("PANW", 1.76), ("INTC", 1.37), ("TXN", 1.19),
    ("CRWD", 1.15), ("NFLX", 1.13), ("AMGN", 1.11), ("AMAT", 1.10),
    ("LRCX", 1.04), ("LIN", 1.00), ("SHOP", 0.91), ("GILD", 0.84),
    ("KLAC", 0.83), ("PEP", 0.82),
]
NDX_WEIGHT_SRC = "InsiderFinance QQQ持倉 2026-12-22（2026-12-21 Nasdaq-100 重組後，ANT 2.80%）"


def vol_fmt(shares):
    if shares is None:
        return None
    return f"{shares / 1e6:.2f}M"


# ---------------------------------------------------------------------------
# 各節建構
# ---------------------------------------------------------------------------

def build_key_indicators(yahoo_data, us2y_item, breadth_item, fng, cg, etf, cg_snapshot):
    items = []
    for code, symbol, name in KEY_YAHOO:
        y = yahoo_data.get(symbol)
        if y is None:
            items.append({"code": code, "name": name, "close": None, "pct": None,
                          "missing": True, "src": "TradingView/Yahoo抓取失敗，暫無數據"})
        else:
            src = y.get("src_label") or "Yahoo日線"
            items.append({"code": code, "name": name, "close": r2(y["close"]),
                          "pct": r2(y["pct"]), "src": src,
                          "data_date": y["data_date"]})
    # US10Y（Yahoo ^TNX）
    y10 = yahoo_data.get("^TNX")
    if y10 is None:
        items.append({"code": "US10Y", "name": "10年美債息", "close": None,
                      "bp": None, "missing": True,
                      "src": "TradingView/Yahoo ^TNX 抓取失敗，暫無數據"})
    else:
        c, p = yield_pct(y10["close"]), yield_pct(y10["prev_close"])
        bp = (c - p) * 100
        items.append({
            "code": "US10Y", "name": "10年美債息", "close": round(c, 3),
            "prev_close": round(p, 3), "prev_date": y10["prev_date"],
            "bp": r1(bp), "src": y10.get("src_label") or "Yahoo ^TNX", "data_date": y10["data_date"],
            "bp_note": f"change_bp=({c:.3f}−{p:.3f})×100={bp:+.1f}bp（close 以百分数值儲存，1bp=0.01個百分點）",
        })
    items.append(us2y_item)
    # FNG
    if fng is None:
        items.append({"code": "FNG", "name": "恐懼貪婪指數", "value": None,
                      "label": None, "missing": True,
                      "src": "alternative.me 抓取失敗，暫無數據"})
    else:
        items.append({"code": "FNG", "name": "恐懼貪婪指數", "value": fng["value"],
                      "label": fng["label"], "src": "alternative.me",
                      "data_date": fng["data_date"]})
    items.append(breadth_item)
    # BTC 市佔率 / 加密總市值
    if cg is None or cg.get("btc_dom") is None:
        items.append({"code": "BTCDOM", "name": "BTC市佔率", "value": None,
                      "missing": True, "src": "CoinGecko global 抓取失敗，暫無數據"})
    else:
        items.append({"code": "BTCDOM", "name": "BTC市佔率",
                      "value": r2(cg["btc_dom"]),
                      "src": f"CoinGecko global 快照 {cg_snapshot} UTC"})
    if cg is None or cg.get("total_mcap_usd") is None:
        items.append({"code": "CRYPTOMCAP", "name": "加密總市值", "value_t": None,
                      "pct24h": None, "missing": True,
                      "src": "CoinGecko global 抓取失敗，暫無數據"})
    else:
        items.append({"code": "CRYPTOMCAP", "name": "加密總市值",
                      "value_t": round(cg["total_mcap_usd"] / 1e12, 2),
                      "pct24h": r2(cg.get("mcap_chg24")),
                      "src": f"CoinGecko 快照 {cg_snapshot} UTC"})
    # BTC ETF 資金流
    if etf is None:
        items.append({"code": "BTCETF", "name": "BTC現貨ETF資金流", "value": None,
                      "missing": True,
                      "src": "Farside 抓取失敗，暫無數據（不以舊值冒充）"})
    else:
        direction = "淨流入" if etf["net_m"] > 0 else ("淨流出" if etf["net_m"] < 0 else "淨流為零")
        streak_txt = f"（連續{etf['streak']}日{direction}）" if etf["streak"] > 1 else ""
        etf_src = "Farside BTC ETF 每日淨流表"
        if etf.get("manual"):
            etf_src = (f"Farside BTC ETF 每日淨流表（人手錄入：直連被封鎖，"
                       f"經瀏覽器讀表 {etf.get('fetched_at')}；數據日期 {etf['data_date']}）")
        elif etf.get("tftc"):
            etf_src = (f"TFTC BTC ETF 資金流（Data provided by SoSoValue；"
                       f"Farside 直連被封鎖自動備源，抓取 {etf.get('fetched_at')}；"
                       f"數據日期 {etf['data_date']}）")
        items.append({"code": "BTCETF", "name": "BTC現貨ETF資金流",
                      "value": f"{etf['data_date']} {direction}{abs(etf['net_m']):.1f}百萬美元{streak_txt}",
                      "net_m": r1(etf["net_m"]), "data_date": etf["data_date"],
                      "src": etf_src})
    return items


def build_watchlist(yahoo_data, gate, cg_by_symbol, gate_time_str, cg_snapshot,
                    mcaps=None):
    mcaps = mcaps or {}
    items = []
    for code, name, mcap_static in WATCH_STOCKS:
        if code in mcaps:
            mcap_b = r2(mcaps[code] / 1e9)
            _ms = (mcaps.get("_src") or {}).get(code, "Yahoo")
            mcap_src = (f"TradingView market_cap_basic（抓取 {now_hkt().date().isoformat()}）"
                        if _ms == "tradingview" else
                        f"Yahoo quoteSummary marketCap（備源，抓取 {now_hkt().date().isoformat()}）")
        elif mcap_static is not None:
            mcap_b, mcap_src = mcap_static, MCAP_STATIC_NOTE
        else:
            mcap_b, mcap_src = None, "市值抓取失敗，暫無市值權重"
        y = yahoo_data.get(code)
        if y is None:
            items.append({"code": code, "name": name, "price": None, "pct": None,
                          "vol": None, "missing": True,
                          "src": "TradingView/Yahoo抓取失敗，暫無數據",
                          "mcap_b": mcap_b, "mcap_src": mcap_src})
            continue
        vol = y["volume"]
        item = {"code": code, "name": name, "price": r2(y["close"]),
                "pct": r2(y["pct"]), "week": r2(y["week"]),
                "src": y.get("src_label") or "Yahoo日線", "data_date": y["data_date"],
                "mcap_b": mcap_b, "mcap_src": mcap_src}
        if vol is None:
            item.update({"vol": None, "vol_missing": True,
                         "vol_src": "TradingView/Yahoo volume 缺失，暫無數據"})
        else:
            kind = ("regularMarketVolume" if y.get("volume_kind") == "meta"
                    else "volume" if y.get("volume_kind") == "tradingview"
                    else "日線bar volume")
            _vsrc = "TradingView" if y.get("volume_kind") == "tradingview" else "Yahoo"
            item.update({"vol": vol_fmt(vol), "vol_shares": vol,
                         "vol_src": f"{_vsrc} {kind}（{vol:,}股）",
                         "vol_unit": f"股（{y['data_date']}常規交易時段）"})
        items.append(item)
    # BTC / ETH（Gate 主源 + CoinGecko 市值）
    for code, pair, name in [("BTC", "BTC_USDT", "Bitcoin"),
                             ("ETH", "ETH_USDT", "Ethereum")]:
        g = gate.get(pair)
        cg_row = cg_by_symbol.get(code.lower())
        mcap_b = r2(cg_row["market_cap"] / 1e9) if cg_row and cg_row.get("market_cap") else None
        if g is None:
            # Gate 主源失敗 → CoinGecko 備源（裁決 B 備源分工），與熱力圖同值同標籤
            if cg_row and cg_row.get("current_price") is not None:
                items.append({
                    "code": code, "name": name,
                    "price": r2(cg_row["current_price"]),
                    "pct24h": r2(cg_row.get("price_change_percentage_24h")),
                    "mcap_b": mcap_b,
                    "vol24h": (f"{cg_row['total_volume'] / 1e6:.2f}M USD"
                               if cg_row.get("total_volume") else None),
                    "vol24h_base": None, "backup_src": "CoinGecko",
                    "src": (f"CoinGecko 備源（Gate.io 抓取失敗；快照 {cg_snapshot} UTC，"
                            "滾動24h 口徑）"),
                })
            else:
                items.append({"code": code, "name": name, "price": None,
                              "pct24h": None, "vol24h": None, "missing": True,
                              "mcap_b": mcap_b,
                              "src": "Gate.io 及 CoinGecko 備源均抓取失敗，暫無數據"})
            continue
        items.append({
            "code": code, "name": name, "price": r2(g["last"]),
            "pct24h": r2(g["change_percentage"]), "mcap_b": mcap_b,
            "vol24h": f"{g['quote_volume'] / 1e6:.2f}M USDT",
            "vol24h_base": f"{g['base_volume']:,.2f} {code}",
            "src": (f"Gate.io {pair} 現貨（{gate_time_str}）；"
                    f"市值 CoinGecko 快照 {cg_snapshot} UTC"),
        })
    return items


def build_global(yahoo_data):
    items = []
    for code, symbol, name, region, weight, tier in GLOBAL_MAP:
        y = yahoo_data.get(symbol)
        base = {"code": code, "name": name, "region": region,
                "weight": weight, "tier": tier}
        if y is None:
            base.update({"close": None, "pct": None, "week": None,
                         "missing": True, "src": "TradingView/Yahoo抓取失敗，暫無數據"})
        else:
            base.update({"close": r2(y["close"]), "pct": r2(y["pct"]),
                         "week": r2(y["week"]), "data_date": y["data_date"],
                         "src": y.get("src_label") or "Yahoo日線"})
            if code == "ARGT":
                base["note"] = (f"ETF代理：MSCI阿根廷ETF（ARGT，NYSE Arca），"
                                f"數據日期 {y['data_date']}；非阿根廷當地指數或當地股市整體表現")
            elif code == "UKRN":
                base["note"] = (f"ETF代理：UKRN（Xetra，€，{y.get('src_label') or 'Yahoo UKRN.DE'}），"
                                f"數據日期 {y['data_date']}；非烏克蘭當地指數或當地股市整體表現")
            elif code == "TSM":
                base["note"] = "NYSE ADR"
        items.append(base)
    # A 裁決：美股50 / 納斯達克200 目標口徑待定義，真實名稱暫代標註
    dji = yahoo_data.get("^DJI")
    ndx = yahoo_data.get("^NDX")
    if dji is not None:
        us50_note = (f"暫代參考：道瓊斯工業平均指數 {dji['close']:,.2f}（{fmt_pct(dji['pct'])}），"
                     "不代表美股50；目標籃子成分、權重、納入/剔除規則及數據源待定義，暫代值不計入目標籃子統計")
    else:
        us50_note = ("暫代參考：道瓊斯工業平均指數（本次抓取失敗，暫無數據），"
                     "不代表美股50；目標籃子成分、權重、納入/剔除規則及數據源待定義，暫代值不計入目標籃子統計")
    if ndx is not None:
        ndx200_note = (f"暫代參考：納指100 {ndx['close']:,.2f}（{fmt_pct(ndx['pct'])}），"
                       "不代表納斯達克200；目標籃子成分、權重、納入/剔除規則及數據源待定義，暫代值不計入目標籃子統計")
    else:
        ndx200_note = ("暫代參考：納指100（本次抓取失敗，暫無數據），"
                       "不代表納斯達克200；目標籃子成分、權重、納入/剔除規則及數據源待定義，暫代值不計入目標籃子統計")
    items.append({"code": "US50", "name": "美股50（目標口徑待定義）",
                  "close": None, "pct": None, "week": None, "region": "美國",
                  "weight": 0, "tier": "—", "target_basket_status": "待定義",
                  "note": us50_note})
    items.append({"code": "NDX200", "name": "納斯達克200（目標口徑待定義）",
                  "close": None, "pct": None, "week": None, "region": "美國",
                  "weight": 0, "tier": "—", "target_basket_status": "待定義",
                  "note": ndx200_note})
    return items


def build_commodities(yahoo_data):
    items, dates = [], []
    for code, symbol, name, group, weight in COMMODITY_MAP:
        y = yahoo_data.get(symbol)
        if y is None:
            items.append({"code": code, "name": name, "group": group,
                          "weight": weight, "price": None, "pct": None,
                          "week": None, "missing": True,
                          "src": "TradingView/Yahoo期貨日線抓取失敗，暫無數據"})
        else:
            dates.append(y["data_date"])
            items.append({"code": code, "name": name, "group": group,
                          "weight": weight, "price": r2(y["close"]),
                          "pct": r2(y["pct"]), "week": r2(y["week"]),
                          "data_date": y["data_date"], "src": y.get("src_label") or "Yahoo期貨日線"})
    latest = max(dates) if dates else None
    note = (f"期貨日線收市價（TradingView連續合約主源 NYMEX/ICE/COMEX/CBOT，Yahoo CL=F/BZ=F/NG=F/GC=F/SI=F/HG=F/ZC=F/ZW=F/ZS=F 備源），"
            f"最近數據日期 {latest or '暫無數據'}；連續合約口徑，轉倉可能造成口徑差，跨期比較須留意")
    return items, note


def build_ndx(yahoo_data, constituents, tracker):
    top30, up30, down30 = [], 0, 0
    for code, w in NDX_TOP30_WEIGHTS:
        y = yahoo_data.get(code)
        if y is None:
            top30.append({"code": code, "pct": None, "w": w, "missing": True})
        else:
            top30.append({"code": code, "pct": r2(y["pct"]), "w": w,
                          "data_date": y["data_date"]})
            if y["pct"] > 0:
                up30 += 1
            elif y["pct"] < 0:
                down30 += 1
    base_note = f"QQQ持倉權重前30（僅展示前30）；權重來源 {NDX_WEIGHT_SRC}"
    if constituents:
        up = down = flat = miss = 0
        dates = []
        for t in constituents:
            y = yahoo_data.get(t)
            if y is None:
                miss += 1
                continue
            dates.append(y["data_date"])
            if y["pct"] > 0:
                up += 1
            elif y["pct"] < 0:
                down += 1
            else:
                flat += 1
        us_date = max(dates) if dates else "暫無數據"
        note = (f"{base_note}；納指100成分清單（Wikipedia List of NASDAQ-100 companies，"
                f"抓取 {now_hkt().date().isoformat()}）共{len(constituents)}隻，"
                f"{us_date} 升{up}跌{down}平{flat}（{miss}隻無數據）"
                f"——全體統計與前30格子統計分開標示，格子不覆蓋全部{len(constituents)}隻；"
                f"前30格子：升{up30}跌{down30}")
        stats = {"scope": f"納指100全體{len(constituents)}隻（Wikipedia成分清單）",
                 "up": up, "down": down, "flat": flat, "missing": miss,
                 "data_date": us_date}
    else:
        note = (f"{base_note}；成分清單抓取失敗，全體升跌統計僅計前30："
                f"升{up30}跌{down30}（統計範圍已如實標示，不代表納指100全體）")
        stats = {"scope": "僅前30（成分清單抓取失敗）", "up": up30, "down": down30}
    return top30, note, stats


def build_crypto(cg, gate):
    if cg is None:
        return [], "CoinGecko 抓取失敗，加密市值排名暫無數據"
    items = []
    for c in cg["markets"]:
        sym = (c.get("symbol") or "").lower()
        if is_stable_or_fund(c):
            continue
        code = (c.get("symbol") or "").upper()
        item = {"code": code,
                "mcap_b": r2((c.get("market_cap") or 0) / 1e9),
                "pct24h": r2(c.get("price_change_percentage_24h"))}
        pct7 = c.get("price_change_percentage_7d_in_currency")
        if pct7 is not None:
            item["pct7d"] = r2(pct7)
        if sym in GOLD_TOKEN_SYMBOLS:
            item["note"] = "黃金代幣"
        # BTC/ETH 格漲跌用 Gate 主源值（方案 §3.5）；Gate 失敗時與 watchlist 同用
        # CoinGecko 備源值並標 pct_src（M4 一致性修復，唔靜默混源）
        pair = {"BTC": "BTC_USDT", "ETH": "ETH_USDT"}.get(code)
        if pair and gate.get(pair):
            item["pct24h"] = r2(gate[pair]["change_percentage"])
            item["pct_src"] = "Gate.io"
        elif pair:
            item["pct_src"] = "CoinGecko（備源，Gate.io 抓取失敗）"
        items.append(item)
        if len(items) >= 40:
            break
    return items, None


# ---------------------------------------------------------------------------
# 熱點雷達（事實整理，只用本次抓取數據）
# ---------------------------------------------------------------------------

def heat_grade(score):
    if score is None:
        return "低"
    a = abs(score)
    if a >= 2.5:
        return "高"
    if a >= 1.2:
        return "中高"
    if a >= 0.4:
        return "中"
    return "低"


def _parts(pairs):
    """[(label, value)] -> (signal_text, max_abs) 只用有值嘅。"""
    txts, mx = [], None
    for label, v in pairs:
        if v is None:
            continue
        txts.append(f"{label} {fmt_pct(v)}")
        mx = abs(v) if mx is None else max(mx, abs(v))
    return "、".join(txts), mx


def build_hotspots(ctx):
    y = ctx["yahoo"]
    def pct(sym):
        d = y.get(sym)
        return d["pct"] if d else None
    def week(sym):
        d = y.get(sym)
        return d["week"] if d else None
    gate = ctx["gate"]
    btc24 = gate["BTC_USDT"]["change_percentage"] if gate.get("BTC_USDT") else None
    eth24 = gate["ETH_USDT"]["change_percentage"] if gate.get("ETH_USDT") else None
    us10 = ctx["us10y"]
    dxy = pct("DX-Y.NYB")
    crypto7 = ctx.get("crypto7", {})

    def themes(period):
        if period == "1d":
            f = pct
            btc_v, eth_v = btc24, eth24
            btc_lab, eth_lab = "BTC滾動24h", "ETH滾動24h"
        else:
            f = week
            btc_v, eth_v = crypto7.get("BTC"), crypto7.get("ETH")
            btc_lab, eth_lab = "BTC 7日", "ETH 7日"
        cand = []
        sig, mx = _parts([(code, f(code)) for code, _, _ in WATCH_STOCKS[:8]])
        if sig:
            cand.append(("自選股", sig, mx))
        sig, mx = _parts([("WTI", f("CL=F")), ("布倫特", f("BZ=F")),
                          ("天然氣", f("NG=F"))])
        if sig:
            cand.append(("能源", sig, mx))
        sig, mx = _parts([("金", f("GC=F")), ("銀", f("SI=F")), ("銅", f("HG=F"))])
        if sig:
            cand.append(("貴金屬與銅", sig, mx))
        if period == "1d" and us10 is not None:
            bp = us10.get("bp")
            sig = f"10年美債息 {us10['close']:.3f}%（{bp:+.1f}bp）" if bp is not None else ""
            if dxy is not None:
                sig += f"、美元指數 {fmt_pct(dxy)}"
            score = max(abs(dxy or 0), abs(bp or 0) / 10.0)
            if sig:
                cand.append(("債息與美元", sig, score))
        # 全球股市最強/最弱
        gvals = [(name, f(sym)) for _, sym, name, *_ in GLOBAL_MAP
                 if f(sym) is not None]
        if gvals:
            best = max(gvals, key=lambda x: x[1])
            worst = min(gvals, key=lambda x: x[1])
            sig = f"最強 {best[0]} {fmt_pct(best[1])}、最弱 {worst[0]} {fmt_pct(worst[1])}"
            cand.append(("全球股市", sig, max(abs(best[1]), abs(worst[1]))))
        cand.sort(key=lambda x: x[2] or 0, reverse=True)
        return [{"theme": t, "signal": s, "heat": heat_grade(mx)}
                for t, s, mx in cand[:5]]

    anomalies = []
    fng = ctx["fng"]
    ixic = pct("^IXIC")
    if fng and ixic is not None:
        if fng["value"] <= 25 and ixic > 0:
            anomalies.append(
                f"恐貪指數{fng['value']}（{fng['label']}）與納指單日{fmt_pct(ixic)}背離：情緒未跟上價格")
        elif fng["value"] >= 75 and ixic < 0:
            anomalies.append(
                f"恐貪指數{fng['value']}（{fng['label']}）與納指單日{fmt_pct(ixic)}背離：情緒仍高、價格轉弱")
    if us10 is not None and us10.get("close") is not None and us10["close"] >= 4.9:
        anomalies.append(f"10年美債息{us10['close']:.3f}%逼近5%心理關口")
    sox = pct("^SOX")
    for code, _, _ in WATCH_STOCKS:
        v = pct(code)
        if v is not None and sox is not None and abs(v) >= 5 and (v > 0) != (sox > 0):
            anomalies.append(f"{code} 單日{fmt_pct(v)}，與SOX {fmt_pct(sox)}方向背離")
    breadth = ctx["breadth"]
    spx = pct("^GSPC")
    if breadth and breadth.get("net") is not None and spx is not None:
        if spx > 0 and breadth["net"] < 0:
            anomalies.append(
                f"標普{fmt_pct(spx)}但NYSE廣度淨{breadth['net']:+d}：指數升、廣度弱")
        elif spx < 0 and breadth["net"] > 0:
            anomalies.append(
                f"標普{fmt_pct(spx)}但NYSE廣度淨{breadth['net']:+d}：指數跌、廣度抗跌")
    gold_w = week("GC=F")
    vix = pct("^VIX")
    if gold_w is not None and gold_w < 0 and vix is not None and vix > 0:
        anomalies.append(f"黃金全週{fmt_pct(gold_w)}而VIX單日{fmt_pct(vix)}：避險資產未跟隨波動上升")
    if not anomalies:
        anomalies.append("本次抓取數據未見明顯背離異常（事實整理）")

    return {
        "themes_1d": themes("1d"),
        "themes_7d": themes("7d"),
        "anomalies": anomalies[:4],
        "note": "事實整理，暫未評分（V1.0 不做量化評分；熱度為事實分級，1日/7日切換對應周期數據；僅用本次抓取數據）",
    }


# ---------------------------------------------------------------------------
# AI 七問（模板生成，每個數字嚟自本次抓取數據）
# ---------------------------------------------------------------------------

def build_seven_q(ctx):
    y = ctx["yahoo"]
    def pct(sym):
        d = y.get(sym)
        return d["pct"] if d else None
    def close(sym):
        d = y.get(sym)
        return d["close"] if d else None
    def week(sym):
        d = y.get(sym)
        return d["week"] if d else None

    ixic, ndx, spx, dji = pct("^IXIC"), pct("^NDX"), pct("^GSPC"), pct("^DJI")
    sox, vix_p, vix_c = pct("^SOX"), pct("^VIX"), close("^VIX")
    breadth = ctx["breadth"]
    b_net = breadth.get("net") if breadth else None
    b_ratio = breadth.get("ad_ratio") if breadth else None
    us10, us2 = ctx["us10y"], ctx["us2y"]
    gate, fng, cg = ctx["gate"], ctx["fng"], ctx["cg"]
    btc = gate.get("BTC_USDT")
    eth = gate.get("ETH_USDT")
    # Gate 失敗時 Q4 改用 CoinGecko 備源值（與觀察表/熱力圖同值），並標示備源
    btc_bk = eth_bk = None
    if cg and cg.get("markets"):
        for _m in cg["markets"]:
            _sym = (_m.get("symbol") or "").upper()
            if _sym == "BTC":
                btc_bk = _m
            elif _sym == "ETH":
                eth_bk = _m

    # 結論（事實規則，唔斷言未核實消息）
    if None not in (ixic, spx) and ixic > 0 and spx > 0 and (b_net or 0) > 0 and (vix_p or 0) < 0:
        verdict = "短線偏強：主要指數與市場廣度同步向上，VIX回落"
    elif None not in (ixic, spx) and ixic < 0 and spx < 0 and (b_net or 0) < 0 and (vix_p or 0) > 0:
        verdict = "短線偏弱：主要指數與市場廣度同步向下，VIX上升"
    elif None not in (ixic, spx) and ixic > 0 and spx > 0:
        verdict = "指數向上，但廣度/波動訊號未完全配合，方向待確認"
    elif None not in (ixic, spx) and ixic < 0 and spx < 0:
        verdict = "指數向下，廣度/波動訊號分歧，方向待確認"
    else:
        verdict = "主要指數方向不一致或數據不全，屬震盪/待確認格局"
    conclusion = (f"{verdict}（納指{fmt_pct(ixic)}、標普{fmt_pct(spx)}、"
                  f"VIX {vix_c:.2f}" + (f"，廣度A/D {b_ratio}" if b_ratio else "")
                  + "；事實整理，非投資建議）") if vix_c is not None else \
                 f"{verdict}（納指{fmt_pct(ixic)}、標普{fmt_pct(spx)}；事實整理，非投資建議）"

    q1 = (f"納指綜合{fmt_pct(ixic)}（全週{fmt_pct(week('^IXIC'))}）、納指100{fmt_pct(ndx)}、"
          f"標普500{fmt_pct(spx)}、道指{fmt_pct(dji)}；"
          + (f"VIX {vix_c:.2f}（{fmt_pct(vix_p)}）" if vix_c is not None else "VIX暫無數據")
          + (f"；NYSE廣度 adv {breadth['adv']} / dec {breadth['dec']}、net {b_net:+d}、"
             f"A/D {b_ratio}（衍生計算）、All-US net {breadth['allus_net']:+d}"
             if breadth and breadth.get("adv") is not None else "；市場廣度暫無數據"))

    movers = [(c, pct(c)) for c, _, _ in WATCH_STOCKS if pct(c) is not None]
    movers.sort(key=lambda x: x[1], reverse=True)
    if movers:
        lead = "、".join(f"{c} {fmt_pct(v)}" for c, v in movers[:2])
        lag = "、".join(f"{c} {fmt_pct(v)}" for c, v in movers[-2:])
        q2 = (f"觀察名單領漲：{lead}；領跌：{lag}；費城半導體SOX {fmt_pct(sox)}；"
              f"納指100全體升跌（{ctx['ndx_stats'].get('scope', '')}）："
              f"升{ctx['ndx_stats'].get('up')}跌{ctx['ndx_stats'].get('down')}")
    else:
        q2 = "觀察名單數據暫無，驅動因素待數據恢復後整理"

    risks = []
    if us10 and us10.get("close") is not None:
        risks.append(f"10年美債息{us10['close']:.3f}%（{us10['bp']:+.1f}bp）")
    if us2 and us2.get("close") is not None:
        risks.append(f"2年美債息{us2['close']:.2f}%（{us2['bp']:+.1f}bp，數據日期{us2['data_date']}）")
    if vix_c is not None:
        risks.append(f"VIX {vix_c:.2f}")
    if movers:
        risks.append(f"觀察名單最弱 {movers[-1][0]} {fmt_pct(movers[-1][1])}")
    if b_ratio is not None and b_ratio < 1:
        risks.append(f"廣度A/D {b_ratio} 低於1，跌家多於升家")
    q3 = "；".join(risks) if risks else "風險指標暫無數據"

    crypto_parts = []
    if btc:
        crypto_parts.append(f"BTC滾動24h {fmt_pct(btc['change_percentage'])}至{btc['last']:,.0f}")
    elif btc_bk:
        crypto_parts.append(f"BTC滾動24h {fmt_pct(btc_bk.get('price_change_percentage_24h'))}"
                            f"至{btc_bk['current_price']:,.0f}（CoinGecko備源，Gate.io抓取失敗）")
    if eth:
        crypto_parts.append(f"ETH滾動24h {fmt_pct(eth['change_percentage'])}至{eth['last']:,.0f}")
    elif eth_bk:
        crypto_parts.append(f"ETH滾動24h {fmt_pct(eth_bk.get('price_change_percentage_24h'))}"
                            f"至{eth_bk['current_price']:,.0f}（CoinGecko備源，Gate.io抓取失敗）")
    if fng:
        crypto_parts.append(f"恐貪指數{fng['value']}（{fng['label']}）")
    if cg and cg.get("btc_dom") is not None:
        crypto_parts.append(f"BTC市佔率{cg['btc_dom']:.2f}%、總市值"
                            f"{cg['total_mcap_usd'] / 1e12:.2f}萬億美元（24h {fmt_pct(cg.get('mcap_chg24'))}）")
    etf = ctx["etf"]
    if etf:
        direction = "淨流入" if etf["net_m"] > 0 else "淨流出"
        _man = "（人手錄入）" if etf.get("manual") else ("（TFTC 備源）" if etf.get("tftc") else "")
        crypto_parts.append(f"BTC ETF {etf['data_date']} {direction}{abs(etf['net_m']):.1f}百萬美元{_man}")
    else:
        crypto_parts.append("BTC ETF資金流暫無數據（Farside抓取失敗）")
    q4 = "；".join(crypto_parts) if crypto_parts else "加密數據暫無"

    gvals = [(name, pct(sym)) for _, sym, name, *_ in GLOBAL_MAP if pct(sym) is not None]
    if gvals:
        best = max(gvals, key=lambda x: x[1])
        worst = min(gvals, key=lambda x: x[1])
        q5 = (f"全球最強 {best[0]} {fmt_pct(best[1])}、最弱 {worst[0]} {fmt_pct(worst[1])}；"
              f"日經{fmt_pct(pct('^N225'))}、恒指{fmt_pct(pct('^HSI'))}、DAX{fmt_pct(pct('^GDAXI'))}；"
              f"美元指數{fmt_pct(pct('DX-Y.NYB'))}、黃金{fmt_pct(pct('GC=F'))}")
    else:
        q5 = "全球指數數據暫無"

    watch = []
    if close("^IXIC") is not None:
        watch.append(f"納指{close('^IXIC'):,.0f}附近得失")
    if us10 and us10.get("close") is not None:
        watch.append(f"10年息{us10['close']:.3f}%與5%關口距離")
    if vix_c is not None:
        watch.append(f"VIX {vix_c:.2f}與20水平")
    if close("^SOX") is not None:
        watch.append(f"SOX {close('^SOX'):,.0f}走勢")
    if btc:
        watch.append(f"BTC {btc['last']:,.0f}滾動24h方向")
    q6 = "；".join(watch) if watch else "監察點待數據恢復"

    q7 = (f"事實框架：{verdict}；以廣度（A/D {b_ratio if b_ratio else '暫無'}）、"
          f"VIX（{vix_c:.2f}）與10年息（{us10['close']:.3f}%）三項是否同向作確認，"
          "訊號分歧時降低結論強度（非投資建議）") if (vix_c is not None and us10 and us10.get("close") is not None) \
        else f"事實框架：{verdict}；數據不全時不作方向結論（非投資建議）"

    return {"conclusion": conclusion, "q1_market_state": q1, "q2_drivers": q2,
            "q3_risks": q3, "q4_crypto": q4, "q5_global": q5,
            "q6_watch": q6, "q7_action_frame": q7}


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

BP_DEFINITION = ("債息 close/prev_close 以「百分数值」儲存（4.81 代表 4.81%）；"
                 "change_bp=(close−prev_close)×100；例：4.81%−4.71%=0.10 個百分點=10bp。"
                 "若來源以小數儲存（0.0481），須先×100 轉百分数值再計算，避免 100 倍錯誤。")
GLOBAL_WEIGHT_NOTE = ("全球熱力圖面積為重要性分檔（人工設定），並非市值權重/指數成分權重；"
                      "分檔依據：核心市場（美國主要指數）一檔、主要發達市場二檔、亞洲主要市場三檔、"
                      "新興/主題四檔；面積只表達展示優先級，不可解讀為漲跌貢獻")
FALLBACK_NOTE = ("備源口徑：Finnhub 僅在可提供同一交易日、常規交易時段收市口徑字段時作備用；"
                 "盤中 snapshot 不得當收市價/成交量。無可比字段時顯示「暫無數據／來源切換」，"
                 "不以盤中值冒充收市值。FRED DGS2 後備切換規則見方案§4：連續兩次抓取失敗或"
                 "滯後逾3個工作日才切換美國財政部 par，醒目標明來源切換，FRED 恢復後切回。")


def main():
    global SIMULATE_FAIL, TEST_MODE
    ap = argparse.ArgumentParser(description="金融駕駛艙 M3 數據抓取")
    ap.add_argument("--simulate-fail", choices=SOURCES, default=None,
                    help="模擬指定數據源失敗（異常測試用）")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="輸出 JSON 路徑")
    ap.add_argument("--state", default=str(DEFAULT_STATE), help="fetch-state.json 路徑")
    args = ap.parse_args()
    SIMULATE_FAIL = args.simulate_fail
    TEST_MODE = (SIMULATE_FAIL is not None
                 or os.environ.get("PANEL_TEST_MODE") == "1")
    # B 守衛（GPT M5 關閉裁決 B 條件，2026-12-19）：測試模式必須顯式指定
    # 非正式 --out，且不得使用正式狀態檔；否則在任何抓取前中止，
    # 防止環境變數/參數誤設將測試數據寫入正式 panel-data-live.json。
    if TEST_MODE:
        if ("--out" not in sys.argv
                or Path(args.out).resolve() == DEFAULT_OUT.resolve()):
            print("[guard] ERROR: test mode requires explicit --out to a "
                  "non-production file; abort (no fetch performed)",
                  file=sys.stderr)
            sys.exit(6)
        if ("--state" in sys.argv
                and Path(args.state).resolve() == DEFAULT_STATE.resolve()):
            print("[guard] ERROR: test mode must not use the production "
                  "state file; abort (no fetch performed)", file=sys.stderr)
            sys.exit(6)
        print(f"[guard] TEST MODE active (simulate_fail={SIMULATE_FAIL}); "
              f"out={args.out}; switch log={switch_log_path().name}",
              file=sys.stderr)
    # 測試模式狀態隔離：未顯式指定 --state 時改用 fetch-state.test.json，
    # 注入測試唔得改寫正式狀態（M5 裁決 B 修正）
    state_path = args.state
    if TEST_MODE and "--state" not in sys.argv:
        state_path = str(BASE_DIR / "fetch-state.test.json")

    tracker = StatusTracker(state_path)
    fetched_hkt = now_hkt()
    gate_time_str = f"{fmt_hkt(fetched_hkt)}（{now_utc().strftime('%H:%M')} UTC）"

    # --- Yahoo：收集所有需要嘅 symbol ---
    symbols = set()
    for _, s, _ in KEY_YAHOO:
        symbols.add(s)
    symbols.add("^TNX")
    symbols.add("^FVX")
    symbols.add("^DJI")
    for c, _, _ in WATCH_STOCKS:
        symbols.add(c)
    for _, s, *_ in GLOBAL_MAP:
        symbols.add(s)
    for _, s, *_ in COMMODITY_MAP:
        symbols.add(s)
    for c, _ in NDX_TOP30_WEIGHTS:
        symbols.add(c)

    # --- 納指100成分清單（先抓，symbol 併入 Yahoo 批次）---
    constituents = None
    try:
        constituents = fetch_ndx_constituents()
        tracker.record("ndx_constituents", True,
                       detail=f"Wikipedia成分表 {len(constituents)} 隻")
        symbols.update(constituents)
    except Exception as e:
        tracker.record("ndx_constituents", False, error=f"{type(e).__name__} {e}")

    # --- TradingView 主源批量預抓，Yahoo 備源/補充 ---
    tv_ok_count, tv_err = tv_prefetch(symbols)
    yahoo_spark_prefetch(symbols)
    yahoo_raw, yahoo_failed = {}, []
    for sym in sorted(symbols):
        y = yahoo_try(sym, yahoo_failed)
        if y is not None:
            yahoo_raw[sym] = y
    yahoo_data = {}
    for sym in symbols:
        merged = merge_tv_yahoo(sym, yahoo_raw.get(sym))
        if merged is not None:
            yahoo_data[sym] = merged
    core_ok = "^IXIC" in yahoo_data
    tv_core_ok = "^IXIC" in _tv_cache
    tracker.record(
        "tradingview", tv_core_ok and tv_ok_count > 0,
        error=(tv_err if not tv_core_ok else None),
        detail=(f"主源成功 {tv_ok_count}/{len(symbols)} 個 symbol"
                + (f"；批次錯誤: {tv_err}" if tv_err else "")
                + "；缺失 symbol 自動跌 Yahoo 備源"),
        data_date=(yahoo_data["^IXIC"]["data_date"] if core_ok else None))

    # --- 市值：TradingView 主源，Yahoo quoteSummary 只補缺 ---
    mcaps, mcap_src_map = {}, {}
    for c, _, _ in WATCH_STOCKS:
        tv = _tv_cache.get(c)
        if tv and tv.get("mcap"):
            mcaps[c] = tv["mcap"]; mcap_src_map[c] = "tradingview"
    mcap_detail = f"；市值 TradingView 成功 {len(mcaps)}/{len(WATCH_STOCKS)} 隻"
    _mcap_missing = [c for c, _, _ in WATCH_STOCKS if c not in mcaps]
    if _mcap_missing:
        try:
            _ym = fetch_yahoo_mcaps(_mcap_missing)
            for c, v in _ym.items():
                mcaps[c] = v; mcap_src_map[c] = "yahoo"
            mcap_detail += f"，Yahoo備源補 {len(_ym)}/{len(_mcap_missing)} 隻"
        except Exception as e:
            mcap_detail += (f"，Yahoo備源市值失敗（{type(e).__name__} {e}），"
                            "缺失退回 v3 靜態市值")
    mcaps["_src"] = mcap_src_map

    tracker.record(
        "yahoo", core_ok and len(yahoo_raw) > 0,
        error=(None if yahoo_raw else "Yahoo備源全部失敗（TradingView主源續行）"),
        detail=f"備源/補充成功 {len(yahoo_raw)}/{len(symbols)} 個 symbol"
               + (f"；失敗: {'; '.join(yahoo_failed[:8])}" if yahoo_failed else "")
               + mcap_detail,
        data_date=(yahoo_data["^IXIC"]["data_date"] if core_ok else None))

    # --- 其他源（逐源 try/except）---
    us2y_item = build_us2y(tracker)
    breadth_item = build_breadth(tracker)

    gate = {}
    gate_errors = []
    for pair in ("BTC_USDT", "ETH_USDT"):
        try:
            gate[pair] = fetch_gate(pair)
        except Exception as e:
            gate_errors.append(f"{pair}: {type(e).__name__} {e}")
    tracker.record("gateio", bool(gate),
                   error="; ".join(gate_errors) if gate_errors else None,
                   detail=f"成功 {len(gate)}/2 個交易對")

    cg = None
    try:
        cg = fetch_coingecko()
        tracker.record("coingecko", True,
                       detail=f"markets {len(cg['markets'])} 隻，快照 {cg['snapshot_utc']} UTC")
    except Exception as e:
        tracker.record("coingecko", False, error=f"{type(e).__name__} {e}")
    cg_snapshot = cg["snapshot_utc"] if cg else "暫無數據"
    cg_by_symbol = {}
    crypto7 = {}
    if cg:
        for c in cg["markets"]:
            cg_by_symbol[(c.get("symbol") or "").lower()] = c
            if c.get("price_change_percentage_7d_in_currency") is not None:
                crypto7[(c.get("symbol") or "").upper()] = c["price_change_percentage_7d_in_currency"]

    fng = None
    try:
        fng = fetch_fng()
        tracker.record("alternative_me", True, data_date=fng["data_date"])
    except Exception as e:
        tracker.record("alternative_me", False, error=f"{type(e).__name__} {e}")

    etf = None
    try:
        etf = fetch_etf_flow()
        if etf.get("manual"):
            tracker.record(
                "farside", True, data_date=etf["data_date"],
                detail=(f"Farside 直連失敗（{etf.get('direct_error')}），經人手錄入流程取得"
                        f"（讀表 {etf.get('fetched_at')}，來源 {etf.get('source_url')}）"))
        elif etf.get("tftc"):
            tracker.record(
                "farside", True, data_date=etf["data_date"],
                detail=(f"Farside 直連失敗（{etf.get('direct_error')}），改 TFTC 自動備源"
                        f"（Data provided by SoSoValue，抓取 {etf.get('fetched_at')}）"))
        else:
            tracker.record("farside", True, data_date=etf["data_date"],
                           detail="Farside 直連解析成功")
    except Exception as e:
        tracker.record("farside", False, error=f"{type(e).__name__} {e}")

    news_items = []
    try:
        news_items, nmeta = fetch_news()
        tracker.record("news_rss", nmeta["rss_ok"],
                       detail=(f"RSS {nmeta['rss_count']} 條（已翻譯 {nmeta['translated_count']} 條）"
                               + (f"；部分 feed 失敗: {'; '.join(nmeta['rss_errors'])}" if nmeta["rss_errors"] else "")
                               + (f"；{nmeta['trans_err']}" if nmeta["trans_err"] else "")),
                       error=None if nmeta["rss_ok"] else "; ".join(nmeta["rss_errors"]))
        tracker.record("jin10_news", nmeta["jin10_ok"],
                       detail=f"金十 {nmeta['jin10_count']} 條" + (f"；部分呼叫失敗: {'; '.join(nmeta['jin10_errors'])}" if nmeta["jin10_errors"] else ""),
                       error=None if nmeta["jin10_ok"] else "; ".join(nmeta["jin10_errors"]))
    except Exception as e:
        tracker.record("news_rss", False, error=f"{type(e).__name__} {e}")
        tracker.record("jin10_news", False, error=f"{type(e).__name__} {e}")

    # --- 組裝各節 ---
    key_indicators = build_key_indicators(yahoo_data, us2y_item, breadth_item,
                                          fng, cg, etf, cg_snapshot)
    us10y_item = next((i for i in key_indicators if i["code"] == "US10Y"), None)
    watchlist = build_watchlist(yahoo_data, gate, cg_by_symbol,
                                gate_time_str, cg_snapshot, mcaps=mcaps)
    global_indices = build_global(yahoo_data)
    commodities, commodities_note = build_commodities(yahoo_data)
    ndx_top30, ndx_note, ndx_stats = build_ndx(yahoo_data, constituents, tracker)
    crypto_top40, crypto_err = build_crypto(cg, gate)

    if cg:
        _gate_ok = bool(gate.get("BTC_USDT") and gate.get("ETH_USDT"))
        _price_src_txt = (f"現貨價格與滾動24h漲跌主源 Gate.io（{gate_time_str}，BTC/ETH 全頁統一此值）"
                          if _gate_ok else
                          f"Gate.io 本次抓取失敗，BTC/ETH 價格與滾動24h漲跌改用 CoinGecko 備源"
                          f"（快照 {cg_snapshot} UTC，全頁統一備源值並標示）")
        crypto_note = (f"{_price_src_txt}；"
                       f"總市值、BTC占比與前40排名 CoinGecko 快照 {cg_snapshot} UTC"
                       f"（剔除穩定幣及代幣化基金，實際列示{len(crypto_top40)}隻）；"
                       "兩數據集抓取時間不同，分開標示，不偽裝同一時點")
    else:
        crypto_note = f"CoinGecko 抓取失敗，市值排名暫無數據；Gate.io 現貨抓取時間 {gate_time_str}"

    ctx = {"yahoo": yahoo_data, "gate": gate, "fng": fng, "cg": cg,
           "us10y": us10y_item, "us2y": us2y_item, "breadth": breadth_item,
           "etf": etf, "ndx_stats": ndx_stats, "crypto7": crypto7}
    hotspots = build_hotspots(ctx)
    seven_q = build_seven_q(ctx)

    us_close = yahoo_data["^IXIC"]["data_date"] if core_ok else None
    out = {
        "ai_seven_q": seven_q,
        "asof": {
            "us_close": us_close,
            "crypto_gate": f"Gate.io {gate_time_str}",
            "crypto_mcap_snapshot": f"CoinGecko {cg_snapshot} UTC" if cg else "CoinGecko 暫無數據",
            "fetched": fmt_hkt(fetched_hkt),
        },
        "commodities": commodities,
        "commodities_note": commodities_note,
        "crypto_note": crypto_note,
        "crypto_top40_ex_stable": crypto_top40,
        "global_indices": global_indices,
        "hotspots": hotspots,
        "key_indicators": key_indicators,
        "ndx_note": ndx_note,
        "ndx_top30": ndx_top30,
        "news": news_items,
        "watchlist": watchlist,
        "global_weight_note": GLOBAL_WEIGHT_NOTE,
        "fallback_note": FALLBACK_NOTE,
        "bp_definition": BP_DEFINITION,
        "status": tracker.status,
    }

    out_path = Path(args.out)
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=1),
                        encoding="utf-8")
    tracker.save()

    # --- 摘要輸出 ---
    print(f"輸出: {out_path}")
    for src in SOURCES:
        st = tracker.status.get(src, {})
        mark = "OK " if st.get("ok") else "FAIL"
        extra = st.get("detail") or st.get("error") or ""
        print(f"  [{mark}] {src}: {extra}")
    print(f"美股數據日期: {us_close}；抓取時間: {fmt_hkt(fetched_hkt)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
