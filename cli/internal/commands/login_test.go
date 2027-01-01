package commands

import (
	"encoding/base64"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/superdesigndev/treg/cli/internal/config"
	"github.com/superdesigndev/treg/cli/internal/output"
)

const priorLogin = `{ "token": "old-key", "active_org": "old-team", "email": "old@example.com", "identity": true, "keep": 42 }`

func loginEnv(t *testing.T, handler http.HandlerFunc, fresh bool) *Env {
	t.Helper()
	server := httptest.NewServer(handler)
	t.Cleanup(server.Close)
	dir := t.TempDir()
	t.Setenv("HOME", dir)
	t.Setenv("TREG_CONFIG", filepath.Join(dir, "config.json"))
	t.Setenv("TREG_URL", server.URL)
	t.Setenv("TREG_TELEMETRY", "0")
	t.Setenv("TREG_TOKEN", "")
	t.Setenv("TREG_ORG", "")
	t.Setenv("TREG_REF", "")
	if !fresh {
		writeFiles(t, dir, map[string]string{"config.json": priorLogin})
	}
	return NewEnv(config.Load(), false, "")
}

func assertRefusal(t *testing.T, err error, fresh bool, fragments ...string) {
	t.Helper()
	if exit, ok := err.(*output.Exit); !ok || exit.Code != 1 {
		t.Fatalf("expected exit 1, got %v", err)
	}
	for _, part := range fragments {
		if !strings.Contains(err.Error(), part) {
			t.Errorf("missing %q in %q", part, err)
		}
	}
	data, readErr := os.ReadFile(config.Path())
	if fresh {
		if !os.IsNotExist(readErr) {
			t.Error("failed first login wrote a config")
		}
	} else if readErr != nil || string(data) != priorLogin {
		t.Error("failed command changed the saved login")
	}
}

func TestInteractiveLogin(t *testing.T) {
	const teams = `[{"slug":"other"},{"slug":"acme","active":true}]`
	const disabled = `{"org":"acme","default_key_state":"disabled","token":"disabled-key"}`
	const active = `{"org":"acme","default_key_state":"active","token":"acme-key"}`
	for _, flow := range []string{"email", "github", "browser"} {
		for _, tc := range []struct {
			name, orgs               string
			status                   int
			body, problem, wantToken string
		}{
			{"disabled", teams, 200, disabled, "disabled", ""},
			{"disabled-conflict", teams, 409, `{"detail":"disabled by admin","default_key_state":"disabled"}`, "disabled by admin", ""},
			{"first-login", teams, 200, disabled, "disabled", ""},
			{"revoked", teams, 401, `{"detail":"revoked key"}`, "revoked key", ""},
			{"disabled-401", teams, 401, `{"detail":"disabled key"}`, "disabled key", ""},
			{"sso", teams, 403, `{"detail":"use SSO"}`, "use SSO", ""},
			{"unavailable", teams, 503, "down", "503", ""},
			{"invalid-key", teams, 200, `{"org":"other","token":"wrong"}`, "did not return", ""},
			{"invalid-teams", "null", 0, "", "Invalid team list", ""},
			{"invalid-json", "[", 0, "", "Invalid team list", ""},
			{"lookup-failed", "", 0, "", "503", ""},
			{"no-teams", "[]", 0, "", "", "candidate"},
			{"old-registry", teams, 404, "", "", "candidate"},
			{"success", teams, 200, active, "", "acme-key"},
			{"explicit", `[{"slug":"other","active":true},{"slug":"acme"}]`, 200, active, "", "acme-key"},
		} {
			t.Run(flow+"/"+tc.name, func(t *testing.T) {
				fresh := tc.name == "first-login"
				browser := flow == "browser"
				pinned := browser && tc.status != 0 && tc.name != "disabled-401"
				login := `{"email":"new@example.com","token":"candidate"}`
				if pinned {
					login = `{"email":"new@example.com","token":"candidate","active_org":"acme"}`
				}
				e := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
					token := r.Header.Get("X-Treg-Token")
					if token != "" && token != "candidate" {
						t.Error("request used an unrelated credential")
					}
					switch r.Method + " " + r.URL.Path {
					case "POST /auth/email/start", "POST /auth/github/device/start", "POST /auth/cli/start":
						io.WriteString(w, `{"login_id":"login-id","code":"ABCD","user_code":"AB-CD","expires_in":60}`)
					case "POST /auth/email/verify", "POST /auth/github/device/poll", "GET /auth/cli/poll":
						if !browser {
							http.SetCookie(w, &http.Cookie{Name: "treg_session", Value: "new-session"})
						}
						io.WriteString(w, login)
					case "GET /orgs":
						if pinned || token != "candidate" || r.Header.Get("X-Treg-Org") != "" {
							t.Error("unexpected team lookup or stale credential")
						}
						if tc.orgs == "" {
							w.WriteHeader(503)
						}
						io.WriteString(w, tc.orgs)
					case "GET /auth/cli-token":
						if tc.status == 0 || r.Header.Get("X-Treg-Org") != "acme" {
							t.Error("unexpected exchange")
							w.WriteHeader(500)
							return
						}
						if browser && token != "candidate" || !browser && (token != "" || r.Header.Get("Cookie") != "treg_session=new-session") {
							t.Error("exchange did not use the new login")
						}
						w.WriteHeader(tc.status)
						io.WriteString(w, tc.body)
					default:
						t.Errorf("unexpected request %s %s", r.Method, r.URL.Path)
						w.WriteHeader(500)
					}
				}, fresh)
				t.Setenv("TREG_TOKEN", "environment-key")
				t.Setenv("TREG_ORG", "unrelated-team")
				if tc.name == "explicit" {
					e.OrgOverride = "acme"
				}
				writeFiles(t, filepath.Dir(config.Path()), map[string]string{"ad-link": "abc123", "ref": "partner", "stdin": "123456\n"})
				input, err := os.Open(config.Sibling("stdin"))
				if err != nil {
					t.Fatal(err)
				}
				defer input.Close()
				in, open, githubWait, browserWait := os.Stdin, openURL, githubMinPoll, browserPollInterval
				os.Stdin, openURL, githubMinPoll, browserPollInterval = input, func(string) error { return nil }, 0, 0
				defer func() { os.Stdin, openURL, githubMinPoll, browserPollInterval = in, open, githubWait, browserWait }()
				cmd := Root(e)
				args := []string{"login"}
				switch flow {
				case "email":
					args = append(args, "--email", "new@example.com")
				case "github":
					args = append(args, "--github")
					if tc.problem != "" {
						args = append(args, "--source", "tool")
					}
				}
				cmd.SetArgs(args)
				err = cmd.Execute()
				problem := tc.problem
				if !browser && tc.status == 404 {
					problem = "404"
				}
				if problem != "" {
					assertRefusal(t, err, fresh, problem, "Saved login unchanged")
					if tc.status != 0 && (!strings.Contains(err.Error(), "acme") || !strings.Contains(err.Error(), "treg login")) {
						t.Errorf("missing team or recovery advice in %v", err)
					}
					if strings.Contains(problem, "disabled") && !strings.Contains(err.Error(), e.Registry()+"/app#orgs/keys") {
						t.Errorf("missing API Keys link in %v", err)
					}
					if pendingAdLink() != "abc123" || pendingRef() != "partner" || e.Cfg.Token == "candidate" {
						t.Error("failed login consumed local state")
					}
					return
				}
				if err != nil {
					t.Fatal(err)
				}
				wantOrg := "acme"
				if tc.orgs == "[]" {
					wantOrg = ""
				}
				cfg := config.Load()
				if cfg.Token != tc.wantToken || cfg.ActiveOrg != wantOrg || cfg.Email != "new@example.com" || !cfg.Identity {
					t.Error("saved the wrong login or team")
				}
				if browser && pendingAdLink() != "" || (pendingRef() != "") != (wantOrg == "") {
					t.Error("wrong ad-link or partner code after success")
				}
			})
		}
	}
}

func TestLoginDoesNotExchangeTheSavedKeyForAnOrgOverride(t *testing.T) {
	e := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/auth/me" || r.Header.Get("X-Treg-Token") != "candidate" || r.Header.Get("X-Treg-Org") != "" {
			t.Error("unexpected request during token verification")
		}
		io.WriteString(w, `{"email":"new@example.com","org":"acme"}`)
	}, false)
	e.OrgOverride = "other"
	cmd := Root(e)
	cmd.SetArgs([]string{"login", "--token", "candidate"})
	if err := cmd.Execute(); err != nil {
		t.Fatal(err)
	}
	if saved := config.Load(); saved.Token != "candidate" || saved.ActiveOrg != "acme" {
		t.Error("org override interfered with login")
	}
}

func TestBootstrapTokenCannotReplaceTheSavedTeamKey(t *testing.T) {
	token := base64.RawURLEncoding.EncodeToString([]byte(`{"scp":"bootstrap"}`)) + ".test"
	e := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Treg-Token") != token {
			t.Error("request used a different credential")
		}
		switch r.URL.Path {
		case "/auth/me":
			io.WriteString(w, `{"email":"name@example.com"}`)
		case "/orgs":
			io.WriteString(w, `[{"slug":"acme"}]`)
		default:
			t.Errorf("unexpected request %s", r.URL.Path)
		}
	}, false)
	assertRefusal(t, e.loginWithToken(token), false, "temporary login token", "treg login")
}

func TestManagedKeyRefusals(t *testing.T) {
	for _, tc := range []struct {
		name               string
		args               []string
		viaHeader, fromEnv bool
		want               string
	}{
		{"token", []string{"login", "--token", "candidate"}, true, true, "Saved login unchanged"},
		{"whoami", []string{"whoami"}, false, true, "TREG_TOKEN"},
		{"balance", []string{"balance"}, true, false, "active saved key"},
		{"org-use", []string{"org", "use", "beta"}, false, false, "Active team unchanged"},
		{"mcp", []string{"mcp", "install"}, false, false, "nothing was written"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
				if tc.name == "token" && (r.Header.Get("X-Treg-Token") != "candidate" || r.Header.Get("X-Treg-Org") != "") {
					t.Error("did not verify the supplied token on its own")
				}
				switch r.URL.Path {
				case "/orgs":
					if tc.name == "org-use" {
						io.WriteString(w, `[{"slug":"beta"}]`)
					} else {
						w.WriteHeader(403)
					}
				case "/auth/me", "/auth/cli-token":
					body := `{"detail":"disabled key","hint":"admin recovery"}`
					if tc.viaHeader {
						w.Header().Set("X-Treg-Error-Code", "disabled_key")
						body = `{"hint":"admin recovery"}`
					}
					w.WriteHeader(401)
					io.WriteString(w, body)
				default:
					t.Errorf("unexpected request %s", r.URL.Path)
				}
			}, false)
			if tc.fromEnv {
				t.Setenv("TREG_TOKEN", "environment-key")
			}
			t.Setenv("PATH", "")
			dir := filepath.Dir(config.Path())
			writeFiles(t, dir, map[string]string{".cursor/mcp.json": "{}", ".codex/config.toml": "# existing"})
			cmd := Root(e)
			cmd.SetArgs(tc.args)
			err := cmd.Execute()
			assertRefusal(t, err, false, "disabled key", "admin recovery", tc.want)
			if strings.Contains(err.Error(), "could not switch to") || e.Cfg.Token != "old-key" || e.Cfg.ActiveOrg != "old-team" {
				t.Error("blamed the destination or modified the active login")
			}
			for path, original := range map[string]string{".cursor/mcp.json": "{}", ".codex/config.toml": "# existing"} {
				if raw, err := os.ReadFile(filepath.Join(dir, path)); err != nil || string(raw) != original {
					t.Errorf("changed %s", path)
				}
			}
		})
	}
}

func TestSetupCodeLoginStopsBeforeUsingTheCode(t *testing.T) {
	for _, tc := range []struct {
		name  string
		setup func(t *testing.T)
		want  string
	}{
		{"environment token", func(t *testing.T) { t.Setenv("TREG_TOKEN", "environment-key") }, "TREG_TOKEN is set"},
		{"unwritable config", func(t *testing.T) {
			file := filepath.Join(t.TempDir(), "file")
			writeFiles(t, filepath.Dir(file), map[string]string{"file": ""})
			t.Setenv("TREG_CONFIG", filepath.Join(file, "config.json"))
		}, "could not save"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e := loginEnv(t, func(http.ResponseWriter, *http.Request) { t.Error("the code was sent") }, true)
			tc.setup(t)
			cmd := Root(e)
			cmd.SetArgs([]string{"login", "--code", "tsc_x"})
			err := cmd.Execute()
			if err == nil || !strings.Contains(err.Error(), tc.want) || !strings.Contains(err.Error(), "was not used") {
				t.Fatalf("got %v", err)
			}
		})
	}
}
