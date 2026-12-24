# Qbix U Webserver

The Qbix PHP webserver ported to [U](https://ulanguage.org). 119 source files, 25,680 lines. Ships as a single Cosmopolitan binary with bundled compiler — accepts new `.php`, `.safe`, and `.u` files at runtime.

## Architecture

Two-track port:

- **Transpiled modules** (94 files) — mechanically converted from PHP by `php-to-u.js`. Re-transpile any time the PHP source changes.
- **Hand-ported core** (25 files) — rewritten in U using native primitives: `+C` for concurrency, `Net.poll()` for evented I/O, `-E` for sandboxing, C FFI for compression and zip.

## Repo layout

```
webserver/          .u source (hand-ported + transpiled, all checked in)
transpiler/         php-to-u.js transpiler and its dependencies
php-source/         git submodule → Qbix/webserver-3.0 PHP source
vendor/             vendored u2c compiler and tcc binaries
tests/              end-to-end test suite (node)
.github/workflows/  CI: tests, transpile drift check, lint
transpile.sh        re-transpile PHP source to U
```

## Quick start

```bash
git clone --recurse-submodules <repo-url>
node tests/test-suite.js       # run tests (works without submodule too)
```

Tests that depend on the PHP source are skipped when the submodule isn't initialized.

## Re-transpiling from PHP

When the PHP webserver source changes:

```bash
git submodule update --remote php-source
./transpile.sh
node tests/test-suite.js
git add webserver/ && git commit -m "Re-transpile from PHP"
```

To check for drift in CI without writing files: `./transpile.sh --check`

## Capability bridges

| PHP | U | Notes |
|-----|---|-------|
| `pcntl_fork` | `+C` / `Task.spawn_clone()` | Structured concurrency |
| `stream_select` | `Net.poll()` | Native evented I/O |
| `stream_socket_server` | `Net.listen()` | HTTP/SMTP/XMPP/WS |
| `eval()` / `include` | `-E` sandbox | Capability-limited |
| `ZipArchive` | `zip.u` (C FFI) | Full minizip wrapper |
| `gzencode` / `zlib` | C FFI compression | gzip, zlib, raw deflate |

## Vendored binaries

Place `u2c` and `tcc` in `vendor/` for self-contained operation. See `vendor/README.md` for platform builds. Without them, `compat.u` falls back to remote compilation.

## Live reload

The `compat.u` runtime watches for new files dropped into the server's document root:

- `.php` → transpiled to U via `php-to-u.js`, compiled to native via `u2c` + `tcc`, loaded
- `.safe` → SafeScript compiled to U, then same pipeline
- `.u` → compiled directly via `u2c` + `tcc`, loaded

No server restart required.
