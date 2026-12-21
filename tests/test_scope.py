"""ensure-scope logic (moved verbatim from the CLI into obs_studio_app/scope.py)."""
import pytest

from obs_studio_app import scope

WORLD = ["/layout.js", "/worldsync.js", "/worldrev.js", "/world_and_rules.json",
         "/catalogues/core.json", "/models.js",
         "/gate.js", "/api/status", "/api/world/structure", "/api/world/assets/*",
         "/gestures.js", "/api/stream", "/cid.js", "/tidy.js", "/ambient.js",
         "/worldboot.js", "/waitroom.js", "/worldclock.js",
         "/vendor/GLTFLoader.js", "/vendor/BufferGeometryUtils.js", "/cleanup.js", "/md.js", "/ops.js"]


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


# Modules the Office page imports but this key deliberately does not load: each is behind
# `.catch(() => {})` or `!BROADCAST` in app.js and needs routes the view-only key is denied.
OPTIONAL = {"input.js", "others.js", "player.js", "presence.js", "rigs.js"}


def test_the_ops_feed_is_never_granted_but_its_module_is():
    paths = scope.REQUIRED["the-aw-office"]
    assert "/ops.js" in paths
    assert not any(p.startswith("/api/ops") for p in paths)


def test_the_scope_covers_the_pinned_office_module_graph():
    # Snapshot of the Office v0.97 graph from app.js (static + required dynamic imports). The live check
    # against the real checkout is test_scope_covers_the_office_import_graph below.
    pinned = {"app.js", "ambient.js", "characters.js", "cid.js", "cleanup.js", "dj.js", "editor.js", "gate.js", "gestures.js",
              "inspect.js", "layout.js", "live.js", "md.js", "models.js", "ops.js", "reload.js", "tidy.js",
              "vendor/three.module.js", "vendor/GLTFLoader.js", "vendor/BufferGeometryUtils.js", "waitroom.js", "wardrobe.js", "worldboot.js", "worldclock.js",
              "worldrev.js", "worldsync.js"}
    assert _ungranted(pinned) == []


def _ungranted(modules):
    granted = set(scope.REQUIRED["the-aw-office"]) | BASE
    return sorted(m for m in modules if "/" + m not in granted)


# Granted by the base rule of office-live-read (not by REQUIRED): the entry page and its first-party files.
BASE = {"/app.js", "/live.js", "/inspect.js", "/characters.js", "/editor.js", "/wardrobe.js",
        "/vendor/three.module.js", "/style.css", "/index.html", "/"}


def _office_frontend():
    import os
    import pathlib
    here = pathlib.Path(__file__).resolve().parents[1]
    for cand in (os.environ.get("AW_OFFICE_FRONTEND"), here.parent / "aw-app-the-aw-office" / "frontend",
                 here.parents[2] / "aw-app-the-aw-office" / "frontend"):
        if cand and pathlib.Path(cand, "app.js").is_file():
            return pathlib.Path(cand)
    return None


def _office_graph(root):
    import posixpath
    import re
    static = re.compile(r"""(?:^|\n)\s*(?:import|export)\b[^'"`;]*?\bfrom\s*['"](\./[^'"]+)['"]|(?:^|\n)\s*import\s*['"](\./[^'"]+)['"]""")
    dynamic = re.compile(r"""\bimport\(\s*['"](\./[^'"]+)['"]\s*\)""")
    seen, todo = set(), ["app.js"]
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        src = (root / name).read_text()
        deps = [m.group(1) or m.group(2) for m in static.finditer(src)] + dynamic.findall(src)
        todo += [d for d in (posixpath.normpath(posixpath.join(posixpath.dirname(name), x)) for x in deps)
                 if d not in OPTIONAL]
    return seen


def test_scope_covers_the_office_import_graph():
    """Fails when a release adds a module the Office page imports that this scope does not grant (the 403
    that left the streamer on CONNECTING). Needs the sibling Office checkout (or AW_OFFICE_FRONTEND): the
    Office repo is private, so CI has no copy and skips; the pinned test above is what CI enforces."""
    root = _office_frontend()
    if root is None:
        pytest.skip("Office frontend checkout not available")
    assert _ungranted(_office_graph(root)) == []


def test_the_graph_walk_flags_an_ungranted_module(tmp_path):
    (tmp_path / "app.js").write_text("import { x } from './brandnew.js';\nimport('./input.js');\n")
    (tmp_path / "brandnew.js").write_text("export const x = 1;\n")
    (tmp_path / "input.js").write_text("export const y = 1;\n")
    assert _ungranted(_office_graph(tmp_path)) == ["brandnew.js"]
