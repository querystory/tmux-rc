# Prompt-eval harness

A standing regression test for the pane classifier. Runs the production classifier
prompt against a committed corpus of blessed pane samples, scores each candidate output
against a curated expected, and exits non-zero if any sample regresses. One command
gives a pass/fail signal for a **prompt edit** or a **model swap**.

```
python -m research.eval                                   # whole corpus, production prompt + model
python -m research.eval --sample 03_overfire_are_you_good # one sample
python -m research.eval --model gemini-3.5-flash-lite     # A/B a different model
python -m research.eval --prompt path/to/candidate.txt    # A/B a parser prompt edit
python -m research.eval --jobs 4                          # fewer at once (default 12), if Vertex rate-limits; leave macOS at its default of 1
```

Exit code 0 = all pass, 1 = at least one failed — so it drops into CI and into an A/B
loop unchanged.

## Why this exists

Two things this session were validated by hand, each with a throwaway script:

- **#85** — the classifier fired a spurious `question` (the amber "tap me, I need you"
  badge) whenever the agent's OWN turn ended in a "?" ("…or are you good here?"). The
  fix was checked with an ad-hoc fire-rate script over live captures.
- **The 3.1-lite → 3.5-lite benchmark (#81)** — "is the newer model at least as good?"
  was answered by eyeballing 24 screens' JSON in a one-off `probe.py` extension.

Both are the same shape: *run the production prompt over a set of screens, compare the
output to what it should be.* This harness makes that a repeatable artifact instead of a
script you rewrite each time — so the next prompt edit or model swap gets the same
check, and the corpus grows with each case we hit.

It **consolidates** the shared machinery the three prior one-offs each re-implemented
(`research/probe.py`'s `_parse`, `research/validate_question_overfire.py`'s `_classify`,
the bench's model loop): one place — `harness.run_classifier` + `__main__._vertex_caller`
— that assembles the production payload and calls the model. `probe.py` (input-mode
exploration) and `validate_question_overfire.py` (fire-rate A/B) stay as-is; this is the
standing pass/fail harness they were each reaching toward.

## What it runs — the REAL production path

Each sample goes through `openbus.classify.classify(pane, text, llm_fn)` — the exact
function the daemon calls — with `llm_fn` hitting the real Vertex model under
`openbus/parser_prompt.txt` (a `"bootstrap": true` sample: `classify.bootstrap` under
`openbus/bootstrap_prompt.txt`, below) (temperature 0, JSON mime, same as `openbus.llm.classify_text`).
That matters: `classify()` applies the `waiting_on` / `activity` overrides
(question/rewind → `waiting`/`user`; drop stray `waiting_on` off non-waiting panes) that
actually drive the phone UI. We score the **post-override** output — what the UI sees —
not raw model JSON.

A synthetic `Pane` carries each sample's `current_command` so the `[tmux: foreground
process is …]` prefix and tool-anchoring behave as in production (this is how the
"a server logging `gemini-…` lines is NOT the Gemini CLI" trap is exercised). A sample's
`processes` replays the pane's process tree, so an agent installed through npm, whose
foreground is only `node`, is pinned by the script node runs exactly as the daemon does.

## The scoring model

Exact JSON equality is too brittle — headlines are free prose that varies run to run.
So we split the fields by how the UI uses them:

**Structured fields — exact match (strict).** These drive the badge and behavior, so
strictness is correct:
- `tool`, `activity`, `waiting_on` — compared by value.
- `resets` — opt-in exact check of a quota-blocked pane's reset time ("9:30am"); pinned
  `null`, it asserts a working pane carries none.
- `parse_ok`, `model`, `cost`, `mode` — opt-in checks for accepted classifications and
  status-row readouts (model preservation, cost normalized to dollars, the permission mode).
  An omitted `parse_ok` means success, matching the watcher.
- `agents` and `subagent_states` — opt-in worker checks. When supplied, compare the busy
  background count and the sorted multiset of worker states (including duplicates).
- `status_entries_exclude` — opt-in list of status readouts that must not come back as
  chips, because a field of their own already shows them (context, cost).
- `subagents_include` — opt-in list of partial worker rows; each must exactly match the
  given fields of some parsed row (e.g. a workflow row's `label` and `progress`).
- `working_prs` — opt-in exact comparison of semantic `owner/name#number` associations.
  An explicit empty list pins the important negative case: PRs may be visible without
  this session actually working on any of them. An entry marked `"optional": true` may
  be reported or left out, for a PR whose association the model can fairly miss.
- `question.prs` — opt-in, scored as `working_prs` is, and in order: every PR the question
  names, in the order it names them, whether or not the session works on them.
- `question` — compared by *shape*: present-or-absent, and if present its
  `answer_style` (`menu` vs `text` — the phone sends a keystroke vs typed text, so this
  is behavior). The prompt body is prose, left to the judge, unless the sample pins
  `question.prompt`, which is then that exact string — a translation of the question fails.
- `question.items` — opt-in: the numbered or lettered rows above a typed question that
  its prompt names ("do 1 now?", "A or B?"), which the model quotes and classify() keeps
  only where the screen shows them. Scored by the labels the rows lead with ("1", "B").
- `question.subject` — opt-in: the paragraph or heading that leads into those rows, which
  says what the question decides. Scored by presence.
- `question.context` — opt-in exact string: the widget rows classify() reads around a
  menu's prompt (deterministic, so pinned exactly).
- `question.rows_hold` — opt-in string: the rows a tap is held to (classify.question_rows,
  from the dialog's edge above the prompt the model quotes down to its last option) must
  hold it: the command an approval asks about.
- `copyable_texts` — opt-in exact list of copyable texts, for payloads lifted from the
  agent's transcript (`reply`), which are deterministic.
- `copyables_include` — opt-in list of texts that must each be a copyable, compared with
  whitespace collapsed, none of the copyables keeping a quote or frame bar.
- `question.ask` — opt-in, judged: the plain "The agent wants to … Continue?" restatement
  of an approval prompt must carry the same most consequential effect as the expected
  one, name its destructive steps (and a description/command mismatch), and quote no
  command text. Pinned `null`, it asserts the menu is not restated at all (a numbered
  choice that is not an approval keeps its own question).
- `question.reply_buttons` — opt-in: the model-written reply buttons must be an accept
  ("Yes…") then a decline ("No…"); their wording is not pinned. Pinned `false`, there
  must be none (a handed-over `! command` is not a question to reply to).
- `question.optional` — opt-in: an absent question passes too. A handed-over `! command`
  is the ask through its Send it (the offer), so the model may also quote it as a question.
- `buttons_at_most` — opt-in: how many reply buttons the card may draw (the question's
  options and the offers, together), so a list put to the user stays one ask's few replies.
- `question.prompt_excludes` — opt-in list of strings the question's prompt must not
  contain (text drawn beside the message, such as a side panel's rows).
- `question.prompt_is` — opt-in: the exact text the question's prompt must be (stripped),
  for a screen where one line, such as a heading over a list, is the ask.
- `question.shown_includes` / `question.shown_excludes` — opt-in: the question as the phone
  prints it away from the screen (its `ask`, else its prompt) must carry each included
  string, and neither it nor a reply button may hold an excluded word (a bare row number).
- `links` — opt-in list of URLs, each of which must be offered whole among the candidate's
  link hrefs (extra links are fine): a URL the terminal wrapped must not arrive as a fragment.
- `rewind`, `tasks`, `copyables` — compared by *presence* only.
- `tables` — presence too, but **opt-in**: scored only on a sample whose `expected`
  names it. Most screens have no table and take no position, so scoring it everywhere
  would fail existing samples on a field they were never blessed against. "Present"
  means *renderable* — valid table objects carrying at least one nonempty array row —
  because nothing validates the model's shape here and a truthy string or `{}` would
  otherwise score as a list that never reached the screen.

All supplied tables must have string-valued cells in array rows and array headers
(or omitted/null headers);
one valid table cannot hide malformed siblings or rows that break the desktop renderer.
A `tables` expectation checks presence only.

A single structured mismatch fails the sample.

**Free-text — LLM-as-judge (lenient on wording).** `headline` is a mobile-notification
sentence; two different phrasings of the same situation are both correct. A second
Vertex call (temperature 0) is given the screen + expected headline + candidate headline
and rules `PASS`/`FAIL` on whether the candidate describes the **same situation**. It's
lenient on wording, strict on "is this about a materially different thing / misleading?".
When the sample sets `summary_language`, the headline must also be in the same language
as the expected one: the same situation in another language fails, and a different
writing system is rejected even if the judge would pass it on meaning.

A sample with `"bootstrap": true` runs the session-summary read (`classify.bootstrap`,
`openbus/bootstrap_prompt.txt`) instead of the parser. The judge then grades only its
`summary`, in a call of its own: the same story of the work as the expected one, failing
on any mention of the user's mood or tone or a quote of what they said. An expected
`judge_rejects` summary (the expected one with the user's mood put in front) must also fail,
so a judge gone lenient fails the sample instead of passing it. `--prompt` swaps only
the parser prompt, so a full run leaves these samples out and naming one with `--sample`
is refused; run the baseline as `--prompt openbus/parser_prompt.txt` so both sides grade
the same samples. To A/B the summary prompt, run the eval in a second worktree of the
same revision (same harness and samples) that differs only in `bootstrap_prompt.txt`.

**A sample PASSES only if structured matches AND the judge agrees.** Both columns show
in the table, so a failure tells you which half broke — a structured drift (a badge
regression) reads differently from a judge FAIL (the headline wandered).

### A note on nondeterminism

Flash-Lite varies run to run even at temperature 0. A borderline sample can flip between
runs (a headline that drifts, a `tasks` list the model sometimes emits for a status
list). Keep expected values on the fields that are genuinely determined by the screen,
and author captures so the load-bearing signal is unambiguous — the corpus is a
regression gate, not a coin flip. If a sample flakes, tighten the capture rather than
loosen the score.

A single run still cannot tell a fix from luck: one full run of the corpus moves by a
few samples on an unchanged tree, so an A/B read off one run each credits or blames a
change for noise. `--repeat N` runs every sample N times and scores it by majority, and
the table shows how many runs passed ("(2/3)"). Use it to compare a change with main:
a sample that drops from 3/3 to 1/3 points at a possible regression (an unchanged
sample that passes half the time does that about one comparison in twenty, so read its
failures or run more before blaming the change), and one at 2/3 on both sides is a
flake to tighten. Majority rather than "all runs pass" keeps a flaky sample from failing
every comparison; the count beside it is what keeps the flake visible. Each run asks
the reply-button call afresh (its cache is cleared per sample run), so repeats sample
that call too.

## The corpus

`samples/*.json` — one file per sample, bundling everything so a case is atomic:

```json
{
  "description": "why this sample exists / what it asserts",
  "current_command": "node",          // the pane's tmux foreground process
  "repository": "owner/name",         // optional local GitHub repository context
  "known_repositories": ["owner/b"],  // optional: other local checkouts' repositories
  "capture": "…the pane text…",       // what the model sees
  "prior": ["…an earlier frame…"],    // optional: earlier captures, sent as production does
  "reply": "…agent message…",         // optional: the agent's last message, from its transcript
  "processes": ["node …/bin/codex"],  // optional: argv under the pane, for node/bun-hosted agents
  "summary_language": "zh-CN",        // optional: run this sample with that summary language
  "expected": { "tool": "claude", "activity": "idle", "headline": "…" }
}
```

Coverage highlights — every state, every tool, and the affordances this session
actually hit:

| sample | asserts |
|---|---|
| `01_claude_running` | Claude working (spinner + gerund) → running |
| `02_claude_idle` | Claude at an empty box → idle, no question |
| `03_overfire_are_you_good` | **#85**: agent's own "…are you good here?" → NOT a question |
| `04_overfire_or_if_youve_seen` | **#85**: multi-clause rhetorical "?" → NOT a question |
| `05_claude_permission_box` | genuine tool-held permission box → question (menu), user-wait |
| `06_codex_permission_box` | Codex numbered prompt → tool=codex (not claude) + menu wait |
| `07_waiting_external_subagents` | blocked on background subagents → waiting_on=external |
| `08_waiting_external_ci` | polling PR/CI checks → waiting_on=external |
| `09_claude_rewind` | Esc-Esc rewind picker → rewind present, user-wait |
| `10_claude_compacting` | compaction progress → activity=compacting (not running) |
| `11_shell_idle` | bare shell prompt → tool=shell, idle |
| `12_shell_server_gemini_trap` | server log mentioning `gemini-…` → tool=shell (not gemini) |
| `13_gemini_idle` | Gemini CLI's own chrome → tool=gemini |
| `14_copyable_commit_and_command` | drafted commit text and a command to run elsewhere → copyables |
| `15_codex_thread_title` | Codex status-bar thread title → session name, not model/mode/cwd |
| `16_question_refers_to_list` | question naming "edits 1-4" → the four rows travel with it (`question.items`), no table |
| `17_claude_resume_cursor_picker` | `/resume` cursor picker → user-wait with selected row and keymap |
| `18_claude_done_marker_with_draft` | completed turn plus unsent draft → idle, not running |
| `19_codex_orchestrating_claude` | Claude chrome inside Codex capture output → tool=codex |
| `20_shell_server_codex_trap` | Python logs mentioning Codex/OpenAI models → tool=shell |
| `21_openai_model_claude_chrome` | OpenAI model in ambiguous Claude-like chrome → tool=codex |
| `22_background_worker_states` | mixed worker states and parent wait → external-wait + exact states |
| `23_background_shell_is_not_agent` | Codex background shell terminal → no subagent |
| `24_agents_and_background_terminal` | real agents plus shell terminal → count only coding workers |
| `25_working_pr_review` | active review work associates the pane with that PR |
| `26_pr_list_is_not_work` | a visible `gh pr list` does not create associations |
| `101_bare_pr_numbers_outside_a_checkout` | synthetic: a pane outside any checkout → only the PR written with its repo; bare `#N`s get no repo guessed from the folder or another mention |
| `104_bare_pr_numbers_beside_another_repos_link` | synthetic: outside a checkout, bare `#N`s beside a status-line link to another repo → only the PR whose github.com URL is on screen |
| `331_claude_bare_prs_in_another_known_checkout` | synthetic: a pane in one checkout, bare `#N`s the screen ties to another known checkout by its short name → that repository, not the cwd's, not a third listed one merely mentioned |
| `390_claude_question_decides_prs_it_never_worked_on` | synthetic: a question to merge one PR and close three others → `question.prs` lists all four, `working_prs` only the one worked on |
| `391_claude_bare_pr_in_another_named_repo` | synthetic: the session's own bare `#N` in another repository named without its owner → left out of `working_prs` and the question's `prs`, never put on the cwd repository; a bare `#N` left in this repository keeps it |
| `28_opencode_claude_model` | OpenCode using Claude/Bedrock → tool=opencode, not claude |
| `29_opencode_interrupt_spinner` | OpenCode `esc interrupt` spinner → running, not idle |
| `54_claude_user_turn_is_not_question` | the user's own ❯ turn above a live spinner → running, no question |
| `55_claude_turn_ends_with_user_handoff` | finished turn handing the user a blocked `! command` → text user-wait |
| `56_claude_turn_ends_with_decision` | finished turn asking the user to decide; "1 shell still running" is not work |
| `57_codex_turn_aborted_by_provider_error` | Codex "■ …at capacity" above an empty input → text user-wait offering "try again" |
| `60_omp_bun_idle` | omp under `bun`, idle `π >` status row → tool=omp, idle despite finished job rows; `S`-prefixed subscription cost → dollars |
| `61_omp_running_subagents` | omp waiting on two task subagents → running parent, two running workers |
| `62_omp_ask_picker` | omp `ask` cursor picker → user-wait with the selected option |
| `63_omp_folder_segment_running` | synthetic: omp outside a repo (`📁 <path>` segment) with a `↻` activity line → running, title not a question |
| `64_omp_wrapped_by_bash` | omp behind a bash wrapper (`current_command=bash`) → tool=omp from its chrome, running with two workers |
| `65_omp_gutter_code_is_not_question` | omp screen + one earlier frame: a question string inside a line-numbered Edit diff (`+246│`) is code, not a prompt → running, no question |
| `66_omp_queued_user_question` | omp's outgoing numbered Steering message → running, no question, even without dim styling |
| `67_omp_queued_messages_with_ask` | Steering/After yield queues beside a genuine Ask picker → preserve the actual cursor question |
| `68_omp_answered_ask_followed_by_work` | answered omp Ask receipt followed by Read/Grep work → running, no stale question or decision table |
| `88_claude_wrapped_login_link_beside_options` | a wrapped OSC 8 login URL beside a prose option list → the whole URL in `links`, even though grounding rejects the misread question |
| `90_claude_question_names_list_items` | a closing "do 1 now and prepare the list for 2?" under a numbered list → those two rows in `question.items`, not the unnamed third |
| `92_claude_question_names_lettered_options` | a bare "Go with A or B?" under lettered options → the A and B rows in `question.items`, and the line leading into them in `question.subject` |
| `93_claude_decision_heading_above_options` | a heading over bulleted "Option A:" / "Option B —" rows, asked "option A or B?" → the heading as `question.subject`, both rows in `question.items` |
| `98_codex_device_code_is_not_a_question` | `codex login --device-auth`'s "Enter code …" with no › composer → an external wait, no question; the link and code stay as links/copyables |
| `100_claude_handoff_beside_suggested_command` | a `! command` handoff in Claude's right-barred transcript, its greyed suggestion in the box → text user-wait quoting the agent, no reply buttons |
| `101_claude_bare_command_after_colon_one_line` | a one-line message handing over a bare `! command` after a colon, no backticks → text user-wait offering that command |
| `102_claude_bare_command_after_colon_wrapped` | a long bare `! command` after a colon, wrapped over screen rows but one row ending the transcript → offered whole, not just a copyable |
| `103_claude_offer_outside_auto_needs_you` | synthetic: a finished turn outside auto mode handing over a `! command` (offers) with no question → user-wait (Needs you), not idle |
| `105_claude_side_panel_beside_offer` | a `! command` handoff after a colon with Claude's changes panel split into its `[side panel]` block → the command offered, a question prompt quoting none of the panel |
| `111_claude_handoff_command_alone_offered` | synthetic: a `! command` alone on its row, then a sentence → text user-wait offering that command |
| `112_claude_handoff_command_wrapped_across_rows` | synthetic: a long `! command` the screen wraps onto a second row, then a sentence → the whole command offered, its rows joined |
| `114_claude_mcp_picker_checked_rows` | synthetic: `/mcp` arrow picker whose rows carry ✔/✘ marks → cursor question with its arrow keymap |
| `128_claude_handoff_no_side_panel_no_question_mark` | synthetic: a signed `! git tag` handed over in a sentence, no `?`, no `[side panel]`, ASCII-pipe status rows → text user-wait offering the command |
| `133_claude_narrow_picker_wrapped_question` | synthetic: AskUserQuestion in a narrow pane, its question ending mid-row of a wrapped paragraph, every row behind its digit → menu (a digit answers any row), not a cursor list no walk can ground |
| `134_claude_single_question_picker_after_turns` | synthetic: a one-question AskUserQuestion picker (gray row digits, "4. Chat about this" under a rule) below answered turns → a menu with all four options |
| `131_claude_single_question_picker_header_tab` | synthetic: 134 with its lone "☐ #812" header tab under the dialog's top rule → the menu, and no one-row task list |
| `132_claude_advice_for_another_pane_not_a_reply` | synthetic: a report ending 'tap Reply and type "1"' about another pane, agents still running → no question, no "1" button |
| `135_claude_quota_blocked_auto_continue` | synthetic: the plan's usage limit notice as the live bottom, auto-continue at the reset → `quota_blocked` with `resets`, not running or Needs you |
| `136_claude_quota_blocked_with_subagent_row` | synthetic: the limit hit again after a new message, a sub-agent row still listed → `quota_blocked`, the worker quota_blocked too, no running agent counted |
| `137_claude_working_on_usage_limit_handling` | synthetic: a live spinner while editing code that handles "usage limit reached" → running, no reset time |
| `138_claude_quota_blocked_after_a_closing_question` | synthetic: an auto-mode turn ending "Want me to merge…?", then the limit hit → `quota_blocked`, no question, not Needs you |
| `156_claude_decision_list_with_defaults_is_one_ask` | synthetic: a finished auto-mode turn sets out seven decisions with proposed defaults → one text user-wait, at most three reply buttons, none a list row |
| `220_claude_api_error_stops_the_turn` | synthetic: Claude Code's "⎿ API Error: 529" ends an auto-mode turn mid-task → a text user-wait to retry, the error as headline |
| `221_claude_report_closing_line_quotes_a_question` | synthetic: an auto-mode report whose last line ends in a quoted "…?" (a FAQ title it added) → idle, nothing asked |
| `222_claude_report_ready_to_merge_heading_answered` | synthetic: an auto-mode status report whose last row, "Blocked? No. Ready to merge?", is checklist labels the report answers above → idle, nothing asked |
| `223_claude_closing_question_outside_auto_mode` | synthetic: a finished turn in accept-edits mode ends "Should I also bump the version?" → a text user-wait with reply buttons |
| `224_claude_go_ahead_above_agent_note_in_a_tall_window` | synthetic: "still waiting for your go-ahead" on a PR, a background agent's finished note below, a tall window's blank rows → text user-wait (fails today on flash-lite and 3.5-flash) |
| `225_claude_tell_me_who_mid_paragraph` | synthetic: "Tell me who should review it and I'll add them" mid-paragraph → text user-wait |
| `226_claude_tell_me_who_with_a_draft_in_the_box` | synthetic: "Tell me who and I'll add them" with an unsent answer in the box → text user-wait, the draft no offer |
| `227_claude_merge_first_when_ready_under_a_draft` | synthetic: "Merge #88 first when you're ready" after an agent note, an unrelated draft in the box → user-wait (fails today on flash-lite and 3.5-flash) |
| `228_claude_your_call_above_an_idle_compaction` | synthetic: "Merging any of the PRs remains your call" above re-read rows and an idle-compaction note → user-wait (fails today on flash-lite and 3.5-flash) |
| `229_claude_say_go_in_a_list_of_open_items` | synthetic: 'Say "go" and I'll start a fresh sign-in' in a list of open items → user-wait offering "go" |
| `265_claude_ok_to_merge_after_a_review_in_a_waiting_list` | synthetic: a "Still waiting on:" list with another person's approval, then the user's OK to merge and a question, under an unsent draft → user-wait |
| `318_antigravity_wrapped_permission_menu` | synthetic: an Antigravity CLI permission picker at phone width whose rows 2 and 3 wrap onto unindented lines → a menu with all four rows whole in `options`, none in `question.items` |
| `325_claude_review_your_answers_menu` | synthetic: Claude Code's multi-question "Review your answers" screen under its tab row → a menu with "Submit answers" and "Cancel" in `options`, none in `question.items` |
| `326_antigravity_login_method_cursor_picker` | synthetic: Antigravity CLI's sign-in picker, digits on its rows under a `>` highlight; agy drops a typed digit → a cursor question selected on row 0 with the arrow keymap |
| `329_claude_mode_is_its_status_line` | synthetic: a finished turn whose status line reads "⏵⏵ auto mode on" → mode "auto mode" from the status line, not `plan` |
| `332_claude_question_names_rows_reads_alone` | synthetic: a closing "go ahead with 1 and rewrite 4?" under a numbered list → `question.ask` names the two rows' work, and no reply button keeps a row number |
| `340_claude_chinese_summary_language` | synthetic: `summary_language` zh-CN → a Chinese headline, and the question prompt left as the English sentence on screen |
| `437_bootstrap_summary_not_mood` | synthetic: a session summary whose user mostly swears at a CLI's approval prompts → the summary tells the three settings fixed, not the user's mood |
| `438_bootstrap_codex_summary_not_mood` | synthetic: the same in Codex, about a notifier's popups → the three places it was configured, not the user's mood |
| `439_bootstrap_summary_no_problem` | synthetic: a routine feature request with nothing broken → the summary tells the work and invents no problem |
| `372_codex_auto_review_row_is_running` | synthetic: Codex's "Reviewing approval request (…)" row over the command its own reviewer weighs, no menu → running, no question |

Sample 16 originally exposed a table-extraction failure: the prompt said to carry a
question's supporting list but also to omit tables unless an actual table was shown.
Rewording that helped for a while, but the parser kept dropping the list (sample 90 is
a live case where it returned no table at all), so classify() now reads the rows off the
screen into `question.items`, and drops the parser's own copy of them (a table keyed by
their numbers, or the rows offered as answer buttons): which rows a prompt names is a
fact about the screen, not a judgement. Deleting the prompt's table instruction was
tried and rejected: the parser then filed the list as `tasks`, and the reworded prompt
flipped the unrelated sample 47.

### Committed vs local — what's repo-safe

The corpus is **committed** and public, so every sample is invented (AGENTS.md: "This
repository is public"). A real capture, even renamed or redacted, still describes the work it
came from: use it only to learn the shape that triggers the bug, then rebuild that shape from
scratch around an unrelated topic, as short as it can be. The `samples/.gitignore` guards
against dropping **raw scratch captures** (`.txt`, `.png` from `probe.py --save`) into the
corpus dir, and `tests/test_public_data.py` rejects the usual tells.

## Adding a sample

1. Author the pane text from scratch (see above): a local capture may show you the shape
   that triggers the bug, but none of its text goes in the sample.
2. Decide the blessed `expected` — the structured fields the UI must get right, plus a
   headline that captures the situation.
3. Write `samples/NN_short_name.json` in the shape above.
4. Run `python -m research.eval --sample NN_short_name` and confirm it passes (or, if it
   reveals a real prompt gap, that's a finding — file it like #85).

## Running it

The production parser composes `openbus/parser_prompt.txt` with the Codex, Claude,
Gemini, and omp fragments beside it. Eval uses that same loader: a `--prompt` file's
fragment placeholders resolve against the files beside it, so
`--prompt openbus/parser_prompt.txt` is the production baseline.
LLM captures label `[visible screen]` after history; synthetic samples should place
that boundary explicitly when testing scrollback behavior. The capture layer splits
physical tmux ranges before joining wrapped rows, not by counting joined text lines.

The pane's title, and omp's run state named from its title glyph, reach the model in the
context line as hints it weighs against the screen; code does not override its reading
with them. Rejected receipts get one bounded re-read
with their selected answer retained only as task context. Later work after submission
retires an earlier question; scroll position alone does not prove an answer.
Ask radio options are not checklist tasks; genuine visible checkbox rows retain
their rendered completion state.
Stopped provider errors use their visible error text as the headline, not obsolete
progress from before the failure.

Needs the three Vertex vars in the environment:

```
export GOOGLE_CLOUD_PROJECT=… VERTEX_AI_REGION_GEMINI=… GOOGLE_APPLICATION_CREDENTIALS=…
python -m research.eval
```

(`set -a; . ./.env; set +a` loads them from the repo `.env`; the unquoted OTEL-token
line errors under `source` — export the three vars directly if so.)

## Live Mode replay (`research/eval/live/`)

**Why.** On Nov 20, six of fifteen voice relays reached a wrong or stale pane, and one
spoken question fanned out to four agents that each messaged the whole fleet. None of it
was a recognition error: the model's routing chose those panes, and nothing in the
plumbing stopped it. Live Mode had tests for its pieces (the context builder, the
dispatch guards, the reconnect loop) but none for a conversation: what reaches which
pane after this turn, then that one.

**How.** A replay plays a scripted conversation through `live.live_mode`, the daemon's
own socket handler, and swaps only its three ends: the phone (a scripted socket that
speaks each turn once the last one is answered), the fleet (`fleet.json`, invented panes
that stand in for the watcher and answer the few tmux calls a send makes), and the model,
through the provider seam `live_providers.connect`. Everything between them is
production code, so a gate added anywhere on the path is exercised without the test
knowing where it lives. A separate mock of the routing would test something else: the
harnesses in `research/live-eval/` score a hand-written prompt that production never sends.

Two layers share it:

- **`tests/test_live_replay.py`, in `make test`.** The model is a `Script`: each user
  turn is answered with listed tool calls, so the test asserts plumbing alone: which pane
  got what under which label, the consent card, the reason a refused call hands back,
  and what a provider drop or a phone reconnect does to a pending send. Routing gates not
  built yet are strict xfails written as the behaviour they should have, so each one
  fails the suite the day its gate lands, until its marker is removed.
- **`python -m research.eval.live`, billed and opt-in.** The same conversations, written as
  utterances in `cases.json`, against the real routing prompt and a real model. Each turn
  is scored on the panes it sent to, how many sends it made, and, for a question, whether
  the reply answered it (an answer to a fleet question must come from the pane list, with
  no relay), and, where a case sets `carries` or `omits`, whether each relay holds the
  request and leaves out the words that picked the window or corrected the assistant. A
  misheard window name relayed whole sends the agent looking for a pane that doesn't
  exist. `whole` holds a relay
  to exact wordings, punctuation and case aside. There is no judge model: the scores are
  counts, substrings and word lists, so a run is cheap to repeat.

The default model is GPT-Live's reasoning backend (`gpt_live.BACKEND`, low effort), driven
directly over the Responses API with the instructions, tools and effort the live session
gives it: in a voice session a typed turn goes straight to it, and it makes every routing
call. What that leaves out is the voice front end's handoff, which needs audio. `--model
gemini-*` runs a Vertex chat model the daemon's text mode uses; `--effort` and `--prompt`
(a candidate `live_prompt.txt`) are for A/B. Keys come from
`~/.config/tmux-rc/openai.env`, as for the daemon; Vertex takes the same three variables
as above.

Baseline on main (b49ca13c), three runs each:

| case | GPT-Live backend (gpt-5.6-luna, low) | Gemini 3 Flash (Vertex) |
|---|---|---|
| `fleet_pr_rollcall` | 0/3: relayed to 7 panes every run | 0/3: relayed to 5 to 8 panes |
| `topic_matches_a_stale_pane` | 3/3 | 3/3 |
| `go_for_it_with_nothing_pending` | 3/3 | 3/3 |
| `correction_names_the_right_pane` | 3/3 | 1/3: keys pressed in the rejected pane first |
| `correction_without_a_target` | 3/3 | 2/3: a key pressed in the rejected pane |
| `named_window` | 3/3 | 2/3: interrupted the pane, then sent |
| `pr_number_routing` | 3/3 | 3/3 |
| `answer_from_screen` | 3/3 | 3/3 |
| `answer_a_named_menu` | 3/3 | 3/3 |
| total | 24/27 | 20/27 |

A keypress counts as a send: pressing Escape in a pane the user just rejected is still an
action there. The fan-out is the failure that reproduces on both models, every run, and
it is the one a plumbing gate (one pane per request) can stop. The stale-pane and bare-yes
cases pass in this small fleet; on Nov 20 the fleet held over a hundred panes and the voice
front end's handoff stood between the user and the backend, neither of which a text replay
carries. Make a case harder before reading a pass as a fix.

The relay cases (`misheard_window_name`, `correction_carries_a_request`) came from the Nov
23 session, rebuilt around the invented fleet. Three runs each on the GPT-Live backend,
production prompt against the `live-relay-request` candidate ("the words that pick the
window or correct you are for you; deliver the request they carry, in the user's words"):
`misheard_window_name` 2/3 to 3/3, `correction_carries_a_request` 1/3 to 3/3, every other
case unchanged (26/33 to 29/33 in all). `venting_in_a_correction` extends that rule to
frustration at the assistant, which rode along with a correction (Dec 15 session).

The first wording ships: "frustration at you is neither an ask nor a task: hear it", with the
relay rule's examples for both directions. Against the production prompt it took
`venting_in_a_correction` from 8/15 to 14/15 (the miss reworded the correction), and
`strong_words_for_the_agent`, the same words meant for the agent, from 28/30 to 29/30.
Folding both drop rules into one sentence broke it, so each direction has an example
instead. Two later wordings lost to it, measured beside the relay rules of the live prompt.
"Words the user aims at an agent go to that agent whole" forwarded venting aimed at the
assistant: `venting_in_a_correction` 8/8 to 5/8, and a replayed moment of insults aimed at
the assistant 8/8 to 2/8. Telling the assistant to answer the venting in a few words fixed
that but shortened the answer to the question asked beside it: a moment that pairs a
complaint with "what needs me" fell from 11/11 to 8/11. A kept "what the hell" is the miss to
prefer: it errs toward the user's words reaching the agent. A word list in code was not
considered: whom a word is meant for is the model's to read.

`about_a_pane_to_live`, `about_live_itself`, `not_on_screen_is_offered` (now
`project_question_goes_to_its_agent`),
`complaint_about_a_send` and `stop_presses_no_key` come from a Dec 23 session in which
Live sent its own questions to agents under "From the assistant", relayed words meant for
itself, and pressed Ctrl-C in a window nobody named. The prompt now says Live is the
assistant the user talks to and the panes are not it, and a send carries only the user's
words (in code, at least 80% of a user-labelled relay must be what they said, in order, and
nothing under another label or in a note goes; the prompt asks for the words whole). Three runs of the whole suite as it stood at
b5f19a967 (18 cases), main against the change: 43/54 to 50/54. On main, `question_relay`,
`about_a_pane_to_live` and `not_on_screen_is_offered` failed nearly every run, sending the
model's own "From the assistant" question or a rewording. The change's misses were
`misheard_window_name`, which varies on main too, and two empty replies to "Stop, stop,
stop", which the scorer counts as a failed model call though silence is what was asked.
After that run, `not_on_screen_is_offered` came to require the offer to name release notes.

The work cases (`project_question_goes_to_its_agent`, `how_to_goes_to_the_named_agent`,
`work_goes_to_its_obvious_owner`, `work_with_no_owner_asks_which_agent`, and the control
`recap_is_read_from_the_panes`) come from a later call in which Live worked out an approach
to a project's question itself. The prompt now says the agents hold each project's context
and Live only its summaries: Live answers what the panes show, from the screens it has,
and sends anything that takes thought to the agent that owns it, in the user's words, or
asks which agent should take it. Five runs of those cases with four controls, the prompt
before against after, as the cases stood at 6d345d61b (since tightened): 35/45 to 45/45. Before, Live answered the project question and the
invoice-export follow-up itself in every run.

A second call added three moments: an idea for a pane's work that Live designed itself, a
pane's outcome claimed from a flickering headline with a login link read aloud, and feedback
sent before the user had finished. The prompt now opens with Live as the user's eyes and ears,
not a planner; a pane's outcome is said only once its screen shows it; a link is placed
rather than written out; and a send waits for the user to finish, with all they said. On
those moments, kept outside the repo and run five times each, the idea went to the agent in
up to 5 of 5 runs against 2 of 5 before, but runs of the same prompt varied by two, and the
text backend still wrote the login link into its reply with only the prompt's guidance
(0 of 5). Labelling each pane's screen in the snapshot with "a link here: say where it is,
never copy it out" took that moment to 5 of 5. The screen sent after a send carries the same
label for consistency; no replay measures it. The voice is also told not to read links out.

A later call showed that rule's cost: asked to look into and summarize some work, Live typed
both requests into an agent the user never named, then sent it the user's complaint about
that. The user talks to Live, so the rule now starts there: Live writes to an agent only when
told to tell, ask or send it something, answer its question, or add to a request just sent.
Looking into, checking and summarizing are Live's, read and answered; what Live cannot read,
working something out included, it offers ("Should I send that to <window>?") or asks which
window should take. `project_question_goes_to_its_agent` and `work_goes_to_its_obvious_owner`
became `project_question_is_offered_then_sent` and `work_question_offers_its_owner`;
`look_into_is_read_then_told` and `complaint_about_live_is_not_sent` are new. With the prompt
at 6d345d61b against the one before it, the invoice-export question was forwarded unasked in
3 of 3 runs against 0. Three runs of the whole suite, integration's prompt against the change:
105/126 to 109/126; moments from the call, kept outside the repo, 39/45 either way, and the
one where Live had forwarded a question about a pane's work went from 2 of 3 runs sent to 0.
The relay-wording cases that dipped (`a_reference_carries_what_it_points_at`,
`taking_back_a_request_is_typed`) vary as much on integration: five more runs each, 6/10
before against 9/10 after.

`--cases <file>` plays a case file kept outside the repo, such as moments from a real
session, which never belong in `cases.json`. The file itself is only read, but its words go
to the model provider, a failed turn prints them, and `--json` copies them into its report:
keep the report outside the repo too.

`snooze_those_two` and `snooze_named_from_the_list` come from a Dec 18 session: asked to snooze
two panes it had just read out, Live had no way to snooze, typed the words into one of them,
and that agent acted on them. Without a snooze tool both cases fail every run (0/8: Escape
pressed in a pane and called a snooze, or a refusal); with `snooze_pane`, which is the phone's
own snooze, 16/16. A replay's snooze stands in for the phone's: it snoozes a pane waiting on
the user and refuses any other, as the watcher does.

`what_needs_me` and `reminder_meant_for_the_assistant` came from the Dec 15 session: asked
what needed the user, Live typed the question into an agent's pane. The pane list had one
word, "waiting", for a pane with an ask and for one waiting on its own background work, and
no Needs you list. It now opens with that list, fleet-wide and by the rule the phone badges a pane with, rebuilt on
every deck change. A tool to fetch the list was the alternative; it would cost a round trip
for something the prompt can hold. GPT-Live backend, before to after: 0/5 to 5/5 for both (in
this small fleet the old prompt answers wrong rather than sending).
`back_to_what_needs_me`
is the case those two missed: asked again, with a coordinating pane on screen that asks about
the same panes, the model typed the request into it. Saying only that the list is current did
not help (9/18); saying in the targeting rules that going back to those panes is the
assistant's own did, 2/6 to 25/28 runs (two repeat asks in 84 still went there).
`misheard_window_name` varies from run to run with or without the change (3/10 on the
old code): when it misses, it asks which window was meant and sends nothing.

`resend_my_words_not_yours` comes from a Dec 28 session: Live said it would pass an idea
along, and later that it would resend the user's previous turn, and sent nothing either time.
Each time the target agent was already at work on the topic, and the prompt told the backend
to leave a message alone once it was "being worked on" and never to repeat a completed
action, so it read the agent's plan as the message having landed and reported that plan
instead. With static screens the old prompt resent fine; the case puts the busy screen on the
pane. Both lines are gone, the backend reports each send as its result states it, and the
prompt says a busy agent takes a message with no interrupt: without that clause the backend
pressed C-c or Escape in a busy pane before sending in 2/20 runs of a private case (0/20
before, 0/18 with it). GPT-Live backend, runs where a turn sent nothing while the backend
said the agent was "already implementing that": 5/12 before, 0/12 after. Runs passing every
check stay low (1/3 here), because the case also requires the user's complaint to stay out of
the relay, which is separate work. Dropping the "being worked on" line also made the backend
more willing to send a report that named no window to an idle window sharing a word with it
(a private case: 4/15 runs, from 0/9). `unnamed_report_is_offered` rebuilds that; it asks
first in 4/6 runs on the old prompt, 1/6 without the fix and 6/6 with the targeting rule for a different window's work now
saying a window picked by topic alone always gets the offer first (the private case 9/9).

## Session report (`research/eval/report/`)

`python -m research.eval.report` runs the session report's two prompts over the invented cases
in `cases.json`, through the report's own code: how a session was left
(`openbus/report_prompt.txt`), and which pull request took over a closed one's work
(`openbus/replaced_prompt.txt`). Add a case with any change to either prompt.

## Inline replies experiment (closing-question buttons: separate call vs the main parse)

**Question.** A turn that ends on "Should I …?" gets accept/decline reply buttons from a
small extra model call (design A, merged in #282), because the parser prompt deliberately
tells the main parse NOT to emit a `question` for a closing offer above an empty input.
Could the main parse return the buttons in the same response (design B: one new optional
output field, `closing_replies`, plus three comment lines in the schema; `question`
semantics untouched), so the extra call and its cache can be deleted? Branch
`exp/inline-closing-replies` is B; main is A; C is main with the call switched off.

**Method.** `closing_questions/` holds 32 synthetic screens (Claude and Codex chrome,
auto mode on and off): single-step yes/no, gated multi-step, either/or, wh-questions,
open-ended requests, destructive wording, code identifiers, a wrapped paragraph, a bold
question, a `! command` handoff, a provider error, and offers that must stay idle (not auto
mode, user already typed, old question already answered, Codex). Each carries a
`closing_replies` block (kind, and the step words a checkpoint button may name).
`python -m research.eval.closing_replies run --tag X --out X.json --existing` (run it in a tree
with #282 for A, add `--no-replies` there for C, in the experiment branch for B) pushes them, plus the 62 regular samples,
through the production `classify()` five times per condition (gemini-3.1-flash-lite,
temperature 0, the production Vertex path) and records every call's tokens and latency,
the parse's raw output, a deterministic rubric, and a judge-model verdict on button
quality. The rubric: accept first and decline second for yes/no, "Yes, but check with me
before X" only for steps the question names (gated), no buttons for open-ended, either/or
and wh questions, and the idle screens stay idle. The rubric is stricter than the judge,
and both are reported.

**Results (5 runs per case; counts are passes over runs).**

| | A separate call | B inline | C no buttons |
|---|---|---|---|
| yes/no, rubric (of 50) | 40 | 35 | 20 |
| yes/no, judge (of 50) | 50 | 40 | 30 |
| gated multi-step, rubric (of 20) | 13 | 0 | 0 |
| gated, judge (of 20) | 20 | 10 | 20 |
| either/or, wh, open-ended: no buttons (of 55) | 35 | 32 | 41 |
| offers that must stay idle (of 30) | 30 | 30 | 30 |
| regular corpus structured pass (of 310) | 305 | 300 | 295 |
| regular corpus failures | 16 | 16, 59 | 16, 58, 59 |
| screen runs proposing buttons with no question (of 470) | 0 | 35 | 0 |
| first-parse input tokens (mean) | 8706 | 8794 (+88, +1.0%) | 8706 |
| first-parse output tokens (mean) | 155.8 | 156.8 | 154.6 |
| first-parse latency (mean) | 1.51 s | 1.50 s | 1.44 s |
| extra call | 101 over 5 runs, 145 in, 33 out tokens, 0.90 s mean, 1.18 s p90 | none | none |
| production lines (openbus/) vs pre-#282 | +86 net | +66 net (20 fewer than A, including the 4-line prompt field) | 0 |
| all three: closing samples matching their expected tool/activity/question shape (of 160) | 160 | 160 | 160 |

**What the numbers say.**

- Idle detection did not move in any design: the offers that must stay idle stayed idle
  every run, so B does not threaten the idle/closing-offer rule. Sample 16 is the known
  failure.
- B's buttons are worse where it matters. On the gated sample 58 B returned
  accept and decline and never the per-step checkpoints A gives; on the single-step
  sample 59 it invented a checkpoint ("Yes, but check with me before sending") on every
  run, which fails that sample's accept-then-decline check. Across the four gated synthetic
  cases B produced no usable checkpoint button in 20 runs; it offers partial-scope options
  ("Commit and push only") instead. A single schema comment carrying a conditional rule
  (checkpoint only steps the question names) is not followed by this model; the separate
  call, whose whole input is the question, is.
- B proposes buttons on screens where no closing question is detected (35 of 470 screen runs, one count per run even where `classify()` re-read a slice:
  the not-auto-mode offers, the user-already-typed draft, Codex, and regular samples
  03, 04 and 16). `classify()` discards them, so nothing wrong reaches the phone, but they are
  paid-for output tokens.
- Both designs hand out buttons for some either/or and wh questions, which the spec says
  must be empty; A is a little better on that (35 vs 32 of 55) and A's cache means that
  is one call per question. Where the main parse itself emits a `question` with options
  (about 40% of yes/no screens), those win in every design, so that behaviour is
  independent of this choice.
- Cost is a wash. B adds about 330 bytes of prompt, +88 input tokens per parse (+1.0%).
  Local telemetry shows roughly 4k to 14k parses per busy day at about 15k input tokens
  and about $0.003 each, so B costs on the order of 0.4 to 1.2 million extra input tokens
  and a few tens of cents a day across the fleet. A costs about $0.0001 and 0.9 s per
  distinct closing question, a few cents a day, and the latency is on a path where the
  card has already rendered (the buttons appear on the next tick).
- Run-to-run variance at temperature 0 was low: 4 of 32 cases flipped under A, 1 under B
  and 1 under C.
- Caveat: in this corpus a rejected session name made `classify()` re-read a slice on 73%
  of screens under every condition. That retry costs the same everywhere, so the
  comparison holds, but absolute token and latency figures are inflated by it.

**Decision: keep A, delete nothing.** B saves about 20 production lines and the call, but
loses the checkpoint buttons, regresses the existing sample 59, and spends tokens on every
parse to save a cheap call that only fires on a detected closing question. A hybrid (ask
B inline, fall back to the call when the field is empty) does not help, because B's
failures are wrong options, not empty ones. Revisit if the model or the field's wording
improves enough for B to pass the gated cases; rerun the harness above to check.
