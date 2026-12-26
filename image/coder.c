// Local function-calling client. Compiled for the guest, never run in the operator account.
#define _GNU_SOURCE
#include <curl/curl.h>
#include <json-c/json.h>
#include <stdbool.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <sys/ioctl.h>
#include <sys/pidfd.h>
#include <spawn.h>
#include <time.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

typedef struct json_object J;
#define field json_object_object_get
#define add json_object_object_add
#define string json_object_new_string
#define is(o, t) json_object_is_type(o, json_type_##t)
enum { MAX_BODY = 4194304, TAIL = 16384 };
static char buffer[MAX_BODY + 1];
static size_t used;

static void require(bool ok, const char *reason) {
    if (!ok) {
        fprintf(stderr, "grafton-agent: %s\n", reason);
        exit(1);
    }
}
static const char *text(J *value) {
    require(is(value, string), "expected string");
    const char *s = json_object_get_string(value);
    require(strlen(s) == (size_t)json_object_get_string_len(value), "embedded NUL");
    return s;
}
static size_t collect(char *p, size_t size, size_t n, void *ctx) {
    (void)ctx;
    if (size && n > (MAX_BODY - used) / size)
        return 0;
    memcpy(buffer + used, p, size * n);
    used += size * n;
    return size * n;
}

struct result {
    char out[TAIL + 64];
    size_t n;
    int code;
    bool truncated;
};

#ifndef TOOL_TIMEOUT_MS
#define TOOL_TIMEOUT_MS 120000
#endif

static long long millis(void) {
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return now.tv_sec * 1000LL + now.tv_nsec / 1000000;
}

static void dispatch(const char *cmd, struct result *r) {
    require(strlen(cmd) < 120000, "command too long");
    int fds[2];
    require(pipe2(fds, O_CLOEXEC) == 0, "pipe failed");
    posix_spawn_file_actions_t a;
    require(!posix_spawn_file_actions_init(&a) &&
            !posix_spawn_file_actions_addopen(&a, 0, "/dev/null", O_RDONLY, 0) &&
            !posix_spawn_file_actions_adddup2(&a, fds[1], 1) &&
            !posix_spawn_file_actions_adddup2(&a, fds[1], 2), "spawn setup failed");
    bool xcode = !strcmp(cmd, "xcodebuild build") || !strcmp(cmd, "xcodebuild test") ||
                 !strcmp(cmd, "xcodebuild build-for-testing");
    char *args[] = {"bash", "-c", (char *)cmd, NULL};
    posix_spawnattr_t attr;
    pid_t pid;
    require(!posix_spawnattr_init(&attr) &&
            !posix_spawnattr_setflags(&attr, POSIX_SPAWN_SETPGROUP) &&
            !posix_spawnattr_setpgroup(&attr, 0) &&
            !posix_spawn(&pid, "/bin/bash", &a, &attr, args, environ), "spawn failed");
    posix_spawnattr_destroy(&attr);
    posix_spawn_file_actions_destroy(&a);
    close(fds[1]);
    // Circular buffer avoids moving the previous tail for every build log read.
    size_t pos = 0;
    r->truncated = false;
    r->n = 0;
    int done = pidfd_open(pid, 0);
    if (done < 0) {
        kill(-pid, SIGKILL);
        waitpid(pid, NULL, 0);
        require(false, "process descriptor unavailable");
    }
    struct pollfd streams[] = {{fds[0], POLLIN, 0}, {done, POLLIN, 0}};
    bool expired = false;
    long long deadline = millis() + (xcode ? 6030000 : TOOL_TIMEOUT_MS);
    int remaining = -1;
    for (;;) {
        long long left = deadline - millis();
        int ready = left <= 0 ? 0 : poll(streams, 2, (int)left);
        if (ready < 0 && errno == EINTR)
            continue;
        require(ready >= 0, "poll failed");
        if (!ready) {
            kill(-pid, expired ? SIGKILL : SIGTERM);
            if (expired)
                break;
            expired = true;
            deadline = millis() + 5000;
            continue;
        }
        // Drain only the bytes present on exit, even if descendants keep writing.
        if (streams[1].revents && remaining < 0) {
            if (streams[0].fd < 0)
                break;
            require(!ioctl(fds[0], FIONREAD, &remaining), "pipe size failed");
            if (!(streams[0].revents & POLLHUP))
                r->truncated = true;
        }
        if (!remaining)
            break;
        size_t want = TAIL - pos;
        if (remaining > 0 && want > (size_t)remaining)
            want = (size_t)remaining;
        ssize_t count = read(fds[0], r->out + pos, want);
        if (count < 0 && errno == EINTR)
            continue;
        require(count >= 0, "read failed");
        if (!count) {
            streams[0].fd = -1;
            continue;
        }
        if (remaining > 0)
            remaining -= count;
        pos = (pos + count) % TAIL;
        r->n += count;
        if (r->n > TAIL) {
            r->truncated = true;
            r->n = TAIL;
        }
    }
    close(done);
    close(fds[0]);
    if (r->n == TAIL && pos) {
        char tmp[TAIL];
        memcpy(tmp, r->out, pos);
        memmove(r->out, r->out + pos, TAIL - pos);
        memcpy(r->out + TAIL - pos, tmp, pos);
    }
    int status;
    require(waitpid(pid, &status, 0) == pid, "wait failed");
    r->code = expired ? 124 : WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
}

// JSON lines in, status/length/truncated header and exact bytes out.
static int session(void) {
    char line[131072];
    struct result r;
    while (fgets(line, sizeof line, stdin)) {
        require(strchr(line, '\n') != NULL, "oversized or incomplete command");
        struct json_tokener *parser = json_tokener_new();
        require(parser != NULL, "no parser");
        json_tokener_set_flags(parser, JSON_TOKENER_STRICT | JSON_TOKENER_VALIDATE_UTF8);
        J *request = json_tokener_parse_ex(parser, line, (int)strlen(line));
        require(json_tokener_get_error(parser) == json_tokener_success &&
                is(request, object) && json_object_object_length(request) == 1, "invalid request");
        json_tokener_free(parser);
        dispatch(text(field(request, "command")), &r);
        json_object_put(request);
        printf("%d %zu %d\n", r.code, r.n, r.truncated);
        require(fwrite(r.out, 1, r.n, stdout) == r.n && !fflush(stdout), "write failed");
    }
    return ferror(stdin) ? 1 : 0;
}

// Preserve only a bounded tail of stdout/stderr, even on large builds.
static J *execute(J *call) {
    J *fn = field(call, "function"), *arg = field(fn, "arguments");
    require(!strcmp(text(field(fn, "name")), "shell"), "unexpected function");
    J *params = is(arg, string) ? json_tokener_parse(text(arg)) : json_object_get(arg);
    const char *cmd = text(field(params, "command"));
    require(strlen(cmd) < 120000, "command too long");
    const char *id = text(field(call, "id"));
    printf("$ %s\n", cmd);
    struct result result;
    dispatch(cmd, &result);
    char *out = result.out;
    size_t n = result.n;
    for (size_t i = 0; i < n; i++)
        if (out[i] == 0)
            out[i] = ' ';
    snprintf(out + n, 64, "\nExit: %d", result.code);
    printf("%s\n", out);
    J *msg = json_object_new_object();
    add(msg, "role", string("tool"));
    add(msg, "tool_call_id", string(id));
    add(msg, "content", string(out));
    json_object_put(params);
    return msg;
}
static void message(J *messages, const char *role, const char *content) {
    J *m = json_object_new_object();
    add(m, "role", string(role));
    add(m, "content", string(content));
    json_object_array_add(messages, m);
}

int main(int argc, char **argv) {
    if (argc == 2 && !strcmp(argv[1], "--session"))
        return session();
    require(argc == 3, "expected MODEL TASK");
    setvbuf(stdout, NULL, _IOLBF, 0);
    require(curl_global_init(CURL_GLOBAL_DEFAULT) == 0, "curl failed");
    CURL *c = curl_easy_init();
    require(c != NULL, "cannot start client");
    struct curl_slist *headers = curl_slist_append(NULL, "Content-Type: application/json");
    curl_easy_setopt(c, CURLOPT_URL, "http://127.0.0.1:8766/v1/chat/completions");
    curl_easy_setopt(c, CURLOPT_PROXY, "");
    curl_easy_setopt(c, CURLOPT_TIMEOUT, 190L);
    curl_easy_setopt(c, CURLOPT_HTTPHEADER, headers);
    curl_easy_setopt(c, CURLOPT_WRITEFUNCTION, collect);
    J *req = json_object_new_object(), *messages = json_object_new_array();
    add(req, "messages", messages);
    add(req, "model", string(argv[1]));
    add(req, "max_tokens", json_object_new_int(4096));
    add(req, "tools",
        json_tokener_parse("[{\"type\":\"function\",\"function\":{\"name\":\"shell\","
                           "\"description\":\"Execute a Linux shell command in "
                           "/workspace\",\"parameters\":{\"type\":\"object\",\"properties\":{"
                           "\"command\":{\"type\":\"string\"}},\"required\":[\"command\"]}}}]"));
    message(messages, "system",
            "Work in /workspace. Inspect the project, implement the task with shell tools and "
            "verify it with tests. Do not commit. Give a short final result.");
    message(messages, "user", argv[2]);
    for (int turn = 0; turn < 30; turn++) {
        const char *body = json_object_to_json_string_ext(req, JSON_C_TO_STRING_PLAIN);
        require(strlen(body) <= MAX_BODY, "context exceeds gateway limit");
        curl_easy_setopt(c, CURLOPT_POSTFIELDS, body);
        unsigned waited = 0;
        for (unsigned delay = 1;;) {
            used = 0;
            require(curl_easy_perform(c) == CURLE_OK, "model request failed");
            long code = 0;
            curl_easy_getinfo(c, CURLINFO_RESPONSE_CODE, &code);
            if (code == 200)
                break;
            // Only the local gateway signals a pre-admission rejection this way.
            // Never replay an ambiguous transport error or any model tool call.
            curl_off_t retry = 0;
            curl_easy_getinfo(c, CURLINFO_RETRY_AFTER, &retry);
            require(code == 429 && retry == 1 && waited + delay <= 75,
                    "model rejected the request or retry budget exhausted");
            fprintf(stderr, "Inference busy, retrying in %u seconds\n", delay);
            sleep(delay);
            waited += delay;
            if (delay < 8)
                delay *= 2;
        }
        buffer[used] = 0;
        J *reply = json_tokener_parse(buffer), *choices = field(reply, "choices");
        require(is(choices, array) && json_object_array_length(choices), "empty model response");
        J *choice = json_object_array_get_idx(choices, 0), *msg = field(choice, "message");
        require(is(msg, object), "invalid message");
        J *calls = field(msg, "tool_calls"), *content = field(msg, "content");
        if (content)
            puts(text(content));
        if (!calls || (is(calls, array) && !json_object_array_length(calls))) {
            require(content && *text(content), "no assistant response");
            require(!field(choice, "finish_reason") ||
                        strcmp(text(field(choice, "finish_reason")), "length"),
                    "generation truncated");
            json_object_put(reply);
            json_object_put(req);
            curl_easy_cleanup(c);
            curl_slist_free_all(headers);
            curl_global_cleanup();
            return 0;
        }
        require(is(calls, array) && json_object_array_length(calls) <= 16, "invalid tool calls");
        json_object_object_del(msg, "reasoning");
        json_object_object_del(msg, "reasoning_content");
        json_object_array_add(messages, json_object_get(msg));
        for (size_t i = 0; i < json_object_array_length(calls); i++)
            json_object_array_add(messages, execute(json_object_array_get_idx(calls, i)));
        json_object_put(reply);
    }
    require(false, "turn budget exhausted");
}
