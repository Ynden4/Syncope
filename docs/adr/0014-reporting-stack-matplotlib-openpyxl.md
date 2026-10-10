# ADR-0014: Reporting Stack — matplotlib + openpyxl instead of pandas

- **Status:** Accepted (change to the "Base Concept", §2)
- **Date:** 2026-10-10
- **Source:** `docs/базовая концепция.txt` (RU), §2 (data analysis and reporting)

## Context

The concept specifies `pandas` for summary reports (duplicates, bitrate anomalies, library discrepancies). However, pandas is a heavyweight dependency with a large transitive graph, while the actual need is to build a table/chart and export it.

## Decision

- **`matplotlib`** — visualization (distribution and anomaly charts).
- **`openpyxl`** — tabular `.xlsx` reports.
- **`pandas` is not used.** Aggregations, when needed, are done with the standard library or own utilities in `application/reports`.
- This record captures the delta to §2 of the concept; the source document `docs/базовая концепция.txt` is not edited.

## Consequences

**Benefits:**

- A significantly lighter environment and dependency set; faster installs.

**Trade-offs:**

- No ready-made dataframe operations (groupby, merge) — complex summaries must be hand-written.
- If reports grow, the pandas question can be revisited in a separate ADR.
