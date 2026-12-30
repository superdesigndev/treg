package commands

import (
	"errors"
	"fmt"
	"io"
	"os"
	"regexp"
	"strings"
	"time"

	"github.com/spf13/cobra"
	"github.com/spf13/pflag"

	"github.com/superdesigndev/treg/cli/internal/api"
	"github.com/superdesigndev/treg/cli/internal/ojson"
	"github.com/superdesigndev/treg/cli/internal/output"
	"github.com/superdesigndev/treg/cli/internal/prompt"
	"github.com/superdesigndev/treg/cli/internal/providers"
	"github.com/superdesigndev/treg/cli/internal/term"
)

func connectionsCmd(env *Env) *cobra.Command {
	cmd := leaf("connections", "Your connected accounts: connect providers, health, expiry.",
		"treg connections                               # same as `connections ls`",
		"treg connections connect --provider google-search-console",
		"treg connections resources 12",
		"treg connections use 12 sc-domain:example.com", "treg connections rm 12")
	cmd.Args = cobra.ArbitraryArgs
	cmd.RunE = func(cmd *cobra.Command, args []string) error {
		if len(args) > 0 {
			return invalidSubcommand(cmd, args[0])
		}
		env.Note("command", "connections_ls")
		return env.show(api.Request{Path: "/connections"})
	}
	ls := leaf("ls", "List connections with health + expiry.", "treg connections ls")
	ls.Args = cobra.NoArgs
	ls.RunE = func(*cobra.Command, []string) error {
		return env.show(api.Request{Path: "/connections"})
	}
	resources := leaf("resources <id>", "What this connection can act on (sites/properties/accounts).",
		"treg connections resources 12")
	resources.Args = cobra.ExactArgs(1)
	resources.RunE = func(_ *cobra.Command, args []string) error {
		id, err := idArg("id", args[0])
		if err != nil {
			return err
		}
		return env.show(api.Request{Path: "/connections/" + id + "/resources"})
	}
	use := leaf("use <id> <resource>", "Select which resource this connection acts on.",
		"treg connections use 12 sc-domain:example.com")
	use.Args = cobra.ExactArgs(2)
	use.RunE = func(_ *cobra.Command, args []string) error {
		id, err := idArg("id", args[0])
		if err != nil {
			return err
		}
		return env.show(api.Request{Method: "POST", Path: "/connections/" + id + "/resource",
			Body: ojson.Compact(ojson.Ordered("resource_ref", args[1])), Header: jsonHeader})
	}
	rm := leaf("rm <id>", "Disconnect (bound tools stay, but stop working until reconnected).", "treg connections rm 12")
	rm.Args = cobra.ExactArgs(1)
	rm.RunE = func(_ *cobra.Command, args []string) error {
		id, err := idArg("id", args[0])
		if err != nil {
			return err
		}
		return env.show(api.Request{Method: "DELETE", Path: "/connections/" + id})
	}
	cmd.AddCommand(ls,
		connectCmd(env, "treg connections", leaf("connect [name]",
			"Connect a provider: browser OAuth consent - or a pasted API key for key-based providers.",
			"treg connections connect --provider google-search-console          # treg's app, the provider's default capability",
			"treg connections connect --provider google-search-console --capability read   # read-only",
			"treg connections connect --provider google-search-console --capability write",
			"treg connections connect --provider hunter                         # a key: prompts, input hidden",
			`echo "$HUNTER_KEY" | treg connections connect --provider hunter --key-stdin   # agents/CI`,
			"treg connections connect gsc --client-secret ./client_secret.json --scopes <scope>  # your own app")),
		providersCmd(env, leaf("providers", "List providers treg holds its own OAuth app for (what you can connect).",
			"treg connections providers")),
		resources, use, rm)
	return cmd
}

// oauthCmd is the hidden back-compat spelling of `connections connect` and `connections providers`.
func oauthCmd(env *Env) *cobra.Command {
	cmd := group("oauth", "(alias) `treg connections connect` / `treg connections providers`.")
	cmd.Hidden = true
	cmd.AddCommand(
		providersCmd(env, leaf("providers", "List providers treg holds its own OAuth app for.", "treg oauth providers")),
		connectCmd(env, "treg oauth", leaf("connect [name]",
			"(alias) Connect a provider: browser consent, or a pasted key for key-based providers.",
			"treg oauth connect --provider google-search-console")))
	return cmd
}

func providersCmd(env *Env, cmd *cobra.Command) *cobra.Command {
	cmd.Args = cobra.NoArgs
	cmd.RunE = func(*cobra.Command, []string) error {
		return env.show(api.Request{Path: "/oauth/providers"})
	}
	return cmd
}

type connectFlags struct {
	connectionID                       int
	addAccount                         bool
	provider, capability, clientSecret string
	scopes                             []string
	keyStdin                           bool
	name                               string
}

func connectCmd(env *Env, prefix string, cmd *cobra.Command) *cobra.Command {
	var f connectFlags
	fl := cmd.Flags()
	fl.BoolVar(&f.addAccount, "add-account", false, "add a separate login when the provider cannot identify the account")
	fl.IntVar(&f.connectionID, "connection-id", 0, "renew this existing OAuth connection with --provider and --capability")
	fl.StringVar(&f.provider, "provider", "", "a registry service id - see `"+prefix+" providers`")
	fl.StringVar(&f.capability, "capability", "", "scope set to request (default: provider-specific)")
	fl.StringVar(&f.clientSecret, "client-secret", "", "path to your own OAuth client-secret JSON (bring-your-own-app)")
	fl.StringArrayVar(&f.scopes, "scopes", nil, "one or more OAuth scopes (with --client-secret)")
	fl.BoolVar(&f.keyStdin, "key-stdin", false, "a pasted-key provider: read the key from stdin (agents/CI) instead of a hidden prompt")
	// --scopes takes every word after it, as argparse's nargs="+" does, so this command reads its
	// own arguments.
	cmd.DisableFlagParsing = true
	cmd.RunE = func(cmd *cobra.Command, raw []string) error {
		args, err := parseScopes(cmd.Flags(), raw)
		if err != nil {
			return err
		}
		if help, _ := cmd.Flags().GetBool("help"); help {
			return cmd.Help()
		}
		if len(args) > 1 {
			return fmt.Errorf("unrecognized arguments: %s", strings.Join(args[1:], " "))
		}
		if len(args) == 1 {
			f.name = args[0]
		}
		if cmd.Flags().Changed("connection-id") && (f.connectionID <= 0 || f.provider == "" || f.capability == "" || f.name != "" || f.keyStdin || f.clientSecret != "") {
			return output.Fail("--connection-id needs a positive ID, --provider and --capability, without a new name or credentials")
		}
		if f.addAccount && (f.provider == "" || f.connectionID != 0 || f.keyStdin || f.clientSecret != "") {
			return output.Fail("--add-account needs an OAuth --provider without --connection-id or credentials")
		}
		return env.connect(f)
	}
	return cmd
}

// parseScopes parses a connect command line, where a bare --scopes consumes every following word
// that is not an option.
func parseScopes(fs *pflag.FlagSet, raw []string) ([]string, error) {
	var rewritten []string
	for i := 0; i < len(raw); i++ {
		if raw[i] == "--" {
			rewritten = append(rewritten, raw[i:]...)
			break
		}
		if raw[i] != "--scopes" {
			rewritten = append(rewritten, raw[i])
			continue
		}
		n := 0
		for i+1 < len(raw) && !looksLikeOption(raw[i+1]) {
			i++
			n++
			rewritten = append(rewritten, "--scopes="+raw[i])
		}
		if n == 0 {
			return nil, errors.New("argument --scopes: expected at least one argument")
		}
	}
	if err := fs.Parse(rewritten); err != nil {
		return nil, err
	}
	return fs.Args(), nil
}

// looksLikeOption is argparse's test for a word that starts an option rather than being a value.
func looksLikeOption(s string) bool {
	return strings.HasPrefix(s, "-") && s != "-" && !negativeNumber.MatchString(s) && !strings.Contains(s, " ")
}

var negativeNumber = regexp.MustCompile(`^-\d+$|^-\d*\.\d+$`)

var oauthPollInterval = 2 * time.Second

func pollOAuth(c *api.Client, state string) (*ojson.Object, error) {
	r, err := c.Do(api.Request{Path: "/oauth/status/" + state})
	if err != nil || r.Status == 429 || r.Status >= 500 {
		return nil, nil
	}
	if r.Status >= 400 {
		return nil, registryFailure(r)
	}
	return responseObject(r), nil
}

func (e *Env) connect(f connectFlags) error {
	var b *ojson.Object
	switch {
	case f.provider != "":
		if pasted := e.pastedKeyProvider(f.provider); pasted != nil {
			if f.connectionID != 0 || f.addAccount {
				return output.Fail("--connection-id and --add-account require an OAuth provider")
			}
			return e.connectPastedKey(f, pasted)
		}
		if f.keyStdin {
			return output.Fail("--key-stdin is for providers connected with a pasted key; %s "+
				"isn't one here (see `treg connections providers`)", f.provider)
		}
		b = ojson.Ordered("provider", f.provider)
		if f.connectionID != 0 {
			b.Set("connection_id", f.connectionID)
		}
		if f.name != "" {
			b.Set("name", f.name)
		}
		if f.capability != "" {
			b.Set("capability", f.capability)
		}
	case f.clientSecret != "":
		var err error
		if b, err = byoBody(f); err != nil {
			return err
		}
	default:
		return output.Fail("give --provider <service> to use treg's app (see `treg connections providers`), " +
			"or --client-secret <file> to bring your own")
	}
	c := e.Client()
	headers := jsonHeader
	if f.provider != "" && f.connectionID == 0 && !f.addAccount {
		headers = append(headers, [2]string{"X-Treg-Check-Connections", "1"})
	}
	r, err := e.do(c, api.Request{Method: "POST", Path: "/oauth/start", Body: ojson.Compact(b), Header: headers})
	if err != nil {
		return err
	}
	if r.Status != 200 {
		return e.Out.Show(r)
	}
	d := responseObject(r)
	if rows, ok := d.Value("existing_connections").([]any); ok && len(rows) > 0 {
		var choices []string
		for _, row := range rows {
			if entry, ok := row.(*ojson.Object); ok {
				label := fmt.Sprintf("%s (ID %s)", entry.String("name"), ojson.Text(entry.Value("id")))
				if entry.Value("keeps_access") == false {
					label += " needs broader access"
				}
				choices = append(choices, label)
			}
		}
		return output.Fail("Already connected: %s. Sign in with the original login using --connection-id ID --capability %s, or use --add-account for a separate login.", strings.Join(choices, ", "), d.String("capability"))
	}
	if guidance := d.Value("connect_guidance"); ojson.Truthy(guidance) {
		outln("\n" + ojson.Text(guidance))
	}
	outf("\n1. Ensure this redirect URI is allowed:\n   %s\n", ojson.Text(d.Value("redirect_uri")))
	outf("\n2. Open to authorize:\n   %s\n\nWaiting…\n", ojson.Text(d.Value("consent_url")))
	for range 150 {
		time.Sleep(oauthPollInterval)
		s, err := pollOAuth(c, d.String("state"))
		if err != nil {
			return err
		}
		switch s.Value("status") {
		case "done":
			line := "✅ Connected. New oauth secret id: " + ojson.Text(s.Value("secret_id"))
			if name := ojson.Text(s.Value("name")); name != "" {
				line += " (" + name + ")"
			}
			outln(line)
			return nil
		case "error":
			return output.Fail("❌ Failed: %s", ojson.Text(s.Value("detail")))
		}
	}
	return output.Fail("Timed out waiting for authorization.")
}

// pastedKeyProvider is the registry's entry for a service connected by pasting a key, else nil;
// an unreachable or unreadable listing is nil too, so /oauth/start gives the registry's answer.
func (e *Env) pastedKeyProvider(service string) *ojson.Object {
	r, err := e.Client().Do(api.Request{Path: "/oauth/providers"})
	if err != nil || r.Status != 200 {
		return nil
	}
	v, err := ojson.Decode(r.Body)
	listing, ok := v.([]any)
	if err != nil || !ok {
		return nil
	}
	for _, p := range listing {
		entry, ok := p.(*ojson.Object)
		if !ok || entry.Value("service") != service {
			continue
		}
		if kind := entry.Value("auth_kind"); kind == "key" || kind == "token" {
			return entry
		}
		return nil
	}
	return nil
}

// connectPastedKey reads the key without echo, or from stdin with --key-stdin, so it never lands on
// the command line; stdin is read only when asked, as an agent's idle pipe would hang the read. A
// provider that signs with a pair reads both halves before sending either.
func (e *Env) connectPastedKey(f connectFlags, provider *ojson.Object) error {
	label := ojson.Text(orDefault(provider.Value("token_label"), "API key"))
	service := ojson.Text(provider.Value("service"))
	display := ojson.Text(orDefault(provider.Value("display_name"), service))
	extraLabel := ""
	if ojson.Truthy(provider.Value("needs_extra_credential")) && ojson.Truthy(provider.Value("extra_credential_label")) {
		extraLabel = ojson.Text(provider.Value("extra_credential_label"))
	}
	if f.name != "" || f.capability != "" || f.clientSecret != "" || len(f.scopes) > 0 {
		return output.Fail("%s is connected with a pasted %s; a name, --capability, "+
			"--client-secret and --scopes don't apply", display, label)
	}
	var key, extra string
	switch {
	case f.keyStdin:
		if term.IsTerminal(os.Stdin) {
			return output.Fail("--key-stdin reads a piped %s; at a terminal, drop it to get a hidden prompt", label)
		}
		raw, _ := io.ReadAll(os.Stdin)
		piped := string(raw)
		if extraLabel == "" {
			key = piped
			break
		}
		var lines []string
		for line := range strings.SplitSeq(piped, "\n") {
			if l := providers.Strip(line); l != "" {
				lines = append(lines, l)
			}
		}
		if len(lines) > 0 {
			key = lines[0]
		}
		if len(lines) > 1 {
			extra = lines[1]
		}
	case term.IsTerminal(os.Stdin):
		if setup := provider.Value("setup_url"); ojson.Truthy(setup) {
			outf("Get your %s: %s\n", label, ojson.Text(setup))
		}
		var err error
		if key, err = prompt.Hidden(fmt.Sprintf("Paste your %s %s (input hidden): ", display, label)); err == nil && extraLabel != "" {
			extra, err = prompt.Hidden(fmt.Sprintf("Paste your %s %s (input hidden): ", display, extraLabel))
		}
		if err != nil {
			return output.Fail("\ncancelled - nothing was connected")
		}
	default:
		return output.Fail("no terminal to prompt for the %s: pipe it in with --key-stdin, e.g. "+
			"`pbpaste | treg connections connect --provider %s --key-stdin`", label, service)
	}
	if providers.Strip(key) == "" {
		return output.Fail("no %s given - nothing was connected", label)
	}
	if extraLabel != "" && providers.Strip(extra) == "" {
		hint := ""
		if f.keyStdin {
			hint = ": pipe it as the second line after the " + label
		}
		return output.Fail("%s also needs your %s%s - nothing was connected", display, extraLabel, hint)
	}
	c := e.Client()
	r, err := e.do(c, api.Request{Method: "POST", Path: "/connections/token",
		Body: ojson.Compact(ojson.Ordered("provider", service, "token", providers.Strip(key))), Header: jsonHeader})
	if err != nil {
		return err
	}
	if r.Status == 200 && extraLabel != "" {
		secretID := ojson.Text(responseObject(r).Value("id"))
		r, err = e.do(c, api.Request{Method: "POST", Path: "/connections/" + secretID + "/extra-credential",
			Body: ojson.Compact(ojson.Ordered("value", providers.Strip(extra))), Header: jsonHeader})
		if err != nil {
			return err
		}
	}
	if r.Status != 200 {
		if err := e.Out.Show(r); err != nil {
			return err
		}
		// A 2xx other than 200 still connected nothing.
		return &output.Exit{Code: 1}
	}
	d := responseObject(r)
	outf("✅ Connected %s. Connection id: %s (%s)\n", display, ojson.Text(d.Value("id")), ojson.Text(d.Value("name")))
	return nil
}

// byoBody is a bring-your-own-app start request from the provider's OAuth client JSON on disk.
func byoBody(f connectFlags) (*ojson.Object, error) {
	if f.name == "" {
		return nil, output.Fail("a name is required when bringing your own client secret")
	}
	text, err := readText(f.clientSecret)
	if err != nil {
		if _, ok := errors.AsType[*os.PathError](err); ok {
			return nil, output.Fail("could not read client-secret JSON %s: %s", quote(f.clientSecret), osError(err, f.clientSecret))
		}
		return nil, output.Fail("could not read client-secret JSON %s: %s", quote(f.clientSecret), err)
	}
	parsed, err := ojson.Loads(text)
	if err != nil {
		return nil, output.Fail("could not read client-secret JSON %s: %s", quote(f.clientSecret), err)
	}
	cs, _ := parsed.(*ojson.Object)
	var block any = cs
	if v := cs.Value("installed"); ojson.Truthy(v) {
		block = v
	} else if v := cs.Value("web"); ojson.Truthy(v) {
		block = v
	}
	o, ok := block.(*ojson.Object)
	if !ok || !ojson.Truthy(o.Value("client_id")) || !ojson.Truthy(o.Value("client_secret")) {
		return nil, output.Fail("client-secret JSON is missing client_id / client_secret (expected a Google OAuth client file)")
	}
	get := func(key, fallback string) any {
		if v, ok := o.Get(key); ok {
			return v
		}
		return fallback
	}
	scopes := make([]any, len(f.scopes))
	for i, s := range f.scopes {
		scopes[i] = s
	}
	return ojson.Ordered("name", f.name, "client_id", o.Value("client_id"), "client_secret", o.Value("client_secret"),
		"auth_uri", get("auth_uri", "https://accounts.google.com/o/oauth2/auth"),
		"token_uri", get("token_uri", "https://oauth2.googleapis.com/token"), "scopes", scopes), nil
}

// orDefault is Python's `value or fallback`.
func orDefault(v any, fallback string) any {
	if ojson.Truthy(v) {
		return v
	}
	return fallback
}
