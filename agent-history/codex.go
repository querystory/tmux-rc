package main

import (
	"bytes"
	"cmp"
	"encoding/json"
	"errors"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
)

// codexRecord holds the few fields we use from a Codex rollout line.
type codexRecord struct {
	Timestamp string `json:"timestamp"`
	Type      string `json:"type"`
	Payload   struct {
		Type   string          `json:"type"`
		Parent string          `json:"parent_thread_id"`
		Cwd    string          `json:"cwd"`
		Source json.RawMessage `json:"source"` // "cli", "vscode", "exec"; for subagents, see codexSubagent
		Git    struct {
			Branch string `json:"branch"`
		} `json:"git"`
		Message json.RawMessage `json:"message"` // user_message, in older rollouts
		Item    struct {
			Type     string          `json:"type"`
			Content  json.RawMessage `json:"content"`
			Command  []string        `json:"command"` // CommandExecution's argv and what it printed
			ExitCode int             `json:"exit_code"`
			Output   string          `json:"aggregated_output"`
		} `json:"item"`
	} `json:"payload"`
}

// Rollouts are mostly model and tool traffic. Only lines carrying one of these are
// decoded; quotes inside a JSON string are escaped, so message text can't match.
var codexKept = [][]byte{[]byte(`"type":"session_meta"`), []byte(`"type":"user_message"`), []byte(`"type":"UserMessage"`)}

// creates is a command line that could open a PR: its commands can be huge, so the rest
// are skipped undecoded too. However it is quoted or split, it holds the word.
func creates(line []byte) bool {
	return bytes.Contains(line, []byte(`"type":"CommandExecution"`)) && bytes.Contains(line, []byte("create"))
}

// Codex writes no record of the PRs it opens, as Claude's pr-link is, so one is read off
// the command that opened it (its argv joined, with any flags such as -R): it prints the new PR's URL on a line of its own.
// Quoted text is dropped first and gh must then start a command (the argv, a shell's -c
// script, or after ; & | or a newline), so a create inside a commit message is not one.
// Any other command's URLs are PRs it looked at, not its work, and output with more URLs
// than creates can't say which is which, so it links none; nor does a create with a fallback
// (||), whose URL may be the fallback's.
var (
	prCreate = regexp.MustCompile(`(?:^|[;&|(\n]|\s-l?c)\s*gh(?:\s+-\S+(?:\s+[^\s-]\S*)?)*\s+pr(?:\s+-\S+(?:\s+[^\s-]\S*)?)*\s+create\b`)
	quoted   = regexp.MustCompile(`\\.|'[^']*'|"(?:\\.|[^"\\])*"`) // an escape first: \' opens no quote
	prURL    = regexp.MustCompile(`(?m)^https://github\.com/[\w.-]+/[\w.-]+/pull/\d+\s*$`)
)

// errNotIndexed marks a transcript that is deliberately left out of the index.
var errNotIndexed = errors.New("not indexed")

// codexSubagent is a subagent thread's source: work delegated with a task
// (thread_spawn), or an approval review ("other": "guardian").
type codexSubagent struct {
	Subagent struct {
		Other       string `json:"other"`
		ThreadSpawn struct {
			AgentPath string `json:"agent_path"` // e.g. "/root/menu_grounding"
		} `json:"thread_spawn"`
	} `json:"subagent"`
}

// ReadCodex parses one Codex thread from its rollout files, oldest first: a resumed
// thread continues in a new file under the same ID. Delegated subagents are indexed
// under their parent, named by their task's path (the task itself is encrypted);
// approval reviews are left out, as their task is a copy of the parent's transcript.
func ReadCodex(files []string) (Session, error) {
	// The source is the latest file, the one retention deletes last.
	s := Session{Harness: "codex", Source: files[len(files)-1]}
	s.ID = codexThreadID(files[0])
	lastActive, kind := "", "user"
	for _, f := range files {
		err := scanLines(f, func(line []byte) error {
			// Every line starts with its timestamp; reading it there spares decoding the
			// rest, and a line cut short by a crash still dates the activity.
			if rest, ok := bytes.CutPrefix(line, []byte(`{"timestamp":"`)); ok {
				if ts, _, ok := bytes.Cut(rest, []byte(`"`)); ok {
					lastActive = string(ts)
				}
			}
			var rec codexRecord
			if !creates(line) && !slices.ContainsFunc(codexKept, func(k []byte) bool { return bytes.Contains(line, k) }) ||
				json.Unmarshal(line, &rec) != nil {
				return nil
			}
			p := rec.Payload
			switch {
			case rec.Type == "session_meta":
				var sub codexSubagent
				if json.Unmarshal(p.Source, &sub) == nil && sub.Subagent.Other == "guardian" {
					return errNotIndexed
				}
				if path := sub.Subagent.ThreadSpawn.AgentPath; path != "" {
					s.Title = filepath.Base(path)
				}
				s.Parent = p.Parent
				s.seen(rec.Timestamp, p.Cwd, p.Git.Branch)
				json.Unmarshal(p.Source, &s.Entrypoint)
				kind = "user"
				if s.Entrypoint == "exec" { // a headless run (codex exec, resumed or not) sends the prompts
					kind = "exec"
				}
			case p.Type == "user_message":
				s.said(rec.Timestamp, kind, p.Message)
			case p.Item.Type == "UserMessage":
				s.said(rec.Timestamp, kind, p.Item.Content)
			case p.Item.Type == "CommandExecution" && p.Item.ExitCode == 0:
				made := prCreate.FindAllString(quoted.ReplaceAllString(strings.Join(p.Item.Command, " "), ""), -1)
				var urls []string
				for _, url := range prURL.FindAllString(p.Item.Output, -1) {
					if url = strings.TrimSpace(url); !slices.Contains(urls, url) {
						urls = append(urls, url)
					}
				}
				if len(urls) <= len(made) && !strings.Contains(strings.Join(p.Item.Command, " "), "||") {
					for _, url := range urls {
						s.opened(url)
					}
				}
			}
			return nil
		})
		if err != nil {
			return Session{}, err
		}
	}
	s.seen(lastActive, "", "")
	name, err := codexThreadName(s.ID)
	if err != nil {
		return Session{}, err
	}
	s.Title = cmp.Or(name.Name, s.Title)
	if s.Parent == "" && s.Cwd != "" {
		s.ResumeArgv = []string{"codex", "resume", s.ID}
	}
	return s, nil
}

// codexThreadID is the thread ID in a rollout's file name,
// rollout-<YYYY-MM-DDThh-mm-ss>-<id>[_<segment>].jsonl, so it needs no parsing.
func codexThreadID(path string) string {
	name := strings.TrimSuffix(filepath.Base(path), ".jsonl")
	id, _, _ := strings.Cut(name[min(len(name), len("rollout-2006-01-02T15-04-05-")):], "_")
	return id
}

// codexParentCache memoizes each rollout file's parent_thread_id from line 1
// (session_meta, immutable once created) across codexSessions, latestCopies,
// IndexCodex, and indexFile.
var codexParentCache = map[string]string{}

// codexIdentity adds a subagent's parent, from the rollout's first line.
func codexIdentity(path string) (id, parent string) {
	id = codexThreadID(path)
	if p, ok := codexParentCache[path]; ok {
		return id, p
	}
	var parsed bool
	scanLines(path, func(line []byte) error {
		var rec struct {
			Payload struct {
				Parent string `json:"parent_thread_id"`
			} `json:"payload"`
		}
		if json.Unmarshal(line, &rec) == nil {
			parent = rec.Payload.Parent
			parsed = true
		}
		return io.EOF // just the first line
	})
	if parsed {
		codexParentCache[path] = parent
	}
	return id, parent
}

type codexName struct {
	Name    string    `json:"thread_name"`
	Renamed time.Time `json:"updated_at"`
}

// nameLog caches Codex's thread-name log, parsed once per version of the file.
type nameLog struct {
	mtime time.Time
	names map[string]codexName
}

var nameLogs = map[string]nameLog{} // by path: each account keeps its own

// codexThreadName is the thread's name and when it was last set. Codex keeps names
// outside the rollout, in an append-only log where the last entry for an ID wins, so
// the rename time also dates the entry: renaming an idle thread rebuilds only it. Each
// account has its own log; a thread copied to another (Move) takes its latest name.
func codexThreadName(id string) (codexName, error) {
	var latest codexName
	for _, dir := range codexDirs() {
		path := filepath.Join(dir, "session_index.jsonl")
		info, err := os.Stat(path)
		if errors.Is(err, fs.ErrNotExist) {
			continue // no thread has been named yet
		}
		if err != nil {
			return codexName{}, err
		}
		cached, ok := nameLogs[path]
		if !ok || !info.ModTime().Equal(cached.mtime) {
			names := map[string]codexName{}
			err := scanLines(path, func(line []byte) error {
				var e struct {
					ID string `json:"id"`
					codexName
				}
				if json.Unmarshal(line, &e) == nil {
					names[e.ID] = e.codexName
				}
				return nil
			})
			if err != nil {
				return codexName{}, err // cache only a complete read
			}
			cached = nameLog{info.ModTime(), names}
			nameLogs[path] = cached
		}
		if n, ok := cached.names[id]; ok && !n.Renamed.Before(latest.Renamed) {
			latest = n
		}
	}
	return latest, nil
}

func codexRenamed(id string) (time.Time, error) {
	n, err := codexThreadName(id)
	return n.Renamed, err
}

// codexSessions groups the rollout files by thread, oldest first. find lists
// directories in name order and rollouts are named by start time, so a thread's
// continuations always follow its first file. A subagent of a deleted thread is left out:
// tmux-rc's Expunge removes the thread and every entry under it, but not its subagents'
// rollouts, and indexing those again would undo it. Codex's own retention keeps the
// thread's entry, so its subagents stay.
// Every account is listed, a thread copied to two (Move) once in each: latestCopies
// indexes the newer.
func codexSessions() ([][]string, error) {
	var out [][]string
	var errs []error
	at := map[string]int{}
	for _, dir := range codexDirs() {
		files, err := find(filepath.Join(dir, "sessions"), ".jsonl", 4)
		errs = append(errs, err)
		for _, f := range files {
			id := filepath.Join(dir, codexThreadID(f))
			if i, ok := at[id]; ok {
				out[i] = append(out[i], f)
				continue
			}
			at[id] = len(out)
			out = append(out, []string{f})
		}
	}
	parents := make(map[string]string, len(out))
	for _, files := range out {
		id, parent := codexIdentity(files[0])
		parents[id] = parent
	}
	var indexed map[string]bool
	return slices.DeleteFunc(out, func(files []string) bool {
		id := codexThreadID(files[0])
		for range out { // at most one step up per thread, however the parents loop
			if parents[id] == "" {
				break
			}
			id = parents[id]
		}
		if _, there := parents[id]; there {
			return false
		}
		if indexed == nil {
			indexed = map[string]bool{}
			entries, _ := find(filepath.Join(Root(), "index", "codex"), ".md", 1, 2)
			for _, p := range entries {
				indexed[strings.TrimSuffix(filepath.Base(p), ".md")] = true
			}
		}
		return !indexed[id]
	}), errors.Join(errs...)
}

// IndexCodex indexes one thread under CODEX_HOME now, and the work it delegated.
func IndexCodex(id string) error {
	sessions, err := codexSessions()
	errs := []error{err}
	family := map[string]bool{id: true}
	for grew := true; grew; { // a subagent's own subagents follow it
		grew = false
		for _, files := range sessions {
			if sid, parent := codexIdentity(files[0]); family[parent] && !family[sid] {
				family[sid], grew = true, true
			}
		}
	}
	mine := slices.DeleteFunc(sessions, func(files []string) bool { return !family[codexThreadID(files[0])] })
	copies, err := latestCopies(codex, mine) // a thread in two accounts: the newer copy
	errs = append(errs, err)
	for _, files := range copies {
		errs = append(errs, indexFile(codex, files, recordedFormat() != Format))
	}
	return errors.Join(errs...)
}

// RunningCodex lists live Codex threads by ID. Codex keeps no registry, but a thread
// is live while a codex process holds its rollout open (see openTranscripts). Since
// the shared app-server daemon took the rollouts over from the terminal clients, the
// client holding one is an older Codex; a thread the daemon holds is live, but the
// daemon is in no pane and is nobody's session, so the client's own command line
// names its pane when it can (codexProcess). A fresh thread (`codex` with no ID) stays
// live with no process until the daemon exits.
func RunningCodex() (map[string]Running, error) {
	return runningCodex(nil)
}

func runningCodex(procs *procCache) (map[string]Running, error) {
	out := map[string]Running{}
	for _, dir := range codexDirs() {
		found, err := openTranscripts(procs, "codex", ".jsonl", codexProcess, codexThreadID, filepath.Join(dir, "sessions"))
		if err != nil {
			return nil, err
		}
		for id, r := range found { // a thread in two accounts (Move): a client's copy, the one in a pane first
			if had, ok := out[id]; !ok || had.PID == 0 && r.PID != 0 || had.TmuxPane == "" && r.TmuxPane != "" {
				out[id] = r
			}
		}
	}
	return out, nil
}

// codexProcess reads a codex command line: the app-server daemon holds every client's
// rollout (Codex spawns it with the subcommand first, `codex app-server ...`), the
// codex-linux-sandbox helper runs tool commands and is no session, and a client's
// `codex resume <id>` names the thread it started on: the first thread ID after the
// subcommand, whatever options sit around it, as a pasted ID may be upper case.
func codexProcess(argv []string) (session string, r role) {
	switch {
	case filepath.Base(argv[0]) == "codex-linux-sandbox":
		return "", helper
	case len(argv) > 1 && argv[1] == "app-server":
		return "", holder
	}
	if i := slices.Index(argv, "resume"); i > 0 {
		if j := slices.IndexFunc(argv[i+1:], codexUUID.MatchString); j >= 0 {
			session = strings.ToLower(argv[i+1+j])
		}
	}
	return session, client
}

// codexUUID is the shape of a Codex thread ID; no option value looks like one.
var codexUUID = regexp.MustCompile(`(?i)^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

// pane is the tmux pane a process was started in, or "" if it has no terminal, in
// which case the pane in its environment is just where it was first spawned.
func pane(pid int) string {
	if tty, _ := procStat(pid, 7); tty == "" || tty == "0" {
		return ""
	}
	data, _ := os.ReadFile(filepath.Join("/proc", strconv.Itoa(pid), "environ"))
	for kv := range strings.SplitSeq(string(data), "\x00") {
		if v, ok := strings.CutPrefix(kv, "TMUX_PANE="); ok {
			return v
		}
	}
	return ""
}
