package output

import (
	"bytes"
	"net/http"
	"strings"
	"testing"

	"github.com/superdesigndev/treg/cli/internal/api"
)

func TestCallResultGuidance(t *testing.T) {
	const route = "treg.people.email.find"
	for _, tc := range []struct {
		name     string
		status   int
		empty    bool
		routed   bool
		wantLine string
	}{
		{"success", 200, false, true, "prefer it unless you need options only this provider has."},
		{"paid empty", 200, true, true, "if other providers are acceptable, check `treg catalog get " + route},
		{"declared miss", 404, true, true, "to try other providers automatically."},
		{"empty without route", 200, true, false, "the provider returned no match."},
		{"provider limited", 429, false, true, "the provider is rate-limited."},
		{"provider unavailable", 503, false, true, "for automatic fallback."},
		{"account unavailable", 410, false, true, "treg catalog get " + route},
	} {
		t.Run(tc.name, func(t *testing.T) {
			header := http.Header{}
			header.Set("Content-Type", "application/json")
			header.Set("X-Treg-Cost-Micro", "2500")
			if tc.empty {
				header.Set("X-Treg-Result-State", "empty")
			}
			if tc.routed {
				header.Set("X-Treg-Routed-Tool", route)
			}
			resp := &api.Response{Status: tc.status, Header: header, Body: []byte(`{}`), Path: "/call/provider.tool"}
			var stdout, stderr bytes.Buffer
			p := &Printer{Out: &stdout, Err: &stderr}
			err := p.ShowCall(resp)
			if (err != nil) != (tc.status >= 400) {
				t.Fatalf("status %d returned %v", tc.status, err)
			}
			for _, fragment := range []string{tc.wantLine, "charged $0.0025"} {
				if !strings.Contains(stderr.String(), fragment) {
					t.Errorf("stderr %q lacks %q", stderr.String(), fragment)
				}
			}
			if strings.Contains(stderr.String(), "the provider returned no match") != tc.empty {
				t.Errorf("unexpected no-match diagnostic in %q", stderr.String())
			}
			meta := envelope(resp, "application/json").Treg
			if (meta.Value("result_state") == "empty") != tc.empty {
				t.Errorf("result state: %v", meta.Value("result_state"))
			}
			if (meta.Value("routed_alternative") == route) != tc.routed {
				t.Errorf("routed alternative: %v", meta.Value("routed_alternative"))
			}
		})
	}
}
