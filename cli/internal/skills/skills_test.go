package skills

import (
	"strings"
	"testing"
)

func TestEveryShippedSkillIsUsable(t *testing.T) {
	if len(Optional()) == 0 {
		t.Fatal("no workflow skills")
	}
	for _, s := range append(Optional(), Main()) {
		text := s.Text("https://registry.example")
		if !strings.HasPrefix(text, "---\nname: "+s.Name+"\n") || strings.Contains(text, "{BASE}") {
			t.Errorf("%s: not a filled skill", s.Name)
		}
		if !strings.Contains(text, "https://registry.example/") && !strings.Contains(text, "https://treg.to/") {
			t.Errorf("%s: names no registry", s.Name)
		}
		if s.Name != "treg" && s.Summary == "" {
			t.Errorf("%s: no summary to list it with", s.Name)
		}
	}
}

func TestWithLimit(t *testing.T) {
	text := Main().Text("https://registry.example")
	if WithLimit(text, 0.01) != text {
		t.Error("the default limit changed the skill")
	}
	setup, _, _ := strings.Cut(text, "\n## Money\n")
	raised := WithLimit(text, 0.05)
	if !strings.HasPrefix(raised, setup) {
		t.Error("a higher limit changed the text before the Money section")
	}
	_, money, _ := strings.Cut(raised, "\n## Money\n")
	for _, want := range []string{"price of $0.05 or less", "Before any call over $0.05 ", "can replace $0.05:"} {
		if !strings.Contains(money, want) {
			t.Errorf("no %q in the Money section", want)
		}
	}
	if strings.Contains(money, "$0.01") {
		t.Error("the Money section still states the default")
	}
	for usd, want := range map[float64]string{0: "$0", 0.005: "$0.005"} {
		lowered := WithLimit(text, usd)
		if strings.Contains(lowered, "$0.01") || !strings.Contains(lowered, "Before any call over "+want+" ") {
			t.Errorf("limit %v: not stated everywhere", usd)
		}
	}
}

func TestRevision(t *testing.T) {
	for text, want := range map[string]int{
		"---\nname: treg\n---\nbody\n":                                         1,
		"---\nname: treg\nmetadata:\n  summary: s\n  revision: 3\n---\nbody\n": 3,
		"---\r\nname: treg\r\nmetadata:\r\n  revision: \"4\"\r\n---\r\nbody":   4,
		"---\nname: treg\nversion: 0.33.0\n---\n":                              1,
		"---\nname: treg\n---\nmetadata:\n  revision: 9\n":                     1,
		"---\nname: treg\nmetadata:\n  revision: soon\n---\n":                  1,
		"my own notes\n": 1,
	} {
		if got := Revision(text); got != want {
			t.Errorf("%q: revision %d, want %d", text, got, want)
		}
	}
}
