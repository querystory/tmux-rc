package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
)

// Running is a live harness process attached to a session. No PID means the session
// is live but its own process can't be named: a shared server holds its transcript
// (see openTranscripts), so a caller must neither resume a second copy nor point at it.
type Running struct {
	PID      int    `json:"pid,omitempty"`
	TmuxPane string `json:"tmux_pane,omitempty"` // e.g. "%48"; empty when not in tmux
	Status   string `json:"status,omitempty"`    // the harness's own word: idle, busy, ...
	Harness  string `json:"harness,omitempty"`   // set by LiveSessions
}

// LiveSessions merges every harness's live sessions, with the errors of any harness
// that can't tell: only that harness's sessions are unknown.
func LiveSessions() (map[string]Running, map[string]error) {
	out, errs := map[string]Running{}, map[string]error{}
	var procs procCache
	for _, h := range harnesses {
		if h.running == nil { // nothing it leaves behind says which sessions are live
			errs[h.name] = errors.New("no liveness signal")
			continue
		}
		running, err := h.running(&procs)
		if err != nil {
			errs[h.name] = err
			report(fmt.Errorf("%s liveness: %w", h.name, err))
		}
		for id, r := range running {
			r.Harness = h.name
			out[id] = r
		}
	}
	return out, errs
}

// procSnapshot indexes /proc once by comm name so harnesses sharing a LiveSessions
// call do not each rescan every PID's /proc/<pid>/comm.
type procSnapshot struct {
	byComm map[string][]int
	err    error
}

type procCache struct {
	snap *procSnapshot
}

func (c *procCache) get() *procSnapshot {
	if c == nil {
		return readProcSnapshot()
	}
	if c.snap == nil {
		c.snap = readProcSnapshot()
	}
	return c.snap
}

func readProcSnapshot() *procSnapshot {
	procs, err := os.ReadDir("/proc")
	if err != nil {
		return &procSnapshot{err: err}
	}
	byComm := make(map[string][]int)
	for _, p := range procs {
		pid, err := strconv.Atoi(p.Name())
		if err != nil {
			continue // not a process
		}
		b, err := os.ReadFile(filepath.Join("/proc", p.Name(), "comm"))
		if errors.Is(err, fs.ErrNotExist) || errors.Is(err, syscall.ESRCH) {
			continue // exited while we looked
		}
		if err != nil {
			return &procSnapshot{err: err}
		}
		name := strings.TrimSpace(string(b))
		byComm[name] = append(byComm[name], pid)
	}
	return &procSnapshot{byComm: byComm}
}

// RunningClaude lists live Claude Code sessions by session ID. Claude Code registers
// each running session in <config>/sessions/<pid>.json with its tmux pane. A file
// outlives a crashed process, and pids get reused, so an entry counts only while
// its pid is alive with the same kernel start time it registered. An error means
// liveness is unknown, which callers must not read as "nothing is running".
func RunningClaude() (map[string]Running, error) {
	out := map[string]Running{}
	var files []string
	for _, dir := range claudeDirs() {
		found, err := find(filepath.Join(dir, "sessions"), ".json", 1)
		if err != nil {
			return nil, err
		}
		files = append(files, found...)
	}
	for _, f := range files {
		var reg struct {
			PID       int    `json:"pid"`
			SessionID string `json:"sessionId"`
			ProcStart string `json:"procStart"`
			Tmux      string `json:"tmux"` // "<session>:@<window>.%<pane>"
			Status    string `json:"status"`
		}
		data, err := os.ReadFile(f)
		if errors.Is(err, os.ErrNotExist) {
			continue // the process exited and removed it between listing and reading
		}
		if err != nil {
			return nil, err
		}
		// A registration we can't read (half-written, or a format change) could be a
		// live session; say so rather than drop it.
		if err := json.Unmarshal(data, &reg); err != nil || reg.SessionID == "" || reg.ProcStart == "" || reg.PID <= 0 {
			return nil, fmt.Errorf("%s: unreadable registration", f)
		}
		start, err := procStat(reg.PID, 22)
		if err != nil {
			return nil, err
		}
		if start != reg.ProcStart {
			continue // a verified mismatch: that process is gone
		}
		pane := ""
		if i := strings.LastIndex(reg.Tmux, ".%"); i >= 0 {
			pane = reg.Tmux[i+1:]
		}
		out[reg.SessionID] = Running{PID: reg.PID, TmuxPane: pane, Status: reg.Status}
	}
	return out, nil
}

// procStat is one numbered field of /proc/<pid>/stat (22 is the start time in clock
// ticks, 7 the controlling terminal), or "" if there is no such process. Any other
// failure is an error: it proves nothing about whether the process is alive. The
// command name (field 2) may contain spaces and parentheses, so fields are counted
// from its closing parenthesis.
func procStat(pid, field int) (string, error) {
	data, err := os.ReadFile(filepath.Join("/proc", strconv.Itoa(pid), "stat"))
	if errors.Is(err, os.ErrNotExist) {
		return "", nil
	}
	if err != nil {
		return "", err
	}
	i := strings.LastIndexByte(string(data), ')')
	fields := strings.Fields(string(data)[i+1:])
	if i < 0 || len(fields) < 20 {
		return "", fmt.Errorf("pid %d: unrecognized /proc stat", pid)
	}
	return fields[field-3], nil
}

// A process's part in a harness's liveness, read from its command line.
type role int

const (
	client role = iota // a session's own process: the transcripts it holds are live in it
	holder             // holds transcripts for other sessions (a shared server): live, with no process
	helper             // not a session at all; its files are not read
)

// openTranscripts lists the live sessions of a harness that keeps no registry but
// holds its session's transcript open: the open files of the user's processes named
// comm say which sessions are live, and where (see pane). Only those processes count:
// an editor or `tail -f` on a transcript is not the session. id names the session a
// transcript under one of dirs, a file ending in ext, belongs to ("" for none). roles reads a
// process's command line (every process is a client without it): its role, and the
// session it names. A name is evidence, not a verdict: it says where the process
// started, which it may have left since, so it only attributes a session some process
// holds open, and only when one client names it; several, and the session stays live
// with no process rather than guessed. A candidate whose files can't be read makes the
// harness's liveness unknown.
func openTranscripts(procs *procCache, comm, ext string, roles func(argv []string) (session string, r role), id func(path string) string, dirs ...string) (map[string]Running, error) {
	out := map[string]Running{}
	// Open files show resolved paths, so compare against the resolved directories.
	resolved := map[string]string{} // resolved -> as configured
	for _, dir := range dirs {
		r, err := filepath.EvalSymlinks(dir)
		if errors.Is(err, fs.ErrNotExist) {
			continue // no sessions directory, so no transcript can be open there
		}
		if err != nil {
			return nil, err
		}
		resolved[r+string(filepath.Separator)] = dir
	}
	if len(resolved) == 0 {
		return out, nil
	}
	snap := procs.get()
	if snap.err != nil {
		return nil, snap.err
	}
	myUID := strconv.Itoa(os.Getuid()) + "\t"
	names := map[string][]int{} // session -> the clients naming it
	for _, pid := range snap.byComm[comm] {
		pidStr := strconv.Itoa(pid)
		// Each read runs only if the last succeeded; any failure but the process exiting
		// makes liveness unknown. status and cmdline are readable whatever the
		// process's owner or dumpability, so only a real candidate's fds are read.
		proc := func(name string) (string, error) {
			b, err := os.ReadFile(filepath.Join("/proc", pidStr, name))
			if errors.Is(err, syscall.ESRCH) { // exited between the open and the read
				err = fs.ErrNotExist
			}
			return string(b), err
		}
		status, err := proc("status")
		var cmdline string
		if err == nil {
			cmdline, err = proc("cmdline")
		}
		_, uid, _ := strings.Cut(status, "\nUid:\t") // real, effective, saved, fs
		mine := strings.HasPrefix(uid, myUID)
		session, r := "", client
		if roles != nil {
			session, r = roles(strings.Split(strings.TrimSuffix(cmdline, "\x00"), "\x00"))
		}
		var fds []os.DirEntry
		own := 0 // the process a held session is live in: none for a holder's
		if err == nil && mine && r != helper {
			if r == client {
				own = pid
			}
			if session != "" {
				names[session] = append(names[session], pid)
			}
			fds, err = os.ReadDir(filepath.Join("/proc", pidStr, "fd"))
		}
		if errors.Is(err, fs.ErrNotExist) {
			continue // exited while we looked
		}
		if err != nil {
			return nil, err
		}
		for _, fd := range fds {
			target, err := os.Readlink(filepath.Join("/proc", pidStr, "fd", fd.Name()))
			if errors.Is(err, fs.ErrNotExist) {
				continue // closed while we looked
			}
			if err != nil {
				return nil, err
			}
			// Named under dir as configured, so id can tell where in it the file is.
			for prefix, dir := range resolved {
				if rel, ok := strings.CutPrefix(target, prefix); ok && strings.HasSuffix(rel, ext) {
					if session := id(filepath.Join(dir, rel)); session != "" {
						// Open in two accounts (Move leaves a copy): a client over a holder, one in a pane over one in none.
						if cur, ok := out[session]; !ok || own != 0 && (cur.PID == 0 || pane(cur.PID) == "" && pane(own) != "") {
							out[session] = Running{PID: own}
						}
					}
				}
			}
		}
	}
	for session, pids := range names {
		if cur, ok := out[session]; ok && cur.PID == 0 && len(pids) == 1 {
			out[session] = Running{PID: pids[0]}
		}
	}
	for session, r := range out {
		if r.PID != 0 {
			r.TmuxPane = pane(r.PID)
			out[session] = r
		}
	}
	return out, nil
}
