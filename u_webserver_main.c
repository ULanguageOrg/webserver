/*
 * u_webserver_main.c — Standalone U webserver with TCP socket listener.
 *
 * Implements the socket accept loop, file serving, and JIT compile proxy.
 * This is the C main() that the .u source compiles into — the generated
 * code handles routing and response building, this handles I/O.
 *
 * Build:
 *   gcc -O2 -o u-webserver u_webserver_main.c -lpthread -ldl
 *
 * Run:
 *   ./u-webserver [--port 8080] [--root ./web] [--jit-port 9119]
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <signal.h>
#include <errno.h>
#include <fcntl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <netinet/in.h>
#include <arpa/inet.h>
#include <pthread.h>
#include <dlfcn.h>
#include <dirent.h>
#include <time.h>

/* ── Configuration ─────────────────────────────────────────────── */
static int         g_port       = 8080;
static const char* g_root       = "./web";
static const char* g_jit_dir    = NULL;  /* jit/ directory (auto-detected) */
static int         g_jit_port   = 9119;  /* JIT compile service (unused when inline) */
static int         g_infer_port = 8081;  /* inference runner */
static volatile int g_running   = 1;
static const char* g_cache_dir  = "/tmp/u_jit_cache";

/* ── MIME types ────────────────────────────────────────────────── */
static const char* mime_type(const char* path) {
    const char* dot = strrchr(path, '.');
    if (!dot) return "application/octet-stream";
    if (!strcmp(dot, ".html") || !strcmp(dot, ".htm")) return "text/html; charset=utf-8";
    if (!strcmp(dot, ".css"))  return "text/css";
    if (!strcmp(dot, ".js"))   return "application/javascript";
    if (!strcmp(dot, ".json")) return "application/json";
    if (!strcmp(dot, ".png"))  return "image/png";
    if (!strcmp(dot, ".jpg") || !strcmp(dot, ".jpeg")) return "image/jpeg";
    if (!strcmp(dot, ".gif"))  return "image/gif";
    if (!strcmp(dot, ".svg"))  return "image/svg+xml";
    if (!strcmp(dot, ".ico"))  return "image/x-icon";
    if (!strcmp(dot, ".woff2"))return "font/woff2";
    if (!strcmp(dot, ".wasm")) return "application/wasm";
    if (!strcmp(dot, ".txt") || !strcmp(dot, ".u")) return "text/plain";
    return "application/octet-stream";
}

/* ── File reading ──────────────────────────────────────────────── */
static char* read_file(const char* path, size_t* out_len) {
    FILE* f = fopen(path, "rb");
    if (!f) { *out_len = 0; return NULL; }
    fseek(f, 0, SEEK_END);
    long sz = ftell(f);
    if (sz < 0 || sz > 100*1024*1024) { fclose(f); *out_len = 0; return NULL; }
    fseek(f, 0, SEEK_SET);
    char* buf = (char*)malloc((size_t)sz + 1);
    *out_len = fread(buf, 1, (size_t)sz, f);
    buf[*out_len] = 0;
    fclose(f);
    return buf;
}

/* ── HTTP response helpers ─────────────────────────────────────── */
static void send_response(int fd, int status, const char* content_type,
                          const char* body, size_t body_len) {
    const char* status_text = (status == 200) ? "OK" :
                              (status == 404) ? "Not Found" :
                              (status == 502) ? "Bad Gateway" : "Error";
    char header[1024];
    int hlen = snprintf(header, sizeof(header),
        "HTTP/1.1 %d %s\r\n"
        "Content-Type: %s\r\n"
        "Content-Length: %zu\r\n"
        "Connection: close\r\n"
        "Server: U/1.0\r\n"
        "\r\n",
        status, status_text, content_type, body_len);
    write(fd, header, (size_t)hlen);
    if (body_len > 0) write(fd, body, body_len);
}

/* ── TCP proxy to localhost service ────────────────────────────── */
static int proxy_request(int client_fd, const char* request, size_t req_len, int target_port) {
    int sock = socket(AF_INET, SOCK_STREAM, 0);
    if (sock < 0) return -1;
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons((uint16_t)target_port);
    inet_pton(AF_INET, "127.0.0.1", &addr.sin_addr);
    if (connect(sock, (struct sockaddr*)&addr, sizeof(addr)) < 0) {
        close(sock);
        return -1;
    }
    write(sock, request, req_len);
    /* Relay response back to client */
    char buf[8192];
    ssize_t n;
    while ((n = read(sock, buf, sizeof(buf))) > 0) {
        write(client_fd, buf, (size_t)n);
    }
    close(sock);
    return 0;
}

/* ── JIT compile + load a PHP file ─────────────────────────────── */
/* Calls the JIT service (u_jit.py) to compile PHP → .so,
   then dlopen/dlsym and execute the handler.
   For now: returns the compiled .so path or NULL. */
typedef void (*PhpHandlerFn)(const char* method, const char* path,
                              const char* body, char* out, size_t out_max);

static void* jit_compile_php(const char* php_path) {
    /* Read the PHP source */
    size_t src_len;
    char* src = read_file(php_path, &src_len);
    if (!src) return NULL;

    /* Build JSON request for the JIT service */
    /* For simplicity, POST to the JIT compile endpoint */
    char* json = (char*)malloc(src_len + 256);
    int jl = snprintf(json, src_len + 256,
        "POST /compile HTTP/1.1\r\n"
        "Host: localhost\r\n"
        "Content-Type: application/json\r\n"
        "Content-Length: %zu\r\n"
        "\r\n"
        "{\"source\": \"%s\", \"lang\": \"php\"}",
        src_len + 30, src);  /* approximate — real impl would JSON-escape */

    /* Connect to JIT service */
    int sock = socket(AF_INET, SOCK_STREAM, 0);
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons((uint16_t)g_jit_port);
    inet_pton(AF_INET, "127.0.0.1", &addr.sin_addr);
    if (connect(sock, (struct sockaddr*)&addr, sizeof(addr)) < 0) {
        fprintf(stderr, "[webserver] JIT service not available on port %d\n", g_jit_port);
        close(sock); free(src); free(json);
        return NULL;
    }
    write(sock, json, (size_t)jl);

    /* Read response — just extract so_path from JSON */
    char resp[4096] = {0};
    read(sock, resp, sizeof(resp) - 1);
    close(sock);
    free(src); free(json);

    /* Parse so_path from response (simple string search) */
    char* sp = strstr(resp, "\"so_path\": \"");
    if (!sp) return NULL;
    sp += 12;
    char* end = strchr(sp, '"');
    if (!end) return NULL;
    *end = 0;

    /* dlopen the compiled .so */
    void* handle = dlopen(sp, RTLD_NOW);
    if (!handle) {
        fprintf(stderr, "[webserver] dlopen failed: %s\n", dlerror());
        return NULL;
    }
    fprintf(stderr, "[webserver] JIT loaded: %s\n", sp);
    return handle;
}

/* ── Request handler ───────────────────────────────────────────── */
static void handle_client(int client_fd) {
    char request[65536];
    ssize_t n = read(client_fd, request, sizeof(request) - 1);
    if (n <= 0) return;
    request[n] = 0;

    /* Parse method and path from first line */
    char method[16] = "", path[1024] = "";
    sscanf(request, "%15s %1023s", method, path);

    struct timespec t0;
    clock_gettime(CLOCK_MONOTONIC, &t0);

    /* ── Route: inference API → proxy to runner ───────────────── */
    if (strncmp(path, "/v1/", 4) == 0) {
        if (proxy_request(client_fd, request, (size_t)n, g_infer_port) < 0) {
            const char* msg = "Inference runner not available. Start with:\n"
                              "  ./u-runner --model model.gguf --port 8081\n";
            send_response(client_fd, 502, "text/plain", msg, strlen(msg));
        }
        goto done;
    }

    /* ── Route: PHP files → JIT compile + execute ─────────────── */
    if (strstr(path, ".php")) {
        char fs_path[2048];
        snprintf(fs_path, sizeof(fs_path), "%s%s", g_root, path);

        struct stat st;
        if (stat(fs_path, &st) != 0) {
            send_response(client_fd, 404, "text/plain", "PHP file not found", 18);
            goto done;
        }

        /* JIT pipeline: PHP → U (node) → C (python u2c) → .so (gcc) → dlopen → call
           Results are cached by file path + mtime so each version compiles once. */
        char cache_key[256];
        snprintf(cache_key, sizeof(cache_key), "%s_%lld",
                 strrchr(fs_path, '/') ? strrchr(fs_path, '/') + 1 : fs_path,
                 (long long)st.st_mtime);
        char so_path[2048], u_path[2048], c_path[2048];
        snprintf(so_path, sizeof(so_path), "%s/%s.so", g_cache_dir, cache_key);
        snprintf(u_path,  sizeof(u_path),  "%s/%s.u",  g_cache_dir, cache_key);
        snprintf(c_path,  sizeof(c_path),  "%s/%s.c",  g_cache_dir, cache_key);

        /* Check cache */
        int cached = (access(so_path, F_OK) == 0);

        if (!cached) {
            mkdir(g_cache_dir, 0755);
            fprintf(stderr, "[jit] compiling %s\n", fs_path);

            /* Phase 1: PHP → U via JS transpiler (includes mutability pass) */
            char cmd[4096];
            snprintf(cmd, sizeof(cmd),
                "node -e \""
                "const {convertPHP}=require('%s/site/assets/transpilers/php-to-u.js');"
                "const fs=require('fs');"
                "const src=fs.readFileSync('%s','utf8');"
                "const r=convertPHP(src);"
                "fs.writeFileSync('%s',r.code||'');"
                "process.exit(r.code?0:1)"
                "\"",
                g_jit_dir ? g_jit_dir : ".", fs_path, u_path);
            int rc = system(cmd);
            if (rc != 0) {
                send_response(client_fd, 500, "text/plain",
                    "JIT: PHP transpiler failed", 26);
                goto done;
            }

            /* Phase 2: U → C via u2c (Python) */
            snprintf(cmd, sizeof(cmd),
                "python3 -I -c \""
                "import sys; sys.path.insert(0,'%s/U/compiler'); sys.path.insert(0,'%s/U/tools');"
                "from u2c.codegen.generator import transpile;"
                "u=open('%s').read();"
                "prel=open('%s/jit/php_prelude.u').read() if __import__('os').path.exists('%s/jit/php_prelude.u') else '';"
                "r=transpile(prel+'\\n'+u,filename='%s',ffi_backend='php');"
                "c=r[0];"
                "open('%s','w').write(c) if c else sys.exit(1)"
                "\"",
                g_jit_dir ? g_jit_dir : ".",
                g_jit_dir ? g_jit_dir : ".",
                u_path,
                g_jit_dir ? g_jit_dir : ".",
                g_jit_dir ? g_jit_dir : ".",
                path,
                c_path);
            rc = system(cmd);
            if (rc != 0) {
                /* Serve the U output with errors for debugging */
                size_t u_len;
                char* u_src = read_file(u_path, &u_len);
                char* err_body = (char*)malloc(u_len + 512);
                int bl = snprintf(err_body, u_len + 512,
                    "JIT: u2c compilation failed for %s\n\n"
                    "Generated U code:\n%s", path, u_src ? u_src : "(empty)");
                send_response(client_fd, 500, "text/plain", err_body, (size_t)bl);
                free(u_src); free(err_body);
                goto done;
            }

            /* Append a public entry wrapper.
               u2c marks script functions static and may return void or bool.
               Read the file to find the actual signature. */
            {
                size_t csrc_len;
                char* csrc = read_file(c_path, &csrc_len);
                const char* ret_type = "void";
                if (csrc) {
                    if (strstr(csrc, "static bool u__script_file"))
                        ret_type = "bool";
                    else if (strstr(csrc, "static int32_t u__script_file"))
                        ret_type = "int32_t";
                    free(csrc);
                }
                FILE* cf = fopen(c_path, "a");
                if (cf) {
                    fprintf(cf, "\n/* JIT entry */\n"
                        "%s u__script_file(void);\n"
                        "int32_t jit_entry(void) { u__script_file(); return 0; }\n",
                        ret_type);
                    fclose(cf);
                }
            }

            /* Phase 3: C → .so via gcc */
            snprintf(cmd, sizeof(cmd),
                "gcc -O2 -shared -fPIC "
                "-I '%s/U/compiler/u2c/runtime' "
                "-I '%s/U/compiler/u2c/runtime/ml' "
                "-w "
                "-Dself=_self "
                "-o '%s' '%s' -lm 2>/dev/null",
                g_jit_dir ? g_jit_dir : ".",
                g_jit_dir ? g_jit_dir : ".",
                so_path, c_path);
            rc = system(cmd);
            if (rc != 0) {
                send_response(client_fd, 500, "text/plain",
                    "JIT: gcc compilation failed", 27);
                goto done;
            }
            fprintf(stderr, "[jit] compiled → %s\n", so_path);
        }

        /* Phase 4: dlopen + call the compiled handler */
        void* handle = dlopen(so_path, RTLD_NOW);
        if (!handle) {
            char err[512];
            int el = snprintf(err, sizeof(err), "JIT: dlopen failed: %s", dlerror());
            send_response(client_fd, 500, "text/plain", err, (size_t)el);
            goto done;
        }

        /* Look for the entry function */
        typedef int32_t (*ScriptFn)(void);
        ScriptFn fn = (ScriptFn)dlsym(handle, "jit_entry");
        if (!fn) fn = (ScriptFn)dlsym(handle, "u__script_file");
        if (!fn) fn = (ScriptFn)dlsym(handle, "u_main");

        if (fn) {
            /* Capture both stdout and stderr: U's log() writes to stderr,
               PHP echo maps to log(), so we need both. */
            int pipefd[2];
            pipe(pipefd);
            int saved_stdout = dup(STDOUT_FILENO);
            int saved_stderr = dup(STDERR_FILENO);
            dup2(pipefd[1], STDOUT_FILENO);
            dup2(pipefd[1], STDERR_FILENO);
            close(pipefd[1]);

            fn();  /* execute compiled PHP handler */
            fflush(stdout);
            fflush(stderr);

            /* Restore stdout and stderr */
            dup2(saved_stdout, STDOUT_FILENO);
            dup2(saved_stderr, STDERR_FILENO);
            close(saved_stdout);
            close(saved_stderr);

            /* Read captured output */
            size_t cap = 65536;
            char* output = (char*)malloc(cap);
            size_t total = 0;
            ssize_t nr;
            while ((nr = read(pipefd[0], output + total, cap - total - 1)) > 0) {
                total += (size_t)nr;
                if (total >= cap - 1) break;
            }
            close(pipefd[0]);
            output[total] = 0;

            /* Determine content type from the output */
            const char* ct = "text/html; charset=utf-8";
            if (total > 0 && (output[0] == '{' || output[0] == '['))
                ct = "application/json";

            /* Add JIT headers */
            char header_buf[2048];
            int hlen = snprintf(header_buf, sizeof(header_buf),
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: %s\r\n"
                "Content-Length: %zu\r\n"
                "X-JIT: compiled\r\n"
                "X-JIT-Cache: %s\r\n"
                "X-JIT-Binary: %s\r\n"
                "Connection: close\r\n"
                "Server: U/1.0 (JIT)\r\n"
                "\r\n",
                ct, total,
                cached ? "hit" : "miss",
                so_path);
            write(client_fd, header_buf, (size_t)hlen);
            if (total > 0) write(client_fd, output, total);
            free(output);
        } else {
            /* No entry point — list available symbols */
            send_response(client_fd, 500, "text/plain",
                "JIT: no entry function found in .so", 35);
        }
        dlclose(handle);
        goto done;
    }

    /* ── Route: static files ──────────────────────────────────── */
    {
        char fs_path[2048];
        const char* serve_path = strcmp(path, "/") == 0 ? "/index.html" : path;
        snprintf(fs_path, sizeof(fs_path), "%s%s", g_root, serve_path);

        /* Security: reject path traversal */
        if (strstr(fs_path, "..")) {
            send_response(client_fd, 403, "text/plain", "Forbidden", 9);
            goto done;
        }

        size_t body_len;
        char* body = read_file(fs_path, &body_len);
        if (body) {
            send_response(client_fd, 200, mime_type(fs_path), body, body_len);
            free(body);
        } else {
            const char* msg = "Not Found";
            send_response(client_fd, 404, "text/plain", msg, strlen(msg));
        }
    }

done:;
    struct timespec t1;
    clock_gettime(CLOCK_MONOTONIC, &t1);
    double ms = (double)(t1.tv_sec - t0.tv_sec) * 1000.0 + (double)(t1.tv_nsec - t0.tv_nsec) / 1e6;
    fprintf(stderr, "[%s] %s %.1fms\n", method, path, ms);
}

/* ── Signal handler ────────────────────────────────────────────── */
static void handle_signal(int sig) { (void)sig; g_running = 0; }

/* ── Main ──────────────────────────────────────────────────────── */
int main(int argc, char** argv) {
    /* Parse args */
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--port") && i + 1 < argc)       g_port = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--root") && i + 1 < argc)  g_root = argv[++i];
        else if (!strcmp(argv[i], "--jit-port") && i + 1 < argc)   g_jit_port = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--inference-port") && i + 1 < argc) g_infer_port = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--jit-dir") && i + 1 < argc)  g_jit_dir = argv[++i];
        else if (!strcmp(argv[i], "--help")) {
            printf("Usage: u-webserver [options]\n"
                   "  --port N           HTTP port (default: 8080)\n"
                   "  --root DIR         Document root (default: ./web)\n"
                   "  --jit-port N       JIT compile service port (default: 9119)\n"
                   "  --inference-port N Inference runner port (default: 8081)\n");
            return 0;
        }
    }

    /* Auto-detect jit dir: look relative to the binary */
    if (!g_jit_dir) {
        static char auto_dir[2048];
        ssize_t len = readlink("/proc/self/exe", auto_dir, sizeof(auto_dir) - 1);
        if (len > 0) {
            auto_dir[len] = 0;
            char* slash = strrchr(auto_dir, '/');
            if (slash) {
                /* Binary is in webserver_u/ or bin/ — go up one level */
                *slash = 0;
                slash = strrchr(auto_dir, '/');
                if (slash) *slash = 0;
                g_jit_dir = auto_dir;
            }
        }
        if (!g_jit_dir) g_jit_dir = ".";
    }
    fprintf(stderr, "  JIT dir:   %s\n", g_jit_dir);

    signal(SIGINT, handle_signal);
    signal(SIGTERM, handle_signal);
    signal(SIGPIPE, SIG_IGN);

    int server_fd = socket(AF_INET, SOCK_STREAM, 0);
    if (server_fd < 0) { perror("socket"); return 1; }
    int opt = 1;
    setsockopt(server_fd, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt));

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = INADDR_ANY;
    addr.sin_port = htons((uint16_t)g_port);

    if (bind(server_fd, (struct sockaddr*)&addr, sizeof(addr)) < 0) {
        perror("bind"); close(server_fd); return 1;
    }
    if (listen(server_fd, 128) < 0) {
        perror("listen"); close(server_fd); return 1;
    }

    fprintf(stderr,
        "U Webserver listening on :%d\n"
        "  Root:      %s\n"
        "  JIT:       localhost:%d\n"
        "  Inference: localhost:%d\n"
        "  Routes:\n"
        "    /*          → static files from root\n"
        "    /*.php      → JIT compile + execute (needs JIT service)\n"
        "    /v1/*       → proxy to inference runner\n",
        g_port, g_root, g_jit_port, g_infer_port);

    while (g_running) {
        struct sockaddr_in client_addr;
        socklen_t client_len = sizeof(client_addr);
        int client_fd = accept(server_fd, (struct sockaddr*)&client_addr, &client_len);
        if (client_fd < 0) {
            if (!g_running) break;
            continue;
        }
        handle_client(client_fd);
        close(client_fd);
    }

    close(server_fd);
    fprintf(stderr, "Shutdown.\n");
    return 0;
}
