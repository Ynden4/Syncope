# ADR-0009: Configurable Match Pipeline

- **Status:** Accepted — amended by [ADR-0020](0020-domain-safety-and-identity.md) (rule ids and score bounds)
- **Date:** 2026-10-10
- **Source:** `docs/базовая концепция.txt` (RU), §5.1

## Context

Identifying "the same track" on PC and phone does not reduce to a single algorithm: tags may diverge, filenames change, and a full hash is expensive. A hardcoded criterion inevitably produces false positives and misses.

## Decision

- Identification is a **pipeline of rules** (`application/matching` + `domain/matching`) defined by the user in config: order, weight, priority and `enabled: true/false` per rule.
- Base rules (`application/matching/builtin_rules`):
  1. **Match by Tags** — strict or fuzzy `Artist + Title` match with a Duration tolerance of ±2 seconds;
  2. **Match by Filename** — filename equality;
  3. **Match by Fast Hash** — hash of the first $N$ KB from the cache (ADR-0008);
  4. **Match by Full Hash** — the exact hash of the whole file.
- The rule list is **open**: any rule can be disabled, reordered, or extended with new heuristics (including from plugins, ADR-0012).
- The pipeline output is a set of match candidates with scores; contradictions between rules are resolved by the `application/sync/resolvers` layer.

## Consequences

**Benefits:**

- Matching policy changes without code changes (hyper-configurability).
- Cheap rules filter out most pairs before expensive ones run.

**Trade-offs:**

- Weights and ordering need calibration on a real library.
- Fuzzy rules (tags) produce false positives — a sensible escalation to hashes is required.
