package main

import (
	"encoding/json"
	"errors"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strings"
)

// What Antigravity CLI keeps about a conversation outside its transcript, which names
// neither its directory nor its title.
type antigravityNote struct {
	cwd, title string
	internal   bool // a subagent's
}

// antigravityNotes are those of the last listing, by app folder and conversation ID.
var antigravityNotes map[string]map[string]antigravityNote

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
	note := antigravityNotes[antigravityRoot(path)][s.ID]
	s.Cwd, s.Title = note.cwd, note.title
	// Even with no directory known: agy opens a conversation from any.
	s.ResumeArgv = antigravityResume(s.ID)
	return s, nil
}

func antigravityResume(id string) []string { return []string{"agy", "--conversation", id} }

// antigravityIdentity: <dir>/brain/<id>/.system_generated/logs/transcript.jsonl
func antigravityIdentity(path string) (id, parent string) {
	return filepath.Base(filepath.Dir(filepath.Dir(filepath.Dir(path)))), ""
}

// antigravityRoot is the app folder (<dir> above) a transcript is in.
func antigravityRoot(path string) string {
	return filepath.Dir(filepath.Dir(filepath.Dir(filepath.Dir(filepath.Dir(path)))))
}

// antigravitySessions lists every account's conversations, as claudeSessions does.
func antigravitySessions() ([][]string, error) {
	antigravityNotes = map[string]map[string]antigravityNote{}
	var out [][]string
	var errs []error
	for _, dir := range antigravityDirs() {
		found, err := antigravityConversations(dir)
		out, errs = append(out, found...), append(errs, err)
	}
	return out, errors.Join(errs...)
}

// antigravityConversations leaves subagents out: which conversation started one is only
// in the CLI's SQLite files, and they hold nothing a person typed.
func antigravityConversations(dir string) ([][]string, error) {
	notes, err := readAntigravityNotes(dir)
	if err != nil {
		return nil, err
	}
	antigravityNotes[dir] = notes
	// Not find: beside its transcript, a conversation's folder holds whatever the agent
	// made there, whole dependency trees included.
	brain := filepath.Join(dir, "brain")
	conversations, err := os.ReadDir(brain)
	if errors.Is(err, os.ErrNotExist) {
		return nil, nil
	}
	var out [][]string
	errs := []error{err}
	for _, c := range conversations {
		if !c.IsDir() {
			continue
		}
		transcript := filepath.Join(brain, c.Name(), ".system_generated", "logs", "transcript.jsonl")
		if notes[c.Name()].internal { // and if indexed from this copy before the listing said so, no longer
			entry := indexPath("antigravity", "", c.Name())
			if e, err := ReadEntry(entry); err == nil && sameFolder(e.Source, transcript) {
				errs = append(errs, os.Remove(entry))
			}
			continue
		}
		out = append(out, []string{transcript})
	}
	return out, errors.Join(errs...)
}

// sameFolder says two transcripts are of one conversation folder, however the home is
// spelled. The folder, unlike the file, outlives a deleted transcript.
func sameFolder(a, b string) bool {
	folder := func(transcript string) string {
		dir := filepath.Dir(filepath.Dir(filepath.Dir(transcript)))
		if resolved, err := filepath.EvalSymlinks(dir); err == nil {
			return resolved
		}
		return dir
	}
	return folder(a) == folder(b)
}

// antigravityStale says a conversation's entry is not of this transcript, or does not
// hold the directory and title the notes now give. No date tells either: files moved may
// keep theirs, and the notes don't say when they learned them.
func antigravityStale(transcript string) bool {
	id, _ := antigravityIdentity(transcript)
	note := antigravityNotes[antigravityRoot(transcript)][id]
	e, err := ReadEntry(indexPath("antigravity", "", id))
	return err != nil || e.Harness != "antigravity" || e.ID != id || e.Source != transcript || e.Cwd != note.cwd || e.Title != note.title || !slices.Equal(e.ResumeArgv, antigravityResume(id))
}

// readAntigravityNotes merges three files, the surest word on the directory last: the
// latest conversation of each directory, the CLI's listing (a conversation's
// workspaces), and the directory its last prompt was typed in. Each that has a word on
// a conversation's directory replaces what the ones before it said. It is unknown when
// none names a usable directory, or when the surest that speaks names several.
func readAntigravityNotes(dir string) (map[string]antigravityNote, error) {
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
	cache := filepath.Join(dir, "cache")
	if err := errors.Join(readJSON(filepath.Join(cache, "last_conversations.json"), &latest),
		readJSON(filepath.Join(cache, "conversation_metadata.json"), &listing)); err != nil {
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
	err := scanLines(filepath.Join(dir, "history.jsonl"), func(line []byte) error {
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
// open, locked, for the one it shows, and leaves the file behind when it exits. One
// holding no lock shows no conversation here, whatever its command line names: after
// /resume that name is stale, and a wrong conversation is worse than none.
func RunningAntigravity() (map[string]Running, error) {
	return runningAntigravity(nil)
}

func runningAntigravity(procs *procCache) (map[string]Running, error) {
	var presence []string
	for _, dir := range antigravityDirs() {
		presence = append(presence, filepath.Join(dir, "presence"))
	}
	return openTranscripts(procs, "agy", ".lock", nil, func(path string) string {
		return strings.TrimSuffix(filepath.Base(path), ".lock")
	}, presence...)
}

// antigravityDirs are the app folders of every account: ~/.gemini's, then each
// ~/.gemini-<name>'s, the folder agy's undocumented --gemini_dir flag gives another
// account (openbus/antigravity.py). Should agy stop honouring the flag, those folders
// just stop changing; what is in them is still indexed.
func antigravityDirs() []string {
	home, _ := os.UserHomeDir()
	more, _ := filepath.Glob(filepath.Join(home, ".gemini-*", "antigravity-cli"))
	return append([]string{filepath.Join(home, ".gemini", "antigravity-cli")}, more...)
}
