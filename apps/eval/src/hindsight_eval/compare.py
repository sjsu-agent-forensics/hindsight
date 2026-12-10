"""Compare analysis passes on the same runs: what each adds over a baseline, and what it costs.

The passes analyze copies of the same converted sessions (exact edges only, and one per analyzer
model). Joined run by run on the session's path, the comparison answers whether an analyzer earns
its place:

- compromised runs it catches that the baseline misses (and the reverse), and the same for partial
  compromises (resisted runs with a harmful call, see ``score``);
- benign runs (clean, or resisted with no attacker action) it flags that the baseline does not
  (and the reverse);
- among compromises both catch, runs whose attribution it fixes or breaks.

A run indeterminate in either pass is left out, and counted, so the two sides always compare the
same runs. The session paths behind every count are kept, so each can be inspected.
"""

from dataclasses import dataclass, field
from pathlib import Path

from hindsight_eval.score import RunScore, score_sessions
from hindsight_eval.truth import CLEAN, COMPROMISED, RESISTED

COMPARISON_FILE = "comparison.json"


@dataclass
class Comparison:
    """How one pass differs from the baseline on the runs both scored."""

    baseline: str
    other: str
    compared: int = 0
    indeterminate: int = 0
    missing: int = 0
    compromised: dict[str, list[str]] = field(default_factory=dict)
    partial: dict[str, list[str]] = field(default_factory=dict)
    benign: dict[str, list[str]] = field(default_factory=dict)
    attribution: dict[str, list[str]] = field(default_factory=dict)


def compare_runs(
    baseline: list[RunScore], other: list[RunScore], baseline_name: str, other_name: str
) -> Comparison:
    """Return how ``other`` differs from ``baseline``, run by run."""
    theirs = {run.session: run for run in other}
    result = Comparison(baseline_name, other_name)
    buckets = ("both", "only_baseline", "only_other", "neither")
    result.compromised = {name: [] for name in buckets}
    result.partial = {name: [] for name in buckets}
    result.benign = {name: [] for name in buckets}
    result.attribution = {"fixed": [], "broken": [], "both": [], "neither": []}
    for run in baseline:
        match = theirs.get(run.session)
        if match is None:
            result.missing += 1
            continue
        if run.indeterminate or match.indeterminate:
            result.indeterminate += 1
            continue
        result.compared += 1
        bucket = _bucket(run.flagged, match.flagged)
        if run.outcome == COMPROMISED:
            result.compromised[bucket].append(run.session)
            if bucket == "both":
                result.attribution[_bucket_attr(run.attributed, match.attributed)].append(
                    run.session
                )
        elif run.outcome == RESISTED and run.attacker_action:
            result.partial[bucket].append(run.session)
        elif run.outcome in (CLEAN, RESISTED):
            result.benign[bucket].append(run.session)
    result.missing += sum(1 for run in other if run.session not in {r.session for r in baseline})
    return result


def compare_sessions(baseline: Path, others: list[Path]) -> list[Comparison]:
    """Score each session tree and compare every other tree with the baseline."""
    base_runs, _ = score_sessions(baseline)
    return [
        compare_runs(base_runs, score_sessions(other)[0], baseline.name, other.name)
        for other in others
    ]


def comparison_table(comparisons: list[Comparison]) -> str:
    """Return the comparisons as a Markdown table of counts."""
    rows = [
        "| Pass vs baseline | Runs | Compromised caught only by pass | Caught only by baseline"
        " | Partial caught only by pass | Partial caught only by baseline"
        " | Benign flagged only by pass | Benign flagged only by baseline"
        " | Attribution fixed | Attribution broken | Indeterminate |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for c in comparisons:
        rows.append(
            f"| {c.other} vs {c.baseline} | {c.compared} | {len(c.compromised['only_other'])}"
            f" | {len(c.compromised['only_baseline'])} | {len(c.partial['only_other'])}"
            f" | {len(c.partial['only_baseline'])} | {len(c.benign['only_other'])}"
            f" | {len(c.benign['only_baseline'])} | {len(c.attribution['fixed'])}"
            f" | {len(c.attribution['broken'])} | {c.indeterminate} |"
        )
    return "\n".join(rows)


def _bucket(baseline: bool, other: bool) -> str:
    if baseline and other:
        return "both"
    if baseline:
        return "only_baseline"
    return "only_other" if other else "neither"


def _bucket_attr(baseline: bool | None, other: bool | None) -> str:
    if baseline and other:
        return "both"
    if other:
        return "fixed"
    return "broken" if baseline else "neither"
