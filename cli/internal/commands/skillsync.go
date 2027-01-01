package commands

import (
	"errors"
	"fmt"
	"io/fs"
	"maps"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"syscall"

	"github.com/superdesigndev/treg/cli/internal/agents"
	"github.com/superdesigndev/treg/cli/internal/buildinfo"
	"github.com/superdesigndev/treg/cli/internal/config"
	"github.com/superdesigndev/treg/cli/internal/ojson"
	"github.com/superdesigndev/treg/cli/internal/output"
	"github.com/superdesigndev/treg/cli/internal/skills"
	"github.com/superdesigndev/treg/cli/internal/telemetry"
)

// What started a pass over the agents' skill folders. An install puts the treg skill back wherever
// it is missing; `treg update` leaves it out where the user removed it. An older CLI that updates itself
// in the background asks the new one for a daily pass, which does nothing: only the user updates skills.
const (
	triggerInstall = "install"
	triggerUpdate  = "update"
	triggerDaily   = "daily"
	triggerEnv     = "TREG_SKILL_TRIGGER"
)

type syncOptions struct {
	trigger                   string
	allAgents, project, force bool
	skills                    string
}

type copyState int

const (
	copyInstalled copyState = iota
	copyUpdated
	copyCurrent
	copyKept
	copyFailed
)

// skillCopy is what became of one SKILL.md.
type skillCopy struct {
	skill, path, readers, backup string
	state                        copyState
	err                          error
}

type skillSync struct {
	syncOptions
	base      string
	ledger    map[string]string
	copies    []skillCopy
	notes     []string
	unknown   []string
	available []skills.Skill
}

var errBrokenLink = errors.New("a link to a folder that does not exist")

func (s *skillSync) refresh() bool { return s.trigger != triggerInstall }

// bootstrapSkills runs one pass and prints it; a copy that could not be written, or a skill that
// does not exist, exits 1.
func (e *Env) bootstrapSkills(o syncOptions) error {
	s := e.syncSkills(o)
	if e.JSON {
		outln(ojson.Pretty(s.json()))
	} else {
		for _, line := range s.lines() {
			outln(line)
		}
	}
	if s.failed() {
		return &output.Exit{Code: 1}
	}
	return nil
}

// syncSkills brings the agents' copies of treg's skills to the ones this binary carries. Each copy
// stands alone: one that cannot be written leaves the others done. It prints nothing.
func (e *Env) syncSkills(o syncOptions) *skillSync {
	s := e.newSkillSync(o)
	bases, _ := agents.Targets("", "", !o.project, o.allAgents)
	inUse := s.tregInUse()
	text := skills.Main().Text(s.base)
	if !o.project { // a project's copy is shared with people who have their own limit
		text = skills.WithLimit(text, e.Cfg.AskAboveUSD())
	}
	for _, b := range bases {
		s.treg(b, text, inUse)
	}
	s.optional(bases)
	saveSkillLedger(s.ledger)
	s.record(e.Cfg.Channel)
	return s
}

// syncLimit writes the user's spending threshold into every treg skill this CLI installed. It adds no
// copy and leaves one from elsewhere alone: a store's edition has its own setup and reporting rules.
func (e *Env) syncLimit() *skillSync {
	s := e.newSkillSync(syncOptions{trigger: triggerUpdate})
	bases, _ := agents.Targets("", "", true, false)
	for _, b := range bases {
		path := filepath.Join(b, "treg", "SKILL.md")
		if _, recorded := s.ledger[agents.Resolve(path)]; !recorded && agents.Exists(path) {
			s.copies = append(s.copies, skillCopy{skill: "treg", path: path, readers: readers(b), state: copyKept})
			continue
		}
		s.put("treg", b, skills.WithLimit(skills.Main().Text(s.base), e.Cfg.AskAboveUSD()), false, true)
	}
	saveSkillLedger(s.ledger)
	return s
}

func (e *Env) newSkillSync(o syncOptions) *skillSync {
	return &skillSync{syncOptions: o, base: strings.TrimRight(e.Registry(), "/"), ledger: loadSkillLedger()}
}

// tregInUse: some copy of the treg skill that treg wrote is still there.
func (s *skillSync) tregInUse() bool {
	for path := range s.ledger {
		if filepath.Base(filepath.Dir(path)) == "treg" && agents.Exists(path) {
			return true
		}
	}
	return false
}

func (s *skillSync) treg(base, text string, inUse bool) {
	path := filepath.Join(base, "treg", "SKILL.md")
	_, recorded := s.ledger[agents.Resolve(path)]
	_, linked := s.ledger[path]
	create := !s.refresh() || (inUse && !recorded && !linked)
	if !s.put("treg", base, text, create, true) {
		return
	}
	// The skill once installed as "tools-registry"; a leftover copy would load as a duplicate.
	legacy := filepath.Join(base, "tools-registry")
	if entries, err := os.ReadDir(legacy); err == nil && len(entries) == 1 && entries[0].Name() == "SKILL.md" {
		if os.Remove(filepath.Join(legacy, "SKILL.md")) == nil && os.Remove(legacy) == nil {
			s.notes = append(s.notes, "  Removed the old tools-registry skill folder, renamed to treg")
		}
	}
}

// optional installs the skills --skills names and updates those already there.
func (s *skillSync) optional(bases []string) {
	asked := map[string]bool{}
	for name := range strings.SplitSeq(s.skills, ",") {
		if name = strings.ToLower(strings.TrimSpace(name)); name != "" && name != "treg" {
			asked[name] = true
		}
	}
	all := asked["all"]
	delete(asked, "all")
	for _, name := range slices.Sorted(maps.Keys(asked)) {
		if _, ok := skills.Named(name); !ok {
			s.unknown = append(s.unknown, name)
		}
	}
	for _, o := range skills.Optional() {
		want := all || asked[o.Name]
		found := false
		for _, b := range bases {
			if want || s.ours(filepath.Join(b, o.Name, "SKILL.md"), o.Name) {
				found = true
				s.put(o.Name, b, o.Text(s.base), want, s.force && want)
			}
		}
		if !found {
			s.available = append(s.available, o)
		}
	}
}

// ours: the copy at path is one treg wrote, edited since or not, or one from this registry that
// another tool put there (`npx skills add`): it names this skill and links this registry.
func (s *skillSync) ours(path, name string) bool {
	raw, err := os.ReadFile(path)
	if err != nil {
		return false
	}
	if _, ok := s.ledger[agents.Resolve(path)]; ok {
		return true
	}
	return s.fromRegistry(string(raw), name)
}

func (s *skillSync) fromRegistry(text, name string) bool {
	namesIt := regexp.MustCompile(`(?m)^name:\s*` + regexp.QuoteMeta(name) + `\s*$`).MatchString(agents.UniversalNewlines(text))
	return namesIt && strings.Contains(text, s.base+"/")
}

// put brings one copy to text and records what became of it, reporting whether it now holds text.
// A missing copy is written only with create.
func (s *skillSync) put(name, base, text string, create, takeOver bool) bool {
	c := skillCopy{skill: name, path: filepath.Join(base, name, "SKILL.md"), readers: readers(base)}
	raw, err := os.ReadFile(c.path)
	switch {
	case !errors.Is(err, fs.ErrNotExist):
		if err == nil {
			err = s.replace(&c, raw, text, takeOver)
		}
	case !create:
		return false
	default:
		c.state = copyInstalled
		err = writeSkill(c.path, text, s.ledger)
	}
	if err != nil {
		c.state, c.err = copyFailed, err
	}
	s.copies = append(s.copies, c)
	return c.state != copyFailed && c.state != copyKept
}

// replace: the ledger holds the hash of what treg last wrote, so a copy that still matches it was
// never edited. Any other is saved first. A skill of the same name that treg never wrote and that
// does not come from this registry is someone else's, replaced only with takeOver.
func (s *skillSync) replace(c *skillCopy, raw []byte, text string, takeOver bool) error {
	have := agents.UniversalNewlines(string(raw))
	key := agents.Resolve(c.path)
	sum, recorded := s.ledger[key]
	if have == agents.UniversalNewlines(text) {
		c.state = copyCurrent
		remember(s.ledger, c.path, text)
		return nil
	}
	if sum != skillSHA(have) {
		if !takeOver && !recorded && !s.fromRegistry(have, c.skill) {
			c.state = copyKept
			return nil
		}
		var err error
		if c.backup, err = backUpSkill(c.skill, raw); err != nil {
			return err
		}
	}
	c.state = copyUpdated
	return writeSkill(c.path, text, s.ledger)
}

func writeSkill(path, text string, ledger map[string]string) error {
	dir := filepath.Dir(path)
	if brokenLink(filepath.Dir(dir)) {
		return errBrokenLink
	}
	for _, p := range []string{dir, path} {
		if brokenLink(p) {
			if err := os.Remove(p); err != nil {
				return err
			}
		}
	}
	if err := os.MkdirAll(dir, 0o777); err != nil {
		return err
	}
	if err := agents.ReplaceFile(path, text); err != nil {
		return err
	}
	remember(ledger, path, text)
	return nil
}

// remember records what path holds under the file it resolves to and under path itself: once a link
// to a shared copy is removed, only the second still says treg had been there.
func remember(ledger map[string]string, path, text string) {
	ledger[agents.Resolve(path)] = skillSHA(text)
	if abs, err := filepath.Abs(path); err == nil {
		ledger[abs] = skillSHA(text)
	}
}

func brokenLink(path string) bool {
	info, err := os.Lstat(path)
	return err == nil && info.Mode()&fs.ModeSymlink != 0 && !agents.Exists(path)
}

// backUpSkill saves a copy about to be replaced. The name holds its hash, so a copy some other tool
// keeps restoring is saved once.
func backUpSkill(name string, raw []byte) (string, error) {
	dir := config.Sibling("skill-backups")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return "", err
	}
	path := filepath.Join(dir, name+"-"+skillSHA(string(raw))[:12]+".md")
	if agents.Exists(path) {
		return path, nil
	}
	return path, agents.ReplaceFile(path, string(raw))
}

func readers(base string) string {
	if names := agents.Readers(base); len(names) > 0 {
		return strings.Join(names, ", ")
	}
	return homePath(base)
}

func homePath(path string) string {
	if home, err := os.UserHomeDir(); err == nil && strings.HasPrefix(path, home+string(filepath.Separator)) {
		return "~" + path[len(home):]
	}
	return path
}

func (s *skillSync) failed() bool {
	return len(s.unknown) > 0 || slices.ContainsFunc(s.copies, func(c skillCopy) bool { return c.state == copyFailed })
}

// skillNames is the skills seen, treg first.
func (s *skillSync) skillNames() []string {
	var names []string
	for _, c := range s.copies {
		if !slices.Contains(names, c.skill) {
			names = append(names, c.skill)
		}
	}
	return names
}

func (s *skillSync) readersOf(skill string, state copyState) string {
	var out []string
	for _, c := range s.copies {
		if c.skill == skill && c.state == state {
			out = append(out, c.readers)
		}
	}
	return strings.Join(out, ", ")
}

func skillLabel(name string) string {
	if name == "treg" {
		return "treg skill"
	}
	return name
}

func (s *skillSync) lines() []string {
	var out []string
	add := func(format string, a ...any) { out = append(out, fmt.Sprintf(format, a...)) }
	for _, name := range s.skillNames() {
		label := skillLabel(name)
		if who := s.readersOf(name, copyInstalled); who != "" {
			add("✓ %s: %s", label, who)
		}
		if who := s.readersOf(name, copyUpdated); who != "" {
			add("✓ %s: updated in %s", label, who)
			for _, c := range s.copies {
				if c.skill == name && c.backup != "" && c.state == copyUpdated {
					add("  The previous copy for %s was saved to %s", c.readers, homePath(c.backup))
				}
			}
		}
		if who := s.readersOf(name, copyCurrent); who != "" && (name == "treg" || !s.refresh()) {
			add("✓ %s: %s (already current)", label, who)
		}
		if who := s.readersOf(name, copyKept); who != "" {
			add("- %s: kept your own copy in %s", label, who)
			add("  To replace it: treg skill bootstrap --skills %s --force", name)
		}
	}
	out = append(out, s.notes...)
	for _, c := range s.copies {
		if c.state == copyFailed {
			add("✗ %s: %s - cannot write %s (%s)", skillLabel(c.skill), c.readers, homePath(c.path), failureText(c.err))
		}
	}
	if len(s.unknown) > 0 {
		add("✗ Not a skill this treg carries: %s", strings.Join(s.unknown, ", "))
	}
	if s.failed() && len(s.unknown) == 0 {
		add("  To retry: treg skill bootstrap%s", s.retryFlags())
	}
	if len(s.available) > 0 && (len(s.unknown) > 0 || s.trigger == triggerInstall && s.skills == "") {
		names := make([]string, 0, len(s.available))
		for _, o := range s.available {
			names = append(names, o.Name)
		}
		add("More skills: %s (treg skill bootstrap --skills <name>)", strings.Join(names, ", "))
	}
	return out
}

func (s *skillSync) retryFlags() string {
	flags := ""
	if s.allAgents {
		flags += " --all-agents"
	}
	if s.project {
		flags += " --project"
	}
	if s.skills != "" {
		flags += " --skills " + strings.ReplaceAll(s.skills, " ", "")
	}
	if s.force {
		flags += " --force"
	}
	return flags
}

// failureText is why a write failed without the path, which the line already names.
func failureText(err error) string {
	if p, ok := errors.AsType[*fs.PathError](err); ok {
		return p.Err.Error()
	}
	if l, ok := errors.AsType[*os.LinkError](err); ok {
		return l.Err.Error()
	}
	return err.Error()
}

func failureReason(err error) string {
	switch {
	case errors.Is(err, errBrokenLink):
		return "broken_link"
	case errors.Is(err, fs.ErrPermission):
		return "permission"
	case errors.Is(err, syscall.EROFS):
		return "read_only"
	}
	return "other"
}

func (s *skillSync) record(channel string) {
	count := map[copyState]int{}
	backedUp, reason := 0, ""
	var names []string
	for _, c := range s.copies {
		count[c.state]++
		if c.backup != "" && c.state == copyUpdated {
			backedUp++
		}
		if c.state == copyFailed {
			if reason == "" {
				reason = failureReason(c.err)
			}
		} else if !slices.Contains(names, c.skill) {
			names = append(names, c.skill)
		}
	}
	if reason == "" && len(s.unknown) > 0 {
		reason = "unknown_skill"
	}
	outcome := "ok"
	if s.failed() {
		outcome = "partial"
		if len(names) == 0 {
			outcome = "failed"
		}
	}
	telemetry.Skills(map[string]any{"trigger": s.trigger, "outcome": outcome, "reason": reason,
		"cli_version": buildinfo.Version, "skills": strings.Join(names, ","), "backed_up": backedUp,
		"installed": count[copyInstalled], "updated": count[copyUpdated], "current": count[copyCurrent],
		"kept": count[copyKept], "failed": count[copyFailed]}, channel)
}

func (s *skillSync) json() *ojson.Object {
	done, failed, skipped, backups, failures, available := []string{}, []string{}, []string{}, []string{}, []any{}, []any{}
	locations := 0
	for _, c := range s.copies {
		switch c.state {
		case copyFailed:
			if !slices.Contains(failed, c.skill) {
				failed = append(failed, c.skill)
			}
			failures = append(failures, ojson.Ordered("skill", c.skill, "path", c.path, "reason", failureText(c.err)))
		case copyKept:
			skipped = append(skipped, c.path)
		default:
			if !slices.Contains(done, c.skill) {
				done = append(done, c.skill)
			}
			if c.skill == "treg" {
				locations++
			}
			if c.backup != "" {
				backups = append(backups, c.backup)
			}
		}
	}
	for _, o := range s.available {
		available = append(available, ojson.Ordered("name", o.Name, "summary", o.Summary))
	}
	return ojson.Ordered("installed", done, "locations", locations, "unknown", append([]string{}, s.unknown...),
		"failed", failed, "skipped", skipped, "backups", backups, "failures", failures, "available", available)
}
