package main

import (
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"
)

type registry struct {
	host, repo, ref, token string
	client                 http.Client
}

var component = regexp.MustCompile(`^[a-z0-9]+(?:[._]|__|-+|[a-z0-9])*$`)
var tagPattern = regexp.MustCompile(`^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$`)
var challengeField = regexp.MustCompile(`([a-z]+)="([^"]*)"`)

func reference(name string) (*registry, string, error) {
	raw, digest, pinned := strings.Cut(name, "@")
	if pinned && !valid(digest) {
		return nil, "", fmt.Errorf("expected sha256 digest for %s", name)
	}
	tag := "latest"
	if i := strings.LastIndexByte(raw, ':'); i > strings.LastIndexByte(raw, '/') {
		tag = raw[i+1:]
		raw = raw[:i]
	}
	host := "docker.io"
	if head, tail, ok := strings.Cut(raw, "/"); ok && (head == "localhost" || strings.ContainsAny(head, ".:")) {
		host, raw = head, tail
	}
	if host == "index.docker.io" {
		host = "docker.io"
	}
	if host == "docker.io" && !strings.Contains(raw, "/") {
		raw = "library/" + raw
	}
	if !tagPattern.MatchString(tag) || strings.ContainsAny(host, "@\\?#% ") || host == ".." || host == "." {
		return nil, "", fmt.Errorf("invalid reference %q", name)
	}
	for _, part := range strings.Split(raw, "/") {
		if !component.MatchString(part) {
			return nil, "", fmt.Errorf("invalid reference %q", name)
		}
	}
	canonical := host + "/" + raw + ":" + tag
	if host == "docker.io" {
		host = "registry-1.docker.io"
	}
	if pinned {
		tag = digest
	}
	r := &registry{host: host, repo: raw, ref: tag, client: http.Client{Timeout: 5 * time.Minute}}
	r.client.CheckRedirect = func(req *http.Request, via []*http.Request) error {
		if req.URL.Scheme != "https" || len(via) >= 10 {
			return errors.New("invalid registry redirect")
		}
		if req.URL.Host != via[0].URL.Host {
			req.Header.Del("Authorization")
		}
		return nil
	}
	return r, canonical, nil
}

func (r *registry) authorize(challenge string) error {
	if !strings.HasPrefix(strings.ToLower(challenge), "bearer ") {
		return errors.New("registry requires credentials; only anonymous pulls supported")
	}
	fields := map[string]string{}
	for _, m := range challengeField.FindAllStringSubmatch(challenge, -1) {
		fields[m[1]] = m[2]
	}
	u, err := url.Parse(fields["realm"])
	if err != nil || u.Scheme != "https" || u.Host == "" || u.User != nil {
		return errors.New("invalid registry token service")
	}
	q := u.Query()
	q.Set("service", fields["service"])
	q.Set("scope", "repository:"+r.repo+":pull")
	u.RawQuery = q.Encode()
	resp, err := r.client.Get(u.String())
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return fmt.Errorf("registry token service: %s", resp.Status)
	}
	var v struct {
		Token  string
		Access string `json:"access_token"`
	}
	if err := json.NewDecoder(io.LimitReader(resp.Body, 1<<20)).Decode(&v); err != nil {
		return err
	}
	r.token = v.Token
	if r.token == "" {
		r.token = v.Access
	}
	if r.token == "" {
		return errors.New("registry returned no anonymous token")
	}
	return nil
}

func (r *registry) get(kind, id string) (io.ReadCloser, error) {
	endpoint := "https://" + r.host + "/v2/" + r.repo + "/" + kind + "/" + id
	req, err := http.NewRequest("GET", endpoint, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Accept-Encoding", "identity")
	if kind == "manifests" {
		req.Header.Set("Accept", strings.Join([]string{manifestType, "application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.v2+json", "application/vnd.docker.distribution.manifest.list.v2+json"}, ", "))
	}
	for {
		if r.token != "" {
			req.Header.Set("Authorization", "Bearer "+r.token)
		}
		resp, err := r.client.Do(req)
		if err != nil {
			return nil, err
		}
		if resp.StatusCode == 200 {
			return resp.Body, nil
		}
		resp.Body.Close()
		if resp.StatusCode != 401 || r.token != "" {
			return nil, fmt.Errorf("%s: %s", endpoint, resp.Status)
		}
		if err := r.authorize(resp.Header.Get("WWW-Authenticate")); err != nil {
			return nil, err
		}
	}
}

func (r *registry) fetch(dir string, d descriptor) error {
	if !valid(d.Digest) || d.Size < 0 || d.Size > 1<<40 {
		return errors.New("invalid blob descriptor")
	}
	dest := blob(dir, d.Digest)
	if verified(dest, d) {
		return nil
	}
	return atomic(dest, func(out *os.File) error {
		in, err := r.get("blobs", d.Digest)
		if err != nil {
			return err
		}
		defer in.Close()
		h := sha256.New()
		n, err := io.Copy(io.MultiWriter(out, h), io.LimitReader(in, d.Size+1))
		if err != nil {
			return err
		}
		if n != d.Size || fmt.Sprintf("sha256:%x", h.Sum(nil)) != d.Digest {
			return fmt.Errorf("invalid downloaded blob %s", d.Digest)
		}
		return nil
	})
}

func (r *registry) pull(dir, arch string) (descriptor, error) {
	ref := r.ref
	for depth := 0; depth < 4; depth++ {
		body, err := r.get("manifests", ref)
		if err != nil {
			return descriptor{}, err
		}
		data, err := io.ReadAll(io.LimitReader(body, 8<<20))
		body.Close()
		if err != nil {
			return descriptor{}, err
		}
		if valid(ref) && hash(data) != ref {
			return descriptor{}, fmt.Errorf("manifest digest mismatch for %s", ref)
		}
		var idx index
		if err = json.Unmarshal(data, &idx); err != nil {
			return descriptor{}, err
		}
		if idx.Schema != 2 {
			return descriptor{}, errors.New("unsupported registry schema")
		}
		if idx.Manifests != nil {
			ref = ""
			for _, d := range idx.Manifests {
				if d.Platform != nil && d.Platform.OS == "linux" && d.Platform.Architecture == arch {
					ref = d.Digest
					break
				}
			}
			if !valid(ref) {
				return descriptor{}, fmt.Errorf("no linux/%s manifest", arch)
			}
			continue
		}
		var m manifest
		if err = json.Unmarshal(data, &m); err != nil {
			return descriptor{}, err
		}
		if err = r.fetch(dir, m.Config); err != nil {
			return descriptor{}, err
		}
		// Each goroutine uses its own copy of the HTTP authorization state.
		errs := make([]error, len(m.Layers))
		var wg sync.WaitGroup
		sem := make(chan struct{}, 4)
		for i, d := range m.Layers {
			sem <- struct{}{}
			wg.Go(func() {
				defer func() { <-sem }()
				c := *r
				errs[i] = c.fetch(dir, d)
			})
		}
		wg.Wait()
		if err = errors.Join(errs...); err != nil {
			return descriptor{}, err
		}
		d := descriptor{Digest: hash(data), Size: int64(len(data)), MediaType: m.MediaType}
		return d, put(blob(dir, d.Digest), data)
	}
	return descriptor{}, errors.New("too many nested manifest indexes")
}

func (b *builder) base(name string) (*stage, error) {
	if name == "scratch" {
		return scratch(b.Arch), nil
	}
	if prev := b.stages[name]; prev != nil {
		return prev.clone(), nil
	}
	r, canonical, err := reference(name)
	if err != nil {
		return nil, err
	}
	pinned := valid(r.ref)
	src := b.cache
	var d descriptor
	refFile := filepath.Join(b.cache, "refs", hash([]byte(name + "/" + b.Arch))[7:])
	if !b.Pull {
		if !pinned {
			layout := filepath.Join(b.Store, canonical)
			raw, e := os.ReadFile(filepath.Join(layout, "index.json"))
			if e == nil {
				var idx index
				if json.Unmarshal(raw, &idx) != nil || len(idx.Manifests) != 1 {
					return nil, errors.New("expected a single-image OCI layout")
				}
				d = idx.Manifests[0]
				src = layout
			} else if !os.IsNotExist(e) {
				return nil, e
			}
		}
		if d.Digest == "" {
			if raw, e := os.ReadFile(refFile); e == nil {
				var cached descriptor
				if json.Unmarshal(raw, &cached) == nil && valid(cached.Digest) && (!pinned || cached.Digest == r.ref) && verified(blob(src, cached.Digest), cached) {
					d = cached
				}
			}
		}
	}
	if d.Digest == "" {
		fmt.Fprintln(os.Stderr, "pulling", name)
		d, err = r.pull(b.cache, b.Arch)
		if err != nil {
			return nil, err
		}
		raw, _ := json.Marshal(d)
		if err = put(refFile, raw); err != nil {
			return nil, err
		}
	}
	if !valid(d.Digest) || !verified(blob(src, d.Digest), d) {
		return nil, errors.New("invalid base manifest")
	}
	data, err := os.ReadFile(blob(src, d.Digest))
	if err != nil {
		return nil, err
	}
	var m manifest
	if err = json.Unmarshal(data, &m); err != nil {
		return nil, err
	}
	if !valid(m.Config.Digest) || !verified(blob(src, m.Config.Digest), m.Config) {
		return nil, errors.New("invalid base configuration")
	}
	data, err = os.ReadFile(blob(src, m.Config.Digest))
	if err != nil {
		return nil, err
	}
	s := &stage{args: map[string]string{}}
	if err = json.Unmarshal(data, &s.config); err != nil {
		return nil, err
	}
	if s.OS != "linux" || s.Arch != b.Arch || len(s.RootFS.IDs) != len(m.Layers) {
		return nil, errors.New("incompatible base platform or layer count")
	}
	if s.Config == nil {
		s.Config = map[string]any{}
	}
	if triggers, _ := s.Config["OnBuild"].([]any); len(triggers) > 0 {
		return nil, errors.New("ONBUILD triggers are unsupported")
	}
	for i, l := range m.Layers {
		if !valid(l.Digest) || !valid(s.RootFS.IDs[i]) {
			return nil, errors.New("invalid layer digest")
		}
		if src != b.cache {
			if err = copyBlob(src, b.cache, l); err != nil {
				return nil, err
			}
		}
		switch l.MediaType {
		case "application/vnd.docker.image.rootfs.diff.tar.gzip":
			l.MediaType = layerType + "+gzip"
		case "application/vnd.docker.image.rootfs.diff.tar":
			l.MediaType = layerType
		}
		if l.MediaType != layerType && l.MediaType != layerType+"+gzip" {
			return nil, fmt.Errorf("unsupported layer format %s", l.MediaType)
		}
		s.layers = append(s.layers, l)
	}
	return s, nil
}
