#!/usr/bin/env python3
"""
fundamentals.py v3.4.1 — weekly fundamentals for the IBI watchlist.

What it does
  1. Reads tickers from raw GitHub (tickers.txt); local tickers.txt is a fallback
     and is refreshed on every successful raw read.
  2. SEC EDGAR (companyfacts, GAAP XBRL):
       - latest discrete quarter: revenue, diluted EPS, y/y growth
       - Q4 is derived from the 10-K (FY minus 9-month YTD), so fiscal-year-end
         quarters are no longer skipped (AAPL / COST / MU bug in v3.2)
       - TTM: diluted EPS, operating income, D&A, EBITDA
       - balance sheet: debt, cash, net debt
       - P/E TTM (price from the repo CSV), P/E one year ago, net debt / EBITDA
       - yellow flags (information only, never a filter)
       - trend (v3.4, information only, never a filter): y/y growth of revenue and
         net income over the last 8 quarters, operating margin and free cash flow
         on a trailing-12-month basis versus a year ago
  3. SEC EDGAR (submissions): the two latest 8-K earnings releases (Item 2.02),
     exhibit 99.1 -> sentences about guidance/outlook, so a review can say
     raised / maintained / lowered.
  4. Finnhub (optional, FINNHUB_API_KEY): nearest upcoming earnings date and
     last 4 EPS surprises (non-GAAP actual vs consensus).
  5. Pushes data/fundamentals.json through the GitHub Contents API (no git).

Config (env vars, or files next to this script, or /config/ibi_secrets.env):
  SEC_CONTACT      required by SEC fair-access policy, e.g. "IBI-watchlist you@mail.com"
  FINNHUB_API_KEY  optional (or finnhub.txt)
  GITHUB_TOKEN     optional (or token.txt) — fine-grained token, contents:write
Flags:
  --dry-run        do not push, write ./fundamentals.json locally
  --tickers A,B    limit to these tickers (debug)
Stdlib only.
"""
import base64
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

VERSION = "3.4.1"
OWNER, REPO, BRANCH = "pavlyku-ux", "ibi-data", "main"
OUT_PATH = "data/fundamentals.json"
RAW = f"https://raw.githubusercontent.com/{OWNER}/{REPO}/{BRANCH}"
HERE = os.path.dirname(os.path.abspath(__file__))

# Known ETFs / funds in the watchlist: no company fundamentals
ETFS = {"SPY", "QQQ", "IWM", "DIA", "XLF", "XLU", "XLP", "XLV", "XLK", "XLE", "XLC",
        "XLB", "XLI", "XLY", "XLRE", "IBB", "IGV", "GLD", "IAU", "GLDM", "SLV",
        "TLT", "SMH", "SOXX", "CIBR", "BUG", "HACK", "VDC", "MAGS"}

# XBRL tags, in order of preference (the freshest tag wins, see pick_series)
REV_TAGS = ["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues",
            "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet",
            "RevenuesNetOfInterestExpense"]
EPS_TAGS = ["EarningsPerShareDiluted", "EarningsPerShareBasicAndDiluted"]
OPINC_TAGS = ["OperatingIncomeLoss"]
DA_TAGS = ["DepreciationDepletionAndAmortization", "DepreciationAmortizationAndAccretionNet",
           "DepreciationAndAmortization", "Depreciation"]
NI_TAGS = ["NetIncomeLoss", "ProfitLoss"]
CFO_TAGS = ["NetCashProvidedByUsedInOperatingActivities",
            "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"]
CAPEX_TAGS = ["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets",
              "PaymentsToAcquireOtherPropertyPlantAndEquipment"]
# Lenders and brokers: loans and client balances run through operating cash flow,
# so free cash flow and operating margin say nothing about the business
FINANCIALS = {"SOFI", "HOOD", "COIN", "CHYM"}
TREND_N = 8          # quarters shown
ACCEL_PP = 3.0       # growth change, percentage points, to call it a trend
MARGIN_PP = 1.0      # margin change, percentage points
CASH_TAGS = ["CashAndCashEquivalentsAtCarryingValue",
             "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"]
DEBT_TOTAL_TAGS = ["LongTermDebt", "DebtLongtermAndShorttermCombinedAmount"]
DEBT_PARTS_TAGS = ["LongTermDebtNoncurrent", "LongTermDebtCurrent", "DebtCurrent",
                   "ShortTermBorrowings", "CommercialPaper"]

GUIDE_RE = re.compile(
    r"\b(guidance|outlook|reaffirm\w*|full[- ]year|fiscal (year )?20\d\d|in the range of|"
    r"(expects?|anticipates?|forecasts?|projects?)\b.{0,80}\b(20\d\d|quarter|year))", re.I)
HIST_RE = re.compile(r"year-over-year to \$|compared (to|with) the (prior|same)|"
                     r"forward-looking statements|safe harbor|risks and uncertainties", re.I)
NUM_RE = re.compile(r"(\$\s?\d|\d+(\.\d+)?\s?%|\d+\.\d{2})")


# ---------------------------------------------------------------- config / io
def log(msg):
    print(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def load_env_file(path):
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.replace("export ", "").strip()
            v = v.strip().strip('"').strip("'")
            os.environ.setdefault(k, v)


def secret(env_name, filename):
    v = os.environ.get(env_name, "").strip()
    if v:
        return v
    p = os.path.join(HERE, filename)
    if os.path.isfile(p):
        return open(p, encoding="utf-8").read().strip()
    return ""


def http_get(url, headers=None, timeout=60, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=headers or {})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (404, 403, 401):
                raise
            time.sleep(2 * (i + 1))
        except Exception as e:  # network hiccup
            last = e
            time.sleep(2 * (i + 1))
    raise last


SEC_HEADERS = {}
_sec_last = [0.0]


def sec_get(url):
    # SEC fair access: <= 10 req/s; we stay well below
    wait = 0.15 - (time.time() - _sec_last[0])
    if wait > 0:
        time.sleep(wait)
    _sec_last[0] = time.time()
    return http_get(url, SEC_HEADERS, timeout=90)


# ---------------------------------------------------------------- tickers / prices
def read_tickers():
    local = os.path.join(HERE, "tickers.txt")
    try:
        txt = http_get(f"{RAW}/tickers.txt?ts={int(time.time())}").decode("utf-8")
        with open(local, "w", encoding="utf-8") as f:
            f.write(txt)
    except Exception as e:
        log(f"raw tickers.txt failed ({e}), using local fallback")
        txt = open(local, encoding="utf-8").read()
    out = []
    for line in txt.splitlines():
        t = line.split("#", 1)[0].strip().upper()
        if t and t not in out:
            out.append(t)
    return out


def read_closes(ticker):
    """[(date, close)] from the repo CSV (data/, then data/tmp/)."""
    for sub in ("data", "data/tmp"):
        try:
            txt = http_get(f"{RAW}/{sub}/{ticker}.csv").decode("utf-8")
        except Exception:
            continue
        rows = []
        for line in txt.splitlines()[1:]:
            p = line.split(",")
            if len(p) >= 5:
                try:
                    rows.append((dt.date.fromisoformat(p[0][:10]), float(p[4])))
                except ValueError:
                    pass
        if rows:
            return rows
    return []


def close_on_or_before(rows, day):
    best = None
    for d, c in rows:
        if d <= day:
            best = (d, c)
    return best


# ---------------------------------------------------------------- XBRL helpers
def _d(s):
    return dt.date.fromisoformat(s)


def facts_for(cf, tag, unit_pred):
    node = cf.get("facts", {}).get("us-gaap", {}).get(tag)
    if not node:
        return []
    out = []
    for unit, arr in node.get("units", {}).items():
        if not unit_pred(unit):
            continue
        out.extend(arr)
    return out


def duration_facts(raw):
    """Dedupe duration facts by (start, end): keep the latest filed."""
    best = {}
    for f in raw:
        if "start" not in f or "end" not in f or f.get("val") is None:
            continue
        key = (f["start"], f["end"])
        if key not in best or f.get("filed", "") > best[key].get("filed", ""):
            best[key] = f
    return [(_d(s), _d(e), float(v["val"])) for (s, e), v in best.items()]


def discrete_quarters(facts):
    """
    Build {quarter_end: (start, end, value)} from mixed durations:
      - direct ~3-month facts
      - YTD chains with the same start (6m - 3m, 9m - 6m, 12m - 9m) -> covers
        cash-flow items (YTD only) and Q4 that lives only in the 10-K.
    """
    q = {}
    for s, e, v in facts:
        days = (e - s).days
        if 80 <= days <= 125:  # 12-16 week quarters (52/53-week calendars, e.g. COST Q4)
            q[e] = (s, e, v, False)
    by_start = {}
    for s, e, v in facts:
        days = (e - s).days
        if 80 <= days <= 380:
            by_start.setdefault(s, []).append((e, v))
    for s, arr in by_start.items():
        arr.sort()
        prev_e, prev_v = None, None
        for e, v in arr:
            if prev_e is not None:
                span = (e - prev_e).days
                if 80 <= span <= 125 and e not in q:
                    q[e] = (prev_e + dt.timedelta(days=1), e, v - prev_v, True)
            prev_e, prev_v = e, v
    return q


def pick_series(cf, tags, unit_pred):
    """Among candidate tags, pick the one whose latest quarter is the freshest."""
    best_tag, best_q, best_end = None, {}, None
    for tag in tags:
        q = discrete_quarters(duration_facts(facts_for(cf, tag, unit_pred)))
        if not q:
            continue
        end = max(q)
        if best_end is None or end > best_end:
            best_tag, best_q, best_end = tag, q, end
    return best_tag, best_q


def pick_revenue(cf, unit_pred):
    """
    Total revenue. Lenders (SOFI) tag fee revenue as "contract" revenue next to a
    larger total, so among equally fresh tags a clearly larger one wins.
    """
    best_tag, best_q = pick_series(cf, REV_TAGS, unit_pred)
    if not best_q:
        return best_tag, best_q
    end = max(best_q)
    for tag in REV_TAGS:
        q = discrete_quarters(duration_facts(facts_for(cf, tag, unit_pred)))
        if end in q and max(q) == end and q[end][2] > best_q[end][2] * 1.05:
            best_tag, best_q = tag, q
    return best_tag, best_q


def yoy(q, end):
    """Value of the quarter ending ~1 year before `end` (+-20 days)."""
    target = end - dt.timedelta(days=364)
    cands = [k for k in q if abs((k - target).days) <= 20]
    if not cands:
        return None
    k = min(cands, key=lambda x: abs((x - target).days))
    return q[k][2]


def ttm(q, end=None):
    """Sum of 4 contiguous quarters ending at `end` (default latest)."""
    if not q:
        return None
    ends = sorted(q)
    if end is None:
        end = ends[-1]
    if end not in q:
        return None
    chain = [q[end]]
    cur = q[end]
    for _ in range(3):
        prev_end = cur[0] - dt.timedelta(days=1)
        cands = [k for k in q if abs((k - prev_end).days) <= 7]
        if not cands:
            return None
        cur = q[min(cands, key=lambda x: abs((x - prev_end).days))]
        chain.append(cur)
    return sum(c[2] for c in chain)


def latest_instant(cf, tags):
    best = None  # (end, val, tag)
    for tag in tags:
        for f in facts_for(cf, tag, lambda u: u == "USD"):
            if "end" in f and "start" not in f and f.get("val") is not None:
                e = _d(f["end"])
                if best is None or e > best[0]:
                    best = (e, float(f["val"]), tag)
    return best


def instant_at(cf, tag, end):
    vals = [float(f["val"]) for f in facts_for(cf, tag, lambda u: u == "USD")
            if f.get("end") == end.isoformat() and "start" not in f]
    return vals[-1] if vals else None


def pct(a, b):
    if a is None or b is None or b == 0:
        return None
    return round((a - b) / abs(b) * 100, 1)


# ---------------------------------------------------------------- per ticker: EDGAR
def edgar_block(cf, closes):
    usd = lambda u: u == "USD"
    eps_unit = lambda u: u.startswith("USD/") or u == "USD-per-shares"

    rev_tag, rev = pick_revenue(cf, usd)
    eps_tag, eps = pick_series(cf, EPS_TAGS, eps_unit)
    if not rev and not eps:
        return "нет квартальных XBRL (вероятно, иностранный эмитент 20-F)"

    out = {}
    if rev:
        e = max(rev)
        out.update(rev_q_end=e.isoformat(), rev_q_usd=int(rev[e][2]),
                   rev_yoy_pct=pct(rev[e][2], yoy(rev, e)))
        out["rev_tag"] = rev_tag
        if rev[e][3]:
            out["rev_q_derived"] = True  # Q4 from 10-K
    if eps:
        e = max(eps)
        out.update(eps_q_end=e.isoformat(), eps_gaap_diluted=round(eps[e][2], 2),
                   eps_yoy_pct=pct(eps[e][2], yoy(eps, e)))
        if eps[e][3]:
            out["eps_q_derived"] = True  # FY EPS - 9M EPS, approximate

        # P/E TTM now and one year ago
        eps_ttm = ttm(eps)
        if eps_ttm is not None:
            out["eps_ttm"] = round(eps_ttm, 2)
            last = closes[-1] if closes else None
            if last:
                out["price"] = round(last[1], 2)
                out["price_date"] = last[0].isoformat()
                out["pe_ttm"] = round(last[1] / eps_ttm, 1) if eps_ttm > 0 else "убыток TTM"
            prev_end = [k for k in eps if abs((k - (e - dt.timedelta(days=364))).days) <= 20]
            if prev_end and closes:
                pe_end = min(prev_end, key=lambda k: abs((k - (e - dt.timedelta(days=364))).days))
                eps_ttm_1y = ttm(eps, pe_end)
                ref_day = (closes[-1][0] - dt.timedelta(days=365))
                px = close_on_or_before(closes, ref_day)
                if eps_ttm_1y and eps_ttm_1y > 0 and px:
                    out["pe_ttm_1y_ago"] = round(px[1] / eps_ttm_1y, 1)

    # EBITDA TTM = operating income TTM + D&A TTM
    _, opi = pick_series(cf, OPINC_TAGS, usd)
    _, da = pick_series(cf, DA_TAGS, usd)
    opi_ttm, da_ttm = ttm(opi), ttm(da)
    if opi_ttm is not None:
        out["op_income_ttm"] = int(opi_ttm)
        if da_ttm is not None:
            out["ebitda_ttm"] = int(opi_ttm + da_ttm)

    # Net debt (latest balance sheet). Operating leases excluded.
    cash = latest_instant(cf, CASH_TAGS)
    debt = latest_instant(cf, DEBT_TOTAL_TAGS)
    debt_val, debt_note = None, None
    if debt:
        debt_val, debt_note = debt[1], debt[2]
        for t in ("ShortTermBorrowings", "CommercialPaper"):
            v = instant_at(cf, t, debt[0])
            if v:
                debt_val += v
    else:
        parts = latest_instant(cf, DEBT_PARTS_TAGS)
        if parts:
            end = parts[0]
            vals = [instant_at(cf, t, end) for t in DEBT_PARTS_TAGS]
            debt_val = sum(v for v in vals if v)
            debt_note = "parts"
    if debt_val is not None:
        out["debt_usd"] = int(debt_val)
    if cash:
        out["cash_usd"] = int(cash[1])
    if debt_val is not None and cash:
        out["net_debt_usd"] = int(debt_val - cash[1])
        if out.get("ebitda_ttm"):
            eb = out["ebitda_ttm"]
            out["net_debt_ebitda"] = round(out["net_debt_usd"] / eb, 2) if eb > 0 else "EBITDA ≤ 0"
    if debt_note:
        out["debt_tag"] = debt_note
    return out


def growth_series(q, n=TREND_N):
    """[(quarter_end, y/y %)] oldest -> newest; only contiguous quarters, None if the base is <= 0."""
    if not q:
        return []
    out, cur = [], max(q)
    while len(out) < n:
        base = yoy(q, cur)
        out.append((cur, pct(q[cur][2], base) if base is not None and base > 0 else None))
        prev_end = q[cur][0] - dt.timedelta(days=1)
        cands = [k for k in q if abs((k - prev_end).days) <= 7]
        if not cands:
            break
        cur = min(cands, key=lambda k: abs((k - prev_end).days))
    out.reverse()
    while out and out[0][1] is None:
        out.pop(0)
    return out


def direction(series):
    """Mean of the last two growth rates vs the two before them, plus the last-quarter jump."""
    v = [x for _, x in series][-4:]
    if len(v) < 4 or any(x is None for x in v):
        return None
    d = (v[2] + v[3]) / 2 - (v[0] + v[1]) / 2
    word = "ускоряется" if d >= ACCEL_PP else "замедляется" if d <= -ACCEL_PP else "ровно"
    last = v[3] - v[2]
    if last <= -ACCEL_PP and word != "замедляется":
        word += ", но последний квартал слабее"
    elif last >= ACCEL_PP and word != "ускоряется":
        word += ", но последний квартал сильнее"
    return word


def year_ago_end(q, end):
    target = end - dt.timedelta(days=364)
    cands = [k for k in q if abs((k - target).days) <= 20]
    return min(cands, key=lambda k: abs((k - target).days)) if cands else None


def money(v):
    a = abs(v)
    txt = f"{a / 1e9:.1f}B" if a >= 1e9 else f"{a / 1e6:.0f}M"
    return ("-$" if v < 0 else "$") + txt


def fcf_missing(cf, cfo, cpx, end):
    """Why FCF is absent: series found and recent "Payments..." tags (to extend CAPEX_TAGS)."""
    tags = []
    for tag in cf.get("facts", {}).get("us-gaap", {}):
        if tag.startswith("Payments"):
            ends = [e for _, e, _ in duration_facts(facts_for(cf, tag, lambda u: u == "USD"))]
            if ends and (end - max(ends)).days <= 200:
                tags.append(tag)
    return {"cfo_last": max(cfo).isoformat() if cfo else None,
            "capex_last": max(cpx).isoformat() if cpx else None, "payments_tags": sorted(tags)}


def trend_block(cf, ticker):
    usd = lambda u: u == "USD"
    _, rev = pick_revenue(cf, usd)
    if not rev:
        return None
    end = max(rev)
    out, parts = {}, []

    g = growth_series(rev)
    if g:
        out["rev_yoy_pct"] = [x for _, x in g]
        out["quarters"] = [k.isoformat() for k, _ in g]
        d = direction(g)
        if d:
            out["rev_direction"] = d
        shown = " → ".join("н/д" if x is None else f"{x:.0f}%" for _, x in g[-4:])
        parts.append(f"выручка г/г {shown}" + (f" ({d})" if d else ""))

    _, ni = pick_series(cf, NI_TAGS, usd)
    if ni and max(ni) == end:
        gn = growth_series(ni)
        if gn:
            by_end = dict(gn)  # same order and length as "quarters"
            out["net_income_yoy_pct"] = [by_end.get(k) for k, _ in g]

    if ticker in FINANCIALS:
        out["financial"] = True
        parts.append("маржа и FCF не применяются (финансы)")
        out["line"] = " · ".join(parts)
        return out

    prev = year_ago_end(rev, end)
    rev_t, rev_p = ttm(rev, end), ttm(rev, prev) if prev else None

    _, opi = pick_series(cf, OPINC_TAGS, usd)
    a = ttm(opi, end) if opi else None
    b = ttm(opi, prev) if opi and prev else None
    if a is not None and rev_t:
        m = round(a / rev_t * 100, 1)
        out["op_margin_ttm_pct"] = m
        txt = f"опер. маржа {m}%"
        if b is not None and rev_p:
            m1 = round(b / rev_p * 100, 1)
            out["op_margin_ttm_1y_ago_pct"] = m1
            word = "растёт" if m - m1 >= MARGIN_PP else "падает" if m - m1 <= -MARGIN_PP else "ровно"
            txt += f" против {m1}% год назад ({word})"
        parts.append(txt)

    # Free cash flow = operating cash flow - capex; both must cover the same quarter
    _, cfo = pick_series(cf, CFO_TAGS, usd)
    _, cpx = pick_series(cf, CAPEX_TAGS, usd)

    def fcf(e):
        if not (cfo and cpx and e):
            return None
        x, y = ttm(cfo, e), ttm(cpx, e)
        return None if x is None or y is None else x - y

    f0, f1 = fcf(end), fcf(prev)
    if f0 is not None:
        out["fcf_ttm_usd"] = int(f0)
        txt = f"FCF {money(f0)}"
        if rev_t:
            out["fcf_margin_ttm_pct"] = round(f0 / rev_t * 100, 1)
        if f1 is not None:
            out["fcf_ttm_1y_ago_usd"] = int(f1)
            txt += f" против {money(f1)} год назад"
        parts.append(txt)
    else:
        parts.append("FCF н/д")
        out["fcf_missing"] = fcf_missing(cf, cfo, cpx, end)
    out["line"] = " · ".join(parts)
    return out


def flags_for(e):
    f = []
    if not isinstance(e, dict):
        return f
    pe, pe1 = e.get("pe_ttm"), e.get("pe_ttm_1y_ago")
    if pe == "убыток TTM":
        f.append("убыток за 12 мес (P/E не считается)")
    elif isinstance(pe, (int, float)):
        if pe > 60:
            f.append(f"P/E {pe} > 60")
        if isinstance(pe1, (int, float)) and pe1 > 0 and pe / pe1 > 1.5:
            g = e.get("eps_yoy_pct")
            if g is None or g < 50:
                f.append(f"P/E вырос {pe1} → {pe} — цена обогнала прибыль")
    nde = e.get("net_debt_ebitda")
    if nde == "EBITDA ≤ 0":
        f.append("EBITDA ≤ 0")
    elif isinstance(nde, (int, float)) and nde > 3:
        f.append(f"чистый долг/EBITDA {nde} > 3")
    for k, name in (("rev_yoy_pct", "выручка"), ("eps_yoy_pct", "EPS")):
        v = e.get(k)
        if isinstance(v, (int, float)) and v < 0:
            f.append(f"{name} г/г {v}%")
    return f


# ---------------------------------------------------------------- per ticker: guidance text
def strip_html(raw):
    txt = re.sub(r"(?is)<(script|style).*?</\1>", " ", raw)
    txt = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", txt)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = html.unescape(txt).replace("\xa0", " ")
    return re.sub(r"[ \t]+", " ", txt)


HEAD_RE = re.compile(r"\b(guidance|outlook)\b", re.I)


def guidance_snippets(text, limit_chars=1800, limit_n=10):
    """Strong: rows under a 'Guidance/Outlook' heading. Weak: guidance-like sentences."""
    sents = [x.strip() for x in re.split(r"(?<=[.!?])\s+|\n+", text) if x.strip()]
    strong, weak, window = [], [], 0
    for s in sents:
        if HEAD_RE.search(s) and len(s) < 120 and not NUM_RE.search(s):
            window = 15  # e.g. "2027 Guidance" / "Outlook"
            continue
        if HIST_RE.search(s):
            if window > 0:
                window -= 1
            continue
        has_num = bool(NUM_RE.search(s))
        if window > 0:
            window -= 1
            if has_num and 10 <= len(s) <= 400:
                strong.append(s)
                continue
        if has_num and 40 <= len(s) <= 600 and GUIDE_RE.search(s):
            weak.append(s)
    picked, total = [], 0
    for s in strong + [w for w in weak if w not in strong]:
        picked.append(s)
        total += len(s)
        if total >= limit_chars or len(picked) >= limit_n:
            break
    return picked


def earnings_releases(cik10, n=2):
    sub = json.loads(sec_get(f"https://data.sec.gov/submissions/CIK{cik10}.json"))
    rec = sub.get("filings", {}).get("recent", {})
    forms, items = rec.get("form", []), rec.get("items", [])
    out = []
    for i, form in enumerate(forms):
        if form not in ("8-K", "8-K/A") or "2.02" not in (items[i] or ""):
            continue
        acc = rec["accessionNumber"][i]
        acc_nd = acc.replace("-", "")
        cik = str(int(cik10))
        base = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc_nd}"
        doc = None
        try:
            idx = json.loads(sec_get(f"{base}/index.json"))
            items_ = idx.get("directory", {}).get("item", [])
            htm = [it for it in items_ if it["name"].lower().endswith((".htm", ".html"))
                   and not re.match(r"(?i)r\d+\.htm", it["name"]) and "index" not in it["name"].lower()]
            prim = rec["primaryDocument"][i]
            ex = [it["name"] for it in htm if re.search(r"ex[-_]?99|earnings|release", it["name"], re.I)
                  and it["name"] != prim]
            if ex:
                doc = sorted(ex)[0]
            else:
                others = [it for it in htm if it["name"] != prim]
                sz = lambda it: int(it.get("size") or 0) if str(it.get("size") or "0").isdigit() else 0
                doc = max(others, key=sz)["name"] if others else prim
        except Exception:
            doc = rec["primaryDocument"][i]
        url = f"{base}/{doc}"
        try:
            text = strip_html(sec_get(url).decode("utf-8", "replace"))
            snip = guidance_snippets(text)
        except Exception as e:
            snip = [f"(не удалось прочитать: {e})"]
        out.append({"date": rec["filingDate"][i], "url": url, "snippets": snip})
        if len(out) >= n:
            break
    return out


# ---------------------------------------------------------------- per ticker: Finnhub
def finnhub(ticker, key):
    if not key:
        return {}
    out = {}
    today = dt.date.today()
    try:
        q = urllib.parse.urlencode({"symbol": ticker, "from": today.isoformat(),
                                    "to": (today + dt.timedelta(days=200)).isoformat(), "token": key})
        cal = json.loads(http_get(f"https://finnhub.io/api/v1/calendar/earnings?{q}"))
        dates = sorted(x["date"] for x in cal.get("earningsCalendar", []) if x.get("date", "") >= today.isoformat())
        if dates:
            out["next_earnings"] = dates[0]  # nearest, not farthest
        time.sleep(1.1)
        q = urllib.parse.urlencode({"symbol": ticker, "limit": 4, "token": key})
        ern = json.loads(http_get(f"https://finnhub.io/api/v1/stock/earnings?{q}"))
        if isinstance(ern, list) and ern:
            out["eps_surprises"] = [{"period": x.get("period"), "actual": x.get("actual"),
                                     "estimate": x.get("estimate")} for x in ern[:4]]
        time.sleep(1.1)
    except Exception as e:
        out["finnhub_error"] = str(e)[:120]
    return out


# ---------------------------------------------------------------- push
def push(content_bytes, token, message):
    api = f"https://api.github.com/repos/{OWNER}/{REPO}/contents/{OUT_PATH}"
    hdr = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
           "User-Agent": "ibi-fundamentals"}
    for attempt in range(3):
        sha = None
        try:
            meta = json.loads(http_get(f"{api}?ref={BRANCH}", hdr))
            sha = meta.get("sha")
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
        body = {"message": message, "branch": BRANCH,
                "content": base64.b64encode(content_bytes).decode("ascii")}
        if sha:
            body["sha"] = sha
        req = urllib.request.Request(api, data=json.dumps(body).encode("utf-8"),
                                     headers={**hdr, "Content-Type": "application/json"}, method="PUT")
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status
        except urllib.error.HTTPError as e:
            if e.code in (409, 422) and attempt < 2:  # sha race with fetch_and_push
                time.sleep(5)
                continue
            raise


# ---------------------------------------------------------------- main
def main():
    args = sys.argv[1:]
    dry = "--dry-run" in args
    only = None
    if "--tickers" in args:
        only = [t.strip().upper() for t in args[args.index("--tickers") + 1].split(",")]

    for p in (os.path.join(HERE, "ibi_secrets.env"), "/config/ibi_secrets.env"):
        load_env_file(p)
    contact = os.environ.get("SEC_CONTACT", "").strip()
    if not contact:
        log("SEC_CONTACT is not set — SEC will answer 403. Stop.")
        sys.exit(2)
    SEC_HEADERS.update({"User-Agent": contact, "Accept-Encoding": "identity"})
    fh_key = secret("FINNHUB_API_KEY", "finnhub.txt")
    gh_token = secret("GITHUB_TOKEN", "token.txt")

    log(f"fundamentals v{VERSION} start (finnhub={'yes' if fh_key else 'no'}, dry={dry})")
    tickers = only or read_tickers()
    cikmap = {v["ticker"].upper(): str(v["cik_str"]).zfill(10)
              for v in json.loads(sec_get("https://www.sec.gov/files/company_tickers.json")).values()}

    result = {"run": dt.datetime.now().isoformat(timespec="seconds"), "version": VERSION,
              "note": ("EDGAR: GAAP-факты из 10-Q/10-K (Q4 выводится из 10-K: год минус 9 мес); "
                       "P/E = цена из репо / GAAP EPS за 12 мес; EBITDA = опер. прибыль + амортизация; "
                       "чистый долг без аренды. trend — справка, не фильтр: рост г/г по кварталам (старые → новые), "
                       "маржа и FCF за 12 мес против года назад. guidance — фразы из последних двух пресс-релизов (8-K 2.02), "
                       "классификацию делает разбор. Finnhub: ближайший отчёт и EPS-сюрпризы (non-GAAP). "
                       "Иностранные эмитенты (20-F/6-K) — без квартальных данных и релизов."),
              "tickers": {}}

    for t in tickers:
        if t in ETFS:
            result["tickers"][t] = {"type": "ETF — фундаментал не применяется"}
            continue
        cik = cikmap.get(t) or cikmap.get(t.replace(".", "-"))
        if not cik:
            result["tickers"][t] = {"type": "нет в SEC (ETF или не-US)"}
            continue
        entry = {}
        try:
            cf = json.loads(sec_get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"))
            ed = edgar_block(cf, read_closes(t))
            entry["edgar"] = ed
            if isinstance(ed, dict):
                try:
                    tr = trend_block(cf, t)
                    if tr:
                        entry["trend"] = tr
                except Exception as e:  # trend is optional, never lose the main block
                    entry["trend_error"] = str(e)[:120]
            fl = flags_for(ed)
            if fl:
                entry["flags"] = fl
        except Exception as e:
            entry["edgar"] = f"ошибка EDGAR: {str(e)[:120]}"
        if isinstance(entry.get("edgar"), dict):
            try:
                rel = earnings_releases(cik)
                if rel:
                    entry["guidance"] = rel
            except Exception as e:
                entry["guidance_error"] = str(e)[:120]
        entry.update(finnhub(t, fh_key))
        result["tickers"][t] = entry
        e = entry.get("edgar")
        log(f"{t}: " + (f"q={e.get('rev_q_end')} pe={e.get('pe_ttm')} nd/ebitda={e.get('net_debt_ebitda')}"
                        if isinstance(e, dict) else str(e)[:60]))

    blob = json.dumps(result, ensure_ascii=False, indent=1).encode("utf-8")
    if dry or not gh_token:
        path = os.path.join(HERE, "fundamentals.json")
        with open(path, "wb") as f:
            f.write(blob)
        log(f"saved locally {path} ({len(blob)} bytes){'' if gh_token else ' — no GITHUB_TOKEN, not pushed'}")
        return
    status = push(blob, gh_token, f"fundamentals v{VERSION} {dt.date.today()}")
    log(f"pushed {OUT_PATH} ({len(blob)} bytes) HTTP {status}")


if __name__ == "__main__":
    main()
