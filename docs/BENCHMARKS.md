# Query performance benchmarks

_Generated automatically by `src/benchmark.py` on 20 Dec 2026 (PostgreSQL 17.12 on Neon, free tier). Median of 7 runs after a warm-up; every run is wrapped in a rolled-back transaction._

| Test | Before | After | Speed-up |
|---|---|---|---|
| B-tree index: one stock, last 12 months | Forced sequential scan: 21.44 ms | Primary-key index: 0.19 ms | **112.3×** |
| Partial index: anomalies, last 90 days | Forced sequential scan: 42.78 ms | idx_signals_anomaly (partial): 0.37 ms | **116.2×** |
| Materialized view: sector stats, last 12 months | Plain view (aggregates every time): 143.45 ms | Materialized view (precomputed): 0.28 ms | **510.5×** |
| Partitioning: one year, average close per stock | Normal table (scans all years): 27.23 ms | Year-partitioned table (pruned to 1 of 13 partitions): 4.85 ms | **5.6×** |

## Query plans used

**B-tree index: one stock, last 12 months**
- Forced sequential scan: Seq Scan (daily_prices)
- Primary-key index: Bitmap Heap Scan (daily_prices), Bitmap Index Scan (daily_prices_pkey)

**Partial index: anomalies, last 90 days**
- Forced sequential scan: Seq Scan (signals)
- idx_signals_anomaly (partial): Bitmap Heap Scan (signals), Bitmap Index Scan (idx_signals_anomaly)

**Materialized view: sector stats, last 12 months**
- Plain view (aggregates every time): 7 scans: Bitmap Heap Scan (daily_prices), Bitmap Index Scan (idx_daily_prices_date), …
- Materialized view (precomputed): Bitmap Heap Scan (mv_sector_daily), Bitmap Index Scan (ux_mv_sector_daily)

**Partitioning: one year, average close per stock**
- Normal table (scans all years): Seq Scan (daily_prices)
- Year-partitioned table (pruned to 1 of 13 partitions): Seq Scan (daily_prices_part_y2025)

## Signal engine

`refresh_signals()` recomputes 30 days of signals for all stocks in **4798 ms** (window functions over ~400 days of look-back per stock).

## Table sizes

| Table | Rows (approx.) | Size on disk |
|---|---|---|
| `price_observations` | 387,371 | 139 MB |
| `price_versions` | 262,591 | 109 MB |
| `quality_states` | 433,061 | 105 MB |
| `signals` | 215,191 | 79 MB |
| `daily_prices` | 215,191 | 39 MB |
| `fetch_log` | 18,818 | 13 MB |
| `reference_prices` | 46,374 | 11 MB |
| `audit_log` | 13,186 | 10 MB |
| `price_selection` | 34,062 | 9536 kB |
| `reconciliation_results` | 20,089 | 7120 kB |
| `mv_sector_daily` | 14,772 | 2936 kB |
| `alt_feed_prices` | 15,661 | 2896 kB |
| `revision_captures` | 5,755 | 1416 kB |
| `revision_capture_coverage` | 5,022 | 744 kB |
| `pipeline_runs` | 693 | 320 kB |
| `fragility_results` | 1,220 | 280 kB |
| `run_lease_log` | 901 | 224 kB |
| `fundamentals` | 835 | 176 kB |
| `reference_fetch_log` | 586 | 168 kB |
| `model_runs` | 122 | 136 kB |
| `companies` | 82 | 104 kB |
| `backtest_sensitivity` | 230 | 88 kB |
| `sectors` | 22 | 80 kB |
| `instrument_symbols` | 163 | 80 kB |
| `universe_membership` | 82 | 72 kB |
| `fragility_runs` | 10 | 64 kB |
| `run_leases` | 1 | 56 kB |
| `fetch_settings` | 2 | 48 kB |
| `states` | 7 | 40 kB |
| `cities` | 9 | 40 kB |
| `instruments` | 82 | 40 kB |
| `schema_migrations` | 24 | 32 kB |
| `market_holidays` | 16 | 32 kB |
| `rejected_prices` | 0 | 32 kB |
| `ml_calls` | 0 | 32 kB |
| `calendar_coverage` | 1 | 32 kB |
| `predictions` | 0 | 24 kB |
| `trading_suspensions` | 0 | 24 kB |
| `backtest_trials` | 0 | 24 kB |

## How the partitioned table is built

```sql
DROP TABLE IF EXISTS daily_prices_part CASCADE;
CREATE TABLE daily_prices_part
                (LIKE daily_prices INCLUDING DEFAULTS INCLUDING CONSTRAINTS)
                PARTITION BY RANGE (price_date);
CREATE TABLE daily_prices_part_y2015 PARTITION OF daily_prices_part FOR VALUES FROM ('2015-01-01') TO ('2016-01-01');
CREATE TABLE daily_prices_part_y2016 PARTITION OF daily_prices_part FOR VALUES FROM ('2016-01-01') TO ('2017-01-01');
-- ... one partition per year ...
ALTER TABLE daily_prices_part ADD PRIMARY KEY (ticker, price_date);
INSERT INTO daily_prices_part SELECT * FROM daily_prices;
ANALYZE daily_prices_part;
```

## Notes

- At ~73k rows the whole database fits in memory, so absolute times are small; the speed-ups show how each technique scales as data grows (e.g. to all ~2,000 NSE stocks).
- Partitioning lets PostgreSQL skip every year except the one queried (*partition pruning*), without needing an index — so indexes are disabled for both sides of that test. The production table is not partitioned yet: at this size the date index gives similar speed; `daily_prices_part` is a benchmark copy showing how the table would scale.
- The materialized view is refreshed with `REFRESH MATERIALIZED VIEW CONCURRENTLY` after each daily load, so dashboards never wait for aggregation and readers are never blocked.
