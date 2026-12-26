package main

import (
	"bufio"
	"bytes"
	"cmp"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"syscall"
	"time"
)

// Session is the harness-neutral view of one transcript: identity, where the work
// happened, and what the human said. Agent output stays in the source file.
type Session struct {
	Harness    string
	ID         string
	Parent     string // subagents only: the session that spawned it
	Source     string
	Cwd        string
	Branches   []string
	Entrypoint string // the harness's word for how it was started; see headless
	Title      string
	Started    string
	LastActive string
	PRs        []string
	Subagents  []string // Antigravity only: those whose PRs are counted here, as they have no entry
	ResumeArgv []string // run in Cwd; the structured form tmux-rc builds a pane from
	Messages   []Message
}

type Message struct {
	Time string
	Kind string // how the human sent it (typed, queued, ...), or "prompt" for a subagent's task
	Text string
}

// record holds the few fields we use from a Claude Code JSONL line.
type record struct {
	Type         string `json:"type"`
	Timestamp    string `json:"timestamp"`
	Cwd          string `json:"cwd"`
	GitBranch    string `json:"gitBranch"`
	Entrypoint   string `json:"entrypoint"`
	PromptSource string `json:"promptSource"`
	Origin       struct {
		Kind string `json:"kind"`
	} `json:"origin"`
	Message struct {
		Content json.RawMessage `json:"content"`
	} `json:"message"`
	AITitle     string `json:"aiTitle"`
	CustomTitle string `json:"customTitle"`
	PRURL       string `json:"prUrl"`
}

var toolResult = []byte(`"type":"tool_result"`)

// ReadClaude parses a Claude Code transcript. Subagent transcripts live at
// <project>/<parent-session>/subagents/agent-<id>.jsonl; their first user message is
// the task the parent gave them, not something the human typed.
//
// Claude only appends to a transcript, and a long session's runs to hundreds of
// megabytes that every Stop hook would decode again, so a large one records how far
// it was read (claudeProgress) and the next read resumes there. Every field folds line
// by line, so resuming gives the entry a full read would.
func ReadClaude(path string) (Session, error) {
	f, err := os.Open(path)
	if err != nil {
		return Session{}, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return Session{}, err
	}
	id, parent := claudeIdentity(path)
	saved := filepath.Join(Root(), "state", "claude", parent, id+".json")
	var p claudeProgress
	if b, err := os.ReadFile(saved); err != nil || json.Unmarshal(b, &p) != nil || !p.resumes(f, info, path) {
		p = claudeProgress{Format: Format, Inode: inode(info), Session: Session{Harness: "claude", Source: path, ID: id, Parent: parent}}
		if parent != "" {
			p.Title = subagentDescription(strings.TrimSuffix(path, ".jsonl") + ".meta.json")
		}
	}
	if _, err := f.Seek(p.Offset, io.SeekStart); err != nil {
		return Session{}, err
	}
	r, start := bufio.NewReader(f), p.Offset
	for {
		line, err := r.ReadBytes('\n')
		if errors.Is(err, io.EOF) {
			// A line still being written is read now but not recorded as read.
			if p.Offset > start && p.Offset >= resumeFrom {
				p.Tail = tailHash(f, p.Offset)
				b, _ := json.Marshal(p)
				report(writeAtomic(saved, b, time.Now()))
			}
			p.read(line)
			break
		}
		if err != nil {
			return Session{}, err
		}
		p.read(line)
		p.Offset += int64(len(line))
	}
	s := p.Session
	s.Title = cmp.Or(s.Title, p.AITitle)
	if parent == "" && s.Cwd != "" {
		s.ResumeArgv = claudeResume(s.ID)
	}
	return s, nil
}

// claudeProgress is a read of a transcript up to Offset, the end of its last whole line.
// It is resumed only while the file is the same one (path and inode) and still holds
// the same bytes before Offset; otherwise the transcript is read again from the start.
type claudeProgress struct {
	Format string
	Inode  uint64
	Offset int64
	Tail   []byte // hash of the bytes just before Offset
	Session
	AITitle string
}

// resumeFrom is the size below which a transcript is simply read again: most are small,
// and need no saved progress.
var resumeFrom int64 = 1 << 20

func (p *claudeProgress) resumes(f *os.File, info os.FileInfo, path string) bool {
	return p.Format == Format && p.Source == path && len(p.Tail) > 0 && p.Inode == inode(info) &&
		info.Size() >= p.Offset && bytes.Equal(p.Tail, tailHash(f, p.Offset))
}

// read folds one line into the session. Tool output is most of a transcript's bytes and
// none of its meaning, so those lines are skipped before decoding.
func (p *claudeProgress) read(line []byte) {
	var rec record
	if !bytes.Contains(line, toolResult) && json.Unmarshal(line, &rec) == nil {
		p.apply(rec, p.Parent != "", &p.AITitle)
	}
}

func tailHash(f *os.File, end int64) []byte {
	buf := make([]byte, min(end, 4096))
	if _, err := f.ReadAt(buf, end-int64(len(buf))); err != nil {
		return nil
	}
	sum := sha256.Sum256(buf)
	return sum[:]
}

func inode(info os.FileInfo) uint64 {
	if st, ok := info.Sys().(*syscall.Stat_t); ok {
		return st.Ino
	}
	return 0
}

// scanLines calls fn with each line of a JSONL file, stopping at the first error.
func scanLines(path string, fn func(line []byte) error) error {
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()
	r := bufio.NewReader(f)
	for {
		line, err := r.ReadBytes('\n')
		if len(line) > 0 {
			if err := fn(line); err != nil {
				return err
			}
		}
		if errors.Is(err, io.EOF) {
			return nil
		}
		if err != nil {
			return err
		}
	}
}

// claudeIdentity derives the session ID, and for subagents the parent session, from
// the transcript path alone, so staleness can be checked without parsing.
func claudeIdentity(path string) (id, parent string) {
	id = strings.TrimSuffix(filepath.Base(path), ".jsonl")
	if filepath.Base(filepath.Dir(path)) == "subagents" {
		parent = filepath.Base(filepath.Dir(filepath.Dir(path)))
	}
	return id, parent
}

func (s *Session) apply(rec record, subagent bool, aiTitle *string) {
	s.seen(rec.Timestamp, rec.Cwd, rec.GitBranch)
	if s.Entrypoint == "" {
		s.Entrypoint = rec.Entrypoint
	}
	switch rec.Type {
	case "custom-title":
		s.Title = rec.CustomTitle
	case "ai-title":
		*aiTitle = rec.AITitle
	case "pr-link":
		s.opened(rec.PRURL)
	case "user":
		kind := rec.PromptSource
		// A headless run's prompt ("sdk") is not marked human, but it is the session's task.
		if rec.Origin.Kind != "human" && kind != "sdk" {
			// A subagent has no human; its first message, the task its parent gave it, is
			// kept as its "prompt".
			if !subagent || len(s.Messages) > 0 {
				return
			}
			kind = "prompt"
		}
		s.said(rec.Timestamp, kind, rec.Message.Content)
	}
}

// seen folds one line's context into the session: when, where, and on which branch.
func (s *Session) seen(timestamp, cwd, branch string) {
	if timestamp != "" {
		if s.Started == "" {
			s.Started = timestamp
		}
		s.LastActive = timestamp
	}
	if cwd != "" {
		s.Cwd = cwd
	}
	if branch != "" && !slices.Contains(s.Branches, branch) {
		s.Branches = append(s.Branches, branch)
	}
}

// opened records a pull request the session's work went into.
func (s *Session) opened(url string) {
	if !slices.Contains(s.PRs, url) {
		s.PRs = append(s.PRs, url)
	}
}

// said records a message the human (or, for a subagent, its parent) sent.
func (s *Session) said(timestamp, kind string, content json.RawMessage) {
	if text := messageText(content); text != "" {
		s.Messages = append(s.Messages, Message{Time: timestamp, Kind: kind, Text: text})
	}
}

var (
	commandName = regexp.MustCompile(`<command-name>(.*?)</command-name>`)
	commandArgs = regexp.MustCompile(`(?s)<command-args>(.*?)</command-args>`)
)

// messageText flattens message content to its text parts (images are dropped) and
// renders slash-command wrappers back into what the human typed, e.g. "/model opus".
func messageText(raw json.RawMessage) string {
	var text string
	if json.Unmarshal(raw, &text) != nil {
		var parts []struct{ Type, Text string }
		json.Unmarshal(raw, &parts)
		texts := []string{}
		for _, p := range parts {
			if p.Type == "text" {
				texts = append(texts, p.Text)
			}
		}
		text = strings.Join(texts, "\n")
	}
	if m := commandName.FindStringSubmatch(text); m != nil {
		if a := commandArgs.FindStringSubmatch(text); a != nil {
			return strings.TrimSpace(m[1] + " " + a[1])
		}
		return m[1]
	}
	return strings.TrimSpace(text)
}

func subagentDescription(metaPath string) string {
	var meta struct{ Description string }
	if b, err := os.ReadFile(metaPath); err == nil {
		json.Unmarshal(b, &meta)
	}
	return meta.Description
}

func claudeResume(id string) []string { return []string{"claude", "--resume", id} }

// ResumeLine is the copy-paste form of the resume command, for humans. Programs use
// Cwd and ResumeArgv directly and never go through a shell.
func ResumeLine(cwd string, argv []string) string {
	if len(argv) == 0 {
		return ""
	}
	var words []string
	if cwd != "" {
		words = []string{"cd", shellQuote(cwd), "&&"}
	}
	for _, a := range argv {
		words = append(words, shellQuote(a))
	}
	return strings.Join(words, " ")
}

// shellQuote single-quotes unconditionally: resume lines are meant to be pasted into
// a shell, and a cwd is arbitrary text.
func shellQuote(s string) string {
	return "'" + strings.ReplaceAll(s, "'", `'\''`) + "'"
}
