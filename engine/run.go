package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
)

// A regular user may map just its own IDs. When the caller is already root in
// a namespace with a delegated range, carry the available IDs into each RUN.
func mappedIDs(kind string, id int) int {
	if id != 0 {
		return 1
	}
	data, err := os.ReadFile("/proc/self/" + kind + "_map")
	if err != nil {
		return 1
	}
	next := 0
	for _, line := range strings.Split(string(data), "\n") {
		var first, parent, count int
		if _, err := fmt.Sscan(line, &first, &parent, &count); err != nil || first != next {
			break
		}
		next += count
		if next >= 65536 {
			return 65536
		}
	}
	return max(next, 1)
}

var uidCount = mappedIDs("uid", os.Getuid())
var gidCount = mappedIDs("gid", os.Getgid())

func mappings(id, count int) []syscall.SysProcIDMap {
	out := []syscall.SysProcIDMap{{ContainerID: 0, HostID: id, Size: 1}}
	if count > 1 {
		out = append(out, syscall.SysProcIDMap{ContainerID: 1, HostID: 1, Size: count - 1})
	}
	return out
}

type invocation struct {
	Root, Cwd    string
	Env, Command []string
	Offline      bool
}

// The child re-enters this static executable as PID 1. It receives only the
// stage request on stdin, not the client's filesystem handles or environment.
func runProcess(in invocation) error {
	if len(in.Command) == 0 || in.Command[0] == "" {
		return errors.New("empty RUN command")
	}
	data, err := json.Marshal(in)
	if err != nil {
		return err
	}
	flags := uintptr(syscall.CLONE_NEWUSER | syscall.CLONE_NEWNS | syscall.CLONE_NEWPID | syscall.CLONE_NEWUTS | syscall.CLONE_NEWIPC)
	if in.Offline {
		flags |= syscall.CLONE_NEWNET
	}
	c := exec.Command("/proc/self/exe", "__stage")
	c.Env = []string{}
	c.Stdin = bytes.NewReader(data)
	c.Stdout, c.Stderr = os.Stderr, os.Stderr
	c.SysProcAttr = &syscall.SysProcAttr{
		Cloneflags: flags, Pdeathsig: syscall.SIGKILL,
		UidMappings: mappings(os.Getuid(), uidCount),
		GidMappings: mappings(os.Getgid(), gidCount),
	}
	if err := c.Run(); err != nil {
		if errors.Is(err, syscall.EPERM) {
			return fmt.Errorf("RUN requires unprivileged Linux user, mount and PID namespaces: %w", err)
		}
		return err
	}
	return nil
}

// Only start the requested process after switching to the isolated stage.
// This runner targets trusted builds on Linux, not hostile tenant isolation.
func enterStage() error {
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	if os.Getpid() != 1 || os.Getuid() != 0 {
		return errors.New("not a build namespace")
	}
	var in invocation
	if err := json.NewDecoder(os.Stdin).Decode(&in); err != nil {
		return err
	}
	if !filepath.IsAbs(in.Root) || len(in.Command) == 0 {
		return errors.New("invalid build request")
	}
	if err := syscall.Mount("", "/", "", syscall.MS_REC|syscall.MS_PRIVATE, ""); err != nil {
		return err
	}
	if in.Offline {
		if err := loopback(); err != nil {
			return fmt.Errorf("bring up loopback: %w", err)
		}
	}
	if err := syscall.Sethostname([]byte("bpack")); err != nil {
		return err
	}
	if err := syscall.Mount(in.Root, in.Root, "", syscall.MS_BIND, ""); err != nil {
		return fmt.Errorf("mount stage: %w", err)
	}
	if err := os.Chdir(in.Root); err != nil {
		return err
	}
	for _, dir := range []string{"proc", "dev", "etc"} {
		st, err := os.Lstat(dir)
		if err != nil {
			return err
		}
		if !st.IsDir() {
			return fmt.Errorf("expected directory /%s", dir)
		}
	}
	if err := syscall.Mount("proc", "proc", "proc", syscall.MS_NOSUID|syscall.MS_NODEV|syscall.MS_NOEXEC, ""); err != nil {
		return fmt.Errorf("mount stage proc: %w", err)
	}
	if err := syscall.Mount("tmpfs", "dev", "tmpfs", syscall.MS_NOSUID, "mode=755,size=16m"); err != nil {
		return err
	}
	for _, dev := range []string{"null", "zero", "random", "urandom", "full"} {
		dest := "dev/" + dev
		if err := os.WriteFile(dest, nil, 0600); err != nil {
			return err
		}
		if err := syscall.Mount("/"+dest, dest, "", syscall.MS_BIND, ""); err != nil {
			return err
		}
	}
	if err := os.Symlink("/proc/self/fd", "dev/fd"); err != nil {
		return err
	}
	for n, key := range []string{"stdin", "stdout", "stderr"} {
		if err := os.Symlink(fmt.Sprintf("/proc/self/fd/%d", n), "dev/"+key); err != nil {
			return err
		}
	}
	// Remove the old host tree from the new mount namespace.
	if err := syscall.PivotRoot(".", "."); err != nil {
		return fmt.Errorf("switch to stage root: %w", err)
	}
	if err := syscall.Unmount(".", syscall.MNT_DETACH); err != nil {
		return err
	}
	if err := os.Chdir("/"); err != nil {
		return err
	}
	if err := os.Chdir(in.Cwd); err != nil {
		return err
	}
	null, err := syscall.Open("/dev/null", syscall.O_RDONLY, 0)
	if err != nil {
		return err
	}
	if err = syscall.Dup2(null, 0); err != nil {
		return err
	}
	syscall.Close(null)
	if _, _, e := syscall.Syscall6(syscall.SYS_PRCTL, 38, 1, 0, 0, 0, 0); e != 0 {
		return e
	}
	program := in.Command[0]
	if !strings.Contains(program, "/") {
		var paths string
		for _, kv := range in.Env {
			if strings.HasPrefix(kv, "PATH=") {
				paths = kv[5:]
			}
		}
		for _, p := range filepath.SplitList(paths) {
			name := filepath.Join(p, program)
			if err = syscall.Exec(name, in.Command, in.Env); !errors.Is(err, syscall.ENOENT) && !errors.Is(err, syscall.EACCES) {
				return err
			}
		}
		return fmt.Errorf("command %s not found in stage PATH", program)
	}
	return syscall.Exec(program, in.Command, in.Env)
}

func prepareRun(dir string, offline bool) (func(), error) {
	root, err := os.OpenRoot(dir)
	if err != nil {
		return nil, err
	}
	var created []string
	clean := func() {
		for i := len(created) - 1; i >= 0; i-- {
			root.Remove(created[i])
		}
		root.Close()
	}
	for _, name := range []string{"proc", "dev", "etc"} {
		if _, err = root.Lstat(name); os.IsNotExist(err) {
			if err = root.Mkdir(name, 0755); err != nil {
				clean()
				return nil, err
			}
			created = append(created, name)
		}
	}
	if _, err = root.Lstat("etc/hosts"); os.IsNotExist(err) {
		if err = root.WriteFile("etc/hosts", []byte("127.0.0.1 localhost bpack\n::1 localhost\n"), 0644); err != nil {
			clean()
			return nil, err
		}
		created = append(created, "etc/hosts")
	}
	if !offline {
		if _, err = root.Lstat("etc/resolv.conf"); os.IsNotExist(err) {
			data, err := os.ReadFile("/etc/resolv.conf")
			if err == nil {
				if err = root.WriteFile("etc/resolv.conf", data, 0644); err != nil {
					clean()
					return nil, err
				}
				created = append(created, "etc/resolv.conf")
			}
		}
	}
	return clean, nil
}

func (b *builder) run(s *stage, body string) error {
	if s.Arch != runtime.GOARCH {
		return fmt.Errorf("RUN needs a native %s host", s.Arch)
	}
	if u := s.text("User"); u != "" && u != "root" && u != "0" && u != "0:0" && u != "root:root" {
		return fmt.Errorf("RUN as USER %q is not supported by single-ID rootless builds", u)
	}
	offline := b.Offline
	for strings.HasPrefix(body, "--") {
		flag, rest, _ := strings.Cut(body, " ")
		if flag != "--network=none" {
			return fmt.Errorf("unsupported RUN flag %s", flag)
		}
		offline = true
		body = strings.TrimSpace(rest)
	}
	argv, err := s.command(body)
	if err != nil {
		return err
	}
	in := invocation{Cwd: s.cwd(), Command: argv, Env: s.environment(), Offline: offline}
	key, err := json.Marshal([]any{"run-v3", uidCount, gidCount, s.Arch, s.RootFS.IDs, in})
	if err != nil {
		return err
	}
	receipt := filepath.Join(b.cache, "runs", hash(key)[7:])
	if !b.NoCache {
		data, err := os.ReadFile(receipt)
		var hit struct {
			Key   string
			Layer descriptor
		}
		if err == nil && json.Unmarshal(data, &hit) == nil && hit.Key == hash(key) && (hit.Layer.Digest == "" || (valid(hit.Layer.Digest) && verified(blob(b.cache, hit.Layer.Digest), hit.Layer))) {
			fmt.Fprintln(os.Stderr, "  cached")
			return b.appendLayer(s, hit.Layer, true)
		}
	}
	if err = b.materialize(s); err != nil {
		return err
	}
	in.Root = s.root
	old, err := snapshot(s.root)
	if err != nil {
		return err
	}
	clean, err := prepareRun(s.root, offline)
	if err != nil {
		return err
	}
	err = runProcess(in)
	clean()
	if err != nil {
		return err
	}
	layer, err := b.changes(s, old)
	if err != nil {
		return err
	}
	if err = b.appendLayer(s, layer, false); err != nil {
		return err
	}
	data, err := json.Marshal(struct {
		Key   string
		Layer descriptor
	}{hash(key), layer})
	if err != nil {
		return err
	}
	return put(receipt, data)
}
