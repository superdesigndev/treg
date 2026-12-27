package commands

import (
	"cmp"
	"encoding/json/v2"
	"fmt"
	"os"
	"slices"
	"strconv"
	"strings"

	"github.com/spf13/cobra"

	"github.com/superdesigndev/treg/cli/internal/api"
	"github.com/superdesigndev/treg/cli/internal/ojson"
	"github.com/superdesigndev/treg/cli/internal/output"
	"github.com/superdesigndev/treg/cli/internal/prompt"
	"github.com/superdesigndev/treg/cli/internal/providers"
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
		save := os.Getenv("TREG_TOKEN") == ""
		r, err := env.createTeam(env.Client(), args[0], code, save)
		if err != nil {
			return err
		}
		if r.Status == 200 && save && !env.JSON {
			p := env.Colors()
			fmt.Fprintf(os.Stderr, "  %sactive team is now%s %s   %s(switch back: treg org use <slug>)%s\n",
				p.Muted, p.Reset, env.Cfg.ActiveOrg, p.Muted, p.Reset)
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
		rows := responseList(r)
		for _, o := range rows {
			row, _ := o.(*ojson.Object)
			if row.Value("active") == true {
				active = row.String("slug")
				break
			}
		}
		for _, o := range rows {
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

// A previous slug is absent from /orgs. Accept a replacement only when
// the registry returns a key pinned to one of the listed teams.
func (key teamKey) matches(target string, slugs []string) bool {
	if key.org == target {
		return slugs == nil || slices.Contains(slugs, target)
	}
	return !slices.Contains(slugs, target) && slices.Contains(slugs, key.org) &&
		tokenClaim(key.token, "scp") == "team" && tokenClaim(key.token, "org") == key.org
}

func orgUseCmd(env *Env) *cobra.Command {
	cmd := leaf("use <slug>", "Switch the active team (used by later commands).", "treg org use superdesign")
	cmd.Args = cobra.ExactArgs(1)
	cmd.RunE = func(_ *cobra.Command, args []string) error {
		if os.Getenv("TREG_TOKEN") != "" {
			return output.Fail("TREG_TOKEN is set and overrides your saved login. Unset it before running `treg org use`.")
		}
		slug := args[0]
		cfg := env.Cfg
		c := env.Client()
		var slugs []string
		r, err := c.Do(api.Request{Path: "/orgs"})
		if err == nil && r.Status == 200 {
			slugs = []string{}
			for _, o := range responseList(r) {
				row, _ := o.(*ojson.Object)
				slugs = append(slugs, row.String("slug"))
			}
			slices.Sort(slugs)
		} else {
			if err == nil {
				if refusal := tokenRefused(r); refusal != nil {
					return refusal.activeKeyError(" Active team unchanged.")
				}
			}
			errln("warning: could not verify the team against the registry")
		}
		missing := slugs != nil && !slices.Contains(slugs, slug)
		notMember := func() error {
			teams := cmp.Or(strings.Join(slugs, ", "), "(none)")
			return output.Fail("you're not a member of %s - your teams: %s\nsee `treg org ls`; active org unchanged.", quote(slug), teams)
		}
		if cfg.Identity {
			key, failure := defaultTokenForOrg(c, slug, nil)
			if failure != nil {
				if failure.status == 401 {
					return failure.activeKeyError(" Active team unchanged.")
				}
				if missing && failure.status == 200 && failure.hint == "" {
					return notMember()
				}
				return output.Fail("could not switch to %s: %s. Active team unchanged.%s", quote(slug), failure.detail, failure.advice())
			}
			if !key.matches(slug, slugs) {
				return output.Fail("could not switch to %s: the registry returned a different team. Active team unchanged.", quote(slug))
			}
			cfg.Token, cfg.ActiveOrg = key.token, key.org
		} else if missing {
			return notMember()
		} else if cfg.ActiveOrg != slug {
			return output.Fail("this key cannot switch teams; run `treg login` as a human first. Active team unchanged.")
		}
		if err := env.Save(); err != nil {
			return err
		}
		outln("active org: " + cfg.ActiveOrg)
		return nil
	}
	return cmd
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
	cmd.Long += "\nOmitted flags use the defaults for a new agent and keep existing settings when rotating its token."
	cmd.Args = cobra.ExactArgs(1)
	fl := cmd.Flags()
	fl.StringVar(&f.role, "role", "", "role to grant (viewer|member|admin, member for a new agent)")
	fl.StringVar(&f.cap, "cap", "", "daily call cap (-1 = unlimited, the default for a new agent)")
	fl.StringVar(&f.tools, "tools", "", "comma-separated tool names this agent may use (prompts at a terminal if omitted)")
	fl.BoolVar(&f.allTools, "all-tools", false, "allow every tool")
	fl.StringVar(&f.localRun, "local-run", "", "allow local CLI runs (on|off)")
	fl.StringVar(&f.projects, "projects", "", "comma-separated project slugs/ids this agent is scoped to")
	fl.BoolVar(&f.allProjects, "all-projects", false, "scope to every project (the default for a new agent)")
	fl.StringArrayVar(&f.pins, "pin", nil, "pin this token to a caller tag (repeatable), e.g. --pin customer=cust_A. "+
		"The pin beats whatever X-Treg-Meta the holder sends, so a token handed to one customer cannot bill another.")
	cmd.RunE = func(cmd *cobra.Command, args []string) error {
		if f.allTools && fl.Changed("tools") {
			return fmt.Errorf("--tools and --all-tools are mutually exclusive")
		}
		if f.allProjects && fl.Changed("projects") {
			return fmt.Errorf("--projects and --all-projects are mutually exclusive")
		}
		b := ojson.Ordered("name", args[0])
		if fl.Changed("role") {
			if err := choice("--role", f.role, "viewer", "member", "admin"); err != nil {
				return err
			}
			b.Set("role", f.role)
		}
		if fl.Changed("cap") {
			dailyCap, err := intArg("--cap", f.cap)
			if err != nil {
				return err
			}
			b.Set("daily_call_cap", dailyCap)
		}
		if fl.Changed("local-run") {
			if err := choice("--local-run", f.localRun, "on", "off"); err != nil {
				return err
			}
			b.Set("local_run_enabled", f.localRun == "on")
		}
		return env.inActiveOrg("no active org", func(c *api.Client, orgID int64) (api.Request, error) {
			access, supplied, err := env.resolveToolAccess(c, cmd, f)
			if err != nil {
				return api.Request{}, err
			}
			if supplied {
				b.Set("tool_access", access)
			}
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

// An omitted tool_access preserves the agent's access on rotation. JSON null grants every tool.
func (e *Env) resolveToolAccess(c *api.Client, cmd *cobra.Command, f agentFlags) (value any, supplied bool, err error) {
	if f.allTools {
		return nil, true, nil
	}
	if cmd.Flags().Changed("tools") {
		return splitList(f.tools), true, nil
	}
	if cmd.Flags().Changed("all-tools") || !prompt.StdinIsTerminal() {
		return nil, false, nil
	}
	r, err := e.do(c, api.Request{Path: "/tools"})
	if err != nil {
		return nil, false, err
	}
	if r.Status != 200 {
		return nil, false, output.Fail("could not list tools (HTTP %d)", r.Status)
	}
	var tools []struct {
		Name string `json:"name"`
	}
	if json.Unmarshal(r.Body, &tools) != nil || tools == nil {
		return nil, false, output.Fail("invalid tool list")
	}
	names := make([]string, len(tools))
	for i, tool := range tools {
		if tool.Name == "" {
			return nil, false, output.Fail("invalid tool list")
		}
		names[i] = tool.Name
	}
	slices.Sort(names)
	return promptToolAccess(names, prompt.Line, prompt.Checkbox)
}

func promptToolAccess(names []string, line func(string) (string, error),
	checkbox func(string, []prompt.Choice) ([]int, bool)) (any, bool, error) {
	if len(names) == 0 {
		return nil, false, nil
	}
	answer, err := line("Press Enter to keep current access (all tools for a new agent).\nAllow all tools? [y = all, n = choose] ")
	if err != nil {
		return nil, false, &output.Exit{Code: 1}
	}
	switch strings.ToLower(providers.Strip(answer)) {
	case "":
		return nil, false, nil
	case "y", "yes":
		return nil, true, nil
	case "n", "no":
	default:
		return nil, false, output.Fail("expected y, n or Enter")
	}
	choices := make([]prompt.Choice, len(names))
	for i, n := range names {
		choices[i] = prompt.Choice{Title: n, Checked: true}
	}
	picked, ok := checkbox("Tools this member may use", choices)
	if !ok {
		return nil, false, &output.Exit{Code: 1}
	}
	if len(picked) == len(names) {
		return nil, true, nil
	}
	chosen := make([]any, len(picked))
	for i, n := range picked {
		chosen[i] = names[n]
	}
	return chosen, true, nil
}

// activeOrg is the membership this CLI acts in, from /orgs. An agent key is refused there on
// purpose, but its token is one membership, so /auth/me names the one team it could mean. With
// strict, an invalid token is reported here rather than as a bare "no active org".
func (e *Env) activeOrg(c *api.Client, strict bool) (*orgRow, error) {
	if me := e.verified; me != nil && me.OrgID > 0 {
		return &orgRow{OrgID: me.OrgID, Slug: me.Org, Role: me.Role}, nil
	}
	rows, err := e.orgRows(c, strict)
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
	if me.Status == 200 && (e.requestedOrg() == "" || str(body["org"]) == e.EffectiveOrg()) {
		if id := orgIDOf(body["org_id"]); id != 0 {
			return &orgRow{OrgID: id, Slug: str(body["org"]), Role: str(body["role"])}, nil
		}
	}
	if strict && me.Status == 401 {
		if refusal := tokenRefused(me); refusal != nil {
			return nil, refusal.activeKeyError("")
		}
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

// createTeam saves the new Default key only for a persistent login.
// The affiliate code is the one given, else the one `treg login --ref` saved, else TREG_REF.
func (e *Env) createTeam(c *api.Client, name, ref string, save bool) (*api.Response, error) {
	code := cmp.Or(ref, pendingRef())
	body := ojson.Ordered("name", name)
	if code != "" {
		body = ojson.Ordered("name", name, "ref", code)
	}
	r, err := e.do(c, api.Request{Method: "POST", Path: "/orgs", Body: ojson.Compact(body), Header: jsonHeader})
	if err != nil || r.Status != 200 || !save {
		return r, err
	}
	forgetRef()
	d := responseObject(r)
	cfg := e.Cfg
	cfg.Token, cfg.ActiveOrg, cfg.Identity = ojson.Text(d.Value("token")), ojson.Text(d.Value("org")), true
	return r, e.Save()
}
