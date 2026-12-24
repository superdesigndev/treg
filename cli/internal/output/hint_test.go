package output

import (
	"bytes"
	"net/http"
	"testing"

	"github.com/superdesigndev/treg/cli/internal/api"
)

func TestMarkHintPrintsTheRegistryText(t *testing.T) {
	for _, tc := range []struct{ text, want string }{
		{"mark rows of c_1 once you know", "treg: mark rows of c_1 once you know\n"},
		{"", ""},
	} {
		h := http.Header{}
		h.Set("X-Treg-Call-Id", "c_1")
		h.Set("X-Treg-Hint", "mark")
		if tc.text != "" {
			h.Set("X-Treg-Hint-Text", tc.text)
		}
		var errOut bytes.Buffer
		(&Printer{Err: &errOut}).hintLine(&api.Response{Status: 200, Header: h})
		if got := errOut.String(); got != tc.want {
			t.Errorf("text %q: got %q, want %q", tc.text, got, tc.want)
		}
	}
}

func TestJSONEnvelopeKeepsTheMarkHintText(t *testing.T) {
	h := http.Header{}
	h.Set("Content-Type", "application/json")
	h.Set("X-Treg-Call-Id", "c_1")
	h.Set("X-Treg-Hint", "mark")
	h.Set("X-Treg-Hint-Text", "mark rows of c_1 once you know")
	env := envelope(&api.Response{Status: 200, Header: h, Body: []byte(`{"people":[]}`)}, "application/json")
	if got := env.Treg.Value("hint"); got != "mark" {
		t.Errorf("hint: got %v", got)
	}
	if got := env.Treg.Value("hint_text"); got != "mark rows of c_1 once you know" {
		t.Errorf("hint_text: got %v", got)
	}
	h.Del("X-Treg-Hint-Text")
	h.Set("X-Treg-Hint", "review")
	if env := envelope(&api.Response{Status: 200, Header: h, Body: []byte(`{}`)}, "application/json"); env.Treg.Value("hint_text") != nil {
		t.Errorf("hint_text without a text header: %v", env.Treg.Value("hint_text"))
	}
}

func TestEveryInvitationPrintsTheRegistryTextWhenSent(t *testing.T) {
	for _, kind := range []string{"review", "feedback"} {
		h := http.Header{}
		h.Set("X-Treg-Call-Id", "c_1")
		h.Set("X-Treg-Hint", kind)
		h.Set("X-Treg-Hint-Text", "server words for c_1")
		var errOut bytes.Buffer
		(&Printer{Err: &errOut}).hintLine(&api.Response{Status: 200, Header: h})
		if got := errOut.String(); got != "treg: server words for c_1\n" {
			t.Errorf("%s: got %q", kind, got)
		}
		// Without the text header the built-in line (the Python CLI's) is printed.
		h.Del("X-Treg-Hint-Text")
		errOut.Reset()
		(&Printer{Err: &errOut}).hintLine(&api.Response{Status: 200, Header: h})
		if got := errOut.String(); got == "" || got == "treg: server words for c_1\n" {
			t.Errorf("%s fallback: got %q", kind, got)
		}
	}
}

func TestUnknownInvitationIsIgnored(t *testing.T) {
	h := http.Header{}
	h.Set("X-Treg-Call-Id", "c_1")
	h.Set("X-Treg-Hint", "compare")
	h.Set("X-Treg-Hint-Text", "legacy invitation")
	r := &api.Response{Status: 200, Header: h, Body: []byte(`{}`)}
	var errOut bytes.Buffer
	(&Printer{Err: &errOut}).hintLine(r)
	if errOut.Len() != 0 {
		t.Errorf("unexpected invitation: %q", errOut.String())
	}
	env := envelope(r, "application/json")
	if env.Treg.Value("hint") != nil || env.Treg.Value("hint_text") != nil {
		t.Error("unknown invitation in JSON envelope")
	}
}

func TestAUserNoticeGoesBesideTheAnswerNeverIntoIt(t *testing.T) {
	h := http.Header{}
	h.Set("Content-Type", "application/json")
	h.Set("X-Treg-Hint", "notice")
	h.Set("X-Treg-Hint-Audience", "user")
	h.Set("X-Treg-Hint-Text", "treg refunded $0.22 to your team's balance.")
	r := &api.Response{Status: 200, Header: h, Body: []byte(`{"people":[]}`)}
	for _, body := range []string{"application/json", "image/png"} {
		h.Set("Content-Type", body)
		var out, errOut bytes.Buffer
		if err := (&Printer{Out: &out, Err: &errOut}).ShowCall(r); err != nil {
			t.Fatal(err)
		}
		if got := errOut.String(); got != "user_notice: treg refunded $0.22 to your team's balance.\n" {
			t.Errorf("%s stderr: %q", body, got)
		}
		if bytes.Contains(out.Bytes(), []byte("refunded")) {
			t.Errorf("%s stdout carries the notice: %q", body, out.String())
		}
	}
	env := envelope(r, "application/json")
	if got := env.Treg.Value("user_notice"); got != "treg refunded $0.22 to your team's balance." {
		t.Errorf("_treg.user_notice: %v", got)
	}
}
