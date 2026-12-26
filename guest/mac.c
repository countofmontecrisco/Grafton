// Convenience client only. All authorization and argument construction live on the Mac.
#include <curl/curl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define eq(a, b) (strcmp((a), (b)) == 0)

static const char *operation(int n, char **v) {
    if (n == 2 && eq(v[0], "xcodebuild") &&
        (eq(v[1], "build") || eq(v[1], "build-for-testing") || eq(v[1], "test")))
        return v[1];
    if (n == 2 && eq(v[0], "xcodebuild") && eq(v[1], "-version"))
        return "xcode";
    if (n == 2 && eq(v[0], "sw_vers") && eq(v[1], "-productVersion"))
        return "os";
    if (n == 3 && eq(v[0], "--sdk") && eq(v[2], "--show-sdk-version")) {
        if (eq(v[1], "iphonesimulator"))
            return "ios-sdk";
        if (eq(v[1], "macosx"))
            return "mac-sdk";
    }
    if (n < 2 || !eq(v[0], "simctl"))
        return NULL;
    if (eq(v[1], "list") && (n == 2 || (n == 3 && eq(v[2], "devices")) ||
                             (n == 4 && eq(v[2], "devices") && eq(v[3], "-j"))))
        return "devices";
    if (n < 3 || !eq(v[2], "assigned"))
        return NULL;
    if (n == 3 && eq(v[1], "boot"))
        return "boot";
    if (n == 3 && eq(v[1], "shutdown"))
        return "shutdown";
    if (n == 5 && eq(v[1], "io") && eq(v[3], "screenshot"))
        return "screen";
    return NULL;
}

int main(int argc, char **argv) {
    char *slash = strrchr(argv[0], '/');
    if (slash)
        argv[0] = slash + 1;
    if (eq(argv[0], "xcrun")) {
        argc--;
        argv++;
    }
    const char *op = operation(argc, argv);
    if (!op) {
        fputs("Unsupported Mac operation. Use assigned for the device.\n", stderr);
        return 2;
    }
    char url[128];
    snprintf(url, sizeof url, "http://127.0.0.1:8766/mac/v1/%s", op);
    FILE *out = stdout;
    if (eq(op, "screen") && !eq(argv[4], "-")) {
        out = fopen(argv[4], "wbx");
        if (!out) {
            perror("guest screenshot");
            return 1;
        }
    }
    CURL *c = curl_easy_init();
    if (!c)
        return 1;
    struct curl_slist *headers = curl_slist_append(NULL, "X-Grafton-Mac: 1");
    if (!headers)
        return 1;
    curl_easy_setopt(c, CURLOPT_HTTPHEADER, headers);
    curl_easy_setopt(c, CURLOPT_URL, url);
    curl_easy_setopt(c, CURLOPT_PROXY, "");
    curl_easy_setopt(c, CURLOPT_POSTFIELDS, "");
    int job = eq(op, "build") || eq(op, "build-for-testing") || eq(op, "test");
    curl_easy_setopt(c, CURLOPT_TIMEOUT, job ? 6000L : 45L);
    curl_easy_setopt(c, CURLOPT_FAILONERROR, job ? 0L : 1L);
    curl_easy_setopt(c, CURLOPT_WRITEDATA, out);
    CURLcode result = curl_easy_perform(c);
    long status = 0;
    curl_easy_getinfo(c, CURLINFO_RESPONSE_CODE, &status);
    curl_easy_cleanup(c);
    curl_slist_free_all(headers);
    int failed = fclose(out) || result != CURLE_OK || status != 200;
    if (failed)
        fprintf(stderr, "Mac operation %s failed (HTTP %ld)\n", op, status);
    return failed;
}
