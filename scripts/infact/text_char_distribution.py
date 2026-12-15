"""Summarise the distribution of source text lengths in InFact v2 detail files.

Usage:
    uv run scripts/infact/text_char_distribution.py [--details-dir outputs/infact-v2-1/node-infact-details]
        [--histogram-output outputs/infact-v2-1/text-char-distribution.png]
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from statistics import mean, median

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_DETAILS_DIR = REPO_ROOT / "outputs" / "infact-v2-1" / "node-infact-details"

# Fixed buckets are easier to interpret as prompt-size budgets than evenly sized histogram bins.
BINS = [
    (1, 12_000, "<= 12k"),
    (12_001, 24_000, "12k-24k"),
    (24_001, 48_000, "24k-48k"),
    (48_001, 96_000, "48k-96k"),
    (96_001, 200_000, "96k-200k"),
    (200_001, 400_000, "200k-400k"),
    (400_001, None, "> 400k"),
]

# 12k is the current excerpt budget; 500k chars is roughly a 125k-token prompt at 4 chars/token.
BUDGETS = (12_000, 24_000, 48_000, 60_000, 96_000, 200_000, 400_000, 500_000)
APPROX_CHARS_PER_TOKEN = 4.0
PROVIDER_CAPS = ((60_000, "ok (tavily"), (15_000, "ok (agent-search"))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--details-dir", type=Path, default=DEFAULT_DETAILS_DIR)
    parser.add_argument(
        "--histogram-output",
        type=Path,
        default=None,
        help="PNG/JPG output path (default: <details-dir>/../text-char-distribution.png)",
    )
    parser.add_argument("--bar-width", type=int, default=40)
    return parser.parse_args()


def percentile(values: list[int], percent: float) -> float:
    ordered = sorted(values)
    rank = (len(ordered) - 1) * percent / 100
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return float(ordered[low])
    return ordered[low] * (high - rank) + ordered[high] * (rank - low)


def load_text_chars(details_dir: Path) -> tuple[list[int], int, int, list[str]]:
    """Return positive text lengths, zero-length and provider-capped counts, and warnings."""
    values: list[int] = []
    zero_length = 0
    provider_capped = 0
    warnings: list[str] = []

    for path in sorted(details_dir.glob("*.json")):
        try:
            detail = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            warnings.append(f"{path.name}: {exc}")
            continue

        for entry in detail.get("evidence") or []:
            raw = entry.get("text_chars")
            if not isinstance(raw, int):
                continue
            if raw > 0:
                values.append(raw)
                status = entry.get("download_status") or ""
                if any(raw == cap and status.startswith(prefix) for cap, prefix in PROVIDER_CAPS):
                    provider_capped += 1
            else:
                zero_length += 1

    return values, zero_length, provider_capped, warnings


def print_summary(values: list[int], zero_length: int, provider_capped: int, file_count: int) -> None:
    print(f"json files scanned: {file_count}")
    print(f"text_chars entries with text: {len(values)}")
    print(f"empty/failed text entries excluded: {zero_length}")
    print(f"entries at a search-provider extraction cap: {provider_capped}")
    if provider_capped:
        print("  note: capped entries are right-censored; their original documents may have been longer")
    print()
    print("percentiles (characters of extracted source text):")
    print(f"  min  {min(values):>10,}")
    for p in (25, 50, 75, 80, 90, 95, 99):
        print(f"  p{p:<2}  {percentile(values, p):>10,.0f}")
    print(f"  max  {max(values):>10,}")
    print(f"  mean {mean(values):>10,.0f}")


def print_histogram(values: list[int], width: int) -> None:
    counts = []
    for low, high, label in BINS:
        count = sum(1 for value in values if value >= low and (high is None or value <= high))
        counts.append((count, label))

    max_count = max(count for count, _ in counts) or 1
    print()
    print("distribution:")
    print(f"  {'bucket':>10} {'count':>6} {'share':>7}  histogram")
    for count, label in counts:
        bar = "#" * round(count / max_count * width)
        print(f"  {label:>10} {count:>6} {count / len(values):>7.1%}  {bar}")


def print_budget_coverage(values: list[int]) -> None:
    print()
    print("full-text coverage by character budget:")
    print("(~tokens assumes a rough average of 4 characters/token; actual technical text varies)")
    print(f"  {'chars':>10} {'~tokens':>9} {'sources fitting':>16} {'share':>8}")
    for budget in BUDGETS:
        fitting = sum(1 for value in values if value <= budget)
        approx_tokens = budget / APPROX_CHARS_PER_TOKEN
        print(f"  {budget:>10,} {approx_tokens:>9,.0f} {fitting:>16} {fitting / len(values):>8.1%}")


def write_histogram(values: list[int], output_path: Path, provider_capped: int) -> None:
    if output_path.suffix.lower() not in {".png", ".jpg", ".jpeg"}:
        raise SystemExit(f"Histogram output must end in .png, .jpg or .jpeg: {output_path}")

    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FuncFormatter

    output_path.parent.mkdir(parents=True, exist_ok=True)

    low, high = min(values), max(values)
    if low == high:
        bins = [low * 0.9, high * 1.1]
    else:
        log_low, log_high = math.log10(low), math.log10(high)
        bins = [10 ** (log_low + (log_high - log_low) * i / 32) for i in range(33)]

    fig, ax = plt.subplots(figsize=(10, 6))
    ax.hist(values, bins=bins, color="#3b82f6", edgecolor="white", linewidth=0.5)
    ax.set_xscale("log")
    ax.set_xlabel("extracted source text length, characters (log scale)")
    ax.set_ylabel("source count")
    ax.set_title(f"InFact v2 source text length distribution (n={len(values)})")
    ax.grid(axis="y", alpha=0.25)
    ax.xaxis.set_major_formatter(FuncFormatter(lambda value, _: f"{value / 1000:g}k" if value >= 1000 else f"{value:g}"))

    references = [
        (median(values), "median", "#111827"),
        (12_000, "current excerpt budget", "#dc2626"),
        (15_000, "AgentSearch extraction cap", "#f97316"),
        (60_000, "legacy Tavily raw-content cap", "#eab308"),
        (500_000, "~125k-token prompt", "#16a34a"),
    ]
    for value, label, color in references:
        if low <= value <= high:
            ax.axvline(value, color=color, linestyle="--", linewidth=1.2, alpha=0.85, label=label)
    ax.legend(loc="upper right")

    if provider_capped:
        ax.text(
            0.99,
            0.73,
            f"{provider_capped} entries hit a provider extraction cap;\ntheir full documents may be longer",
            transform=ax.transAxes,
            ha="right",
            va="top",
            fontsize=9,
            color="#9a3412",
        )

    fig.tight_layout()
    fig.savefig(output_path, dpi=160, bbox_inches="tight")
    plt.close(fig)


def main() -> None:
    args = parse_args()
    if not args.details_dir.exists():
        raise SystemExit(f"{args.details_dir} not found")

    values, zero_length, provider_capped, warnings = load_text_chars(args.details_dir)
    if not values:
        raise SystemExit(f"No positive text_chars entries found in {args.details_dir}")

    file_count = len(list(args.details_dir.glob("*.json")))
    print_summary(values, zero_length, provider_capped, file_count)
    print_histogram(values, max(1, args.bar_width))
    print_budget_coverage(values)

    histogram_output = args.histogram_output or args.details_dir.parent / "text-char-distribution.png"
    write_histogram(values, histogram_output, provider_capped)
    print(f"\nhistogram written to {histogram_output}")

    if warnings:
        print()
        print("warnings:")
        for warning in warnings:
            print(f"  {warning}")


if __name__ == "__main__":
    main()
