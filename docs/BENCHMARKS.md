# Query performance benchmarks

_Generated automatically by `src/benchmark.py` on 22 Nov 2026 (PostgreSQL 17.12 on Neon, free tier). Median of 7 runs after a warm-up; every run is wrapped in a rolled-back transaction._

| Test | Before | After | Speed-up |
|---|---|---|---|
| B-tree index: one stock, last 12 months | Forced sequential scan: 18.87 ms | Primary-key index: 0.15 ms | **126.6×** |
| Partial index: anomalies, last 90 days | Forced sequential scan: 49.13 ms | idx_signals_anomaly (partial): 0.48 ms | **101.9×** |
| Materialized view: sector stats, last 12 months | Plain view (aggregates every time): 168.51 ms | Materialized view (precomputed): 0.27 ms | **635.9×** |
| Partitioning: one year, average close per stock | Normal table (scans all years): 24.19 ms | Year-partitioned table (pruned to 1 of 13 partitions): 6.68 ms | **3.6×** |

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

`refresh_signals()` recomputes 30 days of signals for all stocks in **7055 ms** (window functions over ~400 days of look-back per stock).

## Table sizes

| Table | Rows (approx.) | Size on disk |
|---|---|---|
| `price_versions` | 233,336 | 94 MB |
| `signals` | 213,652 | 77 MB |
| `daily_prices` | 213,652 | 36 MB |
| `price_observations` | 78,937 | 29 MB |
| `quality_states` | 87,660 | 22 MB |
| `reference_prices` | 43,324 | 10 MB |
| `audit_log` | 8,511 | 6544 kB |
| `fetch_log` | 7,560 | 5304 kB |
| `alt_feed_prices` | 13,936 | 2656 kB |
| `mv_sector_daily` | 14,677 | 2576 kB |
| `price_selection` | 4,807 | 1472 kB |
| `revision_captures` | 2,642 | 696 kB |
| `revision_capture_coverage` | 1,944 | 328 kB |
| `pipeline_runs` | 415 | 240 kB |
| `reconciliation_results` | 405 | 232 kB |
| `fragility_results` | 827 | 200 kB |
| `reference_fetch_log` | 548 | 160 kB |
| `model_runs` | 122 | 136 kB |
| `fundamentals` | 511 | 128 kB |
| `run_lease_log` | 341 | 120 kB |
| `companies` | 82 | 104 kB |
| `sectors` | 22 | 80 kB |
| `backtest_sensitivity` | 170 | 80 kB |
| `instrument_symbols` | 163 | 80 kB |
| `universe_membership` | 82 | 72 kB |
| `run_leases` | 1 | 56 kB |
| `fetch_settings` | 2 | 48 kB |
| `instruments` | 82 | 40 kB |
| `states` | 7 | 40 kB |
| `cities` | 9 | 40 kB |
| `schema_migrations` | 24 | 32 kB |
| `fragility_runs` | 7 | 32 kB |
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
