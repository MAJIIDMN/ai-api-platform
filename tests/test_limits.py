from concurrent.futures import ThreadPoolExecutor

import pytest

from apiplatform.contracts import Limits
from apiplatform.core.errors import ApiError
from apiplatform.limits import LimitStore

DAYS_LEFT_IN_DECEMBER = 16.5 * 86_400  # the test clock starts on 15 December at noon


@pytest.fixture
def url(tmp_path):
    return f"sqlite:///{tmp_path}/limits.db"


@pytest.fixture
def store(url, clock):
    store = LimitStore(url, clock=clock)
    yield store
    store.close()


def limits(requests=1_000, tokens=1_000_000, monthly=1_000_000):
    return Limits(requests_per_min=requests, tokens_per_min=tokens, monthly_tokens=monthly)


def refused(store, name, limit, tokens=1, **kwargs):
    with pytest.raises(ApiError) as e:
        store.admit(name, "ten_a", limit, tokens, **kwargs)
    return e.value


def test_requests_over_the_minute_limit_get_a_429_that_says_when_to_retry(store, clock):
    limit = limits(requests=2)
    assert store.admit("r1", "ten_a", limit, 1)["X-RateLimit-Remaining-Requests"] == "1"
    store.admit("r2", "ten_a", limit, 1)
    error = refused(store, "r3", limit)
    assert (error.status, error.code) == (429, "rate_limit_exceeded")
    assert error.headers["Retry-After"] == "30"
    assert error.headers["X-RateLimit-Limit-Requests"] == "2"
    assert error.headers["X-RateLimit-Remaining-Requests"] == "0"
    clock.tick(30)
    store.admit("r4", "ten_a", limit, 1)


def test_token_reservations_are_corrected_to_what_was_used(store):
    limit = limits(tokens=100)
    store.admit("r1", "ten_a", limit, 90)
    assert refused(store, "r2", limit, 20).headers["Retry-After"] == "6"
    store.settle("r1", used_tokens=30)
    headers = store.admit("r3", "ten_a", limit, 20)
    assert headers["X-RateLimit-Remaining-Tokens"] == "50"


def test_a_request_that_can_never_fit_is_not_a_429(store):
    error = refused(store, "r1", limits(tokens=100), 101)
    assert (error.status, error.code) == (400, "request_too_large")


def test_the_quota_holds_until_the_month_ends(store, clock):
    limit = limits(monthly=100)
    store.admit("r1", "ten_a", limit, 100)
    store.settle("r1", used_tokens=95)
    error = refused(store, "r2", limit, 6)
    assert (error.status, error.code) == (429, "quota_exceeded")
    assert float(error.headers["Retry-After"]) == DAYS_LEFT_IN_DECEMBER
    assert error.headers["X-RateLimit-Remaining-Quota"] == "5"
    assert store.quota("ten_a").used == 95
    clock.tick(DAYS_LEFT_IN_DECEMBER)
    store.admit("r3", "ten_a", limit, 100)
    assert store.quota("ten_a").used == 0


def test_calls_in_flight_count_against_the_quota(store):
    limit = limits(monthly=100)
    store.admit("r1", "ten_a", limit, 60)
    assert refused(store, "r2", limit, 60).code == "quota_exceeded"
    store.settle("r1", used_tokens=0)
    store.admit("r3", "ten_a", limit, 60)


def test_a_refused_request_uses_nothing_up(store):
    limit = limits(requests=5, tokens=100)
    store.admit("r1", "ten_a", limit, 100)
    for i in range(5):
        refused(store, f"x{i}", limit, 50)
    store.settle("r1", used_tokens=0)
    headers = store.admit("r2", "ten_a", limit, 50)
    assert headers["X-RateLimit-Remaining-Requests"] == "3"


def test_settling_twice_counts_once(store):
    store.admit("r1", "ten_a", limits(), 50)
    store.settle("r1", used_tokens=40)
    store.settle("r1", used_tokens=40)
    assert store.quota("ten_a").used == 40


def test_the_reservation_of_a_crashed_caller_expires(store, clock):
    limit = limits(monthly=100)
    store.admit("r1", "ten_a", limit, 100, ttl_s=60)
    clock.tick(61)
    store.admit("r2", "ten_a", limit, 100)


def test_batch_work_skips_the_token_rate_but_not_the_quota(store):
    limit = limits(tokens=10, monthly=1_000)
    headers = store.admit("job_1", "ten_a", limit, 900, burst=False)
    assert headers["X-RateLimit-Remaining-Tokens"] == "10"
    assert refused(store, "job_2", limit, 200, burst=False).code == "quota_exceeded"
    store.settle("job_1", used_tokens=300)
    assert store.quota("ten_a").used == 300
    assert store.admit("r1", "ten_a", limit, 10)["X-RateLimit-Remaining-Tokens"] == "0"


def test_tenants_do_not_share_limits(store):
    limit = limits(requests=1)
    store.admit("r1", "ten_a", limit, 1)
    store.admit("r2", "ten_b", limit, 1)


def test_two_gateways_share_one_limit(url, clock):
    gateways = [LimitStore(url, clock=clock) for _ in range(2)]
    limit = limits(requests=50)

    def call(i):
        try:
            gateways[i % 2].admit(f"r{i}", "ten_a", limit, 1)
            return True
        except ApiError:
            return False

    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(call, range(120))) == 50
    for gateway in gateways:
        gateway.close()
