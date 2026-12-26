#include "app.h"
#include "put.h"
#include "session.h"
#include "wire.h"
#include <CommonCrypto/CommonDigest.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdarg.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <uuid/uuid.h>

bool machine;
_Noreturn void fail(const char *fmt, ...) {
    char msg[512];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(msg, sizeof msg, fmt, ap);
    va_end(ap);
    if (machine) {
        J *error = json_object_new_object();
        add(error, "error", str(msg));
        fprintf(stderr, "%s\n", encode(error));
        json_object_put(error);
    } else
        fprintf(stderr, "grafton: %s\n", msg);
    exit(1);
}

#define GRAFTON_VERSION "0.14.1"

static const char quick_help[] =
    "Grafton " GRAFTON_VERSION "   One Linux machine per project on your Mac\n\n"
    "  grafton open .               Import the latest commit once, then enter the VM\n"
    "  grafton projects             See your projects and their state\n"
    "  grafton open NAME            Wake a project and enter /workspace\n"
    "  grafton configure --help     Make Mac tools and MLX available inside the VM\n"
    "  grafton t3 NAME --node       Prepare this VM for T3 Desktop over SSH\n"
    "  grafton export NAME --review Inspect the proposed Git tree and diff\n"
    "  grafton down NAME            Stop the VM and keep its files\n\n"
    "Use grafton config NAME --help for standalone SSH.\n"
    "For the command reference use grafton help all.";

static const char help[] =
    "Grafton " GRAFTON_VERSION "   Local Linux workspaces on Apple silicon\n\n"
    "Projects\n"
    "  grafton open [NAME | DIR] [--name NAME] [--ready]\n"
    "  grafton projects [--json]             List project VMs and SSH aliases\n"
    "  grafton t3 NAME --node [--no-alias] [--runtime-version VERSION]\n"
    "  grafton t3 NAME [--local PORT | --stop]\n"
    "  grafton ssh NAME | config NAME [--enable|--disable]\n"
    "  grafton up NAME [--repo DIR [--include PATH]...] [--cpus N] [--memory MiB]\n"
    "                  [--grant KEY=FILE] [--allow HOST] [--idle-seconds N] [--restore]\n"
    "                  [--mac-tools] [--simulator UUID] [--model ID --port PORT]\n"
    "  grafton fork SOURCE DEST [DEST ...] [--cpus N] [--memory MiB]\n"
    "  grafton import NAME DIR [--include PATH]... | diff NAME\n"
    "  grafton export NAME [--branch grafton/BRANCH] [--summary | --review | --approve-tree TREE]\n"
    "  grafton configure NAME [grants...]     Replace the workspace policy options\n"
    "  grafton policy NAME | audit NAME | status NAME | down NAME | resume NAME | revoke NAME\n\n"
    "Mac tools and MLX in the VM (up or configure)\n"
    "  --mac-tools                           Use sw_vers, xcodebuild and xcrun for versions\n"
    "  --simulator UUID                      Let xcrun simctl list one assigned iOS device\n"
    "  --model ID --port PORT                Send chat requests to an existing Mac MLX service\n"
    "  --gpu-slots N --gpu-tokens-per-minute N   Limit concurrent requests and token reservations\n"
    "  grafton model slots [N]               Show or set the shared inference limit (default 2)\n\n"
    "Work in a running VM\n"
    "  grafton shell NAME                    Open a shell in /workspace\n"
    "  grafton exec NAME -- COMMAND [ARG...] Run one command with standard streams\n"
    "  grafton session NAME                  Reuse one project attachment for repeated commands\n"
    "  grafton put NAME FILE | pull NAME FILE\n"
    "  grafton browse NAME URL [--actions JSON] [--png] | screenshot NAME URL\n"
    "  grafton preview NAME PORT | screen NAME [--local PORT | --stop]\n\n"
    "Standalone VMs\n"
    "  grafton create NAME [--image IMAGE] [--cpus N] [--memory MiB]\n"
    "  grafton serve NAME [--grant KEY=FILE] [--fetch KEY=HTTPS_URL]\n"
    "  grafton start NAME | stop NAME | delete NAME --yes\n\n"
    "Inspection and storage\n"
    "  grafton doctor | images | ls | get NAME [--wait]    Append --json for scripts\n"
    "  grafton node info                     Report local capacity and VM inventory\n"
    "  grafton mac check | mac ls | mac storage [DIRECTORY] | mac fork SOURCE DEST | mac inspect NAME\n\n"
    "Start with grafton open . in a trusted Git checkout. Use grafton up --help for grants.";

#define LETTERS "abcdefghijklmnopqrstuvwxyz"
#define DIGITS "0123456789"
#define FILECHARS LETTERS "ABCDEFGHIJKLMNOPQRSTUVWXYZ" DIGITS "_.-"
bool valid(const char *s) {
    return *s >= 'a' && *s <= 'z' && strlen(s) <= 40 && !s[strspn(s, LETTERS DIGITS "-")];
}
int number(const char *s, int min, int max) {
    long x = strtol(s, NULL, 10);
    if (!*s || s[strspn(s, DIGITS)] || x < min || x > max)
        fail("Expected an integer in %d..%d", min, max);
    return (int)x;
}

// Operator-only foreground launcher. Never accept server arguments from the guest.
static void mlx(int n, char **args) {
    if (n < 1 || (n % 2) == 0)
        fail("Usage: grafton mlx DIRECTORY [--port PORT] [--concurrency N] [--gpu-memory-mib N]");
    char *port = NULL, *batch = NULL, *memory = NULL;
    for (int i = 1; i < n; i += 2) {
        if (eq(args[i], "--port") && !port)
            port = args[i + 1];
        else if (eq(args[i], "--concurrency") && !batch)
            batch = args[i + 1];
        else if (eq(args[i], "--gpu-memory-mib") && !memory)
            memory = args[i + 1];
        else
            fail("Unknown or duplicate mlx option");
    }
    if (!port)
        port = "8080";
    if (!batch)
        batch = "1";
    number(port, 1, 65535);
    number(batch, 1, 32);
    char *path = realpath(args[0], NULL);
    struct stat st;
    if (!path || stat(path, &st) || !S_ISDIR(st.st_mode))
        fail("Choose an existing local MLX model directory");
    if (setenv("HF_HUB_OFFLINE", "1", 1) || setenv("PYTHONDONTWRITEBYTECODE", "1", 1))
        fail("Cannot set MLX environment");
    fprintf(stderr, "When ready, connect with grafton serve NAME --model default_model --port %s\n",
            port);
    // MLX exposes allocator controls through its Python API. Use the server environment
    // directly and leave machine-wide Metal settings untouched.
    char *server[24];
    int i = 0;
    if (memory) {
        number(memory, 1, 1048576);
        server[i++] = "python3";
        server[i++] = "-I";
        server[i++] = "-B";
        server[i++] = "-c";
        server[i++] = "import sys, mlx.core as mx\n"
                      "from mlx_lm.server import main\n"
                      "size = int(sys.argv.pop(1)) * 1048576\n"
                      "mx.set_memory_limit(size)\n"
                      "mx.set_cache_limit(min(size // 8, 512 * 1048576))\n"
                      "sys.exit(main())";
        server[i++] = memory;
    } else {
        server[i++] = "mlx_lm.server";
    }
    char *options[] = {"--host",
                       "127.0.0.1",
                       "--port",
                       port,
                       "--model",
                       path,
                       "--prompt-cache-size",
                       "0",
                       "--prompt-concurrency",
                       batch,
                       "--decode-concurrency",
                       batch,
                       "--log-level",
                       "INFO",
                       NULL};
    memcpy(server + i, options, sizeof options);
    execvp(server[0], server);
    fail("Cannot launch mlx_lm.server (%s). Activate an MLX LM environment first.",
         strerror(errno));
}

static void upload_timeout(int signo) {
    (void)signo;
    static const char message[] = APP ": Upload timed out. Check the guest file before retrying.\n";
    (void)write(STDERR_FILENO, message, sizeof message - 1);
    _exit(1);
}

// Frame stdin in one pass, including non-seekable pipes. Don't send EOF until
// the guest has verified the digest and linked the file into the workspace.
static void put_file(char **args) {
    int data[2], reply[2];
    if (pipe(data) || pipe(reply))
        fail("Cannot open transfer pipes");
    pid_t pid = spawn(args, data[0], reply[1]);
    close(data[0]);
    close(reply[1]);
    signal(SIGPIPE, SIG_IGN);
    signal(SIGALRM, upload_timeout);
    char status;
    alarm(60);
    if (!read_all(reply[0], &status, 1) || (status != 'R' && status != 'E'))
        fail("Cannot start upload");
    if (status == 'E') {
        close(data[1]);
        close(reply[0]);
        finish(pid);
        fprintf(stderr, "grafton: File already exists in /workspace\n");
        exit(2);
    }
    CC_SHA256_CTX hash;
    CC_SHA256_Init(&hash);
    const size_t block = 1024 * 1024;
    unsigned char *buf = malloc(block);
    if (!buf)
        fail("Out of memory");
    for (;;) {
        alarm(0); // The operator's stdin can legitimately pause.
        size_t n = fread(buf, 1, block, stdin);
        if (ferror(stdin))
            fail("Cannot read upload input");
        alarm(60);
        if (!n)
            break;
        char line[32];
        int len = snprintf(line, sizeof line, "%zu\n", n);
        CC_SHA256_Update(&hash, buf, (CC_LONG)n);
        if (len <= 0 || (size_t)len >= sizeof line || !write_all(data[1], line, (size_t)len) ||
            !write_all(data[1], buf, n))
            fail("Incomplete upload");
        if (feof(stdin))
            break;
    }
    free(buf);
    unsigned char digest[CC_SHA256_DIGEST_LENGTH];
    CC_SHA256_Final(digest, &hash);
    char end[2 + sizeof digest * 2 + 1] = "0\n";
    const char hex[] = "0123456789abcdef";
    for (size_t i = 0; i < sizeof digest; i++) {
        end[2 + i * 2] = hex[digest[i] >> 4];
        end[3 + i * 2] = hex[digest[i] & 15];
    }
    end[sizeof end - 1] = '\n';
    alarm(600); // Allow the guest to checksum a large file.
    if (!write_all(data[1], end, sizeof end) || !read_all(reply[0], &status, 1) || status != 'K')
        fail("Upload failed before confirmation. Check the guest file before retrying.");
    close(data[1]);
    close(reply[0]);
    finish(pid);
    alarm(0);
}

// Keep the guest alive until the final byte crosses the runtime's output pipe.
static void pull_file(char **args) {
    int ack[2], data[2];
    if (pipe(ack) || pipe(data))
        fail("Cannot open transfer pipes");
    pid_t pid = spawn(args, ack[0], data[1]);
    close(ack[0]);
    close(data[1]);
    FILE *input = fdopen(data[0], "rb");
    char size[32];
    if (!input || !fgets(size, sizeof size, input))
        fail("Missing transfer header");
    size_t digits = strspn(size, "0123456789");
    if (!digits || !eq(size + digits, "\n"))
        fail("Invalid transfer length");
    errno = 0;
    unsigned long long left = strtoull(size, NULL, 10);
    if (errno)
        fail("Invalid transfer length");
    char buf[65536];
    while (left) {
        size_t count = left < sizeof buf ? (size_t)left : sizeof buf;
        if (fread(buf, 1, count, input) != count || fwrite(buf, 1, count, stdout) != count)
            fail("Incomplete transfer");
        left -= count;
    }
    if (fflush(stdout) || write(ack[1], "ok\n", 3) != 3)
        fail("Cannot acknowledge transfer");
    close(ack[1]);
    if (fgetc(input) != EOF || ferror(input))
        fail("Unexpected transfer data");
    fclose(input);
    finish(pid);
}

// The host only forwards operator input. Guest bytes are bounded reply data,
// never directives to run a local command or select a different tool.
static void session_stream(char **args) {
    int requests[2], replies[2];
    if (pipe(requests) || pipe(replies))
        fail("Cannot open session");
    pid_t pid = spawn(args, requests[0], replies[1]);
    close(requests[0]);
    close(replies[1]);
    FILE *input = fdopen(replies[0], "rb");
    FILE *output = fdopen(requests[1], "wb");
    if (!input || !output)
        fail("Cannot open session streams");
    char line[131072], payload[16384];
    while (fgets(line, sizeof line, stdin)) {
        alarm(6060); // Longest supported Xcode tool deadline plus transport grace.
        if (!strchr(line, '\n') || fputs(line, output) == EOF || fflush(output))
            fail("Incomplete session request");
        unsigned fields[3];
        if (!session_header(input, fields) ||
            fread(payload, 1, fields[1], input) != fields[1])
            fail("Invalid session response");
        alarm(0);
        if (printf("%u %u %u\n", fields[0], fields[1], fields[2]) < 0 ||
            fwrite(payload, 1, fields[1], stdout) != fields[1] || fflush(stdout))
            fail("Cannot forward session response");
    }
    alarm(15);
    fclose(output);
    if (ferror(stdin) || fgetc(input) != EOF || ferror(input))
        fail("Unexpected session data");
    fclose(input);
    finish(pid);
    alarm(0);
}

// A live gateway holds an exclusive lock on its private launch record after SSH
// forwarding succeeds. This is a readiness hint only. Every attachment still
// checks Apple Container, the on-disk policy and its generation.
static int private_entry(int parent, const char *name, bool directory) {
    int flags = O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC;
    int fd = openat(parent, name, flags | (directory ? O_DIRECTORY : 0));
    struct stat st;
    if (fd >= 0 && (fstat(fd, &st) || st.st_uid != getuid() || (st.st_mode & 077) ||
                    (!directory && !S_ISREG(st.st_mode)))) {
        close(fd);
        return -1;
    }
    return fd;
}

static int project_guard(const char *name) {
    char path[4096];
    const char *home = getenv("HOME");
    if (!home || !valid(name) || getenv("GRAFTON_GATEWAY") ||
        snprintf(path, sizeof path, "%s/.grafton", home) >= (int)sizeof path)
        return -1;
    int root = private_entry(AT_FDCWD, path, true);
    if (root < 0)
        return -1;
    int dir = private_entry(root, name, true);
    close(root);
    if (dir < 0)
        return -1;
    int guard = private_entry(dir, "lock", false);
    bool live = false;
    struct stat st;
    if (guard >= 0 && !flock(guard, LOCK_SH | LOCK_NB) &&
        !fstatat(dir, "gateway", &st, AT_SYMLINK_NOFOLLOW) && S_ISSOCK(st.st_mode) &&
        fstatat(dir, "idle", &st, AT_SYMLINK_NOFOLLOW) && errno == ENOENT) {
        int job = private_entry(dir, "service.plist", false);
        if (job >= 0) {
            live = flock(job, LOCK_SH | LOCK_NB) < 0 && errno == EWOULDBLOCK;
            close(job);
        }
    }
    close(dir);
    if (!live && guard >= 0) {
        close(guard);
        return -1;
    }
    return guard; // Shared through validation, closed on exec. Cold starts use the controller.
}

static void attach(char *cmd, char *id, int n, char **args, bool managed) {
    bool session = eq(cmd, "session");
    bool shell = eq(cmd, "shell"), exec = session || eq(cmd, "exec"), put = eq(cmd, "put");
    if (shell && n)
        fail("Usage: grafton shell NAME");
    if (exec && (n < 2 || !eq(args[0], "--")))
        fail("Usage: grafton exec NAME -- COMMAND [ARG...]");
    if (!shell && !exec &&
        (n != 1 || !*args[0] || strlen(args[0]) > 200 || strchr(".-", *args[0]) ||
         args[0][strspn(args[0], FILECHARS)]))
        fail("Expected a plain filename in /workspace");
    J *v = lookup(id, NULL, managed);
    check(v);
    if (!eq(json_object_get_string(get(v, "state")), "running"))
        fail("Start the VM first");
    json_object_put(v);
    char **a = calloc((size_t)n + 14, sizeof *a);
    if (!a)
        fail("Out of memory");
    int i = 0;
    a[i++] = TOOL;
    a[i++] = "exec";
    a[i++] = "-w";
    a[i++] = "/workspace";
    a[i++] = "-i";
    bool terminal = shell && isatty(0) && isatty(1);
    if (terminal)
        a[i++] = "-t";
    a[i++] = id;
    if (exec)
        memcpy(a + i, args + 1, (size_t)(n - 1) * sizeof *a);
    else {
        if (shell && (managed || getenv("GRAFTON_CLIENT_GENERATION"))) {
            a[i++] = "/bin/bash";
            // Login/logout hooks can overwrite a piped script's exit status.
            a[i++] = terminal ? "-l" : "-s";
        } else
            a[i++] = "/bin/sh";
        if (!shell) {
            a[i++] = "-c";
            a[i++] = put ? (char *)put_script
                         : "test -f \"$1\" && test ! -L \"$1\" && stat -c %s \"$1\" && cat \"$1\" "
                           "&& read -r ack";
            a[i++] = APP;
            a[i++] = args[0];
        }
    }
    if (!shell && !exec) {
        if (put)
            put_file(a);
        else
            pull_file(a);
        free(a);
        return;
    }
    if (session) {
        session_stream(a);
        free(a);
        return;
    }
    launch(a);
}

int main(int argc, char **argv) {
    argc--;
    argv++;
    if (argc && eq(*argv, "vm")) {
        argc--;
        argv++;
    }
    if (!argc || (argc == 1 && (eq(*argv, "help") || eq(*argv, "-h") || eq(*argv, "--help")))) {
        puts(quick_help);
        return 0;
    }
    if (eq(*argv, "help") ||
        (argc == 2 && eq(argv[1], "--help") && !eq(*argv, "open") && !eq(*argv, "up") &&
         !eq(*argv, "config") && !eq(*argv, "t3") && !eq(*argv, "fork") && !eq(*argv, "import") &&
         !eq(*argv, "node") && !eq(*argv, "xcode") && !eq(*argv, "mac") && !eq(*argv, "model") &&
         !eq(*argv, "configure"))) {
        puts(help);
        if (argc && (eq(argv[0], "serve") || eq(argv[argc - 1], "serve")))
            puts("\nExample: grafton serve demo --grant spec=README.md\nGuest GET /files/spec on "
                 "http://127.0.0.1:8765.\nAll guest processes share access. Ctrl-C disconnects.");
        return 0;
    }
    char *cmd = *argv++;
    argc--;
    bool interactive = (eq(cmd, "open") || eq(cmd, "shell") || eq(cmd, "attach") || eq(cmd, "ssh"))
                       && isatty(0) && isatty(1);
    if (eq(cmd, "open"))
        for (int i = 0; i < argc; i++)
            if (eq(argv[i], "--ready"))
                interactive = false;
    if (!interactive)
        protect_terminal();
    if (eq(cmd, "version") || eq(cmd, "--version")) {
        puts(GRAFTON_VERSION);
        return 0;
    }
    if (eq(cmd, "_peer") && argc == 3) {
        if (!peer_matches(number(argv[0], 1, 9999999), number(argv[1], 0, 1048576),
                    number(argv[2], 1, 65535)))
            fail("Unexpected model peer");
        puts("verified");
        return 0;
    }
    if (eq(cmd, "mlx")) {
        mlx(argc, argv);
        return 0;
    }
    bool tunnel = eq(cmd, "_tunnel") && argc == 3 && eq(argv[1], "--generation");
    bool prepare = eq(cmd, "open") && argc == 2 && eq(argv[1], "--ready");
    bool reopen = eq(cmd, "open") && argc == 1;
    bool warm = (tunnel || prepare || reopen) && project_guard(argv[0]) >= 0;
    char *proxy[] = {NULL, "--", "socat", "-", "TCP:127.0.0.1:22,retry=20,interval=0.25", NULL};
    if (warm) {
        if (tunnel) {
            if (setenv("GRAFTON_CLIENT_GENERATION", argv[2], 1))
                fail("Cannot pin SSH session");
            cmd = "exec";
            proxy[0] = argv[0];
            argv = proxy;
            argc = 5;
        } else {
            cmd = "shell";
            argc = 1;
        }
    }
    const char *managed[] = {"open", "projects", "fork", "model",   "configure", "screen",  "t3",         "wait",   "up",
                             "import",  "diff",      "export",  "agent",      "attach", "logs",
                             "ssh",     "config",    "preview", "screenshot", "browse", "audit", "policy", "revoke",
                             "down",    "resume",    "status",  "node",       "mac",    "_service",
                             "_tunnel", "xcode",     NULL};
    for (int i = 0; managed[i]; i++)
        if (eq(cmd, managed[i]))
            control(argc + 1, argv - 1);
    if (access(TOOL, X_OK))
        fail("Install Apple Container and run container system start");
    bool session = eq(cmd, "session");
    bool stream = session || eq(cmd, "exec") || eq(cmd, "put") || eq(cmd, "pull") || eq(cmd, "shell");
    if (!stream && argc && eq(argv[argc - 1], "--json")) {
        machine = true;
        argc--;
    }
    if (eq(cmd, "doctor") || eq(cmd, "images") || eq(cmd, "ls")) {
        if (argc)
            fail("Unexpected argument");
        if (eq(cmd, "doctor")) {
            invoke(ARGS("list", "-q", "--label", LABEL));
            puts(machine ? "{\"runtime\":\"apple/container\",\"service\":\"running\"}"
                         : "Apple Container reachable. Try grafton create demo.");
        } else
            listing(eq(cmd, "images"));
        return 0;
    }
    if (!stream && !eq(cmd, "get") && !eq(cmd, "create") && !eq(cmd, "start") && !eq(cmd, "stop") &&
        !eq(cmd, "delete") && !eq(cmd, "serve"))
        fail("Unknown command. Run grafton help");
    if (!argc || !valid(*argv))
        fail("Use a name of 1–40 lowercase letters, digits or hyphens starting with a letter");
    char *name = *argv++;
    argc--;
    char id[64];
    snprintf(id, sizeof id, APP "-%s", name);
    if (stream) {
        // Hold a shared lease across exec so idle shutdown cannot race a new attachment.
        const char *home = getenv("HOME");
        char path[4096];
        if (home && !getenv("GRAFTON_GATEWAY")) {
            if (snprintf(path, sizeof path, "%s/.grafton/%s/activity", home, name) >=
                (int)sizeof path)
                fail("Activity path too long");
            int fd = open(path, O_RDWR | O_NOFOLLOW | O_NONBLOCK);
            if (fd < 0 && (warm || errno != ENOENT))
                fail("Cannot open activity lease");
            if (fd >= 0 && (flock(fd, LOCK_SH | LOCK_NB) || futimes(fd, NULL)))
                fail("Workspace is shutting down or activity lease failed");
        }
        if (warm && prepare) {
            J *vm = lookup(id, NULL, true);
            check(vm);
            if (!eq(json_object_get_string(get(vm, "state")), "running"))
                fail("Project stopped during connection");
            json_object_put(vm);
            printf("Ready %s in /workspace\n", name);
        } else if (session) {
            if (argc)
                fail("Usage: grafton session NAME");
            char *args[] = {"--", "/usr/local/bin/grafton-tools", "--session", NULL};
            attach("session", id, 3, args, false);
        } else
            attach(cmd, id, argc, argv, warm);
        return 0;
    }
    if (eq(cmd, "delete") || eq(cmd, "stop") || eq(cmd, "start")) {
        char path[4096];
        const char *home = getenv("HOME");
        if (home &&
            snprintf(path, sizeof path, "%s/.grafton/%s/policy.json", home, name) <
                (int)sizeof path &&
            access(path, F_OK) == 0) {
            if (eq(cmd, "delete"))
                fail("Run grafton down %s and grafton revoke %s before deleting", name, name);
            if (!getenv("GRAFTON_LIFECYCLE"))
                fail("Managed workspace. Use grafton %s %s", eq(cmd, "start") ? "resume" : "down",
                     name);
        }
    }
    char created[37] = {0};
    bool probe = false;
    if (eq(cmd, "create")) {
        char *image = NULL, *cpu = NULL, *memory = NULL;
        for (int i = 0; i < argc; i += 2) {
            char **slot = eq(argv[i], "--image")    ? &image
                          : eq(argv[i], "--cpus")   ? &cpu
                          : eq(argv[i], "--memory") ? &memory
                                                    : NULL;
            if (!slot || *slot || i + 1 == argc)
                fail("Unknown, duplicate or incomplete create option");
            *slot = argv[i + 1];
        }
        if (!image)
            image = "python:3.12-slim";
        if (!*image || *image == '-' || strlen(image) > 400 ||
            image[strspn(image, FILECHARS "/@:")])
            fail("Invalid image");
        char label[80], m[20], c[20];
        snprintf(label, sizeof label, LABEL "=%s", name);
        snprintf(c, sizeof c, "%d", cpu ? number(cpu, 1, 16) : 2);
        snprintf(m, sizeof m, "%dM", memory ? number(memory, 256, 32768) : 1024);
        admit(atoi(c), atoi(m));
        char uuid[37], generation[80];
        uuid_t u;
        const char *reserved = getenv("GRAFTON_PROVISION");
        if (reserved) {
            if (uuid_parse(reserved, u) || uuid_is_null(u))
                fail("Invalid managed generation");
        } else
            uuid_generate_random(u);
        uuid_unparse_lower(u, uuid);
        memcpy(created, uuid, sizeof created);
        snprintf(generation, sizeof generation, "dev.grafton.generation=%s", uuid);
        char *boot = eq(image, "grafton-dev:0.3") ? "exec /usr/local/bin/grafton-boot"
                                                  : "mkdir -p /workspace; exec sleep infinity";
        invoke(ARGS("run", "--label", generation, "--progress", "none", "--name", id, "--label",
                    label, "--network", "none", "--no-dns", "--cpus", c, "--memory", m, "--init",
                    "-d", "--entrypoint", "/bin/sh", image, "-ec", boot));
        probe = true;
    }
    J *vm = lookup(id, *created ? created : NULL, false);
    const char *state = json_object_get_string(get(vm, "state"));
    if (!state)
        fail("Unknown VM state");
    if (eq(cmd, "serve")) {
        if (machine)
            fail("serve runs in the foreground without --json");
        ready(id, vm);
        json_object_put(vm);
        serve(id, argc, argv);
        return 0;
    }
    if (eq(cmd, "delete")) {
        if (argc != 1 || !eq(argv[0], "--yes") || !eq(state, "stopped"))
            fail("Stop the VM first and confirm deletion with --yes");
        invoke(ARGS("delete", id));
        printf(machine ? "{\"deleted\":\"%s\"}\n" : "Deleted %s.\n", name);
        json_object_put(vm);
        return 0;
    }
    if (eq(cmd, "get") && argc == 1 && eq(argv[0], "--wait")) {
        probe = true;
        argc--;
    }
    if (argc && !eq(cmd, "create"))
        fail("Unexpected options. Run grafton help");
    if (eq(cmd, "start") || eq(cmd, "stop")) {
        bool start = eq(cmd, "start");
        if (start)
            check(vm);
        if (!eq(state, start ? "running" : "stopped")) {
            if (start)
                admit(json_object_get_int(get(vm, "cpus")),
                      json_object_get_int64(get(vm, "memoryBytes")) / 1048576);
            invoke(start ? ARGS("start", id) : ARGS("stop", "--time", "2", id));
            json_object_put(vm);
            vm = lookup(id, NULL, false);
        }
        probe = start;
        if (!start && !eq(json_object_get_string(get(vm, "state")), "stopped"))
            fail("VM is still stopping");
    } else if (!eq(cmd, "create") && !eq(cmd, "get"))
        fail("Unknown command. Run grafton help");
    if (probe)
        ready(id, vm);
    if (machine) {
        J *detail = json_object_new_object();
        add(detail, "vm", json_object_get(vm));
        if (probe)
            add(detail, "ready", json_object_new_boolean(true));
        puts(encode(detail));
        json_object_put(detail);
    } else {
        printf("%s • %s%s • %s • %d CPU • %lld MiB\n", name,
               json_object_get_string(get(vm, "state")), probe ? " • ready" : "",
               json_object_get_string(get(vm, "image")), json_object_get_int(get(vm, "cpus")),
               (long long)json_object_get_int64(get(vm, "memoryBytes")) / 1048576);
        if (probe)
            printf("Open with grafton shell %s\n", name);
    }
    json_object_put(vm);
}
