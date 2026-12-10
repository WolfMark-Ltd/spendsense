"""One shared billing-aware expenditure calculation.

Expenditure is money spent on inference — a different question from the
undiscounted API-equivalent valuation, which stays an independent measure.

Precedence for one call:

1. Subscription-included usage: no additional inference expenditure ($0) —
   the membership already paid for it.
2. A reported provider debit, when one is recorded.
3. The provider's applicable effective rates (its own billed rates —
   purchased API credits are real expenditure as they are consumed).
4. The verified applicable catalogue rate (a catalogue-priced provider's
   public API price).
5. No basis at all — the call stays unmeasured, never fabricated as zero.

A genuinely free promotional tier is distinguished from purchased credits
by its own explicit zero rates in the provider's rows: a $0.00 expenditure
there is a measured zero, while purchased credits bill at their discounted
effective rates. An account with no configured billing profile is never
assumed metered for cash-impact purposes — its expenditure is an estimate
carrying its basis, and its incremental cash stays unknown.
"""
from __future__ import annotations

from typing import Any, Mapping, Optional

#: Outcomes recorded for an attempt that produced no usable response.
FAILED_OUTCOMES = frozenset({"failed", "error", "call_failed"})


def zero_usage(failed: bool, tokens: int, usage_reported: Any = None) -> bool:
    try:
        reported = int(usage_reported) == 1
    except (TypeError, ValueError, OverflowError):
        reported = False
    try:
        has_tokens = int(tokens or 0) > 0
    except (TypeError, ValueError, OverflowError):
        return False
    return bool(failed) and reported and not has_tokens


def zero_usage_row(row: Mapping[str, Any]) -> bool:
    """The same rule for an aggregated row, which carries its outcome."""
    failed = bool(row.get("_failure")) or str(row.get("outcome") or "") in FAILED_OUTCOMES
    usage_reported = row.get("_usage_reported")
    if usage_reported is None:
        usage_reported = row.get("usage_reported")
    usage_tokens = row.get("_usage_tokens")
    if usage_tokens is None:
        values = (row.get(key) for key in (
            "_tokens", "_input", "_output", "_cache_read", "_cache_write",
            "_reasoning", "_prompt", "_total", "input_tokens", "output_tokens",
            "cache_read_tokens", "cache_write_tokens", "reasoning_tokens",
            "prompt_tokens", "total_tokens"))
        token_counts = []
        for value in values:
            try:
                token_counts.append(max(0, int(value or 0)))
            except (TypeError, ValueError, OverflowError):
                continue
        usage_tokens = max(token_counts, default=0)
    return zero_usage(failed, usage_tokens, usage_reported)


def call_expenditure(*, billing_class: str = "unknown", reported_usd: Optional[float] = None,
                     native_effective_usd: Optional[float] = None,
                     catalogue_usd: Optional[float] = None, failed: bool = False,
                     tokens: int = 0, usage_reported: Any = None
                     ) -> tuple[Optional[float], str]:
    """One billing-aware expenditure result for a call: ``(usd, basis)``."""
    if billing_class == "included":
        return 0.0, "included"
    if reported_usd is not None:
        return reported_usd, "reported"
    if native_effective_usd is not None:
        return native_effective_usd, "effective"
    if catalogue_usd is not None:
        return catalogue_usd, "catalogue"
    if zero_usage(failed, tokens, usage_reported):
        return 0.0, "zero_usage"
    return None, "unpriced"
