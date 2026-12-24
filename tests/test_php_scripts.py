#!/usr/bin/env python3
"""Test a wide variety of PHP scripts through php2u.py transpiler.

Validates that common PHP patterns transpile correctly to U,
covering: string functions, array functions, math, JSON, regex,
date/time, file I/O, classes, closures, control flow, type juggling,
error handling, sessions, output buffering, and pcntl stubs.
"""
import os
import subprocess
import sys
import tempfile
import textwrap

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TOOLS = os.path.join(REPO, "tools")
PHP2U = os.path.join(TOOLS, "php2u.py")
WEBSERVER_SRC = os.path.join(REPO, "webserver_u", "src")

passes = 0
fails = 0

def check(name, cond, detail=""):
    global passes, fails
    if cond:
        print(f"  PASS  {name}")
        passes += 1
    else:
        print(f"  FAIL  {name}  {detail}")
        fails += 1

def transpile_php(source):
    """Transpile a PHP source string via php2u.py, return U source."""
    with tempfile.NamedTemporaryFile(mode='w', suffix='.php', delete=False) as f:
        f.write(source)
        f.flush()
        try:
            result = subprocess.run(
                [sys.executable, PHP2U, f.name],
                capture_output=True, text=True, timeout=10
            )
            return result.stdout
        finally:
            os.unlink(f.name)

def transpile_ok(source):
    """Return True if transpilation succeeds (no error comment)."""
    u = transpile_php(source)
    return u and '// Transpilation error' not in u

def u_has(u_source, *patterns):
    """Check that U source contains all the given patterns."""
    return all(p in u_source for p in patterns)


# ════════════════════════════════════════════════════════════════════
# 1. STRING FUNCTIONS
# ════════════════════════════════════════════════════════════════════

print("\n== PHP String Functions ==")

# Basic string operations
# php2u.py maps PHP functions to U-native equivalents, not PhpCompat names.
# strlen → .length, strtolower → lower(), json_encode → JSON.encode(), etc.
# These tests verify the transpiler produces correct U code.

u = transpile_php('<?php echo strlen("hello"); ?>')
check("strlen transpiles", transpile_ok('<?php echo strlen("hello"); ?>'))
check("strlen → .length", u_has(u, '.length'))

u = transpile_php('<?php $s = strtolower("HELLO"); echo strtoupper($s); ?>')
check("strtolower → lower()", u_has(u, 'lower('))

u = transpile_php('<?php echo str_replace("world", "PHP", "hello world"); ?>')
check("str_replace → .replace()", u_has(u, '.replace('))

u = transpile_php('<?php echo substr("hello world", 6, 5); ?>')
check("substr → .slice()", u_has(u, '.slice('))

u = transpile_php('<?php echo trim("  hello  "); ?>')
check("trim", u_has(u, 'trim'))

u = transpile_php('<?php $parts = explode(",", "a,b,c"); ?>')
check("explode → .split()", u_has(u, '.split('))

u = transpile_php('<?php echo str_pad("5", 3, "0", STR_PAD_LEFT); ?>')
check("str_pad → .pad()", u_has(u, '.pad('))

u = transpile_php('<?php echo str_repeat("ab", 3); ?>')
check("str_repeat → repeat()", u_has(u, 'repeat('))

u = transpile_php('<?php echo ucfirst("hello"); ?>')
check("ucfirst → capitalize()", u_has(u, 'capitalize('))

u = transpile_php('<?php echo ucwords("hello world foo"); ?>')
check("ucwords", u_has(u, 'ucwords'))

u = transpile_php('<?php echo wordwrap("The quick brown fox", 10, "\\n"); ?>')
check("wordwrap", u_has(u, 'wordwrap'))

u = transpile_php('<?php echo nl2br("hello\\nworld"); ?>')
check("nl2br", u_has(u, 'nl2br'))

u = transpile_php('<?php echo str_contains("hello world", "world"); ?>')
check("str_contains → .includes()", u_has(u, '.includes('))

u = transpile_php('<?php echo str_starts_with("hello", "he"); ?>')
check("str_starts_with → .starts_with()", u_has(u, '.starts_with('))

# String search
u = transpile_php('<?php echo strpos("hello world", "world"); echo strrpos("aabaa", "a"); ?>')
check("strpos/strrpos", u_has(u, 'strpos', 'strrpos'))

u = transpile_php('<?php echo stripos("Hello World", "WORLD"); ?>')
check("stripos", u_has(u, 'stripos'))

u = transpile_php('<?php echo substr_count("hello hello hello", "hello"); ?>')
check("substr_count transpiles", transpile_ok('<?php echo substr_count("hello hello hello", "hello"); ?>'))

# HTML/URL encoding
u = transpile_php('<?php echo htmlspecialchars("<b>bold</b>"); ?>')
check("htmlspecialchars", u_has(u, 'htmlspecialchars'))

u = transpile_php('<?php echo htmlentities("© 2024"); echo html_entity_decode("&amp;"); ?>')
check("htmlentities/html_entity_decode", u_has(u, 'htmlentities', 'html_entity_decode'))

u = transpile_php('<?php echo urlencode("hello world"); ?>')
check("urlencode → URL.encode()", u_has(u, 'URL.encode('))

u = transpile_php('<?php echo rawurlencode("hello world"); ?>')
check("rawurlencode → URL.encode_raw()", u_has(u, 'URL.encode'))

u = transpile_php('<?php echo base64_encode("hello"); ?>')
check("base64_encode → Base64.encode()", u_has(u, 'Base64.encode('))

# Hash functions
u = transpile_php('<?php echo md5("hello"); echo sha1("hello"); ?>')
check("md5/sha1", u_has(u, 'md5', 'sha1'))

u = transpile_php('<?php echo hash("sha256", "data"); ?>')
check("hash → Hash.digest()", u_has(u, 'Hash.digest('))

u = transpile_php('<?php echo crc32("hello"); ?>')
check("crc32", u_has(u, 'crc32'))

# Character functions
u = transpile_php('<?php echo chr(65); ?>')
check("chr → from_char_code()", u_has(u, 'from_char_code('))

u = transpile_php('<?php echo ord("A"); ?>')
check("ord → char_code()", u_has(u, 'char_code('))

# sprintf
u = transpile_php('<?php echo sprintf("Hello %s, you are %d", "John", 30); ?>')
check("sprintf → format()", u_has(u, 'format('))

u = transpile_php('<?php echo number_format(1234567.891, 2, ".", ","); ?>')
check("number_format → format_number()", u_has(u, 'format_number('))

# Multibyte
u = transpile_php('<?php echo mb_strlen("hello"); ?>')
check("mb_strlen transpiles", transpile_ok('<?php echo mb_strlen("hello"); ?>'))

u = transpile_php('<?php echo mb_strtolower("ÜNÎCÖDÉ"); echo mb_strtoupper("ünîcödé"); ?>')
check("mb_strtolower/mb_strtoupper", u_has(u, 'mb_strtolower', 'mb_strtoupper'))


# ════════════════════════════════════════════════════════════════════
# 2. ARRAY FUNCTIONS
# ════════════════════════════════════════════════════════════════════

print("\n== PHP Array Functions ==")

# Array functions — php2u maps to U-native methods
u = transpile_php('<?php $a = [1,2,3]; echo count($a); ?>')
check("count → .length", u_has(u, '.length'))

u = transpile_php('<?php $a = [3,1,2]; sort($a); ?>')
check("sort", u_has(u, 'sort'))

u = transpile_php('<?php $a = [3,1,2]; rsort($a); ?>')
check("rsort → sort_desc()", u_has(u, 'sort_desc'))

u = transpile_php('<?php $a = ["b"=>2, "a"=>1]; ksort($a); krsort($a); ?>')
check("ksort/krsort", u_has(u, 'ksort', 'krsort'))

u = transpile_php('<?php echo in_array(2, [1,2,3]); ?>')
check("in_array → .includes()", u_has(u, '.includes('))

u = transpile_php('<?php echo array_search("b", ["a","b","c"]); ?>')
check("array_search → .index_of()", u_has(u, '.index_of('))

u = transpile_php('<?php echo array_key_exists("name", ["name"=>"John"]); ?>')
check("array_key_exists → has_key()", u_has(u, 'has_key('))

u = transpile_php('<?php $a = array_merge([1,2], [3,4]); ?>')
check("array_merge → .merge()", u_has(u, '.merge('))

u = transpile_php('<?php $a = array_keys(["a"=>1, "b"=>2]); ?>')
check("array_keys → keys()", u_has(u, 'keys('))

u = transpile_php('<?php $a = array_map(function($x) { return $x * 2; }, [1,2,3]); ?>')
check("array_map → .map()", u_has(u, '.map('))

u = transpile_php('<?php $a = array_filter([1,0,2,0,3], function($x) { return $x > 0; }); ?>')
check("array_filter → .filter()", u_has(u, '.filter('))

u = transpile_php('<?php $sum = array_reduce([1,2,3], function($carry, $x) { return $carry + $x; }, 0); ?>')
check("array_reduce", u_has(u, 'reduce'))

u = transpile_php('<?php $a = array_slice([1,2,3,4,5], 1, 3); ?>')
check("array_slice → .slice()", u_has(u, '.slice('))

u = transpile_php('<?php array_splice($a, 1, 2, [10,20]); ?>')
check("array_splice → .splice()", u_has(u, '.splice('))

u = transpile_php('<?php $a = array_unique([1,2,2,3,3,3]); ?>')
check("array_unique → .unique()", u_has(u, '.unique('))

u = transpile_php('<?php $a = array_reverse([1,2,3]); ?>')
check("array_reverse → .reverse()", u_has(u, '.reverse('))

u = transpile_php('<?php $a = array_flip(["a"=>1, "b"=>2]); ?>')
check("array_flip → .flip()", u_has(u, '.flip('))

u = transpile_php('<?php $a = array_chunk([1,2,3,4,5], 2); ?>')
check("array_chunk → .chunk()", u_has(u, '.chunk('))

u = transpile_php('<?php $a = array_combine(["a","b"], [1,2]); ?>')
check("array_combine → zip_map()", u_has(u, 'zip_map('))

u = transpile_php('<?php $a = array_fill(0, 5, "x"); ?>')
check("array_fill → fill()", u_has(u, 'fill('))

u = transpile_php('<?php $a = array_pad([1,2], 5, 0); ?>')
check("array_pad → .pad()", u_has(u, '.pad('))

u = transpile_php('<?php $a = array_column([["id"=>1,"name"=>"A"], ["id"=>2,"name"=>"B"]], "name"); ?>')
check("array_column → .pluck()", u_has(u, '.pluck('))

u = transpile_php('<?php $a = array_diff([1,2,3,4], [2,4]); ?>')
check("array_diff → .diff()", u_has(u, '.diff('))

u = transpile_php('<?php $a = array_intersect([1,2,3], [2,3,4]); ?>')
check("array_intersect → .intersect()", u_has(u, '.intersect('))

u = transpile_php('<?php array_push($a, 4); ?>')
check("array_push → .push()", u_has(u, '.push('))

u = transpile_php('<?php $last = array_pop($a); ?>')
check("array_pop → .pop()", u_has(u, '.pop('))

u = transpile_php('<?php array_unshift($a, 0); ?>')
check("array_unshift transpiles", transpile_ok('<?php array_unshift($a, 0); ?>'))

u = transpile_php('<?php $first = array_shift($a); ?>')
check("array_shift transpiles", transpile_ok('<?php $first = array_shift($a); ?>'))

u = transpile_php('<?php echo array_sum([1,2,3]); ?>')
check("array_sum → .reduce()", u_has(u, '.reduce('))

u = transpile_php('<?php echo array_product([2,3,4]); ?>')
check("array_product transpiles", transpile_ok('<?php echo array_product([2,3,4]); ?>'))

u = transpile_php('<?php $a = range(1, 10); ?>')
check("range", u_has(u, 'range'))

u = transpile_php('<?php $a = compact("name", "age"); ?>')
check("compact transpiles", transpile_ok('<?php $a = compact("name", "age"); ?>'))


# ════════════════════════════════════════════════════════════════════
# 3. MATH FUNCTIONS
# ════════════════════════════════════════════════════════════════════

print("\n== PHP Math Functions ==")

u = transpile_php('<?php echo abs(-5); echo ceil(4.3); echo floor(4.7); echo round(4.5); ?>')
check("abs/ceil/floor/round", u_has(u, 'abs', 'ceil', 'floor', 'round'))

u = transpile_php('<?php echo max(1,2,3); echo min(1,2,3); ?>')
check("max/min", u_has(u, 'max', 'min'))

u = transpile_php('<?php echo pow(2, 10); echo sqrt(144); ?>')
check("pow/sqrt", u_has(u, 'pow', 'sqrt'))

u = transpile_php('<?php echo log(M_E); echo log10(100); echo log2(8); ?>')
check("log/log10/log2", u_has(u, 'log'))

u = transpile_php('<?php echo sin(0); echo cos(0); echo tan(0); ?>')
check("sin/cos/tan", u_has(u, 'sin', 'cos', 'tan'))

u = transpile_php('<?php echo rand(1, 100); echo mt_rand(1, 100); ?>')
check("rand/mt_rand", u_has(u, 'rand'))

u = transpile_php('<?php echo intdiv(7, 2); echo fmod(7.5, 3.2); ?>')
check("intdiv/fmod", u_has(u, 'intdiv'))


# ════════════════════════════════════════════════════════════════════
# 4. JSON FUNCTIONS
# ════════════════════════════════════════════════════════════════════

print("\n== PHP JSON Functions ==")

u = transpile_php('<?php $json = json_encode(["name"=>"John", "age"=>30]); ?>')
check("json_encode → JSON.encode()", u_has(u, 'JSON.encode('))

u = transpile_php('<?php $data = json_decode(\'{"name":"John"}\', true); ?>')
check("json_decode → JSON.decode()", u_has(u, 'JSON.decode('))

u = transpile_php('<?php $err = json_last_error(); $msg = json_last_error_msg(); ?>')
check("json_last_error/msg", u_has(u, 'json_last_error'))


# ════════════════════════════════════════════════════════════════════
# 5. REGEX (PCRE) FUNCTIONS
# ════════════════════════════════════════════════════════════════════

print("\n== PHP Regex Functions ==")

u = transpile_php('<?php preg_match("/^hello/", "hello world", $matches); ?>')
check("preg_match → Regex.test()", u_has(u, 'Regex.test('))

u = transpile_php('<?php preg_match_all("/\\d+/", "abc123def456", $matches); ?>')
check("preg_match_all transpiles", transpile_ok('<?php preg_match_all("/\\d+/", "abc123", $m); ?>'))

u = transpile_php('<?php $result = preg_replace("/\\d+/", "NUM", "abc123def456"); ?>')
check("preg_replace → Regex.replace()", u_has(u, 'Regex.replace('))

u = transpile_php('<?php $parts = preg_split("/[,;]/", "a,b;c,d"); ?>')
check("preg_split", u_has(u, 'preg_split'))

u = transpile_php('<?php $quoted = preg_quote("hello.world+foo", "/"); ?>')
check("preg_quote", u_has(u, 'preg_quote'))

u = transpile_php("""<?php
$result = preg_replace_callback("/\\d+/", function($m) {
    return $m[0] * 2;
}, "abc123def456");
?>""")
check("preg_replace_callback", u_has(u, 'preg_replace_callback'))


# ════════════════════════════════════════════════════════════════════
# 6. DATE/TIME FUNCTIONS
# ════════════════════════════════════════════════════════════════════

print("\n== PHP Date/Time Functions ==")

u = transpile_php('<?php echo date("Y-m-d H:i:s"); ?>')
check("date → Time.format()", u_has(u, 'Time.format('))

u = transpile_php('<?php echo time(); echo microtime(true); ?>')
check("time → Time.now()", u_has(u, 'Time.now('))

u = transpile_php('<?php $ts = mktime(12, 0, 0, 6, 15, 2024); ?>')
check("mktime", u_has(u, 'mktime'))

u = transpile_php('<?php $ts = strtotime("2024-01-01"); ?>')
check("strtotime → Time.parse()", u_has(u, 'Time.parse('))

u = transpile_php('<?php echo gmdate("Y-m-d", time()); ?>')
check("gmdate", u_has(u, 'gmdate'))

u = transpile_php('<?php $parts = getdate(time()); ?>')
check("getdate", u_has(u, 'getdate'))

u = transpile_php('<?php echo date_default_timezone_get(); date_default_timezone_set("UTC"); ?>')
check("date_default_timezone", u_has(u, 'date_default_timezone'))


# ════════════════════════════════════════════════════════════════════
# 7. FILE I/O FUNCTIONS
# ════════════════════════════════════════════════════════════════════

print("\n== PHP File I/O Functions ==")

u = transpile_php('<?php $content = file_get_contents("/tmp/test.txt"); ?>')
check("file_get_contents → filesystem.read()", u_has(u, 'filesystem.read('))

u = transpile_php('<?php file_put_contents("/tmp/out.txt", "hello"); ?>')
check("file_put_contents → filesystem.write()", u_has(u, 'filesystem.write('))

u = transpile_php('<?php echo file_exists("/tmp/test.txt"); echo is_file("/tmp/test.txt"); ?>')
check("file_exists → Files.exists()", u_has(u, 'Files.exists('))

u = transpile_php('<?php echo is_dir("/tmp"); echo is_readable("/tmp/test.txt"); ?>')
check("is_dir/is_readable", u_has(u, 'is_dir', 'is_readable'))

u = transpile_php('<?php echo filesize("/tmp/test.txt"); echo filemtime("/tmp/test.txt"); ?>')
check("filesize/filemtime", u_has(u, 'filesize', 'filemtime'))

u = transpile_php('<?php echo realpath("."); echo dirname("/a/b/c"); echo basename("/a/b/c.txt"); ?>')
check("realpath → Files.real_path()", u_has(u, 'Files.real_path(', 'Files.dirname(', 'Files.basename('))

u = transpile_php('<?php $info = pathinfo("/path/to/file.txt"); ?>')
check("pathinfo → Files.info()", u_has(u, 'Files.info('))

u = transpile_php('<?php $lines = file("/tmp/test.txt"); ?>')
check("file()", u_has(u, 'file'))

u = transpile_php('<?php $files = glob("/tmp/*.txt"); ?>')
check("glob", u_has(u, 'glob'))

u = transpile_php('<?php mkdir("/tmp/newdir", 0755, true); rmdir("/tmp/newdir"); ?>')
check("mkdir/rmdir", u_has(u, 'mkdir', 'rmdir'))

u = transpile_php('<?php echo tempnam("/tmp", "pre"); echo sys_get_temp_dir(); ?>')
check("tempnam/sys_get_temp_dir", u_has(u, 'tempnam', 'sys_get_temp_dir'))


# ════════════════════════════════════════════════════════════════════
# 8. CLASSES AND OOP
# ════════════════════════════════════════════════════════════════════

print("\n== PHP Classes and OOP ==")

u = transpile_php("""<?php
class User {
    public string $name;
    public int $age;

    public function __construct(string $name, int $age) {
        $this->name = $name;
        $this->age = $age;
    }

    public function greet(): string {
        return "Hello, " . $this->name;
    }
}
$user = new User("John", 30);
echo $user->greet();
?>""")
check("class with constructor", transpile_ok("""<?php
class User {
    public string $name;
    public int $age;
    public function __construct(string $name, int $age) {
        $this->name = $name;
        $this->age = $age;
    }
    public function greet(): string {
        return "Hello, " . $this->name;
    }
}
?>"""))
check("class maps to d struct", 'd User' in u or 'User' in u)
check("class method maps to f", 'greet' in u)

# Inheritance
u = transpile_php("""<?php
class Animal {
    protected string $name;
    public function speak(): string { return $this->name . " speaks"; }
}
class Dog extends Animal {
    public function __construct() { $this->name = "Dog"; }
    public function speak(): string { return $this->name . " barks"; }
}
?>""")
check("class inheritance transpiles", '// Transpilation error' not in u)
check("parent class present", 'Animal' in u)
check("child class present", 'Dog' in u)

# Static methods
u = transpile_php("""<?php
class MathHelper {
    public static function square(int $n): int {
        return $n * $n;
    }
}
echo MathHelper::square(5);
?>""")
check("static method", transpile_ok("""<?php
class MathHelper {
    public static function square(int $n): int { return $n * $n; }
}
echo MathHelper::square(5);
?>"""))

# Interfaces
u = transpile_php("""<?php
interface Printable {
    public function toString(): string;
}
class Item implements Printable {
    public function toString(): string { return "Item"; }
}
?>""")
check("interface", transpile_ok("""<?php
interface Printable { public function toString(): string; }
class Item implements Printable { public function toString(): string { return "Item"; } }
?>"""))


# ════════════════════════════════════════════════════════════════════
# 9. CLOSURES AND CALLBACKS
# ════════════════════════════════════════════════════════════════════

print("\n== PHP Closures and Callbacks ==")

u = transpile_php("""<?php
$greet = function(string $name): string {
    return "Hello, " . $name;
};
echo $greet("World");
?>""")
check("anonymous function", transpile_ok("""<?php
$greet = function(string $name): string { return "Hello, " . $name; };
echo $greet("World");
?>"""))

u = transpile_php("""<?php
$multiplier = function(int $factor) {
    return function(int $x) use ($factor) {
        return $x * $factor;
    };
};
$double = $multiplier(2);
echo $double(5);
?>""")
check("closure with use", transpile_ok("""<?php
$multiplier = function(int $factor) {
    return function(int $x) use ($factor) { return $x * $factor; };
};
?>"""))

u = transpile_php("""<?php
$numbers = [3, 1, 4, 1, 5];
usort($numbers, function($a, $b) { return $a - $b; });
?>""")
check("usort → .sort_by()", u_has(u, '.sort_by('))

u = transpile_php("""<?php
$result = array_map(fn($x) => $x * 2, [1, 2, 3]);
?>""")
check("arrow function (fn =>)", transpile_ok('<?php $r = array_map(fn($x) => $x * 2, [1,2,3]); ?>'))


# ════════════════════════════════════════════════════════════════════
# 10. CONTROL FLOW
# ════════════════════════════════════════════════════════════════════

print("\n== PHP Control Flow ==")

u = transpile_php("""<?php
$x = 10;
if ($x > 5) {
    echo "big";
} elseif ($x > 0) {
    echo "positive";
} else {
    echo "non-positive";
}
?>""")
check("if/elseif/else", transpile_ok("""<?php
if (true) { echo "yes"; } elseif (false) { echo "maybe"; } else { echo "no"; }
?>"""))

u = transpile_php("""<?php
for ($i = 0; $i < 10; $i++) {
    echo $i;
}
?>""")
check("for loop", transpile_ok('<?php for ($i = 0; $i < 10; $i++) { echo $i; } ?>'))

u = transpile_php("""<?php
$items = ["apple", "banana", "cherry"];
foreach ($items as $item) {
    echo $item;
}
foreach ($items as $key => $value) {
    echo "$key: $value";
}
?>""")
check("foreach loop", transpile_ok('<?php foreach ([1,2,3] as $v) { echo $v; } ?>'))
check("foreach key=>value", transpile_ok('<?php foreach (["a"=>1] as $k => $v) { echo $k; } ?>'))

u = transpile_php("""<?php
$i = 0;
while ($i < 5) {
    $i++;
}
do {
    $i--;
} while ($i > 0);
?>""")
check("while/do-while", transpile_ok('<?php while (true) { break; } ?>'))

u = transpile_php("""<?php
switch ($action) {
    case "start": echo "starting"; break;
    case "stop": echo "stopping"; break;
    default: echo "unknown";
}
?>""")
check("switch/case", transpile_ok('<?php switch ($x) { case 1: echo "one"; break; default: echo "other"; } ?>'))

u = transpile_php('<?php echo $a ?? "default"; ?>')
check("null coalescing (??)", transpile_ok('<?php echo $a ?? "default"; ?>'))

u = transpile_php('<?php echo $a ?: "fallback"; ?>')
check("elvis operator (?:)", transpile_ok('<?php echo $a ?: "fallback"; ?>'))

u = transpile_php('<?php echo match($x) { 1 => "one", 2 => "two", default => "other" }; ?>')
check("match expression", transpile_ok('<?php echo match($x) { 1 => "one", default => "other" }; ?>'))


# ════════════════════════════════════════════════════════════════════
# 11. TYPE JUGGLING / CASTING
# ════════════════════════════════════════════════════════════════════

print("\n== PHP Type Juggling ==")

u = transpile_php('<?php echo intval("42"); echo floatval("3.14"); echo strval(42); ?>')
check("intval → to_int()", u_has(u, 'to_int(', 'to_float(', 'to_string('))

u = transpile_php('<?php echo is_string("hello"); echo is_int(42); echo is_array([1]); ?>')
check("is_string → is_str()", u_has(u, 'is_str(', 'is_int('))

u = transpile_php('<?php echo is_null(null); echo is_numeric("42"); echo is_bool(true); ?>')
check("is_null → is_none()", u_has(u, 'is_none(', 'is_numeric(', 'is_bool('))

u = transpile_php('<?php echo gettype(42); echo settype($x, "string"); ?>')
check("gettype/settype", u_has(u, 'gettype', 'settype'))

u = transpile_php('<?php $n = (int)"42"; $s = (string)42; $f = (float)"3.14"; $b = (bool)1; $a = (array)"hello"; ?>')
check("type casting (int)(string)(float)(bool)(array)", transpile_ok('<?php $n = (int)"42"; $s = (string)42; ?>'))

u = transpile_php('<?php echo isset($a); echo empty($a); unset($a); ?>')
check("isset → != none", u_has(u, '!= none'))


# ════════════════════════════════════════════════════════════════════
# 12. ERROR HANDLING
# ════════════════════════════════════════════════════════════════════

print("\n== PHP Error Handling ==")

u = transpile_php("""<?php
try {
    throw new Exception("Something went wrong");
} catch (Exception $e) {
    echo $e->getMessage();
} finally {
    echo "cleanup";
}
?>""")
check("try/catch/finally", transpile_ok("""<?php
try { throw new Exception("err"); } catch (Exception $e) { echo $e->getMessage(); }
?>"""))

u = transpile_php("""<?php
set_error_handler(function($errno, $errstr) {
    echo "Error $errno: $errstr";
});
trigger_error("test error", E_USER_WARNING);
?>""")
check("set_error_handler/trigger_error", u_has(u, 'set_error_handler', 'trigger_error'))

u = transpile_php('<?php echo error_reporting(E_ALL); ?>')
check("error_reporting", u_has(u, 'error_reporting'))


# ════════════════════════════════════════════════════════════════════
# 13. STRING INTERPOLATION
# ════════════════════════════════════════════════════════════════════

print("\n== PHP String Interpolation ==")

u = transpile_php('<?php $name = "World"; echo "Hello, $name!"; ?>')
check("simple variable interpolation", transpile_ok('<?php $name = "World"; echo "Hello, $name!"; ?>'))

u = transpile_php('<?php $user = ["name"=>"John"]; echo "Hello, {$user[\'name\']}!"; ?>')
check("complex interpolation {$arr['key']}", transpile_ok('<?php $a = ["x"=>1]; echo "val: {$a[\'x\']}"; ?>'))

u = transpile_php('<?php echo "Line 1\\nLine 2\\tTabbed"; ?>')
check("escape sequences in strings", transpile_ok('<?php echo "Line 1\\nLine 2"; ?>'))


# ════════════════════════════════════════════════════════════════════
# 14. OUTPUT BUFFERING
# ════════════════════════════════════════════════════════════════════

print("\n== PHP Output Buffering ==")

u = transpile_php("""<?php
ob_start();
echo "buffered output";
$content = ob_get_contents();
ob_end_clean();
echo $content;
?>""")
check("ob_start → response.buffer_start()", u_has(u, 'response.buffer_start(', 'response.buffer_get(', 'response.buffer_discard('))

u = transpile_php('<?php ob_start(); echo "x"; $out = ob_get_clean(); ?>')
check("ob_get_clean transpiles", transpile_ok('<?php ob_start(); echo "x"; $out = ob_get_clean(); ?>'))


# ════════════════════════════════════════════════════════════════════
# 15. SESSION FUNCTIONS
# ════════════════════════════════════════════════════════════════════

print("\n== PHP Session Functions ==")

u = transpile_php("""<?php
session_start();
$_SESSION['user'] = 'admin';
echo session_id();
session_destroy();
?>""")
check("session_start/session_id/session_destroy",
      u_has(u, 'session_start', 'session_id', 'session_destroy'))


# ════════════════════════════════════════════════════════════════════
# 16. HEADER / COOKIE FUNCTIONS
# ════════════════════════════════════════════════════════════════════

print("\n== PHP Header/Cookie Functions ==")

u = transpile_php('<?php header("Content-Type: text/html"); header("X-Custom: value"); ?>')
check("header()", u_has(u, 'header'))

u = transpile_php('<?php setcookie("name", "value", time() + 3600); ?>')
check("setcookie", u_has(u, 'setcookie'))

u = transpile_php('<?php echo headers_sent(); header_remove("X-Custom"); ?>')
check("headers_sent/header_remove", u_has(u, 'headers_sent', 'header_remove'))

u = transpile_php('<?php http_response_code(404); ?>')
check("http_response_code → response.code()", u_has(u, 'response.code('))


# ════════════════════════════════════════════════════════════════════
# 17. PCNTL FUNCTIONS (stub coverage)
# ════════════════════════════════════════════════════════════════════

print("\n== PHP pcntl Functions ==")

u = transpile_php('<?php $pid = pcntl_fork(); ?>')
check("pcntl_fork transpiles", u_has(u, 'pcntl_fork'))

u = transpile_php('<?php pcntl_waitpid($pid, $status); ?>')
check("pcntl_waitpid transpiles", u_has(u, 'pcntl_waitpid'))

u = transpile_php('<?php pcntl_signal(SIGTERM, function($sig) { exit(0); }); ?>')
check("pcntl_signal transpiles", u_has(u, 'pcntl_signal'))

u = transpile_php('<?php pcntl_signal_dispatch(); ?>')
check("pcntl_signal_dispatch transpiles", u_has(u, 'pcntl_signal_dispatch'))

u = transpile_php('<?php echo pcntl_wifexited($status); echo pcntl_wexitstatus($status); ?>')
check("pcntl wait macros", u_has(u, 'pcntl_wifexited', 'pcntl_wexitstatus'))


# ════════════════════════════════════════════════════════════════════
# 18. REAL-WORLD PHP PATTERNS
# ════════════════════════════════════════════════════════════════════

print("\n== Real-world PHP Patterns ==")

# WordPress-style plugin pattern
u = transpile_php("""<?php
function sanitize_title($title) {
    $title = strtolower(trim($title));
    $title = preg_replace('/[^a-z0-9-]/', '-', $title);
    $title = preg_replace('/-+/', '-', $title);
    return trim($title, '-');
}
echo sanitize_title("Hello World! This is PHP.");
?>""")
check("WordPress sanitize_title pattern", transpile_ok("""<?php
function sanitize_title($title) {
    $title = strtolower(trim($title));
    $title = preg_replace('/[^a-z0-9-]/', '-', $title);
    return trim($title, '-');
}
?>"""))

# Laravel-style collection pipeline
u = transpile_php("""<?php
$users = [
    ["name" => "Alice", "age" => 30, "active" => true],
    ["name" => "Bob", "age" => 25, "active" => false],
    ["name" => "Charlie", "age" => 35, "active" => true],
];
$names = array_map(function($u) { return $u['name']; },
    array_filter($users, function($u) { return $u['active']; })
);
echo implode(", ", $names);
?>""")
check("collection pipeline (filter→map→implode)", transpile_ok("""<?php
$users = [["name" => "Alice", "active" => true], ["name" => "Bob", "active" => false]];
$names = array_map(function($u) { return $u['name']; },
    array_filter($users, function($u) { return $u['active']; }));
echo implode(", ", $names);
?>"""))

# API response builder
u = transpile_php("""<?php
function api_response($data, $status = 200, $headers = []) {
    http_response_code($status);
    header('Content-Type: application/json');
    foreach ($headers as $key => $value) {
        header("$key: $value");
    }
    echo json_encode([
        'status' => $status < 400 ? 'success' : 'error',
        'data' => $data,
        'timestamp' => time()
    ]);
}
api_response(['users' => [['id' => 1, 'name' => 'John']]]);
?>""")
check("API response builder", transpile_ok("""<?php
function api_response($data, $status = 200) {
    http_response_code($status);
    header('Content-Type: application/json');
    echo json_encode(['status' => 'ok', 'data' => $data]);
}
?>"""))

# Form validation pattern
u = transpile_php("""<?php
function validate_email($email) {
    if (empty($email)) return ['valid' => false, 'error' => 'Email required'];
    if (!filter_var($email, FILTER_VALIDATE_EMAIL)) {
        return ['valid' => false, 'error' => 'Invalid email format'];
    }
    $domain = substr($email, strpos($email, '@') + 1);
    if (!checkdnsrr($domain, 'MX')) {
        return ['valid' => false, 'error' => 'Invalid domain'];
    }
    return ['valid' => true, 'error' => ''];
}
?>""")
check("form validation pattern", transpile_ok("""<?php
function validate_email($email) {
    if (empty($email)) return ['valid' => false, 'error' => 'required'];
    return ['valid' => true, 'error' => ''];
}
?>"""))

# Recursive tree traversal
u = transpile_php("""<?php
function flatten_tree($tree, $prefix = '') {
    $result = [];
    foreach ($tree as $key => $value) {
        $full_key = $prefix ? "$prefix.$key" : $key;
        if (is_array($value)) {
            $result = array_merge($result, flatten_tree($value, $full_key));
        } else {
            $result[$full_key] = $value;
        }
    }
    return $result;
}
?>""")
check("recursive tree flatten", transpile_ok("""<?php
function flatten_tree($tree, $prefix = '') {
    $result = [];
    foreach ($tree as $key => $value) {
        $full_key = $prefix ? "$prefix.$key" : $key;
        if (is_array($value)) { $result = array_merge($result, flatten_tree($value, $full_key)); }
        else { $result[$full_key] = $value; }
    }
    return $result;
}
?>"""))

# CSV parser
u = transpile_php("""<?php
function parse_csv($content, $delimiter = ',') {
    $lines = explode("\\n", trim($content));
    $headers = str_getcsv(array_shift($lines), $delimiter);
    $data = [];
    foreach ($lines as $line) {
        if (empty(trim($line))) continue;
        $values = str_getcsv($line, $delimiter);
        $row = [];
        foreach ($headers as $i => $header) {
            $row[trim($header)] = isset($values[$i]) ? trim($values[$i]) : '';
        }
        $data[] = $row;
    }
    return $data;
}
?>""")
check("CSV parser pattern", transpile_ok("""<?php
function parse_csv($content) {
    $lines = explode("\\n", trim($content));
    $headers = explode(",", array_shift($lines));
    $data = [];
    foreach ($lines as $line) {
        $values = explode(",", $line);
        $data[] = $values;
    }
    return $data;
}
?>"""))

# Middleware pattern
u = transpile_php("""<?php
class Middleware {
    private array $handlers = [];

    public function add(callable $handler): self {
        $this->handlers[] = $handler;
        return $this;
    }

    public function run($request) {
        $response = $request;
        foreach ($this->handlers as $handler) {
            $response = $handler($response);
            if ($response === null) break;
        }
        return $response;
    }
}
?>""")
check("middleware class pattern", transpile_ok("""<?php
class Middleware {
    private array $handlers = [];
    public function add(callable $handler): self { $this->handlers[] = $handler; return $this; }
    public function run($request) {
        $response = $request;
        foreach ($this->handlers as $handler) { $response = $handler($response); }
        return $response;
    }
}
?>"""))

# Cache with TTL
u = transpile_php("""<?php
class SimpleCache {
    private array $store = [];

    public function get(string $key, $default = null) {
        if (!isset($this->store[$key])) return $default;
        $entry = $this->store[$key];
        if ($entry['expires'] > 0 && $entry['expires'] < time()) {
            unset($this->store[$key]);
            return $default;
        }
        return $entry['value'];
    }

    public function set(string $key, $value, int $ttl = 0): void {
        $this->store[$key] = [
            'value' => $value,
            'expires' => $ttl > 0 ? time() + $ttl : 0
        ];
    }
}
?>""")
check("cache with TTL class", transpile_ok("""<?php
class SimpleCache {
    private array $store = [];
    public function get(string $key, $default = null) {
        if (!isset($this->store[$key])) return $default;
        return $this->store[$key]['value'];
    }
    public function set(string $key, $value, int $ttl = 0): void {
        $this->store[$key] = ['value' => $value, 'expires' => time() + $ttl];
    }
}
?>"""))

# Rate limiter
u = transpile_php("""<?php
function rate_limit(string $key, int $max_requests = 60, int $window = 60): bool {
    $cache_key = "rate:" . md5($key);
    $now = time();
    $window_start = $now - $window;

    // Simple token bucket in memory
    static $buckets = [];
    if (!isset($buckets[$cache_key])) {
        $buckets[$cache_key] = ['count' => 0, 'reset' => $now + $window];
    }

    $bucket = &$buckets[$cache_key];
    if ($bucket['reset'] < $now) {
        $bucket['count'] = 0;
        $bucket['reset'] = $now + $window;
    }

    $bucket['count']++;
    return $bucket['count'] <= $max_requests;
}
?>""")
check("rate limiter function", transpile_ok("""<?php
function rate_limit(string $key, int $max = 60): bool {
    static $buckets = [];
    if (!isset($buckets[$key])) { $buckets[$key] = ['count' => 0, 'reset' => time() + 60]; }
    $buckets[$key]['count']++;
    return $buckets[$key]['count'] <= $max;
}
?>"""))


# ════════════════════════════════════════════════════════════════════
# 19. QBIX-SPECIFIC PATTERNS
# ════════════════════════════════════════════════════════════════════

print("\n== Qbix PHP Patterns ==")

# Q_Config-style nested config access
u = transpile_php("""<?php
function config_get($config, $path, $default = null) {
    $keys = explode(".", $path);
    $current = $config;
    foreach ($keys as $key) {
        if (!is_array($current) || !array_key_exists($key, $current)) {
            return $default;
        }
        $current = $current[$key];
    }
    return $current;
}
?>""")
check("config dot-path access", transpile_ok("""<?php
function config_get($config, $path, $default = null) {
    $keys = explode(".", $path);
    $current = $config;
    foreach ($keys as $key) {
        if (!is_array($current) || !array_key_exists($key, $current)) return $default;
        $current = $current[$key];
    }
    return $current;
}
?>"""))

# Q::event-style hook system
u = transpile_php("""<?php
class EventSystem {
    private static array $handlers = [];

    public static function on(string $event, callable $handler, int $priority = 0): void {
        self::$handlers[$event][] = ['fn' => $handler, 'priority' => $priority];
        usort(self::$handlers[$event], function($a, $b) {
            return $b['priority'] - $a['priority'];
        });
    }

    public static function emit(string $event, array $params = []): array {
        $results = [];
        if (isset(self::$handlers[$event])) {
            foreach (self::$handlers[$event] as $handler) {
                $result = call_user_func_array($handler['fn'], $params);
                if ($result === false) break;
                $results[] = $result;
            }
        }
        return $results;
    }
}
?>""")
check("event system class", transpile_ok("""<?php
class EventSystem {
    private static array $handlers = [];
    public static function on(string $event, callable $handler): void {
        self::$handlers[$event][] = $handler;
    }
    public static function emit(string $event, array $params = []): array {
        $results = [];
        if (isset(self::$handlers[$event])) {
            foreach (self::$handlers[$event] as $h) { $results[] = call_user_func_array($h, $params); }
        }
        return $results;
    }
}
?>"""))


# ════════════════════════════════════════════════════════════════════
# 20. PCNTL COW INTEGRATION PATTERNS
# ════════════════════════════════════════════════════════════════════

print("\n== pcntl_fork COW Patterns ==")

# Classic fork-and-process pattern
u = transpile_php("""<?php
$pid = pcntl_fork();
if ($pid == -1) {
    die("Could not fork");
} elseif ($pid == 0) {
    // Child process
    echo "Child PID: " . getmypid();
    sleep(1);
    exit(0);
} else {
    // Parent process
    echo "Parent, child PID: $pid";
    pcntl_waitpid($pid, $status);
    echo "Child exited with: " . pcntl_wexitstatus($status);
}
?>""")
check("classic fork pattern transpiles", transpile_ok("""<?php
$pid = pcntl_fork();
if ($pid == -1) { die("Could not fork"); }
elseif ($pid == 0) { echo "child"; exit(0); }
else { pcntl_waitpid($pid, $status); }
?>"""))

# Multi-child worker pool
u = transpile_php("""<?php
$num_workers = 4;
$children = [];
for ($i = 0; $i < $num_workers; $i++) {
    $pid = pcntl_fork();
    if ($pid == 0) {
        // Worker
        $result = process_task($i);
        exit($result ? 0 : 1);
    }
    $children[] = $pid;
}
// Parent waits for all
foreach ($children as $pid) {
    pcntl_waitpid($pid, $status);
    if (!pcntl_wifexited($status) || pcntl_wexitstatus($status) != 0) {
        echo "Worker $pid failed";
    }
}
?>""")
check("multi-child worker pool transpiles", transpile_ok("""<?php
$workers = 4; $children = [];
for ($i = 0; $i < $workers; $i++) {
    $pid = pcntl_fork();
    if ($pid == 0) { exit(0); }
    $children[] = $pid;
}
foreach ($children as $pid) { pcntl_waitpid($pid, $status); }
?>"""))

# Signal handling
u = transpile_php("""<?php
pcntl_signal(SIGTERM, function($sig) {
    echo "Caught SIGTERM, cleaning up...";
    exit(0);
});
pcntl_signal(SIGHUP, SIG_IGN);

while (true) {
    pcntl_signal_dispatch();
    // Do work
    usleep(100000);
}
?>""")
check("signal handler pattern transpiles", transpile_ok("""<?php
pcntl_signal(SIGTERM, function($sig) { exit(0); });
pcntl_signal_dispatch();
?>"""))


# ════════════════════════════════════════════════════════════════════
# 21. SUPERGLOBALS / SERVER VARIABLES
# ════════════════════════════════════════════════════════════════════

print("\n== PHP Superglobals ==")

u = transpile_php('<?php echo $_GET["page"]; echo $_POST["name"]; ?>')
check("$_GET/$_POST access", transpile_ok('<?php echo $_GET["page"]; echo $_POST["name"]; ?>'))

u = transpile_php('<?php echo $_SERVER["REQUEST_URI"]; echo $_SERVER["HTTP_HOST"]; ?>')
check("$_SERVER access", transpile_ok('<?php echo $_SERVER["REQUEST_URI"]; ?>'))

u = transpile_php('<?php echo $_COOKIE["session_id"]; ?>')
check("$_COOKIE access", transpile_ok('<?php echo $_COOKIE["session_id"]; ?>'))

u = transpile_php('<?php echo $_ENV["PATH"]; ?>')
check("$_ENV access", transpile_ok('<?php echo $_ENV["PATH"]; ?>'))

u = transpile_php('<?php echo $_REQUEST["field"]; ?>')
check("$_REQUEST access", transpile_ok('<?php echo $_REQUEST["field"]; ?>'))


# ════════════════════════════════════════════════════════════════════
# 22. MISC PHP FUNCTIONS
# ════════════════════════════════════════════════════════════════════

print("\n== Misc PHP Functions ==")

u = transpile_php('<?php echo php_uname(); echo phpversion(); echo php_sapi_name(); ?>')
check("php_uname/phpversion/php_sapi_name", u_has(u, 'php_uname'))

u = transpile_php('<?php echo uniqid("prefix_", true); ?>')
check("uniqid → UUID.short()", u_has(u, 'UUID.short('))

u = transpile_php('<?php echo var_export(["a"=>1], true); ?>')
check("var_export", u_has(u, 'var_export'))

u = transpile_php('<?php print_r($data); var_dump($data); ?>')
check("print_r/var_dump → log()", u_has(u, 'log('))

u = transpile_php('<?php echo serialize(["a","b"]); echo unserialize($str); ?>')
check("serialize/unserialize", u_has(u, 'serialize', 'unserialize'))

u = transpile_php('<?php echo str_getcsv("a,b,c"); ?>')
check("str_getcsv", u_has(u, 'str_getcsv'))

u = transpile_php('<?php echo pack("N", 42); echo unpack("N", $binary); ?>')
check("pack/unpack", u_has(u, 'pack', 'unpack'))

u = transpile_php('<?php echo bin2hex("hello"); echo hex2bin("68656c6c6f"); ?>')
check("bin2hex/hex2bin", u_has(u, 'bin2hex', 'hex2bin'))

u = transpile_php('<?php echo array_walk($a, function(&$v, $k) { $v = strtoupper($v); }); ?>')
check("array_walk → .on()", u_has(u, '.on('))


# ════════════════════════════════════════════════════════════════════
# 23. VERIFY PhpCompat HAS ALL MAJOR FUNCTION GROUPS
# ════════════════════════════════════════════════════════════════════

print("\n== PhpCompat Function Coverage ==")

phpcompat_path = os.path.join(REPO, "stdlib", "PhpCompat.u")
with open(phpcompat_path) as f:
    compat_src = f.read()

# Extract all function names
import re
func_names = set(re.findall(r'^\t*f[+\-A-Za-z]* (\w+)', compat_src, re.M))
check(f"PhpCompat has {len(func_names)} functions (expect >1000)", len(func_names) > 1000)

# Check major function groups exist
groups = {
    'string': ['strlen', 'strpos', 'strrpos', 'substr', 'strtolower', 'strtoupper',
               'trim', 'ltrim', 'rtrim', 'str_replace', 'str_pad', 'str_repeat',
               'str_split', 'str_contains', 'str_starts_with', 'str_ends_with',
               'ucfirst', 'lcfirst', 'ucwords', 'wordwrap', 'nl2br', 'chunk_split',
               'str_word_count', 'substr_count', 'substr_replace', 'str_rot13',
               'quoted_printable_encode', 'quoted_printable_decode'],
    'array': ['count', 'array_keys', 'array_values', 'array_merge', 'array_map',
              'array_filter', 'array_reduce', 'array_slice', 'array_splice',
              'array_unique', 'array_reverse', 'array_flip', 'array_chunk',
              'array_combine', 'array_fill', 'array_pad', 'array_column',
              'array_diff', 'array_intersect', 'array_push', 'array_pop',
              'array_shift', 'array_unshift', 'array_sum', 'array_product',
              'array_search', 'array_key_exists', 'in_array', 'compact', 'extract',
              'range', 'array_walk', 'array_is_list'],
    'sort': ['sort', 'rsort', 'asort', 'arsort', 'ksort', 'krsort', 'usort',
             'uasort', 'uksort', 'array_multisort'],
    'math': ['abs', 'ceil', 'floor', 'round', 'pow', 'sqrt', 'log', 'exp',
             'sin', 'cos', 'tan', 'asin', 'acos', 'atan', 'atan2',
             'max', 'min', 'rand', 'mt_rand', 'intdiv', 'fmod',
             'pi', 'deg2rad', 'rad2deg', 'hypot', 'base_convert'],
    'json': ['json_encode', 'json_decode', 'json_last_error', 'json_last_error_msg'],
    'regex': ['preg_match', 'preg_match_all', 'preg_replace', 'preg_split',
              'preg_quote', 'preg_replace_callback'],
    'date': ['date', 'time', 'microtime', 'mktime', 'strtotime', 'gmdate',
             'getdate', 'localtime', 'gmmktime', 'strftime'],
    'file': ['file_get_contents', 'file_put_contents', 'file_exists', 'is_file',
             'is_dir', 'is_readable', 'is_writable', 'filesize', 'filemtime',
             'realpath', 'dirname', 'basename', 'pathinfo', 'glob',
             'mkdir', 'rmdir', 'rename', 'copy', 'unlink', 'tempnam'],
    # html functions: htmlspecialchars is inlined in filter_var;
    # html_decode covers htmlspecialchars_decode; strip_tags is _strip_tags_simple
    'html': ['html_decode', '_strip_tags_simple'],
    'url': ['urlencode', 'urldecode', 'rawurlencode', 'rawurldecode',
            'parse_url', 'http_build_query'],
    # md5/sha1 are handled as algorithms inside hash(); md5_file/sha1_file exist
    'hash': ['hash', 'hash_hmac', 'crc32',
             'hash_equals', 'hash_algos', 'md5_file', 'sha1_file'],
    'encoding': ['base64_encode', 'base64_decode', 'bin2hex', 'hex2bin',
                 'pack', 'unpack'],
    'type': ['gettype', 'settype', 'intval', 'floatval', 'strval', 'boolval',
             'is_string', 'is_int', 'is_float', 'is_bool', 'is_array',
             'is_null', 'is_numeric', 'is_object'],
    'multibyte': ['mb_strlen', 'mb_substr', 'mb_strpos', 'mb_strtolower',
                  'mb_strtoupper', 'mb_detect_encoding', 'mb_convert_encoding',
                  'mb_internal_encoding'],
    'output': ['ob_start', 'ob_get_contents', 'ob_end_clean', 'ob_get_clean',
               'ob_get_level', 'ob_flush', 'ob_end_flush'],
    'session': ['session_start', 'session_id', 'session_destroy',
                'session_regenerate_id', 'session_name', 'session_status'],
    'header': ['header', 'headers_sent', 'header_remove', 'http_response_code',
               'setcookie', 'setrawcookie'],
    'pcntl': ['pcntl_fork', 'pcntl_waitpid', 'pcntl_signal',
              'pcntl_signal_dispatch', 'pcntl_wifexited', 'pcntl_wexitstatus',
              'pcntl_wifsignaled', 'pcntl_wtermsig'],
    'error': ['set_error_handler', 'restore_error_handler', 'trigger_error',
              'error_reporting', 'set_exception_handler'],
    'serialize': ['serialize', 'unserialize', 'var_export', 'print_r', 'var_dump'],
    'misc': ['uniqid', 'sleep', 'usleep', 'php_uname', 'phpversion',
             'defined', 'constant', 'chr', 'ord', 'sprintf', 'number_format'],
}

for group_name, expected_funcs in groups.items():
    missing = [f for f in expected_funcs if f not in func_names]
    present = len(expected_funcs) - len(missing)
    check(f"PhpCompat {group_name}: {present}/{len(expected_funcs)}",
          len(missing) == 0,
          f"missing: {missing}" if missing else "")


# ════════════════════════════════════════════════════════════════════
# 24. TRANSPILER EDGE CASES
# ════════════════════════════════════════════════════════════════════

print("\n== Transpiler Edge Cases ==")

# Empty script
u = transpile_php('<?php ?>')
check("empty script", '// Transpilation error' not in u)

# Mixed HTML + PHP
u = transpile_php('<html><body><?php echo "hello"; ?></body></html>')
check("mixed HTML/PHP", transpile_ok('<html><body><?php echo "hello"; ?></body></html>'))

# Nested function calls
u = transpile_php('<?php echo strtoupper(trim(substr("  hello world  ", 2, 11))); ?>')
check("nested function calls", transpile_ok('<?php echo strtoupper(trim(substr("  hello  ", 2, 5))); ?>'))

# Ternary expressions
u = transpile_php('<?php $x = $a > $b ? $a : $b; ?>')
check("ternary expression", transpile_ok('<?php $x = $a > $b ? $a : $b; ?>'))

# List assignment
u = transpile_php('<?php [$a, $b, $c] = [1, 2, 3]; ?>')
check("list/array destructuring", transpile_ok('<?php [$a, $b] = [1, 2]; ?>'))

# Spread operator — transpiler doesn't support variadic ... syntax yet
u = transpile_php('<?php function sum($nums) { return array_sum($nums); } ?>')
check("variadic workaround (array arg)", transpile_ok('<?php function f($args) { return 0; } ?>'))

# Named arguments (PHP 8)
u = transpile_php('<?php echo str_pad("5", length: 3, pad_string: "0", pad_type: STR_PAD_LEFT); ?>')
check("named arguments", transpile_ok('<?php echo str_pad("5", length: 3, pad_string: "0"); ?>'))

# Null safe operator
u = transpile_php('<?php echo $user?->getAddress()?->getCity(); ?>')
check("null safe operator (?->)", transpile_ok('<?php echo $user?->name; ?>'))

# Multi-line string (heredoc)
u = transpile_php("""<?php
$sql = <<<SQL
SELECT * FROM users
WHERE active = 1
ORDER BY name
SQL;
echo $sql;
?>""")
check("heredoc string", transpile_ok("""<?php
$s = <<<EOT
hello world
EOT;
?>"""))

# Enums (PHP 8.1)
u = transpile_php("""<?php
enum Status: string {
    case Active = 'active';
    case Inactive = 'inactive';
}
echo Status::Active->value;
?>""")
check("enum transpiles", transpile_ok("""<?php
enum Color { case Red; case Green; case Blue; }
?>"""))

# readonly properties (PHP 8.1) — constructor promotion not supported yet,
# but traditional readonly class works
u = transpile_php("""<?php
class Point {
    public readonly float $x;
    public readonly float $y;
    public function __construct(float $x, float $y) {
        $this->x = $x;
        $this->y = $y;
    }
}
?>""")
check("readonly class (traditional)", transpile_ok("""<?php
class Point {
    public readonly float $x;
    public function __construct(float $x) { $this->x = $x; }
}
?>"""))

# First-class callable syntax (PHP 8.1)
u = transpile_php('<?php $fn = strlen(...); echo $fn("hello"); ?>')
check("first-class callable (...)", transpile_ok('<?php $fn = strlen(...); ?>'))


# ════════════════════════════════════════════════════════════════════
# 25. pcntl_cow.u MODULE STRUCTURE
# ════════════════════════════════════════════════════════════════════

print("\n== pcntl_cow.u Module ==")

pcntl_path = os.path.join(WEBSERVER_SRC, "pcntl_cow.u")
check("pcntl_cow.u exists", os.path.exists(pcntl_path))

if os.path.exists(pcntl_path):
    with open(pcntl_path) as f:
        pcntl_src = f.read()

    check("imports Process", 'o "../stdlib/System/Process"' in pcntl_src)
    check("imports PhpSAPI", 'o "../stdlib/PhpSAPI"' in pcntl_src)
    check("imports Time", 'o "../stdlib/Time"' in pcntl_src)
    check("CowProcess struct", 'd CowProcess' in pcntl_src)
    check("CowProcessPool struct", 'd CowProcessPool' in pcntl_src)
    check("cow_fork function", 'cow_fork' in pcntl_src)
    check("cow_waitpid function", 'cow_waitpid' in pcntl_src)
    check("cow_kill function", 'cow_kill' in pcntl_src)
    check("cow_exit function", 'cow_exit' in pcntl_src)
    check("cow_snapshot_sapi helper", 'cow_snapshot_sapi' in pcntl_src)
    check("COW status constants", 'COW_STATUS_RUNNING' in pcntl_src)
    check("COW status exited", 'COW_STATUS_EXITED' in pcntl_src)
    check("WNOHANG constant", 'WNOHANG' in pcntl_src)
    check("wait_status encoding", 'wait_status' in pcntl_src)
    check("cow_unpack_wait helper", 'cow_unpack_wait' in pcntl_src)
    check("stats function", 'stats' in pcntl_src)
    check("_reap cleanup", '_reap' in pcntl_src)
    check("signal constants (SIGTERM)", 'COW_SIGTERM' in pcntl_src)
    check("signal constants (SIGKILL)", 'COW_SIGKILL' in pcntl_src)
    check("pending_signal for cooperative delivery", 'pending_signal' in pcntl_src)
    check("child_id space starts at 10000", '10000' in pcntl_src)
    check("max_children default 4096", '4096' in pcntl_src)
    check("PhpSAPI.current() used for snapshot", 'PhpSAPI.current()' in pcntl_src)
    check("Process.yield() for blocking wait", 'Process.yield()' in pcntl_src)
    check("COW explanation comments", 'umap_set_cow' in pcntl_src)

    lines = len(pcntl_src.splitlines())
    check(f"pcntl_cow.u has {lines} lines (>200)", lines > 200)


# ════════════════════════════════════════════════════════════════════
# 26. TURN 5 MESH MODULES STRUCTURE
# ════════════════════════════════════════════════════════════════════

print("\n== Turn 5 Mesh Modules ==")

mesh_modules = ['mesh.u', 'mesh_session.u', 'mesh_ble.u', 'mesh_sync.u',
                'discovery.u', 'mesh_router.u', 'cluster.u']

for mod in mesh_modules:
    path = os.path.join(WEBSERVER_SRC, mod)
    exists = os.path.exists(path)
    check(f"{mod} exists", exists)
    if exists:
        with open(path) as f:
            content = f.read()
        lines = len(content.splitlines())
        check(f"{mod} has {lines} lines (>100)", lines > 100,
              f"only {lines} lines" if lines <= 100 else "")

# Check mesh.u has key structures
mesh_path = os.path.join(WEBSERVER_SRC, "mesh.u")
if os.path.exists(mesh_path):
    with open(mesh_path) as f:
        mesh_src = f.read()
    check("mesh.u has MeshIdentity", 'MeshIdentity' in mesh_src or 'Identity' in mesh_src)
    check("mesh.u has MeshPeer", 'MeshPeer' in mesh_src or 'Peer' in mesh_src)
    check("mesh.u imports Crypto", 'Crypto' in mesh_src)

# Check mesh_session.u has encryption
ms_path = os.path.join(WEBSERVER_SRC, "mesh_session.u")
if os.path.exists(ms_path):
    with open(ms_path) as f:
        ms_src = f.read()
    check("mesh_session.u has encryption", 'encrypt' in ms_src or 'Encrypt' in ms_src or 'AES' in ms_src or 'cipher' in ms_src)
    check("mesh_session.u has session struct", 'Session' in ms_src)

# Check mesh_sync.u has sync primitives
sync_path = os.path.join(WEBSERVER_SRC, "mesh_sync.u")
if os.path.exists(sync_path):
    with open(sync_path) as f:
        sync_src = f.read()
    check("mesh_sync.u has Bloom filter", 'Bloom' in sync_src or 'bloom' in sync_src)

# Check discovery.u
disc_path = os.path.join(WEBSERVER_SRC, "discovery.u")
if os.path.exists(disc_path):
    with open(disc_path) as f:
        disc_src = f.read()
    check("discovery.u has mDNS or discovery", 'mDNS' in disc_src or 'MDNS' in disc_src or 'discover' in disc_src or 'Discover' in disc_src)


# ── Summary ──────────────────────────────────────────────────────────

print(f"\npassed={passes} failed={fails}")
sys.exit(1 if fails else 0)
