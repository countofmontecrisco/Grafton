#pragma once
#include <arpa/inet.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <unistd.h>

enum { READY = 1, FILE_GET = 2, CHAT = 3, MAX_REQUEST = 65536, MAX_REPLY = 4194304 };
static inline bool read_all(int fd, void *data, size_t left) {
    char *p = data;
    while (left) {
        ssize_t n = read(fd, p, left);
        if (n < 0 && errno == EINTR)
            continue;
        if (n <= 0)
            return false;
        left -= n;
        p += n;
    }
    return true;
}
static inline bool write_all(int fd, const void *data, size_t left) {
    const char *p = data;
    while (left) {
        ssize_t n = write(fd, p, left);
        if (n < 0 && errno == EINTR)
            continue;
        if (n <= 0)
            return false;
        left -= n;
        p += n;
    }
    return true;
}
static inline bool frame(int fd, uint32_t code, const void *data, size_t len) {
    uint32_t fields[] = {htonl(code), htonl((uint32_t)len)};
    return write_all(fd, fields, sizeof fields) && write_all(fd, data, len);
}
static inline bool header(int fd, uint32_t *code, uint32_t *len) {
    uint32_t fields[2];
    if (!read_all(fd, fields, sizeof fields))
        return false;
    *code = ntohl(fields[0]);
    *len = ntohl(fields[1]);
    return true;
}
