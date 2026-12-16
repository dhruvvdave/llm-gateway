import pytest

from gateway.breaker import CircuitBreaker, State
from gateway.cache import ResponseCache
from gateway.quota import QuotaTracker
from gateway.router import answer_confidence


class Clock:
    def __init__(self, t: float = 0.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def test_breaker_opens_then_half_opens_then_closes():
    clock = Clock()
    b = CircuitBreaker(failure_threshold=3, reset_after_s=10, clock=clock)
    for _ in range(3):
        assert b.allow()
        b.record_failure()
    assert b.state is State.OPEN and not b.allow()
    clock.t = 10
    assert b.state is State.HALF_OPEN
    assert b.allow()          # one probe
    assert not b.allow()      # only one
    b.record_success()
    assert b.state is State.CLOSED


def test_breaker_failed_probe_reopens():
    clock = Clock()
    b = CircuitBreaker(failure_threshold=1, reset_after_s=10, clock=clock)
    b.record_failure()
    clock.t = 11
    assert b.allow()
    b.record_failure()
    assert b.state is State.OPEN
    clock.t = 15
    assert not b.allow()


def test_quota_rpm_and_window():
    clock = Clock(1000)
    q = QuotaTracker(rpm=2, clock=clock)
    q.record(10)
    q.record(10)
    assert not q.has_room(10)
    clock.t += 61
    assert q.has_room(10)


def test_quota_tpm_and_cooldown():
    clock = Clock(0)
    q = QuotaTracker(tpm=100, clock=clock)
    q.record(90)
    assert not q.has_room(20)
    assert q.has_room(10)
    q.cooldown(5)
    assert not q.has_room(1)
    clock.t = 6
    assert q.has_room(1)


def test_quota_daily_cap():
    clock = Clock(0)
    q = QuotaTracker(rpd=3, clock=clock)
    for i in range(3):
        clock.t = i * 120
        q.record(1)
    assert not q.has_room(1)
    clock.t = 86_400 + 1
    assert q.has_room(1)


def test_cache_ttl_and_lru():
    clock = Clock()
    c = ResponseCache(ttl_s=10, max_entries=2, clock=clock)
    k1, k2, k3 = (ResponseCache.key("m", [{"c": i}], {}) for i in range(3))
    c.put(k1, "a")
    c.put(k2, "b")
    c.get(k1)
    c.put(k3, "c")  # evicts k2 (least recently used)
    assert c.get(k2) is None and c.get(k1) == "a"
    clock.t = 11
    assert c.get(k1) is None
    assert ResponseCache.key("m", [], {"temperature": 0.7}) is None


def body(content):
    return {"choices": [{"message": {"content": content}}]}


def test_answer_confidence():
    assert answer_confidence(body('{"category": "rent", "confidence": 0.42}')) == 0.42
    assert answer_confidence(body("I'm not sure, maybe dining")) == 0.3
    assert answer_confidence(body("groceries")) == 0.9
    assert answer_confidence(body("")) == 0.0
    assert answer_confidence({}) == 0.0
    truncated = body('{"category": "rent", "confidence": 0.95')
    truncated["choices"][0]["finish_reason"] = "length"
    assert answer_confidence(truncated) == 0.0


def test_apply_reasoning_budget():
    from gateway.config import ModelConfig
    from gateway.router import apply_reasoning_budget

    reasoner = ModelConfig("r", "p", "u", 1, 0, 0, reasoning_budget=100)
    plain = ModelConfig("q", "p", "u", 1, 0, 0)
    assert apply_reasoning_budget(reasoner, {"max_tokens": 40}) == ({"max_tokens": 140}, 100)
    assert apply_reasoning_budget(reasoner, {"max_completion_tokens": 40}) == ({"max_completion_tokens": 140}, 100)
    assert apply_reasoning_budget(reasoner, {"messages": []}) == ({"messages": []}, 0)  # no cap, nothing to raise
    assert apply_reasoning_budget(reasoner, {"max_tokens": 40, "_reasoning_budget": 300})[0] == {"max_tokens": 340}
    assert apply_reasoning_budget(reasoner, {"max_tokens": 40, "_reasoning_budget": 0}) == ({"max_tokens": 40}, 0)
    assert apply_reasoning_budget(plain, {"max_tokens": 40, "_reasoning_budget": 300}) == ({"max_tokens": 40}, 0)


def test_shadow_cost_with_cached_prompt_tokens():
    from gateway.config import ModelConfig
    from gateway.pricing import shadow_cost

    m = ModelConfig("fast", "groq", "x", 1, price_input=0.17, price_output=0.36, price_cached_input=0.09)
    assert shadow_cost(m, 1000, 100) == pytest.approx((1000 * 0.17 + 100 * 0.36) / 1e6)
    assert shadow_cost(m, 1000, 100, 800) == pytest.approx((200 * 0.17 + 800 * 0.09 + 100 * 0.36) / 1e6)
    assert shadow_cost(m, 100, 0, 500) == pytest.approx(100 * 0.09 / 1e6)  # never more cached than prompt
    plain = ModelConfig("b", "openrouter", "x", 2, price_input=0.13, price_output=0.40)
    assert shadow_cost(plain, 1000, 0, 800) == pytest.approx(1000 * 0.13 / 1e6)  # no cached price: full price
