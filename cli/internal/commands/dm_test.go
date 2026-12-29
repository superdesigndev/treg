package commands

import (
	"encoding/json/v2"
	"io"
	"net/http"
	"reflect"
	"strings"
	"testing"
)

const messageConnections = `[
    {"id":1,"name":"x","provider":"x","resource_ref":"10","scopes":["tweet.read"]},
    {"id":2,"name":"work","provider":"x","resource_ref":"11","scopes":["dm.read","dm.write"]},
    {"id":3,"name":"photo","provider":"instagram","authorization_method":"instagram-login","resource_ref":"12","scopes":["instagram_business_basic","instagram_business_manage_messages"]},
    {"id":4,"name":"page","provider":"instagram","authorization_method":"facebook-page","resource_ref":"13","scopes":["instagram_basic","instagram_manage_messages","pages_messaging"]}
]`

func TestDMUseSelectedAccount(t *testing.T) {
	for _, tc := range []struct{ args, path, queryKey, queryValue, body string }{
		{"list 2 --cursor next", "/call/work/2/dm_events", "pagination_token", "next", ""},
		{"list 3 --cursor next", "/call/photo/12/conversations", "after", "next", ""},
		{"list 4 --page-id 91", "/call/page/91/conversations", "platform", "instagram", ""},
		{"reply 2 --to 99 --text hello", "/call/work/2/dm_conversations/with/99/messages", "", "", `{"text":"hello"}`},
		{"reply 3 --to 99 --text hello", "/call/photo/12/messages", "", "", `{"recipient":{"id":"99"},"message":{"text":"hello"}}`},
		{"reply 4 --page-id 91 --to 99 --text hello", "/call/page/91/messages", "", "", `{"recipient":{"id":"99"},"message":{"text":"hello"}}`},
	} {
		t.Run(tc.args, func(t *testing.T) {
			calls := 0
			env := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == "/connections" {
					io.WriteString(w, messageConnections)
					return
				}
				calls++
				if r.URL.Path != tc.path || r.URL.Query().Get(tc.queryKey) != tc.queryValue {
					t.Errorf("unexpected request %v", r.URL)
				}
				if tc.body != "" {
					b, _ := io.ReadAll(r.Body)
					var got, want map[string]any
					if r.Method != "POST" || r.URL.RawQuery != "" || json.Unmarshal(b, &got) != nil || json.Unmarshal([]byte(tc.body), &want) != nil || !reflect.DeepEqual(got, want) {
						t.Errorf("unexpected reply %s %s %s", r.Method, r.URL, b)
					}
				} else if r.Method != "GET" {
					t.Errorf("unexpected method %s", r.Method)
				}
				io.WriteString(w, `{"sentinel":"ok"}`)
			}, false)
			out, err := runCommand(t, env, strings.Fields("dm "+tc.args)...)
			if err != nil || calls != 1 || !strings.Contains(out, "sentinel") {
				t.Fatalf("calls %d: %s %v", calls, out, err)
			}
		})
	}
}

func TestDMStopBeforeCall(t *testing.T) {
	for _, args := range []string{"reply 1 --to 99 --text hello", "reply 2 --to @name --text hello", "reply 2 --to 1", "list 4", "list 3 --page-id 91", "list 99"} {
		env := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path != "/connections" {
				t.Errorf("unexpected call: %s", r.URL)
			}
			io.WriteString(w, messageConnections)
		}, false)
		_, err := runCommand(t, env, strings.Fields("dm "+args)...)
		if err == nil {
			t.Fatalf("%s was accepted", args)
		}
		if strings.HasPrefix(args, "reply 1 ") && !strings.Contains(err.Error(), "--connection-id 1 --capability messages") {
			t.Fatal(err)
		}
	}
}

func TestReconnectTargetsConnection(t *testing.T) {
	started := false
	env := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/oauth/providers" {
			io.WriteString(w, "[]")
			return
		}
		var body map[string]any
		b, _ := io.ReadAll(r.Body)
		if r.URL.Path != "/oauth/start" || json.Unmarshal(b, &body) != nil || body["connection_id"] != float64(12) || body["capability"] != "messages" {
			t.Errorf("unexpected request %v %s", r.URL, b)
		}
		started = true
		w.WriteHeader(400)
		io.WriteString(w, `{"detail":"test stops before consent"}`)
	}, false)
	_, err := runCommand(t, env, "connections", "connect", "--provider", "x", "--capability", "messages", "--connection-id", "12")
	if err == nil || !started {
		t.Fatalf("expected targeted start, got %v", err)
	}
}

func TestInboxSkipsOwnMessagesAndNonMessageEvents(t *testing.T) {
	for _, tc := range []struct{ id, answer string }{
		{"2", `{"data":[{"id":"a","sender_id":"11","event_type":"MessageCreate"},{"id":"b","sender_id":"20","event_type":"ParticipantsJoin"},{"id":"c","sender_id":"20","event_type":"MessageCreate","text":"hi","dm_conversation_id":"chat"}],"meta":{"next_token":"next"}}`},
		{"3", `{"data":[{"id":"chat","messages":{"data":[{"id":"a","from":{"id":"12"}},{"id":"c","from":{"id":"20"},"message":"hi"}]}}],"paging":{"next":"private-url","cursors":{"after":"next"}}}`},
	} {
		env := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path == "/connections" {
				io.WriteString(w, messageConnections)
				return
			}
			io.WriteString(w, tc.answer)
		}, false)
		out, err := runCommand(t, env, "dm", "list", tc.id, "--inbound")
		var page struct {
			Messages []inboxMessage `json:"messages"`
			Cursor   string         `json:"next_cursor"`
		}
		if err != nil || json.Unmarshal([]byte(out), &page) != nil || page.Cursor != "next" || len(page.Messages) != 1 || page.Messages[0] != (inboxMessage{"c", "chat", "20", "hi", ""}) || strings.Contains(out, "private-url") {
			t.Fatalf("unexpected inbox %s %v", out, err)
		}
	}
}

func TestSeparateOAuthLoginNeedsExplicitChoice(t *testing.T) {
	added := false
	env := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/oauth/providers" {
			io.WriteString(w, "[]")
			return
		}
		if r.Header.Get("X-Treg-Check-Connections") == "1" {
			io.WriteString(w, `{"capability":"read","existing_connections":[{"id":3,"name":"blog","keeps_access":true}]}`)
			return
		}
		added = true
		w.WriteHeader(400)
		io.WriteString(w, `{"detail":"stop before consent"}`)
	}, false)
	args := []string{"connections", "connect", "--provider", "google-analytics"}
	_, err := runCommand(t, env, args...)
	if err == nil || !strings.Contains(err.Error(), "blog (ID 3)") || added {
		t.Fatalf("missing choice: %v", err)
	}
	_, err = runCommand(t, env, append(args, "--add-account")...)
	if err == nil || !added {
		t.Fatalf("expected separate start: %v", err)
	}
}

func TestDMHelpShowsInboxAndReplyExamples(t *testing.T) {
	env := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
		t.Errorf("help called %s", r.URL)
	}, false)
	out, err := runCommand(t, env, "dm", "--help")
	if err != nil || !strings.Contains(out, "treg dm list ") || !strings.Contains(out, "treg dm reply ") {
		t.Fatalf("expected DM help, got %s %v", out, err)
	}
}

func TestDMJSONPollReturnsMessagesAndCursorUnderResult(t *testing.T) {
	env := loginEnv(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path == "/connections" {
			io.WriteString(w, messageConnections)
			return
		}
		io.WriteString(w, `{"data":[{"id":"event","event_type":"MessageCreate","sender_id":"20"}],"meta":{"next_token":"next"}}`)
	}, false)
	out, err := runCommand(t, NewEnv(env.Cfg, true, ""), "dm", "list", "2", "--inbound")
	var reply struct {
		Result struct {
			Messages []inboxMessage `json:"messages"`
			Cursor   string         `json:"next_cursor"`
		} `json:"result"`
	}
	if err != nil || json.Unmarshal([]byte(out), &reply) != nil || reply.Result.Cursor != "next" || len(reply.Result.Messages) != 1 || reply.Result.Messages[0].Sender != "20" {
		t.Fatalf("unexpected JSON inbox %s %v", out, err)
	}
}
