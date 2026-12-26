#pragma once
#include <arpa/inet.h>
#include <errno.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

enum { PORT = 46123, ARG_SIZE = 256, BLOCK = 65536, LOG_MAX = 8 * 1024 * 1024 };
#define ARCHIVE_MAX (2ULL << 30)
static void transfer(int fd, void *p, size_t len, int sendData) {
    while (len) {
        ssize_t n = sendData ? write(fd, p, len) : read(fd, p, len);
        if (n < 0 && errno == EINTR)
            continue;
        if (n <= 0)
            _exit(125);
        p = (char *)p + n;
        len -= n;
    }
}
static void put32(int fd, uint32_t n) {
    n = htonl(n);
    transfer(fd, &n, 4, 1);
}
static uint32_t get32(int fd) {
    uint32_t n;
    transfer(fd, &n, 4, 0);
    return ntohl(n);
}
static void pump(int from, int to, uint32_t length) {
    char buf[BLOCK];
    while (length) {
        size_t n = length > BLOCK ? BLOCK : length;
        transfer(from, buf, n, 0);
        transfer(to, buf, n, 1);
        length -= n;
    }
}

static inline int host_exchange(int fd, int archive, uint32_t size, char **jobArgs, int output) {
    put32(fd, 0x47464a31);
    for (int i = 0; i < 4; i++) {
        size_t n = strlen(jobArgs[i]);
        if (n >= ARG_SIZE)
            _exit(125);
        put32(fd, (uint32_t)n);
        transfer(fd, jobArgs[i], n, 1);
    }
    put32(fd, size);
    pump(archive, fd, size);
    uint32_t left = LOG_MAX, n;
    while ((n = get32(fd))) {
        if (n > BLOCK || n > left)
            _exit(125);
        pump(fd, output, n);
        left -= n;
    }
    int status = get32(fd) == 0 ? 0 : 1;
    return status;
}
