package telemetry

import (
	"bytes"
	"context"
	"encoding/json/v2"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func sandbox(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	t.Setenv("TREG_CONFIG", filepath.Join(dir, "config.json"))
	t.Setenv("TREG_TELEMETRY", "1")
	t.Setenv("DO_NOT_TRACK", "")
	t.Setenv("TREG_SESSION_ID", "task-1")
	return dir
}

type relay struct {
	srv    *httptest.Server
	events []map[string]any
	status atomic.Int32
}

func newRelay(t *testing.T) *relay {
	r := &relay{}
	r.status.Store(204)
	r.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		body, _ := io.ReadAll(req.Body)
		if req.URL.Path != "/cli/events" {
			t.Errorf("posted to %s", req.URL.Path)
		}
		if code := int(r.status.Load()); code != 204 {
			w.WriteHeader(code)
			return
		}
		var batch struct {
			Events []map[string]any `json:"events"`
		}
		_ = json.Unmarshal(body, &batch)
		r.events = append(r.events, batch.Events...)
		w.WriteHeader(204)
	}))
	t.Cleanup(r.srv.Close)
	return r
}

func TestQueuedEventsAreSentByALaterFlush(t *testing.T) {
	dir := sandbox(t)
	r := newRelay(t)
	Command("call", 0, 1500*time.Millisecond, map[string]any{"tool": "a.b"}, "beta")
	Command("whoami", 1, time.Millisecond, nil, "")
	if len(r.events) != 0 {
		t.Fatal("recording sent something")
	}
	Flush(t.Context(), r.srv.URL, http.DefaultTransport)
	if len(r.events) != 2 {
		t.Fatalf("sent %d events", len(r.events))
	}
	first := r.events[0]
	props := first["properties"].(map[string]any)
	if first["event"] != "cli_command_completed" || props["command"] != "call" || props["tool"] != "a.b" ||
		props["exit_code"].(float64) != 0 || props["success"] != true || props["duration_ms"].(float64) != 1500 ||
		props["session"] != "task-1" || props["channel"] != "beta" {
		t.Fatalf("event = %v", first)
	}
	id, _ := os.ReadFile(filepath.Join(dir, "analytics-id"))
	if first["distinct_id"] != string(id) {
		t.Fatal("the event is not keyed by analytics-id")
	}
	Flush(t.Context(), r.srv.URL, http.DefaultTransport)
	if len(r.events) != 2 {
		t.Fatal("a sent event was sent again")
	}
}

func TestUnsentEventsStayQueued(t *testing.T) {
	sandbox(t)
	r := newRelay(t)
	r.status.Store(503)
	Command("call", 0, 0, nil, "")
	Flush(t.Context(), r.srv.URL, http.DefaultTransport)
	r.status.Store(204)
	Flush(t.Context(), r.srv.URL, http.DefaultTransport)
	if len(r.events) != 1 {
		t.Fatalf("sent %d events after the relay recovered", len(r.events))
	}
}

func TestARegistryWithoutTheRelayDropsEvents(t *testing.T) {
	dir := sandbox(t)
	r := newRelay(t)
	r.status.Store(404)
	Command("call", 0, 0, nil, "")
	Flush(t.Context(), r.srv.URL, http.DefaultTransport)
	if _, err := os.Stat(filepath.Join(dir, queueName)); err == nil {
		t.Fatal("events for a registry without the relay were kept")
	}
}

func TestOptOutWritesNothing(t *testing.T) {
	dir := sandbox(t)
	t.Setenv("DO_NOT_TRACK", "1")
	Command("call", 0, 0, nil, "")
	if entries, _ := os.ReadDir(dir); len(entries) != 0 {
		t.Fatalf("opted out but wrote %v", entries)
	}
}

func TestFlushHelperProcess(t *testing.T) {
	registry := os.Getenv("TELEMETRY_TEST_FLUSH")
	if registry == "" {
		t.Skip("a sender process for TestKilledAndConcurrentSendersSendEachEventOnce")
	}
	Flush(context.Background(), registry, http.DefaultTransport)
}

func senders(t *testing.T, registry string, n int) []*exec.Cmd {
	t.Helper()
	var cmds []*exec.Cmd
	for range n {
		cmd := exec.Command(os.Args[0], "-test.run=^TestFlushHelperProcess$")
		cmd.Env = append(os.Environ(), "TELEMETRY_TEST_FLUSH="+registry)
		if err := cmd.Start(); err != nil {
			t.Fatal(err)
		}
		cmds = append(cmds, cmd)
	}
	return cmds
}

func TestKilledAndConcurrentSendersSendEachEventOnce(t *testing.T) {
	dir := sandbox(t)
	const hang, slowFail, accept = 0, 1, 2
	var mode atomic.Int32
	arrived := make(chan struct{}, 64)
	release := make(chan struct{})
	var mu sync.Mutex
	got := map[string]int{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		body, _ := io.ReadAll(req.Body)
		arrived <- struct{}{}
		switch mode.Load() {
		case hang:
			select {
			case <-release:
			case <-req.Context().Done():
			}
			w.WriteHeader(503)
		case slowFail:
			time.Sleep(100 * time.Millisecond)
			w.WriteHeader(503)
		default:
			var batch struct {
				Events []struct {
					UUID string `json:"uuid"`
				} `json:"events"`
			}
			_ = json.Unmarshal(body, &batch)
			mu.Lock()
			for _, e := range batch.Events {
				got[e.UUID]++
			}
			mu.Unlock()
			w.WriteHeader(204)
		}
	}))
	t.Cleanup(func() { close(release); srv.Close() })
	const queued = 40
	for range queued {
		Command("call", 0, 0, nil, "")
	}

	killed := senders(t, srv.URL, 4)
	select {
	case <-arrived:
	case <-time.After(30 * time.Second):
		t.Fatal("no sender reached the relay")
	}
	for _, cmd := range killed {
		_ = cmd.Process.Kill()
		_ = cmd.Wait()
	}
	old := time.Now().Add(-time.Hour)
	entries, _ := os.ReadDir(dir)
	for _, e := range entries {
		_ = os.Chtimes(filepath.Join(dir, e.Name()), old, old)
	}

	mode.Store(slowFail)
	for _, cmd := range senders(t, srv.URL, 6) {
		if err := cmd.Wait(); err != nil {
			t.Fatal(err)
		}
	}
	mode.Store(accept)
	Flush(t.Context(), srv.URL, http.DefaultTransport)
	Flush(t.Context(), srv.URL, http.DefaultTransport)
	if len(got) != queued {
		t.Fatalf("the relay got %d distinct events, want %d", len(got), queued)
	}
	for id, n := range got {
		if n != 1 {
			t.Fatalf("event %s was sent %d times", id, n)
		}
	}
}

func TestALeftoverClaimIsRemovedUnreadAndReported(t *testing.T) {
	dir := sandbox(t)
	r := newRelay(t)
	claim := filepath.Join(dir, "telemetry-0b6f2b1e-7d1c-4c55-9a43-5d0c1f6a2b3c.sending")
	f, err := os.Create(claim)
	if err != nil {
		t.Fatal(err)
	}
	const size = 64 << 20
	if err := f.Truncate(size); err != nil {
		t.Fatal(err)
	}
	f.Close()
	Command("call", 0, 0, nil, "")
	Flush(t.Context(), r.srv.URL, http.DefaultTransport)
	if _, err := os.Stat(claim); err == nil {
		t.Fatal("the leftover claim is still there")
	}
	Flush(t.Context(), r.srv.URL, http.DefaultTransport)
	var names []string
	var cleanup map[string]any
	for _, e := range r.events {
		names = append(names, e["event"].(string))
		if e["event"] == "cli_telemetry_cleanup" {
			cleanup = e["properties"].(map[string]any)
		}
	}
	if len(r.events) != 2 || cleanup == nil || cleanup["files"].(float64) != 1 || cleanup["bytes"].(float64) != size {
		t.Fatalf("sent %v, cleanup %v", names, cleanup)
	}
}

func TestABacklogNeverOutgrowsTheQueueLimit(t *testing.T) {
	dir := sandbox(t)
	r := newRelay(t)
	r.status.Store(503)
	Command("call", 0, 0, nil, "")
	line, _ := os.ReadFile(filepath.Join(dir, queueName))
	big := bytes.Repeat(line, 3*maxQueue/len(line))
	if err := os.WriteFile(filepath.Join(dir, queueName), big, 0o600); err != nil {
		t.Fatal(err)
	}
	for range 3 {
		Flush(t.Context(), r.srv.URL, http.DefaultTransport)
		var total int64
		entries, _ := os.ReadDir(dir)
		for _, e := range entries {
			if info, err := e.Info(); err == nil && strings.HasPrefix(e.Name(), "telemetry") {
				total += info.Size()
			}
		}
		if total > maxQueue {
			t.Fatalf("the unsent backlog holds %d bytes", total)
		}
	}
}

func TestNothingIsRecordedOrSentUntilTheUserAgrees(t *testing.T) {
	dir := sandbox(t)
	t.Setenv("TREG_TELEMETRY", "")
	r := newRelay(t)
	queue := filepath.Join(dir, queueName)
	Command("call", 0, 0, nil, "")
	if entries, _ := os.ReadDir(dir); len(entries) != 0 {
		t.Fatalf("unanswered but wrote %v", entries)
	}
	// What a release that did not ask left behind is deleted, not sent.
	if err := os.WriteFile(queue, []byte("{\"event\":\"old\"}\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	Flush(t.Context(), r.srv.URL, http.DefaultTransport)
	if _, err := os.Stat(queue); err == nil || len(r.events) != 0 {
		t.Fatal("events from before the answer were kept or sent")
	}
	for answer, want := range map[string]int{"false": 0, "true": 1} {
		r.events = nil
		if err := os.WriteFile(filepath.Join(dir, "config.json"), []byte(`{"telemetry": `+answer+`}`), 0o600); err != nil {
			t.Fatal(err)
		}
		Command("call", 0, 0, nil, "")
		Flush(t.Context(), r.srv.URL, http.DefaultTransport)
		if len(r.events) != want {
			t.Fatalf("telemetry %s sent %d events", answer, len(r.events))
		}
	}
	t.Setenv("DO_NOT_TRACK", "1")
	if Enabled() {
		t.Fatal("DO_NOT_TRACK lost to the saved answer")
	}
}
