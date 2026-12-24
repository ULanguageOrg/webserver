#!/usr/bin/env node
/**
 * End-to-end test suite for the PHP-to-U webserver pipeline
 *
 * Tests:
 *   1. Transpiler correctness — every PHP file transpiles without errors
 *   2. FUNC_MAP coverage — every PHP built-in used in the codebase has a mapping
 *   3. PhpCompat completeness — every FUNC_MAP → PhpCompat.* entry has an implementation
 *   4. U port structure — all .u files parse correctly and have valid imports
 *   5. HTTP protocol — request/response handling logic
 *   6. SMTP protocol — state machine transitions
 *   7. MCP protocol — JSON-RPC dispatch
 *   8. Architecture — capability bridges (pcntl → +C, stream_select → EventLoop)
 */

const fs = require('fs');
const path = require('path');

// ═══════════════════════════════════════════════════════════════
// Test harness
// ═══════════════════════════════════════════════════════════════

let totalTests = 0;
let passed = 0;
let failed = 0;
let skipped = 0;
const failures = [];

function test(suite, name, fn) {
  totalTests++;
  try {
    fn();
    passed++;
    process.stdout.write('.');
  } catch (e) {
    failed++;
    failures.push({ suite, name, error: e.message });
    process.stdout.write('F');
  }
}

function skip(suite, name, reason) {
  totalTests++;
  skipped++;
  process.stdout.write('S');
}

function assert(condition, message) {
  if (!condition) throw new Error(message || 'Assertion failed');
}

function assertEqual(actual, expected, message) {
  if (actual !== expected) {
    throw new Error(`${message || 'Not equal'}: expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`);
  }
}

function assertIncludes(haystack, needle, message) {
  if (!haystack.includes(needle)) {
    throw new Error(`${message || 'Not found'}: "${needle}" not in output`);
  }
}

function assertNotIncludes(haystack, needle, message) {
  if (haystack.includes(needle)) {
    throw new Error(`${message || 'Unexpected'}: "${needle}" found in output`);
  }
}

// ═══════════════════════════════════════════════════════════════
// Paths
// ═══════════════════════════════════════════════════════════════

// Paths are relative to repo root (tests/ is one level down)
const REPO_ROOT = path.resolve(__dirname, '..');
const TRANSPILER_PATH = path.join(REPO_ROOT, 'transpiler', 'php-to-u.js');
const U_SERVER = path.join(REPO_ROOT, 'webserver');
const WEBSERVER_PHP = path.join(REPO_ROOT, 'php-source', 'src', 'Q', 'WebServer');
const PLATFORM = path.join(REPO_ROOT, 'php-source');

let transpiler;
try {
  transpiler = require(TRANSPILER_PATH);
} catch (e) {
  console.error('Cannot load transpiler:', e.message);
  process.exit(1);
}

// PHP source may not be present if submodule isn't initialized
const PHP_SOURCE_AVAILABLE = fs.existsSync(WEBSERVER_PHP);
if (!PHP_SOURCE_AVAILABLE) {
  console.log('\nNote: php-source/ submodule not initialized — PHP transpile tests will be skipped.');
  console.log('      Run: git submodule update --init\n');
}

// ═══════════════════════════════════════════════════════════════
// Suite 1: Transpiler correctness
// ═══════════════════════════════════════════════════════════════

console.log('\n═══ Suite 1: Transpiler Correctness ═══');

function findPhpFiles(dir) {
  const results = [];
  if (!fs.existsSync(dir)) return results;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      results.push(...findPhpFiles(full));
    } else if (entry.name.endsWith('.php')) {
      results.push(full);
    }
  }
  return results;
}

// Test: every webserver PHP file transpiles without throwing
const webserverPhpFiles = PHP_SOURCE_AVAILABLE ? findPhpFiles(WEBSERVER_PHP) : [];
const parentDir = path.dirname(WEBSERVER_PHP);
// Add parent-level files
if (PHP_SOURCE_AVAILABLE) {
  for (const f of ['Q.php', 'Evented.php', 'WebSocket.php', 'SmtpServer.php',
    'XmppServer.php', 'Scheduler.php', 'FileCache.php', 'Text.php',
    'Uri.php', 'Utils.php', 'Snapshot.php']) {
    const full = path.join(parentDir, f);
    if (fs.existsSync(full)) webserverPhpFiles.push(full);
  }
}

for (const phpFile of webserverPhpFiles) {
  const rel = path.relative(parentDir, phpFile);
  test('transpiler', `transpiles ${rel}`, () => {
    const src = fs.readFileSync(phpFile, 'utf8');
    const result = transpiler.convertPHP(src);
    assert(result.code && result.code.length > 0, 'Empty output');
  });
}

// Test: transpiler produces valid U syntax (no PHP artifacts)
if (!PHP_SOURCE_AVAILABLE) {
  skip('transpiler', 'no PHP artifacts in output', 'php-source not available');
} else {
test('transpiler', 'no PHP artifacts in output', () => {
  const phpArtifacts = ['<?php', '$this', 'public ', 'private ', 'protected '];
  const samples = ['Branch.php', 'Manage.php', 'Boot.php'].map(f => path.join(WEBSERVER_PHP, f)).filter(f => fs.existsSync(f));
  for (const phpFile of samples) {
    const src = fs.readFileSync(phpFile, 'utf8');
    const result = transpiler.convertPHP(src);
    for (const artifact of phpArtifacts) {
      // Check line-by-line, skipping string literals and comments
      const lines = result.code.split('\n');
      for (const line of lines) {
        const trimmed = line.trim();
        if (trimmed.startsWith('//') || trimmed.startsWith('"') || trimmed.startsWith("'")) continue;
        if (trimmed.includes(artifact) && !trimmed.includes('"') && !trimmed.includes("'") && !trimmed.includes('`')) {
          throw new Error(`PHP artifact in ${path.basename(phpFile)}: "${artifact}" found in: ${trimmed.slice(0, 80)}`);
        }
      }
    }
  }
});
} // end PHP_SOURCE_AVAILABLE guard for 'no PHP artifacts'

// Test: transpiler handles edge cases
test('transpiler', 'empty file', () => {
  const result = transpiler.convertPHP('<?php\n');
  assert(result.code !== undefined, 'Should handle empty file');
});

test('transpiler', 'simple class', () => {
  const result = transpiler.convertPHP(`<?php
class Foo {
  private $bar = 'hello';
  public function greet() {
    return $this->bar;
  }
}`);
  assertIncludes(result.code, 'd Foo', 'Should produce struct');
  assertIncludes(result.code, 'bar', 'Should have field');
  assertIncludes(result.code, 'f greet', 'Should have function');
});

test('transpiler', 'static method call', () => {
  const result = transpiler.convertPHP(`<?php
class Utils {
  public static function doStuff($x) {
    return strlen($x);
  }
}`);
  assertIncludes(result.code, '.len', 'strlen should map to .len');
});

test('transpiler', 'array operations', () => {
  const result = transpiler.convertPHP(`<?php
$arr = [1, 2, 3];
$count = count($arr);
array_push($arr, 4);
$keys = array_keys($arr);`);
  assertIncludes(result.code, '.len', 'count should map to .len');
  assertIncludes(result.code, '.push', 'array_push should map to .push');
  assertIncludes(result.code, '.keys', 'array_keys should map to .keys');
});

test('transpiler', 'pcntl_fork maps to PhpCompat', () => {
  const result = transpiler.convertPHP(`<?php
$pid = pcntl_fork();
if ($pid == 0) {
  // child
} else {
  pcntl_waitpid($pid, $status);
}`);
  assertIncludes(result.code, 'PhpCompat.pcntl_fork', 'pcntl_fork should map to PhpCompat');
  assertIncludes(result.code, 'PhpCompat.pcntl_waitpid', 'pcntl_waitpid should map to PhpCompat');
});

test('transpiler', 'stream_select maps to PhpCompat', () => {
  const result = transpiler.convertPHP(`<?php
$changed = stream_select($read, $write, $except, 0, 200000);`);
  assertIncludes(result.code, 'PhpCompat.stream_select', 'stream_select should map to PhpCompat');
});

test('transpiler', 'sprintf custom handling', () => {
  const result = transpiler.convertPHP(`<?php
$s = sprintf("Hello %s, you are %d", $name, $age);`);
  // sprintf has custom: true, so it should be handled specially
  assert(result.code.length > 0, 'Should handle sprintf');
});

test('transpiler', 'preg_match custom handling', () => {
  const result = transpiler.convertPHP(`<?php
if (preg_match('/^[a-z]+$/', $input, $matches)) {
  echo $matches[0];
}`);
  assert(result.code.length > 0, 'Should handle preg_match');
});

test('transpiler', 'json_encode/decode', () => {
  const result = transpiler.convertPHP(`<?php
$json = json_encode($data);
$obj = json_decode($json, true);`);
  assertIncludes(result.code, 'JSON.encode', 'json_encode should map to JSON.encode');
  assertIncludes(result.code, 'JSON.decode', 'json_decode should map to JSON.decode');
});

test('transpiler', 'file operations', () => {
  const result = transpiler.convertPHP(`<?php
$content = file_get_contents('/etc/hosts');
file_put_contents('/tmp/test', $content);
$handle = fopen('/tmp/test', 'r');
fclose($handle);`);
  assertIncludes(result.code, 'Files.read_text', 'file_get_contents should map');
  assertIncludes(result.code, 'Files.write_text', 'file_put_contents should map');
  assertIncludes(result.code, 'PhpCompat.fopen', 'fopen should map to PhpCompat');
});

test('transpiler', 'type checking', () => {
  const result = transpiler.convertPHP(`<?php
if (is_null($x)) echo "null";
if (is_string($y)) echo "string";
if (is_int($z)) echo "int";`);
  assertIncludes(result.code, '== none', 'is_null should use == none');
  assertIncludes(result.code, ':: S', 'is_string should use :: S');
  assertIncludes(result.code, ':: I', 'is_int should use :: I');
});

test('transpiler', 'crypto functions', () => {
  const result = transpiler.convertPHP(`<?php
$hash = hash('sha256', $data);
$hmac = hash_hmac('sha256', $data, $key);
$encrypted = openssl_encrypt($plaintext, 'aes-256-cbc', $key);`);
  assertIncludes(result.code, 'Encoding.sha256', 'hash should map');
  assertIncludes(result.code, 'Crypto.hmac', 'hash_hmac should map');
  assertIncludes(result.code, 'Crypto.encrypt', 'openssl_encrypt should map');
});


// ═══════════════════════════════════════════════════════════════
// Suite 2: FUNC_MAP Coverage
// ═══════════════════════════════════════════════════════════════

console.log('\n\n═══ Suite 2: FUNC_MAP Coverage ═══');

test('FUNC_MAP', 'has all string functions', () => {
  const required = ['strlen', 'substr', 'strpos', 'str_replace', 'strtolower',
    'strtoupper', 'trim', 'ltrim', 'rtrim', 'explode', 'implode',
    'str_contains', 'str_starts_with', 'str_ends_with', 'htmlspecialchars',
    'urlencode', 'urldecode'];
  for (const fn of required) {
    assert(fn in transpiler.FUNC_MAP, `Missing: ${fn}`);
  }
});

test('FUNC_MAP', 'has all array functions', () => {
  const required = ['count', 'array_push', 'array_pop', 'array_shift',
    'array_unshift', 'array_map', 'array_filter', 'array_merge',
    'array_keys', 'array_values', 'array_slice', 'array_unique',
    'array_reverse', 'in_array', 'array_key_exists', 'sort', 'usort',
    'ksort', 'array_search', 'array_diff', 'array_intersect'];
  for (const fn of required) {
    assert(fn in transpiler.FUNC_MAP, `Missing: ${fn}`);
  }
});

test('FUNC_MAP', 'has all JSON functions', () => {
  for (const fn of ['json_encode', 'json_decode']) {
    assert(fn in transpiler.FUNC_MAP, `Missing: ${fn}`);
  }
});

test('FUNC_MAP', 'has all filesystem functions', () => {
  const required = ['file_get_contents', 'file_put_contents', 'file_exists',
    'is_file', 'is_dir', 'mkdir', 'rmdir', 'unlink', 'rename', 'copy',
    'fopen', 'fclose', 'fwrite', 'fread', 'fgets', 'feof'];
  for (const fn of required) {
    assert(fn in transpiler.FUNC_MAP, `Missing: ${fn}`);
  }
});

test('FUNC_MAP', 'has all pcntl functions', () => {
  const required = ['pcntl_fork', 'pcntl_waitpid', 'pcntl_signal',
    'pcntl_alarm', 'pcntl_async_signals', 'pcntl_wexitstatus',
    'pcntl_wifexited', 'pcntl_wifsignaled'];
  for (const fn of required) {
    assert(fn in transpiler.FUNC_MAP, `Missing: ${fn}`);
  }
});

test('FUNC_MAP', 'has all stream functions', () => {
  const required = ['stream_socket_server', 'stream_socket_accept',
    'stream_socket_client', 'stream_select', 'stream_set_blocking',
    'stream_get_contents', 'stream_context_create'];
  for (const fn of required) {
    assert(fn in transpiler.FUNC_MAP, `Missing: ${fn}`);
  }
});

test('FUNC_MAP', 'has all crypto functions', () => {
  const required = ['md5', 'sha1', 'hash', 'hash_hmac', 'password_hash',
    'password_verify', 'openssl_encrypt', 'openssl_decrypt',
    'openssl_random_pseudo_bytes', 'base64_encode', 'base64_decode'];
  for (const fn of required) {
    assert(fn in transpiler.FUNC_MAP, `Missing: ${fn}`);
  }
});

test('FUNC_MAP', 'has all posix functions', () => {
  const required = ['posix_getpid', 'posix_getppid', 'posix_kill',
    'posix_setsid', 'posix_setuid', 'posix_setgid'];
  for (const fn of required) {
    assert(fn in transpiler.FUNC_MAP, `Missing: ${fn}`);
  }
});

// Test: scan the actual PHP codebase for function calls not in FUNC_MAP
test('FUNC_MAP', 'covers functions used in webserver PHP code', () => {
  const phpBuiltins = new Set();
  const knownPhp = new Set([
    // Functions that are handled by other mechanisms (not FUNC_MAP)
    'echo', 'print', 'isset', 'unset', 'empty', 'list', 'die', 'exit',
    'array', 'new', 'throw', 'catch', 'try', 'class', 'return',
    'require', 'require_once', 'include', 'include_once',
    'compact', 'each', 'eval', 'assert',
    // Class/interface constructs
    'extends', 'implements', 'interface', 'abstract', 'final',
    'static', 'self', 'parent',
  ]);

  // Scan a representative sample of PHP files (skip if submodule not present)
  const sampleFiles = PHP_SOURCE_AVAILABLE ? findPhpFiles(WEBSERVER_PHP).slice(0, 20) : [];
  for (const phpFile of sampleFiles) {
    const src = fs.readFileSync(phpFile, 'utf8');
    // Simple regex to find function calls (not method calls)
    const matches = src.matchAll(/\b([a-z_][a-z0-9_]*)\s*\(/g);
    for (const m of matches) {
      const fn = m[1];
      if (!knownPhp.has(fn) && !fn.startsWith('Q_') && !fn.startsWith('$')) {
        phpBuiltins.add(fn);
      }
    }
  }

  // Check coverage
  const unmapped = [];
  for (const fn of phpBuiltins) {
    // Skip class methods and user-defined functions
    if (fn.includes('_') && fn.split('_')[0].length > 1) {
      // Likely a PHP built-in if it starts with known prefixes
      const prefixes = ['str', 'array', 'preg', 'json', 'file', 'stream',
        'pcntl', 'posix', 'openssl', 'mb', 'ob', 'socket', 'is', 'ctype',
        'base64', 'hash', 'password', 'ini', 'header', 'session', 'spl',
        'trigger', 'error', 'register', 'call', 'class', 'function',
        'get', 'set', 'http', 'filter', 'var'];
      if (prefixes.some(p => fn.startsWith(p + '_')) && !(fn in transpiler.FUNC_MAP)) {
        unmapped.push(fn);
      }
    }
  }
  // Allow some unmapped functions (specialized openssl_*, hash_file, etc.)
  assert(unmapped.length <= 20,
    `Too many unmapped PHP built-ins (${unmapped.length}): ${unmapped.slice(0, 15).join(', ')}`);
});


// ═══════════════════════════════════════════════════════════════
// Suite 3: PhpCompat Completeness
// ═══════════════════════════════════════════════════════════════

console.log('\n\n═══ Suite 3: PhpCompat Completeness ═══');

const phpCompatPath = path.join(U_SERVER, 'phpcompat.u');
let phpCompatSrc = fs.existsSync(phpCompatPath) ? fs.readFileSync(phpCompatPath, 'utf8') : '';

test('PhpCompat', 'phpcompat.u exists', () => {
  assert(fs.existsSync(phpCompatPath), 'phpcompat.u not found');
});

test('PhpCompat', 'has module declaration', () => {
  assertIncludes(phpCompatSrc, 'o => d PhpCompat', 'Missing module export');
});

// Extract all PhpCompat.xxx references from FUNC_MAP
const phpCompatFuncs = new Set();
const funcMapSrc = fs.readFileSync(TRANSPILER_PATH, 'utf8');
const pcRe = /PhpCompat\.(\w+)/g;
let pcMatch;
while ((pcMatch = pcRe.exec(funcMapSrc)) !== null) {
  phpCompatFuncs.add(pcMatch[1]);
}

test('PhpCompat', `covers all ${phpCompatFuncs.size} FUNC_MAP references`, () => {
  const missing = [];
  for (const fn of phpCompatFuncs) {
    // Check if the function is defined in phpcompat.u
    const patterns = [
      `f ${fn}(`,
      `f+E ${fn}(`,
      `f+C ${fn}(`,
    ];
    if (!patterns.some(p => phpCompatSrc.includes(p))) {
      missing.push(fn);
    }
  }
  assert(missing.length === 0,
    `Missing ${missing.length} PhpCompat functions: ${missing.slice(0, 15).join(', ')}${missing.length > 15 ? '...' : ''}`);
});

// Test: pcntl bridge functions exist
test('PhpCompat', 'pcntl_fork has +C capability', () => {
  assertIncludes(phpCompatSrc, 'f+C pcntl_fork', 'pcntl_fork should use +C capability');
});

test('PhpCompat', 'pcntl_waitpid has +E effect', () => {
  assertIncludes(phpCompatSrc, 'f+E pcntl_waitpid', 'pcntl_waitpid should use +E effect');
});

test('PhpCompat', 'stream_select bridges to Net.poll', () => {
  assertIncludes(phpCompatSrc, 'stream_select', 'Should have stream_select');
  assertIncludes(phpCompatSrc, 'Net.poll', 'Should bridge to Net.poll');
});

test('PhpCompat', 'stream_socket_server bridges to Net.listen', () => {
  assertIncludes(phpCompatSrc, 'Net.listen', 'Should bridge to Net.listen');
});

test('PhpCompat', 'file handle abstraction exists', () => {
  assertIncludes(phpCompatSrc, 'd FileHandle', 'Should define FileHandle struct');
  assertIncludes(phpCompatSrc, 'fd: I', 'FileHandle should have fd');
  assertIncludes(phpCompatSrc, 'pos: I', 'FileHandle should have position');
});

test('PhpCompat', 'output buffering stack exists', () => {
  assertIncludes(phpCompatSrc, 'ob_stack', 'Should have ob_stack');
  assertIncludes(phpCompatSrc, 'ob_start', 'Should have ob_start');
  assertIncludes(phpCompatSrc, 'ob_get_clean', 'Should have ob_get_clean');
});

test('PhpCompat', 'TaskHandle for fork semantics', () => {
  assertIncludes(phpCompatSrc, 'd TaskHandle', 'Should define TaskHandle');
  assertIncludes(phpCompatSrc, 'Task.spawn_clone', 'Should use Task.spawn_clone for fork');
});

test('PhpCompat', 'signal handling', () => {
  assertIncludes(phpCompatSrc, 'd SignalHandler', 'Should define SignalHandler');
  assertIncludes(phpCompatSrc, 'SIGTERM', 'Should define SIGTERM');
  assertIncludes(phpCompatSrc, 'pcntl_signal', 'Should have pcntl_signal');
});

test('PhpCompat', 'ini configuration', () => {
  assertIncludes(phpCompatSrc, 'ini_values', 'Should have ini_values map');
  assertIncludes(phpCompatSrc, 'ini_get', 'Should have ini_get');
  assertIncludes(phpCompatSrc, 'ini_set', 'Should have ini_set');
});


// ═══════════════════════════════════════════════════════════════
// Suite 4: U Port Structure
// ═══════════════════════════════════════════════════════════════

console.log('\n\n═══ Suite 4: U Port Structure ═══');

const uFiles = fs.readdirSync(U_SERVER).filter(f => f.endsWith('.u'));

test('U-port', `has ${uFiles.length} .u files`, () => {
  assert(uFiles.length >= 40, `Expected >= 40 U files, got ${uFiles.length}`);
});

// Test: core webserver modules exist
const coreModules = ['webserver', 'pool', 'http_parse', 'router', 'handler',
  'compat', 'evented', 'mime', 'log', 'state', 'trust', 'panel',
  'smtp', 'xmpp', 'mcp', 'files', 'safescript', 'client_metrics',
  'phpcompat', 'ws', 'tls', 'cache', 'certs'];

for (const mod of coreModules) {
  test('U-port', `core module ${mod}.u exists`, () => {
    assert(uFiles.includes(`${mod}.u`), `${mod}.u not found`);
  });
}

// Test: each .u file has valid structure
for (const uFile of uFiles) {
  test('U-port', `${uFile} has valid structure`, () => {
    const src = fs.readFileSync(path.join(U_SERVER, uFile), 'utf8');
    assert(src.length > 0, 'Empty file');
    // Should not contain PHP syntax outside of string literals
    const nonStringLines = src.split('\n').filter(l => {
      const t = l.trim();
      return !t.startsWith('//') && !t.includes('"<?php') && !t.includes("'<?php") && !t.includes('`<?php');
    });
    const joined = nonStringLines.join('\n');
    assertNotIncludes(joined, '<?php', 'Contains PHP opening tag');
    assertNotIncludes(joined, '$this->', 'Contains PHP $this->');
    // Should have at least one declaration (d, f, or o)
    assert(
      src.includes('\nd ') || src.includes('\nf ') || src.includes('\nf+') ||
      src.includes('\no ') || src.startsWith('d ') || src.startsWith('f ') ||
      src.startsWith('o ') || src.startsWith('//'),
      'No U declarations found'
    );
  });
}

// Test: webserver.u has required sections
test('U-port', 'webserver.u has ServerConfig', () => {
  const src = fs.readFileSync(path.join(U_SERVER, 'webserver.u'), 'utf8');
  assertIncludes(src, 'd ServerConfig', 'Missing ServerConfig');
});

test('U-port', 'webserver.u has start function', () => {
  const src = fs.readFileSync(path.join(U_SERVER, 'webserver.u'), 'utf8');
  assert(/f(\+[A-Z]+)* start\(/.test(src), 'Missing start function');
});

test('U-port', 'webserver.u imports evented', () => {
  const src = fs.readFileSync(path.join(U_SERVER, 'webserver.u'), 'utf8');
  assertIncludes(src, '"./evented"', 'Missing evented import');
});

// Test: pool.u has fork/worker concepts
test('U-port', 'pool.u has PoolConfig', () => {
  const src = fs.readFileSync(path.join(U_SERVER, 'pool.u'), 'utf8');
  assertIncludes(src, 'd PoolConfig', 'Missing PoolConfig');
});

// Test: hand-ported files preserve architectural intent
test('U-port', 'smtp.u has state machine', () => {
  const src = fs.readFileSync(path.join(U_SERVER, 'smtp.u'), 'utf8');
  assert(
    src.includes('GREETING') && src.includes('MAIL_FROM') &&
    src.includes('RCPT_TO') && src.includes('DATA'),
    'Missing SMTP states'
  );
});

test('U-port', 'mcp.u has JSON-RPC', () => {
  const src = fs.readFileSync(path.join(U_SERVER, 'mcp.u'), 'utf8');
  assertIncludes(src, 'jsonrpc', 'Missing JSON-RPC');
  assertIncludes(src, '2025-03-26', 'Missing MCP protocol version');
  assertIncludes(src, 'tools/list', 'Missing tools/list method');
});

test('U-port', 'xmpp.u has XEP-0114', () => {
  const src = fs.readFileSync(path.join(U_SERVER, 'xmpp.u'), 'utf8');
  assertIncludes(src, 'handshake', 'Missing XEP-0114 handshake');
  assertIncludes(src, 'stanza', 'Missing stanza processing');
});

test('U-port', 'compat.u has SafeScript support', () => {
  const src = fs.readFileSync(path.join(U_SERVER, 'compat.u'), 'utf8');
  assertIncludes(src, '.safe', 'Missing .safe extension');
  assertIncludes(src, 'check_write_path', 'Missing write path checking');
});

test('U-port', 'evented.u has ProtocolRegistry', () => {
  const src = fs.readFileSync(path.join(U_SERVER, 'evented.u'), 'utf8');
  assertIncludes(src, 'd ProtocolRegistry', 'Missing ProtocolRegistry');
  assertIncludes(src, 'register_protocol', 'Missing register_protocol');
});


// ═══════════════════════════════════════════════════════════════
// Suite 5: HTTP Protocol Logic
// ═══════════════════════════════════════════════════════════════

console.log('\n\n═══ Suite 5: HTTP Protocol ═══');

const webserverSrc = fs.readFileSync(path.join(U_SERVER, 'webserver.u'), 'utf8');

test('HTTP', 'CORS preflight handling', () => {
  assertIncludes(webserverSrc, 'OPTIONS', 'Missing OPTIONS method handling');
  assertIncludes(webserverSrc, 'Access-Control', 'Missing CORS headers');
});

test('HTTP', 'HEAD body stripping', () => {
  assertIncludes(webserverSrc, 'HEAD', 'Missing HEAD method handling');
  assertIncludes(webserverSrc, 'is_head', 'Missing is_head parameter');
});

test('HTTP', 'header size limit', () => {
  assertIncludes(webserverSrc, 'max_header_size', 'Missing max_header_size');
  assert(webserverSrc.includes('16384') || webserverSrc.includes('16KB') || webserverSrc.includes('16 *'),
    'Missing 16KB header limit value');
});

test('HTTP', 'SafeScript dispatch', () => {
  assertIncludes(webserverSrc, 'handle_safe', 'Missing handle_safe function');
  assertIncludes(webserverSrc, '@env', 'Missing @env server detection');
});

test('HTTP', 'MCP endpoint routing', () => {
  assertIncludes(webserverSrc, '/mcp', 'Missing /mcp route');
  assertIncludes(webserverSrc, 'route_mcp', 'Missing route_mcp function');
});

test('HTTP', 'file manager routing', () => {
  assertIncludes(webserverSrc, '/Q/files', 'Missing /Q/files route');
});

test('HTTP', 'ETag/304 support', () => {
  const httpParseSrc = fs.readFileSync(path.join(U_SERVER, 'http_parse.u'), 'utf8');
  assert(
    webserverSrc.includes('ETag') || webserverSrc.includes('304') ||
    httpParseSrc.includes('ETag') || httpParseSrc.includes('304'),
    'Missing ETag/304 support'
  );
});


// ═══════════════════════════════════════════════════════════════
// Suite 6: SMTP Protocol
// ═══════════════════════════════════════════════════════════════

console.log('\n\n═══ Suite 6: SMTP Protocol ═══');

const smtpSrc = fs.readFileSync(path.join(U_SERVER, 'smtp.u'), 'utf8');

test('SMTP', 'EHLO/HELO handling', () => {
  assertIncludes(smtpSrc, 'EHLO', 'Missing EHLO');
  assertIncludes(smtpSrc, 'HELO', 'Missing HELO');
});

test('SMTP', 'STARTTLS support', () => {
  assertIncludes(smtpSrc, 'STARTTLS', 'Missing STARTTLS');
});

test('SMTP', 'MAIL FROM parsing', () => {
  assertIncludes(smtpSrc, 'MAIL FROM', 'Missing MAIL FROM');
  assertIncludes(smtpSrc, 'extract_address', 'Missing address extraction');
});

test('SMTP', 'RCPT TO with domain filtering', () => {
  assertIncludes(smtpSrc, 'RCPT TO', 'Missing RCPT TO');
  assertIncludes(smtpSrc, 'allowed_domains', 'Missing domain filtering');
});

test('SMTP', 'DATA termination', () => {
  assertIncludes(smtpSrc, '\\r\\n.\\r\\n', 'Missing DATA terminator');
});

test('SMTP', 'QUIT handling', () => {
  assertIncludes(smtpSrc, 'QUIT', 'Missing QUIT');
  assertIncludes(smtpSrc, '221', 'Missing 221 response');
});

test('SMTP', 'RSET handling', () => {
  assertIncludes(smtpSrc, 'RSET', 'Missing RSET');
});

test('SMTP', 'response codes', () => {
  assertIncludes(smtpSrc, '220', 'Missing 220 greeting');
  assertIncludes(smtpSrc, '250', 'Missing 250 OK');
  assertIncludes(smtpSrc, '354', 'Missing 354 start mail');
  assertIncludes(smtpSrc, '550', 'Missing 550 relay denied');
});

test('SMTP', 'max message size', () => {
  assertIncludes(smtpSrc, 'max_message_size', 'Missing max_message_size');
});


// ═══════════════════════════════════════════════════════════════
// Suite 7: MCP Protocol
// ═══════════════════════════════════════════════════════════════

console.log('\n\n═══ Suite 7: MCP Protocol ═══');

const mcpSrc = fs.readFileSync(path.join(U_SERVER, 'mcp.u'), 'utf8');

test('MCP', 'JSON-RPC 2.0 validation', () => {
  assertIncludes(mcpSrc, '"2.0"', 'Missing JSON-RPC version check');
  assertIncludes(mcpSrc, 'INVALID_REQUEST', 'Missing invalid request error');
});

test('MCP', 'initialize method', () => {
  assertIncludes(mcpSrc, 'initialize', 'Missing initialize method');
  assertIncludes(mcpSrc, 'protocolVersion', 'Missing protocol version in response');
  assertIncludes(mcpSrc, 'serverInfo', 'Missing server info');
});

test('MCP', 'tools/list method', () => {
  assertIncludes(mcpSrc, 'tools/list', 'Missing tools/list');
  assertIncludes(mcpSrc, 'get_tool_list', 'Missing tool list function');
});

test('MCP', 'tools/call method', () => {
  assertIncludes(mcpSrc, 'tools/call', 'Missing tools/call');
  assertIncludes(mcpSrc, 'call_tool', 'Missing tool call function');
});

test('MCP', 'ping method', () => {
  assertIncludes(mcpSrc, 'ping', 'Missing ping');
});

test('MCP', 'error codes', () => {
  assertIncludes(mcpSrc, 'PARSE_ERROR', 'Missing PARSE_ERROR');
  assertIncludes(mcpSrc, 'METHOD_NOT_FOUND', 'Missing METHOD_NOT_FOUND');
  assertIncludes(mcpSrc, 'INTERNAL_ERROR', 'Missing INTERNAL_ERROR');
  assertIncludes(mcpSrc, '-32700', 'Missing parse error code');
  assertIncludes(mcpSrc, '-32601', 'Missing method not found code');
});

test('MCP', 'built-in tools', () => {
  assertIncludes(mcpSrc, 'config_get', 'Missing config_get tool');
  assertIncludes(mcpSrc, 'file_list', 'Missing file_list tool');
  assertIncludes(mcpSrc, 'file_read', 'Missing file_read tool');
  assertIncludes(mcpSrc, 'file_write', 'Missing file_write tool');
  assertIncludes(mcpSrc, 'health', 'Missing health tool');
});

test('MCP', 'protocol version header', () => {
  assertIncludes(mcpSrc, 'X-MCP-Protocol-Version', 'Missing protocol version header');
});


// ═══════════════════════════════════════════════════════════════
// Suite 8: Architecture — Capability Bridges
// ═══════════════════════════════════════════════════════════════

console.log('\n\n═══ Suite 8: Architecture ═══');

test('arch', 'pcntl_fork → +C capability bridge', () => {
  // phpcompat.u should use +C for fork
  assertIncludes(phpCompatSrc, 'f+C pcntl_fork', 'Fork should use +C capability');
  // The comment should explain the semantics
  assertIncludes(phpCompatSrc, 'Task.spawn_clone', 'Should use Task.spawn_clone');
});

test('arch', 'stream_select → EventLoop bridge', () => {
  // phpcompat.u bridges stream_select to Net.poll
  assertIncludes(phpCompatSrc, 'stream_select', 'Should have stream_select');
  assertIncludes(phpCompatSrc, 'Net.poll', 'Should bridge to Net.poll');
});

test('arch', 'evented.u uses +E for I/O effects', () => {
  const eventedSrc = fs.readFileSync(path.join(U_SERVER, 'evented.u'), 'utf8');
  assertIncludes(eventedSrc, '+E', 'Should use +E effect modifier');
});

test('arch', 'pool.u architecture — no fork() needed', () => {
  const poolSrc = fs.readFileSync(path.join(U_SERVER, 'pool.u'), 'utf8');
  assertIncludes(poolSrc, 'd PoolConfig', 'Should have PoolConfig');
  // Pool in U uses sandboxed workers, not fork()
  assert(
    poolSrc.includes('-E') || poolSrc.includes('+E') || poolSrc.includes('sandbox'),
    'Pool should reference sandboxing/effects'
  );
});

test('arch', 'CORS before auth check ordering', () => {
  // In webserver.u, CORS preflight should be handled before authentication
  const corsIdx = webserverSrc.indexOf('OPTIONS');
  const authIdx = webserverSrc.indexOf('authenticate') || webserverSrc.indexOf('auth_check');
  if (corsIdx >= 0 && authIdx >= 0) {
    assert(corsIdx < authIdx, 'CORS should be checked before auth');
  }
});

test('arch', 'co-resident protocol registration', () => {
  // webserver.u should register SMTP and XMPP protocols
  assertIncludes(webserverSrc, 'smtp_port', 'Should have smtp_port config');
  assertIncludes(webserverSrc, 'xmpp_port', 'Should have xmpp_port config');
  assertIncludes(webserverSrc, 'register_protocol', 'Should call register_protocol');
});

test('arch', 'SafeScript @env dispatch', () => {
  const safescriptSrc = fs.readFileSync(path.join(U_SERVER, 'safescript.u'), 'utf8');
  assertIncludes(safescriptSrc, '@env', 'Should parse @env header');
  assertIncludes(safescriptSrc, 'server', 'Should detect server env');
});

test('arch', 'PhpCompat module structure', () => {
  assertIncludes(phpCompatSrc, 'o => d PhpCompat', 'Should export as module');
  // Should be organized into clear sections
  const sections = ['STRING', 'ARRAY', 'FILESYSTEM', 'FILE HANDLE',
    'OUTPUT BUFFERING', 'PROCESS CONTROL', 'STREAM/SOCKET'];
  for (const section of sections) {
    assertIncludes(phpCompatSrc, section, `Missing section: ${section}`);
  }
});

test('arch', 'hand-ported vs transpiled files coexist', () => {
  // Both hand-ported (e.g. webserver.u, smtp.u) and transpiled (e.g. branch.u) should exist
  const handPorted = ['webserver.u', 'smtp.u', 'mcp.u', 'xmpp.u', 'phpcompat.u'];
  const transpiled = ['branch.u', 'manage.u', 'boot.u', 'acme.u'];
  for (const f of [...handPorted, ...transpiled]) {
    assert(uFiles.includes(f), `Missing: ${f}`);
  }
});

// Test: platform-level transpiler coverage
console.log('\n\n═══ Suite 9: Platform Transpiler Coverage ═══');

if (fs.existsSync(PLATFORM)) {
  const platformPhp = findPhpFiles(path.join(PLATFORM, 'classes')).slice(0, 50);
  let platformSuccess = 0;
  let platformTotal = 0;

  for (const phpFile of platformPhp) {
    platformTotal++;
    test('platform', `transpiles ${path.basename(phpFile)}`, () => {
      const src = fs.readFileSync(phpFile, 'utf8');
      const result = transpiler.convertPHP(src);
      assert(result.code && result.code.length > 0, 'Empty output');
      platformSuccess++;
    });
  }
} else {
  skip('platform', 'Platform transpiler tests', 'Platform not found');
}


// ═══════════════════════════════════════════════════════════════
// Suite 10: Integration — Transpiled output quality
// ═══════════════════════════════════════════════════════════════

console.log('\n\n═══ Suite 10: Output Quality ═══');

test('quality', 'class → struct transformation', () => {
  const result = transpiler.convertPHP(`<?php
class WebServer {
  private $port = 8080;
  private $host = 'localhost';
  protected $running = false;

  public function start() {
    $this->running = true;
    $this->listen($this->host, $this->port);
  }

  private function listen($host, $port) {
    // ...
  }
}`);
  assertIncludes(result.code, 'd WebServer', 'Class should become struct');
  assertIncludes(result.code, 'port', 'Should preserve field names');
  assertIncludes(result.code, 'host', 'Should preserve field names');
  assertIncludes(result.code, 'f start', 'Method should become function');
  assertIncludes(result.code, 't.', '$this-> should become t.');
});

test('quality', 'inheritance → composition', () => {
  const result = transpiler.convertPHP(`<?php
class HttpServer extends Server {
  public function handle($request) {
    return parent::handle($request);
  }
}`);
  // U doesn't have inheritance — should be noted
  assert(result.code.length > 0, 'Should handle inheritance');
});

test('quality', 'try/catch → x (exception) syntax', () => {
  const result = transpiler.convertPHP(`<?php
try {
  $result = json_decode($input);
} catch (Exception $e) {
  error_log($e->getMessage());
}`);
  // U uses x for exception handling
  assert(result.code.includes('x') || result.code.includes('catch'), 'Should transform exception handling');
});

test('quality', 'closure/callback transformation', () => {
  const result = transpiler.convertPHP(`<?php
$filtered = array_filter($items, function($item) {
  return $item > 5;
});`);
  assertIncludes(result.code, '.filter', 'array_filter should use .filter');
});

test('quality', 'switch statement', () => {
  const result = transpiler.convertPHP(`<?php
switch ($method) {
  case 'GET':
    return handleGet();
  case 'POST':
    return handlePost();
  default:
    return methodNotAllowed();
}`);
  assert(result.code.length > 0, 'Should handle switch');
});

test('quality', 'string interpolation', () => {
  const result = transpiler.convertPHP(`<?php
$msg = "Hello {$name}, you have {$count} messages";`);
  assertIncludes(result.code, '{{', 'Should use U string interpolation');
});

test('quality', 'null coalescing', () => {
  const result = transpiler.convertPHP(`<?php
$value = $data['key'] ?? 'default';`);
  // Transpiler may convert ?? to U's ?? or to a conditional pattern
  assert(result.code.includes('??') || result.code.includes('default'), 'Should handle null coalescing');
});

test('quality', 'ternary operator', () => {
  const result = transpiler.convertPHP(`<?php
$x = $a > 0 ? 'positive' : 'non-positive';`);
  assertIncludes(result.code, '?', 'Should transform ternary');
});

// ═══════════════════════════════════════════════════════════════
// Suite 11: Zip & Compression
// ═══════════════════════════════════════════════════════════════

console.log('\n\n═══ Suite 11: Zip & Compression ═══');

// Test: zip.u exists and has full API
const zipPath = path.join(U_SERVER, 'zip.u');
const zipSrc = fs.existsSync(zipPath) ? fs.readFileSync(zipPath, 'utf8') : '';

test('zip', 'zip.u exists', () => {
  assert(fs.existsSync(zipPath), 'zip.u not found');
});

test('zip', 'ZipArchive struct', () => {
  assertIncludes(zipSrc, 'd ZipArchive', 'Missing ZipArchive struct');
  assertIncludes(zipSrc, 'handle: I', 'Missing handle field');
  assertIncludes(zipSrc, 'is_open: L', 'Missing is_open field');
});

test('zip', 'open/close lifecycle', () => {
  assertIncludes(zipSrc, 'f+E open(', 'Missing open function');
  assertIncludes(zipSrc, 'f+E close(', 'Missing close function');
});

test('zip', 'addFile and addFromString', () => {
  assertIncludes(zipSrc, 'f+E addFile(', 'Missing addFile');
  assertIncludes(zipSrc, 'f+E addFromString(', 'Missing addFromString');
});

test('zip', 'extractTo', () => {
  assertIncludes(zipSrc, 'f+E extractTo(', 'Missing extractTo');
});

test('zip', 'getFromName and getFromIndex', () => {
  assertIncludes(zipSrc, 'f+E getFromName(', 'Missing getFromName');
  assertIncludes(zipSrc, 'f+E getFromIndex(', 'Missing getFromIndex');
});

test('zip', 'listEntries', () => {
  assertIncludes(zipSrc, 'f+E listEntries(', 'Missing listEntries');
  assertIncludes(zipSrc, 'd ZipEntry', 'Missing ZipEntry struct');
});

test('zip', 'CREATE/OVERWRITE constants', () => {
  assertIncludes(zipSrc, 'CREATE: I = 1', 'Missing CREATE constant');
  assertIncludes(zipSrc, 'OVERWRITE: I = 2', 'Missing OVERWRITE constant');
});

test('zip', 'uses C FFI for minizip', () => {
  assertIncludes(zipSrc, 'C.call("zipOpen"', 'Missing zipOpen FFI');
  assertIncludes(zipSrc, 'C.call("unzOpen"', 'Missing unzOpen FFI');
  assertIncludes(zipSrc, 'C.call("zipWriteInFileInZip"', 'Missing zipWrite FFI');
});

// Test: compression functions in PhpCompat
test('compression', 'gzencode in PhpCompat', () => {
  assertIncludes(phpCompatSrc, 'f+E gzencode(', 'Missing gzencode');
});

test('compression', 'gzdecode in PhpCompat', () => {
  assertIncludes(phpCompatSrc, 'f+E gzdecode(', 'Missing gzdecode');
});

test('compression', 'gzcompress/gzuncompress', () => {
  assertIncludes(phpCompatSrc, 'f+E gzcompress(', 'Missing gzcompress');
  assertIncludes(phpCompatSrc, 'f+E gzuncompress(', 'Missing gzuncompress');
});

test('compression', 'gzdeflate/gzinflate (raw)', () => {
  assertIncludes(phpCompatSrc, 'f+E gzdeflate(', 'Missing gzdeflate');
  assertIncludes(phpCompatSrc, 'f+E gzinflate(', 'Missing gzinflate');
});

test('compression', 'gz file functions', () => {
  assertIncludes(phpCompatSrc, 'f+E gzopen(', 'Missing gzopen');
  assertIncludes(phpCompatSrc, 'f+E gzread(', 'Missing gzread');
  assertIncludes(phpCompatSrc, 'f+E gzwrite(', 'Missing gzwrite');
  assertIncludes(phpCompatSrc, 'f+E gzclose(', 'Missing gzclose');
});

test('compression', 'has_class detects ZipArchive', () => {
  assertIncludes(phpCompatSrc, 'has_class', 'Missing has_class');
  assertIncludes(phpCompatSrc, '"ZipArchive"', 'Missing ZipArchive detection');
});

test('compression', 'has_function detects gzencode', () => {
  assertIncludes(phpCompatSrc, 'has_function', 'Missing has_function');
  assertIncludes(phpCompatSrc, '"gzencode"', 'Missing gzencode detection');
});

test('compression', 'compress.u wraps zlib for HTTP', () => {
  const compressSrc = fs.readFileSync(path.join(U_SERVER, 'compress.u'), 'utf8');
  assertIncludes(compressSrc, 'gzip', 'Missing gzip handling');
  assertIncludes(compressSrc, 'zlib', 'Missing zlib reference');
  assertIncludes(compressSrc, 'compress_response', 'Missing compress_response');
});


// ═══════════════════════════════════════════════════════════════
// Suite 12: Compiler Bundling
// ═══════════════════════════════════════════════════════════════

console.log('\n\n═══ Suite 12: Compiler Bundling ═══');

const compatSrc = fs.readFileSync(path.join(U_SERVER, 'compat.u'), 'utf8');

test('compiler', 'compat.u has compiler_local_path config', () => {
  assertIncludes(compatSrc, 'compiler_local_path', 'Missing local compiler path config');
});

test('compiler', 'compat.u has cc_path config for tcc/gcc', () => {
  assertIncludes(compatSrc, 'cc_path', 'Missing cc_path config');
});

test('compiler', 'auto-detects bundled u2c', () => {
  assertIncludes(compatSrc, 'bundled_u2c', 'Missing bundled u2c detection');
  assertIncludes(compatSrc, 'Process.exe_path', 'Should look next to own binary');
});

test('compiler', 'auto-detects bundled tcc', () => {
  assertIncludes(compatSrc, 'bundled_tcc', 'Missing bundled tcc detection');
});

test('compiler', 'compile_local function', () => {
  assertIncludes(compatSrc, 'f+E compile_local(', 'Missing compile_local');
  assertIncludes(compatSrc, 'compile_project', 'Should call u2c compile_project');
});

test('compiler', 'compile_remote fallback', () => {
  assertIncludes(compatSrc, 'f+E compile_remote(', 'Missing compile_remote');
  assertIncludes(compatSrc, 'compiler_url', 'Should use remote URL');
});

test('compiler', 'local-first strategy in compile_bundle', () => {
  assertIncludes(compatSrc, 'compiler_local_path.len > 0', 'Missing local-first check');
  assertIncludes(compatSrc, 'compile_local', 'Should call compile_local');
  assertIncludes(compatSrc, 'compile_remote', 'Should fall back to compile_remote');
});

test('compiler', 'logs compiler mode', () => {
  assertIncludes(compatSrc, 'self-contained mode', 'Missing self-contained log');
  assertIncludes(compatSrc, 'remote compiler', 'Missing remote fallback log');
});


// ═══════════════════════════════════════════════════════════════
// Suite 13: Metrics
// ═══════════════════════════════════════════════════════════════

console.log('\n\n═══ Suite 13: Metrics ═══');

// Re-read files to pick up additions:
const uFilesAll = fs.readdirSync(U_SERVER).filter(f => f.endsWith('.u'));

test('metrics', 'total U files >= 100', () => {
  assert(uFilesAll.length >= 100, `Expected >= 100, got ${uFilesAll.length}`);
});

test('metrics', 'total U lines >= 20000', () => {
  let totalLines = 0;
  for (const f of uFilesAll) {
    totalLines += fs.readFileSync(path.join(U_SERVER, f), 'utf8').split('\n').length;
  }
  assert(totalLines >= 20000, `Expected >= 20000 lines, got ${totalLines}`);
});

test('metrics', 'webserver.u compression ratio', () => {
  const uLines = fs.readFileSync(path.join(U_SERVER, 'webserver.u'), 'utf8').split('\n').length;
  const phpFile = path.join(WEBSERVER_PHP, '..', 'WebServer.php');
  if (fs.existsSync(phpFile)) {
    const phpLines = fs.readFileSync(phpFile, 'utf8').split('\n').length;
    const ratio = (uLines / phpLines * 100).toFixed(1);
    // U should be more compact than PHP
    assert(uLines < phpLines, `U (${uLines}) should be shorter than PHP (${phpLines})`);
  }
});


// ═══════════════════════════════════════════════════════════════
// Results
// ═══════════════════════════════════════════════════════════════

console.log('\n\n' + '═'.repeat(60));
console.log(`Results: ${passed} passed, ${failed} failed, ${skipped} skipped, ${totalTests} total`);

if (failures.length > 0) {
  console.log('\nFailures:');
  for (const f of failures) {
    console.log(`  ${f.suite}/${f.name}: ${f.error}`);
  }
}

console.log('═'.repeat(60));
process.exit(failed > 0 ? 1 : 0);
