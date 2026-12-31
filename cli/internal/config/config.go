// Package config reads and writes ~/.treg/config.json in the format the Python CLI uses, so both
// can run against one file during the migration.
package config

import (
	"os"
	"path/filepath"
	"strings"

	"github.com/superdesigndev/treg/cli/internal/ojson"
)

const ProductionBaseURL = "https://treg.to"

// DefaultAskAbove is the threshold the treg skill states, in USD per call.
const DefaultAskAbove = 0.01

// Config is one machine's CLI state. Empty strings are written as JSON null.
type Config struct {
	BaseURL   string
	Token     string
	Email     string
	ActiveOrg string
	Identity  bool
	// Channel is the release channel this binary follows: "stable" (empty) or "beta".
	Channel string
	// NoAutoUpdate turns off background updates for this machine.
	NoAutoUpdate bool
	// NoSkillNotice turns off the notice that a newer skill is ready to install.
	NoSkillNotice bool

	// AskAbove is the price in USD above which the agent is to ask before a call; nil is the default.
	AskAbove *float64
	// Telemetry is the user's answer about sharing usage data; nil, never asked, is no.
	Telemetry *bool

	// file is the config as read, so a save keeps the fields this version does not know, where
	// they were, and a newer writer's additions survive.
	file *ojson.Object
}

// Path is TREG_CONFIG when set, else ~/.treg/config.json.
func Path() string {
	if p := os.Getenv("TREG_CONFIG"); p != "" {
		return ExpandUser(p)
	}
	home, err := os.UserHomeDir()
	if err != nil {
		home = "."
	}
	return filepath.Join(home, ".treg", "config.json")
}

// Sibling is a file beside the config, where the CLI keeps its other state.
func Sibling(name string) string {
	return filepath.Join(filepath.Dir(Path()), name)
}

// ExpandUser is the path with a leading `~` as the home directory.
func ExpandUser(p string) string {
	if p != "~" && !strings.HasPrefix(p, "~/") && !strings.HasPrefix(p, "~"+string(filepath.Separator)) {
		return p
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return p
	}
	return filepath.Join(home, p[1:])
}

// Load never fails: a missing, corrupt or half-written file reads as a fresh config, so it cannot
// brick every command, login and logout included.
func Load() *Config {
	cfg := &Config{BaseURL: ProductionBaseURL, file: ojson.NewObject()}
	raw, err := os.ReadFile(Path())
	if err != nil {
		return cfg
	}
	v, err := ojson.Decode(raw)
	file, ok := v.(*ojson.Object)
	if err != nil || !ok {
		return cfg
	}
	cfg.file = file
	if _, ok := file.Get("base_url"); ok {
		cfg.BaseURL = file.String("base_url")
	}
	cfg.Email = file.String("email")
	cfg.ActiveOrg = file.String("active_org")
	cfg.Channel = file.String("channel")
	cfg.NoAutoUpdate = file.Value("auto_update") == false
	cfg.NoSkillNotice = file.Value("skill_notice") == false
	if n, ok := file.Value("ask_above_usd").(ojson.Number); ok {
		if usd, err := n.Float64(); err == nil && usd >= 0 {
			cfg.AskAbove = &usd
		}
	}
	if on, ok := file.Value("telemetry").(bool); ok {
		cfg.Telemetry = &on
	}
	if orgs, ok := file.Value("orgs").(*ojson.Object); ok {
		// The legacy multi-org format: the active org's token becomes the one bearer.
		active, _ := orgs.Value(cfg.ActiveOrg).(*ojson.Object)
		cfg.Token = active.String("token")
		file.Delete("orgs")
		return cfg
	}
	cfg.Token = file.String("token")
	cfg.Identity = file.Value("identity") == true
	return cfg
}

// Save writes atomically (write, then rename) with mode 0600 in a 0700 directory.
func (c *Config) Save() error {
	path := Path()
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return err
	}
	file := c.file.Copy()
	file.Set("base_url", nullable(c.BaseURL))
	file.Set("token", nullable(c.Token))
	file.Set("email", nullable(c.Email))
	file.Set("active_org", nullable(c.ActiveOrg))
	file.Set("identity", c.Identity)
	file.Delete("admin_token")
	file.Delete("channel")
	if c.Channel != "" {
		file.Set("channel", c.Channel)
	}
	file.Delete("auto_update")
	if c.NoAutoUpdate {
		file.Set("auto_update", false)
	}
	if c.AskAbove != nil {
		file.Set("ask_above_usd", *c.AskAbove)
	}
	if c.Telemetry != nil {
		file.Set("telemetry", *c.Telemetry)
	}
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, []byte(ojson.Pretty(file)), 0o600); err != nil {
		return err
	}
	if err := os.Chmod(tmp, 0o600); err != nil {
		return err
	}
	if err := os.Rename(tmp, path); err != nil {
		return err
	}
	return os.Chmod(path, 0o600)
}

func nullable(s string) any {
	if s == "" {
		return nil
	}
	return s
}

// AskAboveUSD is the threshold in force: the user's own, else the default.
func (c *Config) AskAboveUSD() float64 {
	if c.AskAbove != nil {
		return *c.AskAbove
	}
	return DefaultAskAbove
}
