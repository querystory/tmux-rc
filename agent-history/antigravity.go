package main

import (
	"cmp"
	"encoding/json"
	"errors"
	"io"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"unicode"
)

// What Antigravity CLI keeps about a conversation outside its transcript, which names
// neither its directory nor its title.
type antigravityNote struct {
	cwd, title string
	internal   bool // a subagent's
}

// antigravityNotes are those of the last listing, by app folder and conversation ID.
var antigravityNotes map[string]map[string]antigravityNote

// ReadAntigravity parses a conversation's transcript, then those of the subagents it set
// going, for the PRs they opened. What the person typed is wrapped in a USER_REQUEST
// tag, followed by context the CLI adds for the model.
func ReadAntigravity(files []string) (Session, error) {
	path := files[0]
	s := Session{Harness: "antigravity", Source: path}
	s.ID, _ = antigravityIdentity(path)
	for i, f := range files {
		// A step's commands run at once and their results come back in any order, naming
		// none, so Codex's rule is applied to the step: its creates against the URLs its
		// commands printed. Its URLs are nobody's if anything else could have printed one:
		// gh run for more than its creates (a lookup), a fallback (||) on a create, or a
		// command cut off, as what was cut may be anything. Text a command passes (a
		// quoted string, a heredoc) is no command.
		var made int
		var urls []string
		unsure := false
		step := func() {
			if !unsure && len(urls) <= made {
				for _, url := range urls {
					s.opened(url)
				}
			}
			made, urls, unsure = 0, nil, false
		}
		err := scanLines(f, func(line []byte) error {
			var r struct {
				Type, Source, Content string
				At                    string                                        `json:"created_at"`
				Calls                 []struct{ Args struct{ CommandLine string } } `json:"tool_calls"`
			}
			if json.Unmarshal(line, &r) != nil {
				return nil // a line cut short by a crash
			}
			switch {
			case r.Type == "PLANNER_RESPONSE":
				step()
				for _, c := range r.Calls {
					var cmd string
					if c.Args.CommandLine == "" { // not a command
						continue
					}
					whole := json.Unmarshal([]byte(c.Args.CommandLine), &cmd) == nil
					text, closed := agyUnheredoc(cmd)
					bare := quoted.ReplaceAllString(text, "")
					n := len(prCreate.FindAllString(bare, -1))
					made += n
					unsure = unsure || !whole || !closed || agyGhs(cmd) > n || n > 0 && strings.Contains(bare, "||")
				}
			case r.Type == "GENERIC" && made > 0 && strings.Contains(r.Content, "\nCommand exited with code 0.\n"):
				for _, url := range prURL.FindAllString(r.Content, -1) {
					if url = strings.TrimSpace(url); !slices.Contains(urls, url) {
						urls = append(urls, url)
					}
				}
			}
			if i > 0 { // a subagent's
				return nil
			}
			s.seen(r.At, "", "")
			if r.Type == "USER_INPUT" && r.Source == "USER_EXPLICIT" {
				text := r.Content
				if end := strings.LastIndex(text, "</USER_REQUEST>"); end >= 0 { // the last: a prompt may quote it
					text = strings.TrimPrefix(text[:end], "<USER_REQUEST>")
				}
				if text = strings.TrimSpace(text); text != "" {
					s.Messages = append(s.Messages, Message{r.At, "user", text})
				}
			}
			return nil
		})
		step()
		if err != nil && (i > 0 || !errors.Is(err, os.ErrNotExist)) { // deleted, its folder left; a subagent read when listed
			return Session{}, err
		}
	}
	if len(s.Messages) == 0 { // or a subagent the CLI has not listed as one yet
		return Session{}, errNotIndexed
	}
	note := antigravityNotes[antigravityRoot(path)][s.ID]
	s.Cwd, s.Title = note.cwd, note.title
	// Even with no directory known: agy opens a conversation from any.
	s.ResumeArgv = antigravityResume(s.ID)
	s.Subagents = antigravitySubagents(files)
	return s, nil
}

// agyGhs counts the word gh anywhere in a command, quotes and heredocs included: wherever
// it stands, something may run it.
func agyGhs(cmd string) (n int) {
	words := strings.FieldsFunc(cmd, func(r rune) bool {
		return !unicode.IsLetter(r) && !unicode.IsDigit(r) && !strings.ContainsRune("_.-", r)
	})
	for _, w := range words {
		if w == "gh" {
			n++
		}
	}
	return n
}

// agyHeredoc opens a heredoc, whose body runs to a line holding only its delimiter.
var agyHeredoc = regexp.MustCompile(`(?:^|[^<])<<-?\s*['"]?([^\s'"<>;&|()]+)['"]?`) // not <<<, a here-string

// agyUnheredoc is a command line without its heredoc bodies, dropped before quotes as
// an apostrophe in one would open a quote. A heredoc never closed was likely no heredoc
// (a << inside quotes), so what follows it is unknown.
func agyUnheredoc(cmd string) (commands string, closed bool) {
	var b strings.Builder
	for m := agyHeredoc.FindStringSubmatchIndex(cmd); m != nil; m = agyHeredoc.FindStringSubmatchIndex(cmd) {
		delim := cmd[m[2]:m[3]]
		opening, body, _ := strings.Cut(cmd[m[1]:], "\n")
		b.WriteString(cmd[:m[1]] + opening + "\n")
		cmd, closed = "", false
		for body != "" {
			var line string
			if line, body, _ = strings.Cut(body, "\n"); strings.TrimLeft(line, "\t") == delim {
				cmd, closed = body, true
				break
			}
		}
		if !closed {
			return b.String(), false
		}
	}
	b.WriteString(cmd)
	return b.String(), true
}

// agySender names who sent a message the CLI hands a conversation.
var agySender = regexp.MustCompile(`^\[Message\] timestamp=\S+ sender=([\w-]+)`)

// antigravityParent is the conversation that set a subagent going: the first of
// `conversations` to message it, before it acts. Its first message may be the system's.
func antigravityParent(transcript string, conversations map[string]bool) (parent string, err error) {
	err = scanLines(transcript, func(line []byte) error {
		var r struct{ Type, Content string }
		if json.Unmarshal(line, &r) != nil || r.Type == "PLANNER_RESPONSE" {
			return io.EOF
		}
		_, body, _ := strings.Cut(r.Content, "<SYSTEM_MESSAGE>\n")
		if m := agySender.FindStringSubmatch(body); m != nil {
			if conversations[m[1]] {
				parent = m[1]
				return io.EOF
			}
		}
		return nil
	})
	if errors.Is(err, io.EOF) || errors.Is(err, os.ErrNotExist) {
		err = nil
	}
	return parent, err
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

// antigravitySessions lists every account's conversations, each with the transcripts of
// the subagents it set going after its own, so a PR a subagent opens lands on the
// conversation a person typed in, and its entry is rebuilt when one changes. Subagents
// are matched across accounts: moving a conversation (openbus/accounts.py) copies its
// folder, not theirs. Which conversation started one is otherwise only in the CLI's
// SQLite files. So anything unread may change any entry, and leaves them all as they are.
func antigravitySessions() ([][]string, error) {
	antigravityNotes = map[string]map[string]antigravityNote{}
	var copies []agyCopy
	for _, dir := range antigravityDirs() {
		found, err := antigravityConversations(dir)
		if err != nil {
			return nil, err
		}
		copies = append(copies, found...)
	}
	known, parents := map[string]bool{}, map[string]string{}
	for _, c := range copies {
		known[c.id] = true
	}
	for _, c := range copies {
		if c.internal {
			parent, err := antigravityParent(c.transcript, known)
			if err != nil {
				return nil, err
			}
			parents[c.id] = cmp.Or(parents[c.id], parent)
		}
	}
	isSub := func(id string) bool { _, ok := parents[id]; return ok }
	subagents := map[string][]string{}
	for _, c := range copies {
		if !c.internal {
			continue
		}
		root := c.id
		for hops := 0; isSub(root) && hops <= len(parents); hops++ { // a subagent's subagent
			root = parents[root]
		}
		if root != "" && !isSub(root) {
			subagents[root] = append(subagents[root], c.transcript)
		}
	}
	var out [][]string
	for _, c := range copies {
		if !c.internal {
			out = append(out, append([]string{c.transcript}, subagents[c.id]...))
		}
	}
	return out, nil
}

// An agyCopy is one account's copy of a conversation.
type agyCopy struct {
	id, transcript string
	internal       bool // a subagent's
}

// antigravityConversations lists an account's conversations.
func antigravityConversations(dir string) ([]agyCopy, error) {
	// Not find: beside its transcript, a conversation's folder holds whatever the agent
	// made there, whole dependency trees included.
	brain := filepath.Join(dir, "brain")
	conversations, err := os.ReadDir(brain)
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return nil, err
	}
	conversations = slices.DeleteFunc(conversations, func(c os.DirEntry) bool { return !c.IsDir() })
	if len(conversations) == 0 { // so nothing its notes say matters
		return nil, nil
	}
	notes, err := readAntigravityNotes(dir)
	if err != nil {
		return nil, err
	}
	antigravityNotes[dir] = notes
	var out []agyCopy
	for _, c := range conversations {
		out = append(out, agyCopy{c.Name(), filepath.Join(brain, c.Name(), ".system_generated", "logs", "transcript.jsonl"), notes[c.Name()].internal})
	}
	return out, nil
}

// antigravityStale says a conversation's entry is not of this transcript, or does not
// hold the directory, title and subagents the notes now give: a subagent listed late
// changes no file's time. No date tells either: files moved may
// keep theirs, and the notes don't say when they learned them.
func antigravityStale(files []string) bool {
	id, _ := antigravityIdentity(files[0])
	note := antigravityNotes[antigravityRoot(files[0])][id]
	e, err := ReadEntry(indexPath("antigravity", "", id))
	return err != nil || e.Source != files[0] || e.Cwd != note.cwd || e.Title != note.title ||
		!slices.Equal(e.Subagents, antigravitySubagents(files))
}

// antigravitySubagents are the IDs of the subagents whose transcripts follow a conversation's.
func antigravitySubagents(files []string) (ids []string) {
	for _, f := range files[1:] {
		id, _ := antigravityIdentity(f)
		ids = append(ids, id)
	}
	return ids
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
