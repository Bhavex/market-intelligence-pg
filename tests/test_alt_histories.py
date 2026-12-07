import numpy as np
import pandas as pd
import pytest

import alt_histories as A
import backtest_rigour as R
import strategy_backtest as B

CFG = B.BacktestConfig()


@pytest.fixture(scope="module")
def panel():
    return B.load_synthetic_panel(seed=3, years=4)


@pytest.fixture
def inputs(panel):
    px, sectors = panel
    return A.Inputs(px.copy(), px.copy(), sectors)


def long_prints(frame: pd.DataFrame, dates, tickers, lag_days=0, scale=1.0) -> pd.DataFrame:
    rows = []
    for d in dates:
        for t in tickers:
            rows.append({"ticker": t, "price_date": d, "close": float(frame.loc[d, t]) * scale,
                         "observed_at": pd.Timestamp(d, tz="Asia/Kolkata") + pd.Timedelta(days=lag_days, hours=19)})
    return pd.DataFrame(rows)


class TestErrorModel:
    def test_rate_counts_only_comparable_rows(self):
        df = pd.DataFrame({"classification": ["match"] * 90 + ["intraday_value"] * 5 + ["unexplained"] * 5 +
                           ["split_or_bonus_basis"] * 40 + ["missing_in_yahoo"] * 7,
                           "diff_bp": [0.0] * 90 + [-50.0] * 5 + [200.0] * 5 + [9000.0] * 40 + [None] * 7})
        m = A.ErrorModel.from_reconciliation(df)
        assert m.rate == pytest.approx(10 / 100)
        assert sorted(set(m.magnitudes_bp)) == [50.0, 200.0]

    def test_no_comparable_rows_gives_zero_rate(self):
        df = pd.DataFrame({"classification": ["missing_in_yahoo"], "diff_bp": [None]})
        assert A.ErrorModel.from_reconciliation(df).rate == 0.0


class TestSimulation:
    def test_zero_rate_leaves_prices_alone(self, panel):
        px, _ = panel
        out = A.simulate_errors(px, A.ErrorModel(0.0, np.array([100.0])), np.random.default_rng(1))
        pd.testing.assert_frame_equal(out, px)

    def test_every_cell_moves_by_the_stated_size_at_rate_one(self, panel):
        px, _ = panel
        out = A.simulate_errors(px, A.ErrorModel(1.0, np.array([100.0])), np.random.default_rng(1))
        ratio = (out / px).to_numpy()
        assert np.all(np.isclose(np.abs(ratio - 1), 0.01))

    def test_same_seed_same_errors(self, panel):
        px, _ = panel
        m = A.ErrorModel(0.01, np.array([50.0, 300.0, 2000.0]))
        a = A.simulate_errors(px, m, np.random.default_rng(5))
        b = A.simulate_errors(px, m, np.random.default_rng(5))
        pd.testing.assert_frame_equal(a, b)
        assert not a.equals(px)

    def test_observed_rate_is_close_to_the_model_rate(self, panel):
        px, _ = panel
        out = A.simulate_errors(px, A.ErrorModel(0.02, np.array([100.0])), np.random.default_rng(2))
        share = float((out != px).to_numpy().mean())
        assert share == pytest.approx(0.02, abs=0.005)


class TestFirstPrint:
    def test_late_observations_are_not_first_prints(self, inputs):
        px = inputs.close
        d = px.index[100]
        t = px.columns[0]
        fp = pd.concat([long_prints(px, [d], [t], lag_days=0), long_prints(px, [px.index[101]], [t], lag_days=40)])
        kept = A.true_first_prints(fp)
        assert list(kept["price_date"]) == [d]

    def test_one_tenfold_error_is_caught_by_the_first_print_history_only(self, inputs):
        px = inputs.close
        day = px.index[-10]
        t = px.columns[2]
        dates = list(px.index[-30:])
        fp = long_prints(px, dates, list(px.columns))
        fp.loc[(fp["price_date"] == day) & (fp["ticker"] == t), "close"] *= 10
        inputs.first_print = fp
        a = A.first_print_history(inputs)
        base = A.baseline_px(inputs)
        assert a.px.loc[day, t] == pytest.approx(10 * base.loc[day, t])
        diff = (a.px != base).to_numpy().sum()
        assert diff == 1
        assert a.own_start == dates[0]

    def test_a_consistent_rescale_is_not_a_price_error(self, inputs):
        px = inputs.close
        t = px.columns[1]
        dates = list(px.index[-30:])
        fp = long_prints(px, dates, [t], scale=2.0)
        inputs.first_print = fp
        a = A.first_print_history(inputs)
        pd.testing.assert_frame_equal(a.px, A.baseline_px(inputs))

    def test_dividend_basis_is_carried_over(self, inputs):
        t = inputs.close.columns[0]
        day = inputs.close.index[-5]
        inputs.adj_close.loc[:, t] = inputs.close[t] * 0.9
        fp = long_prints(inputs.close, [day], [t])
        fp.loc[:, "close"] *= 1.01
        inputs.first_print = fp
        a = A.first_print_history(inputs)
        assert a.px.loc[day, t] == pytest.approx(inputs.close.loc[day, t] * 1.01 * 0.9)

    def test_no_first_prints_gives_the_baseline(self, inputs):
        a = A.first_print_history(inputs)
        pd.testing.assert_frame_equal(a.px, A.baseline_px(inputs))
        assert a.own_start is None


class TestOfficialCloses:
    def test_official_value_replaces_vendor_value(self, inputs):
        px = inputs.close
        day, t = px.index[-3], px.columns[4]
        dates = list(px.index[-20:])
        off = long_prints(px, dates, list(px.columns)).drop(columns="observed_at")
        off.loc[(off["price_date"] == day) & (off["ticker"] == t), "close"] *= 1.05
        inputs.official = off
        c = A.official_history(inputs)
        assert c.px.loc[day, t] == pytest.approx(1.05 * px.loc[day, t])
        assert (c.px != A.baseline_px(inputs)).to_numpy().sum() == 1
        assert c.own_start == dates[0]

    def test_split_basis_difference_keeps_the_vendor_value(self, inputs):
        px = inputs.close
        t = px.columns[0]
        dates = list(px.index[-20:])
        off = long_prints(px, dates, [t], scale=5.0).drop(columns="observed_at")
        inputs.official = off
        c = A.official_history(inputs)
        pd.testing.assert_frame_equal(c.px, A.baseline_px(inputs))


class TestPicksAndRanks:
    def test_picks_match_what_the_simulation_actually_held(self, panel):
        px, sectors = panel
        res = B.run_all(px, sectors, CFG)
        picks = A.pick_sets(px, sectors, CFG)
        held = [frozenset(v) for v in res["momentum"].holdings.values()]
        mine = [picks["momentum"][d] for d in sorted(picks["momentum"])]
        assert held == mine[len(mine) - len(held):]

    def test_identical_rankings_give_one_and_reversed_give_minus_one(self):
        idx = pd.date_range("2024-01-01", periods=3)
        a = pd.DataFrame([[1.0, 2.0, 3.0, 4.0]] * 3, index=idx, columns=list("wxyz"))
        assert A.spearman_rows(a, a).tolist() == pytest.approx([1.0, 1.0, 1.0])
        assert A.spearman_rows(a, -a).tolist() == pytest.approx([-1.0, -1.0, -1.0])

    def test_masked_path_agrees_with_the_vectorised_path_when_nothing_is_masked(self, panel):
        px, sectors = panel
        positions = list(range(100, 140))
        fast = A.sector_momentum(px, sectors, 20, positions)
        slow = A.sector_momentum(px, sectors, 20, positions, timeline=B.QualityTimeline(),
                                 membership=B.Membership(pd.DataFrame({"ticker": list(px.columns), "valid_from": px.index[0],
                                                                       "valid_to": pd.NaT})))
        pd.testing.assert_frame_equal(fast.sort_index(axis=1), slow.sort_index(axis=1), check_freq=False)


class TestConclusions:
    def test_a_history_against_itself_changes_nothing(self, panel):
        px, sectors = panel
        ev = A.collect(px, sectors, CFG)
        rows = A.conclusions(ev, ev, None, 50, 21, 0)
        assert not any(r["changed"] for r in rows)
        c3 = [r for r in rows if r["conclusion"] == "C3"]
        assert all(r["value"] == 0 for r in c3)
        c4 = [r for r in rows if r["conclusion"] == "C4"][0]
        assert c4["value"] == pytest.approx(1.0)

    def test_a_big_error_on_a_signal_date_flips_a_pick(self, panel):
        px, sectors = panel
        base = A.collect(px, sectors, CFG)
        bad = px.copy()
        day, i = A._pos_after_warmup(px.index, CFG)[10]
        top = sorted(base.picks["momentum"][day])[0]
        bad.loc[day, top] = bad.loc[day, top] * 0.2
        ev = A.collect(bad, sectors, CFG)
        rows = {(r["conclusion"], r["item"]): r for r in A.conclusions(ev, base, None, 0, 21, 0)}
        assert rows[("C3", "momentum")]["value"] > 0
        assert ev.picks["momentum"][day] != base.picks["momentum"][day]

    def test_flip_rule_needs_the_interval_above_one_percent(self, panel):
        px, sectors = panel
        base = A.collect(px, sectors, CFG)
        ev = A.collect(px, sectors, CFG)
        days = list(ev.picks["momentum"])
        for d in days[:3]:
            ev.picks["momentum"][d] = frozenset({"other"})
        row = [r for r in A.conclusions(ev, base, None, 0, 21, 0) if (r["conclusion"], r["item"]) == ("C3", "momentum")][0]
        assert row["value"] == pytest.approx(3 / len(days))
        assert row["changed"] == (row["lo"] > A.FLIP_THRESHOLD)

    def test_a_sign_flip_in_excess_cagr_is_reported(self, panel):
        px, sectors = panel
        base = A.collect(px, sectors, CFG)
        ev = A.collect(px, sectors, CFG)
        ev.returns = ev.returns.copy()
        ev.returns["momentum"] = ev.returns["benchmark"] + 0.01
        base.returns = base.returns.copy()
        base.returns["momentum"] = base.returns["benchmark"] - 0.01
        row = [r for r in A.conclusions(ev, base, None, 0, 21, 0) if (r["conclusion"], r["item"]) == ("C1", "momentum")][0]
        assert row["changed"] is True or row["changed"] == True

    def test_a_reordered_sharpe_ranking_is_reported(self, panel):
        px, sectors = panel
        base = A.collect(px, sectors, CFG)
        ev = A.collect(px, sectors, CFG)
        ev.returns = ev.returns.copy()
        ev.returns["momentum"] = ev.returns["benchmark"] + 0.01
        row = [r for r in A.conclusions(ev, base, None, 0, 21, 0) if r["conclusion"] == "C2"][0]
        assert row["changed"] and row["value"] >= 2

    def test_short_windows_give_no_return_conclusions(self, panel):
        px, sectors = panel
        ev = A.collect(px, sectors, CFG)
        rows = A.conclusions(ev, ev, px.index[-5], 0, 21, 0)
        assert not [r for r in rows if r["conclusion"] in ("C1", "C2")]


class TestRun:
    def test_refuses_without_the_holdout_look_flag(self, inputs):
        with pytest.raises(PermissionError):
            A.run(inputs, CFG, None, None)

    def test_end_to_end_writes_outputs_and_logs_every_trial(self, inputs, tmp_path):
        px = inputs.close
        dates = list(px.index[-40:])
        inputs.first_print = long_prints(px, dates, list(px.columns))
        inputs.official = long_prints(px, dates, list(px.columns)).drop(columns="observed_at")
        inputs.error_model = A.ErrorModel(0.005, np.array([100.0, 500.0]))
        registry = R.CsvRegistry(tmp_path / "trials.csv")
        out = A.run(inputs, CFG, tmp_path, registry, sims=4, seed=11, boot_draws=50, allow_holdout_look=True, run_tag="t1")
        table = out["table"]
        assert set(table["history"]) >= {"a_first_print", "b_today", "c_nse_close", "d_quality_masked", "e_dated_membership",
                                         "f_simulated"}
        assert (tmp_path / "alt_histories.csv").exists() and (tmp_path / "alt_histories.md").exists()
        sim = table[table["history"] == "f_simulated"]
        assert set(sim["window"]) == {"full"} and (sim["n"] == 4).all()
        trials = registry.trials()
        assert len(trials) == out["summary"]["registered_trials"] > 0
        assert set(trials["source"]) == {A.SOURCE}
        assert set(trials["period"]) <= {"full", "holdout"}
        own = trials[trials["params"].map(lambda p: p["window"]) == "own"]
        assert len(own) and (own["period"] == "holdout").all()

    def test_same_seed_gives_the_same_table(self, inputs, tmp_path):
        inputs.error_model = A.ErrorModel(0.005, np.array([100.0, 500.0]))
        a = A.run(inputs, CFG, None, None, sims=3, seed=5, boot_draws=0, allow_holdout_look=True)["table"]
        b = A.run(inputs, CFG, None, None, sims=3, seed=5, boot_draws=0, allow_holdout_look=True)["table"]
        pd.testing.assert_frame_equal(a, b)


TEST_DB = __import__("os").environ.get("TEST_DATABASE_URL")


@pytest.mark.skipif(not TEST_DB, reason="set TEST_DATABASE_URL to a database with the schema applied")
class TestDatabase:
    def test_inputs_load_and_line_up(self):
        from marketintel.datasource import DbSource
        inputs = A.load_inputs(DbSource(TEST_DB))
        assert inputs.close.shape == inputs.adj_close.shape
        assert set(inputs.sectors) == set(inputs.close.columns)
        assert inputs.close.index.is_monotonic_increasing
        if inputs.first_print is not None and len(inputs.first_print):
            assert {"ticker", "price_date", "close", "observed_at", "priority"} <= set(inputs.first_print.columns)
            assert set(inputs.first_print["ticker"]) <= set(inputs.close.columns)

    def test_a_full_run_on_the_database_panel(self, tmp_path):
        from marketintel.datasource import DbSource
        inputs = A.load_inputs(DbSource(TEST_DB))
        inputs.error_model = A.ErrorModel(0.002, np.array([100.0, 800.0]))
        out = A.run(inputs, CFG, tmp_path, R.CsvRegistry(tmp_path / "t.csv"), sims=2, seed=3, boot_draws=20,
                    allow_holdout_look=True)
        base = out["table"][out["table"]["history"] == A.BASELINE]
        assert not base["changed"].any()
        assert (tmp_path / "alt_histories.json").exists()
