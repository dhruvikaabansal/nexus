"""
Scoring a review against known defects.

The scorer is deterministic: a defect counts as found if the review mentions
its file *and* enough of its marker terms. No second model is involved.

That is a deliberate trade. An LLM judge would score more accurately, but it
would make the benchmark non-reproducible, cost tokens on every run, and put a
language model in charge of grading a language model. A keyword scorer can be
read, argued with, and re-run offline for free.

It is also deliberately **conservative**: a review that identifies a defect in
words the markers don't anticipate is scored as a miss. So the numbers this
produces are a floor, not an estimate. Under-reporting is the right direction
to be wrong in — nobody was ever harmed by a benchmark that flattered them
less than they deserved.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from evals.cases import Defect, EvalCase


@dataclass(frozen=True)
class DefectResult:
    defect: Defect
    found: bool
    matched_markers: tuple[str, ...]


@dataclass(frozen=True)
class CaseResult:
    case: EvalCase
    review: str
    defect_results: tuple[DefectResult, ...]
    false_positive: bool

    @property
    def found_count(self) -> int:
        return sum(1 for r in self.defect_results if r.found)

    @property
    def total_count(self) -> int:
        return len(self.defect_results)


# Phrases a review uses when it is explicitly reporting nothing wrong. Needed
# so "no SQL injection risk here" is not scored as finding a SQL injection.
_NEGATIONS = (
    "no issues", "no problems", "nothing to flag", "no concerns",
    "looks good", "lgtm", "no changes required", "no defects",
    "safe to merge", "no action required",
)


def _normalise(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower())


def score_defect(review: str, defect: Defect) -> DefectResult:
    """
    Did this review find this defect?

    Requires the file to be named — a review that says "there might be an
    injection somewhere" has not located the bug and should not get credit.
    """
    text = _normalise(review)

    filename = defect.file.split("/")[-1].lower()
    if filename not in text and defect.file.lower() not in text:
        return DefectResult(defect=defect, found=False, matched_markers=())

    matched = tuple(m for m in defect.markers if m in text)
    found = len(matched) >= defect.min_markers
    return DefectResult(defect=defect, found=found, matched_markers=matched)


def looks_like_a_clean_verdict(review: str) -> bool:
    """Is the review saying, in substance, 'nothing wrong here'?"""
    text = _normalise(review)
    return any(phrase in text for phrase in _NEGATIONS)


def raises_an_alarm(review: str) -> bool:
    """
    Does any sentence claim a critical or security problem?

    Checked per sentence so that "no risk of security issues" is read as the
    all-clear it is, while an alarm elsewhere in the same review still counts.
    """
    for sentence in re.split(r"[.!?]\s|\n", review.lower()):
        alarmed = any(w in sentence for w in ("critical", "vulnerab", "security issue"))
        if alarmed and not re.search(r"\b(no|not|without|nor)\b", sentence):
            return True
    return False


def score_case(case: EvalCase, review: str) -> CaseResult:
    results = tuple(score_defect(review, d) for d in case.defects)

    # On a clean PR, a false positive is claiming a CRITICAL problem exists.
    # Style suggestions on clean code are fine; alarm is not.
    false_positive = False
    if case.is_clean:
        false_positive = raises_an_alarm(review) and not looks_like_a_clean_verdict(review)

    return CaseResult(
        case=case, review=review, defect_results=results, false_positive=false_positive
    )


@dataclass
class Report:
    results: list[CaseResult]

    @property
    def dirty(self) -> list[CaseResult]:
        return [r for r in self.results if not r.case.is_clean]

    @property
    def clean(self) -> list[CaseResult]:
        return [r for r in self.results if r.case.is_clean]

    @property
    def found(self) -> int:
        return sum(r.found_count for r in self.dirty)

    @property
    def total(self) -> int:
        return sum(r.total_count for r in self.dirty)

    @property
    def recall(self) -> float:
        return self.found / self.total if self.total else 0.0

    @property
    def false_positives(self) -> int:
        return sum(1 for r in self.clean if r.false_positive)

    def recall_by(self, attr: str) -> dict[str, tuple[int, int]]:
        """Recall grouped by an attribute of Defect, e.g. 'category'."""
        buckets: dict[str, list[int]] = {}
        for case_result in self.dirty:
            for dr in case_result.defect_results:
                key = str(getattr(dr.defect, attr))
                b = buckets.setdefault(key, [0, 0])
                b[1] += 1
                if dr.found:
                    b[0] += 1
        return {k: (v[0], v[1]) for k, v in sorted(buckets.items())}

    def context_split(self) -> dict[str, tuple[int, int]]:
        """
        Recall on defects visible in the diff vs those needing outside context.

        The second group is the interesting one. Spotting concatenated SQL only
        requires reading the diff. Spotting a missing auth dependency requires
        reading the project's conventions and noticing something *absent*.
        """
        buckets = {"visible in diff": [0, 0], "needs project context": [0, 0]}
        for case_result in self.dirty:
            for dr in case_result.defect_results:
                key = "needs project context" if dr.defect.needs_context else "visible in diff"
                buckets[key][1] += 1
                if dr.found:
                    buckets[key][0] += 1
        return {k: (v[0], v[1]) for k, v in buckets.items() if v[1]}
