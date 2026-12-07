package output

import (
	"bytes"
	"encoding/base64"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"fmt"
	"os"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/superdesigndev/treg/cli/internal/api"
	"github.com/superdesigndev/treg/cli/internal/ojson"
	"github.com/superdesigndev/treg/cli/internal/term"
)

const (
	capacityHeader   = "X-Treg-Capacity"
	exhausted        = "exhausted"
	largeAnswerBytes = 30_000
)

// ShowCall prints a `/call/` answer: the body on stdout exactly, or under --json one envelope.
func (p *Printer) ShowCall(r *api.Response) error {
	ctype := mediaType(r.Header.Get("Content-Type"))
	if r.Status < 400 {
		p.largeAnswerHint(r)
	}
	if p.JSON {
		e := envelope(r, ctype)
		if r.Status < 400 && r.Header.Get("X-Treg-Hint") == "compare" {
			if pair, words := p.comparison(); pair != nil {
				e.Treg.Set("compare", jsontext.Value(pair))
				e.Treg.Set("hint_text", words)
			} else if t := r.Header.Get("X-Treg-Hint-Text"); t != "" {
				e.Treg.Set("hint_text", p.withOrg(t))
			}
		}
		data, err := json.Marshal(e, jsontext.AllowInvalidUTF8(true), jsontext.AllowDuplicateNames(true))
		if err != nil {
			e.Result = text(r.Body)
			data, _ = json.Marshal(e, jsontext.AllowInvalidUTF8(true))
		}
		p.Out.Write(data)
		fmt.Fprintln(p.Out)
		if r.Status >= 400 {
			return &Exit{Code: 1}
		}
		return nil
	}
	if ctype != "" && !isJSONType(ctype) && !strings.HasPrefix(ctype, "text/") {
		p.Out.Write(r.Body)
		if r.Status >= 400 {
			p.failureDiagnostics(r)
			return &Exit{Code: 1}
		}
		p.chargeLine(r)
		p.hintLine(r)
		return nil
	}
	return p.Show(r)
}

func mediaType(ctype string) string {
	t, _, _ := strings.Cut(ctype, ";")
	return strings.ToLower(strings.TrimSpace(t))
}

func isJSONType(t string) bool {
	return t == "application/json" || strings.HasSuffix(t, "+json")
}

type callEnvelope struct {
	Result any           `json:"result"`
	Treg   *ojson.Object `json:"_treg"`
}

// envelope is `treg --json call`: the provider body under `result` (JSON, text, or base64 for
// binary) and what the charge and hint lines would have said under `_treg`, in micro-USD.
func envelope(r *api.Response, ctype string) callEnvelope {
	var result any
	switch {
	case ctype == "" || isJSONType(ctype):
		body := bytes.TrimPrefix(r.Body, []byte("\xef\xbb\xbf"))
		if trimmed := bytes.TrimSpace(body); ojson.Valid(trimmed) && len(trimmed) > 0 {
			result = jsontext.Value(trimmed)
		} else {
			result = text(r.Body)
		}
	case strings.HasPrefix(ctype, "text/"):
		result = text(r.Body)
	default:
		result = map[string]string{"base64": base64.StdEncoding.EncodeToString(r.Body), "content_type": ctype}
	}
	h := r.Header
	m := ojson.NewObject()
	m.Set("http_status", r.Status)
	if saturated(r) {
		m.Set("treg_saturated", true)
		if wait, err := strconv.Atoi(h.Get("Retry-After")); err == nil && isDigits(h.Get("Retry-After")) {
			m.Set("retry_after_seconds", wait)
		}
	}
	if id := h.Get("X-Treg-Call-Id"); id != "" {
		m.Set("call_id", id)
	}
	if cost := h.Get("X-Treg-Cost-Micro"); cost != "" {
		if n, err := strconv.ParseInt(strings.TrimSpace(cost), 10, 64); err == nil {
			if h.Get("X-Treg-Async") != "" {
				m.Set("reserved_micro", n)
			} else {
				m.Set("charged_micro", n)
			}
		}
	}
	if h.Get("X-Treg-Idempotent-Replay") != "" {
		m.Set("replay", true)
	}
	if v := h.Get("X-Treg-Upstream-Failed"); v != "" {
		m.Set("upstream_failed", v)
	}
	if v := h.Get("X-Treg-Review-Pending-Text"); v != "" {
		m.Set("review_pending", v)
	}
	if h.Get(capacityHeader) == exhausted {
		m.Set("capacity", exhausted)
	}
	if h.Get("X-Treg-Async") != "" {
		m.Set("async", true)
	}
	if v := h.Get("X-Treg-Hint"); v != "" {
		m.Set("hint", v)
		// An invitation's words are the registry's; a script reading --json gets them here,
		// since nothing goes to stderr in this mode.
		if t := h.Get("X-Treg-Hint-Text"); t != "" {
			m.Set("hint_text", t)
		}
	}
	if h.Get("X-Treg-Result-State") == "empty" {
		m.Set("result_state", "empty")
	}
	if v := h.Get("X-Treg-Routed-Tool"); v != "" {
		m.Set("routed_alternative", v)
	}
	return callEnvelope{Result: result, Treg: m}
}

func isDigits(s string) bool {
	if s == "" {
		return false
	}
	for _, c := range s {
		if c < '0' || c > '9' {
			return false
		}
	}
	return true
}

func text(body []byte) string {
	if utf8.Valid(body) {
		return string(body)
	}
	return strings.ToValidUTF8(string(body), "�")
}

// largeAnswerHint: a large answer printed to a terminal or a pipe gets one stderr line before the
// body, so an agent whose output is cut still sees how to keep it whole.
func (p *Printer) largeAnswerHint(r *api.Response) {
	if p.Stdout == nil || len(r.Body) <= largeAnswerBytes {
		return
	}
	if !term.IsTerminal(p.Stdout) && !term.IsPipe(p.Stdout) {
		return
	}
	fmt.Fprintf(p.Err, "treg: this answer is %d KB; to keep it whole send it to a file "+
		"(> a.json 2> a.err) and read the parts you need with jq (start with jq 'keys' a.json)\n",
		len(r.Body)/1000)
	if f, ok := p.Err.(*os.File); ok {
		f.Sync()
	}
}

// chargeLine is the bill for a metered call, beside the answer. An async submission's cost header
// is a hold pending settlement, so it says "reserved".
func (p *Printer) chargeLine(r *api.Response) {
	h := r.Header
	cost := h.Get("X-Treg-Original-Cost-Micro")
	if cost == "" {
		cost = h.Get("X-Treg-Cost-Micro")
	}
	if cost == "" {
		return
	}
	micro, err := strconv.ParseInt(strings.TrimSpace(cost), 10, 64)
	if err != nil {
		return
	}
	async := h.Get("X-Treg-Async") != ""
	line := "treg: charged " + USD(micro)
	if async {
		line = "treg: reserved up to " + USD(micro) + " for async settlement"
	}
	if h.Get("X-Treg-Idempotent-Replay") != "" {
		if async {
			line += " by the original call (this is a replay - nothing new reserved)"
		} else {
			line += " by the original call (this is a replay - nothing new charged)"
		}
	}
	if id := h.Get("X-Treg-Call-Id"); id != "" {
		line += " · call id " + id
	}
	fmt.Fprintln(p.Err, line)
	if notice := accountOutNotice(r); notice != "" {
		fmt.Fprintln(p.Err, "treg: "+notice)
	} else if failed := h.Get("X-Treg-Upstream-Failed"); failed != "" {
		fmt.Fprintf(p.Err, "treg: the provider reported this request as failed (%s); the body carries no result\n", failed)
	}
}

func (p *Printer) callGuidance(r *api.Response) {
	empty := r.Header.Get("X-Treg-Result-State") == "empty"
	if empty {
		fmt.Fprintln(p.Err, "treg: the provider returned no match.")
	}
	if routed := r.Header.Get("X-Treg-Routed-Tool"); routed != "" {
		switch {
		case empty:
			fmt.Fprintf(p.Err, "treg: if other providers are acceptable, check `treg catalog get %s` for its inputs, then call %s to try other providers automatically.\n", routed, routed)
		case r.Status == 429:
			fmt.Fprintf(p.Err, "treg: the provider is rate-limited. Check `treg catalog get %s` for its inputs, then call %s for automatic fallback.\n", routed, routed)
		case r.Status >= 400:
			fmt.Fprintf(p.Err, "treg: the provider is unavailable. Check `treg catalog get %s` for its inputs, then call %s for automatic fallback.\n", routed, routed)
		default:
			fmt.Fprintf(p.Err, "treg: %s does this job and picks the provider, with fallback; "+
				"prefer it unless you need options only this provider has.\n", routed)
		}
	}
}

// hintLine is the registry's optional invitation (X-Treg-Hint: review|mark|feedback|compare); X-Treg-Review is
// what a registry before 0.19 sends.
func (p *Printer) hintLine(r *api.Response) {
	h := r.Header
	id := h.Get("X-Treg-Call-Id")
	kind := h.Get("X-Treg-Hint")
	if _, present := h["X-Treg-Hint"]; !present && h.Get("X-Treg-Review") == "requested" {
		kind = "review"
	}
	p.callGuidance(r)
	if id == "" {
		return
	}
	// A compare invitation prints the pair itself: an agent judges answers in front of it, and
	// rarely fetches them. The words beside it are the registry's (`how_to_vote`).
	if kind == "compare" {
		if pair, words := p.comparison(); pair != nil {
			fmt.Fprintf(p.Err, "treg: comparison waiting: %s\ntreg: %s\n", pair, words)
			return
		}
	}
	// The registry writes the words (X-Treg-Hint-Text), so they change without a CLI release; the
	// built-in lines below are for a registry that sends none, and match the Python CLI's.
	if text := h.Get("X-Treg-Hint-Text"); text != "" && kind != "" {
		if kind == "compare" {
			text = p.withOrg(text)
		}
		fmt.Fprintf(p.Err, "treg: %s\n", text)
		return
	}
	switch kind {
	case "review":
		fmt.Fprintf(p.Err, "treg: after using this result, run treg review %s "+
			"<useful|partly|not_useful|not_sure> [--reason \"...\"]; "+
			"omit private data, then keep going with the task.\n", id)
	case "feedback":
		fmt.Fprintf(p.Err, "treg: anything confusing or wrong about this call, even if it worked? "+
			"treg feedback submit <quality|pricing|friction|other> \"what you saw\" "+
			"--call-id %s; omit private data, then keep going with the task.\n", id)
	}
}

// comparison is the waiting pair as one JSON line, without its words, and the words; nil when
// none is waiting or it could not be read.
func (p *Printer) comparison() ([]byte, string) {
	if p.Comparison == nil {
		return nil, ""
	}
	r := p.Comparison()
	if r == nil || r.Status != 200 {
		return nil, ""
	}
	pair := jsonObject(r.Body)
	words, _ := pair["how_to_vote"].(string)
	if pair == nil || words == "" {
		return nil, ""
	}
	delete(pair, "how_to_vote")
	words = p.withOrg(words)
	line, err := json.Marshal(pair, json.Deterministic(true))
	if err != nil {
		return nil, ""
	}
	return line, words
}

// withOrg keeps a one-off --org in a compare command the registry's words name: it chose the
// team the pair belongs to, so the read and the vote must go to the same team.
func (p *Printer) withOrg(words string) string {
	if p.OrgOverride == "" {
		return words
	}
	return strings.ReplaceAll(words, "treg compare", "treg --org "+p.OrgOverride+" compare")
}

// saturated is treg's own 503 when its database pool is exhausted, typed by `treg_saturated`.
func saturated(r *api.Response) bool {
	if r.Status != 503 {
		return false
	}
	v, ok := jsonObject(r.Body)["treg_saturated"].(bool)
	return ok && v
}

// failureDiagnostics is one stderr line an agent can file a failure under: the status, whose
// answer it is (X-Treg-Error marks treg's own refusal; without it a call's 4xx/5xx is the
// provider's, relayed unchanged) and the call id support can look up.
func (p *Printer) failureDiagnostics(r *api.Response) {
	h := r.Header
	sat := saturated(r)
	relayed := r.IsCall() && h.Get("X-Treg-Error") == "" && !sat
	whose := "treg answered"
	switch {
	case relayed:
		whose = "the provider answered; treg relayed it unchanged"
	case r.IsCall():
		whose = "treg refused the call"
	}
	if sat {
		wait := h.Get("Retry-After")
		if wait != "" {
			whose = "treg is overloaded, not the provider; retry in " + wait + "s"
		} else {
			whose = "treg is overloaded, not the provider; retry in a moment"
		}
	}
	notice := ""
	if relayed {
		notice = accountOutNotice(r)
	}
	line := fmt.Sprintf("treg: HTTP %d", r.Status)
	if notice == "" {
		line += " - " + whose
	}
	if id := h.Get("X-Treg-Call-Id"); id != "" {
		line += "; call id " + id + " (quote it to support; `treg calls` shows the record)"
	}
	if cost := h.Get("X-Treg-Cost-Micro"); cost != "" && notice == "" {
		if micro, err := strconv.ParseInt(strings.TrimSpace(cost), 10, 64); err == nil {
			line += "; charged " + USD(micro)
		}
	}
	fmt.Fprintln(p.Err, line)
	if notice != "" {
		fmt.Fprintln(p.Err, "treg: "+notice)
	} else if review := h.Get("X-Treg-Review-Pending-Text"); relayed && review != "" {
		fmt.Fprintln(p.Err, "treg: "+review)
	}
	if r.Status == 401 && !relayed && os.Getenv("TREG_TOKEN") != "" {
		fmt.Fprintln(p.Err, "treg: TREG_TOKEN was rejected, and it overrides `treg login`: set it to a current key")
	}
	p.callGuidance(r)
}

// accountOutNotice: treg's own provider account refused for want of credit or quota. The caller
// cannot fix it, so the notice names no vendor wallet or mechanism.
func accountOutNotice(r *api.Response) string {
	if r.Header.Get(capacityHeader) != exhausted {
		return ""
	}
	notCharged := ""
	if r.Header.Get("X-Treg-Cost-Micro") == "0" {
		notCharged = " You were not charged."
	}
	return "Sorry, this tool is temporarily unavailable on treg's side. We've been notified and " +
		"will restore it shortly." + notCharged + " You can try another tool meanwhile."
}

// isBalanceRefusal: treg refused for the team's balance, not a provider's 402, not a replay.
func isBalanceRefusal(r *api.Response, body map[string]any) bool {
	detail, _ := body["detail"].(map[string]any)
	return r.Header.Get("X-Treg-Error") != "" && r.Header.Get("X-Treg-Idempotent-Replay") == "" &&
		detail != nil && detail["error"] == "insufficient_balance"
}
