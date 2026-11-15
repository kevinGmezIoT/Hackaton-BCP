"""Merged code is discoverable without inventing a deployment or a rollback target."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from vigia.adapters.outbound.github import GitHubReleaseSourceAdapter
from vigia.adapters.outbound.http_telemetry import RestTelemetryApiAdapter
from vigia.adapters.outbound.service_catalog import YamlServiceCatalogAdapter
from vigia.adapters.outbound.ui_bridge import bridge_events
from vigia.application.tools import CaseToolKit
from vigia.domain.contracts import Alert, CaseRecord, ConnectorStatus


CUTOFF = datetime(2026, 11, 13, 21, 0, tzinfo=timezone.utc)
SHA = "a" * 40
PARENT = "b" * 40
ROOT = Path(__file__).resolve().parents[1]


def commit(sha=SHA, when=None):
    return {"sha": sha, "parents": [{"sha": PARENT}], "commit": {
        "committer": {"date": (when or CUTOFF - timedelta(minutes=10)).isoformat()},
        "message": "Merge HU-77\nDetalle adicional",
    }}


def source(get):
    return GitHubReleaseSourceAdapter({"consulta_estado_cuenta": "bank/account"}, http_get=get)


def toolkit(releases, telemetry=None):
    case = CaseRecord(case_id="CASE-test", created_at=CUTOFF, updated_at=CUTOFF,
                      alert=Alert(service="consulta_estado_cuenta", observed_at=CUTOFF))
    deps = SimpleNamespace(
        catalog=YamlServiceCatalogAdapter.from_yaml(ROOT / "config/services.yaml"),
        releases=releases, telemetry=telemetry, case_store=None,
        audit=SimpleNamespace(record_audit=lambda _: None, emit_event=lambda _: None),
    )
    return case, CaseToolKit(case, deps)


def test_recent_commits_use_default_branch_and_cutoff_without_becoming_active_releases():
    calls = []

    def get(url, params, headers):
        calls.append((url, params))
        if url.endswith("/deployments"):
            return 200, []
        return 200, [commit(), commit(), commit("c" * 40, CUTOFF + timedelta(seconds=1)),
                     commit("d" * 40, CUTOFF - timedelta(hours=25)), {"sha": "invalid"}]

    adapter = source(get)
    result = adapter.list_recent_changes("consulta_estado_cuenta", "production", 24, CUTOFF)
    assert result.status == ConnectorStatus.OK and result.releases == []
    assert len(result.code_changes) == 1
    change = result.code_changes[0]
    assert (change.sha, change.previous_sha) == (SHA, PARENT)
    assert change.change_type == "code_commit" and change.deployment_status == "unverified"
    params = calls[-1][1]
    assert "sha" not in params
    assert datetime.fromisoformat(params["until"]) == CUTOFF
    assert datetime.fromisoformat(params["since"]) == CUTOFF - timedelta(hours=24)
    active = adapter.resolve_active_releases("consulta_estado_cuenta", "production", CUTOFF)
    assert active.status == ConnectorStatus.NO_RESULTS
    assert not active.releases and not active.code_changes


def test_commit_pagination_and_unknown_service_allowlist():
    pages = []

    def get(url, params, headers):
        if url.endswith("/deployments"):
            return 200, []
        pages.append(params["page"])
        count = 100 if params["page"] == "1" else 1
        offset = 0 if params["page"] == "1" else 100
        return 200, [commit(f"{i + offset:040x}") for i in range(count)]

    adapter = source(get)
    result = adapter.list_recent_changes("consulta_estado_cuenta", "production", 24, CUTOFF)
    assert len(result.code_changes) == 101 and pages == ["1", "2"]
    result = adapter.list_recent_changes("unknown", "production", 24, CUTOFF)
    assert result.status == ConnectorStatus.UNAUTHORIZED
    assert pages == ["1", "2"]


@pytest.mark.parametrize("code,expected", [(403, ConnectorStatus.UNAUTHORIZED), (503, ConnectorStatus.CONNECTOR_UNAVAILABLE)])
def test_commit_access_failure_is_not_reported_as_empty_history(code, expected):
    adapter = source(lambda url, params, headers: (200, []) if url.endswith("/deployments") else (code, {}))
    result = adapter.list_recent_changes("consulta_estado_cuenta", "production", 24, CUTOFF)
    assert result.status == expected and "Commits" in result.note


def test_code_changes_reach_agent_and_bridge_with_correct_time_and_type(monkeypatch):
    monkeypatch.setenv("VIGIA_BRIDGE_UTC_OFFSET", "-05:00")
    adapter = source(lambda url, params, headers: (200, []) if url.endswith("/deployments") else (200, [commit()]))
    case, tools = toolkit(adapter)
    output = json.loads(tools.list_changes("consulta_estado_cuenta", 24))
    assert output["changes"][0]["sha"] == SHA
    assert output["changes"][0]["previous_sha"] == PARENT
    assert case.evidence[0].observation_type == "code_change"
    assert "Deployment unverified" in case.evidence[0].observed_fact
    assert tools._classify_repo_revision("bank/account", SHA) == ("undeployed_candidate", None)
    message = bridge_events(case, case.events[-1], True)[0]
    assert message["herramienta"] == "listar_cambios"
    assert isinstance(message["resultado"], list)
    change = message["resultado"][0]
    assert change["tipo"] == "codigo" and change["hora"] == "15:50:00"
    assert "desplegado_en" not in change
    assert "1 cambios de código" in message["resumen"]


def test_successful_request_logs_are_visible_without_counting_them_as_errors():
    rows = [{"fecha": (CUTOFF - timedelta(seconds=i)).isoformat(),
             "servicio": "consulta_estado_cuenta", "status": 200, "latencia_ms": 12,
             "endpoint": "/api/chat", "metodo": "POST"} for i in range(100)]
    catalog = YamlServiceCatalogAdapter.from_yaml(ROOT / "config/services.yaml")
    telemetry = RestTelemetryApiAdapter(catalog, logs_url="http://logs/api/logs", log_limit=100,
                                        http_get=lambda *args: (200, rows))
    releases = source(lambda *args: (200, []))
    case, tools = toolkit(releases, telemetry)
    output = json.loads(tools.search_logs("consulta_estado_cuenta", "*", 60))
    logs = output["logs"]
    assert logs["records_received"] == logs["records_reviewed"] == 100
    assert logs["status"] == "no_results" and logs["total"] == 0
    assert logs["cohort_error_rates"] == {"default": 0.0}
    assert logs["examples"] == [] and len(logs["sample_examples"]) == 3
    assert logs["result_limited"] is True and 0 < logs["coverage"] < 0.03
    assert case.connector_gaps
    message = bridge_events(case, case.events[-1], True)[0]
    assert "100" in message["resumen"] and "0 errores" in message["resumen"]
    assert len(message["resultado"]["muestra_registros"]) == 3
    assert message["resultado"]["primera_ocurrencia"] is None


def test_completed_revert_is_visible_to_model_and_ui():
    adapter = source(lambda url, params, headers: (200, []) if url.endswith("/deployments") else (200, [commit()]))
    case, tools = toolkit(adapter)
    reference = "https://github.test/bank/account/pull/7"
    tools._deps.approvals = SimpleNamespace(completed_code_reverts=lambda service, at_time: {
        SHA: {"reference": reference, "base": "main"}})
    output = json.loads(tools.list_changes("consulta_estado_cuenta", 24))
    assert output["changes"][0]["prior_revert_reference"] == reference
    assert reference in case.evidence[0].observed_fact
    message = bridge_events(case, case.events[-1], True)[0]
    assert message["resultado"][0]["prior_revert_reference"] == reference
