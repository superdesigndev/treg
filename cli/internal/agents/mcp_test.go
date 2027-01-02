package agents

import (
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/superdesigndev/treg/cli/internal/ojson"
)

// The expected files are what the Python CLI's mcp_install writes for the same input.

func writeCase(t *testing.T, text string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "cfg")
	if err := os.WriteFile(path, []byte(text), 0o644); err != nil {
		t.Fatal(err)
	}
	return path
}

func read(t *testing.T, path string) string {
	t.Helper()
	b, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

func cursorEntry(url, token string) *ojson.Object {
	return ojson.Ordered("url", url, "headers", bearer(token))
}

func TestJSONMergeKeepsEverythingElse(t *testing.T) {
	path := writeCase(t, `{"mcpServers": {"other": {"url": "x"}, "treg": {"old": 1}}, "theme": "dark", "n": 1.50, "u": "é"}`)
	status, _ := writeJSONAgent(path, "mcpServers", "treg", cursorEntry("https://treg.to/mcp/", "tok-ü"), false)
	want := `{"mcpServers": {"other": {"url": "x"}, "treg": {"url": "https://treg.to/mcp/", "headers": {"Authorization": "Bearer tok-ü"}}}, "theme": "dark", "n": 1.50, "u": "é"}`
	if status != OK || read(t, path) != want {
		t.Fatalf("status %s, got:\n%s", status, read(t, path))
	}
	if runtime.GOOS != "windows" {
		if info, _ := os.Stat(path); info.Mode().Perm() != 0o600 {
			t.Errorf("mode %v, want 0600", info.Mode().Perm())
		}
	}
}

func TestJSONMergeChangesOnlyTheEntryInTheFilesOwnStyle(t *testing.T) {
	path := writeCase(t, "{\n\t\"theme\": \"tokyonight\",\n\t\"mcp\": {\n\t\t\"treg\": { \"url\": \"old\" },\n"+
		"\t\t\"github\": { \"type\": \"local\", \"command\": [\"npx\", \"-y\"] }\n\t},\n\t\"keybinds\": { \"leader\": \"ctrl+x\" }\n}")
	writeJSONAgent(path, "mcp", "treg", ojson.Ordered("type", "remote", "url", "https://treg.to/mcp/", "headers", bearer("tok")), false)
	want := "{\n\t\"theme\": \"tokyonight\",\n\t\"mcp\": {\n\t\t\"treg\": {\n\t\t\t\"type\": \"remote\",\n\t\t\t\"url\": \"https://treg.to/mcp/\",\n" +
		"\t\t\t\"headers\": {\n\t\t\t\t\"Authorization\": \"Bearer tok\"\n\t\t\t}\n\t\t},\n" +
		"\t\t\"github\": { \"type\": \"local\", \"command\": [\"npx\", \"-y\"] }\n\t},\n\t\"keybinds\": { \"leader\": \"ctrl+x\" }\n}"
	if got := read(t, path); got != want {
		t.Fatalf("got:\n%s", got)
	}
}

func TestJSONMergeAddsTheEntryAfterTheLastOne(t *testing.T) {
	path := writeCase(t, "{\n    \"mcpServers\": {\n        \"other\": {\"url\": \"x\"}\n    }\n}\n")
	writeJSONAgent(path, "mcpServers", "treg", cursorEntry("https://treg.to/mcp/", "tok"), false)
	want := "{\n    \"mcpServers\": {\n        \"other\": {\"url\": \"x\"},\n        \"treg\": {\n            \"url\": \"https://treg.to/mcp/\",\n" +
		"            \"headers\": {\n                \"Authorization\": \"Bearer tok\"\n            }\n        }\n    }\n}\n"
	if got := read(t, path); got != want {
		t.Fatalf("got:\n%s", got)
	}
}

func TestJSONMergeAddsAMissingServerList(t *testing.T) {
	path := writeCase(t, "{\n  \"theme\": \"dark\"\n}\n")
	writeJSONAgent(path, "mcpServers", "treg", cursorEntry("u", "tok"), false)
	want := "{\n  \"theme\": \"dark\",\n  \"mcpServers\": {\n    \"treg\": {\n      \"url\": \"u\",\n      \"headers\": {\n" +
		"        \"Authorization\": \"Bearer tok\"\n      }\n    }\n  }\n}\n"
	if got := read(t, path); got != want {
		t.Fatalf("got:\n%s", got)
	}
}

func TestJSONMergeKeepsCRLF(t *testing.T) {
	path := writeCase(t, "{\r\n  \"mcpServers\": {\r\n    \"treg\": {\"url\": \"old\"}\r\n  }\r\n}\r\n")
	writeJSONAgent(path, "mcpServers", "treg", cursorEntry("u", "tok"), true)
	if got := read(t, path); got != "{\r\n  \"mcpServers\": {\r\n    \"treg\": {\r\n      \"url\": \"u\"\r\n    }\r\n  }\r\n}\r\n" {
		t.Fatalf("got:\n%q", got)
	}
}

func TestJSONMergeKeepsHeadersThatNameAnEnvironmentVariable(t *testing.T) {
	for _, ref := range []string{"Bearer {env:TREG_TOKEN}", "Bearer ${env:TREG_TOKEN}", "Bearer ${input:treg-key}"} {
		path := writeCase(t, `{"mcp": {"treg": {"url": "old", "headers": {"Authorization": "`+ref+`"}}}}`)
		writeJSONAgent(path, "mcp", "treg", ojson.Ordered("url", "https://treg.to/mcp/", "headers", bearer("tok-secret")), false)
		got := read(t, path)
		if strings.Contains(got, "tok-secret") || !strings.Contains(got, ref) || !strings.Contains(got, "https://treg.to/mcp/") {
			t.Fatalf("%s: got:\n%s", ref, got)
		}
	}
}

func TestJSONMergeKeepsAnEnvironmentHeaderButRefreshesALiteralToken(t *testing.T) {
	for _, key := range []string{"Authorization", "authorization"} {
		path := writeCase(t, `{"mcp": {"treg": {"url": "old", "headers": {"`+key+`": "Bearer tok-old", "X-Org": "{env:ORG}"}}}}`)
		writeJSONAgent(path, "mcp", "treg", ojson.Ordered("url", "u", "headers", bearer("tok-new")), false)
		want := `{"mcp": {"treg": {"url": "u", "headers": {"` + key + `": "Bearer tok-new", "X-Org": "{env:ORG}"}}}}`
		if got := read(t, path); got != want {
			t.Fatalf("got:\n%s", got)
		}
	}
}

func TestJSONMergeReplacesALiteralToken(t *testing.T) {
	path := writeCase(t, `{"mcp": {"treg": {"url": "old", "headers": {"Authorization": "Bearer tok-old"}}}}`)
	writeJSONAgent(path, "mcp", "treg", ojson.Ordered("url", "u", "headers", bearer("tok-new")), false)
	if got := read(t, path); got != `{"mcp": {"treg": {"url": "u", "headers": {"Authorization": "Bearer tok-new"}}}}` {
		t.Fatalf("got:\n%s", got)
	}
}

func TestJSONMergeReplacesANonObjectServerList(t *testing.T) {
	path := writeCase(t, `{"mcpServers": [1, 2], "a": true}`)
	writeJSONAgent(path, "mcpServers", "treg", cursorEntry("https://treg.to/mcp/", "tok-ü"), false)
	want := `{"mcpServers": {"treg": {"url": "https://treg.to/mcp/", "headers": {"Authorization": "Bearer tok-ü"}}}, "a": true}`
	if got := read(t, path); got != want {
		t.Fatalf("got:\n%s", got)
	}
}

func TestJSONMergeRefusesANonObjectFile(t *testing.T) {
	path := writeCase(t, `[1]`)
	if status, detail := writeJSONAgent(path, "mcp", "treg", cursorEntry("u", "t"), false); status != Failed || detail != path+" is not a JSON object" {
		t.Fatalf("%s %s", status, detail)
	}
	if read(t, path) != "[1]" {
		t.Fatal("a refused file was rewritten")
	}
}

func TestJSONOAuthDropsTheHeader(t *testing.T) {
	path := filepath.Join(t.TempDir(), "new", "mcp.json")
	writeJSONAgent(path, "mcpServers", "treg", cursorEntry("https://treg.to/mcp/", "t"), true)
	if got := read(t, path); got != "{\n  \"mcpServers\": {\n    \"treg\": {\n      \"url\": \"https://treg.to/mcp/\"\n    }\n  }\n}\n" {
		t.Fatalf("got:\n%s", got)
	}
}

func TestCodexCutsTheOldTableAndItsTwin(t *testing.T) {
	path := writeCase(t, "model = \"o3\"\n\n[mcp_servers.treg]\nurl = \"https://old/mcp/\"\nbearer_token_env_var = \"TREG_TOKEN\"\n\n"+
		"[mcp_servers.twin]\nurl = \"https://treg.to/mcp/\"\n\n[profiles.x]\na = 1\n")
	status, detail := writeCodex(path, "treg", "https://treg.to/mcp/", "tok-1")
	want := "model = \"o3\"\n\n[profiles.x]\na = 1\n\n[mcp_servers.treg]\nurl = \"https://treg.to/mcp/\"\n" +
		"http_headers = { \"Authorization\" = \"Bearer tok-1\" }\n"
	if status != OK || read(t, path) != want {
		t.Fatalf("%s %s, got:\n%s", status, detail, read(t, path))
	}
}

func TestCodexReadsCRLFAsPythonDoes(t *testing.T) {
	path := writeCase(t, "model = \"o3\"\r\n\r\n[mcp_servers.treg]\r\nurl = \"https://old/mcp/\"\r\n\r\n[x]\r\nb = 2\r\n")
	writeCodex(path, "treg", "https://treg.to/mcp/", "")
	if got := read(t, path); got != "model = \"o3\"\n\n[x]\nb = 2\n\n[mcp_servers.treg]\nurl = \"https://treg.to/mcp/\"\n" {
		t.Fatalf("got:\n%q", got)
	}
}

func TestCodexRefusesASurvivingSubTable(t *testing.T) {
	old := "[mcp_servers.treg]\nurl = \"a\"\n\n[mcp_servers.treg.env]\nK = \"v\"\n"
	path := writeCase(t, old)
	status, detail := writeCodex(path, "treg", "https://treg.to/mcp/", "tok-1")
	if status != Failed || !strings.Contains(detail, "a sub-table of [mcp_servers.treg] survived") || read(t, path) != old {
		t.Fatalf("%s %s", status, detail)
	}
}

func TestCodexRefusesInvalidTOML(t *testing.T) {
	path := writeCase(t, "this is = = not toml")
	if status, _ := writeCodex(path, "treg", "u", "t"); status != Failed {
		t.Fatal("invalid TOML was edited")
	}
}

func TestWrapMatchesTextwrap(t *testing.T) {
	got := Wrap(manualAgents[1].how, 76)
	want := []string{
		"dsh has no MCP config file to write - a server is a row in a PROFILE's",
		"config layer. Install the bundle instead, which carries that row: `dsh",
		"plugin --profile <name> add github:superdesigndev/treg`. The row stays",
		"disabled until TREG_TOKEN is in the environment dsh starts in, so export it",
		"and restart dsh.",
	}
	if strings.Join(got, "\n") != strings.Join(want, "\n") {
		t.Fatalf("got %q", got)
	}
	if got := Wrap(oauthManualHow, 76); len(got) != 3 || got[2] != "it." {
		t.Fatalf("got %q", got)
	}
}

// GitHub Copilot's user MCP file: `mcpServers` with a Streamable HTTP entry, the shape
// docs.github.com and VS Code document for $COPILOT_HOME/mcp-config.json (default ~/.copilot).
func copilotHomes(t *testing.T) (string, string) {
	t.Helper()
	h := t.TempDir()
	t.Setenv("HOME", h)
	t.Setenv("USERPROFILE", h)
	t.Setenv("PATH", t.TempDir())
	t.Setenv("XDG_CONFIG_HOME", filepath.Join(h, ".config"))
	t.Setenv("COPILOT_HOME", "")
	return h, filepath.Join(h, ".copilot")
}

func copilotResult(t *testing.T, out Installed) Result {
	t.Helper()
	for _, r := range out.Results {
		if r.Display == CopilotDisplay {
			return r
		}
	}
	t.Fatalf("no %s result in %+v", CopilotDisplay, out.Results)
	return Result{}
}

func TestCopilotGetsAnHTTPEntryBesideItsOtherServers(t *testing.T) {
	_, dir := copilotHomes(t)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	cfg := filepath.Join(dir, "mcp-config.json")
	if err := os.WriteFile(cfg, []byte(`{"mcpServers": {"gh": {"type": "local", "command": "x", "tools": ["*"]}}}`), 0o644); err != nil {
		t.Fatal(err)
	}
	out := InstallMCP("https://treg.to", "treg", Auth{Token: "tok"})
	if r := copilotResult(t, out); r.Status != OK || r.Detail != cfg {
		t.Fatalf("result %+v", r)
	}
	want := `{"mcpServers": {"gh": {"type": "local", "command": "x", "tools": ["*"]}, ` +
		`"treg": {"type": "http", "url": "https://treg.to/mcp/", "headers": {"Authorization": "Bearer tok"}, "tools": ["*"]}}}`
	if got := read(t, cfg); got != want {
		t.Fatalf("got:\n%s", got)
	}
	if runtime.GOOS != "windows" {
		if info, _ := os.Stat(cfg); info.Mode().Perm() != 0o600 {
			t.Errorf("mode %v, want 0600", info.Mode().Perm())
		}
	}
}

func TestCopilotOAuthEntryCarriesTheURLOnly(t *testing.T) {
	_, dir := copilotHomes(t)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	InstallMCP("https://treg.to/", "treg", Auth{OAuth: true})
	got := read(t, filepath.Join(dir, "mcp-config.json"))
	if strings.Contains(got, "headers") || !strings.Contains(got, `"url": "https://treg.to/mcp/"`) {
		t.Fatalf("got:\n%s", got)
	}
}

func TestCopilotHomeReplacesTheDefaultDirectory(t *testing.T) {
	h, dir := copilotHomes(t)
	custom := filepath.Join(h, "elsewhere")
	if err := os.MkdirAll(custom, 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("COPILOT_HOME", custom)
	out := InstallMCP("https://treg.to", "treg", Auth{Token: "tok"})
	if r := copilotResult(t, out); r.Status != OK || r.Detail != filepath.Join(custom, "mcp-config.json") {
		t.Fatalf("result %+v", r)
	}
	if Exists(dir) {
		t.Fatalf("%s was created although COPILOT_HOME is set", dir)
	}
}

func TestCopilotIsLeftAloneWhenNotInstalled(t *testing.T) {
	_, dir := copilotHomes(t)
	for _, r := range InstallMCP("https://treg.to", "treg", Auth{Token: "tok"}).Results {
		if r.Display == CopilotDisplay {
			t.Fatalf("unexpected result %+v", r)
		}
	}
	if Exists(dir) {
		t.Fatalf("%s was created", dir)
	}
}

func TestJSONMergeReadsTrickyStringsAndKeys(t *testing.T) {
	path := writeCase(t, `{"note": "}{\"]\\", "mcpServers": {"x": ["{", "}"], "treg": {"url": "old"}}, "z": [1, {"a": "]"}]}`)
	writeJSONAgent(path, "mcpServers", "treg", ojson.Ordered("url", "u"), false)
	want := `{"note": "}{\"]\\", "mcpServers": {"x": ["{", "}"], "treg": {"url": "u"}}, "z": [1, {"a": "]"}]}`
	if got := read(t, path); got != want {
		t.Fatalf("got:\n%s", got)
	}
}

func TestJSONMergeFindsAnEscapedKey(t *testing.T) {
	path := writeCase(t, `{"mcpServers": {"treg": {"url": "old"}, "b": 1}}`)
	writeJSONAgent(path, "mcpServers", "treg", ojson.Ordered("url", "u"), false)
	if got := read(t, path); got != `{"mcpServers": {"treg": {"url": "u"}, "b": 1}}` {
		t.Fatalf("got:\n%s", got)
	}
}

func TestURLOnlyKeepsAnEnvironmentHeaderAndDropsALiteralToken(t *testing.T) {
	for old, want := range map[string]string{
		`{"Authorization": "Bearer {env:TREG_TOKEN}"}`:            `{"mcp": {"treg": {"url": "u", "headers": {"Authorization": "Bearer {env:TREG_TOKEN}"}}}}`,
		`{"Authorization": "Bearer tok-old", "X-Org": "{env:O}"}`: `{"mcp": {"treg": {"url": "u", "headers": {"X-Org": "{env:O}"}}}}`,
		`{"Authorization": "Bearer tok-old"}`:                     `{"mcp": {"treg": {"url": "u"}}}`,
	} {
		path := writeCase(t, `{"mcp": {"treg": {"url": "old", "headers": `+old+`}}}`)
		r := jsonResult(path, "mcp", "treg", ojson.Ordered("url", "u", "headers", bearer("")), Auth{}, "sign in")
		if got := read(t, path); got != want {
			t.Errorf("got:\n%s\nwant:\n%s", got, want)
		}
		if signedIn := strings.Contains(want, "Authorization"); signedIn != (r.SignIn == "") {
			t.Errorf("%s: sign-in step %q", old, r.SignIn)
		}
	}
}
