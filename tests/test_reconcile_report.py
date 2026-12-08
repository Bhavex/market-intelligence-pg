import math
from datetime import date, timedelta

import pandas as pd
import pytest

import reconcile_report as RR


def frame():
    rows = []
    start = date(2026, 9, 1)
    days = [start + timedelta(days=i) for i in range(40) if (start + timedelta(days=i)).weekday() < 5]
    for d in days:
        for t in ("A.NS", "B.NS", "C.NS", "D.NS"):
            rows.append({"ticker": t, "trade_date": d, "classification": "match", "yahoo_close": 100.0,
                         "bhav_close": 100.0, "bhav_last": 100.0, "diff_bp": 0.0})
    for i, d in enumerate(days[:10]):
        rows[days.index(d) * 4] = {"ticker": "A.NS", "trade_date": d, "classification": "last_traded_not_close",
                                   "yahoo_close": 101.0, "bhav_close": 100.0, "bhav_last": 101.0, "diff_bp": 100.0}
    rows[-1] = {"ticker": "D.NS", "trade_date": days[-1], "classification": "intraday_value", "yahoo_close": 98.0,
                "bhav_close": 100.0, "bhav_last": 100.5, "diff_bp": -200.0}
    return pd.DataFrame(rows), days


def test_binomial_tail_by_hand():
    assert RR.binom_tail(0, 5, 0.1) == 1.0
    assert RR.binom_tail(5, 5, 0.5) == pytest.approx(1 / 32)
    assert RR.binom_tail(1, 2, 0.5) == pytest.approx(0.75)


@pytest.mark.parametrize("k,n,p", [(40, 1620, 0.02), (3, 81, 0.02), (60, 2000, 0.04)])
def test_binomial_tail_matches_exact_arithmetic_for_large_samples(k, n, p):
    from fractions import Fraction
    q = Fraction(p).limit_denominator(10 ** 9)
    exact = sum(Fraction(math.comb(n, i)) * q ** i * (1 - q) ** (n - i) for i in range(k, n + 1))
    assert RR.binom_tail(k, n, float(q)) == pytest.approx(float(exact), rel=1e-9)


def test_binomial_tail_edges():
    assert RR.binom_tail(6, 5, 0.5) == 0.0
    assert RR.binom_tail(3, 0, 0.5) == 1.0
    assert 0.0 < RR.binom_tail(900, 20250, 0.04) < 1.0
    assert RR.binom_tail(810, 20250, 0.04) > RR.binom_tail(900, 20250, 0.04)


def test_rates_sizes_and_clustering():
    df, days = frame()
    a = RR.analyse(df)
    assert a["pairs"] == 4 * len(days) and a["disagreements"] == 11
    assert a["rate_pct"] == pytest.approx(100 * 11 / (4 * len(days)))
    c = a["by_class"]
    assert c.loc["last_traded_not_close", "pairs"] == 10
    assert c.loc["last_traded_not_close", "mean_abs_rs"] == pytest.approx(1.0)
    assert c.loc["intraday_value", "max_abs_pct"] == pytest.approx(2.0)
    assert a["by_ticker"].index[0] == "A.NS" and a["by_ticker"].loc["A.NS", "disagreements"] == 10
    assert list(a["hot_tickers"].index) == ["A.NS"] and a["hot_dates"].empty
    assert a["tickers_with_any"] == 2 and a["top5_share_pct"] == pytest.approx(100)
    assert set(a["by_month"].index) == {"2026-09", "2026-10"}
    assert list(a["by_weekday"].index) == ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]


def test_markdown_has_every_section():
    df, _ = frame()
    md = RR.markdown(RR.analyse(df))
    for heading in ("By category", "By ticker", "By month", "By weekday", "Clustering", "Disagreements"):
        assert heading in md
    assert "ticker A.NS: 10 of" in md and "+1.00" in md and "-2.000%" in md
    assert "No stored" in RR.markdown(RR.analyse(df.head(0)))


def history_frame():
    t0, t1 = pd.Timestamp("2026-11-04 15:00", tz="UTC"), pd.Timestamp("2026-12-06 22:10", tz="UTC")
    return pd.DataFrame([
        {"ticker": "A.NS", "trade_date": date(2026, 11, 3), "classification": "last_traded_not_close",
         "yahoo_close": 101.0, "bhav_close": 100.0, "reconciled_at": t0},
        {"ticker": "A.NS", "trade_date": date(2026, 11, 3), "classification": "match",
         "yahoo_close": 100.0, "bhav_close": 100.0, "reconciled_at": t1},
        {"ticker": "B.NS", "trade_date": date(2026, 11, 3), "classification": "match",
         "yahoo_close": 50.0, "bhav_close": 50.0, "reconciled_at": t0},
        {"ticker": "B.NS", "trade_date": date(2026, 11, 3), "classification": "match",
         "yahoo_close": 50.0, "bhav_close": 50.0, "reconciled_at": t1}])


def test_classification_changes_keep_only_stock_days_whose_result_moved():
    ch = RR.classification_changes(history_frame())
    assert list(ch["ticker"]) == ["A.NS"]
    r = ch.iloc[0]
    assert (r.first_class, r.last_class, r.first_yahoo, r.last_yahoo) == ("last_traded_not_close", "match", 101.0, 100.0)
    assert RR.classification_changes(history_frame().iloc[0:0]).empty


def test_report_lists_non_basis_disagreements_and_changes():
    df, _ = frame()
    a = RR.analyse(df)
    a["changes"] = RR.classification_changes(history_frame())
    text = RR.markdown(a)
    other = a["rows"][a["rows"]["classification"] != RR.BASIS]
    assert f"#### Disagreements other than a split or bonus basis (all {len(other)})" in text
    assert "#### Stock-days whose result changed between checks (1)" in text
    assert "| 2026-11-03 | A.NS | 2026-11-04 15:00 | last_traded_not_close | 101.00 |" in text
    assert "| stored from |" in text and "| not checked |" in text
    r = other.iloc[0]
    a["stored_from"] = {(r["ticker"], r["trade_date"].date()): "1h"}
    assert f"| {r['diff_pct']:+.3f}% | 1h |" in RR.markdown(a)
