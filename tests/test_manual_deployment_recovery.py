"""GitHub merge completion and recovery on the local bank server remain separate."""

from datetime import timedelta
from types import SimpleNamespace

import pytest
import yaml

from test_unverified_rollback import ROOT, CUTOFF, SERVICE, open_case
from vigia.adapters.outbound.ui_bridge import BridgeRelay, bridge_events
from vigia.domain.contracts import (CaseStatus, DecisionChoice, ExternalOperationRecord,
                                    MetricPoint, MetricSeries, OperationStatus)


@pytest.mark.parametrize("healthy", [True, False])
def test_merge_waits_for_manual_deployment_metrics_or_finishes_without_false_recovery(tmp_path, monkeypatch, healthy):
    repo = yaml.safe_load((ROOT / "config/services.yaml").read_text())["services"][0]["repository"]

    def dispatch(**kwargs):
        p = kwargs["proposal"]
        return ExternalOperationRecord(operation_id="GITREV-test", case_id=kwargs["case_id"],
            proposal_id=p.proposal_id, service=SERVICE, environment="production", action=p.action,
            target_release_id=p.target_release_id, operation_key=kwargs["operation_key"],
            status=OperationStatus.EXECUTED, started_at=CUTOFF, completed_at=CUTOFF,
            detail="Revert integrado en GitHub. Pendiente git pull manual.",
            result_reference="https://github.test/pull/1", result_commit_sha="c" * 40)

    executor = SimpleNamespace(execution_mode="github_revert", is_simulated=False,
        supports_unverified_commit_revert=True, target_spec=lambda _: (repo, "main"), dispatch_operation=dispatch)
    service, case, _ = open_case(executor=executor)
    relay = BridgeRelay(service, SimpleNamespace(), tmp_path / "relay.db", simulated=False,
                        recovery_poll_seconds=1, recovery_timeout_seconds=600)
    try:
        updated = service.resolve_approval(case_id=case.case_id, proposal_id=case.proposal.proposal_id,
            actor="Operador UI", decision=DecisionChoice.APPROVE, decided_at=CUTOFF)
        assert updated.execution.result_reference.endswith("/pull/1")
        initial_messages = [m for e in updated.events for m in bridge_events(updated, e, False)]
        assert not any(m["tipo"] == "mensaje" for m in initial_messages)
        assert any("git pull" in m.get("resumen", "") for m in initial_messages)
        now = CUTOFF + timedelta(minutes=5 if healthy else 11)
        monkeypatch.setattr(service, "_clock", lambda: now)
        if healthy:
            points = [MetricPoint(timestamp=CUTOFF + timedelta(minutes=i), value=184,
                                  request_count=100, error_count=0) for i in range(1, 6)]
            series = MetricSeries(service=SERVICE, environment="production", metric="latency_p95_ms",
                window_start=CUTOFF, window_end=now, reproducible_query="metrics after manual pull",
                points=points, current_value=184, request_volume=500, error_total=0, coverage=1)
            monkeypatch.setattr(service._deps.telemetry, "query_metrics", lambda **kwargs: series)
        relay.recover()
        final = service.get_case(case.case_id)
        messages = [m for e in final.events for m in bridge_events(final, e, False)]
        assert messages[-1]["tipo"] == "mensaje"
        assert messages[-1]["recuperado"] is healthy
        assert (final.status == CaseStatus.CLOSED) is healthy
        count = len(final.events)
        relay.recover()
        assert len(service.get_case(case.case_id).events) == count
    finally:
        relay.db.close()
        service.close()
