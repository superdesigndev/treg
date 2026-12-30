package commands

import (
	"encoding/json/v2"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/superdesigndev/treg/cli/internal/ojson"
	"github.com/superdesigndev/treg/cli/internal/providers"
)

func TestReceiptAuthRefusals(t *testing.T) {
	for _, argv := range [][]string{{"feedback", "other", "report"}, {"feedback", "get", "1"}, {"review", "call", "useful"}, {"mark", "call", "correct", "--basis", "impression"}} {
		for _, tc := range []struct {
			status                       int
			detail, header, reason, link string
		}{
			{401, "disabled key", "", "disabled key", "/app#orgs/keys"},
			{401, "untrusted", "revoked_key", "revoked key", "/app#orgs/keys"},
			{403, "sign in through this team's SSO", "", "SSO", "/login"},
			{403, "org suspended", "", "suspended", "/login"},
			{403, "untrusted", "", "permissions", ""},
		} {
			t.Run(fmt.Sprint(argv, tc.detail), func(t *testing.T) {
				e := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
					w.Header().Set("X-Treg-Error-Code", tc.header)
					w.WriteHeader(tc.status)
					fmt.Fprintf(w, `{"detail":%q,"hint":"untrusted\ninput"}`, tc.detail)
				}, false)
				out, err := runCommand(t, e, argv...)
				assertRefusal(t, err, false)
				var receipt struct {
					Code    string `json:"error"`
					Status  int    `json:"http_status"`
					Message string `json:"message"`
				}
				want := "authentication_required"
				if tc.status == 403 {
					want = "access_denied"
				}
				if json.Unmarshal([]byte(out), &receipt) != nil || strings.Count(out, "\n") != 1 || receipt.Code != want ||
					receipt.Status != tc.status || !strings.Contains(receipt.Message, tc.reason) || strings.Contains(out, "untrusted") ||
					(tc.link != "" && !strings.Contains(receipt.Message, e.Registry()+tc.link)) {
					t.Error(out)
				}
			})
		}
	}
}

func uploadFixture(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	writeFiles(t, dir, map[string]string{
		".env":           "OPENAI_API_KEY=test\nRESEND_API_KEY=test\n",
		"notes/SKILL.md": "---\nname: notes\n---\nWrite notes.\n",
		"guide/SKILL.md": "---\nname: guide\n---\nA small guide.\n",
	})
	t.Setenv("PATH", dir)
	t.Setenv("GH_TOKEN", "fixture")
	bin := filepath.Join(dir, "gh")
	if runtime.GOOS == "windows" {
		bin += ".exe"
	}
	if err := os.WriteFile(bin, []byte("fixture"), 0o700); err != nil {
		t.Fatal(err)
	}
	return dir
}

func TestUploadStopsAtFirstRefusal(t *testing.T) {
	for _, tc := range []struct{ mode, refuse string }{
		{"env", "GET /providers.json"}, {"env", "GET /tools"}, {"env", "GET /secrets"},
		{"env", "POST /secrets"}, {"env", "POST /tools"}, {"env", "DELETE /tools/1"}, {"env", "DELETE /secrets/1"},
		{"skills", "GET /bundles"}, {"skills", "GET /tools"}, {"skills", "DELETE /bundles/1"}, {"skills", "POST /skills"},
		{"clis", "GET /tools"}, {"clis", "DELETE /tools/1"}, {"clis", "POST /secrets"}, {"clis", "POST /tools"},
	} {
		for _, status := range []int{401, 403} {
			t.Run(fmt.Sprintf("%s/%s/%d", tc.mode, tc.refuse, status), func(t *testing.T) {
				refused := false
				e := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
					path := r.Method + " " + r.URL.Path
					if refused {
						t.Errorf("request after refusal: %s", path)
					}
					if path == tc.refuse {
						refused = true
						w.WriteHeader(status)
						io.WriteString(w, `{"detail":"refused"}`)
						return
					}
					switch path {
					case "GET /providers.json":
						w.WriteHeader(404)
					case "GET /tools", "GET /secrets", "GET /bundles":
						io.WriteString(w, `[{"id":1,"name":"openai"},{"id":1,"name":"OPENAI_API_KEY"},{"id":1,"name":"gh"},{"id":1,"name":"notes"},{"id":1,"name":"guide"}]`)
					default:
						io.WriteString(w, `{"id":1}`)
					}
				}, false)
				out, err := runCommand(t, e, "upload", tc.mode, "--all", "--replace", "--dir", uploadFixture(t))
				assertRefusal(t, err, false, "refused", fmt.Sprint(status))
				if !refused || strings.Contains(out, "Registered") {
					t.Errorf("wrong report %s", out)
				}
			})
		}
	}
}

func TestUploadPartialFailuresAndConflicts(t *testing.T) {
	for _, mode := range []string{"env", "skills", "clis"} {
		for _, status := range []int{422, 409} {
			t.Run(fmt.Sprint(mode, status), func(t *testing.T) {
				posts := 0
				e := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
					switch {
					case r.URL.Path == "/providers.json":
						w.WriteHeader(404)
					case r.Method == "GET":
						io.WriteString(w, "[]")
					case r.URL.Path == "/secrets":
						io.WriteString(w, `{"id":1}`)
					default:
						posts++
						if posts == 1 {
							w.WriteHeader(status)
						}
						io.WriteString(w, `{"id":2}`)
					}
				}, false)
				out, err := runCommand(t, e, "upload", mode, "--all", "--dir", uploadFixture(t))
				if status == 409 {
					if err != nil {
						t.Fatal(err)
					}
				} else {
					assertRefusal(t, err, false)
					if mode == "clis" && (strings.Contains(out, "Registered (") || !strings.Contains(out, "gh: tool failed")) {
						t.Error(out)
					}
				}
				if posts == 0 || (mode != "clis" && posts != 2) {
					t.Errorf("got %d attempts: %s", posts, out)
				}
			})
		}
	}
}

func TestNonInteractiveUploadCLIsRefuses(t *testing.T) {
	for _, mode := range []string{"", "clis"} {
		t.Run("mode="+mode, func(t *testing.T) {
			posted := false
			e := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
				path := r.Method + " " + r.URL.Path
				if r.Method == "POST" {
					posted = true
					t.Errorf("unexpected POST in noninteractive mode without --all: %s", path)
				}
				switch path {
				case "GET /providers.json":
					w.WriteHeader(404)
				case "GET /tools", "GET /secrets", "GET /bundles":
					io.WriteString(w, "[]")
				default:
					io.WriteString(w, `{"id":1}`)
				}
			}, false)
			args := []string{"upload", "--dir", uploadFixture(t)}
			if mode != "" {
				args = append(args, mode)
			}
			_, err := runCommand(t, e, args...)
			if err == nil {
				t.Fatal("expected error for noninteractive upload without --all")
			}
			if !strings.Contains(err.Error(), "non-interactive") {
				t.Errorf("expected non-interactive error, got: %v", err)
			}
			if posted {
				t.Error("made POST requests before refusing noninteractive mode")
			}
		})
	}
}

func TestUploadCLIsSelectFlag(t *testing.T) {
	posts := map[string]bool{}
	e := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Path == "/providers.json":
			w.WriteHeader(404)
		case r.Method == "GET":
			io.WriteString(w, "[]")
		case r.URL.Path == "/secrets":
			io.WriteString(w, `{"id":1}`)
		case r.URL.Path == "/tools" && r.Method == "POST":
			body, _ := io.ReadAll(r.Body)
			var req map[string]any
			json.Unmarshal(body, &req)
			if name, ok := req["name"].(string); ok {
				posts[name] = true
			}
			io.WriteString(w, `{"id":2}`)
		default:
			io.WriteString(w, `{"id":2}`)
		}
	}, false)
	_, err := runCommand(t, e, "upload", "clis", "--select", "gh", "--dir", uploadFixture(t))
	if err != nil {
		t.Fatal(err)
	}
	if !posts["gh"] {
		t.Error("--select gh did not register gh")
	}
	if len(posts) != 1 {
		t.Errorf("--select gh registered unexpected tools: %v", posts)
	}
}

func TestOAuthPollRefusalsAndRetries(t *testing.T) {
	interval := oauthPollInterval
	oauthPollInterval = 0
	defer func() { oauthPollInterval = interval }()
	for _, upload := range []bool{false, true} {
		for _, tc := range []struct {
			start int
			polls []int
		}{
			{401, nil}, {403, nil}, {200, []int{401}}, {200, []int{403}}, {200, []int{404}},
			{200, []int{200, 429, 503, 200}},
		} {
			t.Run(fmt.Sprint(upload, tc.start, tc.polls), func(t *testing.T) {
				count := 0
				e := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
					switch r.URL.Path {
					case "/oauth/providers":
						io.WriteString(w, "[]")
					case "/oauth/start":
						w.WriteHeader(tc.start)
						io.WriteString(w, `{"redirect_uri":"uri","consent_url":"url","state":"fixture"}`)
					case "/oauth/status/fixture":
						count++
						if count > len(tc.polls) {
							t.Error("polled after refusal")
						} else {
							w.WriteHeader(tc.polls[count-1])
						}
						if count == 1 && len(tc.polls) > 1 {
							io.WriteString(w, `{"status":"pending"}`)
							return
						}
						io.WriteString(w, `{"status":"done","secret_id":7}`)
					default:
						t.Errorf("unexpected %s", r.URL.Path)
					}
				}, false)
				var err error
				if upload {
					d := providers.Detection{Provider: "test", Auth: ojson.NewObject(), Vars: []string{"CLIENT_ID", "CLIENT_SECRET"}}
					err = e.oauthConnect(e.Client(), d, nil)
				} else {
					_, err = runCommand(t, e, "oauth", "connect", "--provider", "test")
				}
				if len(tc.polls) < 2 {
					assertRefusal(t, err, false)
				} else if err != nil {
					t.Fatal(err)
				}
				if count != len(tc.polls) {
					t.Errorf("got %d polls", count)
				}
			})
		}
	}
}
