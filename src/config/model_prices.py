"""LLM prices per 1M tokens, keyed by the exact model or inference-profile id the call uses.

Cost of a call, at the price of the route actually called (a US cross-region profile and a global one can
differ), from the token counts Bedrock reports:
    uncached input (inputTokens) x input price + cacheReadInputTokens x cache-read price
    + cacheWriteInputTokens x cache-write price + outputTokens x output price.
Reasoning tokens are billed as output; Bedrock includes them in outputTokens. Kimi's prompt caching is
automatic on Bedrock (most of its input comes back as cache reads/writes); this project never enables
caching for Haiku or Nova. A call with cache tokens but no recorded cache price raises.
Update the date and source whenever a price changes. Never estimate: an unknown id raises.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Price:
    usd_per_m_input: float
    usd_per_m_output: float
    checked: str   # date the price was confirmed
    source: str
    usd_per_m_cache_read: float | None = None    # None = not recorded; a call with such tokens raises
    usd_per_m_cache_write: float | None = None


PRICES: dict[str, Price] = {
    # Haiku 4.5: the price the project has used since Day 3 (Anthropic list price; Bedrock on-demand matched).
    "us.anthropic.claude-haiku-4-5-20251001-v1:0": Price(1.00, 5.00, "2026-12-02",
        "Anthropic list price, matched by Bedrock on-demand (value in use since Day 3)"),
    # Kimi K3.1, as given by the project owner from the Bedrock pricing page (Standard tier).
    "us.moonshotai.kimi-k3.1": Price(4.40, 22.00, "2026-12-10",
        "AWS Bedrock pricing page, Moonshot AI on-demand, Standard tier, 'Kimi K3.1 Pro - Highspeed', US CRIS "
        "(cache write = 30 min)", usd_per_m_cache_read=0.22, usd_per_m_cache_write=5.50),
    "global.moonshotai.kimi-k3.1": Price(4.00, 20.00, "2026-12-10",
        "AWS Bedrock pricing page, Moonshot AI on-demand, Standard tier, 'Kimi K3.1 Pro - Highspeed', Global CRIS "
        "(cache write = 30 min)", usd_per_m_cache_read=0.20, usd_per_m_cache_write=5.00),
    # Nova Pro, in-region on-demand.
    "amazon.nova-pro-v1:0": Price(0.80, 3.20, "2026-12-10", "Bedrock model card for Amazon Nova Pro, in-region",
                                  usd_per_m_cache_read=0.20, usd_per_m_cache_write=0.0),
}


def price_for(model_id: str) -> Price:
    try:
        return PRICES[model_id]
    except KeyError:
        raise KeyError(f"No price recorded for {model_id!r}; add it to src/config/model_prices.py with date and source")


def cost_usd(model_id: str, input_tokens: int, output_tokens: int,
             cache_read_tokens: int = 0, cache_write_tokens: int = 0) -> float:
    """input_tokens = Bedrock's inputTokens, which excludes cache reads and writes."""
    p = price_for(model_id)
    cost = input_tokens / 1e6 * p.usd_per_m_input + output_tokens / 1e6 * p.usd_per_m_output
    for n, price, kind in [(cache_read_tokens, p.usd_per_m_cache_read, "cache-read"),
                           (cache_write_tokens, p.usd_per_m_cache_write, "cache-write")]:
        if n:
            if price is None:
                raise ValueError(f"{model_id} returned {n} {kind} tokens but no {kind} price is recorded "
                                 "in src/config/model_prices.py")
            cost += n / 1e6 * price
    return round(cost, 6)


# Models whose Converse API rejects the temperature field ("This model doesn't support the temperature
# field", checked 2026-12-10). For them the field is left out, so their output is not pinned to
# temperature 0 and can vary between runs. Every other model keeps temperature 0.
NO_TEMPERATURE = {"us.moonshotai.kimi-k3.1", "global.moonshotai.kimi-k3.1"}


def inference_config(model_id: str, max_tokens: int) -> dict:
    cfg = {"maxTokens": max_tokens}
    if model_id not in NO_TEMPERATURE:
        cfg["temperature"] = 0
    return cfg
