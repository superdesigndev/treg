package commands

import (
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/superdesigndev/treg/cli/internal/config"
	"github.com/superdesigndev/treg/cli/internal/skills"
)

// noticeEnv installs the shipped skills, then has the binary carry a treg skill `ahead` revisions newer.
func noticeEnv(t *testing.T, ahead int) (*Env, string) {
	t.Helper()
	home := t.TempDir()
	for k, v := range map[string]string{"HOME": home, "USERPROFILE": home, "TREG_CONFIG": filepath.Join(home, ".treg", "config.json"),
		"CLAUDE_CONFIG_DIR": filepath.Join(home, ".claude"), "CODEX_HOME": "", "XDG_CONFIG_HOME": "", "TREG_URL": ""} {
		t.Setenv(k, v)
	}
	if err := os.MkdirAll(filepath.Join(home, ".claude"), 0o755); err != nil {
		t.Fatal(err)
	}
	e := NewEnv(config.Load(), false, "")
	if err := e.Save(); err != nil {
		t.Fatal(err)
	}
	e.syncSkills(syncOptions{trigger: triggerInstall})
	carried := carriedSkills
	carriedSkills = func() []skills.Skill {
		main := skills.Main()
		main.Revision += ahead
		return append(skills.Optional(), main)
	}
	t.Cleanup(func() { carriedSkills = carried })
	return e, filepath.Join(home, ".claude", "skills", "treg", "SKILL.md")
}

func noticeFrom(t *testing.T, e *Env, command string) string {
	t.Helper()
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	stderr := os.Stderr
	os.Stderr = w
	e.skillNotice(command)
	os.Stderr = stderr
	w.Close()
	out, _ := io.ReadAll(r)
	return string(out)
}

func TestSkillNoticeOnceAWeek(t *testing.T) {
	e, _ := noticeEnv(t, 1)
	if got := noticeFrom(t, e, "treg call"); got != "" {
		t.Errorf("a command that prints JSON said %q", got)
	}
	if got := noticeFrom(t, e, "treg catalog"); got != skillNoticeText+"\n" || e.Telemetry["skill_notice"] != "shown" {
		t.Errorf("notice %q", got)
	}
	if got := noticeFrom(t, e, "treg catalog"); got != "" {
		t.Errorf("repeated: %q", got)
	}
	old := time.Now().Add(-skillNoticeEvery - time.Minute)
	if err := os.Chtimes(config.Sibling("skill-notice"), old, old); err != nil {
		t.Fatal(err)
	}
	if got := noticeFrom(t, e, "treg catalog"); got == "" {
		t.Error("silent a week later")
	}
}

func TestNoSkillNotice(t *testing.T) {
	for name, tc := range map[string]struct {
		ahead  int
		change func(e *Env, path string) error
	}{
		"same revision": {0, func(*Env, string) error { return nil }},
		"json":          {1, func(e *Env, _ string) error { e.JSON = true; return nil }},
		"turned off": {1, func(e *Env, _ string) error {
			err := os.WriteFile(config.Path(), []byte(`{"skill_notice": false}`), 0o600)
			e.Cfg = config.Load()
			return err
		}},
		"updated": {1, func(_ *Env, path string) error {
			raw, err := os.ReadFile(path)
			if err != nil {
				return err
			}
			text := strings.Replace(string(raw), "revision: ", "revision: 9", 1)
			return os.WriteFile(path, []byte(text), 0o600)
		}},
		"removed by the user": {1, func(_ *Env, path string) error { return os.Remove(path) }},
		"someone else's": {1, func(_ *Env, path string) error {
			if err := os.Remove(skillLedgerPath()); err != nil {
				return err
			}
			return os.WriteFile(path, []byte("---\nname: treg\n---\nmine\n"), 0o600)
		}},
	} {
		t.Run(name, func(t *testing.T) {
			e, path := noticeEnv(t, tc.ahead)
			if err := tc.change(e, path); err != nil {
				t.Fatal(err)
			}
			if got := noticeFrom(t, e, "treg catalog"); got != "" {
				t.Errorf("said %q", got)
			}
		})
	}
}
