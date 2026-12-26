#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>
#include <string.h>

// Decode the guest's fixed protocol without accepting arbitrary prefixes,
// signs, control characters or integer overflow.
static inline bool session_header(FILE *input, unsigned fields[3]) {
    const unsigned limits[] = {255, 16384, 1};
    for (size_t i = 0; i < 3; i++) {
        unsigned value = 0;
        int c = fgetc(input);
        if (c < '0' || c > '9')
            return false;
        do {
            value = value * 10 + (unsigned)(c - '0');
            if (value > limits[i])
                return false;
            c = fgetc(input);
            if (!value && c >= '0' && c <= '9')
                return false;
        } while (c >= '0' && c <= '9');
        if (c != (i == 2 ? '\n' : ' '))
            return false;
        fields[i] = value;
    }
    return true;
}
