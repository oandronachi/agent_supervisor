"""Review modes + verdict parsing.

Finalization requires an independent review. Preferred review is CROSS-VENDOR: Claude reviews a
Codex implementation, or Codex reviews a Claude implementation. The reviewer must be a different
vendor than the implementer.

If only one vendor is available, the default is `blocked: independent-review-unavailable`. With
`allow_degraded_review: true`, the runner may launch a fresh SAME-vendor reviewer session (no
conversation continuation) and durably stamp `review_mode: degraded-same-vendor` in the ledger,
command-center review row, final summary, and progress notice.

A reviewer writes a verdict (in `<drop-box>/review.json`): `approved` or `rework`, with a reason,
`artifact_ptr`, and `clause_ptr`. Rework reasons are exactly the four in
`command_center.REWORK_REASONS`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple

from .command_center import REWORK_REASONS

# Review-mode tags (durably stamped).
MODE_CROSS_VENDOR = "cross-vendor"
MODE_DEGRADED_SAME_VENDOR = "degraded-same-vendor"
MODE_SELF_REVIEW = "rotation-self-review"   # the implementer reviewing its own work on a later turn
BLOCKED_NO_INDEPENDENT = "independent-review-unavailable"


@dataclass
class ReviewVerdict:
    approved: bool
    reason: Optional[str]
    artifact_ptr: Optional[str]
    clause_ptr: Optional[str]
    notes: str = ""
    mode: str = MODE_CROSS_VENDOR
    well_formed: bool = True
    proposed_resolution: str = ""


def select_reviewer(cfg, implementer_name: str, weight_of, exclude=(), choose=None, hard_independence=True) -> Tuple[Optional[str], str]:
    """Choose a reviewer for a package implemented by `implementer_name`. Returns
    (reviewer_agent_name, mode).

    Review #1 (no prior approvals -> `exclude` empty) MUST be an independent CROSS-VENDOR reviewer.
    For subsequent approvals the reviewers TAKE TURNS: the next reviewer-capable agent not yet used
    in this approval streak is chosen, INCLUDING the implementer itself (e.g. codex implements,
    claude reviews, codex reviews) -- a self-review is tagged `MODE_SELF_REVIEW`. Only once every
    agent has reviewed does it cycle back to an independent cross-vendor reviewer. If no independent
    reviewer exists for review #1, the existing degraded behavior applies (or blocked).

    Among the eligible candidates at each step the reviewer is picked by `choose(names) -> name`,
    which the runner wires to the SAME D'Hondt ratio used for implementer turns (by review-turn
    usage), so review turns follow --codex-ratio/--claude-ratio wherever the cross-vendor + rotation
    rules leave a choice. `choose` defaults to the first eligible name. `weight_of(name)` returns an
    agent's scheduling weight (0 == excluded)."""
    impl = cfg.agent(implementer_name)
    excl = set(exclude or ())
    reviewers = [a for a in cfg.agents_with_role("reviewer") if weight_of(a.name) > 0]
    by_name = {a.name: a for a in reviewers}
    choose = choose or (lambda names: names[0] if names else None)

    def _pick(pred):
        names = [a.name for a in reviewers if pred(a)]
        return choose(names) if names else None

    def _mode(name):
        if name == implementer_name:
            return MODE_SELF_REVIEW
        return MODE_CROSS_VENDOR if by_name[name].vendor != impl.vendor else MODE_DEGRADED_SAME_VENDOR

    if not hard_independence:
        # Global call-ratio mode (ratio_scope='all'): the ratio (via `choose`) DOMINATES. Independence
        # and rotation are only soft tiebreaks expressed through the candidate ORDER (preferred first),
        # so a heavily skewed ratio may self-review rather than spend a turn on the other vendor.
        order, seen = [], set()

        def _add(pred):
            for a in reviewers:
                if a.name not in seen and pred(a):
                    seen.add(a.name)
                    order.append(a.name)

        _add(lambda x: x.vendor != impl.vendor and x.name != implementer_name and x.name not in excl)
        _add(lambda x: x.name not in excl)
        _add(lambda x: x.vendor != impl.vendor and x.name != implementer_name)
        _add(lambda x: True)
        name = choose(order)
        if name:
            return name, _mode(name)
        if cfg.allow_degraded_review:
            return implementer_name, MODE_DEGRADED_SAME_VENDOR
        return None, BLOCKED_NO_INDEPENDENT

    # A fresh independent cross-vendor reviewer is always preferred -- and is the ONLY thing allowed
    # for review #1, since `exclude` is empty then -- distributed by the ratio among eligible vendors.
    name = _pick(lambda x: x.vendor != impl.vendor and x.name != implementer_name and x.name not in excl)
    if name:
        return name, MODE_CROSS_VENDOR

    if excl:
        # Subsequent approvals: rotate to the next agent not yet used this streak (incl. the
        # implementer), chosen by the ratio among the unused.
        name = _pick(lambda x: x.name not in excl)
        if name:
            return name, _mode(name)
        # Everyone has reviewed once -> cycle back to an independent reviewer (never the implementer).
        name = _pick(lambda x: x.vendor != impl.vendor and x.name != implementer_name)
        if name:
            return name, MODE_CROSS_VENDOR

    # No independent reviewer for review #1 -> existing degraded behavior.
    if cfg.allow_degraded_review:
        name = (_pick(lambda x: x.name != implementer_name and x.name not in excl)
                or _pick(lambda x: x.name != implementer_name))
        if name:
            return name, MODE_DEGRADED_SAME_VENDOR
        return implementer_name, MODE_DEGRADED_SAME_VENDOR
    return None, BLOCKED_NO_INDEPENDENT


_APPROVE_TOKENS = ("approved", "approve", "ok", "pass", "lgtm")
_REWORK_TOKENS = ("rework", "reject", "rejected", "request-changes", "request_changes", "changes",
                  "needs-work", "needs_work", "fail", "failed", "block", "blocked", "denied")


def parse_verdict(review: Optional[dict], mode: str = MODE_CROSS_VENDOR) -> ReviewVerdict:
    """Parse a reviewer's review.json into a ReviewVerdict. `well_formed` is False when the reviewer
    produced NO recognizable verdict token (missing/garbled review.json); the runner treats that as a
    REVIEW FAULT (re-review) rather than a rework. A recognized rework verdict whose reason is out of
    set is still normalized to `review-finding`."""
    if not review:
        return ReviewVerdict(False, "review-finding", None, None,
                             notes="no review.json produced", mode=mode, well_formed=False)
    verdict = str(review.get("verdict", "")).strip().lower()
    approved = verdict in _APPROVE_TOKENS
    well_formed = approved or verdict in _REWORK_TOKENS or "rework" in verdict or "reject" in verdict
    reason = review.get("reason")
    reason = str(reason).strip() if reason else None
    if not approved and reason not in REWORK_REASONS:
        reason = "review-finding"
    if approved:
        reason = None
    return ReviewVerdict(
        approved=approved,
        reason=reason,
        artifact_ptr=(str(review["artifact_ptr"]).strip() if review.get("artifact_ptr") else None),
        clause_ptr=(str(review["clause_ptr"]).strip() if review.get("clause_ptr") else None),
        notes=str(review.get("notes", ""))[:8000],
        mode=mode,
        well_formed=well_formed,
        proposed_resolution=str(review.get("proposed_resolution", "") or "").strip()[:8000],
    )
