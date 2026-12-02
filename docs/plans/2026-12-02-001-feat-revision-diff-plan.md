---
title: "feat: Deterministic Revision Diff for Estimate Packages"
type: feat
date: 2026-12-02
---

# feat: Deterministic Revision Diff for Estimate Packages

## Summary

Drawings get revised, and the first question an estimator answers is "what
changed since the last revision, and what does it do to the weight?" Today
the toolchain answers it by hand: two estimate packages are compared by eye
even though the contract already keeps item identity stable across
revisions (`item_id_for` deliberately hashes project and source identity,
not the revision). This plan adds a `steel-estimate` companion stage that
diffs two canonical estimate packages of the same project deterministically
and publishes the result as a versioned artifact: items added, removed, and
changed (field by field), with a weight rollup over the items whose weight
the packages themselves make derivable. The diff invents nothing: where the
contract carries no weight basis, the item is counted, not weighed.

## Requirements

- R1. Inputs are two canonical estimate packages validated by the same
  shared validator the pipeline uses; a blocker in either package blocks
  the diff (outcome `blocked`, diagnostics published). Different
  `project_id`s are a blocker; identical `revision_id`s only a warning.
- R2. Matching is identity-first: items pair by `item_id`, which the
  contract keeps stable across revisions for explicit source IDs. Items
  with revision-scoped legacy identities (`source_id` starting `legacy:`)
  pair only by a conservative secondary key — `(intent, mark, normalized
  designation or geometry shape, grade)` — and only when that key is unique
  on both sides; every such pair is labeled `match_basis:
  "mark_designation"` and surfaced as a warning. Anything else is added or
  removed, never guessed.
- R3. A changed item reports the exact fields that differ on a normalized
  projection (bookkeeping such as `source_evidence` excluded), with
  before/after values for scalar fields and content-hash comparison plus
  area delta for geometry.
- R4. Weight deltas are computed only from data the packages carry:
  members as `quantity x length_ft x unit_weight_plf`, plates as
  `quantity x net_area(geometry) x thickness x density`. Items without a
  weight basis are rolled up by count and flagged; the summary states how
  much of each package the weighed subset covers.
- R5. Determinism and lineage: identical inputs produce identical output;
  the artifact records both packages' `estimate_input_hash`es, project and
  revision IDs, and is schema-versioned (`revision-diff` 1.0.0).
- R6. Publication follows the house contract: `RunPublisher` stage with
  `revision-diff.json` and `report.txt` at `diagnostic` readiness, outcome
  `ready` / package status `validated` on success, exit codes per the
  shared contract.

## Design

New script `skills/steel-estimate/scripts/diff-revisions.py`
(`--base`, `--revised`, `--out`, `--run-id`):

1. Load and validate both packages with the shared validation entry; merge
   blockers into QA findings and stop at `blocked` when present.
2. Index items by `item_id` per side; pair, then run the legacy secondary
   pass of R2 on the leftovers.
3. For each pair, diff the normalized projections; classify `unchanged` or
   `changed` with `changed_fields`. Unpaired items classify `added` /
   `removed` with their own weight contribution where derivable.
4. Roll up: counts per classification, piece-count delta, derivable weight
   per side and delta, non-derivable item counts.
5. Publish `revision-diff.json` (new `skills/_shared/schemas/
   revision-diff.schema.json`) and a human `report.txt` ordered by
   classification then mark, via `RunPublisher` with the usual hashes.

## Units of Work

- U1. Comparator module logic + schema + exhaustive unit tests (identity
  matching, legacy pairing and its ambiguity refusals, field diffs, weight
  rollups, determinism).
- U2. CLI stage with validation gating, publication, exit codes; CLI
  contract tests mirroring the other stages' test style.
- U3. SKILL.md section, CHANGELOG, version 0.7.0.

## Non-Goals

- Diffing nest/cut-list/RFQ results (they derive from the packages; diff
  the source of truth).
- Fuzzy matching beyond R2's unique-key rule, renumber detection, or any
  "probably the same part" heuristics.
- Cost deltas (pricing stays out of invented data), and any change to the
  canonical package schema.
