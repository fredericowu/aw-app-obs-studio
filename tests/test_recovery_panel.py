"""Slice C: the Settings panel's recovery select, effective line and apply-now ordering."""
from obs_studio_app.panel import PANEL_HTML


def test_panel_offers_the_three_recovery_modes_and_shows_the_macs_effective_policy():
    for text in ("Monitor and auto-restart", "Monitor and alert, never auto-restart", "Not monitored (silent)",
                 "Effective on the Mac", "rec.veto", "/monitor/apply"):
        assert text in PANEL_HTML


def test_panel_says_saved_only_with_the_macs_echo():
    assert "the Mac confirms it enforces this" in PANEL_HTML and "did not confirm it" in PANEL_HTML


_HARNESS = """
const calls = [];
const cfgIn = %(cfg)s, applyReply = %(reply)s, saveOk = %(save)s;
let monitor = %(monitor)s;
const API = '/api/apps/obs-studio';
const els = {'m-int': {value: '60'}, 'm-auto': {checked: cfgIn.auto_restart}, 'm-cap': {value: String(cfgIn.cap)}, 'm-msg': {dataset: {}}, 'm-save': {}};
const $ = (id) => els[id] || {};
function msg(n, t, k) { n.text = t; n.kind = k; }
function errText(d, s, w) { return w + ' failed'; }
function refresh() {}
function setTimeout() {}
async function call(method, url, body) {
  calls.push([url, body]);
  if (url.endsWith('/monitor/apply')) return applyReply(body);
  return {ok: saveOk, status: saveOk ? 200 : 500, data: {}};
}
const handlers = {};
const $$ = $;
%(handler)s
(async () => { await els['m-save'].onclick(); console.log(JSON.stringify({calls, text: els['m-msg'].text})); })();
"""


def _run_save(cfg, reply, save, monitor):
    import json, re, shutil, subprocess
    node = shutil.which("node")
    if not node:
        import pytest
        pytest.skip("node not available")
    a = PANEL_HTML.index("$('m-save').onclick = ")
    b = PANEL_HTML.index("$('refresh-btn')")
    src = _HARNESS % {"cfg": json.dumps(cfg), "reply": reply, "save": save, "monitor": json.dumps(monitor),
                      "handler": PANEL_HTML[a:b].replace("$('m-save').onclick", "els['m-save'].onclick", 1)}
    out = subprocess.run([node, "-e", src], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


ECHO = "(b) => ({ok: true, status: 200, data: {ok: true, agent: {auto_restart: b.auto_restart, restart_cap_per_hour: b.restart_cap_per_hour}}})"


def test_mixed_change_applies_only_the_restrictive_part_before_the_save():
    # auto-restart off -> on while the cap drops 3 -> 1: the Mac must not get auto_restart=true before a save.
    r = _run_save({"auto_restart": True, "cap": 1}, ECHO, "false", {"auto_restart": False, "restart_cap_per_hour": 3})
    urls = [c[0] for c in r["calls"]]
    assert urls[0].endswith("/monitor/apply") and r["calls"][0][1] == {"auto_restart": False, "restart_cap_per_hour": 1}
    assert urls[1].endswith("/config") and len(urls) == 2  # save failed: the relaxing part is never sent
    assert "FAILED" in r["text"]


def test_mixed_change_relaxes_after_a_successful_save():
    r = _run_save({"auto_restart": True, "cap": 1}, ECHO, "true", {"auto_restart": False, "restart_cap_per_hour": 3})
    assert [c[0].rsplit("/", 1)[1] for c in r["calls"]] == ["apply", "config", "apply"]
    assert r["calls"][2][1] == {"auto_restart": True, "restart_cap_per_hour": 1}


def test_restriction_is_not_saved_without_a_matching_echo():
    for reply in ("(b) => ({ok: true, status: 200, data: {ok: true, agent: {auto_restart: true, restart_cap_per_hour: 3}}})",
                  "(b) => ({ok: true, status: 200, data: {ok: true}})"):
        r = _run_save({"auto_restart": False, "cap": 3}, reply, "true", {"auto_restart": True, "restart_cap_per_hour": 3})
        assert [c[0].rsplit("/", 1)[1] for c in r["calls"]] == ["apply"]
        assert r["text"].startswith("NOT saved")


def test_docs_and_panel_carry_no_em_dash():
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    for rel in ("docs/runbooks/recovery-isolation.md", "obs_studio_app/panel.py"):
        assert "\u2014" not in (root / rel).read_text(encoding="utf-8")
