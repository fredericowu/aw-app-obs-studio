"""Slice C: the Settings panel's recovery select, effective line and apply-now ordering."""
from obs_studio_app.panel import PANEL_HTML


def test_panel_offers_the_three_recovery_modes_and_shows_the_macs_effective_policy():
    for text in ("Monitor and auto-restart", "Monitor and alert, never auto-restart", "Not monitored (silent)",
                 "Effective on the Mac", "rec.veto", "/monitor/apply"):
        assert text in PANEL_HTML


def test_panel_says_saved_only_with_the_macs_echo():
    assert "the Mac confirms it enforces this" in PANEL_HTML and "did not confirm it" in PANEL_HTML


def test_panel_restricts_on_the_mac_before_saving():
    i = PANEL_HTML.index("if (restrict)")
    assert PANEL_HTML.index("await apply()", i) < PANEL_HTML.index("/api/apps/obs-studio/config", i)


def test_docs_and_panel_carry_no_em_dash():
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    for rel in ("docs/runbooks/recovery-isolation.md", "obs_studio_app/panel.py"):
        assert "\u2014" not in (root / rel).read_text(encoding="utf-8")
