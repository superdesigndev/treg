package app

import (
	"bytes"
	"encoding/json/v2"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"runtime"
	"strings"
	"testing"

	"github.com/superdesigndev/treg/cli/internal/buildinfo"
	"github.com/superdesigndev/treg/cli/internal/update"
)

// lastEvent runs one invocation that ends in a usage error, in a fresh config directory, and
// returns the properties of the usage event it queued.
func lastEvent(t *testing.T, argv ...string) map[string]any {
	t.Helper()
	_, p := queuedEvent(t, "http://127.0.0.1:9", usageError, argv...)
	if p["command"] != "usage_error" {
		t.Fatalf("%v recorded %v", argv, p["command"])
	}
	return p
}

// queuedEvent runs one invocation against registry in a fresh config directory, and returns the
// name and properties of the first usage event it queued.
func queuedEvent(t *testing.T, registry string, wantCode int, argv ...string) (string, map[string]any) {
	t.Helper()
	flush := startFlush
	startFlush = func(string, http.RoundTripper) {}
	t.Cleanup(func() { startFlush = flush })
	dir := t.TempDir()
	t.Setenv("HOME", dir)
	t.Setenv("USERPROFILE", dir)
	t.Setenv("TREG_CONFIG", filepath.Join(dir, "config.json"))
	t.Setenv("TREG_URL", registry)
	t.Setenv("TREG_TELEMETRY", "1")
	t.Setenv("DO_NOT_TRACK", "")
	t.Setenv("TREG_NO_AUTO_UPDATE", "1")
	t.Setenv("TREG_SESSION_ID", "task-1")
	if code := Main(argv, io.Discard); code != wantCode {
		t.Fatalf("%v exited %d, want %d", argv, code, wantCode)
	}
	raw, err := os.ReadFile(filepath.Join(dir, "telemetry-queue.jsonl"))
	if err != nil {
		t.Fatalf("%v queued nothing: %v", argv, err)
	}
	lines := bytes.Split(bytes.TrimSpace(raw), []byte("\n"))
	var event struct {
		Event      string         `json:"event"`
		Properties map[string]any `json:"properties"`
	}
	if err := json.Unmarshal(lines[0], &event); err != nil {
		t.Fatal(err)
	}
	return event.Event, event.Properties
}

func TestABackgroundUpdateRecordsHowItEnded(t *testing.T) {
	defer func(v string) { buildinfo.Version = v }(buildinfo.Version)
	for _, c := range []struct {
		build, answer string
		code          int
		want          map[string]any
	}{
		{"1.0.0", "502", 1, map[string]any{"outcome": "check_failed", "detail": "http_502", "from_version": "1.0.0"}},
		{"9.0.0", "1.2.3", 0, map[string]any{"outcome": "up_to_date", "to_version": "1.2.3"}},
		{"1.0.0", "1.2.3", 1, map[string]any{"outcome": "failed", "reason": "no_key", "to_version": "1.2.3"}},
	} {
		buildinfo.Version = c.build
		registry := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if c.answer == "502" {
				w.WriteHeader(502)
				return
			}
			archive := update.ArchiveName(c.answer, runtime.GOOS, runtime.GOARCH)
			fmt.Fprintf(w, `{"version":%q,"archive":%q,"url":"http://x.invalid/%s"}`, c.answer, archive, archive)
		}))
		name, p := queuedEvent(t, registry.URL, c.code, "__update")
		registry.Close()
		if name != "cli_update_completed" {
			t.Fatalf("%s: queued %s", c.answer, name)
		}
		for k, v := range c.want {
			if p[k] != v {
				t.Errorf("%s on %s: %s = %v, want %v (event %v)", c.answer, c.build, k, p[k], v, p)
			}
		}
	}
}

func TestACallThatGotNoAnswerSaysWhy(t *testing.T) {
	for _, c := range []struct {
		argv []string
		want string
	}{
		{[]string{"call", "tikhub.tiktok.user.profile", "--query", "no-equals-sign"}, "bad_input"},
		{[]string{"call", "tikhub.tiktok.user.profile", "--data", "@/nonexistent/body.json"}, "bad_input"},
		{[]string{"call", "tikhub.tiktok.user.profile"}, "connection_refused"},
	} {
		_, p := queuedEvent(t, "http://127.0.0.1:9", 1, c.argv...)
		if p["command"] != "call" || p["error"] != c.want || p["status_class"] != nil {
			t.Errorf("%v: command %v error %v status_class %v, want error %s",
				c.argv, p["command"], p["error"], p["status_class"], c.want)
		}
	}
}

func TestTheSearchAliasIsRecordedAsCatalogSearch(t *testing.T) {
	for _, c := range []struct {
		argv  []string
		alias any
	}{
		{[]string{"search", "tiktok"}, "search"},
		{[]string{"catalog", "search", "tiktok"}, nil},
	} {
		_, p := queuedEvent(t, "http://127.0.0.1:9", 1, c.argv...)
		if p["command"] != "catalog_search" || p["alias"] != c.alias {
			t.Errorf("%v: command %v alias %v, want catalog_search %v", c.argv, p["command"], p["alias"], c.alias)
		}
	}
}

func TestAUsageErrorNamesOnlyCommandWords(t *testing.T) {
	for _, c := range []struct {
		argv                 []string
		in, missing, unknown string
		options              string
	}{
		{[]string{"with", "--", "ls"}, "", "with", "", ""},
		{[]string{"claude"}, "", "with", "", ""},
		{[]string{"hub", "ls"}, "", "hub", "", ""},
		{[]string{"frobnicate"}, "", "", "frobnicate", ""},
		{[]string{"org", "budgets"}, "org", "org_budgets", "", ""},
		{[]string{"org", "frobnicate"}, "org", "", "frobnicate", ""},
		{[]string{"skill", "frob"}, "skill", "", "frob", ""},
		{[]string{"org", "ls", "--bogus"}, "org_ls", "", "", "--bogus"},
		{[]string{"org", "join"}, "org_join", "", "", ""},
		{[]string{"whoami", "acme-corp"}, "whoami", "", "", ""},
		{[]string{"sk-live-4f9a"}, "", "", "", ""},
		{[]string{"Search"}, "", "", "", ""},
		{[]string{"/tmp/notes"}, "", "", "", ""},
		{[]string{"abcdefghijklmnopqrstuvwxy"}, "", "", "", ""},
	} {
		p := lastEvent(t, c.argv...)
		in, _ := p["in_command"].(string)
		missing, _ := p["missing_command"].(string)
		unknown, _ := p["unknown_command"].(string)
		var options []string
		if list, ok := p["options"].([]any); ok {
			for _, o := range list {
				options = append(options, o.(string))
			}
		}
		if in != c.in || missing != c.missing || unknown != c.unknown || strings.Join(options, ",") != c.options {
			t.Errorf("%v: in_command %q missing_command %q unknown_command %q options %v, want %q %q %q %q",
				c.argv, in, missing, unknown, options, c.in, c.missing, c.unknown, c.options)
		}
	}
}

func TestPopOrgKeepsTheSlugAndTheRest(t *testing.T) {
	for _, c := range []struct {
		in   []string
		org  string
		rest []string
	}{
		{[]string{"--org", "beta-team", "org", "ls"}, "beta-team", []string{"org", "ls"}},
		{[]string{"call", "x", "--org=acme"}, "acme", []string{"call", "x"}},
		{[]string{"whoami"}, "", []string{"whoami"}},
	} {
		org, rest, err := popOrg(append([]string(nil), c.in...))
		if err != nil || org != c.org || !reflect.DeepEqual(rest, c.rest) {
			t.Errorf("popOrg(%v) = %q %v %v", c.in, org, rest, err)
		}
	}
	if _, _, err := popOrg([]string{"call", "--org"}); err == nil {
		t.Error("a trailing --org was accepted")
	}
}

func hintsRegistry(t *testing.T) (*httptest.Server, *[]http.Header) {
	t.Helper()
	var calls []http.Header
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasPrefix(r.URL.Path, "/call/") {
			w.WriteHeader(404)
			return
		}
		calls = append(calls, r.Header.Clone())
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"ok":true}`)
	}))
	t.Cleanup(srv.Close)
	return srv, &calls
}

func TestCallDeclaresSupportedHints(t *testing.T) {
	for _, flags := range [][]string{
		nil,
		{"--await"},
		{"--header", "x-treg-org: team-b"},
	} {
		argv := append([]string{"call", "example.search"}, flags...)
		srv, calls := hintsRegistry(t)
		t.Setenv("TREG_TOKEN", "tok-a")
		queuedEvent(t, srv.URL, 0, argv...)
		if len(*calls) != 1 {
			t.Fatalf("%v made %d calls", argv, len(*calls))
		}
		if got := (*calls)[0].Values("X-Treg-Hints"); len(got) != 1 || got[0] != "review,mark,feedback" {
			t.Errorf("%v declared %q", argv, got)
		}
	}
}

func TestRepeatedHintsHeadersBecomeTheLastOneTyped(t *testing.T) {
	for _, argv := range [][]string{
		{"call", "example.search", "--await", "-H", "X-Treg-Hints: review", "-H", "x-treg-hints: mark", "-H", "X-Treg-Hints: feedback"},
		{"call", "example.search", "-H", "X-Treg-Hints: review", "-H", "x-treg-hints: mark", "-H", "X-Treg-Hints: feedback"},
	} {
		srv, calls := hintsRegistry(t)
		t.Setenv("TREG_TOKEN", "tok-a")
		queuedEvent(t, srv.URL, 0, argv...)
		if got := (*calls)[0].Values("X-Treg-Hints"); len(got) != 1 || got[0] != "feedback" {
			t.Errorf("%v declared %q", argv, got)
		}
	}
}

func TestConfigSavesTheSpendingThresholdAndTheTelemetryAnswer(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "config.json")
	t.Setenv("HOME", dir)
	t.Setenv("USERPROFILE", dir)
	t.Setenv("TREG_CONFIG", path)
	// The command writes into agents' skill folders, which these move out of HOME.
	for _, name := range []string{"CLAUDE_CONFIG_DIR", "CODEX_HOME", "COPILOT_HOME", "XDG_CONFIG_HOME"} {
		t.Setenv(name, filepath.Join(dir, name))
	}
	t.Setenv("TREG_TELEMETRY", "")
	t.Setenv("DO_NOT_TRACK", "")
	t.Setenv("TREG_NO_AUTO_UPDATE", "1")
	saved := func() map[string]any {
		raw, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		var v map[string]any
		if err := json.Unmarshal(raw, &v); err != nil {
			t.Fatal(err)
		}
		return v
	}
	for _, bad := range []string{"-1", "NaN"} {
		if Main([]string{"config", "--ask-above=" + bad}, io.Discard) == 0 {
			t.Errorf("--ask-above %s was accepted", bad)
		}
	}
	if Main([]string{"config", "--ask-above", "0", "--telemetry", "on"}, io.Discard) != 0 {
		t.Fatal("config failed")
	}
	if v := saved(); v["ask_above_usd"] != 0.0 || v["telemetry"] != true {
		t.Fatalf("saved %v", v)
	}
	if Main([]string{"config", "--telemetry", "off"}, io.Discard) != 0 {
		t.Fatal("config failed")
	}
	if v := saved(); v["ask_above_usd"] != 0.0 || v["telemetry"] != false {
		t.Fatalf("saved %v", v)
	}
	if _, err := os.Stat(filepath.Join(dir, "analytics-id")); err == nil {
		t.Error("turning telemetry off kept the installation id")
	}
}

func TestUnknownCommandWithHelpExitsTwoAndSuppressesHelp(t *testing.T) {
	for _, c := range []struct {
		argv     []string
		wantCode int
		wantErr  string
	}{
		{[]string{"nosuchcmd", "--help"}, usageError, `unknown command "nosuchcmd" for "treg"`},
		{[]string{"nosuchcmd", "-h"}, usageError, `unknown command "nosuchcmd" for "treg"`},
		{[]string{"org", "nosuchcmd", "--help"}, usageError, `unknown command "nosuchcmd" for "treg org"`},
		{[]string{"--help"}, 0, ""},
		{[]string{"org", "--help"}, 0, ""},
		{[]string{"org", "ls", "--help"}, 0, ""},
	} {
		var stderr bytes.Buffer
		flush := startFlush
		startFlush = func(string, http.RoundTripper) {}
		t.Cleanup(func() { startFlush = flush })
		dir := t.TempDir()
		t.Setenv("HOME", dir)
		t.Setenv("USERPROFILE", dir)
		t.Setenv("TREG_CONFIG", filepath.Join(dir, "config.json"))
		t.Setenv("TREG_URL", "http://127.0.0.1:9")
		t.Setenv("TREG_TELEMETRY", "")
		t.Setenv("DO_NOT_TRACK", "1")
		t.Setenv("TREG_NO_AUTO_UPDATE", "1")
		code := Main(c.argv, &stderr)
		if code != c.wantCode {
			t.Errorf("%v exited %d, want %d", c.argv, code, c.wantCode)
		}
		if c.wantErr != "" && !strings.Contains(stderr.String(), c.wantErr) {
			t.Errorf("%v stderr = %q, want containing %q", c.argv, stderr.String(), c.wantErr)
		}
		if c.wantErr == "" && c.wantCode == 0 && strings.Contains(stderr.String(), "unknown command") {
			t.Errorf("%v stderr = %q, should not contain unknown command error", c.argv, stderr.String())
		}
	}
}
