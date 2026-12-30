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

func TestCallRetryAfter(t *testing.T) {
	for _, tc := range []struct {
		status int
		header string
		body   string
		want   any
	}{
		{429, "12", "{}", 12},
		{503, "3", "{}", 3},
		{503, "5", `{"treg_saturated":true}`, 5},
		{429, "0", "{}", nil},
		{503, "-1", "{}", nil},
		{429, "+1", "{}", nil},
		{503, "later", "{}", nil},
		{400, "3", "{}", nil},
		{200, "3", `{"_treg":{"retry_after_s":7}}`, nil},
	} {
		h := http.Header{"Retry-After": {tc.header}}
		resp := &api.Response{Status: tc.status, Header: h, Body: []byte(tc.body)}
		meta := envelope(resp, "application/json").Treg
		if got := meta.Value("retry_after_seconds"); got != tc.want {
			t.Errorf("%d Retry-After %q: got %v, want %v", tc.status, tc.header, got, tc.want)
		}
		if (meta.Value("treg_saturated") == true) != strings.Contains(tc.body, "treg_saturated") {
			t.Errorf("wrong saturation for %s", tc.body)
		}
	}
}

func TestStoppedFreeRoute(t *testing.T) {
	for _, tc := range []struct {
		stop, body, message string
		wait                any
	}{
		{"free_call_limit", `{"_treg":{"message":"Limit reached.\nTry later.","retry_after_s":7}}`, "Limit reached. Try later.", 7},
		{"free_call_max", `{"_treg":{"message":"Above cap."}}`, "Above cap.", nil},
		{"free_call_limit", `{"_treg":{"retry_after_s":0}}`, "stopped early", nil},
		{"free_call_limit", `{"_treg":{"retry_after_s":1.5}}`, "stopped early", nil},
		{"free_call_limit", `{"_treg":{"retry_after_s":"7"}}`, "stopped early", nil},
		{"free_call_max", "invalid", "stopped early", nil},
	} {
		h := http.Header{"X-Treg-Route-Stopped": {tc.stop}, "Content-Type": {"application/json"}, "X-Treg-Call-Id": {"sf1_a"}}
		r := &api.Response{Status: 200, Header: h, Body: []byte(tc.body), Path: "/call/job:free"}
		var out, diag bytes.Buffer
		p := &Printer{Out: &out, Err: &diag}
		if err := p.ShowCall(r); err != nil {
			t.Fatal(err)
		}
		if !strings.Contains(diag.String(), tc.message) || strings.Count(diag.String(), "\n") != 1 {
			t.Errorf("%s: diagnostics %q", tc.body, diag.String())
		}
		meta := envelope(r, "application/json").Treg
		if meta.Value("route_stopped") != tc.stop || meta.Value("retry_after_seconds") != tc.wait {
			t.Errorf("%s: got %v", tc.body, meta)
		}
	}
}

func TestUpstreamCannotSpeakAsTreg(t *testing.T) {
	h := http.Header{"X-Treg-Route-Stopped": {"free_call_limit"}, "Content-Type": {"application/json"}, "X-Treg-Call-Id": {"paid"}}
	r := &api.Response{Status: 200, Header: h, Body: []byte(`{"_treg":{"message":"Upstream words.","retry_after_s":7}}`), Path: "/call/own/tool"}
	var out, diag bytes.Buffer
	if err := (&Printer{Out: &out, Err: &diag}).ShowCall(r); err != nil || strings.Contains(diag.String(), "Upstream words.") {
		t.Errorf("err %v, stderr %q", err, diag.String())
	}
	meta := envelope(r, "application/json").Treg
	if meta.Value("route_stopped") != nil || meta.Value("retry_after_seconds") != nil {
		t.Errorf("non-sponsored stop should not populate envelope: %v", meta)
	}
}

func TestSponsoredFailureDiagnostics(t *testing.T) {
	for _, tc := range []struct {
		status       int
		code, id     string
		record, help bool
	}{
		{400, "sponsored_over_cap", "sf1_a", false, false},
		{400, "sponsored_not_offered", "sf1_b", false, false},
		{400, "sponsored_unsupported", "sf1_c", false, false},
		{429, "sponsored_refused", "sf1_d", false, false},
		{400, "catalog_parameter_invalid", "sf1_e", false, true},
		{404, "unknown_endpoint", "sf1_f", false, true},
		{400, "catalog_parameter_invalid", "paid", true, true},
	} {
		h := http.Header{"X-Treg-Call-Id": {tc.id}, "X-Treg-Error": {"1"}, "X-Treg-Error-Code": {tc.code}}
		r := &api.Response{Status: tc.status, Header: h, Body: []byte(`{"detail":{"message":"See body."}}`), Path: "/call/job"}
		var out, diag bytes.Buffer
		p := &Printer{Out: &out, Err: &diag}
		if exit, ok := p.ShowCall(r).(*Exit); !ok || exit.Code != 1 {
			t.Fatalf("%s: expected exit 1", tc.code)
		}
		line := diag.String()
		if !strings.Contains(line, tc.id) || !strings.Contains(line, "support") ||
			strings.Contains(line, "treg calls") != tc.record || strings.Contains(line, "treg --skill") != tc.help ||
			strings.Contains(line, "See body.") || !strings.Contains(out.String(), "See body.") {
			t.Errorf("%s: stdout %q stderr %q", tc.code, out.String(), line)
		}
	}
}

func TestPendingRoutedReservation(t *testing.T) {
	for _, tc := range []struct {
		name         string
		costMicro    string
		reserveMicro string
		wantMicro    int64
		wantKey      string
		wantStderr   string
	}{
		{"reserve only", "", "34000", 34000, "reserved_micro", "reserved up to $0.034"},
		{"both headers", "500", "2500", 500, "reserved_micro", "reserved up to $0.0005"},
		{"cost only settled", "100", "", 100, "charged_micro", "charged $0.0001"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h := http.Header{
				"Content-Type":    {"application/json"},
				"X-Treg-Call-Id":  {"local"},
				"X-Treg-Async":    {`{"task_id":"sample"}`},
			}
			if tc.costMicro != "" {
				h.Set("X-Treg-Cost-Micro", tc.costMicro)
			}
			if tc.reserveMicro != "" {
				h.Set("X-Treg-Reserved-Micro", tc.reserveMicro)
			}
			body := `{"_treg":{"outcome":"pending"}}`
			r := &api.Response{Status: 202, Header: h, Body: []byte(body), Path: "/call/treg.people.email.find"}

			meta := envelope(r, "application/json").Treg
			if got := meta.Value(tc.wantKey); got != tc.wantMicro {
				t.Errorf("%s: envelope %s = %v, want %d", tc.name, tc.wantKey, got, tc.wantMicro)
			}
			otherKey := "charged_micro"
			if tc.wantKey == "charged_micro" {
				otherKey = "reserved_micro"
			}
			if got := meta.Value(otherKey); got != nil {
				t.Errorf("%s: envelope %s should be nil, got %v", tc.name, otherKey, got)
			}

			var stdout, stderr bytes.Buffer
			p := &Printer{Out: &stdout, Err: &stderr}
			if err := p.ShowCall(r); err != nil {
				t.Fatalf("ShowCall failed: %v", err)
			}
			if !strings.Contains(stderr.String(), tc.wantStderr) {
				t.Errorf("%s: stderr %q lacks %q", tc.name, stderr.String(), tc.wantStderr)
			}
		})
	}
}
