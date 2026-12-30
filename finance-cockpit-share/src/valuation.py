"""30x valuation screening candidate (pure stdlib, VM-side compute).

Screening only, never investment advice.  A green/screen-trigger result is
only produced for a leg whose inputs are finite numbers, carry per-field
provenance (source + as_of + delay, not stale), and -- for the PE leg and
the 30x target price -- whose currency/share-count/EPS basis the caller has
verified (same currency and share basis, normalised EPS without one-off
distortion, current forecast).  Missing data is reported as missing, never
as a loss.  Bad rows degrade individually; assess()/assess_batch() never
raise on bad input values.
"""
import math
from datetime import date, datetime
from decimal import Decimal

VERSION = "valuation-candidate-20261229-r6"
MAX_AS_OF_AGE_DAYS = 10
THRESHOLD = 30.0
DISCLAIMER = "30x只係篩選規則，唔係投資建議"
TARGET_FORMULA = "30 × Forward EPS（須同幣種、同股本口徑、EPS已正常化）"
EV_NOTE = "EV腳只做篩選標籤；缺淨債務/股數，唔推目標價"

_FIELDS = ("price", "fwd_eps", "ev_ebitda", "ps")
_ASSESS_KEYS = {
    "price", "fwd_eps", "ev_ebitda", "ps", "source", "as_of", "delay",
    "stale", "provenance", "basis_verified", "generated_at",
    "pe_percentile", "pe_percentile_sample_days",
}


def _finite_number(value):
    """Return float(value) for a real finite number, else None.

    bool, str, None, NaN and +/-Inf are rejected (not parsed, not coerced).
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        value = float(value)
    if not isinstance(value, (int, float)):
        return None
    out = float(value)
    return out if math.isfinite(out) else None


def _parse_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _prov_ok(entry, generated_date=None):
    """Provenance: source + ISO as_of + delay, not stale, not too old."""
    if not isinstance(entry, dict):
        return False
    if entry.get("stale") not in (False, None):
        return False
    for key in ("source", "delay"):
        val = entry.get(key)
        if not isinstance(val, str) or not val.strip():
            return False
    if entry.get("as_of") is None:
        return False
    as_of_date = _parse_date(entry.get("as_of"))
    if as_of_date is None:
        return False
    if generated_date is not None:
        age = (generated_date - as_of_date).days
        if age < 0 or age > MAX_AS_OF_AGE_DAYS:
            return False
    return True


def _round(value, digits):
    if value is None or not math.isfinite(value):
        return None
    return round(value, digits)


def assess(price, fwd_eps=None, ev_ebitda=None, ps=None, *,
           source=None, as_of=None, delay=None, stale=False,
           provenance=None, basis_verified=False, generated_at=None,
           pe_percentile=None, pe_percentile_sample_days=0):
    errors, missing, invalid, notes = [], [], [], []
    raw = {"price": price, "fwd_eps": fwd_eps,
           "ev_ebitda": ev_ebitda, "ps": ps}
    num = {}
    for field in _FIELDS:
        if raw[field] is None:
            missing.append(field)
            num[field] = None
            continue
        val = _finite_number(raw[field])
        if val is None:
            invalid.append(field)
            errors.append("%s非有限數字（拒bool/字串/NaN/Inf）" % field)
        num[field] = val
    if raw["price"] is None:
        errors.append("price缺失")
    if num["price"] is not None and num["price"] <= 0:
        invalid.append("price")
        errors.append("price必須>0")
        num["price"] = None
    if num["ps"] is not None and num["ps"] <= 0:
        invalid.append("ps")
        errors.append("ps必須>0")
        num["ps"] = None
    price_v, eps_v, ev_v = num["price"], num["fwd_eps"], num["ev_ebitda"]

    # Per-field provenance; top-level source/as_of/delay is the default.
    default_entry = {"source": source, "as_of": as_of,
                     "delay": delay, "stale": stale not in (False, None)}
    prov_in = provenance if isinstance(provenance, dict) else {}
    if provenance is not None and not isinstance(provenance, dict):
        errors.append("provenance必須係dict")
    generated_date = _parse_date(generated_at)
    generated_ok = generated_date is not None
    prov, prov_ok = {}, {}
    for field in _FIELDS:
        entry = prov_in.get(field, default_entry)
        if isinstance(entry, dict):
            as_of_v = entry.get("as_of")
            prov[field] = {
                "source": entry.get("source")
                if isinstance(entry.get("source"), str) else None,
                "as_of": as_of_v.isoformat()
                if isinstance(as_of_v, (date, datetime))
                else as_of_v if isinstance(as_of_v, str) else None,
                "delay": entry.get("delay")
                if isinstance(entry.get("delay"), str) else None,
                "stale": entry.get("stale") not in (False, None),
            }
        else:
            prov[field] = None
        prov_ok[field] = _prov_ok(entry, generated_date)
    # Row-level: any present field with bad provenance greys the whole row.
    top_stale = stale not in (False, None)
    row_prov_bad = [f for f in _FIELDS
                    if raw[f] is not None and not prov_ok[f]]
    if top_stale:
        row_prov_bad = sorted(set(row_prov_bad) | {
            f for f in _FIELDS if raw[f] is not None})

    reasons = []
    if not generated_ok:
        reasons.append("缺/無效generated_at（成品生成時間，須ISO日期時間）")
    if row_prov_bad:
        reasons.append("逐欄來源/日期/延遲缺失、過期或太舊：%s"
                       % ",".join(row_prov_bad))
    basis_ok = basis_verified is True
    if not basis_ok:
        reasons.append("幣種/股本/EPS口徑未核實（basis_verified唔係True）")

    # PE leg (unrounded threshold comparison).
    pe_raw = None
    if price_v is not None and eps_v is not None and eps_v > 0:
        try:
            pe_raw = price_v / eps_v
        except OverflowError:
            pe_raw = None
        if pe_raw is not None and not math.isfinite(pe_raw):
            pe_raw = None
            errors.append("fwd_pe計算溢出，唔出數字")
            notes.append("PE極大（溢出），視為高於門檻")
    pe_candidate = pe_raw is not None and pe_raw < THRESHOLD \
        and not math.isclose(pe_raw, THRESHOLD, rel_tol=1e-9, abs_tol=1e-9)
    pe_verified = bool(pe_candidate and not row_prov_bad
                       and basis_ok and generated_ok)

    # EV leg: label only, never a target price.
    ev_candidate = ev_v is not None and 0 < ev_v < THRESHOLD \
        and not math.isclose(ev_v, THRESHOLD, rel_tol=1e-9, abs_tol=1e-9)
    ev_verified = bool(ev_candidate and not row_prov_bad
                       and basis_ok and generated_ok)


    trigger_legs = (["PE"] if pe_verified else []) + \
                   (["EV"] if ev_verified else [])
    candidate_legs = (["PE"] if pe_candidate else []) + \
                     (["EV"] if ev_candidate else [])
    # Any invalid key field (price/EPS/EV) greys the whole row: dirty data
    # in one leg must not let the other leg show green.
    key_invalid = bool({"price", "fwd_eps", "ev_ebitda"} & set(invalid))
    screen_trigger = bool(trigger_legs) and price_v is not None \
        and not key_invalid
    if not screen_trigger:
        trigger_legs = []

    # 30x target only on a verified PE basis; unrounded arithmetic.
    target_raw = None
    target_suppressed = None
    if price_v is None:
        target_suppressed = "價格缺失/無效，唔出目標價"
    elif eps_v is None:
        target_suppressed = "Forward EPS缺數/無效，唔出目標價"
    elif eps_v <= 0:
        target_suppressed = "Forward EPS非正，30x目標價不適用"
    elif not basis_ok:
        target_suppressed = "幣種/ADR/拆股/EPS一次性或週期口徑未核實，抑制目標價"
    elif row_prov_bad:
        target_suppressed = "逐欄來源/日期/延遲缺失、過期或太舊，抑制目標價"
    elif not generated_ok:
        target_suppressed = "缺generated_at，抑制目標價"
    else:
        target_raw = THRESHOLD * eps_v
        if not math.isfinite(target_raw):
            target_raw = None
            target_suppressed = "目標價計算溢出，唔出數字"
    drop_pct = growth_pct = None
    if target_raw is not None and pe_raw is not None and pe_raw > THRESHOLD:
        drop_pct = _round((1 - target_raw / price_v) * 100, 1)
        growth_pct = _round((pe_raw / THRESHOLD - 1) * 100, 1)

    # Historical percentile only with its sample size (Saber condition).
    pct_v = _finite_number(pe_percentile) if pe_percentile is not None else None
    days_v = pe_percentile_sample_days
    if isinstance(days_v, bool) or not isinstance(days_v, int) or days_v < 0:
        errors.append("pe_percentile_sample_days必須係非負整數")
        days_v = 0
    if pct_v is not None and not (0 <= pct_v <= 100):
        errors.append("pe_percentile必須喺0-100")
        pct_v = None
    if pct_v is not None and days_v == 0:
        pct_v = None
        notes.append("歷史分位缺樣本日數，抑制顯示（累積中）")

    eps_missing = eps_v is None
    ev_missing = ev_v is None
    eps_nonpos = eps_v is not None and eps_v <= 0
    ev_nonpos = ev_v is not None and ev_v <= 0
    at_threshold = []
    if pe_raw is not None and math.isclose(pe_raw, THRESHOLD, rel_tol=1e-9, abs_tol=1e-9):
        at_threshold.append("PE")
    if ev_v is not None and math.isclose(ev_v, THRESHOLD, rel_tol=1e-9, abs_tol=1e-9):
        at_threshold.append("EV")

    if price_v is None:
        status = "數據無效（未核實）：價格缺失/非數字/非有限/≤0，唔俾篩選燈"
    elif screen_trigger:
        legs = "+".join("%s腳" % leg for leg in trigger_legs)
        status = "篩選觸發：%s（%s）" % (legs, DISCLAIMER)
        if eps_nonpos and "EV" in trigger_legs:
            notes.append("EPS非正，PE不適用；只係EV腳觸發")
        if pe_raw is not None and pe_raw >= THRESHOLD and "EV" in trigger_legs:
            notes.append("PE腳未觸發（≥30），只係EV腳觸發")
        if ev_v is not None and ev_v >= THRESHOLD and "PE" in trigger_legs:
            notes.append("EV腳未觸發（≥30），只係PE腳觸發")
        if eps_missing and "EV" in trigger_legs:
            notes.append("EPS缺數，只係EV腳觸發")
        if ev_missing and "PE" in trigger_legs:
            notes.append("EV缺數，只係PE腳觸發")
    elif candidate_legs:
        legs = "+".join("%s腳" % leg for leg in candidate_legs)
        why = "有欄位數據無效" if key_invalid else \
            "來源/日期/延遲、過期、口徑或生成時間未齊"
        status = ("未核實：%s數值<30，但%s，唔俾綠燈（%s）"
                  % (legs, why, DISCLAIMER))
    elif eps_missing and ev_missing:
        if invalid:
            status = "數據無效/缺數（未核實，唔係虧損）：EPS同EV都冇可用數字"
        else:
            status = "缺數（未核實，唔係虧損）：Forward EPS同EV/EBITDA都冇"
    elif eps_nonpos and ev_nonpos:
        status = "30x不適用（虧損/負EBITDA，睇P/S；篩選標籤，唔係建議）"
    elif eps_nonpos and ev_missing:
        status = "EPS非正，EV缺數/無效（另一腳缺數，唔斷言負EBITDA）"
    elif ev_nonpos and eps_missing:
        status = "EV非正，EPS缺數/無效（另一腳缺數，唔斷言虧損）"
    elif at_threshold:
        legs = "+".join("%s腳" % leg for leg in at_threshold)
        status = "剛好30x門檻：%s=30，未觸發<30（篩選標籤，唔係建議）" % legs
    else:
        status = "未觸發30x篩選（可用腳數值≥30；%s）" % DISCLAIMER
        if ev_nonpos:
            notes.append("EV非正，EV腳不適用")
        if eps_nonpos:
            notes.append("EPS非正，PE腳不適用")

    # Row-level verification: present fields need provenance, the PE basis
    # must be verified when EPS is positive, and the finished row needs a
    # generation time.  Anything else is grey/unverified, no red/green.
    data_verified = bool(
        not key_invalid and not row_prov_bad and basis_ok
        and price_v is not None and generated_ok
        and (eps_v is not None or ev_v is not None))
    if not data_verified and "未核實" not in status \
            and not screen_trigger:
        status = "未核實（灰色，唔俾紅綠燈）：" + status
    # Top-level source/as_of/delay echo the per-field provenance when the
    # caller supplied only per-field entries and they agree.
    # Top-level echo derives only from the normalised per-field provenance
    # that actually passed the gate; raw caller values never leak through.
    top = {}
    for key in ("source", "as_of", "delay"):
        values = {prov[f].get(key) for f in _FIELDS
                  if raw[f] is not None and isinstance(prov[f], dict)
                  and isinstance(prov[f].get(key), str)
                  and prov[f].get(key).strip()}
        top[key] = values.pop() if len(values) == 1 else None

    return {
        "version": VERSION,
        "generated_at": (generated_at.isoformat()
                         if isinstance(generated_at, (date, datetime))
                         else generated_at if generated_ok else None),
        "price": price_v,
        "fwd_eps": eps_v,
        "fwd_pe": _round(pe_raw, 2),
        "target_30x": _round(target_raw, 2),
        "target_30x_formula": TARGET_FORMULA,
        "target_suppressed_reason": target_suppressed,
        "drop_pct_to_30x": drop_pct,
        "eps_growth_needed_pct": growth_pct,
        "ev_ebitda": ev_v,
        "ev_note": EV_NOTE,
        "ps": num["ps"],
        "status": status,
        "screen_trigger": screen_trigger,
        "trigger_legs": trigger_legs,
        "candidate_legs": candidate_legs,
        "verified": data_verified,
        "verification_reasons": reasons,
        "provenance": prov,
        "source": top["source"],
        "as_of": top["as_of"],
        "delay": top["delay"],
        "stale": bool(stale not in (False, None) or any(
            isinstance(prov[f], dict)
            and prov[f].get("stale") not in (False, None)
            for f in _FIELDS if raw[f] is not None)),
        "basis_verified": basis_ok,
        "pe_percentile": pct_v,
        "pe_percentile_sample_days": days_v,
        "missing_fields": missing,
        "invalid_fields": invalid,
        "errors": errors,
        "notes": notes,
        "disclaimer": DISCLAIMER,
    }


def assess_batch(rows, **defaults):
    """Assess many rows; a bad row degrades alone, never kills the batch."""
    if isinstance(rows, (str, bytes, dict)) or rows is None:
        return [{"ticker": None, "version": VERSION,
                 "status": "數據無效（未核實）：rows格式錯誤",
                 "screen_trigger": False, "errors": ["rows必須係dict清單"]}]
    out = []
    try:
        iterator = iter(rows)
    except TypeError:
        return [{"ticker": None, "version": VERSION,
                 "status": "數據無效（未核實）：rows格式錯誤",
                 "screen_trigger": False, "errors": ["rows必須可迭代"]}]
    for row in iterator:
        if not isinstance(row, dict):
            out.append({"ticker": None, "version": VERSION,
                        "status": "數據無效（未核實）：行格式錯誤",
                        "screen_trigger": False,
                        "errors": ["每行必須係dict"]})
            continue
        kwargs = dict(defaults)
        kwargs.update({k: v for k, v in row.items() if k in _ASSESS_KEYS})
        unknown = [k for k in row if k not in _ASSESS_KEYS and k != "ticker"]
        try:
            result = assess(kwargs.pop("price", None), **kwargs)
        except Exception as exc:  # last-resort per-row isolation
            result = {"version": VERSION,
                      "status": "數據無效（未核實）：行處理失敗",
                      "screen_trigger": False,
                      "errors": ["%s: %s" % (type(exc).__name__, exc)]}
        result["ticker"] = row.get("ticker")
        if unknown:
            result.setdefault("errors", []).append(
                "未知欄位已忽略：%s" % ",".join(sorted(map(str, unknown))))
        out.append(result)
    return out


if __name__ == "__main__":
    demo_prov = {"source": "demo", "as_of": "2026-12-29",
                 "delay": "示範數據", "stale": False}
    for t, p, e, ev, ps in [("EXAMPLE_A", 180, 4.5, 28, 9),
                            ("EXAMPLE_B", 200, 3.4, 55, 14),
                            ("EXAMPLE_C", 80, -0.5, -40, 12),
                            ("EXAMPLE_D", 140, 4.8, 22, 4)]:
        print(t, assess(p, e, ev, ps, provenance={
            f: demo_prov for f in _FIELDS}, basis_verified=True,
            generated_at="2026-12-29T07:00:00+08:00")["status"])
