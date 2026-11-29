"""Run with: uv run --with pytest pytest scripts/infact -q"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from compare_infact_versions import (
    compare_dimension_result,
    compare_runs,
    compare_source_sets,
    load_run,
    normalise_excerpt_method,
    write_outputs,
)


def result(probability: float | None, estimate: int, distribution: dict[str, float] | None = None, flags: list[str] | None = None) -> dict:
    value = {
        "distribution": distribution or {str(trl): 0.0 for trl in range(1, 10)},
        "trl_estimate": estimate,
        "trl_credible_range_80": [estimate, estimate],
        "interval": [0.2, 0.8],
        "num_relevant": 2,
        "effective_weight": 1.5,
        "flags": flags or [],
    }
    if probability is not None:
        value["probability"] = probability
    return value


def judgement(tech_at_least: int = 9, tech_constrains: bool = True, app_strength: str = "weak") -> dict:
    return {
        "technology": {
            "constrains": tech_constrains,
            "at_least": tech_at_least,
            "at_most": 9,
            "strength": "strong",
        },
        "application": {
            "done_for_listed_design": False,
            "constrains": False,
            "at_least": 1,
            "at_most": 9,
            "strength": app_strength,
        },
        "source_type": "technical_report_or_conference",
        "maturity_facts": [],
        "limitations": [],
        "rationale": "rationale",
        "relevant": True,
    }


def source(
    url: str,
    text_chars: int = 50_000,
    excerpt_chars: int = 12_000,
    excerpt_method: str | None = None,
    judge: dict | None = None,
) -> dict:
    entry = {
        "kind": "source",
        "origin": "deep_research",
        "url": url,
        "title": url.rsplit("/", 1)[-1],
        "download_status": "ok",
        "text_chars": text_chars,
        "excerpt_chars": excerpt_chars,
        "relevant": True,
        "redundant": False,
        "weights": {"technology": 1.0, "application": 0.0},
        "judgement": judge if judge is not None else judgement(),
        "notes": [],
    }
    if excerpt_method:
        entry["excerpt_method"] = excerpt_method
    return entry


def detail(label: str, tech_probability: float | None = 0.8, app_probability: float | None = 0.4, sources: list[dict] | None = None) -> dict:
    return {
        "method": "infact-v2",
        "node_label": label,
        "claims": {"technology": "9", "application": "8"},
        "results": {
            "technology": result(tech_probability, 9, {str(trl): 1.0 if trl == 9 else 0.0 for trl in range(1, 10)}),
            "application": result(app_probability, 8, {str(trl): 1.0 if trl == 8 else 0.0 for trl in range(1, 10)}),
        },
        "evidence": sources or [],
    }


def write_detail(run_dir: Path, slug: str, payload: dict) -> None:
    details = run_dir / "node-infact-details"
    details.mkdir(parents=True, exist_ok=True)
    (details / f"{slug}.json").write_text(json.dumps(payload), encoding="utf-8")


def test_normalise_excerpt_method_infers_legacy_methods() -> None:
    assert normalise_excerpt_method({"text_chars": 50_000, "excerpt_chars": 12_000}) == "lexical_excerpt"
    assert normalise_excerpt_method({"text_chars": 5_000, "excerpt_chars": 5_000}) == "full"
    assert normalise_excerpt_method({"text_chars": 0, "excerpt_chars": 0}) == "no_text"
    assert normalise_excerpt_method({"text_chars": 5_000, "excerpt_chars": 5_000, "excerpt_method": "hybrid"}) == "hybrid"


def test_compare_dimension_result_tracks_probability_distribution_and_flags() -> None:
    baseline_distribution = {"8": 0.8, "9": 0.2}
    candidate_distribution = {"8": 0.2, "9": 0.8}
    row = compare_dimension_result(
        "node",
        "Node",
        "technology",
        "9",
        result(0.4, 8, baseline_distribution, ["insufficient_evidence"]),
        result(0.7, 9, candidate_distribution, ["claim_disputed"]),
    )
    assert row["probability_delta"] == pytest.approx(0.3)
    assert row["probability_significance"] == "major"
    assert row["estimate_delta"] == pytest.approx(1.0)
    assert row["mean_trl_delta"] == pytest.approx(0.6)
    assert row["distribution_tvd"] == pytest.approx(0.6)
    assert row["flags_added"] == ["claim_disputed"]
    assert row["flags_removed"] == ["insufficient_evidence"]
    assert row["materially_changed"]


def test_compare_dimension_result_handles_missing_claim_probability() -> None:
    row = compare_dimension_result("node", "Node", "technology", None, result(None, 5), result(None, 5))
    assert row["probability_delta"] is None
    assert row["probability_significance"] == "missing"
    assert not row["materially_changed"]


def test_compare_source_sets_detects_judgement_and_retrieval_changes() -> None:
    url = "https://example.org/report"
    baseline = [source(url, judge=judgement(tech_at_least=9, tech_constrains=True))]
    changed_judgement = judgement(tech_at_least=1, tech_constrains=False)
    candidate = [source(url, excerpt_chars=48_000, excerpt_method="hybrid", judge=changed_judgement)]
    rows = compare_source_sets("node", "Node", baseline, candidate)
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "matched"
    assert row["judgement_changed_dimensions"] == ["technology"]
    assert row["method_transition"] == "lexical_excerpt → hybrid"
    assert row["excerpt_chars_delta"] == pytest.approx(36_000)
    assert row["significance"] == "major"


def test_exact_quote_count_uses_downloaded_text_match_not_deep_research_verification() -> None:
    url = "https://example.org/report"
    entry = source(url)
    entry["notes"] = [{"quote": "quoted text", "verified": "not_found", "quote_found": "exact"}]
    rows = compare_source_sets("node", "Node", [entry], [entry])
    assert rows[0]["baseline_exact_quote_count"] == 1
    assert rows[0]["candidate_exact_quote_count"] == 1
    assert not rows[0]["quote_verification_changed"]


def test_maturity_fact_order_does_not_count_as_evidence_change() -> None:
    url = "https://example.org/report"
    before_judgement = judgement()
    after_judgement = judgement()
    before_judgement["maturity_facts"] = [{"statement": "a"}, {"statement": "b"}]
    after_judgement["maturity_facts"] = [{"statement": "b"}, {"statement": "a"}]
    rows = compare_source_sets(
        "node",
        "Node",
        [source(url, judge=before_judgement)],
        [source(url, judge=after_judgement)],
    )
    assert not rows[0]["maturity_facts_changed"]
    assert not rows[0]["evidence_text_changed"]
    assert not rows[0]["changed"]


def test_compare_source_sets_marks_added_and_removed_sources() -> None:
    baseline = [source("https://example.org/removed")]
    candidate = [source("https://example.org/added")]
    rows = compare_source_sets("node", "Node", baseline, candidate)
    assert {row["status"] for row in rows} == {"added", "removed"}
    assert all(row["include_details"] for row in rows)


def test_compare_runs_and_write_outputs_handle_partial_overlap(tmp_path: Path) -> None:
    baseline_dir = tmp_path / "baseline"
    candidate_dir = tmp_path / "candidate"
    url = "https://example.org/shared"
    write_detail(baseline_dir, "shared-node", detail("Shared node", sources=[source(url)]))
    write_detail(candidate_dir, "shared-node", detail("Shared node", tech_probability=0.9, sources=[source(url, excerpt_method="full")]))
    write_detail(baseline_dir, "baseline-only", detail("Baseline only"))
    baseline = load_run(baseline_dir, "baseline")
    candidate = load_run(candidate_dir, "candidate")
    comparison = compare_runs(baseline, candidate)
    assert comparison["overlap_node_count"] == 1
    assert comparison["baseline_only_nodes"] == ["baseline-only"]
    assert comparison["aggregate"]["probability_comparisons"] == 2
    output_dir = tmp_path / "report"
    paths = write_outputs(comparison, output_dir, "baseline", "candidate")
    assert all(path.exists() for path in paths.values())
    html = paths["html"].read_text(encoding="utf-8")
    assert '<div class="table-wrap">' in html
    assert "&lt;div class=&#34;table-wrap&#34;&gt;" not in html
    json.loads(paths["json"].read_text(encoding="utf-8"))
    header = paths["node_csv"].read_text(encoding="utf-8").splitlines()[0]
    assert "distribution_rows" not in header
