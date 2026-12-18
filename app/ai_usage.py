from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from .database import SessionLocal
from .models import AiUsageEvent


logger = logging.getLogger(__name__)

# Gemini Developer API standard paid-tier prices published for gemini-3.5-flash.
# Values are USD per one million tokens. Each event stores the computed amount,
# so later price changes do not rewrite historical estimates.
MODEL_PRICES_USD_PER_MILLION: dict[str, tuple[float, float]] = {
    "gemini-3.5-flash": (1.50, 9.00),
}


@dataclass(frozen=True)
class AiUsageRecord:
    provider: str
    model: str
    operation: str
    successful: bool
    attempt_count: int
    retry_count: int
    latency_ms: int
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    error_code: str | None = None


def extract_usage(payload: dict[str, Any]) -> tuple[int | None, int | None, int | None]:
    """Read both OpenAI-compatible and native Gemini usage shapes."""
    usage = payload.get("usage")
    if isinstance(usage, dict):
        input_tokens = _non_negative_int(usage.get("prompt_tokens"))
        output_tokens = _non_negative_int(usage.get("completion_tokens"))
        total_tokens = _non_negative_int(usage.get("total_tokens"))
        output_tokens = _billable_output_tokens(input_tokens, output_tokens, total_tokens)
        if any(value is not None for value in (input_tokens, output_tokens, total_tokens)):
            return input_tokens, output_tokens, total_tokens
    usage = payload.get("usageMetadata")
    if isinstance(usage, dict):
        input_tokens = _non_negative_int(usage.get("promptTokenCount"))
        candidate_tokens = _non_negative_int(usage.get("candidatesTokenCount"))
        thought_tokens = _non_negative_int(usage.get("thoughtsTokenCount"))
        output_tokens = None
        if candidate_tokens is not None or thought_tokens is not None:
            output_tokens = (candidate_tokens or 0) + (thought_tokens or 0)
        total_tokens = _non_negative_int(usage.get("totalTokenCount"))
        output_tokens = _billable_output_tokens(input_tokens, output_tokens, total_tokens)
        return input_tokens, output_tokens, total_tokens
    return None, None, None


def _billable_output_tokens(
    input_tokens: int | None,
    reported_output_tokens: int | None,
    total_tokens: int | None,
) -> int | None:
    """Include Gemini thinking tokens that are billed at the output-token rate.

    Gemini's OpenAI-compatible response currently exposes thinking tokens only
    through ``total_tokens``. The native response may expose
    ``thoughtsTokenCount`` separately. Taking the larger value preserves normal
    non-thinking responses while preventing the estimate from understating a
    thinking model's billable output.
    """
    if input_tokens is None or total_tokens is None or total_tokens < input_tokens:
        return reported_output_tokens
    inferred_output_tokens = total_tokens - input_tokens
    if reported_output_tokens is None:
        return inferred_output_tokens
    return max(reported_output_tokens, inferred_output_tokens)


def estimated_cost_microusd(
    model: str,
    input_tokens: int | None,
    output_tokens: int | None,
) -> int | None:
    prices = MODEL_PRICES_USD_PER_MILLION.get(model)
    if prices is None or input_tokens is None or output_tokens is None:
        return None
    input_price, output_price = prices
    # USD/token * 1,000,000 microUSD/USD cancels the per-million denominator.
    return max(0, round(input_tokens * input_price + output_tokens * output_price))


def record_ai_usage(record: AiUsageRecord) -> None:
    """Best-effort independent transaction; telemetry can never block AI work."""
    try:
        with SessionLocal() as db:
            db.add(
                AiUsageEvent(
                    provider=record.provider[:32],
                    model=record.model[:120],
                    operation=record.operation[:48],
                    successful=record.successful,
                    attempt_count=max(1, record.attempt_count),
                    retry_count=max(0, record.retry_count),
                    latency_ms=max(0, record.latency_ms),
                    input_tokens=record.input_tokens,
                    output_tokens=record.output_tokens,
                    total_tokens=record.total_tokens,
                    estimated_cost_microusd=estimated_cost_microusd(
                        record.model,
                        record.input_tokens,
                        record.output_tokens,
                    ),
                    error_code=(record.error_code or "")[:64] or None,
                )
            )
            db.commit()
    except Exception:
        logger.exception("AI usage telemetry could not be recorded")


def _non_negative_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None
