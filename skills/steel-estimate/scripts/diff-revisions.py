#!/usr/bin/env python3
"""
Estimate revision diff
======================
Compare two canonical estimate packages of the same project and publish a
deterministic account of what changed between revisions: items added,
removed, and changed (field by field), with a weight rollup computed only
from data the packages themselves carry. Identity comes from the contract:
`item_id` is stable across revisions for explicit source IDs, so matching
is identity-first; revision-scoped legacy identities pair only through a
conservative unique-key fallback that is always surfaced as a warning.

Usage:
  python3 diff-revisions.py --base revA/package.json --revised revB/package.json --out published/

Exit 0 is ready and 3 is blocked (invalid input or mismatched projects),
per the shared stage contract.
"""

import argparse
import json
import math
import sys
from pathlib import Path

SHARED_ROOT = Path(__file__).resolve().parents[2] / "_shared"
if str(SHARED_ROOT) not in sys.path:
    sys.path.insert(0, str(SHARED_ROOT))
from bootstrap import bootstrap_shared  # noqa: E402

bootstrap_shared(__file__)
from pi_steel import (  # noqa: E402
    RunPublisher,
    StageArgumentParser,
    canonical_json_bytes,
    outcome_exit_code,
    package_version,
    publish_failure_diagnostic,
    sha256_bytes,
)
from pi_steel.geometry_verify import net_area  # noqa: E402
from pi_steel.parsing import normalize_designation  # noqa: E402
from pi_steel.validation import validate_estimate_package  # noqa: E402

REVISION_DIFF_VERSION = "1.0.0"
DIFF_ALGORITHM_VERSION = "identity-first-diff-v1"
STEEL_DENSITY = 0.2836  # lb/in^3, A36 mild steel

# Bookkeeping that never marks an item as changed on its own.
_EXCLUDED_FIELDS = frozenset({"item_id", "source_id", "source_evidence"})
_CLASSIFICATION_ORDER = {"added": 0, "removed": 1, "changed": 2, "unchanged": 3}


def _finite_number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def item_weight_lb(item, density):
    """Net weight the package itself supports, or None without a basis."""
    quantity = item.get("quantity")
    if not _finite_number(quantity) or quantity < 0:
        return None
    length_ft = item.get("length_ft")
    unit_weight = item.get("unit_weight_plf")
    if _finite_number(length_ft) and _finite_number(unit_weight):
        return quantity * length_ft * unit_weight
    geometry = item.get("geometry")
    if isinstance(geometry, dict):
        thickness = geometry.get("thickness")
        if _finite_number(thickness) and thickness > 0:
            area = net_area(geometry)
            if _finite_number(area) and area > 0:
                return quantity * area * thickness * density
    return None


def _projection(item):
    return {
        key: value for key, value in item.items() if key not in _EXCLUDED_FIELDS
    }


def _normalized(value):
    """Unify JSON-equal numerics so 12 and 12.0 never read as a change.

    Integral floats become ints (never the reverse), so integer values keep
    exact equality beyond float precision.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, list):
        return [_normalized(entry) for entry in value]
    if isinstance(value, dict):
        return {key: _normalized(entry) for key, entry in value.items()}
    return value


def _canonical(value):
    return canonical_json_bytes(_normalized(value))


def _is_legacy_matchable(item):
    source_id = item.get("source_id")
    return not isinstance(source_id, str) or source_id.startswith("legacy:")


def _legacy_key(item):
    mark = item.get("mark")
    if not isinstance(mark, str) or not mark.strip():
        return None
    designation = normalize_designation(item.get("designation"))
    if not designation:
        geometry = item.get("geometry")
        designation = (
            geometry.get("shape", "") if isinstance(geometry, dict) else ""
        )
    return (item.get("intent"), mark.strip(), designation, item.get("grade"))


def _field_change(field, base_value, revised_value):
    if field == "geometry":
        return {
            "base_hash": sha256_bytes(_canonical(base_value)),
            "revised_hash": sha256_bytes(_canonical(revised_value)),
            "net_area_base": (
                round(net_area(base_value), 4)
                if isinstance(base_value, dict)
                else None
            ),
            "net_area_revised": (
                round(net_area(revised_value), 4)
                if isinstance(revised_value, dict)
                else None
            ),
        }
    return {"base": base_value, "revised": revised_value}


def _label(item):
    for field in ("mark", "description"):
        value = item.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return item.get("item_id", "?")


def _entry(classification, match_basis, base_item, revised_item, density):
    item = revised_item or base_item
    entry = {
        "classification": classification,
        "label": _label(item),
        "intent": item.get("intent"),
    }
    if match_basis is not None:
        entry["match_basis"] = match_basis
    if base_item is not None:
        entry["item_id_base"] = base_item.get("item_id")
        entry["quantity_base"] = base_item.get("quantity")
        entry["weight_lb_base"] = item_weight_lb(base_item, density)
    if revised_item is not None:
        entry["item_id_revised"] = revised_item.get("item_id")
        entry["quantity_revised"] = revised_item.get("quantity")
        entry["weight_lb_revised"] = item_weight_lb(revised_item, density)
    if classification == "changed":
        base_projection = _projection(base_item)
        revised_projection = _projection(revised_item)
        fields = sorted(
            field
            for field in set(base_projection) | set(revised_projection)
            if _canonical(base_projection.get(field))
            != _canonical(revised_projection.get(field))
        )
        entry["changed_fields"] = fields
        entry["field_changes"] = {
            field: _field_change(
                field, base_projection.get(field), revised_projection.get(field)
            )
            for field in fields
        }
    return entry


def _pair_items(base_items, revised_items):
    """Identity-first matching with the conservative legacy fallback.

    Returns (pairs, added, removed, legacy_pair_count): pairs are
    (base, revised, match_basis) tuples; added/removed are unmatched items.
    """
    base_by_id = {}
    for item in base_items:
        base_by_id.setdefault(item.get("item_id"), item)
    pairs = []
    matched_base = set()
    leftover_revised = []
    for item in revised_items:
        item_id = item.get("item_id")
        if item_id in base_by_id and id(base_by_id[item_id]) not in matched_base:
            pairs.append((base_by_id[item_id], item, "item_id"))
            matched_base.add(id(base_by_id[item_id]))
        else:
            leftover_revised.append(item)
    leftover_base = [
        item for item in base_items if id(item) not in matched_base
    ]

    def unique_keys(items):
        counts = {}
        for item in items:
            key = _legacy_key(item)
            if key is not None:
                counts[key] = counts.get(key, 0) + 1
        return {
            _legacy_key(item): item
            for item in items
            if _legacy_key(item) is not None and counts[_legacy_key(item)] == 1
        }

    legacy_pairs = 0
    base_keys = unique_keys(leftover_base)
    revised_keys = unique_keys(leftover_revised)
    for key, base_item in base_keys.items():
        revised_item = revised_keys.get(key)
        if revised_item is None:
            continue
        if not (
            _is_legacy_matchable(base_item) or _is_legacy_matchable(revised_item)
        ):
            continue
        pairs.append((base_item, revised_item, "mark_designation"))
        legacy_pairs += 1
        leftover_base = [i for i in leftover_base if i is not base_item]
        leftover_revised = [i for i in leftover_revised if i is not revised_item]
    return pairs, leftover_revised, leftover_base, legacy_pairs


def diff_packages(base, revised, density=STEEL_DENSITY):
    """Deterministic diff of two validated canonical packages."""
    pairs, added, removed, legacy_pairs = _pair_items(
        base.get("items", []), revised.get("items", [])
    )
    entries = []
    for base_item, revised_item, basis in pairs:
        changed = _canonical(_projection(base_item)) != _canonical(
            _projection(revised_item)
        )
        entries.append(
            _entry(
                "changed" if changed else "unchanged",
                basis,
                base_item,
                revised_item,
                density,
            )
        )
    entries.extend(
        _entry("added", None, None, item, density) for item in added
    )
    entries.extend(
        _entry("removed", None, item, None, density) for item in removed
    )
    entries.sort(
        key=lambda entry: (
            _CLASSIFICATION_ORDER[entry["classification"]],
            entry["label"],
            entry.get("item_id_base") or "",
            entry.get("item_id_revised") or "",
        )
    )

    def side_summary(items):
        weights = [item_weight_lb(item, density) for item in items]
        weighed = [weight for weight in weights if weight is not None]
        pieces = sum(
            item.get("quantity")
            for item in items
            if _finite_number(item.get("quantity"))
        )
        return {
            "items": len(items),
            "pieces": pieces,
            "weighed_items": len(weighed),
            "unweighed_items": len(items) - len(weighed),
            "weight_lb": round(sum(weighed), 1),
        }

    base_side = side_summary(base.get("items", []))
    revised_side = side_summary(revised.get("items", []))
    counts = {"added": 0, "removed": 0, "changed": 0, "unchanged": 0}
    for entry in entries:
        counts[entry["classification"]] += 1
    summary = {
        **counts,
        "legacy_matches": legacy_pairs,
        "base": base_side,
        "revised": revised_side,
        "weight_delta_lb": round(
            revised_side["weight_lb"] - base_side["weight_lb"], 1
        ),
        "weight_basis": (
            "derivable_items_only"
            if base_side["unweighed_items"] or revised_side["unweighed_items"]
            else "all_items"
        ),
    }
    return {"summary": summary, "items": entries}


def _identifier(value):
    """Identifiers publish as strings or null, even from invalid packages."""
    return value if isinstance(value, str) else None


def _revision_block(package, validation):
    project = package.get("project") if isinstance(package, dict) else None
    if not isinstance(project, dict):
        project = {}
    revision = project.get("revision")
    if not isinstance(revision, dict):
        revision = {}
    return {
        "project_id": _identifier(project.get("project_id")),
        "revision_id": _identifier(revision.get("revision_id")),
        "estimate_input_hash": validation.input_hash,
    }


def render_report(result):
    base = result["base"]
    revised = result["revised"]
    summary = result["summary"]
    lines = [
        "=" * 64,
        "  REVISION DIFF — " + str(base.get("project_id")),
        f"  Base    {base.get('revision_id')}  ({base['estimate_input_hash'][:12]}…)",
        f"  Revised {revised.get('revision_id')}  ({revised['estimate_input_hash'][:12]}…)",
        "=" * 64,
        f"  Added {summary['added']}  Removed {summary['removed']}  "
        f"Changed {summary['changed']}  Unchanged {summary['unchanged']}",
        f"  Pieces {summary['base']['pieces']} -> {summary['revised']['pieces']}",
        f"  Weight {summary['base']['weight_lb']} lb -> "
        f"{summary['revised']['weight_lb']} lb  "
        f"(delta {summary['weight_delta_lb']:+} lb, {summary['weight_basis']})",
    ]
    if summary["base"]["unweighed_items"] or summary["revised"]["unweighed_items"]:
        lines.append(
            "  Items without a weight basis: "
            f"{summary['base']['unweighed_items']} base / "
            f"{summary['revised']['unweighed_items']} revised (counted, not weighed)"
        )
    if summary["legacy_matches"]:
        lines.append(
            f"  {summary['legacy_matches']} item(s) matched by mark/designation "
            "fallback — verify them."
        )
    lines.append("")
    for entry in result["items"]:
        if entry["classification"] == "unchanged":
            continue
        lines.append(
            f"  [{entry['classification'].upper():<7}] {entry['label']}"
            + (
                f"  fields: {', '.join(entry['changed_fields'])}"
                if entry["classification"] == "changed"
                else ""
            )
        )
    lines.append("=" * 64)
    return "\n".join(lines)


def run_diff(base_package, revised_package, density=STEEL_DENSITY):
    """Validate both sides, gate, and build the full result document."""
    if not _finite_number(density) or density <= 0:
        raise ValueError("density_lb_in3 must be a finite, positive number")
    base_validation = validate_estimate_package(base_package)
    revised_validation = validate_estimate_package(revised_package)
    findings = []
    for side, validation in (
        ("base", base_validation),
        ("revised", revised_validation),
    ):
        findings.extend(
            {**finding, "path": f"$.{side}{finding.get('path', '$').lstrip('$')}"}
            for finding in validation.blockers
        )
    base_block = _revision_block(base_package, base_validation)
    revised_block = _revision_block(revised_package, revised_validation)
    if not findings and base_block["project_id"] != revised_block["project_id"]:
        findings.append(
            {
                "code": "project_mismatch",
                "severity": "blocker",
                "path": "$.revised.project.project_id",
                "message": (
                    "Both packages must describe the same project_id; a diff "
                    "across projects is not a revision diff."
                ),
            }
        )
    warnings = []
    if (
        not findings
        and base_block["revision_id"] == revised_block["revision_id"]
    ):
        warnings.append(
            {
                "code": "identical_revision_ids",
                "severity": "warning",
                "path": "$.revised.project.revision.revision_id",
                "message": "Both packages carry the same revision_id.",
            }
        )
    result = {
        "schema_version": REVISION_DIFF_VERSION,
        "algorithm_version": DIFF_ALGORITHM_VERSION,
        "density_lb_in3": density,
        "base": base_block,
        "revised": revised_block,
        "outcome": "blocked" if findings else "ready",
        "findings": findings,
        "warnings": warnings,
    }
    if findings:
        result["summary"] = None
        result["items"] = []
        return result
    diff = diff_packages(base_package, revised_package, density)
    if diff["summary"]["legacy_matches"]:
        warnings.append(
            {
                "code": "legacy_identity_matches",
                "severity": "warning",
                "path": "$.items",
                "message": (
                    f"{diff['summary']['legacy_matches']} item pair(s) matched "
                    "by the mark/designation fallback rather than stable "
                    "item identity; verify them before relying on the diff."
                ),
            }
        )
    result.update(diff)
    return result


def publish_diff_run(base_package, revised_package, args):
    density = args.density_lb_in3
    result = run_diff(base_package, revised_package, density)
    outcome = result["outcome"]
    package_status = "validated" if outcome == "ready" else "draft"
    qa_findings = list(result["findings"]) + list(result["warnings"])
    qa_report = {
        "schema_version": "1.0.0",
        "stage": "steel-revision-diff",
        "run_outcome": outcome,
        "package_status": package_status,
        "findings": qa_findings,
    }
    configuration = {
        "algorithm_version": DIFF_ALGORITHM_VERSION,
        "density_lb_in3": density,
    }
    input_hash = sha256_bytes(
        canonical_json_bytes(
            {
                "base": result["base"]["estimate_input_hash"],
                "revised": result["revised"]["estimate_input_hash"],
            }
        )
    )
    report = render_report(result) if outcome == "ready" else None
    with RunPublisher(
        args.out,
        stage="steel-revision-diff",
        run_outcome=outcome,
        package_status=package_status,
        input_hash=input_hash,
        configuration_hash=sha256_bytes(canonical_json_bytes(configuration)),
        schema_versions={
            "run_manifest": "1.0.0",
            "revision_diff": REVISION_DIFF_VERSION,
        },
        tool_versions={
            "pi_steel": package_version(__file__),
            "diff_algorithm": DIFF_ALGORITHM_VERSION,
        },
        explicit_dates={},
        warnings=[finding["message"] for finding in qa_findings],
        run_id=args.run_id,
    ) as publisher:
        publisher.write_qa_report(qa_report)
        publisher.write_json("revision-diff.json", result, readiness="diagnostic")
        if report is not None:
            publisher.write_bytes(
                "report.txt",
                report.encode("utf-8"),
                readiness="diagnostic",
                media_type="text/plain",
            )
        final_path = publisher.publish()
    return result, qa_report, report, final_path


def main(argv=None):
    parser = StageArgumentParser(
        description="Diff two canonical estimate packages across revisions"
    )
    parser.configure_failure_diagnostics(
        stage="steel-revision-diff",
        entry_file=__file__,
        input_option="--base",
    )
    parser.add_argument("--base", required=True, help="Base revision package JSON")
    parser.add_argument(
        "--revised", required=True, help="Revised revision package JSON"
    )
    parser.add_argument(
        "--out",
        default="outputs",
        help="Publication root; each invocation writes an isolated runs/<run-id>/",
    )
    parser.add_argument("--density-lb-in3", type=float, default=STEEL_DENSITY)
    parser.add_argument("--run-id", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    try:
        base_package = json.loads(Path(args.base).read_text(encoding="utf-8"))
        revised_package = json.loads(
            Path(args.revised).read_text(encoding="utf-8")
        )
        result, qa_report, report, final_path = publish_diff_run(
            base_package, revised_package, args
        )
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        diagnostic_path = publish_failure_diagnostic(
            args.out,
            stage="steel-revision-diff",
            input_path=args.base,
            error=exc,
            tool_version=package_version(__file__),
            run_id=args.run_id,
        )
        suffix = (
            f"; diagnostic published: {diagnostic_path}"
            if diagnostic_path is not None
            else "; diagnostic publication unavailable"
        )
        print(f"Revision diff failed: {exc}{suffix}", file=sys.stderr)
        return 1
    if report is not None:
        print(report)
    else:
        for finding in qa_report["findings"]:
            print(f"BLOCKED: {finding['message']}", file=sys.stderr)
    print(f"\nPublished {qa_report['run_outcome']} run: {final_path}")
    return outcome_exit_code(qa_report["run_outcome"])


if __name__ == "__main__":
    raise SystemExit(main())
