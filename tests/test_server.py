#!/usr/bin/env python3
"""Live + unit tests for WorkBuddy public-robot demo (post-review fixes)."""
import json, os, subprocess, sys, time, urllib.request, urllib.error
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("MAX_CACHE_ENTRIES", "8")
os.environ.setdefault("MAX_LIMITER_ENTRIES", "16")
import server

fails = []
def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f" {detail}" if detail else ""))
    if not cond: fails.append(name)

# unit: cache bounded
c = server.MemoryCache()
for i in range(50):
    c.get_or_fetch(f"k{i}", 600, lambda i=i: i)
check("cache bounded", len(c._data) <= server.MAX_CACHE_ENTRIES, f"len={len(c._data)} cap={server.MAX_CACHE_ENTRIES}")

# unit: limiter IPv6 /64 bucket + bounded
check("ipv6 /64 bucket", server.RateLimiter.bucket("2001:db8:1:2::1") == server.RateLimiter.bucket("2001:db8:1:2:ffff::9"))
lim = server.RateLimiter(2)
check("limiter allows then blocks", lim.check("1.2.3.4")[0] and lim.check("1.2.3.4")[0] and not lim.check("1.2.3.4")[0])
lim2 = server.RateLimiter(100)
for i in range(100):
    lim2.check(f"10.0.{i}.1")
check("limiter bounded fail-closed", len(lim2._counts) <= server.MAX_LIMITER_ENTRIES, f"len={len(lim2._counts)}")

# unit: global limiter
g = server.GlobalLimiter(2)
check("global limiter", g.check() and g.check() and not g.check())

# unit: defensive weather parsing (short daily lists must not IndexError)
orig = server.http_get_json
server.CACHE._data.clear()
server.http_get_json = lambda url, timeout=8: {"current": {"temperature_2m": 1}, "daily": {"time": ["2026-01-01", "2026-01-02"], "temperature_2m_max": [5], "temperature_2m_min": []}}
try:
    w = server.handle_weather({"city": ["北京"]})
    check("weather short lists no crash", w["daily"][1]["max"] is None and w["daily"][0]["min"] is None)
except Exception as e:
    check("weather short lists no crash", False, repr(e))
server.http_get_json = lambda url, timeout=8: ["not", "a", "dict"]
server.CACHE._data.clear()
try:
    server.handle_weather({"city": ["上海"]}); check("weather non-dict 502", False)
except server.ResponseError as e:
    check("weather non-dict 502", e.status == 502)
server.http_get_json = orig
server.CACHE._data.clear()

# live server
env = dict(os.environ, PORT="18765", RATE_LIMIT_PER_DAY="5", GLOBAL_RATE_LIMIT_PER_DAY="100", TRUST_PROXY="1")
proc = subprocess.Popen([sys.executable, "server.py"], cwd=os.path.join(os.path.dirname(__file__), ".."),
                        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
def req(path, method="GET", body=None, headers=None):
    r = urllib.request.Request("http://127.0.0.1:18765" + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try: return e.code, json.loads(raw or "{}")
        except ValueError: return e.code, {"raw": raw[:200]}
try:
    for _ in range(50):
        try:
            s, d = req("/api/health"); break
        except Exception:
            time.sleep(0.2)
    check("health 200", s == 200 and d.get("status") == "ok", str(d)[:120])
    s, d = req("/api/weather?city=" + urllib.request.quote("香港"))
    check("weather live HK", s == 200 and d.get("current", {}).get("temperature") is not None, str(d.get("current"))[:120])
    s, d = req("/api/holidays?region=hk&year=2026")
    check("holidays hk live", s == 200 and len(d.get("holidays", [])) > 0, f"n={len(d.get('holidays',[]))}")
    s, d = req("/api/holidays?region=cn&year=2026")
    check("holidays cn live/fallback", s == 200 and len(d.get("holidays", [])) > 0, f"n={len(d.get('holidays',[]))} fallback={d.get('fallback')}")
    s, d = req("/api/chat", "POST", {"message": "hello"})
    check("chat placeholder honest", s == 200 and d.get("mode") == "placeholder")
    s, d = req("/api/translate", "POST", {"text": "hello", "target": "zh"}, headers={"X-Forwarded-For": "198.51.100.20"})
    check("translate phrase", s == 200 and d.get("translated") == "你好", str(d)[:120])
    # 5 used above (health+weather+2 holidays+chat) ... translate is 6th -> may already 429; handle either
    # XFF spoof: varying first entry, same rightmost -> same bucket, must hit limit
    codes = []
    for i in range(8):
        s, d = req("/api/weather?city=" + urllib.request.quote("香港"), headers={"X-Forwarded-For": f"9.9.9.{i}, 203.0.113.7"})
        codes.append(s)
    check("xff spoof cannot bypass (429 seen)", 429 in codes, str(codes))
    s, d = req("/api/chat", "POST", {"message": "hi", "history": [{"role": "assistant", "content": "x" * 5000}]}, headers={"X-Forwarded-For": "198.51.100.30"})
    check("long history truncated not 400", s == 200, str(s))
    s, d = req("/api/nope", headers={"X-Forwarded-For": "198.51.100.9"})
    check("404 api", s == 404, str(s))
    s, d = req("/api/chat", "POST", {"message": ""}, headers={"X-Forwarded-For": "198.51.100.10"})
    check("400 empty message", s == 400, str(s))
    # static + traversal
    try:
        with urllib.request.urlopen("http://127.0.0.1:18765/", timeout=5) as resp:
            html = resp.read().decode()
        check("index served", "data-region=\"cn\"" in html)
    except Exception as e:
        check("index served", False, repr(e))
    try:
        urllib.request.urlopen("http://127.0.0.1:18765/../server.py", timeout=5)
        check("traversal blocked", False)
    except urllib.error.HTTPError as e:
        check("traversal blocked", e.code in (400, 403, 404), str(e.code))
    except Exception:
        check("traversal blocked", True)
finally:
    proc.terminate()
    try: proc.wait(timeout=5)
    except Exception: proc.kill()

print("RESULT", "ALL PASS" if not fails else f"FAILURES {fails}")
sys.exit(1 if fails else 0)
