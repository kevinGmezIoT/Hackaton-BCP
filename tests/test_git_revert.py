"""Exercise real Git reverts against local repositories; GitHub HTTP is isolated."""

import os
import subprocess
from datetime import datetime, timezone

import pytest

from vigia.adapters.outbound.git_revert import GitHubRevertExecutor
from vigia.domain.contracts import ActionProposal, ActionType, Finding, OperationStatus, ProposalStatus, RiskLevel


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def setup_repo(tmp_path, merge=False, conflict=False):
    src = tmp_path / "source"
    src.mkdir()
    git(src, "init", "-b", "main")
    git(src, "config", "user.email", "test@example.com")
    git(src, "config", "user.name", "Test")
    git(src, "config", "commit.gpgsign", "false")
    (src / "app.py").write_text("return fast()\n")
    git(src, "add", ".")
    git(src, "commit", "-m", "Baseline")
    if merge:
        git(src, "checkout", "-b", "feature")
    (src / "app.py").write_text("progressive_delay(); return fast()\n")
    git(src, "commit", "-am", "HU adds delay")
    if merge:
        git(src, "checkout", "main")
        (src / "independent.txt").write_text("preserve before merge")
        git(src, "add", ".")
        git(src, "commit", "-m", "Independent change")
        git(src, "merge", "--no-ff", "feature", "-m", "Merge HU")
    target = git(src, "rev-parse", "HEAD")
    (src / "later.txt").write_text("preserve later change")
    if conflict:
        (src / "app.py").write_text("completely_changed_delay(); return slower()\n")
    git(src, "add", ".")
    git(src, "commit", "-m", "Later change")
    root = tmp_path / "remotes"
    (root / "bank").mkdir(parents=True)
    remote = root / "bank" / "account.git"
    git(src, "clone", "--bare", str(src), str(remote))
    return src, root, remote, target


class Github:
    def __init__(self, remote):
        self.remote, self.pr, self.merges, self.create_count = remote, None, 0, 0
        self.block_merge = False
        self.change_head = False
        self.lose_merge_response = False

    def __call__(self, method, path, body=None, params=None):
        if method == "GET" and path == "/repos/bank/account":
            return 200, {"default_branch": "main"}
        if method == "GET" and "/git/ref/heads/" in path:
            return 200, {"object": {"sha": git(self.remote, "rev-parse", "main")}}
        if method == "GET" and path.endswith("/pulls"):
            return 200, [self.pr] if self.pr else []
        if method == "POST" and path.endswith("/pulls"):
            self.create_count += 1
            head = git(self.remote, "rev-parse", "refs/heads/" + body["head"])
            self.pr = {"number": self.create_count, "html_url": f"https://github.test/bank/account/pull/{self.create_count}",
                       "head": {"sha": head, "ref": body["head"], "repo": {"full_name": "bank/account"}},
                       "base": {"ref": "main"}, "merged": False}
            if self.change_head:
                self.pr["head"]["sha"] = "0" * 40
            return 201, self.pr
        if method == "PUT" and path.endswith("/merge"):
            if self.block_merge:
                return 405, {"merged": False}
            assert body["sha"] == self.pr["head"]["sha"]
            self.merges += 1
            git(self.remote, "update-ref", "refs/heads/main", body["sha"])
            self.pr.update(merged=True, merge_commit_sha=body["sha"])
            if self.lose_merge_response:
                raise TimeoutError("lost response")
            return 200, {"merged": True, "sha": body["sha"]}
        if method == "GET" and self.pr and path.endswith(f"/pulls/{self.pr['number']}"):
            return 200, self.pr
        raise AssertionError((method, path))


def executor(tmp_path, root, github):
    def run(args, cwd, date):
        env = os.environ.copy()
        env.update(GIT_AUTHOR_NAME="Vigia", GIT_AUTHOR_EMAIL="test@example.com",
                   GIT_COMMITTER_NAME="Vigia", GIT_COMMITTER_EMAIL="test@example.com",
                   GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
        result = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)
        if result.returncode:
            from vigia.adapters.outbound.git_revert import RevertError
            raise RevertError("Git conflict or invalid target")
        return result.stdout.strip()

    return GitHubRevertExecutor({"consulta_estado_cuenta": "bank/account"},
        {"consulta_estado_cuenta": "@default"}, token="test-secret", api_url="https://github.test",
        git_url=str(root), work_dir=tmp_path / "work", journal_path=tmp_path / "ops.db",
        request=github, run_git=run)


def proposal(sha):
    return ActionProposal(proposal_id="PROP-1", case_id="CASE-1", finding=Finding(hypothesis="delay in code"),
        target_release_id=sha, target_service="consulta_estado_cuenta", action=ActionType.ROLLBACK_CHANGE,
        risk_level=RiskLevel.HIGH, justification="Approved delay removal", evidence_ids=["EV-001"],
        verification_plan="Observe metrics after manual git pull", idempotency_key="proposal-1",
        status=ProposalStatus.APPROVED, created_at=datetime.now(timezone.utc),
        requires_deployment_confirmation=True, target_commit_sha=sha, execution_mode="github_revert",
        target_repository="bank/account", target_branch="main")


def dispatch(ex, p):
    return ex.dispatch_operation(case_id=p.case_id, environment="production", proposal=p, operation_key="approval-1")


@pytest.mark.parametrize("merge", [False, True])
def test_real_revert_preserves_other_changes_and_is_durable_and_idempotent(tmp_path, merge):
    _, root, remote, sha = setup_repo(tmp_path, merge=merge)
    github = Github(remote)
    ex = executor(tmp_path, root, github)
    result = dispatch(ex, proposal(sha))
    assert result.status == OperationStatus.EXECUTED
    assert result.result_reference.endswith("/pull/1")
    assert "git pull" in result.detail
    assert git(remote, "show", "main:app.py") == "return fast()"
    assert git(remote, "show", "main:later.txt") == "preserve later change"
    if merge:
        assert git(remote, "show", "main:independent.txt") == "preserve before merge"
    restarted = executor(tmp_path, root, github)
    assert dispatch(restarted, proposal(sha)).operation_id == result.operation_id
    assert github.merges == github.create_count == 1


def test_revert_conflict_stops_without_push_pr_or_merge(tmp_path):
    _, root, remote, sha = setup_repo(tmp_path, conflict=True)
    github = Github(remote)
    before = git(remote, "rev-parse", "main")
    result = dispatch(executor(tmp_path, root, github), proposal(sha))
    assert result.status == OperationStatus.FAILED
    assert git(remote, "rev-parse", "main") == before
    assert github.pr is None


def test_changed_pr_head_is_never_merged(tmp_path):
    _, root, remote, sha = setup_repo(tmp_path)
    github = Github(remote)
    github.change_head = True
    result = dispatch(executor(tmp_path, root, github), proposal(sha))
    assert result.status == OperationStatus.FAILED
    assert github.merges == 0


@pytest.mark.parametrize("lost_response", [False, True])
def test_reconcile_pending_or_lost_merge_without_duplicate_writes(tmp_path, lost_response):
    _, root, remote, sha = setup_repo(tmp_path)
    github = Github(remote)
    github.block_merge = not lost_response
    github.lose_merge_response = lost_response
    ex = executor(tmp_path, root, github)
    result = dispatch(ex, proposal(sha))
    assert result.status == OperationStatus.TIMEOUT
    if not lost_response:
        github.pr.update(merged=True, merge_commit_sha=github.pr["head"]["sha"])
    result = executor(tmp_path, root, github).get_operation_status(result.operation_id)
    assert result.status == OperationStatus.EXECUTED
    assert github.create_count == 1


def test_pending_proposal_cannot_dispatch_git_writes(tmp_path):
    _, root, remote, sha = setup_repo(tmp_path)
    github = Github(remote)
    p = proposal(sha)
    p.status = ProposalStatus.PENDING
    result = dispatch(executor(tmp_path, root, github), p)
    assert result.status == OperationStatus.FAILED
    assert github.pr is None


def test_production_git_environment_keeps_credentials_out_of_arguments(tmp_path):
    src, root, remote, sha = setup_repo(tmp_path)
    ex = GitHubRevertExecutor({"consulta_estado_cuenta": "bank/account"},
        {"consulta_estado_cuenta": "main"}, token="test-secret", api_url="https://github.test",
        git_url="https://github.test", work_dir=tmp_path / "work", journal_path=tmp_path / "ops.db")
    assert ex._git(["rev-parse", "HEAD"], src, date=datetime.now(timezone.utc).isoformat())


def test_second_case_same_commit_is_blocked_before_clone_with_legacy_journal(tmp_path):
    _, root, remote, sha = setup_repo(tmp_path)
    github = Github(remote)
    ex = executor(tmp_path, root, github)
    first = dispatch(ex, proposal(sha))
    data = ex._load(first.operation_id)
    data.pop("target_sha")  # The first live revert was recorded before this field existed.
    ex._save(data)
    ex.run_git = lambda *args, **kwargs: pytest.fail("The duplicate should stop before cloning")
    p = proposal(sha)
    p.proposal_id, p.case_id = "PROP-2", "CASE-2"
    result = ex.dispatch_operation(case_id=p.case_id, environment="production", proposal=p, operation_key="vote-2")
    assert result.status == OperationStatus.FAILED
    assert "ya fue revertido" in result.detail and "/pull/1" in result.detail
    assert github.create_count == github.merges == 1


def test_already_reverted_code_with_later_unrelated_commit_has_clear_no_change_result(tmp_path):
    src, root, remote, sha = setup_repo(tmp_path)
    github = Github(remote)
    ex = executor(tmp_path, root, github)
    dispatch(ex, proposal(sha))
    git(src, "pull", "--ff-only", str(remote), "main")
    (src / "new-unrelated.txt").write_text("preserve this too")
    git(src, "add", ".")
    git(src, "commit", "-m", "Unrelated after revert")
    git(src, "push", str(remote), "main")
    before = git(remote, "rev-parse", "main")
    result = ex.dispatch_operation(case_id="CASE-2", environment="production", proposal=proposal(sha), operation_key="vote-2")
    assert result.status == OperationStatus.FAILED
    assert "no produce cambios" in result.detail and "No se creó un commit ni un PR" in result.detail
    assert github.create_count == 1 and github.merges == 1
    assert git(remote, "rev-parse", "main") == before


def test_new_fault_commit_after_first_revert_can_be_reverted_in_second_case(tmp_path):
    src, root, remote, sha = setup_repo(tmp_path)
    github = Github(remote)
    ex = executor(tmp_path, root, github)
    dispatch(ex, proposal(sha))
    git(src, "pull", "--ff-only", str(remote), "main")
    (src / "app.py").write_text("progressive_delay(); return fast()\n")
    git(src, "commit", "-am", "New HU restores delay")
    new_sha = git(src, "rev-parse", "HEAD")
    git(src, "push", str(remote), "main")
    p = proposal(new_sha)
    p.proposal_id, p.case_id = "PROP-2", "CASE-2"
    result = ex.dispatch_operation(case_id=p.case_id, environment="production", proposal=p, operation_key="vote-2")
    assert result.status == OperationStatus.EXECUTED
    assert github.create_count == github.merges == 2
    assert git(remote, "show", "main:app.py") == "return fast()"
