"""The Settings panel's "Needs action" box: what is wrong and, where one click
can fix it, which fix. Pure functions of data the app already has, so each rule
is unit-tested and the browser holds no policy.

An item is ``{id, stream, text, action}``. ``action`` is ``None`` when no
one-click fix exists (the text then says what a person has to do), otherwise
``{kind, label}`` with kind one of ``install``, ``reconcile``, ``sync-secrets``,
``ensure-scope``.
Nothing here reports healthy: no items means nothing is known to be wrong, and
the panel says "nothing needs action" only when status itself was readable.
"""
from __future__ import annotations


def _item(item_id: str, stream: str | None, text: str, kind: str | None = None, label: str = "") -> dict:
    return {"id": item_id, "stream": stream, "text": text,
            "action": {"kind": kind, "label": label} if kind else None}


def from_status(status: dict, shipped_agent_version: int | None) -> list[dict]:
    """Items derivable from ``obs_status`` (host plus one entry per stream)."""
    items: list[dict] = []
    state = status.get("state")
    if state == "setup_error" and not status.get("streams"):
        err = str(status.get("error") or "")
        if "not configured" in err or "remote_host_id" in err:
            items.append(_item("host", None, "Select the linked host above and save: " + err))
        else:
            items.append(_item("install", None, "OBS setup failed on the host: " + err[:200],
                               "install", "Install / Update OBS"))
    elif state in ("host_offline", "host_not_found", "unreachable"):
        items.append(_item("host", None, f"The host is {state.replace('_', ' ')}: "
                           + str(status.get("error") or "")[:200] + " Nothing can be fixed from here until it is back."))
    elif state == "not_installed":
        items.append(_item("install", None, "OBS Studio and the host agent are not installed on the host.",
                           "install", "Install OBS"))
    elif state == "stale":
        items.append(_item("agent-stale", None, "The host agent stopped updating its state "
                           f"({status.get('age_s')} s ago). Re-running the install restarts it.",
                           "install", "Update / restart agent"))
    version = status.get("agent_version")
    if isinstance(version, int) and shipped_agent_version and version < shipped_agent_version:
        items.append(_item("agent-old", None, f"The host agent is version {version}, this app ships "
                           f"{shipped_agent_version}.", "install", "Update OBS agent"))
    pol = status.get("policy") or {}
    if pol.get("in_sync") is False:
        items.append(_item("policy-global", None, "The Mac enforces a different global restart policy than the one saved "
                           f"here (saved {pol.get('saved')}, Mac {pol.get('enforced')}). The monitor pushes it at its "
                           "next check; Save in Health monitor pushes it now."))
    for sid, entry in sorted((status.get("streams") or {}).items()):
        st = entry.get("state")
        rec = entry.get("recovery") or {}
        if entry.get("registered") and rec.get("in_sync") is False:
            items.append(_item(f"policy-{sid}", sid, f"'{sid}': the Mac enforces {rec.get('enforced')} but "
                               f"{rec.get('saved')} is saved. Reconcile pushes the saved flags.", "reconcile", "Reconcile"))
        if st == "missing_on_host":
            items.append(_item(f"reconcile-{sid}", sid, f"'{sid}' is registered here but the Mac has no such stream.",
                               "reconcile", "Reconcile"))
        elif st == "not_in_registry":
            items.append(_item(f"unknown-{sid}", sid, f"The Mac runs '{sid}' but this app does not know it. "
                               "Add it here with the same id, or remove it on the Mac."))
        elif st == "setup_error":
            items.append(_item(f"setup-{sid}", sid, f"'{sid}' has a setup error: {entry.get('error') or 'unknown'}"))
        if entry.get("registered") and entry.get("page_key") is False and st not in ("missing_on_host", "unknown"):
            items.append(_item(f"pagekey-{sid}", sid, f"'{sid}' has no page key on the Mac.",
                               "sync-secrets", "Re-sync secrets"))
    return items


def from_verify(stream: str, verify: dict) -> list[dict]:
    """Items a stream's last ``obs_verify`` explains: a rejected page key, or a
    page key whose scope blocks the page's audio paths."""
    items: list[dict] = []
    audio = verify.get("audio") or {}
    a_rej = audio.get("audio_key_rejected_paths") or []
    a_blk = audio.get("audio_key_blocked_paths") or []
    page_rej = [x for x in (audio.get("rejected_paths") or []) if x not in a_rej]
    page_blk = [x for x in (audio.get("blocked_paths") or []) if x not in a_blk]
    if page_rej:
        items.append(_item(f"rejected-{stream}", stream,
                           f"'{stream}': the page key was rejected (401) on "
                           + ", ".join(page_rej[:4]) + ".", "sync-secrets", "Re-sync secrets"))
    if page_blk:
        items.append(_item(f"scope-{stream}", stream,
                           f"'{stream}': the page key's scope blocks " + ", ".join(page_blk[:4])
                           + ".", "ensure-scope", "Ensure scope"))
    if a_rej:
        items.append(_item(f"audio-rejected-{stream}", stream,
                           f"'{stream}': the audio key was rejected (401) on " + ", ".join(a_rej[:4]) + ".",
                           "sync-secrets", "Re-sync secrets"))
    if a_blk:
        items.append(_item(f"audio-scope-{stream}", stream,
                           f"'{stream}': the audio key's scope blocks " + ", ".join(a_blk[:4]) + ".",
                           "ensure-scope", "Ensure scope"))
    if audio.get("audio_upstream") and audio.get("audio_key_present") is False:
        items.append(_item(f"audio-key-{stream}", stream,
                           f"'{stream}' has no audio key on the Mac.", "sync-secrets", "Re-sync secrets"))
    page = verify.get("page") or {}
    if page.get("blocked_paths") and not page_blk:
        items.append(_item(f"scope-{stream}", stream,
                           f"'{stream}': the page key's scope blocks " + ", ".join(page["blocked_paths"][:4])
                           + " (the page got a 403). Ensure the scope covers what the page loads.",
                           "ensure-scope", "Ensure scope"))
    if (page.get("conn_state") or "") == "no-access":
        items.append(_item(f"noaccess-{stream}", stream,
                           f"'{stream}': the page key has no role in The AW Office, so the scene is empty. "
                           "Give the key a role in Settings, The AW Office, access."))
    feed = verify.get("office_feed") or {}
    if feed.get("ok") is False:
        items.append(_item(f"feed-{stream}", stream, f"'{stream}': " + str(feed.get("error") or "the Office feed is dead")))
    if verify.get("key_matches_vault") is False:
        items.append(_item(f"key-{stream}", stream,
                           f"'{stream}': the Mac does not hold the vault's current stream key. "
                           "It is re-delivered on the next Start or Restart."))
    return items
