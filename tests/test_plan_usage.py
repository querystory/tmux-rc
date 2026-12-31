"""Plan-limit sources, account discovery, and the projection the trend line draws."""
import io
import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from openbus import google_quota, plan_usage
from openbus.history import History
from openbus.plan_usage import PlanUsage, claude_samples, codex_samples, ended, project, read_codex
from tests.helpers import codex_signed_in, jsonl

NOW = datetime(2026, 10, 8, 12, tzinfo=UTC).timestamp()


def _event(rate_limits, stamp="2026-10-08T12:00:00Z"):
    return {"timestamp": stamp, "type": "event_msg",
            "payload": {"type": "token_count", "rate_limits": rate_limits}}


def test_codex_names_windows_by_length_not_slot():
    # A weekly-only plan reports its week as `primary`, with no secondary.
    weekly = {"limit_id": "codex", "primary": {"used_percent": 6.0, "window_minutes": 10080,
                                               "resets_at": NOW + 86400}, "secondary": None}
    assert codex_samples(_event(weekly)) == [
        {"window": "7d", "seconds": 604800, "t": NOW, "pct": 6.0, "resets_at": NOW + 86400}]
    # Older Codex builds give seconds-until-reset instead of an epoch.
    both = {"primary": {"used_percent": 40, "window_minutes": 300, "resets_in_seconds": 600},
            "secondary": {"used_percent": 7, "window_minutes": 10080, "resets_at": NOW + 9}}
    assert [(s["window"], s["pct"], s["resets_at"]) for s in codex_samples(_event(both))] == [
        ("5h", 40.0, NOW + 600), ("7d", 7.0, NOW + 9)]
    other = {"limit_id": "premium", "primary": {"used_percent": 1, "window_minutes": 300}}
    assert codex_samples(_event(other)) == []


def test_read_codex_takes_the_newest_logged_limits(tmp_path):
    day = tmp_path / "sessions/2026/10/08"
    limits = {"primary": {"used_percent": 3, "window_minutes": 10080, "resets_at": NOW}}
    newer = {"primary": {"used_percent": 5, "window_minutes": 10080, "resets_at": NOW}}
    lines = [_event(limits, "2026-10-08T11:00:00Z"), _event(newer), _event(None),
             {"timestamp": "2026-10-08T12:01:00Z", "type": "response_item", "payload": {}}]
    jsonl(day / "rollout.jsonl", lines)
    assert [s["pct"] for s in read_codex(tmp_path)] == [5.0]
    # A log touched later but holding an older event does not win.
    older = tmp_path / "sessions/2026/10/07"
    older.mkdir(parents=True)
    (older / "rollout.jsonl").write_text(json.dumps(_event(limits, "2026-10-07T09:00:00Z")))
    assert [s["pct"] for s in read_codex(tmp_path)] == [5.0]
    assert read_codex(tmp_path / "missing") == []


def test_read_codex_counts_a_session_for_the_login_it_ran_on(tmp_path):
    week = lambda pct: {"primary": {"used_percent": pct, "window_minutes": 10080}}  # noqa: E731
    meta = lambda user: {"type": "session_meta", "payload": {  # noqa: E731
        "creator_user_id": user, "creator_account_id": "ws-1"}}
    day = tmp_path / "sessions/2026/10/08"
    # A session still running on the home's previous login logs after the sign-in ...
    jsonl(day / "a.jsonl", [meta("user-a"), _event(week(90), "2026-10-08T12:05:00Z")])
    jsonl(day / "b.jsonl", [meta("user-b"), _event(week(19), "2026-10-08T12:01:00Z")])
    # ... and one from a Codex too old to say counts only if logged since the sign-in.
    jsonl(day / "c.jsonl", [_event(week(50), "2026-10-08T11:00:00Z")])
    a, b = (plan_usage._login_key(u, "ws-1") for u in ("user-a", "user-b"))
    assert [s["pct"] for s in read_codex(tmp_path, b, NOW)] == [19.0]
    assert [s["pct"] for s in read_codex(tmp_path, a, NOW)] == [90.0]
    assert [s["pct"] for s in read_codex(tmp_path, b, NOW - 7200)] == [19.0]
    assert [s["pct"] for s in read_codex(tmp_path, "someone-else", NOW - 7200)] == [50.0]
    assert read_codex(tmp_path, "someone-else", NOW) == []
    # Another login's busy sessions, touched since, do not crowd this login's reading out.
    os.utime(day / "b.jsonl", (NOW, NOW))
    for i in range(plan_usage.CODEX_FILES + 1):  # all touched after b.jsonl
        jsonl(day / f"x{i}.jsonl", [meta("user-a"), _event(week(1), "2026-10-08T12:06:00Z")])
        os.utime(day / f"x{i}.jsonl", (NOW + 600 + i, NOW + 600 + i))
    assert [s["pct"] for s in read_codex(tmp_path, b, NOW)] == [19.0]


def test_a_codex_login_file_that_is_no_file_names_no_login(tmp_path):
    (tmp_path / "auth.json").mkdir()
    before = len(list(Path("/proc/self/fd").iterdir()))
    assert plan_usage.codex_login(tmp_path) == (None, 0.0)
    assert len(list(Path("/proc/self/fd").iterdir())) == before  # nothing left open


def test_claude_response_windows():
    data = {"five_hour": None, "seven_day": {"utilization": 77.0,
                                             "resets_at": "2026-10-09T04:00:00.071697+00:00"},
            "seven_day_opus": {"utilization": 1}}
    assert claude_samples(data, NOW) == [
        {"window": "5h", "seconds": 18000, "t": NOW, "pct": 0.0, "resets_at": None},
        {"window": "7d", "seconds": 604800, "t": NOW, "pct": 77.0,
         "resets_at": datetime(2026, 10, 9, 4, 0, 0, 71697, tzinfo=UTC).timestamp()}]


def test_per_model_weekly_limits_come_from_the_scoped_limits():
    resets = "2026-10-09T04:00:00+00:00"
    model = lambda name: {"model": {"id": None, "display_name": name}}  # noqa: E731
    data = {"five_hour": None, "seven_day": None, "limits": [
        {"kind": "weekly_all", "percent": 22, "resets_at": resets, "scope": None},
        {"kind": "weekly_scoped", "percent": 13, "resets_at": resets, "scope": model("Fable")},
        {"kind": "weekly_scoped", "percent": None, "resets_at": None, "scope": model("Opus")},
        {"kind": "weekly_scoped", "percent": 5, "resets_at": resets, "scope": {"model": None}}]}
    assert [(s["window"], s["seconds"], s["pct"], s["resets_at"])
            for s in claude_samples(data, NOW)[2:]] == [
        ("7d Fable", 604800, 13.0, datetime(2026, 10, 9, 4, tzinfo=UTC).timestamp()),
        ("7d Opus", 604800, 0.0, None)]  # null: not yet opened, like a null window
    assert len(claude_samples({**data, "limits": None}, NOW)) == 2


def test_a_changed_claude_shape_is_an_error_not_zero():
    with pytest.raises(KeyError):
        claude_samples({"seven_day": {"utilization": 5}}, NOW)


def test_expired_token_is_unavailable_without_a_request(tmp_path, monkeypatch):
    (tmp_path / ".credentials.json").write_text(json.dumps(
        {"claudeAiOauth": {"accessToken": "x", "expiresAt": (NOW - 1) * 1000}}))
    monkeypatch.setattr(plan_usage.OPENER, "open", pytest.fail)
    with pytest.raises(PermissionError):
        plan_usage.fetch_claude(tmp_path, NOW)


def _token(config):
    (config / ".credentials.json").write_text(json.dumps(
        {"claudeAiOauth": {"accessToken": "x", "expiresAt": (NOW + 3600) * 1000}}))


def _opener(monkeypatch, *errors):
    """An opener raising each error in turn, then answering; returns the calls made."""
    calls, body = [], json.dumps({"five_hour": None, "seven_day": None}).encode()

    def open_(request, timeout):
        calls.append(request)
        if len(calls) <= len(errors):
            raise errors[len(calls) - 1]
        return io.BytesIO(body)
    monkeypatch.setattr(plan_usage.OPENER, "open", open_)
    monkeypatch.setattr(plan_usage.time, "sleep", lambda s: None)
    return calls


def test_a_network_blip_is_retried_once(tmp_path, monkeypatch):
    _token(tmp_path)
    calls = _opener(monkeypatch, TimeoutError())
    assert [s["window"] for s in plan_usage.fetch_claude(tmp_path, NOW)] == ["5h", "7d"]
    calls = _opener(monkeypatch, plan_usage.urllib.error.URLError("down"), TimeoutError())
    with pytest.raises(TimeoutError):
        plan_usage.fetch_claude(tmp_path, NOW)
    assert len(calls) == 2


def test_an_http_status_is_not_retried(tmp_path, monkeypatch):
    _token(tmp_path)
    calls = _opener(monkeypatch, plan_usage.urllib.error.HTTPError(
        plan_usage.USAGE_URL, 401, "Unauthorized", {}, None))
    with pytest.raises(plan_usage.urllib.error.HTTPError):
        plan_usage.fetch_claude(tmp_path, NOW)
    assert len(calls) == 1


def test_projection_extends_the_fitted_pace_to_the_reset():
    hour, start = 3600, NOW
    # 10% an hour, steadily: 30% at 3h, so 50% by the 5h reset and no limit hit.
    steady = [(start + h * hour, 10.0 * h) for h in (1, 2, 3)]
    assert project(steady, start + 5 * hour, 5 * hour, start + 3 * hour) == {
        "projected": 50.0, "limit_at": None}
    # 25% an hour reaches 100% at 4h, an hour before the reset.
    fast = [(start + h * hour, 25.0 * h) for h in (1, 2, 3)]
    assert project(fast, start + 5 * hour, 5 * hour, start + 3 * hour) == {
        "projected": 125.0, "limit_at": start + 4 * hour}
    # 20% an hour lands on exactly 100% at the reset: not before it, so no warning.
    even = [(start + h * hour, 20.0 * h) for h in (1, 2, 3)]
    assert project(even, start + 5 * hour, 5 * hour, start + 3 * hour)["limit_at"] is None
    # Quiet since: the pace slows, so the forecast moves out instead of into the past.
    later = project(fast, start + 5 * hour, 5 * hour, start + 3.5 * hour)
    assert start + 4 * hour < later["limit_at"] < start + 5 * hour
    assert project(fast, start + 5 * hour, 5 * hour, start + 4.5 * hour)["limit_at"] is None
    # Samples from the previous window are not this window's pace.
    assert project([(start - hour, 90.0)], start + 5 * hour, 5 * hour, start)["projected"] == 0.0


def test_projection_waits_for_a_fifth_of_the_window_before_trusting_a_fast_pace():
    hour, start, week = 3600, NOW, 7 * 86400
    # Just reset: 0 to 3% in the first 75 minutes of a week fits ~60%/day; over the
    # 33.6h basis it is ~2%/day, so no false "full".
    reset = [(start + m * 60, pct) for m, pct in ((25, 1.0), (35, 2.0), (60, 3.0), (74, 3.0))]
    early = project(reset, start + week, week, start + 75 * 60)
    assert early["limit_at"] is None and early["projected"] < 25
    # Heavy use from the start still fills: 30% in 3h is 30% per 33.6h even at the floor.
    heavy = [(start + h * hour, 10.0 * h) for h in (1, 2, 3)]
    assert project(heavy, start + week, week, start + 3 * hour)["limit_at"] is not None
    # Past the basis, the fitted pace stands: 15%/day reaches 100% on day 6.7, before the reset.
    mid = [(start + d * 86400, 15.0 * d) for d in (0.5, 1, 1.5, 2)]
    assert project(mid, start + week, week, start + 2 * 86400) == {
        "projected": 105.0, "limit_at": start + 100 / 15 * 86400}


def _claude_home(path, uuid, email):
    path.mkdir(parents=True)
    (path / ".claude.json").write_text(json.dumps(
        {"oauthAccount": {"accountUuid": uuid, "emailAddress": email}}))
    return path


def test_two_claude_config_dirs_are_two_accounts_fetched_once_each(tmp_path, monkeypatch):
    home = tmp_path / "home"
    work = _claude_home(tmp_path / "claude-work", "u-work", "dev@example.com")
    _claude_home(home / ".claude", "u-home", "me@example.com")
    (home / ".claude.json").write_text((home / ".claude/.claude.json").read_text())
    monkeypatch.setattr(plan_usage.os, "environ", {"HOME": str(home)})  # the daemon's own
    envs = {"1": {"HOME": str(home), "CLAUDE_CONFIG_DIR": str(work)},
            "2": {"HOME": str(home), "CLAUDE_CONFIG_DIR": f"{work}/../{work.name}/"},  # an alias
            "3": {"HOME": f"{home}/../{home.name}"}}  # an alias too
    monkeypatch.setattr(plan_usage, "pane_env", lambda pid, tool: envs[pid])
    fetched = []

    def fetch(config, now):
        fetched.append(config)
        return claude_samples({"five_hour": {"utilization": 10 if config == work else 60,
                                             "resets_at": "2026-10-08T14:00:00+00:00"},
                               "seven_day": None}, now)

    usage = PlanUsage(History(tmp_path / "h.sqlite3"), fetch=fetch)
    panes = [{"pane_id": f"%{i}", "tool": "claude"} for i in "123"]
    usage.poll(panes, lambda pane_id: pane_id[1:], now=NOW)
    usage.poll(panes, lambda pane_id: pane_id[1:], now=NOW + 60)  # inside the TTL: no fetch
    assert sorted(fetched) == sorted([work, home / ".claude"])
    report = usage.report(now=NOW)
    assert [(a["dirs"], a["panes"], a["windows"][0]["pct"]) for a in report] == [
        ([str(work)], ["%1", "%2"], 10.0), ([str(home / ".claude")], ["%3"], 60.0)]
    # Sure of a pane's login only as read from the agent holding its terminal: %1's
    # holds it, %2's is suspended, and %3's env is unreadable (another user's).
    monkeypatch.setattr(plan_usage, "_held", lambda pid, tool: {"1": "a1", "3": "a3"}.get(pid))
    environ = {"a1": "\0".join(f"{k}={v}" for k, v in envs["1"].items()), "a3": ""}
    argv = {"a1": "claude\0"}
    monkeypatch.setattr(plan_usage.tmux, "proc_read", lambda pid, name: (
        environ if name == "environ" else argv).get(pid, ""))
    project = tmp_path / "project"
    (project / ".claude").mkdir(parents=True)
    monkeypatch.setattr(plan_usage.os, "readlink", lambda path: str(project))  # its cwd
    monkeypatch.setattr(plan_usage, "MANAGED", tmp_path / "managed")
    (tmp_path / "managed/managed-settings.d").mkdir(parents=True)
    meta = json.loads((work / ".claude.json").read_text())
    meta["oauthAccount"]["organizationUuid"] = ["org"]  # malformed: still discovered
    (work / ".claude.json").write_text(json.dumps(meta))
    found = usage.discover(panes, lambda pane_id: pane_id[1:])
    assert {k: a["sole"] for (_, k), a in found.items()} == {
        "u-work": {"%1": ("1", "claude", "a1")}, "u-home": {}}

    def sole() -> bool:
        return bool(usage.discover(panes, lambda p: p[1:])[("claude", "u-work")]["sole"])
    # Off, or another provider's: still this login. Signed in elsewhere, by the env or
    # by any settings file (env block or apiKeyHelper), or settings unreadable, not a
    # plain file or passed at launch: not.
    environ["a1"] += "\0OPENAI_API_KEY=x\0CLAUDE_CODE_USE_BEDROCK= False "
    (work / "settings.json").write_text('{"env": {"CLAUDE_CODE_USE_VERTEX": "0"}}')
    assert sole()
    for path, text in ((work / "settings.json", '{"env": {"CLAUDE_CODE_USE_VERTEX": "1"}}'),
                       (project / ".claude/settings.local.json", '{"apiKeyHelper": "k.sh"}'),
                       (project / ".claude/settings.json", "{"),
                       (plan_usage.MANAGED / "managed-settings.d/a.json",
                        '{"env": {"CLAUDE_CODE_USE_BEDROCK": "true"}}'),
                       (work / "settings.json", "[" * 100000),
                       (work / "settings.json", " " * (1 << 20) + "{}")):
        path.write_text(text)
        assert not sole()
        path.write_text("{}")
    (project / ".claude/settings.json").unlink()
    (project / ".claude/settings.json").mkdir()
    assert not sole()
    (project / ".claude/settings.json").rmdir()
    argv["a1"] += "--settings\0{}\0"
    assert not sole()
    argv["a1"] = "claude\0"
    assert sole()
    environ["a1"] += "\0CLAUDE_CODE_USE_BEDROCK=1"
    assert not sole()


def test_a_codex_custom_provider_signs_in_elsewhere(tmp_path, monkeypatch):
    argv = ["codex\0"]
    monkeypatch.setattr(plan_usage.tmux, "proc_read", lambda pid, name: argv[0])
    project = tmp_path / "home/project/sub"
    project.mkdir(parents=True)
    monkeypatch.setattr(plan_usage.os, "readlink", lambda path: str(project))  # its cwd
    def elsewhere(environ="HOME=/h") -> bool:
        return plan_usage._elsewhere("codex", "a1", environ, tmp_path)
    assert not elsewhere()  # no config.toml
    assert elsewhere("HOME=/h\0OPENAI_BASE_URL=https://gateway.example.com")
    for text, out in (('model_provider = "openai"', False), ('[profiles.x]\nmodel = "m"', False),
                      ('model_provider = "custom"', True),
                      ('[profiles.x]\nmodel_provider = "custom"', True), ("[", True),
                      ('profiles = "x"', True), ('openai_base_url = "https://example.com"', True),
                      ('[profiles.x]\nchatgpt_base_url = "https://example.com"', True)):
        (tmp_path / "config.toml").write_text(text)
        assert elsewhere() is out
    (tmp_path / "config.toml").write_text("")
    (project.parent / ".codex").mkdir()  # a project's config, a folder above the cwd
    (project.parent / ".codex/config.toml").write_text('model_provider = "custom"')
    assert elsewhere()
    (project.parent / ".codex/config.toml").write_text("")
    for flags in ("codex\0--oss\0", "codex\0-c\0k=v\0", "codex\0--config=k=v\0",
                  "codex\0--profile=x\0", "codex\0-px\0", "codex\0--remote\0h\0",
                  "codex\0cloud\0", "codex\0-C\0/elsewhere\0", "codex\0--cd=/elsewhere\0"):
        argv[0] = flags
        assert elsewhere()


def test_report_drops_a_reset_window_and_keeps_a_recent_reading_on_error(tmp_path, monkeypatch):
    codex = tmp_path / ".codex"
    (codex / "sessions").mkdir(parents=True)
    monkeypatch.setattr(plan_usage.os, "environ", {"HOME": str(tmp_path)})
    sample = {"window": "7d", "seconds": 604800, "t": NOW, "pct": 40.0, "resets_at": NOW + 60}
    usage = PlanUsage(History(tmp_path / "h.sqlite3"), read=lambda *_: [sample])
    usage.poll([], lambda _: None, now=NOW)
    [account] = usage.report(now=NOW)
    assert account["windows"][0]["pct"] == 40.0
    assert usage.report(now=NOW + 120)[0]["windows"] == [
        {"window": "7d", "pct": 0.0, "resets_at": None, "samples": []}]
    assert account["as_of"] is None
    usage.read = lambda *_: 1 / 0
    usage.poll([], lambda _: None, now=NOW + 1)
    # A failed read keeps the last reading, dated, while it is recent ...
    [stale] = usage.report(now=NOW + 30)
    assert (stale["error"], stale["as_of"], stale["windows"][0]["pct"]) == (None, NOW * 1000, 40.0)
    # ... and reads unavailable once it is too old to trust.
    assert usage.report(now=NOW + plan_usage.STALE_OK + 1)[0] | {"panes": []} == {
        "provider": "codex", "dirs": [str(codex)], "panes": [], "error": "unavailable",
        "as_of": None, "windows": []}


def test_without_history_an_account_reads_unavailable_not_limitless(tmp_path, monkeypatch):
    (tmp_path / ".codex/sessions").mkdir(parents=True)
    monkeypatch.setattr(plan_usage.os, "environ", {"HOME": str(tmp_path)})
    usage = PlanUsage(None, read=lambda *_: [{"window": "7d", "seconds": 604800, "t": NOW,
                                                "pct": 40.0, "resets_at": NOW + 60}])
    usage.poll([], lambda _: None, now=NOW)
    assert usage.report(now=NOW)[0]["error"] == "unavailable"


def test_an_account_with_no_samples_yet_is_not_limitless(tmp_path, monkeypatch):
    (tmp_path / ".codex/sessions").mkdir(parents=True)
    monkeypatch.setattr(plan_usage.os, "environ", {"HOME": str(tmp_path)})
    usage = PlanUsage(History(tmp_path / "h.sqlite3"), read=lambda *_: [])
    usage.poll([], lambda _: None, now=NOW)
    assert usage.report(now=NOW)[0]["error"] == "no data yet"


def test_each_codex_home_is_its_own_account_before_and_after_it_logs(tmp_path):
    main, alt = tmp_path / ".codex", tmp_path / ".codex-work"
    alt.mkdir()  # just signed in: no sessions dir until its first turn
    (main / "sessions/2026/10/08").mkdir(parents=True)
    week = lambda pct: {"primary": {"used_percent": pct, "window_minutes": 10080,  # noqa: E731
                                    "resets_at": NOW + 60}}
    (main / "sessions/2026/10/08/a.jsonl").write_text(json.dumps(_event(week(9))))
    usage = PlanUsage(History(tmp_path / "h.sqlite3"),
                      profiles=lambda: [("codex", main), ("codex", alt)])
    usage.poll([], lambda _: None, now=NOW)
    shown = lambda: [(a["dirs"], a["error"], [w["pct"] for w in a["windows"]])  # noqa: E731
                     for a in usage.report(now=NOW)]
    assert shown() == [([str(main)], None, [9.0]), ([str(alt)], "no data yet", [])]
    (alt / "sessions/2026/10/08").mkdir(parents=True)
    (alt / "sessions/2026/10/08/b.jsonl").write_text(json.dumps(_event(week(30))))
    usage.poll([], lambda _: None, now=NOW + 60)
    assert shown() == [([str(main)], None, [9.0]), ([str(alt)], None, [30.0])]


def test_a_codex_meter_follows_the_login_not_its_home(tmp_path):
    main, demo = tmp_path / ".codex", tmp_path / ".codex-demo"
    logs = {}  # home -> its latest reading, as read_codex would find it

    def log(home, pct, t):
        logs[home] = [{"window": "7d", "seconds": 604800, "t": t, "pct": pct,
                       "resets_at": NOW + 86400}]

    def read(home, login, since):  # logs that name no login, as read_codex takes them
        if home not in logs:
            raise OSError("a log pruned mid-scan")
        return [x for x in logs[home] if x["t"] >= since]
    history = History(tmp_path / "h.sqlite3")
    # Readings kept under the home's own key, as meters were keyed before: one from before
    # its login signed in (maybe another login's), and one since.
    history.record_usage([("codex", str(main), "7d", 604800, t, pct, NOW + 86400)
                          for t, pct in ((NOW - 300, 70.0), (NOW - 60, 80.0))])
    usage = PlanUsage(history, read=read, profiles=lambda: [("codex", main), ("codex", demo)])
    shown = lambda now: [(a["dirs"], [w["pct"] for w in a["windows"]])  # noqa: E731
                         for a in usage.report(now=now)]
    trend = lambda: [p for _, p in usage.report(now=NOW)[0]["windows"][0]["samples"]]  # noqa: E731
    # Two homes on one login are one meter, at the newest reading of either, and the home's
    # readings since its login signed in carry over to that login's meter.
    codex_signed_in(main, "user-a", "ws-1", at=NOW - 100)
    codex_signed_in(demo, "user-a", "ws-1", at=NOW - 100)
    logs[main] = []  # nothing new in main, and demo's log unreadable: the reading is dated
    usage.poll([], lambda _: None, now=NOW)
    assert usage.report(now=NOW)[0]["as_of"] == (NOW - 60) * 1000
    log(main, 85.0, NOW - 50)
    usage.poll([], lambda _: None, now=NOW)  # demo's log is unreadable: main's still counts
    assert shown(NOW) == [([str(main), str(demo)], [85.0])]
    assert trend() == [80.0, 85.0]
    assert len(history.usage_between("codex", str(main), "7d", 0, NOW)) == 2  # for a rollback
    log(demo, 90.0, NOW - 10)
    usage.poll([], lambda _: None, now=NOW)
    assert shown(NOW) == [([str(main), str(demo)], [90.0])]
    # A teammate signs in to ~/.codex, in the same workspace: their own meter, empty until
    # it logs a turn, rather than carrying the last login's 90% on (or its own old 85%).
    codex_signed_in(main, "user-b", "ws-1", at=NOW + 10)
    usage.poll([], lambda _: None, now=NOW + 20)
    assert shown(NOW + 20) == [([str(main)], []), ([str(demo)], [90.0])]
    log(main, 19.0, NOW + 30)
    usage.poll([], lambda _: None, now=NOW + 40)
    assert shown(NOW + 40) == [([str(main)], [19.0]), ([str(demo)], [90.0])]


def test_history_is_not_carried_over_where_another_login_logged_since(tmp_path):
    home = tmp_path / ".codex"
    codex_signed_in(home, "user-b", "ws-1", at=NOW - 100)
    # A session of the home's previous login, still running after the sign-in.
    jsonl(home / "sessions/2026/10/08/a.jsonl", [{"type": "session_meta", "payload": {
        "creator_user_id": "user-a", "creator_account_id": "ws-1"}}])
    history = History(tmp_path / "h.sqlite3")  # its reading, saved under the home's key
    history.record_usage([("codex", str(home), "7d", 604800, NOW - 60, 95.0, NOW + 86400)])
    usage = PlanUsage(history, read=lambda *_: [], profiles=lambda: [("codex", home)])
    usage.poll([], lambda _: None, now=NOW)
    assert usage.report(now=NOW)[0]["windows"] == []


def test_a_redirect_never_carries_the_token():
    request = plan_usage.urllib.request.Request(plan_usage.USAGE_URL)
    assert google_quota._NoRedirect().redirect_request(
        request, None, 302, "Found", {}, "https://elsewhere.example/") is None


def test_a_window_the_plan_dropped_is_not_shown(tmp_path):
    history = History(tmp_path / "h.sqlite3")
    history.record_usage([("codex", "a", "5h", 18000, NOW, 10, NOW + 60),
                          ("codex", "a", "7d", 604800, NOW, 20, NOW + 60),
                          ("codex", "a", "7d", 604800, NOW + 1, 21, NOW + 60)])
    assert [r[0] for r in history.latest_usage("codex", "a")] == ["7d"]


def test_a_stale_config_dir_does_not_shadow_a_working_one_for_the_same_account(tmp_path):
    usage = PlanUsage(None)
    usage.fetch = lambda config, now: [config.name] if config.name == "good" else 1 / 0
    assert usage._fetch_any([tmp_path / "stale", tmp_path / "good"], NOW) == ["good"]


def test_a_failed_account_stays_unavailable_when_it_reappears_within_the_ttl(tmp_path, monkeypatch):
    work = _claude_home(tmp_path / "claude-work", "u-work", "dev@example.com")
    monkeypatch.setattr(plan_usage.os, "environ", {"HOME": str(tmp_path / "nobody")})
    monkeypatch.setattr(plan_usage, "pane_env",
                        lambda pid, tool: {"CLAUDE_CONFIG_DIR": str(work)})
    usage = PlanUsage(History(tmp_path / "h.sqlite3"), fetch=lambda config, now: 1 / 0)
    pane = [{"pane_id": "%1", "tool": "claude"}]
    usage.poll(pane, lambda _: "1", now=NOW)
    usage.poll([], lambda _: "1", now=NOW + 60)  # its last pane closed
    usage.poll(pane, lambda _: "1", now=NOW + 120)  # back inside the TTL: no new fetch
    assert usage.report(now=NOW)[0]["error"] == "unavailable"


def test_samples_past_eight_days_are_thinned_to_one_an_hour_not_deleted(tmp_path):
    history = History(tmp_path / "h.sqlite3")
    old, reset = NOW - 10 * 86400, NOW - 10 * 86400 + 5400  # a window resets mid-hour
    # 5-minute samples over two hours: one window climbs to its limit at old + 4800 and
    # resets at old + 5400, mid-hour; the next one idles at 1%.
    thinned = [("claude", "a", "5h", 18000, t, min(100, (t - old) / 48), reset) if t < reset
               else ("claude", "a", "5h", 18000, t, 1, reset + 18000)
               for t in range(int(old), int(old) + 7200, 300)]
    unopened = [("claude", "a", "5h", 18000, old - m, 0, None) for m in (60, 120)]
    raw = [("claude", "a", "5h", 18000, NOW - m, 1, NOW + 60) for m in (120, 60, 0)]
    history.record_usage(thinned + unopened + raw)
    assert history.usage_between("claude", "a", "5h", 0, NOW) == [
        (old + 3300, 3300 / 48, reset),  # the hour's last sample
        (old + 4500, 4500 / 48, reset),  # its window's last below the limit, mid-hour
        (old + 4800, 100, reset),  # the first at the limit: when the window hit it
        (old + 6900, 1, reset + 18000),  # the next window's last of the hour
        *[r[4:] for r in raw]]  # within eight days: every sample


def _one_account(tmp_path):
    usage = PlanUsage(History(tmp_path / "h.sqlite3"))
    usage.accounts = {("claude", "a"): {"homes": [], "panes": [], "error": None}}
    return usage


def test_the_usage_view_reads_the_windows_ended_in_its_range(tmp_path):
    usage = _one_account(tmp_path)
    first, second = NOW - 30000, NOW - 5000  # two ended 5h windows' resets, then this one
    usage.history.record_usage([("claude", "a", "5h", 18000, t, p, r) for t, p, r in (
        (NOW - 3 * 86400, 50, NOW - 3 * 86400 + 60),  # three days back: out of a 1-day range
        (NOW - 86400 - 600, 30, NOW - 86400 - 60),  # read within a window of it, ended before it
        (first - 9000, 20, first), (first - 60, 40, first + 2),  # re-read: the same window
        (second - 4000, 100, second), (second - 60, 100, second),
        (NOW - 600, 10, NOW + 9000), (NOW, 12, None))])  # a closed window is none of them
    [window] = usage.report(now=NOW, past=1)[0]["windows"]
    assert [(w["pct"], w["start"] / 1000, w["limit_at"]) for w in window["past"]] == [
        (40, first + 2 - 18000, None), (100, second - 18000, (second - 4000) * 1000)]
    assert window["past"][0]["samples"] == [[(first - 9000) * 1000, 20], [(first - 60) * 1000, 40]]
    assert len(usage.report(now=NOW, past=7)[0]["windows"][0]["past"]) == 4
    assert len(usage.report(now=NOW, past=float("inf"))[0]["windows"][0]["past"]) == 4  # All
    assert "past" not in usage.report(now=NOW)[0]["windows"][0]  # the strip's minute poll
    # A re-read that moves this window's reset past now leaves it current, not ended.
    assert ended("5h", 18000, [(NOW - 600, 5, NOW - 30), (NOW - 60, 6, NOW + 30)], NOW) == []


def test_the_current_window_says_when_it_hit_the_limit_from_every_sample(tmp_path):
    usage = _one_account(tmp_path)
    hit = NOW - 3000 * 60 + 7 * 60  # a minute the 120 thinned samples skip
    minutes = range(int(NOW) - 3000 * 60, int(NOW) + 1, 60)
    usage.history.record_usage([("claude", "a", "7d", 604800, t, 100 if t >= hit else 50,
                                 NOW + 86400) for t in minutes])
    [window] = usage.report(now=NOW)[0]["windows"]
    assert window["hit_at"] == hit * 1000 and [hit * 1000, 100] not in window["samples"]


# `omp usage --json --provider anthropic`, trimmed to the fields read, ids made up.
OMP_USAGE = {"generatedAt": 1, "reports": [
    {"provider": "anthropic", "fetchedAt": 1, "metadata": {"accountId": "u-omp"},
     "limits": [{"id": "anthropic:5h", "window": {"durationMs": 18000000, "resetsAt": 2},
                 "amount": {"usedFraction": 0.4}}]},
    {"provider": "anthropic", "metadata": {"email": "x@example.com"}, "limits": []}],
    "accountsWithoutUsage": []}


BUN = ["/usr/bin/bun", "/home/x/.bun/bin/omp"]  # how a bun-installed omp runs


WORK = (("HOME", "/h"), ("OMP_PROFILE", "work"))


def _omp(monkeypatch, answer):
    """omp answering `answer` (or failing); returns the (argv, HOME, profile) of each run."""
    runs = []

    def run(argv, env, **_):
        runs.append((argv, env.get("HOME"), env.get("OMP_PROFILE", "")))
        if isinstance(answer, Exception):
            raise answer
        return type("Done", (), {"stdout": json.dumps(answer)})

    monkeypatch.setattr(plan_usage.subprocess, "run", run)
    monkeypatch.setattr(plan_usage, "_omp", {})
    return runs


def test_omp_names_its_anthropic_accounts_run_as_the_pane_runs_it(monkeypatch):
    runs = _omp(monkeypatch, OMP_USAGE)
    assert plan_usage.read_omp(BUN, WORK) == {"u-omp"}
    assert runs == [([*BUN, *plan_usage.OMP], "/h", "work")]
    _omp(monkeypatch, plan_usage.subprocess.TimeoutExpired("omp", 20))
    assert plan_usage.read_omp(BUN, ()) is None


def test_omp_logins_are_read_at_most_once_a_poll_and_a_failure_keeps_the_last(monkeypatch):
    runs = _omp(monkeypatch, OMP_USAGE)
    assert plan_usage.omp_accounts(BUN, WORK, fresh=True) == {"u-omp"}
    assert plan_usage.omp_accounts(BUN, WORK, fresh=True) == {"u-omp"} and len(runs) == 1
    assert plan_usage.omp_accounts([], WORK) == {"u-omp"}  # a request reads the cache only
    assert plan_usage.omp_accounts(BUN, (("HOME", "/other"),)) == set()  # another store
    runs = _omp(monkeypatch, OSError())
    plan_usage._omp[WORK] = (0.0, {"u-omp"})  # a poll later, omp fails
    assert plan_usage.omp_accounts(BUN, WORK, fresh=True) == {"u-omp"} and len(runs) == 1


def test_an_omp_pane_says_how_its_omp_runs_and_whose_logins(monkeypatch):
    procs = {"1": ("bash", "bash\0", "OMP_PROFILE=shell\0"),
             "2": ("omp", "/bin/bash\0/usr/local/bin/omp\0", "OMP_PROFILE=inline\0HOME=/h\0")}
    links = {"exe": "/usr/bin/bash", "cwd": "/src"}
    monkeypatch.setattr(plan_usage.tmux, "processes", lambda pid: list(procs))
    monkeypatch.setattr(plan_usage.tmux, "proc_read", lambda pid, name: procs[pid][
        ("comm", "cmdline", "environ").index(name)])
    monkeypatch.setattr(plan_usage.os, "readlink", lambda path: links[path.rsplit("/", 1)[1]])
    monkeypatch.setattr(plan_usage.os.path, "exists", lambda path: "(deleted)" not in path)
    assert plan_usage.omp_launch("1") == (["/usr/bin/bash", "/usr/local/bin/omp"],
                                          (("HOME", "/h"), ("OMP_PROFILE", "inline")))
    for argv in ("--profile\0work\0", "--profile=work\0"):
        procs["2"] = ("omp", f"/bin/bash\0/usr/local/bin/omp\0{argv}", "HOME=/h\0")
        assert plan_usage.omp_launch("1")[1] == WORK
    procs["2"], links["exe"] = ("bun", "bun\0./omp\0", ""), BUN[0]
    assert plan_usage.omp_launch("1") == ([BUN[0], "/src/./omp"], ())  # from its cwd
    procs["2"], links["exe"] = ("omp", "omp\0", ""), "/opt/omp (deleted)"
    assert plan_usage.omp_launch("1")[0] == ["/proc/2/exe"]  # its own binary, since replaced
    del procs["2"]
    assert plan_usage.omp_launch("1")[0] == []  # no omp process: nothing to run


def test_an_omp_pane_is_a_pane_of_each_claude_account_its_profile_holds(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(plan_usage.os, "environ", {"HOME": str(home)})
    work = _claude_home(tmp_path / "claude-work", "u-omp", "dev@example.com")
    again = _claude_home(tmp_path / "claude-again", "u-omp", "dev@example.com")  # same login
    _claude_home(home / ".claude", "u-home", "me@example.com")
    (home / ".claude.json").write_text((home / ".claude/.claude.json").read_text())
    runs = _omp(monkeypatch, OMP_USAGE)
    monkeypatch.setattr(plan_usage, "omp_launch",
                        lambda pid: (BUN, {"1": (), "2": (("OMP_PROFILE", "spare"),)}[pid]))
    usage = PlanUsage(None, fetch=lambda config, now: [], profiles=lambda: [
        ("claude", home / ".claude"), ("claude", work), ("claude", again)])
    monkeypatch.setattr(plan_usage, "_agent", lambda pid, tool: f"{tool}{pid}")
    calls = []
    def reborn(pane_id):  # each read finds a newer process under the same id
        calls.append(pane_id)
        return f"{pane_id[1:]}{'' if calls.count(pane_id) == 1 else 'x'}"
    found = usage.discover([{"pane_id": "%1", "tool": "omp"}, {"pane_id": "%2", "tool": "omp"}],
                           reborn)
    assert {k: a["panes"] for (_, k), a in found.items()} == {"u-home": [], "u-omp": ["%1", "%2"]}
    assert found[("claude", "u-omp")]["homes"] == [work, again]
    assert sorted(p for *_, p in runs) == ["", "spare"]
    assert calls == ["%1", "%2"]  # each pane's birth read once, though reborn since
    # omp may rotate among its profile's logins (as last cached): never surely on one.
    assert found[("claude", "u-omp")]["sole"] == {}


def test_personal_agy_is_agy_under_the_pane_without_adc(monkeypatch):
    # pid: comm, environ, pgrp, the terminal's foreground group (4: suspended behind vim;
    # 5: foreground, but on a terminal of its own)
    tree = {"1": ("bash", "", 2), "2": ("agy", "", 2), "3": ("agy", "AGY_ADC_AUTH=true", 3),
            "4": ("agy", "", 4), "5": ("agy", "", 2)}

    def read(pid, what):
        comm, env, pgrp = tree[pid]
        tty = 34817 if pid == "5" else 34816
        stat = f"{pid} ({comm}) S 1 {pgrp} 1 {tty} {3 if pid == '3' else 2} 0"
        return {"comm": comm, "environ": env, "cmdline": comm, "stat": stat}[what]
    monkeypatch.setattr(plan_usage.tmux, "proc_read", read)
    for kids, personal in ((["2"], True), (["3"], False), ([], False), (["4"], False),
                           (["5"], False)):
        monkeypatch.setattr(plan_usage.tmux, "processes", lambda pid, k=kids: [pid, *k])
        assert plan_usage.personal_agy("1") is personal



@pytest.fixture
def foreground(monkeypatch):
    """The made-up agents are their panes' own processes, holding their terminals."""
    monkeypatch.setattr(plan_usage, "_foreground", lambda pid: True)
    monkeypatch.setattr(plan_usage, "_iter_agents", lambda pid, tool: iter([pid]))


def _blocked(tmp_path, readings, error=None):
    """Pane %1's account, metered by these (window, t, pct, resets_at) readings."""
    history = History(tmp_path / "h.sqlite3")
    history.record_usage([("claude", "a", w, 18000, t, pct, r) for w, t, pct, r in readings])
    usage = PlanUsage(history, fetch=None)
    usage.accounts = {("claude", "a"): {"key": "a", "homes": [], "panes": ["%1"],
                                        "sole": {"%1": ("b1", "claude", "b1")}, "error": error}}
    return usage


@pytest.mark.usefixtures("foreground")
@pytest.mark.parametrize(("readings", "error", "lifted"), [
    ([("5h", 900, 100, 2000), ("5h", 2900, 100, 20000)], None, None),  # at its limit again
    ([("5h", 900, 100, 2000), ("5h", 2900, 4, 20000)], None, 2000),  # reset: idle since then
    ([("5h", 900, 100, 2000), ("5h", 1500, 4, 20000)], "unavailable", None),  # meter down
    ([("5h", 900, 100, 950), ("5h", 2900, 4, 20000)], None, None),  # reset before the notice
    ([("5h", 900, 60, 2000), ("5h", 2900, 4, 20000)], None, None),  # a limit it never saw
    # Codex logs only when it works: the full window reset, the week read under at the time.
    ([("5h", 900, 100, 2000), ("7d", 900, 4, 90000)], None, 2000),
    # One limit read as 5h at its limit and as 1d after its reset: any window name matches.
    ([("5h", 900, 100, 2000), ("1d", 2900, 0, 90000)], None, 2000),
])
def test_a_quota_blocked_pane_lifts_only_once_its_meter_saw_the_reset(tmp_path, readings, error,
                                                                      lifted):
    usage = _blocked(tmp_path, readings, error)
    assert usage.lifted("%1", "b1", since=1000, now=3000) == lifted
    assert usage.lifted("%2", "b2", since=1000, now=3000) is None  # on no metered account
    # %1 reborn since discovery: the account it was on says nothing of the new one.
    assert usage.lifted("%1", "b9", since=1000, now=3000) is None
    # One user's homes in two organizations share this meter: it is neither's surely.
    usage.accounts[("claude", "a")]["orgs"] = {"org-1", "org-2"}
    assert usage.lifted("%1", "b1", since=1000, now=3000) is None


@pytest.mark.usefixtures("foreground")
def test_a_poll_finishing_during_the_lookup_keeps_the_pane_blocked(tmp_path):
    usage = _blocked(tmp_path, [("5h", 900, 100, 2000), ("5h", 2900, 4, 20000)])
    reset = usage.history.limit_reset
    def polled_meanwhile(*args):  # a whole poll lands between the two reads
        usage._writes += 2
        return reset(*args)
    usage.history.limit_reset = polled_meanwhile
    assert usage.lifted("%1", "b1", since=1000, now=3000) is None


@pytest.mark.usefixtures("foreground")
def test_a_failed_write_keeps_the_pane_blocked_until_its_samples_land(tmp_path):
    usage = _blocked(tmp_path, [("5h", 900, 100, 2000), ("5h", 2900, 4, 20000)])
    usage.discover = lambda panes, birth: {k: {**a, "homes": [tmp_path]}
                                           for k, a in usage.accounts.items()}
    def fetch(config, now):  # at it again; meanwhile the stored readings are not news
        assert usage.lifted("%1", "b1", since=1000, now=now) is None
        return [{"window": "5h", "seconds": 18000, "t": now, "pct": 100, "resets_at": 20000}]
    usage.fetch = fetch
    record, usage.history.record_usage = usage.history.record_usage, None  # write fails
    with pytest.raises(TypeError):
        usage.poll([], None, now=3000)
    assert usage.lifted("%1", "b1", since=1000, now=3000) is None
    usage.poll([], None, now=3001)  # throttled: no fetch, and still not lifted
    assert usage.lifted("%1", "b1", since=1000, now=3001) is None
    usage.history.record_usage, usage._fetched = record, {}
    usage.poll([], None, now=3002)  # the samples land: the limit is back, not lifted
    assert usage.lifted("%1", "b1", since=1000, now=3002) is None
    assert ("claude", "a") not in usage._unsaved


@pytest.mark.usefixtures("foreground")
def test_a_pane_on_several_accounts_stays_blocked(tmp_path):
    usage = _blocked(tmp_path, [("5h", 900, 100, 2000), ("5h", 2900, 4, 20000)])
    usage.accounts[("claude", "b")] = {**usage.accounts[("claude", "a")], "key": "b"}
    assert usage.lifted("%1", "b1", since=1000, now=3000) is None  # omp: which login is unknown
    del usage.accounts[("claude", "b")]
    usage.accounts[("claude", "a")]["sole"] = {}  # an omp pane on one listed login
    assert usage.lifted("%1", "b1", since=1000, now=3000) is None


@pytest.mark.usefixtures("foreground")
def test_a_lifted_card_reads_idle_from_the_reset_and_stays(tmp_path):
    from openbus.watcher import Watcher
    w = Watcher(target=None)
    w._birth["%1"] = "b1"
    w.quota_lifted = _blocked(tmp_path, [("5h", 900, 100, 2000), ("5h", 2900, 4, 20000)]).lifted
    # Restarted since: the screen last moved at the notice, before state_since.
    card = {"pane_id": "%1", "activity": "quota_blocked", "resets": "2pm",
            "state_since": 2500, "last_activity_at": 1000,
            "subagents": [{"state": "quota_blocked"}, {"state": "done"}]}
    w._lift_quota(card, "%1", 3000)
    assert card == {"pane_id": "%1", "activity": "idle", "state_since": 2000,
                    "last_activity_at": 1000, "subagents": [{"state": "idle"}, {"state": "done"}]}
    assert w._state_since_for("%1", card, 4000) == 2000  # kept on an unchanged screen
    retried = {"pane_id": "%3", "activity": "quota_blocked", "state_since": 1000,
               "last_activity_at": 2500}  # a retry's fresh notice, after that reset
    w._lift_quota(retried, "%1", 3000)
    assert retried["activity"] == "quota_blocked"
    def unreadable(*_):
        raise OSError
    w.quota_lifted = unreadable
    # A reparse of the same screen (phone input) with the meter down since: still lifted.
    reread = {"pane_id": "%1", "activity": "quota_blocked", "state_since": 2000,
              "last_activity_at": 1000}
    w._lift_quota(reread, "%1", 5000)
    assert (reread["activity"], reread["state_since"]) == ("idle", 2000)
    blocked = {"pane_id": "%2", "activity": "quota_blocked", "state_since": 1000}
    w._lift_quota(blocked, "%2", 3000)
    assert blocked["activity"] == "quota_blocked"


@pytest.mark.usefixtures("foreground")
def test_a_client_started_since_discovery_is_not_lifted_by_the_last_ones_reset(tmp_path,
                                                                               monkeypatch):
    usage = _blocked(tmp_path, [("5h", 900, 100, 2000), ("5h", 2900, 4, 20000)])
    assert usage.lifted("%1", "b1", since=1000, now=3000) == 2000
    # Suspended behind another client, whose notice the screen shows.
    with monkeypatch.context() as m:
        m.setattr(plan_usage, "_foreground", lambda pid: False)
        assert usage.lifted("%1", "b1", since=1000, now=3000) is None
    usage._writes = 1  # a meter write under way: retried next tick, never waited on
    assert usage.lifted("%1", "b1", since=1000, now=3000) is None
    usage._writes = 2
    # Same shell, another claude: maybe on another account, until discovery reads it.
    monkeypatch.setattr(plan_usage, "_iter_agents", lambda pid, tool: iter(["newer"]))
    assert usage.lifted("%1", "b1", since=1000, now=3000) is None
    # Exited to its shell: no agent, so no account to speak for.
    monkeypatch.setattr(plan_usage, "_iter_agents", lambda pid, tool: iter([]))
    assert usage.lifted("%1", "b1", since=1000, now=3000) is None


@pytest.mark.usefixtures("foreground")
def test_a_google_pane_stays_blocked(tmp_path):
    """Its meter groups models and projects: a reset it shows need not be the pane's limit."""
    class Google:
        def accounts(self, envs, agy_dirs):
            return {("gemini", "g"): {"key": "g", "homes": [], "panes": ["%1"]}}
    history = History(tmp_path / "h.sqlite3")
    history.record_usage([("gemini", "g", w, 18000, t, pct, r)
                          for w, t, pct, r in (("5h", 900, 100, 2000), ("1d", 2900, 0, 90000))])
    usage = PlanUsage(history, fetch=None, profiles=list, google=Google())
    found = usage.discover([{"pane_id": "%1", "tool": "gemini"}], lambda p: "b" + p[1:])
    usage.accounts = {k: {**a, "error": None} for k, a in found.items()}
    assert usage.lifted("%1", "b1", since=1000, now=3000) is None
