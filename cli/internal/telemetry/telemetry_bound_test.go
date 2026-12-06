package telemetry

import (
	"bytes"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"sync"
	"testing"
	"time"
)

func sendingFiles(t *testing.T, dir string) (n int, size int64) {
	t.Helper()
	matches, err := filepath.Glob(filepath.Join(dir, "telemetry-*.sending"))
	if err != nil {
		t.Fatal(err)
	}
	for _, m := range matches {
		info, err := os.Stat(m)
		if err != nil {
			continue
		}
		n++
		size += info.Size()
	}
	return n, size
}

func queueSize(t *testing.T, dir string) int64 {
	t.Helper()
	info, err := os.Stat(filepath.Join(dir, queueName))
	if err != nil {
		if os.IsNotExist(err) {
			return 0
		}
		t.Fatal(err)
	}
	return info.Size()
}

func writeAgedClaim(t *testing.T, dir, name string, payload []byte) string {
	t.Helper()
	claim := filepath.Join(dir, "telemetry-"+name+".sending")
	if err := os.WriteFile(claim, payload, 0o600); err != nil {
		t.Fatal(err)
	}
	old := time.Now().Add(-2 * orphanAge)
	if err := os.Chtimes(claim, old, old); err != nil {
		t.Fatal(err)
	}
	return claim
}

func oneEvent(id string) []byte {
	return []byte("{\"event\":\"cli_command_completed\",\"distinct_id\":\"id\",\"uuid\":\"" + id + "\",\"timestamp\":\"2026-01-01T00:00:00Z\",\"properties\":{\"command\":\"version\"}}")
}

func TestConcurrentOrphanFlushDoesNotMultiplyEvents(t *testing.T) {
	dir := sandbox(t)
	r := newRelay(t)
	r.status.Store(503)
	writeAgedClaim(t, dir, "once", append(oneEvent("only-once"), '\n'))

	const n = 8
	var wg sync.WaitGroup
	wg.Add(n)
	for i := 0; i < n; i++ {
		go func() {
			defer wg.Done()
			Flush(t.Context(), r.srv.URL, http.DefaultTransport)
		}()
	}
	wg.Wait()

	if q := queueSize(t, dir); q > maxQueue {
		t.Fatalf("queue grew to %d bytes, over the %d cap", q, maxQueue)
	}
	if nLeft, _ := sendingFiles(t, dir); nLeft != 0 {
		t.Fatalf("%d leftover .sending files after flush finished", nLeft)
	}

	r.status.Store(204)
	Flush(t.Context(), r.srv.URL, http.DefaultTransport)
	if len(r.events) != 1 {
		t.Fatalf("sent %d events, want the original 1", len(r.events))
	}
	if r.events[0]["uuid"] != "only-once" {
		t.Fatalf("event = %v", r.events[0])
	}
}

func TestRequeueRespectsMaxQueue(t *testing.T) {
	dir := sandbox(t)
	r := newRelay(t)
	r.status.Store(503)
	var body bytes.Buffer
	for i := 0; body.Len() < maxQueue+32*1024; i++ {
		body.Write(oneEvent("e-" + strconv.Itoa(i)))
		body.WriteByte('\n')
	}
	writeAgedClaim(t, dir, "over", body.Bytes())
	Flush(t.Context(), r.srv.URL, http.DefaultTransport)
	if q := queueSize(t, dir); q > maxQueue {
		t.Fatalf("requeue wrote %d bytes, over the %d cap", q, maxQueue)
	}
	if n, _ := sendingFiles(t, dir); n != 0 {
		t.Fatalf("%d leftover .sending files", n)
	}
}

func TestAnOversizedClaimDoesNotRefillTheQueue(t *testing.T) {
	dir := sandbox(t)
	r := newRelay(t)
	r.status.Store(503)
	var body bytes.Buffer
	line := append(oneEvent("big"), '\n')
	for body.Len() < 2*1024*1024 {
		body.Write(line)
	}
	writeAgedClaim(t, dir, "huge", body.Bytes())
	Flush(t.Context(), r.srv.URL, http.DefaultTransport)
	if q := queueSize(t, dir); q > maxQueue {
		t.Fatalf("queue is %d bytes after a 2 MiB claim, over the %d cap", q, maxQueue)
	}
	if n, size := sendingFiles(t, dir); n != 0 {
		t.Fatalf("%d leftover .sending files (%d bytes)", n, size)
	}
}

func TestTelemetryStoreStaysUnderTheCap(t *testing.T) {
	dir := sandbox(t)
	r := newRelay(t)
	r.status.Store(503)
	line := append(oneEvent("cap"), '\n')
	chunk := bytes.Repeat(line, (100*1024)/len(line)+1)
	for i := 0; i < 20; i++ {
		path := filepath.Join(dir, "telemetry-bulk-"+strconv.Itoa(i)+".sending")
		if err := os.WriteFile(path, chunk, 0o600); err != nil {
			t.Fatal(err)
		}
		old := time.Now().Add(-2 * orphanAge)
		if err := os.Chtimes(path, old, old); err != nil {
			t.Fatal(err)
		}
	}
	Flush(t.Context(), r.srv.URL, http.DefaultTransport)
	n, sending := sendingFiles(t, dir)
	total := sending + queueSize(t, dir)
	if total > maxStored {
		t.Fatalf("store is %d bytes (%d sending files) after flush, over the %d cap", total, n, maxStored)
	}
}
