#include "channel.h"
#include <assert.h>
#include <fcntl.h>
#include <signal.h>
#include <sys/socket.h>
#include <sys/wait.h>

static void check(int mode, int expected) {
    int pair[2], result[2];
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, pair) == 0 && pipe(result) == 0);
    pid_t child = fork();
    assert(child >= 0);
    if (child == 0) {
        close(pair[1]);
        close(result[0]);
        char *args[] = {"test", "App.xcodeproj", "App", "Tests/Case"};
        _exit(host_exchange(pair[0], open("/dev/zero", O_RDONLY), BLOCK + 1, args, result[1]));
    }
    close(pair[0]);
    close(result[1]);
    int fd = pair[1];
    assert(get32(fd) == 0x47464a31);
    for (int i = 0; i < 4; i++) {
        char buf[ARG_SIZE] = {0};
        uint32_t size = get32(fd);
        assert(size < ARG_SIZE);
        transfer(fd, buf, size, 0);
        if (i == 3)
            assert(!strcmp(buf, "Tests/Case"));
    }
    assert(get32(fd) == BLOCK + 1);
    int sink = open("/dev/null", O_WRONLY);
    pump(fd, sink, BLOCK + 1);
    close(sink);
    if (mode < 2) {
        put32(fd, 2);
        transfer(fd, "ok", 2, 1);
        put32(fd, 0);
        put32(fd, mode ? 65 : 0);
        char out[2];
        transfer(result[0], out, 2, 0);
        assert(!memcmp(out, "ok", 2));
    } else if (mode == 2)
        put32(fd, BLOCK + 1);
    else if (mode == 3)
        put32(fd, 12);
    else if (mode > 4) {
        uint32_t n = (uint32_t)mode * 2654435761u;
        put32(fd, n > BLOCK ? n : BLOCK + 1);
    }
    close(fd);
    close(result[0]);
    int status = 0;
    assert(waitpid(child, &status, 0) == child && WIFEXITED(status) &&
           WEXITSTATUS(status) == expected);
}
int main(void) {
    alarm(10);
    check(0, 0);
    check(1, 1);
    check(2, 125);
    check(3, 125);
    check(4, 125);
    for (int i = 5; i < 69; i++)
        check(i, 125);
    return 0;
}
