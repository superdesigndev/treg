package commands

import (
	"net/url"
	"regexp"
	"strconv"
	"strings"

	"github.com/spf13/cobra"

	"github.com/superdesigndev/treg/cli/internal/api"
	"github.com/superdesigndev/treg/cli/internal/output"
	"github.com/superdesigndev/treg/cli/internal/providers"
)

var resultCallID = regexp.MustCompile(`^[A-Za-z0-9_:-]{1,160}$`)

// resultCmd reads the stored answer of one finished call from `GET /calls/{call_id}/result`.
// A read of the archive's copy: no new call, nothing charged.
func resultCmd(env *Env) *cobra.Command {
	var offset, limit string
	cmd := leaf("result <call_id>", "Read the stored answer of one finished call by its call id, without calling again.",
		"treg result 0123abcd...                  # the call id `treg call` printed on stderr",
		"treg result 0123abcd...:r0               # a routed call's child, listed by `treg result <call id>`",
		"treg result CALL_ID --offset 20000 --limit 20000   # the next page of a long answer")
	cmd.Short = "Read the stored answer of one finished call by its call id."
	cmd.Args = cobra.ExactArgs(1)
	cmd.Flags().StringVar(&offset, "offset", "", "read a page: start at this character of the answer (default: the whole answer)")
	cmd.Flags().StringVar(&limit, "limit", "", "read a page: at most this many characters (default: the whole answer)")
	cmd.RunE = func(cmd *cobra.Command, args []string) error {
		callID := providers.Strip(args[0])
		if !resultCallID.MatchString(callID) {
			return output.Fail("treg: use the call id a call returned (X-Treg-Call-Id), a routed child call ref " +
				"such as <call id>:r0, or the audit row id")
		}
		var query [][2]string
		if cmd.Flags().Changed("offset") {
			n, err := intArg("--offset", offset)
			if err != nil {
				return err
			}
			query = append(query, [2]string{"offset", strconv.Itoa(n)})
		}
		if cmd.Flags().Changed("limit") {
			n, err := intArg("--limit", limit)
			if err != nil {
				return err
			}
			query = append(query, [2]string{"limit", strconv.Itoa(n)})
		}
		// `:` stays as written, as httpx sends a routed child call ref.
		path := "/calls/" + strings.ReplaceAll(url.PathEscape(callID), "%3A", ":") + "/result"
		return env.show(api.Request{Path: path, Query: query})
	}
	return cmd
}
