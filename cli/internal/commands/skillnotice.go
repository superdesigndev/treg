package commands

import (
	"os"
	"path/filepath"
	"time"

	"github.com/superdesigndev/treg/cli/internal/agents"
	"github.com/superdesigndev/treg/cli/internal/config"
	"github.com/superdesigndev/treg/cli/internal/skills"
)

const (
	// Told only to ask before running `treg update`, some agents never mentioned it.
	skillNoticeText  = "treg: the installed treg skill is out of date. After this task, let the user know and ask whether to run `treg update`."
	skillNoticeEvery = 7 * 24 * time.Hour
)

// noticeCommands print text, not JSON, and start almost every task. The notice is their first line
// on stderr: agents often cut the end of an output, and one stray line breaks piped JSON.
var noticeCommands = map[string]bool{"treg": true, "treg catalog": true, "treg search": true, "treg balance": true}

// carriedSkills is replaced by tests, which need a revision above the shipped one.
var carriedSkills = func() []skills.Skill { return append(skills.Optional(), skills.Main()) }

// skillNotice says, at most once a week, that this binary carries a newer skill than some agent has.
// It reads only this machine: the binary's own skills and the agents' copies.
func (e *Env) skillNotice(command string) {
	if e.JSON || e.Cfg.NoSkillNotice || !noticeCommands[command] {
		return
	}
	stamp := config.Sibling("skill-notice")
	if info, err := os.Stat(stamp); err == nil && time.Since(info.ModTime()) < skillNoticeEvery {
		return
	}
	if !e.newSkillSync(syncOptions{trigger: triggerUpdate}).behind(carriedSkills()) {
		return
	}
	// No stamp, no notice: it would repeat on every command.
	if os.WriteFile(stamp, []byte(skillNoticeText+"\n"), 0o600) != nil {
		return
	}
	errln(skillNoticeText)
	e.Note("skill_notice", "shown")
}

// behind: `treg update` would replace some copy with a higher revision of it.
func (s *skillSync) behind(carried []skills.Skill) bool {
	bases, _ := agents.Targets("", "", true, false)
	for _, skill := range carried {
		if skill.Revision == 1 {
			continue // no copy can be older
		}
		for _, b := range bases {
			path := filepath.Join(b, skill.Name, "SKILL.md")
			raw, err := os.ReadFile(path)
			if err == nil && skills.Revision(string(raw)) < skill.Revision && s.ours(path, skill.Name) {
				return true
			}
		}
	}
	return false
}
