package main

import (
	"archive/tar"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
)

type builder struct {
	plan
	cache, temp string
	stages      map[string]*stage
	overrides   map[string]string
	ignore      []rule
}

func inside(dir, name string) bool {
	rel, err := filepath.Rel(dir, name)
	return err == nil && filepath.IsLocal(rel)
}

func build(p plan) error {
	var err error
	if p.Store, err = filepath.Abs(p.Store); err != nil {
		return err
	}
	if inside(p.Context, p.Store) {
		return errors.New("set BPACK_STORE outside the build context")
	}
	if p.Output != "" && p.Output != "-" {
		p.Output, err = filepath.Abs(p.Output)
		if err != nil {
			return err
		}
		if _, e := os.Lstat(p.Output); e == nil && inside(p.Context, p.Output) {
			return errors.New("existing output in build context")
		}
	}
	b := builder{plan: p, cache: filepath.Join(p.Store, ".cache"), stages: map[string]*stage{}, overrides: map[string]string{}}
	if err = os.MkdirAll(filepath.Join(b.cache, "blobs", "sha256"), 0700); err != nil {
		return err
	}
	if b.temp, err = os.MkdirTemp(b.cache, "build-"); err != nil {
		return err
	}
	defer os.RemoveAll(b.temp)
	for _, a := range p.Args {
		key, value, ok := strings.Cut(a, "=")
		if !ok || key == "" {
			return errors.New("expected --build-arg NAME=value")
		}
		b.overrides[key] = value
	}
	if b.ignore, err = readIgnore(p); err != nil {
		return err
	}
	global := map[string]string{"TARGETARCH": p.Arch, "TARGETOS": "linux", "TARGETPLATFORM": "linux/" + p.Arch}
	var current *stage
	var alias string
	var index int
	for _, st := range p.Steps {
		if st.Op == "from" {
			if current != nil {
				b.stages[strconv.Itoa(index)] = current
				if alias != "" {
					b.stages[alias] = current
				}
				if p.Target != "" && (p.Target == alias || p.Target == strconv.Itoa(index)) {
					return b.publish(current)
				}
				index++
			}
			fields, err := words(st.Body, global)
			if err != nil {
				return err
			}
			if len(fields) > 0 && fields[0] == "--platform=linux/"+p.Arch {
				fields = fields[1:]
			}
			alias = ""
			if len(fields) == 3 && strings.EqualFold(fields[1], "AS") {
				alias = fields[2]
			} else if len(fields) != 1 {
				return fmt.Errorf("line %d: invalid FROM", st.Line)
			}
			if alias != "" && b.stages[alias] != nil {
				return fmt.Errorf("duplicate stage: %s", alias)
			}
			current, err = b.base(fields[0])
			if err != nil {
				return fmt.Errorf("line %d FROM %s: %w", st.Line, fields[0], err)
			}
			continue
		}
		if st.Op == "arg" {
			key, value, def := strings.Cut(st.Body, "=")
			if key == "" || strings.ContainsAny(key, " \t") {
				return fmt.Errorf("line %d: expected ARG name", st.Line)
			}
			scope := global
			if current != nil {
				scope = current.args
			}
			if v, ok := b.overrides[key]; ok {
				scope[key] = v
			} else if def {
				scope[key] = os.Expand(value, func(k string) string { return scope[k] })
			} else if v, ok := global[key]; ok {
				scope[key] = v
			}
			continue
		}
		if current == nil {
			return fmt.Errorf("line %d: expected FROM", st.Line)
		}
		fmt.Fprintf(os.Stderr, "[%d] %s\n", st.Line, strings.ToUpper(st.Op))
		if err := b.instruction(current, st); err != nil {
			return fmt.Errorf("line %d %s: %w", st.Line, strings.ToUpper(st.Op), err)
		}
	}
	if current == nil {
		return errors.New("missing FROM")
	}
	if p.Target != "" && p.Target != alias && p.Target != strconv.Itoa(index) {
		return fmt.Errorf("unknown target %q", p.Target)
	}
	return b.publish(current)
}

func (s *stage) text(key string) string { v, _ := s.Config[key].(string); return v }
func (s *stage) cwd() string {
	if s.text("WorkingDir") == "" {
		return "/"
	}
	return s.text("WorkingDir")
}
func (s *stage) list(key string) []string {
	switch v := s.Config[key].(type) {
	case []string:
		return append([]string{}, v...)
	case []any:
		out := []string{}
		for _, x := range v {
			out = append(out, fmt.Sprint(x))
		}
		return out
	}
	return nil
}
func (s *stage) environment() []string {
	env := s.list("Env")
	names := map[string]bool{}
	for _, e := range env {
		k, _, _ := strings.Cut(e, "=")
		names[k] = true
	}
	var extra []string
	for k, v := range s.args {
		if !names[k] {
			extra = append(extra, k+"="+v)
		}
	}
	sort.Strings(extra)
	return append(env, extra...)
}
func (s *stage) vars() map[string]string {
	v := map[string]string{}
	for _, kv := range s.environment() {
		k, value, _ := strings.Cut(kv, "=")
		v[k] = value
	}
	return v
}

func (s *stage) command(body string) ([]string, error) {
	if strings.HasPrefix(body, "[") {
		var out []string
		if err := json.Unmarshal([]byte(body), &out); err != nil {
			return nil, err
		}
		return out, nil
	}
	shell := s.list("Shell")
	if len(shell) == 0 {
		shell = []string{"/bin/sh", "-c"}
	}
	return append(shell, body), nil
}

// Parse Dockerfile words, never host shell commands. RUN shell expansion happens
// only inside the build stage, with that stage's environment.
func words(body string, vars map[string]string) ([]string, error) {
	var out []string
	var token strings.Builder
	var quote byte
	active := false
	for i := 0; i < len(body); i++ {
		c := body[i]
		if quote == 0 && (c == ' ' || c == '\t') {
			if active {
				out = append(out, token.String())
				token.Reset()
				active = false
			}
			continue
		}
		active = true
		if c == '\'' || c == '"' {
			if quote == 0 {
				quote = c
				continue
			}
			if c == quote {
				quote = 0
				continue
			}
		}
		if quote != '\'' && c == '\\' {
			i++
			if i >= len(body) {
				return nil, errors.New("trailing escape")
			}
			token.WriteByte(body[i])
			continue
		}
		if quote != '\'' && c == '$' {
			start := i + 1
			end := start
			if start < len(body) && body[start] == '{' {
				start++
				for end = start; end < len(body) && body[end] != '}'; end++ {
				}
				if end == len(body) || strings.ContainsAny(body[start:end], ":+-?") {
					return nil, errors.New("unsupported variable expansion")
				}
				i = end
			} else {
				for end < len(body) && strings.ContainsRune("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_", rune(body[end])) {
					end++
				}
				if end == start {
					token.WriteByte(c)
					continue
				}
				i = end - 1
			}
			token.WriteString(vars[body[start:end]])
			continue
		}
		token.WriteByte(c)
	}
	if quote != 0 {
		return nil, errors.New("unclosed quote")
	}
	if active {
		out = append(out, token.String())
	}
	return out, nil
}

func imagePath(wd, value string) string {
	if path.IsAbs(value) {
		return path.Clean(value)
	}
	return path.Join(wd, value)
}

func (b *builder) instruction(s *stage, st step) error {
	switch st.Op {
	case "copy":
		return b.copy(s, st.Body)
	case "run":
		return b.run(s, st.Body)
	case "cmd", "entrypoint", "shell":
		if st.Op == "shell" && !strings.HasPrefix(st.Body, "[") {
			return errors.New("SHELL requires a JSON array")
		}
		cmd, err := s.command(st.Body)
		if err != nil {
			return err
		}
		switch st.Op {
		case "cmd":
			s.Config["Cmd"] = cmd
			s.cmdSet = true
		case "shell":
			s.Config["Shell"] = cmd
		case "entrypoint":
			s.Config["Entrypoint"] = cmd
			if !s.cmdSet {
				delete(s.Config, "Cmd")
			}
		}
		return nil
	}
	args, err := words(st.Body, s.vars())
	if err != nil {
		return err
	}
	if len(args) == 0 {
		return errors.New("missing argument")
	}
	switch st.Op {
	case "env", "label":
		if !strings.Contains(args[0], "=") {
			args = []string{args[0] + "=" + strings.Join(args[1:], " ")}
		}
		for _, pair := range args {
			key, val, ok := strings.Cut(pair, "=")
			if !ok || key == "" {
				return errors.New("expected NAME=value")
			}
			if st.Op == "label" {
				labels, _ := s.Config["Labels"].(map[string]any)
				if labels == nil {
					labels = map[string]any{}
				}
				labels[key] = val
				s.Config["Labels"] = labels
			} else {
				env := s.list("Env")
				found := false
				for i, item := range env {
					if strings.HasPrefix(item, key+"=") {
						env[i] = pair
						found = true
					}
				}
				if !found {
					env = append(env, pair)
				}
				s.Config["Env"] = env
			}
		}
	case "workdir":
		dir := imagePath(s.cwd(), strings.Join(args, " "))
		s.Config["WorkingDir"] = dir
		if dir == "/" {
			return nil
		}
		kind, err := b.pathType(s, dir)
		if err != nil {
			return err
		}
		if kind == "dir" {
			return nil
		}
		if kind == "file" {
			return fmt.Errorf("%s isn't a directory", dir)
		}
		d, err := b.layer(func(tw *tar.Writer) error {
			return tw.WriteHeader(&tar.Header{Name: dir[1:] + "/", Typeflag: tar.TypeDir, Mode: 0755})
		})
		if err != nil {
			return err
		}
		return b.appendLayer(s, d, true)
	case "user", "stopsignal":
		if len(args) != 1 {
			return errors.New("expected one argument")
		}
		if st.Op == "user" {
			s.Config["User"] = args[0]
		} else {
			s.Config["StopSignal"] = args[0]
		}
	case "volume", "expose":
		key := "Volumes"
		if st.Op == "expose" {
			key = "ExposedPorts"
		} else if strings.HasPrefix(st.Body, "[") {
			if err = json.Unmarshal([]byte(st.Body), &args); err != nil {
				return err
			}
		}
		items, _ := s.Config[key].(map[string]any)
		if items == nil {
			items = map[string]any{}
		}
		for _, item := range args {
			if st.Op == "expose" && !strings.Contains(item, "/") {
				item += "/tcp"
			}
			items[item] = map[string]any{}
		}
		s.Config[key] = items
	default:
		return fmt.Errorf("unsupported instruction %s", st.Op)
	}
	return nil
}
