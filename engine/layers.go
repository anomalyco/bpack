package main

import (
	"archive/tar"
	"compress/gzip"
	"crypto/sha256"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"sort"
	"strings"
	"syscall"
	"time"
)

// A stage is a list of immutable blobs until RUN or COPY --from needs actual files.
func (b *builder) materialize(s *stage) error {
	if s.root != "" {
		return nil
	}
	dir, err := os.MkdirTemp(b.temp, "stage-")
	if err != nil {
		return err
	}
	root, err := os.OpenRoot(dir)
	if err != nil {
		return err
	}
	defer root.Close()
	for i, d := range s.layers {
		if err := b.unpack(root, d, s.RootFS.IDs[i]); err != nil {
			return fmt.Errorf("unpack %s: %w", d.Digest, err)
		}
	}
	s.root = dir
	return nil
}

func cleanMember(name string) (string, error) {
	name = path.Clean(name)
	if !filepath.IsLocal(name) {
		return "", fmt.Errorf("invalid layer path %q", name)
	}
	return name, nil
}

func (b *builder) unpack(root *os.Root, d descriptor, diff string) error {
	f, err := os.Open(blob(b.cache, d.Digest))
	if err != nil {
		return err
	}
	defer f.Close()
	compressed := sha256.New()
	var input io.Reader = io.TeeReader(f, compressed)
	if d.MediaType == layerType+"+gzip" {
		z, e := gzip.NewReader(input)
		if e != nil {
			return e
		}
		defer z.Close()
		input = z
	}
	plain := sha256.New()
	input = io.TeeReader(input, plain)
	reader := tar.NewReader(input)
	for {
		h, err := reader.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			return err
		}
		name, err := cleanMember(h.Name)
		if err != nil {
			return err
		}
		if name == "." {
			continue
		}
		dir, leaf := path.Split(name)
		if strings.HasPrefix(leaf, ".wh.") {
			parent := path.Dir(name)
			if leaf == ".wh..wh..opq" {
				entries, err := fs.ReadDir(root.FS(), parent)
				if errors.Is(err, fs.ErrNotExist) {
					continue
				}
				if err != nil {
					return err
				}
				for _, entry := range entries {
					if err = root.RemoveAll(path.Join(parent, entry.Name())); err != nil {
						return err
					}
				}
			} else {
				target := strings.TrimPrefix(leaf, ".wh.")
				if target == "" || target == "." || target == ".." {
					return errors.New("invalid whiteout")
				}
				if err = root.RemoveAll(path.Join(parent, target)); err != nil {
					return err
				}
			}
			continue
		}
		if dir != "" {
			if err = root.MkdirAll(path.Dir(name), 0755); err != nil {
				return err
			}
		}
		if old, e := root.Lstat(name); e == nil && !(old.IsDir() && h.Typeflag == tar.TypeDir) {
			if err = root.RemoveAll(name); err != nil {
				return err
			}
		}
		perm := h.FileInfo().Mode().Perm()
		switch h.Typeflag {
		case tar.TypeDir:
			if err = root.MkdirAll(name, 0755); err != nil {
				return err
			}
			if err = root.Chmod(name, perm|0700); err != nil {
				return err
			}
		case tar.TypeSymlink:
			if err = root.Symlink(h.Linkname, name); err != nil {
				return err
			}
		case tar.TypeLink:
			target, e := cleanMember(h.Linkname)
			if e != nil {
				return e
			}
			if err = root.Link(target, name); err != nil {
				return err
			}
		case tar.TypeReg:
			out, e := root.OpenFile(name, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
			if e != nil {
				return e
			}
			_, err = io.Copy(out, reader)
			if err == nil {
				err = out.Chmod(perm)
			}
			ce := out.Close()
			if err != nil {
				return err
			}
			if ce != nil {
				return ce
			}
		default:
			return fmt.Errorf("unsupported tar type %d for %s", h.Typeflag, name)
		}
		if (h.Uid != 0 || h.Gid != 0) && h.Uid >= 0 && h.Gid >= 0 && h.Uid < uidCount && h.Gid < gidCount {
			if err = root.Lchown(name, h.Uid, h.Gid); err != nil {
				return err
			}
		}
		if h.Typeflag != tar.TypeSymlink {
			if err = root.Chtimes(name, h.ModTime, h.ModTime); err != nil {
				return err
			}
		}
	}
	if _, err = io.Copy(io.Discard, input); err != nil {
		return err
	}
	if fmt.Sprintf("sha256:%x", plain.Sum(nil)) != diff || fmt.Sprintf("sha256:%x", compressed.Sum(nil)) != d.Digest {
		return errors.New("layer checksum mismatch")
	}
	return nil
}

func (b *builder) layer(write func(*tar.Writer) error) (descriptor, error) {
	tmp, err := os.CreateTemp(b.temp, "layer-")
	if err != nil {
		return descriptor{}, err
	}
	defer os.Remove(tmp.Name())
	h := sha256.New()
	tw := tar.NewWriter(io.MultiWriter(tmp, h))
	err = write(tw)
	if err == nil {
		err = tw.Close()
	}
	info, se := tmp.Stat()
	ce := tmp.Close()
	if err = errors.Join(err, se, ce); err != nil {
		return descriptor{}, err
	}
	if info.Size() == 1024 {
		return descriptor{}, nil
	}
	d := descriptor{MediaType: layerType, Digest: fmt.Sprintf("sha256:%x", h.Sum(nil)), Size: info.Size()}
	return d, os.Rename(tmp.Name(), blob(b.cache, d.Digest))
}

func (b *builder) appendLayer(s *stage, d descriptor, apply bool) error {
	if d.Digest == "" {
		return nil
	}
	if apply && s.root != "" {
		root, err := os.OpenRoot(s.root)
		if err != nil {
			return err
		}
		defer root.Close()
		if err = b.unpack(root, d, d.Digest); err != nil {
			return err
		}
	}
	s.layers = append(s.layers, d)
	s.RootFS.IDs = append(s.RootFS.IDs, d.Digest)
	if len(s.History) > 0 {
		s.History = append(s.History, map[string]string{"created_by": "bpack"})
	}
	return nil
}

type attrs struct {
	uid, gid int
	mode     *int64
}

func writeEntry(tw *tar.Writer, root *os.Root, src, dest string, info fs.FileInfo, a attrs) error {
	if strings.HasPrefix(path.Base(dest), ".wh.") {
		return fmt.Errorf("reserved whiteout name: %s", dest)
	}
	var link string
	if info.Mode()&os.ModeSymlink != 0 {
		var err error
		link, err = root.Readlink(src)
		if err != nil {
			return err
		}
	} else if !info.IsDir() && !info.Mode().IsRegular() {
		return fmt.Errorf("unsupported file %s", src)
	}
	h, err := tar.FileInfoHeader(info, link)
	if err != nil {
		return err
	}
	h.Name = dest
	h.Uid, h.Gid = a.uid, a.gid
	h.Uname, h.Gname = "", ""
	h.ModTime = time.Unix(0, 0)
	h.AccessTime, h.ChangeTime = time.Time{}, time.Time{}
	h.Format = tar.FormatPAX
	if a.mode != nil {
		h.Mode = *a.mode
	}
	if h.Typeflag == tar.TypeDir {
		h.Name += "/"
	}
	if err = tw.WriteHeader(h); err != nil {
		return err
	}
	if h.Typeflag == tar.TypeReg {
		f, err := root.Open(src)
		if err != nil {
			return err
		}
		defer f.Close()
		_, err = io.Copy(tw, f)
		return err
	}
	return nil
}

// Capture changes to an isolated stage. ctime catches in-place rewrites even
// when a tool deliberately restores the original mtime.
type stamp struct {
	ino   uint64
	ctime syscall.Timespec
	mode  fs.FileMode
}

func snapshot(dir string) (map[string]stamp, error) {
	out := map[string]stamp{}
	err := filepath.WalkDir(dir, func(name string, item fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if name == dir {
			return nil
		}
		st, err := item.Info()
		if err != nil {
			return err
		}
		v := st.Sys().(*syscall.Stat_t)
		out[strings.TrimPrefix(name, dir+"/")] = stamp{v.Ino, v.Ctim, st.Mode()}
		return nil
	})
	return out, err
}
func (b *builder) changes(s *stage, old map[string]stamp) (descriptor, error) {
	now, err := snapshot(s.root)
	if err != nil {
		return descriptor{}, err
	}
	root, err := os.OpenRoot(s.root)
	if err != nil {
		return descriptor{}, err
	}
	defer root.Close()
	var changed, removed []string
	for name, v := range old {
		n, present := now[name]
		if present && v.mode.Type() == n.mode.Type() {
			continue
		}
		parent := path.Dir(name)
		if p, ok := now[parent]; parent == "." || (ok && p.mode.IsDir()) {
			removed = append(removed, name)
		}
	}
	for name, v := range now {
		if prev, ok := old[name]; !ok || (prev != v && !(v.mode.IsDir() && prev.mode == v.mode)) {
			changed = append(changed, name)
		}
	}
	sort.Strings(removed)
	sort.Strings(changed)
	return b.layer(func(tw *tar.Writer) error {
		for _, n := range removed {
			if err := tw.WriteHeader(&tar.Header{Name: path.Join(path.Dir(n), ".wh."+path.Base(n)), Mode: 0600}); err != nil {
				return err
			}
		}
		for _, n := range changed {
			st, err := root.Lstat(n)
			if err != nil {
				return err
			}
			owner := attrs{}
			stat := st.Sys().(*syscall.Stat_t)
			if uidCount > 1 {
				owner.uid = int(stat.Uid)
			}
			if gidCount > 1 {
				owner.gid = int(stat.Gid)
			}
			if err = writeEntry(tw, root, n, n, st, owner); err != nil {
				return err
			}
		}
		return nil
	})
}

// COPY and WORKDIR usually need one fact about the base filesystem. Cache
// that fact by the ordered diff IDs so an edit need not unpack the base.
func (b *builder) pathType(s *stage, name string) (string, error) {
	if len(s.layers) == 0 {
		return "absent", nil
	}
	key := hash([]byte(strings.Join(s.RootFS.IDs, "\n") + "\n" + name))
	file := filepath.Join(b.cache, "paths", key[7:])
	if !b.NoCache && s.root == "" {
		if data, err := os.ReadFile(file); err == nil {
			switch string(data) {
			case "dir", "file", "absent":
				return string(data), nil
			}
		}
	}
	if err := b.materialize(s); err != nil {
		return "", err
	}
	root, err := os.OpenRoot(s.root)
	if err != nil {
		return "", err
	}
	defer root.Close()
	info, err := root.Stat(strings.TrimPrefix(name, "/"))
	kind := "absent"
	if err == nil {
		kind = "file"
		if info.IsDir() {
			kind = "dir"
		}
	} else if !errors.Is(err, fs.ErrNotExist) {
		return "", err
	}
	return kind, put(file, []byte(kind))
}
