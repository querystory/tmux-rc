package main

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// ReadFreehand parses a Freehand session: <sessions>/<id>/session.json (where and
// when, its title) and messages.json, which keeps exactly what the person typed, each
// with its time, apart from the model transcript beside it.
func ReadFreehand(files []string) (Session, error) {
	s := Session{Harness: "freehand", Source: files[0]}
	s.ID, _ = freehandIdentity(files[0])
	var meta struct {
		Cwd, Created, Title string
		Interactive         bool
	}
	var said []struct {
		Text string
		Time float64
	}
	data, err := os.ReadFile(files[0])
	if err == nil {
		err = json.Unmarshal(data, &meta)
	}
	if err != nil {
		return Session{}, err
	}
	// None until the first message. One that doesn't parse is an error, not an empty
	// session, so the entry it would replace stays until a later read succeeds.
	if data, err := os.ReadFile(files[1]); err == nil {
		if err := json.Unmarshal(data, &said); err != nil {
			return Session{}, err
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return Session{}, err
	}
	created, _ := time.Parse("2006-01-02T15:04:05-0700", meta.Created)
	s.seen(stamp(created.UnixMilli()), meta.Cwd, "")
	s.Title = meta.Title
	if !meta.Interactive {
		s.Entrypoint = "headless"
	}
	for _, m := range said {
		if text := strings.TrimSpace(m.Text); text != "" {
			at := stamp(int64(m.Time * 1000))
			s.Messages = append(s.Messages, Message{at, "user", text})
			s.seen(at, "", "")
		}
	}
	// A turn may keep working long after the last typed message.
	if active, err := os.Stat(filepath.Join(filepath.Dir(files[0]), ".state", "meta.json")); err == nil {
		s.LastActive = max(s.LastActive, stamp(active.ModTime().UnixMilli()))
	} else if !errors.Is(err, os.ErrNotExist) {
		return Session{}, err
	}
	if s.Cwd != "" {
		s.ResumeArgv = []string{"freehand", "--resume", s.ID}
	}
	return s, nil
}

func freehandIdentity(path string) (id, parent string) { return filepath.Base(filepath.Dir(path)), "" }

func freehandSessions() ([][]string, error) {
	paths, err := find(freehandSessionsDir(), "session.json", 2)
	var out [][]string
	for _, p := range paths {
		out = append(out, []string{p, filepath.Join(filepath.Dir(p), "messages.json"), filepath.Join(filepath.Dir(p), ".state", "meta.json")})
	}
	return out, err
}

func freehandSessionsDir() string {
	dir := os.Getenv("FREEHAND_HOME")
	if dir == "" {
		home, _ := os.UserHomeDir()
		dir = filepath.Join(home, ".freehand")
	}
	return filepath.Join(dir, "sessions")
}
