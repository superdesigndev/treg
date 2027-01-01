package commands

import (
	"bufio"
	"cmp"
	"crypto/rand"
	"encoding/base64"
	"encoding/json/v2"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"strings"
	"time"

	"github.com/cli/browser"
	"github.com/spf13/cobra"

	"github.com/superdesigndev/treg/cli/internal/api"
	"github.com/superdesigndev/treg/cli/internal/buildinfo"
	"github.com/superdesigndev/treg/cli/internal/config"
	"github.com/superdesigndev/treg/cli/internal/ojson"
	"github.com/superdesigndev/treg/cli/internal/output"
	"github.com/superdesigndev/treg/cli/internal/telemetry"
)

func versionCmd(env *Env) *cobra.Command {
	return &cobra.Command{
		Use:   "version",
		Short: "Print the installed treg version.",
		Args:  cobra.NoArgs,
		RunE: func(*cobra.Command, []string) error {
			outln("treg " + buildinfo.Version)
			return nil
		},
	}
}

// answered is a setting as `treg config` shows it: null until the user chose.
func answered[T any](v *T) any {
	if v == nil {
		return nil
	}
	return *v
}

func configCmd(env *Env) *cobra.Command {
	var baseURL, channel, telemetryAnswer string
	var askAbove float64
	var cmd *cobra.Command
	cmd = &cobra.Command{
		Use:   "config",
		Short: "Show or set this machine's settings: registry, spending threshold, telemetry.",
		Example: "  treg config                                    # show current base URL\n" +
			"  treg config --ask-above 0.05                   # the agent asks before a call over $0.05 (0: every paid call)\n" +
			"  treg config --telemetry on                     # share CLI usage data (off unless turned on)\n" +
			"  treg config --base-url https://treg.to",
		Args: cobra.NoArgs,
		RunE: func(*cobra.Command, []string) error {
			cfg := env.Cfg
			if channel != "" && channel != "stable" && channel != "beta" {
				return output.Fail("treg: --channel is stable or beta")
			}
			setAskAbove := cmd.Flags().Changed("ask-above")
			if setAskAbove && !(askAbove >= 0 && askAbove <= 1_000_000) {
				return output.Fail("treg: --ask-above is a price in USD, 0 or more")
			}
			if telemetryAnswer != "" {
				if err := choice("--telemetry", telemetryAnswer, "on", "off"); err != nil {
					return err
				}
			}
			if baseURL != "" || channel != "" || setAskAbove || telemetryAnswer != "" {
				if baseURL != "" {
					cfg.BaseURL = baseURL
				}
				if channel != "" {
					cfg.Channel = channel
				}
				if setAskAbove {
					cfg.AskAbove = &askAbove
				}
				if telemetryAnswer != "" {
					on := telemetryAnswer == "on"
					cfg.Telemetry = &on
				}
				if err := env.Save(); err != nil {
					return err
				}
				switch telemetryAnswer {
				case "on":
					telemetry.Discard()
				case "off":
					telemetry.Forget()
				}
			}
			view := ojson.Ordered("base_url", cfg.BaseURL, "email", nullable(cfg.Email),
				"active_org", nullable(cfg.ActiveOrg), "logged_in", cfg.Token != "",
				"ask_above_usd", answered(cfg.AskAbove), "telemetry", answered(cfg.Telemetry))
			if cfg.Channel != "" {
				view.Set("channel", cfg.Channel)
			}
			env.Out.ShowJSON(view)
			if setAskAbove {
				s := env.syncLimit()
				for _, line := range s.lines() {
					errln(line)
				}
				if s.failed() {
					return &output.Exit{Code: 1}
				}
			}
			return nil
		},
	}
	cmd.Flags().StringVar(&baseURL, "base-url", "", "point the CLI at this registry URL")
	cmd.Flags().Float64Var(&askAbove, "ask-above", config.DefaultAskAbove, "price in USD above which your agent asks before a call; 0 asks before every paid call")
	cmd.Flags().StringVar(&telemetryAnswer, "telemetry", "", "share CLI usage data with treg: on or off (default off)")
	cmd.Flags().StringVar(&channel, "channel", "", "the release channel `treg update` follows: stable or beta")
	return cmd
}

func logoutCmd(env *Env) *cobra.Command {
	return &cobra.Command{
		Use:   "logout",
		Short: "Clear the stored credentials for this machine.",
		Args:  cobra.NoArgs,
		RunE: func(*cobra.Command, []string) error {
			cfg := env.Cfg
			env.clearOverride()
			cfg.Token, cfg.Email, cfg.ActiveOrg, cfg.Identity = "", "", "", false
			if err := env.Save(); err != nil {
				return err
			}
			outln("Logged out.")
			return nil
		},
	}
}

type accountIdentity struct {
	Email        string `json:"email"`
	OrgID        int64  `json:"org_id"`
	Org          string `json:"org"`
	PreviousSlug string `json:"previous_slug"`
	Role         string `json:"role"`
}

func (e *Env) identity(c *api.Client, receipt bool) (*accountIdentity, error) {
	me, err := e.do(c, api.Request{Path: "/auth/me"})
	if err != nil {
		return nil, err
	}
	if receipt && (me.Status == 401 || me.Status == 403) {
		return nil, e.receiptAuthError(me)
	}
	if me.Status == 401 {
		if refusal := tokenRefused(me); refusal != nil {
			return nil, refusal.activeKeyError("")
		}
		return nil, output.Fail("treg: not signed in, or this token is invalid/expired.\n  Sign in:  treg login")
	}
	if me.Status != 200 {
		reason := cmp.Or(responseObject(me).String("detail"), clip(string(me.Body), 120))
		return nil, output.Fail("treg: /auth/me failed (HTTP %d): %s", me.Status, reason)
	}
	var who accountIdentity
	if json.Unmarshal(me.Body, &who) != nil || (who.Email == "" && who.Org == "") {
		return nil, output.Fail("treg: invalid response from /auth/me (%s)", cmp.Or(responseObject(me).String("detail"), "missing identity"))
	}
	return &who, nil
}

func whoamiCmd(env *Env) *cobra.Command {
	return &cobra.Command{
		Use:   "whoami",
		Short: "Who this CLI acts as: your account, the active team and your role, the server.",
		Args:  cobra.NoArgs,
		RunE: func(*cobra.Command, []string) error {
			c := env.Client()
			who := env.verified
			if who == nil {
				var err error
				who, err = env.identity(c, false)
				if err != nil {
					return err
				}
			}
			if who.Org == "" {
				rows, err := env.orgRows(c, true)
				if err != nil {
					return err
				}
				if who.OrgID != 0 {
					for _, row := range rows {
						if row.OrgID == who.OrgID {
							who.Org, who.Role = row.Slug, cmp.Or(who.Role, row.Role)
							break
						}
					}
				} else if active := env.pickOrg(rows); active != nil {
					who.Org, who.Role = active.Slug, active.Role
				}
			}
			if env.JSON {
				env.Out.ShowJSON(ojson.Ordered("email", nullable(who.Email), "team", nullable(who.Org),
					"role", nullable(who.Role), "registry", env.Registry()))
				return nil
			}
			team := cmp.Or(who.Org, "-")
			if who.Role != "" {
				team = fmt.Sprintf("%s  (%s)", team, who.Role)
			}
			env.kv("email", cmp.Or(who.Email, "-"))
			env.kv("team", team)
			env.kv("server", env.Registry())
			return nil
		},
	}
}

// kv is one aligned `name value` line.
func (e *Env) kv(k, v string) {
	p := e.Colors()
	if len(k) >= 7 {
		outf("  %s%-7s%s %s\n", p.Muted, k, p.Reset, v)
	} else {
		outf("  %s%-7s%s%s\n", p.Muted, k, p.Reset, v)
	}
}

func loginCmd(env *Env) *cobra.Command {
	var token, setupCode, email, ref, source string
	var github, replace bool
	cmd := &cobra.Command{
		Use:   "login",
		Short: "Sign in. Opens the browser sign-in page; --email for a terminal-only code; --token for agents/CI.",
		Example: "  treg login                                     # browser (reuses a dashboard session, or GitHub/Google/email)\n" +
			"  treg login --email you@company.com             # emailed 6-digit code\n" +
			"  treg login --github                            # GitHub sign-in from the terminal, no treg page\n" +
			"  treg login --token <per-org-token>             # non-interactive (agents/CI)\n" +
			"  treg login --ref jane                          # an affiliate partner's code for your new team",
		Args: cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			code, err := refFlag(ref, cmd.Flags().Changed("ref"))
			if err != nil {
				return err
			}
			if code != "" {
				if err := rememberRef(code); err != nil {
					return err
				}
			}
			if cmd.Flags().Changed("code") {
				return env.loginWithSetupCode(setupCode, replace)
			}
			if token != "" {
				return env.loginWithToken(token)
			}
			if github {
				return env.loginWithGitHub(source)
			}
			if email != "" {
				done, err := env.loginWithEmail(email)
				if done || err != nil {
					return err
				}
			}
			return env.loginInBrowser()
		},
	}
	cmd.Flags().StringVar(&token, "token", "", "a per-org token (agents/CI) instead of the browser/email flow")
	cmd.Flags().StringVar(&setupCode, "code", "", "a one-time setup code copied from the dashboard")
	cmd.Flags().BoolVar(&replace, "replace", false, "with --code: replace a sign-in that belongs to another account")
	cmd.Flags().StringVar(&email, "email", "", "sign in with a one-time code emailed to this address")
	cmd.Flags().BoolVar(&github, "github", false, "sign in with GitHub: type a code at github.com/login/device")
	cmd.Flags().StringVar(&source, "source", "", "the tool that started this sign-in (e.g. last30days); creates a first team if you have none")
	cmd.Flags().StringVar(&ref, "ref", "", "an affiliate partner's code for the team you create next; "+
		"also read from TREG_REF")
	for _, other := range []string{"token", "email", "github"} {
		cmd.MarkFlagsMutuallyExclusive("code", other)
	}
	return cmd
}

type keyFailure struct {
	status int
	detail string
	hint   string
}

func tokenRefused(r *api.Response) *keyFailure {
	if r.Status != http.StatusUnauthorized {
		return nil
	}
	body := responseObject(r)
	detail, hint := body.String("detail"), body.String("hint")
	switch r.Header.Get("X-Treg-Error-Code") {
	case "disabled_key":
		detail = "disabled key"
	case "revoked_key":
		detail = "revoked key"
	}
	switch detail {
	case "disabled key":
		hint = cmp.Or(hint, "A team admin can enable it in Team > API Keys. Run `treg login` to pick another team.")
	case "revoked key":
		hint = cmp.Or(hint, "Run `treg login` or use a current key.")
	default:
		return nil
	}
	return &keyFailure{status: r.Status, detail: detail, hint: hint}
}

func (f *keyFailure) advice() string {
	if f.hint == "" {
		return ""
	}
	return "\n  " + f.hint
}

func (f *keyFailure) activeKeyError(note string) error {
	key := "active saved key"
	if os.Getenv("TREG_TOKEN") != "" {
		key = "TREG_TOKEN (overrides your saved login)"
	}
	return output.Fail("treg: %s was refused: %s.%s%s", key, f.detail, note, f.advice())
}

func (e *Env) clearOverride() {
	e.OrgOverride, e.once, e.verified = "", teamKey{}, nil
}

func (e *Env) saveLogin(cfg config.Config) error {
	if err := cfg.Save(); err != nil {
		return output.Fail("treg: could not save %s: %v", config.Path(), err)
	}
	e.clearOverride()
	*e.Cfg = cfg
	settleRef(e.Cfg)
	return nil
}

func (e *Env) loginWithToken(token string) error {
	c := api.New(e.Registry(), token, "", e.JSON)
	who, err := c.Do(api.Request{Path: "/auth/me"})
	if err != nil {
		return output.Fail("Could not reach %s to verify the token: %v", e.Registry(), err)
	}
	if who.Status == 401 {
		if refusal := tokenRefused(who); refusal != nil {
			return output.Fail("That token was rejected (401 %s). Saved login unchanged.\n  %s", refusal.detail, refusal.hint)
		}
		return output.Fail("That token was rejected (401 invalid token). It's expired or from a different " +
			"server - copy a fresh one from the dashboard ('API token' / the Access instruction).")
	}
	if who.Status != 200 {
		return output.Fail("Token check failed (%d): %s", who.Status, clip(string(who.Body), 120))
	}
	var me map[string]any
	if json.Unmarshal(who.Body, &me) != nil || me == nil {
		return output.Fail("Token check failed: invalid response. Saved login unchanged.")
	}
	cfg := *e.Cfg
	scope := tokenClaim(token, "scp")
	cfg.Token, cfg.Email, cfg.ActiveOrg = token, str(me["email"]), str(me["org"])
	cfg.Identity = scope == "team" || scope == "bootstrap"
	if cfg.ActiveOrg == "" {
		team, err := loginOrg(c, "")
		if err != nil {
			return err
		}
		cfg.ActiveOrg = team.Slug
	}
	if scope == "bootstrap" && cfg.ActiveOrg != "" {
		return output.Fail("This temporary login token cannot access team resources. Saved login unchanged. Run `treg login` and pick a team.")
	}
	if err := e.saveLogin(cfg); err != nil {
		return err
	}
	if cfg.ActiveOrg != "" {
		outln("✓ Token saved. Active org: " + cfg.ActiveOrg)
	} else {
		outln("✓ Token saved, but you're not in a team yet. Create one with " +
			"`treg org create \"Your Team\"` or accept an invite, then retry.")
	}
	return nil
}

// loginWithSetupCode trades a dashboard setup code for the team's Default key. The code works once,
// so everything that can fail on this machine is checked before it is sent.
func (e *Env) loginWithSetupCode(code string, replace bool) error {
	if os.Getenv("TREG_TOKEN") != "" {
		return output.Fail("TREG_TOKEN is set and overrides the saved login. Unset it, then run this again. The setup code was not used.")
	}
	if err := e.Cfg.Save(); err != nil {
		return output.Fail("treg: could not save %s: %v. The setup code was not used.", config.Path(), err)
	}
	body := map[string]string{"code": code}
	savedAs := cmp.Or(e.Cfg.Email, "an unknown account")
	if e.Cfg.Token != "" && !replace {
		body["signed_in_as"] = savedAs
	}
	r, err := e.AnonymousClient().Do(api.Request{Method: "POST", Path: "/auth/setup-code/exchange",
		Body: ojson.Compact(body), Header: jsonHeader})
	if err != nil {
		e.Note("error", api.FailureKind(err))
		return output.Fail("Could not reach %s: %s. Saved login unchanged.\n  Run this again. If the code is then refused, copy a new one from the dashboard.", e.Registry(), transportReason(err))
	}
	if r.Status != http.StatusOK {
		problem := cmp.Or(responseObject(r).String("detail"), fmt.Sprintf("The registry returned %d.", r.Status))
		switch kind := r.Header.Get("X-Treg-Error-Code"); {
		case kind == "other_account":
			problem += fmt.Sprintf("\n  Signed in as %s. To switch accounts, run: treg login --code <code> --replace", savedAs)
		case kind == "invalid_setup_code" && e.Cfg.Token != "" && e.Cfg.ActiveOrg != "":
			problem += fmt.Sprintf("\n  This machine has a saved login: %s, team %s. If `treg whoami` works, no new code is needed.", savedAs, e.Cfg.ActiveOrg)
		}
		return output.Fail("%s", problem)
	}
	var login loginResult
	if json.Unmarshal(r.Body, &login) != nil || login.Token == "" || login.ActiveOrg == "" {
		return output.Fail("Invalid sign-in response. Saved login unchanged.")
	}
	cfg := *e.Cfg
	cfg.Token, cfg.Email, cfg.ActiveOrg, cfg.Identity = login.Token, login.Email, login.ActiveOrg, true
	if err := e.saveLogin(cfg); err != nil {
		return err
	}
	outln(loggedIn(cfg.Email, cfg.ActiveOrg))
	return nil
}

// loginWithEmail runs the emailed-code sign-in. It reports done=false when the registry asks for a
// browser check, which a terminal cannot pass, so the browser handshake finishes the sign-in.
func (e *Env) loginWithEmail(email string) (bool, error) {
	c := e.AnonymousClient()
	start, err := e.do(c, api.Request{Method: "POST", Path: "/auth/email/start",
		Body: ojson.Compact(map[string]string{"email": email}), Header: jsonHeader})
	if err != nil {
		return true, err
	}
	if start.Status == 400 && start.Header.Get("X-Treg-Captcha") == "required" {
		outln("This server only emails sign-in codes to a browser. Continuing in the browser…")
		return false, nil
	}
	if start.Status >= 400 {
		return true, e.Out.Show(start)
	}
	var d map[string]any
	_ = json.Unmarshal(start.Body, &d)
	if code := str(d["dev_code"]); code != "" {
		outln("(dev) your code is: " + code)
	} else {
		outln("We sent a 6-digit code to " + email + ".")
	}
	outf("Enter code: ")
	line, _ := bufio.NewReader(os.Stdin).ReadString('\n')
	verify, err := e.do(c, api.Request{Method: "POST", Path: "/auth/email/verify",
		Body: ojson.Compact(map[string]string{"email": email, "code": strings.TrimSpace(line)}), Header: jsonHeader})
	if err != nil {
		return true, err
	}
	if verify.Status >= 400 {
		return true, e.Out.Show(verify)
	}
	var login loginResult
	if verify.Status != 200 || json.Unmarshal(verify.Body, &login) != nil || login.Token == "" {
		return true, output.Fail("Invalid sign-in response. Saved login unchanged.")
	}
	return true, e.finishLogin(login, verify.Cookies, "", false)
}

// loginWithGitHub runs GitHub's device flow: the person types a short code on github.com and the
// terminal is signed in, with no treg page in between.
func (e *Env) loginWithGitHub(source string) error {
	c := e.AnonymousClient()
	start, err := e.do(c, api.Request{Method: "POST", Path: "/auth/github/device/start",
		Body: ojson.Compact(map[string]string{"source": source}), Header: jsonHeader})
	if err != nil {
		return err
	}
	if start.Status >= 400 {
		return e.Out.Show(start)
	}
	var d map[string]any
	_ = json.Unmarshal(start.Body, &d)
	lid, uri := str(d["login_id"]), str(d["verification_uri"])
	interval, _ := d["interval"].(float64)
	expires, _ := d["expires_in"].(float64)
	p := e.Colors()
	outf("Open %s and enter this code:  %s%s%s%s\n\n", uri, p.Bold, p.Teal, str(d["user_code"]), p.Reset)
	outln("Waiting for GitHub…")
	browser.Stdout, browser.Stderr = nil, nil
	_ = openURL(uri)
	wait := max(time.Duration(interval)*time.Second, githubMinPoll)
	for deadline := time.Now().Add(time.Duration(max(expires, 60)) * time.Second); time.Now().Before(deadline); {
		time.Sleep(wait)
		poll, err := c.Do(api.Request{Method: "POST", Path: "/auth/github/device/poll",
			Body: ojson.Compact(map[string]string{"login_id": lid}), Header: jsonHeader})
		if err != nil || poll.Status >= 500 {
			continue
		}
		if poll.Status >= 400 {
			return e.Out.Show(poll)
		}
		var login loginResult
		if poll.Status != 200 || json.Unmarshal(poll.Body, &login) != nil {
			continue
		}
		if login.Interval > 0 {
			wait = time.Duration(login.Interval) * time.Second
		}
		if login.Token == "" {
			continue
		}
		return e.finishLogin(login, poll.Cookies, source, false)
	}
	return output.Fail("Login timed out - run `treg login --github` again.")
}

var openURL = browser.OpenURL
var browserPollInterval = time.Second
var browserNow = time.Now
var browserSleep = time.Sleep

// githubMinPoll is the shortest wait between device-flow polls; GitHub asks for at least 5s.
var githubMinPoll = 5 * time.Second

// firstTeamName is the name a tool-started sign-in falls back to when the registry refuses the
// one taken from the email, as it does a name that reads as a catalog provider.
const firstTeamName = "My team"

// teamNameFor names the first team of a person a tool signed up, after their email.
func teamNameFor(email string) string {
	local, _, _ := strings.Cut(email, "@")
	local, _, _ = strings.Cut(local, "+")
	return cmp.Or(local, firstTeamName)
}

// createFirstTeam creates the first team of a person a tool signed up, best effort: a refused
// name is retried once as firstTeamName, and any failure leaves the identity token as it was.
func (e *Env) createFirstTeam(c *api.Client, name string) {
	r, err := e.createTeam(c, name, "", true)
	if err == nil && r.Status >= 400 && r.Status < 500 && name != firstTeamName {
		_, _ = e.createTeam(c, firstTeamName, "", true)
	}
}

// loggedIn is the line a sign-in ends with; without a team it says how to get one, as a token
// sign-in does.
func loggedIn(email, org string) string {
	who := "✓ Logged in"
	if email != "" {
		who += " as " + email
	}
	if org == "" {
		return who + ". You're not in a team yet: create one with `treg org create \"Your Team\"` or accept an invite."
	}
	return who + ". Active org: " + org
}

var adLinkShape = regexp.MustCompile(`^[a-z0-9]{6}$`)

func (e *Env) loginInBrowser() error {
	base := strings.TrimRight(e.Registry(), "/")
	c := e.AnonymousClient()
	// The registry mints the login id and a short pairing code; the person types the code from this
	// terminal on the sign-in page, so a login someone else started cannot be approved into a token
	// for them. A registry too old for /start gets a locally minted id.
	var lid, code string
	ttl := 10 * time.Minute
	start, startErr := c.Do(api.Request{Method: "POST", Path: "/auth/cli/start"})
	if startErr == nil && start.Status == 200 {
		var j map[string]any
		_ = json.Unmarshal(start.Body, &j)
		lid, code = str(j["login_id"]), str(j["code"])
		if seconds, ok := j["expires_in"].(float64); ok && seconds >= 0 {
			ttl = time.Duration(seconds * float64(time.Second))
		}
	}
	if lid == "" {
		lid = randomURLSafe(18)
	}
	if startErr != nil && isLoopback(base) {
		return output.Fail("Cannot reach %s - is a local treg server running?\n"+
			"  If you meant to use the production registry, run:\n"+
			"    treg config --base-url %s\n"+
			"  then retry `treg login`.\n"+
			"  (error: %v)", base, config.ProductionBaseURL, startErr)
	}
	started := browserNow()
	deadline := started.Add(ttl)
	ad := pendingAdLink()
	loginURL := base + "/login?cli=" + lid
	if ad != "" {
		loginURL += "&ad=" + ad
	}
	if ref := pendingRef(); ref != "" {
		loginURL += "&ref=" + ref
	}
	outf("Opening your browser to sign in…\nIf it doesn't open, visit:\n  %s\n\n", loginURL)
	if code != "" {
		p := e.Colors()
		outf("  Type this code on the sign-in page:  %s%s%s%s\n\n", p.Bold, p.Teal, code, p.Reset)
	}
	outln("Waiting for authorization…")
	browser.Stdout, browser.Stderr = nil, nil
	_ = openURL(loginURL)
	for now := browserNow(); now.Before(deadline); now = browserNow() {
		wait := browserPollInterval
		if now.Sub(started) >= 3*time.Minute {
			wait *= 3
		}
		browserSleep(min(wait, deadline.Sub(now)))
		remaining := deadline.Sub(browserNow())
		if remaining <= 0 {
			break
		}
		poll, err := c.WithTimeout(remaining).Do(api.Request{Path: "/auth/cli/poll", Query: [][2]string{{"login_id", lid}}})
		if err != nil {
			continue
		}
		var login loginResult
		if poll.Status != 200 || json.Unmarshal(poll.Body, &login) != nil || login.Token == "" {
			continue
		}
		if err := e.finishLogin(login, nil, "", true); err != nil {
			return err
		}
		if ad != "" {
			_ = os.Remove(config.Sibling("ad-link"))
		}
		return nil
	}
	return output.Fail("Login timed out - run `treg login` again.")
}

func pendingAdLink() string {
	raw, err := os.ReadFile(config.Sibling("ad-link"))
	if err != nil {
		return ""
	}
	v := strings.TrimSpace(string(raw))
	if !adLinkShape.MatchString(v) {
		return ""
	}
	return v
}

type loginResult struct {
	Token     string  `json:"token"`
	Email     string  `json:"email"`
	ActiveOrg string  `json:"active_org"`
	Interval  float64 `json:"interval"`
}

type loginTeam struct {
	Slug        string `json:"slug"`
	ID          int64  `json:"org_id"`
	Active      bool   `json:"active"`
	Suspended   bool   `json:"suspended"`
	SSORequired bool   `json:"sso_required"`
}

func loginOrg(c *api.Client, target string) (loginTeam, error) {
	r, err := c.Do(api.Request{Path: "/orgs"})
	if err != nil {
		return loginTeam{}, output.Fail("Could not list teams: %s. Saved login unchanged.", transportReason(err))
	}
	if refusal := tokenRefused(r); refusal != nil {
		return loginTeam{}, output.Fail("Could not list teams: %s. Saved login unchanged.\n  %s", refusal.detail, refusal.hint)
	}
	if r.Status != 200 {
		return loginTeam{}, output.Fail("Could not list teams (HTTP %d): %s. Saved login unchanged.", r.Status, responseObject(r).String("detail"))
	}
	var teams []loginTeam
	if json.Unmarshal(r.Body, &teams) != nil || teams == nil {
		return loginTeam{}, output.Fail("Invalid team list. Saved login unchanged.")
	}
	claimed := tokenClaim(c.Token, "org")
	var chosen loginTeam
	for _, team := range teams {
		if team.Slug == "" {
			return loginTeam{}, output.Fail("Invalid team list. Saved login unchanged.")
		}
		if target != "" {
			if team.Slug != target {
				continue
			}
			if team.Suspended {
				return loginTeam{}, output.Fail("Team %s is suspended. Saved login unchanged.", quote(target))
			}
			if team.SSORequired {
				return loginTeam{}, output.Fail("Sign in through %s's SSO. Saved login unchanged.", quote(target))
			}
			return team, nil
		}
		if team.Active {
			return team, nil
		}
		if chosen.Slug == "" || team.Slug == claimed {
			chosen = team
		}
	}
	if target != "" {
		return loginTeam{}, output.Fail("Team %s is not available to this account. Saved login unchanged.", quote(target))
	}
	return chosen, nil
}

func (e *Env) finishLogin(login loginResult, cookies []*http.Cookie, source string, browser bool) error {
	cfg := *e.Cfg
	cfg.Token, cfg.Email, cfg.Identity, cfg.ActiveOrg = login.Token, login.Email, true, ""
	c := api.New(e.Registry(), login.Token, "", e.JSON)
	var team loginTeam
	claimed := tokenClaim(login.Token, "org")
	if browser {
		cfg.ActiveOrg = login.ActiveOrg
		approved := cmp.Or(login.ActiveOrg, claimed)
		if approved != "" && ((claimed != "" && claimed != approved) || (e.OrgOverride != "" && e.OrgOverride != approved)) {
			return output.Fail("Browser approved a different team (%s). Saved login unchanged.", quote(approved))
		}
	}
	if cfg.ActiveOrg == "" {
		var err error
		team, err = loginOrg(c, e.OrgOverride)
		if err != nil {
			return err
		}
		cfg.ActiveOrg = team.Slug
	}
	pinned := browser && login.ActiveOrg != "" && tokenClaim(login.Token, "scp") == "team" && claimed == login.ActiveOrg
	if cfg.ActiveOrg != "" && !pinned {
		exchange := c
		if !browser {
			exchange = e.AnonymousClient()
		}
		key, failure := defaultTokenForOrg(exchange, cfg.ActiveOrg, cookies)
		if failure == nil {
			if key.org != cfg.ActiveOrg {
				return output.Fail("The registry did not return the Default key for %s. Saved login unchanged. Run `treg login` again.", quote(cfg.ActiveOrg))
			}
			cfg.Token = key.token
		} else if !browser || failure.status != http.StatusNotFound {
			hint := failure.hint
			if !strings.Contains(hint, "treg login") {
				hint = strings.TrimSpace("Run `treg login` to sign in through the browser or pick another team.\n  " + hint)
			}
			if failure.detail == "disabled key" && !strings.Contains(hint, "/app#orgs/keys") {
				hint += "\n  " + strings.TrimRight(c.BaseURL, "/") + "/app#orgs/keys"
			}
			return output.Fail("Could not sign in to %s: %s. Saved login unchanged.\n  %s",
				quote(cfg.ActiveOrg), failure.detail, hint)
		}
	}
	// The team list and key exchange can both succeed for a suspended team.
	// This read enforces membership for every role, including viewers.
	if e.OrgOverride != "" && team.ID > 0 {
		member := api.New(e.Registry(), cfg.Token, cfg.ActiveOrg, e.JSON)
		r, err := e.do(member, api.Request{Path: fmt.Sprintf("/orgs/%d/settings", team.ID)})
		if err != nil {
			return err
		}
		if r.Status != 200 {
			return output.Fail("Could not sign in to %s (HTTP %d): %s. Saved login unchanged.", quote(team.Slug), r.Status, responseObject(r).String("detail"))
		}
	}
	if err := e.saveLogin(cfg); err != nil {
		return err
	}
	if cfg.ActiveOrg == "" && source != "" {
		e.createFirstTeam(c, teamNameFor(cfg.Email))
	}
	outln(loggedIn(e.Cfg.Email, e.Cfg.ActiveOrg))
	return nil
}

// defaultTokenForOrg fetches one team's active Default key without changing the config.
func defaultTokenForOrg(c *api.Client, org string, session []*http.Cookie) (teamKey, *keyFailure) {
	r, err := c.Do(api.Request{Path: "/auth/cli-token", Header: [][2]string{{"X-Treg-Org", org}}, Cookies: session})
	if err != nil {
		return teamKey{}, &keyFailure{detail: "could not reach the registry"}
	}
	if refusal := tokenRefused(r); refusal != nil {
		return teamKey{}, refusal
	}
	data := responseObject(r)
	state := data.String("default_key_state")
	if (r.Status == 200 || r.Status == 409) && state == "disabled" {
		return teamKey{}, &keyFailure{status: r.Status, detail: cmp.Or(data.String("detail"), "this team's Default key is disabled"),
			hint: "A team admin can enable it in Team > API Keys: " + strings.TrimRight(c.BaseURL, "/") + "/app#orgs/keys"}
	}
	if r.Status != 200 {
		detail := cmp.Or(data.String("detail"), fmt.Sprintf("the registry returned %d", r.Status))
		return teamKey{}, &keyFailure{status: r.Status, detail: detail}
	}
	if state := data.Value("default_key_state"); state != nil && state != "active" {
		return teamKey{}, &keyFailure{status: r.Status, detail: fmt.Sprintf("this team's Default key is %v", state)}
	}
	key := teamKey{data.String("token"), data.String("org")}
	claim := tokenClaim(key.token, "org")
	if key.org == "" || key.token == "" || (claim != "" && claim != key.org) || tokenClaim(key.token, "scp") == "bootstrap" {
		return teamKey{}, &keyFailure{status: r.Status, detail: "the registry did not return this team's Default key"}
	}
	return key, nil
}

// tokenClaim reads one claim from a signed token's payload without verifying it: it only picks a
// local default, and the registry authorizes every call.
func tokenClaim(token, claim string) string {
	payload, _, _ := strings.Cut(token, ".")
	raw, err := base64.RawURLEncoding.DecodeString(strings.TrimRight(payload, "="))
	if err != nil {
		return ""
	}
	var claims map[string]any
	if json.Unmarshal(raw, &claims) != nil {
		return ""
	}
	return str(claims[claim])
}

func isLoopback(raw string) bool {
	u, err := url.Parse(raw)
	if err != nil {
		return false
	}
	h := u.Hostname()
	return h == "localhost" || h == "127.0.0.1" || h == "::1" || strings.HasPrefix(h, "127.")
}

func randomURLSafe(n int) string {
	b := make([]byte, n)
	_, _ = rand.Read(b)
	return base64.RawURLEncoding.EncodeToString(b)
}
