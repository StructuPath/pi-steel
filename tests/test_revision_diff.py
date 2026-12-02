"""Revision diff: identity-first matching, field deltas, weight rollups,
validation gating, and the published CLI contract (v0.7 plan U1/U2)."""

import copy
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import jsonschema
import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "skills" / "_shared"))

SCRIPT = REPO / "skills" / "steel-estimate" / "scripts" / "diff-revisions.py"
EXAMPLE = (
    REPO
    / "skills"
    / "steel-estimate"
    / "references"
    / "estimate-package-example.json"
)
SCHEMA = json.loads(
    (REPO / "skills" / "_shared" / "schemas" / "revision-diff.schema.json")
    .read_text(encoding="utf-8")
)


def _load():
    spec = importlib.util.spec_from_file_location("diff_revisions", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


diff_revisions = _load()


def base_package():
    return json.loads(EXAMPLE.read_text(encoding="utf-8"))


def revised_package():
    revised = base_package()
    revised["project"]["revision"] = {
        "revision_id": "SYNTHETIC-REV-B",
        "source_document": "SYNTHETIC-SOURCE-002",
    }
    return revised


def _item(package, mark):
    for item in package["items"]:
        if item.get("mark") == mark:
            return item
    raise AssertionError(f"mark {mark} not in package")


def test_unchanged_revision_diffs_clean():
    result = diff_revisions.run_diff(base_package(), revised_package())
    assert result["outcome"] == "ready"
    summary = result["summary"]
    assert summary["added"] == summary["removed"] == summary["changed"] == 0
    assert summary["unchanged"] == len(base_package()["items"])
    assert summary["weight_delta_lb"] == 0.0
    jsonschema.validate(json.loads(json.dumps(result)), SCHEMA)


def test_added_removed_and_changed_items_classify_with_field_deltas():
    revised = revised_package()
    _item(revised, "B1")["length_ft"] = 14
    revised["items"] = [
        item
        for item in revised["items"]
        if item.get("source_id") != "SYNTHETIC-SRC-S1"
    ]
    donor = _item(revised, "B1")
    revised["items"].append(
        {
            "intent": "fabricated_part",
            "source_id": "SYNTHETIC-SRC-B9",
            "item_id": "item:synthetic-example-b9",
            "quantity": 3,
            "mark": "B9",
            "description": "New beam",
            "grade": "A992",
            "designation": "W16X31",
            "length_ft": 20,
            "unit_weight_plf": 31,
            "source_evidence": copy.deepcopy(donor["source_evidence"]),
        }
    )
    result = diff_revisions.run_diff(base_package(), revised)
    summary = result["summary"]
    assert (summary["added"], summary["removed"], summary["changed"]) == (1, 1, 1)
    changed = [
        entry for entry in result["items"] if entry["classification"] == "changed"
    ]
    assert changed[0]["label"] == "B1"
    assert changed[0]["match_basis"] == "item_id"
    assert changed[0]["changed_fields"] == ["length_ft"]
    assert changed[0]["field_changes"]["length_ft"] == {"base": 12, "revised": 14}
    # Members weigh quantity x length x plf; the delta is exact.
    assert changed[0]["weight_lb_base"] == 2 * 12 * 26
    assert changed[0]["weight_lb_revised"] == 2 * 14 * 26
    jsonschema.validate(json.loads(json.dumps(result)), SCHEMA)


def test_bookkeeping_fields_never_mark_an_item_changed():
    revised = revised_package()
    for item in revised["items"]:
        item["source_evidence"] = [
            {"source": "SYNTHETIC-RESTATED", "locator": "sheet 9"}
        ]
    result = diff_revisions.run_diff(base_package(), revised)
    assert result["summary"]["changed"] == 0
    assert result["summary"]["unchanged"] == len(revised["items"])


def test_geometry_change_reports_hashes_and_area_delta():
    revised = revised_package()
    _item(revised, "P1")["geometry"]["width"] = 11
    result = diff_revisions.run_diff(base_package(), revised)
    changed = [
        entry for entry in result["items"] if entry["classification"] == "changed"
    ]
    assert changed[0]["changed_fields"] == ["geometry"]
    change = changed[0]["field_changes"]["geometry"]
    assert change["base_hash"] != change["revised_hash"]
    assert change["net_area_revised"] > change["net_area_base"]


def test_legacy_items_match_only_through_unique_mark_keys():
    base = base_package()
    revised = revised_package()
    for package, revision in ((base, "A"), (revised, "B")):
        beam = _item(package, "B1")
        beam["source_id"] = f"legacy:REV-{revision}:{'0' * 20}"
        beam["item_id"] = f"item:legacy-{revision.lower()}-b1"
    _item(revised, "B1")["length_ft"] = 14

    result = diff_revisions.run_diff(base, revised)
    changed = [
        entry for entry in result["items"] if entry["classification"] == "changed"
    ]
    assert len(changed) == 1
    assert changed[0]["match_basis"] == "mark_designation"
    assert result["summary"]["legacy_matches"] == 1
    assert any(
        warning["code"] == "legacy_identity_matches"
        for warning in result["warnings"]
    )


def test_ambiguous_legacy_keys_refuse_to_match():
    base = base_package()
    revised = revised_package()
    for package, revision in ((base, "A"), (revised, "B")):
        beam = _item(package, "B1")
        beam["source_id"] = f"legacy:REV-{revision}:{'0' * 20}"
        beam["item_id"] = f"item:legacy-{revision.lower()}-b1"
        twin = copy.deepcopy(beam)
        twin["item_id"] = f"item:legacy-{revision.lower()}-b1-twin"
        twin["source_id"] = f"legacy:REV-{revision}:{'1' * 20}"
        package["items"].append(twin)

    result = diff_revisions.run_diff(base, revised)
    # The duplicated mark is ambiguous on both sides: nothing pairs, so the
    # beams report as added and removed rather than guessed.
    assert result["summary"]["legacy_matches"] == 0
    assert result["summary"]["added"] == 2
    assert result["summary"]["removed"] == 2


def test_explicit_source_ids_never_pair_by_mark():
    base = base_package()
    revised = revised_package()
    beam = _item(revised, "B1")
    beam["source_id"] = "SYNTHETIC-SRC-B1-RENUMBERED"
    beam["item_id"] = "item:synthetic-example-b1-new"
    result = diff_revisions.run_diff(base, revised)
    assert result["summary"]["legacy_matches"] == 0
    assert result["summary"]["added"] == 1
    assert result["summary"]["removed"] == 1


def test_project_mismatch_blocks():
    revised = revised_package()
    revised["project"]["project_id"] = "SYNTHETIC-OTHER-PROJECT"
    result = diff_revisions.run_diff(base_package(), revised)
    assert result["outcome"] == "blocked"
    assert [finding["code"] for finding in result["findings"]] == [
        "project_mismatch"
    ]
    assert result["summary"] is None
    jsonschema.validate(json.loads(json.dumps(result)), SCHEMA)


def test_invalid_package_blocks_with_side_scoped_paths():
    revised = revised_package()
    revised["schema_version"] = "0.0.1"
    result = diff_revisions.run_diff(base_package(), revised)
    assert result["outcome"] == "blocked"
    assert result["findings"][0]["path"].startswith("$.revised")


def test_identical_revision_ids_warn_but_diff():
    revised = base_package()
    result = diff_revisions.run_diff(base_package(), revised)
    assert result["outcome"] == "ready"
    assert any(
        warning["code"] == "identical_revision_ids"
        for warning in result["warnings"]
    )


def test_diff_is_deterministic():
    revised = revised_package()
    _item(revised, "B1")["quantity"] = 5
    first = diff_revisions.run_diff(base_package(), revised)
    second = diff_revisions.run_diff(base_package(), revised)
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def test_cli_publishes_ready_run_with_artifacts(tmp_path):
    base_path = tmp_path / "base.json"
    revised_path = tmp_path / "revised.json"
    base_path.write_text(json.dumps(base_package()), encoding="utf-8")
    revised = revised_package()
    _item(revised, "B1")["length_ft"] = 14
    revised_path.write_text(json.dumps(revised), encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable,
            SCRIPT,
            "--base",
            base_path,
            "--revised",
            revised_path,
            "--out",
            tmp_path / "published",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "REVISION DIFF" in result.stdout
    pointer = json.loads(
        (tmp_path / "published" / "latest-run.json").read_text(encoding="utf-8")
    )
    run_dir = tmp_path / "published" / "runs" / pointer["run_id"]
    document = json.loads(
        (run_dir / "revision-diff.json").read_text(encoding="utf-8")
    )
    jsonschema.validate(document, SCHEMA)
    assert document["summary"]["changed"] == 1
    assert (run_dir / "report.txt").exists()
    manifest = json.loads(
        (run_dir / "run-manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["stage"] == "steel-revision-diff"
    assert manifest["run_outcome"] == "ready"
    assert manifest["package_status"] == "validated"


def test_cli_blocked_run_exits_three(tmp_path):
    base_path = tmp_path / "base.json"
    revised_path = tmp_path / "revised.json"
    base_path.write_text(json.dumps(base_package()), encoding="utf-8")
    revised = revised_package()
    revised["project"]["project_id"] = "SYNTHETIC-OTHER-PROJECT"
    revised_path.write_text(json.dumps(revised), encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable,
            SCRIPT,
            "--base",
            base_path,
            "--revised",
            revised_path,
            "--out",
            tmp_path / "published",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 3
    assert "BLOCKED" in result.stderr
    pointer = json.loads(
        (tmp_path / "published" / "latest-run.json").read_text(encoding="utf-8")
    )
    run_dir = tmp_path / "published" / "runs" / pointer["run_id"]
    assert not (run_dir / "report.txt").exists()
    document = json.loads(
        (run_dir / "revision-diff.json").read_text(encoding="utf-8")
    )
    assert document["outcome"] == "blocked"


def test_unweighable_items_are_counted_not_weighed():
    base = base_package()
    result = diff_revisions.run_diff(base, revised_package())
    summary = result["summary"]
    # The purchased-stock item carries no weight basis in the example.
    assert summary["base"]["unweighed_items"] == 1
    assert summary["weight_basis"] == "derivable_items_only"


def test_blocked_artifact_with_validator_findings_is_schema_valid():
    revised = revised_package()
    revised["schema_version"] = "0.0.1"
    result = diff_revisions.run_diff(base_package(), revised)
    assert result["outcome"] == "blocked"
    # Validator blockers carry finding_id; the artifact schema must admit it.
    assert "finding_id" in result["findings"][0]
    jsonschema.validate(json.loads(json.dumps(result)), SCHEMA)


def test_null_project_blocks_instead_of_crashing():
    revised = revised_package()
    revised["project"] = None
    result = diff_revisions.run_diff(base_package(), revised)
    assert result["outcome"] == "blocked"
    assert result["revised"]["project_id"] is None
    assert result["revised"]["revision_id"] is None
    jsonschema.validate(json.loads(json.dumps(result)), SCHEMA)


def test_equal_numerics_with_different_json_spelling_are_unchanged():
    revised = revised_package()
    _item(revised, "B1")["length_ft"] = 12.0  # base spells it 12
    result = diff_revisions.run_diff(base_package(), revised)
    assert result["summary"]["changed"] == 0
    # Real numeric changes still register.
    _item(revised, "B1")["length_ft"] = 14
    result = diff_revisions.run_diff(base_package(), revised)
    assert result["summary"]["changed"] == 1


def test_invalid_density_is_refused():
    for density in (-1, 0, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="density"):
            diff_revisions.run_diff(
                base_package(), revised_package(), density=density
            )


def test_cli_invalid_density_exits_one(tmp_path):
    base_path = tmp_path / "base.json"
    base_path.write_text(json.dumps(base_package()), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            SCRIPT,
            "--base",
            base_path,
            "--revised",
            base_path,
            "--out",
            tmp_path / "published",
            "--density-lb-in3",
            "-1",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "density" in result.stderr


def test_non_string_identifiers_publish_as_null():
    revised = revised_package()
    revised["project"]["project_id"] = 123
    result = diff_revisions.run_diff(base_package(), revised)
    assert result["outcome"] == "blocked"
    assert result["revised"]["project_id"] is None
    jsonschema.validate(json.loads(json.dumps(result)), SCHEMA)


def test_large_integer_quantities_keep_exact_precision():
    # 2**53 and 2**53 + 1 collapse to the same float; integer identity must
    # survive normalization so a real change still registers.
    base = base_package()
    revised = revised_package()
    _item(base, "B1")["quantity"] = 9007199254740992
    _item(revised, "B1")["quantity"] = 9007199254740993
    result = diff_revisions.run_diff(base, revised)
    assert result["summary"]["changed"] == 1
    changed = [
        entry for entry in result["items"] if entry["classification"] == "changed"
    ]
    assert changed[0]["changed_fields"] == ["quantity"]
