package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"os/exec"
	"strings"
	"time"
)

// opencode keeps every session in one SQLite database. Rather than link a SQLite
// driver into a tool that has no dependencies, sessions are read through opencode's
// own `opencode db` command, all in one query per listing: a process start costs
// more than the rows. A session's "file" is then a name for its row (the database
// path, "#", the ID), which no stat finds, so its freshness is the row's time_updated.
const opencodeQuery = `select s.id, s.parent_id as parent, s.directory as cwd, s.title,
 s.time_created as started, s.time_updated as updated, p.time_created as said_at,
 json_extract(p.data, '$.text') as text, d.file as db
from pragma_database_list d
left join session s on 1
left join message m on m.session_id = s.id and json_extract(m.data, '$.role') = 'user'
left join part p on p.message_id = m.id and json_extract(p.data, '$.type') = 'text'
 and not coalesce(json_extract(p.data, '$.synthetic'), 0) and not coalesce(json_extract(p.data, '$.ignored'), 0)
where d.name = 'main'
order by s.id, p.id`

type opencodeSession struct {
	Session
	updated time.Time
}

// opencodeRows holds the last listing, which read and identity answer from, and
// opencodeDB the database it came from: XDG_DATA_HOME picks one, so a listing says
// nothing about another database's sessions. The query starts from the database so
// that an empty one still names itself, in a single row with no session.
var (
	opencodeRows map[string]opencodeSession
	opencodeDB   string
)

func opencodeSessions() ([][]string, error) {
	opencodeRows, opencodeDB = nil, "" // nil means no successful listing, not an empty database
	// --pure: no user plugins, so a plugin that calls the hook can't run inside this.
	out, err := exec.Command("opencode", "db", "--pure", "--format", "json", opencodeQuery).Output()
	if errors.Is(err, exec.ErrNotFound) {
		return nil, nil // opencode isn't installed, so it has no sessions to index
	}
	if err != nil {
		return nil, fmt.Errorf("opencode db: %w", err)
	}
	var rows []struct {
		ID, Cwd, Title, Text, DB string
		Parent                   *string
		Started, Updated         int64
		SaidAt                   int64 `json:"said_at"`
	}
	if err := json.Unmarshal(out, &rows); err != nil {
		return nil, fmt.Errorf("opencode db: %w", err)
	}
	opencodeRows = map[string]opencodeSession{}
	var refs [][]string
	for _, r := range rows {
		opencodeDB = r.DB
		if r.ID == "" {
			continue // the empty database's one row
		}
		o, ok := opencodeRows[r.ID]
		if !ok {
			o = opencodeSession{Session{Harness: "opencode", ID: r.ID, Source: r.DB, Cwd: r.Cwd, Title: r.Title,
				Started: stamp(r.Started), LastActive: stamp(r.Updated)}, time.UnixMilli(r.Updated)}
			if r.Parent != nil {
				o.Parent = *r.Parent
			} else {
				o.ResumeArgv = []string{"opencode", "--session", r.ID}
			}
			refs = append(refs, []string{r.DB + "#" + r.ID})
		}
		// A subagent's first message is the task its parent gave it, and all it keeps.
		if text := strings.TrimSpace(r.Text); text != "" && (o.Parent == "" || len(o.Messages) == 0) {
			kind := "user"
			if o.Parent != "" {
				kind = "prompt"
			}
			o.Messages = append(o.Messages, Message{stamp(r.SaidAt), kind, text})
		}
		opencodeRows[r.ID] = o
	}
	return refs, nil
}

func opencodeIdentity(ref string) (id, parent string) {
	// The last "#": a database path may contain one, a session ID cannot.
	id = ref[strings.LastIndex(ref, "#")+1:]
	return id, opencodeRows[id].Parent
}

func opencodeChanged(id string) (time.Time, error) { return opencodeRows[id].updated, nil }

func ReadOpencode(refs []string) (Session, error) {
	id, _ := opencodeIdentity(refs[0])
	o, ok := opencodeRows[id]
	if !ok {
		return Session{}, errors.New("not in the last opencode listing")
	}
	return o.Session, nil
}

// stamp formats Unix milliseconds the way the other harnesses write timestamps.
func stamp(ms int64) string { return time.UnixMilli(ms).UTC().Format("2006-01-02T15:04:05.000Z") }
