package commands

import (
	"bytes"
	"strings"
	"testing"

	"github.com/superdesigndev/treg/cli/internal/config"
)

func TestRootHelpNamesTelemetryOptOut(t *testing.T) {
	cmd := Root(NewEnv(&config.Config{}, false, ""))
	var buf bytes.Buffer
	cmd.SetOut(&buf)
	cmd.SetArgs([]string{"--help"})
	if err := cmd.Execute(); err != nil {
		t.Fatal(err)
	}
	out := buf.String()
	if !strings.Contains(out, "TREG_TELEMETRY") || !strings.Contains(out, "DO_NOT_TRACK") {
		t.Fatalf("help omitted the telemetry opt-out:\n%s", out)
	}
}
