# Alternative price histories

`src/alt_histories.py` re-runs the research conclusions C1 to C4 under six price histories and applies the decision rules automatically.

| history | what it is |
|---|---|
| a_first_print | the earliest value served for each stock-day, kept only when it was observed within 5 days of the trading date |
| b_today | today's stored values (the baseline every other history is compared with) |
| c_nse_close | the NSE official close where `reference_prices` has one, the vendor value elsewhere |
| d_quality_masked | today's values, with each stock-day hidden from the strategy from the moment it was marked suspect or rejected |
| e_dated_membership | today's values, with the universe as it was on each decision date |
| f_simulated | today's values with errors injected at the rate and sizes measured by reconciliation (200 runs by default) |

All histories are put on today's dividend basis (adjusted close divided by close, from the stored daily table), so only price differences show. A change that rescales a stock's whole run of days by a split factor is treated as a basis change, not an error; an isolated change is not.

| conclusion | it changes when |
|---|---|
| C1 | the sign of a strategy's excess CAGR over buy-and-hold differs from the baseline history |
| C2 | the Sharpe ranking of the four strategies differs from the baseline history |
| C3 | the Wilson interval of a dashboard signal's flip rate (trend, anomaly, 52-week breakout, RSI zone) lies wholly above 1% |
| C4 | the mean daily Spearman correlation of sector rankings falls below 0.8 |

C3 recomputes the dashboard's daily signals under each history with the replica of the SQL signal engine in `src/fragility.py`; the flip rate of a signal is the share of baseline stock-days on which its value differs. The replica is validated against the stored signals on every run and the agreement rates are written to `alt_histories.json` under `signal_replica`. Under `d_quality_masked` the replica sees each price as hidden from the moment it was marked, and a stock-day whose own price is hidden at its decision time is left out of the comparison. `e_dated_membership` changes only which stocks are in the universe, not any stock's own signals, so it has no C3 row.

Each history is reported on the full period and, where it has one, on its own window (first true first print, first official close, first quality decision, first membership change). Point-in-time records start in Oct to Nov 2026 and official closes in Dec 2025, so the own windows are short and their intervals wide; the simulated history carries the measured error rates across the whole period.

Every run is registered in the trial registry under source `alt_histories`. The strategies use fixed parameters (no sweep, nothing is selected), but every window includes dates inside the 3-year holdout, so the command refuses to run without `--allow-holdout-look`, and that look is logged.

Bootstrap intervals use 2,000 block-bootstrap draws by default (`--bootstrap-draws`).

```
python src/alt_histories.py --allow-holdout-look --sims 200 --seed 20261207 --out results/alt_histories
```
