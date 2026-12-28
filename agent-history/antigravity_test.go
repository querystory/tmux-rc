package main

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

const agyID = "0a1b2c3d-0000-4000-8000-00000000000a"

// writeAgy writes a file under a fresh Antigravity folder's path.
func writeAgy(t *testing.T, name, body string) string {
	t.Helper()
	path := filepath.Join(antigravityDirs()[0], name)
	must(t, os.MkdirAll(filepath.Dir(path), 0o700))
	must(t, os.WriteFile(path, []byte(body), 0o600))
	return path
}

func agyTranscript(t *testing.T, id string, lines ...string) string {
	t.Helper()
	return writeAgy(t, "brain/"+id+"/.system_generated/logs/transcript.jsonl", strings.Join(lines, "\n")+"\n")
}

func agyTyped(at, text string) string {
	return fmt.Sprintf(`{"source":"USER_EXPLICIT","type":"USER_INPUT","created_at":%q,"content":%q}`, at,
		"<USER_REQUEST>\n"+text+"\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nThe time is noon.\n</ADDITIONAL_METADATA>")
}

func TestAntigravity(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	t.Setenv("AGENT_HISTORY_DIR", t.TempDir())
	const listed, fresh, unplaced, moved, child, unlisted = agyID, "fresh", "unplaced", "moved", "child", "unlisted"
	path := agyTranscript(t, listed, agyTyped("2026-12-01T09:00:00Z", "plan a bird feeder"),
		`{"source":"MODEL","type":"PLANNER_RESPONSE","created_at":"2026-12-01T09:05:00Z","content":"Cedar."}`,
		agyTyped("2026-12-01T09:10:00Z", "what closes it, </USER_REQUEST>?"),
		`{"source":"MODEL","type":"PLANNER_RESPONSE","created_at":"2026-12-01T09:30:00Z","content":"Done."}`,
		`{"source":"MODEL","type":"PLAN`)
	agyTranscript(t, fresh, agyTyped("2026-12-02T09:00:00Z", "paint the shed"))
	agyTranscript(t, unplaced, agyTyped("2026-12-02T09:00:00Z", "name a cat"))
	agyTranscript(t, moved, agyTyped("2026-12-02T09:00:00Z", "name a dog"))
	must(t, os.Remove(agyTranscript(t, "deleted")))
	task := `{"source":"SYSTEM","type":"SYSTEM_MESSAGE","created_at":"2026-12-01T09:06:00Z","content":"compare hinges"}`
	agyTranscript(t, child, task, agyTyped("2026-12-01T09:07:00Z", "brass ones too"))
	agyTranscript(t, unlisted, task)
	listing := func(title string) {
		writeAgy(t, "cache/conversation_metadata.json", fmt.Sprintf(`{"conversations":{
			%q:{"summary":{"Title":%q,"WorkspaceURIs":["file:///src/my%%20garden"]},"is_internal":false},
			"unplaced":{"summary":{"WorkspaceURIs":["file:///a","file:///b"]},"is_internal":false},
			"deleted":{},
			"child":{"is_internal":true}}}`, listed, title))
	}
	listing("")
	writeAgy(t, "cache/last_conversations.json", `{"/src/elsewhere":"fresh","/x":"moved","/y":"moved","/a":"unplaced"}`)
	writeAgy(t, "history.jsonl", `{"display":"paint the shed","workspace":"/src/shed"}`+"\n"+
		`{"display":"paint the shed","workspace":"/src/shed","conversationId":"fresh"}`+"\n")
	reconcile := func() {
		t.Helper()
		if !reconcileAll(false, "antigravity") {
			t.Fatal("reconcile failed")
		}
	}
	reconcile()

	s, err := ReadAntigravity([]string{path})
	must(t, err)
	want := []Message{{"2026-12-01T09:00:00Z", "user", "plan a bird feeder"}, {"2026-12-01T09:10:00Z", "user", "what closes it, </USER_REQUEST>?"}}
	if fmt.Sprint(s.Messages) != fmt.Sprint(want) {
		t.Errorf("messages = %+v, want %+v", s.Messages, want)
	}
	check(t, "started", s.Started, "2026-12-01T09:00:00Z")
	check(t, "last active", s.LastActive, "2026-12-01T09:30:00Z")
	check(t, "resume", ResumeLine(s.Cwd, s.ResumeArgv), "cd '/src/my garden' && 'agy' '--conversation' '"+listed+"'")

	entry := func(id string) Entry {
		t.Helper()
		e, err := ReadEntry(indexPath("antigravity", "", id))
		must(t, err)
		return e
	}
	check(t, "a directory the prompt was typed in", entry(fresh).Cwd, "/src/shed")
	for _, id := range []string{unplaced, moved} {
		if e := entry(id); e.Cwd != "" || e.ResumeArgv == nil {
			t.Errorf("one of two directories was guessed, or no resume offered: %+v", e)
		}
	}
	for _, id := range []string{child, unlisted, "deleted"} {
		if _, err := os.Stat(indexPath("antigravity", "", id)); !os.IsNotExist(err) {
			t.Errorf("%s was indexed as a conversation: %v", id, err)
		}
	}

	// Neither a directory nor a title learned later touches the transcript.
	untouched := func(id string) func() {
		before, err := os.Stat(indexPath("antigravity", "", id))
		must(t, err)
		return func() {
			t.Helper()
			if after, err := os.Stat(indexPath("antigravity", "", id)); err != nil || !os.SameFile(before, after) {
				t.Errorf("another conversation's change rebuilt %s: %v", id, err)
			}
		}
	}
	unchanged := untouched(listed)
	writeAgy(t, "history.jsonl", `{"workspace":"/x","conversationId":"moved"}`+"\n")
	reconcile()
	check(t, "a directory learned later", entry(moved).Cwd, "/x")
	unchanged()
	must(t, os.Remove(filepath.Join(antigravityDirs()[0], "cache/last_conversations.json")))
	reconcile()
	check(t, "a directory no file gives any more", entry(fresh).Cwd, "")

	listing("Bird feeder")
	reconcile()
	check(t, "title", entry(listed).Title, "Bird feeder")

	// So is a transcript put back from an older backup.
	agyTranscript(t, listed, agyTyped("2026-12-01T09:00:00Z", "plan a bat box"))
	old := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	must(t, os.Chtimes(path, old, old))
	reconcile()
	if !strings.Contains(entry(listed).body, "bat box") {
		t.Error("an older transcript put back was not read")
	}

	// So is one moved with its times kept, here to another home.
	stamped, err := os.Stat(path)
	must(t, err)
	moveTo := t.TempDir()
	must(t, os.Rename(filepath.Join(os.Getenv("HOME"), ".gemini"), filepath.Join(moveTo, ".gemini")))
	t.Setenv("HOME", moveTo)
	reconcile()
	now := filepath.Join(antigravityDirs()[0], "brain", listed, ".system_generated/logs/transcript.jsonl")
	check(t, "source after a move", entry(listed).Source, now)
	if kept, err := os.Stat(now); err != nil || !kept.ModTime().Equal(stamped.ModTime()) {
		t.Fatalf("the move did not keep the transcript's time: %v", err)
	}

	// Another account's conversations are indexed from its own folder and listing, and a
	// conversation copied to it (a move) is indexed once, from the copy written last.
	home := os.Getenv("HOME")
	copyTo := filepath.Join(home, ".gemini-work", "antigravity-cli", "brain", listed, ".system_generated/logs/transcript.jsonl")
	must(t, os.MkdirAll(filepath.Dir(copyTo), 0o700))
	data, err := os.ReadFile(now)
	must(t, err)
	must(t, os.WriteFile(copyTo, data, 0o600))
	must(t, os.WriteFile(filepath.Join(home, ".gemini-work", "antigravity-cli", "history.jsonl"),
		[]byte(`{"workspace":"/src/work","conversationId":"`+listed+`"}`+"\n"), 0o600))
	later := stamped.ModTime().Add(time.Hour)
	must(t, os.Chtimes(copyTo, later, later))
	reconcile()
	if e := entry(listed); e.Source != copyTo || e.Cwd != "/src/work" || e.Title != "" {
		t.Errorf("the other account's copy was not indexed from its own folder: %+v", e)
	}
	must(t, os.RemoveAll(filepath.Join(home, ".gemini-work")))
	reconcile()

	// A listing that can't be read leaves the entries as they are.
	writeAgy(t, "cache/conversation_metadata.json", `{"conv`)
	if reconcileAll(true, "antigravity") {
		t.Error("an unreadable listing was taken for a complete one")
	}
	check(t, "title kept", entry(listed).Title, "Bird feeder")
}

// agyStep is a step of tool calls, each run_command's line given as the CLI writes it
// (JSON inside JSON), then their results in the order they finished.
func agyStep(commands []string, results ...string) string {
	var calls []string
	for _, c := range commands {
		calls = append(calls, fmt.Sprintf(`{"name":"run_command","args":{"CommandLine":%q}}`, c))
	}
	lines := []string{`{"source":"MODEL","type":"PLANNER_RESPONSE","tool_calls":[` + strings.Join(calls, ",") + `]}`}
	for _, r := range results {
		lines = append(lines, fmt.Sprintf(`{"source":"MODEL","type":"GENERIC","content":%q}`, "Created At: noon\n"+r))
	}
	return strings.Join(lines, "\n")
}

func agyMessage(sender, text string) string {
	return fmt.Sprintf(`{"source":"SYSTEM","type":"SYSTEM_MESSAGE","content":%q}`,
		"The following is a <SYSTEM_MESSAGE>.\n\n<SYSTEM_MESSAGE>\n[Message] timestamp=noon sender="+sender+" priority=HIGH content="+text)
}

func TestAntigravityPRs(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	t.Setenv("AGENT_HISTORY_DIR", t.TempDir())
	pr := func(n int) string { return fmt.Sprintf("https://github.com/example-org/feeder/pull/%d", n) }
	ok := func(out string) string { return "Command exited with code 0.\n\nCommand output:\n" + out }
	create := `"gh pr create --title \"Hinges\" --body \"brass, not steel; a || b\""`
	failed := "Command exited with code 1.\n\nCommand output:\nalready exists:\n"
	agyTranscript(t, agyID, agyTyped("2026-12-01T09:00:00Z", "build the feeder"),
		// Results out of order, one with a pushed branch's link, one a failed script's.
		agyStep([]string{create, `"git push -u origin fix/gh-auth"`, `"lint || true"`, `"npx playwright test"`}, ok("remote: https://github.com/example-org/feeder/pull/new/hinges\r\n"),
			failed, ok("Working...\r\n"+pr(1)+"\r\n"), ok("")),
		agyStep([]string{create, `"gh pr view 2 \"` + strings.Repeat("x", 40) + `\\<truncated 99 bytes>`}, failed, ok(pr(2)+"\n")), // cut off: may be anything
		agyStep([]string{`"gh pr view 3"`}, ok(pr(3)+"\n")),                                                                        // looked at
		agyStep([]string{create}, failed+pr(4)+"\n"),                                                                               // someone's
		agyStep([]string{create, `"gh pr list"`}, ok(pr(5)+"\n"+pr(6)+"\n")),                                                       // can't tell which
		agyStep([]string{`"gh pr create --title Kay\\'s || gh pr view --jq '.url'"`}, ok(pr(7)+"\n")),                              // the fallback's, maybe
		agyStep([]string{`"gh pr create > out"`, `"gh pr view 11 --json url"`}, ok(""), ok(pr(11)+"\n")),
		agyStep([]string{`"gh pr create > out; gh pr view 13"`}, ok(pr(13)+"\n")),
		agyStep([]string{`"gh pr create --body-file - <<'PR-BODY' && echo done\nkeep a || b, don't run\nmake test || make lint\nPR-BODY"`}, ok(pr(14)+"\ndone\n")),
		agyStep([]string{`"gh pr create --body-file - <<PR-BODY > out\nhi\nPR-BODY\ngh pr view 18"`}, ok(pr(18)+"\n")),
		agyStep([]string{`"gh pr create || cat url.txt"`}, ok(pr(15)+"\n")),
		agyStep([]string{`"gh pr create --body-file - <<< \"$b\" > out\ngh pr view 19"`}, ok(pr(19)+"\n")),
		agyStep([]string{`"gh pr create > out"`, `"GH_REPO=a/b env -u X gh pr view 16"`}, ok(""), ok(pr(16)+"\n")),
		agyStep([]string{`"gh pr create > out"`, `"echo pr view 22 | xargs gh"`}, ok(""), ok(pr(22)+"\n")),
		agyStep([]string{`"gh pr create > out"`, `"echo \"$(gh pr view 25)\""`}, ok(""), ok(pr(25)+"\n")),
		agyStep([]string{`"gh pr create > out"`, `"bash -lc 'gh pr view 26'"`}, ok(""), ok(pr(26)+"\n")),
		agyStep([]string{`"gh pr create > out"`, `"/usr/bin/gh pr view 27"`}, ok(""), ok(pr(27)+"\n")),
		agyStep([]string{`"gh pr create > out"`, `"\"/usr/bin/gh\" pr view 28"`}, ok(""), ok(pr(28)+"\n")),
		agyStep([]string{`"gh pr create > out"`, "\"u=`gh pr view 29`; echo $u\""}, ok(""), ok(pr(29)+"\n")),
		agyStep([]string{`"gh pr create > out"`, `"bash -lc 'cd /r && gh pr view 30'"`}, ok(""), ok(pr(30)+"\n")),
		agyStep([]string{`"gh pr create > out"`, `"echo pr view 24 | xargs gh;"`}, ok(""), ok(pr(24)+"\n")),
		agyStep([]string{`"gh pr create > out"`, `"echo 23 | xargs -I type \\\ntype gh pr view type"`}, ok(""), ok(pr(23)+"\n")),
		agyStep([]string{`"gh pr create --title 'fix <<EOF' > out\ncat url.txt"`}, ok(pr(20)+"\n")),
		agyStep([]string{`"gh pr create > out"`, `"cat <<EOF\n$(gh pr view 31)\nEOF"`}, ok(""), ok(pr(31)+"\n")),
		agyStep([]string{`"echo pr view 32 | xargs gh;gh pr create > out"`}, ok(pr(32)+"\n")),
		agyStep([]string{`"gh pr create --body 'After ` + pr(3) + `'"`}, ok(pr(17)+"\n"))) // the view's
	// A subagent's first word may be the system's; a subagent's subagent rolls up too, as
	// does one whose parent the listing has yet to name.
	agyTranscript(t, "helper", agyMessage("system", "you have started"), agyMessage(agyID, "add a perch"),
		agyStep([]string{create}, ok(pr(8)+"\n")))
	agyTranscript(t, "helper2", agyMessage("helper", "paint it"), agyStep([]string{create}, ok(pr(9)+"\n")))
	agyTranscript(t, "stray", agyMessage("nobody", "hi"), agyStep([]string{create}, ok(pr(10)+"\n")))
	late := agyTranscript(t, "late", agyMessage(agyID, "oil it"), agyStep([]string{create}, ok(pr(12)+"\n")))
	old := time.Date(2026, 12, 1, 9, 0, 0, 0, time.UTC)
	must(t, os.Chtimes(late, old, old))
	listing := func(late string) {
		writeAgy(t, "cache/conversation_metadata.json", `{"conversations":{"helper":{"is_internal":true},
			"helper2":{"is_internal":true},"stray":{"is_internal":true}`+late+`}}`)
	}
	listing("")
	reconcile := func() []string {
		t.Helper()
		if !reconcileAll(false, "antigravity") {
			t.Fatal("reconcile failed")
		}
		e, err := ReadEntry(indexPath("antigravity", "", agyID))
		must(t, err)
		return e.PRs
	}
	check(t, "prs", fmt.Sprint(reconcile()), fmt.Sprint([]string{pr(1), pr(14), pr(17), pr(8), pr(9)}))
	main := filepath.Join(antigravityDirs()[0], "brain", agyID, ".system_generated/logs/transcript.jsonl")
	if _, err := ReadAntigravity([]string{main, main + ".gone"}); err == nil {
		t.Error("a subagent gone since it was listed was read as one with no PRs")
	}
	// One listed later, its transcript older than its parent's, still counts.
	listing(`,"late":{"is_internal":true}`)
	check(t, "prs", fmt.Sprint(reconcile()), fmt.Sprint([]string{pr(1), pr(14), pr(17), pr(8), pr(9), pr(12)}))
	// A conversation moved to another account and resumed there is indexed from that
	// copy, though a subagent here is newer, and keeps the PRs of the subagents it left.
	want := fmt.Sprint([]string{pr(1), pr(14), pr(17), pr(8), pr(9), pr(12)})
	data, err := os.ReadFile(main)
	must(t, err)
	work := filepath.Join(os.Getenv("HOME"), ".gemini-work/antigravity-cli/brain", agyID, ".system_generated/logs/transcript.jsonl")
	must(t, os.MkdirAll(filepath.Dir(work), 0o700))
	must(t, os.WriteFile(work, data, 0o600))
	must(t, os.Chtimes(main, old, old))
	must(t, os.Chtimes(work, old.Add(time.Hour), old.Add(time.Hour)))
	check(t, "prs", fmt.Sprint(reconcile()), want)
	e, err := ReadEntry(indexPath("antigravity", "", agyID))
	must(t, err)
	check(t, "copy", e.Source, work)
	// A subagent that can't be read, its parent unknown, fails the run, and the entries
	// stand as they are.
	helper := filepath.Join(antigravityDirs()[0], "brain/helper/.system_generated/logs/transcript.jsonl")
	kept, err := os.ReadFile(helper)
	must(t, err)
	must(t, os.Remove(helper))
	must(t, os.Mkdir(helper, 0o700)) // a read error even as root
	must(t, os.Chtimes(work, old.Add(2*time.Hour), old.Add(2*time.Hour)))
	if reconcileAll(false, "antigravity") {
		t.Error("an unreadable subagent was taken for none")
	}
	e, err = ReadEntry(indexPath("antigravity", "", agyID))
	must(t, err)
	check(t, "prs kept", fmt.Sprint(e.PRs), want)
	must(t, os.Remove(helper))
	must(t, os.WriteFile(helper, kept, 0o600))
	check(t, "prs", fmt.Sprint(reconcile()), want)
	// An account with no conversations is skipped, whatever its notes; one whose folder
	// can't be listed may hold a newer copy, so the entries stand.
	bad := filepath.Join(os.Getenv("HOME"), ".gemini-bad/antigravity-cli")
	must(t, os.MkdirAll(filepath.Join(bad, "cache"), 0o700))
	must(t, os.WriteFile(filepath.Join(bad, "cache/conversation_metadata.json"), []byte("{"), 0o600))
	must(t, os.Mkdir(filepath.Join(bad, "brain"), 0o700))
	check(t, "prs", fmt.Sprint(reconcile()), want)
	must(t, os.Remove(filepath.Join(bad, "brain")))
	must(t, os.WriteFile(filepath.Join(bad, "cache/conversation_metadata.json"), []byte("{}"), 0o600))
	must(t, os.WriteFile(filepath.Join(bad, "brain"), nil, 0o600))
	must(t, os.Chtimes(main, old.Add(3*time.Hour), old.Add(3*time.Hour)))
	if reconcileAll(false, "antigravity") {
		t.Error("an account that can't be listed was taken for an empty one")
	}
	e, err = ReadEntry(indexPath("antigravity", "", agyID))
	must(t, err)
	check(t, "copy kept", e.Source, work)
}

func TestRunningAntigravity(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	lock := writeAgy(t, "presence/"+agyID+".lock", "")
	writeAgy(t, "presence/left-behind.lock", "")
	agy := filepath.Join(t.TempDir(), "agy")
	must(t, os.Symlink("/bin/sh", agy))
	// start runs agy with args, holding file open, until the returned stop.
	start := func(file string, args ...string) (int, func()) {
		t.Helper()
		cmd := exec.Command(agy, append([]string{"-c", `exec 3<"$0"; echo open; read -r _`, file}, args...)...)
		stdin, err := cmd.StdinPipe()
		must(t, err)
		stdout, err := cmd.StdoutPipe()
		must(t, err)
		must(t, cmd.Start())
		stop := sync.OnceFunc(func() { stdin.Close(); cmd.Wait() })
		t.Cleanup(stop)
		if _, err := stdout.Read(make([]byte, 5)); err != nil {
			t.Fatal(err)
		}
		return cmd.Process.Pid, stop
	}
	running := func(id string, pid int) {
		t.Helper()
		got, err := RunningAntigravity()
		must(t, err)
		if r, ok := got[id]; !ok || r.PID != pid || len(got) != 1 {
			t.Errorf("running = %+v, want only %s in pid %d", got, id, pid)
		}
	}
	// Only the lock says: one started on a conversation, then moved with /resume to one
	// held elsewhere, holds none, and its command line is stale.
	_, stopNamed := start(os.DevNull, "--conversation", agyID)
	holder, stopHolder := start(lock)
	running(agyID, holder)
	stopHolder()
	if got, err := RunningAntigravity(); err != nil || len(got) != 0 {
		t.Errorf("running = %+v, %v; want none: a lockless agy shows no conversation", got, err)
	}
	stopNamed()
	// One that moved on holds another's, whatever it was started with.
	third, stopThird := start(writeAgy(t, "presence/other.lock", ""), "--resume="+agyID)
	running("other", third)
	stopThird()
	// Another account's lock counts too: its holder runs it, not one naming it.
	work := filepath.Join(os.Getenv("HOME"), ".gemini-work", "antigravity-cli", "presence", "work.lock")
	must(t, os.MkdirAll(filepath.Dir(work), 0o700))
	must(t, os.WriteFile(work, nil, 0o600))
	start(os.DevNull, "--conversation", "work")
	held, _ := start(work)
	running("work", held)
}
