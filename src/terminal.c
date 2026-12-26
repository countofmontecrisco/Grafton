// Keep binary pipes intact. Filter both terminal streams, including child diagnostics.
#include "app.h"
#include <errno.h>
#include <locale.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <sys/wait.h>
#include <wchar.h>
#include <wctype.h>

static volatile sig_atomic_t child;
static void forward(int sig) {
    if (child > 0)
        kill(child, sig);
}

static void render(FILE *out, mbstate_t *state, char *data, size_t size) {
    while (size) {
        // Most logs and source diffs consist of printable ASCII runs.
        if (mbsinit(state)) {
            size_t run = 0;
            while (run < size && data[run] >= ' ' && data[run] <= '~')
                run++;
            if (run) {
                fwrite(data, 1, run, out);
                data += run;
                size -= run;
                continue;
            }
        }
        wchar_t c;
        size_t n = mbrtowc(&c, data, size, state);
        if (n == (size_t)-2)
            break;
        if (n == (size_t)-1) {
            memset(state, 0, sizeof *state);
            fprintf(out, "\\x%02x", (unsigned char)*data);
            n = 1;
        } else {
            if (!n)
                n = 1;
            if (c == '\n' || c == '\t')
                fputc(c, out);
            else if (c < 32 || (c >= 127 && c <= 159) || !iswprint(c) ||
                     (c >= 0x200b && c <= 0x200f) || (c >= 0x2028 && c <= 0x202e) ||
                     (c >= 0x2060 && c <= 0x206f) || c == 0xfeff || c == 0x061c ||
                     (c >= 0xe0000 && c <= 0xe007f))
                fprintf(out, "\\u%04x", (unsigned)c);
            else {
                char encoded[MB_LEN_MAX];
                mbstate_t clean = {0};
                size_t len = wcrtomb(encoded, c, &clean);
                if (len <= sizeof encoded)
                    fwrite(encoded, 1, len, out);
            }
        }
        size -= n;
        data += n;
    }
    fflush(out);
}

void protect_terminal(void) {
    struct pollfd fds[2] = {{-1, POLLIN, 0}, {-1, POLLIN, 0}};
    int writers[2] = {-1, -1};
    int active = 0;
    for (int i = 0; i < 2; i++) {
        if (!isatty(i + 1))
            continue;
        int ends[2];
        if (pipe(ends))
            fail("Cannot protect terminal");
        fds[i].fd = ends[0];
        writers[i] = ends[1];
        active++;
    }
    if (!active)
        return;
    pid_t pid = fork();
    if (pid < 0)
        fail("Cannot isolate terminal");
    if (!pid) {
        for (int i = 0; i < 2; i++) {
            if (writers[i] < 0)
                continue;
            close(fds[i].fd);
            if (dup2(writers[i], i + 1) < 0)
                _exit(125);
            close(writers[i]);
        }
        return;
    }
    child = pid;
    signal(SIGINT, forward);
    signal(SIGTERM, forward);
    signal(SIGHUP, forward);
    setlocale(LC_CTYPE, "UTF-8");
    mbstate_t states[2] = {0};
    for (int i = 0; i < 2; i++)
        if (writers[i] >= 0)
            close(writers[i]);
    while (active) {
        if (poll(fds, 2, -1) < 0) {
            if (errno == EINTR)
                continue;
            fail("Terminal poll failed");
        }
        for (int i = 0; i < 2; i++) {
            if (!fds[i].revents)
                continue;
            char buf[8192];
            ssize_t n = read(fds[i].fd, buf, sizeof buf);
            FILE *out = i ? stderr : stdout;
            if (n > 0)
                render(out, states + i, buf, n);
            else if (!n || errno != EINTR) {
                if (!mbsinit(states + i))
                    fputs("\\uFFFD", out);
                close(fds[i].fd);
                fds[i].fd = -1;
                active--;
            }
        }
    }
    int status;
    while (waitpid(pid, &status, 0) < 0)
        if (errno != EINTR)
            fail("Terminal wait failed");
    child = 0;
    exit(WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status));
}
