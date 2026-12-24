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

func configCmd(env *Env) *cobra.Command {
	var baseURL, channel string
	cmd := &cobra.Command{
		Use:   "config",
		Short: "Show or set the registry this CLI talks to (base URL).",
		Example: "  treg config                                    # show current base URL\n" +
			"  treg config --base-url https://treg.to",
		Args: cobra.NoArgs,
		RunE: func(*cobra.Command, []string) error {
			cfg := env.Cfg
			if channel != "" && channel != "stable" && channel != "beta" {
				return output.Fail("treg: --channel is stable or beta")
			}
			if baseURL != "" || channel != "" {
				if baseURL != "" {
					cfg.BaseURL = baseURL
				}
				if channel != "" {
					cfg.Channel = channel
				}
				if err := env.Save(); err != nil {
					return err
				}
			}
			view := ojson.Ordered("base_url", cfg.BaseURL, "email", nullable(cfg.Email),
				"active_org", nullable(cfg.ActiveOrg), "logged_in", cfg.Token != "")
			if cfg.Channel != "" {
				view.Set("channel", cfg.Channel)
			}
			env.Out.ShowJSON(view)
			return nil
		},
	}
	cmd.Flags().StringVar(&baseURL, "base-url", "", "point the CLI at this registry URL")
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
			cfg.Token, cfg.Email, cfg.ActiveOrg, cfg.Identity = "", "", "", false
			if err := env.Save(); err != nil {
				return err
			}
			outln("Logged out.")
			return nil
		},
	}
}

func whoamiCmd(env *Env) *cobra.Command {
	return &cobra.Command{
		Use:   "whoami",
		Short: "Who this CLI acts as: your account, the active team and your role, the server.",
		Args:  cobra.NoArgs,
		RunE: func(*cobra.Command, []string) error {
			c := env.Client()
			me, err := env.do(c, api.Request{Path: "/auth/me"})
			if err != nil {
				return err
			}
			if me.Status == 401 {
				if refusal := tokenRefused(me); refusal != nil {
					return refusal.activeKeyError("")
				}
				return output.Fail("treg: not signed in, or this token is invalid/expired.\n  Sign in:  treg login")
			}
			rows, err := env.orgRows(c, true)
			if err != nil {
				return err
			}
			active := env.pickOrg(rows)
			var who map[string]any
			if me.Status == 200 {
				_ = json.Unmarshal(me.Body, &who)
			}
			email := cmp.Or(str(who["email"]), env.Cfg.Email)
			if env.JSON {
				var team, role any
				if active != nil {
					team, role = active.Slug, nullable(active.Role)
				}
				env.Out.ShowJSON(ojson.Ordered("email", nullable(email), "team", team, "role", role, "registry", env.Registry()))
				return nil
			}
			team := cmp.Or(env.EffectiveOrg(), "-")
			if active != nil {
				team = active.Slug
				if active.Role != "" {
					team = fmt.Sprintf("%s  (%s)", active.Slug, active.Role)
				}
			}
			env.kv("email", cmp.Or(email, "-"))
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
	var token, email, ref, source string
	var github bool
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
	cmd.Flags().StringVar(&email, "email", "", "sign in with a one-time code emailed to this address")
	cmd.Flags().BoolVar(&github, "github", false, "sign in with GitHub: type a code at github.com/login/device")
	cmd.Flags().StringVar(&source, "source", "", "the tool that started this sign-in (e.g. last30days); creates a first team if you have none")
	cmd.Flags().StringVar(&ref, "ref", "", "an affiliate partner's code for the team you create next; "+
		"also read from TREG_REF")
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

func (f *keyFailure) activeKeyError(note string) error {
	key := "active saved key"
	if os.Getenv("TREG_TOKEN") != "" {
		key = "TREG_TOKEN (overrides your saved login)"
	}
	message := fmt.Sprintf("treg: %s was refused: %s.%s", key, f.detail, note)
	if f.hint != "" {
		message += "\n  " + f.hint
	}
	return output.Fail("%s", message)
}

func (e *Env) saveLogin(cfg config.Config) error {
	if err := cfg.Save(); err != nil {
		return output.Fail("treg: could not save %s: %v", config.Path(), err)
	}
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
		cfg.ActiveOrg, err = loginOrg(c)
		if err != nil {
			return err
		}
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
	r, err := e.createTeam(c, name, "")
	if err == nil && r.Status >= 400 && r.Status < 500 && name != firstTeamName {
		_, _ = e.createTeam(c, firstTeamName, "")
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
	start, startErr := c.Do(api.Request{Method: "POST", Path: "/auth/cli/start"})
	if startErr == nil && start.Status == 200 {
		var j map[string]any
		_ = json.Unmarshal(start.Body, &j)
		lid, code = str(j["login_id"]), str(j["code"])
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
	for range 180 {
		time.Sleep(browserPollInterval)
		poll, err := c.Do(api.Request{Path: "/auth/cli/poll", Query: [][2]string{{"login_id", lid}}})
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

func loginOrg(c *api.Client) (string, error) {
	r, err := c.Do(api.Request{Path: "/orgs"})
	if err != nil {
		return "", output.Fail("Could not list teams: %s. Saved login unchanged.", transportReason(err))
	}
	if refusal := tokenRefused(r); refusal != nil {
		return "", output.Fail("Could not list teams: %s. Saved login unchanged.\n  %s", refusal.detail, refusal.hint)
	}
	if r.Status != 200 {
		return "", output.Fail("Could not list teams (HTTP %d). Saved login unchanged.", r.Status)
	}
	var teams []struct {
		Slug   string `json:"slug"`
		Active bool   `json:"active"`
	}
	if json.Unmarshal(r.Body, &teams) != nil || teams == nil {
		return "", output.Fail("Invalid team list. Saved login unchanged.")
	}
	claimed, chosen := tokenClaim(c.Token, "org"), ""
	for _, team := range teams {
		if team.Slug == "" {
			return "", output.Fail("Invalid team list. Saved login unchanged.")
		}
		if team.Active {
			return team.Slug, nil
		}
		if chosen == "" || team.Slug == claimed {
			chosen = team.Slug
		}
	}
	return chosen, nil
}

func (e *Env) finishLogin(login loginResult, cookies []*http.Cookie, source string, browser bool) error {
	cfg := *e.Cfg
	cfg.Token, cfg.Email, cfg.Identity, cfg.ActiveOrg = login.Token, login.Email, true, ""
	c := api.New(e.Registry(), login.Token, "", e.JSON)
	if browser {
		cfg.ActiveOrg = login.ActiveOrg
	}
	if cfg.ActiveOrg == "" {
		org, err := loginOrg(c)
		if err != nil {
			return err
		}
		cfg.ActiveOrg = org
	}
	if cfg.ActiveOrg != "" {
		exchange := c
		if !browser {
			exchange = e.AnonymousClient()
		}
		token, failure := defaultTokenForOrg(exchange, cfg.ActiveOrg, cookies)
		if failure == nil {
			cfg.Token = token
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
func defaultTokenForOrg(c *api.Client, org string, session []*http.Cookie) (string, *keyFailure) {
	r, err := c.Do(api.Request{Path: "/auth/cli-token", Header: [][2]string{{"X-Treg-Org", org}}, Cookies: session})
	if err != nil {
		return "", &keyFailure{detail: "could not reach the registry"}
	}
	if refusal := tokenRefused(r); refusal != nil {
		return "", refusal
	}
	data := responseObject(r)
	if r.Status != 200 {
		detail := cmp.Or(data.String("detail"), fmt.Sprintf("the registry returned %d", r.Status))
		return "", &keyFailure{status: r.Status, detail: detail}
	}
	if state := data.Value("default_key_state"); state != nil && state != "active" {
		failure := &keyFailure{status: r.Status, detail: fmt.Sprintf("this team's Default key is %v", state)}
		if state == "disabled" {
			failure.hint = "A team admin can enable it in Team > API Keys: " + strings.TrimRight(c.BaseURL, "/") + "/app#orgs/keys"
		}
		return "", failure
	}
	if data.String("org") != org || data.String("token") == "" {
		return "", &keyFailure{status: r.Status, detail: "the registry did not return this team's Default key"}
	}
	return data.String("token"), nil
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
