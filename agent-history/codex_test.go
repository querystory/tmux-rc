package main

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"testing"
	"time"
	"unsafe"
)

// No test may read the real ~/.codex (or any harness's data); each one that needs it
// writes its own. opencode is a stand-in printing $OPENCODE_ROWS, else no rows.
func TestMain(m *testing.M) {
	dir, err := os.MkdirTemp("", "codex-home")
	if err == nil {
		err = os.WriteFile(filepath.Join(dir, "opencode"), []byte("#!/bin/sh\necho \"${OPENCODE_ROWS:-[]}\"\n"), 0o700)
	}
	if err != nil {
		panic(err)
	}
	os.Setenv("CODEX_HOME", dir)
	os.Setenv("CLAUDE_CONFIG_DIR", dir)
	os.Setenv("PI_CODING_AGENT_DIR", dir)
	os.Setenv("FREEHAND_HOME", dir)
	os.Setenv("HOME", dir) // Antigravity has no variable of its own
	os.Setenv("PATH", dir+string(os.PathListSeparator)+os.Getenv("PATH"))
	noDetach = true
	code := m.Run()
	os.RemoveAll(dir)
	os.Exit(code)
}

const codexID = "0000aaaa-0000-7000-8000-000000000001"

// A thread started, then resumed into a second rollout file; both user-message shapes
// Codex has written, and model/tool traffic that must not reach the index.
var codexRollouts = map[string]string{
	"2026/09/01/rollout-2026-09-01T10-00-00-" + codexID + ".jsonl": `{"timestamp":"2026-09-01T10:00:00Z","type":"session_meta","payload":{"id":"` + codexID + `","parent_thread_id":null,"cwd":"/src/my repo","source":"cli","git":{"branch":"main"}}}
{"timestamp":"2026-09-01T10:00:01Z","type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"# AGENTS.md instructions"}]}}
{"timestamp":"2026-09-01T10:00:02Z","type":"event_msg","payload":{"type":"item_completed","item":{"type":"UserMessage","content":[{"type":"text","text":"fix live mode"}]}}}
{"timestamp":"2026-09-01T10:00:03Z","type":"response_item","payload":{"type":"function_call_output","output":"{\"type\":\"UserMessage\",\"secret\":\"tool output\"}"}}
{"timestamp":"2026-09-01T10:00:04Z","type":"event_msg","payload":{"type":"agent_message","message":"On it."}}
`,
	"2026/09/02/rollout-2026-09-02T09-00-00-" + codexID + "_0000bbbb-0000-7000-8000-000000000002.jsonl": `{"timestamp":"2026-09-02T09:00:00Z","type":"session_meta","payload":{"id":"` + codexID + `","parent_thread_id":null,"cwd":"/src/my repo","source":"cli","git":{"branch":"feat/x"}}}
{"timestamp":"2026-09-02T09:00:05Z","type":"event_msg","payload":{"type":"user_message","message":"also the tests"}}
{"timestamp":"2026-09-02T09:00:06Z","type":"event_msg","payload":{"type":"item_completed","item":{"type":"CommandExecution","command":["/bin/bash","-lc","git push && gh pr create --fill"],"exit_code":0,"aggregated_output":"remote: https://github.com/o/r/pull/new/feat/x\nhttps://github.com/o/r/pull/7\n"}}}
{"timestamp":"2026-09-02T09:00:07Z","type":"event_msg","payload":{"type":"item_completed","item":{"type":"CommandExecution","command":["/bin/bash","-lc","gh pr create --fill"],"exit_code":1,"aggregated_output":"a pull request already exists:\nhttps://github.com/o/r/pull/8\n"}}}
{"timestamp":"2026-09-02T09:00:08Z","type":"event_msg","payload":{"type":"item_completed","item":{"type":"CommandExecution","command":["/bin/bash","-lc","gh pr view 9"],"exit_code":0,"aggregated_output":"https://github.com/o/r/pull/9\n"}}}
{"timestamp":"2026-09-02T09:00:08Z","type":"event_msg","payload":{"type":"item_completed","item":{"type":"CommandExecution","command":["/bin/bash","-lc","gh pr create --fill && gh pr view 11"],"exit_code":0,"aggregated_output":"https://github.com/o/r/pull/10\nhttps://github.com/o/r/pull/11\n"}}}
{"timestamp":"2026-09-02T09:00:09Z","type":"event_msg","payload":{"type":"task_complete"}}

{"timestamp":"2026-09-02T09:00:11Z","type":"event_msg","payl`, // cut short by a crash

	// Work the thread delegated to a subagent: indexed under it.
	"2026/09/01/rollout-2026-09-01T10-00-05-0000dddd-0000-7000-8000-000000000004.jsonl": `{"timestamp":"2026-09-01T10:00:05Z","type":"session_meta","payload":{"id":"0000dddd-0000-7000-8000-000000000004","parent_thread_id":"` + codexID + `","cwd":"/src/my repo","source":{"subagent":{"thread_spawn":{"parent_thread_id":"` + codexID + `","agent_path":"/root/menu_grounding"}}}}}
{"timestamp":"2026-09-01T10:00:06Z","type":"response_item","payload":{"type":"agent_message","content":[{"type":"encrypted_content","encrypted_content":"x"}]}}
`,
	// An approval review Codex ran as a subagent: not indexed.
	"2026/09/01/rollout-2026-09-01T10-00-03-0000cccc-0000-7000-8000-000000000003.jsonl": `{"timestamp":"2026-09-01T10:00:03Z","type":"session_meta","payload":{"id":"0000cccc-0000-7000-8000-000000000003","parent_thread_id":"` + codexID + `","cwd":"/src/my repo","source":{"subagent":{"other":"guardian"}}}}
{"timestamp":"2026-09-01T10:00:03Z","type":"event_msg","payload":{"type":"user_message","message":"review this transcript"}}
`,
}

func writeCodex(t *testing.T) {
	t.Helper()
	t.Setenv("CODEX_HOME", t.TempDir())
	for name, body := range codexRollouts {
		path := filepath.Join(codexSessionsDir(), name)
		must(t, os.MkdirAll(filepath.Dir(path), 0o700))
		must(t, os.WriteFile(path, []byte(body), 0o600))
	}
	names := `{"id":"` + codexID + `","thread_name":"First name"}
{"id":"someone-else","thread_name":"Not this one"}
{"id":"` + codexID + `","thread_name":"live mode fix"}
`
	must(t, os.WriteFile(filepath.Join(codexDir(), "session_index.jsonl"), []byte(names), 0o600))
}

func TestReadCodex(t *testing.T) {
	writeCodex(t)
	sessions := sessionsOf(t)
	if len(sessions) != 3 || len(sessions[0]) != 2 {
		t.Fatalf("sessions = %v, want the resumed thread's two files together, then its subagents", sessions)
	}
	s, err := ReadCodex(sessions[0])
	must(t, err)
	want := []Message{{"2026-09-01T10:00:02Z", "user", "fix live mode"}, {"2026-09-02T09:00:05Z", "user", "also the tests"}}
	if len(s.Messages) != len(want) || s.Messages[0] != want[0] || s.Messages[1] != want[1] {
		t.Errorf("messages = %+v, want %+v", s.Messages, want)
	}
	check(t, "id", s.ID, codexID)
	check(t, "title (last rename wins)", s.Title, "live mode fix")
	check(t, "branches", strings.Join(s.Branches, ","), "main,feat/x")
	check(t, "prs (opened, not failed or only viewed)", strings.Join(s.PRs, ","), "https://github.com/o/r/pull/7")
	check(t, "entrypoint", s.Entrypoint, "cli")
	check(t, "started", s.Started, "2026-09-01T10:00:00Z")
	check(t, "last_active", s.LastActive, "2026-09-02T09:00:11Z")
	check(t, "resume", ResumeLine(s.Cwd, s.ResumeArgv), "cd '/src/my repo' && 'codex' 'resume' '"+codexID+"'")

	// An unreadable name log is an error, not an untitled thread, and isn't cached.
	if os.Getuid() != 0 {
		names := filepath.Join(codexDir(), "session_index.jsonl")
		delete(nameLogs, names)
		must(t, os.Chmod(names, 0o000))
		if _, err := ReadCodex(sessions[0]); err == nil {
			t.Errorf("unreadable name log read as no names")
		}
		must(t, os.Chmod(names, 0o600))
		s, err = ReadCodex(sessions[0])
		must(t, err)
		check(t, "title after the log is readable", s.Title, "live mode fix")
	}
	// A thread nobody named stays untitled.
	must(t, os.Remove(filepath.Join(codexDir(), "session_index.jsonl")))
	s, err = ReadCodex(sessions[0])
	must(t, err)
	check(t, "unnamed title", s.Title, "")
}

func TestIndexCodexTakesOneThreadAndItsSubagents(t *testing.T) {
	t.Setenv("AGENT_HISTORY_DIR", t.TempDir())
	writeCodex(t)
	other := "0000eeee-0000-7000-8000-000000000005"
	must(t, os.WriteFile(filepath.Join(codexSessionsDir(), "2026/09/01/rollout-2026-09-01T11-00-00-"+other+".jsonl"),
		[]byte(`{"timestamp":"2026-09-01T11:00:00Z","type":"session_meta","payload":{"id":"`+other+`","cwd":"/r","source":"cli"}}`+"\n"), 0o600))
	must(t, IndexCodex(codexID))
	entries, err := indexEntries()
	must(t, err)
	want := []string{indexPath("codex", codexID, "0000dddd-0000-7000-8000-000000000004"), indexPath("codex", "", codexID)}
	if len(entries) != 2 || !slices.Contains(entries, want[0]) || !slices.Contains(entries, want[1]) {
		t.Errorf("entries = %v, want %v", entries, want)
	}

	// The thread expunged, its subagent's rollout left behind: nothing is indexed again.
	must(t, os.RemoveAll(filepath.Join(Root(), "index")))
	rollouts, err := filepath.Glob(filepath.Join(codexSessionsDir(), "*/*/*/rollout-*-"+codexID+"*.jsonl"))
	must(t, err)
	for _, f := range rollouts {
		must(t, os.Remove(f))
	}
	must(t, IndexCodex(codexID))
	if entries, _ := indexEntries(); len(rollouts) != 2 || len(entries) != 0 {
		t.Errorf("after expunge, entries = %v (removed %d rollouts)", entries, len(rollouts))
	}
}

// Every shape a create can take links its PR; text that only reads like one links none.
func TestCodexPRsByCommandShape(t *testing.T) {
	for _, c := range []struct {
		command, want string
	}{
		{`["gh","pr","create","--fill"]`, "https://github.com/o/r/pull/7"},
		{`["/bin/bash","-lc","gh -R o/r pr create --fill"]`, "https://github.com/o/r/pull/7"},
		{`["/bin/bash","-lc","gh --repo=o/r pr create"]`, "https://github.com/o/r/pull/7"},
		{`["/bin/bash","-lc","gh pr -R o/r create"]`, "https://github.com/o/r/pull/7"},
		{`["/bin/bash","-lc","gh pr view 7 # then create"]`, ""},
		{`["/bin/bash","-lc","high pr create"]`, ""},
		{`["/bin/bash","-lc","gh pr create --fill || gh pr view 7"]`, ""},
		{`["/bin/bash","-lc","git commit -m 'next; gh pr create' && gh pr view 7"]`, ""},
		{`["/bin/bash","-lc","git commit -m \"a \\\"q\\\"; gh pr create\" && gh pr view 7"]`, ""},
		{`["/bin/bash","-lc","gh pr create --title 'Beds; edging' --body \"x\""]`, "https://github.com/o/r/pull/7"},
	} {
		path := filepath.Join(t.TempDir(), "rollout-2026-09-01T10-00-00-"+codexID+".jsonl")
		must(t, os.WriteFile(path, []byte(`{"timestamp":"2026-09-01T10:00:00Z","type":"event_msg","payload":{"type":"item_completed","item":{"type":"CommandExecution","command":`+c.command+`,"exit_code":0,"aggregated_output":"https://github.com/o/r/pull/7\n"}}}`+"\n"), 0o600))
		s, err := ReadCodex([]string{path})
		must(t, err)
		check(t, c.command, strings.Join(s.PRs, ","), c.want)
	}
}

// A thread resumed headless (codex exec resume) marks the prompts sent then as exec.
func TestCodexHeadlessResumeMarksItsPrompts(t *testing.T) {
	path := filepath.Join(t.TempDir(), "rollout-2026-09-01T10-00-00-"+codexID+".jsonl")
	must(t, os.WriteFile(path, []byte(`{"timestamp":"t1","type":"session_meta","payload":{"source":"cli"}}
{"timestamp":"t2","type":"event_msg","payload":{"type":"user_message","message":"edge the beds"}}
{"timestamp":"t3","type":"session_meta","payload":{"source":"exec"}}
{"timestamp":"t4","type":"event_msg","payload":{"type":"user_message","message":"report progress"}}
`), 0o600))
	s, err := ReadCodex([]string{path})
	must(t, err)
	check(t, "kinds", fmt.Sprint(s.Messages), "[{t2 user edge the beds} {t4 exec report progress}]")
}

// Expunge removes a thread's rollouts and its entries but not its subagents' rollouts, so a
// reconcile must not index those again, nor what they delegated in turn. Codex's own
// retention leaves the thread's entry, and its subagents stay indexed.
func TestReconcileLeavesAnExpungedThreadsSubagentsOut(t *testing.T) {
	for _, expunged := range []bool{true, false} {
		t.Setenv("AGENT_HISTORY_DIR", t.TempDir())
		t.Setenv("CLAUDE_CONFIG_DIR", t.TempDir())
		writeCodex(t)
		child, grandchild := "0000dddd-0000-7000-8000-000000000004", "0000ffff-0000-7000-8000-000000000006"
		must(t, os.WriteFile(filepath.Join(codexSessionsDir(), "2026/09/01/rollout-2026-09-01T10-00-07-"+grandchild+".jsonl"),
			[]byte(`{"timestamp":"2026-09-01T10:00:07Z","type":"session_meta","payload":{"id":"`+grandchild+`","parent_thread_id":"`+child+`","cwd":"/r"}}`+"\n"), 0o600))
		reconcileAll(false)
		rollouts, err := filepath.Glob(filepath.Join(codexSessionsDir(), "*/*/*/rollout-*-"+codexID+"*.jsonl"))
		must(t, err)
		for _, f := range rollouts {
			must(t, os.Remove(f))
		}
		if expunged {
			must(t, os.RemoveAll(filepath.Join(Root(), "index")))
		}
		reconcileAll(true)
		entries, err := indexEntries()
		must(t, err)
		if want := map[bool]int{true: 0, false: 3}[expunged]; len(entries) != want {
			t.Errorf("expunged %v: entries = %v, want %d", expunged, entries, want)
		}
	}
}

func TestReconcileIndexesCodex(t *testing.T) {
	t.Setenv("AGENT_HISTORY_DIR", t.TempDir())
	t.Setenv("CLAUDE_CONFIG_DIR", t.TempDir())
	writeCodex(t)
	if !reconcileAll(false) {
		t.Fatal("reconcile failed")
	}
	e, err := ReadEntry(indexPath("codex", "", codexID))
	must(t, err)
	check(t, "harness", e.Harness, "codex")
	if strings.Contains(e.body, "tool output") || strings.Contains(e.body, "agents md") || strings.Contains(e.body, "on it") {
		t.Errorf("entry leaked agent traffic: %q", e.body)
	}
	entries, err := indexEntries()
	must(t, err)
	if len(entries) != 2 {
		t.Errorf("entries = %v, want the thread and its delegated subagent, not the review", entries)
	}
	sub, err := ReadEntry(indexPath("codex", codexID, "0000dddd-0000-7000-8000-000000000004"))
	must(t, err)
	if sub.Parent != codexID || sub.Title != "menu_grounding" || sub.ResumeArgv != nil {
		t.Errorf("delegated subagent entry = %+v", sub)
	}
	// An entry is fresh while no file of its thread is newer; resuming writes one.
	info, err := os.Stat(e.Path)
	must(t, err)
	must(t, os.WriteFile(e.Path, []byte("sentinel"), 0o600))
	must(t, os.Chtimes(e.Path, info.ModTime(), info.ModTime()))
	reconcileAll(false)
	if data, _ := os.ReadFile(e.Path); string(data) != "sentinel" {
		t.Errorf("up-to-date entry was rewritten")
	}
	later := info.ModTime().Add(time.Minute)
	must(t, os.Chtimes(sessionsOf(t)[0][1], later, later))
	reconcileAll(false)
	if data, _ := os.ReadFile(e.Path); string(data) == "sentinel" {
		t.Errorf("entry not rebuilt when its thread was resumed")
	}

	// Renaming an idle thread touches only Codex's name log; that rebuilds it too.
	names := filepath.Join(codexDir(), "session_index.jsonl")
	f, err := os.OpenFile(names, os.O_APPEND|os.O_WRONLY, 0)
	must(t, err)
	_, err = f.WriteString(`{"id":"` + codexID + `","thread_name":"renamed later","updated_at":"` + later.Add(time.Hour).Format(time.RFC3339Nano) + `"}` + "\n")
	must(t, err)
	must(t, f.Close())
	reconcileAll(false)
	e, err = ReadEntry(e.Path)
	must(t, err)
	check(t, "title after rename", e.Title, "renamed later")

	// Retention deletes a thread's oldest file first; the entry still has a source.
	must(t, os.Remove(sessionsOf(t)[0][0]))
	reconcileAll(false)
	e, err = ReadEntry(e.Path)
	must(t, err)
	if e.SourceMissing || e.ResumeArgv == nil {
		t.Errorf("thread with a surviving rollout marked missing: %+v", e)
	}
}

// A session copied to another account stays in both; each account is reconciled alone.
func TestReconcileKeepsTheNewestAccountsCopy(t *testing.T) {
	t.Setenv("AGENT_HISTORY_DIR", t.TempDir())
	t.Setenv("CLAUDE_CONFIG_DIR", t.TempDir())
	source := func() string {
		e, err := ReadEntry(indexPath("codex", "", codexID))
		must(t, err)
		return e.Source
	}
	last := map[string]string{}
	write := func(age time.Duration) string {
		writeCodex(t)
		files := sessionsOf(t)[0]
		for _, f := range files {
			at := time.Now().Add(-age)
			must(t, os.Chtimes(f, at, at))
		}
		last[codexDir()] = files[len(files)-1]
		return codexDir()
	}
	older, newer := write(2*time.Hour), write(time.Hour)
	renamed := time.Now().Format(time.RFC3339Nano)
	for _, home := range []string{older, newer, older} {
		t.Setenv("CODEX_HOME", home)
		reconcileAll(false)
	}
	check(t, "source", source(), last[newer])
	reconcileAll(true) // a rebuild of the older's account, as after a new format
	check(t, "source once rebuilt", source(), last[newer])
	must(t, MarkMissing(indexPath("codex", "", codexID), true)) // gone for a while, and back
	reconcileAll(true)
	check(t, "source while the index says the newer is missing", source(), last[older])
	t.Setenv("CODEX_HOME", newer)
	reconcileAll(false)
	check(t, "source once its account is scanned", source(), last[newer])
	// Renamed in both since: that time is the same for either copy, and decides nothing.
	t.Setenv("AGENT_HISTORY_DIR", t.TempDir())
	for _, home := range []string{older, newer, older} {
		name := fmt.Sprintf(`{"id":%q,"thread_name":"renamed","updated_at":%q}`+"\n", codexID, renamed)
		must(t, os.WriteFile(filepath.Join(home, "session_index.jsonl"), []byte(name), 0o600))
		t.Setenv("CODEX_HOME", home)
		reconcileAll(false)
		if home == newer {
			check(t, "source once renamed", source(), last[newer])
		}
	}
	check(t, "source after the older is scanned again", source(), last[newer])
	must(t, os.Remove(last[newer])) // gone from there: the copy left is the one to resume
	reconcileAll(false)
	check(t, "source once the newer is gone", source(), last[older])
}

func sessionsOf(t *testing.T) [][]string {
	t.Helper()
	sessions, err := codexSessions()
	must(t, err)
	return sessions
}

func TestRunningCodex(t *testing.T) {
	writeCodex(t)
	// CODEX_HOME reached through a symlink: open files still show the real path.
	link := filepath.Join(t.TempDir(), "codex-link")
	must(t, os.Symlink(codexDir(), link))
	t.Setenv("CODEX_HOME", link)
	var name string
	for n := range codexRollouts {
		name = n
	}
	path := filepath.Join(codexSessionsDir(), name)
	id := codexThreadID(name)
	running := func() (Running, bool) {
		got, err := RunningCodex()
		must(t, err)
		r, ok := got[id]
		return r, ok
	}

	// Holding a rollout open doesn't make a process the session: this test isn't codex.
	f, err := os.Open(path)
	must(t, err)
	defer f.Close()
	if r, ok := running(); ok {
		t.Errorf("a non-codex process holding the rollout counted: %+v", r)
	}

	// A process named codex (a shell under that name) does. Its command line is read
	// too, so each shape Codex runs under is a script of that name in the shell's
	// directory: `codex resume <id>`, `codex app-server <rollout>`, and a bare client
	// holding its rollout, here `codex hold <rollout>`.
	bin := t.TempDir()
	codex := filepath.Join(bin, "codex")
	must(t, os.Symlink("/bin/sh", codex))
	for _, name := range []string{"resume", "app-server", "hold"} {
		// read is a builtin: the shell itself waits, holding the file (a trailing
		// external command would be exec'd in its place).
		must(t, os.WriteFile(filepath.Join(bin, name), []byte(`[ -f "$1" ] && exec 3<"$1"; read -r _`), 0o600))
	}
	// start runs `argv0 args...`, waiting until it holds its file when it will; a
	// command line is readable at once.
	// tty, when set, starts the next in a session of its own: on that terminal (a pty,
	// so in a pane), or with none ("none", so in no pane). Unset, it shares the test's.
	tty := ""
	start := func(argv0 string, holds bool, args ...string) *exec.Cmd {
		cmd := exec.Command(codex, args...)
		cmd.Args[0], cmd.Dir = argv0, bin
		cmd.Env = append(os.Environ(), "TMUX_PANE=%99")
		cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: tty == "", Setsid: tty != ""}
		if tty == "pty" {
			cmd.Stdin = openPTY(t)
			cmd.SysProcAttr.Setctty = true
		} else {
			stdin, err := cmd.StdinPipe()
			must(t, err)
			t.Cleanup(func() { stdin.Close() })
		}
		must(t, cmd.Start())
		for deadline := time.Now().Add(5 * time.Second); holds && time.Now().Before(deadline); time.Sleep(20 * time.Millisecond) {
			if _, err := os.Readlink(fmt.Sprintf("/proc/%d/fd/3", cmd.Process.Pid)); err == nil {
				break
			}
		}
		return cmd
	}
	stop := func(cmd *exec.Cmd) {
		syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
		cmd.Wait()
	}
	// A process with no terminal (tests under CI) is in no pane, whatever its
	// environment says.
	pane := "%99"
	if tty, _ := procStat(os.Getpid(), 7); tty == "0" {
		pane = ""
	}
	cmd := start(codex, true, "hold", path)
	if r, ok := running(); !ok || r.PID != cmd.Process.Pid || r.TmuxPane != pane {
		t.Errorf("codex holding the rollout = %+v, %v", r, ok)
	}
	stop(cmd)
	if r, ok := running(); ok {
		t.Errorf("exited codex counted as running: %+v", r)
	}

	// The sandbox helper is no session, whatever it holds. The app-server daemon holds
	// rollouts for its clients: the thread is live, but the daemon is not its process.
	helper := start("/tmp/arg0/codex-linux-sandbox", true, "hold", path)
	if r, ok := running(); ok {
		t.Errorf("a sandbox helper holding the rollout counted: %+v", r)
	}
	stop(helper)
	// A client that resumed the thread names it on its command line and holds nothing.
	// Alone, that proves nothing: it may have switched to another thread since (`/new`),
	// and this one is then nobody's. While the daemon holds the thread, the one client
	// naming it is its process; two naming it, and neither is; gone, it is the daemon's.
	client := start(codex, false, "resume", id)
	if r, ok := running(); ok {
		t.Errorf("a client naming a thread nothing holds counted: %+v", r)
	}
	daemon := start(codex, true, "app-server", path)
	if r, ok := running(); !ok || r.PID != client.Process.Pid || r.TmuxPane != pane {
		t.Errorf("resuming client = %+v, %v", r, ok)
	}
	twin := start(codex, false, "resume", id)
	if r, ok := running(); !ok || r.PID != 0 || r.TmuxPane != "" {
		t.Errorf("thread two clients name = %+v, %v", r, ok)
	}
	stop(twin)
	stop(client)
	if r, ok := running(); !ok || r.PID != 0 {
		t.Errorf("daemon-held thread after its client left = %+v, %v", r, ok)
	}
	stop(daemon)
	if r, ok := running(); ok {
		t.Errorf("thread counted as running with nothing holding it: %+v", r)
	}

	// Open in two accounts (Move leaves a copy): the client is kept over the daemon's
	// copy, whichever account is read first.
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("CODEX_HOME", "")
	var copies []string
	for _, account := range []string{".codex", ".codex2"} {
		f := filepath.Join(home, account, "sessions", name)
		must(t, os.MkdirAll(filepath.Dir(f), 0o700))
		must(t, os.WriteFile(f, nil, 0o600))
		copies = append(copies, f)
	}
	for i := range copies {
		client, daemon := start(codex, true, "hold", copies[i]), start(codex, true, "app-server", copies[1-i])
		if r, ok := running(); !ok || r.PID != client.Process.Pid {
			t.Errorf("client in %s, daemon in the other account = %+v, %v", copies[i], r, ok)
		}
		stop(client)
		stop(daemon)
	}
	// Two clients, one in a pane and one in none: the pane's, whichever starts (and is
	// read) first.
	for i := range copies {
		for _, paneFirst := range []bool{true, false} {
			tty = map[bool]string{true: "pty", false: "none"}[paneFirst]
			first := start(codex, true, "hold", copies[i])
			tty = map[bool]string{true: "none", false: "pty"}[paneFirst]
			second := start(codex, true, "hold", copies[1-i])
			tty = ""
			inPane := map[bool]*exec.Cmd{true: first, false: second}[paneFirst]
			if r, ok := running(); !ok || r.PID != inPane.Process.Pid || r.TmuxPane != "%99" {
				t.Errorf("client in a pane in %s, pane first %v = %+v, %v", copies[i], paneFirst, r, ok)
			}
			stop(first)
			stop(second)
		}
	}
}

func TestCodexProcess(t *testing.T) {
	bin := "/home/u/.codex/packages/app-server-daemon/releases/0.1/bin/codex"
	for _, c := range []struct {
		argv    []string
		session string
		role    role
	}{
		{[]string{"codex", "resume", codexID}, codexID, client},
		{[]string{"codex", "resume", strings.ToUpper(codexID)}, codexID, client}, // pasted
		{[]string{"codex", "--model", "m", "resume", codexID}, codexID, client},
		{[]string{"codex", "resume", "--model", "m", codexID}, codexID, client},
		{[]string{"codex", "exec", "resume", codexID}, codexID, client},
		{[]string{"codex", "resume", codexID, "Carried over.\n/h/projects/-p/0000eeee-0000-7000-8000-000000000005.jsonl"}, codexID, client}, // a move's note
		{[]string{"codex", "resume", "--last"}, "", client},
		{[]string{"codex", "resume"}, "", client},
		{[]string{"codex", "fork", codexID}, "", client},
		{[]string{"codex"}, "", client},
		{[]string{""}, "", client}, // a process with no command line
		{[]string{bin, "app-server", "--listen", "unix://", "--managed-daemon"}, "", holder},
		{[]string{bin, "app-server", "daemon", "pid-update-loop"}, "", holder},
		{[]string{"/tmp/x/codex-linux-sandbox", "-s", "bash", "-c", "systemctl", "resume", codexID}, "", helper},
	} {
		if session, r := codexProcess(c.argv); session != c.session || r != c.role {
			t.Errorf("codexProcess(%q) = %q, %v; want %q, %v", c.argv, session, r, c.session, c.role)
		}
	}
}

// IDs from transcript data name index paths, so anything but a plain name is refused.
func TestIndexRefusesPathShapedIDs(t *testing.T) {
	t.Setenv("AGENT_HISTORY_DIR", t.TempDir())
	writeCodex(t)
	path := filepath.Join(codexSessionsDir(), "2026/09/03/rollout-2026-09-03T10-00-00-0000eeee-0000-7000-8000-000000000005.jsonl")
	must(t, os.MkdirAll(filepath.Dir(path), 0o700))
	must(t, os.WriteFile(path, []byte(`{"timestamp":"t","type":"session_meta","payload":{"parent_thread_id":"../../escape","source":{"subagent":{"thread_spawn":{}}}}}`+"\n"), 0o600))
	if err := indexFile(harnesses[1], []string{path}, false); err == nil {
		t.Error("a parent of ../../escape was indexed")
	}
	if _, err := os.Stat(filepath.Join(Root(), "escape")); err == nil {
		t.Error("an entry was written outside the index")
	}
}

// codexDir is the one account a test sets with CODEX_HOME.
func codexDir() string { return codexDirs()[0] }

func codexSessionsDir() string { return filepath.Join(codexDir(), "sessions") }

// Every Codex account in HOME is indexed, as tmux-rc lists them (~/.codex2 too), but not
// an import's backup; a thread copied to two (Move) is indexed from the newer copy, by
// reconcile and by `session <id>` alike.
func TestCodexSessionsListEveryAccountAndKeepTheNewerCopy(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	t.Setenv("CODEX_HOME", "")
	t.Setenv("AGENT_HISTORY_DIR", t.TempDir())
	moved, only := "0000aaaa-0000-7000-8000-000000000001", "0000bbbb-0000-7000-8000-000000000002"
	write := func(account, id string, age time.Duration) string {
		path := filepath.Join(home, account, "sessions/2026/09/01/rollout-2026-09-01T10-00-00-"+id+".jsonl")
		must(t, os.MkdirAll(filepath.Dir(path), 0o700))
		must(t, os.WriteFile(path, []byte(`{"timestamp":"2026-09-01T10:00:00Z","type":"session_meta","payload":{"id":"`+id+`","cwd":"/r","source":"cli"}}`+"\n"), 0o600))
		at := time.Now().Add(-age)
		must(t, os.Chtimes(path, at, at))
		return path
	}
	write(".codex", moved, 2*time.Hour)
	newer, alone := write(".codex2", moved, time.Hour), write(".codex2", only, time.Hour)
	write(".codex-work.pre-import-1", moved, 0)
	sessions, err := codexSessions()
	must(t, err)
	copies, err := latestCopies(codex, sessions)
	must(t, err)
	var got []string
	for _, files := range copies {
		got = append(got, files[0])
	}
	slices.Sort(got)
	check(t, "indexed", strings.Join(got, ","), newer+","+alone)

	newest := write(".codex", moved, 0) // listed first now, and newer
	must(t, IndexCodex(moved))
	entries, err := indexEntries()
	must(t, err)
	var source string
	for _, path := range entries {
		if e, err := ReadEntry(path); err == nil && e.ID == moved {
			source = e.Source
		}
	}
	check(t, "session <id> source", source, newest)
}

// openPTY is a new pseudo-terminal's far end, for a process to take as its terminal.
func openPTY(t *testing.T) *os.File {
	ptmx, err := os.OpenFile("/dev/ptmx", os.O_RDWR, 0)
	must(t, err)
	t.Cleanup(func() { ptmx.Close() })
	var unlock, n uint32
	for req, arg := range map[uintptr]*uint32{syscall.TIOCSPTLCK: &unlock, syscall.TIOCGPTN: &n} {
		if _, _, errno := syscall.Syscall(syscall.SYS_IOCTL, ptmx.Fd(), req, uintptr(unsafe.Pointer(arg))); errno != 0 {
			t.Fatal(errno)
		}
	}
	pts, err := os.OpenFile(fmt.Sprintf("/dev/pts/%d", n), os.O_RDWR|syscall.O_NOCTTY, 0)
	must(t, err)
	t.Cleanup(func() { pts.Close() })
	return pts
}
