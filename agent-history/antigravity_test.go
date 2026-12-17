package main

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"
)

const agyID = "0a1b2c3d-0000-4000-8000-00000000000a"

// writeAgy writes a file under a fresh Antigravity folder's path.
func writeAgy(t *testing.T, name, body string) string {
	t.Helper()
	path := filepath.Join(antigravityDir(), name)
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
	const listed, fresh, unplaced, child, unlisted = agyID, "fresh", "unplaced", "child", "unlisted"
	path := agyTranscript(t, listed, agyTyped("2026-12-01T09:00:00Z", "plan a bird feeder"),
		`{"source":"MODEL","type":"PLANNER_RESPONSE","created_at":"2026-12-01T09:05:00Z","content":"Cedar."}`,
		agyTyped("2026-12-01T09:10:00Z", "squirrel-proof it"),
		`{"source":"MODEL","type":"PLANNER_RESPONSE","created_at":"2026-12-01T09:30:00Z","content":"Done."}`,
		`{"source":"MODEL","type":"PLAN`)
	agyTranscript(t, fresh, agyTyped("2026-12-02T09:00:00Z", "paint the shed"))
	agyTranscript(t, unplaced, agyTyped("2026-12-02T09:00:00Z", "name a cat"))
	task := `{"source":"SYSTEM","type":"SYSTEM_MESSAGE","created_at":"2026-12-01T09:06:00Z","content":"compare hinges"}`
	agyTranscript(t, child, task)
	agyTranscript(t, unlisted, task)
	listing := func(title string, modified time.Time) {
		writeAgy(t, "cache/conversation_metadata.json", fmt.Sprintf(`{"conversations":{
			%q:{"summary":{"Title":%q,"WorkspaceURIs":["file:///src/my%%20garden"]},"is_internal":false,"last_modified_time":%q},
			"unplaced":{"summary":{"WorkspaceURIs":["file:///a","file:///b"]},"is_internal":false,"last_modified_time":"2026-12-02T09:00:00Z"},
			"child":{"is_internal":true,"last_modified_time":"2026-12-01T09:06:00Z"}}}`, listed, title, modified.Format(time.RFC3339Nano)))
	}
	listing("", time.Now().Add(-time.Hour))
	writeAgy(t, "cache/last_conversations.json", `{"/src/elsewhere":"fresh"}`)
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
	want := []Message{{"2026-12-01T09:00:00Z", "user", "plan a bird feeder"}, {"2026-12-01T09:10:00Z", "user", "squirrel-proof it"}}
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
	if e := entry(unplaced); e.Cwd != "" || e.ResumeArgv != nil {
		t.Errorf("one of two workspaces was guessed: %+v", e)
	}
	for _, id := range []string{child, unlisted} {
		if _, err := os.Stat(indexPath("antigravity", "", id)); !os.IsNotExist(err) {
			t.Errorf("subagent %s was indexed as a conversation: %v", id, err)
		}
	}

	// A title given later writes no line of the transcript.
	listing("Bird feeder", time.Now().Add(time.Minute))
	reconcile()
	check(t, "title", entry(listed).Title, "Bird feeder")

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
	cmd := exec.Command(agy, "-c", `exec 3<"$1"; echo open; read -r _`, "sh", lock)
	stdin, err := cmd.StdinPipe()
	must(t, err)
	stdout, err := cmd.StdoutPipe()
	must(t, err)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	must(t, cmd.Start())
	t.Cleanup(func() { stdin.Close(); cmd.Wait() })
	if _, err := stdout.Read(make([]byte, 5)); err != nil {
		t.Fatal(err)
	}
	got, err := RunningAntigravity()
	must(t, err)
	if r, ok := got[agyID]; !ok || r.PID != cmd.Process.Pid || len(got) != 1 {
		t.Errorf("running = %+v, want only %s in pid %d", got, agyID, cmd.Process.Pid)
	}
}
