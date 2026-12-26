#include "app.h"
#include <errno.h>
#include <fcntl.h>
#include <spawn.h>
#include <sys/stat.h>
#include <sys/wait.h>

static void environment(void) {
    unsetenv("CONTAINER_DEBUG");
    unsetenv("CONTAINER_DEFAULT_PLATFORM");
}
void launch(char **args) {
    environment();
    execv(TOOL, args);
    fail("Cannot launch %s", TOOL);
}

extern char **environ;
pid_t spawn(char **args, int in, int out) {
    environment();
    posix_spawn_file_actions_t a;
    pid_t pid;
    if (posix_spawn_file_actions_init(&a) ||
        (in < 0 ? posix_spawn_file_actions_addopen(&a, 0, "/dev/null", O_RDONLY, 0)
                : posix_spawn_file_actions_adddup2(&a, in, 0)) ||
        (out < 0 ? posix_spawn_file_actions_addopen(&a, 1, "/dev/null", O_WRONLY, 0)
                 : posix_spawn_file_actions_adddup2(&a, out, 1)))
        fail("Cannot prepare runtime streams");
    posix_spawnattr_t attr;
    if (posix_spawnattr_init(&attr) || posix_spawnattr_setflags(&attr, POSIX_SPAWN_CLOEXEC_DEFAULT))
        fail("Cannot isolate descriptors");
    int err = posix_spawn(&pid, TOOL, &a, &attr, args, environ);
    posix_spawn_file_actions_destroy(&a);
    posix_spawnattr_destroy(&attr);
    if (err)
        fail("Cannot run %s (%s)", TOOL, strerror(err));
    return pid;
}
void finish(pid_t pid) {
    int status;
    pid_t done;
    do {
        done = waitpid(pid, &status, 0);
    } while (done < 0 && errno == EINTR);
    if (done < 0 || !WIFEXITED(status) || WEXITSTATUS(status))
        fail("Apple Container failed. Check " APP " doctor and " APP " ls before retrying.");
}
void invoke(char **args) { finish(spawn(args, -1, -1)); }

// Incremental parsing avoids buffering a second copy of large image catalogs.
J *capture(char **args) {
    int fd[2];
    if (pipe(fd))
        fail("Cannot create pipe");
    pid_t pid = spawn(args, -1, fd[1]);
    close(fd[1]);
    char buf[32768];
    struct json_tokener *tok = json_tokener_new();
    if (!tok)
        fail("Out of memory");
    J *result = NULL;
    for (;;) {
        ssize_t n = read(fd[0], buf, sizeof buf);
        if (n < 0 && errno == EINTR)
            continue;
        if (n <= 0)
            break;
        if (!result)
            result = json_tokener_parse_ex(tok, buf, (int)n);
    }
    close(fd[0]);
    finish(pid);
    json_tokener_free(tok);
    if (!type(result, array))
        fail("Unexpected Apple Container response");
    return result;
}
static const char *text(J *v) { return type(v, string) ? json_object_get_string(v) : ""; }
static bool empty(J *v) { return type(v, array) && !json_object_array_length(v); }
static bool off(J *v) { return type(v, boolean) && !json_object_get_boolean(v); }
static J *describe(J *row) {
    J *c = get(row, "configuration"), *label = get(get(c, "labels"), LABEL),
      *image = get(c, "image"), *res = get(c, "resources");
    const char *name = text(label), *id = text(get(row, "id"));
    if (!type(get(get(row, "status"), "state"), string) || !type(get(image, "reference"), string) ||
        !valid(name) || strncmp(id, APP "-", sizeof APP) || !eq(id + sizeof APP, name))
        return NULL;
    J *v = json_object_new_object();
    add(v, "name", json_object_get(label));
    add(v, "state", json_object_get(get(get(row, "status"), "state")));
    add(v, "image", json_object_get(get(image, "reference")));
    add(v, "digest", json_object_get(get(get(image, "descriptor"), "digest")));
    add(v, "cpus", json_object_get(get(res, "cpus")));
    add(v, "memoryBytes", json_object_get(get(res, "memoryInBytes")));
    add(v, "isolated",
        json_object_new_boolean(
            empty(get(c, "networks")) && empty(get(c, "mounts")) &&
            empty(get(c, "publishedSockets")) && empty(get(c, "publishedPorts")) &&
            off(get(c, "ssh")) && off(get(c, "virtualization")) && off(get(c, "rosetta")) &&
            !get(c, "dns") && (!get(c, "devices") || empty(get(c, "devices")))));
    return v;
}
// Pin direct CLI attachments to the same VM generation as the managed SSH gateway.
static void verify_policy(J *vm, J *labels, const char *created, bool managed) {
    const char *name = text(get(vm, "name"));
    const char *generation = text(get(labels, "dev.grafton.generation"));
    const char *client = getenv("GRAFTON_CLIENT_GENERATION");
    if (client && !eq(client, generation))
        fail("SSH project identity changed. Reconnect explicitly.");
    if (created) {
        if (!eq(created, generation))
            fail("VM changed during creation");
        return;
    }
    char path[4096];
    const char *home = getenv("HOME");
    if (!home ||
        snprintf(path, sizeof path, "%s/.grafton/%s/policy.json", home, name) >= (int)sizeof path)
        fail("Invalid workspace path");
    int fd = open(path, O_RDONLY | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0 && errno == ENOENT && !managed && !client)
        return;
    struct stat st;
    if (fd < 0 || fstat(fd, &st) || !S_ISREG(st.st_mode) || st.st_uid != getuid() ||
        (st.st_mode & 077))
        fail("Cannot trust workspace policy");
    J *policy = json_object_from_fd(fd);
    close(fd);
    if (!*generation || !type(policy, object) || !eq(text(get(policy, "generation")), generation))
        fail("VM identity changed. Refusing attachment.");
    const char *provision = getenv("GRAFTON_PROVISION");
    if ((json_object_get_boolean(get(policy, "create_pending")) ||
         json_object_get_boolean(get(policy, "fork_pending"))) &&
        (managed || client || !provision || !eq(provision, generation)))
        add(vm, "incomplete", json_object_new_boolean(true));
    json_object_put(policy);
}

J *lookup(char *id, const char *created, bool managed) {
    J *rows = capture(ARGS("inspect", id));
    J *row = json_object_array_get_idx(rows, 0);
    J *v = describe(row);
    if (json_object_array_length(rows) != 1 || !v || !eq(text(get(row, "id")), id))
        fail("Unmanaged VM. Run " APP " ls.");
    verify_policy(v, get(get(row, "configuration"), "labels"), created, managed);
    json_object_put(rows);
    return v;
}
void check(J *v) {
    if (get(v, "incomplete"))
        fail("Incomplete project. Inspect its status and retire the VM before reuse.");
    if (!json_object_get_boolean(get(v, "isolated")))
        fail("Unexpected VM configuration. Refusing access.");
}
void ready(char *id, J *v) {
    check(v);
    if (!eq(text(get(v, "state")), "running"))
        fail("Start the workspace first");
    invoke(ARGS("exec", id, "/bin/sh", "-ec",
                "test -d /workspace && test \"$(ls /sys/class/net)\" = lo"));
}
void listing(bool images) {
    J *rows = images ? capture(ARGS("image", "list", "--format", "json"))
                     : capture(ARGS("list", "-a", "--label", LABEL, "--format", "json"));
    J *out = json_object_new_array();
    for (size_t i = 0; i < json_object_array_length(rows); i++) {
        J *r = json_object_array_get_idx(rows, i);
        J *v = images ? json_object_get(get(get(r, "configuration"), "name")) : describe(r);
        if (!v)
            continue;
        json_object_array_add(out, v);
        if (machine)
            continue;
        if (images)
            puts(text(v));
        else {
            if (json_object_array_length(out) == 1)
                puts("NAME                 STATE      CPU    MiB  IMAGE");
            printf("%-20s %-10s %3d %6lld  %s\n", text(get(v, "name")), text(get(v, "state")),
                   json_object_get_int(get(v, "cpus")),
                   (long long)json_object_get_int64(get(v, "memoryBytes")) / 1048576,
                   text(get(v, "image")));
        }
    }
    if (machine)
        puts(encode(out));
    else if (!images && !json_object_array_length(out))
        puts("No workspaces yet. Try " APP " create demo.");
    json_object_put(out);
    json_object_put(rows);
}
