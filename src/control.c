#include "app.h"
#include "controller.h"
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <sys/sysctl.h>

const char *runtime_path(void) {
    return access("/opt/homebrew/bin/container", X_OK) == 0 ? "/opt/homebrew/bin/container"
                                                            : "/usr/local/bin/container";
}

// Run the embedded management script isolated from PYTHONPATH and the caller's checkout.
void control(int argc, char **args) {
    char path[PATH_MAX], full[PATH_MAX];
    uint32_t n = sizeof path;
    if (_NSGetExecutablePath(path, &n) || !realpath(path, full))
        fail("Cannot resolve executable");
    char **v = calloc(argc + 7, sizeof *v);
    if (!v)
        fail("Out of memory");
    v[0] = access("/opt/homebrew/bin/python3", X_OK) ? "/usr/bin/python3"
                                                     : "/opt/homebrew/bin/python3";
    v[1] = "-I";
    v[2] = "-c";
    v[3] = (char *)controller;
    v[4] = full;
    v[5] = (char *)TOOL;
    memcpy(v + 6, args, argc * sizeof *args);
    execv(v[0], v);
    fail("Install Python 3 for workspace management");
}

// Serialize admission through startup so simultaneous requests cannot both spend the same reserve.
void admit(int cpus, int mib) {
    char lock[PATH_MAX];
    const char *home = getenv("HOME");
    if (!home ||
        snprintf(lock, sizeof lock, "%s/.grafton-admission.lock", home) >= (int)sizeof lock)
        fail("Missing HOME");
    const char *shared = getenv("GRAFTON_ADMISSION_FD");
    int fd;
    if (shared) {
        // A batch reuses the manager's lock through VM startup, never just a skip flag.
        fd = number(shared, 3, INT_MAX);
        struct stat a, b;
        if (fstat(fd, &a) || lstat(lock, &b) || !S_ISREG(a.st_mode) || a.st_uid != getuid() ||
            a.st_dev != b.st_dev || a.st_ino != b.st_ino || fcntl(fd, F_SETFD, FD_CLOEXEC))
            fail("Invalid admission lock");
    } else
        fd = open(lock, O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (fd < 0)
        fail("Cannot lock admission");
    if (flock(fd, LOCK_EX | LOCK_NB)) {
        if (errno != EWOULDBLOCK)
            fail("Cannot lock admission");
        fprintf(stderr, "Waiting for another VM startup or fork batch to finish.\n");
        if (flock(fd, LOCK_EX))
            fail("Cannot lock admission");
    }
    int pressure = 0;
    size_t status_size = sizeof pressure;
    if (!sysctlbyname("kern.memorystatus_vm_pressure_level", &pressure, &status_size, NULL, 0)
        && pressure > 1) {
        if (pressure >= 4)
            fail("Host memory pressure is critical. Stop unused VMs or models first.");
        fprintf(stderr, "Host memory pressure is elevated. Consider stopping unused VMs.\n");
    }
    uint64_t mem = 0;
    int cores = 0;
    size_t n = sizeof mem;
    if (sysctlbyname("hw.memsize", &mem, &n, NULL, 0))
        fail("Cannot determine memory");
    n = sizeof cores;
    if (sysctlbyname("hw.logicalcpu", &cores, &n, NULL, 0))
        fail("Cannot determine CPU capacity");
    int maxcpu = getenv("GRAFTON_CPUS") ? number(getenv("GRAFTON_CPUS"), 1, 1024) : cores;
    int maxmem =
        getenv("GRAFTON_MIB") ? number(getenv("GRAFTON_MIB"), 256, 1048576) : mem / 2097152;
    J *rows = capture(ARGS("list", "--format", "json"));
    int64_t total = cpus, bytes = (int64_t)mib * 1048576;
    for (size_t i = 0; i < json_object_array_length(rows); i++) {
        J *r = get(get(json_object_array_get_idx(rows, i), "configuration"), "resources");
        total += json_object_get_int(get(r, "cpus"));
        bytes += json_object_get_int64(get(r, "memoryInBytes"));
    }
    json_object_put(rows);
    if (snprintf(lock, sizeof lock, "%s/.grafton/.xcode.lock", home) >= (int)sizeof lock)
        fail("Invalid Mac reservation lock");
    int mac = open(lock, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);
    if (mac >= 0) {
        if (flock(mac, LOCK_SH | LOCK_NB)) {
            if (errno != EWOULDBLOCK)
                fail("Cannot check Mac reservation");
            total += 4;
            bytes += 12LL << 30;
        }
        close(mac);
    } else if (errno != ENOENT)
        fail("Cannot inspect Mac reservation");
    if (total > maxcpu || bytes > (int64_t)maxmem * 1048576)
        fail("Workspace capacity exceeded (%d CPUs, %d MiB). Stop idle VMs first.", maxcpu, maxmem);
}
