"""Assisted demo rollback: measured impact, known code, explicit uncertainty and human gating."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from conftest import ScriptedChatModel
from langchain_core.messages import AIMessage

from vigia.adapters.outbound.ui_bridge import bridge_events
from vigia.application.approval_service import InactiveReleaseError
from vigia.domain.contracts import Alert, CaseStatus, DecisionChoice, OperationalMode, ProposalStatus
from vigia.runtime import PilotRuntimeConfig, build_pilot_case_service


ROOT = Path(__file__).resolve().parents[1]
SHA, BASE = "a" * 40, "b" * 40
CUTOFF = datetime(2026, 11, 13, 20, 0, tzinfo=timezone.utc)
SERVICE = "consulta_estado_cuenta"


def open_case(*, enabled=True, latency=936, cite_diff=True, target=SHA, healthy_after=False, executor=None):
    import yaml
    repo = yaml.safe_load((ROOT / "config/services.yaml").read_text())["services"][0]["repository"]

    def get(url, params, headers):
        if url.endswith("/metricas"):
            points = [[(CUTOFF - timedelta(minutes=m)).isoformat(), latency] for m in range(30, -1, -1)]
            if healthy_after:
                # Future points are filtered by the adapter until the verification cutoff.
                points += [[(CUTOFF + timedelta(minutes=m)).isoformat(), 184] for m in range(1, 11)]
            return 200, {"puntos": points, "consultas_sesion": 1200, "errores": 0}
        if url.endswith("/deployments"):
            return 200, []
        if url.endswith("/commits"):
            return 200, [{"sha": SHA, "parents": [{"sha": BASE}], "commit": {
                "committer": {"date": (CUTOFF - timedelta(minutes=15)).isoformat()},
                "message": "Merge HU-77: progressive_delay in account routes"}}]
        if "/compare/" in url:
            return 200, {"files": [{"filename": "app.py", "patch": "+    progressive_delay()"}]}
        return 200, []

    steps = [
        ("query_metrics", {"service": SERVICE, "metric": "latency_p95_ms"}),
        ("list_changes", {"service": SERVICE, "hours": 24}),
        ("compare_revisions", {"repository": repo, "base_sha": BASE, "target_sha": SHA}),
        ("propose_action", {"action": "rollback_change", "target_service": SERVICE,
            "target_release_id": target, "hypothesis": "progressive_delay() adds latency to account routes.",
            "justification": "The new delay in the diff explains the measured degradation.",
            "evidence_ids": ["EV-001", "EV-002", "EV-003"] if cite_diff else ["EV-001", "EV-002"],
            "verification_plan": "Read actual latency after the approved action; keep open if still unhealthy."}),
    ]
    model = ScriptedChatModel(responses=[AIMessage(content="", tool_calls=[{
        "id": f"tool-{i}", "name": name, "args": args}]) for i, (name, args) in enumerate(steps)]
        + [AIMessage(content="Revisión finalizada. La propuesta espera aprobación humana.")])
    cfg = PilotRuntimeConfig(
        catalog_path=ROOT / "config/services.yaml", fixtures_dir=ROOT / "src/vigia/demo",
        incidents_path=ROOT / "config/incidents.json", runbooks_dir=ROOT / "config/runbooks",
        metrics_api_url="http://bank/api/metricas", logs_api_url="http://bank/api/logs",
        github_api_url="https://github.test", github_service_repos={SERVICE: repo}, http_get=get,
        allow_unverified_rollback=enabled, mode=OperationalMode.ASSISTED, clock=lambda: CUTOFF,
    )
    service, state, _ = build_pilot_case_service(cfg, model=model)
    if executor is not None:
        service._deps.approvals._executor = executor
    case = service.start_case(Alert(service=SERVICE, observed_at=CUTOFF, current_value=latency, threshold_value=800))
    return service, case, state


@pytest.mark.parametrize("decision", [DecisionChoice.APPROVE, DecisionChoice.REJECT])
def test_unverified_commit_opens_ui_approval_and_executes_only_after_vote(decision):
    service, case, state = open_case(healthy_after=True)
    try:
        assert case.status == CaseStatus.AWAITING_APPROVAL
        assert case.proposal.requires_deployment_confirmation
        assert case.proposal.target_commit_sha == SHA
        assert not state.operations and not state.notifications_sent
        initial = [m for e in case.events for m in bridge_events(case, e, True)]
        proposal = next(m for m in initial if m["tipo"] == "propuesta")
        assert (proposal["riesgo"], proposal["accion"], proposal["objetivo"]) == ("alto", "revertir_cambio", SHA)
        assert "Despliegue no confirmado" in proposal["justificacion"]
        assert any(e["fuente"] == "release_source" for e in proposal["evidencia"])
        assert not any(m["tipo"] == "mensaje" for m in initial)
        updated = service.resolve_approval(case_id=case.case_id, proposal_id=case.proposal.proposal_id,
            actor="Operador UI", decision=decision, proposal_version=1, idempotency_key="vote",
            decided_at=CUTOFF, verification_at=CUTOFF + timedelta(minutes=10))
        final = [m for e in updated.events for m in bridge_events(updated, e, True)]
        assert final[-1]["tipo"] == "mensaje"
        if decision == DecisionChoice.APPROVE:
            assert state.rolled_back_releases == {SHA}
            assert updated.verification.recovered is True
            assert final[-2]["herramienta"] == "verificar_recuperacion"
            assert final[-1]["recuperado"] is True
        else:
            assert not state.operations and not state.tickets_created and not state.rolled_back_releases
            assert updated.proposal.status == ProposalStatus.REJECTED
            assert not any(m.get("rol") == "Acción" for m in final)
        service.resolve_approval(case_id=case.case_id, proposal_id=case.proposal.proposal_id,
            actor="Operador UI", decision=decision, proposal_version=1, idempotency_key="vote",
            decided_at=CUTOFF, verification_at=CUTOFF + timedelta(minutes=10))
        assert len(state.operations) == (1 if decision == DecisionChoice.APPROVE else 0)
    finally:
        service.close()


@pytest.mark.parametrize("kwargs", [
    {"enabled": False}, {"latency": 300}, {"cite_diff": False}, {"target": "CHG-inventado"},
])
def test_unverified_demo_policy_cannot_bypass_missing_impact_diff_or_target(kwargs):
    service, case, state = open_case(**kwargs)
    try:
        assert case.proposal is None
        assert not state.operations
        assert any(e.payload.get("status") == "validation_error" for e in case.events)
    finally:
        service.close()


def test_unverified_commit_cannot_execute_on_a_real_executor():
    service, case, state = open_case()
    try:
        service._deps.approvals._executor.is_simulated = False
        with pytest.raises(InactiveReleaseError, match="simulated executor"):
            service.resolve_approval(case_id=case.case_id, proposal_id=case.proposal.proposal_id,
                actor="Operador UI", decision=DecisionChoice.APPROVE, decided_at=CUTOFF)
        assert not state.operations
        assert service.get_case(case.case_id).decision is None
    finally:
        service.close()


def test_old_simulated_proposal_cannot_become_a_real_repository_write():
    from types import SimpleNamespace
    service, case, _ = open_case()
    try:
        service._deps.approvals._executor = SimpleNamespace(execution_mode="github_revert", is_simulated=False)
        with pytest.raises(InactiveReleaseError, match="Executor changed"):
            service.resolve_approval(case_id=case.case_id, proposal_id=case.proposal.proposal_id,
                actor="Operador UI", decision=DecisionChoice.APPROVE, decided_at=CUTOFF)
        assert service.get_case(case.case_id).decision is None
    finally:
        service.close()


def test_already_reverted_target_is_blocked_before_new_ui_proposal():
    from types import SimpleNamespace
    import yaml
    from vigia.adapters.outbound.git_revert import RevertError
    repo = yaml.safe_load((ROOT / "config/services.yaml").read_text())["services"][0]["repository"]

    def preflight(*args):
        raise RevertError("El commit ya fue revertido en PR #7; revise git pull del servidor local.")

    executor = SimpleNamespace(execution_mode="github_revert", is_simulated=False,
        target_spec=lambda _: (repo, "main"), ensure_target_not_already_reverted=preflight)
    service, case, _ = open_case(executor=executor)
    try:
        assert case.proposal is None
        assert any("ya fue revertido" in e.summary for e in case.events)
        assert not any(m["tipo"] == "propuesta" for e in case.events for m in bridge_events(case, e, False))
    finally:
        service.close()


def test_repository_and_branch_are_frozen_in_real_revert_proposal():
    from types import SimpleNamespace
    import yaml
    repo = yaml.safe_load((ROOT / "config/services.yaml").read_text())["services"][0]["repository"]
    executor = SimpleNamespace(execution_mode="github_revert", is_simulated=False,
        supports_unverified_commit_revert=True, target_spec=lambda _: (repo, "main"))
    service, case, _ = open_case(executor=executor)
    try:
        assert case.proposal.target_repository == repo and case.proposal.target_branch == "main"
        message = next(m for e in case.events for m in bridge_events(case, e, True) if m["tipo"] == "propuesta")
        assert message["simulada"] is False
        assert message["rama_objetivo"] == "main" and message["modo_ejecucion"] == "github_revert"
        cfg = service._deps.catalog.get_service(SERVICE)
        allowed = cfg.allowed_actions
        cfg.allowed_actions = []
        with pytest.raises(InactiveReleaseError, match="no longer enabled"):
            service.resolve_approval(case_id=case.case_id, proposal_id=case.proposal.proposal_id,
                actor="Operador UI", decision=DecisionChoice.APPROVE, decided_at=CUTOFF)
        cfg.allowed_actions = allowed
        executor.target_spec = lambda _: (repo, "other")
        with pytest.raises(InactiveReleaseError, match="Repository or branch changed"):
            service.resolve_approval(case_id=case.case_id, proposal_id=case.proposal.proposal_id,
                actor="Operador UI", decision=DecisionChoice.APPROVE, decided_at=CUTOFF)
        assert service.get_case(case.case_id).decision is None
    finally:
        service.close()


def test_no_recovery_is_reported_honestly_in_final_message():
    service, case, state = open_case()
    try:
        updated = service.resolve_approval(case_id=case.case_id, proposal_id=case.proposal.proposal_id,
            actor="Operador UI", decision=DecisionChoice.APPROVE, decided_at=CUTOFF,
            verification_at=CUTOFF + timedelta(minutes=10))
        messages = [m for e in updated.events for m in bridge_events(updated, e, True)]
        assert messages[-1]["tipo"] == "mensaje"
        assert messages[-1]["recuperado"] is False
        assert "no está confirmada" in messages[-1]["texto"]
        assert updated.status != CaseStatus.CLOSED
    finally:
        service.close()
