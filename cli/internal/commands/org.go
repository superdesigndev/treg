package commands

import (
	"cmp"
	"encoding/base64"
	"encoding/json/v2"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"

	"github.com/spf13/cobra"

	"github.com/BurntSushi/toml"

	"github.com/superdesigndev/treg/cli/internal/api"
	"github.com/superdesigndev/treg/cli/internal/ojson"
	"github.com/superdesigndev/treg/cli/internal/output"
	"github.com/superdesigndev/treg/cli/internal/prompt"
	"github.com/superdesigndev/treg/cli/internal/providers"
	"github.com/superdesigndev/treg/cli/internal/term"
)

func orgCmd(env *Env) *cobra.Command {
	cmd := group("org", "Manage teams (orgs): create, switch, invite, members, join, leave, delete.",
		"treg org ls", `treg org create "Superdesign"`, "treg org use superdesign")
	cmd.Short = "Manage teams (orgs): create, switch, invite, members, join, leave."
	cmd.AddCommand(orgCreateCmd(env), orgLsCmd(env), orgUseCmd(env), orgMembersCmd(env), orgJoinCmd(env),
		orgAgentNewCmd(env), orgAgentsCmd(env), orgAgentRmCmd(env))
	return cmd
}

func orgCreateCmd(env *Env) *cobra.Command {
	cmd := leaf("create <name>", "Create a team and become its owner.", `treg org create "Superdesign"`)
	cmd.Args = cobra.ExactArgs(1)
	var ref string
	cmd.Flags().StringVar(&ref, "ref", "", "an affiliate partner's code for this team; "+
		"defaults to the code `treg login --ref` saved, then TREG_REF")
	cmd.RunE = func(cmd *cobra.Command, args []string) error {
		code, err := refFlag(ref, cmd.Flags().Changed("ref"))
		if err != nil {
			return err
		}
		code = cmp.Or(code, pendingRef())
		body := ojson.Ordered("name", args[0])
		if code != "" {
			body = ojson.Ordered("name", args[0], "ref", code)
		}
		c := env.Client()
		r, err := env.do(c, api.Request{Method: "POST", Path: "/orgs", Body: ojson.Compact(body), Header: jsonHeader})
		if err != nil {
			return err
		}
		if r.Status == 200 {
			forgetRef()
			d := responseObject(r)
			cfg := env.Cfg
			cfg.Token, cfg.ActiveOrg, cfg.Identity = ojson.Text(d.Value("token")), ojson.Text(d.Value("org")), true
			if err := env.Save(); err != nil {
				return err
			}
			if !env.JSON {
				p := env.Colors()
				fmt.Fprintf(os.Stderr, "  %sactive team is now%s %s   %s(switch back: treg org use <slug>)%s\n",
					p.Muted, p.Reset, ojson.Text(d.Value("org")), p.Muted, p.Reset)
			}
		}
		return env.Out.Show(r)
	}
	return cmd
}

func orgLsCmd(env *Env) *cobra.Command {
	cmd := leaf("ls", "List the teams you belong to (marks the active one).", "treg org ls")
	cmd.Args = cobra.NoArgs
	cmd.RunE = func(*cobra.Command, []string) error {
		r, err := env.do(env.Client(), api.Request{Path: "/orgs"})
		if err != nil {
			return err
		}
		if r.Status != 200 || env.JSON {
			return env.Out.Show(r)
		}
		active := env.EffectiveOrg()
		for _, o := range responseList(r) {
			row, _ := o.(*ojson.Object)
			slug := ojson.Text(row.Value("slug"))
			mark, tail := " ", ""
			if slug == active {
				mark, tail = "*", "  (active)"
			}
			outf("%s %-22s %-22s %-7s%s\n", mark, slug, ojson.Text(row.Value("name")), ojson.Text(row.Value("role")), tail)
		}
		return nil
	}
	return cmd
}

func orgUseCmd(env *Env) *cobra.Command {
	cmd := leaf("use <slug>", "Switch the active team (used by later commands).", "treg org use superdesign")
	cmd.Args = cobra.ExactArgs(1)
	cmd.RunE = func(_ *cobra.Command, args []string) error {
		slug := args[0]
		cfg := env.Cfg
		// Validate before saving: a mistyped slug would otherwise be stored and fail every later
		// command with the registry's bare "choose an org".
		var slugs []string
		verified := false
		if r, err := env.Client().Do(api.Request{Path: "/orgs"}); err == nil && r.Status == 200 {
			verified = true
			for _, o := range responseList(r) {
				row, _ := o.(*ojson.Object)
				if v, ok := row.Get("slug"); ok {
					slugs = append(slugs, ojson.Text(v))
				} else {
					slugs = append(slugs, "")
				}
			}
			slices.Sort(slugs)
		}
		if verified {
			if !slices.Contains(slugs, slug) {
				teams := strings.Join(slugs, ", ")
				if teams == "" {
					teams = "(none)"
				}
				return output.Fail("you're not a member of %s - your teams: %s\nsee `treg org ls`; active org unchanged.", quote(slug), teams)
			}
		} else {
			errln("warning: could not verify the team against the registry")
		}
		if cfg.Identity {
			// A team's Default key and another active team are an unusable pair, so the exchange
			// must succeed before either local value changes.
			token, detail := env.defaultTokenForOrg(slug, nil)
			if token == "" {
				return output.Fail("could not switch to %s: %s. Active team unchanged.", quote(slug), detail)
			}
			cfg.Token, cfg.ActiveOrg = token, slug
		} else if cfg.ActiveOrg != slug {
			// An Additional or Agent key is fixed to its membership: it may confirm that team, never
			// switch.
			return output.Fail("this key cannot switch teams; run `treg login` as a human first. Active team unchanged.")
		}
		if err := env.Save(); err != nil {
			return err
		}
		outln("active org: " + slug)
		env.noteMCPTeamSplit(slug)
		return nil
	}
	return cmd
}

// tokenTeamClaim is the team slug a signed team key names, or "" when it names none by slug.
func tokenTeamClaim(token string) string {
	payload, _, _ := strings.Cut(token, ".")
	raw, err := base64.RawURLEncoding.DecodeString(strings.TrimRight(payload, "="))
	if err != nil {
		return ""
	}
	var claims map[string]any
	if json.Unmarshal(raw, &claims) != nil {
		return ""
	}
	org, _ := claims["org"].(string)
	return org
}

func envDirOr(name, fallback string) string {
	if v := os.Getenv(name); v != "" {
		return v
	}
	return fallback
}

// mcpHeaderTeams lists (agent, server name, team slug) for each treg MCP entry `treg mcp install`
// wrote on this machine that carries a team key in its Authorization header. The server name is
// the one `treg mcp install --name` rewrites. URL-only (OAuth) entries are left to the grants.
//
// An entry is treg's when its name starts with `treg`, or when its URL path is `/mcp/`, the path
// `mcp install` writes: `--name` accepts any server name.
func mcpHeaderTeams() [][3]string {
	h, err := os.UserHomeDir()
	if err != nil {
		return nil
	}
	files := []struct{ agent, path, root string }{
		{"Claude Code", filepath.Join(h, ".claude.json"), "mcpServers"},
		{"Cursor", filepath.Join(h, ".cursor", "mcp.json"), "mcpServers"},
		{"Codex", filepath.Join(h, ".codex", "config.toml"), ""},
		{"opencode", filepath.Join(envDirOr("XDG_CONFIG_HOME", filepath.Join(h, ".config")), "opencode", "opencode.json"), "mcp"},
		{"GitHub Copilot", filepath.Join(envDirOr("COPILOT_HOME", filepath.Join(h, ".copilot")), "mcp-config.json"), "mcpServers"},
	}
	var found [][3]string
	for _, f := range files {
		raw, err := os.ReadFile(f.path)
		if err != nil {
			continue
		}
		var servers map[string]any
		if f.root == "" {
			var doc map[string]any
			if toml.Unmarshal(raw, &doc) != nil {
				continue
			}
			servers, _ = doc["mcp_servers"].(map[string]any)
		} else {
			v, err := ojson.Decode(raw)
			doc, _ := v.(*ojson.Object)
			if err != nil || doc == nil {
				continue
			}
			servers = objectMap(doc.Value(f.root))
		}
		for name, entry := range servers {
			e := objectMap(entry)
			if e == nil {
				continue
			}
			u, err := url.Parse(ojson.Text(e["url"]))
			if !strings.HasPrefix(name, "treg") && (err != nil || strings.TrimRight(u.Path, "/") != "/mcp") {
				continue
			}
			headers := objectMap(e["headers"])
			if headers == nil {
				headers = objectMap(e["http_headers"])
			}
			auth := ""
			for k, v := range headers {
				if strings.EqualFold(k, "authorization") {
					auth, _ = v.(string)
				}
			}
			if len(auth) < 7 || !strings.EqualFold(auth[:7], "bearer ") {
				continue
			}
			if team := tokenTeamClaim(strings.TrimSpace(auth[7:])); team != "" {
				found = append(found, [3]string{f.agent, name, team})
			}
		}
	}
	return found
}

func objectMap(v any) map[string]any {
	switch o := v.(type) {
	case *ojson.Object:
		m := map[string]any{}
		for _, k := range o.Keys() {
			m[k] = o.Value(k)
		}
		return m
	case map[string]any:
		return o
	}
	return nil
}

// noteMCPTeamSplit says when an MCP connection still runs in another team after `treg org use`.
// `org use` changes only this CLI's team and key. An MCP OAuth grant stays on the team it was
// authorised with, and a header-installed MCP entry keeps the key it was written with, so MCP
// balance, my_tools and call can keep using the previous team without saying so. Best-effort: the
// switch has already happened, so nothing here may fail it.
func (e *Env) noteMCPTeamSplit(slug string) {
	var lines []string
	if r, err := e.Client().Do(api.Request{Path: "/oauth/grants"}); err == nil && r.Status == 200 {
		for _, item := range responseList(r) {
			g, _ := item.(*ojson.Object)
			if g == nil {
				continue
			}
			team := ojson.Text(g.Value("team"))
			if team != "" && team != slug {
				grant := ojson.Text(g.Value("grant"))
				client := ojson.Text(g.Value("client"))
				if client == "" {
					client = "client"
				}
				lines = append(lines, fmt.Sprintf("  MCP connection %s (%s) still uses team %s; move it: treg mcp use-team %s %s",
					grant, client, quote(team), grant, slug))
			}
		}
	}
	agentSets, teamSets := map[string]map[string]bool{}, map[string]map[string]bool{}
	var names []string
	for _, entry := range mcpHeaderTeams() {
		agent, name, team := entry[0], entry[1], entry[2]
		if team == slug {
			continue
		}
		if agentSets[name] == nil {
			agentSets[name], teamSets[name] = map[string]bool{}, map[string]bool{}
			names = append(names, name)
		}
		agentSets[name][agent] = true
		teamSets[name][team] = true
	}
	slices.Sort(names)
	for _, name := range names {
		var stale, teams []string
		for a := range agentSets[name] {
			stale = append(stale, a)
		}
		for t := range teamSets[name] {
			teams = append(teams, quote(t))
		}
		slices.Sort(stale)
		slices.Sort(teams)
		// `mcp install` rewrites only the entry named by --name (default treg).
		repair := "treg mcp install"
		if name != "treg" {
			repair += " --name " + shellWord(name)
		}
		lines = append(lines, fmt.Sprintf("  the treg MCP entry %s in %s still uses a key for team %s; rewrite it for %s: %s",
			quote(name), strings.Join(stale, ", "), strings.Join(teams, ", "), quote(slug), repair))
	}
	if len(lines) > 0 {
		outln("note: MCP does not follow `treg org use`; these MCP connections are not on " + slug + ":")
		for _, l := range lines {
			outln(l)
		}
	}
}

// shellWord quotes s the way Python's shlex.quote does, so a printed command can be pasted as is.
func shellWord(s string) string {
	if s == "" {
		return "''"
	}
	safe := true
	for _, r := range s {
		if !(r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z' || r >= '0' && r <= '9' || strings.ContainsRune("_@%+=:,./-", r)) {
			safe = false
			break
		}
	}
	if safe {
		return s
	}
	return "'" + strings.ReplaceAll(s, "'", `'"'"'`) + "'"
}

func orgMembersCmd(env *Env) *cobra.Command {
	cmd := leaf("members", "List the active team's members and their roles.", "treg org members")
	cmd.Args = cobra.NoArgs
	cmd.RunE = func(*cobra.Command, []string) error {
		return env.inActiveOrg("no active org", func(c *api.Client, orgID int64) (api.Request, error) {
			return api.Request{Path: fmt.Sprintf("/orgs/%d/members", orgID)}, nil
		})
	}
	return cmd
}

func orgAgentsCmd(env *Env) *cobra.Command {
	cmd := leaf("agents", "List this team's agent identities and their limits (admin+). "+
		"(Different from `treg agents`, which lists coding agents for skill install.)", "treg org agents")
	cmd.Args = cobra.NoArgs
	cmd.RunE = func(*cobra.Command, []string) error {
		return env.inActiveOrg("no active org", func(c *api.Client, orgID int64) (api.Request, error) {
			return api.Request{Path: fmt.Sprintf("/orgs/%d/agents", orgID)}, nil
		})
	}
	return cmd
}

func orgAgentRmCmd(env *Env) *cobra.Command {
	cmd := leaf("agent-rm <user_id>", "Revoke an agent - its token stops working immediately.", "treg org agent-rm 7")
	cmd.Args = cobra.ExactArgs(1)
	cmd.RunE = func(_ *cobra.Command, args []string) error {
		userID, err := idArg("user_id", args[0])
		if err != nil {
			return err
		}
		return env.inActiveOrg("no active org", func(c *api.Client, orgID int64) (api.Request, error) {
			return api.Request{Method: "DELETE", Path: fmt.Sprintf("/orgs/%d/agents/%s", orgID, userID)}, nil
		})
	}
	return cmd
}

type agentFlags struct {
	role, tools, localRun, projects string
	cap                             string
	allTools, allProjects           bool
	pins                            []string
}

func orgAgentNewCmd(env *Env) *cobra.Command {
	var f agentFlags
	cmd := leaf("agent-new <name>", "Mint (or rotate) a token so an agent calls treg as ITSELF - its own "+
		"cap, tool access and audit trail (admin+).",
		"treg org agent-new ci-bot", "treg org agent-new ci-bot --tools stripe,gh --cap 500",
		"treg org agent-new ci-bot   # run again to rotate: the old token dies")
	cmd.Args = cobra.ExactArgs(1)
	fl := cmd.Flags()
	fl.StringVar(&f.role, "role", "member", "role to grant (default: member; an agent can never be an owner)")
	fl.StringVar(&f.cap, "cap", "-1", "daily call cap (-1 = unlimited, the default)")
	fl.StringVar(&f.tools, "tools", "", "comma-separated tool names this agent may use (default: prompt / all)")
	fl.BoolVar(&f.allTools, "all-tools", false, "allow every tool")
	fl.StringVar(&f.localRun, "local-run", "", "allow local CLI runs (on|off)")
	fl.StringVar(&f.projects, "projects", "", "comma-separated project slugs/ids this agent is scoped to")
	fl.BoolVar(&f.allProjects, "all-projects", false, "scope to every project (the default for a new agent)")
	fl.StringArrayVar(&f.pins, "pin", nil, "pin this token to a caller tag (repeatable), e.g. --pin customer=cust_A. "+
		"The pin beats whatever X-Treg-Meta the holder sends, so a token handed to one customer cannot bill another.")
	cmd.RunE = func(cmd *cobra.Command, args []string) error {
		if err := choice("--role", f.role, "viewer", "member", "admin"); err != nil {
			return err
		}
		dailyCap, err := intArg("--cap", f.cap)
		if err != nil {
			return err
		}
		if cmd.Flags().Changed("local-run") {
			if err := choice("--local-run", f.localRun, "on", "off"); err != nil {
				return err
			}
		}
		return env.inActiveOrg("no active org", func(c *api.Client, orgID int64) (api.Request, error) {
			access, err := env.resolveToolAccess(c, f.allTools, f.tools)
			if err != nil {
				return api.Request{}, err
			}
			b := ojson.Ordered("name", args[0], "role", f.role, "daily_call_cap", dailyCap,
				"tool_access", access, "local_run_enabled", f.localRun != "off")
			// Scope is sent only when asked for, so a rotate never widens it or unpins the token.
			if f.allProjects {
				b.Set("project_access", nil)
			} else if f.projects != "" {
				b.Set("project_access", splitList(f.projects))
			}
			if len(f.pins) > 0 {
				pins := ojson.NewObject()
				for _, item := range f.pins {
					dim, val, ok := strings.Cut(item, "=")
					if !ok || providers.Strip(dim) == "" || providers.Strip(val) == "" {
						return api.Request{}, output.Fail("--pin wants dim=value, got %s", quote(item))
					}
					pins.Set(strings.ToLower(providers.Strip(dim)), providers.Strip(val))
				}
				b.Set("pinned_tags", pins)
			}
			return api.Request{Method: "POST", Path: fmt.Sprintf("/orgs/%d/agents", orgID), Body: ojson.Compact(b), Header: jsonHeader}, nil
		})
	}
	return cmd
}

// splitList is a comma-separated flag as a list, blanks dropped.
func splitList(s string) []any {
	out := []any{}
	for part := range strings.SplitSeq(s, ",") {
		if p := providers.Strip(part); p != "" {
			out = append(out, p)
		}
	}
	return out
}

// resolveToolAccess turns the access flags into the API's tool_access: nil for every tool, else
// the names allowed. Without a flag a person at a terminal is asked; anything else gets every tool.
func (e *Env) resolveToolAccess(c *api.Client, allTools bool, tools string) (any, error) {
	if allTools {
		return nil, nil
	}
	if tools != "" {
		return splitList(tools), nil
	}
	if !term.IsTerminal(os.Stdin) {
		return nil, nil
	}
	var names []string
	if r, err := e.do(c, api.Request{Path: "/tools"}); err != nil {
		return nil, err
	} else if r.Status == 200 {
		for _, t := range responseList(r) {
			row, _ := t.(*ojson.Object)
			names = append(names, ojson.Text(row.Value("name")))
		}
		slices.Sort(names)
	}
	if len(names) == 0 {
		return nil, nil
	}
	answer, err := prompt.Line(fmt.Sprintf("Give access to all %d tools? [Y/n]: ", len(names)))
	if err != nil {
		return nil, &output.Exit{Code: 1}
	}
	switch strings.ToLower(providers.Strip(answer)) {
	case "", "y", "yes":
		return nil, nil
	}
	choices := make([]prompt.Choice, len(names))
	for i, n := range names {
		choices[i] = prompt.Choice{Title: n, Checked: true}
	}
	picked, ok := prompt.Checkbox("Tools this member may use", choices)
	if !ok || len(picked) == len(names) {
		return nil, nil
	}
	chosen := make([]string, len(picked))
	for i, n := range picked {
		chosen[i] = names[n]
	}
	slices.Sort(chosen)
	out := make([]any, len(chosen))
	for i, n := range chosen {
		out[i] = n
	}
	return out, nil
}

// activeOrg is the membership this CLI acts in, from /orgs. An agent key is refused there on
// purpose, but its token is one membership, so /auth/me names the one team it could mean. With
// strict, an invalid token is reported here rather than as a bare "no active org".
func (e *Env) activeOrg(c *api.Client, strict bool) (*orgRow, error) {
	rows, err := e.orgRows(c)
	if err != nil {
		return nil, err
	}
	if rows != nil {
		return e.pickOrg(rows), nil
	}
	me, err := e.do(c, api.Request{Path: "/auth/me"})
	if err != nil {
		return nil, err
	}
	var body map[string]any
	_ = json.Unmarshal(me.Body, &body)
	if me.Status == 200 {
		if id := orgIDOf(body["org_id"]); id != 0 {
			return &orgRow{OrgID: id, Slug: str(body["org"]), Role: str(body["role"])}, nil
		}
	}
	if strict && me.Status == 401 {
		return nil, output.Fail("treg: not signed in, or this token is invalid/expired.\n" +
			"  Sign in:            treg login\n" +
			"  Using TREG_TOKEN?   check it is the token `org agent-new` printed.")
	}
	return nil, nil
}

// activeOrgID is the active team's numeric id, 0 when there is none.
func (e *Env) activeOrgID(c *api.Client, strict bool) (int64, error) {
	org, err := e.activeOrg(c, strict)
	if err != nil || org == nil {
		return 0, err
	}
	return org.OrgID, nil
}

func orgIDOf(v any) int64 {
	switch t := v.(type) {
	case float64:
		return int64(t)
	case string:
		n, _ := strconv.ParseInt(strings.TrimSpace(t), 10, 64)
		return n
	}
	return 0
}

// inActiveOrg sends one request about the active team and shows the answer; without a team it
// stops with missing.
func (e *Env) inActiveOrg(missing string, build func(*api.Client, int64) (api.Request, error)) error {
	c := e.Client()
	orgID, err := e.activeOrgID(c, true)
	if err != nil {
		return err
	}
	if orgID == 0 {
		return output.Fail("%s", missing)
	}
	req, err := build(c, orgID)
	if err != nil {
		return err
	}
	r, err := e.do(c, req)
	if err != nil {
		return err
	}
	return e.Out.Show(r)
}

// responseObject is a response's JSON object in key order, empty when it is not one.
func responseObject(r *api.Response) *ojson.Object {
	v, _ := ojson.Decode(r.Body)
	if o, ok := v.(*ojson.Object); ok {
		return o
	}
	return ojson.NewObject()
}

// responseList is a list-returning endpoint's rows, empty when the body is not a list.
func responseList(r *api.Response) []any {
	v, _ := ojson.Decode(r.Body)
	if l, ok := v.([]any); ok {
		return l
	}
	return nil
}
