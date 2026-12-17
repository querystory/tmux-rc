package main

import (
	"encoding/json"
	"errors"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// What Antigravity CLI keeps about a conversation outside its transcript, which names
// neither its directory nor its title.
type antigravityNote struct {
	cwd, title string
	modified   time.Time
	internal   bool // a subagent's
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
			if _, typed, ok := strings.Cut(text, "<USER_REQUEST>"); ok {
				text, _, _ = strings.Cut(typed, "</USER_REQUEST>")
			}
			if text = strings.TrimSpace(text); text != "" {
				s.Messages = append(s.Messages, Message{r.At, "user", text})
			}
		}
		return nil
	})
	if err != nil {
		return Session{}, err
	}
	if len(s.Messages) == 0 { // a subagent the CLI has not listed as one yet
		return Session{}, errNotIndexed
	}
	note := antigravityNotes[s.ID]
	s.Cwd, s.Title = note.cwd, note.title
	if s.Cwd != "" {
		s.ResumeArgv = []string{"agy", "--conversation", s.ID}
	}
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
// CLI's listing (a conversation's workspaces, so it names one only when there is one),
// the latest conversation of each directory, and the directory each prompt was typed in.
func readAntigravityNotes() (map[string]antigravityNote, error) {
	notes := map[string]antigravityNote{}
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
	if err := errors.Join(readJSON(filepath.Join(cache, "conversation_metadata.json"), &listing),
		readJSON(filepath.Join(cache, "last_conversations.json"), &latest)); err != nil {
		return nil, err
	}
	for id, c := range listing.Conversations {
		note := antigravityNote{title: c.Summary.Title, modified: c.Modified, internal: c.Internal}
		if len(c.Summary.WorkspaceURIs) == 1 {
			if u, err := url.Parse(c.Summary.WorkspaceURIs[0]); err == nil && u.Scheme == "file" {
				note.cwd = u.Path
			}
		}
		notes[id] = note
	}
	ranIn := func(id, dir string) {
		note := notes[id]
		note.cwd = dir
		notes[id] = note
	}
	for dir, id := range latest {
		ranIn(id, dir)
	}
	err := scanLines(filepath.Join(antigravityDir(), "history.jsonl"), func(line []byte) error {
		var r struct{ ConversationID, Workspace string }
		if json.Unmarshal(line, &r) == nil && r.ConversationID != "" && r.Workspace != "" {
			ranIn(r.ConversationID, r.Workspace)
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
	return openTranscripts("agy", filepath.Join(antigravityDir(), "presence"), ".lock", nil, func(path string) string {
		return strings.TrimSuffix(filepath.Base(path), ".lock")
	})
}

func antigravityDir() string {
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".gemini", "antigravity-cli")
}
