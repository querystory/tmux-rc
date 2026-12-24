package main

import (
	"bufio"
	"bytes"
	"cmp"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"time"
)

// Root is where the index lives; harness directories are only ever read.
func Root() string {
	if dir := os.Getenv("AGENT_HISTORY_DIR"); dir != "" {
		return dir
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, "agent-history")
}

func indexPath(harness, parent, id string) string {
	return filepath.Join(Root(), "index", harness, parent, id+".md")
}

// Format versions the entry layout. Entries are skipped by mtime alone, so a new
// layout would otherwise only reach sessions that happen to change; reconcile
// rebuilds everything once when the recorded format differs.
const Format = "5" // 2: resume_argv; 3: Codex's prs; 4: Freehand activity timestamps; 5: Antigravity's prs

// A harness is one coding agent whose sessions are indexed.
type harness struct {
	name     string
	sessions func() ([][]string, error)            // each session's transcript files, oldest first
	identity func(path string) (id, parent string) // from the path alone, so freshness needs no parsing
	read     func(files []string) (Session, error)
	changed  func(id string) (time.Time, error)           // a change outside the files: a Codex rename, an opencode row
	running  func(*procCache) (map[string]Running, error) // live sessions by ID; an error, or none to call, means unknown
}

var (
	claude    = harness{"claude", claudeSessions, claudeIdentity, func(f []string) (Session, error) { return ReadClaude(f[0]) }, nil, func(*procCache) (map[string]Running, error) { return RunningClaude() }}
	codex     = harness{"codex", codexSessions, codexIdentity, ReadCodex, codexRenamed, runningCodex}
	harnesses = []harness{claude, codex,
		{"omp", ompSessions, ompIdentity, func(f []string) (Session, error) { return ReadOmp(f[0]) }, nil, runningOmp},
		{"opencode", opencodeSessions, opencodeIdentity, ReadOpencode, opencodeChanged, nil},
		{"freehand", freehandSessions, freehandIdentity, ReadFreehand, nil, nil},
		{"antigravity", antigravitySessions, antigravityIdentity, ReadAntigravity, nil, runningAntigravity}}
)

// IndexTranscript indexes a Claude session and its subagents, skipping any whose
// entry is already up to date unless force is set.
func IndexTranscript(path string, force bool) error {
	// ReadDir, not Glob: a session path is literal and may contain glob syntax.
	dir := filepath.Join(strings.TrimSuffix(path, ".jsonl"), "subagents")
	files, err := os.ReadDir(dir)
	if err != nil && !errors.Is(err, os.ErrNotExist) { // most sessions have no subagents
		return err
	}
	paths := []string{path}
	for _, f := range files {
		if strings.HasSuffix(f.Name(), ".jsonl") {
			paths = append(paths, filepath.Join(dir, f.Name()))
		}
	}
	var errs []error
	for _, p := range paths {
		errs = append(errs, indexFile(claude, []string{p}, force))
	}
	return errors.Join(errs...)
}

// newestMtime is the mtime of the newest of a session's files, zero when none exists
// (sessions run without persistence never write a transcript).
func newestMtime(files []string) (mtime time.Time, err error) {
	for _, f := range files {
		src, err := os.Stat(f)
		if errors.Is(err, os.ErrNotExist) {
			continue
		}
		if err != nil {
			return mtime, err
		}
		if src.ModTime().After(mtime) {
			mtime = src.ModTime()
		}
	}
	return mtime, nil
}

// latestCopies keeps one copy of each session, the most recently written. A session
// resumed under another account leaves the same ID in two config dirs, and indexing
// both made each copy undo the other's entry, re-reading both transcripts on every
// reconcile. A copy whose mtime can't be read is reported, so the reconcile isn't
// recorded complete without knowing which copy is newest.
func latestCopies(h harness, sessions [][]string) ([][]string, error) {
	at := map[[2]string]int{}
	var out [][]string
	var errs []error
	for _, files := range sessions {
		id, parent := h.identity(files[0])
		i, seen := at[[2]string{id, parent}]
		if !seen {
			at[[2]string{id, parent}] = len(out)
			out = append(out, files)
			continue
		}
		own := func(files []string) []string {
			if h.name == "antigravity" { // its subagents' transcripts don't date a copy
				return files[:1]
			}
			return files
		}
		mine, err := newestMtime(own(files))
		theirs, err2 := newestMtime(own(out[i]))
		errs = append(errs, err, err2)
		if mine.After(theirs) {
			out[i] = files
		}
	}
	return out, errors.Join(errs...)
}

// claudeSessions lists every transcript, subagents included, so a subagent whose
// parent transcript is gone is still indexed.
func claudeSessions() ([][]string, error) {
	var out [][]string
	var errs []error
	for _, dir := range claudeDirs() {
		projects := filepath.Join(dir, "projects")
		paths, err := find(projects, ".jsonl", 2, 4)
		for _, p := range paths {
			if filepath.Dir(filepath.Dir(p)) == projects || filepath.Base(filepath.Dir(p)) == "subagents" {
				out = append(out, []string{p})
			}
		}
		errs = append(errs, err)
	}
	return out, errors.Join(errs...)
}

func indexFile(h harness, files []string, force bool) error {
	// An entry carries the mtime of the newest file it was built from (or of a later
	// change), so it is fresh exactly when the two match (and a transcript rewritten to
	// an older mtime still gets rebuilt).
	mtime, err := newestMtime(files)
	if err != nil {
		return err
	}
	written := mtime
	id, parent := h.identity(files[0])
	// Both come from transcript data and name index paths, so they must be plain names.
	if !validID.MatchString(id) || (parent != "" && !validID.MatchString(parent)) {
		return fmt.Errorf("%s: not a plain session ID: %q/%q", files[0], parent, id)
	}
	if h.changed != nil {
		changed, err := h.changed(id)
		if err != nil {
			return err
		}
		if changed.After(mtime) {
			mtime = changed
		}
	}
	if mtime.IsZero() {
		return nil
	}
	dst := indexPath(h.name, parent, id)
	if idx, err := os.Stat(dst); err == nil {
		same := !force && idx.ModTime().Equal(mtime)
		if same && mtime.Equal(written) {
			return nil
		}
		// Each Codex account is scanned alone, so a copy in another is not among files: the
		// entry stays with it while it is the one written last (see latestCopies), also when
		// forced: its own account's scan rebuilds it. A rename later than both gives either
		// copy's entry the same time, so that says nothing. An opencode row has no file of its
		// own, and so no copy: its source is the whole database.
		own := written.IsZero()
		if e, err := ReadEntry(dst); err == nil && same && (own || slices.Contains(files, e.Source)) {
			return nil
		} else if err == nil && !own && !e.SourceMissing && !slices.Contains(files, e.Source) {
			if other, err := newestMtime([]string{e.Source}); err == nil && other.After(written) {
				return nil
			}
		}
	}
	s, err := h.read(files)
	if errors.Is(err, errNotIndexed) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("%s: %w", files[0], err)
	}
	return writeAtomic(dst, Render(s), mtime)
}

// Render is the index entry format: a front-matter header of JSON-quoted values (valid
// YAML, and one greppable `key: value` line each) followed by the human's messages.
func Render(s Session) []byte {
	var b bytes.Buffer
	b.WriteString("---\n")
	for _, f := range []struct {
		key   string
		value any
	}{
		{"harness", s.Harness}, {"session_id", s.ID}, {"parent_session", s.Parent},
		{"source", s.Source}, {"cwd", s.Cwd}, {"branches", s.Branches},
		{"entrypoint", s.Entrypoint}, {"title", s.Title}, {"started", s.Started},
		{"last_active", s.LastActive}, {"prs", s.PRs}, {"subagents", s.Subagents}, {"resume_argv", s.ResumeArgv},
		{"resume", ResumeLine(s.Cwd, s.ResumeArgv)},
		{"messages", len(s.Messages)},
	} {
		if v := quote(f.value); v != `""` && v != "null" {
			fmt.Fprintf(&b, "%s: %s\n", f.key, v)
		}
	}
	b.WriteString("---\n\n# " + cmp.Or(s.Title, s.ID) + "\n")
	for _, m := range s.Messages {
		fmt.Fprintf(&b, "\n## %s · %s\n\n%s\n", m.Time, m.Kind, m.Text)
	}
	return b.Bytes()
}

func quote(v any) string {
	var b bytes.Buffer
	e := json.NewEncoder(&b)
	e.SetEscapeHTML(false)
	e.Encode(v)
	return strings.TrimSpace(b.String())
}

func writeAtomic(path string, data []byte, mtime time.Time) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return err
	}
	tmp, err := os.CreateTemp(filepath.Dir(path), ".tmp-*")
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	if _, err := tmp.Write(data); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Chtimes(tmp.Name(), mtime, mtime); err != nil {
		return err
	}
	return os.Rename(tmp.Name(), path)
}

// MarkMissing flags entries whose source is gone; absent also covers a deleted row
// in a shared database that still exists. The entry keeps
// working (header, messages, summary); it just can't be grepped for detail or resumed.
func MarkMissing(entry string, absent bool) error {
	// Scan only the YAML front-matter header; avoid reading multi-megabyte bodies
	// unless the entry actually needs to be rewritten.
	f, err := os.Open(entry)
	if err != nil {
		return err
	}
	r := bufio.NewReaderSize(f, 4096)
	first, err := r.ReadString('\n')
	if err != nil && !errors.Is(err, io.EOF) {
		f.Close()
		return err
	}
	if first != "---\n" {
		f.Close()
		return nil
	}
	var sourceLine string
	closed := false
	for {
		line, err := r.ReadString('\n')
		if line == "---\n" {
			closed = true
			break
		}
		if line == "source_missing: true\n" {
			f.Close()
			return nil
		}
		if sourceLine == "" && strings.HasPrefix(line, "source: ") {
			sourceLine = line
		}
		if err != nil {
			f.Close()
			if errors.Is(err, io.EOF) {
				return nil
			}
			return err
		}
	}
	f.Close()
	if !closed || sourceLine == "" {
		return nil
	}
	raw, _ := strings.CutPrefix(sourceLine, "source: ")
	src, err := strconv.Unquote(strings.TrimSpace(raw))
	if err != nil {
		return fmt.Errorf("%s: bad source line: %w", entry, err)
	}
	if !absent {
		if _, err := os.Stat(src); !errors.Is(err, os.ErrNotExist) {
			return err // present, or unknown: either way not known to be gone
		}
	}
	data, err := os.ReadFile(entry)
	if err != nil {
		return err
	}
	// Only the front matter is ours; message bodies can contain any text.
	end := bytes.Index(data, []byte("\n---\n"))
	if end < 0 || bytes.Contains(data[:end+1], []byte("\nsource_missing: true\n")) {
		return nil
	}
	// The epoch mtime matches no transcript, so one restored later gets rebuilt.
	return writeAtomic(entry, bytes.Replace(data, []byte(sourceLine), []byte(sourceLine+"source_missing: true\n"), 1), time.Unix(0, 0))
}
