"""
Writes a Markdown summary of the latest pipeline run for the notification comment.

The summary is built from the last line of ``data/state/run_log.jsonl``: the
status and records of each collector, the new and revised statistical series,
with the catalog entries that had no data or failed, the counts of the feeds
collector and the Claude tokens with an estimate of their cost. The
notification workflow posts it as a commit comment that mentions the
repository owner, so that GitHub sends an email.

Usage:
    python scripts/run_summary.py --run-log data/state/run_log.jsonl --output summary.md
        [--conclusion success] [--run-url URL] [--mention USER] [--not-before TIMESTAMP]
"""
import argparse
import json
import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Collectors that write vintages of statistical series
SERIES_COLLECTORS = ("ecb", "eurostat")
# List prices of the Claude API in USD per million tokens, as of December 2026; the output includes the thinking.
# Update them when the prices change or the pipeline uses another model.
# The Message Batches API costs BATCH_PRICE_FACTOR times the list prices.
BATCH_PRICE_FACTOR = 0.5
CLAUDE_PRICES_USD_PER_M: dict[str, dict[str, float]] = {
    "claude-sonnet-5-6": {"input_tokens": 2.00, "cache_write_tokens": 2.50, "cache_read_tokens": 0.10,
                          "output_tokens": 10.00},
}


def last_entry(run_log: Path, not_before: Optional[datetime] = None) -> Optional[dict[str, Any]]:
    """Returns the last entry of the run log.

    Args:
        run_log: Path of ``run_log.jsonl``.
        not_before: If given, an entry that started earlier belongs to a previous run and is ignored.

    Returns:
        Optional[dict[str, Any]]: The entry, or None if the file is missing or has no entry of this run.
    """
    if not run_log.exists():
        return None
    lines = [line for line in run_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines:
        return None
    entry = json.loads(lines[-1])
    if not_before is not None and datetime.fromisoformat(entry["started"]) < not_before:
        return None
    return entry


def _duration_minutes(entry: dict[str, Any]) -> Optional[float]:
    """Returns the duration of a run in minutes, or None if it has no end time."""
    if not entry.get("finished"):
        return None
    started = datetime.fromisoformat(entry["started"])
    finished = datetime.fromisoformat(entry["finished"])
    return (finished - started).total_seconds() / 60


def claude_cost(model: Optional[str], usage: dict[str, Any]) -> Optional[float]:
    """Estimates the cost of the Claude tokens of a run.

    Args:
        model: The Claude model id.
        usage: Token counts as written by the feeds collector; the output tokens include the thinking tokens.

    Returns:
        Optional[float]: The cost in USD, or None if no price is known for the model.
    """
    prices = CLAUDE_PRICES_USD_PER_M.get(model or "")
    if prices is None:
        return None
    return sum(usage.get(kind, 0) * price for kind, price in prices.items()) / 1_000_000


def annotation_cost(counters: dict[str, Any]) -> Optional[float]:
    """Estimates the cost of the annotation of a run, including the answers of the Message Batches API.

    Args:
        counters: The counters of the feeds collector.

    Returns:
        Optional[float]: The cost in USD, or None if no price is known for the model.
    """
    model = counters.get("annotation_model")
    cost = claude_cost(model, counters.get("annotation_usage") or {})
    batch_cost = claude_cost(model, counters.get("annotation_batch_usage") or {})
    return None if cost is None or batch_cost is None else cost + BATCH_PRICE_FACTOR * batch_cost


def build_summary(entry: Optional[dict[str, Any]], conclusion: str, run_url: Optional[str],
                  mention: Optional[str]) -> str:
    """Builds the Markdown of the notification.

    Args:
        entry: The run log entry of the run; None if the run wrote none.
        conclusion: Conclusion of the workflow run (success, failure, ...).
        run_url: URL of the workflow run.
        mention: GitHub user to mention, so that GitHub sends an email.

    Returns:
        str: The Markdown text.
    """
    greeting = f"@{mention} " if mention else ""
    lines = [f"{greeting}German sociodemographics pipeline: **{conclusion}**"]
    if run_url:
        lines.append(f"Workflow run: {run_url}")
    lines.append("")
    if entry is None:
        lines.append("The run wrote no run log entry; see the workflow log.")
        return "\n".join(lines) + "\n"

    duration = _duration_minutes(entry)
    lines.append(f"- **Mode:** {entry.get('mode')}")
    lines.append(f"- **Started:** {entry['started'][:16].replace('T', ' ')} UTC"
                 + (f", duration {duration:.0f} min" if duration is not None else ""))
    lines.append(f"- **HTTP requests:** {entry.get('requests', 0):,}")
    lines.extend(["", "| Collector | Status | Records |", "|---|---|---|"])
    collectors = entry.get("collectors", {})
    for name, outcome in collectors.items():
        records = ", ".join(f"{dataset} {count:,}" for dataset, count in outcome.get("records", {}).items())
        error = f" ({outcome['error']})" if outcome.get("error") else ""
        lines.append(f"| `{name}` | {outcome.get('status')}{error} | {records} |")

    series = [collectors.get(name, {}).get("counters", {}) for name in SERIES_COLLECTORS]
    if any(series):
        lines.extend(["", f"**Statistical series:** {sum(c.get('new', 0) for c in series):,} new and "
                          f"{sum(c.get('revised', 0) for c in series):,} revised series with "
                          f"{sum(c.get('values', 0) for c in series):,} values; "
                          f"{sum(c.get('unchanged_datasets', 0) for c in series):,} catalog entries skipped because "
                          f"their dataset is unchanged."])
        not_found = [name for c in series for name in c.get("not_found_entries", [])]
        failed = [text for c in series for text in c.get("failed_entries", [])]
        if not_found:
            lines.append("**Entries without data:** " + ", ".join(f"`{name}`" for name in not_found))
        if failed:
            lines.append("**Failed entries:** " + "; ".join(failed))
    counters = collectors.get("feeds", {}).get("counters", {})
    if counters:
        lines.extend(["", f"**Feeds:** {counters.get('items_new', 0):,} new items from "
                          f"{counters.get('sources_ok', 0)} sources; {counters.get('annotated', 0):,} annotated, "
                          f"{counters.get('beyond_cap', 0) + counters.get('not_annotated', 0):,} stored without labels."])
    usage = counters.get("annotation_usage")
    if usage:
        model = counters.get("annotation_model")
        cost = annotation_cost(counters)
        cost_text = (f"estimated cost ${cost:.2f} at the prices of {model}" if cost is not None
                     else f"no price known for {model}")
        batch = counters.get("annotation_batch_usage") or {}
        total = {kind: usage.get(kind, 0) + batch.get(kind, 0) for kind in (*usage, *batch)}
        read = sum(total.get(kind, 0) for kind in ("input_tokens", "cache_write_tokens", "cache_read_tokens"))
        lines.append(f"**Claude:** {total.get('calls', 0)} calls, {batch.get('calls', 0)} of them in message batches at "
                     f"half price; {read:,} input tokens ({total.get('cache_read_tokens', 0):,} from the cache) and "
                     f"{total.get('output_tokens', 0):,} output tokens ({total.get('thinking_tokens', 0):,} for "
                     f"thinking); {cost_text}.")
    elif counters.get("annotation"):
        lines.append(f"**Claude:** {counters['annotation']}.")
    return "\n".join(lines) + "\n"


def parse_args(argv: Optional[list[str]]) -> argparse.Namespace:
    """Parses the command-line arguments.

    Args:
        argv: Arguments without the program name; None reads ``sys.argv``.

    Returns:
        argparse.Namespace: The parsed arguments.
    """
    parser = argparse.ArgumentParser(description="Writes a Markdown summary of the latest pipeline run.")
    parser.add_argument("--run-log", type=Path, required=True, help="path of run_log.jsonl")
    parser.add_argument("--output", type=Path, required=True, help="path of the Markdown file to write")
    parser.add_argument("--conclusion", default="completed", help="conclusion of the workflow run")
    parser.add_argument("--run-url", help="URL of the workflow run")
    parser.add_argument("--mention", help="GitHub user to mention")
    parser.add_argument("--not-before", type=datetime.fromisoformat,
                        help="start of the workflow run (ISO 8601); older run log entries are ignored")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    """Writes the summary file.

    Args:
        argv: Arguments without the program name; None reads ``sys.argv``.

    Returns:
        int: 0 on success, 1 if the run log cannot be read.
    """
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(name)s - %(message)s")
    args = parse_args(argv)
    try:
        entry = last_entry(args.run_log, args.not_before)
    except (ValueError, KeyError) as e:
        logger.error("Run log %s cannot be read: %s", args.run_log, e)
        return 1
    args.output.write_text(build_summary(entry, args.conclusion, args.run_url, args.mention), encoding="utf-8")
    logger.info("Summary written to %s.", args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
