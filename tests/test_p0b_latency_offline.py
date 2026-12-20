from p0b_latency_offline import percentile_summary


def test_percentile_summary_uses_linear_percentiles_and_empty_none():
    assert percentile_summary([0.0, 1.0, 2.0, 3.0]) == {
        "p50_ms": 1.5, "p95_ms": 2.85, "p99_ms": 2.97, "n": 4,
    }
    assert percentile_summary([]) == {"p50_ms": None, "p95_ms": None,
                                      "p99_ms": None, "n": 0}
