package commands

import (
	"encoding/json/v2"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"sync"
	"testing"

	"github.com/superdesigndev/treg/cli/internal/config"
)

// githubLogin signs in through a fake registry whose /orgs lists teams, or fails with orgsStatus
// when that is not 200; it returns the saved config and the names of the teams the CLI asked the
// registry to create.
func githubLogin(t *testing.T, source string, teams []map[string]any, orgsStatus, createStatus int) (*config.Config, []string) {
	t.Helper()
	var mu sync.Mutex
	var created []string
	registry := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		defer mu.Unlock()
		switch r.Method + " " + r.URL.Path {
		case "POST /auth/github/device/start":
			io.WriteString(w, `{"login_id":"l1","verification_uri":"http://x.invalid","user_code":"AB-CD","expires_in":60}`)
		case "POST /auth/github/device/poll":
			io.WriteString(w, `{"token":"e30.identity","email":"dana.ok+l30d@example.com"}`)
		case "GET /orgs":
			if r.Header.Get("X-Treg-Token") != "e30.identity" {
				t.Error("team list did not use the bootstrap token")
			}
			w.WriteHeader(orgsStatus)
			_ = json.MarshalWrite(w, teams)
		case "GET /auth/cli-token":
			io.WriteString(w, `{"org":"acme","token":"acme-key"}`)
		case "POST /orgs":
			if r.Header.Get("X-Treg-Token") != "e30.identity" {
				t.Error("first team creation did not use the bootstrap token")
			}
			var body map[string]string
			_ = json.UnmarshalRead(r.Body, &body)
			created = append(created, body["name"])
			status := createStatus
			if body["name"] == firstTeamName {
				status = 200
			}
			w.WriteHeader(status)
			if status == 200 {
				teams = []map[string]any{{"slug": "dana-ok", "active": true}}
				io.WriteString(w, `{"org":"dana-ok","token":"team-key"}`)
			} else {
				io.WriteString(w, `{"detail":"reserved_name"}`)
			}
		default:
			t.Errorf("unexpected %s %s", r.Method, r.URL.Path)
			w.WriteHeader(404)
		}
	}))
	t.Cleanup(registry.Close)
	dir := t.TempDir()
	t.Setenv("TREG_CONFIG", filepath.Join(dir, "config.json"))
	t.Setenv("TREG_URL", registry.URL)
	t.Setenv("TREG_REF", "")
	t.Setenv("TREG_TOKEN", "unrelated")
	poll, open := githubMinPoll, openURL
	githubMinPoll, openURL = 0, func(string) error { return nil }
	t.Cleanup(func() { githubMinPoll, openURL = poll, open })
	err := NewEnv(config.Load(), false, "").loginWithGitHub(source)
	if orgsStatus != 200 && err == nil {
		t.Fatal("team lookup failure reported success")
	}
	if orgsStatus == 200 && err != nil {
		t.Fatal(err)
	}
	return config.Load(), created
}

func TestAToolStartedGitHubSignUpWithoutATeamCreatesOne(t *testing.T) {
	cfg, created := githubLogin(t, "last30days", nil, 200, 200)
	if len(created) != 1 || created[0] != "dana.ok" {
		t.Fatalf("created %v, want one team named after the email", created)
	}
	if cfg.ActiveOrg != "dana-ok" || cfg.Token != "team-key" {
		t.Fatalf("active %q token %q: the saved key must be the new team's", cfg.ActiveOrg, cfg.Token)
	}
}

func TestAGitHubSignInCreatesNoTeamWithoutASourceOrWithATeam(t *testing.T) {
	if cfg, created := githubLogin(t, "", nil, 200, 200); len(created) != 0 || cfg.ActiveOrg != "" {
		t.Fatalf("without --source: created %v, active %q", created, cfg.ActiveOrg)
	}
	acme := []map[string]any{{"slug": "acme", "active": true}}
	if cfg, created := githubLogin(t, "last30days", acme, 200, 200); len(created) != 0 || cfg.ActiveOrg != "acme" {
		t.Fatalf("with a team: created %v, active %q", created, cfg.ActiveOrg)
	}
}

func TestARefusedTeamNameFallsBackToMyTeam(t *testing.T) {
	cfg, created := githubLogin(t, "last30days", nil, 200, 422)
	if len(created) != 2 || created[1] != firstTeamName || cfg.ActiveOrg != "dana-ok" || cfg.Token != "team-key" {
		t.Fatalf("created %v, active %q, token %q: a reserved name must not leave the person without a team",
			created, cfg.ActiveOrg, cfg.Token)
	}
}

func TestAFailingRegistryLeavesTheSignInAsItWas(t *testing.T) {
	cfg, created := githubLogin(t, "last30days", nil, 200, 503)
	if len(created) != 1 || cfg.ActiveOrg != "" || cfg.Token != "e30.identity" {
		t.Fatalf("created %v, active %q, token %q", created, cfg.ActiveOrg, cfg.Token)
	}
}

func TestAFailedTeamLookupCreatesNoTeam(t *testing.T) {
	cfg, created := githubLogin(t, "last30days", nil, 503, 200)
	if len(created) != 0 || cfg.ActiveOrg != "" || cfg.Token != "" {
		t.Fatalf("created %v, active %q, token %q: a returning user would get a second team", created, cfg.ActiveOrg, cfg.Token)
	}
}
