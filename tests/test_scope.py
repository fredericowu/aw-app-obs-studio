"""ensure-scope logic (moved verbatim from the CLI into obs_studio_app/scope.py)."""
import pytest

from obs_studio_app import scope

WORLD = ["/layout.js", "/worldsync.js", "/worldrev.js", "/world_and_rules.json",
         "/catalogues/core.json", "/models.js",
         "/gate.js", "/api/status", "/api/world/structure", "/api/world/assets/*"]


def test_merge_required_adds_a_separate_get_only_rule_and_is_idempotent():
    base = [{"app": "the-aw-office", "paths": ["/"], "methods": ["GET"]}]
    merged, changed = scope.merge_required(base)
    assert changed and merged[0] == base[0]
    assert {"app": "dj", "paths": ["/live.m3u8", "/segment"], "methods": ["GET"]} in merged
    assert {"app": "the-aw-office", "paths": ["/dj.js", "/api/dj", "/vendor/hls-1.7.5.min.js", "/reload.js"] + WORLD,
            "methods": ["GET"]} in merged
    again, changed2 = scope.merge_required(merged)
    assert not changed2 and again == merged


def test_merge_required_never_widens_an_existing_dj_rule():
    existing = {"app": "dj", "paths": ["/requests"], "methods": ["POST"]}
    merged, changed = scope.merge_required([existing])
    assert changed and merged[0] == existing            # POST /requests stays POST-only, no GET /requests
    assert {"app": "dj", "paths": ["/live.m3u8", "/segment"], "methods": ["GET"]} in merged
    partial, _ = scope.merge_required([{"app": "dj", "paths": ["/segment"], "methods": ["GET"]}])
    assert partial[1]["paths"] == ["/live.m3u8"]
    full = [{"app": "dj", "paths": ["/*"]},
            {"app": "the-aw-office", "paths": ["/dj.js", "/api/dj", "/vendor/*", "/reload.js"] + WORLD, "methods": ["GET"]}]
    assert scope.merge_required(full) == (full, False)


def test_ensure_scope_puts_once_and_dry_run_writes_nothing(monkeypatch):
    calls = []
    scopes = {"scopes": [{"id": "s1", "name": "office-live-read", "rules": []}]}

    def core(method, path, body=None):
        calls.append((method, path, body))
        return (200, scopes if method == "GET" else {})
    monkeypatch.setattr(scope, "_core_call", core)
    assert scope.ensure_scope(dry_run=True) == {"scope": "office-live-read", "changed": True, "applied": False}
    assert [c[0] for c in calls] == ["GET"]
    assert scope.ensure_scope()["applied"] is True
    assert calls[-1][0] == "PUT" and calls[-1][1].endswith("/s1")
    with pytest.raises(scope.ScopeError, match="no scope named 'nope'"):
        scope.ensure_scope("nope")
    monkeypatch.setattr(scope, "_core_call", lambda *a, **k: (403, {}))
    with pytest.raises(scope.ScopeError, match="needs the workspace key"):
        scope.ensure_scope()


def test_merge_required_treats_empty_methods_as_any_method():
    full = [{"app": "dj", "paths": ["/live.m3u8", "/segment"], "methods": []},
            {"app": "the-aw-office", "paths": ["/dj.js", "/api/dj", "/vendor/hls-1.7.5.min.js", "/reload.js"] + WORLD,
             "methods": []}]
    assert scope.merge_required(full) == (full, False)


def test_obs_ensure_scope_tool_and_route_share_the_same_logic(monkeypatch):
    import json

    from fastapi.testclient import TestClient

    from obs_studio_app import routes
    from obs_studio_app.mcp import tools
    seen = []
    monkeypatch.setattr(scope, "ensure_scope", lambda name="office-live-read", dry_run=False: seen.append((name, dry_run)) or
                        {"scope": name, "changed": False, "applied": False})
    assert json.loads(tools.HANDLERS["obs_ensure_scope"]({"dry_run": True}))["scope"] == "office-live-read"
    c = TestClient(routes.build_routes())
    assert c.post("/ensure-scope?scope=x&dry_run=true").json()["result"]["scope"] == "x"
    monkeypatch.setattr(scope, "ensure_scope", lambda *a, **k: (_ for _ in ()).throw(scope.ScopeError("no scope named 'y'")))
    r = c.post("/ensure-scope?scope=y")
    assert r.status_code == 502 and "no scope named" in r.json()["error"]
    assert seen == [("office-live-read", True), ("x", True)]


def test_ensure_scope_dry_run_adds_the_structure_and_assets_paths_to_a_stale_rule():
    stale = [{"app": "the-aw-office", "paths": [p for p in WORLD if p not in ("/gate.js", "/api/status") and "/api/world" not in p], "methods": ["GET"]},
             {"app": "dj", "paths": ["/live.m3u8", "/segment"], "methods": ["GET"]}]
    merged, changed = scope.merge_required(stale)
    assert changed and merged[:2] == stale        # additive: nothing existing edited
    assert merged[2] == {"app": "the-aw-office", "paths": ["/dj.js", "/api/dj", "/vendor/hls-1.7.5.min.js", "/reload.js",
                         "/gate.js", "/api/status", "/api/world/structure", "/api/world/assets/*"], "methods": ["GET"]}
