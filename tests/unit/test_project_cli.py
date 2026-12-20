import httpx
import pytest

from forgeagent.cli import projects


@pytest.mark.parametrize("failure", [False, True])
def test_project_session(monkeypatch, capsys, failure):
    paths = []

    def reply(request):
        paths.append(request.url.path)
        if request.url.path == "/v1/auth/login":
            assert b"example-password" in request.content
            return httpx.Response(200, json={"access_token": "example-secret"})
        assert request.headers["authorization"] == "Bearer example-secret"
        if request.url.path == "/v1/auth/logout":
            return httpx.Response(200, json={"ok": True})
        if failure:
            return httpx.Response(503)
        cursor = request.url.params.get("cursor")
        return httpx.Response(
            200,
            json={
                "items": [{"name": "demo", "id": "a", "role": "Owner", "status": "active"}],
                "next_cursor": None if cursor else "next",
            },
        )

    real = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: real(transport=httpx.MockTransport(reply), **kwargs)
    )
    monkeypatch.setattr("builtins.input", lambda _: "alice")
    monkeypatch.setattr(projects, "getpass", lambda _: "example-password")
    assert projects.list_projects() == int(failure)
    assert paths[-1] == "/v1/auth/logout"
    assert paths.count("/v1/projects") == (1 if failure else 2)
    out = capsys.readouterr().out
    assert "example-secret" not in out and "example-password" not in out
    assert ("Owner" in out) != failure
