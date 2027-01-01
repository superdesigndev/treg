package commands

import (
	"os"

	"github.com/spf13/cobra"

	"github.com/superdesigndev/treg/cli/internal/api"
	"github.com/superdesigndev/treg/cli/internal/buildinfo"
	"github.com/superdesigndev/treg/cli/internal/output"
)

const rootDescription = "treg - the tool catalog for your agent.\n" +
	"Call the tool a job needs without owning its API key: catalogued\n" +
	"endpoints priced per call, plus your team's own keys, skills and CLIs.\n" +
	"Credentials are injected server-side, never on your machine."

// Root is the command tree for one invocation.
func Root(env *Env) *cobra.Command {
	var skill bool
	root := &cobra.Command{
		Use:           "treg",
		Short:         "The tool catalog for your agent.",
		Long:          rootDescription,
		Version:       buildinfo.Version,
		SilenceErrors: true,
		SilenceUsage:  true,
		Args:          cobra.NoArgs,
		PersistentPreRunE: func(cmd *cobra.Command, _ []string) error {
			env.skillNotice(cmd.CommandPath())
			return env.useOrgOnce(cmd)
		},
		RunE: func(*cobra.Command, []string) error {
			if skill {
				return env.printSkill()
			}
			return env.home()
		},
	}
	root.SetVersionTemplate("treg {{.Version}}\n")
	root.SetHelpFunc(frontPage(root))
	root.CompletionOptions.DisableDefaultCmd = true
	root.Flags().BoolVar(&skill, "skill", false, "print the current treg skill and exit")
	root.AddCommand(
		versionCmd(env),
		configCmd(env),
		loginCmd(env),
		logoutCmd(env),
		whoamiCmd(env),
		callCmd(env),
		updateCmd(env),
		backgroundUpdateCmd(env),
		catalogCmd(env),
		searchCmd(env),
		balanceCmd(env),
		healthCmd(env),
		orgCmd(env),
		invitesCmd(env),
		acceptCmd(env),
		toolCmd(env),
		secretCmd(env),
		connectionsCmd(env),
		dmCmd(env),
		oauthCmd(env),
		resourcesCmd(env),
		auditCmd(env),
		callsCmd(env),
		reviewCmd(env),
		markCmd(env),
		feedbackCmd(env),
		skillCmd(env),
		mcpCmd(env),
		mcpHeadersCmd(env),
		hostCmd(env),
		usageCmd(env),
		topupCmd(env),
	)
	root.AddCommand(uploadCmds(env)...)
	return root
}

func (e *Env) useOrgOnce(cmd *cobra.Command) error {
	e.once, e.verified = teamKey{}, nil
	switch cmd.CommandPath() {
	case "treg login", "treg logout", "treg config", "treg org use", "treg org create",
		"treg org join", "treg accept", "treg version", "treg update", "treg __update", "treg scan":
		return nil
	}
	org, token := e.requestedOrg(), api.Token(e.Cfg)
	if org == "" || token == "" {
		return nil
	}
	c := api.New(e.Registry(), token, "", e.JSON)
	var receipt bool
	switch cmd.CommandPath() {
	case "treg feedback", "treg feedback submit", "treg feedback get", "treg review", "treg review offers", "treg mark":
		receipt = true
	}
	savedIdentity := os.Getenv("TREG_TOKEN") == "" && e.Cfg.Identity
	if !savedIdentity && tokenClaim(token, "org") == "" {
		// The registry ignores X-Treg-Org for Additional and Agent keys.
		me, err := e.identity(c, receipt)
		if err != nil {
			return err
		}
		if me.Org == "" || (org != me.Org && org != me.PreviousSlug) {
			return output.Fail("--org %s: this key belongs to %s and cannot switch teams. Use the requested team's key or run `treg login`.", quote(org), quote(me.Org))
		}
		e.once, e.verified = teamKey{token, me.Org}, me
		return nil
	}
	key, failure := defaultTokenForOrg(c, org, nil)
	if failure != nil {
		if receipt && (failure.status == 401 || failure.status == 403) {
			return e.receiptRefusal(failure.status, failure.detail)
		}
		if failure.status == 401 {
			return failure.activeKeyError("")
		}
		return output.Fail("--org %s: %s. Your teams: `treg org ls`.%s", org, failure.detail, failure.advice())
	}
	if key.org != org {
		rows, err := e.orgRows(c, true)
		if err != nil {
			return err
		}
		var slugs []string
		for _, row := range rows {
			slugs = append(slugs, row.Slug)
		}
		if !key.matches(org, slugs) {
			return output.Fail("--org %s: the registry returned a key for a different team.", quote(org))
		}
	}
	e.once = key
	return nil
}
