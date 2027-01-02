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

func TestUploadSelectsCLIs(t *testing.T) {
	const custom = `{"version":1000000,"providers":[
		{"provider":"Other","tokens":["OTHER"],"base_url":"https://other.example","auth":{"shape":"bearer"},
		 "cli":{"bin":"My_Tool","inject":[{"via":"env","name":"MY_TOOL_KEY"}]}}]}`
	for _, tc := range []struct {
		name, catalog string
		args          []string
		posts         string
		want, absent  []string
	}{
		{"scan", "", []string{"scan", "clis", "--select", "gh"}, "", []string{"  gh\n"}, []string{"glab"}},
		{"status", "", []string{"scan", "clis", "--status", "--select", "gh"}, "", []string{"  gh\n"}, []string{"glab", "stripe"}},
		{"upload", "", []string{"upload", "clis", "--select", "glab"}, "glab-key glab", []string{"/app/tools/glab"}, []string{"/app/tools/gh\n"}},
		{"several", "", []string{"upload", "clis", "--select", " GH , glab"}, "gh-key gh glab-key glab", nil, nil},
		{"all", "", []string{"upload", "clis", "--all"}, "gh-key gh glab-key glab", nil, nil},
		{"no match", "", []string{"upload", "clis", "--select", "nothing-like-it"}, "",
			[]string{"no catalog CLI matched --select nothing-like-it"}, []string{"Registered"}},
		{"binary name", custom, []string{"upload", "clis", "--select", "my_tool"}, "My-Tool-key My-Tool", nil, nil},
		{"tool name", custom, []string{"upload", "clis", "--select", "my-tool"}, "My-Tool-key My-Tool", nil, nil},
		{"bare, only a CLI", "", []string{"upload", "--select", "gh"}, "gh-key gh", nil, nil},
		{"bare, only a key", "", []string{"upload", "--select", "resend"}, "RESEND_API_KEY resend", nil, nil},
		{"bare, provider of a CLI", "", []string{"upload", "--select", "github"}, "", nil, nil},
		{"bare, one of each", "", []string{"upload", "--select", "resend,glab,notes"}, "RESEND_API_KEY resend glab-key glab notes", nil, nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var posts []string
			e := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
				switch {
				case r.URL.Path == "/providers.json" && tc.catalog != "":
					io.WriteString(w, tc.catalog)
				case r.URL.Path == "/providers.json":
					w.WriteHeader(404)
				case r.Method == "GET":
					io.WriteString(w, "[]")
				default:
					var body struct {
						Name string `json:"name"`
					}
					if err := json.UnmarshalRead(r.Body, &body); err != nil {
						t.Error(err)
					}
					posts = append(posts, body.Name)
					io.WriteString(w, `{"id":1}`)
				}
			}, false)
			dir := uploadFixture(t)
			for _, bin := range []string{"glab", "My_Tool"} {
				if runtime.GOOS == "windows" {
					bin += ".exe"
				}
				if err := os.WriteFile(filepath.Join(dir, bin), []byte("fixture"), 0o700); err != nil {
					t.Fatal(err)
				}
			}
			t.Setenv("GITLAB_TOKEN", "fixture")
			t.Setenv("MY_TOOL_KEY", "fixture")
			out, err := runCommand(t, e, append(tc.args, "--dir", dir)...)
			if err != nil {
				t.Fatal(err)
			}
			if got := strings.Join(posts, " "); got != tc.posts {
				t.Errorf("registered %q, want %q", got, tc.posts)
			}
			for _, s := range tc.want {
				if !strings.Contains(out, s) {
					t.Errorf("no %q in %s", s, out)
				}
			}
			for _, s := range tc.absent {
				if strings.Contains(out, s) {
					t.Errorf("%q in %s", s, out)
				}
			}
		})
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
