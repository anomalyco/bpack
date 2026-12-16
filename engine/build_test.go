package main

import (
	"archive/tar"
	"bytes"
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

func TestIgnore(t *testing.T) {
	p := plan{Context: t.TempDir()}
	p.File = filepath.Join(p.Context, "Dockerfile")
	if err := os.WriteFile(p.File+".dockerignore", []byte("**/*.key\nstate\n!state/include/\n"), 0600); err != nil {
		t.Fatal(err)
	}
	rules, err := readIgnore(p)
	if err != nil {
		t.Fatal(err)
	}
	for name, want := range map[string]bool{"a/b.key": true, "test.key": true, "x.key.txt": false, "state/db/1": true, "state/include/a": false} {
		if got := ignored(rules, name); got != want {
			t.Errorf("%s excluded=%v", name, got)
		}
	}
}

func TestWords(t *testing.T) {
	got, err := words(`NAME="$X main" LITERAL='$X' path\ with\ spaces`, map[string]string{"X": "test"})
	if err != nil || !reflect.DeepEqual(got, []string{"NAME=test main", "LITERAL=$X", "path with spaces"}) {
		t.Fatalf("got %v, %v", got, err)
	}
}

func TestStageReplay(t *testing.T) {
	b := builder{cache: t.TempDir(), temp: t.TempDir()}
	if err := os.MkdirAll(filepath.Join(b.cache, "blobs/sha256"), 0700); err != nil {
		t.Fatal(err)
	}
	ctx := t.TempDir()
	if err := os.WriteFile(filepath.Join(ctx, "file"), []byte("before"), 0644); err != nil {
		t.Fatal(err)
	}
	b.Context = ctx
	s := scratch("amd64")
	if err := b.copy(s, "file /a"); err != nil {
		t.Fatal(err)
	}
	if err := b.materialize(s); err != nil {
		t.Fatal(err)
	}
	before, err := snapshot(s.root)
	if err != nil {
		t.Fatal(err)
	}
	if err = os.Remove(filepath.Join(s.root, "a")); err != nil {
		t.Fatal(err)
	}
	if err = os.WriteFile(filepath.Join(s.root, "b"), []byte("after"), 0644); err != nil {
		t.Fatal(err)
	}
	d, err := b.changes(s, before)
	if err != nil {
		t.Fatal(err)
	}
	if err = b.appendLayer(s, d, false); err != nil {
		t.Fatal(err)
	}
	replay := s.clone()
	if err = b.materialize(replay); err != nil {
		t.Fatal(err)
	}
	if _, err = os.Stat(filepath.Join(replay.root, "a")); !os.IsNotExist(err) {
		t.Fatalf("whiteout not applied: %v", err)
	}
	data, err := os.ReadFile(filepath.Join(replay.root, "b"))
	if err != nil || string(data) != "after" {
		t.Fatalf("got %q %v", data, err)
	}
	if err = os.WriteFile(blob(b.cache, d.Digest), bytes.Repeat([]byte{0}, int(d.Size)), 0644); err != nil {
		t.Fatal(err)
	}
	if err = b.materialize(s.clone()); err == nil {
		t.Fatal("corrupt cached layer accepted")
	}
}

func TestLayerCannotWriteThroughAbsoluteLink(t *testing.T) {
	b := builder{cache: t.TempDir(), temp: t.TempDir()}
	if err := os.MkdirAll(filepath.Join(b.cache, "blobs/sha256"), 0700); err != nil {
		t.Fatal(err)
	}
	outside := t.TempDir()
	layer, err := b.layer(func(tw *tar.Writer) error {
		if err := tw.WriteHeader(&tar.Header{Name: "link", Typeflag: tar.TypeSymlink, Linkname: outside}); err != nil {
			return err
		}
		return tw.WriteHeader(&tar.Header{Name: "link/x", Mode: 0644})
	})
	if err != nil {
		t.Fatal(err)
	}
	s := scratch("amd64")
	if err = b.appendLayer(s, layer, false); err != nil {
		t.Fatal(err)
	}
	if err = b.materialize(s); err == nil {
		t.Fatal("absolute host link followed")
	}
	if _, err = os.Stat(filepath.Join(outside, "x")); !os.IsNotExist(err) {
		t.Fatalf("unexpected host write: %v", err)
	}
}
