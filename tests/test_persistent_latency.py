"""Absolute latency impact is independent of trend, baseline drift and proposed action."""

from datetime import timedelta

import pytest

from test_unverified_rollback import CUTOFF, open_case
from vigia.adapters.outbound.telemetry import compute_anomaly_and_projection
from vigia.adapters.outbound.ui_bridge import bridge_events
from vigia.domain.contracts import ConnectorStatus, MetricPoint, MetricSeries


@pytest.mark.parametrize("values", [[1053], [1053, 1053], [1053] * 20, [1100, 1090, 1080, 1053]])
def test_above_threshold_is_impact_with_zero_margin_even_when_flat_falling_or_sparse(values):
    points = [MetricPoint(timestamp=CUTOFF - timedelta(minutes=len(values)-i-1), value=v)
              for i,v in enumerate(values)]
    series = MetricSeries(service="consulta_estado_cuenta", environment="production", metric="latency_p95_ms",
        window_start=CUTOFF-timedelta(minutes=30), window_end=CUTOFF,
        reproducible_query="test", points=points)
    result = compute_anomaly_and_projection(series, threshold=800, cutoff_at=CUTOFF)
    assert result.current_value == 1053
    assert result.is_anomalous and result.impact_detected
    assert result.severity == "high" and result.projected_minutes_to_threshold == 0
    assert result.projection_status == "threshold_exceeded"


def test_missing_metrics_are_unknown_not_zero_latency():
    series = MetricSeries(status=ConnectorStatus.NO_RESULTS, service="s", environment="production",
        metric="latency_p95_ms", window_start=CUTOFF-timedelta(minutes=30), window_end=CUTOFF,
        reproducible_query="test")
    result = compute_anomaly_and_projection(series, threshold=800, cutoff_at=CUTOFF)
    assert result.current_value is None and result.severity == "unknown"
    assert result.projected_minutes_to_threshold is None


def test_no_rollback_report_still_exposes_degraded_state_in_full_ui_message():
    service, case, _ = open_case(enabled=False, latency=1053)
    try:
        assert case.proposal is None
        assert case.final_summary.startswith("**Servicio degradado")
        messages = [m for e in case.events for m in bridge_events(case,e,True) if m["tipo"]=="mensaje"]
        assert messages[-1]["criticidad"] == "alta"
        assert messages[-1]["impacto_actual"] is True
        assert "1053" in messages[-1]["texto"] and "800" in messages[-1]["texto"]
        assert messages[-1]["texto"] == case.final_summary
    finally:
        service.close()
