package main

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// Rows as opencodeQuery returns them: a session with two typed messages, one with
// none yet, and a subagent whose first message is its task.
const opencodeFixture = `[
{"id":"ses_main","parent":null,"cwd":"/src/my repo","title":"Garden planner","started":1790000000000,"updated":1790000090000,"said_at":1790000001000,"text":"plan the tomato beds","db":"/data/opencode.db"},
{"id":"ses_main","parent":null,"cwd":"/src/my repo","title":"Garden planner","started":1790000000000,"updated":1790000090000,"said_at":1790000060000,"text":" water them too ","db":"/data/opencode.db"},
{"id":"ses_new","parent":null,"cwd":"/src","title":"New session","started":1790000100000,"updated":1790000100000,"said_at":null,"text":null,"db":"/data/opencode.db"},
{"id":"ses_sub","parent":"ses_main","cwd":"/src/my repo","title":"Count beds (@general subagent)","started":1790000002000,"updated":1790000030000,"said_at":1790000002000,"text":"count the beds","db":"/data/opencode.db"}]`

func TestReadOpencode(t *testing.T) {
	t.Setenv("OPENCODE_ROWS", opencodeFixture)
	refs, err := opencodeSessions()
	must(t, err)
	if fmt.Sprint(refs) != "[[/data/opencode.db#ses_main] [/data/opencode.db#ses_new] [/data/opencode.db#ses_sub]]" {
		t.Fatalf("refs = %v", refs)
	}
	s, err := ReadOpencode(refs[0])
	must(t, err)
	want := []Message{{"2026-09-21T14:13:21.000Z", "user", "plan the tomato beds"}, {"2026-09-21T14:14:20.000Z", "user", "water them too"}}
	if fmt.Sprint(s.Messages) != fmt.Sprint(want) {
		t.Errorf("messages = %+v, want %+v", s.Messages, want)
	}
	check(t, "last_active", s.LastActive, "2026-09-21T14:14:50.000Z")
	check(t, "resume", ResumeLine(s.Cwd, s.ResumeArgv), "cd '/src/my repo' && 'opencode' '--session' 'ses_main'")
	s, err = ReadOpencode(refs[2])
	must(t, err)
	if s.Parent != "ses_main" || s.ResumeArgv != nil || fmt.Sprint(s.Messages) != "[{2026-09-21T14:13:22.000Z prompt count the beds}]" {
		t.Errorf("subagent = %+v", s)
	}
}

// An entry is fresh while its row's time_updated is unchanged; no file says otherwise.
func TestReconcileIndexesOpencode(t *testing.T) {
	t.Setenv("AGENT_HISTORY_DIR", t.TempDir())
	db := filepath.Join(t.TempDir(), "opencode.db") // the source, which must exist
	must(t, os.WriteFile(db, nil, 0o600))
	fixture := strings.ReplaceAll(opencodeFixture, "/data/opencode.db", db)
	t.Setenv("OPENCODE_ROWS", fixture)
	must(t, os.MkdirAll(filepath.Dir(stateFile()), 0o700))
	must(t, os.WriteFile(stateFile(), []byte(Format), 0o600))
	must(t, os.Chtimes(stateFile(), time.Unix(1e9, 0), time.Unix(1e9, 0)))
	Reconcile("opencode")
	e, err := ReadEntry(indexPath("opencode", "", "ses_main"))
	must(t, err)
	check(t, "source", e.Source, db)
	_, err = ReadEntry(indexPath("opencode", "ses_main", "ses_sub"))
	must(t, err)
	if !reconcileDue() {
		t.Error("a one-harness reconcile was recorded as a full one")
	}

	t.Setenv("OPENCODE_ROWS", strings.ReplaceAll(fixture, "tomato", "pepper"))
	Reconcile("opencode")
	e, _ = ReadEntry(indexPath("opencode", "", "ses_main"))
	if strings.Contains(e.body, "pepper") {
		t.Error("rebuilt an entry whose row hadn't changed")
	}
	t.Setenv("OPENCODE_ROWS", strings.ReplaceAll(fixture, `"updated":1790000090000`, `"updated":1790000099000`))
	Reconcile("opencode")
	e, _ = ReadEntry(indexPath("opencode", "", "ses_main"))
	check(t, "last_active after a change", e.LastActive, "2026-09-21T14:14:59.000Z")
}

func TestOpencodeIdentityPathWithHash(t *testing.T) {
	if id, _ := opencodeIdentity("/data/archive#1/opencode.db#ses_main"); id != "ses_main" {
		t.Fatalf("id = %q, want ses_main", id)
	}
}

// The database survives a session deletion; only a successful listing proves it gone.
func TestOpencodeDeletedSession(t *testing.T) {
	t.Setenv("AGENT_HISTORY_DIR", t.TempDir())
	db := filepath.Join(t.TempDir(), "opencode.db")
	must(t, os.WriteFile(db, nil, 0o600))
	fixture := strings.ReplaceAll(opencodeFixture, "/data/opencode.db", db)
	t.Setenv("OPENCODE_ROWS", fixture)
	Reconcile("opencode")
	path := indexPath("opencode", "", "ses_main")
	var rows []map[string]any
	must(t, json.Unmarshal([]byte(fixture), &rows))
	remaining, err := json.Marshal(rows[2:]) // remove only ses_main's rows
	must(t, err)
	t.Setenv("OPENCODE_ROWS", string(remaining))
	Reconcile("opencode")
	e, err := ReadEntry(path)
	must(t, err)
	if !e.SourceMissing || !strings.Contains(e.body, "tomato") || e.ResumeArgv != nil {
		t.Fatalf("deleted session lost its history or still appears resumable: %+v", e)
	}
	other, err := ReadEntry(indexPath("opencode", "", "ses_new"))
	must(t, err)
	if other.SourceMissing {
		t.Fatal("marked an existing row missing")
	}
	// Another database's listing (XDG_DATA_HOME moved), even an empty one, lists none
	// of this one's sessions and proves none deleted.
	for _, elsewhere := range []string{strings.ReplaceAll(strings.ReplaceAll(fixture, db, db+".other"), "ses_", "oth_"),
		`[{"id":null,"parent":null,"cwd":null,"title":null,"started":null,"updated":null,"said_at":null,"text":null,"db":"` + db + `.other"}]`} {
		t.Setenv("OPENCODE_ROWS", elsewhere)
		Reconcile("opencode")
		if other, err = ReadEntry(indexPath("opencode", "", "ses_new")); err != nil || other.SourceMissing {
			t.Fatalf("another database's listing marked a session missing: %v", err)
		}
	}
	// The same database, emptied, does.
	t.Setenv("OPENCODE_ROWS", `[{"id":null,"parent":null,"cwd":null,"title":null,"started":null,"updated":null,"said_at":null,"text":null,"db":"`+db+`"}]`)
	Reconcile("opencode")
	if other, err = ReadEntry(indexPath("opencode", "", "ses_new")); err != nil || !other.SourceMissing {
		t.Fatalf("an emptied database left its session unmarked: %v", err)
	}
	t.Setenv("OPENCODE_ROWS", fixture) // same row timestamps must still clear the flag
	Reconcile("opencode")
	e, err = ReadEntry(path)
	must(t, err)
	if e.SourceMissing || e.ResumeArgv == nil {
		t.Fatal("restored row still marked missing")
	}
	for _, unavailable := range []string{"malformed", "uninstalled", "unselected"} {
		t.Run(unavailable, func(t *testing.T) {
			t.Setenv("OPENCODE_ROWS", "not json")
			only := "opencode"
			if unavailable == "uninstalled" {
				t.Setenv("PATH", t.TempDir())
			}
			if unavailable == "unselected" {
				only = "freehand"
			}
			Reconcile(only)
			e, err := ReadEntry(path)
			must(t, err)
			if e.SourceMissing {
				t.Fatal("an unavailable listing was treated as a deletion")
			}
		})
	}
}
