// Package telemetry records the CLI's usage events, once the user agreed to share them, in a local queue and sends them to the
// registry's relay during a later command, so no command waits on analytics and none is lost to a
// process that exits first. Only the fixed vocabulary in docs/context/interface/cli.md is recorded:
// never an argument, query, body, path, token, email or team identifier.
package telemetry

import (
	"bytes"
	"context"
	"encoding/json/v2"
	"io"
	"maps"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"time"
	"uuid"

	"github.com/superdesigndev/treg/cli/internal/buildinfo"
	"github.com/superdesigndev/treg/cli/internal/config"
	"github.com/superdesigndev/treg/cli/internal/ojson"
	"github.com/superdesigndev/treg/cli/internal/session"
)

const (
	queueName   = "telemetry-queue.jsonl"
	takenName   = "telemetry-taken.jsonl"
	pendingName = "telemetry-pending.jsonl"
	lockName    = "telemetry.lock"
	maxQueue    = 256 * 1024
	batchSize   = 50
	sendBudget  = 10 * time.Second
)

type Event struct {
	Event      string         `json:"event"`
	DistinctID string         `json:"distinct_id"`
	UUID       string         `json:"uuid"`
	Timestamp  string         `json:"timestamp"`
	Properties map[string]any `json:"properties"`
}

// Enabled is true only once the user agreed: `treg config --telemetry on`, or TREG_TELEMETRY=1|true|on
// in the environment. TREG_TELEMETRY=0|false|off and DO_NOT_TRACK=1 win over both. Otherwise nothing is
// written, sent, or read from the process tree.
func Enabled() bool {
	if os.Getenv("DO_NOT_TRACK") == "1" {
		return false
	}
	switch strings.ToLower(os.Getenv("TREG_TELEMETRY")) {
	case "0", "false", "off":
		return false
	case "1", "true", "on":
		return true
	}
	on := config.Load().Telemetry
	return on != nil && *on
}

// Discard deletes unsent events: those recorded before the user agreed, or by a release that did
// not ask, are never sent.
func Discard() {
	for _, name := range []string{queueName, takenName, pendingName} {
		_ = os.Remove(config.Sibling(name))
	}
}

// Forget deletes unsent events and the installation id.
func Forget() {
	Discard()
	_ = os.Remove(config.Sibling("analytics-id"))
}

// InstallationID is the random id in analytics-id beside the config, the one the installer and
// the Python CLI use, independent of login.
func InstallationID() string {
	path := config.Sibling("analytics-id")
	if raw, err := os.ReadFile(path); err == nil {
		if id, err := uuid.Parse(strings.TrimSpace(string(raw))); err == nil {
			return id.String()
		}
		return ""
	}
	_ = os.MkdirAll(filepath.Dir(path), 0o700)
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if err != nil {
		return ""
	}
	defer f.Close()
	id := uuid.New().String()
	if _, err := f.WriteString(id); err != nil {
		return ""
	}
	return id
}

// OSName is what the Python CLI reports as `os` (platform.system()).
func OSName() string {
	switch runtime.GOOS {
	case "darwin":
		return "Darwin"
	case "linux":
		return "Linux"
	case "windows":
		return "Windows"
	}
	return runtime.GOOS
}

// Command records one finished invocation.
func Command(command string, exitCode int, duration time.Duration, notes map[string]any, channel string) {
	if !Enabled() {
		return
	}
	id := InstallationID()
	if id == "" {
		return
	}
	s := session.Current(config.Path())
	props := map[string]any{}
	maps.Copy(props, notes)
	props["command"] = command
	props["exit_code"] = exitCode
	props["success"] = exitCode == 0
	props["duration_ms"] = duration.Milliseconds()
	props["session"] = s.ID
	props["agent"] = s.Agent
	props["cli_version"] = buildinfo.Version
	props["os"] = OSName()
	props["arch"] = runtime.GOARCH
	if channel != "" {
		props["channel"] = channel
	}
	record(Event{Event: "cli_command_completed", DistinctID: id, UUID: uuid.New().String(),
		Timestamp: time.Now().UTC().Format(time.RFC3339Nano), Properties: props})
}

// Update records how one background update ended: its outcome, the versions, and the fields of
// update.Download and update.Failure, empty strings left out.
func Update(props map[string]any, channel string) { report("cli_update_completed", props, channel) }

// Skills records how one pass over the agents' skill folders ended: counts and public skill names.
func Skills(props map[string]any, channel string) { report("cli_skills_synced", props, channel) }

func report(event string, props map[string]any, channel string) {
	if !Enabled() {
		return
	}
	id := InstallationID()
	if id == "" {
		return
	}
	kept := map[string]any{"os": OSName(), "arch": runtime.GOARCH}
	for k, v := range props {
		if v != "" {
			kept[k] = v
		}
	}
	if channel != "" {
		kept["channel"] = channel
	}
	record(Event{Event: event, DistinctID: id, UUID: uuid.New().String(),
		Timestamp: time.Now().UTC().Format(time.RFC3339Nano), Properties: kept})
}

func record(e Event) {
	line, err := json.Marshal(e)
	if err != nil {
		return
	}
	path := config.Sibling(queueName)
	if info, err := os.Stat(path); err == nil && info.Size() > maxQueue {
		return
	}
	_ = os.MkdirAll(filepath.Dir(path), 0o700)
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_APPEND, 0o600)
	if err != nil {
		return
	}
	defer f.Close()
	_, _ = f.Write(append(line, '\n'))
}

// Flush sends the queued events to the registry's relay. One process sends at a time, under a lock
// the operating system drops when its holder exits, so no event is read or sent by two processes
// at once. Whatever it cannot send stays pending for the next sender, and every file it reads is
// read only up to maxQueue, so a backlog never costs more disk or memory than that.
func Flush(ctx context.Context, registry string, transport http.RoundTripper) {
	if !Enabled() {
		Discard()
		return
	}
	dir := filepath.Dir(config.Path())
	unlock, ok := lock(filepath.Join(dir, lockName))
	if !ok {
		return
	}
	defer unlock()
	ctx, cancel := context.WithTimeout(ctx, sendBudget)
	defer cancel()
	discardClaims(dir)
	events := gather(dir)
	sent := 0
	for sent < len(events) {
		end := min(sent+batchSize, len(events))
		if !send(ctx, registry, transport, events[sent:end]) {
			break
		}
		sent = end
	}
	keep(dir, events[sent:])
	_ = os.Remove(filepath.Join(dir, takenName))
}

// discardClaims removes, unread, the per-sender claim files earlier releases left, and records
// how much they held.
func discardClaims(dir string) {
	matches, _ := filepath.Glob(filepath.Join(dir, "telemetry-*.sending"))
	var files, size int64
	for _, m := range matches {
		if info, err := os.Stat(m); err == nil && os.Remove(m) == nil {
			files++
			size += info.Size()
		}
	}
	if files == 0 {
		return
	}
	props := map[string]any{"files": files, "bytes": size, "cli_version": buildinfo.Version,
		"os": OSName(), "arch": runtime.GOARCH}
	if info, err := os.Stat(filepath.Join(dir, queueName)); err == nil {
		props["queue_bytes"] = info.Size()
	}
	if id := InstallationID(); id != "" {
		record(Event{Event: "cli_telemetry_cleanup", DistinctID: id, UUID: uuid.New().String(),
			Timestamp: time.Now().UTC().Format(time.RFC3339Nano), Properties: props})
	}
}

// gather returns what the last sender left pending, then the queue, up to maxQueue in all. The
// queue is taken by renaming it, so a command appending meanwhile starts a new one.
func gather(dir string) [][]byte {
	taken := filepath.Join(dir, takenName)
	if _, err := os.Stat(taken); err != nil {
		_ = os.Rename(filepath.Join(dir, queueName), taken)
	}
	var events [][]byte
	budget := maxQueue
	for _, path := range []string{filepath.Join(dir, pendingName), taken} {
		lines, read := readLines(path, budget)
		events = append(events, lines...)
		budget -= read
	}
	return events
}

func readLines(path string, budget int) ([][]byte, int) {
	f, err := os.Open(path)
	if err != nil {
		return nil, 0
	}
	defer f.Close()
	data, _ := io.ReadAll(io.LimitReader(f, int64(budget)))
	var lines [][]byte
	for line := range bytes.SplitSeq(data, []byte("\n")) {
		if line = bytes.TrimSpace(line); len(line) > 0 && ojson.Valid(line) {
			lines = append(lines, line)
		}
	}
	return lines, len(data)
}

func keep(dir string, lines [][]byte) {
	pending := filepath.Join(dir, pendingName)
	if len(lines) == 0 {
		_ = os.Remove(pending)
		return
	}
	var body bytes.Buffer
	for _, l := range lines {
		body.Write(l)
		body.WriteByte('\n')
	}
	tmp := pending + ".tmp"
	if os.WriteFile(tmp, body.Bytes(), 0o600) == nil {
		_ = os.Rename(tmp, pending)
	}
}

// send reports whether the batch is done with: delivered, or refused for good (a 4xx other than
// 429 would be refused again).
func send(ctx context.Context, registry string, transport http.RoundTripper, lines [][]byte) bool {
	var body bytes.Buffer
	body.WriteString(`{"events":[`)
	body.Write(bytes.Join(lines, []byte(",")))
	body.WriteString(`]}`)
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, strings.TrimRight(registry, "/")+"/cli/events", &body)
	if err != nil {
		return true
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("User-Agent", buildinfo.UserAgent())
	resp, err := (&http.Client{Transport: transport}).Do(req)
	if err != nil {
		return false
	}
	resp.Body.Close()
	if resp.StatusCode == http.StatusNotFound || resp.StatusCode == http.StatusMethodNotAllowed {
		// A registry without the relay: drop, never retry.
		return true
	}
	return resp.StatusCode < 500 && resp.StatusCode != http.StatusTooManyRequests
}
