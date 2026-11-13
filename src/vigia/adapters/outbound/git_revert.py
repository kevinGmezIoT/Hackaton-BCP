"""Approved repository reverts via isolated Git clones and GitHub pull requests."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from vigia.domain.contracts import (
    ActionProposal, ActionType, ExecutionResult, ExternalOperationRecord,
    OperationStatus, ProposalStatus,
)


class RevertError(RuntimeError):
    pass


class GitHubRevertExecutor:
    """Write only to explicitly configured repositories, after a human-approved dispatch."""

    is_simulated = False
    execution_mode = "github_revert"
    supports_unverified_commit_revert = True

    def __init__(self, repositories, branches, *, token, api_url, git_url, work_dir,
                 journal_path, author_name="Vigia", author_email="vigia@users.noreply.github.com",
                 merge_method="merge", request=None, run_git=None):
        if not token:
            raise ValueError("GitHub revert requires VIGIA_GITHUB_WRITE_TOKEN or VIGIA_GITHUB_TOKEN.")
        if merge_method not in {"merge", "squash", "rebase"}:
            raise ValueError("Invalid VIGIA_REVERT_MERGE_METHOD.")
        self.repositories = dict(repositories)
        self.branches = dict(branches)
        if not self.repositories or any(not self.branches.get(s) for s in self.repositories):
            raise ValueError("Configure VIGIA_REVERT_BRANCHES for every authorized service.")
        self.token, self.api_url, self.git_url = token, api_url.rstrip("/"), git_url.rstrip("/")
        self.work_dir = Path(work_dir).resolve()
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.journal = Path(journal_path).resolve()
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        self.author_name, self.author_email, self.merge_method = author_name, author_email, merge_method
        self.request = request or self._request
        self.run_git = run_git or self._git
        self.lock = threading.RLock()
        with sqlite3.connect(self.journal) as db:
            db.execute("CREATE TABLE IF NOT EXISTS git_reverts "
                       "(id TEXT PRIMARY KEY, operation_key TEXT UNIQUE, payload TEXT NOT NULL)")

    def target_spec(self, service):
        repo, branch = self.repositories.get(service), self.branches.get(service)
        if not repo or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise ValueError("The service has no authorized GitHub repository.")
        if branch == "@default":
            code, metadata = self.request("GET", f"/repos/{repo}")
            if code != 200:
                raise RevertError(f"No se pudo resolver la rama predeterminada (HTTP {code}).")
            branch = metadata.get("default_branch")
        if not isinstance(branch, str) or not branch or branch.startswith("-") or ".." in branch or any(c in branch for c in " ~^:?*[\\"):
            raise ValueError("Invalid configured revert base branch.")
        return repo, branch

    def _request(self, method, path, body=None, params=None):
        query = urllib.parse.urlencode(params or {})
        url = self.api_url + path + ("?" + query if query else "")
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
                   "Content-Type": "application/json"}
        req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as res:
                return res.status, json.load(res)
        except urllib.error.HTTPError as exc:
            return exc.code, {}

    def _git(self, args, cwd, *, date):
        env = os.environ.copy()
        # Credentials stay out of URLs, subprocess arguments, logs and files.
        basic = base64.b64encode(f"x-access-token:{self.token}".encode()).decode()
        host = urllib.parse.urlsplit(self.git_url)
        auth_key = f"http.{host.scheme}://{host.netloc}/.extraHeader"
        env.update({"GIT_CONFIG_COUNT": "3", "GIT_CONFIG_KEY_0": auth_key,
                    "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
                    "GIT_CONFIG_KEY_1": "credential.helper", "GIT_CONFIG_VALUE_1": "",
                    "GIT_CONFIG_KEY_2": "core.hooksPath", "GIT_CONFIG_VALUE_2": os.devnull,
                    "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never",
                    "GIT_AUTHOR_NAME": self.author_name, "GIT_AUTHOR_EMAIL": self.author_email,
                    "GIT_COMMITTER_NAME": self.author_name, "GIT_COMMITTER_EMAIL": self.author_email,
                    "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date})
        result = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True,
                                text=True, timeout=120, check=False)
        if result.returncode:
            # Git output may contain credentials configured by a local credential helper.
            command = next((a for a in args if a in {"clone", "commit", "revert", "push", "checkout", "merge-base"}), args[0])
            raise RevertError(f"Git falló en {command} (código {result.returncode}); revise permisos, conflictos y el SHA aprobado.")
        return result.stdout.strip()

    def _save(self, data):
        with sqlite3.connect(self.journal) as db:
            db.execute("INSERT INTO git_reverts VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
                       (data["record"]["operation_id"], data["key"], json.dumps(data)))

    def _load(self, operation_id):
        with sqlite3.connect(self.journal) as db:
            row = db.execute("SELECT payload FROM git_reverts WHERE id=?", (operation_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def completed_reverts(self, service, *, base=None):
        """Historical reversions, for diagnosis; not proof that the local server was deployed."""
        repo = self.repositories.get(service)
        result = {}
        with self.lock, sqlite3.connect(self.journal) as db:
            rows = db.execute("SELECT payload FROM git_reverts ORDER BY rowid DESC").fetchall()
        for (raw,) in rows:
            data = json.loads(raw)
            record = data["record"]
            if data.get("repo") != repo or (base is not None and data.get("base") != base):
                continue
            if record["status"] != OperationStatus.EXECUTED.value:
                continue
            sha = data.get("target_sha") or record.get("target_release_id", "")
            if re.fullmatch(r"[0-9a-fA-F]{40}", sha):
                result.setdefault(sha.lower(), {"reference": record.get("result_reference"),
                    "merge_sha": record.get("result_commit_sha"), "base": data.get("base"),
                    "completed_at": record.get("completed_at")})
        return result

    def ensure_target_not_already_reverted(self, service, sha, repo, base):
        prior = self.completed_reverts(service, base=base).get(sha.lower())
        if not prior or not prior.get("merge_sha"):
            return
        code, ref = self.request("GET", f"/repos/{repo}/git/ref/heads/{urllib.parse.quote(base, safe='/')}")
        if code != 200:
            raise RevertError(f"No se pudo comprobar el revert previo (HTTP {code}).")
        if ref.get("object", {}).get("sha") == prior["merge_sha"]:
            raise RevertError(f"El commit {sha} ya fue revertido en {prior.get('reference')}. "
                f"{repo}:{base} sigue en ese merge; no hay un cambio nuevo para revertir. "
                "Compruebe git pull y recarga del servidor local antes de repetir la reversión.")

    def _finish(self, data, status, detail, *, reference=None, commit=None):
        record = ExternalOperationRecord.model_validate(data["record"])
        record.status, record.detail = status, detail
        record.completed_at = datetime.now(timezone.utc) if status in {OperationStatus.EXECUTED, OperationStatus.FAILED} else None
        if reference:
            record.result_reference = reference
        if commit:
            record.result_commit_sha = commit
        data["record"] = record.model_dump(mode="json")
        self._save(data)
        return record

    def _find_pr(self, data):
        repo = data["repo"]
        code, pulls = self.request("GET", f"/repos/{repo}/pulls", params={
            "state": "all", "head": repo.split("/")[0] + ":" + data["branch"],
            "base": data["base"], "per_page": "100"})
        if code != 200 or not isinstance(pulls, list):
            raise RevertError(f"No se pudo consultar el PR de revert (HTTP {code}).")
        return next((p for p in pulls if p.get("head", {}).get("ref") == data["branch"]
                     and p.get("base", {}).get("ref") == data["base"]
                     and p.get("head", {}).get("repo", {}).get("full_name") == repo), None)

    def dispatch_operation(self, *, case_id, environment, proposal, operation_key, now=None):
        operation_id = self.operation_id_for_key(operation_key)
        digest = operation_id.removeprefix("GITREV-")
        with self.lock:
            existing = self._load(operation_id)
            if existing:
                return self.get_operation_status(operation_id)
            timestamp = now or datetime.now(timezone.utc)
            record = ExternalOperationRecord(operation_id=operation_id, case_id=case_id,
                proposal_id=proposal.proposal_id, service=proposal.target_service, environment=environment,
                action=proposal.action, target_release_id=proposal.target_release_id, operation_key=operation_key,
                started_at=timestamp, status=OperationStatus.PENDING)
            data = {"key": operation_key, "record": record.model_dump(mode="json")}
            self._save(data)
            try:
                if (proposal.action != ActionType.ROLLBACK_CHANGE or proposal.execution_mode != self.execution_mode
                        or proposal.status != ProposalStatus.APPROVED):
                    raise RevertError("Este ejecutor solo acepta reverts de código aprobados para github_revert.")
                repo, base = self.target_spec(proposal.target_service)
                if (proposal.target_repository, proposal.target_branch) != (repo, base):
                    raise RevertError("El repositorio o la rama no coinciden con la propuesta aprobada.")
                sha = proposal.target_commit_sha or ""
                if not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
                    raise RevertError("Se requiere el SHA completo del commit aprobado.")
                branch = "vigia/revert-" + digest
                data.update(repo=repo, base=base, branch=branch, target_sha=sha)
                self._save(data)
                self.ensure_target_not_already_reverted(proposal.target_service, sha, repo, base)
                if self._find_pr(data) is not None:
                    raise RevertError("Ya existe un PR para esta operación sin identidad local verificable; revise antes de reintentar.")
                with tempfile.TemporaryDirectory(prefix="vigia-revert-", dir=self.work_dir) as temp:
                    workspace = Path(temp).resolve()
                    if not workspace.is_relative_to(self.work_dir):
                        raise RevertError("Invalid isolated Git workspace.")
                    date = proposal.created_at.isoformat()
                    git = lambda args: self.run_git(args, workspace, date=date)
                    remote = f"{self.git_url}/{repo}.git"
                    git(["clone", "--no-tags", "--single-branch", "--branch", base, "--", remote, "repo"])
                    workspace = workspace / "repo"
                    git(["merge-base", "--is-ancestor", sha, "HEAD"])
                    parents = git(["rev-list", "--parents", "-n", "1", sha]).split()
                    git(["checkout", "-b", branch])
                    args = ["revert", "--no-commit"]
                    if len(parents) > 2:
                        args += ["-m", "1"]
                    git([*args, sha])
                    if not git(["diff", "--cached", "--name-only"]):
                        prior = self.completed_reverts(proposal.target_service, base=base).get(sha.lower(), {})
                        raise RevertError("La reversión no produce cambios: el objetivo ya está revertido o "
                            "su efecto ya no existe en esta rama. "
                            + (f"Revert anterior: {prior['reference']}. " if prior.get("reference") else "")
                            + "No se creó un commit ni un PR; revise el SHA y el despliegue local.")
                    git(["-c", "commit.gpgsign=false", "commit", "-m",
                         f"Revert {sha}\n\nVigia proposal {proposal.proposal_id} version {proposal.version}."])
                    head = git(["rev-parse", "HEAD"])
                    data["head"] = head
                    self._save(data)
                    git(["push", "origin", f"HEAD:refs/heads/{branch}"])
                code, pr = self.request("POST", f"/repos/{repo}/pulls", body={
                    "title": f"Vigía: revert {sha[:12]}", "head": branch, "base": base,
                    "body": f"Aprobación humana: {proposal.proposal_id}, versión {proposal.version}.\n"
                            f"Caso: {case_id}. Commit objetivo: {sha}.\n\n{proposal.justification}"})
                if code != 201:
                    raise RevertError(f"No se pudo crear el PR de revert (HTTP {code}); puede existir la rama de revert.")
                data["pr"] = pr["number"]
                self._save(data)
                if pr.get("head", {}).get("sha") != head:
                    raise RevertError("El SHA del PR cambió; se detuvo el merge.")
                for attempt in range(3):
                    code, merged = self.request("PUT", f"/repos/{repo}/pulls/{pr['number']}/merge",
                        body={"sha": head, "merge_method": self.merge_method})
                    if code != 405 or attempt == 2:
                        break
                    read_code, current = self.request("GET", f"/repos/{repo}/pulls/{pr['number']}")
                    if read_code != 200 or current.get("head", {}).get("sha") != head:
                        raise RevertError("No se pudo verificar el SHA del PR antes del merge.")
                    if current.get("merged"):
                        code, merged = 200, {"merged": True, "sha": current.get("merge_commit_sha")}
                        break
                    if current.get("mergeable") is False:
                        break
                    time.sleep(0.5)
                if code == 200 and merged.get("merged") is True:
                    return self._finish(data, OperationStatus.EXECUTED,
                        f"Revert integrado en {repo}:{base}. {pr.get('html_url', '')} "
                        "Pendiente: hacer git pull y recargar el servidor local. La recuperación se verifica con métricas.",
                        reference=pr.get("html_url"), commit=merged.get("sha"))
                return self._finish(data, OperationStatus.TIMEOUT,
                    f"PR de revert creado; merge pendiente (HTTP {code}). Revise permisos, conflictos, checks y protección de rama. "
                    f"{pr.get('html_url', '')}", reference=pr.get("html_url"))
            except (OSError, TimeoutError, subprocess.TimeoutExpired):
                return self._finish(data, OperationStatus.TIMEOUT,
                    "La operación no confirmó su resultado; consultar su estado antes de reintentar.")
            except (RevertError, ValueError, KeyError) as exc:
                return self._finish(data, OperationStatus.FAILED, str(exc))

    @staticmethod
    def operation_id_for_key(key):
        return "GITREV-" + hashlib.sha256(key.encode()).hexdigest()[:24]

    def get_operation_status(self, operation_id):
        with self.lock:
            data = self._load(operation_id)
            if not data:
                return None
            record = ExternalOperationRecord.model_validate(data["record"])
            if record.status in {OperationStatus.EXECUTED, OperationStatus.FAILED}:
                return record
            if not data.get("repo") or not data.get("head"):
                return record
            pr = self._find_pr(data)
            if pr and pr.get("head", {}).get("sha") != data["head"]:
                return self._finish(data, OperationStatus.FAILED, "El SHA del PR ya no coincide con el revert aprobado.")
            if pr:
                code, full = self.request("GET", f"/repos/{data['repo']}/pulls/{pr['number']}")
                if code == 200 and full.get("head", {}).get("sha") != data["head"]:
                    return self._finish(data, OperationStatus.FAILED, "El SHA del PR cambió durante la reconciliación.")
                if code == 200 and full.get("merged") is True:
                    return self._finish(data, OperationStatus.EXECUTED,
                        "Revert integrado en GitHub. Pendiente git pull y recarga del servidor local.",
                        reference=full.get("html_url"), commit=full.get("merge_commit_sha"))
            return record

    def execute_action(self, proposal):
        # Rollbacks must arrive via dispatch_operation after the backend approval gate.
        return ExecutionResult(proposal_id=proposal.proposal_id, action=proposal.action,
            status=ProposalStatus.FAILED, executed_at=datetime.now(timezone.utc),
            detail="Este ejecutor requiere un rollback aprobado; no tiene configuradas otras acciones externas.")

    def create_preventive_ticket(self, *args, **kwargs):
        raise RevertError("No está configurado un proveedor real de tickets.")
