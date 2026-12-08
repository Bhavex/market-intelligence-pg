import argparse
import json
import math
import os
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

import backtest_rigour as R
import fragility as F
import reconcile
import strategy_backtest as B

HISTORIES = ("a_first_print", "b_today", "c_nse_close", "d_quality_masked", "e_dated_membership", "f_simulated")
BASELINE = "b_today"
STRATEGIES = ("momentum", "sector_strength", "equal_weight_rebalanced")
SOURCE = "alt_histories"
FIRST_PRINT_LAG_DAYS = 5
FLIP_THRESHOLD = 0.01
SIGNAL_ITEMS = ("trend", "is_anomaly", "breakout_52w", "rsi_zone")
DEFAULT_BOOT_DRAWS = 2000
RANK_THRESHOLD = 0.8
RESCALE_TOL = 0.005
MIN_OBS = 20
NOT_VENDOR_ERRORS = ("missing_in_yahoo", "missing_in_bhavcopy", "split_or_bonus_basis")
DEFAULT_SEED = 20261207


def wilson(k: int, n: int, z: float = 1.96):
    if n == 0:
        return (float("nan"), float("nan"), float("nan"))
    p = k / n
    den = 1 + z * z / n
    c = (p + z * z / (2 * n)) / den
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return (p, max(0.0, c - h), min(1.0, c + h))


@dataclass
class ErrorModel:
    rate: float
    magnitudes_bp: np.ndarray

    @staticmethod
    def from_reconciliation(df: pd.DataFrame) -> "ErrorModel":
        compared = df[~df["classification"].isin(NOT_VENDOR_ERRORS)]
        if compared.empty:
            return ErrorModel(0.0, np.array([]))
        wrong = compared[compared["classification"] != "match"]
        mags = pd.to_numeric(wrong["diff_bp"], errors="coerce").abs().dropna().to_numpy(dtype=float)
        return ErrorModel(len(wrong) / len(compared), mags)

    def to_dict(self) -> dict:
        m = self.magnitudes_bp
        return {"rate": self.rate, "n_error_magnitudes": int(len(m)),
                "median_abs_bp": float(np.median(m)) if len(m) else None,
                "max_abs_bp": float(m.max()) if len(m) else None}


@dataclass
class Inputs:
    close: pd.DataFrame
    adj_close: pd.DataFrame
    sectors: dict
    first_print: pd.DataFrame | None = None
    official: pd.DataFrame | None = None
    timeline: B.QualityTimeline | None = None
    membership: B.Membership | None = None
    error_model: ErrorModel | None = None
    volume: pd.DataFrame | None = None
    replica_check: dict | None = None


@dataclass
class History:
    name: str
    px: pd.DataFrame
    own_start: pd.Timestamp | None
    timeline: B.QualityTimeline | None = None
    membership: B.Membership | None = None


def baseline_px(inputs: Inputs) -> pd.DataFrame:
    return inputs.adj_close.where(inputs.adj_close.notna(), inputs.close)


def adjustment_factor(inputs: Inputs) -> pd.DataFrame:
    f = inputs.adj_close / inputs.close
    return f.where(np.isfinite(f) & (f > 0))


def on_today_basis(hist_close: pd.DataFrame, inputs: Inputs) -> pd.DataFrame:
    hist_close = hist_close.reindex_like(inputs.close)
    f = adjustment_factor(inputs)
    scaled = hist_close.where(f.isna(), hist_close * f)
    return scaled.where(hist_close.notna(), baseline_px(inputs))


def rescale_mask(ratio: pd.DataFrame) -> pd.DataFrame:
    near = pd.DataFrame(False, index=ratio.index, columns=ratio.columns)
    for k in reconcile.SPLIT_FACTORS:
        for f in (k, 1 / k):
            near |= ((ratio / f) - 1).abs() < RESCALE_TOL
    same_prev = ((ratio / ratio.shift(1)) - 1).abs() < RESCALE_TOL
    same_next = ((ratio / ratio.shift(-1)) - 1).abs() < RESCALE_TOL
    return near & (same_prev | same_next)


def _wide(df: pd.DataFrame, value: str, like: pd.DataFrame) -> pd.DataFrame:
    d = df.copy()
    d["price_date"] = pd.to_datetime(d["price_date"])
    wide = d.pivot_table(index="price_date", columns="ticker", values=value, aggfunc="first")
    return wide.reindex(index=like.index, columns=like.columns)


def true_first_prints(first_print: pd.DataFrame, lag_days: int = FIRST_PRINT_LAG_DAYS) -> pd.DataFrame:
    d = first_print.copy()
    d["price_date"] = pd.to_datetime(d["price_date"])
    seen = pd.to_datetime(d["observed_at"], utc=True).dt.tz_convert("Asia/Kolkata").dt.tz_localize(None).dt.normalize()
    lag = (seen - d["price_date"]).dt.days
    d = d[(lag >= 0) & (lag <= lag_days)].copy()
    d["_seen"] = pd.to_datetime(d["observed_at"], utc=True)
    if "priority" not in d.columns:
        d["priority"] = 0
    d = d.sort_values(["ticker", "price_date", "priority", "_seen"], kind="stable")
    return d.drop_duplicates(["ticker", "price_date"], keep="first")


def first_print_history(inputs: Inputs) -> History:
    base = baseline_px(inputs)
    if inputs.first_print is None or inputs.first_print.empty:
        return History("a_first_print", base, None)
    fp = true_first_prints(inputs.first_print)
    hist = _wide(fp, "close", inputs.close)
    drop = rescale_mask(hist / inputs.close)
    hist = hist.where(~drop)
    px = on_today_basis(hist, inputs)
    seen = hist.notna().any(axis=1)
    return History("a_first_print", px, seen.index[seen.argmax()] if seen.any() else None)


def official_history(inputs: Inputs) -> History:
    base = baseline_px(inputs)
    if inputs.official is None or inputs.official.empty:
        return History("c_nse_close", base, None)
    off = _wide(inputs.official, "close", inputs.close)
    drop = rescale_mask(off / inputs.close)
    off = off.where(~drop)
    hist = off.where(off.notna(), inputs.close)
    px = on_today_basis(hist, inputs)
    has = off.notna().any(axis=1)
    return History("c_nse_close", px, has.index[has.argmax()] if has.any() else None)


def quality_history(inputs: Inputs) -> History:
    tl = inputs.timeline
    start = None
    if tl is not None and len(tl):
        first = tl.states["decided_at"].min().tz_convert("Asia/Kolkata").tz_localize(None).normalize()
        start = first
    return History("d_quality_masked", baseline_px(inputs), start, timeline=tl)


def membership_history(inputs: Inputs) -> History:
    ms = inputs.membership
    start = None
    if ms is not None:
        dates = ms.change_dates()
        start = pd.Timestamp(dates[0]) if dates else None
    return History("e_dated_membership", baseline_px(inputs), start, membership=ms)


def simulate_errors(px: pd.DataFrame, model: ErrorModel, rng: np.random.Generator) -> pd.DataFrame:
    if model.rate <= 0 or len(model.magnitudes_bp) == 0:
        return px.copy()
    values = px.to_numpy(dtype=float).copy()
    hit = (rng.random(values.shape) < model.rate) & np.isfinite(values)
    n = int(hit.sum())
    if n:
        mags = rng.choice(model.magnitudes_bp, size=n, replace=True)
        signs = rng.choice([-1.0, 1.0], size=n)
        values[hit] = values[hit] * (1 + signs * mags / 1e4)
    return pd.DataFrame(values, index=px.index, columns=px.columns)


def _pos_after_warmup(index: pd.DatetimeIndex, cfg: B.BacktestConfig) -> list:
    position = {d: i for i, d in enumerate(index)}
    out = []
    for d in B.signal_dates(index):
        i = position[d]
        if i >= cfg.warmup_days and i + cfg.lag_days < len(index):
            out.append((d, i))
    return out


def _two_rows(px: pd.DataFrame, i: int, lookback: int, day, timeline, membership) -> pd.DataFrame:
    frame = px.iloc[[i - lookback, i]]
    if membership is not None:
        keep = membership.members(day)
        frame = frame[[c for c in frame.columns if c in keep]]
    if timeline is not None:
        frame = timeline.mask(day, frame)
    return frame


def pick_sets(px, sectors, cfg, timeline=None, membership=None) -> dict:
    out = {"momentum": {}, "sector_strength": {}}
    for day, i in _pos_after_warmup(px.index, cfg):
        f = _two_rows(px, i, cfg.momentum_lookback, day, timeline, membership)
        w = B.momentum_weights(f, 1, cfg.momentum_top_n)
        out["momentum"][day] = frozenset(w.index[w > 0])
        g = _two_rows(px, i, cfg.sector_lookback, day, timeline, membership)
        s = B.sector_strength_weights(g, sectors, 1, cfg.sector_top_k)
        out["sector_strength"][day] = frozenset(sectors.get(t) for t in s.index[s > 0])
    return out


def sector_momentum(px, sectors, lookback, positions, timeline=None, membership=None) -> pd.DataFrame:
    labels = pd.Series(sectors)
    if timeline is None and membership is None:
        mom = px / px.shift(lookback) - 1
        sm = mom.T.groupby(labels.reindex(mom.columns).to_numpy()).mean().T
        out = sm.loc[[px.index[i] for i in positions]]
        out.index.name = None
        return out
    rows = {}
    for i in positions:
        day = px.index[i]
        f = _two_rows(px, i, lookback, day, timeline, membership)
        m = (f.iloc[-1] / f.iloc[0] - 1).dropna()
        rows[day] = m.groupby(labels.reindex(m.index).to_numpy()).mean()
    return pd.DataFrame.from_dict(rows, orient="index")


def spearman_rows(a: pd.DataFrame, b: pd.DataFrame) -> pd.Series:
    b = b.reindex(index=a.index, columns=a.columns)
    out = {}
    av, bv = a.to_numpy(dtype=float), b.to_numpy(dtype=float)
    for k, day in enumerate(a.index):
        m = np.isfinite(av[k]) & np.isfinite(bv[k])
        if m.sum() < 3:
            continue
        ra = pd.Series(av[k][m]).rank().to_numpy()
        rb = pd.Series(bv[k][m]).rank().to_numpy()
        if ra.std() == 0 or rb.std() == 0:
            continue
        out[day] = float(np.corrcoef(ra, rb)[0, 1])
    return pd.Series(out, dtype=float)


def signal_table(px: pd.DataFrame, volume: pd.DataFrame | None) -> pd.DataFrame:
    wide = px.rename_axis(index="price_date", columns="ticker")
    p = wide.reset_index().melt(id_vars="price_date", var_name="ticker", value_name="close")
    if volume is None:
        p["volume"] = np.nan
    else:
        v = volume.reindex_like(px).rename_axis(index="price_date", columns="ticker")
        p["volume"] = v.reset_index().melt(id_vars="price_date", var_name="ticker", value_name="volume")["volume"].to_numpy()
    p["close"] = pd.to_numeric(p["close"], errors="coerce").astype(float)
    p["volume"] = pd.to_numeric(p["volume"], errors="coerce").astype(float)
    p = p.sort_values(["ticker", "price_date"], kind="stable")
    p = p[p.groupby("ticker", sort=False)["close"].transform(lambda x: x.notna().cummax())].copy()
    for c in ("adj_close", "open", "high", "low"):
        p[c] = p["close"]
    p["sector_name"] = ""
    p["in_dashboard"] = True
    p["cap_group"] = ""
    f = F.features(p, use_raw_close=True)
    s = F.day_signals(f, f["px"].to_numpy(), f["volume"].to_numpy())
    out = pd.DataFrame({"ticker": f["ticker"].to_numpy(), "price_date": f["price_date"].to_numpy(), "trend": s["trend"],
                        "is_anomaly": s["is_anomaly"], "breakout_52w": s["breakout_52w"],
                        "rsi_zone": s["rsi_zone"].astype(float), "valid": True})
    return out.set_index(["ticker", "price_date"])


def signal_evidence(px: pd.DataFrame, volume: pd.DataFrame | None, timeline=None) -> pd.DataFrame:
    full = signal_table(px, volume)
    if timeline is None or not len(timeline):
        return full
    decided = timeline.states["decided_at"].dt.tz_convert("UTC").dt.tz_localize(None).to_numpy()
    stamps = np.array([np.datetime64(timeline.decision_time(d).tz_convert("UTC").tz_localize(None)) for d in px.index])
    known = np.searchsorted(decided, stamps, side="right")
    for k in sorted(set(known.tolist()) - {0}):
        days = px.index[known == k]
        cells = [(t, d) for t, d in timeline.excluded_at(timeline.decision_time(days[0])) if t in px.columns and d in px.index]
        if not cells:
            continue
        tickers = sorted({t for t, _ in cells})
        masked = px[tickers].copy()
        for t, d in cells:
            masked.loc[d, t] = np.nan
        sub = signal_table(masked, None if volume is None else volume[tickers])
        sub = sub[sub.index.get_level_values("price_date").isin(days)]
        hidden = pd.Series([pd.isna(masked.loc[d, t]) for t, d in sub.index], index=sub.index)
        sub = sub.assign(valid=~hidden)
        for c in (*SIGNAL_ITEMS, "valid"):
            full.loc[sub.index, c] = sub[c].to_numpy()
    return full


@dataclass
class Evidence:
    returns: pd.DataFrame
    picks: dict
    sector_mom: pd.DataFrame
    signals: pd.DataFrame | None = None


def collect(px, sectors, cfg, timeline=None, membership=None, volume=None, with_signals: bool = True) -> Evidence:
    res = B.run_all(px, sectors, cfg, timeline, membership)
    returns = pd.DataFrame({k: v.returns for k, v in res.items()})
    picks = pick_sets(px, sectors, cfg, timeline, membership)
    positions = [i for i in range(len(px.index)) if i >= max(cfg.warmup_days, cfg.sector_lookback)]
    signals = signal_evidence(px, volume, timeline) if with_signals else None
    return Evidence(returns, picks, sector_momentum(px, sectors, cfg.sector_lookback, positions, timeline, membership), signals)


def _sign(x) -> int:
    return 0 if x is None or not np.isfinite(x) else (1 if x > 0 else -1)


def _ranking(returns: pd.DataFrame) -> tuple:
    sharpe = {k: B.metrics(returns[k])["sharpe"] for k in returns.columns}
    return tuple(sorted(sharpe, key=lambda k: (-(sharpe[k] if np.isfinite(sharpe[k]) else -np.inf), k)))


def _slice(df, start):
    return df if start is None else df[df.index >= start]


def _flip_rows(ev: Evidence, base: Evidence, start) -> list:
    if ev.signals is None or base.signals is None:
        return []
    a, b = ev.signals, base.signals
    if start is not None:
        a = a[a.index.get_level_values("price_date") >= start]
    j = a.join(b[list(SIGNAL_ITEMS)].add_suffix("_base"), how="inner")
    rows = []
    for item in SIGNAL_ITEMS:
        x, y = j[item], j[item + "_base"]
        comparable = j["valid"].astype(bool) & y.notna()
        same = (x == y) | (x.isna() & y.isna())
        k, n = int((comparable & ~same).sum()), int(comparable.sum())
        p, lo, hi = wilson(k, n)
        rows.append({"conclusion": "C3", "item": item, "baseline": 0.0, "value": p, "lo": lo, "hi": hi, "n": n,
                     "changed": bool(n and lo > FLIP_THRESHOLD), "detail": f"{k} of {n} stock-days"})
    return rows


def conclusions(ev: Evidence, base: Evidence, start, boot_draws: int = 0, block: int = 21, seed: int = 0) -> list:
    r, br = _slice(ev.returns, start), _slice(base.returns, start)
    rows = []
    if len(r) >= MIN_OBS and len(br) >= MIN_OBS:
        boot = None
        if boot_draws:
            boot = R.bootstrap(r, draws=boot_draws, block=min(block, max(1, len(r) // 2)), seed=seed).set_index(["strategy", "metric"])
        for s in STRATEGIES:
            val = B.metrics(r[s], r["benchmark"])["excess_cagr_vs_benchmark"]
            ref = B.metrics(br[s], br["benchmark"])["excess_cagr_vs_benchmark"]
            lo = hi = float("nan")
            if boot is not None:
                lo, hi = boot.loc[(s, "excess_cagr_vs_benchmark"), ["lo", "hi"]]
            rows.append({"conclusion": "C1", "item": s, "baseline": ref, "value": val, "lo": lo, "hi": hi, "n": len(r),
                         "changed": _sign(val) != _sign(ref), "detail": ""})
        rank, ref_rank = _ranking(r), _ranking(br)
        moved = sum(1 for a, b in zip(rank, ref_rank) if a != b)
        rows.append({"conclusion": "C2", "item": "sharpe_ranking", "baseline": 0.0, "value": float(moved), "lo": float("nan"),
                     "hi": float("nan"), "n": len(r), "changed": rank != ref_rank, "detail": " > ".join(rank)})
    rows += _flip_rows(ev, base, start)
    rho = spearman_rows(_slice(base.sector_mom, start), _slice(ev.sector_mom, start))
    if len(rho):
        lo = hi = float("nan")
        if boot_draws:
            idx = R.block_indices(len(rho), min(block, len(rho)), boot_draws, np.random.default_rng(seed))
            means = rho.to_numpy()[idx].mean(axis=1)
            lo, hi = float(np.quantile(means, 0.025)), float(np.quantile(means, 0.975))
        rows.append({"conclusion": "C4", "item": "sector_rank_spearman", "baseline": 1.0, "value": float(rho.mean()), "lo": lo,
                     "hi": hi, "n": len(rho), "changed": bool(rho.mean() < RANK_THRESHOLD), "detail": ""})
    return rows


def _aggregate(runs: list) -> list:
    df = pd.DataFrame([r for rr in runs for r in rr])
    out = []
    for (window, conclusion, item), g in df.groupby(["window", "conclusion", "item"], sort=False):
        detail = g["detail"].mode().iloc[0] if conclusion == "C2" else ""
        out.append({"window": window, "conclusion": conclusion, "item": item, "baseline": float(g["baseline"].iloc[0]),
                    "value": float(g["value"].median()), "lo": float(g["value"].quantile(0.025)),
                    "hi": float(g["value"].quantile(0.975)), "n": len(g), "changed": float(g["changed"].mean()) > 0.5,
                    "p_changed": float(g["changed"].mean()), "detail": detail})
    return out


def build_histories(inputs: Inputs) -> dict:
    return {"a_first_print": first_print_history(inputs), BASELINE: History(BASELINE, baseline_px(inputs), None),
            "c_nse_close": official_history(inputs), "d_quality_masked": quality_history(inputs),
            "e_dated_membership": membership_history(inputs)}


def window_starts(h: History) -> dict:
    out = {"full": None}
    if h.own_start is not None:
        out["own"] = h.own_start
    return out


def trial_period(start, cut) -> str:
    return "full" if start is None else ("holdout" if start >= cut else "full")


def register(registry, run_tag, code_version, history: str, px: pd.DataFrame, cfg, window: str, start, returns: pd.DataFrame,
             cut) -> list:
    if registry is None:
        return []
    r = _slice(returns, start)
    out = []
    if len(r) < 2:
        return out
    fp = R.data_fingerprint(px)
    for k in r.columns:
        bench = None if k == "benchmark" else r["benchmark"]
        m = B.metrics(r[k], bench)
        trial = R.Trial(run_tag, code_version, SOURCE, fp, str(px.index[0].date()), str(px.index[-1].date()), k,
                        {**R.params_of(k, cfg), "history": history, "window": window},
                        trial_period(start, cut), str(r.index[0].date()), str(r.index[-1].date()), "realistic",
                        cfg.cost_bp, len(r), R._clean(m), f"alt_history_{history[0]}", False)
        out.append(registry.register(trial))
    return out


def run(inputs: Inputs, cfg: B.BacktestConfig, out: Path | None, registry, sims: int = 200, seed: int = DEFAULT_SEED,
        boot_draws: int = DEFAULT_BOOT_DRAWS, block: int = 21, holdout_years: float = 3.0, allow_holdout_look: bool = False,
        run_tag: str | None = None) -> dict:
    if not allow_holdout_look:
        raise PermissionError("every window here includes dates inside the holdout; pass allow_holdout_look=True to log one look")
    sectors = inputs.sectors
    histories = build_histories(inputs)
    base_px = histories[BASELINE].px
    cut = R.holdout_start(base_px.index, holdout_years)
    tag = run_tag or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    code_version = os.environ.get("GITHUB_SHA", "local")
    base_ev = collect(base_px, sectors, cfg, volume=inputs.volume)
    rows, registered = [], []
    for name, h in histories.items():
        ev = base_ev if name == BASELINE else collect(h.px, sectors, cfg, h.timeline, h.membership, inputs.volume,
                                                        with_signals=name != "e_dated_membership")
        for window, start in window_starts(h).items():
            for row in conclusions(ev, base_ev, start, boot_draws, block, seed):
                rows.append({"history": name, "window": window, "window_start": None if start is None else str(start.date()),
                             "p_changed": float(row["changed"]), **row})
            registered += register(registry, tag, code_version, name, h.px, cfg, window, start, ev.returns, cut)
    sim_note = None
    model = inputs.error_model
    if sims and model is not None:
        rng = np.random.default_rng(seed)
        runs = []
        for _ in range(sims):
            sim = simulate_errors(base_px, model, rng)
            ev = collect(sim, sectors, cfg, volume=inputs.volume)
            runs.append([{**r, "window": "full"} for r in conclusions(ev, base_ev, None, 0, block, 0)])
        for row in _aggregate(runs):
            rows.append({"history": "f_simulated", "window_start": None, **row})
        sim_note = {"runs": sims, "seed": seed, "error_model": model.to_dict()}
    table = pd.DataFrame(rows)
    cols = ["history", "window", "window_start", "conclusion", "item", "baseline", "value", "lo", "hi", "n", "changed",
            "p_changed", "detail"]
    table = table[cols]
    summary = {"run_tag": tag, "code_version": code_version, "config": asdict(cfg), "seed": seed, "holdout_start": str(cut.date()),
               "baseline": BASELINE, "rules": {"C1": "sign of excess CAGR versus buy-and-hold differs from the baseline history",
                                                "C2": "Sharpe ranking of the four strategies differs from the baseline history",
                                                "C3": f"Wilson interval of a dashboard signal's flip rate lies wholly above {FLIP_THRESHOLD:.0%}",
                                                "C4": f"mean daily Spearman of sector rankings below {RANK_THRESHOLD}"},
               "windows": {n: {w: None if s is None else str(s.date()) for w, s in window_starts(h).items()}
                           for n, h in histories.items()},
               "signal_replica": inputs.replica_check, "simulation": sim_note, "registered_trials": len(registered)}
    if out is not None:
        out.mkdir(parents=True, exist_ok=True)
        table.to_csv(out / "alt_histories.csv", index=False)
        (out / "alt_histories.json").write_text(json.dumps(R._clean(summary), indent=2))
        (out / "alt_histories.md").write_text(markdown(table, summary))
    return {"table": table, "summary": summary}


def _num(x, digits=4) -> str:
    return "" if x is None or (isinstance(x, float) and not np.isfinite(x)) else f"{x:.{digits}f}"


def markdown(table: pd.DataFrame, summary: dict) -> str:
    lines = ["# Do the conclusions survive a different price history?", "",
             f"Baseline history: `{summary['baseline']}`. Holdout starts {summary['holdout_start']}; one look is logged.", "",
             "Decision rules:"]
    lines += [f"- **{k}**: a conclusion changes when {v}." for k, v in summary["rules"].items()]
    lines += ["", "| history | window | conclusion | item | baseline | value | 95% interval | n | changed |",
              "|---|---|---|---|---|---|---|---|---|"]
    for r in table.itertuples():
        interval = "" if not (np.isfinite(r.lo) and np.isfinite(r.hi)) else f"{_num(r.lo)} to {_num(r.hi)}"
        verdict = "yes" if r.changed else "no"
        if r.history == "f_simulated":
            verdict += f" ({r.p_changed:.0%} of runs)"
        lines.append(f"| {r.history} | {r.window} | {r.conclusion} | {r.item} | {_num(r.baseline)} | {_num(r.value)} | "
                     f"{interval} | {r.n} | {verdict} |")
    return "\n".join(lines) + "\n"


def _exists(src, name: str) -> bool:
    return bool(src.query("SELECT to_regclass(%s) IS NOT NULL AS ok", (f"public.{name}",))["ok"].iloc[0])


def replica_check(src) -> dict:
    p = src.query("""SELECT p.ticker, p.price_date, p.open::float8 AS open, p.high::float8 AS high, p.low::float8 AS low,
                          p.close::float8 AS close, p.adj_close::float8 AS adj_close, p.volume::float8 AS volume,
                          sec.sector_name, c.in_dashboard, c.cap_group
                   FROM daily_prices p JOIN companies c ON c.ticker = p.ticker
                   JOIN sectors sec ON sec.sector_id = c.sector_id
                   WHERE c.in_dashboard ORDER BY p.ticker, p.price_date""")
    s = src.query("""SELECT s.ticker, s.signal_date AS price_date, s.momentum_20d::float8 AS momentum_20d,
                          s.rsi_14::float8 AS rsi_14, s.trend, s.is_anomaly, s.breakout_52w, s.strong_breakout,
                          s.volume_zscore_20d::float8 AS volume_zscore_20d
                   FROM signals s JOIN companies c ON c.ticker = s.ticker WHERE c.in_dashboard""")
    p["price_date"] = pd.to_datetime(p["price_date"])
    s["price_date"] = pd.to_datetime(s["price_date"])
    return F.validate(F.features(p), s)


def load_inputs(src, universe: str = "dashboard_25") -> Inputs:
    daily = src.query("""SELECT price_date, ticker, sector_name, close::float8 AS close, adj_close::float8 AS adj_close,
                                volume::float8 AS volume
                         FROM v_company_daily ORDER BY price_date, ticker""")
    daily["price_date"] = pd.to_datetime(daily["price_date"])
    close = daily.pivot(index="price_date", columns="ticker", values="close").sort_index().astype(float)
    adj = daily.pivot(index="price_date", columns="ticker", values="adj_close").sort_index().astype(float)
    volume = daily.pivot(index="price_date", columns="ticker", values="volume").sort_index().astype(float)
    sectors = daily.drop_duplicates("ticker").set_index("ticker")["sector_name"].to_dict()
    parts = []
    if _exists(src, "price_observations"):
        o = src.query("""SELECT DISTINCT ON (o.ticker, o.price_date) o.ticker, o.price_date, o.close::float8 AS close,
                                o.observed_at, 0 AS priority
                         FROM price_observations o JOIN companies c ON c.ticker = o.ticker
                         WHERE o.source = 'yahoo' AND o.close IS NOT NULL AND c.in_dashboard
                         ORDER BY o.ticker, o.price_date, o.observed_at, o.observation_id""")
        parts.append(o)
    if _exists(src, "price_versions"):
        v = src.query("""SELECT DISTINCT ON (v.ticker, v.price_date) v.ticker, v.price_date, v.close::float8 AS close,
                                v.sys_from AS observed_at, 1 AS priority
                         FROM price_versions v JOIN companies c ON c.ticker = v.ticker
                         WHERE c.in_dashboard
                         ORDER BY v.ticker, v.price_date, v.sys_from, v.version_id""")
        parts.append(v)
    first = pd.concat(parts, ignore_index=True) if parts else None
    official = None
    if _exists(src, "reference_prices"):
        official = src.query("""SELECT r.ticker, r.price_date, r.close::float8 AS close
                                FROM reference_prices r JOIN companies c ON c.ticker = r.ticker
                                WHERE r.source = 'NSE' AND c.in_dashboard""")
    recon = None
    if _exists(src, "reconciliation_results"):
        recon = src.query("""SELECT classification, diff_bp::float8 AS diff_bp FROM v_reconciliation_latest""")
    return Inputs(close, adj, sectors, first, official, B.load_quality_timeline(src), B.load_membership(src, universe),
                  ErrorModel.from_reconciliation(recon) if recon is not None and len(recon) else None, volume,
                  replica_check(src))


def main():
    ap = argparse.ArgumentParser(description="Re-run the research conclusions under six alternative price histories")
    ap.add_argument("--out", type=Path, default=ROOT / "results" / "alt_histories")
    ap.add_argument("--sims", type=int, default=200)
    ap.add_argument("--seed", type=int, default=DEFAULT_SEED)
    ap.add_argument("--bootstrap-draws", type=int, default=DEFAULT_BOOT_DRAWS)
    ap.add_argument("--block", type=int, default=21)
    ap.add_argument("--holdout-years", type=float, default=3.0)
    ap.add_argument("--registry", choices=["auto", "db", "csv", "none"], default="auto")
    ap.add_argument("--allow-holdout-look", action="store_true")
    args = ap.parse_args()
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit("DATABASE_URL is not set")
    if not args.allow_holdout_look:
        raise SystemExit("every window includes dates inside the holdout; pass --allow-holdout-look to log one look")
    from marketintel.datasource import DbSource
    inputs = load_inputs(DbSource(url))
    conn = None
    if args.registry in ("auto", "db"):
        import psycopg
        conn = psycopg.connect(url)
    try:
        registry = R.registry_for(args.registry, args.out, conn)
        res = run(inputs, B.BacktestConfig(), args.out, registry, args.sims, args.seed, args.bootstrap_draws, args.block,
                  args.holdout_years, True)
    finally:
        if conn is not None:
            conn.close()
    print((args.out / "alt_histories.md").read_text())
    return res


if __name__ == "__main__":
    main()
