#include "app.h"
#include "relay.h"
#include "requests.h"
#include <curl/curl.h>
#include <fcntl.h>
#include <signal.h>
#include <sys/stat.h>
#include <sys/wait.h>

static volatile sig_atomic_t stopping, child_pid;
static void disconnect(int signo) {
    (void)signo;
    stopping = 1;
    if (child_pid > 0)
        kill(child_pid, SIGTERM);
}
static int cancelled(void *context, curl_off_t a, curl_off_t b, curl_off_t c, curl_off_t d) {
    (void)context;
    (void)a;
    (void)b;
    (void)c;
    (void)d;
    return stopping;
}

typedef struct {
    const char *key, *url;
    unsigned char *bytes;
    size_t len;
} Grant;
static Grant grants[16];
static size_t count;
static const char *model;
static char endpoint[128];
static char input[MAX_REQUEST + 1], output[MAX_REPLY];
static size_t used;

static void grant(char *spec, bool remote) {
    char *value = strchr(spec, '=');
    if (!value || !value[1] || count == 16)
        fail("Use up to 16 KEY=VALUE grants");
    *value++ = 0;
    if (!valid(spec))
        fail("Invalid resource key");
    for (size_t i = 0; i < count; i++)
        if (eq(grants[i].key, spec))
            fail("Duplicate resource key");
    Grant *g = &grants[count++];
    g->key = spec;
    if (remote) {
        CURLU *url = curl_url();
        if (!url || strncmp(value, "https://", 8) || strchr(value, '#') ||
            curl_url_set(url, CURLUPART_URL, value, CURLU_DISALLOW_USER))
            fail("Use an HTTPS URL without userinfo or fragment");
        curl_url_cleanup(url);
        g->url = value;
        return;
    }
    int fd = open(value, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
    struct stat st;
    if (fd < 0 || fstat(fd, &st) || !S_ISREG(st.st_mode) || st.st_size < 0 ||
        st.st_size > MAX_REPLY)
        fail("Grant %s must be a readable regular file of at most 4 MiB", spec);
    g->len = (size_t)st.st_size;
    g->bytes = malloc(g->len + 1);
    if (!g->bytes || !read_all(fd, g->bytes, g->len))
        fail("Cannot read grant %s", spec);
    close(fd);
}

static size_t append(char *data, size_t size, size_t n, void *ctx) {
    (void)ctx;
    if (size && n > (MAX_REPLY - used) / size)
        return 0;
    memcpy(output + used, data, size * n);
    used += size * n;
    return size * n;
}

// Fresh handles keep connections, cookies and request headers separate.
static bool fetch(const char *url, const char *body) {
    CURL *c = curl_easy_init();
    if (!c)
        return false;
    struct curl_slist *headers = NULL;
    if (body)
        headers = curl_slist_append(NULL, "Content-Type: application/json");
    used = 0;
    long status = 0;
    bool ok = (!body || headers) && !curl_easy_setopt(c, CURLOPT_URL, url) &&
              !curl_easy_setopt(c, CURLOPT_PROXY, "") &&
              !curl_easy_setopt(c, CURLOPT_FOLLOWLOCATION, 0L) &&
              !curl_easy_setopt(c, CURLOPT_CONNECTTIMEOUT, 5L) &&
              !curl_easy_setopt(c, CURLOPT_TIMEOUT, 120L) &&
              !curl_easy_setopt(c, CURLOPT_NOPROGRESS, 0L) &&
              !curl_easy_setopt(c, CURLOPT_XFERINFOFUNCTION, cancelled) &&
              !curl_easy_setopt(c, CURLOPT_WRITEFUNCTION, append) &&
              (!body || (!curl_easy_setopt(c, CURLOPT_HTTPHEADER, headers) &&
                         !curl_easy_setopt(c, CURLOPT_POSTFIELDS, body))) &&
              !curl_easy_perform(c) && !curl_easy_getinfo(c, CURLINFO_RESPONSE_CODE, &status) &&
              status == 200;
    curl_easy_cleanup(c);
    curl_slist_free_all(headers);
    return ok;
}

static bool plain(J *s) {
    return type(s, string) &&
           strlen(json_object_get_string(s)) == (size_t)json_object_get_string_len(s);
}

// Rebuild a small schema. No caller-supplied endpoint, tools, paths or headers.
static J *chat(J *q) {
    J *m = get(q, "model"), *msgs = get(q, "messages"), *tokens = get(q, "max_tokens"),
      *stream = get(q, "stream");
    if (!plain(m) || !eq(model, json_object_get_string(m)) || !type(msgs, array) ||
        !json_object_array_length(msgs) || json_object_array_length(msgs) > 128 ||
        (tokens && (!type(tokens, int) || json_object_get_int64(tokens) < 1 ||
                    json_object_get_int64(tokens) > 2048)) ||
        (stream && (!type(stream, boolean) || json_object_get_boolean(stream))))
        return NULL;
    J *clean = json_object_new_array();
    for (size_t i = 0; i < json_object_array_length(msgs); i++) {
        J *msg = json_object_array_get_idx(msgs, i), *role = get(msg, "role"),
          *content = get(msg, "content");
        const char *r = json_object_get_string(role);
        if (!plain(role) || !plain(content) ||
            !(eq(r, "system") || eq(r, "user") || eq(r, "assistant"))) {
            json_object_put(clean);
            return NULL;
        }
        J *item = json_object_new_object();
        add(item, "role", json_object_get(role));
        add(item, "content", json_object_get(content));
        json_object_array_add(clean, item);
    }
    J *out = json_object_new_object();
    add(out, "model", str(model));
    add(out, "messages", clean);
    add(out, "max_tokens", json_object_new_int(tokens ? json_object_get_int(tokens) : 512));
    return out;
}

static bool answer(int fd, uint32_t kind, size_t len) {
    const char *url = NULL;
    J *body = NULL;
    if (kind == FILE_GET && len && len <= 40 && !memchr(input, 0, len)) {
        for (size_t i = 0; i < count; i++) {
            Grant *g = &grants[i];
            if (!eq(g->key, input))
                continue;
            if (g->bytes)
                return frame(fd, 200, g->bytes, g->len);
            url = g->url;
            break;
        }
    } else if (kind == CHAT && model && !memchr(input, 0, len)) {
        struct json_tokener *tok = json_tokener_new_ex(12);
        if (!tok)
            return false;
        json_tokener_set_flags(tok, JSON_TOKENER_STRICT | JSON_TOKENER_VALIDATE_UTF8);
        J *q = json_tokener_parse_ex(tok, input, (int)len);
        if (type(q, object) && json_tokener_get_parse_end(tok) == len)
            body = chat(q);
        json_object_put(q);
        json_tokener_free(tok);
        if (body)
            url = endpoint;
    }
    if (!url)
        return frame(fd, 403, "Denied", 6);
    bool ok = fetch(url, body ? encode(body) : NULL);
    json_object_put(body);
    return ok ? frame(fd, 200, output, used) : frame(fd, 502, "Upstream unavailable", 20);
}

void serve(char *id, int n, char **args) {
    if (curl_global_init(CURL_GLOBAL_DEFAULT))
        fail("Cannot initialize HTTP client");
    int port = 0;
    for (int i = 0; i < n; i += 2) {
        if (i + 1 >= n || !*args[i + 1])
            fail("Missing bridge argument");
        char *v = args[i + 1];
        if (eq(args[i], "--grant"))
            grant(v, false);
        else if (eq(args[i], "--fetch"))
            grant(v, true);
        else if (eq(args[i], "--model") && !model)
            model = v;
        else if (eq(args[i], "--port") && !port)
            port = number(v, 1, 65535);
        else
            fail("Unexpected or duplicate serve option");
    }
    if ((!count && !model) || !!model != !!port)
        fail("Specify --grant KEY=FILE, --fetch KEY=HTTPS_URL or --model ID --port PORT");
    snprintf(endpoint, sizeof endpoint, "http://127.0.0.1:%d/v1/chat/completions", port);
    int to[2], from[2];
    if (pipe(to) || pipe(from))
        fail("Cannot create bridge");
    char size[32];
    snprintf(size, sizeof size, "%u", relay_len);
    // Bootstrap only sends bytes until the relay acknowledges startup.
    pid_t child = spawn(ARGS("exec", "-i", id, "/bin/sh", "-ec",
                             "f=$(mktemp); trap 'rm -f \"$f\"' EXIT; head -c \"$1\" > \"$f\"; "
                             "chmod 700 \"$f\"; exec 3<\"$f\"; rm -f \"$f\"; exec /proc/self/fd/3",
                             APP, size),
                        to[0], from[1]);
    close(to[0]);
    close(from[1]);
    signal(SIGPIPE, SIG_IGN);
    child_pid = child;
    signal(SIGINT, disconnect);
    signal(SIGTERM, disconnect);
    uint32_t kind, len;
    if (!write_all(to[1], relay, relay_len) || !header(from[0], &kind, &len) || kind != READY ||
        len)
        fail("Cannot start relay. Check guest /tmp, shell tools and port 8765.");
    fprintf(stderr, "Serving %s on guest 127.0.0.1:8765 • Ctrl-C to disconnect\n", id);
    while (request_header(from[0], &kind, &len)) {
        if (!read_all(from[0], input, len))
            break;
        input[len] = 0;
        if (!answer(to[1], kind, len))
            break;
    }
    close(to[1]);
    close(from[0]);
    child_pid = 0;
    kill(child, SIGTERM);
    int status;
    while (waitpid(child, &status, 0) < 0 && errno == EINTR) {
    }
    if (!stopping)
        fail("Guest relay disconnected");
    for (size_t i = 0; i < count; i++)
        free(grants[i].bytes);
    curl_global_cleanup();
}
