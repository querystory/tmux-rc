// Command agent-history keeps a small, greppable index of coding-agent sessions.
//
// Harness transcripts stay where the harness wrote them; the index holds identity,
// where the work happened, and what the human said, and points back at the source.
package main

import (
	"cmp"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"syscall"
	"time"
)

// A full reconcile repairs drift a hook could not see (hard reboot, killed session,
// hooks not installed yet). Hooks trigger one when the last is older than this.
const reconcileEvery = 6 * time.Hour

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: agent-history hook [opencode|freehand] | index <transcript.jsonl>... | session <transcript.jsonl|codex-thread-id> | reconcile | resolve [flags] <query> | get <session-id>... | live")
		os.Exit(2)
	}
	if os.Args[1] == "session" && len(os.Args) != 3 {
		fmt.Fprintln(os.Stderr, "usage: agent-history session <transcript.jsonl|codex-thread-id>")
		os.Exit(2)
	}
	switch os.Args[1] {
	case "hook":
		hook(os.Args[2:])
	case "index":
		withLock("index", true, func() {
			for _, p := range os.Args[2:] {
				report(IndexTranscript(p, false))
			}
		})
		if reconcileDue() {
			Reconcile()
		}
	case "session":
		// One Claude or Codex session and its subagents, and never a reconcile, as index may
		// run: the store may be one session's own, where the others don't belong.
		withLock("index", true, func() {
			if id := os.Args[2]; strings.HasSuffix(id, ".jsonl") {
				report(IndexTranscript(id, recordedFormat() != Format))
			} else {
				report(IndexCodex(id))
			}
		})
	case "reconcile":
		Reconcile(os.Args[2:]...)
	case "resolve":
		if err := resolveCmd(os.Args[2:]); err != nil {
			report(err)
			os.Exit(1)
		}
	case "get":
		getCmd(os.Args[2:])
	case "live":
		liveCmd()
	default:
		fmt.Fprintln(os.Stderr, "unknown command:", os.Args[1])
		os.Exit(2)
	}
}

func resolveCmd(args []string) error {
	// Codex, omp and Antigravity have no hook here (opencode and Freehand only once set up), so
	// searching is also what keeps their sessions current. In the background: a search
	// is on someone's clock, and a first reconcile is not.
	if reconcileDue() {
		detach("reconcile")
	}
	flags := flag.NewFlagSet("resolve", flag.ExitOnError)
	opt := ResolveOptions{Now: time.Now()}
	opt.Running, opt.RunningErr = LiveSessions()
	flags.StringVar(&opt.Harness, "harness", "", "only this harness (claude, codex, omp, opencode, freehand, antigravity)")
	flags.BoolVar(&opt.All, "all", false, "include headless runs and subagents")
	flags.IntVar(&opt.MaxProjects, "projects", 3, "max repos")
	flags.IntVar(&opt.MaxSessions, "sessions", 5, "max sessions per repo")
	asJSON := flags.Bool("json", false, "machine-readable output")
	flags.Parse(args)
	query := strings.Join(flags.Args(), " ")
	if query == "" {
		fmt.Fprintln(os.Stderr, "resolve: missing query")
		os.Exit(2)
	}
	paths, err := indexEntries()
	if err != nil {
		return err
	}
	var entries []Entry
	for _, p := range paths {
		e, err := ReadEntry(p)
		if err != nil {
			return fmt.Errorf("read index entry %s: %w", p, err)
		}
		entries = append(entries, e)
	}
	projects := Resolve(entries, query, opt)
	if *asJSON {
		out := json.NewEncoder(os.Stdout)
		out.SetEscapeHTML(false)
		out.SetIndent("", "  ")
		return out.Encode(map[string]any{"query": query, "projects": projects})
	}
	for _, p := range projects {
		fmt.Printf("%s  (score %.2f)\n", p.Repo, p.Score)
		for _, s := range p.Sessions {
			fmt.Printf("  %.10s  %-8.8s  %s\n", s.LastActive, s.ID, cmp.Or(s.Title, "(untitled)"))
			if s.RunningUnknown {
				fmt.Println("      can't tell whether it's running; not offering a resume command")
			} else if s.Running != nil {
				fmt.Printf("      running in tmux pane %s (%s)\n", cmp.Or(s.Running.TmuxPane, "none"), s.Running.Status)
			} else if s.Resume != "" {
				fmt.Printf("      %s\n", s.Resume)
			}
		}
	}
	return nil
}

// getCmd prints each top-level session as a line of JSON, with whether it is running,
// for a caller that already chose it (e.g. from resolve). Several IDs share one
// liveness scan, the expensive part. One that can't be read is skipped with exit 1.
// IDs are checked to be plain names so a caller-supplied ID can't reach outside the index.
func getCmd(args []string) {
	if len(args) == 0 || slices.ContainsFunc(args, func(id string) bool { return !validID.MatchString(id) }) {
		fmt.Fprintln(os.Stderr, "usage: agent-history get <session-id>...")
		os.Exit(2)
	}
	running, errs := LiveSessions()
	enc := json.NewEncoder(os.Stdout)
	enc.SetEscapeHTML(false)
	failed := false
	for _, id := range args {
		var e Entry
		var err error
		for _, h := range harnesses {
			if e, err = ReadEntry(indexPath(h.name, "", id)); !errors.Is(err, os.ErrNotExist) {
				break
			}
		}
		if err != nil {
			fmt.Fprintln(os.Stderr, "get:", err)
			failed = true
			continue
		}
		out := Scored{Entry: e}
		out.RunningUnknown = errs[e.Harness] != nil
		if r, ok := running[id]; ok {
			out.Running = &r
		}
		enc.Encode(out)
	}
	if failed {
		os.Exit(1)
	}
}

// liveCmd prints every live session with its process and harness, and the harnesses
// whose liveness is unknown, whose sessions a caller must not read as stopped. It is
// the inverse of get, for a caller binding processes to places (reboot restore).
func liveCmd() {
	running, errs := LiveSessions()
	unknown := []string{}
	for name := range errs {
		unknown = append(unknown, name)
	}
	json.NewEncoder(os.Stdout).Encode(map[string]any{"sessions": running, "unknown": unknown})
}

var validID = regexp.MustCompile(`^[A-Za-z0-9_-]{1,128}$`)

// hook is the Claude Code hook entry point (Stop, SessionEnd, SubagentStop). It hands
// the transcript to a detached child and returns at once, so a hook never slows or
// breaks the session, and it never writes to stdout, so it never injects context.
// Named, a harness whose hook payload has no transcript path (opencode, Freehand) has
// its sessions refreshed instead: all of them cost about what one does. A due full
// reconcile starts beside that refresh, not instead of it: it skips when another is
// running, which may have read this harness before the turn that called the hook.
func hook(harness []string) {
	if len(harness) > 0 {
		if reconcileDue() {
			detach("reconcile")
		}
		detach(append([]string{"reconcile"}, harness...)...)
		return
	}
	// SubagentStop names the subagent's own transcript beside its parent's: only the
	// subagent finished, and the parent's own Stop indexes the parent.
	var in struct {
		TranscriptPath      string `json:"transcript_path"`
		AgentTranscriptPath string `json:"agent_transcript_path"`
	}
	if json.NewDecoder(os.Stdin).Decode(&in) != nil || in.TranscriptPath == "" {
		return
	}
	detach("index", cmp.Or(in.AgentTranscriptPath, in.TranscriptPath))
}

// noDetach is set by tests, whose executable is the test binary.
var noDetach bool

// detach starts agent-history with args in its own session, logging its errors, and
// returns without waiting for it.
func detach(args ...string) {
	self, err := os.Executable()
	if err != nil || noDetach {
		return
	}
	logPath := filepath.Join(Root(), "state", "agent-history.log")
	os.MkdirAll(filepath.Dir(logPath), 0o700)
	log, err := os.OpenFile(logPath, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		return
	}
	cmd := exec.Command(self, args...)
	cmd.Stderr = log
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	cmd.Start()
}

// Reconcile rebuilds every out-of-date entry of the named harnesses (all when none
// is named) and flags entries whose transcript is gone. Only one runs at a time; a
// full one returns at once when another runs, a named one waits its turn. Completion
// is recorded only when every entry was handled, so an interrupted or failed run is
// retried by the next hook instead of being suppressed for reconcileEvery.
func Reconcile(only ...string) {
	withLock("reconcile", len(only) > 0, func() {
		withLock("index", true, func() {
			if reconcileAll(recordedFormat() != Format, only...) && len(only) == 0 {
				report(os.WriteFile(stateFile(), []byte(Format), 0o600))
			}
		})
	})
}

// reconcileDue says the last completed reconcile is too old or wrote an older format.
func reconcileDue() bool {
	return since(stateFile()) > reconcileEvery || recordedFormat() != Format
}

// recordedFormat is the entry format the last completed reconcile wrote.
func recordedFormat() string {
	data, _ := os.ReadFile(stateFile())
	return string(data)
}

func reconcileAll(force bool, only ...string) (ok bool) {
	ok = true
	opencodeListed := false
	check := func(err error) {
		report(err)
		ok = ok && err == nil
	}
	for _, h := range harnesses {
		if len(only) > 0 && !slices.Contains(only, h.name) {
			continue
		}
		sessions, err := h.sessions()
		check(err)
		if h.name == "opencode" {
			opencodeListed = err == nil && opencodeRows != nil
		}
		copies, err := latestCopies(h, sessions)
		check(err)
		for _, files := range copies {
			check(indexFile(h, files, force || h.name == "antigravity" && antigravityStale(files)))
		}
	}
	entries, err := indexEntries()
	check(err)
	for _, e := range entries {
		absent := false
		if opencodeListed && strings.HasPrefix(e, filepath.Join(Root(), "index", "opencode")+string(os.PathSeparator)) {
			// A row gone from the database this entry came from; another database's
			// listing (XDG_DATA_HOME moved) proves nothing about it.
			if _, present := opencodeRows[strings.TrimSuffix(filepath.Base(e), ".md")]; !present {
				entry, err := ReadEntry(e)
				check(err)
				absent = err == nil && entry.Source == opencodeDB
			}
		}
		check(MarkMissing(e, absent))
	}
	return ok
}

// indexEntries lists every entry: <harness>/<session>.md and, for subagents,
// <harness>/<parent>/<agent>.md.
func indexEntries() ([]string, error) {
	index := filepath.Join(Root(), "index")
	return find(index, ".md", 2, 3)
}

// find lists files ending in ext at any of the given depths below root (1 = root's
// own files), taken literally since a configured root may contain glob syntax. A
// missing root is empty; any other unreadable directory is an error, so reconcile
// won't record a run that couldn't see everything.
func find(root, ext string, depths ...int) ([]string, error) {
	entries, err := os.ReadDir(root)
	if errors.Is(err, os.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var deeper []int
	for _, d := range depths {
		if d > 1 {
			deeper = append(deeper, d-1)
		}
	}
	var out []string
	var errs []error
	for _, e := range entries {
		path := filepath.Join(root, e.Name())
		switch {
		case slices.Contains(depths, 1) && !e.IsDir() && strings.HasSuffix(e.Name(), ext):
			out = append(out, path)
		case len(deeper) > 0 && e.IsDir():
			sub, err := find(path, ext, deeper...)
			out, errs = append(out, sub...), append(errs, err)
		}
	}
	return out, errors.Join(errs...)
}

// withLock runs fn holding an exclusive kernel lock, which a killed process releases.
// Every writer of the index holds "index", so a read-modify-write can never replace a
// newer entry. A non-blocking caller skips fn when the lock is taken.
func withLock(name string, wait bool, fn func()) {
	path := filepath.Join(Root(), "state", name+".lock")
	os.MkdirAll(filepath.Dir(path), 0o700)
	f, err := os.OpenFile(path, os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		report(err)
		return
	}
	defer f.Close()
	how := syscall.LOCK_EX
	if !wait {
		how |= syscall.LOCK_NB
	}
	if syscall.Flock(int(f.Fd()), how) == nil {
		fn()
	}
}

// claudeDirs are the config dirs whose sessions are indexed: CLAUDE_CONFIG_DIR when
// set (a hook runs inside one account), else every account in HOME, ~/.claude and each
// ~/.claude-<name>, so a session started under a second account can still be resumed.
func claudeDirs() []string { return accountDirs("CLAUDE_CONFIG_DIR", ".claude", "-*") }

// codexDirs are Codex's, the same way: CODEX_HOME, else ~/.codex and each ~/.codex<name>
// (~/.codex-work, ~/.codex2), as tmux-rc's accounts list them.
func codexDirs() []string { return accountDirs("CODEX_HOME", ".codex", "?*") }

// accountDirs leaves out the backup an import keeps of a dir it replaced.
func accountDirs(env, name, more string) []string {
	if dir := os.Getenv(env); dir != "" {
		return []string{dir}
	}
	home, _ := os.UserHomeDir()
	dirs := []string{filepath.Join(home, name)}
	others, _ := filepath.Glob(filepath.Join(home, name+more))
	for _, dir := range others {
		if info, err := os.Stat(dir); err == nil && info.IsDir() && !strings.Contains(dir, ".pre-import-") {
			dirs = append(dirs, dir) // not a stray ~/.claude-backup file
		}
	}
	return dirs
}

func stateFile() string { return filepath.Join(Root(), "state", "last-reconcile") }

func since(path string) time.Duration {
	info, err := os.Stat(path)
	if err != nil {
		return time.Duration(1<<63 - 1)
	}
	return time.Since(info.ModTime())
}

func report(err error) {
	if err != nil {
		fmt.Fprintln(os.Stderr, time.Now().Format(time.RFC3339), err)
	}
}
