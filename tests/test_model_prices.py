import pytest

from src.config.model_prices import PRICES, cost_usd, inference_config, price_for

HAIKU = "us.anthropic.claude-haiku-4-5-20251001-v1:0"


def test_haiku_cost_matches_the_price_used_since_day_3():
    assert cost_usd(HAIKU, 3000, 400) == round(3000 / 1e6 * 1.00 + 400 / 1e6 * 5.00, 6)


def test_kimi_routes_have_their_own_prices():
    assert price_for("us.moonshotai.kimi-k3.1").usd_per_m_output == 22.00
    assert price_for("global.moonshotai.kimi-k3.1").usd_per_m_output == 20.00


def test_unknown_model_raises_instead_of_guessing():
    with pytest.raises(KeyError):
        cost_usd("some.unknown-model", 1, 1)


def test_every_price_has_a_date_and_source():
    assert all(p.checked and p.source for p in PRICES.values())


def test_temperature_left_out_only_for_models_that_reject_it():
    assert inference_config(HAIKU, 4000) == {"maxTokens": 4000, "temperature": 0}
    assert inference_config("amazon.nova-pro-v1:0", 2000) == {"maxTokens": 2000, "temperature": 0}
    assert inference_config("us.moonshotai.kimi-k3.1", 4000) == {"maxTokens": 4000}


def test_cache_tokens_priced_separately_for_kimi_us():
    # 43 uncached + 2229 cache read + 0 write + 492 output (the 2026-12-10 diagnostic call's usage)
    expected = round(43 / 1e6 * 4.40 + 2229 / 1e6 * 0.22 + 492 / 1e6 * 22.00, 6)
    assert cost_usd("us.moonshotai.kimi-k3.1", 43, 492, 2229, 0) == expected
    assert cost_usd("us.moonshotai.kimi-k3.1", 0, 0, 0, 1_000_000) == 5.50


def test_cache_tokens_without_a_cache_price_raise():
    with pytest.raises(ValueError):
        cost_usd(HAIKU, 100, 10, cache_read_tokens=50)
    assert cost_usd(HAIKU, 100, 10, 0, 0) == cost_usd(HAIKU, 100, 10)
