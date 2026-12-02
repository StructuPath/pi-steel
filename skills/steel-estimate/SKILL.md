---
name: steel-estimate
description: "Build a deterministic, review-gated steel estimate package from canonical estimate JSON. Use when a complete takeoff-to-nest-to-cutlist-to-draft-RFQ workflow is needed with validation, lineage, QA, and isolated run artifacts."
---

# Steel Estimate Package

## Boundary

This skill produces estimating and draft purchasing artifacts for human review.
It does not send an RFQ, select a vendor, approve substitutions, award work, or
authorize a purchase. The workbook remains `DRAFT — NOT SENT OR AWARDED`.

## Required inputs

- Canonical estimate-package JSON at schema version `1.0.0`.
- Explicit prepared and RFQ issue dates.
- A runtime company profile accepted by `steel-rfq`.
- Plate stock compatible with every plate part by material, grade, thickness,
  and usable dimensions.
- Optional linear stock (`stock_form: "linear"`): purchasable vendor lengths
  (which replace the default mill lengths for their designation + grade
  group) and on-hand sticks, which require the same hash-bound reviewer
  confirmation as on-hand plate before they can reduce purchasing.

Use `references/estimate-package-example.json` as a synthetic input example.
The company profile resolution and approval rules are documented by
`../steel-rfq/SKILL.md`.

## Workflow and gates

The orchestrator composes the shared estimate validator, deterministic nesting
engine, RFQ compiler, and run publisher. It does not duplicate their
calculations.

1. Normalize and validate the canonical package.
2. Build the typed BOM projection without converting exclusions or allowances
   into vendor quantities.
3. Nest plate parts only within compatible stock groups.
4. Optimize member items (designation plus length, no plate geometry) onto
   configurable mill lengths (`--mill-lengths-ft`, default `40,50,60`) with
   the deterministic cut-list engine; settings: `--cutlist-kerf-in`,
   `--end-trim-in`, `--min-drop-in`.
5. Verify placements and cut plans; retain diagnostic nest and cut-list
   artifacts (`cutlist-result.json`, `rfq-linear.json`, and a verified
   `cutting_list.csv` on ready runs).
6. Compile a draft RFQ — including the linear stock reference table — only
   when validation, placement, and company-profile gates pass.
7. Publish an isolated run manifest and QA report.

Validation failures, unplaced parts, members longer than every configured mill
length, invalid company data, failed nest or cut-list verification, or
required rendering dependencies block workbook generation.
Complete bounding-box nests for irregular geometry may produce a workbook, but
the run and workbook remain explicitly review-required. Reference DXF is never
burn-ready DXF.

## Run

```bash
python3 scripts/build-estimate-package.py \
  --input <estimate-package.json> \
  --out <publication-root> \
  --prepared-date <YYYY-MM-DD> \
  --issued-date <YYYY-MM-DD> \
  --project-location "Example City, ST"
```

Use `--no-render` when only JSON and workbook artifacts are needed. Use
`--no-bake` to defer formula calculation to spreadsheet open. Explicit dates
and unchanged input/configuration yield stable semantic artifacts.

Exit codes:

- `0`: package is ready for human RFQ review.
- `2`: a draft exists, but warnings or reference-only geometry require review.
- `3`: blocked; diagnostics are published and no workbook is produced.
- `4`: a required runtime dependency is missing; no workbook is produced.
- `1`: usage, file, or input parsing error.

See `references/output-contract.md` for artifact and status semantics.

## Review acknowledgements

The acknowledgement helper records a decision already made by a named human.
It never infers a disposition, chooses an actor or timestamp, or changes source
facts. Read the finding in `qa-report.json`, then supply every decision field
explicitly and write a new package:

```bash
python3 scripts/acknowledge-finding.py \
  --input <estimate-package.json> \
  --output <reviewed-estimate-package.json> \
  --finding-id <finding-id> \
  --input-hash <finding-relevant-hash> \
  --actor "<reviewer name>" \
  --timestamp <ISO-8601-date-time> \
  --disposition accepted
```

Allowed dispositions are `accepted`, `rejected`, and `deferred`. An accepted
warning is cleared only while its relevant input hash still matches. Recording
acceptance of a blocker does not waive that blocker. Re-run the estimate
pipeline with the newly written package and inspect the new QA report.

## Revision diff

When a drawing revision lands, diff the two canonical packages instead of
comparing them by eye:

```bash
python3 scripts/diff-revisions.py \
  --base revA/package.json \
  --revised revB/package.json \
  --out published/
```

The run publishes `revision-diff.json` (schema `revision-diff` 1.0.0) and a
`report.txt` listing items added, removed, and changed with the exact fields
that differ, plus a weight rollup computed only from data the packages carry
(members by `quantity x length_ft x unit_weight_plf`, plates by net area x
thickness x density; items without a weight basis are counted, not weighed).
Matching is identity-first — `item_id` is stable across revisions for
explicit source IDs — and revision-scoped legacy identities pair only through
a unique `(intent, mark, designation or geometry shape, grade)` key, always
surfaced as a warning. Packages from different projects block the diff; the tool never
guesses at renumbered parts (they report as added plus removed).

## Dependency recovery

If a command reports exit `4` or names a missing capability, run the package
doctor from the package root:

```bash
python3 scripts/doctor.py --json
```

Install the calculation, workbook, PNG, and DXF dependencies from
`requirements.txt`. Full PDF and LibreOffice-assisted checks also require the
system tools documented by `requirements-render.txt`.
`requirements-tested.txt` records the exact dependency versions exercised by
CI; it is a reproducibility reference, not the general installation range. Run
the doctor again after installation before retrying the estimate.

## Delivery checks

- Read `run-manifest.json` and `qa-report.json`; do not infer readiness from a
  workbook filename.
- Confirm there are no blocker findings or unplaced parts.
- Confirm material, grade, thickness, source IDs, and replacement lineage.
- Surface every warning and approximation to the reviewer.
- Treat all workbook and rendered artifacts according to their manifest
  readiness labels.
