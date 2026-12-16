package main

import (
	"archive/tar"
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"time"
)

const (
	manifestType  = "application/vnd.oci.image.manifest.v1+json"
	configType    = "application/vnd.oci.image.config.v1+json"
	layerType     = "application/vnd.oci.image.layer.v1.tar"
	layoutVersion = `{"imageLayoutVersion":"1.0.0"}`
)

type descriptor struct {
	MediaType   string                             `json:"mediaType"`
	Digest      string                             `json:"digest"`
	Size        int64                              `json:"size"`
	Platform    *struct{ OS, Architecture string } `json:"platform,omitempty"`
	Annotations map[string]string                  `json:"annotations,omitempty"`
}
type manifest struct {
	Schema    int          `json:"schemaVersion"`
	MediaType string       `json:"mediaType,omitempty"`
	Config    descriptor   `json:"config"`
	Layers    []descriptor `json:"layers"`
}
type index struct {
	Schema    int          `json:"schemaVersion"`
	Manifests []descriptor `json:"manifests"`
}
type config struct {
	OS     string         `json:"os"`
	Arch   string         `json:"architecture"`
	Config map[string]any `json:"config"`
	RootFS struct {
		Type string   `json:"type"`
		IDs  []string `json:"diff_ids"`
	} `json:"rootfs"`
	History []any `json:"history,omitempty"`
}
type stage struct {
	cmdSet bool
	config
	layers []descriptor
	root   string
	args   map[string]string
}

func scratch(arch string) *stage {
	s := &stage{args: map[string]string{}, layers: []descriptor{}}
	s.OS = "linux"
	s.Arch = arch
	s.Config = map[string]any{"WorkingDir": "/", "Env": []string{"PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"}}
	s.RootFS.Type = "layers"
	s.RootFS.IDs = []string{}
	return s
}
func (s *stage) clone() *stage {
	dst := scratch(s.Arch)
	data, _ := json.Marshal(s.config)
	json.Unmarshal(data, &dst.config)
	dst.layers = append(dst.layers, s.layers...)
	for k, v := range s.args {
		dst.args[k] = v
	}
	return dst
}

func hash(b []byte) string { return fmt.Sprintf("sha256:%x", sha256.Sum256(b)) }
func valid(id string) bool {
	return len(id) == 71 && strings.HasPrefix(id, "sha256:") && strings.Trim(id[7:], "0123456789abcdef") == ""
}
func blob(dir, id string) string {
	return filepath.Join(dir, "blobs", "sha256", strings.TrimPrefix(id, "sha256:"))
}

func atomic(path string, write func(*os.File) error) error {
	if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
		return err
	}
	f, err := os.CreateTemp(filepath.Dir(path), ".pending-")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	err = write(f)
	closeErr := f.Close()
	if err != nil {
		return err
	}
	if closeErr != nil {
		return closeErr
	}
	return os.Rename(f.Name(), path)
}
func put(path string, data []byte) error {
	return atomic(path, func(f *os.File) error { _, err := f.Write(data); return err })
}
func verified(name string, d descriptor) bool {
	if !valid(d.Digest) {
		return false
	}
	f, err := os.Open(name)
	if err != nil {
		return false
	}
	defer f.Close()
	h := sha256.New()
	n, err := io.Copy(h, f)
	return err == nil && n == d.Size && fmt.Sprintf("sha256:%x", h.Sum(nil)) == d.Digest
}
func encode(dir, kind string, v any) (descriptor, error) {
	data, err := json.Marshal(v)
	if err != nil {
		return descriptor{}, err
	}
	d := descriptor{MediaType: kind, Digest: hash(data), Size: int64(len(data))}
	return d, put(blob(dir, d.Digest), data)
}
func copyBlob(src, dst string, d descriptor) error {
	if !valid(d.Digest) {
		return fmt.Errorf("invalid layer digest")
	}
	src = blob(src, d.Digest)
	dst = blob(dst, d.Digest)
	if verified(dst, d) {
		return nil
	}
	return atomic(dst, func(f *os.File) error {
		in, err := os.Open(src)
		if err != nil {
			return err
		}
		defer in.Close()
		h := sha256.New()
		n, err := io.Copy(io.MultiWriter(f, h), in)
		if err != nil {
			return err
		}
		if n != d.Size || fmt.Sprintf("sha256:%x", h.Sum(nil)) != d.Digest {
			return fmt.Errorf("corrupt layer %s", d.Digest)
		}
		return nil
	})
}

func (b *builder) publish(s *stage) error {
	if b.Tag == "" {
		raw, err := json.Marshal(s.config)
		if err != nil {
			return err
		}
		b.Tag = "docker.io/library/untagged:" + hash(raw)[7:]
	}
	dir := filepath.Join(b.Store, b.Tag)
	if b.Output != "" {
		dir = b.temp
	}
	for _, d := range s.layers {
		if err := copyBlob(b.cache, dir, d); err != nil {
			return err
		}
	}
	cfg, err := encode(dir, configType, s.config)
	if err != nil {
		return err
	}
	m, err := encode(dir, manifestType, manifest{2, manifestType, cfg, s.layers})
	if err != nil {
		return err
	}
	m.Annotations = map[string]string{"io.containerd.image.name": b.Tag, "org.opencontainers.image.ref.name": b.Tag[strings.LastIndexByte(b.Tag, ':')+1:]}
	idx, err := json.Marshal(index{2, []descriptor{m}})
	if err != nil {
		return err
	}
	if err = put(filepath.Join(dir, "oci-layout"), []byte(layoutVersion)); err != nil {
		return err
	}
	if err = put(filepath.Join(dir, "index.json"), idx); err != nil {
		return err
	}
	if b.Output == "" {
		fmt.Fprintln(os.Stderr, "OCI layout:", dir)
		return nil
	}
	emit := func(out *os.File) error {
		tw := tar.NewWriter(out)
		names := []string{"oci-layout", "index.json"}
		seen := map[string]bool{}
		for _, d := range append([]descriptor{m, cfg}, s.layers...) {
			if seen[d.Digest] {
				continue
			}
			seen[d.Digest] = true
			names = append(names, blob("", d.Digest))
		}
		for _, name := range names {
			f, err := os.Open(filepath.Join(dir, name))
			if err != nil {
				return err
			}
			err = tarFile(tw, name, f)
			f.Close()
			if err != nil {
				return err
			}
		}
		paths := []string{}
		for _, d := range s.layers {
			paths = append(paths, blob("", d.Digest))
		}
		legacy, err := json.Marshal([]map[string]any{{"Config": blob("", cfg.Digest), "RepoTags": []string{b.Tag}, "Layers": paths}})
		if err != nil {
			return err
		}
		if err = tw.WriteHeader(&tar.Header{Name: "manifest.json", Size: int64(len(legacy)), Mode: 0644}); err != nil {
			return err
		}
		if _, err = io.Copy(tw, bytes.NewReader(legacy)); err != nil {
			return err
		}
		return tw.Close()
	}
	if b.Output == "-" {
		return emit(os.Stdout)
	}
	return atomic(b.Output, emit)
}
func tarFile(tw *tar.Writer, name string, f *os.File) error {
	st, err := f.Stat()
	if err != nil {
		return err
	}
	if err = tw.WriteHeader(&tar.Header{Name: name, Size: st.Size(), Mode: 0644, ModTime: time.Unix(0, 0)}); err != nil {
		return err
	}
	_, err = io.Copy(tw, f)
	return err
}
