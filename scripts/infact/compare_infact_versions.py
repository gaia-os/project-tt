"""Compare two InFact v2 output directories and render an HTML/CSV/JSON report.

The baseline is normally the original outputs/infact-v2 run and the candidate the
current outputs/infact-v2-1 run. The comparison is deliberately evidence-centric:
it compares final claim probabilities and TRL distributions, retrieval/excerpt
behaviour, per-source judgements, added/removed follow-up sources, quote
verification, and follow-up query coverage.

Usage:
    uv run python -u scripts/infact/compare_infact_versions.py
    uv run python -u scripts/infact/compare_infact_versions.py \
        --baseline-dir outputs/infact-v2 --candidate-dir outputs/infact-v2-1
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean, median
from typing import Any

from jinja2 import Environment
from markupsafe import Markup

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_BASELINE_DIR = REPO_ROOT / "outputs" / "infact-v2"
DEFAULT_CANDIDATE_DIR = REPO_ROOT / "outputs" / "infact-v2-1"
DIMENSIONS = ("technology", "application")
EPSILON = 1e-12

SIGNIFICANCE_RANK = {"missing": -1, "minimal": 0, "minor": 1, "moderate": 2, "major": 3}


@dataclass
class RunData:
    path: Path
    label: str
    details: dict[str, dict[str, Any]]
    csv_rows: dict[str, dict[str, str]]
    warnings: list[str]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--baseline-dir", type=Path, default=DEFAULT_BASELINE_DIR)
    parser.add_argument("--candidate-dir", type=Path, default=DEFAULT_CANDIDATE_DIR)
    parser.add_argument("--baseline-label", default=None, help="Display label for the baseline run (default: directory name)")
    parser.add_argument("--candidate-label", default=None, help="Display label for the candidate run (default: directory name)")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Report output directory (default: <candidate-dir>/comparison-vs-<baseline-dir-name>)",
    )
    return parser.parse_args()


def as_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def as_int(value: Any) -> int | None:
    number = as_float(value)
    return int(number) if number is not None else None


def numeric_delta(candidate: Any, baseline: Any) -> float | None:
    c, b = as_float(candidate), as_float(baseline)
    if c is None or b is None:
        return None
    return c - b


def stats(values: list[float | None]) -> dict[str, float | None]:
    present = [v for v in values if v is not None]
    if not present:
        return {"count": 0, "mean": None, "median": None, "min": None, "max": None}
    return {
        "count": len(present),
        "mean": mean(present),
        "median": median(present),
        "min": min(present),
        "max": max(present),
    }


def probability_significance(delta: float | None) -> str:
    if delta is None:
        return "missing"
    size = abs(delta)
    if size >= 0.20:
        return "major"
    if size >= 0.05:
        return "moderate"
    if size >= 0.01:
        return "minor"
    return "minimal"


def range_text(value: Any) -> str:
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return f"{value[0]}-{value[1]}"
    return "—"


def mean_trl(distribution: Any) -> float | None:
    if not isinstance(distribution, dict) or not distribution:
        return None
    total = sum(as_float(v) or 0.0 for v in distribution.values())
    if total <= EPSILON:
        return None
    weighted = sum(int(trl) * (as_float(probability) or 0.0) for trl, probability in distribution.items())
    return weighted / total


def total_variation_distance(baseline_distribution: Any, candidate_distribution: Any) -> float | None:
    if not isinstance(baseline_distribution, dict) or not isinstance(candidate_distribution, dict):
        return None
    keys = set(baseline_distribution) | set(candidate_distribution)
    if not keys:
        return None
    return 0.5 * sum(
        abs((as_float(candidate_distribution.get(key)) or 0.0) - (as_float(baseline_distribution.get(key)) or 0.0))
        for key in keys
    )


def compare_distributions(baseline_distribution: Any, candidate_distribution: Any) -> list[dict[str, Any]]:
    rows = []
    for trl in range(1, 10):
        key = str(trl)
        baseline = as_float((baseline_distribution or {}).get(key)) if isinstance(baseline_distribution, dict) else None
        candidate = as_float((candidate_distribution or {}).get(key)) if isinstance(candidate_distribution, dict) else None
        rows.append(
            {
                "trl": trl,
                "baseline": baseline,
                "candidate": candidate,
                "delta": numeric_delta(candidate, baseline),
            }
        )
    return rows


def flags(result: dict[str, Any]) -> list[str]:
    value = result.get("flags")
    return sorted(str(item) for item in value) if isinstance(value, list) else []


def compare_dimension_result(
    node_slug: str,
    node_label: str,
    dimension: str,
    claim: Any,
    baseline: dict[str, Any],
    candidate: dict[str, Any],
) -> dict[str, Any]:
    baseline_probability = as_float(baseline.get("probability"))
    candidate_probability = as_float(candidate.get("probability"))
    probability_delta = numeric_delta(candidate_probability, baseline_probability)
    baseline_estimate = as_int(baseline.get("trl_estimate"))
    candidate_estimate = as_int(candidate.get("trl_estimate"))
    baseline_range = baseline.get("trl_credible_range_80")
    candidate_range = candidate.get("trl_credible_range_80")
    baseline_interval = baseline.get("interval") if isinstance(baseline.get("interval"), list) else None
    candidate_interval = candidate.get("interval") if isinstance(candidate.get("interval"), list) else None
    baseline_interval_width = None
    candidate_interval_width = None
    if baseline_interval and len(baseline_interval) == 2:
        baseline_interval_width = numeric_delta(baseline_interval[1], baseline_interval[0])
    if candidate_interval and len(candidate_interval) == 2:
        candidate_interval_width = numeric_delta(candidate_interval[1], candidate_interval[0])
    baseline_distribution = baseline.get("distribution")
    candidate_distribution = candidate.get("distribution")
    baseline_mean_trl = mean_trl(baseline_distribution)
    candidate_mean_trl = mean_trl(candidate_distribution)
    baseline_flags = flags(baseline)
    candidate_flags = flags(candidate)
    flags_added = sorted(set(candidate_flags) - set(baseline_flags))
    flags_removed = sorted(set(baseline_flags) - set(candidate_flags))
    estimate_changed = baseline_estimate != candidate_estimate
    credible_range_changed = baseline_range != candidate_range
    flags_changed = bool(flags_added or flags_removed)
    significance = probability_significance(probability_delta)
    materially_changed = (
        estimate_changed
        or credible_range_changed
        or flags_changed
        or SIGNIFICANCE_RANK[significance] >= SIGNIFICANCE_RANK["moderate"]
    )
    return {
        "node_slug": node_slug,
        "node_label": node_label,
        "dimension": dimension,
        "claim": str(claim) if claim is not None else "—",
        "baseline_probability": baseline_probability,
        "candidate_probability": candidate_probability,
        "probability_delta": probability_delta,
        "probability_significance": significance,
        "baseline_estimate": baseline_estimate,
        "candidate_estimate": candidate_estimate,
        "estimate_delta": numeric_delta(candidate_estimate, baseline_estimate),
        "estimate_changed": estimate_changed,
        "baseline_credible_range": range_text(baseline_range),
        "candidate_credible_range": range_text(candidate_range),
        "credible_range_changed": credible_range_changed,
        "baseline_interval": baseline_interval,
        "candidate_interval": candidate_interval,
        "baseline_interval_width": baseline_interval_width,
        "candidate_interval_width": candidate_interval_width,
        "interval_width_delta": numeric_delta(candidate_interval_width, baseline_interval_width),
        "baseline_prior_probability": as_float(baseline.get("prior_probability")),
        "candidate_prior_probability": as_float(candidate.get("prior_probability")),
        "baseline_num_relevant": as_float(baseline.get("num_relevant")),
        "candidate_num_relevant": as_float(candidate.get("num_relevant")),
        "num_relevant_delta": numeric_delta(candidate.get("num_relevant"), baseline.get("num_relevant")),
        "baseline_effective_weight": as_float(baseline.get("effective_weight")),
        "candidate_effective_weight": as_float(candidate.get("effective_weight")),
        "effective_weight_delta": numeric_delta(candidate.get("effective_weight"), baseline.get("effective_weight")),
        "baseline_flags": baseline_flags,
        "candidate_flags": candidate_flags,
        "flags_added": flags_added,
        "flags_removed": flags_removed,
        "flags_changed": flags_changed,
        "baseline_mean_trl": baseline_mean_trl,
        "candidate_mean_trl": candidate_mean_trl,
        "mean_trl_delta": numeric_delta(candidate_mean_trl, baseline_mean_trl),
        "distribution_tvd": total_variation_distance(baseline_distribution, candidate_distribution),
        "distribution_rows": compare_distributions(baseline_distribution, candidate_distribution),
        "materially_changed": materially_changed,
        "_row_class": significance if materially_changed else "",
    }


def load_csv_rows(path: Path) -> dict[str, dict[str, str]]:
    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8") as handle:
        return {row.get("node_label", ""): row for row in csv.DictReader(handle) if row.get("node_label")}


def load_run(path: Path, label: str) -> RunData:
    details_dir = path / "node-infact-details"
    details: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    if details_dir.exists():
        for detail_path in sorted(details_dir.glob("*.json")):
            try:
                payload = json.loads(detail_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                warnings.append(f"{detail_path}: {exc}")
                continue
            if isinstance(payload, dict):
                details[detail_path.stem] = payload
            else:
                warnings.append(f"{detail_path}: top-level JSON value is not an object")
    else:
        warnings.append(f"{details_dir} does not exist")
    return RunData(
        path=path,
        label=label,
        details=details,
        csv_rows=load_csv_rows(path / "node-infact-results.csv"),
        warnings=warnings,
    )


def source_entries(detail: dict[str, Any]) -> list[dict[str, Any]]:
    return [entry for entry in detail.get("evidence") or [] if isinstance(entry, dict) and entry.get("kind") == "source"]


def design_status_entry(detail: dict[str, Any]) -> dict[str, Any] | None:
    for entry in detail.get("evidence") or []:
        if isinstance(entry, dict) and entry.get("kind") == "design_status":
            return entry
    return None


def design_status_snapshot(entry: dict[str, Any] | None) -> dict[str, Any]:
    if not entry:
        return {"category": None, "unknown_designs": None, "designs": ""}
    designs = "; ".join(
        f"{design.get('name', '?')}: {design.get('status') or 'unknown'}"
        for design in entry.get("designs") or []
        if isinstance(design, dict)
    )
    return {
        "category": entry.get("category"),
        "unknown_designs": entry.get("unknown_designs"),
        "designs": designs,
    }


def normalise_excerpt_method(entry: dict[str, Any]) -> str:
    explicit = entry.get("excerpt_method")
    if explicit:
        return str(explicit)
    text_chars = as_float(entry.get("text_chars")) or 0.0
    excerpt_chars = as_float(entry.get("excerpt_chars")) or 0.0
    if text_chars <= 0 or excerpt_chars <= 0:
        return "no_text"
    if excerpt_chars + EPSILON < text_chars:
        return "lexical_excerpt"
    return "full"


def quote_found_counts(entry: dict[str, Any]) -> dict[str, int]:
    counts: Counter[str] = Counter()
    for note in entry.get("notes") or []:
        if not isinstance(note, dict) or not note.get("quote"):
            continue
        counts[str(note.get("quote_found") or "not_checked")] += 1
    return dict(sorted(counts.items()))


def judgement_dimension_snapshot(judgement: dict[str, Any], dimension: str) -> dict[str, Any]:
    value = judgement.get(dimension)
    if not isinstance(value, dict):
        value = {}
    return {
        "constrains": value.get("constrains"),
        "at_least": as_int(value.get("at_least")),
        "at_most": as_int(value.get("at_most")),
        "strength": value.get("strength"),
        "done_for_listed_design": value.get("done_for_listed_design"),
    }


def format_judgement_dimension(snapshot: dict[str, Any]) -> str:
    if snapshot.get("at_least") is None or snapshot.get("at_most") is None:
        return "—"
    constraining = "constraining" if snapshot.get("constrains") else "non-constraining"
    strength = snapshot.get("strength") or "?"
    return f"{snapshot['at_least']}-{snapshot['at_most']}, {strength}, {constraining}"


def flatten_source(entry: dict[str, Any], position: int) -> dict[str, Any]:
    judgement = entry.get("judgement") if isinstance(entry.get("judgement"), dict) else {}
    technology = judgement_dimension_snapshot(judgement, "technology")
    application = judgement_dimension_snapshot(judgement, "application")
    maturity_facts = judgement.get("maturity_facts") if isinstance(judgement.get("maturity_facts"), list) else []
    limitations = judgement.get("limitations") if isinstance(judgement.get("limitations"), list) else []
    weights = entry.get("weights") if isinstance(entry.get("weights"), dict) else {}
    text_chars = as_float(entry.get("text_chars"))
    excerpt_chars = as_float(entry.get("excerpt_chars"))
    return {
        "position": position,
        "url": entry.get("url") or "",
        "title": entry.get("title") or entry.get("file") or entry.get("url") or "untitled",
        "file": entry.get("file") or "",
        "origin": entry.get("origin") or "unknown",
        "query": entry.get("query") or "",
        "download_status": entry.get("download_status") or "missing",
        "text_chars": text_chars,
        "excerpt_chars": excerpt_chars,
        "excerpt_ratio": (excerpt_chars / text_chars) if text_chars and excerpt_chars is not None else None,
        "excerpt_method": normalise_excerpt_method(entry),
        "relevant": entry.get("relevant"),
        "redundant": entry.get("redundant"),
        "source_type": judgement.get("source_type") or "unknown",
        "technology_judgement": technology,
        "application_judgement": application,
        "technology_judgement_text": format_judgement_dimension(technology),
        "application_judgement_text": format_judgement_dimension(application),
        "technology_weight": as_float(weights.get("technology")),
        "application_weight": as_float(weights.get("application")),
        "maturity_facts": maturity_facts,
        "maturity_fact_count": len(maturity_facts),
        "limitations": limitations,
        "limitation_count": len(limitations),
        "rationale": judgement.get("rationale") or "",
        "relevant_flag": judgement.get("relevant"),
        "quote_found_counts": quote_found_counts(entry),
        "note_count": len(entry.get("notes") or []),
    }


def source_base_key(entry: dict[str, Any]) -> str:
    return str(entry.get("url") or entry.get("file") or entry.get("title") or "unkeyed-source")


def keyed_sources(entries: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    keyed: dict[str, dict[str, Any]] = {}
    occurrences: Counter[str] = Counter()
    for position, entry in enumerate(entries):
        base = source_base_key(entry)
        occurrences[base] += 1
        key = base if occurrences[base] == 1 else f"{base}#{occurrences[base]}"
        flattened = flatten_source(entry, position)
        flattened["base_key"] = base
        flattened["key"] = key
        keyed[key] = flattened
    return keyed


def judgement_changed_dimensions(baseline: dict[str, Any], candidate: dict[str, Any]) -> list[str]:
    changed = []
    for dimension in DIMENSIONS:
        before = baseline.get(f"{dimension}_judgement") or {}
        after = candidate.get(f"{dimension}_judgement") or {}
        compare_fields = ("constrains", "at_least", "at_most", "strength", "done_for_listed_design")
        if any(before.get(field) != after.get(field) for field in compare_fields):
            changed.append(dimension)
    return changed


def count_quote_status(source: dict[str, Any], status: str) -> int:
    counts = source.get("quote_found_counts") or {}
    return int(counts.get(status, 0))


def canonical_json_items(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return sorted(json.dumps(item, ensure_ascii=False, sort_keys=True) for item in value)


def source_significance(row: dict[str, Any]) -> str:
    if row.get("status") in {"added", "removed"} or row.get("relevance_changed"):
        return "major"
    changed_dimensions = row.get("judgement_changed_dimensions") or []
    if changed_dimensions:
        for dimension in changed_dimensions:
            before = row.get(f"baseline_{dimension}_judgement") or {}
            after = row.get(f"candidate_{dimension}_judgement") or {}
            if before.get("constrains") != after.get("constrains"):
                return "major"
            if before.get("at_least") != after.get("at_least") or before.get("at_most") != after.get("at_most"):
                return "major"
        return "moderate"
    if row.get("download_status_changed") or row.get("excerpt_method_changed"):
        return "moderate"
    if row.get("changed"):
        return "minor"
    return "minimal"


def compared_source_row(node_slug: str, node_label: str, key: str, baseline: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    judgement_changed = judgement_changed_dimensions(baseline, candidate)
    text_delta = numeric_delta(candidate.get("text_chars"), baseline.get("text_chars"))
    excerpt_delta = numeric_delta(candidate.get("excerpt_chars"), baseline.get("excerpt_chars"))
    quote_exact_delta = numeric_delta(count_quote_status(candidate, "exact"), count_quote_status(baseline, "exact"))
    rationale_changed = (baseline.get("rationale") or "").strip() != (candidate.get("rationale") or "").strip()
    maturity_facts_changed = canonical_json_items(baseline.get("maturity_facts")) != canonical_json_items(candidate.get("maturity_facts"))
    limitations_changed = sorted(str(item) for item in baseline.get("limitations") or []) != sorted(
        str(item) for item in candidate.get("limitations") or []
    )
    quote_verification_changed = (baseline.get("quote_found_counts") or {}) != (candidate.get("quote_found_counts") or {})
    field_changes = []
    scalar_fields = (
        "download_status",
        "origin",
        "relevant",
        "redundant",
        "source_type",
        "excerpt_method",
        "maturity_fact_count",
        "limitation_count",
    )
    for field in scalar_fields:
        if baseline.get(field) != candidate.get(field):
            field_changes.append(field)
    for field in ("text_chars", "excerpt_chars", "technology_weight", "application_weight"):
        if numeric_delta(candidate.get(field), baseline.get(field)) not in (None, 0.0):
            field_changes.append(field)
    for field, changed in (
        ("rationale", rationale_changed),
        ("maturity_facts", maturity_facts_changed),
        ("limitations", limitations_changed),
        ("quote_verification", quote_verification_changed),
    ):
        if changed:
            field_changes.append(field)
    row = {
        "node_slug": node_slug,
        "node_label": node_label,
        "source_key": key,
        "url": candidate.get("url") or baseline.get("url"),
        "title": candidate.get("title") or baseline.get("title"),
        "status": "matched",
        "baseline_origin": baseline.get("origin"),
        "candidate_origin": candidate.get("origin"),
        "baseline_download_status": baseline.get("download_status"),
        "candidate_download_status": candidate.get("download_status"),
        "download_status_changed": baseline.get("download_status") != candidate.get("download_status"),
        "baseline_text_chars": baseline.get("text_chars"),
        "candidate_text_chars": candidate.get("text_chars"),
        "text_chars_delta": text_delta,
        "baseline_excerpt_chars": baseline.get("excerpt_chars"),
        "candidate_excerpt_chars": candidate.get("excerpt_chars"),
        "excerpt_chars_delta": excerpt_delta,
        "baseline_excerpt_ratio": baseline.get("excerpt_ratio"),
        "candidate_excerpt_ratio": candidate.get("excerpt_ratio"),
        "excerpt_ratio_delta": numeric_delta(candidate.get("excerpt_ratio"), baseline.get("excerpt_ratio")),
        "baseline_excerpt_method": baseline.get("excerpt_method"),
        "candidate_excerpt_method": candidate.get("excerpt_method"),
        "excerpt_method_changed": baseline.get("excerpt_method") != candidate.get("excerpt_method"),
        "method_transition": f"{baseline.get('excerpt_method')} → {candidate.get('excerpt_method')}",
        "baseline_relevant": baseline.get("relevant"),
        "candidate_relevant": candidate.get("relevant"),
        "relevance_changed": baseline.get("relevant") != candidate.get("relevant"),
        "baseline_redundant": baseline.get("redundant"),
        "candidate_redundant": candidate.get("redundant"),
        "baseline_source_type": baseline.get("source_type"),
        "candidate_source_type": candidate.get("source_type"),
        "source_type_changed": baseline.get("source_type") != candidate.get("source_type"),
        "baseline_technology_judgement": baseline.get("technology_judgement"),
        "candidate_technology_judgement": candidate.get("technology_judgement"),
        "baseline_application_judgement": baseline.get("application_judgement"),
        "candidate_application_judgement": candidate.get("application_judgement"),
        "baseline_technology_judgement_text": baseline.get("technology_judgement_text"),
        "candidate_technology_judgement_text": candidate.get("technology_judgement_text"),
        "baseline_application_judgement_text": baseline.get("application_judgement_text"),
        "candidate_application_judgement_text": candidate.get("application_judgement_text"),
        "judgement_changed_dimensions": judgement_changed,
        "judgement_changed": bool(judgement_changed),
        "baseline_technology_weight": baseline.get("technology_weight"),
        "candidate_technology_weight": candidate.get("technology_weight"),
        "technology_weight_delta": numeric_delta(candidate.get("technology_weight"), baseline.get("technology_weight")),
        "baseline_application_weight": baseline.get("application_weight"),
        "candidate_application_weight": candidate.get("application_weight"),
        "application_weight_delta": numeric_delta(candidate.get("application_weight"), baseline.get("application_weight")),
        "baseline_maturity_fact_count": baseline.get("maturity_fact_count"),
        "candidate_maturity_fact_count": candidate.get("maturity_fact_count"),
        "maturity_fact_count_delta": numeric_delta(candidate.get("maturity_fact_count"), baseline.get("maturity_fact_count")),
        "baseline_limitation_count": baseline.get("limitation_count"),
        "candidate_limitation_count": candidate.get("limitation_count"),
        "limitation_count_delta": numeric_delta(candidate.get("limitation_count"), baseline.get("limitation_count")),
        "baseline_exact_quote_count": count_quote_status(baseline, "exact"),
        "candidate_exact_quote_count": count_quote_status(candidate, "exact"),
        "exact_quote_count_delta": quote_exact_delta,
        "baseline_quote_found_counts": baseline.get("quote_found_counts"),
        "candidate_quote_found_counts": candidate.get("quote_found_counts"),
        "quote_verification_changed": quote_verification_changed,
        "rationale_changed": rationale_changed,
        "maturity_facts_changed": maturity_facts_changed,
        "limitations_changed": limitations_changed,
        "evidence_text_changed": rationale_changed or maturity_facts_changed or limitations_changed,
        "baseline_rationale": baseline.get("rationale") or "",
        "candidate_rationale": candidate.get("rationale") or "",
        "baseline_maturity_facts": baseline.get("maturity_facts") or [],
        "candidate_maturity_facts": candidate.get("maturity_facts") or [],
        "baseline_limitations": baseline.get("limitations") or [],
        "candidate_limitations": candidate.get("limitations") or [],
        "field_changes": sorted(set(field_changes)),
    }
    row["changed"] = bool(row["field_changes"] or judgement_changed or row["relevance_changed"])
    row["significance"] = source_significance(row)
    row["_row_class"] = row["significance"] if row["significance"] != "minimal" else ""
    row["include_details"] = bool(row["judgement_changed"] or row["relevance_changed"] or row["evidence_text_changed"])
    return row


def one_sided_source_row(
    node_slug: str,
    node_label: str,
    key: str,
    source: dict[str, Any],
    status: str,
) -> dict[str, Any]:
    prefix = "candidate" if status == "added" else "baseline"
    row = {
        "node_slug": node_slug,
        "node_label": node_label,
        "source_key": key,
        "url": source.get("url"),
        "title": source.get("title"),
        "status": status,
        "baseline_origin": source.get("origin") if status == "removed" else None,
        "candidate_origin": source.get("origin") if status == "added" else None,
        "baseline_download_status": source.get("download_status") if status == "removed" else None,
        "candidate_download_status": source.get("download_status") if status == "added" else None,
        "download_status_changed": False,
        "baseline_text_chars": source.get("text_chars") if status == "removed" else None,
        "candidate_text_chars": source.get("text_chars") if status == "added" else None,
        "text_chars_delta": None,
        "baseline_excerpt_chars": source.get("excerpt_chars") if status == "removed" else None,
        "candidate_excerpt_chars": source.get("excerpt_chars") if status == "added" else None,
        "excerpt_chars_delta": None,
        "baseline_excerpt_ratio": source.get("excerpt_ratio") if status == "removed" else None,
        "candidate_excerpt_ratio": source.get("excerpt_ratio") if status == "added" else None,
        "excerpt_ratio_delta": None,
        "baseline_excerpt_method": source.get("excerpt_method") if status == "removed" else None,
        "candidate_excerpt_method": source.get("excerpt_method") if status == "added" else None,
        "excerpt_method_changed": False,
        "method_transition": status,
        "baseline_relevant": source.get("relevant") if status == "removed" else None,
        "candidate_relevant": source.get("relevant") if status == "added" else None,
        "relevance_changed": False,
        "baseline_redundant": source.get("redundant") if status == "removed" else None,
        "candidate_redundant": source.get("redundant") if status == "added" else None,
        "baseline_source_type": source.get("source_type") if status == "removed" else None,
        "candidate_source_type": source.get("source_type") if status == "added" else None,
        "source_type_changed": False,
        "baseline_technology_judgement": source.get("technology_judgement") if status == "removed" else None,
        "candidate_technology_judgement": source.get("technology_judgement") if status == "added" else None,
        "baseline_application_judgement": source.get("application_judgement") if status == "removed" else None,
        "candidate_application_judgement": source.get("application_judgement") if status == "added" else None,
        "baseline_technology_judgement_text": source.get("technology_judgement_text") if status == "removed" else None,
        "candidate_technology_judgement_text": source.get("technology_judgement_text") if status == "added" else None,
        "baseline_application_judgement_text": source.get("application_judgement_text") if status == "removed" else None,
        "candidate_application_judgement_text": source.get("application_judgement_text") if status == "added" else None,
        "judgement_changed_dimensions": [],
        "judgement_changed": False,
        "baseline_technology_weight": source.get("technology_weight") if status == "removed" else None,
        "candidate_technology_weight": source.get("technology_weight") if status == "added" else None,
        "technology_weight_delta": None,
        "baseline_application_weight": source.get("application_weight") if status == "removed" else None,
        "candidate_application_weight": source.get("application_weight") if status == "added" else None,
        "application_weight_delta": None,
        "baseline_maturity_fact_count": source.get("maturity_fact_count") if status == "removed" else None,
        "candidate_maturity_fact_count": source.get("maturity_fact_count") if status == "added" else None,
        "maturity_fact_count_delta": None,
        "baseline_limitation_count": source.get("limitation_count") if status == "removed" else None,
        "candidate_limitation_count": source.get("limitation_count") if status == "added" else None,
        "limitation_count_delta": None,
        "baseline_exact_quote_count": count_quote_status(source, "exact") if status == "removed" else None,
        "candidate_exact_quote_count": count_quote_status(source, "exact") if status == "added" else None,
        "exact_quote_count_delta": None,
        "baseline_quote_found_counts": source.get("quote_found_counts") if status == "removed" else None,
        "candidate_quote_found_counts": source.get("quote_found_counts") if status == "added" else None,
        "quote_verification_changed": False,
        "rationale_changed": False,
        "maturity_facts_changed": False,
        "limitations_changed": False,
        "evidence_text_changed": False,
        "baseline_rationale": source.get("rationale") if status == "removed" else "",
        "candidate_rationale": source.get("rationale") if status == "added" else "",
        "baseline_maturity_facts": source.get("maturity_facts") if status == "removed" else [],
        "candidate_maturity_facts": source.get("maturity_facts") if status == "added" else [],
        "baseline_limitations": source.get("limitations") if status == "removed" else [],
        "candidate_limitations": source.get("limitations") if status == "added" else [],
        "field_changes": [status],
        "changed": True,
        "significance": "major",
        "_row_class": "major",
        "include_details": True,
    }
    row[f"{prefix}_present"] = True
    return row


def compare_source_sets(node_slug: str, node_label: str, baseline_entries: list[dict[str, Any]], candidate_entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    baseline_sources = keyed_sources(baseline_entries)
    candidate_sources = keyed_sources(candidate_entries)
    rows = []
    for key in sorted(set(baseline_sources) & set(candidate_sources)):
        rows.append(compared_source_row(node_slug, node_label, key, baseline_sources[key], candidate_sources[key]))
    for key in sorted(set(candidate_sources) - set(baseline_sources)):
        rows.append(one_sided_source_row(node_slug, node_label, key, candidate_sources[key], "added"))
    for key in sorted(set(baseline_sources) - set(candidate_sources)):
        rows.append(one_sided_source_row(node_slug, node_label, key, baseline_sources[key], "removed"))
    return rows


def followup_queries(detail: dict[str, Any]) -> list[dict[str, Any]]:
    followup = detail.get("followup")
    if not isinstance(followup, dict) or not isinstance(followup.get("queries"), list):
        return []
    return [query for query in followup["queries"] if isinstance(query, dict) and query.get("query")]


def compare_followup_queries(baseline_detail: dict[str, Any], candidate_detail: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    baseline_queries = {str(query.get("query")): query for query in followup_queries(baseline_detail)}
    candidate_queries = {str(query.get("query")): query for query in followup_queries(candidate_detail)}
    rows = []
    for query_text in sorted(set(baseline_queries) | set(candidate_queries)):
        before = baseline_queries.get(query_text)
        after = candidate_queries.get(query_text)
        rows.append(
            {
                "query": query_text,
                "baseline": bool(before),
                "candidate": bool(after),
                "status": "both" if before and after else ("added" if after else "removed"),
                "claim": (after or before or {}).get("claim") or "—",
                "origin": (after or before or {}).get("origin") or "—",
                "baseline_new_sources": (before or {}).get("new_sources"),
                "candidate_new_sources": (after or {}).get("new_sources"),
            }
        )
    changed = any(row["status"] != "both" for row in rows)
    return rows, changed


def compare_node(slug: str, baseline_detail: dict[str, Any], candidate_detail: dict[str, Any]) -> dict[str, Any]:
    node_label = str(candidate_detail.get("node_label") or baseline_detail.get("node_label") or slug)
    result_rows = []
    baseline_claims = baseline_detail.get("claims") if isinstance(baseline_detail.get("claims"), dict) else {}
    candidate_claims = candidate_detail.get("claims") if isinstance(candidate_detail.get("claims"), dict) else {}
    baseline_results = baseline_detail.get("results") if isinstance(baseline_detail.get("results"), dict) else {}
    candidate_results = candidate_detail.get("results") if isinstance(candidate_detail.get("results"), dict) else {}
    for dimension in DIMENSIONS:
        result_rows.append(
            compare_dimension_result(
                slug,
                node_label,
                dimension,
                candidate_claims.get(dimension, baseline_claims.get(dimension)),
                baseline_results.get(dimension) if isinstance(baseline_results.get(dimension), dict) else {},
                candidate_results.get(dimension) if isinstance(candidate_results.get(dimension), dict) else {},
            )
        )
    source_rows = compare_source_sets(slug, node_label, source_entries(baseline_detail), source_entries(candidate_detail))
    followup_rows, followup_changed = compare_followup_queries(baseline_detail, candidate_detail)
    baseline_design = design_status_snapshot(design_status_entry(baseline_detail))
    candidate_design = design_status_snapshot(design_status_entry(candidate_detail))
    matched = [row for row in source_rows if row["status"] == "matched"]
    added = [row for row in source_rows if row["status"] == "added"]
    removed = [row for row in source_rows if row["status"] == "removed"]
    judgement_changed = [row for row in matched if row["judgement_changed"]]
    retrieval_changed = [row for row in matched if row["excerpt_method_changed"] or row["excerpt_chars_delta"] not in (None, 0.0)]
    design_changed = baseline_design != candidate_design
    materially_changed = any(row["materially_changed"] for row in result_rows) or bool(judgement_changed or added or removed)
    return {
        "node_slug": slug,
        "node_label": node_label,
        "result_rows": result_rows,
        "source_rows": source_rows,
        "followup_rows": followup_rows,
        "followup_changed": followup_changed,
        "baseline_design_status": baseline_design,
        "candidate_design_status": candidate_design,
        "design_status_changed": design_changed,
        "baseline_source_count": len(source_entries(baseline_detail)),
        "candidate_source_count": len(source_entries(candidate_detail)),
        "matched_source_count": len(matched),
        "added_source_count": len(added),
        "removed_source_count": len(removed),
        "changed_source_count": sum(1 for row in matched if row["changed"]),
        "judgement_changed_source_count": len(judgement_changed),
        "relevance_changed_source_count": sum(1 for row in matched if row["relevance_changed"]),
        "retrieval_changed_source_count": len(retrieval_changed),
        "materially_changed": materially_changed,
    }


def counter_sorted(values: list[Any]) -> dict[str, int]:
    counts = Counter(str(value) for value in values if value is not None)
    return dict(sorted(counts.items()))


def run_summary(run: RunData) -> dict[str, Any]:
    excerpt_methods: Counter[str] = Counter()
    download_statuses: Counter[str] = Counter()
    origins: Counter[str] = Counter()
    source_count = 0
    total_text_chars = 0.0
    total_excerpt_chars = 0.0
    for detail in run.details.values():
        for entry in source_entries(detail):
            source_count += 1
            excerpt_methods[normalise_excerpt_method(entry)] += 1
            download_statuses[str(entry.get("download_status") or "missing")] += 1
            origins[str(entry.get("origin") or "unknown")] += 1
            total_text_chars += as_float(entry.get("text_chars")) or 0.0
            total_excerpt_chars += as_float(entry.get("excerpt_chars")) or 0.0
    return {
        "path": str(run.path),
        "label": run.label,
        "detail_json_count": len(run.details),
        "csv_row_count": len(run.csv_rows),
        "csv_status_counts": counter_sorted(row.get("status") for row in run.csv_rows.values()),
        "models": counter_sorted(detail.get("model") for detail in run.details.values()),
        "embedding_models": counter_sorted(detail.get("embed_model") for detail in run.details.values()),
        "prompt_versions": counter_sorted(detail.get("prompt_version") for detail in run.details.values()),
        "retrieval_versions": counter_sorted(detail.get("retrieval_version") or "legacy_lexical" for detail in run.details.values()),
        "num_ctx": counter_sorted(detail.get("num_ctx") or "legacy" for detail in run.details.values()),
        "source_count": source_count,
        "excerpt_methods": dict(sorted(excerpt_methods.items())),
        "download_statuses": dict(sorted(download_statuses.items())),
        "origins": dict(sorted(origins.items())),
        "total_text_chars": total_text_chars,
        "total_excerpt_chars": total_excerpt_chars,
        "mean_excerpt_chars": total_excerpt_chars / source_count if source_count else None,
        "warnings": run.warnings,
    }


def aggregate_comparison(nodes: list[dict[str, Any]], result_rows: list[dict[str, Any]], source_rows: list[dict[str, Any]]) -> dict[str, Any]:
    probability_deltas = [row["probability_delta"] for row in result_rows]
    absolute_probability_deltas = [abs(delta) for delta in probability_deltas if delta is not None]
    matched_sources = [row for row in source_rows if row["status"] == "matched"]
    method_transitions = Counter(row["method_transition"] for row in matched_sources if row.get("excerpt_method_changed"))
    judgement_dimensions = Counter(dimension for row in matched_sources for dimension in row.get("judgement_changed_dimensions") or [])
    significance_counts = Counter(row["probability_significance"] for row in result_rows)
    return {
        "dimension_comparisons": len(result_rows),
        "probability_comparisons": sum(1 for row in result_rows if row["probability_delta"] is not None),
        "probability_delta_stats": stats(probability_deltas),
        "absolute_probability_delta_stats": stats(absolute_probability_deltas),
        "probability_significance_counts": dict(sorted(significance_counts.items())),
        "major_probability_change_count": significance_counts.get("major", 0),
        "moderate_or_larger_probability_change_count": significance_counts.get("major", 0) + significance_counts.get("moderate", 0),
        "estimate_changed_count": sum(1 for row in result_rows if row["estimate_changed"]),
        "credible_range_changed_count": sum(1 for row in result_rows if row["credible_range_changed"]),
        "flags_changed_count": sum(1 for row in result_rows if row["flags_changed"]),
        "materially_changed_node_count": sum(1 for node in nodes if node["materially_changed"]),
        "matched_source_count": len(matched_sources),
        "added_source_count": sum(1 for row in source_rows if row["status"] == "added"),
        "removed_source_count": sum(1 for row in source_rows if row["status"] == "removed"),
        "changed_source_count": sum(1 for row in matched_sources if row["changed"]),
        "judgement_changed_source_count": sum(1 for row in matched_sources if row["judgement_changed"]),
        "judgement_changed_dimension_counts": dict(sorted(judgement_dimensions.items())),
        "evidence_text_changed_source_count": sum(1 for row in matched_sources if row.get("evidence_text_changed")),
        "quote_verification_changed_source_count": sum(1 for row in matched_sources if row.get("quote_verification_changed")),
        "relevance_changed_source_count": sum(1 for row in matched_sources if row["relevance_changed"]),
        "download_status_changed_source_count": sum(1 for row in matched_sources if row["download_status_changed"]),
        "excerpt_method_changed_source_count": sum(1 for row in matched_sources if row["excerpt_method_changed"]),
        "method_transitions": dict(sorted(method_transitions.items())),
        "text_chars_delta_stats": stats([row["text_chars_delta"] for row in matched_sources]),
        "excerpt_chars_delta_stats": stats([row["excerpt_chars_delta"] for row in matched_sources]),
        "maturity_fact_count_delta_stats": stats([row["maturity_fact_count_delta"] for row in matched_sources]),
        "limitation_count_delta_stats": stats([row["limitation_count_delta"] for row in matched_sources]),
    }


def sort_key_absent_last(value: float | None) -> float:
    return abs(value) if value is not None else -1.0


def compare_runs(baseline: RunData, candidate: RunData) -> dict[str, Any]:
    baseline_slugs = set(baseline.details)
    candidate_slugs = set(candidate.details)
    overlap = sorted(baseline_slugs & candidate_slugs, key=lambda slug: str((candidate.details[slug].get("node_label") or slug)).lower())
    nodes = [compare_node(slug, baseline.details[slug], candidate.details[slug]) for slug in overlap]
    result_rows = [row for node in nodes for row in node["result_rows"]]
    source_rows = [row for node in nodes for row in node["source_rows"]]
    top_probability_changes = sorted(
        (row for row in result_rows if row["probability_delta"] is not None),
        key=lambda row: abs(row["probability_delta"] or 0.0),
        reverse=True,
    )[:30]
    top_source_changes = sorted(
        (row for row in source_rows if row["changed"]),
        key=lambda row: (
            SIGNIFICANCE_RANK.get(row.get("significance", "minimal"), 0),
            len(row.get("judgement_changed_dimensions") or []),
            abs(row.get("excerpt_chars_delta") or 0.0),
        ),
        reverse=True,
    )[:50]
    aggregate = aggregate_comparison(nodes, result_rows, source_rows)
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "baseline": run_summary(baseline),
        "candidate": run_summary(candidate),
        "overlap_node_count": len(overlap),
        "baseline_only_nodes": sorted(baseline_slugs - candidate_slugs),
        "candidate_only_nodes": sorted(candidate_slugs - baseline_slugs),
        "nodes": nodes,
        "result_rows": result_rows,
        "source_rows": source_rows,
        "top_probability_changes": top_probability_changes,
        "top_source_changes": top_source_changes,
        "aggregate": aggregate,
    }


HTML_TEMPLATE = r"""
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>InFact comparison: {{ baseline_label }} vs {{ candidate_label }}</title>
<style>
:root { color-scheme: light; --border:#d7dee8; --muted:#5d6b7a; --bg:#f6f8fb; --card:#fff; --major:#fff1f0; --moderate:#fff8db; --minor:#f4f8ff; }
body { font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin:0; padding:2rem; background:var(--bg); color:#17202a; line-height:1.42; }
h1,h2,h3 { line-height:1.2; margin-bottom:.45rem; }
h1 { font-size:1.8rem; } h2 { margin-top:2rem; font-size:1.35rem; } h3 { margin-top:1.3rem; font-size:1.05rem; }
a { color:#175ebc; text-decoration:none; overflow-wrap:anywhere; } a:hover { text-decoration:underline; }
.meta,.muted { color:var(--muted); font-size:.9rem; }
.cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:.8rem; margin:1.2rem 0; }
.card { background:var(--card); border:1px solid var(--border); border-radius:8px; padding:.9rem; box-shadow:0 1px 2px rgba(20,30,45,.05); }
.card .value { font-size:1.45rem; font-weight:700; color:#1c5d99; }
.card .label { color:var(--muted); font-size:.82rem; margin-top:.25rem; }
.table-wrap { overflow-x:auto; background:var(--card); border:1px solid var(--border); border-radius:8px; margin:.8rem 0 1.2rem; }
table { border-collapse:collapse; width:100%; font-size:.82rem; }
th,td { text-align:left; vertical-align:top; padding:.42rem .55rem; border-bottom:1px solid var(--border); max-width:360px; overflow-wrap:anywhere; }
th { position:sticky; top:0; background:#eef3f8; z-index:1; white-space:nowrap; }
tr.major td { background:var(--major); } tr.moderate td { background:var(--moderate); } tr.minor td { background:var(--minor); }
tr:last-child td { border-bottom:0; }
.good { color:#167038; font-weight:600; } .bad { color:#a83232; font-weight:600; } .neutral { color:var(--muted); }
.pill { display:inline-block; padding:.08rem .38rem; border-radius:999px; background:#e7edf4; margin:.05rem; font-size:.76rem; }
details { background:var(--card); border:1px solid var(--border); border-radius:8px; padding:.7rem .9rem; margin:.7rem 0; }
details.node-detail > summary { font-weight:650; cursor:pointer; font-size:1rem; }
details.source-detail { background:#fbfcfe; margin-left:.5rem; }
summary { cursor:pointer; }
.compare-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(330px,1fr)); gap:1rem; }
.compare-grid > div { border:1px solid var(--border); border-radius:7px; padding:.8rem; background:white; }
pre { white-space:pre-wrap; overflow-wrap:anywhere; background:#f4f6f8; padding:.65rem; border-radius:6px; }
ul.tight { margin:.3rem 0 .5rem 1.1rem; padding:0; } ul.tight li { margin:.25rem 0; }
.footer { margin-top:2rem; color:var(--muted); font-size:.82rem; }
</style>
</head>
<body>
<h1>InFact comparison: {{ baseline_label }} → {{ candidate_label }}</h1>
<p class="meta">Generated {{ generated_at }} · baseline <code>{{ baseline_path }}</code> · candidate <code>{{ candidate_path }}</code></p>

<div class="cards">
  <div class="card"><div class="value">{{ comparison.overlap_node_count }}</div><div class="label">overlapping nodes compared</div></div>
  <div class="card"><div class="value">{{ comparison.aggregate.materially_changed_node_count }}</div><div class="label">materially changed nodes</div></div>
  <div class="card"><div class="value">{{ comparison.aggregate.major_probability_change_count }}</div><div class="label">major probability changes (≥20 pp)</div></div>
  <div class="card"><div class="value">{{ comparison.aggregate.estimate_changed_count }}</div><div class="label">TRL estimate changes</div></div>
  <div class="card"><div class="value">{{ comparison.aggregate.judgement_changed_source_count }}</div><div class="label">matched sources with judgement changes</div></div>
  <div class="card"><div class="value">{{ comparison.aggregate.added_source_count }} / {{ comparison.aggregate.removed_source_count }}</div><div class="label">added / removed sources</div></div>
</div>

<h2>Executive summary</h2>
<ul>
  <li>{{ comparison.aggregate.probability_comparisons }} claim probability comparisons were available across {{ comparison.overlap_node_count }} overlapping nodes.</li>
  <li>Mean absolute probability change: <strong>{{ comparison.aggregate.absolute_probability_delta_stats.mean|ppmag(1) }}</strong>; median: <strong>{{ comparison.aggregate.absolute_probability_delta_stats.median|ppmag(1) }}</strong>; maximum: <strong>{{ comparison.aggregate.absolute_probability_delta_stats.max|ppmag(1) }}</strong>.</li>
  <li>{{ comparison.aggregate.credible_range_changed_count }} credible-range changes and {{ comparison.aggregate.flags_changed_count }} flag-set changes were detected.</li>
  <li>{{ comparison.aggregate.matched_source_count }} sources matched by URL/title; {{ comparison.aggregate.changed_source_count }} had any recorded change, including retrieval metadata.</li>
  <li>Excerpt-method changes affected {{ comparison.aggregate.excerpt_method_changed_source_count }} matched sources.</li>
  <li>Extracted evidence text (rationale, maturity facts, or limitations) changed for {{ comparison.aggregate.evidence_text_changed_source_count }} matched sources; quote verification changed for {{ comparison.aggregate.quote_verification_changed_source_count }}.</li>
</ul>

{% if comparison.baseline_only_nodes or comparison.candidate_only_nodes %}
<h2>Coverage differences</h2>
<p><strong>Only in {{ baseline_label }}:</strong> {{ comparison.baseline_only_nodes|length }} node(s); <strong>only in {{ candidate_label }}:</strong> {{ comparison.candidate_only_nodes|length }} node(s).</p>
<details><summary>Show coverage lists</summary>
<div class="compare-grid">
<div><h3>Only {{ baseline_label }}</h3><ul>{% for node in comparison.baseline_only_nodes %}<li>{{ node }}</li>{% endfor %}</ul></div>
<div><h3>Only {{ candidate_label }}</h3><ul>{% for node in comparison.candidate_only_nodes %}<li>{{ node }}</li>{% endfor %}</ul></div>
</div>
</details>
{% endif %}

<h2>Run configuration and evidence volume</h2>
{{ render_table(run_rows, run_columns) }}

<h2>Largest claim-probability changes</h2>
<p class="muted">Probability is the posterior probability assigned to the node's claimed TRL or TRL band. Positive means {{ candidate_label }} is more confident in the claim.</p>
{{ render_table(comparison.top_probability_changes, outcome_columns) }}

<h2>All outcome comparisons</h2>
{{ render_table(comparison.result_rows, outcome_columns) }}

<h2>Retrieval and excerpt transitions</h2>
{% if comparison.aggregate.method_transitions %}
<div class="table-wrap"><table><thead><tr><th>Transition</th><th>Sources</th></tr></thead><tbody>
{% for transition,count in comparison.aggregate.method_transitions.items() %}<tr><td>{{ transition }}</td><td>{{ count }}</td></tr>{% endfor %}
</tbody></table></div>
{% else %}<p class="muted">No excerpt-method transitions among matched sources.</p>{% endif %}
<ul>
  <li>Text-character delta: mean {{ comparison.aggregate.text_chars_delta_stats.mean|num(0) }}, median {{ comparison.aggregate.text_chars_delta_stats.median|num(0) }}.</li>
  <li>Excerpt-character delta: mean {{ comparison.aggregate.excerpt_chars_delta_stats.mean|num(0) }}, median {{ comparison.aggregate.excerpt_chars_delta_stats.median|num(0) }}.</li>
  <li>Maturity-fact count delta: mean {{ comparison.aggregate.maturity_fact_count_delta_stats.mean|num(2) }}, median {{ comparison.aggregate.maturity_fact_count_delta_stats.median|num(2) }}.</li>
</ul>

<h2>Largest source-level changes</h2>
{{ render_table(comparison.top_source_changes, source_columns) }}

<h2>Per-node details</h2>
{% for node in comparison.nodes %}
<details class="node-detail">
<summary>{{ node.node_label }} — {{ node.judgement_changed_source_count }} judgement change(s), {{ node.added_source_count }} added, {{ node.removed_source_count }} removed</summary>
<p class="muted">{{ node.matched_source_count }} matched sources · {{ node.retrieval_changed_source_count }} retrieval/excerpt changes · design status {% if node.design_status_changed %}<span class="bad">changed</span>{% else %}unchanged{% endif %}</p>
<details><summary>Design-status input comparison</summary>
<div class="compare-grid">
<div><h3>{{ baseline_label }}</h3><p><strong>Category:</strong> {{ node.baseline_design_status.category or '—' }}<br><strong>Unknown designs:</strong> {{ node.baseline_design_status.unknown_designs if node.baseline_design_status.unknown_designs is not none else '—' }}</p><p>{{ node.baseline_design_status.designs or '—' }}</p></div>
<div><h3>{{ candidate_label }}</h3><p><strong>Category:</strong> {{ node.candidate_design_status.category or '—' }}<br><strong>Unknown designs:</strong> {{ node.candidate_design_status.unknown_designs if node.candidate_design_status.unknown_designs is not none else '—' }}</p><p>{{ node.candidate_design_status.designs or '—' }}</p></div>
</div>
</details>
<h3>Outcomes</h3>
{{ render_table(node.result_rows, outcome_columns) }}
{% for result in node.result_rows %}
<details><summary>{{ result.dimension }} TRL distribution comparison</summary>
{{ render_table(result.distribution_rows, distribution_columns) }}
</details>
{% endfor %}
{% if node.followup_rows %}
<h3>Follow-up query coverage</h3>
{{ render_table(node.followup_rows, followup_columns) }}
{% endif %}
<h3>Sources</h3>
{{ render_table(node.source_rows, source_columns) }}
{% for source in node.source_rows if source.include_details %}
<details class="source-detail">
<summary>Judgement detail: {{ source.title }}</summary>
<div class="compare-grid">
<div>
<h3>{{ baseline_label }}</h3>
<p><strong>Technology:</strong> {{ source.baseline_technology_judgement_text or '—' }}<br>
<strong>Application:</strong> {{ source.baseline_application_judgement_text or '—' }}<br>
<strong>Source type:</strong> {{ source.baseline_source_type or '—' }}<br>
<strong>Exact quote matches:</strong> {{ source.baseline_exact_quote_count if source.baseline_exact_quote_count is not none else '—' }}</p>
<h4>Rationale</h4><p>{{ source.baseline_rationale or '—' }}</p>
<h4>Maturity facts</h4><ul class="tight">{% for fact in source.baseline_maturity_facts %}<li>{{ fact.statement }}{% if fact.quote %}<br><span class="muted">“{{ fact.quote }}”</span>{% endif %}</li>{% else %}<li>—</li>{% endfor %}</ul>
<h4>Limitations</h4><ul class="tight">{% for item in source.baseline_limitations %}<li>{{ item }}</li>{% else %}<li>—</li>{% endfor %}</ul>
</div>
<div>
<h3>{{ candidate_label }}</h3>
<p><strong>Technology:</strong> {{ source.candidate_technology_judgement_text or '—' }}<br>
<strong>Application:</strong> {{ source.candidate_application_judgement_text or '—' }}<br>
<strong>Source type:</strong> {{ source.candidate_source_type or '—' }}<br>
<strong>Exact quote matches:</strong> {{ source.candidate_exact_quote_count if source.candidate_exact_quote_count is not none else '—' }}</p>
<h4>Rationale</h4><p>{{ source.candidate_rationale or '—' }}</p>
<h4>Maturity facts</h4><ul class="tight">{% for fact in source.candidate_maturity_facts %}<li>{{ fact.statement }}{% if fact.quote %}<br><span class="muted">“{{ fact.quote }}”</span>{% endif %}</li>{% else %}<li>—</li>{% endfor %}</ul>
<h4>Limitations</h4><ul class="tight">{% for item in source.candidate_limitations %}<li>{{ item }}</li>{% else %}<li>—</li>{% endfor %}</ul>
</div>
</div>
</details>
{% endfor %}
</details>
{% endfor %}

<p class="footer">Machine-readable data: <code>comparison.json</code>, <code>node-comparison.csv</code>, <code>source-comparison.csv</code>. Significance colouring: red = major, yellow = moderate, blue = minor. For claim probabilities, major means at least 20 percentage points, moderate 5-20, and minor 1-5. For sources, added/removed sources, relevance flips, constraint flips, and TRL-range changes are treated as major.</p>
</body>
</html>
"""


def format_percent(value: Any, digits: int = 1) -> str:
    number = as_float(value)
    return "—" if number is None else f"{number * 100:.{digits}f}%"


def format_number(value: Any, digits: int = 2) -> str:
    number = as_float(value)
    if number is None:
        return "—"
    if abs(number) >= 100:
        digits = 0
    return f"{number:,.{digits}f}"


def format_signed_percent(value: Any, digits: int = 1) -> str:
    number = as_float(value)
    return "—" if number is None else f"{number * 100:+.{digits}f} pp"


def format_percent_points(value: Any, digits: int = 1) -> str:
    number = as_float(value)
    return "—" if number is None else f"{number * 100:.{digits}f} pp"


def format_signed_number(value: Any, digits: int = 2) -> str:
    number = as_float(value)
    if number is None:
        return "—"
    if abs(number) >= 100:
        digits = 0
    return f"{number:+,.{digits}f}"


def format_list(value: Any) -> str:
    if not value:
        return "—"
    if isinstance(value, list):
        return ", ".join(str(item) for item in value)
    return str(value)


def render_table_html(env: Environment, rows: list[dict[str, Any]], columns: list[tuple[str, str, str]]) -> Markup:
    template = env.from_string(
        r"""
{% if rows %}
<div class="table-wrap"><table>
<thead><tr>{% for key,label,kind in columns %}<th>{{ label }}</th>{% endfor %}</tr></thead>
<tbody>
{% for row in rows %}<tr class="{{ row.get('_row_class','') }}">
{% for key,label,kind in columns %}
<td>
{%- set value = row.get(key) -%}
{%- if kind == 'percent' %}{{ value|pct }}
{%- elif kind == 'pp' %}{{ value|pp }}
{%- elif kind == 'number' %}{{ value|num }}
{%- elif kind == 'signed_number' %}{{ value|signed_num }}
{%- elif kind == 'list' %}{{ value|listfmt }}
{%- elif kind == 'url' %}{% if value %}<a href="{{ value }}">{{ value }}</a>{% else %}—{% endif %}
{%- elif kind == 'bool' %}{% if value %}yes{% else %}no{% endif %}
{%- else %}{{ value if value not in (none, '') else '—' }}{% endif -%}
</td>
{% endfor %}
</tr>{% endfor %}
</tbody></table></div>
{% else %}<p class="muted">No rows.</p>{% endif %}
"""
    )
    return Markup(template.render(rows=rows, columns=columns))


def make_environment() -> Environment:
    env = Environment(autoescape=True)
    env.filters["pct"] = format_percent
    env.filters["num"] = format_number
    env.filters["pp"] = format_signed_percent
    env.filters["ppmag"] = format_percent_points
    env.filters["signed_num"] = format_signed_number
    env.filters["listfmt"] = format_list
    return env


def outcome_columns() -> list[tuple[str, str, str]]:
    return [
        ("node_label", "Node", "text"),
        ("dimension", "Dim", "text"),
        ("claim", "Claim", "text"),
        ("baseline_probability", "P base", "percent"),
        ("candidate_probability", "P cand", "percent"),
        ("probability_delta", "ΔP", "pp"),
        ("baseline_estimate", "TRL base", "number"),
        ("candidate_estimate", "TRL cand", "number"),
        ("baseline_credible_range", "80% base", "text"),
        ("candidate_credible_range", "80% cand", "text"),
        ("mean_trl_delta", "Δ mean TRL", "signed_number"),
        ("distribution_tvd", "dist TVD", "percent"),
        ("baseline_flags", "Flags base", "list"),
        ("candidate_flags", "Flags cand", "list"),
    ]


def source_columns() -> list[tuple[str, str, str]]:
    return [
        ("node_label", "Node", "text"),
        ("status", "Status", "text"),
        ("title", "Source", "text"),
        ("baseline_download_status", "Download base", "text"),
        ("candidate_download_status", "Download cand", "text"),
        ("baseline_text_chars", "Text base", "number"),
        ("candidate_text_chars", "Text cand", "number"),
        ("text_chars_delta", "Δ text", "signed_number"),
        ("baseline_excerpt_method", "Method base", "text"),
        ("candidate_excerpt_method", "Method cand", "text"),
        ("baseline_excerpt_chars", "Excerpt base", "number"),
        ("candidate_excerpt_chars", "Excerpt cand", "number"),
        ("excerpt_chars_delta", "Δ excerpt", "signed_number"),
        ("baseline_excerpt_ratio", "Coverage base", "percent"),
        ("candidate_excerpt_ratio", "Coverage cand", "percent"),
        ("baseline_technology_judgement_text", "Tech base", "text"),
        ("candidate_technology_judgement_text", "Tech cand", "text"),
        ("baseline_application_judgement_text", "App base", "text"),
        ("candidate_application_judgement_text", "App cand", "text"),
        ("evidence_text_changed", "Evidence text changed", "bool"),
        ("baseline_exact_quote_count", "Exact quotes base", "number"),
        ("candidate_exact_quote_count", "Exact quotes cand", "number"),
        ("exact_quote_count_delta", "Δ exact quotes", "signed_number"),
        ("technology_weight_delta", "Δ tech weight", "signed_number"),
        ("application_weight_delta", "Δ app weight", "signed_number"),
        ("maturity_fact_count_delta", "Δ facts", "signed_number"),
        ("url", "URL", "url"),
    ]


def distribution_columns() -> list[tuple[str, str, str]]:
    return [
        ("trl", "TRL", "number"),
        ("baseline", "Baseline", "percent"),
        ("candidate", "Candidate", "percent"),
        ("delta", "Δ", "pp"),
    ]


def followup_columns() -> list[tuple[str, str, str]]:
    return [
        ("query", "Query", "text"),
        ("claim", "Claim", "text"),
        ("origin", "Origin", "text"),
        ("status", "Coverage", "text"),
        ("baseline_new_sources", "New sources base", "number"),
        ("candidate_new_sources", "New sources cand", "number"),
    ]


def build_run_rows(comparison: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    keys = [
        ("detail_json_count", "Detail JSON files"),
        ("csv_row_count", "CSV rows"),
        ("source_count", "Source evidence entries"),
        ("models", "Judge models"),
        ("embedding_models", "Embedding models"),
        ("prompt_versions", "Prompt versions"),
        ("retrieval_versions", "Retrieval versions"),
        ("num_ctx", "num_ctx"),
        ("excerpt_methods", "Excerpt methods"),
        ("origins", "Source origins"),
        ("total_text_chars", "Total text chars"),
        ("total_excerpt_chars", "Total excerpt chars"),
        ("mean_excerpt_chars", "Mean excerpt chars/source"),
    ]
    for key, label in keys:
        rows.append(
            {
                "metric": label,
                "baseline": comparison["baseline"].get(key),
                "candidate": comparison["candidate"].get(key),
            }
        )
    return rows


def render_html(comparison: dict[str, Any], baseline_label: str, candidate_label: str) -> str:
    env = make_environment()

    def render_table(rows: list[dict[str, Any]], columns: list[tuple[str, str, str]]) -> str:
        return render_table_html(env, rows, columns)

    # Nested tables are generated by the same escaping-aware environment and returned as
    # Markup so the outer template does not escape their tags a second time.
    template = env.from_string(HTML_TEMPLATE)
    run_columns = [("metric", "Metric", "text"), ("baseline", baseline_label, "text"), ("candidate", candidate_label, "text")]
    run_rows = []
    for row in build_run_rows(comparison):
        copied = dict(row)
        for side in ("baseline", "candidate"):
            if isinstance(copied[side], dict):
                copied[side] = "; ".join(f"{key}: {value}" for key, value in copied[side].items()) or "—"
            elif isinstance(copied[side], float):
                copied[side] = format_number(copied[side], 1)
        run_rows.append(copied)
    return template.render(
        comparison=comparison,
        baseline_label=baseline_label,
        candidate_label=candidate_label,
        baseline_path=comparison["baseline"]["path"],
        candidate_path=comparison["candidate"]["path"],
        generated_at=comparison["generated_at"],
        run_rows=run_rows,
        run_columns=run_columns,
        outcome_columns=outcome_columns(),
        source_columns=source_columns(),
        distribution_columns=distribution_columns(),
        followup_columns=followup_columns(),
        render_table=render_table,
    )


def csv_cell(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return value


def write_dict_csv(path: Path, rows: list[dict[str, Any]], preferred_fields: list[str]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=preferred_fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: csv_cell(row.get(key)) for key in preferred_fields})


def node_csv_fields() -> list[str]:
    return [
        "node_slug",
        "node_label",
        "dimension",
        "claim",
        "baseline_probability",
        "candidate_probability",
        "probability_delta",
        "probability_significance",
        "baseline_estimate",
        "candidate_estimate",
        "estimate_delta",
        "estimate_changed",
        "baseline_credible_range",
        "candidate_credible_range",
        "credible_range_changed",
        "baseline_interval",
        "candidate_interval",
        "baseline_interval_width",
        "candidate_interval_width",
        "interval_width_delta",
        "baseline_prior_probability",
        "candidate_prior_probability",
        "baseline_num_relevant",
        "candidate_num_relevant",
        "num_relevant_delta",
        "baseline_effective_weight",
        "candidate_effective_weight",
        "effective_weight_delta",
        "baseline_mean_trl",
        "candidate_mean_trl",
        "mean_trl_delta",
        "distribution_tvd",
        "baseline_flags",
        "candidate_flags",
        "flags_added",
        "flags_removed",
        "materially_changed",
    ]


def source_csv_fields() -> list[str]:
    return [
        "node_slug",
        "node_label",
        "source_key",
        "status",
        "url",
        "title",
        "baseline_origin",
        "candidate_origin",
        "baseline_download_status",
        "candidate_download_status",
        "download_status_changed",
        "baseline_text_chars",
        "candidate_text_chars",
        "text_chars_delta",
        "baseline_excerpt_chars",
        "candidate_excerpt_chars",
        "excerpt_chars_delta",
        "baseline_excerpt_ratio",
        "candidate_excerpt_ratio",
        "excerpt_ratio_delta",
        "baseline_excerpt_method",
        "candidate_excerpt_method",
        "excerpt_method_changed",
        "method_transition",
        "baseline_relevant",
        "candidate_relevant",
        "relevance_changed",
        "baseline_source_type",
        "candidate_source_type",
        "source_type_changed",
        "baseline_technology_judgement",
        "candidate_technology_judgement",
        "baseline_application_judgement",
        "candidate_application_judgement",
        "judgement_changed_dimensions",
        "judgement_changed",
        "technology_weight_delta",
        "application_weight_delta",
        "maturity_fact_count_delta",
        "limitation_count_delta",
        "baseline_exact_quote_count",
        "candidate_exact_quote_count",
        "exact_quote_count_delta",
        "quote_verification_changed",
        "rationale_changed",
        "maturity_facts_changed",
        "limitations_changed",
        "evidence_text_changed",
        "field_changes",
        "significance",
    ]


def write_outputs(comparison: dict[str, Any], output_dir: Path, baseline_label: str, candidate_label: str) -> dict[str, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    paths = {
        "json": output_dir / "comparison.json",
        "node_csv": output_dir / "node-comparison.csv",
        "source_csv": output_dir / "source-comparison.csv",
        "html": output_dir / "index.html",
    }
    paths["json"].write_text(json.dumps(comparison, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    write_dict_csv(paths["node_csv"], comparison["result_rows"], node_csv_fields())
    write_dict_csv(paths["source_csv"], comparison["source_rows"], source_csv_fields())
    paths["html"].write_text(render_html(comparison, baseline_label, candidate_label), encoding="utf-8")
    return paths


def print_console_summary(comparison: dict[str, Any], paths: dict[str, Path], baseline_label: str, candidate_label: str) -> None:
    aggregate = comparison["aggregate"]
    print(f"Compared {comparison['overlap_node_count']} overlapping nodes: {baseline_label} -> {candidate_label}")
    print(f"  baseline-only nodes: {len(comparison['baseline_only_nodes'])}; candidate-only nodes: {len(comparison['candidate_only_nodes'])}")
    print(
        "  probability changes: "
        f"{aggregate['probability_comparisons']} compared, "
        f"mean |delta| {format_percent_points(aggregate['absolute_probability_delta_stats']['mean'])}, "
        f"max |delta| {format_percent_points(aggregate['absolute_probability_delta_stats']['max'])}"
    )
    print(
        f"  outcome changes: {aggregate['estimate_changed_count']} TRL estimate changes, "
        f"{aggregate['credible_range_changed_count']} credible-range changes, "
        f"{aggregate['flags_changed_count']} flag changes"
    )
    print(
        f"  sources: {aggregate['matched_source_count']} matched, "
        f"{aggregate['added_source_count']} added, {aggregate['removed_source_count']} removed, "
        f"{aggregate['judgement_changed_source_count']} with judgement changes"
    )
    if aggregate["method_transitions"]:
        transitions = ", ".join(f"{name}: {count}" for name, count in aggregate["method_transitions"].items())
        print(f"  excerpt transitions: {transitions}")
    print("Wrote:")
    for name in ("html", "json", "node_csv", "source_csv"):
        print(f"  {name}: {paths[name]}")


def main() -> None:
    args = parse_args()
    baseline_label = args.baseline_label or args.baseline_dir.name
    candidate_label = args.candidate_label or args.candidate_dir.name
    output_dir = args.output_dir or args.candidate_dir / f"comparison-vs-{args.baseline_dir.name}"
    baseline = load_run(args.baseline_dir, baseline_label)
    candidate = load_run(args.candidate_dir, candidate_label)
    comparison = compare_runs(baseline, candidate)
    paths = write_outputs(comparison, output_dir, baseline_label, candidate_label)
    print_console_summary(comparison, paths, baseline_label, candidate_label)
    for warning in baseline.warnings + candidate.warnings:
        print(f"warning: {warning}", file=sys.stderr)


if __name__ == "__main__":
    main()
