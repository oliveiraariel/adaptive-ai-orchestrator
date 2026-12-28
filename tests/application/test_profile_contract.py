import pytest
from adaptive_orchestrator.profile_contract import request, project, resolve, ROLES


def sample():
    return dict(version=1, name="Estudos", purpose="study",
                routes={r: dict(model="provider/"+r, thinking="low") for r in ROLES})


def test_roundtrip_mixed():
    p = sample()
    assert project(p)["executor"] == {"thinking": "low"}
    assert resolve(p, project(p)) == p
    result = resolve(p, {"executor": {"model": "example/new"}})
    for role in ROLES:
        if role.startswith("worker"):
            assert result["routes"][role]["model"] == "example/new"
        else:
            assert result["routes"][role] == p["routes"][role]
    assert p == sample()


def test_explicit_session():
    patch = {"orchestrator": {"model": "$session", "thinking": "$session"}}
    session = dict(model="example/main", thinking="medium")
    assert resolve(sample(), patch, session)["routes"]["planner"] == session
    with pytest.raises(ValueError):
        resolve(sample(), patch)


@pytest.mark.parametrize("patch", [{"executor":{"model":"$session"}}, {"chat":{}},
                                 {"reviewer":{"thinking":"bad"}}, {"executor":{"agent":"main"}}])
def test_invalid(patch):
    with pytest.raises(ValueError):
        resolve(sample(), patch, {"model":"x/y"})


def test_protocol():
    assert request(dict(op="validate",version=1,profiles=[sample()])) == {"validated":1}
    with pytest.raises(ValueError):
        request(dict(op="validate",version=2,profiles=[]))


def test_store_round_trip(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    from application.role_routes import active_revision, load_routes

    def call(op, **kw):
        return request(dict(version=1, op=op, **kw))

    original = call("list")
    saved = call("save", profile=sample(), stamp=original["stamp"])
    key = saved["selected"]
    assert call("delete", id=key, stamp=original["stamp"]) == {"conflict":True}
    with pytest.raises(ValueError):
        call("activate", id=key, profile=sample(), stamp=saved["stamp"])
    active = call("activate", id=key, profile=sample(), stamp=saved["stamp"], authorized=True)
    rev = active_revision()
    assert load_routes(rev) == sample()["routes"]
    assert call("delete", id=key, stamp=active["stamp"])["conflict"]
    reset = call("activate", id="equilibrio", profile=original["profiles"]["equilibrio"],
                 stamp=active["stamp"])
    assert active_revision() is None
    call("delete", id=key, stamp=reset["stamp"])
    assert call("list") == original
    assert load_routes(rev) == sample()["routes"]
    assert not (tmp_path / ".openclaw").exists()
