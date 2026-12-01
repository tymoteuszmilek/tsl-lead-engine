from ai.scoring import DEFAULT_WEIGHTS, compute_total_score


def test_total_score_rewards_hiring_dispatchers_and_scale():
    score_hiring = compute_total_score(
        employees=65,
        dispatchers=12,
        hiring_signal="HIRING_DISPATCHER",
        dispatcher_openings_count=3,
        llm_intent_score=85.0,
        w=DEFAULT_WEIGHTS,
    )
    score_no_signal = compute_total_score(
        employees=65,
        dispatchers=12,
        hiring_signal="NO_SIGNAL",
        dispatcher_openings_count=0,
        llm_intent_score=85.0,
        w=DEFAULT_WEIGHTS,
    )
    assert score_hiring > score_no_signal
    assert 80.0 <= score_hiring <= 100.0


def test_total_score_penalizes_micro_and_driver_only():
    score = compute_total_score(
        employees=5,
        dispatchers=1,
        hiring_signal="HIRING_DRIVER_ONLY",
        dispatcher_openings_count=0,
        llm_intent_score=20.0,
        w=DEFAULT_WEIGHTS,
    )
    assert score == 0.0


def test_total_score_penalizes_enterprise_over_threshold():
    mid = compute_total_score(
        employees=120,
        dispatchers=12,
        hiring_signal="NO_SIGNAL",
        dispatcher_openings_count=0,
        llm_intent_score=60.0,
        w=DEFAULT_WEIGHTS,
    )
    ent = compute_total_score(
        employees=900,
        dispatchers=12,
        hiring_signal="NO_SIGNAL",
        dispatcher_openings_count=0,
        llm_intent_score=60.0,
        w=DEFAULT_WEIGHTS,
    )
    assert ent < mid