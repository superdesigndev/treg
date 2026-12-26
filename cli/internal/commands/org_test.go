package commands

import (
	"encoding/json/jsontext"
	"io"
	"net/http"
	"strings"
	"testing"

	"github.com/superdesigndev/treg/cli/internal/ojson"
	"github.com/superdesigndev/treg/cli/internal/prompt"
)

func TestAgentNewSendsOnlyExplicitSettings(t *testing.T) {
	env := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
		switch r.Method + " " + r.URL.Path {
		case "GET /orgs":
			io.WriteString(w, `[{"org_id":7,"slug":"old-team","active":true}]`)
		case "POST /orgs/7/agents":
			io.Copy(w, r.Body)
		default:
			t.Errorf("unexpected request: %s %s", r.Method, r.URL.Path)
			http.NotFound(w, r)
		}
	}, false)
	for _, tc := range []struct{ flags, want string }{
		{"", `{"name":"bot"}`},
		{"--role viewer", `{"name":"bot","role":"viewer"}`},
		{"--role member", `{"name":"bot","role":"member"}`},
		{"--cap 0", `{"name":"bot","daily_call_cap":0}`},
		{"--cap -1", `{"name":"bot","daily_call_cap":-1}`},
		{"--local-run on", `{"name":"bot","local_run_enabled":true}`},
		{"--local-run off", `{"name":"bot","local_run_enabled":false}`},
		{"--tools ,", `{"name":"bot","tool_access":[]}`},
		{"--tools=", `{"name":"bot","tool_access":[]}`},
		{"--tools a,b", `{"name":"bot","tool_access":["a","b"]}`},
		{"--all-tools", `{"name":"bot","tool_access":null}`},
		{"--all-tools=false", `{"name":"bot"}`},
		{"--all-tools=false --tools a", `{"name":"bot","tool_access":["a"]}`},
		{"--projects ,", `{"name":"bot","project_access":[]}`},
		{"--all-projects", `{"name":"bot","project_access":null}`},
		{"--all-projects=false", `{"name":"bot"}`},
		{"--projects docs --all-projects=false", `{"name":"bot","project_access":["docs"]}`},
		{"--pin Customer=c1", `{"name":"bot","pinned_tags":{"customer":"c1"}}`},
	} {
		t.Run("bot "+tc.flags, func(t *testing.T) {
			var out strings.Builder
			env.Out.Out = &out
			cmd := orgAgentNewCmd(env)
			cmd.SetArgs(strings.Fields("bot " + tc.flags))
			if err := cmd.Execute(); err != nil {
				t.Fatal(err)
			}
			body := jsontext.Value(out.String())
			if err := body.Compact(); err != nil || string(body) != tc.want {
				t.Errorf("posted %s, want %s", body, tc.want)
			}
		})
	}
}

func TestAgentNewRejectsConflictingFlags(t *testing.T) {
	env := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
		t.Errorf("unexpected request: %s %s", r.Method, r.URL.Path)
	}, false)
	for _, flags := range []string{"--tools a --all-tools", "--projects docs --all-projects"} {
		cmd := orgAgentNewCmd(env)
		cmd.SetArgs(strings.Fields("bot " + flags))
		cmd.SilenceErrors, cmd.SilenceUsage = true, true
		if err := cmd.Execute(); err == nil || !strings.Contains(err.Error(), "mutually exclusive") {
			t.Errorf("%s: got %v, want conflicting flags", flags, err)
		}
	}
}

func TestAgentToolAccessPrompt(t *testing.T) {
	for _, tc := range []struct {
		name, answer string
		picked       []int
		want         string
		wantErr      bool
	}{
		{"enter", "", nil, "", false},
		{"all", "y", nil, "null", false},
		{"some", "n", []int{1}, `["b"]`, false},
		{"none", "n", []int{}, "[]", false},
		{"all checked", "n", []int{0, 1}, "null", false},
		{"cancel", "n", nil, "", true},
		{"invalid", "?", nil, "", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			line := func(string) (string, error) { return tc.answer, nil }
			checkbox := func(string, []prompt.Choice) ([]int, bool) {
				if tc.answer != "n" {
					t.Fatal("unexpected checklist")
				}
				return tc.picked, tc.picked != nil
			}
			got, supplied, err := promptToolAccess([]string{"a", "b"}, line, checkbox)
			if (err != nil) != tc.wantErr || supplied != (tc.want != "") {
				t.Fatalf("supplied=%t, err=%v", supplied, err)
			}
			if supplied && string(ojson.Compact(got)) != tc.want {
				t.Errorf("got %v, want %s", got, tc.want)
			}
		})
	}
}
