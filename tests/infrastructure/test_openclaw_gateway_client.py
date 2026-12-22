import json
import threading
import time
import base64
import hashlib
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from websockets.sync.server import ServerConnection, serve

from infrastructure.openclaw_gateway_client import (
    GatewayConfig,
    GatewayRun,
    OpenClawGatewayClient,
    OpenClawGatewayError,
)


def test_run_identity_is_persisted_as_sanitized_record(tmp_path) -> None:
    client = OpenClawGatewayClient(
        GatewayConfig(
            url="ws://127.0.0.1:1",
            run_identity_path=str(tmp_path / "runs.jsonl"),
            archive_completed_sessions=False,
        )
    )
    run = GatewayRun(
        run_id="run-persisted",
        session_key="agent:main:orchestrator:task-persisted",
        task_payload={
            "task_id": "task-persisted",
            "orchestration_id": "orch-persisted",
            "work_unit_id": "wu-persisted",
        },
    )

    client._persist_run_identity(run)

    record = json.loads((tmp_path / "runs.jsonl").read_text(encoding="utf-8"))
    assert record["run_id"] == "run-persisted"
    assert record["schema_version"] == 1
    assert record["session_key"] == run.session_key
    assert record["task_id"] == "task-persisted"
    assert "prompt" not in record
    assert "token" not in record

def test_run_identity_is_recovered_by_new_client_without_submit(tmp_path) -> None:
    store = FileResultStore(root=tmp_path / "runs", project_root=tmp_path)
    path = tmp_path / "identities.jsonl"
    first = OpenClawGatewayClient(GatewayConfig(url="ws://127.0.0.1:1", run_identity_path=str(path), archive_completed_sessions=False), result_store=store)
    target = store.prepare_target(orchestration_id="orch", work_unit_id="wu", execution_id="exec")
    first._persist_run_identity(GatewayRun("run-1", "agent:main:orchestrator:task", {"task_id": "task", "orchestration_id": "orch", "work_unit_id": "wu"}, result_target=target))
    second = OpenClawGatewayClient(GatewayConfig(url="ws://127.0.0.1:1", run_identity_path=str(path), archive_completed_sessions=False), result_store=store)
    recovered = second.recover_run("gateway:run-1")
    assert recovered.run_id == "run-1"
    assert recovered.result_target == target

def test_corrupt_run_identity_fails_closed(tmp_path) -> None:
    path = tmp_path / "identities.jsonl"
    path.write_text("{not-json}\n", encoding="utf-8")
    client = OpenClawGatewayClient(GatewayConfig(url="ws://127.0.0.1:1", run_identity_path=str(path), archive_completed_sessions=False))
    import pytest
    with pytest.raises(OpenClawGatewayError, match="RUN_ID_RECOVERY_RECORD_INVALID"):
        client.recover_run("gateway:run-1")

def test_legacy_identity_migrates_without_rotating_key(tmp_path) -> None:
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    path = tmp_path / "identity.json"
    path.write_text(json.dumps({"private_key": private, "public_key": public, "device_id": hashlib.sha256(raw).hexdigest()}))
    client = OpenClawGatewayClient(GatewayConfig(url="ws://127.0.0.1:1", device_identity_path=str(path), archive_completed_sessions=False))
    migrated = json.loads(path.read_text())
    assert migrated["private_key"] == private
    assert migrated["device_id"] == hashlib.sha256(raw).hexdigest()
    assert migrated["public_key_raw"] == base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

def test_mismatched_existing_identity_fails_closed(tmp_path) -> None:
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    path = tmp_path / "identity.json"
    path.write_text(json.dumps({"private_key": private, "public_key": public, "device_id": "wrong"}))
    import pytest
    with pytest.raises(OpenClawGatewayError, match="does not match"):
        OpenClawGatewayClient(GatewayConfig(url="ws://127.0.0.1:1", device_identity_path=str(path), archive_completed_sessions=False))

def test_invalid_existing_identity_does_not_regenerate(tmp_path) -> None:
    path = tmp_path / "identity.json"
    path.write_text("not-json")
    import pytest
    with pytest.raises(OpenClawGatewayError, match="Invalid device identity"):
        OpenClawGatewayClient(GatewayConfig(url="ws://127.0.0.1:1", device_identity_path=str(path), archive_completed_sessions=False))

def test_credential_precedence_and_signed_value(tmp_path) -> None:
    for config, expected_key, expected_value in (({"token":"shared", "password":"pw"}, "token", "shared"), ({"password":"pw"}, "password", "pw"), ({}, "deviceToken", "device")):
        token_path = tmp_path / f"token-{expected_key}.json"
        token_path.write_text(json.dumps({"token":"device"}))
        client = OpenClawGatewayClient(GatewayConfig(url="ws://127.0.0.1:1", device_token_path=str(token_path), archive_completed_sessions=False, **config))
        sent = {}
        class Socket:
            def send(self, value): sent.update(json.loads(value))
        frames = iter([{"type":"event", "event":"connect.challenge", "payload":{"nonce":"n","ts":123}}])
        client._receive_json = lambda _socket, _deadline: (next(frames) if not sent else {"type":"res", "id":sent["id"], "ok":True, "payload":{"type":"hello-ok","protocol":4}})  # type: ignore[method-assign]
        captured = {}
        client._sign_device_payload = lambda value: (captured.setdefault("payload", value), "sig")[1]  # type: ignore[method-assign]
        client._handshake(Socket(), time.time() + 1)
        assert list(sent["params"]["auth"]) == [expected_key]
        assert expected_value in captured["payload"]
        assert sent["params"]["scopes"] == ["operator.read", "operator.write"]

def test_device_token_round_trip_persists_and_reconnects(tmp_path) -> None:
    identity = tmp_path / "identity.json"
    token_path = tmp_path / "device-token.json"

    def handshake(client, hello, captured):
        class Socket:
            def send(self, value):
                captured.update(json.loads(value))
        frames = iter([{"type": "event", "event": "connect.challenge", "payload": {"nonce": "roundtrip-nonce", "ts": 123}}])
        client._receive_json = lambda _socket, _deadline: next(frames) if not captured else {"type": "res", "id": captured["id"], "ok": True, "payload": hello}  # type: ignore[method-assign]
        signed = {}
        client._sign_device_payload = lambda value: (signed.setdefault("payload", value), "sig")[1]  # type: ignore[method-assign]
        client._handshake(Socket(), time.time() + 1)
        return signed["payload"]

    first = OpenClawGatewayClient(GatewayConfig(token="TEST_SHARED_TOKEN", device_identity_path=str(identity), device_token_path=str(token_path), archive_completed_sessions=False))
    first_frame = {}
    handshake(first, {"type": "hello-ok", "protocol": 4, "auth": {"deviceToken": "TEST_DEVICE_TOKEN"}}, first_frame)
    assert json.loads(token_path.read_text())["token"] == "TEST_DEVICE_TOKEN"

    second = OpenClawGatewayClient(GatewayConfig(device_identity_path=str(identity), device_token_path=str(token_path), archive_completed_sessions=False))
    second_frame = {}
    signed_payload = handshake(second, {"type": "hello-ok", "protocol": 4}, second_frame)
    assert second_frame["params"]["auth"] == {"deviceToken": "TEST_DEVICE_TOKEN"}
    assert "TEST_DEVICE_TOKEN" in signed_payload
    assert second_frame["params"]["scopes"] == ["operator.read", "operator.write"]

def test_run_identity_outside_current_result_root_fails_closed(tmp_path) -> None:
    path = tmp_path / "identities.jsonl"
    target = {"schema_version": 1, "orchestration_id": "o", "work_unit_id": "w", "execution_id": "e", "project_root": str(tmp_path), "directory": str(tmp_path / "other" / "o" / "w" / "e"), "result_file": "x", "summary_file": "x", "manifest_file": "x"}
    path.write_text(json.dumps({"schema_version": 1, "external_id": "gateway:r", "run_id": "r", "session_key": "s", "task_id": "t", "orchestration_id": "o", "work_unit_id": "w", "execution_id": "e", "result_target": target}), encoding="utf-8")
    client = OpenClawGatewayClient(GatewayConfig(url="ws://127.0.0.1:1", run_identity_path=str(path), archive_completed_sessions=False), result_store=FileResultStore(root=tmp_path / "governed", project_root=tmp_path))
    import pytest
    with pytest.raises(OpenClawGatewayError, match="RUN_ID_RECOVERY_RECORD_INVALID"):
        client.recover_run("gateway:r")
from infrastructure.result_store import FileResultStore


def start_gateway(responses: dict[str, dict], *, protocol: int = 4):
    ready = threading.Event()
    holder: dict[str, object] = {}

    def handler(websocket: ServerConnection) -> None:
        websocket.send(json.dumps({
            "type": "event",
            "event": "connect.challenge",
            "payload": {"nonce": "n-001", "ts": int(time.time() * 1000)},
        }))

        connect_frame = json.loads(websocket.recv())
        holder["connect"] = connect_frame
        assert connect_frame["method"] == "connect"
        assert connect_frame["params"]["minProtocol"] == 4
        assert connect_frame["params"]["maxProtocol"] == 4

        websocket.send(json.dumps({
            "type": "res",
            "id": connect_frame["id"],
            "ok": True,
            "payload": {
                "type": "hello-ok",
                "protocol": protocol,
                "server": {"version": "test", "connId": "conn-001"},
                "features": {"methods": ["sessions.patch", "agent", "agent.wait", "sessions.abort"], "events": ["agent"]},
                "snapshot": {},
                "auth": {"role": "operator", "scopes": ["operator.read", "operator.write"]},
                "policy": {"maxPayload": 26214400, "maxBufferedBytes": 52428800, "tickIntervalMs": 15000},
            },
        }))

        request = json.loads(websocket.recv())
        method = request["method"]
        holder.setdefault("requests", []).append(request)
        payload = responses[method]
        websocket.send(json.dumps({
            "type": "res",
            "id": request["id"],
            "ok": True,
            "payload": payload,
        }))

    server = serve(handler, "127.0.0.1", 0)
    port = server.socket.getsockname()[1]
    holder["server"] = server
    ready.set()

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    ready.wait(1)
    return f"ws://127.0.0.1:{port}", holder, server, thread

def test_gateway_protocol_submit_status_result_and_cancel() -> None:
    responses = {
        "sessions.patch": {"ok": True},
        "agent": {"runId": "run-001", "acceptedAt": 123},
        "agent.wait": {
            "status": "ok",
            "startedAt": 100,
            "endedAt": 200,
            "stopReason": "stop",
        },
        "chat.history": {
            "sessionKey": "agent:agent-001:orchestrator:task-001",
            "messages": [
                {
                    "role": "user",
                    "content": "do work",
                },
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "text",
                            "text": "done",
                        }
                    ],
                    "stopReason": "stop",
                },
            ],
        },
        "sessions.abort": {"aborted": True},
    }

    url, holder, server, thread = start_gateway(responses)

    try:
        client = OpenClawGatewayClient(
            GatewayConfig(
                url=url,
                token="secret",
                archive_completed_sessions=False,
                archive_cancelled_sessions=False,
            )
        )

        external = client.submit({
            "task_id": "task-001",
            "work_unit_id": "wu-001",
            "objective": "do work",
            "scope": "",
            "context": [],
            "inputs": [],
            "artifacts": [],
            "decisions": [],
            "dependencies": [],
            "constraints": [],
            "expected_output": ["done"],
            "acceptance_criteria": ["status=ok"],
            "configuration": {
                "agent": "agent-001",
                "model": "model-001",
                "provider": "provider-001",
            },
        })

        assert external == "gateway:run-001"
        assert client.get_status(external) == "COMPLETED"
        assert client.retrieve_result(external)["output"] == "done"

        client.cancel(external)

        request_methods = [
            request["method"]
            for request in holder["requests"]
        ]

        assert request_methods == [
            "sessions.patch",
            "agent",
            "agent.wait",
            "agent.wait",
            "chat.history",
            "sessions.abort",
        ]

        assert (
            holder["requests"][1]["params"]["sessionKey"]
            == "agent:agent-001:orchestrator:task-001"
        )

        assert holder["connect"]["params"]["auth"] == {
            "token": "secret"
        }

    finally:
        server.shutdown()
        thread.join(timeout=1)

def test_gateway_client_rejects_protocol_mismatch() -> None:
    url, _, server, thread = start_gateway({"agent": {"runId": "run-001"}}, protocol=3)
    try:
        client = OpenClawGatewayClient(GatewayConfig(url=url))
        try:
            client.submit({
                "task_id": "task-001",
                "work_unit_id": "wu-001",
                "objective": "do work",
                "scope": "",
                "context": [],
                "inputs": [],
                "artifacts": [],
                "decisions": [],
                "dependencies": [],
                "constraints": [],
                "expected_output": ["done"],
                "acceptance_criteria": ["status=ok"],
                "configuration": {"agent": "agent-001"},
            })
        except OpenClawGatewayError as exc:
            assert "expected 4" in str(exc)
        else:
            raise AssertionError("Expected protocol mismatch to fail.")
        finally:
            server.shutdown()
            thread.join(timeout=1)
    finally:
        server.shutdown()
        thread.join(timeout=1)


def test_gateway_client_reports_wait_timeout_as_still_running() -> None:
    responses = {
        "sessions.patch": {"ok": True},
        "agent": {"runId": "run-001", "acceptedAt": 123},
        "agent.wait": {"status": "timeout"},
    }
    url, _, server, thread = start_gateway(responses)
    try:
        client = OpenClawGatewayClient(
            GatewayConfig(url=url, agent_result_timeout_seconds=0)
        )
        external = client.submit({
            "task_id": "task-001",
            "work_unit_id": "wu-001",
            "objective": "do work",
            "scope": "",
            "context": [],
            "inputs": [],
            "artifacts": [],
            "decisions": [],
            "dependencies": [],
            "constraints": [],
            "expected_output": ["done"],
            "acceptance_criteria": ["status=ok"],
            "configuration": {"agent": "agent-001"},
        })
        assert client.get_status(external) == "RUNNING"
        try:
            client.retrieve_result(external)
        except OpenClawGatewayError as exc:
            assert "still running" in str(exc)
        else:
            raise AssertionError("Expected running execution to reject result retrieval.")
    finally:
        server.shutdown()
        thread.join(timeout=1)


def test_assistant_metadata_matches_message_with_text() -> None:
    history = {
        "messages": [
            {"role": "assistant", "content": [{"type": "text", "text": "done"}], "usage": {"total_tokens": 10}},
            {"role": "assistant", "content": [{"type": "toolCall"}], "usage": {"total_tokens": 99}},
        ]
    }
    assert OpenClawGatewayClient._extract_assistant_text(history) == "done"
    assert OpenClawGatewayClient._extract_assistant_metadata(history) == {"usage": {"total_tokens": 10}}


def test_gateway_client_retrieves_assistant_text_from_chat_history() -> None:
    responses = {
        "agent": {"runId": "run-002", "acceptedAt": 123},
        "agent.wait": {
            "status": "ok",
            "startedAt": 100,
            "endedAt": 200,
            "stopReason": "stop",
        },
        "chat.history": {
            "sessionKey": "agent:agent-001:orchestrator:task-002",
            "messages": [
                {
                    "role": "user",
                    "content": "do work",
                },
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "thinking",
                            "thinking": "internal reasoning",
                        },
                        {
                            "type": "text",
                            "text": "ORCHESTRATOR_GATEWAY_OK",
                        },
                    ],
                    "stopReason": "stop",
                },
            ],
        },
    }

    url, holder, server, thread = start_gateway(responses)

    try:
        client = OpenClawGatewayClient(
            GatewayConfig(
                url=url,
                token="secret",
                archive_completed_sessions=False,
            )
        )

        external = client.submit({
            "task_id": "task-002",
            "work_unit_id": "wu-002",
            "objective": "do work",
            "scope": "",
            "context": [],
            "inputs": [],
            "artifacts": [],
            "decisions": [],
            "dependencies": [],
            "constraints": [],
            "expected_output": ["ORCHESTRATOR_GATEWAY_OK"],
            "acceptance_criteria": ["status=ok"],
            "configuration": {
                "agent": "agent-001",
            },
        })

        assert client.retrieve_result(external)["output"] == (
            "ORCHESTRATOR_GATEWAY_OK"
        )

        request_methods = [
            request["method"] for request in holder["requests"]
        ]
        assert request_methods == [
            "agent",
            "agent.wait",
            "chat.history",
        ]
        assert holder["requests"][2]["params"]["sessionKey"] == (
            "agent:agent-001:orchestrator:task-002"
        )
    finally:
        server.shutdown()
        thread.join(timeout=1)


def test_gateway_client_agent_wait_uses_long_poll_timeout_budget() -> None:
    ready = threading.Event()

    def handler(websocket: ServerConnection) -> None:
        websocket.send(json.dumps({
            "type": "event",
            "event": "connect.challenge",
            "payload": {"nonce": "n-long-poll", "ts": int(time.time() * 1000)},
        }))
        connect_frame = json.loads(websocket.recv())
        websocket.send(json.dumps({
            "type": "res",
            "id": connect_frame["id"],
            "ok": True,
            "payload": {
                "type": "hello-ok",
                "protocol": 4,
                "server": {"version": "test", "connId": "conn-long-poll"},
                "features": {"methods": ["agent", "agent.wait", "chat.history"], "events": ["agent"]},
                "snapshot": {},
                "auth": {"role": "operator", "scopes": ["operator.read", "operator.write"]},
                "policy": {"maxPayload": 26214400, "maxBufferedBytes": 52428800, "tickIntervalMs": 15000},
            },
        }))

        request = json.loads(websocket.recv())
        method = request["method"]
        if method == "agent":
            payload = {"runId": "run-long-poll", "acceptedAt": 123}
        elif method == "agent.wait":
            time.sleep(0.3)
            payload = {
                "status": "ok",
                "startedAt": 100,
                "endedAt": 200,
                "stopReason": "stop",
            }
        elif method == "chat.history":
            payload = {
                "sessionKey": "agent:agent-001:orchestrator:task-long-poll",
                "messages": [
                    {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "LONG_POLL_OK"}],
                        "stopReason": "stop",
                    }
                ],
            }
        else:
            raise AssertionError(f"Unexpected method: {method}")

        websocket.send(json.dumps({
            "type": "res",
            "id": request["id"],
            "ok": True,
            "payload": payload,
        }))

    server = serve(handler, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    ready.set()

    try:
        client = OpenClawGatewayClient(
            GatewayConfig(
                url=f"ws://127.0.0.1:{server.socket.getsockname()[1]}",
                timeout_seconds=0.2,
                agent_wait_timeout_ms=500,
                archive_completed_sessions=False,
            )
        )
        external = client.submit({
            "task_id": "task-long-poll",
            "work_unit_id": "wu-long-poll",
            "objective": "do work",
            "scope": "",
            "context": [],
            "inputs": [],
            "artifacts": [],
            "decisions": [],
            "dependencies": [],
            "constraints": [],
            "expected_output": ["LONG_POLL_OK"],
            "acceptance_criteria": ["status=ok"],
            "configuration": {"agent": "agent-001"},
        })

        assert client.retrieve_result(external)["output"] == "LONG_POLL_OK"
    finally:
        server.shutdown()
        thread.join(timeout=1)




def test_gateway_fails_over_luna_to_free_laguna_on_billing(monkeypatch) -> None:
    monkeypatch.delenv("ADAPTIVE_OPENROUTER_AUTH_PROFILE", raising=False)
    client = OpenClawGatewayClient(GatewayConfig(archive_completed_sessions=False, archive_cancelled_sessions=False))
    patched_models=[]; calls=[]
    def fake_rpc(method, params):
        if method == "sessions.patch": patched_models.append(params["model"]); return {"ok": True}
        if method == "agent": calls.append(params); return {"runId": f"run-{len(calls)}", "acceptedAt": 123}
        if method == "agent.wait":
            if params["runId"] == "run-1": return {"status":"error","error":"You have no credits remaining. Add credits to continue."}
            return {"status":"ok","startedAt":100,"endedAt":200,"stopReason":"stop"}
        if method == "chat.history": return {"messages":[{"role":"assistant","content":[{"type":"text","text":"LAGUNA_RECOVERED"}]}]}
        raise AssertionError(method)
    monkeypatch.setattr(client, "_rpc", fake_rpc)
    external=client.submit({
        "task_id":"task-luna-billing","work_unit_id":"wu-luna-billing","objective":"Organizar documentação simples.",
        "scope":"","context":[],"inputs":[],"artifacts":[],"decisions":[],"dependencies":[],"constraints":[],
        "expected_output":["done"],"acceptance_criteria":["runtime-completed"],
        "configuration":{"agent":"sgfp","model":"openai/gpt-5.6-luna","provider":"openai","thinking":"low","policy_constraints":[]},
    })
    result=client.retrieve_result(external)
    assert result["output"] == "LAGUNA_RECOVERED"
    assert result["model_failover"]["to_model"] == "openrouter/poolside/laguna-s-2.1:free"
    assert patched_models == ["openai/gpt-5.6-luna", "openrouter/poolside/laguna-s-2.1:free"]


def test_gateway_k3_has_no_automatic_fallback(monkeypatch) -> None:
    client = OpenClawGatewayClient(
        GatewayConfig(
            archive_completed_sessions=False,
            archive_cancelled_sessions=False,
        )
    )
    patched_models: list[str] = []

    def fake_rpc(method: str, params: dict) -> dict:
        if method == "sessions.patch":
            patched_models.append(params["model"])
            return {"ok": True}
        if method == "agent":
            return {"runId": "run-1", "acceptedAt": 123}
        if method == "agent.wait":
            return {
                "status": "error",
                "error": "provider slow down retry later",
            }
        raise AssertionError(f"Unexpected RPC method: {method}")

    monkeypatch.setattr(client, "_rpc", fake_rpc)

    external = client.submit(
        {
            "task_id": "task-k3-disabled-route",
            "work_unit_id": "wu-k3-disabled-route",
            "objective": "Manual K3 diagnostic.",
            "scope": "",
            "context": [],
            "inputs": [],
            "artifacts": [],
            "decisions": [],
            "dependencies": [],
            "constraints": [],
            "expected_output": ["done"],
            "acceptance_criteria": ["runtime-completed"],
            "configuration": {
                "agent": "sgfp",
                "model": "moonshot/kimi-k3",
                "provider": "moonshot",
                "thinking": "max",
                "policy_constraints": [],
            },
        }
    )

    try:
        client.retrieve_result(external)
    except OpenClawGatewayError as exc:
        assert "slow down" in str(exc)
    else:
        raise AssertionError("Expected manual K3 failure to remain terminal.")

    assert patched_models == ["moonshot/kimi-k3"]


def test_gateway_automatically_fails_over_k27_to_luna_oauth_on_rate_limit(
    monkeypatch,
) -> None:
    monkeypatch.setenv("ADAPTIVE_OPENAI_OAUTH_PROFILE", "openai:oauth-test")
    client = OpenClawGatewayClient(
        GatewayConfig(
            archive_completed_sessions=False,
            archive_cancelled_sessions=False,
        )
    )
    patched_models: list[str] = []
    agent_calls: list[dict] = []

    def fake_rpc(method: str, params: dict) -> dict:
        if method == "sessions.patch":
            patched_models.append(params["model"])
            return {"ok": True}
        if method == "agent":
            agent_calls.append(params)
            return {
                "runId": f"run-{len(agent_calls)}",
                "acceptedAt": 123,
            }
        if method == "agent.wait":
            if params["runId"] == "run-1":
                return {
                    "status": "error",
                    "error": "provider slow down retry later",
                }
            return {
                "status": "ok",
                "startedAt": 100,
                "endedAt": 200,
                "stopReason": "stop",
            }
        if method == "chat.history":
            return {
                "messages": [
                    {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "LUNA_RECOVERED"}],
                    }
                ]
            }
        raise AssertionError(f"Unexpected RPC method: {method}")

    monkeypatch.setattr(client, "_rpc", fake_rpc)

    external = client.submit(
        {
            "task_id": "task-rate-failover",
            "work_unit_id": "wu-rate-failover",
            "objective": "Definir arquitetura.",
            "scope": "",
            "context": [],
            "inputs": [],
            "artifacts": [],
            "decisions": [],
            "dependencies": [],
            "constraints": [],
            "expected_output": ["done"],
            "acceptance_criteria": ["runtime-completed"],
            "configuration": {
                "agent": "sgfp",
                "model": "moonshot/kimi-k2.7-code",
                "provider": "moonshot",
                "auth_profile": "moonshot:api-key",
                "thinking": None,
                "policy_constraints": [],
            },
        }
    )

    result = client.retrieve_result(external)

    assert result["output"] == "LUNA_RECOVERED"
    assert result["model_failover"]["reason"] == "rate_limit"
    assert result["model_failover"]["to_model"] == "openai/gpt-5.6-luna"
    assert patched_models == [
        "moonshot/kimi-k2.7-code@moonshot:api-key",
        "openai/gpt-5.6-luna@openai:oauth-test",
    ]
    fallback_ref = json.loads(agent_calls[1]["message"].splitlines()[-1])
    fallback_message = client._message_store.read_reference(fallback_ref).json()
    assert fallback_message["configuration"]["thinking"] == "low"
    assert fallback_message["configuration"]["auth_profile"] == "openai:oauth-test"
    assert "adaptive-auth-product:openai-oauth" in (
        fallback_message["configuration"]["policy_constraints"]
    )

def test_gateway_uses_full_kimi_luna_laguna_chain(monkeypatch, tmp_path) -> None:
    # Simulated 429s must neither inherit nor modify a user's persistent cooldowns.
    monkeypatch.setenv("ADAPTIVE_QUOTA_CONTINUITY_PATH", str(tmp_path / "quota.json"))
    monkeypatch.setenv("ADAPTIVE_OPENAI_OAUTH_PROFILE", "openai:oauth-primary")
    monkeypatch.setenv("ADAPTIVE_OPENAI_SECONDARY_OAUTH_PROFILE", "openai:oauth-secondary")
    monkeypatch.setenv("ADAPTIVE_OPENROUTER_AUTH_PROFILE", "openrouter:default")
    client=OpenClawGatewayClient(GatewayConfig(archive_completed_sessions=False, archive_cancelled_sessions=False))
    patched=[]; calls=[]
    def fake_rpc(method, params):
        if method == "sessions.patch": patched.append(params["model"]); return {"ok": True}
        if method == "agent": calls.append(params); return {"runId":f"run-{len(calls)}","acceptedAt":123}
        if method == "agent.wait":
            if params["runId"] != "run-5": return {"status":"error","error":"provider rate limit reached (429)"}
            return {"status":"ok","startedAt":100,"endedAt":200,"stopReason":"stop"}
        if method == "chat.history": return {"messages":[{"role":"assistant","content":[{"type":"text","text":"CHAIN_RECOVERED"}]}]}
        raise AssertionError(method)
    monkeypatch.setattr(client,"_rpc",fake_rpc)
    external=client.submit({
        "task_id":"task-full-chain","work_unit_id":"wu-full-chain","objective":"Implementação complexa.",
        "scope":"","context":[],"inputs":[],"artifacts":[],"decisions":[],"dependencies":[],"constraints":[],
        "expected_output":["done"],"acceptance_criteria":["runtime-completed"],
        "configuration":{"agent":"sgfp","model":"moonshot/kimi-k2.7-code","provider":"moonshot","auth_profile":"moonshot:api-key","thinking":None,"policy_constraints":[]},
    })
    result=client.retrieve_result(external)
    assert result["output"] == "CHAIN_RECOVERED"
    assert patched == [
        "moonshot/kimi-k2.7-code@moonshot:api-key",
        "openai/gpt-5.6-luna@openai:oauth-primary",
        "openai/gpt-5.6-luna@openai:oauth-secondary",
        "openrouter/poolside/laguna-s-2.1:free@openrouter:default",
        "openrouter/poolside/laguna-xs-2.1:free@openrouter:default",
    ]
    assert result["model_failover"]["attempts"] == 4
    assert len(result["model_failover"]["history"]) == 4


def test_gateway_does_not_fail_over_for_unclassified_semantic_failure(monkeypatch) -> None:
    client = OpenClawGatewayClient(
        GatewayConfig(
            archive_completed_sessions=False,
            archive_cancelled_sessions=False,
        )
    )

    def fake_rpc(method: str, params: dict) -> dict:
        if method == "sessions.patch":
            return {"ok": True}
        if method == "agent":
            return {"runId": "run-1", "acceptedAt": 123}
        if method == "agent.wait":
            return {
                "status": "error",
                "error": "acceptance criteria not satisfied",
            }
        raise AssertionError(f"Unexpected RPC method: {method}")

    monkeypatch.setattr(client, "_rpc", fake_rpc)

    external = client.submit(
        {
            "task_id": "task-semantic-failure",
            "work_unit_id": "wu-semantic-failure",
            "objective": "Implementar repository PHP simples.",
            "scope": "",
            "context": [],
            "inputs": [],
            "artifacts": [],
            "decisions": [],
            "dependencies": [],
            "constraints": [],
            "expected_output": ["done"],
            "acceptance_criteria": ["runtime-completed"],
            "configuration": {
                "agent": "sgfp",
                "model": "openai/gpt-5.6-luna",
                "provider": "openai",
                "thinking": "medium",
                "policy_constraints": [],
            },
        }
    )

    try:
        client.retrieve_result(external)
    except OpenClawGatewayError as exc:
        assert "acceptance criteria not satisfied" in str(exc)
    else:
        raise AssertionError("Expected unclassified failure to remain terminal.")



def test_gateway_classifies_daily_budget_and_fails_over_k27_to_luna_oauth(
    monkeypatch,
    tmp_path,
) -> None:
    from infrastructure.provider_telemetry_store import ProviderTelemetryStore

    monkeypatch.setenv("ADAPTIVE_OPENAI_OAUTH_PROFILE", "openai:oauth-test")
    client = OpenClawGatewayClient(
        GatewayConfig(
            archive_completed_sessions=False,
            archive_cancelled_sessions=False,
        ),
        provider_telemetry=ProviderTelemetryStore(tmp_path / "incidents.jsonl"),
    )
    patched_models: list[str] = []
    agent_calls: list[dict] = []

    def fake_rpc(method: str, params: dict) -> dict:
        if method == "sessions.patch":
            patched_models.append(params["model"])
            return {"ok": True}
        if method == "agent":
            agent_calls.append(params)
            return {"runId": f"run-{len(agent_calls)}", "acceptedAt": 123}
        if method == "agent.wait":
            if params["runId"] == "run-1":
                return {
                    "status": "error",
                    "error": "Project daily usage limit reached (429).",
                }
            return {
                "status": "ok",
                "startedAt": 100,
                "endedAt": 200,
                "stopReason": "stop",
            }
        if method == "chat.history":
            return {
                "messages": [
                    {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "BUDGET_RECOVERED"}],
                    }
                ]
            }
        raise AssertionError(f"Unexpected RPC method: {method}")

    monkeypatch.setattr(client, "_rpc", fake_rpc)

    external = client.submit(
        {
            "task_id": "task-daily-budget",
            "work_unit_id": "wu-daily-budget",
            "objective": "Implementação complexa.",
            "scope": "",
            "context": [],
            "inputs": [],
            "artifacts": [],
            "decisions": [],
            "dependencies": [],
            "constraints": [],
            "expected_output": ["done"],
            "acceptance_criteria": ["runtime-completed"],
            "configuration": {
                "agent": "sgfp",
                "model": "moonshot/kimi-k2.7-code",
                "provider": "moonshot",
                "auth_profile": "moonshot:api-key",
                "thinking": None,
                "policy_constraints": [],
            },
        }
    )

    result = client.retrieve_result(external)

    assert result["output"] == "BUDGET_RECOVERED"
    failover = result["model_failover"]
    assert failover["reason"] == "rate_limit"
    assert failover["incident"]["subtype"] == "daily_usage_window"
    assert failover["incident"]["retryable"] is False
    assert failover["remediation"]["allow_same_model_retry"] is False
    assert failover["remediation"]["fallback_allowed"] is True
    assert failover["circuit_state"] == "open"
    assert patched_models == [
        "moonshot/kimi-k2.7-code@moonshot:api-key",
        "openai/gpt-5.6-luna@openai:oauth-test",
    ]
    telemetry = (tmp_path / "incidents.jsonl").read_text(encoding="utf-8")
    assert "daily_usage_window" in telemetry
    assert "Project daily usage limit reached" not in telemetry



def test_gateway_requires_explicit_oauth_profile_for_adaptive_luna(monkeypatch) -> None:
    client = OpenClawGatewayClient(
        GatewayConfig(
            archive_completed_sessions=False,
            archive_cancelled_sessions=False,
        )
    )

    def fake_rpc(method: str, params: dict) -> dict:
        raise AssertionError(f"RPC should not be called: {method}")

    monkeypatch.setattr(client, "_rpc", fake_rpc)

    try:
        client.submit(
            {
                "task_id": "task-oauth-required",
                "work_unit_id": "wu-oauth-required",
                "objective": "Routine work.",
                "scope": "",
                "context": [],
                "inputs": [],
                "artifacts": [],
                "decisions": [],
                "dependencies": [],
                "constraints": [],
                "expected_output": ["done"],
                "acceptance_criteria": ["runtime-completed"],
                "configuration": {
                    "agent": "sgfp",
                    "model": "openai/gpt-5.6-luna",
                    "provider": "openai",
                    "auth_profile": None,
                    "thinking": "low",
                    "policy_constraints": [
                        "adaptive-auth-product:openai-oauth",
                    ],
                },
            }
        )
    except OpenClawGatewayError as exc:
        assert "ADAPTIVE_OPENAI_OAUTH_PROFILE" in str(exc)
    else:
        raise AssertionError("Expected missing OAuth profile to fail closed.")


def test_gateway_patches_luna_with_explicit_oauth_profile(monkeypatch) -> None:
    client = OpenClawGatewayClient(
        GatewayConfig(
            archive_completed_sessions=False,
            archive_cancelled_sessions=False,
        )
    )
    patched_models: list[str] = []

    def fake_rpc(method: str, params: dict) -> dict:
        if method == "sessions.patch":
            patched_models.append(params["model"])
            return {"ok": True}
        if method == "agent":
            return {"runId": "run-oauth", "acceptedAt": 123}
        raise AssertionError(f"Unexpected RPC method: {method}")

    monkeypatch.setattr(client, "_rpc", fake_rpc)

    client.submit(
        {
            "task_id": "task-oauth",
            "work_unit_id": "wu-oauth",
            "objective": "Routine work.",
            "scope": "",
            "context": [],
            "inputs": [],
            "artifacts": [],
            "decisions": [],
            "dependencies": [],
            "constraints": [],
            "expected_output": ["done"],
            "acceptance_criteria": ["runtime-completed"],
            "configuration": {
                "agent": "sgfp",
                "model": "openai/gpt-5.6-luna",
                "provider": "openai",
                "auth_profile": "openai:oauth-work",
                "thinking": "low",
                "policy_constraints": [
                    "adaptive-auth-product:openai-oauth",
                ],
            },
        }
    )

    assert patched_models == [
        "openai/gpt-5.6-luna@openai:oauth-work",
    ]


def test_gateway_prefers_durable_result_store_for_large_machine_result(tmp_path) -> None:
    responses = {
        "agent": {"runId": "run-store", "acceptedAt": 123},
        "agent.wait": {
            "status": "ok",
            "startedAt": 100,
            "endedAt": 200,
            "stopReason": "stop",
        },
        "chat.history": {
            "sessionKey": "agent:agent-001:orchestrator:task-store",
            "messages": [
                {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "SHOULD_NOT_BE_USED"}],
                }
            ],
        },
    }
    url, holder, server, thread = start_gateway(responses)
    store = FileResultStore(tmp_path)

    try:
        client = OpenClawGatewayClient(
            GatewayConfig(
                url=url,
                archive_completed_sessions=False,
            ),
            result_store=store,
        )
        large_request_context = "REQUEST_BODY_" + ("q" * 12000)
        external = client.submit({
            "task_id": "task-store",
            "orchestration_id": "orch-store",
            "work_unit_id": "wu-store",
            "objective": "produce a large result",
            "scope": "",
            "context": [large_request_context],
            "inputs": [],
            "artifacts": [],
            "decisions": [],
            "dependencies": [],
            "constraints": [],
            "expected_output": ["large result"],
            "acceptance_criteria": ["runtime-completed"],
            "configuration": {"agent": "agent-001"},
        })

        target = client._runs[external].result_target
        assert target is not None
        content = '{"marker":"BEGIN","payload":"' + ("x" * 12000) + '","end":"END"}'
        # The worker owns only result content. Adaptive must create integrity
        # metadata and the completion manifest after runtime completion.
        target.result_path.write_text(content, encoding="utf-8")
        target.summary_path.write_text("large result stored", encoding="utf-8")

        result = client.retrieve_result(external)

        assert result["output"] == content
        assert result["result_transport"]["source"] == "adaptive-result-store+amep"
        assert result["result_transport"]["authoritative"] is True
        assert result["result_transport"]["result_bytes"] > 12000
        assert result["result_transport"]["complete"] is True

        methods = [request["method"] for request in holder["requests"]]
        assert methods == ["agent", "agent.wait"]

        agent_request = holder["requests"][0]
        serialized_message = agent_request["params"]["message"]
        assert serialized_message.startswith(
            "MANDATORY ADAPTIVE MESSAGE EXCHANGE PROTOCOL"
        )
        message_ref = json.loads(serialized_message.splitlines()[-1])
        assert message_ref["type"] == "adaptive.message.ref"
        assert message_ref["message_type"] == "work.assignment"
        assert large_request_context not in serialized_message
        assert len(serialized_message.encode("utf-8")) < 2000
        message = client._message_store.read_reference(message_ref).json()
        assert message["context"] == [large_request_context]
        assert message["worker_protocol"]["name"] == "adaptive-worker-protocol"
        assert message["worker_protocol"]["version"] == 1
        assert message["worker_protocol"]["mandatory"] is True
        assert message["worker_protocol"]["result_contract"]["worker_writes_manifest"] is False
        assert message["worker_protocol"]["result_contract"]["adaptive_finalizes_manifest"] is True
        assert message["result_store"]["orchestration_id"] == "orch-store"
        assert message["result_store"]["work_unit_id"] == "wu-store"
        assert message["worker_protocol"]["message_exchange_contract"]["mandatory"] is True
        assert result["result_transport"]["message_ref"]["type"] == "adaptive.message.ref"
        assert result["result_transport"]["message_ref"]["recipient"] == "adaptive"
        result_message = client._message_store.read_reference(
            result["result_transport"]["message_ref"]
        )
        assert result_message.content == content
        assert any(
            "Adaptive Worker Protocol publication rule" in item
            for item in message["constraints"]
        )
        manifest = json.loads(target.manifest_path.read_text(encoding="utf-8"))
        assert manifest["publisher"] == "adaptive-result-store"
        assert manifest["result_bytes"] == len(content.encode("utf-8"))
        assert manifest["worker_protocol"]["name"] == "adaptive-worker-protocol"
    finally:
        server.shutdown()
        thread.join(timeout=1)

def test_recovered_run_finalizes_existing_result_without_waiting_for_gateway(tmp_path) -> None:
    store = FileResultStore(root=tmp_path / "runs", project_root=tmp_path)
    identities = tmp_path / "identities.jsonl"
    config = GatewayConfig(
        url="ws://127.0.0.1:1",
        run_identity_path=str(identities),
        device_identity_path=str(tmp_path / "identity.json"),
        archive_completed_sessions=False,
    )
    first = OpenClawGatewayClient(config, result_store=store)
    target = store.prepare_target(
        orchestration_id="orch-recovery",
        work_unit_id="decimal",
        execution_id="exec-recovery",
    )
    final_output = (
        "decimal complete\n"
        "ADAPTIVE_WORK_STATUS: COMPLETE\n"
        "ADAPTIVE_BLOCKER_TYPE: NONE\n"
        "ADAPTIVE_UNMET_CRITERIA: NONE\n"
    )
    target.result_path.write_text(final_output, encoding="utf-8")
    first._persist_run_identity(
        GatewayRun(
            "run-recovery",
            "agent:main:orchestrator:task-recovery",
            {
                "task_id": "task-recovery",
                "orchestration_id": "orch-recovery",
                "work_unit_id": "decimal",
            },
            result_target=target,
        )
    )

    recovered = OpenClawGatewayClient(config, result_store=store)
    recovered.recover_run("gateway:run-recovery")
    recovered._wait_for_result = lambda _run_id: (_ for _ in ()).throw(
        AssertionError("persisted complete result must be reconciled before agent.wait")
    )  # type: ignore[method-assign]

    result = recovered.retrieve_result("gateway:run-recovery")

    assert result["reconciled"] is True
    assert result["output"] == final_output
    assert result["result_transport"]["authoritative"] is True
    assert result["result_transport"]["complete"] is True
    assert result["worker_protocol"]["completion_state"] == "RESULT_VERIFIED"
    assert target.manifest_path.exists()


def test_recovered_run_rejects_corrupt_persisted_result_manifest(tmp_path) -> None:
    import pytest

    store = FileResultStore(root=tmp_path / "runs", project_root=tmp_path)
    identities = tmp_path / "identities.jsonl"
    config = GatewayConfig(
        url="ws://127.0.0.1:1",
        run_identity_path=str(identities),
        device_identity_path=str(tmp_path / "identity.json"),
        archive_completed_sessions=False,
    )
    first = OpenClawGatewayClient(config, result_store=store)
    target = store.prepare_target(
        orchestration_id="orch-recovery",
        work_unit_id="decimal",
        execution_id="exec-recovery",
    )
    target.result_path.write_text("complete", encoding="utf-8")
    target.manifest_path.write_text("{bad-json", encoding="utf-8")
    first._persist_run_identity(
        GatewayRun(
            "run-recovery",
            "agent:main:orchestrator:task-recovery",
            {
                "task_id": "task-recovery",
                "orchestration_id": "orch-recovery",
                "work_unit_id": "decimal",
            },
            result_target=target,
        )
    )

    recovered = OpenClawGatewayClient(config, result_store=store)
    recovered.recover_run("gateway:run-recovery")

    with pytest.raises(OpenClawGatewayError, match="PERSISTED_RESULT_RECONCILIATION_FAILED"):
        recovered.retrieve_result("gateway:run-recovery")

def test_live_run_reconciles_final_result_after_gateway_wait_timeout(tmp_path) -> None:
    responses = {
        "agent": {"runId": "run-live-reconcile", "acceptedAt": 123},
        "agent.wait": {"status": "timeout"},
    }
    url, holder, server, thread = start_gateway(responses)
    store = FileResultStore(root=tmp_path / "runs", project_root=tmp_path)
    try:
        client = OpenClawGatewayClient(
            GatewayConfig(
                url=url,
                archive_completed_sessions=False,
                agent_result_timeout_seconds=30,
                agent_wait_timeout_ms=120000,
            ),
            result_store=store,
        )
        external = client.submit(
            {
                "task_id": "task-live-reconcile",
                "orchestration_id": "orch-live-reconcile",
                "work_unit_id": "wu-live-reconcile",
                "objective": "publish result while gateway lifecycle is stale",
                "scope": "",
                "context": [],
                "inputs": [],
                "artifacts": [],
                "decisions": [],
                "dependencies": [],
                "constraints": [],
                "expected_output": ["done"],
                "acceptance_criteria": ["runtime-completed"],
                "configuration": {"agent": "agent-001"},
            }
        )
        target = client._runs[external].result_target
        assert target is not None
        target.result_path.write_text(
            "done\n"
            "ADAPTIVE_WORK_STATUS: COMPLETE\n"
            "ADAPTIVE_BLOCKER_TYPE: NONE\n"
            "ADAPTIVE_UNMET_CRITERIA: NONE\n",
            encoding="utf-8",
        )

        result = client.retrieve_result(external)

        assert result["reconciled"] is True
        assert result["result_transport"]["authoritative"] is True
        assert result["result_transport"]["complete"] is True
        assert result["worker_protocol"]["completion_state"] == "RESULT_VERIFIED"
        assert target.manifest_path.exists()
        methods = [request["method"] for request in holder["requests"]]
        assert methods == ["agent", "agent.wait"]
        wait_request = holder["requests"][-1]
        assert wait_request["params"]["timeoutMs"] <= 5000
    finally:
        server.shutdown()
        thread.join(timeout=1)



def test_live_run_reconciles_published_result_before_wait_error_failover(
    monkeypatch,
    tmp_path,
) -> None:
    store = FileResultStore(root=tmp_path / "runs", project_root=tmp_path)
    client = OpenClawGatewayClient(
        GatewayConfig(
            archive_completed_sessions=False,
            archive_cancelled_sessions=False,
            device_identity_path=str(tmp_path / "identity.json"),
            run_identity_path=str(tmp_path / "identities.jsonl"),
        ),
        result_store=store,
    )
    agent_calls: list[dict] = []

    def fake_rpc(method, params):
        if method == "sessions.patch":
            return {"ok": True}
        if method == "agent":
            agent_calls.append(params)
            if len(agent_calls) > 1:
                raise AssertionError("verified original result must prevent failover dispatch")
            return {"runId": "run-terminal-error", "acceptedAt": 123}
        if method == "agent.wait":
            run = next(
                item for item in client._runs.values()
                if item.run_id == params["runId"]
            )
            assert run.result_target is not None
            run.result_target.result_path.write_text(
                "terminal publication survived gateway error\n"
                "ADAPTIVE_WORK_STATUS: COMPLETE\n"
                "ADAPTIVE_BLOCKER_TYPE: NONE\n"
                "ADAPTIVE_UNMET_CRITERIA: NONE\n",
                encoding="utf-8",
            )
            return {
                "status": "error",
                "error": "provider rate limit reached (429)",
            }
        raise AssertionError(f"Unexpected RPC method: {method}")

    monkeypatch.setattr(client, "_rpc", fake_rpc)
    external = client.submit(
        {
            "task_id": "task-terminal-error",
            "orchestration_id": "orch-terminal-error",
            "work_unit_id": "wu-terminal-error",
            "objective": "publish before gateway error",
            "scope": "",
            "context": [],
            "inputs": [],
            "artifacts": [],
            "decisions": [],
            "dependencies": [],
            "constraints": [],
            "expected_output": ["done"],
            "acceptance_criteria": ["runtime-completed"],
            "configuration": {
                "agent": "sgfp",
                "model": "moonshot/kimi-k2.7-code",
                "provider": "moonshot",
                "auth_profile": "moonshot:api-key",
                "thinking": None,
                "policy_constraints": [],
            },
        }
    )
    target = client._runs[external].result_target
    assert target is not None

    result = client.retrieve_result(external)

    assert result["reconciled"] is True
    assert result["reconciliation_phase"] == "gateway_error"
    assert result["result_transport"]["reconciliation_phase"] == "gateway_error"
    assert result["result_transport"]["authoritative"] is True
    assert result["worker_protocol"]["completion_state"] == "RESULT_VERIFIED"
    assert target.manifest_path.exists()
    assert len(agent_calls) == 1


def test_live_run_reconciles_after_transport_exception(monkeypatch, tmp_path) -> None:
    store = FileResultStore(root=tmp_path / "runs", project_root=tmp_path)
    client = OpenClawGatewayClient(
        GatewayConfig(
            archive_completed_sessions=False,
            archive_cancelled_sessions=False,
            device_identity_path=str(tmp_path / "identity.json"),
            run_identity_path=str(tmp_path / "identities.jsonl"),
        ),
        result_store=store,
    )

    def fake_rpc(method, params):
        if method == "sessions.patch":
            return {"ok": True}
        if method == "agent":
            return {"runId": "run-transport-exception", "acceptedAt": 123}
        raise AssertionError(f"Unexpected RPC method: {method}")

    monkeypatch.setattr(client, "_rpc", fake_rpc)
    external = client.submit(
        {
            "task_id": "task-transport-exception",
            "orchestration_id": "orch-transport-exception",
            "work_unit_id": "wu-transport-exception",
            "objective": "publish before transport exception",
            "scope": "",
            "context": [],
            "inputs": [],
            "artifacts": [],
            "decisions": [],
            "dependencies": [],
            "constraints": [],
            "expected_output": ["done"],
            "acceptance_criteria": ["runtime-completed"],
            "configuration": {"agent": "sgfp"},
        }
    )
    target = client._runs[external].result_target
    assert target is not None

    def fail_after_publish(_run_id):
        target.result_path.write_text(
            "transport exception publication\n"
            "ADAPTIVE_WORK_STATUS: COMPLETE\n"
            "ADAPTIVE_BLOCKER_TYPE: NONE\n"
            "ADAPTIVE_UNMET_CRITERIA: NONE\n",
            encoding="utf-8",
        )
        raise OpenClawGatewayError("websocket closed after worker publication")

    monkeypatch.setattr(client, "_wait_for_result", fail_after_publish)

    result = client.retrieve_result(external)

    assert result["reconciled"] is True
    assert result["reconciliation_phase"] == "gateway_error"
    assert result["result_transport"]["authoritative"] is True
    assert result["worker_protocol"]["completion_state"] == "RESULT_VERIFIED"
    assert target.manifest_path.exists()


def test_equilibrio_disables_fast_mode(monkeypatch):
    client = OpenClawGatewayClient(GatewayConfig())
    patches = []

    def rpc(method, params):
        if method == "sessions.patch":
            patches.append(params)
            return {"ok": True}
        assert method == "agent"
        assert params["thinking"] == "low"
        return {"runId": "equilibrio-run", "acceptedAt": 123}

    monkeypatch.setattr(client, "_rpc", rpc)
    client.submit({
        "task_id": "balanced", "work_unit_id": "wu-balanced", "objective": "Check",
        "scope": "", "context": [], "inputs": [], "artifacts": [], "decisions": [],
        "dependencies": [], "constraints": [], "expected_output": ["done"],
        "acceptance_criteria": ["runtime-completed"],
        "configuration": {
            "agent": "worker", "model": "openai/gpt-6.3-astra", "provider": "openai",
            "thinking": "low", "policy_constraints": ["adaptive-speed:standard"],
        },
    })
    assert patches[0]["fastMode"] is False


def test_reviewer_controller_transport(tmp_path, monkeypatch):
    import pytest
    client = OpenClawGatewayClient(
        GatewayConfig(url="ws://127.0.0.1:1", archive_completed_sessions=False,
                      run_identity_path=str(tmp_path / "runs.jsonl")),
        result_store=FileResultStore(root=tmp_path / "runs", project_root=tmp_path),
    )
    replies = {"agent": {"runId": "review-run"}, "agent.wait": {"status": "ok"},
               "sessions.patch": {}, "chat.history": {"messages": [
                   {"role": "assistant", "content": [{"type": "text", "text": "OK\nREVIEW_TASK: stale"}]}]}}
    def rpc(method, params, **kw):
        if method == "agent":
            assert params["agentId"] == "reviewer"
            assert "REVIEW_TASK: check-1" in params["message"]
        return replies[method]
    monkeypatch.setattr(client, "_rpc", rpc)
    ref = client.submit({"task_id": "check-1", "work_unit_id": "adaptive-final-review",
                         "objective": "Review", "configuration": {"agent": "reviewer",
                         "policy_constraints": ["adaptive-role:final-review"]}})
    with pytest.raises(OpenClawGatewayError, match="task mismatch"):
        client.retrieve_result(ref)
    replies["chat.history"]["messages"][0]["content"][0]["text"] = "Findings\nREVIEW_TASK: check-1"
    result = client.retrieve_result(ref)
    assert result["output"] == "Findings"
    assert result["result_transport"]["authoritative"]
