import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from application import role_routes
from application.execution_profiles import ExecutionProfile, ExecutionProfileError, select_new_project_profile
from domain.resource_configuration import ResourceConfiguration
from domain.task_package import TaskPackage
from infrastructure.openclaw_adapter import OpenClawAdapter
from infrastructure.openclaw_gateway_client import GatewayConfig, GatewayRun, OpenClawGatewayClient, OpenClawGatewayError


@pytest.fixture
def revision(tmp_path, monkeypatch):
    monkeypatch.setattr(role_routes, "directory", lambda: tmp_path)
    monkeypatch.setenv("ADAPTIVE_MODEL_ROUTING_LOG", str(tmp_path / "audit"))
    routes = {k: dict(model=f"provider/{k}", thinking="low") for k in role_routes.ROLES}
    raw = json.dumps(dict(version=1, routes=routes, authorized=True)).encode()
    digest = hashlib.sha256(raw).hexdigest()
    path = tmp_path / (digest + ".json")
    path.write_bytes(raw)
    path.chmod(0o600)
    (tmp_path / "active").write_text(digest)
    return digest


def task(key, role="worker", agent="executor"):
    return TaskPackage(task_id=key, work_unit_id=key, objective="Test", orchestration_id="project",
                       expected_output=("OK",), acceptance_criteria=("OK",), configuration=ResourceConfiguration(agent=agent, policy_constraints=("adaptive-role:" + role,)))


def test_snapshot_survives_activation_and_fails_on_tampering(revision, tmp_path):
    profile = select_new_project_profile("equilibrio", policy_path=tmp_path / "policy",
        override_authorized=True, override_actor="user", override_reason="test")
    assert profile.route_revision == revision
    assert profile.routing_policy("planner").pinned_fallback_models == ()
    snapshot = json.loads(json.dumps(profile.to_dict()))
    (tmp_path / "active").write_text("equilibrio")
    assert ExecutionProfile.from_dict(snapshot) == profile
    (tmp_path / (revision + ".json")).write_bytes(b"{}")
    with pytest.raises(ExecutionProfileError):
        ExecutionProfile.from_dict(snapshot)


def test_concurrent_leases_reuse_only_free_slot(revision):
    client = Mock()
    client.submit.side_effect = lambda payload: payload["configuration"]["model"]
    runtime = OpenClawAdapter(client, equilibrio=True, route_revision=revision)
    with ThreadPoolExecutor(3) as pool:
        submitted = list(pool.map(runtime.submit, [task(str(i)) for i in range(3)]))
    assert {e.external_id for e in submitted} == {f"provider/worker{i}" for i in range(1, 4)}
    with pytest.raises(ValueError):
        runtime.submit(task("extra", "recovery"))
    runtime.cancel(submitted[1])
    assert runtime.submit(task("new")).external_id == submitted[1].external_id


@pytest.mark.parametrize("key,flag,agent,expected", [
    ("plan", "", "main", "planner"), ("repair", "recovery", "executor", "specialist"),
    ("owner", "direct", "main", "direct"), ("adaptive-final-review", "final-review", "reviewer", "reviewer"),
])
def test_routes(revision, key, flag, agent, expected):
    client = Mock()
    client.submit.return_value = "gateway:abc"
    runtime = OpenClawAdapter(client, equilibrio=True, route_revision=revision, planner=expected == "planner")
    runtime.submit(task(key, flag, agent))
    config = client.submit.call_args.args[0]["configuration"]
    assert config["model"] == "provider/" + expected and config["agent"] == agent
    assert "adaptive-profile-quota-fallback-models:none" in config["policy_constraints"]


def test_verify_receipt_or_recovery_history_and_never_retry(revision, tmp_path):
    client = OpenClawGatewayClient(GatewayConfig(run_identity_path=str(tmp_path / "runs")))
    run = GatewayRun("abc", "session", dict(route_model="test/model", route_role="worker2", configuration={}))
    receipt = dict(runId="abc", effective=dict(provider="test", model="model"), rerouted=False)
    assert client._verify_route(run, dict(terminalReceipt=receipt))["verified_role"] == "worker2"
    for change in [dict(rerouted=True), dict(runId="another"), dict(effective={})]:
        with pytest.raises(OpenClawGatewayError):
            client._verify_route(run, dict(terminalReceipt={**receipt, **change}))
    client._rpc = Mock(return_value=dict(messages=[dict(role="assistant", provider="x", model="model")]))
    with pytest.raises(OpenClawGatewayError):
        client._verify_route(run, {})
    client._runs["gateway:abc"] = run
    client._retrieve_result_for_run = Mock(side_effect=OpenClawGatewayError("quota exceeded"))
    client._submit_task = Mock()
    with pytest.raises(OpenClawGatewayError):
        client.retrieve_result("gateway:abc")
    client._submit_task.assert_not_called()


def test_routed_reviewer_keeps_task_marker_across_resume(tmp_path, revision):
    from infrastructure.result_store import FileResultStore

    config = GatewayConfig(run_identity_path=str(tmp_path / "identity"), archive_completed_sessions=False)
    store = FileResultStore(root=tmp_path / "runs", project_root=tmp_path)
    client = OpenClawGatewayClient(config, result_store=store)
    runtime = OpenClawAdapter(client, equilibrio=True, route_revision=revision)
    review = task("adaptive-final-review", "final-review", "reviewer")

    def rpc(method, params):
        if method == "sessions.patch":
            assert params["model"] == "provider/reviewer"
            return dict(ok=True, key=params["key"],
                        resolved=dict(modelProvider="provider", model="reviewer", thinkingLevel="low"))
        if method == "agent":
            assert review.task_id not in params["sessionKey"]
            assert "REVIEW_TASK: " + review.task_id + "\n" in params["message"]
            return dict(runId="review-run")
        if method == "agent.wait":
            return dict(status="ok", terminalReceipt=dict(runId="review-run", rerouted=False,
                        effective=dict(provider="provider", model="reviewer")))
        assert method == "chat.history"
        return dict(messages=[dict(role="assistant", content=[
            dict(type="text", text="Findings\nREVIEW_TASK: " + review.task_id)])])

    client._rpc = rpc
    ref = runtime.submit(review)
    restored = OpenClawGatewayClient(config, result_store=store)
    restored._rpc = rpc
    resume = OpenClawAdapter(restored, equilibrio=True, route_revision=revision)
    result = resume.retrieve_result(resume.recover_execution(ref.external_id))
    assert result.raw_result["output"] == "Findings"
    assert result.raw_result["verified_role"] == "reviewer"
    assert result.raw_result["result_transport"]["authoritative"]
