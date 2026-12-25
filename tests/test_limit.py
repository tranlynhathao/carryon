from carryon.limit import Limiter


def test_a_tenant_gets_its_burst_then_one_request_per_interval() -> None:
    now = [0.0]
    limiter = Limiter(4, 3, clock=lambda: now[0])
    assert [limiter.wait(1) for _ in range(3)] == [0, 0, 0]
    assert limiter.wait(1) == 0.25
    assert limiter.wait(2) == 0  # another tenant has its own
    now[0] += 0.25
    assert limiter.wait(1) == 0
    assert limiter.wait(1) == 0.25
    now[0] += 100  # a long pause gives no more than the burst
    assert [limiter.wait(1) for _ in range(4)] == [0, 0, 0, 0.25]
