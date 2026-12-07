package agents

import (
	"slices"
	"strings"

	"github.com/superdesigndev/treg/cli/internal/ojson"
)

type member struct {
	key              string
	keyStart         int
	valStart, valEnd int
}

// setMember returns text with root.name set to entry, editing only that member's bytes and
// following the file's own indentation. ok is false when text is not an object it can edit that
// way; the caller then rewrites the whole file.
func setMember(text, root, name string, entry *ojson.Object) (string, bool) {
	top := skipSpace(text, 0)
	if top >= len(text) || text[top] != '{' {
		return "", false
	}
	tops, topEnd, ok := scanObject(text, top)
	if !ok {
		return "", false
	}
	unit := "  "
	if len(tops) > 0 && strings.Contains(text[top:tops[0].keyStart], "\n") {
		if u := lineIndent(text, tops[0].keyStart); u != "" {
			unit = u
		}
	}
	r, found := lastMember(tops, root)
	if !found {
		return insertMember(text, top, tops, topEnd, root, ojson.Ordered(name, entry), unit), true
	}
	if text[r.valStart] != '{' {
		oneLine := !strings.Contains(text[top:topEnd], "\n")
		value := render(ojson.Ordered(name, entry), lineIndent(text, r.keyStart), unit, oneLine)
		return text[:r.valStart] + value + text[r.valEnd:], true
	}
	servers, end, ok := scanObject(text, r.valStart)
	if !ok {
		return "", false
	}
	if m, found := lastMember(servers, name); found {
		oneLine := !strings.Contains(text[r.valStart:end], "\n")
		value := render(entry, lineIndent(text, m.keyStart), unit, oneLine)
		return text[:m.valStart] + value + text[m.valEnd:], true
	}
	return insertMember(text, r.valStart, servers, end, name, entry, unit), true
}

func insertMember(text string, open int, members []member, end int, key string, value any, unit string) string {
	oneLine := !strings.Contains(text[open:end], "\n")
	name := string(ojson.Compact(key)) + ": "
	if len(members) == 0 {
		if oneLine {
			return text[:open] + "{" + name + render(value, "", unit, true) + "}" + text[end+1:]
		}
		base := lineIndent(text, open)
		inner := base + unit
		return text[:open] + "{\n" + inner + name + render(value, inner, unit, false) + "\n" + base + "}" + text[end+1:]
	}
	last := members[len(members)-1]
	if oneLine {
		return text[:last.valEnd] + ", " + name + render(value, "", unit, true) + text[last.valEnd:]
	}
	indent := lineIndent(text, last.keyStart)
	return text[:last.valEnd] + ",\n" + indent + name + render(value, indent, unit, false) + text[last.valEnd:]
}

// render writes value as JSON: on one line with Python's default separators, or indented by unit
// with every line after the first starting at base.
func render(value any, base, unit string, oneLine bool) string {
	if oneLine {
		return ojson.Spaced(value)
	}
	return strings.ReplaceAll(ojson.Indented(value, unit), "\n", "\n"+base)
}

func lastMember(members []member, key string) (member, bool) {
	for _, m := range slices.Backward(members) {
		if m.key == key {
			return m, true
		}
	}
	return member{}, false
}

func lineIndent(text string, pos int) string {
	start := strings.LastIndexByte(text[:pos], '\n') + 1
	end := start
	for end < len(text) && (text[end] == ' ' || text[end] == '\t') {
		end++
	}
	return text[start:end]
}

func scanObject(text string, open int) ([]member, int, bool) {
	var members []member
	i := skipSpace(text, open+1)
	if i < len(text) && text[i] == '}' {
		return nil, i, true
	}
	for i < len(text) {
		if text[i] != '"' {
			return nil, 0, false
		}
		keyEnd, ok := skipString(text, i)
		if !ok {
			return nil, 0, false
		}
		key, err := ojson.Decode([]byte(text[i:keyEnd]))
		if err != nil {
			return nil, 0, false
		}
		k, _ := key.(string)
		j := skipSpace(text, keyEnd)
		if j >= len(text) || text[j] != ':' {
			return nil, 0, false
		}
		valStart := skipSpace(text, j+1)
		valEnd, ok := skipValue(text, valStart)
		if !ok {
			return nil, 0, false
		}
		members = append(members, member{k, i, valStart, valEnd})
		i = skipSpace(text, valEnd)
		if i >= len(text) {
			return nil, 0, false
		}
		switch text[i] {
		case '}':
			return members, i, true
		case ',':
			i = skipSpace(text, i+1)
		default:
			return nil, 0, false
		}
	}
	return nil, 0, false
}

func skipSpace(text string, i int) int {
	for i < len(text) && strings.IndexByte(" \t\n\r", text[i]) >= 0 {
		i++
	}
	return i
}

func skipString(text string, i int) (int, bool) {
	for j := i + 1; j < len(text); j++ {
		switch text[j] {
		case '\\':
			j++
		case '"':
			return j + 1, true
		}
	}
	return 0, false
}

func skipValue(text string, i int) (int, bool) {
	if i >= len(text) {
		return 0, false
	}
	switch text[i] {
	case '"':
		return skipString(text, i)
	case '{', '[':
		depth := 0
		for j := i; j < len(text); j++ {
			switch text[j] {
			case '"':
				end, ok := skipString(text, j)
				if !ok {
					return 0, false
				}
				j = end - 1
			case '{', '[':
				depth++
			case '}', ']':
				depth--
				if depth == 0 {
					return j + 1, true
				}
			}
		}
		return 0, false
	}
	j := i
	for j < len(text) && strings.IndexByte(",}] \t\n\r", text[j]) < 0 {
		j++
	}
	return j, j > i
}
