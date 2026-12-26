#pragma once

#include <fcntl.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/attr.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <unistd.h>
#include <uuid/uuid.h>

// Persistent volume identity. Device numbers can change at remount.
static inline bool apfsVolume(const char *path, uuid_string_t volume) {
    struct statfs fs;
    struct attrlist attrs = {.bitmapcount = ATTR_BIT_MAP_COUNT,
                             .volattr = ATTR_VOL_INFO | ATTR_VOL_UUID};
    struct __attribute__((packed)) {
        uint32_t length;
        uuid_t value;
    } result;
    if (statfs(path, &fs) || strcmp(fs.f_fstypename, "apfs") ||
        getattrlist(path, &attrs, &result, sizeof result, FSOPT_NOFOLLOW) ||
        result.length != sizeof result || uuid_is_null(result.value))
        return false;
    uuid_unparse_lower(result.value, volume);
    return true;
}

static inline bool syncTemplate(int dir) {
    const char *names[] = {"disk", "nvram", "hardware", "identity"};
    for (size_t i = 0; i < sizeof names / sizeof *names; ++i) {
        int fd = openat(dir, names[i], O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
        if (fd < 0) {
            fprintf(stderr, "Cannot open template file %s\n", names[i]);
            return false;
        }
        struct stat st;
        bool ok = !fstat(fd, &st) && S_ISREG(st.st_mode) && st.st_size > 0 &&
                  st.st_uid == getuid() && st.st_nlink == 1 && !(st.st_mode & 077) && !fsync(fd);
        // Flush the preceding file and directory updates before making them visible.
        if (ok && i + 1 == sizeof names / sizeof *names)
            ok = !fsync(dir) && !fcntl(fd, F_FULLFSYNC);
        close(fd);
        if (!ok) {
            fprintf(stderr, "Cannot validate or sync template file %s\n", names[i]);
            return false;
        }
    }
    return true;
}
