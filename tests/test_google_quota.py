"""Antigravity and Gemini CLI quotas: logins, families, window lengths, and PlanUsage's use."""
import json
import os
from datetime import UTC, datetime

import pytest

from openbus import google_quota, plan_usage
from openbus.google_quota import GoogleQuota, agy_login, family, gemini_login, samples, span
from openbus.history import History
from openbus.plan_usage import PlanUsage

NOW = datetime(2026, 3, 4, 10, tzinfo=UTC).timestamp()
H = 3600


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _agy_item(expires=NOW + H, email="pat@example.com") -> bytes:
    return json.dumps({"token": {"access_token": "tok-a", "token_type": "Bearer",
                                 "expiry": "2026-03-04T03:00:00.123456789-08:00"
                                 if expires is None else _iso(expires)},
                       "auth_method": "consumer", "id_token_email": email}).encode()


# Invented, in retrieveUserQuotaSummary's shape: Gemini used in both windows; the shared
# Claude and GPT pool spent for now (its zero left out, as protobuf may), its week idle
# (so with no reset time at all).
SUMMARY = {"groups": [
    {"displayName": "Gemini Models", "buckets": [
        {"bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": 0.9,
         "resetTime": _iso(NOW + 3 * H)},
        {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0.4,
         "resetTime": _iso(NOW + 2 * H)}]},
    {"displayName": "Claude and GPT models", "buckets": [
        {"bucketId": "3p-weekly", "window": "weekly", "remainingFraction": 1},
        {"bucketId": "3p-5h", "window": "5h", "resetTime": _iso(NOW + H)},
        {"bucketId": "3p-moon", "window": "lunar", "remainingFraction": 1}]}]}
# In fetchAvailableModels' shape: a Gemini pool partly used, a Claude one it calls untouched,
# and an autocomplete model with no reset at all.
MODELS = {"models": {
    "gemini-fast": {"displayName": "Gemini Fast", "modelProvider": "MODEL_PROVIDER_GOOGLE",
                    "quotaInfo": {"remainingFraction": 0.75, "resetTime": _iso(NOW + 2 * H)}},
    "gemini-deep": {"displayName": "Gemini Deep", "modelProvider": "MODEL_PROVIDER_GOOGLE",
                    "quotaInfo": {"remainingFraction": 0.4, "resetTime": _iso(NOW + 2 * H)}},
    "claude-poet": {"displayName": "Claude Poet", "modelProvider": "MODEL_PROVIDER_ANTHROPIC",
                    "quotaInfo": {"remainingFraction": 1, "resetTime": _iso(NOW + 5 * H)}},
    "tab_complete": {"modelProvider": "MODEL_PROVIDER_GOOGLE",
                     "quotaInfo": {"remainingFraction": 1}},
}}


def test_agy_login_reads_gos_nanosecond_expiry():
    login = agy_login(_agy_item(expires=None))
    assert login["token"] == "tok-a" and login["email"] == "pat@example.com"
    assert login["expires"] == datetime(2026, 3, 4, 11, 0, 0, 123456, tzinfo=UTC).timestamp()
    assert agy_login(None) is None and agy_login(b'{"token": {}}') is None
    for expiry in (None, 1772600000):  # a malformed expiry is no login, not a crashed poll
        item = {"token": {"access_token": "t", "expiry": expiry}}
        assert agy_login(json.dumps(item).encode()) is None


def test_gemini_login_from_keyring_else_file(tmp_path):
    (tmp_path / ".gemini").mkdir()
    (tmp_path / ".gemini/google_accounts.json").write_text('{"active": "lee@example.com"}')
    raw = json.dumps({"serverName": "main-account",
                      "token": {"accessToken": "tok-g", "expiresAt": NOW * 1000}}).encode()
    assert gemini_login(raw, tmp_path) == {"token": "tok-g", "expires": NOW,
                                           "email": "lee@example.com"}
    assert gemini_login(None, tmp_path) is None  # signed out
    (tmp_path / ".gemini/oauth_creds.json").write_text(
        json.dumps({"access_token": "tok-f", "expiry_date": NOW * 1000}))
    assert gemini_login(None, tmp_path)["token"] == "tok-f"


def test_window_is_the_shortest_that_fits_and_never_shrinks():
    assert span(5 * H) == 5 * H  # an untouched 5h quota resets 5h out
    assert span(2 * H) == 5 * H
    assert span(20 * H) == 86400
    assert span(3 * 86400) == 7 * 86400
    assert span(2 * H, prior=7 * 86400) == 7 * 86400  # a week's last hours stay a week


def test_family_names_gemini_cli_models():
    assert family("gemini-2.5-flash-lite") == "Flash Lite"
    assert family("gemini-3-pro-preview") == "Pro"
    assert family("models/gemini-2.5-pro") == "Pro"


def test_agy_reads_each_pools_five_hour_and_weekly_limits():
    got = google_quota.agy_samples(SUMMARY, NOW)
    assert [(s["window"], s["seconds"], s["pct"], s["resets_at"]) for s in got] == [
        # Three hours from its reset, a week is still a week: Google names it.
        ("7d Gemini", 7 * 86400, 10.0, NOW + 3 * H), ("5h Gemini", 5 * H, 60.0, NOW + 2 * H),
        # Untouched: its reset only rolls with the clock, so it is a window not yet opened.
        ("7d Claude & GPT", 7 * 86400, 0.0, None), ("5h Claude & GPT", 5 * H, 100.0, NOW + H)]
    with pytest.raises(KeyError):  # a changed shape reads unavailable, never as 0%
        google_quota.agy_samples({}, NOW)


def test_gemini_alone_falls_back_to_the_per_model_quota(monkeypatch, tmp_path):
    """The summary leaves Gemini out for a client it finds too old. The per-model call has it,
    and reports Claude untouched while its pool is spent, so that reading is not used."""
    monkeypatch.setattr(google_quota.time, "time", lambda: NOW)
    monkeypatch.setenv("HOME", str(tmp_path))
    q, calls = _quota({"gemini": _agy_item()}, {
        "retrieveUserQuotaSummary": {"groups": SUMMARY["groups"][1:]},
        "fetchAvailableModels": MODELS})
    [account] = q.accounts([]).values()
    got = q.fetch("antigravity", account, NOW, {})
    assert [(s["window"], s["pct"]) for s in got] == [
        ("7d Claude & GPT", 0.0), ("5h Claude & GPT", 100.0), ("5h Gemini", 60.0)]
    assert [c[0] for c in calls] == ["retrieveUserQuotaSummary", "fetchAvailableModels"]


def test_a_failed_gemini_fallback_keeps_the_summarys_pools(monkeypatch, tmp_path):
    monkeypatch.setattr(google_quota.time, "time", lambda: NOW)
    monkeypatch.setenv("HOME", str(tmp_path))
    q, _ = _quota({"gemini": _agy_item()}, {  # no answer: fetchAvailableModels fails
        "retrieveUserQuotaSummary": {"groups": SUMMARY["groups"][1:]}})
    [account] = q.accounts([]).values()
    got = q.fetch("antigravity", account, NOW, {})
    assert [s["window"] for s in got] == ["7d Claude & GPT", "5h Claude & GPT"]


def test_gemini_cli_buckets_by_family():
    data = {"buckets": [
        {"modelId": "gemini-2.5-pro", "remainingFraction": 0.9, "resetTime": _iso(NOW + 14 * H)},
        {"modelId": "gemini-3-pro-preview", "resetTime": _iso(NOW + 14 * H)},  # spent
        {"modelId": "gemini-2.5-flash", "remainingFraction": 1, "resetTime": _iso(NOW + 14 * H)}]}
    got = samples(google_quota.gemini_quotas(data), NOW, {})
    assert [(s["window"], s["pct"]) for s in got] == [("1d Flash", 0.0), ("1d Pro", 100.0)]


def _quota(items: dict, answers: dict) -> tuple[GoogleQuota, list]:
    calls = []

    def post(base, method, token, body, agent="tmux-rc"):
        calls.append((method, token, body, agent))
        return answers[method]
    return GoogleQuota(read=lambda attrs: items.get(attrs["service"]), post=post), calls


def test_accounts_skip_adc_panes_and_expired_idle_logins(monkeypatch, tmp_path):
    monkeypatch.setattr(google_quota.time, "time", lambda: NOW)
    monkeypatch.setenv("HOME", str(tmp_path))
    q, _ = _quota({"gemini": _agy_item()}, {})
    envs = [("antigravity", {"HOME": str(tmp_path)}, "%1"),
            ("antigravity", {"HOME": str(tmp_path), "AGY_ADC_AUTH": "true"}, "%2")]
    accounts = q.accounts(envs)
    assert list(accounts) == [("antigravity", "pat@example.com")]
    assert accounts[("antigravity", "pat@example.com")]["panes"] == ["%1"]
    q, _ = _quota({"gemini": _agy_item(expires=NOW - 1)}, {})
    assert q.accounts([]) == {}  # expired, and no agy is running to refresh it
    assert list(q.accounts(envs[:1])) == [("antigravity", "pat@example.com")]
    assert q.accounts(envs[1:]) == {}  # an ADC pane never refreshes the keyring login


def test_plan_usage_polls_google_at_ttl_and_names_the_login(monkeypatch, tmp_path):
    monkeypatch.setattr(google_quota.time, "time", lambda: NOW)
    monkeypatch.setenv("HOME", str(tmp_path))
    q, calls = _quota({"gemini": _agy_item()}, {"retrieveUserQuotaSummary": SUMMARY})
    usage = PlanUsage(History(tmp_path / "h.sqlite3"), profiles=list, google=q)
    usage.poll([], lambda _: None, NOW)
    usage.poll([], lambda _: None, NOW + 60)  # inside the TTL: no second request
    assert [(c[0], c[1], c[3]) for c in calls] == [
        ("retrieveUserQuotaSummary", "tok-a", google_quota.AGY_AGENT)]
    # Stored per pool ("5h Gemini"), reported as one series per pool on the plain windows,
    # so they chart beside Claude's and Codex's, the past windows too. A used pool shows
    # the window it has not started as well.
    rows = usage.report(NOW, past=30)
    assert [(a["provider"], a["family"], a["name"], a["error"]) for a in rows] == [
        ("antigravity", "Claude & GPT", "pat@example.com", None),
        ("antigravity", "Gemini", "pat@example.com", None)]
    assert [[(w["window"], w["pct"], w["resets_at"]) for w in r["windows"]] for r in rows] == [
        [("5h", 100.0, (NOW + H) * 1000), ("7d", 0.0, None)],
        [("5h", 60.0, (NOW + 2 * H) * 1000), ("7d", 10.0, (NOW + 3 * H) * 1000)]]


@pytest.mark.parametrize(("settings", "off"), [(None, False), ("{}", True), ("[]", False),
                                               ('{"useG1Credits": false}', True),
                                               ('{"useG1Credits": true}', False)])
def test_an_agy_login_says_its_credits_are_off(monkeypatch, tmp_path, settings, off):
    if settings is not None:
        (tmp_path / "antigravity-cli").mkdir()
        (tmp_path / "antigravity-cli" / "settings.json").write_text(settings)
    usage = PlanUsage(None, profiles=list)
    usage.accounts = {(tool, "pat@example.com"): {"key": "pat@example.com", "homes": [tmp_path],
                                                   "panes": [], "error": "unavailable"}
                      for tool in ("antigravity", "gemini")}
    assert [r.get("credits_off_dirs", []) for r in usage.report(NOW)] == [[str(tmp_path)] * off, []]


def test_a_family_used_once_stays_shown_after_its_window_ends(tmp_path):
    history = History(tmp_path / "h.sqlite3")
    history.record_usage([("antigravity", "pat@example.com", "5h Claude", 5 * H, NOW - 9 * H,
                           40.0, NOW - 6 * H)])
    usage = PlanUsage(history, profiles=list)
    usage.accounts = {("antigravity", "pat@example.com"): {
        "key": "pat@example.com", "homes": [], "panes": [], "name": "pat@example.com",
        "error": None}}
    history.record_usage([("antigravity", "pat@example.com", w, 5 * H, NOW, 0.0, None)
                          for w in ("5h Claude", "5h GPT")])
    [row] = usage.report(NOW)  # Claude read 40% earlier; GPT never moved
    assert row["family"] == "Claude"
    assert row["windows"][0] | {"samples": []} == {
        "window": "5h", "pct": 0.0, "resets_at": None, "samples": []}  # "not started"
    # An unreadable login still says so, though no family shows.
    usage.accounts[("antigravity", "pat@example.com")]["error"] = "unavailable"
    assert [r["error"] for r in usage.report(NOW + plan_usage.STALE_OK + 1)] == ["unavailable"]


def test_gemini_cli_finds_its_project_once(monkeypatch, tmp_path):
    monkeypatch.setattr(google_quota.time, "time", lambda: NOW)
    monkeypatch.setenv("HOME", str(tmp_path))
    raw = json.dumps({"token": {"accessToken": "tok-g", "expiresAt": (NOW + H) * 1000}}).encode()
    q, calls = _quota({"gemini-cli-oauth": raw}, {
        "loadCodeAssist": {"cloudaicompanionProject": "invented-project"},
        "retrieveUserQuota": {"buckets": [{"modelId": "gemini-2.5-pro", "remainingFraction": 0.5,
                                           "resetTime": _iso(NOW + 9 * H)}]}})
    [(key, account)] = q.accounts([]).items()
    assert key[0] == "gemini"
    q.fetch("gemini", account, NOW, {})
    q.fetch("gemini", account, NOW, {})
    assert [c[0] for c in calls] == ["loadCodeAssist", "retrieveUserQuota", "retrieveUserQuota"]
    assert calls[-1][2] == {"project": "invented-project"}


def test_an_answer_with_no_metered_model_is_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(google_quota.time, "time", lambda: NOW)
    monkeypatch.setenv("HOME", str(tmp_path))
    q, _ = _quota({"gemini": _agy_item()}, {
        "retrieveUserQuotaSummary": {"groups": []},
        "fetchAvailableModels": {"models": {"tab_complete": MODELS["models"]["tab_complete"]}}})
    [account] = q.accounts([]).values()
    with pytest.raises(ValueError, match="no quota"):
        q.fetch("antigravity", account, NOW, {})


def _file_homes(tmp_path, accounts=None):
    """Gemini CLI file logins in homes a (expired) and b (live)."""
    for home, expires in (("a", NOW - 1), ("b", NOW + H)):
        (tmp_path / home / ".gemini").mkdir(parents=True)
        (tmp_path / home / ".gemini/oauth_creds.json").write_text(
            json.dumps({"access_token": f"tok-{home}", "expiry_date": expires * 1000}))
        if accounts:
            (tmp_path / home / ".gemini/google_accounts.json").write_text(accounts)


def test_a_gemini_pane_keeps_only_its_own_homes_expired_login(monkeypatch, tmp_path):
    monkeypatch.setattr(google_quota.time, "time", lambda: NOW)
    _file_homes(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "a"))
    q, _ = _quota({}, {})
    accounts = q.accounts([("gemini", {"HOME": str(tmp_path / "b")}, "%1")])
    assert [a["login"]["token"] for a in accounts.values()] == ["tok-b"]
    assert [a["login"]["token"] for a in q.accounts([]).values()] == ["tok-b"]  # pane closed


def test_two_file_homes_on_one_email_use_the_live_token(monkeypatch, tmp_path):
    monkeypatch.setattr(google_quota.time, "time", lambda: NOW)
    _file_homes(tmp_path, '{"active": "pat@example.com"}')
    monkeypatch.setenv("HOME", str(tmp_path / "a"))
    q, _ = _quota({}, {})
    [account] = q.accounts([("gemini", {"HOME": str(tmp_path / h)}, h) for h in "ab"]).values()
    assert account["login"]["token"] == "tok-b"


def test_a_family_used_under_another_window_length_stays_shown(tmp_path):
    history = History(tmp_path / "h.sqlite3")
    history.record_usage([("antigravity", "pat@example.com", "7d Claude", 7 * 86400,
                           NOW - 9 * H, 40.0, NOW - 6 * H),
                          ("antigravity", "pat@example.com", "5h Claude", 5 * H, NOW, 0.0, None)])
    usage = PlanUsage(history, profiles=list)
    assert usage._used("antigravity", "pat@example.com", NOW, "5h Claude")
    assert not usage._used("antigravity", "pat@example.com", NOW, "5h GPT")


def test_a_keyring_gemini_login_is_one_account_across_homes(monkeypatch, tmp_path):
    monkeypatch.setattr(google_quota.time, "time", lambda: NOW)
    for home, email, at in (("a", "old@example.com", NOW - H), ("b", "new@example.com", NOW)):
        (tmp_path / home / ".gemini").mkdir(parents=True)
        accounts_file = tmp_path / home / ".gemini/google_accounts.json"
        accounts_file.write_text(json.dumps({"active": email}))
        os.utime(accounts_file, (at, at))
    monkeypatch.setenv("HOME", str(tmp_path / "a"))
    raw = json.dumps({"token": {"accessToken": "tok-g", "expiresAt": (NOW + H) * 1000}}).encode()
    q, _ = _quota({"gemini-cli-oauth": raw}, {})
    envs = [("gemini", {"HOME": str(tmp_path / "a")}, "%1"),
            ("gemini", {"GEMINI_CLI_HOME": str(tmp_path / "b")}, "%2")]
    [(key, account)] = q.accounts(envs).items()  # one slot, so one account, not one per home
    assert key == ("gemini", "new@example.com")  # named by the home that signed in last
    assert account["panes"] == ["%1", "%2"]
    [key] = q.accounts(envs[:1])  # the last pane under "b" closed: the same login's name
    assert key == ("gemini", "new@example.com")


def test_a_panes_project_alias_is_kept_once_the_pane_closes(monkeypatch, tmp_path):
    monkeypatch.setattr(google_quota.time, "time", lambda: NOW)
    monkeypatch.setenv("HOME", str(tmp_path))
    raw = json.dumps({"token": {"accessToken": "tok-g", "expiresAt": (NOW + H) * 1000}}).encode()
    q, calls = _quota({"gemini-cli-oauth": raw}, {"retrieveUserQuota": {"buckets": [
        {"modelId": "gemini-2.5-pro", "remainingFraction": 0.5, "resetTime": _iso(NOW + 9 * H)}]}})
    pane = ("gemini", {"HOME": str(tmp_path), "GOOGLE_CLOUD_PROJECT_ID": "invented-alias"}, "%1")
    [account] = q.accounts([pane]).values()
    q.fetch("gemini", account, NOW, {})
    [idle] = q.accounts([]).values()  # the pane closed: no loadCodeAssist, the same project
    q.fetch("gemini", idle, NOW, {})
    quota = ("retrieveUserQuota", {"project": "invented-alias"})
    assert [(c[0], c[2]) for c in calls] == [quota, quota]


def test_keyring_reads_an_unlocked_item_only(monkeypatch):
    """A locked item, or no bus at all, reads as nobody signed in: never a desktop prompt."""
    class Bus:
        def __init__(self, unlocked):
            self.unlocked, self.calls = unlocked, []

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def send_and_get_reply(self, msg, timeout):
            self.calls.append(msg.header.fields[3])  # the member called
            body = {"OpenSession": (None, "/s"), "SearchItems": (self.unlocked, ["/locked"]),
                    "GetSecrets": ({"/item": ("/s", b"", b"secret", "text/plain")},)}
            return type("Reply", (), {"body": body[self.calls[-1]]})()

    for unlocked, secret in (([], None), (["/item"], b"secret")):
        bus = Bus(unlocked)
        monkeypatch.setattr(google_quota, "open_dbus_connection", lambda _b=bus, **_: _b)
        assert google_quota.keyring({"service": "gemini"}) == secret
        assert ("GetSecrets" in bus.calls) == bool(unlocked)  # a locked item is never unlocked

    def gone(**_):
        raise ConnectionRefusedError
    monkeypatch.setattr(google_quota, "open_dbus_connection", gone)
    assert google_quota.keyring({"service": "gemini"}) is None
