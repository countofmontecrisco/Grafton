// Run only inside the prepared macOS guest, as its unprivileged login user.
#include "channel.h"
#include "job.h"
#include <signal.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/vsock.h>
#include <sys/wait.h>

int main(void) {
    if (!getuid())
        return 1;
    umask(077);
    int fd = -1;
    struct sockaddr_vm dest = {.svm_len = sizeof(dest),
                               .svm_family = AF_VSOCK,
                               .svm_port = PORT,
                               .svm_cid = VMADDR_CID_HOST};
    // A login agent can start before the host listener is ready. Retry only
    // before the handshake, never after accepting a job.
    alarm(30);
    for (unsigned delay = 50000; ; delay = delay < 400000 ? delay * 2 : 800000) {
        fd = socket(AF_VSOCK, SOCK_STREAM, 0);
        if (fd >= 0 && !connect(fd, (struct sockaddr *)&dest, sizeof(dest)))
            break;
        int error = errno;
        if (fd >= 0)
            close(fd);
        if (error != ECONNREFUSED && error != EINTR && error != EAGAIN &&
            error != ENETUNREACH && error != ENODEV && error != ETIMEDOUT)
            return 1;
        usleep(delay);
    }
    alarm(0);
    if (fd < 0)
        return 1;
    if (get32(fd) != 0x47464a31)
        return 1;
    char args[4][ARG_SIZE] = {{0}};
    for (int i = 0; i < 4; i++) {
        uint32_t len = get32(fd);
        if (len >= ARG_SIZE)
            return 1;
        transfer(fd, args[i], len, 0);
    }
    if (strcmp(args[0], "build") && strcmp(args[0], "test") && strcmp(args[0], "build-for-testing"))
        return 1;
    uint32_t size = get32(fd);
    if (!size || size > ARCHIVE_MAX)
        return 1;
    char path[] = "/tmp/grafton.XXXXXX";
    int archive = mkstemp(path), fds[2];
    if (archive < 0 || unlink(path) || pipe(fds))
        return 1;
    pump(fd, archive, size);
    if (lseek(archive, 0, SEEK_SET) < 0)
        return 1;
    pid_t pid = fork();
    if (pid < 0)
        return 1;
    if (!pid) {
        if (dup2(archive, 0) < 0 || dup2(fds[1], 1) < 0 || dup2(fds[1], 2) < 0)
            _exit(126);
        close(fd);
        close(archive);
        close(fds[0]);
        close(fds[1]);
        execl("/bin/bash", "bash", "-c", (char *)job, "job", args[0], args[1], args[2], args[3],
              (char *)NULL);
        _exit(127);
    }
    close(fds[1]);
    close(archive);
    char buf[BLOCK];
    ssize_t n;
    while ((n = read(fds[0], buf, sizeof buf)) > 0) {
        put32(fd, (uint32_t)n);
        transfer(fd, buf, n, 1);
    }
    int status;
    if (n < 0 || waitpid(pid, &status, 0) != pid)
        return 1;
    put32(fd, 0);
    put32(fd, WIFEXITED(status) ? WEXITSTATUS(status) : 1);
    return 0;
}
