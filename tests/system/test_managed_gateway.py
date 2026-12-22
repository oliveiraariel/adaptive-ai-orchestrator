import json
from unittest.mock import patch

from adaptive_orchestrator import cli


def test_local_gateway(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ADAPTIVE_LOCAL_GATEWAY", "1")
    key = tmp_path / ".openclaw/secrets/adaptive-gateway-token.txt"
    key.parent.mkdir(parents=True)
    value = "test-only" * 6
    key.write_text(value)
    key.chmod(0o600)
    with patch.object(cli, "OpenClawGatewayClient") as client:
        client.return_value.check_health.return_value = True
        assert cli.main(["doctor", "--check-gateway"]) == 0
        assert client.call_args.args[0].token == value
        output = capsys.readouterr().out
        assert value not in output and json.loads(output)["gateway_authenticated"]
        client.return_value.check_health.side_effect = RuntimeError(value)
        assert cli.main(["doctor", "--check-gateway"]) == 1
        assert value not in capsys.readouterr().out
        client.reset_mock()
        assert cli.main(["doctor", "--check-gateway", "--gateway-url", "wss://example.org"]) == 1
        key.chmod(0o644)
        assert cli.main(["doctor", "--check-gateway"]) == 1
        key.chmod(0o600)
        key.symlink_to(key.rename(key.with_suffix(".old")))
        assert cli.main(["doctor", "--check-gateway"]) == 1
        key.unlink()
        assert cli.main(["doctor", "--check-gateway"]) == 1
        client.assert_not_called()
