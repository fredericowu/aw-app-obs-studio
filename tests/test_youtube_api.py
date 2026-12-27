"""YouTube broadcast lifecycle against a fake transport: no live YouTube call, no real secret."""
import json
import logging
import urllib.parse

import pytest

from obs_studio_app import registry, secrets_client, youtube, youtube_api as ya

KEY = "SENTINEL-STREAM-KEY-abcd-1234"
REFRESH = "SENTINEL-REFRESH-TOKEN"
ACCESS = "SENTINEL-ACCESS-TOKEN"
CSEC = "SENTINEL-CLIENT-SECRET"
INGEST = "rtmps://SENTINEL-INGEST.example/live2"
SECRETS = {"youtube_oauth_client": json.dumps({"client_id": "cid", "client_secret": CSEC}),
           "youtube_oauth_refresh_token": REFRESH, "youtube_stream_key": KEY}


def fetch(name, reason):
    if name not in SECRETS:
        raise secrets_client.SecretError(f"secret '{name}' does not exist")
    return SECRETS[name]


class Fake:
    """A tiny YouTube: one liveStream, optional existing broadcasts."""

    def __init__(self, stream_status="active", broadcasts=None, token_status=200, monitor=False):
        self.calls, self.broadcasts = [], list(broadcasts or [])
        self.stream_status, self.token_status, self.monitor = stream_status, token_status, monitor

    def __call__(self, method, url, headers, data):
        path = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(path.query))
        route = path.path.rsplit("/youtube/v3/", 1)[-1] if "/youtube/v3/" in url else path.path
        self.calls.append((method, route, q))
        if url == ya.TOKEN_URL:
            assert REFRESH in data.decode() and "refresh_token" in data.decode()
            if self.token_status != 200:
                return self.token_status, {"error": "invalid_grant"}
            return 200, {"access_token": ACCESS, "expires_in": 3600}
        assert headers["Authorization"] == f"Bearer {ACCESS}"
        if route == "liveStreams":
            item = {"id": "S1", "cdn": {"ingestionInfo": {"streamName": KEY, "ingestionAddress": INGEST}},
                    "status": {"streamStatus": self.stream_status, "healthStatus": {"status": "good"}}}
            return 200, {"items": [item]}
        if route == "liveBroadcasts" and method == "GET":
            if "id" in q:
                return 200, {"items": [b for b in self.broadcasts if b["id"] == q["id"]]}
            return 200, {"items": self.broadcasts}
        if route == "liveBroadcasts" and method == "POST":
            body = json.loads(data)
            b = {"id": "B1", "status": {"lifeCycleStatus": "created", "privacyStatus": body["status"]["privacyStatus"]},
                 "contentDetails": {"monitorStream": {"enableMonitorStream": self.monitor}}}
            self.broadcasts.append(b)
            return 200, b
        if route == "liveBroadcasts/bind":
            b = next(x for x in self.broadcasts if x["id"] == q["id"])
            b["contentDetails"]["boundStreamId"] = q["streamId"]
            b["status"]["lifeCycleStatus"] = "ready"
            return 200, b
        if route == "liveBroadcasts/transition":
            b = next(x for x in self.broadcasts if x["id"] == q["id"])
            b["status"]["lifeCycleStatus"] = q["broadcastStatus"]
            return 200, b
        return 404, {}

    def verbs(self):
        return [r for _, r, _ in self.calls]


def session(fake):
    return ya.Session(transport=fake, fetch=fetch)


def entry(**kw):
    return {"id": "radio", "stream_key_secret": "youtube_stream_key", **kw}


def test_creates_binds_and_goes_live_private_by_default():
    f = Fake()
    out = ya.ensure_broadcast(session(f), "radio", entry(), KEY, sleep=lambda s: None)
    assert out == {"broadcast_id": "B1", "lifecycle": "live", "privacy": "private", "actions": ["created", "bound", "live"]}
    assert f.broadcasts[0]["status"]["privacyStatus"] == "private"


def test_public_only_when_set_explicitly():
    f = Fake()
    out = ya.ensure_broadcast(session(f), "radio", entry(youtube_privacy="public"), KEY, sleep=lambda s: None)
    assert out["privacy"] == "public"


def test_monitored_broadcast_goes_through_testing_then_live():
    f = Fake(monitor=True)
    out = ya.ensure_broadcast(session(f), "radio", entry(), KEY, sleep=lambda s: None)
    assert out["actions"] == ["created", "bound", "testing", "live"]


def test_idempotent_second_call_is_a_noop():
    f = Fake()
    sess = session(f)
    ya.ensure_broadcast(sess, "radio", entry(), KEY, sleep=lambda s: None)
    n = len(f.calls)
    out = ya.ensure_broadcast(sess, "radio", entry(youtube_broadcast_id="B1"), KEY, sleep=lambda s: None)
    assert out["actions"] == [] and out["lifecycle"] == "live"
    assert not [c for c in f.calls[n:] if c[0] == "POST"]       # nothing written
    assert len(f.broadcasts) == 1                                 # no duplicate broadcast


def test_reuses_pinned_unbound_broadcast_and_binds_it():
    pre = {"id": "OLD", "status": {"lifeCycleStatus": "ready", "privacyStatus": "private"}, "contentDetails": {}}
    f = Fake(broadcasts=[pre])
    out = ya.ensure_broadcast(session(f), "radio", entry(youtube_broadcast_id="OLD"), KEY, sleep=lambda s: None)
    assert out["broadcast_id"] == "OLD" and out["actions"] == ["bound", "live"]


def test_complete_broadcast_is_not_reused():
    done = {"id": "DONE", "status": {"lifeCycleStatus": "complete"}, "contentDetails": {"boundStreamId": "S1"}}
    f = Fake(broadcasts=[done])
    out = ya.ensure_broadcast(session(f), "radio", entry(youtube_broadcast_id="DONE"), KEY, sleep=lambda s: None)
    assert out["broadcast_id"] == "B1" and "created" in out["actions"]


def test_waits_for_active_ingest_then_gives_up_without_transition():
    f = Fake(stream_status="inactive")
    with pytest.raises(ya.YouTubeError, match="active ingest"):
        ya.ensure_broadcast(session(f), "radio", entry(), KEY, sleep=lambda s: None, wait_s=0)
    assert "liveBroadcasts/transition" not in f.verbs()


def test_key_matching_no_stream_is_a_clear_error():
    with pytest.raises(ya.YouTubeError, match="no YouTube liveStream"):
        ya.ensure_broadcast(session(Fake()), "radio", entry(), "OTHER-KEY", sleep=lambda s: None)


def test_oauth_client_formats():
    assert ya._parse_client('{"installed": {"client_id": "a", "client_secret": "b"}}') == ("a", "b")
    assert ya._parse_client("a:b") == ("a", "b")
    with pytest.raises(ya.NeedsOAuth):
        ya._parse_client("junk")


def test_refused_refresh_token_is_needs_oauth():
    with pytest.raises(ya.NeedsOAuth, match="one-time consent"):
        session(Fake(token_status=400)).token()


def test_missing_secrets_are_needs_oauth_and_no_network():
    def boom(*a):
        raise AssertionError("no network without credentials")
    sess = ya.Session(transport=boom, fetch=lambda n, r: (_ for _ in ()).throw(secrets_client.SecretError("missing")))
    with pytest.raises(ya.NeedsOAuth):
        sess.token()


def test_token_is_cached():
    f = Fake()
    sess = session(f)
    sess.call("GET", "liveStreams", {"part": "id", "mine": "true"})
    sess.call("GET", "liveStreams", {"part": "id", "mine": "true"})
    assert sum(1 for c in f.calls if c[1] == "/token" or "oauth2" in c[1]) <= 1


def _reg_with(tmp_path, **kw):
    reg = registry.Registry(str(tmp_path / "d"))
    reg.add({"id": "radio", "page_url": "https://h.test/r", "stream_key_secret": "youtube_stream_key", **kw}, 3)
    return reg


def test_ensure_for_stream_stores_broadcast_id_and_status_without_secrets(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("AW_WORKSPACE_HOME", str(tmp_path / "home"))
    reg = _reg_with(tmp_path)
    caplog.set_level(logging.DEBUG)
    out = ya.ensure_for_stream("radio", session(Fake()), reg, sleep=lambda s: None, configured=True)
    assert out["ok"] and out["broadcast_id"] == "B1"
    assert reg.get("radio")["youtube_broadcast_id"] == "B1"
    blob = json.dumps(out) + open(reg.path).read() + open(ya.status_path()).read() + caplog.text
    for secret in (KEY, REFRESH, ACCESS, CSEC, INGEST, "SENTINEL"):
        assert secret not in blob


def test_errors_never_leak_secrets(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("AW_WORKSPACE_HOME", str(tmp_path / "home"))
    reg = _reg_with(tmp_path)
    caplog.set_level(logging.DEBUG)
    out = ya.ensure_for_stream("radio", session(Fake(stream_status="inactive")), reg, sleep=lambda s: None,
                               wait_s=0, configured=True)
    out2 = ya.ensure_for_stream("radio", session(Fake(token_status=400)), reg, configured=True)
    assert out["status"] == "error" and out2["status"] == "needs_oauth"
    blob = json.dumps([out, out2]) + open(ya.status_path()).read() + caplog.text
    assert "SENTINEL" not in blob


def test_ensure_for_stream_without_credentials_is_needs_oauth(tmp_path, monkeypatch):
    monkeypatch.setenv("AW_WORKSPACE_HOME", str(tmp_path / "home"))
    reg = _reg_with(tmp_path)
    out = ya.ensure_for_stream("radio", session(Fake()), reg, configured=False)
    assert out["status"] == "needs_oauth" and not out["ok"]
    assert "youtube_broadcast_id" not in reg.get("radio")


def test_registry_youtube_privacy_validation(tmp_path):
    reg = _reg_with(tmp_path, youtube_privacy="unlisted")
    assert reg.get("radio")["youtube_privacy"] == "unlisted"
    with pytest.raises(registry.RegistryError):
        reg.update("radio", {"youtube_privacy": "everyone"})
    _, new = reg.update("radio", {"youtube_privacy": ""})
    assert "youtube_privacy" not in new


def scrape(live=None):
    return lambda bid: {"status": live or "unknown", "reason": "x"}


def test_verify_uses_api_when_configured():
    live = {"id": "B1", "status": {"lifeCycleStatus": "live"}, "contentDetails": {"boundStreamId": "S1"}}
    out = ya.verify_state("B1", scrape(), session(Fake(broadcasts=[live])), configured=True)
    assert out["status"] == "live" and out["source"] == "api" and out["stream_status"] == "active"
    ready = {"id": "B1", "status": {"lifeCycleStatus": "ready"}, "contentDetails": {}}
    assert ya.verify_state("B1", scrape(), session(Fake(broadcasts=[ready])), configured=True)["status"] == "not_live"


def test_verify_without_credentials_is_needs_oauth_never_ok():
    out = ya.verify_state("B1", scrape(), configured=False)
    assert out["status"] == "needs_oauth"
    out = ya.verify_state("B1", scrape("live"), configured=False)   # scraper may still say live, flagged
    assert out["status"] == "live" and out["oauth"] == "needs_oauth" and out["source"] == "scraper"


def test_verify_expired_token_reports_needs_oauth():
    out = ya.verify_state("B1", scrape(), session(Fake(token_status=400)), configured=True)
    assert out["status"] == "needs_oauth"


def test_verify_survives_real_scraper_signature():
    assert ya.verify_state(None, youtube.watch_state, configured=False)["status"] == "needs_oauth"


# ---- per-stream OAuth secret NAMES (default to the shared names when unset)

def _lister(*names):
    return lambda method, path: (200, {"secrets": [{"name": n} for n in names]})


def test_secret_names_default_and_override():
    assert ya.secret_names(None) == ("youtube_oauth_client", "youtube_oauth_refresh_token")
    assert ya.secret_names({}) == ("youtube_oauth_client", "youtube_oauth_refresh_token")
    assert ya.secret_names({"youtube_oauth_client_secret": "c2", "youtube_oauth_refresh_secret": "r2"}) == ("c2", "r2")


def test_credentials_configured_checks_the_streams_own_names():
    custom = {"youtube_oauth_client_secret": "c2", "youtube_oauth_refresh_secret": "r2"}
    assert ya.credentials_configured(_lister("youtube_oauth_client", "youtube_oauth_refresh_token"))
    assert not ya.credentials_configured(_lister("youtube_oauth_client", "youtube_oauth_refresh_token"), custom)
    assert ya.credentials_configured(_lister("c2", "r2"), custom)
    assert not ya.credentials_configured(_lister("c2", "r2"))


def test_session_fetches_the_configured_secret_names():
    seen = []

    def fetch_named(name, reason):
        seen.append(name)
        return json.dumps({"client_id": "id", "client_secret": CSEC}) if name == "c2" else REFRESH
    sess = ya.Session(transport=Fake(), fetch=fetch_named,
                      entry={"youtube_oauth_client_secret": "c2", "youtube_oauth_refresh_secret": "r2"})
    sess.token()
    assert seen == ["c2", "r2"]


def test_refused_refresh_token_names_the_streams_refresh_secret():
    sess = ya.Session(transport=Fake(token_status=400), fetch=fetch, entry={"youtube_oauth_refresh_secret": "r2"})
    with pytest.raises(ya.NeedsOAuth, match="secret 'r2'"):
        sess.token()


def test_session_default_names_unchanged():
    seen = []
    ya.Session(transport=Fake(), fetch=lambda n, r: (seen.append(n), fetch(n, r))[1]).token()
    assert seen == ["youtube_oauth_client", "youtube_oauth_refresh_token"]


def test_registry_oauth_secret_names_validate_clear_and_hold_names_only(tmp_path):
    reg = _reg_with(tmp_path, youtube_oauth_client_secret="c2", youtube_oauth_refresh_secret="r2")
    assert reg.get("radio")["youtube_oauth_client_secret"] == "c2"
    with pytest.raises(registry.RegistryError, match="NAME"):
        reg.update("radio", {"youtube_oauth_refresh_secret": "has space"})
    _, new = reg.update("radio", {"youtube_oauth_client_secret": ""})
    assert "youtube_oauth_client_secret" not in new and new["youtube_oauth_refresh_secret"] == "r2"


def test_ensure_for_stream_reports_the_streams_secret_names_when_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("AW_WORKSPACE_HOME", str(tmp_path / "home"))
    reg = _reg_with(tmp_path, youtube_oauth_client_secret="c2", youtube_oauth_refresh_secret="r2")
    monkeypatch.setattr(secrets_client, "_call", _lister("youtube_oauth_client", "youtube_oauth_refresh_token"))
    out = ya.ensure_for_stream("radio", None, reg)
    assert out["status"] == "needs_oauth" and "c2 / r2" in out["reason"]


def test_verify_state_uses_the_entry_names():
    custom = {"youtube_oauth_client_secret": "c2", "youtube_oauth_refresh_secret": "r2"}
    out = ya.verify_state(None, scrape(), configured=False, entry=custom)
    assert out["status"] == "needs_oauth" and "c2, r2" in out["reason"]
