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
	internal   bool // a subagent's
}

// antigravityNotes are those of the last listing, by conversation ID, and
// antigravityNoted when the files they came from last changed.
var (
	antigravityNotes map[string]antigravityNote
	antigravityNoted time.Time
)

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

// antigravityChanged dates every conversation by the notes' files, which don't say when
// they learned what: rereading them all is a fraction of a second.
func antigravityChanged(string) (time.Time, error) { return antigravityNoted, nil }

// antigravitySessions leaves subagents out: which conversation started one is only in
// the CLI's SQLite files, and they hold nothing a person typed.
func antigravitySessions() ([][]string, error) {
	cache := filepath.Join(antigravityDir(), "cache")
	files := []string{filepath.Join(cache, "last_conversations.json"), filepath.Join(cache, "conversation_metadata.json"), filepath.Join(antigravityDir(), "history.jsonl")}
	var err error
	if antigravityNoted, err = newestMtime(files); err != nil {
		return nil, err
	}
	if antigravityNotes, err = readAntigravityNotes(files[0], files[1], files[2]); err != nil {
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
func readAntigravityNotes(latestFile, listingFile, historyFile string) (map[string]antigravityNote, error) {
	var listing struct {
		Conversations map[string]struct {
			Summary struct {
				Title         string
				WorkspaceURIs []string
			}
			Internal bool `json:"is_internal"`
		}
	}
	var latest map[string]string
	if err := errors.Join(readJSON(latestFile, &latest), readJSON(listingFile, &listing)); err != nil {
		return nil, err
	}
	notes := map[string]antigravityNote{}
	for dir, id := range latest {
		if _, again := notes[id]; again {
			dir = ""
		}
		notes[id] = antigravityNote{cwd: dir}
	}
	for id, c := range listing.Conversations {
		note := antigravityNote{notes[id].cwd, c.Summary.Title, c.Internal}
		if uris := c.Summary.WorkspaceURIs; len(uris) > 0 {
			note.cwd = ""
			if u, err := url.Parse(uris[0]); len(uris) == 1 && err == nil && u.Scheme == "file" {
				note.cwd = u.Path
			}
		}
		notes[id] = note
	}
	err := scanLines(historyFile, func(line []byte) error {
		var r struct{ ConversationID, Workspace string }
		if json.Unmarshal(line, &r) == nil && r.ConversationID != "" && r.Workspace != "" {
			note := notes[r.ConversationID]
			note.cwd = r.Workspace
			notes[r.ConversationID] = note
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

// antigravityProcess reads the conversation an agy command line resumes. An agy holding
// no lock and naming none is taken for one with no conversation yet, though it may have
// gone, with /resume, to one open elsewhere: the two look alike from outside, and calling
// it unknown would refuse every resume while any idle agy is open.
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
