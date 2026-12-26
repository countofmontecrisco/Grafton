#include "requests.h"
#include "session.h"
#include <assert.h>
#include <stdlib.h>

static void session(char *data, size_t size) {
    FILE *in = fmemopen(data, size, "r");
    assert(in);
    unsigned fields[3];
    bool accepted = session_header(in, fields);
    if (accepted) {
        char canonical[32];
        int n = snprintf(canonical, sizeof canonical, "%u %u %u\n", fields[0], fields[1], fields[2]);
        assert(fields[0] <= 255 && fields[1] <= 16384 && fields[2] <= 1);
        assert(n == ftell(in) && (size_t)n <= size && !memcmp(data, canonical, n));
    }
    fclose(in);
}

int main(void) {
    char sample[] = "255 16384 1\n";
    FILE *in = fmemopen(sample, strlen(sample), "r");
    unsigned fields[3];
    assert(in && session_header(in, fields) && fields[0] == 255 &&
           fields[1] == 16384 && fields[2] == 1);
    fclose(in);
    for (size_t i = 0; i < strlen(sample); i++)
        for (int byte = 0; byte < 256; byte++) {
            char mutation[sizeof sample];
            memcpy(mutation, sample, sizeof sample);
            mutation[i] = byte;
            session(mutation, sizeof mutation - 1);
        }
    srand(17);
    for (int i = 0; i < 4096; i++) {
        char data[32];
        for (size_t j = 0; j < sizeof data; j++)
            data[j] = rand() & 255;
        session(data, 1 + i % sizeof data);
        int ends[2];
        assert(!pipe(ends));
        uint32_t kind = i % 5, len = i % 2 ? (uint32_t)rand() : MAX_REQUEST + i % 3 - 1;
        uint32_t raw[] = {htonl(kind), htonl(len)}, op, count;
        size_t bytes = i % 11 > 7 ? 8 : i % 11;
        assert(write_all(ends[1], raw, bytes));
        close(ends[1]);
        bool ok = request_header(ends[0], &op, &count);
        assert(ok == (bytes == 8 && (kind == FILE_GET || kind == CHAT) && len <= MAX_REQUEST));
        if (ok)
            assert(op == kind && count == len);
        close(ends[0]);
    }
    return 0;
}
