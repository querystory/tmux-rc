package main

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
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

	s, err := ReadAntigravity(path)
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

	// One the listing names a subagent only after it was indexed leaves the index, even
	// read through another spelling of the home, and with its transcript gone.
	must(t, os.Remove(filepath.Join(antigravityDirs()[0], "brain", unplaced, ".system_generated/logs/transcript.jsonl")))
	home := os.Getenv("HOME")
	spelled := filepath.Join(t.TempDir(), "home")
	must(t, os.Symlink(home, spelled))
	t.Setenv("HOME", spelled)
	writeAgy(t, "cache/conversation_metadata.json", `{"conversations":{"fresh":{"is_internal":true},"unplaced":{"is_internal":true}}}`)
	reconcile()
	t.Setenv("HOME", home)
	for _, id := range []string{fresh, unplaced} {
		if _, err := os.Stat(indexPath("antigravity", "", id)); !os.IsNotExist(err) {
			t.Errorf("%s, listed as a subagent, stayed indexed: %v", id, err)
		}
	}
	// Not when another home's copy, written later, made the entry.
	t.Setenv("HOME", t.TempDir())
	elsewhere := agyTranscript(t, moved, agyTyped("2026-12-03T09:00:00Z", "name a dog"))
	reconcile()
	t.Setenv("HOME", home)
	writeAgy(t, "cache/conversation_metadata.json", `{"conversations":{"moved":{"is_internal":true}}}`)
	reconcile()
	check(t, "another home's copy", entry(moved).Source, elsewhere)
	listing("Bird feeder")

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

	// An entry that lost a line, its time kept, is rebuilt.
	dst := indexPath("antigravity", "", listed)
	for _, key := range []string{"harness", "session_id", "resume_argv"} {
		info, err := os.Stat(dst)
		must(t, err)
		data, err := os.ReadFile(dst)
		must(t, err)
		lines := strings.Split(string(data), "\n")
		must(t, os.WriteFile(dst, []byte(strings.Join(slices.DeleteFunc(lines, func(l string) bool { return strings.HasPrefix(l, key+":") }), "\n")), 0o644))
		must(t, os.Chtimes(dst, info.ModTime(), info.ModTime()))
		reconcile()
		if e := entry(listed); e.Harness != "antigravity" || e.ID != listed || !slices.Equal(e.ResumeArgv, antigravityResume(listed)) {
			t.Errorf("an entry without %s was kept: %+v", key, e)
		}
	}

	// Another account's conversations are indexed from its own folder and listing, and a
	// conversation copied to it (a move) is indexed once, from the copy written last.
	home = os.Getenv("HOME")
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
