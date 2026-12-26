#pragma once
#include "wire.h"

static inline bool request_header(int fd, uint32_t *kind, uint32_t *len) {
    return header(fd, kind, len) && (*kind == FILE_GET || *kind == CHAT) && *len <= MAX_REQUEST;
}
