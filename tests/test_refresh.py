#!/usr/bin/env python3
"""Updater and published-file checks. No network."""
import datetime
import io
import json
import pathlib
import re
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import refresh  # noqa: E402

NOW = datetime.date(2026, 11, 9)
ASOF = "2026-11-06"
ASOF_MS = int(datetime.datetime(2026, 11, 6, 20, 0, tzinfo=datetime.timezone.utc).timestamp() * 1000)


def fund(ticker, year, kind, ytw=4.2, ytm=4.4, price=24.126, nav=24.204, dur=2.0, netr=0.10, name=None, with_ytm=True):
    row = {
        "ticker": ticker,
        "maturityYear": year,
        "name": name or f"iShares iBonds {ticker}",
        "types": [kind, "iBonds"],
        "closingPrice": price,
        "navAmount": nav,
        "effectiveDuration": dur,
        "yieldToWorst": ytw,
        "netr": netr,
        "asOfDates": {"closingPriceAsOfDate": ASOF_MS, "yieldToWorst": ASOF_MS},
    }
    if with_ytm:
        row["weightedAvgYieldToMaturity"] = ytm
    return row


def sample_feed(start=2027):
    rows = []
    tips = ["IBID", "IBIE", "IBIF", "IBIG", "IBIH"]
    corp = ["IBDS", "IBDT", "IBDU", "IBDV", "IBDW"]
    treas = ["IBTH", "IBTI", "IBTJ", "IBTK", "IBTL"]
    muni = ["IBMP", "IBMQ", "IBMR", "IBMS", "IBMT"]
    for i, ticker in enumerate(tips):
        rows.append(fund(ticker, start + i, "Tips", ytw=1.25 + i / 100, ytm=3.5, price=25.1, nav=25.2, dur=4))
    for i, ticker in enumerate(corp):
        rows.append(fund(ticker, start + i, "Corporate", ytw=4.5, ytm=4.8))
    for i, ticker in enumerate(treas):
        rows.append(fund(ticker, start + i, "Treasury", ytw=4.1, ytm=4.3, with_ytm=(ticker != "IBTK")))
    for i, ticker in enumerate(muni):
        rows.append(fund(ticker, start + i, "Municipal", ytw=3.1, ytm=3.4))
    rows.append(fund("IBGA", 2044, "Treasury", name="ignored long treasury"))
    rows.append(fund("IBXX", 2030, "High Yield", name="ignored"))
    return rows


def ibmo_row(year=2026, ticker="IBMO", dur=0.00597):
    """Live IBMO print on 2026-11-13: a 2-cent gap over a tiny duration."""
    return fund(
        ticker, year, "Municipal",
        ytw=2.63, ytm=2.8, price=25.61, nav=25.627495, dur=dur, netr=0.1,
        name="iShares iBonds Dec 2026 Term Muni Bond ETF",
    )


def stamp(rows, day):
    ms = int(datetime.datetime(day.year, day.month, day.day, 21, 0, tzinfo=datetime.timezone.utc).timestamp() * 1000)
    out = []
    for row in rows:
        row = dict(row)
        row["asOfDates"] = {"closingPriceAsOfDate": ms, "yieldToWorst": ms}
        out.append(row)
    return out


def pin_mmf_dates(doc, now):
    """Keep a live money-market as-of from failing a test whose clock is earlier."""
    limit = now + datetime.timedelta(days=2)
    for key in ("pjtxx", "vhpxx", "caixx"):
        block = doc.get(key)
        if not isinstance(block, dict):
            continue
        day = refresh.parse_date(block.get("asOf"))
        if day and day > limit:
            block["asOf"] = now.isoformat()
    return doc


def build_feed(rows, doc=None, now=NOW):
    """Refresh against an in-memory feed.

    Returns (doc or None, error or None, dest bytes, dest bytes before, stdout, stderr).
    """
    import tempfile
    raw = doc if doc is not None else json.loads((ROOT / "data" / "yields.json").read_text(encoding="utf-8"))
    base = pin_mmf_dates(json.loads(json.dumps(raw)), now)
    with tempfile.TemporaryDirectory() as td:
        td = pathlib.Path(td)
        src = td / "in.json"
        src.write_text(json.dumps(base), encoding="utf-8")
        dest = td / "out.json"
        dest.write_text('{"keep": true}\n', encoding="utf-8")
        before = dest.read_bytes()
        feed = td / "feed.json"
        feed.write_text(json.dumps(rows), encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                built = refresh.build(["--json", str(feed), "--in", str(src), "--out", str(dest)], now=now)
        except refresh.RefreshError as exc:
            return None, exc, dest.read_bytes(), before, out.getvalue(), err.getvalue()
        return built, None, dest.read_bytes(), before, out.getvalue(), err.getvalue()


class RefreshTests(unittest.TestCase):
    def test_enay_matches_tool_formula(self):
        row = fund("IBDS", 2027, "Corporate", ytw=4.5, ytm=4.8, price=24.126, nav=24.204, dur=2, netr=0.10)
        price, nav = 24.13, 24.20
        expected = (nav - price) / (2 * nav) * 100 + 4.5 - 0.10
        self.assertAlmostEqual(refresh.enay_of(row), expected, places=9)
        self.assertEqual(refresh.cents(expected), 4.54)

    def test_near_maturity_funds_do_not_fail_the_refresh(self):
        # 2026-11-13 live IBMO: duration 0.00597 turns a $0.02 gap into ENAY 15.601%.
        blown = ibmo_row()
        enay = refresh.enay_of(blown)
        self.assertEqual(f"{enay:.3f}", "15.601")
        self.assertFalse(refresh._yield_ok(enay))
        zero = ibmo_row(ticker="IBTG", dur=0)
        zero["types"] = ["Treasury"]
        with self.assertRaises(ZeroDivisionError):
            refresh.enay_of(zero)
        negative = fund("IBDR", 2026, "Corporate", price=30, nav=25, dur=0.01, ytw=4.07, netr=0.1)
        self.assertLess(refresh.enay_of(negative), -2)
        # Equal cents and a negative duration: the spread term is 0, so the
        # yield lands in range. The duration itself is still not usable.
        flipped = fund("IBDQ", 2026, "Corporate", price=24.13, nav=24.13, dur=-1, ytw=4.5, netr=0.1)
        self.assertTrue(refresh._yield_ok(refresh.enay_of(flipped)))
        unpriceable = fund("IBDP", 2024, "Corporate", name="already matured")
        unpriceable.pop("effectiveDuration")
        unpriceable.pop("closingPrice")
        unpriceable.pop("navAmount")

        rows = sample_feed() + [blown, zero, negative, flipped, unpriceable]
        doc, err, written, before, stdout, stderr = build_feed(rows)
        self.assertIsNone(err, stderr)
        self.assertNotEqual(written, before)
        self.assertNotIn("implausible", stderr)
        self.assertNotIn("implausible", stdout)
        for ticker in ("IBMO", "IBTG", "IBDR", "IBDQ", "IBDP"):
            self.assertIn(f"{ticker} matures", stdout)
            self.assertNotIn(ticker, json.dumps(doc))
        self.assertEqual(doc["asOf"], ASOF)
        for series in refresh.SERIES:
            years = [f["maturity"] for f in doc[series]["funds"]]
            self.assertGreaterEqual(min(years), 2027)
            self.assertGreaterEqual(len(years), 5)
        ibds = next(f for f in doc["corporate"]["funds"] if f["ticker"] == "IBDS")
        self.assertEqual(ibds["enay"], 4.54)
        ibmp = next(f for f in doc["muni"]["funds"] if f["ticker"] == "IBMP")
        self.assertEqual(ibmp["maturity"], 2027)
        self.assertEqual(ibmp["enay"], 3.14)
        refresh.validate_doc(doc, now=NOW)

        # The same print on a rung that is still in the ladder fails closed.
        poison = sample_feed()
        for row in poison:
            if row["ticker"] == "IBMP":
                row.update(effectiveDuration=0.00597, closingPrice=25.61, navAmount=25.627495, yieldToWorst=2.63, netr=0.1)
        _, err, written, before, _, stderr = build_feed(poison)
        self.assertIsNotNone(err)
        self.assertEqual(written, before)
        self.assertIn("IBMP: implausible ENAY 15.601%", str(err))
        self.assertIn("IBMP: implausible ENAY 15.601%", stderr)

        # A non-positive duration on a kept fund is rejected even when the
        # formula would return a yield inside the published range.
        sign = sample_feed()
        for row in sign:
            if row["ticker"] == "IBDS":
                row.update(effectiveDuration=-1, closingPrice=24.13, navAmount=24.13)
        _, err, written, before, _, stderr = build_feed(sign)
        self.assertIsNotNone(err)
        self.assertEqual(written, before)
        self.assertIn("IBDS: effectiveDuration -1 is not positive", str(err))
        self.assertIn("Nothing was written", stderr)

        missing = sample_feed() + [ibmo_row(dur=0)]
        missing[-1].pop("maturityYear")
        _, err, written, before, _, _ = build_feed(missing)
        self.assertIsNotNone(err)
        self.assertEqual(written, before)
        self.assertIn("IBMO", str(err))
        self.assertIn("maturity", str(err))

    def test_base_year_is_the_input_asof_year(self):
        # November of the following year: the file's as-of year has rolled,
        # so the fund maturing that year is cash even with IBMO's ENAY.
        rolled = json.loads((ROOT / "data" / "yields.json").read_text(encoding="utf-8"))
        rolled["asOf"] = "2027-11-12"
        rows = stamp(sample_feed(2028), datetime.date(2027, 11, 13))
        rows.append(ibmo_row(year=2027))
        rows.append(ibmo_row(year=2027, ticker="IBTG", dur=0))
        rows[-1]["types"] = ["Treasury"]
        now = datetime.date(2027, 11, 13)
        doc, err, _, _, stdout, stderr = build_feed(rows, doc=rolled, now=now)
        self.assertIsNone(err, stderr)
        self.assertEqual(doc["asOf"], "2027-11-13")
        self.assertIn("IBMO matures 2027", stdout)
        self.assertIn("IBTG matures 2027", stdout)
        tickers = [f["ticker"] for series in refresh.SERIES for f in doc[series]["funds"]]
        self.assertNotIn("IBMO", tickers)
        self.assertNotIn("IBTG", tickers)
        for series in refresh.SERIES:
            self.assertTrue(all(f["maturity"] >= 2028 for f in doc[series]["funds"]))
        refresh.validate_doc(doc, now=now)

        # First refresh after New Year still uses the previous file's year, so
        # the new year's rungs stay in the file and are range-checked.
        prior = json.loads((ROOT / "data" / "yields.json").read_text(encoding="utf-8"))
        prior["asOf"] = "2026-12-31"
        january = stamp(sample_feed(2027), datetime.date(2027, 1, 2))
        doc, err, _, _, stdout, stderr = build_feed(january, doc=prior, now=datetime.date(2027, 1, 5))
        self.assertIsNone(err, stderr)
        self.assertEqual(doc["asOf"], "2027-01-02")
        self.assertIn(2027, [f["maturity"] for f in doc["muni"]["funds"]])
        self.assertNotIn("not a ladder rung", stdout)

        # No asOf on the input uses the same 2026 fallback as ladder.html.
        undated = json.loads((ROOT / "data" / "yields.json").read_text(encoding="utf-8"))
        del undated["asOf"]
        doc, err, _, _, stdout, stderr = build_feed(sample_feed() + [ibmo_row()], doc=undated)
        self.assertIsNone(err, stderr)
        self.assertIn("IBMO matures 2026; not a ladder rung (as-of year 2026)", stdout)
        self.assertNotIn("IBMO", [f["ticker"] for f in doc["muni"]["funds"]])

    def test_published_file_validates_and_matches_embedded(self):
        doc = json.loads((ROOT / "data" / "yields.json").read_text(encoding="utf-8"))
        # The published as-of moves with the market; the frozen NOW is for synthetic feeds.
        refresh.validate_doc(doc, now=datetime.date.today())
        html = (ROOT / "ladder.html").read_text(encoding="utf-8")
        blob = re.search(
            r'<script id="embedded-yields" type="application/json">(.*?)</script>', html, re.S
        ).group(1)
        embedded = json.loads(blob)
        refresh.validate_doc(embedded, now=datetime.date.today())
        self.assertNotIn("vhpxx", embedded)
        self.assertEqual(doc["vhpxx"]["ticker"], "VHPXX")
        self.assertEqual(doc["vhpxx"]["yieldBasis"], "7-day SEC yield")
        self.assertEqual(set(doc["vhpxx"]), refresh.PJ_KEYS)
        self.assertEqual(doc["caixx"]["ticker"], "CAIXX")
        self.assertEqual(doc["caixx"]["yieldBasis"], "7-day SEC yield")
        self.assertEqual(set(doc["caixx"]), refresh.PJ_KEYS)
        self.assertIn("California Municipal Cash Trust", doc["caixx"]["name"])
        self.assertNotEqual(doc["pjtxx"]["asOf"], "2026-09-30")
        self.assertGreater(doc["pjtxx"]["asOf"], "2026-09-30")
        self.assertRegex(doc["asOf"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertRegex(embedded["asOf"], r"^\d{4}-\d{2}-\d{2}$")

    def test_good_feed_writes_schema_and_bad_feed_does_not_overwrite(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            td = pathlib.Path(td)
            base = pin_mmf_dates(json.loads((ROOT / "data" / "yields.json").read_text(encoding="utf-8")), NOW)
            base["corporate"]["funds"].append({
                "ticker": "IBDZ", "maturity": 2099, "name": "stale", "prevClose": 20, "ytm": 4, "enay": 4,
            })
            src = td / "in.json"
            src.write_text(json.dumps(base), encoding="utf-8")
            dest = td / "out.json"
            dest.write_text('{"keep": true}\n', encoding="utf-8")
            before = dest.read_bytes()
            feed = td / "feed.json"
            feed.write_text(json.dumps(sample_feed()), encoding="utf-8")

            doc = refresh.build(["--json", str(feed), "--in", str(src), "--out", str(dest)], now=NOW)
            self.assertEqual(doc["asOf"], ASOF)
            self.assertEqual(doc["pjtxx"], base["pjtxx"])
            for series in refresh.SERIES:
                self.assertGreaterEqual(len(doc[series]["funds"]), 5)
                self.assertTrue(all(refresh.TICKER_RE[series].fullmatch(f["ticker"]) for f in doc[series]["funds"]))
                self.assertNotIn(2099, [f["maturity"] for f in doc[series]["funds"]])
            ibds = next(f for f in doc["corporate"]["funds"] if f["ticker"] == "IBDS")
            self.assertEqual(ibds["enay"], 4.54)
            self.assertEqual(ibds["ytm"], 4.8)
            ibtk = next(f for f in doc["treasury"]["funds"] if f["ticker"] == "IBTK")
            self.assertEqual(ibtk["ytm"], 4.1)
            ibid = next(f for f in doc["tips"]["funds"] if f["ticker"] == "IBID")
            self.assertEqual(ibid["realYield"], 1.25)
            refresh.validate_doc(json.loads(dest.read_text(encoding="utf-8")), now=NOW)

            again = dest.read_bytes()
            refresh.build(["--json", str(feed), "--in", str(dest), "--out", str(dest)], now=NOW)
            self.assertEqual(dest.read_bytes(), again)

            bad = json.loads(feed.read_text(encoding="utf-8"))
            for row in bad:
                if row["ticker"] == "IBDS":
                    row["yieldToWorst"] = 80
            bad_path = td / "bad.json"
            bad_path.write_text(json.dumps(bad), encoding="utf-8")
            kept = dest.read_bytes()
            with self.assertRaises(refresh.RefreshError):
                refresh.build(["--json", str(bad_path), "--in", str(src), "--out", str(dest)], now=NOW)
            self.assertEqual(dest.read_bytes(), kept)

            proc = subprocess.run(
                [sys.executable, str(ROOT / "refresh.py"), "--json", str(td / "missing.json"), "--in", str(src), "--out", str(dest)],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("Nothing was written", proc.stderr)
            self.assertEqual(dest.read_bytes(), kept)

            short = sample_feed()[:3]
            short_path = td / "short.json"
            short_path.write_text(json.dumps(short), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(ROOT / "refresh.py"), "--json", str(short_path), "--in", str(src), "--out", str(dest)],
                capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertEqual(dest.read_bytes(), kept)
            self.assertNotEqual(before, kept)

    def test_validator_rejects_bad_shapes(self):
        doc = json.loads((ROOT / "data" / "yields.json").read_text(encoding="utf-8"))
        # The published file's as-of moves past the frozen clock. Pin dates so each
        # case fails on the defect below, not on a future as-of.
        doc["asOf"] = ASOF
        for series in refresh.SERIES:
            doc[series]["enayAsOf"] = ASOF
        doc["tips"]["realYieldAsOf"] = ASOF
        for key in ("pjtxx", "vhpxx", "caixx"):
            if isinstance(doc.get(key), dict) and doc[key].get("asOf", "") > ASOF:
                doc[key]["asOf"] = ASOF
        refresh.validate_doc(doc, now=NOW)
        cases = []
        broken = json.loads(json.dumps(doc))
        broken["asOf"] = "2026-02-31"
        cases.append(broken)
        broken = json.loads(json.dumps(doc))
        broken["asOf"] = "not-a-date"
        cases.append(broken)
        broken = json.loads(json.dumps(doc))
        broken["tips"]["funds"] = []
        cases.append(broken)
        broken = json.loads(json.dumps(doc))
        broken["tips"]["funds"][0]["ytm"] = 40
        cases.append(broken)
        broken = json.loads(json.dumps(doc))
        broken["tips"]["funds"][0]["ticker"] = "IBGX"
        cases.append(broken)
        broken = json.loads(json.dumps(doc))
        broken["extra"] = 1
        cases.append(broken)
        broken = json.loads(json.dumps(doc))
        del broken["tips"]["funds"][0]["realYield"]
        cases.append(broken)
        broken = json.loads(json.dumps(doc))
        broken["corporate"]["funds"][0]["name"] = "<img src=x>"
        cases.append(broken)
        future = json.loads(json.dumps(doc))
        future["asOf"] = "2099-01-01"
        for series in refresh.SERIES:
            future[series]["enayAsOf"] = "2099-01-01"
        future["tips"]["realYieldAsOf"] = "2099-01-01"
        cases.append(future)
        for bad in cases:
            with self.assertRaises(refresh.RefreshError):
                refresh.validate_doc(bad, now=NOW)

    def test_money_market_parsers_and_fallback(self):
        pjt = next(spec for spec in refresh.MMFS if spec["ticker"] == "PJTXX")
        vhp = next(spec for spec in refresh.MMFS if spec["ticker"] == "VHPXX")
        payload = {
            "fundData": {
                "name": "JPMorgan U.S. Treasury Plus Money Market Fund",
                "shareClass": {
                    "ticker": "PJTXX",
                    "cusip": "4812C2718",
                    "name": "JPMorgan U.S. Treasury Plus Money Market Fund-Premier",
                    "secYield": {"effectiveDate": "2026-12-15", "sevenDaySecYield": 0.0381},
                    "dailyYield": {"effectiveDate": "2026-12-15", "sevenDaySecYield": 0.0379},
                },
            }
        }
        got = refresh.mmf_from_product_json(payload, pjt)
        self.assertEqual(got["yield"], 3.81)
        self.assertEqual(got["asOf"], "2026-12-15")
        self.assertEqual(got["ticker"], "PJTXX")
        self.assertEqual(got["name"], pjt["name"])
        self.assertEqual(got["yieldBasis"], "7-day SEC yield")
        self.assertNotIn("source", got)
        payload["fundData"]["shareClass"]["ticker"] = "VUSXX"
        with self.assertRaises(ValueError):
            refresh.mmf_from_product_json(payload, pjt)
        payload["fundData"]["shareClass"]["ticker"] = "PJTXX"
        payload["fundData"]["name"] = "Some Other Fund"
        payload["fundData"]["shareClass"]["name"] = "Some Other Fund"
        with self.assertRaises(ValueError):
            refresh.mmf_from_product_json(payload, pjt)

        snapshot = """
# Product Snapshot - JPMorgan 100% U.S. Treasury Securities Money Market Fund

- **Product name**: JPMorgan 100% U.S. Treasury Securities Money Market Fund
- **Ticker Symbol**: VHPXX
- **7 Day SEC Yield As of 12/15/2026**: 3.83%
- **7 Day SEC Yield Unsubsidized As of 12/15/2026**: 3.82%
"""
        snap = refresh.mmf_from_snapshot(snapshot, vhp)
        self.assertEqual(snap["yield"], 3.83)
        self.assertEqual(snap["asOf"], "2026-12-15")
        self.assertEqual(snap["name"], vhp["name"])
        with self.assertRaises(ValueError):
            refresh.mmf_from_snapshot(snapshot.replace("VHPXX", "VUSXX"), vhp)

        calls = []

        def fake_read(url):
            calls.append(url)
            if "product-data" in url:
                raise ValueError("blocked")
            return snapshot.encode()

        orig = refresh._read_jpm
        refresh._read_jpm = fake_read
        try:
            fetched = refresh.fetch_mmf(vhp)
        finally:
            refresh._read_jpm = orig
        self.assertEqual(fetched["yield"], 3.83)
        self.assertEqual(fetched["source"], "J.P. Morgan product snapshot")
        self.assertEqual(len(calls), 2)
        self.assertIn("cusip=4812A2819", calls[0])

    def test_money_market_failure_keeps_last_value_and_ibonds(self):
        import tempfile
        base = json.loads((ROOT / "data" / "yields.json").read_text(encoding="utf-8"))
        base.pop("vhpxx", None)
        base["pjtxx"] = {
            "ticker": "PJTXX",
            "name": "JPMorgan U.S. Treasury Plus MMF (PJTXX)",
            "yield": 3.59,
            "asOf": "2026-09-30",
            "yieldBasis": "7-day SEC yield (fact sheet)",
        }
        today = datetime.date(2026, 12, 17)
        kept = json.loads(json.dumps(base))
        refresh.refresh_mmfs(kept, today, fetch=lambda spec: (_ for _ in ()).throw(ValueError("blocked")))
        self.assertEqual(kept["pjtxx"], base["pjtxx"])
        self.assertNotIn("vhpxx", kept)
        self.assertIsNotNone(kept["pjtxx"]["yield"])

        older = {
            "ticker": "PJTXX",
            "name": base["pjtxx"]["name"],
            "yield": 3.40,
            "asOf": "2026-08-01",
            "yieldBasis": "7-day SEC yield",
        }
        stale = json.loads(json.dumps(base))
        def old_quote(spec):
            if spec["ticker"] != "PJTXX":
                raise ValueError("no vhpxx")
            return older
        refresh.refresh_mmfs(stale, today, fetch=old_quote)
        self.assertEqual(stale["pjtxx"]["yield"], 3.59)
        self.assertEqual(stale["pjtxx"]["asOf"], "2026-09-30")
        self.assertNotIn("vhpxx", stale)

        fresh = {
            "pjtxx": {"ticker": "PJTXX", "yield": 3.81, "asOf": "2026-12-15", "source": "J.P. Morgan product data"},
            "vhpxx": {"ticker": "VHPXX", "yield": 3.83, "asOf": "2026-12-15", "source": "J.P. Morgan product data"},
            "caixx": {"ticker": "CAIXX", "yield": 2.91, "asOf": "2026-12-16", "source": "Federated Hermes daily performance"},
        }

        def live_quote(spec):
            return fresh[spec["key"]]

        orig_feed = refresh.download_feed
        refresh.download_feed = lambda: sample_feed()
        try:
            with tempfile.TemporaryDirectory() as td:
                td = pathlib.Path(td)
                src = td / "in.json"
                dest = td / "out.json"
                src.write_text(json.dumps(base), encoding="utf-8")
                failed = refresh.build(
                    ["--in", str(src), "--out", str(dest)],
                    now=today,
                    mmf_fetch=lambda spec: (_ for _ in ()).throw(ValueError("blocked")),
                )
                self.assertEqual(failed["pjtxx"], base["pjtxx"])
                self.assertNotIn("vhpxx", failed)
                self.assertNotIn("null", dest.read_text(encoding="utf-8"))
                ibds = next(f for f in failed["corporate"]["funds"] if f["ticker"] == "IBDS")
                self.assertEqual(ibds["enay"], 4.54)
                refresh.validate_doc(failed, now=today)

                updated = refresh.build(
                    ["--in", str(src), "--out", str(dest)],
                    now=today,
                    mmf_fetch=live_quote,
                )
                self.assertEqual(updated["pjtxx"]["yield"], 3.81)
                self.assertEqual(updated["pjtxx"]["asOf"], "2026-12-15")
                self.assertEqual(updated["pjtxx"]["yieldBasis"], "7-day SEC yield")
                self.assertEqual(updated["pjtxx"]["name"], base["pjtxx"]["name"])
                self.assertEqual(updated["vhpxx"]["ticker"], "VHPXX")
                self.assertEqual(updated["vhpxx"]["yield"], 3.83)
                self.assertEqual(updated["vhpxx"]["asOf"], "2026-12-15")
                self.assertEqual(updated["vhpxx"]["yieldBasis"], "7-day SEC yield")
                self.assertNotIn("source", updated["vhpxx"])
                self.assertIn("100% U.S. Treasury Securities", updated["vhpxx"]["name"])
                self.assertEqual(updated["caixx"]["ticker"], "CAIXX")
                self.assertEqual(updated["caixx"]["yield"], 2.91)
                self.assertEqual(updated["caixx"]["asOf"], "2026-12-16")
                self.assertNotIn("source", updated["caixx"])
                self.assertIn("California Municipal Cash Trust", updated["caixx"]["name"])
                self.assertEqual(
                    [f["ticker"] for f in updated["corporate"]["funds"]],
                    [f["ticker"] for f in failed["corporate"]["funds"]],
                )
                refresh.validate_doc(updated, now=today)

                offline = refresh.build(
                    ["--no-fetch", "--vhpxx", "3.5", "--vhpxx-asof", "2026-12-01",
                     "--in", str(dest), "--out", str(dest)],
                    now=today,
                    mmf_fetch=lambda spec: (_ for _ in ()).throw(AssertionError("offline path fetched")),
                )
        finally:
            refresh.download_feed = orig_feed
        self.assertEqual(offline["vhpxx"]["yield"], 3.5)
        self.assertEqual(offline["vhpxx"]["asOf"], "2026-12-01")
        self.assertEqual(offline["pjtxx"]["yield"], 3.81)

    def test_federated_caixx_parser_and_fallback(self):
        spec = next(item for item in refresh.MMFS if item["ticker"] == "CAIXX")
        product = {
            "status": {"state": "SUCCEEDED"},
            "data": {
                "productId": "1740",
                "productName": "FEDERATED HERMES CALIFORNIA MUNICIPAL CASH TRUST",
                "CUSIP": "60934N369",
                "symbol": "CAIXX",
            },
        }
        refresh.fed_from_product(product, spec)
        daily = {
            "status": {"state": "SUCCEEDED"},
            "data": {"dailyPerformance": {
                "asOfDate": 20261216, "productId": "1740", "sevenDayNetYield": 2.91, "dailyNetYield": 2.84,
            }},
        }
        got = refresh.fed_from_daily(daily, spec)
        self.assertEqual(got["yield"], 2.91)
        self.assertEqual(got["asOf"], "2026-12-16")
        self.assertEqual(got["ticker"], "CAIXX")
        self.assertEqual(got["yieldBasis"], "7-day SEC yield")
        self.assertNotIn("source", got)
        history = {
            "status": {"state": "SUCCEEDED"},
            "data": [
                {"productId": "1740", "yieldsAsOfDate": 20261215, "yieldsFundSymbol": "CAIXX", "yieldsNAV7DayNet": 2.83, "yieldsNAV7DayUnsubNet": 2.75},
                {"productId": "1740", "yieldsAsOfDate": 20261216, "yieldsFundSymbol": "CAIXX", "yieldsNAV7DayNet": 2.91, "yieldsNAV7DayUnsubNet": 2.83},
                {"productId": "1740", "yieldsAsOfDate": 20261216, "yieldsFundSymbol": "CCCXX", "yieldsNAV7DayNet": 9.99},
            ],
        }
        hist = refresh.fed_from_yield_history(history, spec)
        self.assertEqual((hist["yield"], hist["asOf"]), (2.91, "2026-12-16"))
        wrong = json.loads(json.dumps(product))
        wrong["data"]["symbol"] = "VCTXX"
        with self.assertRaises(ValueError):
            refresh.fed_from_product(wrong, spec)

        calls = []

        def fake_read(url):
            calls.append(url)
            if "DailyPerformance" in url:
                raise ValueError("blocked")
            if "ProductDetailMain" in url:
                return json.dumps(product).encode()
            return json.dumps(history).encode()

        orig = refresh._read_fed
        refresh._read_fed = fake_read
        try:
            fetched = refresh.fetch_mmf(spec)
        finally:
            refresh._read_fed = orig
        self.assertEqual(fetched["yield"], 2.91)
        self.assertEqual(fetched["asOf"], "2026-12-16")
        self.assertEqual(fetched["source"], "Federated Hermes yield history")
        self.assertTrue(any("PerformanceReturnsYieldsForLiquidityFunds" in url for url in calls))

    def test_workflow_permissions_and_pins(self):
        text = (ROOT / ".github" / "workflows" / "refresh-yields.yml").read_text(encoding="utf-8")
        self.assertIn("contents: write", text)
        self.assertIn("workflow_dispatch", text)
        self.assertIn("30 22 * * 1-5", text)
        uses = re.findall(r"uses:\s*(\S+)", text)
        self.assertEqual(uses, [
            "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
            "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0",
        ])
        self.assertNotIn("pull-requests:", text)
        self.assertNotIn("id-token:", text)
        html = (ROOT / "ladder.html").read_text(encoding="utf-8")
        self.assertIn(
            'content="connect-src https://raw.githubusercontent.com; form-action \'none\'; img-src \'self\' data: blob:; base-uri \'none\'"',
            html,
        )
        self.assertEqual(len(re.findall(r"\bfetch\s*\(", html)), 1)
        self.assertIn("https://raw.githubusercontent.com/Dmat9CFP/ibonds-yields/main/data/yields.json", html)
        self.assertNotIn("/workspace/ladder-tool", html)


if __name__ == "__main__":
    unittest.main()
