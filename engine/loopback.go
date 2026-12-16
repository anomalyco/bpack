package main

/*
#include <net/if.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <unistd.h>
#include <errno.h>

// A new Linux network namespace starts with its loopback interface down.
static int enable_loopback(void) {
    int fd = socket(AF_INET, SOCK_DGRAM | SOCK_CLOEXEC, 0);
    if (fd < 0) return errno;
    struct ifreq req = {.ifr_name = "lo"};
    int result = ioctl(fd, SIOCGIFFLAGS, &req);
    if (result == 0) {
        req.ifr_flags |= IFF_UP;
        result = ioctl(fd, SIOCSIFFLAGS, &req);
    }
    int code = result == 0 ? 0 : errno;
    close(fd);
    return code;
}
*/
import "C"

import "syscall"

func loopback() error {
	if code := C.enable_loopback(); code != 0 {
		return syscall.Errno(code)
	}
	return nil
}
