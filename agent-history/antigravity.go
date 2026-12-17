package main

import (
	"encoding/json"
	"errors"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"
)

// What Antigravity CLI keeps about a conversation outside its transcript, which names
// neither its directory nor its title.
type antigravityNote struct {
	cwd, title string
	modified   time.Time // the latest of the three files' word on it
	internal   bool      // a subagent's
}

// antigravityNotes are those of the last listing, by conversation ID.
var antigravityNotes map[string]antigravityNote

// ReadAntigravity parses a conversation's transcript. What the person typed is wrapped
// in a USER_REQUEST tag, followed by context the CLI adds for the model.
func ReadAntigravity(path string) (Session, error) {
	s := Session{Harness: "antigravity", Source: path}
	s.ID, _ = antigravityIdentity(path)
	err := scanLines(path, func(line []byte) error {
		var r struct {
			Type, Source, Content string
			At                    string `json:"created_at"`
		}
		if json.Unmarshal(line, &r) != nil {
			return nil // a line cut short by a crash
		}
		s.seen(r.At, "", "")
		if r.Type == "USER_INPUT" && r.Source == "USER_EXPLICIT" {
			text := r.Content
			if i := strings.LastIndex(text, "</USER_REQUEST>"); i >= 0 { // the last: a prompt may quote it
				text = strings.TrimPrefix(text[:i], "<USER_REQUEST>")
			}
			if text = strings.TrimSpace(text); text != "" {
				s.Messages = append(s.Messages, Message{r.At, "user", text})
			}
		}
		return nil
	})
	if err != nil && !errors.Is(err, os.ErrNotExist) { // deleted, its folder left
		return Session{}, err
	}
	if len(s.Messages) == 0 { // or a subagent the CLI has not listed as one yet
		return Session{}, errNotIndexed
	}
	note := antigravityNotes[s.ID]
	s.Cwd, s.Title = note.cwd, note.title
	// Even with no directory known: agy opens a conversation from any.
	s.ResumeArgv = []string{"agy", "--conversation", s.ID}
	return s, nil
}

// antigravityIdentity: <dir>/brain/<id>/.system_generated/logs/transcript.jsonl
func antigravityIdentity(path string) (id, parent string) {
	return filepath.Base(filepath.Dir(filepath.Dir(filepath.Dir(path)))), ""
}

func antigravityChanged(id string) (time.Time, error) { return antigravityNotes[id].modified, nil }

// antigravitySessions leaves subagents out: which conversation started one is only in
// the CLI's SQLite files, and they hold nothing a person typed.
func antigravitySessions() ([][]string, error) {
	var err error
	if antigravityNotes, err = readAntigravityNotes(); err != nil {
		return nil, err
	}
	// Not find: beside its transcript, a conversation's folder holds whatever the agent
	// made there, whole dependency trees included.
	brain := filepath.Join(antigravityDir(), "brain")
	conversations, err := os.ReadDir(brain)
	if errors.Is(err, os.ErrNotExist) {
		return nil, nil
	}
	var out [][]string
	for _, c := range conversations {
		if c.IsDir() && !antigravityNotes[c.Name()].internal {
			out = append(out, []string{filepath.Join(brain, c.Name(), ".system_generated", "logs", "transcript.jsonl")})
		}
	}
	return out, err
}

// readAntigravityNotes merges three files, the surest word on the directory last: the
// latest conversation of each directory, the CLI's listing (a conversation's
// workspaces), and the directory each prompt was typed in. A file naming several for one
// conversation, with nothing surer, leaves it unknown.
func readAntigravityNotes() (map[string]antigravityNote, error) {
	var listing struct {
		Conversations map[string]struct {
			Summary struct {
				Title         string
				WorkspaceURIs []string
			}
			Internal bool      `json:"is_internal"`
			Modified time.Time `json:"last_modified_time"`
		}
	}
	var latest map[string]string
	cache := filepath.Join(antigravityDir(), "cache")
	latestFile := filepath.Join(cache, "last_conversations.json")
	written, err := newestMtime([]string{latestFile})
	if err := errors.Join(err, readJSON(latestFile, &latest),
		readJSON(filepath.Join(cache, "conversation_metadata.json"), &listing)); err != nil {
		return nil, err
	}
	notes := map[string]antigravityNote{}
	place := func(id, dir string, at time.Time) {
		note := notes[id]
		note.cwd = dir
		if at.After(note.modified) {
			note.modified = at
		}
		notes[id] = note
	}
	for dir, id := range latest {
		if _, again := notes[id]; again {
			dir = ""
		}
		place(id, dir, written)
	}
	for id, c := range listing.Conversations {
		dir := notes[id].cwd
		if len(c.Summary.WorkspaceURIs) == 1 {
			if u, err := url.Parse(c.Summary.WorkspaceURIs[0]); err == nil && u.Scheme == "file" {
				dir = u.Path
			}
		}
		place(id, dir, c.Modified)
		note := notes[id]
		note.title, note.internal = c.Summary.Title, c.Internal
		notes[id] = note
	}
	err = scanLines(filepath.Join(antigravityDir(), "history.jsonl"), func(line []byte) error {
		var r struct {
			ConversationID, Workspace string
			Timestamp                 int64
		}
		if json.Unmarshal(line, &r) == nil && r.ConversationID != "" && r.Workspace != "" {
			place(r.ConversationID, r.Workspace, time.UnixMilli(r.Timestamp))
		}
		return nil
	})
	if errors.Is(err, os.ErrNotExist) {
		err = nil
	}
	return notes, err
}

// readJSON decodes a file into v, leaving v alone when there is no such file.
func readJSON(path string, v any) error {
	data, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	return json.Unmarshal(data, v)
}

// RunningAntigravity lists open conversations: an agy process holds presence/<id>.lock
// open, locked, for the one it shows, and leaves the file behind when it exits.
func RunningAntigravity() (map[string]Running, error) {
	return openTranscripts("agy", filepath.Join(antigravityDir(), "presence"), ".lock", antigravityProcess, func(path string) string {
		return strings.TrimSuffix(filepath.Base(path), ".lock")
	})
}

// antigravityProcess reads the conversation an agy command line resumes.
func antigravityProcess(argv []string) (session string, r role) {
	for i, arg := range argv {
		name, value, joined := strings.Cut(arg, "=")
		if slices.Contains([]string{"--conversation", "--resume", "-r"}, name) {
			if !joined && i+1 < len(argv) {
				value = argv[i+1]
			}
			return value, opener
		}
	}
	return "", opener
}

func antigravityDir() string {
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".gemini", "antigravity-cli")
}
