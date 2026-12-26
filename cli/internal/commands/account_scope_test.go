package commands

import (
	"encoding/base64"
	"encoding/json/v2"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/superdesigndev/treg/cli/internal/config"
)

func runCommand(t *testing.T, e *Env, args ...string) (string, error) {
	t.Helper()
	stdout := os.Stdout
	file, err := os.CreateTemp(t.TempDir(), "stdout")
	if err != nil {
		t.Fatal(err)
	}
	os.Stdout, e.Out.Out, e.Out.Stdout = file, file, file
	defer func() {
		os.Stdout, e.Out.Out, e.Out.Stdout = stdout, stdout, stdout
		file.Close()
	}()
	cmd := Root(e)
	cmd.SetArgs(args)
	err = cmd.Execute()
	data, readErr := os.ReadFile(file.Name())
	if readErr != nil {
		t.Fatal(readErr)
	}
	return string(data), err
}

func teamToken(org string) string {
	payload := fmt.Sprintf(`{"scp":"team","org":%q}`, org)
	return base64.RawURLEncoding.EncodeToString([]byte(payload)) + ".test"
}

func TestFixedTeamOverrideChecksBeforeActing(t *testing.T) {
	for _, argv := range [][]string{{"org", "agent-new", "bot"}, {"tool", "ls"}, {"mcp", "install"}, {"org", "members"}} {
		for _, env := range []bool{false, true} {
			t.Run(fmt.Sprint(argv, env), func(t *testing.T) {
				calls := 0
				e := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
					calls++
					if r.URL.Path != "/auth/me" || r.Header.Get("X-Treg-Org") != "" || r.Header.Get("X-Treg-Token") != "fixed" {
						t.Errorf("unexpected request %s", r.URL.Path)
					}
					io.WriteString(w, `{"org":"actual","org_id":3,"email":"agent@example.com"}`)
				}, false)
				if env {
					t.Setenv("TREG_TOKEN", "fixed")
					t.Setenv("TREG_ORG", "old-team")
				} else {
					e.Cfg.Token, e.Cfg.Identity, e.OrgOverride = "fixed", false, "old-team"
				}
				if e.pickOrg([]orgRow{{Slug: "actual", Active: true}}) != nil {
					t.Fatal("explicit target fell back to active")
				}
				t.Setenv("PATH", "")
				_, err := runCommand(t, e, argv...)
				assertRefusal(t, err, false, "old-team", "actual", "cannot switch teams")
				if calls != 1 {
					t.Errorf("sent %d requests", calls)
				}
			})
		}
	}
}

func TestOneCommandKeyNeverReplacesSavedKey(t *testing.T) {
	token := teamToken("renamed")
	e := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/auth/cli-token":
			if r.Header.Get("X-Treg-Org") != "before" {
				t.Error("wrong exchange target")
			}
			fmt.Fprintf(w, `{"org":"renamed","token":%q}`, token)
		case "/orgs":
			io.WriteString(w, `[{"slug":"renamed"},{"slug":"old-team","active":true}]`)
		case "/tools", "/auth/me":
			if r.Header.Get("X-Treg-Token") != token || r.Header.Get("X-Treg-Org") != "renamed" {
				t.Error("did not send canonical team key")
			}
			io.WriteString(w, "[]")
		default:
			t.Errorf("unexpected %s", r.URL.Path)
		}
	}, false)
	e.OrgOverride = "before"
	if _, err := runCommand(t, e, "tool", "ls"); err != nil {
		t.Fatal(err)
	}
	if got, err := e.verifiedMCPToken(); err != nil || got != token {
		t.Fatal("MCP install would use a different key")
	}
	e.Cfg.Email = "changed@example.com"
	if err := e.Save(); err != nil {
		t.Fatal(err)
	}
	if cfg := config.Load(); cfg.Email != e.Cfg.Email || cfg.ActiveOrg != "old-team" || cfg.Token != "old-key" {
		t.Error("exchange persisted")
	}
	if _, err := runCommand(t, e, "org", "use", "before"); err != nil {
		t.Fatal(err)
	}
	if cfg := config.Load(); cfg.ActiveOrg != "renamed" || cfg.Token != token {
		t.Error("did not save canonical team")
	}
}

func TestRefuseUnrelatedOrDisabledExchange(t *testing.T) {
	for _, tc := range []struct {
		status     int
		body, want string
	}{
		{200, `{"org":"beta","token":null,"default_key_state":"disabled"}`, "/app#orgs/keys"},
		{409, `{"detail":"destination disabled","default_key_state":"disabled"}`, "/app#orgs/keys"},
		{200, `{"org":"wrong","token":"opaque"}`, "different team"},
		{200, fmt.Sprintf(`{"org":"wrong","token":%q}`, teamToken("wrong")), "different team"},
		{200, fmt.Sprintf(`{"org":"beta","token":%q}`, teamToken("wrong")), "did not return"},
	} {
		for _, args := range [][]string{{"org", "use", "beta"}, {"tool", "ls"}} {
			e := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
				switch r.URL.Path {
				case "/orgs":
					io.WriteString(w, `[{"slug":"beta"},{"slug":"wrong"}]`)
				case "/auth/cli-token":
					w.WriteHeader(tc.status)
					io.WriteString(w, tc.body)
				default:
					t.Errorf("unexpected %s", r.URL.Path)
				}
			}, false)
			e.OrgOverride = "beta"
			_, err := runCommand(t, e, args...)
			assertRefusal(t, err, false, tc.want)
			if tc.status == 409 && !strings.Contains(err.Error(), "destination disabled") {
				t.Error(err)
			}
		}
	}
}

func TestNoExchangeForAccountChanges(t *testing.T) {
	for _, args := range [][]string{{"logout"}, {"config", "--channel", "beta"}, {"org", "join", "code"}, {"accept", "new"}, {"org", "create", "new"}} {
		e := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
			switch r.URL.Path {
			case "/invites/mine":
				io.WriteString(w, `[{"org":"new","id":1}]`)
			case "/orgs", "/invites/accept", "/invites/1/accept":
				io.WriteString(w, `{"org":"new","token":"new-key"}`)
			default:
				t.Errorf("unexpected %s", r.URL.Path)
			}
		}, false)
		e.OrgOverride = "disabled"
		if _, err := runCommand(t, e, args...); err != nil {
			t.Fatal(err)
		}
		org, token := "new", "new-key"
		switch args[0] {
		case "logout":
			org, token = "", ""
		case "config":
			org, token = "old-team", "old-key"
		}
		if cfg := config.Load(); cfg.ActiveOrg != org || cfg.Token != token {
			t.Errorf("wrong saved identity after %v", args)
		}
	}
}

func TestEnvironmentTokenIsIndependent(t *testing.T) {
	e := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/orgs" || r.Method != "POST" || r.Header.Get("X-Treg-Org") != "" {
			t.Error("sent unrelated request or stale team")
		}
		io.WriteString(w, `{"org":"made","token":"new"}`)
	}, false)
	t.Setenv("TREG_TOKEN", teamToken("external"))
	if e.Client().Org != "external" {
		t.Error("wrong env team")
	}
	t.Setenv("TREG_TOKEN", "fixed")
	if e.Client().Org != "" {
		t.Error("inherited saved team")
	}
	_, err := runCommand(t, e, "org", "use", "x")
	assertRefusal(t, err, false, "TREG_TOKEN")
	if _, err := runCommand(t, e, "org", "create", "made"); err != nil {
		t.Fatal(err)
	}
	if b, _ := os.ReadFile(config.Path()); string(b) != priorLogin {
		t.Error("environment wrote login")
	}
}

func TestWhoamiUsesOnlyRegistryIdentity(t *testing.T) {
	for _, tc := range []struct {
		status     int
		body, want string
	}{
		{401, `{"detail":"revoked key"}`, "revoked key"},
		{403, `{"detail":"sign in through this team's SSO"}`, "SSO"},
		{403, `{"detail":"org suspended"}`, "suspended"},
		{503, `{"detail":"unavailable"}`, "unavailable"},
		{200, `{}`, "invalid response"}, {200, `null`, "invalid response"}, {200, `no`, "invalid response"},
		{200, `{"email":"agent@example.com","org_id":4,"org":"actual","role":"viewer"}`, ""},
		{200, `{"email":"agent@example.com"}`, ""},
		{200, `{"email":"agent@example.com","org_id":4,"role":"viewer"}`, ""},
	} {
		e := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path == "/orgs" && strings.Contains(tc.body, `"org_id":4,"role"`) {
				io.WriteString(w, `[{"slug":"wrong","active":true},{"org_id":4,"slug":"actual"}]`)
				return
			}
			if r.URL.Path == "/orgs" && tc.body == `{"email":"agent@example.com"}` {
				io.WriteString(w, `[{"slug":"actual","role":"viewer","active":true}]`)
				return
			}
			if r.URL.Path != "/auth/me" {
				t.Errorf("unexpected %s", r.URL.Path)
			}
			w.WriteHeader(tc.status)
			io.WriteString(w, tc.body)
		}, false)
		e.JSON = true
		out, err := runCommand(t, e, "whoami")
		if tc.want != "" {
			assertRefusal(t, err, false, tc.want)
			if out != "" {
				t.Errorf("printed identity despite refusal: %s", out)
			}
			continue
		}
		var who map[string]string
		if err != nil || json.Unmarshal([]byte(out), &who) != nil || who["team"] != "actual" || who["role"] != "viewer" || who["email"] != "agent@example.com" {
			t.Errorf("whoami: %s %v", out, err)
		}
	}
}

func TestExplicitInteractiveLogin(t *testing.T) {
	for _, tc := range []struct{ teams, problem string }{
		{`[{"slug":"old","active":true},{"slug":"target","org_id":2}]`, ""},
		{`[{"slug":"old","active":true}]`, "not available"},
		{`[]`, "not available"},
		{`[{"slug":"target","suspended":true}]`, "suspended"},
		{`[{"slug":"target","sso_required":true}]`, "SSO"},
	} {
		e := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
			switch r.URL.Path {
			case "/orgs":
				if r.Method != "GET" {
					t.Error("auto-created a team")
				}
				io.WriteString(w, tc.teams)
			case "/auth/cli-token":
				if r.Header.Get("X-Treg-Org") != "target" || r.Header.Get("X-Treg-Token") != "" {
					t.Error("wrong login session")
				}
				io.WriteString(w, `{"org":"target","token":"new-key"}`)
			case "/orgs/2/settings":
				if r.Header.Get("X-Treg-Token") != "new-key" {
					t.Error("wrong credential")
				}
				io.WriteString(w, "{}")
			default:
				t.Errorf("unexpected %s", r.URL.Path)
			}
		}, false)
		e.OrgOverride = "target"
		err := e.finishLogin(loginResult{Token: "bootstrap", Email: "new@example.com"}, nil, "tool", false)
		if tc.problem != "" {
			assertRefusal(t, err, false, tc.problem)
			continue
		}
		if err != nil || config.Load().ActiveOrg != "target" || e.OrgOverride != "" {
			t.Errorf("selected wrong team: %v", err)
		}
	}
}

func TestBrowserPairingSavesOnlyApprovedPinnedKey(t *testing.T) {
	oldOpen, interval := openURL, browserPollInterval
	openURL, browserPollInterval = func(string) error { return nil }, 0
	defer func() { openURL, browserPollInterval = oldOpen, interval }()
	for _, tc := range []struct{ target, claim string }{{"beta", "beta"}, {"other", "beta"}, {"beta", "other"}} {
		e := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
			switch r.URL.Path {
			case "/auth/cli/start":
				io.WriteString(w, `{"login_id":"pair"}`)
			case "/auth/cli/poll":
				fmt.Fprintf(w, `{"token":%q,"email":"new@example.com","active_org":"beta"}`, teamToken(tc.claim))
			default:
				t.Errorf("unexpected %s", r.URL.Path)
				w.WriteHeader(503)
			}
		}, false)
		writeFiles(t, filepath.Dir(config.Path()), map[string]string{"ad-link": "abc123", "ref": "partner"})
		e.OrgOverride = tc.target
		err := e.loginInBrowser()
		if tc.target != "beta" || tc.claim != "beta" {
			assertRefusal(t, err, false, "different team")
			if pendingAdLink() == "" || pendingRef() == "" {
				t.Fatal("spent pending state on refusal")
			}
		} else if err != nil || config.Load().Token != teamToken("beta") || pendingRef() != "" || pendingAdLink() != "" {
			t.Fatalf("pairing: %v", err)
		}
	}
}

func TestBrowserPollDeadline(t *testing.T) {
	oldOpen, now, sleep := openURL, browserNow, browserSleep
	defer func() { openURL, browserNow, browserSleep = oldOpen, now, sleep }()
	openURL = func(string) error { return nil }
	for _, tc := range []struct {
		start string
		ttl   time.Duration
		polls int
	}{
		{`{"login_id":"x"}`, 10 * time.Minute, 319},
		{`{"login_id":"x","expires_in":4}`, 4 * time.Second, 3},
	} {
		elapsed, calls := time.Duration(0), 0
		start := time.Now()
		browserNow = func() time.Time { return start.Add(elapsed) }
		browserSleep = func(d time.Duration) {
			want := time.Second
			if elapsed >= 3*time.Minute {
				want = 3 * time.Second
			}
			if d != want {
				t.Fatalf("wait at %v: %v", elapsed, d)
			}
			elapsed += d
		}
		e := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path == "/auth/cli/start" {
				io.WriteString(w, tc.start)
				return
			}
			calls++
			io.WriteString(w, `{"status":"pending"}`)
		}, false)
		assertRefusal(t, e.loginInBrowser(), false, "timed out")
		if elapsed != tc.ttl || calls != tc.polls {
			t.Errorf("elapsed %v, calls %d", elapsed, calls)
		}
	}
}

func TestBrowserPollBoundsASlowResponse(t *testing.T) {
	oldOpen, interval := openURL, browserPollInterval
	openURL, browserPollInterval = func(string) error { return nil }, 0
	defer func() { openURL, browserPollInterval = oldOpen, interval }()
	cancelled := make(chan bool, 1)
	e := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/auth/cli/start" {
			io.WriteString(w, `{"login_id":"x","expires_in":0.2}`)
			return
		}
		select {
		case <-r.Context().Done():
			cancelled <- true
		case <-time.After(2 * time.Second):
			cancelled <- false
		}
	}, false)
	assertRefusal(t, e.loginInBrowser(), false, "timed out")
	select {
	case ok := <-cancelled:
		if !ok {
			t.Fatal("poll outlived pairing")
		}
	case <-time.After(time.Second):
		t.Fatal("no poll cancellation")
	}
}
