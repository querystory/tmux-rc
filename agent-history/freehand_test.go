package main

import (
	"fmt"
	"os"
	"path/filepath"
	"testing"
)

// writeFreehand lays out a session as Freehand does and returns its files.
func writeFreehand(t *testing.T, id, session, messages string) []string {
	t.Helper()
	dir := filepath.Join(freehandSessionsDir(), id)
	must(t, os.MkdirAll(filepath.Join(dir, ".state"), 0o700))
	must(t, os.WriteFile(filepath.Join(dir, "session.json"), []byte(session), 0o600))
	must(t, os.WriteFile(filepath.Join(dir, "transcript.json"), []byte(`{"items":[{"role":"assistant"}]}`), 0o600))
	if messages != "" {
		must(t, os.WriteFile(filepath.Join(dir, "messages.json"), []byte(messages), 0o600))
	}
	return []string{filepath.Join(dir, "session.json"), filepath.Join(dir, "messages.json")}
}

func TestReadFreehand(t *testing.T) {
	t.Setenv("FREEHAND_HOME", t.TempDir())
	files := writeFreehand(t, "20261201-090000-abc123",
		`{"id":"20261201-090000-abc123","cwd":"/src/my repo","created":"2026-12-01T09:00:00-0800","interactive":true,"title":"Bird feeder"}`,
		`[{"items":0,"text":"design a bird feeder","time":1796144400.5},{"items":9,"text":"make it squirrel-proof","time":1796144460}]`)
	s, err := ReadFreehand(files)
	must(t, err)
	want := []Message{{"2026-12-01T17:00:00.500Z", "user", "design a bird feeder"}, {"2026-12-01T17:01:00.000Z", "user", "make it squirrel-proof"}}
	if fmt.Sprint(s.Messages) != fmt.Sprint(want) {
		t.Errorf("messages = %+v, want %+v", s.Messages, want)
	}
	check(t, "title", s.Title, "Bird feeder")
	check(t, "started", s.Started, "2026-12-01T17:00:00.000Z")
	check(t, "resume", ResumeLine(s.Cwd, s.ResumeArgv), "cd '/src/my repo' && 'freehand' '--resume' '20261201-090000-abc123'")

	// Before its first message a session has no messages.json; a headless one is marked.
	files = writeFreehand(t, "20261201-100000-def456", `{"cwd":"/src","created":"2026-12-01T10:00:00-0800","interactive":false}`, "")
	s, err = ReadFreehand(files)
	must(t, err)
	check(t, "entrypoint", s.Entrypoint, "headless")

	t.Setenv("AGENT_HISTORY_DIR", t.TempDir())
	if !reconcileAll(false) {
		t.Fatal("reconcile failed")
	}
	entries, err := indexEntries()
	must(t, err)
	if len(entries) != 2 {
		t.Errorf("entries = %v, want both sessions", entries)
	}
}

// A messages.json that doesn't parse fails the read, rather than indexing an empty session.
func TestReadFreehandMalformed(t *testing.T) {
	t.Setenv("FREEHAND_HOME", t.TempDir())
	files := writeFreehand(t, "20261201-110000-ghi789", `{"cwd":"/src","created":"2026-12-01T11:00:00-0800"}`, `[{"text":"half`)
	if _, err := ReadFreehand(files); err == nil {
		t.Error("read a truncated messages.json without error")
	}
}
