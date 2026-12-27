package main

import (
	"bytes"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestProcCacheReusesSnapshot(t *testing.T) {
	var cache procCache
	s1 := cache.get()
	s2 := cache.get()
	if s1 != s2 {
		t.Fatalf("expected procCache.get() to return cached snapshot pointer")
	}
	if s1.err != nil {
		t.Fatalf("readProcSnapshot failed: %v", s1.err)
	}
	if len(s1.byComm) == 0 {
		t.Fatalf("expected non-empty /proc comm map")
	}
}

func TestMarkMissingHeaderOnlyEdgeCases(t *testing.T) {
	dir := t.TempDir()
	src := filepath.Join(dir, "transcript.jsonl")
	must(t, os.WriteFile(src, []byte("{}\n"), 0o600))

	// Large body (>512KB) with present source stays untouched.
	largeBody := strings.Repeat("human message line with text\n", 20_000)
	entry := filepath.Join(dir, "present.md")
	content := fmt.Sprintf("---\nharness: \"claude\"\nsession_id: \"s1\"\nsource: %q\n---\n\n%s", src, largeBody)
	must(t, os.WriteFile(entry, []byte(content), 0o600))
	must(t, MarkMissing(entry, false))
	got, err := os.ReadFile(entry)
	must(t, err)
	if string(got) != content {
		t.Fatalf("entry with present source was modified")
	}

	// Missing source rewrites header cleanly and preserves the large body verbatim.
	must(t, os.Remove(src))
	must(t, MarkMissing(entry, false))
	got, err = os.ReadFile(entry)
	must(t, err)
	if !strings.Contains(string(got[:200]), "source_missing: true\n") {
		t.Fatalf("missing source_missing flag in front matter: %q", string(got[:200]))
	}
	if !strings.HasSuffix(string(got), largeBody) {
		t.Fatalf("large body was altered during MarkMissing rewrite")
	}

	// Second call is an idempotent header-only no-op.
	must(t, MarkMissing(entry, false))
	got2, err := os.ReadFile(entry)
	must(t, err)
	if !bytes.Equal(got, got2) {
		t.Fatalf("MarkMissing was not idempotent")
	}

	// Non-front-matter and unclosed front-matter files are ignored cleanly.
	for name, body := range map[string]string{
		"plain.md":    "just text\n",
		"unclosed.md": "---\nsource: \"/nope\"\nno closing fence\n",
	} {
		p := filepath.Join(dir, name)
		must(t, os.WriteFile(p, []byte(body), 0o600))
		must(t, MarkMissing(p, true))
		after, err := os.ReadFile(p)
		must(t, err)
		if string(after) != body {
			t.Errorf("%s was modified", name)
		}
	}

	// Malformed source line returns an error.
	bad := filepath.Join(dir, "bad.md")
	must(t, os.WriteFile(bad, []byte("---\nsource: unquoted\n---\n"), 0o600))
	if err := MarkMissing(bad, false); err == nil {
		t.Errorf("expected error for malformed source line")
	}
}

func TestCodexIdentityMemoized(t *testing.T) {
	dir := t.TempDir()
	childID := "0000aaaa-0000-7000-8000-000000000099"
	parentID := "0000bbbb-0000-7000-8000-000000000088"
	path := filepath.Join(dir, "rollout-2026-09-01T10-00-00-"+childID+".jsonl")
	must(t, os.WriteFile(path, []byte(`{"timestamp":"2026-09-01T10:00:00Z","type":"session_meta","payload":{"id":"`+childID+`","parent_thread_id":"`+parentID+`"}}`+"\n"), 0o600))

	id, parent := codexIdentity(path)
	check(t, "id", id, childID)
	check(t, "parent", parent, parentID)

	// Remove the file; memoized lookup still returns the cached identity without re-opening.
	must(t, os.Remove(path))
	id2, parent2 := codexIdentity(path)
	check(t, "cached id", id2, childID)
	check(t, "cached parent", parent2, parentID)
}

func TestCodexSessionsOrphanBatchLookup(t *testing.T) {
	t.Setenv("AGENT_HISTORY_DIR", t.TempDir())
	t.Setenv("CODEX_HOME", t.TempDir())

	keptParent := "00001111-0000-7000-8000-000000000001"
	expungedParent := "00002222-0000-7000-8000-000000000002"
	keptChild := "00003333-0000-7000-8000-000000000003"
	keptGrandchild := "00004444-0000-7000-8000-000000000004"
	expungedChild := "00005555-0000-7000-8000-000000000005"

	// Put keptParent in index/codex (as Codex retention leaves behind), but not expungedParent.
	must(t, os.MkdirAll(filepath.Join(Root(), "index", "codex"), 0o700))
	must(t, os.WriteFile(indexPath("codex", "", keptParent), []byte("---\n---\n"), 0o600))

	dayDir := filepath.Join(codexSessionsDir(), "2026", "09", "01")
	must(t, os.MkdirAll(dayDir, 0o700))
	writeRollout := func(id, parent string) {
		p := filepath.Join(dayDir, "rollout-2026-09-01T10-00-00-"+id+".jsonl")
		body := fmt.Sprintf(`{"timestamp":"2026-09-01T10:00:00Z","type":"session_meta","payload":{"id":%q,"parent_thread_id":%q}}`+"\n", id, parent)
		must(t, os.WriteFile(p, []byte(body), 0o600))
	}
	writeRollout(keptChild, keptParent)
	writeRollout(keptGrandchild, keptChild)
	writeRollout(expungedChild, expungedParent)

	sessions, err := codexSessions()
	must(t, err)
	got := map[string]bool{}
	for _, files := range sessions {
		got[codexThreadID(files[0])] = true
	}
	if !got[keptChild] || !got[keptGrandchild] || got[expungedChild] || len(got) != 2 {
		t.Fatalf("codexSessions orphan filter got %v, want {%s, %s}", got, keptChild, keptGrandchild)
	}
}

func BenchmarkMarkMissingPresentLargeBody(b *testing.B) {
	dir := b.TempDir()
	src := filepath.Join(dir, "transcript.jsonl")
	if err := os.WriteFile(src, []byte("{}\n"), 0o600); err != nil {
		b.Fatal(err)
	}
	body := strings.Repeat("user prompt message with context text\n", 15_000) // ~570 KB
	entry := filepath.Join(dir, "entry.md")
	content := fmt.Sprintf("---\nharness: \"claude\"\nsession_id: \"bench\"\nsource: %q\n---\n\n%s", src, body)
	if err := os.WriteFile(entry, []byte(content), 0o600); err != nil {
		b.Fatal(err)
	}
	b.ResetTimer()
	for b.Loop() {
		if err := MarkMissing(entry, false); err != nil {
			b.Fatal(err)
		}
	}
}

func BenchmarkLiveSessions(b *testing.B) {
	// Ensure both codex and omp sessions dirs exist so both harnesses consult /proc.
	codexHome := b.TempDir()
	ompHome := b.TempDir()
	if err := os.MkdirAll(filepath.Join(codexHome, "sessions"), 0o700); err != nil {
		b.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(ompHome, "sessions"), 0o700); err != nil {
		b.Fatal(err)
	}
	b.Setenv("CLAUDE_CONFIG_DIR", b.TempDir())
	b.Setenv("CODEX_HOME", codexHome)
	b.Setenv("PI_CODING_AGENT_DIR", ompHome)
	b.ResetTimer()
	for b.Loop() {
		LiveSessions()
	}
}

func BenchmarkCodexSessionsOrphans(b *testing.B) {
	root := b.TempDir()
	codexHome := b.TempDir()
	b.Setenv("AGENT_HISTORY_DIR", root)
	b.Setenv("CODEX_HOME", codexHome)

	idxDir := filepath.Join(root, "index", "codex")
	if err := os.MkdirAll(idxDir, 0o700); err != nil {
		b.Fatal(err)
	}
	// 250 indexed entries in index/codex.
	for i := range 250 {
		id := fmt.Sprintf("00001000-0000-7000-8000-%012d", i)
		if err := os.WriteFile(filepath.Join(idxDir, id+".md"), []byte("---\n---\n"), 0o600); err != nil {
			b.Fatal(err)
		}
	}
	// 150 orphaned subagent rollouts (half retained in index, half expunged).
	dayDir := filepath.Join(codexHome, "sessions", "2026", "09", "01")
	if err := os.MkdirAll(dayDir, 0o700); err != nil {
		b.Fatal(err)
	}
	for i := range 150 {
		cid := fmt.Sprintf("00002000-0000-7000-8000-%012d", i)
		pid := fmt.Sprintf("00001000-0000-7000-8000-%012d", i)
		if i%2 == 1 {
			pid = fmt.Sprintf("00009000-0000-7000-8000-%012d", i)
		}
		p := filepath.Join(dayDir, "rollout-2026-09-01T10-00-00-"+cid+".jsonl")
		body := fmt.Sprintf(`{"timestamp":"2026-09-01T10:00:00Z","type":"session_meta","payload":{"id":%q,"parent_thread_id":%q}}`+"\n", cid, pid)
		if err := os.WriteFile(p, []byte(body), 0o600); err != nil {
			b.Fatal(err)
		}
	}
	b.ResetTimer()
	for b.Loop() {
		clear(codexParentCache)
		sessions, err := codexSessions()
		if err != nil || len(sessions) != 75 {
			b.Fatalf("codexSessions = %d, %v", len(sessions), err)
		}
	}
}

func BenchmarkCodexIdentityRepeat(b *testing.B) {
	dir := b.TempDir()
	var paths []string
	for i := range 100 {
		id := fmt.Sprintf("00003000-0000-7000-8000-%012d", i)
		p := filepath.Join(dir, "rollout-2026-09-01T10-00-00-"+id+".jsonl")
		body := fmt.Sprintf(`{"timestamp":"2026-09-01T10:00:00Z","type":"session_meta","payload":{"id":%q,"parent_thread_id":"00001000-0000-7000-8000-000000000001","cwd":"/src/repo","source":"cli"}}`+"\n", id)
		if err := os.WriteFile(p, []byte(body), 0o600); err != nil {
			b.Fatal(err)
		}
		paths = append(paths, p)
	}
	b.ResetTimer()
	for b.Loop() {
		clear(codexParentCache)
		// Mirror codexSessions + latestCopies + indexFile calling codexIdentity 3x per file.
		for range 3 {
			for _, p := range paths {
				codexIdentity(p)
			}
		}
	}
}
