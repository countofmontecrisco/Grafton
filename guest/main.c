// Unprivileged protocol adapter. Authorization is exclusively on the host.
#include "wire.h"
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>

static char request[MAX_REQUEST + 1], reply[MAX_REPLY];

static void respond(int fd, unsigned status, const char *type, const char *data, size_t len) {
    char h[256];
    int n = snprintf(
        h, sizeof h,
        "HTTP/1.1 %u %s\r\nConnection: close\r\nContent-Type: %s\r\nContent-Length: %zu\r\n\r\n",
        status, status == 200 ? "OK" : "Error", type, len);
    if (n > 0 && (size_t)n < sizeof h && write_all(fd, h, n))
        write_all(fd, data, len);
}

static void handle(int fd) {
    char h[8193], *end = NULL;
    size_t used = 0;
    while (!end && used < sizeof h - 1) {
        ssize_t n = read(fd, h + used, sizeof h - 1 - used);
        if (n <= 0)
            return;
        used += n;
        h[used] = 0;
        end = strstr(h, "\r\n\r\n");
    }
    if (!end)
        goto invalid;
    size_t offset = (size_t)(end - h) + 4;
    *end = 0;
    char *save = NULL, *first = strtok_r(h, "\r\n", &save);
    if (!first)
        goto invalid;
    char *version = strrchr(first, ' ');
    if (!version || (strcmp(version, " HTTP/1.1") && strcmp(version, " HTTP/1.0")))
        goto invalid;
    *version = 0;
    if (!strncmp(first, "GET /files/", 11)) {
        if (!frame(1, FILE_GET, first + 11, strlen(first + 11)))
            exit(1);
    } else if (!strcmp(first, "POST /v1/chat/completions")) {
        size_t len = 0;
        for (char *s = strtok_r(NULL, "\r\n", &save); s; s = strtok_r(NULL, "\r\n", &save)) {
            if (!strncasecmp(s, "Transfer-Encoding:", 18))
                goto invalid;
            if (strncasecmp(s, "Content-Length:", 15))
                continue;
            char *tail;
            unsigned long v = strtoul(s + 15, &tail, 10);
            if (len || *tail || v == 0 || v > MAX_REQUEST)
                goto invalid;
            len = v;
        }
        size_t have = used - offset;
        if (!len || have > len)
            goto invalid;
        memcpy(request, h + offset, have);
        if (!read_all(fd, request + have, len - have))
            return;
        if (!frame(1, CHAT, request, len))
            exit(1);
    } else
        goto invalid;
    uint32_t status, len;
    if (!header(0, &status, &len) || len > MAX_REPLY || !read_all(0, reply, len))
        exit(1);
    respond(fd, status,
            status != 200     ? "text/plain"
            : first[0] == 'G' ? "application/octet-stream"
                              : "application/json",
            reply, len);
    return;
invalid:
    respond(fd, 400, "text/plain", "Bad request", 11);
}

int main(void) {
    close(3); // inherited bootstrap descriptor, already unlinked
    signal(SIGPIPE, SIG_IGN);
    int s = socket(AF_INET, SOCK_STREAM, 0), one = 1;
    struct sockaddr_in a = {
        .sin_family = AF_INET, .sin_addr.s_addr = htonl(INADDR_LOOPBACK), .sin_port = htons(8765)};
    if (s < 0 || setsockopt(s, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one) ||
        bind(s, (void *)&a, sizeof a) || listen(s, 16) || !frame(1, READY, NULL, 0))
        return 1;
    struct pollfd fds[] = {{0, POLLIN, 0}, {s, POLLIN, 0}};
    struct timeval timeout = {.tv_sec = 10};
    while (poll(fds, 2, -1) > 0 && !fds[0].revents) {
        int fd = accept(s, NULL, NULL);
        if (fd < 0)
            return 1;
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof timeout);
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof timeout);
        handle(fd);
        close(fd);
    }
}
