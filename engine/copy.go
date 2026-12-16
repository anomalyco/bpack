package main

import (
	"archive/tar"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"strconv"
	"strings"
)

type rule struct {
	parts   []string
	include bool
}

func readIgnore(p plan) ([]rule, error) {
	var rules []rule
	for _, name := range []string{p.File + ".dockerignore", filepath.Join(p.Context, ".dockerignore")} {
		data, err := os.ReadFile(name)
		if errors.Is(err, fs.ErrNotExist) {
			continue
		}
		if err != nil {
			return nil, err
		}
		for _, raw := range strings.Split(strings.TrimPrefix(string(data), "\ufeff"), "\n") {
			if strings.HasPrefix(raw, "#") {
				continue
			}
			line := strings.TrimSpace(raw)
			if line == "" {
				continue
			}
			include := strings.HasPrefix(line, "!")
			if include {
				line = strings.TrimSpace(line[1:])
			}
			if line == "" {
				return nil, errors.New("empty ignore pattern")
			}
			line = strings.TrimPrefix(path.Clean(line), "/")
			if line == "." || line == "" {
				continue
			}
			parts := strings.Split(line, "/")
			for _, part := range parts {
				if _, err := path.Match(part, ""); err != nil {
					return nil, err
				}
			}
			rules = append(rules, rule{parts, include})
		}
		break
	}
	return rules, nil
}

// A match on any parent applies to its subtree. ** spans zero or more
// components. Keep walking excluded directories for later ! exceptions.
func matches(pattern, parts []string) bool {
	pos := 0
	star, retry := -1, 0
	for i := 0; i < len(parts); {
		if pos == len(pattern) {
			return true
		}
		if pattern[pos] == "**" {
			star = pos
			pos++
			retry = i
			continue
		}
		if ok, _ := path.Match(pattern[pos], parts[i]); ok {
			pos++
			i++
			continue
		}
		if star < 0 {
			return false
		}
		retry++
		i = retry
		pos = star + 1
	}
	return pos == len(pattern)
}
func ignored(rules []rule, name string) bool {
	if len(rules) == 0 {
		return false
	}
	parts := strings.Split(name, "/")
	excluded := false
	for _, r := range rules {
		if matches(r.parts, parts) {
			excluded = !r.include
		}
	}
	return excluded
}

func copyArgs(body string, vars map[string]string) ([]string, string, attrs, error) {
	var a attrs
	var from string
	for strings.HasPrefix(body, "--") {
		option, rest, _ := strings.Cut(body, " ")
		body = strings.TrimSpace(rest)
		key, value, _ := strings.Cut(option, "=")
		switch key {
		case "--from":
			if value == "" {
				return nil, "", a, errors.New("missing COPY stage")
			}
			from = value
		case "--chmod":
			n, err := strconv.ParseUint(value, 8, 12)
			if err != nil {
				return nil, "", a, err
			}
			mode := int64(n)
			a.mode = &mode
		case "--chown":
			uid, gid, ok := strings.Cut(value, ":")
			if !ok {
				gid = uid
			}
			u, e := strconv.ParseUint(uid, 10, 32)
			g, f := strconv.ParseUint(gid, 10, 32)
			if e != nil || f != nil {
				return nil, "", a, errors.New("--chown requires numeric IDs")
			}
			a.uid = int(u)
			a.gid = int(g)
		default:
			return nil, "", a, fmt.Errorf("unsupported COPY flag %q", key)
		}
	}
	if strings.HasPrefix(body, "[") {
		var args []string
		err := json.Unmarshal([]byte(body), &args)
		return args, from, a, err
	}
	args, err := words(body, vars)
	return args, from, a, err
}

func (b *builder) copy(s *stage, body string) error {
	args, from, a, err := copyArgs(body, s.vars())
	if err != nil {
		return err
	}
	if len(args) < 2 {
		return errors.New("expected sources and destination")
	}
	dir, rules := b.Context, b.ignore
	if from != "" {
		other := b.stages[from]
		if other == nil {
			return fmt.Errorf("unknown COPY stage %q", from)
		}
		if err = b.materialize(other); err != nil {
			return err
		}
		dir = other.root
		rules = nil
	}
	root, err := os.OpenRoot(dir)
	if err != nil {
		return err
	}
	defer root.Close()
	dest := args[len(args)-1]
	base := imagePath(s.cwd(), dest)
	asDir := strings.HasSuffix(dest, "/") || dest == "." || base == "/" || base == s.cwd()
	var sources []string
	for _, raw := range args[:len(args)-1] {
		src := path.Clean(strings.TrimLeft(raw, "/"))
		if !filepath.IsLocal(src) || raw == "" {
			return fmt.Errorf("invalid source %q", raw)
		}
		items, err := fs.Glob(root.FS(), src)
		if err != nil {
			return err
		}
		if len(items) == 0 {
			return fmt.Errorf("missing source: %s", src)
		}
		sources = append(sources, items...)
	}
	if len(sources) > 1 && !asDir {
		return errors.New("multiple sources need a directory destination")
	}
	if !asDir {
		kind, err := b.pathType(s, base)
		if err != nil {
			return err
		}
		asDir = kind == "dir"
	}
	d, err := b.layer(func(tw *tar.Writer) error {
		for _, src := range sources {
			if ignored(rules, src) {
				return fmt.Errorf("source excluded by .dockerignore: %s", src)
			}
			info, err := root.Lstat(src)
			if err != nil {
				return err
			}
			if info.Mode()&os.ModeSymlink != 0 {
				return fmt.Errorf("explicit symlink source %q: copy its containing directory", src)
			}
			if !info.IsDir() {
				target := base
				if asDir {
					target = path.Join(target, path.Base(src))
				}
				if err = writeEntry(tw, root, src, target[1:], info, a); err != nil {
					return err
				}
				continue
			}
			err = fs.WalkDir(root.FS(), src, func(name string, entry fs.DirEntry, err error) error {
				if err != nil {
					return err
				}
				if ignored(rules, name) {
					return nil
				}
				rel, err := filepath.Rel(src, name)
				if err != nil {
					return err
				}
				target := path.Join(base, rel)
				if target == "/" {
					return nil
				}
				st, err := entry.Info()
				if err != nil {
					return err
				}
				return writeEntry(tw, root, name, target[1:], st, a)
			})
			if err != nil {
				return err
			}
		}
		return nil
	})
	if err != nil {
		return err
	}
	return b.appendLayer(s, d, true)
}
