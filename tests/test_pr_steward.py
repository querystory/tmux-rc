"""pr_steward's facts, states and push lines, from invented search nodes; no gh, no git."""
from scripts import pr_steward as S
from scripts.pr_loop import COPILOT

HEAD = "b" * 40
NOW = S.ts("2030-05-10T12:00:00Z")
CFG = {**S.DEFAULTS, "request_humans": True, "reviewers": {"example-org/kiln": "potter"},
       "manual_apply": ["example-org/infra"]}


def user(login, bot=False):
    return {"__typename": "Bot" if bot else "User", "login": login}


def node(*, repo="example-org/kiln", rollup="SUCCESS", mergeable="MERGEABLE", decision=None,  # noqa: PLR0913 -- one knob per fact a test varies
         reviews=(), threads=(), comments=(), requests=(), draft=False,
         updated="2030-05-10T11:00:00Z", committed="2030-05-10T10:00:00Z", copilot=True,
         labels=()):
    reviews = list(reviews) + ([{"author": user(COPILOT, bot=True), "state": "COMMENTED",
                                 "submittedAt": committed, "body": "", "commit": {"oid": HEAD}}]
                               if copilot else [])
    return {"number": 7, "title": "Glaze the cups", "url": f"https://github.com/{repo}/pull/7",
            "isDraft": draft, "updatedAt": updated, "headRefName": "glaze", "headRefOid": HEAD,
            "baseRefName": "main", "mergeable": mergeable, "reviewDecision": decision,
            "isCrossRepository": False, "repository": {"nameWithOwner": repo},
            "labels": {"nodes": [{"name": x} for x in labels]},
            "reviewRequests": {"nodes": [{"requestedReviewer": r} for r in requests]},
            "reviews": {"nodes": reviews},
            "reviewThreads": {"totalCount": len(threads), "nodes": [
                {"isResolved": False, "comments": {"nodes": [{"author": a}]}} for a in threads]},
            "comments": {"nodes": list(comments)},
            "commits": {"nodes": [{"commit": {"committedDate": committed,
                                              "statusCheckRollup": {"state": rollup}}}]}}


def state(n, memo=None, running=False, cfg=CFG):
    return S.classify(S.facts(n, "me"), cfg, memo or {}, NOW, running)


def review(login, verdict, at="2030-05-10T11:00:00Z", body=""):
    return {"author": user(login), "state": verdict, "submittedAt": at, "body": body,
            "commit": {"oid": HEAD}}


def test_clean_and_approved_is_ready_to_merge():
    s, why, action = state(node(reviews=[review("potter", "APPROVED")]))
    assert (s, action) == ("needs-user", "")
    assert S.mergeable(s, why)


def test_manual_apply_repo_waits_for_the_apply_before_offering_merge():
    n = node(repo="example-org/infra", reviews=[review("potter", "APPROVED")])
    s, why, _ = state(n)
    assert s == "needs-user" and not S.mergeable(s, why) and "apply it" in why
    assert S.mergeable(*state(n, memo={"applied": HEAD})[:2])
    assert S.mergeable(*state(node(repo="example-org/infra", labels=["applied"],
                                   reviews=[review("potter", "APPROVED")]))[:2])
    labeled = node(repo="example-org/infra", labels=["applied"],
                   reviews=[review("potter", "APPROVED")])
    assert not S.mergeable(*state(labeled, memo={"labeled": "0" * 40})[:2])  # applied before a push
    assert not S.mergeable("needs-user", "@potter commented: not ready to merge")


def test_copilot_only_manual_apply_repo_waits_for_the_apply_too():
    cfg = {**CFG, "copilot_only": ["example-org/infra"]}
    s, why, _ = state(node(repo="example-org/infra"), cfg=cfg)
    assert s == "needs-user" and not S.mergeable(s, why) and "apply it" in why
    assert S.mergeable(*state(node(repo="example-org/infra"), memo={"applied": HEAD},
                              cfg=cfg)[:2])


def test_clean_without_reviewer_asks_the_routed_one_or_the_user():
    assert state(node()) == ("waiting", "clean, asking @potter to review", "review:potter")
    s, why, _ = state(node(repo="example-org/other"))
    assert s == "needs-user" and "no default reviewer" in why
    assert state(node(requests=[user("potter")]))[0] == "waiting"


def test_threads_past_one_read_count_as_unresolved():
    n = node()
    n["reviewThreads"]["totalCount"] = 61
    assert S.facts(n, "me")["threads"] == 61


def test_threads_conflicts_and_failures_need_a_fix_once_per_head():
    for n in (node(threads=[user(COPILOT, bot=True)]), node(mergeable="CONFLICTING"),
              node(rollup="FAILURE")):
        assert state(n)[0::2] == ("needs-fix", "fix")
    fixable = S.problems(S.facts(node(mergeable="CONFLICTING"), "me"))
    tried = {"tried": [HEAD, fixable], "tried_at": NOW - 60}
    assert state(node(mergeable="CONFLICTING"), memo=tried)[2] == ""


def test_a_pr_its_live_session_is_working_on_is_left_to_it():
    f = {**S.facts(node(mergeable="CONFLICTING"), "me"), "session": "glazing"}
    s, why, action = S.classify(f, CFG, {}, NOW, running=False)
    assert (s, action) == ("needs-fix", "") and "glazing" in why


def test_stuck_after_the_days_attempts_and_running_agents_are_left_alone():
    assert state(node(mergeable="CONFLICTING"), memo={"attempts": 3})[0] == "needs-user"
    assert state(node(mergeable="CONFLICTING"), running=True)[0::2] == ("needs-fix", "")


def test_waits_on_ci_mergeability_and_copilot_without_spawning_an_agent():
    assert state(node(rollup="PENDING"))[0::2] == ("waiting", "")
    assert state(node(mergeable="UNKNOWN"))[0::2] == ("waiting", "")
    assert state(node(copilot=False))[0::2] == ("waiting", "copilot")
    assert state(node(copilot=False), memo={"copilot_for": HEAD})[0::2] == ("waiting", "")


def test_a_human_comment_after_your_last_word_needs_you_but_bots_do_not():
    said = {"author": user("potter"), "createdAt": "2030-05-10T11:30:00Z", "body": "Why blue?"}
    s, why, _ = state(node(comments=[said]))
    assert s == "needs-user" and "Why blue?" in why
    mine = {"author": user("me"), "createdAt": "2030-05-10T11:40:00Z", "body": "Brand."}
    assert state(node(comments=[said, mine]))[0] == "waiting"
    bot = {**said, "author": user("ci-bot", bot=True)}
    assert state(node(comments=[bot]))[0] == "waiting"


def test_changes_requested_with_no_thread_needs_you():
    n = node(decision="CHANGES_REQUESTED", reviews=[review("potter", "CHANGES_REQUESTED",
                                                           body="Split this PR.")])
    s, why, _ = state(n)
    assert s == "needs-user" and "Split this PR." in why


def test_dormant_and_draft_prs_are_never_acted_on():
    old = node(mergeable="CONFLICTING", updated="2030-03-01T00:00:00Z")
    assert state(old) == ("dormant", "conflicts with its base", "")
    ready = node(reviews=[review("potter", "APPROVED")], updated="2030-03-01T00:00:00Z")
    assert state(ready)[0] == "dormant" and S.mergeable(*state(ready)[:2])
    assert state(node(draft=True)) == ("draft", "draft", "")


def test_news_pushes_transitions_into_needs_you_reviews_and_merges_once():
    row = {"state": "needs-user", "reason": "approved and clean: ready to merge", "heard": 1.0,
           "title": "Glaze the cups"}
    assert len(S.news({}, {"o/kiln#7": row})) == 1
    assert S.news({"o/kiln#7": row}, {"o/kiln#7": row}) == []
    waiting = {**row, "state": "waiting", "reason": "checks running"}
    assert S.news({"o/kiln#7": waiting}, {"o/kiln#7": {**waiting, "heard": 2.0}}) == [
        "kiln#7: Glaze the cups - new review activity"]
    gone = {**row, "gone": "merged"}
    assert S.news({"o/kiln#7": gone}, {}) == ["kiln#7: Glaze the cups - merged"]
    assert S.news({"o/kiln#7": {**gone, "told": True}}, {}) == []
    assert S.news({"o/kiln#7": {**gone, "state": "dormant"}}, {}) == []
    draft = {**waiting, "state": "draft"}
    assert S.news({"o/kiln#7": draft}, {"o/kiln#7": {**draft, "heard": 2.0}}) == []


def test_send_now_from_outside_the_daemon_never_writes_its_store(tmp_path):
    from openbus.push import ReadOnlyStore, send_now
    store = ReadOnlyStore(tmp_path / "push.json")
    assert send_now("Ready", "One PR", "/m", "pr-steward", store) == 0
    assert not store.path.exists()


def test_an_agent_past_its_time_takes_its_whole_process_group_with_it(tmp_path):
    marker = tmp_path / "late"
    script = f"(trap '' TERM; sleep 2; touch {marker}) & sleep 30"  # deaf to TERM
    p = S.agent(["sh", "-c", script], tmp_path, {"PATH": "/usr/bin:/bin"}, 0.5, grace=0.5)
    assert p.returncode != 0 and "timed out" in p.stderr
    import time
    time.sleep(2.5)
    assert not marker.exists()  # the background child went with it


def test_the_agents_gh_refuses_merges_and_passes_the_rest(tmp_path, monkeypatch):
    import subprocess
    monkeypatch.setattr(S, "STATE_DIR", tmp_path)
    monkeypatch.setattr(S.shutil, "which", lambda *a, **k: "/bin/echo")
    gh = S.guard() / "gh"
    def run(*args):
        return subprocess.run([str(gh), *args], capture_output=True, text=True, check=False)
    assert run("pr", "merge", "7").returncode == 2
    assert run("api", "repos/o/r/pulls/7/merge", "-X", "PUT").returncode == 2
    assert run("api", "graphql", "-f", "query=mutation{mergePullRequest}").returncode == 2
    assert run("auth", "token").returncode == 2
    assert run("pr", "checks", "7").stdout.strip() == "pr checks 7"


def test_a_pane_waiting_on_its_own_subagents_or_ci_is_still_working():
    idle = {"activity": "idle", "idle_seconds": 7200}
    assert not S.working(idle)
    assert S.working({**idle, "activity": "waiting", "waiting_on": "external"})
    assert S.working({**idle, "agents": 2})
    assert S.working({**idle, "activity": "compacting"})
    assert S.working({**idle, "activity": "quota_blocked"})
    assert not S.working({**idle, "activity": "waiting", "waiting_on": "user"})


def test_one_pr_takes_one_lock_however_its_repository_is_spelled():
    assert S.slug("Example-Org/Kiln#7") == S.slug("example-org/kiln#7")


def test_a_question_buried_under_bot_comments_is_read_back_to():
    bots = [{"author": user("ci-bot", bot=True), "createdAt": f"2030-05-10T11:0{i}:00Z",
             "body": "status"} for i in range(5)]
    n = node(comments=bots)
    n["comments"]["pageInfo"] = {"hasPreviousPage": True, "startCursor": "c0"}
    assert S.cut(n, "me")  # the window starts after the last commit: something may be hidden
    n["comments"]["nodes"].insert(0, {"author": user("me"), "createdAt": "2030-05-10T10:30:00Z",
                                      "body": "pushed"})
    assert not S.cut(n, "me")  # the author's own word is in view: nothing before it matters
    n = node(comments=bots, committed="2030-05-10T11:02:00Z")
    n["comments"]["pageInfo"] = {"hasPreviousPage": True, "startCursor": "c0"}
    assert not S.cut(n, "me")  # the window reaches back past the last commit


def test_the_config_matches_repositories_whatever_their_case():
    cfg = {**CFG, "manual_apply": ["Example-Org/Infra"],
           "reviewers": {"Example-Org/Kiln": "potter"}}
    assert S.manual({"repo": "example-org/infra"}, cfg)
    assert not S.manual({"repo": "example-org/kiln"}, cfg)
    assert "potter" in str(state(node(repo="example-org/kiln"), cfg=cfg))


def test_tmux_rc_is_copilot_only_even_when_the_config_names_a_person():
    cfg = {**CFG, "reviewers": {**CFG["reviewers"], "querystory/tmux-rc": "potter"}}
    s, why, action = state(node(repo="querystory/tmux-rc"), cfg=cfg)
    assert (s, action) == ("needs-user", "") and S.mergeable(s, why)
    assert S.default_reviewer({"repo": "QueryStory/TMUX-RC"}, cfg) is None
    other = {**cfg, "copilot_only": ["example-org/kiln"]}
    assert state(node(), cfg=other)[2] == ""


def test_a_reviewer_taken_off_the_pr_is_never_asked_again():
    n = node()
    n["timelineItems"] = {"nodes": [{"requestedReviewer": {"__typename": "User",
                                                           "login": "Potter"}}]}
    s, why, action = state(n)
    assert (s, action) == ("needs-user", "") and "taken off" in why
    assert not S.mergeable(s, why)


def test_by_default_the_steward_never_requests_a_person():
    cfg = {**CFG, "request_humans": False}
    s, why, action = state(node(), cfg=cfg)
    assert (s, action) == ("needs-user", "") and "@potter" in why
    assert S.DEFAULTS["request_humans"] is False
