#!/usr/bin/env python3
"""Write data/yields.json from the public BlackRock iBonds ladder feed.

  python3 refresh.py
  python3 refresh.py --json table.jsn
  python3 refresh.py --no-fetch --xls ena-tips.xlsx
  python3 refresh.py --pjtxx 3.55 --pjtxx-asof 2026-10-21

One GET for the iBonds feed, no login, no cookies, no client data. PJTXX,
VHPXX, and CAIXX are not in that feed. A run with no flags also reads their
7-day SEC yields: PJTXX and VHPXX from J.P. Morgan, CAIXX from Federated
Hermes. A failed money-market fetch keeps the last good value and its
original asOf; it does not fail the iBonds update. --json and --no-fetch
skip that download. --pjtxx / --vhpxx / --caixx override the fetched value.
VHPXX is the Premier class of JPMorgan 100% U.S. Treasury Securities Money
Market Fund. CAIXX is the Wealth share class of Federated Hermes California
Municipal Cash Trust.

ENAY matches the BlackRock iBonds tool (previous close, net expense ratio):
    ENAY = (NAV - Price) / (EffDuration * NAV) * 100 + Yield - NetExpenseRatio
Price and NAV are rounded to cents. Yield is yield to worst for corporate,
Treasury, and muni, and weighted average YTM for TIPS.

Series: TIPS IBIx (Oct), Corporate IBDx/IBCx (Dec 15), Treasury IBTx (Dec 15),
Muni IBMx (Dec 1). Long-dated Treasury IBGx and high yield are ignored.
Funds maturing in the input file's as-of year, or earlier, are omitted before
ENAY is computed. That year is PJTXX cash in the ladder, not a rung, and a
near-zero duration would turn a 1–2 cent NAV/price gap into an extreme yield.
Muni ENAY is the tax-exempt figure, not tax-equivalent.
TIPS real yield is the feed's yieldToWorst.
YTM is weightedAvgYieldToMaturity, or yieldToWorst when the feed omits it.

The file is replaced only after the result validates (non-empty fund lists,
known tickers, yields in range, asOf a real date). A bad fetch exits 2 and
leaves the previous file in place.
"""
import argparse
import datetime
import json
import math
import os
import re
import sys
import urllib.parse
import urllib.request

def cents(v):
    """Round half up, matching JavaScript Math.round (not banker's rounding)."""
    return math.floor(float(v) * 100 + 0.5) / 100

HERE = os.path.dirname(os.path.abspath(__file__))
YJ = os.path.join(HERE, "data", "yields.json")
BLK_URL = (
    "https://www.blackrock.com/us/financial-professionals/bonds-ladder/table.jsn"
    "?dcrPath=/templatedata/config/product-screener-v3/data/en/financial-professionals/ibonds"
)
BLK_TOOL = "https://www.blackrock.com/us/financial-professionals/tools/ibonds"
MAX_FEED_BYTES = 20 * 1024 * 1024
MIN_FUNDS = 5
MAX_FUNDS = 80
MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"], 1)}

SERIES = ("corporate", "tips", "treasury", "muni")
FEED_TYPE = {"tips": "Tips", "corporate": "Corporate", "treasury": "Treasury", "muni": "Municipal"}
TICKER_RE = {
    "tips": re.compile(r"IBI[A-Z]\Z"),
    "corporate": re.compile(r"IB[DC][A-Z]\Z"),
    "treasury": re.compile(r"IBT[A-Z]\Z"),
    "muni": re.compile(r"IBM[A-Z]\Z"),
}
REQUIRED_TOP = {"asOf", "notes", "pjtxx", "corporate", "tips", "treasury", "muni"}
OPTIONAL_MMF = (("vhpxx", "VHPXX"), ("caixx", "CAIXX"))
OPTIONAL_TOP = {key for key, _ticker in OPTIONAL_MMF}
PJ_KEYS = {"ticker", "name", "yield", "asOf", "yieldBasis"}
MMF_BASIS = "7-day SEC yield"
# Public product-data JSON the fund page uses, then the plain-text snapshot of that page.
JPM_PRODUCT_URL = (
    "https://am.jpmorgan.com/FundsMarketingHandler/product-data"
    "?country=us&cusip={cusip}&language=en&role=adv&userLoggedIn=false"
)
JPM_SNAPSHOT_URL = "https://am.jpmorgan.com/us/en/asset-management/adv/products/{slug}.md"
JPM_HOST = "am.jpmorgan.com"
FED_HOST = "www.federatedhermes.com"
FED_PRODUCT_URL = (
    "https://www.federatedhermes.com/external/open/corpwebsite/v1/api/"
    "ProductDetailMain?productId={product_id}"
)
FED_DAILY_URL = (
    "https://www.federatedhermes.com/external/open/corpwebsite/v1/api/"
    "DailyPerformance?productId={product_id}"
)
FED_YIELDS_URL = (
    "https://www.federatedhermes.com/external/open/corpwebsite/v1/api/"
    "PerformanceReturnsYieldsForLiquidityFunds?productId={product_id}&startDate={start}&endDate={end}"
)
MMF_MAX_BYTES = 2 * 1024 * 1024
# J.P. Morgan sevenDaySecYield is a fraction (0.0381 = 3.81%). Federated quotes percent points.
# Published figures are two decimals.
MMFS = (
    {
        "key": "pjtxx",
        "ticker": "PJTXX",
        "provider": "jpm",
        "cusip": "4812C2718",
        "slug": "jpmorgan-u-s-treasury-plus-money-market-fund-premier-4812c2718",
        "name": "JPMorgan U.S. Treasury Plus MMF (PJTXX)",
        "match": "U.S. Treasury Plus",
    },
    {
        "key": "vhpxx",
        "ticker": "VHPXX",
        "provider": "jpm",
        "cusip": "4812A2819",
        "slug": "jpmorgan-100-u-s-treasury-securities-money-market-fund-premier-4812a2819",
        "name": "JPMorgan 100% U.S. Treasury Securities Money Market Fund (VHPXX)",
        "match": "100% U.S. Treasury Securities",
    },
    {
        "key": "caixx",
        "ticker": "CAIXX",
        "provider": "federated",
        "cusip": "60934N369",
        "product_id": "1740",
        "name": "Federated Hermes California Municipal Cash Trust (CAIXX)",
        "match": "California Municipal Cash Trust",
    },
)
SERIES_KEYS = {"enayAsOf", "funds"}
TIPS_KEYS = {"enayAsOf", "realYieldAsOf", "funds"}
FUND_KEYS = {"ticker", "maturity", "name", "prevClose", "ytm", "enay"}
TIPS_FUND_KEYS = FUND_KEYS | {"realYield"}

NOTES = (
    "ENAY = BlackRock iBonds ladder tool Estimated Net Acquisition Yield (previous-close basis, net expense ratio), "
    "computed from the tool's data feed with the tool's formula. TIPS realYield = yield to worst (real) from the same feed. "
    "Treasury/muni/corporate ytm = weighted avg YTM (yield to worst where the feed omits it). Muni ENAY is tax-exempt, not tax-equivalent."
)


class RefreshError(Exception):
    def __init__(self, message, code=2):
        super().__init__(message)
        self.code = code


def fail(msg, code=2):
    print("REFRESH FAILED: " + msg, file=sys.stderr)
    print(
        "  Nothing was written. Manual fallback: open " + BLK_TOOL
        + ", download the ENAY table XLS (or save " + BLK_URL + ") and run "
        "refresh.py --xls or --json, or use Import in ladder.html.",
        file=sys.stderr,
    )
    raise RefreshError(msg, code)


def series_of(ticker):
    if TICKER_RE["tips"].fullmatch(ticker):
        return "tips"
    if TICKER_RE["corporate"].fullmatch(ticker):
        return "corporate"
    if TICKER_RE["treasury"].fullmatch(ticker):
        return "treasury"
    if TICKER_RE["muni"].fullmatch(ticker):
        return "muni"
    return None


def download_feed():
    req = urllib.request.Request(BLK_URL, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read(MAX_FEED_BYTES + 1)
            status = getattr(resp, "status", 200)
            if status != 200:
                fail(f"BlackRock returned HTTP {status}")
    except RefreshError:
        raise
    except Exception as e:
        fail(f"could not download BlackRock data ({e.__class__.__name__}: {e})")
    if len(raw) > MAX_FEED_BYTES:
        fail("BlackRock response too large")
    try:
        return json.loads(raw)
    except Exception:
        fail("BlackRock response was not JSON (site or endpoint changed?) - first bytes: "
             + raw[:80].decode("latin-1", "replace"))


def enay_of(x):
    """BlackRock iBonds tool: (nav-price)/(dur*nav)*100 + yield - net expense ratio."""
    price = cents(x["closingPrice"])
    nav = cents(x["navAmount"])
    yld = x["weightedAvgYieldToMaturity"] if "Tips" in (x.get("types") or []) else x["yieldToWorst"]
    return (nav - price) / (float(x["effectiveDuration"]) * nav) * 100 + float(yld) - float(x["netr"])


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _yield_ok(v):
    return _num(v) and -2 < float(v) < 15


def _price_ok(v):
    return _num(v) and 0 < float(v) < 10000


def _text_ok(v, lo, hi):
    if not isinstance(v, str) or not (lo <= len(v) <= hi):
        return False
    return not any(ord(ch) < 32 or ord(ch) == 127 or ch in "<>" for ch in v)


def parse_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        day = datetime.date.fromisoformat(value)
    except ValueError:
        return None
    if day.year < 2020 or day.year > 2100:
        return None
    return day


def _check_mmf(block, ticker, label, now):
    if not isinstance(block, dict) or set(block) != PJ_KEYS or block.get("ticker") != ticker:
        fail(f"{label} is missing or has unexpected fields")
    if not _text_ok(block.get("name"), 1, 160) or not _text_ok(block.get("yieldBasis"), 1, 120):
        fail(f"{label} name or yield basis is not plain text")
    if not _yield_ok(block.get("yield")):
        fail(f"{label} yield {block.get('yield')!r} is implausible")
    asof = parse_date(block.get("asOf"))
    if asof is None:
        fail(f"{label} asOf is not a real YYYY-MM-DD date")
    if asof > now + datetime.timedelta(days=2):
        fail(f"{label} asOf {block['asOf']} is in the future")


def validate_doc(y, now=None):
    """Reject a document that must not replace a known-good yields file."""
    now = now or datetime.date.today()
    if not isinstance(y, dict) or not REQUIRED_TOP <= set(y) <= REQUIRED_TOP | OPTIONAL_TOP:
        fail("yield document has missing or unexpected fields")
    as_of = parse_date(y.get("asOf"))
    if as_of is None:
        fail("asOf is not a real YYYY-MM-DD date")
    if as_of > now + datetime.timedelta(days=2):
        fail(f"asOf {y['asOf']} is in the future")
    if not _text_ok(y.get("notes"), 0, 4000):
        fail("notes must be plain text")
    _check_mmf(y.get("pjtxx"), "PJTXX", "pjtxx", now)
    for key, ticker in OPTIONAL_MMF:
        if key in y:
            _check_mmf(y.get(key), ticker, key, now)
    for series in SERIES:
        block = y.get(series)
        expect = TIPS_KEYS if series == "tips" else SERIES_KEYS
        if not isinstance(block, dict) or set(block) != expect:
            fail(f"{series} is missing or has unexpected fields")
        enay_asof = parse_date(block.get("enayAsOf"))
        if enay_asof is None:
            fail(f"{series} enayAsOf is not a real date")
        if enay_asof > as_of:
            fail(f"{series} enayAsOf is after asOf")
        if series == "tips":
            real_asof = parse_date(block.get("realYieldAsOf"))
            if real_asof is None:
                fail("tips realYieldAsOf is not a real date")
            if real_asof > as_of:
                fail("tips realYieldAsOf is after asOf")
        funds = block.get("funds")
        if not isinstance(funds, list) or not (MIN_FUNDS <= len(funds) <= MAX_FUNDS):
            fail(f"{series} needs {MIN_FUNDS}–{MAX_FUNDS} funds (found {0 if not isinstance(funds, list) else len(funds)})")
        seen_t, seen_m = set(), set()
        fund_keys = TIPS_FUND_KEYS if series == "tips" else FUND_KEYS
        for i, fund in enumerate(funds):
            if not isinstance(fund, dict) or set(fund) != fund_keys:
                fail(f"{series} fund {i} has missing or unexpected fields")
            ticker = fund.get("ticker")
            if not isinstance(ticker, str) or not TICKER_RE[series].fullmatch(ticker):
                fail(f"{series} fund {i} ticker {ticker!r} is not a known iBonds ticker")
            if ticker in seen_t:
                fail(f"duplicate ticker {ticker}")
            seen_t.add(ticker)
            mat = fund.get("maturity")
            if isinstance(mat, bool) or not isinstance(mat, int) or not (2020 <= mat <= 2100):
                fail(f"{ticker} maturity {mat!r} is not a year")
            if mat in seen_m:
                fail(f"{series} duplicate maturity {mat}")
            seen_m.add(mat)
            if not _text_ok(fund.get("name"), 1, 200):
                fail(f"{ticker} name is empty or not plain text")
            if not _price_ok(fund.get("prevClose")):
                fail(f"{ticker} prevClose {fund.get('prevClose')!r} is implausible")
            for key in ("ytm", "enay"):
                if not _yield_ok(fund.get(key)):
                    fail(f"{ticker} {key} {fund.get(key)!r} is implausible")
            if series == "tips" and not _yield_ok(fund.get("realYield")):
                fail(f"{ticker} realYield {fund.get('realYield')!r} is implausible")
    return y


def _clean_name(value):
    name = str(value or "").replace("\u00ae", "")
    name = "".join(ch for ch in name if ord(ch) >= 32 and ord(ch) != 127 and ch not in "<>")
    return name.strip()


def _pack_fund(fund, series):
    packed = {
        "ticker": fund["ticker"],
        "maturity": int(fund["maturity"]),
        "name": fund["name"],
        "prevClose": fund["prevClose"],
        "ytm": fund["ytm"],
        "enay": fund["enay"],
    }
    if series == "tips":
        packed["realYield"] = fund["realYield"]
    return packed


def _pack_mmf(block, ticker):
    return {
        "ticker": ticker,
        "name": block["name"],
        "yield": block["yield"],
        "asOf": block["asOf"],
        "yieldBasis": block["yieldBasis"],
    }


def canonicalize(y):
    """Copy only the published fields, in a stable order."""
    out = {
        "asOf": y["asOf"],
        "notes": y.get("notes") or NOTES,
        "pjtxx": _pack_mmf(y["pjtxx"], "PJTXX"),
    }
    for key, ticker in OPTIONAL_MMF:
        if isinstance(y.get(key), dict):
            out[key] = _pack_mmf(y[key], ticker)
    for series in SERIES:
        block = y[series]
        packed = {
            "enayAsOf": block.get("enayAsOf"),
            "funds": [_pack_fund(fund, series) for fund in sorted(block.get("funds") or [], key=lambda f: f.get("maturity") or 0)],
        }
        if series == "tips":
            packed = {
                "enayAsOf": block.get("enayAsOf"),
                "realYieldAsOf": block.get("realYieldAsOf"),
                "funds": packed["funds"],
            }
        out[series] = packed
    return out


def apply_feed(data, y):
    if not isinstance(data, list) or not data or not all(isinstance(v, dict) for v in data):
        fail("unexpected BlackRock data shape (expected a list of funds)")
    asofs, cnt, seen = {}, {s: 0 for s in SERIES}, {s: set() for s in SERIES}
    # Same cutoff as ladder.html: this as-of year (fallback 2026) is PJTXX cash.
    base_year = int(str(y.get("asOf") or "2026")[:4])
    for series in SERIES:
        y.setdefault(series, {"enayAsOf": None, "funds": []})
        if series == "tips":
            y[series].setdefault("realYieldAsOf", None)
    old = {fund["ticker"]: dict(fund) for series in SERIES for fund in y[series].get("funds") or []}
    for row in data:
        ticker = str(row.get("ticker") or "").strip().upper()
        series = series_of(ticker)
        if not series:
            continue
        if FEED_TYPE[series] not in (row.get("types") or []):
            continue
        try:
            mat = int(row["maturityYear"])
        except Exception as ex:
            fail(f"{ticker}: missing/invalid maturity ({ex.__class__.__name__}: {ex})")
        # Skip before ENAY. Near maturity, duration collapses and a 1–2 cent
        # NAV/price gap (or a zero duration) must not fail the refresh.
        if mat <= base_year:
            print(f"  - {ticker} matures {mat}; not a ladder rung (as-of year {base_year})")
            continue
        dur = row.get("effectiveDuration")
        if not _num(dur) or float(dur) <= 0:
            fail(f"{ticker}: effectiveDuration {dur!r} is not positive")
        try:
            enay = enay_of(row)
            ytw = float(row["yieldToWorst"])
            weighted = row.get("weightedAvgYieldToMaturity")
            ytm = float(weighted) if weighted is not None else (ytw if series != "tips" else float(weighted))
            price = cents(row["closingPrice"])
            stamps = row.get("asOfDates") or {}
            ms = stamps.get("closingPriceAsOfDate") or stamps.get("yieldToWorst")
            day = datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc).date().isoformat()
            name = _clean_name(row.get("name"))
        except Exception as ex:
            fail(f"{ticker}: missing/invalid field ({ex.__class__.__name__}: {ex})")
        if not name:
            fail(f"{ticker}: missing fund name")
        for label, value in (("ENAY", enay), ("YTM", ytm)):
            if not _yield_ok(value):
                fail(f"{ticker}: implausible {label} {value:.3f}%")
        if series == "tips" and not _yield_ok(ytw):
            fail(f"{ticker}: implausible real yield {ytw:.3f}%")
        fund = next((item for item in y[series]["funds"] if item.get("ticker") == ticker), None)
        if fund is None:
            fund = {"ticker": ticker, "maturity": mat, "name": "", "ytm": None, "enay": None}
            if series == "tips":
                fund["realYield"] = None
            y[series]["funds"].append(fund)
            print(f"  + new fund {ticker} ({mat})")
        fund["maturity"] = mat
        fund["name"] = name
        fund["prevClose"] = price
        fund["ytm"] = round(ytm, 4)
        fund["enay"] = cents(enay)
        if series == "tips":
            fund["realYield"] = round(ytw, 4)
        asofs.setdefault(series, set()).add(day)
        seen[series].add(ticker)
        cnt[series] += 1
    for series in SERIES:
        if len(seen[series]) < MIN_FUNDS:
            fail(f"only {len(seen[series])} {series} funds found in BlackRock data")
        y[series]["funds"] = [_pack_fund(fund, series) for fund in y[series]["funds"] if fund.get("ticker") in seen[series]]
        y[series]["funds"].sort(key=lambda fund: fund["maturity"])
        day = max(asofs[series])
        y[series]["enayAsOf"] = day
        if series == "tips":
            y["tips"]["realYieldAsOf"] = day
        if len(asofs[series]) > 1:
            print(f"  ! {series}: mixed as-of dates {sorted(asofs[series])}; using {day}")
    for series in SERIES:
        for fund in y[series]["funds"]:
            prev = old.get(fund["ticker"], {})
            extra = f"   real {prev.get('realYield')} -> {fund.get('realYield')}" if series == "tips" else ""
            print(f"  {fund['ticker']} {fund['maturity']}: ENAY {prev.get('enay')} -> {fund['enay']}   YTM {prev.get('ytm')} -> {fund['ytm']}{extra}")
    y["notes"] = NOTES
    print("  BlackRock data as of: " + ", ".join(f"{series} {y[series]['enayAsOf']}" for series in SERIES))
    for series in SERIES:
        years = sorted(fund["maturity"] for fund in y[series]["funds"])
        gaps = [year for year in range(years[0], years[-1] + 1) if year not in years]
        gap_note = f"; NO FUND for {gaps}" if gaps else "; no gaps"
        print(f"  {series}: funds mature {years[0]}-{years[-1]} (distribution years {years[0] + 1}-{years[-1] + 1}){gap_note}")


def load_xls(path, y):
    import openpyxl
    ws = openpyxl.load_workbook(path, data_only=True).worksheets[0]
    rows = [list(rw) for rw in ws.iter_rows(values_only=True)]
    hi = next(i for i, rw in enumerate(rows) if any(isinstance(c, str) and c.strip().lower() == "ticker" for c in rw))
    header = [str(c or "").lower() for c in rows[hi]]

    def col(pat, notpat=None):
        for i, h in enumerate(header):
            if re.search(pat, h) and not (notpat and re.search(notpat, h)):
                return i
        return -1

    c_ticker = col(r"^\s*ticker")
    c_mat = col("maturity")
    c_name = col("fund name")
    c_price = col("previous close")
    c_ytm = col("yield to maturity")
    c_enay = col("net acquisition yield", "tax equivalent")
    asof = None
    for rw in rows:
        for cell in rw:
            if isinstance(cell, str):
                m = re.search(r"As of\s+([A-Za-z]+)\s+(\d{1,2}),\s*(\d{4})", cell)
                if m and m.group(1).lower() in MONTHS:
                    asof = f"{m.group(3)}-{MONTHS[m.group(1).lower()]:02d}-{int(m.group(2)):02d}"
                    break
        if asof:
            break
    seen = set()
    for series in SERIES:
        y.setdefault(series, {"enayAsOf": None, "funds": []})
    for rw in rows[hi + 1:]:
        ticker = str(rw[c_ticker] or "").strip().upper()
        if not ticker:
            continue
        if ticker == "TOTAL":
            break
        series = series_of(ticker)
        if not series:
            continue
        fund = next((item for item in y[series]["funds"] if item["ticker"] == ticker), None)
        if fund is None:
            fund = {"ticker": ticker, "maturity": int(rw[c_mat]), "name": "", "ytm": None, "enay": None}
            if series == "tips":
                fund["realYield"] = None
            y[series]["funds"].append(fund)
        if c_name >= 0 and rw[c_name]:
            fund["name"] = _clean_name(rw[c_name])
        if c_price >= 0 and rw[c_price] is not None:
            fund["prevClose"] = float(rw[c_price])
        if series != "tips" and c_ytm >= 0 and rw[c_ytm] is not None:
            fund["ytm"] = round(float(rw[c_ytm]), 4)
        fund["enay"] = round(float(rw[c_enay]), 4)
        seen.add(series)
    for series in seen:
        if asof:
            y[series]["enayAsOf"] = asof
        y[series]["funds"].sort(key=lambda fund: fund["maturity"])
    print(f"  {os.path.basename(path)}: updated ENAY for {', '.join(sorted(seen)) or 'nothing'} (as of {asof})")


def load_doc(path):
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except Exception as e:
        fail(f"could not read {path} ({e.__class__.__name__}: {e})")
    if not isinstance(doc, dict) or "pjtxx" not in doc:
        fail(f"{path} is not a yields document (pjtxx is kept from this file)")
    return doc


def write_doc(path, y, now=None):
    doc = canonicalize(y)
    validate_doc(doc, now=now)
    path = os.path.abspath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        with open(tmp, encoding="utf-8") as fh:
            check = json.load(fh)
        validate_doc(check, now=now)
        if check.get("asOf") != doc["asOf"]:
            fail("re-read yields did not match")
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    print(f"  wrote {path}")
    return doc


def _short_err(err):
    text = f"{err.__class__.__name__}: {err}"
    return text if len(text) <= 240 else text[:240]


def _percent_from_fraction(raw):
    """J.P. Morgan product-data stores sevenDaySecYield as a fraction (0.0381 = 3.81%)."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValueError(f"sevenDaySecYield {raw!r} is not a number")
    try:
        fraction = float(str(raw).strip())
    except ValueError as exc:
        raise ValueError(f"sevenDaySecYield {raw!r} is not a number") from exc
    if not math.isfinite(fraction):
        raise ValueError(f"sevenDaySecYield {raw!r} is not a number")
    pct = math.floor(fraction * 10000 + 0.5) / 100
    if not _yield_ok(pct):
        raise ValueError(f"implausible 7-day SEC yield {pct}")
    return pct


def _percent_from_display(raw):
    try:
        pct = float(str(raw).strip().rstrip("%"))
    except ValueError as exc:
        raise ValueError(f"yield {raw!r} is not a number") from exc
    pct = math.floor(pct * 100 + 0.5) / 100
    if not _yield_ok(pct):
        raise ValueError(f"implausible 7-day SEC yield {pct}")
    return pct


def _mmf_entry(spec, yld, asof):
    return {
        "ticker": spec["ticker"],
        "name": spec["name"],
        "yield": yld,
        "asOf": asof,
        "yieldBasis": MMF_BASIS,
    }


def _name_matches(spec, *names):
    blob = " ".join(str(name or "") for name in names).casefold()
    if spec["match"].casefold() not in blob:
        raise ValueError(f"fund name {blob!r} is not {spec['ticker']}")


def mmf_from_product_json(payload, spec):
    if not isinstance(payload, dict):
        raise ValueError("product data was not an object")
    fund = payload.get("fundData")
    if not isinstance(fund, dict):
        raise ValueError("product data has no fundData")
    share = fund.get("shareClass")
    if not isinstance(share, dict):
        raise ValueError("product data has no shareClass")
    ticker = str(share.get("ticker") or share.get("headerTicker") or "").strip().upper()
    if ticker != spec["ticker"]:
        raise ValueError(f"ticker {ticker!r} is not {spec['ticker']}")
    cusip = str(share.get("cusip") or "").strip().upper()
    if cusip and cusip != spec["cusip"].upper():
        raise ValueError(f"cusip {cusip!r} is not {spec['cusip']}")
    _name_matches(spec, fund.get("name"), share.get("name"))
    block = None
    for key in ("secYield", "dailyYield"):
        candidate = share.get(key)
        if isinstance(candidate, dict) and candidate.get("sevenDaySecYield") is not None and candidate.get("effectiveDate"):
            block = candidate
            break
    if block is None:
        raise ValueError("product data has no sevenDaySecYield")
    day = parse_date(block.get("effectiveDate"))
    if day is None:
        raise ValueError(f"effectiveDate {block.get('effectiveDate')!r} is not a date")
    return _mmf_entry(spec, _percent_from_fraction(block.get("sevenDaySecYield")), day.isoformat())


_MD_TICKER = re.compile(r"(?m)^\s*-\s+\*\*Ticker Symbol\*\*:\s*([A-Za-z0-9]+)\s*$")
_MD_NAME = re.compile(r"(?m)^\s*-\s+\*\*Product name\*\*:\s*(.+?)\s*$")
_MD_YIELD = re.compile(
    r"(?m)^\s*-\s+\*\*7 Day SEC Yield As of (\d{1,2})/(\d{1,2})/(\d{4})\*\*:\s*([0-9]+(?:\.[0-9]+)?)%\s*$"
)


def mmf_from_snapshot(text, spec):
    if not isinstance(text, str) or "7 Day SEC Yield As of" not in text:
        raise ValueError("snapshot has no 7-day SEC yield")
    ticker = _MD_TICKER.search(text)
    if ticker is None or ticker.group(1).upper() != spec["ticker"]:
        raise ValueError(f"snapshot ticker is not {spec['ticker']}")
    name = _MD_NAME.search(text)
    _name_matches(spec, name.group(1) if name else "")
    found = _MD_YIELD.search(text)
    if found is None:
        raise ValueError("snapshot 7-day SEC yield line did not parse")
    month, day, year, raw = found.groups()
    asof = parse_date(f"{int(year):04d}-{int(month):02d}-{int(day):02d}")
    if asof is None:
        raise ValueError(f"snapshot as-of {month}/{day}/{year} is not a date")
    return _mmf_entry(spec, _percent_from_display(raw), asof.isoformat())


def _compact_date(value):
    if isinstance(value, bool):
        raise ValueError(f"as-of {value!r} is not a date")
    text = f"{value:08d}" if isinstance(value, int) else str(value or "").strip()
    if re.fullmatch(r"\d{8}", text):
        text = f"{text[0:4]}-{text[4:6]}-{text[6:8]}"
    day = parse_date(text)
    if day is None:
        raise ValueError(f"as-of {value!r} is not a date")
    return day


def _fed_data(payload, source):
    if not isinstance(payload, dict):
        raise ValueError(f"{source} was not an object")
    status = payload.get("status") if isinstance(payload.get("status"), dict) else {}
    if status.get("state") != "SUCCEEDED":
        raise ValueError(f"{source} status {status.get('state')!r}")
    return payload.get("data")


def fed_from_product(payload, spec):
    data = _fed_data(payload, "product detail")
    if not isinstance(data, dict):
        raise ValueError("product detail has no data")
    symbol = str(data.get("symbol") or "").strip().upper()
    if symbol != spec["ticker"]:
        raise ValueError(f"ticker {symbol!r} is not {spec['ticker']}")
    cusip = str(data.get("CUSIP") or data.get("cusip") or "").strip().upper()
    if cusip and cusip != spec["cusip"].upper():
        raise ValueError(f"cusip {cusip!r} is not {spec['cusip']}")
    if str(data.get("productId") or "") != str(spec["product_id"]):
        raise ValueError(f"product id {data.get('productId')!r} is not {spec['product_id']}")
    _name_matches(spec, data.get("productName"), data.get("productDisplayName"))
    return data


def fed_from_daily(payload, spec):
    data = _fed_data(payload, "daily performance")
    perf = data.get("dailyPerformance") if isinstance(data, dict) else None
    if not isinstance(perf, dict) or perf.get("sevenDayNetYield") is None:
        raise ValueError("daily performance has no 7-day net yield")
    if str(perf.get("productId") or "") != str(spec["product_id"]):
        raise ValueError(f"daily performance product id {perf.get('productId')!r} is not {spec['product_id']}")
    return _mmf_entry(spec, _percent_from_display(perf["sevenDayNetYield"]), _compact_date(perf.get("asOfDate")).isoformat())


def fed_from_yield_history(payload, spec):
    data = _fed_data(payload, "yield history")
    rows = data if isinstance(data, list) else []
    best = None
    best_day = None
    for row in rows:
        if not isinstance(row, dict) or row.get("yieldsNAV7DayNet") is None:
            continue
        symbol = str(row.get("yieldsFundSymbol") or "").strip().upper()
        if symbol != spec["ticker"] or str(row.get("productId") or "") != str(spec["product_id"]):
            continue
        day = _compact_date(row.get("yieldsAsOfDate"))
        if best_day is None or day > best_day:
            best, best_day = row, day
    if best is None:
        raise ValueError("yield history has no 7-day net yield for " + spec["ticker"])
    return _mmf_entry(spec, _percent_from_display(best["yieldsNAV7DayNet"]), best_day.isoformat())


def _read_https(url, host):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json, text/plain;q=0.9, */*;q=0.1"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            final = urllib.parse.urlparse(resp.geturl())
            status = getattr(resp, "status", 200)
            if final.hostname != host or final.scheme != "https":
                raise ValueError(f"unexpected response URL host {final.hostname!r}")
            if status != 200:
                raise ValueError(f"HTTP {status}")
            raw = resp.read(MMF_MAX_BYTES + 1)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"download failed ({_short_err(exc)})") from exc
    if len(raw) > MMF_MAX_BYTES:
        raise ValueError("response too large")
    return raw


def _read_jpm(url):
    return _read_https(url, JPM_HOST)


def _read_fed(url):
    return _read_https(url, FED_HOST)


def _fetch_jpm(spec):
    """Latest published 7-day SEC yield for one J.P. Morgan money market share class."""
    errors = []
    product_url = JPM_PRODUCT_URL.format(cusip=urllib.parse.quote(spec["cusip"]))
    try:
        payload = json.loads(_read_jpm(product_url).decode("utf-8"))
        entry = mmf_from_product_json(payload, spec)
        entry["source"] = "J.P. Morgan product data"
        return entry
    except Exception as exc:
        errors.append(f"product data ({_short_err(exc)})")
    snapshot_url = JPM_SNAPSHOT_URL.format(slug=urllib.parse.quote(spec["slug"]))
    try:
        text = _read_jpm(snapshot_url).decode("utf-8", "replace")
        entry = mmf_from_snapshot(text, spec)
        entry["source"] = "J.P. Morgan product snapshot"
        return entry
    except Exception as exc:
        errors.append(f"snapshot ({_short_err(exc)})")
    raise ValueError("; ".join(errors))


def _fetch_federated(spec):
    """7-day net yield for one Federated Hermes liquidity fund. That figure is the SEC 7-day yield."""
    errors = []
    product_url = FED_PRODUCT_URL.format(product_id=urllib.parse.quote(str(spec["product_id"])))
    daily_url = FED_DAILY_URL.format(product_id=urllib.parse.quote(str(spec["product_id"])))
    try:
        fed_from_product(json.loads(_read_fed(product_url).decode("utf-8")), spec)
        entry = fed_from_daily(json.loads(_read_fed(daily_url).decode("utf-8")), spec)
        entry["source"] = "Federated Hermes daily performance"
        return entry
    except Exception as exc:
        errors.append(f"daily performance ({_short_err(exc)})")
    end = datetime.date.today() + datetime.timedelta(days=1)
    start = end - datetime.timedelta(days=14)
    history_url = FED_YIELDS_URL.format(
        product_id=urllib.parse.quote(str(spec["product_id"])),
        start=start.strftime("%Y%m%d"),
        end=end.strftime("%Y%m%d"),
    )
    try:
        entry = fed_from_yield_history(json.loads(_read_fed(history_url).decode("utf-8")), spec)
        entry["source"] = "Federated Hermes yield history"
        return entry
    except Exception as exc:
        errors.append(f"yield history ({_short_err(exc)})")
    raise ValueError("; ".join(errors))


def fetch_mmf(spec):
    """Latest published 7-day SEC yield for one money market share class."""
    provider = spec.get("provider") or "jpm"
    if provider == "jpm":
        return _fetch_jpm(spec)
    if provider == "federated":
        return _fetch_federated(spec)
    raise ValueError(f"unknown money-market source {provider}")


def apply_mmf_quote(y, spec, quote, today):
    """Replace one money-market entry. Rejects a quote that must not overwrite a good value."""
    if not isinstance(quote, dict):
        raise ValueError("quote is not an object")
    yld = quote.get("yield")
    asof = quote.get("asOf")
    day = parse_date(asof)
    if not _yield_ok(yld) or day is None:
        raise ValueError(f"quote yield {yld!r} as of {asof!r} is unusable")
    if day > today + datetime.timedelta(days=2):
        raise ValueError(f"asOf {asof} is in the future")
    if quote.get("ticker") not in (None, spec["ticker"]):
        raise ValueError(f"quote ticker {quote.get('ticker')!r} is not {spec['ticker']}")
    prev = y.get(spec["key"]) if isinstance(y.get(spec["key"]), dict) else None
    prev_day = parse_date(prev.get("asOf")) if prev else None
    if prev_day and day < prev_day:
        print(
            f"  {spec['ticker']}: fetched {yld}% as of {asof} is older than stored "
            f"{prev.get('yield')}% as of {prev.get('asOf')}; keeping stored"
        )
        return False
    y[spec["key"]] = _mmf_entry(spec, yld, day.isoformat())
    old = "none" if not prev else f"{prev.get('yield')}% as of {prev.get('asOf')}"
    source = f" ({quote['source']})" if quote.get("source") else ""
    print(f"  {spec['ticker']}: {old} -> {yld}% as of {day.isoformat()}{source}")
    return True


def refresh_mmfs(y, today, fetch=None):
    """Update each money market fund. A failure keeps the previous entry and does not raise."""
    fetch = fetch or fetch_mmf
    for spec in MMFS:
        try:
            apply_mmf_quote(y, spec, fetch(spec), today)
        except Exception as exc:
            prev = y.get(spec["key"]) if isinstance(y.get(spec["key"]), dict) else None
            if prev and prev.get("yield") is not None and prev.get("asOf"):
                print(f"  ! {spec['ticker']}: kept {prev.get('yield')}% as of {prev.get('asOf')} ({_short_err(exc)})")
            else:
                y.pop(spec["key"], None)
                print(f"  ! {spec['ticker']}: no yield fetched and no previous value ({_short_err(exc)})")


def _apply_manual_mmf(y, spec, yld, asof, today):
    if yld is None:
        return
    entry = _mmf_entry(spec, yld, asof or today.isoformat())
    prev = y.get(spec["key"]) if isinstance(y.get(spec["key"]), dict) else None
    if prev and _text_ok(prev.get("name"), 1, 160):
        entry["name"] = prev["name"]
    y[spec["key"]] = entry


def business_days_old(as_of, today=None):
    today = today or datetime.date.today()
    start = datetime.date.fromisoformat(as_of)
    return sum(1 for i in range(1, (today - start).days + 1) if (start + datetime.timedelta(i)).weekday() < 5)


def build(argv=None, now=None, mmf_fetch=None):
    ap = argparse.ArgumentParser(description="Update data/yields.json from the public BlackRock iBonds feed.")
    ap.add_argument("--json", help="saved copy of the BlackRock table.jsn feed instead of downloading")
    ap.add_argument("--xls", action="append", default=[], help="BlackRock ENAY .xlsx (repeatable)")
    ap.add_argument("--no-fetch", action="store_true", help="do not download (use with --xls / --pjtxx)")
    ap.add_argument("--pjtxx", type=float, help="PJTXX 7-day SEC yield percent (overrides the J.P. Morgan fetch)")
    ap.add_argument("--pjtxx-asof", help="YYYY-MM-DD for --pjtxx")
    ap.add_argument("--vhpxx", type=float, help="VHPXX 7-day SEC yield percent (overrides the J.P. Morgan fetch)")
    ap.add_argument("--vhpxx-asof", help="YYYY-MM-DD for --vhpxx")
    ap.add_argument("--caixx", type=float, help="CAIXX 7-day SEC yield percent (overrides the Federated Hermes fetch)")
    ap.add_argument("--caixx-asof", help="YYYY-MM-DD for --caixx")
    ap.add_argument("--in", dest="src", help="existing yields.json to keep money-market yields from (default: data/yields.json)")
    ap.add_argument("--out", dest="dest", help="where to write (default: data/yields.json)")
    args = ap.parse_args(argv)
    src = args.src or args.dest or YJ
    dest = args.dest or YJ
    today = now or datetime.date.today()
    y = load_doc(src)
    prev = y.get("asOf")
    if args.json:
        try:
            with open(args.json, encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception as e:
            fail(f"could not read {args.json} ({e})")
        print(f"Reading {args.json}…")
        apply_feed(data, y)
    elif not args.no_fetch:
        print("Downloading BlackRock iBonds ladder data…")
        apply_feed(download_feed(), y)
        print("Downloading money market 7-day SEC yields…")
        refresh_mmfs(y, today, fetch=mmf_fetch)
    for path in args.xls:
        load_xls(path, y)
    manual = {
        "pjtxx": (args.pjtxx, args.pjtxx_asof),
        "vhpxx": (args.vhpxx, args.vhpxx_asof),
        "caixx": (args.caixx, args.caixx_asof),
    }
    for spec in MMFS:
        yld, asof = manual[spec["key"]]
        _apply_manual_mmf(y, spec, yld, asof, today)
    dates = [y[s].get("enayAsOf") for s in SERIES if isinstance(y.get(s), dict)]
    dates.append(y.get("tips", {}).get("realYieldAsOf") if isinstance(y.get("tips"), dict) else None)
    dates = [d for d in dates if d]
    if not dates:
        fail("no as-of date produced")
    y["asOf"] = max(dates)
    y.setdefault("notes", NOTES)
    doc = write_doc(dest, y, now=now)
    age = business_days_old(doc["asOf"], today=now)
    print(f"OK: yields as of {doc['asOf']} (previous {prev}); {age} business day(s) old"
          + ("  ! older than 2 business days" if age > 2 else ""))
    for key, _ticker in (("pjtxx", "PJTXX"),) + OPTIONAL_MMF:
        block = doc.get(key)
        if not isinstance(block, dict):
            continue
        day = parse_date(block.get("asOf"))
        if day and day < today - datetime.timedelta(days=45):
            print(f"  note: {block['ticker']} yield {block['yield']}% is as of {block['asOf']}")
    return doc


def main(argv=None):
    try:
        build(argv)
    except RefreshError as e:
        sys.exit(e.code)


if __name__ == "__main__":
    main()
