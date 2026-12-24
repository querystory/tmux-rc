"""Each metrics line names its feature, and scripts/llm_costs.py prices features from them."""
import asyncio
import json
from contextlib import suppress
from types import SimpleNamespace

import pytest

import research.eval as evals
from openbus import gpt_live, live, live_chat, live_providers, llm
from openbus.config import metrics_log
from openbus.live_providers import LiveModel
from research.eval.__main__ import _vertex_caller
from research.eval.live.__main__ import Backend
from research.eval.live.__main__ import _rates as live_card
from scripts import llm_costs

NOW = 2_000_000_000.0
DAY = 86400


def live_rates(model):
    return live_card(model)[0]


class Endpoint:
    api = "openai"
    model = "example-model"


@pytest.fixture
def lines(monkeypatch):
    out = []
    monkeypatch.setattr(llm._metrics, "info", lambda line: out.append(json.loads(line)))
    monkeypatch.setattr(llm.llm_compatible, "classifier_endpoint", lambda: Endpoint())
    monkeypatch.setattr(llm, "_admit", lambda: (0, 0.0))
    monkeypatch.setattr(llm, "_success", lambda *_: None)
    return out


@pytest.mark.parametrize(("call", "kind"), [
    (lambda: llm.classify_text("system", "the tomato bed", kind="stale"), "stale"),
    (lambda: llm.one_sentence("the tomato bed"), "summary"),
    (lambda: llm.one_sentence("the tomato bed", kind="describe"), "describe"),
])
def test_a_call_logs_its_kind(lines, monkeypatch, call, kind):
    monkeypatch.setattr(llm, "_complete", lambda *_a, **_k: ('{"ok": 1}', (10, 2, 3, 0.5)))
    call()
    assert lines[-1]["kind"] == kind
    assert lines[-1]["cost"] == 0.5


def test_a_failed_call_logs_its_kind(lines, monkeypatch):
    def fail(*_a, **_k):
        raise RuntimeError("down")
    monkeypatch.setattr(llm, "_complete", fail)
    monkeypatch.setattr(llm, "last_error", {"msg": None})
    llm.classify_text("system", "the tomato bed", kind="replies")
    assert lines[-1]["kind"] == "replies"
    assert "error" in lines[-1]


def test_an_answer_that_will_not_parse_is_still_billed(lines, monkeypatch):
    monkeypatch.setattr(llm, "_complete", lambda *_a, **_k: ("not json", (10, 2, 3, 0.5)))
    monkeypatch.setattr(llm, "last_error", {"msg": None})
    assert llm.classify_text("system", "the tomato bed", kind="replies") is None
    assert [(r.get("cost"), "error" in r) for r in lines] == [(0.5, False), (None, True)]


def test_a_live_session_logs_as_live(lines):
    llm.record_live_usage(in_tokens=5, cached=4, out_tokens=7, cost=0.25, provider="vertex",
                          model="example-live")
    assert lines[-1] | {"ts": 0} == {"ts": 0, "kind": "live", "provider": "vertex",
                                     "model": "example-live", "in": 5, "cached": 4,
                                     "out": 7, "cost": 0.25, "unpriced": False}


def _line(age_days, kind=None, cost=0.01, **extra):
    r = {"ts": NOW - age_days * DAY, "cost": cost, **extra}
    if kind:
        r["kind"] = kind
    return json.dumps(r)


def _costs(log):
    return {k: tuple(round(x, 6) for x in v) for k, v in llm_costs.costs(log, 14, NOW)[1].items()}


def test_costs_per_kind_over_the_window():
    log = [
        _line(20, "parse"),  # outside a 14-day window
        _line(14, "parse"), _line(7, "parse"), _line(1, "digest", cost=0.5),
        _line(3),  # from before lines carried a kind
        json.dumps({"ts": NOW - DAY, "kind": "parse", "error": "down"}),  # no cost: skipped
        "not json", "[]",
    ]
    assert _costs(log) == {
        "parse": (2, 0.02, 14), "digest": (1, 0.5, 14), "unlabelled": (1, 0.01, 14)}


def test_a_young_log_covers_only_its_own_age():
    log = [_line(2, "parse"), _line(1, "parse")]
    assert _costs(log) == {"parse": (2, 0.02, 2)}


def test_an_old_log_quiet_lately_still_covers_the_window():
    log = [_line(30, "parse"), _line(1, "parse")]
    assert _costs(log) == {"parse": (1, 0.01, 14)}


def test_kinds_count_from_the_first_tagged_line_not_the_untagged_history():
    log = [_line(30), _line(10), _line(2, "parse"), _line(1, "parse")]
    assert _costs(log) == {"unlabelled": (1, 0.01, 14), "parse": (2, 0.02, 2)}


def test_kinds_that_began_to_log_later_count_from_their_own_first_line(tmp_path, capsys,
                                                                     monkeypatch):
    log = [_line(30, "parse"), _line(7, "parse", cost=1.4), _line(1, "live", cost=1),
           _line(2, "describe", cost=0.14)]
    assert _costs(log) == {"parse": (1, 1.4, 14), "live": (1, 1, 1), "describe": (1, 0.14, 2)}
    assert _costs([_line(30, "live"), *log])["live"] == (1, 1, 14)
    monkeypatch.setattr(llm_costs.time, "time", lambda: NOW)
    path = tmp_path / "metrics.jsonl"
    path.write_text("\n".join(log))
    llm_costs.main(["--log", str(path)])
    # Live's $30 at its own rate; descriptions were in the log before, as summaries.
    assert capsys.readouterr().out.split("\n")[-2].split() == ["total", "14.0", "33.30"]


def test_report_and_a_new_feature_priced_like_an_old_one(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(llm_costs.time, "time", lambda: NOW)
    log = tmp_path / "metrics.jsonl"
    log.write_text("\n".join([_line(10, "summary", cost=0.002)] * 100))  # 10/day, $0.002
    llm_costs.main(["--log", str(log), "--like", "summary", "--calls-per-day", "300"])
    out = capsys.readouterr().out
    assert out.split("\n")[3].split() == ["summary", "10.0", "10", "2.000", "0.60"]
    assert "300 calls/day, priced like summary: $18.00/month" in out


def test_an_unpriced_kind_is_flagged_not_counted_as_free(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(llm_costs.time, "time", lambda: NOW)
    log = tmp_path / "metrics.jsonl"
    log.write_text("\n".join([_line(1, "parse", cost=0, out=3), _line(1, "parse"),
                              _line(1, "digest"), _line(1, "digest", cost=0, out=0),
                              _line(1, "live", cost=0, out=0), _line(1, "live")]))
    llm_costs.main(["--log", str(log)])
    assert "some calls unpriced, so the total is off: digest, parse " in capsys.readouterr().out
    for kind in ("parse", "digest"):  # a reply with no token counts is no free call either
        with pytest.raises(SystemExit):
            llm_costs.main(["--log", str(log), "--like", kind, "--calls-per-day", "5"])
    llm_costs.main(["--log", str(log), "--like", "live", "--calls-per-day", "5"])


def test_like_needs_a_known_kind(tmp_path):
    log = tmp_path / "metrics.jsonl"
    log.write_text(_line(1, "summary"))
    with pytest.raises(SystemExit):
        llm_costs.main(["--log", str(log), "--like", "digest", "--calls-per-day", "5"])


def test_the_total_does_not_count_the_switch_over_twice(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(llm_costs.time, "time", lambda: NOW)
    log = tmp_path / "metrics.jsonl"
    log.write_text("\n".join(_line(d, "parse" if d <= 2 else None) for d in range(1, 15)))
    llm_costs.main(["--log", str(log)])
    assert capsys.readouterr().out.split("\n")[-2].split() == ["total", "14.0", "0.30"]


def test_the_total_spans_the_whole_log_when_only_recent_calls_are_in_it(tmp_path, capsys,
                                                                         monkeypatch):
    monkeypatch.setattr(llm_costs.time, "time", lambda: NOW)
    log = tmp_path / "metrics.jsonl"
    log.write_text("\n".join([_line(30, cost=0), _line(1, "digest", cost=0.14)]))
    llm_costs.main(["--log", str(log)])
    assert capsys.readouterr().out.split("\n")[-2].split() == ["total", "14.0", "0.30"]


def _response(**usage):
    return SimpleNamespace(text="{}", usage_metadata=SimpleNamespace(**usage))


@pytest.mark.parametrize(("model", "cost"), [
    ("gemini-3-flash-preview", 0.5 * 0.9 + 0.05 * 0.1 + 3.0), ("example-unlisted", 0)])
def test_an_eval_logs_its_own_model_at_its_own_price(lines, monkeypatch, model, cost):
    reply = _response(prompt_token_count=1_000_000, cached_content_token_count=100_000,
                      candidates_token_count=600_000, thoughts_token_count=400_000)
    monkeypatch.setattr(llm, "_client", lambda: SimpleNamespace(
        models=SimpleNamespace(generate_content=lambda **_k: reply)))
    assert _vertex_caller(model)("system", "the tomato bed") == {}
    monkeypatch.setattr(reply, "text", None)  # billed, and one unusable answer, not a crash
    assert _vertex_caller(model)("system", "the tomato bed") is None
    assert (lines[-1]["kind"], lines[-1]["model"], lines[-1]["in"]) == ("eval", model, 1_000_000)
    assert lines[-1]["cost"] == pytest.approx(cost)


def test_a_script_that_names_no_kind_is_not_a_daemon_read(lines, monkeypatch):
    monkeypatch.setattr(llm, "_complete", lambda *_a, **_k: ('{"ok": 1}', (10, 2, 3, 0.5)))
    llm.classify_text("system", "the tomato bed")
    assert lines[-1]["kind"] == "eval"


def test_the_log_is_the_same_private_file_from_any_checkout(monkeypatch, tmp_path):
    monkeypatch.delenv("TMUXRC_METRICS_LOG")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    log = tmp_path / "tmux-rc/llm-metrics.jsonl"
    assert metrics_log() == str(log)
    llm._record((10, 2, 3, 0.0000001), "openai", "example-model", "parse")
    assert json.loads(log.read_text())["cost"] == 0.0000001
    assert log.stat().st_mode & 0o777 == 0o600


def test_a_log_that_cannot_be_written_costs_only_a_warning(monkeypatch, tmp_path, caplog):
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("TMUXRC_METRICS_LOG", str(tmp_path / "file/metrics.jsonl"))
    llm._metrics.info("{}")
    assert "not written" in caplog.text


@pytest.mark.parametrize("call", [
    lambda: llm.classify_text("system", "the tomato bed"), lambda: llm.one_sentence("the bed")])
def test_an_empty_reply_is_still_billed(lines, monkeypatch, call):
    reply = SimpleNamespace(text=None, usage_metadata=SimpleNamespace(prompt_token_count=1000))
    monkeypatch.setattr(llm.llm_compatible, "classifier_endpoint", lambda: None)
    monkeypatch.setattr(llm, "_generate", lambda **_k: reply)
    monkeypatch.setattr(llm, "last_error", {"msg": None})
    assert call() is None
    assert [(r.get("in"), "error" in r) for r in lines] == [(1000, False), (None, True)]


def test_a_live_replay_is_priced_or_plainly_unpriced(monkeypatch):
    assert live_rates(gpt_live.BACKEND).text_out > live_rates(gpt_live.BACKEND).text_in > 0
    assert live_rates("gemini-3.1-flash-lite")[:2] == (0.25, 1.50)  # its list price, priced
    assert not any(live_rates("example-unlisted"))
    assert "text_in" in live_card("example-unlisted")[1]
    assert not live_card("gemini-3.1-flash-lite")[1]
    monkeypatch.setenv("TMUXRC_LIVE_MODELS", json.dumps([
        {"label": label, "model": "gemini-3-flash-preview", "backend": backend,
         "rates": {"text_in": rate, "text_out": rate * 4}}
        for label, backend, rate in (("Other", "azure-openai", 7), ("Flash", "vertex-chat", 1))]))
    assert live_rates("gemini-3-flash-preview")[:2] == (1, 4)  # the table's, by provider


@pytest.mark.parametrize(("own", "project", "shell"), [
    ("", "example-daemon", {}), ("example-own", "example-own", {}),
    ("", "example-daemon", {"TMUXRC_METRICS_LOG": "state/log"})])
def test_an_eval_in_a_worktree_uses_the_daemons_project(monkeypatch, tmp_path, own, project,
                                                        shell):
    main, tree = tmp_path / "main", tmp_path / "tree"
    (tree / "research/eval").mkdir(parents=True)
    main.mkdir()
    (main / ".env").write_text(
        "GOOGLE_CLOUD_PROJECT=example-daemon\nTMUXRC_PORT=1\nTMUXRC_METRICS_LOG=state/log\n")
    monkeypatch.setattr(evals, "_HERE", tree / "research/eval")
    monkeypatch.setattr(evals.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(evals.subprocess, "run",
                        lambda *_a, **_k: SimpleNamespace(stdout=f"{main}/.git\n"))
    monkeypatch.setattr(evals.os, "environ", {"GOOGLE_CLOUD_PROJECT": own, **shell})
    evals.use_daemon_google.__wrapped__()
    log = f"{main}/state/log"
    assert evals.os.environ == {"GOOGLE_CLOUD_PROJECT": project, "TMUXRC_METRICS_LOG": log}
    assert metrics_log() == log  # read at each write, so the eval's calls go there too


def _daemon_env(monkeypatch, tmp_path, env, second="", shell=None):
    """What a script's environment holds once it took the daemon's, whose files these are."""
    (tmp_path / "research/eval").mkdir(parents=True)
    (tmp_path / ".env").write_text(env)
    (tmp_path / ".config/tmux-rc").mkdir(parents=True)
    (tmp_path / ".config/tmux-rc/openai.env").write_text(second)
    monkeypatch.setattr(evals, "_HERE", tmp_path / "research/eval")
    monkeypatch.setattr(evals.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(evals.os, "environ", {"PATH": "/usr/bin:/bin", **(shell or {})})
    evals.use_daemon_google.__wrapped__()
    return evals.os.environ


@pytest.mark.parametrize(("shell", "log"), [({}, "/state/a"), ({"STATE_DIR": "/shell"}, "/shell")])
def test_the_daemons_files_name_each_others_variables(monkeypatch, tmp_path, shell, log):
    got = _daemon_env(monkeypatch, tmp_path, "STATE_DIR=/state/a\n",
                      "TMUXRC_METRICS_LOG=${STATE_DIR}/llm.jsonl\n", shell)
    assert got["TMUXRC_METRICS_LOG"] == f"{log}/llm.jsonl"
    assert got.get("STATE_DIR") == shell.get("STATE_DIR")  # read, not kept


def test_the_daemons_price_comes_only_with_its_model(monkeypatch, tmp_path):
    env = "TMUXRC_GEMINI_MODEL=example-daemon\nTMUXRC_IN_PER_M=1\nTMUXRC_OUT_PER_M=2\n"
    got = _daemon_env(monkeypatch, tmp_path / "a", env)
    assert (got["TMUXRC_GEMINI_MODEL"], got["TMUXRC_IN_PER_M"]) == ("example-daemon", "1")
    got = _daemon_env(monkeypatch, tmp_path / "b", env, shell={"TMUXRC_GEMINI_MODEL": "other"})
    assert got["TMUXRC_GEMINI_MODEL"] == "other"
    assert "TMUXRC_IN_PER_M" not in got
    got = _daemon_env(monkeypatch, tmp_path / "c", env + "TMUXRC_LLM_API=openai\n")
    assert got["TMUXRC_GEMINI_MODEL"] == "example-daemon"  # its price is its endpoint's
    assert "TMUXRC_IN_PER_M" not in got


def test_without_git_no_root_env_is_the_daemons(monkeypatch, tmp_path):
    def no_git(*_a, **_k):
        raise FileNotFoundError
    read = []
    monkeypatch.setattr(evals.subprocess, "run", no_git)
    monkeypatch.setattr(evals, "_HERE", tmp_path / "research/eval")
    monkeypatch.setattr(evals, "dotenv_path", lambda: tmp_path / "config/.env")
    monkeypatch.setattr(evals.Path, "exists", lambda self: str(self) == "/.env")
    monkeypatch.setattr(evals, "load_dotenv", read.append)
    monkeypatch.setattr(evals.os, "environ", {})
    evals.use_daemon_google.__wrapped__()
    assert read[0] == tmp_path / "config/.env"


def test_a_token_sort_without_a_price_is_flagged_though_the_call_cost_something(lines, monkeypatch):
    monkeypatch.setattr(llm, "_COMPAT_IN_PER_M", 2)  # and no output price
    monkeypatch.setattr(llm.llm_compatible, "complete", lambda *_a, **_k: ('{"ok": 1}', (9, 0, 3)))
    llm.classify_text("system", "the tomato bed", kind="parse")
    assert lines[-1]["cost"] > 0
    assert lines[-1]["unpriced"]
    assert llm_costs.costs([json.dumps(lines[-1])], 14, lines[-1]["ts"])[2] == {"parse"}
    monkeypatch.setattr(llm, "_COMPAT_OUT_PER_M", 3)
    llm.classify_text("system", "the tomato bed", kind="parse")
    assert lines[-1]["unpriced"] is False


@pytest.mark.parametrize("call", [
    lambda: llm.classify_text("system", "the tomato bed"), lambda: llm.one_sentence("the bed"),
    lambda: llm.ask("system", "the tomato bed", kind="compare")])
def test_an_error_that_quotes_the_input_stays_out_of_the_log(lines, monkeypatch, call):
    class RefusedError(Exception):
        code = 400

    def fail(*_a, **_k):
        raise RefusedError("cannot read 'the tomato bed'")
    monkeypatch.setattr(llm, "_complete", fail)
    monkeypatch.setattr(llm, "last_error", {"msg": None})
    with suppress(ValueError):  # ask tells its caller
        call()
    assert lines[-1]["error"] == "RefusedError 400"


def test_a_relative_log_is_beside_the_env_file(monkeypatch, tmp_path):
    monkeypatch.setattr("openbus.config.dotenv_path", lambda: tmp_path / "conf/.env")
    monkeypatch.setenv("TMUXRC_METRICS_LOG", "state/log")
    assert metrics_log() == str(tmp_path / "conf/state/log")


def test_a_replay_never_takes_another_models_default_price(monkeypatch):
    def table(**rates):
        monkeypatch.setenv("TMUXRC_LIVE_MODELS", json.dumps([
            {"label": m, "model": m, "backend": "vertex-chat", "rates": rates}
            for m in ("gemini-3.1-flash-lite", "gemini-unlisted")]))
    table()
    assert live_rates("gemini-3.1-flash-lite") == (0.25, 1.50, 0, 0, 0.025, 0)
    assert live_rates("claude-sonnet-5-5")[:2] == (2, 10)  # though the table hides its entry
    assert not any(live_rates("gemini-unlisted"))
    table(text_in=1)
    assert live_rates("gemini-3.1-flash-lite") == (1, 1.50, 0, 0, 1, 0)
    assert live_rates("gemini-unlisted") == (1, 0, 0, 0, 1, 0)


def test_a_live_session_at_a_guessed_rate_is_flagged(monkeypatch):
    def used(**entry):
        monkeypatch.setenv("TMUXRC_LIVE_MODELS", json.dumps([{"label": "x", **entry}]))
        m = live_providers.models()[0]
        usage = live._LiveUsage(m.rates, m.guessed)
        usage.set((0, 0, 5, 5, 0, 5))
        assert usage.cost() > 0
        return usage.unpriced
    assert used(model="example-voice")
    assert used(model="example-voice", rates={"audio_in": 3})
    assert not used(model="example-voice", rates={"audio_in": 3, "audio_out": 9})
    assert not used(model="example-voice", rates={"audio_in": 0, "audio_out": 9})  # free
    assert not used(model="gemini-live-2.5-flash-native-audio")


def test_cached_input_with_its_own_rate_needs_no_full_one(monkeypatch):
    monkeypatch.setenv("TMUXRC_LIVE_MODELS", json.dumps([
        {"label": "x", "model": "example-voice", "rates": {"audio_cached": 1}}]))
    m = live_providers.models()[0]
    usage = live._LiveUsage(m.rates, m.guessed)
    usage.set((0, 0, 0, 0, 0, 5))
    assert not usage.unpriced
    usage.set((0, 0, 5, 0, 0, 5))
    assert usage.unpriced


def test_a_zero_price_the_environment_sets_is_a_price(monkeypatch):
    reply = _response(prompt_token_count=5, candidates_token_count=5)
    monkeypatch.setattr(llm, "_MODEL", "example-unlisted")
    assert llm._tokens_cost(reply).unpriced
    monkeypatch.setattr(llm, "_IN_PER_M", 0.0)
    assert llm._tokens_cost(reply).unpriced  # no output price yet
    monkeypatch.setattr(llm, "_OUT_PER_M", 0.0)
    assert not llm._tokens_cost(reply).unpriced
    assert not llm._unpriced(5, 5, llm._COMPAT_IN_PER_M, llm._COMPAT_OUT_PER_M)
    assert llm._tokens_cost(reply, "example-other").unpriced  # it is not that model's price


def test_a_session_that_used_nothing_is_not_a_sample_of_the_cost(lines):
    def used(out_tokens, cost):
        llm.record_live_usage(in_tokens=0, cached=0, out_tokens=out_tokens, cost=cost,
                              provider="openai", model="example-live")
    used(0, 0)
    assert not lines
    used(0, 0.25)  # voice billed by the minute
    used(3, 0)
    assert [r["cost"] for r in lines] == [0.25, 0]


@pytest.mark.parametrize(("project", "provider"), [("example", "vertex"), ("", "gemini-api")])
def test_a_chat_session_is_billed_to_where_its_client_goes(monkeypatch, project, provider):
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", project)
    assert LiveModel("x", "example-model", "vertex-chat").provider == provider
    assert LiveModel("x", "example-model", "openai").provider == "openai"


def test_a_free_call_is_not_unpriced():
    row = {"ts": NOW, "kind": "live", "in": 5, "out": 0, "cost": 0}
    assert llm_costs.costs([json.dumps(row)], 14, NOW)[2] == {"live"}  # before the flag
    assert not llm_costs.costs([json.dumps(row | {"unpriced": False})], 14, NOW)[2]


def test_a_cut_off_replay_reply_is_billed_and_not_acted_on(monkeypatch):
    class Client:
        async def post(self, *_a, **_k):
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
                "status": "incomplete", "output": [], "usage": {
                    "input_tokens": 100, "output_tokens": 40,
                    "input_tokens_details": {"cached_tokens": 30}}})

    async def turn():
        chat = Backend(LiveModel("x", "example-model", "openai"), "system", Client(), "low")
        await chat.send_text("water the beds")
        seen = []
        async for ev in chat.events():
            seen.append(ev)
            if ev.kind == "turn_complete":
                return seen
    usage, reply, _ = asyncio.run(turn())
    assert usage.usage == (70, 40, 0, 0, 30, 0)
    assert reply.text == live_chat._FAILED
