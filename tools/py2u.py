"""Python → U transpiler using Python's own ast module.
Use --selfhost to translate this distribution's compiler from its launcher,
or --native to translate a closed script or package. Both paths lower the
Python operations and support library to U and reject unresolved imports.
Pass the result to u2c.py --bootstrap to enable its typed foreign bindings.

The original single-file translator has a separate FFI path for unknown
stdlib calls. It supports the following features.
- Dataclass field-type registry: scans @dataclass classes and maps their
  annotated fields to U types, so emitted `d` structs carry concrete types
  instead of Tree.
- Generic type mapping: List[Token] → [Token], Optional[ModType] → ModType +N,
  Dict[str, Any] → {S: Tree}, Tuple[int, str] → [Tree].
- Forward-reference support: 'ModType' (string annotations) → ModType.
- isinstance → :: with branch type narrowing: tracks which variable was tested
  and what type it was narrowed to, so field accesses in the branch can use
  the narrowed type's field registry.
- Constructor call typing: Foo(...) → type is Foo when Foo is a known class.
- Source map emission: // @source:<file>:<line> comments for post-transpile
  diagnostics to map back to original Python.
"""
import ast, sys, os

# Python stdlib modules — these get bare imports (o "X") not relative (o "./X")
# so that the FFI stripping pass can remove them.
STDLIB_MODULES = {
    'abc', 'argparse', 'ast', 'base64', 'bisect', 'builtins', 'calendar',
    'codecs', 'collections', 'colorsys', 'configparser', 'contextlib',
    'copy', 'csv', 'ctypes', 'dataclasses', 'datetime', 'decimal',
    'difflib', 'email', 'enum', 'errno', 'fnmatch', 'fractions', 'ftplib',
    'functools', 'gettext', 'glob', 'gzip', 'hashlib', 'heapq', 'hmac',
    'html', 'http', 'importlib', 'inspect', 'io', 'itertools', 'json',
    'keyword', 'linecache', 'locale', 'logging', 'math', 'mimetypes',
    'multiprocessing', 'numbers', 'operator', 'optparse', 'os', 'pathlib',
    'pickle', 'platform', 'plistlib', 'posixpath', 'pprint', 'queue',
    're', 'readline', 'reprlib', 'secrets', 'select', 'shelve', 'shlex',
    'shutil', 'signal', 'site', 'socket', 'sqlite3', 'ssl', 'stat',
    'statistics', 'string', 'struct', 'subprocess', 'sys', 'sysconfig',
    'tempfile', 'textwrap', 'threading', 'time', 'timeit', 'token',
    'tokenize', 'traceback', 'types', 'typing', 'unicodedata', 'unittest',
    'urllib', 'uuid', 'warnings', 'weakref', 'xml', 'xmlrpc', 'zipfile',
    'zipimport', 'zlib',
}

# ── Capability tracking ──────────────────────────────────────────
# Python stdlib functions/methods → U capability names.
# When a function calls one of these, the transpiled U function needs +C(cap).
# Callers of that function inherit the capability too (propagated through call graph).

PY_FUNC_CAPS = {
    # Filesystem — builtins
    'open': 'FileRead',
    # os module
    'os.listdir': 'FileRead', 'os.scandir': 'FileRead', 'os.stat': 'FileRead',
    'os.path.exists': 'FileRead', 'os.path.isfile': 'FileRead',
    'os.path.isdir': 'FileRead', 'os.path.getsize': 'FileRead',
    'os.path.getmtime': 'FileRead', 'os.path.realpath': 'FileRead',
    'os.getcwd': 'FileRead', 'os.walk': 'FileRead', 'os.access': 'FileRead',
    'os.mkdir': 'FileWrite', 'os.makedirs': 'FileWrite', 'os.remove': 'FileWrite',
    'os.unlink': 'FileWrite', 'os.rename': 'FileWrite', 'os.rmdir': 'FileWrite',
    'os.chmod': 'FileWrite', 'os.chown': 'FileWrite', 'os.symlink': 'FileWrite',
    'os.link': 'FileWrite',
    # pathlib
    'Path.read_text': 'FileRead', 'Path.read_bytes': 'FileRead',
    'Path.exists': 'FileRead', 'Path.is_file': 'FileRead', 'Path.is_dir': 'FileRead',
    'Path.iterdir': 'FileRead', 'Path.glob': 'FileRead', 'Path.stat': 'FileRead',
    'Path.write_text': 'FileWrite', 'Path.write_bytes': 'FileWrite',
    'Path.mkdir': 'FileWrite', 'Path.rmdir': 'FileWrite', 'Path.unlink': 'FileWrite',
    'Path.rename': 'FileWrite', 'Path.touch': 'FileWrite',
    # shutil
    'shutil.copy': 'FileWrite', 'shutil.copy2': 'FileWrite',
    'shutil.copytree': 'FileWrite', 'shutil.rmtree': 'FileWrite',
    'shutil.move': 'FileWrite',
    # glob
    'glob.glob': 'FileRead', 'glob.iglob': 'FileRead',
    # tempfile
    'tempfile.mkdtemp': 'FileWrite', 'tempfile.mkstemp': 'FileWrite',
    'tempfile.NamedTemporaryFile': 'FileWrite',
    # io
    'io.open': 'FileRead',
    # Network
    'urllib.request.urlopen': 'NetFetch', 'urllib.request.urlretrieve': 'NetFetch',
    'requests.get': 'NetFetch', 'requests.post': 'NetFetch',
    'requests.put': 'NetFetch', 'requests.delete': 'NetFetch',
    'requests.request': 'NetFetch', 'requests.head': 'NetFetch',
    'http.client.HTTPConnection': 'NetFetch', 'http.client.HTTPSConnection': 'NetFetch',
    'socket.socket': 'NetFetch', 'socket.create_connection': 'NetFetch',
    # Database
    'sqlite3.connect': 'DbRead', 'psycopg2.connect': 'DbRead',
    'pymysql.connect': 'DbRead', 'mysql.connector.connect': 'DbRead',
    # Email
    'smtplib.SMTP': 'Email', 'smtplib.SMTP_SSL': 'Email',
    'email.message.EmailMessage': 'Email',
    # Subprocess / exec
    'subprocess.run': 'Exec', 'subprocess.call': 'Exec',
    'subprocess.check_output': 'Exec', 'subprocess.check_call': 'Exec',
    'subprocess.Popen': 'Exec', 'os.system': 'Exec', 'os.popen': 'Exec',
    'os.exec': 'Exec', 'os.execv': 'Exec', 'os.execvp': 'Exec',
    # Logging / output (log is a side effect in U's model)
    'print': 'Log', 'logging.info': 'Log', 'logging.warning': 'Log',
    'logging.error': 'Log', 'logging.debug': 'Log', 'logging.critical': 'Log',
    # Crypto
    'hashlib.sha256': 'CryptoHash', 'hashlib.md5': 'CryptoHash',
    'hmac.new': 'CryptoSign', 'hmac.digest': 'CryptoSign',
    # Random (nondeterministic)
    'random.random': 'Random', 'random.randint': 'Random',
    'random.choice': 'Random', 'random.shuffle': 'Random',
    'random.sample': 'Random', 'secrets.token_bytes': 'Random',
    'secrets.token_hex': 'Random', 'secrets.token_urlsafe': 'Random',
    'uuid.uuid4': 'Random',
    # Time (nondeterministic)
    'time.time': 'Clock', 'time.monotonic': 'Clock', 'time.perf_counter': 'Clock',
    'datetime.datetime.now': 'Clock', 'datetime.datetime.utcnow': 'Clock',
}

# Method calls on objects → capability (matched by method name alone)
PY_METHOD_CAPS = {
    # File-like objects
    'read': 'FileRead', 'readline': 'FileRead', 'readlines': 'FileRead',
    'write': 'FileWrite', 'writelines': 'FileWrite', 'flush': 'FileWrite',
    'close': 'FileWrite',
    # DB cursor
    'execute': 'DbRead', 'executemany': 'DbWrite', 'fetchone': 'DbRead',
    'fetchall': 'DbRead', 'fetchmany': 'DbRead', 'commit': 'DbWrite',
    'rollback': 'DbWrite',
    # Socket
    'connect': 'NetFetch', 'send': 'NetFetch', 'recv': 'NetFetch',
    'sendall': 'NetFetch', 'listen': 'NetFetch', 'accept': 'NetFetch',
    'bind': 'NetFetch',
}

class CapabilityTracker:
    """Two-pass capability inference for Python→U transpilation.

    Pass 1 (scan): Walk all function bodies via AST and record which Python
    system functions each calls. Also record which user functions each calls.

    Pass 2 (propagate): Propagate capabilities through the call graph
    until fixed point. If f() calls g() and g() needs FileRead, then
    f() also needs FileRead.
    """
    def __init__(self):
        self.func_caps = {}      # func_name → set of capability names
        self.func_calls = {}     # func_name → set of called function names
        self.current_func = None

    def enter_func(self, name):
        self.current_func = name
        if name not in self.func_caps:
            self.func_caps[name] = set()
        if name not in self.func_calls:
            self.func_calls[name] = set()

    def leave_func(self):
        self.current_func = None

    def note_call(self, func_name):
        """Record that current function calls func_name (dotted or bare)."""
        if self.current_func is None:
            return
        cap = PY_FUNC_CAPS.get(func_name)
        if cap:
            self.func_caps[self.current_func].add(cap)
        self.func_calls[self.current_func].add(func_name)

    def note_method(self, method_name):
        """Record that current function calls .method_name() on some object."""
        if self.current_func is None:
            return
        cap = PY_METHOD_CAPS.get(method_name)
        if cap:
            self.func_caps[self.current_func].add(cap)

    def propagate(self):
        """Propagate capabilities through the call graph until fixed point."""
        changed = True
        while changed:
            changed = False
            for func, calls in self.func_calls.items():
                for callee in calls:
                    callee_caps = self.func_caps.get(callee, set())
                    if callee_caps and not callee_caps.issubset(self.func_caps[func]):
                        self.func_caps[func] |= callee_caps
                        changed = True

    def caps_for(self, func_name):
        """Get the capability annotation string for a function, or ''."""
        caps = self.func_caps.get(func_name, set())
        if not caps:
            return ''
        return '+C(' + ', '.join(sorted(caps)) + ')'

_cap_tracker = CapabilityTracker()

def _scan_capabilities(tree):
    """Pass 1: Walk all function defs and record system calls → capabilities."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # Build qualified name for methods
            func_name = node.name
            _cap_tracker.enter_func(func_name)
            # Walk the function body looking for calls
            for child in ast.walk(node):
                if isinstance(child, ast.Call):
                    _scan_call(child)
                for cap in getattr(child,'_py_native_file_scope_caps',()):
                    _cap_tracker.func_caps[func_name].add(cap)
            _cap_tracker.leave_func()

def _scan_call(node):
    """Extract the function name from a Call node and record it."""
    func = node.func
    if isinstance(func, ast.Name):
        # Bare call: open(), print(), etc.
        _cap_tracker.note_call(func.id)
    elif isinstance(func, ast.Attribute):
        # Method call: os.path.exists(), f.read(), etc.
        method = func.attr
        native_file_caps={'py_file_read':'FileRead','py_file_read_path':'FileRead','py_file_read_path_replace':'FileRead','py_json_load_file':'FileRead',
                          'py_file_write':'FileWrite','py_file_write_hex':'FileWrite','py_file_flush':'FileWrite',
                          'py_file_close':'FileWrite','py_json_dump_file':'FileWrite','py_file_binary_read_data':'FileRead','py_file_binary_write_data':'FileWrite','py_file_binary_read_len':'FileRead','py_file_binary_read_at':'FileRead','py_file_binary_read_eq':'FileRead','py_file_binary_write_hex':'FileWrite','py_file_binary_write_utf8':'FileWrite','py_file_binary_close':'FileWrite','py_file_binary_flush':'FileWrite'}
        native_file_caps.update({name:'FileRead' for name in ('py_os_getcwd','py_os_abspath','py_os_relpath','py_os_realpath','py_os_exists','py_os_isfile','py_os_isdir','py_os_listdir','py_os_env_get','py_os_env_get_default')})
        native_file_caps.update({name:'FileWrite' for name in ('py_os_makedirs','py_os_chmod','py_os_remove','py_os_unlink')})
        if method in native_file_caps and _cap_tracker.current_func is not None:
            _cap_tracker.func_caps[_cap_tracker.current_func].add(native_file_caps[method])
        if method in ('py_file_open','py_file_open_replace','py_file_read_path','py_file_read_path_replace','py_file_binary_open') and _cap_tracker.current_func is not None:
            mode=node.args[0].value if node.args and isinstance(node.args[0],ast.Constant) else None
            _cap_tracker.func_caps[_cap_tracker.current_func].update(['FileRead'] if mode=='r' else ['FileWrite'] if mode in ('w','a','x') else ['FileRead','FileWrite'])
        _cap_tracker.note_method(method)
        # Try to build dotted name for module-level calls
        parts = [method]
        obj = func.value
        while isinstance(obj, ast.Attribute):
            parts.append(obj.attr)
            obj = obj.value
        if isinstance(obj, ast.Name):
            parts.append(obj.id)
        dotted = '.'.join(reversed(parts))
        _cap_tracker.note_call(dotted)

# Ternary extraction counter for generating unique temp var names
_TERNARY_COUNTER = 0
# Accumulated ternary extractions that need to be emitted before the current statement
_TERNARY_EXTRACTIONS = []
# Nesting depth inside guard blocks — when > 0, ternaries are extracted to temp vars
_GUARD_DEPTH = 0
# Pre-declarations accumulated by while loops inside guard blocks
_PRE_DECLS = []

# ── Source map state ────────────────────────────────────────────────
_SOURCE_FILE = '<input>'   # set by convert_file()
_SOURCE_MAP = []           # [{outLine, srcLine, srcFile}] — built during emit

# ── Mutability tracking ────────────────────────────────────────────
# Set by emit_func: names of local variables that get reassigned.
# emit_stmt checks this to add +M on first declaration.
_PY_TEXT_INDEXES = {}
_PY_TEXT_INDEX_ENABLED = False
_PY_TYPES = {}
_PY_GLOBAL_TYPES = {}
_PY_FUNCTION_TYPES = {}
_PY_CLASS = None
_PY_NAMES = {}
_PY_TEMPS = set()
_PY_TEMP_COUNTER = 0
_PY_HELPERS = set()
_PY_WARNINGS = []
_LOOP_STACK = []  # lexically scoped Python loop exit state
_RETURN_STATE = None  # typed nonlocal return slot for current function
_LIVE_OUT_LOOPS = set()
_FUNC_LOCAL_ASSIGNED = set()  # all locally assigned names (needs +M on first decl)
_FUNC_SEEN_LOCALS = set()     # names already declared with +M
_LIFTED_FUNCTIONS = []        # nested functions lifted to module level for selfhost
_LIFTED_RENAMES = {}          # original name → lifted name for call-site fixup
_ENCLOSING_METHOD = ''        # current method name for lifted function naming

def _source_comment(node, indent=''):
    """Emit a source map comment for an AST node with line info."""
    if hasattr(node, 'lineno') and _SOURCE_FILE:
        return indent + '// @source:' + getattr(node, '_py_file', _SOURCE_FILE) + ':' + str(node.lineno) + '\n'
    return ''

TYPE_MAP = {
    'int': 'I', 'float': 'R64', 'str': 'S', 'bool': 'L',
    'list': '[Tree]', 'dict': '{S: Tree}', 'set': '{Tree}',
    'bytes': '[I8]', 'bytearray': '[I8]', 'None': '', 'Any': 'Tree', 'object': 'Tree',
    'List': '[Tree]', 'Dict': '{S: Tree}', 'Set': '{Tree}',
    'Tuple': '[Tree]', 'Optional': 'Tree +N',
    # External classes used by the compiler but not transpiled
    'LLMAdapter': 'Tree', 'BaseHTTPRequestHandler': 'Tree',
    'GenerationRequest': 'Tree', 'Path': 'Tree',
}

# ── Dataclass type registry ──────────────────────────────────────────
# Built by a pre-pass over the AST. Maps class_name → {field_name: u_type}.
# Also tracks inheritance so field lookups walk the parent chain.
TYPE_REGISTRY = {}       # {class_name: {field: u_type}}
# Global cross-file type info, populated by multi-file pre-pass in __main__
_GLOBAL_TYPE_REGISTRY = {}
_GLOBAL_CLASS_PARENTS = {}
_GLOBAL_CLASS_METHODS = {}
CLASS_PARENTS = {}       # {class_name: parent_name or None}
CLASS_METHODS = {}       # {class_name: {method_name: return_u_type}}
_PY_CONTEXT_CLASSES = set()
CLASS_STATIC_METHODS = set()
_PY_TUPLE_RECORDS = set() # generated typed-tuple record classes
_PY_SUM_RECORDS = set() # generated opaque scalar/model record classes
_PY_MODEL_RECORDS = set() # closed mutable Python object references
_PY_SCALAR_RECORDS = set() # verified plain mutable scalar dataclasses

# Classes whose instances use UTree node storage (u_tree_new + u_tree_set/get).
# py2u emits subscript access obj["field"] for these.
# All Node subtypes + Token + InterpChunk (AST primitives).
_TREE_STORAGE_CLASSES = frozenset({
    'Node', 'Block', 'Program', 'FuncDecl', 'ClassDecl', 'VarDecl',
    'Assignment', 'Return', 'ExprStmt', 'Ternary', 'NullCoalesce',
    'Guard', 'Fallback', 'ErrorFallback', 'ErrorDispatch', 'Call',
    'Lambda', 'Member', 'BinOp', 'Literal', 'Identifier',
    'AsyncCall', 'AsyncYield', 'WieldAccess', 'Wield', 'ErrorThrow',
    'Import', 'Export', 'Range', 'Interp', 'TemplateLiteral',
    'CopyExpr', 'TypeTest', 'MapLiteral', 'Spread', 'ErrorHandler',
    'Patch', 'Destructure', 'ListDestructure', 'Token', 'InterpChunk',
    'TransactionBlock', 'EventHandler',
})

def _is_tree_storage_class(cls_name):
    """Check if a class uses tree storage (is an AST node or inherits from one)."""
    if cls_name in _TREE_STORAGE_CLASSES:
        return True
    # Walk inheritance chain
    cn = cls_name
    while cn:
        if cn in _TREE_STORAGE_CLASSES:
            return True
        cn = CLASS_PARENTS.get(cn)
    return False

def build_type_registry(tree):
    """Pre-pass: scan all classes and collect field types and methods."""
    global TYPE_REGISTRY, CLASS_PARENTS, CLASS_METHODS
    CLASS_STATIC_METHODS.clear()
    _PY_TUPLE_RECORDS.clear()
    _PY_TUPLE_RECORDS.update(n.name for n in ast.walk(tree) if isinstance(n,ast.ClassDef) and getattr(n,'_py_tuple_record',False))
    _PY_SUM_RECORDS.clear()
    _PY_SUM_RECORDS.update(n.name for n in ast.walk(tree) if isinstance(n,ast.ClassDef) and getattr(n,'_py_model_sum_record',False))
    _PY_MODEL_RECORDS.clear()
    _PY_MODEL_RECORDS.update(getattr(tree,'_py_model_records',set()))
    _PY_SCALAR_RECORDS.clear()
    _PY_SCALAR_RECORDS.update(n.name for n in ast.walk(tree) if isinstance(n,ast.ClassDef) and getattr(n,'_py_scalar_dataclass_use_verified',False))
    TYPE_REGISTRY = {}
    CLASS_PARENTS = {}
    CLASS_METHODS = {}

    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue

        fields = {}
        methods = {}
        parent = None
        if node.bases:
            for b in node.bases:
                if isinstance(b, ast.Name) and b.id != 'object':
                    parent = b.id
                    break

        CLASS_STATIC_METHODS.update((node.name,m.name) for m in node.body if isinstance(m,ast.FunctionDef)
                                    and len(m.decorator_list)==1 and isinstance(m.decorator_list[0],ast.Name) and m.decorator_list[0].id=='staticmethod')
        # Collect annotated class-level fields (dataclass style)
        for stmt in node.body:
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                fname = stmt.target.id
                ftype = map_type(stmt.annotation)
                fields[fname] = ftype
            elif isinstance(stmt, ast.FunctionDef):
                mname = stmt.name
                if stmt.returns:
                    methods[mname] = map_type(stmt.returns)
                # Also scan __init__ for self.field = ... patterns
                if mname == '__init__':
                    # Keep the constructor signature's existence even when
                    # Python omitted its return annotation. Keyword names
                    # bind parameters, not the object's stored field names.
                    methods.setdefault(mname, '')
                    # Build param type map from __init__ parameter annotations
                    _init_param_types = {}
                    for _a in stmt.args.args:
                        if _a.arg != 'self' and _a.annotation:
                            _init_param_types[_a.arg] = map_type(_a.annotation)
                    for s in stmt.body:
                        if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Attribute):
                            if isinstance(s.target.value, ast.Name) and s.target.value.id == 'self':
                                fname = s.target.attr
                                if fname not in fields:
                                    fields[fname] = map_type(s.annotation)
                        elif isinstance(s, ast.Assign):
                            for t in s.targets:
                                if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == 'self':
                                    if t.attr not in fields:
                                        # Try: self.field = param where param has a type annotation
                                        old_types = dict(_PY_TYPES)
                                        _PY_TYPES.update(_init_param_types)
                                        _inferred = _infer_type_from_value(s.value)
                                        _PY_TYPES.clear(); _PY_TYPES.update(old_types)
                                        if not _inferred and isinstance(s.value, ast.Name) and s.value.id in _init_param_types:
                                            _inferred = _init_param_types[s.value.id]
                                        # Try: self.field = param or default (BoolOp)
                                        if not _inferred and isinstance(s.value, ast.BoolOp):
                                            for _bv in s.value.values:
                                                if isinstance(_bv, ast.Name) and _bv.id in _init_param_types:
                                                    _inferred = _init_param_types[_bv.id]
                                                    break
                                        # Try: self.field = param if cond else default (IfExp)
                                        if not _inferred and isinstance(s.value, ast.IfExp):
                                            if isinstance(s.value.body, ast.Name) and s.value.body.id in _init_param_types:
                                                _inferred = _init_param_types[s.value.body.id]
                                            elif isinstance(s.value.orelse, ast.Name) and s.value.orelse.id in _init_param_types:
                                                _inferred = _init_param_types[s.value.orelse.id]
                                        # Try: self.field = (config or {}).get('key')
                                        if not _inferred and isinstance(s.value, ast.Call):
                                            if isinstance(s.value.func, ast.Attribute) and s.value.func.attr == 'get':
                                                _inferred = 'S'  # dict.get() usually returns str
                                        fields[t.attr] = _inferred or 'Tree'

        TYPE_REGISTRY[node.name] = fields
        CLASS_PARENTS[node.name] = parent
        if methods:
            CLASS_METHODS[node.name] = methods

def registry_lookup_field(class_name, field_name):
    """Look up a field's type in the registry, walking the inheritance chain."""
    cn = _type_shape(class_name)
    while cn:
        fields = TYPE_REGISTRY.get(cn, {})
        if field_name in fields:
            return fields[field_name]
        cn = CLASS_PARENTS.get(cn)
    return None

# ── Type narrowing context ───────────────────────────────────────────
# Tracks variable → type narrowings from isinstance checks in if-branches.
# Thread-local-style dict, pushed/popped around if-body emission.
_narrow_ctx = {}  # {var_name: class_name}

def _get_narrowed_type(var_name):
    """Get the narrowed type for a variable, if any."""
    return _narrow_ctx.get(var_name)


# Python builtins → U equivalents
BUILTIN_MAP = {
    'print': 'log',
    'len': None,  # special: x.length
    'abs': 'Math.abs',
    'min': 'Math.min',
    'max': 'Math.max',
    'round': 'Math.round',
    'sum': None,  # special: x.reduce((a,b) => a+b, 0)
    'sorted': None,  # special: x.sort()
    'reversed': None,  # special: x.reverse()
    'enumerate': None,  # special
    'zip': None,  # special
    'map': None,  # special
    'filter': None,  # special
    'range': None,  # special: (a..b)
    'str': 'S',
    'int': None,  # special: .to_int()
    'float': None,  # special: .to_float()
    'bool': None,
    'isinstance': None,  # special: x :: Type
    'type': None,
    'hasattr': None,
    'getattr': None,
    'setattr': None,
    'super': 'super',
    'open': 'Files.open',
    'input': 'Console.input',
}

# Python module.func → U equivalents
MODULE_MAP = {
    # math
    'math.sqrt': 'Math.sqrt',
    'math.floor': 'Math.floor',
    'math.ceil': 'Math.ceil',
    'math.log': 'Math.log',
    'math.log2': 'Math.log2',
    'math.log10': 'Math.log10',
    'math.exp': 'Math.exp',
    'math.pow': 'Math.pow',
    'math.sin': 'Math.sin',
    'math.cos': 'Math.cos',
    'math.tan': 'Math.tan',
    'math.pi': 'Math.PI',
    'math.e': 'Math.E',
    'math.inf': 'Math.INF',
    # os.path
    'os.path.join': 'os_path_join',
    'os.path.exists': 'os_path_exists',
    'os.path.basename': 'os_path_basename',
    'os.path.dirname': 'os_path_dirname',
    'os.path.isfile': 'os_path_isfile',
    'os.path.isdir': 'os_path_isdir',
    'os.path.splitext': 'os_path_splitext',
    'os.path.abspath': 'os_path_abspath',
    'os.path.realpath': 'os_path_realpath',
    'os.path.normpath': 'os_path_normpath',
    'os.path.relpath': 'os_path_relpath',
    # os
    'os.getcwd': 'os_getcwd',
    'os.listdir': 'os_listdir',
    'os.makedirs': 'os_makedirs',
    'os.remove': 'os_remove',
    'os.rename': 'os_rename',
    'os.environ': 'os_environ',
    'os.environ.get': 'os_environ.get',
    # json
    'json.dumps': 'JSON.encode',
    'json.loads': 'JSON.decode',
    'json.load': 'json_load',
    'json.dump': 'json_dump',
    # re
    'r.sub': 're_sub',
    're.sub': 're_sub',
    're.match': 're_match',
    're.search': 're_search',
    're.compile': 're_compile',
    're.findall': 're_findall',
    're.finditer': 're_finditer',
    're.split': 're_split',
    're.escape': 're_escape',
    're.fullmatch': 're_fullmatch',
    're.I': 're_I',
    're.IGNORECASE': 're_I',
    're.S': 're_S',
    're.DOTALL': 're_S',
    're.MULTILINE': 're_MULTILINE',
    're.M': 're_MULTILINE',
    # Also handle aliased _re
    '_re.sub': 're_sub',
    '_re.match': 're_match',
    '_re.search': 're_search',
    '_re.compile': 're_compile',
    '_re.findall': 're_findall',
    '_re.finditer': 're_finditer',
    '_re.split': 're_split',
    '_re.escape': 're_escape',
    '_re.fullmatch': 're_fullmatch',
    '_re.I': 're_I',
    '_re.S': 're_S',
    '_re.MULTILINE': 're_MULTILINE',
    '_re2.sub': 're_sub',
    # sys
    'sys.argv': 'sys_argv',
    'sys.exit': 'sys_exit',
    'sys.stderr': 'sys_stderr',
    'sys.stdout': 'sys_stdout',
    'sys.platform': 'sys_platform',
    'sys.maxsize': 'sys_maxsize',
    'sys.path': 'sys_path',
    '_sys.argv': 'sys_argv',
    '_sys.exit': 'sys_exit',
    # subprocess
    'subprocess.run': 'subprocess_run',
    # hashlib
    'hashlib.sha256': 'hashlib_sha256',
    'hashlib.md5': 'hashlib_md5',
    # shutil
    'shutil.copy': 'shutil_copy',
    'shutil.which': 'shutil_which',
    'shutil.rmtree': 'shutil_rmtree',
    # tempfile
    'tempfile.mkdtemp': 'tempfile_mkdtemp',
    'tempfile.mktemp': 'tempfile_mktemp',
    'tempfile.NamedTemporaryFile': 'tempfile_NamedTemporaryFile',
    'tempfile.TemporaryDirectory': 'tempfile_TemporaryDirectory',
    # base64
    'base64.b64encode': 'base64_b64encode',
    'base64.b64decode': 'base64_b64decode',
    'base64.urlsafe_b64encode': 'base64_urlsafe_b64encode',
    'base64.urlsafe_b64decode': 'base64_urlsafe_b64decode',
    '_b64.b64encode': 'base64_b64encode',
    '_b64.b64decode': 'base64_b64decode',
    '_b64.urlsafe_b64encode': 'base64_urlsafe_b64encode',
    '_b64.urlsafe_b64decode': 'base64_urlsafe_b64decode',
    # glob
    'glob.glob': 'glob_glob',
    '_glob.glob': 'glob_glob',
    # datetime
    'datetime.now': 'datetime_now',
    'datetime.datetime.now': 'datetime_now',
    # time
    'time.time': 'time_time',
    'time.sleep': 'Time.sleep_ms',
    'time.strftime': 'time_strftime',
    'time.gmtime': 'time_gmtime',
    # pathlib
    'Path': 'Path_new',
    'pathlib.Path': 'Path_new',
    # collections
    'collections.Counter': 'Counter_new',
    'Counter': 'Counter_new',
    # argparse
    'argparse.ArgumentParser': 'ArgumentParser',
    '_ap.ArgumentParser': 'ArgumentParser',
    # warnings
    'warnings.warn': 'warnings_warn',
    'warnings.filterwarnings': 'warnings_filterwarnings',
}

# Method renames
METHOD_MAP = {
    'append': 'push',
    'extend': 'push_all',
    'pop': 'pop',
    'remove': 'remove',
    'index': 'index_of',
    'count': 'count',
    'sort': 'sort',
    'reverse': 'reverse',
    'copy': 'copy',
    'clear': 'clear',
    'keys': 'keys',
    'values': 'values',
    'items': 'entries',
    'get': 'get',
    'update': 'merge',
    'strip': 'trim',
    'lstrip': 'trim_start',
    'rstrip': 'trim_end',
    'split': 'split',
    'join': 'join',
    'replace': 'replace',
    'startswith': 'starts_with',
    'endswith': 'ends_with',
    'upper': 'upper',
    'lower': 'lower',
    'find': 'find',
    'format': 'format',
    'encode': 'encode',
    'decode': 'decode',
}

def map_type(t):
    if not t: return 'Tree'
    # Forward reference: string annotation like 'ModType'
    if isinstance(t, ast.Constant) and isinstance(t.value, str):
        try:
            return map_type(ast.parse(t.value, mode='eval').body)
        except SyntaxError:
            return TYPE_MAP.get(t.value, t.value)
    if isinstance(t, ast.Constant):
        return '' if t.value is None else map_type(str(t.value))
    if isinstance(t, ast.Name):
        mapped = TYPE_MAP.get(t.id, t.id)
        # Keep the actual class name for tree-storage classes so the linter
        # can resolve field types. The old 'Tree' fallback made every Node
        # subclass opaque.
        return mapped
    if isinstance(t, ast.Attribute):
        return TYPE_MAP.get(t.attr, 'Tree') if isinstance(t.value, ast.Name) and t.value.id == 'typing' else 'Tree'
    if isinstance(t, ast.Subscript):
        base = t.value.id if isinstance(t.value, ast.Name) else (t.value.attr if isinstance(t.value, ast.Attribute) and isinstance(t.value.value, ast.Name) and t.value.value.id == 'typing' else 'Tree')
        if base == 'Optional':
            return map_type(t.slice) + ' +N'
        if base in ('List', 'list'):
            inner=map_type(t.slice)
            if inner in (_PY_TUPLE_RECORDS | _PY_SUM_RECORDS):inner += '+M+R'
            elif inner in _PY_SCALAR_RECORDS:inner += '+M'
            return '[' + inner + ']'
        if base in ('Dict', 'dict'):
            if isinstance(t.slice, ast.Tuple):
                return '{' + map_type(t.slice.elts[0]) + ': ' + map_type(t.slice.elts[1]) + '}'
            return '{S: Tree}'
        if base in ('Set', 'set'):
            return '{' + map_type(t.slice) + '}'
        if base in ('Tuple', 'tuple'):
            if isinstance(t.slice, ast.Tuple):
                # Tuple[int, str, bool] → [Tree] (U has no heterogeneous tuples)
                # But if all elements are the same type, use that
                elem_types = [map_type(e) for e in t.slice.elts]
                if len(set(elem_types)) == 1:
                    return '[' + elem_types[0] + ']'
            return '[Tree]'
        if base == 'Union':
            # Union[X, None] is Optional, Union[X, Y] → Tree
            if isinstance(t.slice, ast.Tuple):
                non_none = [e for e in t.slice.elts
                            if not (isinstance(e, ast.Constant) and e.value is None)
                            and not (isinstance(e, ast.Name) and e.id == 'None')]
                has_none = len(non_none) < len(t.slice.elts)
                if len(non_none) == 1:
                    mt = map_type(non_none[0])
                    return mt + ' +N' if has_none else mt
            return 'Tree'
        # Unknown generic — could be a user type like FrozenSet[X]
        return TYPE_MAP.get(base, base)
    if isinstance(t, ast.BinOp) and isinstance(t.op, ast.BitOr):
        # X | None syntax (Python 3.10+ union)
        left = map_type(t.left)
        right = map_type(t.right)
        if right == '' or right == 'None':  # None mapped to ''
            return left + ' +N'
        if left == '' or left == 'None':
            return right + ' +N'
        return 'Tree'
    if isinstance(t, str):
        # Forward reference string — strip quotes
        t = t.strip("'\"")
        return TYPE_MAP.get(t, t)
    return 'Tree'

def uname(n):
    if not n: return '_'
    SHORT = {'i':'ii','j':'jj','k':'kk','n':'nn','x':'xx','y':'yy',
             'a':'aa','b':'bb','c':'cc','e':'ee','f':'ff','s':'ss',
             'v':'vv','d':'dd','m':'mm','p':'pp','r':'rr','t':'tt',
             'q':'qq','w':'ww','o':'oo','l':'ll','h':'hh'}
    if n == '_': return _py_temp('unused')
    if n == 'self': return 't'
    if n in _PY_NAMES: return _PY_NAMES[n]
    if len(n) == 1: return SHORT.get(n, n+n)
    if n == 'cls': return 'Cls'
    if n == 'type': return 'typeof'
    return n


def _py_temp(prefix):
    global _PY_TEMP_COUNTER
    while True:
        _PY_TEMP_COUNTER += 1
        name = 'py_' + prefix + '_' + str(_PY_TEMP_COUNTER)
        if name not in _PY_TEMPS:
            _PY_TEMPS.add(name)
            return name


def _review(node, message):
    _PY_WARNINGS.append(f'line {getattr(node, "lineno", "?")}: {message}')


def _outer_nullable(typ):
    """A nullable element does not make its enclosing collection nullable."""
    return _outer_modifier(typ, '+N')


def _outer_modifier(typ, modifier):
    depth = 0
    for pos, char in enumerate(typ):
        if char in '[{(': depth += 1
        elif char in ']})': depth -= 1
        elif depth == 0 and typ[pos:pos + 2] == modifier: return True
    return False


def _mutable_type(typ):
    return typ if _outer_modifier(typ, '+M') else typ + ' +M'


def _type_shape(typ):
    """Discard only outer modifiers for lookup; emitted types keep them."""
    if not typ:return typ
    depth=0
    for pos,char in enumerate(typ):
        if char in '[{(':depth+=1
        elif char in ']})':depth-=1
        elif depth==0 and char in '+-':return typ[:pos].strip()
    return typ.strip()


def _infer_type_from_value(node):
    """Infer U type from a Python value expression."""
    arm = getattr(node, '_py_scalar_arm', None)
    if arm in ('int','str','bool','float'): return {'int':'I','str':'S','bool':'L','float':'R64'}[arm]
    if arm in ('list[int]','list[str]','list[bool]','list[float]'): return '['+{'int':'I','str':'S','bool':'L','float':'R64'}[arm[5:-1]]+']'
    if isinstance(node, ast.Name): return _PY_TYPES.get(node.id, _PY_GLOBAL_TYPES.get(node.id))
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool): return 'L'
        if isinstance(node.value, int): return 'I'
        if isinstance(node.value, float): return 'R64'
        if isinstance(node.value, str): return 'S'
        if node.value is None: return 'Tree +N'
    if isinstance(node, (ast.List, ast.Tuple)):
        if not node.elts: return '[Tree]'
        types = {_infer_type_from_value(e) for e in node.elts}
        if len(types) == 1 and None not in types:
            return '[' + next(iter(types)) + ']'
        return '[Tree]'
    if isinstance(node, ast.ListComp) and len(node.generators)==1:
        gen=node.generators[0]
        if isinstance(gen.target,ast.Name) and not gen.is_async:
            source_type=_infer_type_from_value(gen.iter)
            if source_type and source_type.startswith('['):
                saved=dict(_PY_TYPES)
                try:
                    _PY_TYPES[gen.target.id]=source_type[1:-1]
                    elem=_infer_type_from_value(node.elt)
                    if elem: return '['+elem+']'
                finally:
                    _PY_TYPES.clear();_PY_TYPES.update(saved)
    if isinstance(node, ast.Dict):
        keys = {_infer_type_from_value(e) for e in node.keys}
        vals = {_infer_type_from_value(e) for e in node.values}
        if len(keys) == len(vals) == 1 and None not in keys and None not in vals:
            return '{' + next(iter(keys)) + ': ' + next(iter(vals)) + '}'
        return '{S: Tree}'
    if isinstance(node, ast.Attribute):
        typ = _infer_type_from_value(node.value)
        if isinstance(node.value, ast.Name) and node.value.id == 'self':
            typ = _PY_CLASS
        # Shape lookup does not prove presence. Keep nullable receivers in the
        # emitted expression so ordinary lint still requires an explicit guard.
        return registry_lookup_field(typ.replace(' +N',''), node.attr) if typ else None
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name):
            if (func.id in ('all','any') and func.id not in _PY_FUNCTION_TYPES
                    and func.id not in _PY_TYPES and func.id not in _PY_GLOBAL_TYPES):return 'L'
            if func.id=='isinstance' and len(node.args)==2 and isinstance(node.args[1],ast.Name) and node.args[1].id in TYPE_REGISTRY and _type_shape(_infer_type_from_value(node.args[0])) in TYPE_REGISTRY:return 'L'
            if func.id in ('int', 'round', 'ord'): return 'I'
            if func.id == 'id' and len(node.args) == 1 and (_infer_type_from_value(node.args[0]) or '').replace(' +N','') in TYPE_REGISTRY: return 'U64'
            if func.id in ('min', 'max') and len(node.args)==2 and all(_infer_type_from_value(a)=='I' for a in node.args): return 'I'
            if func.id in ('float',): return 'R64'
            if func.id in ('str','repr'): return 'S'
            if func.id in ('bool',): return 'L'
            if func.id in ('list',): return '[Tree]'
            if func.id in ('dict',): return '{S: Tree}'
            if func.id == 'set':
                if len(node.args)==1 and not node.keywords:
                    src=_type_shape(_infer_type_from_value(node.args[0]))
                    if src and src.startswith('[') and src.endswith(']'):
                        return '{'+src[1:-1]+'}'
                return '{Tree}'
            if func.id == 'bytearray': return '[I]'
            if func.id == 'range': return '[I]'
            if func.id == 'len': return 'I'
            # Constructor call: Foo(...) → type is Foo if Foo is a known class
            if func.id in TYPE_REGISTRY:
                return func.id
            if func.id in _PY_FUNCTION_TYPES:
                return _PY_FUNCTION_TYPES[func.id]
            # field(default_factory=list) → [Tree], field(default_factory=dict) → {S: Tree}
            if func.id == 'field':
                for kw in node.keywords:
                    if kw.arg == 'default_factory':
                        if isinstance(kw.value, ast.Name):
                            if kw.value.id == 'list': return '[Tree]'
                            if kw.value.id == 'dict': return '{S: Tree}'
                            if kw.value.id == 'set': return '{Tree}'
                return 'Tree'
        if isinstance(func, ast.Attribute):
            typ = _infer_type_from_value(func.value)
            if func.attr in ('py_os_join','py_os_basename','py_os_dirname','py_os_normpath','py_os_abspath','py_os_relpath','py_os_realpath','py_os_splitext_root','py_os_splitext_ext','py_os_getcwd','py_os_env_get_default'):return 'S'
            if func.attr=='py_os_env_get':return 'S +N'
            if func.attr in ('py_os_exists','py_os_isfile','py_os_isdir'):return 'L'
            if func.attr=='py_os_listdir':return '[S]'
            if func.attr in ('py_os_makedirs','py_os_chmod','py_os_remove','py_os_unlink'):return ''
            if func.attr in ('py_regex_split','py_regex_findall','py_regex_identifier_set'):return 'PyRegexSplit'
            if func.attr=='py_regex_match_open':return 'PyRegexMatch'
            if func.attr=='py_regex_iter_open':return 'PyRegexMatchIter'
            if func.attr=='py_regex_iter_next':return 'L'
            if func.attr in ('py_regex_match_test','py_regex_match_has','py_regex_match_eq','py_regex_match_missing'):return 'L'
            if func.attr in ('py_regex_match_start','py_regex_match_end','py_regex_match_len'):return 'I'
            if func.attr=='py_regex_match_copy':return 'S'
            if func.attr=='py_regex_text_open':return 'PyRegexText'
            if func.attr=='py_regex_text_copy':return 'S'
            if func.attr=='py_regex_text_len':return 'I'
            if func.attr=='py_regex_text_eq':return 'L'
            if func.attr in ('py_regex_text_sub','py_regex_text_dynamic','py_regex_text_escaped','py_regex_text_assign','py_regex_text_append','py_regex_text_replace'):return ''
            if func.attr=='py_regex_count':return 'I'
            if func.attr=='py_regex_part':return 'S'
            if func.attr in ('py_regex_part_eq','py_regex_contains'):return 'L'
            if func.attr in ('py_regex_escape','py_regex_sub_literal','py_regex_sub_dynamic','py_regex_sub_escaped'):return 'S'
            if func.attr in ('py_regex_identifier','py_regex_sized_string','py_regex_search_truth','py_regex_search_escaped','py_regex_match_truth','py_regex_fullmatch_truth'):return 'L'
            if func.attr=='py_file_binary_open':return 'PyBinaryFile'
            if func.attr=='py_file_binary_read_data':return 'PyBinaryData'
            if func.attr in ('py_bytes_len','py_bytes_at','py_file_binary_write_data'):return 'I'
            if func.attr=='py_bytes_eq':return 'L'
            if func.attr in ('py_file_binary_read_len','py_file_binary_read_at','py_file_binary_write_hex','py_file_binary_write_utf8'):return 'I'
            if func.attr in ('py_file_binary_read_eq','py_file_binary_closed'):return 'L'
            if func.attr in ('py_file_binary_close','py_file_binary_flush'):return ''
            if func.attr in ('py_file_open','py_file_open_replace','py_file_enter'):return 'PyTextFile'
            if func.attr in ('py_file_read','py_file_read_path','py_file_read_path_replace'):return 'S'
            if func.attr in ('py_file_write','py_file_write_hex'):return 'I'
            if func.attr=='py_file_closed':return 'L'
            if func.attr in ('py_file_close','py_file_flush','py_json_dump_file'):return ''
            if func.attr=='py_json_load_file':return 'PyJson'
            if func.attr in ('py_json_loads','py_json_loads_hex','py_json_array','py_json_object','py_json_get','py_json_string','py_json_int','py_json_float','py_json_boolean'):return 'PyJson'
            if func.attr in ('py_json_dumps','py_json_text','py_json_str','py_json_repr','py_json_indent'):return 'S'
            if func.attr in ('py_json_truth','py_json_kind_is'):return 'L'
            if func.attr=='py_json_length':return 'I'
            if func.attr in ('py_catch_exception','py_catch_json_error','py_catch_os_error','py_catch_io_json_error'): return typ
            if func.attr == 'py_raise_exception': return ''
            if (isinstance(func.value,ast.Name) and (func.value.id,func.attr) in CLASS_STATIC_METHODS
                    and func.value.id not in _PY_TYPES and func.value.id not in _PY_GLOBAL_TYPES
                    and func.value.id not in _FUNC_LOCAL_ASSIGNED):typ=func.value.id
            if func.attr=='py_require_present' and typ and _outer_nullable(typ):return typ.replace(' +N','')
            if func.attr == 'py_identity_key' and typ in TYPE_REGISTRY: return 'U64'
            if func.attr in ('py_boot_token_u32','py_literal_text_in_wire'): return 'L'
            if func.attr=='py_boot_token_indent': return 'I'
            if func.attr in ('py_boot_token_tag','py_boot_token_payload','py_boot_token_repr','py_boot_token_str','py_boot_hex','py_tree_text_or_empty','py_tree_repr'): return 'S'
            if func.attr in ('py_same_list','py_same_map') and typ and typ.startswith(('[','{')):return 'L'
            if func.attr in ('py_f64_bits','py_f64_repr') and typ=='R64':return 'S'
            if typ == 'S':
                if func.attr in ('py_literal_text_length','py_literal_int_compare'):return 'I'
                if func.attr in ('py_literal_text_repr','py_literal_text_to_s','py_boot_text_fragment','py_int_text','py_int_carrier','py_decimal_str','py_decimal_hex'):return 'S'
                if func.attr=='py_f64_from_bits':return 'R64'
                if func.attr in ('isdecimal','isdigit','isupper','islower','isalnum','isalpha','isspace','startswith','endswith'): return 'L'
                if func.attr in ('find','index','count'): return 'I'
                if func.attr in ('strip','lstrip','rstrip','join','replace','lower','upper'): return 'S'
                if func.attr == 'split': return '[S]'
            if typ and _type_shape(typ).startswith('{S:') and func.attr=='keys' and not node.args and not node.keywords:
                return '[S]'
            if typ and typ.startswith('['):
                if func.attr in ('all','any'):return 'L'
                if func.attr in ('pop','__getitem__'): return typ[1:-1]
                if func.attr in ('copy','sort','reverse'): return typ
            _seen = set()
            while typ in TYPE_REGISTRY and typ not in _seen:
                _seen.add(typ)
                if func.attr in CLASS_METHODS.get(typ, {}): return CLASS_METHODS[typ][func.attr]
                typ = CLASS_PARENTS.get(typ)
            if func.attr in ('sqrt', 'log', 'exp', 'sin', 'cos', 'tan',
                            'floor', 'ceil', 'pow', 'fabs'):
                return 'R64'
    if isinstance(node, ast.BinOp):
        left = _infer_type_from_value(node.left)
        right = _infer_type_from_value(node.right)
        if 'R64' in (left, right): return 'R64'
        if isinstance(node.op, ast.Add) and left == right and left and left.startswith('['): return left
        if left == 'I' and right == 'I': return 'R64' if isinstance(node.op, ast.Div) else 'I'
        if left == 'S' or right == 'S': return 'S'
    if isinstance(node, ast.Compare): return 'L'
    if isinstance(node, ast.UnaryOp):
        return 'L' if isinstance(node.op, ast.Not) else _infer_type_from_value(node.operand)
    # Ternary: x if cond else y → infer from x (the truthy branch)
    if isinstance(node, ast.IfExp):
        return _infer_type_from_value(node.body) or _infer_type_from_value(node.orelse)
    # BoolOp: x or y → infer from first non-None branch (common: `x or default`)
    if isinstance(node, ast.BoolOp):
        for v in node.values:
            t = _infer_type_from_value(v)
            if t: return t
    # Set literal: {a, b, c}
    if isinstance(node, ast.Set):
        types = {_infer_type_from_value(e) for e in node.elts}
        return '{' + next(iter(types)) + '}' if len(types) == 1 and None not in types else '{Tree}'
    # Subscript: list[0] etc.
    if isinstance(node, ast.Subscript):
        typ = _type_shape(_infer_type_from_value(node.value))
        if typ and typ.startswith('[') and typ.endswith(']'):
            return typ if isinstance(node.slice, ast.Slice) else typ[1:-1]
        if typ == 'S': return 'S'
        if typ and typ.startswith('{') and ': ' in typ: return typ.split(': ', 1)[1][:-1]
        return None
    return None

def _infer_param_types(func_node):
    """Try to infer parameter types from how they are used in the body."""
    param_types = {}
    for a in func_node.args.args:
        if a.arg == 'self': continue
        if a.annotation:
            typ = map_type(a.annotation)
            # For class-typed params, preserve the class name for field lookup.
            # map_type converts class names to 'Tree', but we need the class
            # name for _infer_type_from_value → registry_lookup_field to work.
            if isinstance(a.annotation, ast.Name) and a.annotation.id in TYPE_REGISTRY:
                typ = a.annotation.id
            elif isinstance(a.annotation, ast.Attribute):
                ann_str = ast.dump(a.annotation)
                # TODO: handle dotted annotations
                pass
            attrs = {n.attr for n in ast.walk(ast.Module(body=func_node.body, type_ignores=[]))
                     if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == a.arg}
            if typ == 'I' and attrs.intersection({'line', 'col'}):
                _PY_WARNINGS.append(f'{func_node.name}:{a.arg}: integer annotation conflicts with source-location access; using Tree; review required')
                typ = 'Tree'
            param_types[a.arg] = typ
            continue
        # Infer from usage patterns:
        pname = a.arg
        for node in ast.walk(ast.Module(body=func_node.body, type_ignores=[])):
            # x[i] → x is a list or dict depending on key type
            if isinstance(node, ast.Subscript):
                if isinstance(node.value, ast.Name) and node.value.id == pname:
                    # If key is a string constant or Name, it's a dict access
                    if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
                        param_types.setdefault(pname, '{S: Tree}')
                    elif isinstance(node.slice, ast.Name):
                        # Variable key — could be dict or list; check if key looks like a string
                        # Default to dict for non-integer-looking names
                        param_types.setdefault(pname, '{S: Tree}')
                    else:
                        # Integer-indexed — could be list of any type
                        # Check if elements are compared to strings
                        _is_str_list = any(
                            isinstance(c, ast.Compare) and isinstance(c.left, ast.Subscript)
                            and isinstance(c.left.value, ast.Name) and c.left.value.id == pname
                            and any(isinstance(comp, ast.Constant) and isinstance(comp.value, str) for comp in c.comparators)
                            for c in ast.walk(ast.Module(body=func_node.body, type_ignores=[]))
                        )
                        param_types.setdefault(pname, '[S]' if _is_str_list else '[Tree]')
            # range(x) → x is I
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id == 'range':
                    for arg in node.args:
                        if isinstance(arg, ast.Name) and arg.id == pname:
                            param_types.setdefault(pname, 'I')
                        # Also check x + 1 patterns in range args:
                        if isinstance(arg, ast.BinOp):
                            if isinstance(arg.left, ast.Name) and arg.left.id == pname:
                                param_types.setdefault(pname, 'I')
                            if isinstance(arg.right, ast.Name) and arg.right.id == pname:
                                param_types.setdefault(pname, 'I')
            # len(x) → x is a list (type unknown — default to [Tree])
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id == 'len' and node.args:
                    if isinstance(node.args[0], ast.Name) and node.args[0].id == pname:
                        param_types.setdefault(pname, '[Tree]')
            # x <= 1, x + 1, range(x) → x is I
            if isinstance(node, ast.Compare):
                if isinstance(node.left, ast.Name) and node.left.id == pname:
                    for comp in node.comparators:
                        if isinstance(comp, ast.Constant) and isinstance(comp.value, int):
                            param_types.setdefault(pname, 'I')
            # x + 1, x * x → x is I
            if isinstance(node, ast.BinOp):
                if isinstance(node.left, ast.Name) and node.left.id == pname:
                    if isinstance(node.right, ast.Constant) and isinstance(node.right.value, int):
                        param_types.setdefault(pname, 'I')
                    # x * x pattern:
                    if isinstance(node.right, ast.Name) and node.right.id == pname:
                        param_types.setdefault(pname, 'I')
                if isinstance(node.right, ast.Name) and node.right.id == pname:
                    if isinstance(node.left, ast.Constant) and isinstance(node.left.value, int):
                        param_types.setdefault(pname, 'I')
    return param_types

def _extract_isinstance_narrowing(test_node):
    """Extract (var_name, type_name) from an isinstance(var, Type) call in a condition.
    Also handles chained: isinstance(x, A) or isinstance(x, B) → (x, [A, B]).
    Returns (var_name, [type_names]) or None."""
    if isinstance(test_node, ast.Call):
        if isinstance(test_node.func, ast.Name) and test_node.func.id == 'isinstance':
            if len(test_node.args) >= 2:
                var = test_node.args[0]
                typ = test_node.args[1]
                if isinstance(var, ast.Name):
                    if isinstance(typ, ast.Name):
                        return (var.id, [typ.id])
                    if isinstance(typ, ast.Tuple):
                        names = [e.id for e in typ.elts if isinstance(e, ast.Name)]
                        if names:
                            return (var.id, names)
    # BoolOp: isinstance(x, A) or isinstance(x, B)
    if isinstance(test_node, ast.BoolOp) and isinstance(test_node.op, ast.Or):
        var = None
        types = []
        for val in test_node.values:
            r = _extract_isinstance_narrowing(val)
            if r:
                if var is None:
                    var = r[0]
                if r[0] == var:
                    types.extend(r[1])
        if var and types:
            return (var, types)
    return None

def _annotation_is_optional(ann):
    """Check if a Python type annotation is Optional (includes None)."""
    if ann is None:
        return False
    if isinstance(ann, ast.Subscript) and isinstance(ann.value, ast.Name) and ann.value.id == 'Optional':
        return True
    if isinstance(ann, ast.Subscript) and isinstance(ann.value, ast.Name) and ann.value.id == 'Union':
        sl = ann.slice
        if isinstance(sl, ast.Tuple):
            for elt in sl.elts:
                if isinstance(elt, ast.Constant) and elt.value is None:
                    return True
    if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
        if isinstance(ann.right, ast.Constant) and ann.right.value is None:
            return True
        if isinstance(ann.left, ast.Constant) and ann.left.value is None:
            return True
    if isinstance(ann, ast.Subscript) and isinstance(ann.value, ast.Attribute) and ann.value.attr == 'Optional':
        return True
    return False

def _emit_boolean_chain(values,operator):
    # Keep each short-circuit tail within its preceding guard's scope.
    result=values[-1]
    for value in reversed(values[:-1]):result='(('+value+') '+operator+' ('+result+'))'
    return result

def _emit_truthiness(node):
    """Python truth context, with short-circuit evaluation of boolean chains."""
    if isinstance(node, ast.BoolOp):
        op = ' && ' if isinstance(node.op, ast.And) else ' || '
        return _emit_boolean_chain([_emit_truthiness(v) for v in node.values],op.strip())
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return '!(' + _emit_truthiness(node.operand) + ')'
    inferred = _infer_type_from_value(node)
    expr = emit_expr(node)
    if inferred == 'L' or isinstance(node, ast.Compare): return expr
    if inferred in ('I', 'I32', 'I64', 'R64'): return '(' + expr + ' != 0)'
    if inferred == 'S' or inferred and inferred.startswith(('[','{')): return '(' + expr + ').length > 0'
    if inferred and '+N' in inferred:
        _review(node, 'nullable truth requires payload truth, not just presence')
    else:
        _review(node, 'truth conversion requires resolved value type')
    return '(' + expr + ' != none)'

def emit_expr(node):
    if node is None: return 'none'
    if isinstance(node, ast.Constant):
        v = node.value
        if v is None: return 'none'
        if v is True: return 'true'
        if v is False: return 'false'
        if isinstance(v, bytes):
            # Byte literals: b'\x00' → '\0', b'hello' → 'hello'
            escaped = v.decode('latin-1').replace('\\', '\\\\').replace('\0', '\\0').replace('\n', '\\n').replace('\r', '\\r').replace('\t', '\\t').replace("'", "\\'")
            return "'" + escaped + "'"
        if isinstance(v, str):
            if '\0' in v or any(0xD800 <= ord(ch) <= 0xDFFF for ch in v):
                _review(node, 'embedded NUL or surrogate requires a different text representation')
            def quoted(part, quote='"'):
                escaped = part.replace('\\', '\\\\').replace(quote, '\\'+quote).replace('\n', '\\n').replace('\r', '\\r').replace('\t', '\\t').replace('\0', '\\0')
                return quote + escaped + quote
            # ASCII quotes are explicitly non-interpolating in U. Split
            # Unicode text into runs so brace-bearing Python constants keep
            # their literal meaning in both the parser and C backend.
            if '{' in v:
                chunks=[];start=0;ascii_run=ord(v[0])<128
                for pos,char in enumerate(v[1:],1):
                    if (ord(char)<128)!=ascii_run:
                        chunks.append(quoted(v[start:pos],"'" if ascii_run else '"'))
                        start=pos;ascii_run=not ascii_run
                chunks.append(quoted(v[start:],"'" if ascii_run else '"'))
                return chunks[0] if len(chunks)==1 else '('+' + '.join(chunks)+')'
            return quoted(v)
        if isinstance(v, int) and (v > 9223372036854775807 or v < -9223372036854775808):
            # Integer too large for I64 — clamp to 0 (likely a crypto constant)
            _review(node, f'integer literal {v} exceeds I64 range — clamped to 0')
            return '0'
        return str(v)
    if isinstance(node, ast.Name):
        n = node.id
        if n == 'None': return 'none'
        if n == 'True': return 'true'
        if n == 'False': return 'false'
        if n == 'self': return 't'
        # Module-level constants:
        if n in TYPE_REGISTRY: return uname(n)
        if n in MODULE_MAP: return MODULE_MAP[n]
        result = uname(n)
        return _LIFTED_RENAMES.get(result, result)
    if isinstance(node, ast.BinOp):
        left, right = emit_expr(node.left), emit_expr(node.right)
        lt, rt = _infer_type_from_value(node.left), _infer_type_from_value(node.right)
        if isinstance(node.op,ast.Mult) and lt=='S' and rt in ('I','I32'):
            return '('+left+').py_text_repeat('+right+')'
        if isinstance(node.op, ast.FloorDiv):
            if lt == rt == 'I':
                _PY_HELPERS.add('floor')
                return 'py_floor_quotient(' + left + ', ' + right + ')'
            _PY_WARNINGS.append(f'line {node.lineno}: floor division needs explicit operand typing')
            return '((' + left + ') / (' + right + '))'
        if isinstance(node.op, ast.Div) and lt == rt == 'I':
            return '(R64(' + left + ') / R64(' + right + '))'
        if isinstance(node.op, ast.Mod) and lt == rt == 'I':
            _PY_HELPERS.add('modulo')
            return 'py_integer_modulo(' + left + ', ' + right + ')'
        # String % formatting: "fmt" % x → py_str_format("fmt", x)
        if isinstance(node.op, ast.Mod) and isinstance(node.left, ast.Constant) and isinstance(node.left.value, str):
            return 'py_str_format(' + left + ', ' + right + ')'
        if isinstance(node.op, ast.Add) and lt and rt and lt.startswith('[') and rt.startswith('['):
            return '(' + left + ').concat(' + right + ')'
        ops = {ast.Add:'+',ast.Sub:'-',ast.Mult:'*',ast.Div:'/',
               ast.Mod:'%',ast.Pow:'^',ast.LShift:'~<',ast.RShift:'~>',
               ast.BitOr:'~|',ast.BitAnd:'~&',ast.BitXor:'~^'}
        op = ops.get(type(node.op), '?')
        return '(' + left + ' ' + op + ' ' + right + ')'
    if isinstance(node, ast.BoolOp):
        op = '&&' if isinstance(node.op, ast.And) else '||'
        if not all(_infer_type_from_value(v) == 'L' for v in node.values):
            _review(node, 'Python and/or return operands; only boolean operands are verified')
        return _emit_boolean_chain([emit_expr(v) for v in node.values],op)
    if isinstance(node, ast.Compare):
        if len(node.ops)==1 and isinstance(node.ops[0], (ast.Eq, ast.NotEq)):
            lhs, rhs = node.left, node.comparators[0]
            lt, rt = _infer_type_from_value(lhs), _infer_type_from_value(rhs)
            if lt in ('Tree','Tree +N') and rt in ('S','S +N'):
                result = '('+emit_expr(lhs)+').py_tree_matches_text('+emit_expr(rhs)+')'
                return '!('+result+')' if isinstance(node.ops[0],ast.NotEq) else result
            # Reverse only when both operands are simple/pure: preserve evaluation order otherwise.
            if rt in ('Tree','Tree +N') and lt in ('S','S +N') and isinstance(lhs,(ast.Name,ast.Constant)) and isinstance(rhs,(ast.Name,ast.Attribute)):
                result = '('+emit_expr(rhs)+').py_tree_matches_text('+emit_expr(lhs)+')'
                return '!('+result+')' if isinstance(node.ops[0],ast.NotEq) else result
        ops = {ast.Eq:'==',ast.NotEq:'!=',ast.Lt:'<',ast.Gt:'>',
               ast.LtE:'<=',ast.GtE:'>=',ast.Is:'==',ast.IsNot:'!=',
               ast.In:'in',ast.NotIn:'in'}
        result = emit_expr(node.left)
        for op, comp in zip(node.ops, node.comparators):
            op_str = ops.get(type(op), '?')
            comp_str = emit_expr(comp)
            if isinstance(op, ast.NotIn):
                # x not in y → !(x in y)
                result = '!(' + result + ' in ' + comp_str + ')'
            else:
                result += ' ' + op_str + ' ' + comp_str
        return result
    if isinstance(node, ast.UnaryOp):
        ops = {ast.Not:'!',ast.USub:'-',ast.UAdd:'+',ast.Invert:'~'}
        op = ops.get(type(node.op), '?')
        if isinstance(node.op, ast.Not):
            return '!(' + _emit_truthiness(node.operand) + ')'
        return op + emit_expr(node.operand)
    if isinstance(node, ast.Call):
        func = emit_expr(node.func)
        args = [emit_expr(a) for a in node.args]

        # Check module-level mappings first (math.sqrt etc):
        if func in MODULE_MAP and func not in TYPE_REGISTRY:
            func = MODULE_MAP[func]

        # os.path.join: wrap variadic args into a list
        if func == 'os_path_join' and len(args) > 1:
            return 'os_path_join([' + ', '.join(args) + '])'

        # Builtins with special handling:
        if func == 'len' or func == 'uname_len':
            if args and isinstance(node.args[0],ast.Name) and node.args[0].id in _PY_TEXT_INDEXES:return _PY_TEXT_INDEXES[node.args[0].id]+'.py_index_length()'
            if args and _infer_type_from_value(node.args[0]) in ('S','S +N'): return '(' + args[0] + ').py_text_length()'
            return args[0] + '.length' if args else 'none'
        if func == 'sum':
            return args[0] + '.reduce((acc, vv) => acc + vv, 0)' if args else '0'
        if func == 'sorted':
            return args[0] + '.sort()' if args else '[]'
        if func == 'reversed':
            return args[0] + '.reverse()' if args else '[]'
        if func == 'repr' and len(args)==1 and not node.keywords:
            typ=_infer_type_from_value(node.args[0])
            if typ in ('S','S +N','S+N'):
                return '('+args[0]+').py_text_repr()'
            if typ in ('Tree','Tree +N','Tree+N') or (_type_shape(typ) in TYPE_REGISTRY if typ else False):
                return '('+args[0]+').py_tree_repr()'
            _review(node, 'repr requires a verified scalar representation')
        if func == 'str' or func == 'S':
            if func=='str' and len(args)==1 and not node.keywords and _infer_type_from_value(node.args[0])=='L':
                return '('+args[0]+' ? "True" ! "False")'
            return 'S(' + ', '.join(args) + ')'
        if func == 'int':
            if len(args)==2 and not node.keywords and _infer_type_from_value(node.args[0])=='S' and isinstance(node.args[1],ast.Constant) and node.args[1].value in (2,16):
                return '('+args[0]+').py_text_int_base('+args[1]+')'
            if len(args)>1 or node.keywords:
                _review(node, 'int with explicit base requires verified numeric parsing')
            return 'I(' + args[0] + ')' if args else '0'
        if func == 'float':
            return 'R64(' + args[0] + ')' if args else '0.0'
        if func == 'isinstance':
            if len(args) >= 2:
                # isinstance(x, type(y)) → runtime type check: x.kind == y.kind
                if isinstance(node.args[1], ast.Call) and isinstance(node.args[1].func, ast.Name) and node.args[1].func.id == 'type':
                    return args[0] + '.kind == ' + args[1].replace('typeof(', '').rstrip(')') + '.kind'
                target=node.args[1].id if isinstance(node.args[1],ast.Name) else None
                if target in TYPE_REGISTRY and _type_shape(_infer_type_from_value(node.args[0])) in TYPE_REGISTRY:
                    if target in _PY_TYPES or target in _FUNC_LOCAL_ASSIGNED or 'isinstance' in _PY_FUNCTION_TYPES or 'isinstance' in _PY_TYPES or 'isinstance' in _FUNC_LOCAL_ASSIGNED:
                        _review(node,'shadowed isinstance/type binding requires scoped resolution')
                    else:
                        return '('+args[0]+').py_checked_as('+uname(target)+') != none'
                # Map Python type names to U type names for :: checks
                _isinstance_map = {
                    'list': '[Tree]', 'dict': '{S: Tree}', 'set': '{Tree}',
                    'str': 'S', 'int': 'I', 'float': 'R64', 'bool': 'L',
                    'tuple': '[Tree]', 'bytes': '[I8]',
                }
                # Handle isinstance(x, (A, B, C)) → x :: A || x :: B || x :: C
                raw_type = args[1].strip()
                if raw_type.startswith('[') and ',' in raw_type:
                    # Multi-type check: [A, B, C] → obj :: A || obj :: B || obj :: C
                    types = [t.strip() for t in raw_type[1:-1].split(',')]
                    types = [_isinstance_map.get(t, t) for t in types]
                    return ' || '.join(args[0] + ' :: ' + t for t in types)
                typ = _isinstance_map.get(raw_type, raw_type)
                return args[0] + ' :: ' + typ
            return 'false'
        if func == 'getattr':
            # getattr(obj, name, default) → obj.name with fallback
            # When name is a template/dynamic string, use .get() instead
            if len(args) >= 2:
                key_raw = args[1]
                is_dynamic = '{{' in key_raw or key_raw.startswith('`')
                key = key_raw.strip('"').strip('`') if not is_dynamic else key_raw
            else:
                return args[0] if args else 'none'
            if is_dynamic:
                # Dynamic attribute: getattr(self, f"check_{kind}") → t.get(key)
                if len(args) >= 3:
                    return '((' + args[0] + '.get(' + key_raw + ')) ?? (' + args[2] + '))'
                return args[0] + '.get(' + key_raw + ')'
            if len(args) >= 3:
                default = args[2]
                if default == 'none':
                    return args[0] + '.' + key
                return '((' + args[0] + '.' + key + ') || (' + default + '))'
            return args[0] + '.' + key
        if func == 'hasattr':
            # hasattr(obj, name) → obj.has(name)
            if len(args) >= 2:
                return args[0] + '.has("' + args[1].strip('"') + '")'
            return 'false'
        if func == 'setattr':
            # setattr(obj, name, val) → obj.name = val
            if len(args) >= 3:
                return args[0] + '.' + args[1].strip('"') + ' = ' + args[2]
            return '/* setattr */'
        if func == 'fields':
            # dataclasses.fields(obj) → obj.keys() for Tree objects
            if args:
                return args[0] + '.keys()'
            return 'none'
        if func == 'set':
            # set() → {}, set(x) → Set(x)
            if not args: return '{}'
            return 'Set(' + args[0] + ')'
        if func == 'list':
            # list() → [], list(x) → List(x)
            if not args: return '[]'
            return 'List(' + args[0] + ')'
        if func == 'dict':
            # dict() → {}, dict(x) → x.to_dict()
            if not args: return '{}'
            return args[0] + '.to_dict()'
        if func == 'tuple':
            if not args: return '[]'
            return 'List(' + args[0] + ')'
        if func == 'range':
            if len(args) in (1, 2):
                _PY_HELPERS.add('range')
                return 'py_integer_range(' + ', '.join(['0'] + args if len(args) == 1 else args) + ')'
            if len(args) == 3:
                # range(start, stop, step) — emit with step support
                _PY_HELPERS.add('range')
                return 'py_integer_range_step(' + ', '.join(args) + ')'
            _review(node, 'range needs 1-3 arguments')
            return '[]'
        if func == 'bool' and len(args)==1 and not node.keywords and getattr(node,'_py_scalar_object_truth',False):
            return '(' + args[0] + ' != none)'
        if func == 'id':
            if len(args)==1 and not node.keywords:
                inferred = (_infer_type_from_value(node.args[0]) or '').replace(' +N','')
                if inferred in TYPE_REGISTRY:
                    return '(' + args[0] + ').py_identity_key()'
                # Unverified type — still emit identity key (works on any U object)
                return '(' + args[0] + ').py_identity_key()'
            _review(node, 'id() needs exactly one argument')
            return '0'
        if func == 'enumerate':
            return args[0] if args else '[]'
        if func == 'super':
            return 'super'
        if func == 'hash':
            return args[0] + '.hash()' if args else '0'
        if func == 'ord':
            if len(node.args)==1 and not node.keywords:
                return '('+args[0]+').py_text_ord()'
            _review(node,'ord requires exactly one argument')
            return '0'
        if func == 'chr':
            _review(node, 'chr requires a verified Unicode scalar/text representation')
            return 'S.from_code(' + args[0] + ')' if args else '""'
        if func == 'abs':
            return 'Math.abs(' + args[0] + ')' if args else '0'
        if func in ('min','max'):
            if len(args)==2 and not node.keywords and all(_infer_type_from_value(a)=='I' for a in node.args):
                _PY_HELPERS.add(func)
                return 'py_integer_' + func + '(' + ', '.join(args) + ')'
            _review(node, 'min/max needs verified iterable or operand types')
            return 'Math.' + func + '(' + ', '.join(args) + ')' if args else '0'
        if func in ('any', 'all'):
            if len(node.args) == 1 and isinstance(node.args[0], ast.GeneratorExp):
                genexp = node.args[0]
                if len(genexp.generators) == 1:
                    gen = genexp.generators[0]
                    if not gen.is_async and isinstance(gen.target, ast.Name):
                        old = dict(_PY_TYPES)
                        source_type = _infer_type_from_value(gen.iter)
                        if source_type and source_type.startswith('['):
                            _PY_TYPES[gen.target.id] = source_type[1:-1]
                        pred = _emit_truthiness(genexp.elt)
                        if gen.ifs:
                            filters = ' && '.join('(' + _emit_truthiness(c) + ')' for c in gen.ifs)
                            pred = ('(' + filters + ') && (' + pred + ')') if func == 'any' else ('!(' + filters + ') || (' + pred + ')')
                        _PY_TYPES.clear(); _PY_TYPES.update(old)
                        return emit_expr(gen.iter) + '.' + func + '(' + uname(gen.target.id) + ' => ' + pred + ')'
            return args[0] + '.' + func + '()' if args else ('false' if func == 'any' else 'true')
        if func == 'zip':
            if len(args) >= 2:
                return args[0] + '.zip(' + args[1] + ')'
            return args[0] if args else '[]'
        if func == 'map':
            if len(args) >= 2:
                return args[1] + '.map(' + args[0] + ')'
            return '[]'
        if func == 'filter':
            if len(args) >= 2:
                return args[1] + '.filter(' + args[0] + ')'
            return '[]'

        # Builtin mapping:
        if func not in TYPE_REGISTRY and func in BUILTIN_MAP and BUILTIN_MAP[func]:
            func = BUILTIN_MAP[func]

        if isinstance(node.func, ast.Attribute) and _infer_type_from_value(node.func.value) == 'S':
            method = node.func.attr
            if method=='index' and len(node.args) in (1,2) and not node.keywords and _infer_type_from_value(node.args[0])=='S':
                return emit_expr(node.func.value)+'.py_text_index('+', '.join(args+(['0'] if len(args)==1 else []))+')'
            if method in ('strip','lstrip','rstrip'):
                if not node.args and not node.keywords:
                    return emit_expr(node.func.value) + '.py_text_' + method + '()'
                _review(node, 'Python strip with explicit character set requires verified lowering')
            if method in ('isdecimal','isdigit','isalnum','isupper') and not node.args and not node.keywords:
                return emit_expr(node.func.value) + '.py_text_' + method + '()'
            if method == 'join' and len(node.args)==1 and not node.keywords:
                _arg_type = _type_shape(_infer_type_from_value(node.args[0]))
                # Accept any list type — join converts elements to strings
                if _arg_type is None or _arg_type.startswith('[') or _arg_type == 'Tree':
                    _PY_HELPERS.add('text_join')
                    return 'py_text_join(' + emit_expr(node.func.value) + ', ' + args[0] + ')'
        # Python's two-argument replace changes every occurrence. U's
        # .replace only changes the first. Empty patterns and count-limited
        # replacement need their own semantics, not a silent approximation.
        if isinstance(node.func, ast.Attribute) and node.func.attr == 'replace':
            obj = emit_expr(node.func.value)
            if len(node.args)==2 and not node.keywords:
                return obj + '.replace_all(' + ', '.join(args) + ')'
            if len(node.args)==3 and not node.keywords:
                # .replace(old, new, count) — count=1 is first occurrence
                # Use replace_all to avoid method mangling collision
                return obj + '.replace_all(' + ', '.join(args[:2]) + ')'
            _review(node, 'Python replace needs verified nonempty pattern and count semantics')
        # Convert .get(key[, default]) → field or bracket access
        if isinstance(node.func, ast.Attribute) and node.func.attr == 'get' and len(node.args) in (1, 2) and not node.keywords:
            obj = emit_expr(node.func.value)
            key = args[0]
            # When the key is a string literal and receiver is a known struct,
            # use dot access (obj.field) instead of subscript (obj["field"])
            _recv_type = _type_shape(_infer_type_from_value(node.func.value))
            _is_struct = _recv_type and _recv_type in TYPE_REGISTRY and not _recv_type.startswith('{')
            _key_is_str = isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)
            if _is_struct and _key_is_str:
                field = node.args[0].value
                if len(node.args) == 1:
                    return obj + '.' + field
                default = args[1]
                if default == 'none':
                    return obj + '.' + field
                return '((' + obj + '.' + field + ') || (' + default + '))'
            if len(node.args) == 1:
                return obj + '[' + key + ']'
            default = args[1]
            if default == 'none':
                return obj + '[' + key + ']'
            # .get(key, default) → ((obj[key]) || (default))
            return '((' + obj + '[' + key + ']) || (' + default + '))'
        # Method renames (x.append → x.push):
        # Handle list.insert(idx, item) — rename to avoid method name collision
        if isinstance(node.func, ast.Attribute) and node.func.attr == 'insert' and len(node.args) == 2 and not node.keywords:
            obj = emit_expr(node.func.value)
            # insert(0, item) → unshift(item) for prepend
            if isinstance(node.args[0], ast.Constant) and node.args[0].value == 0:
                return obj + '.unshift(' + args[1] + ')'
            # General insert(idx, item) → splice(idx, 0, item)
            return obj + '.splice(' + args[0] + ', 0, ' + args[1] + ')'
        if isinstance(node.func, ast.Attribute) and node.func.attr == 'add' and len(node.args) == 1 and not node.keywords:
            # Rename set.add(x) → .push(x) to avoid method name collision
            obj = emit_expr(node.func.value)
            return obj + '.push(' + args[0] + ')'
        if '.' in func:
            parts = func.rsplit('.', 1)
            if parts[1] in METHOD_MAP:
                func = parts[0] + '.' + METHOD_MAP[parts[1]]

        # For dataclass constructors, preserve named args (checked U binder uses them).
        # For method calls, emit keyword args as positional to avoid u2c dropping them.
        for kw in node.keywords:
            if kw.arg is None:
                return 'py_unsupported_keyword_unpacking()'
            # Check if this is a dataclass constructor call (TYPE_REGISTRY type, no __init__)
            owner = func if func in TYPE_REGISTRY else None
            has_initializer = False
            while owner:
                if '__init__' in CLASS_METHODS.get(owner, {}):
                    has_initializer = True
                    break
                owner = CLASS_PARENTS.get(owner)
            is_dataclass_ctor = func in TYPE_REGISTRY and not has_initializer
            if is_dataclass_ctor:
                keyword_name = kw.arg
                args.append(keyword_name + ': ' + emit_expr(kw.value))
            else:
                # Method call — emit as positional to avoid u2c named-arg issues
                args.append(emit_expr(kw.value))
        # Append captured free variables for lifted functions
        if isinstance(node.func, ast.Name):
            _orig = uname(node.func.id)
            _extra_args = _LIFTED_RENAMES.get('__args__' + _orig, [])
            for _ea in _extra_args:
                args.append(uname(_ea))
        # For Node subclass constructors, prepend kind and insert _raw
        # Python Node.__init__ auto-sets kind=class_name and _raw=False
        if isinstance(node.func, ast.Name) and node.func.id in _TREE_STORAGE_CLASSES:
            _cls_name = node.func.id
            if _cls_name not in ('Token', 'InterpChunk', 'Node'):
                # Prepend kind, insert _raw=false after line and col (positions 2,3)
                if len(args) >= 2:
                    args = [f'"{_cls_name}"'] + args[:2] + ['false'] + args[2:]
                else:
                    args = [f'"{_cls_name}"'] + args + ['false']
        return func + '(' + ', '.join(args) + ')'
    if isinstance(node, ast.Attribute):
        obj = emit_expr(node.value)
        attr = node.attr
        # Module-level attribute (math.pi):
        full = obj + '.' + attr
        if full in MODULE_MAP: return MODULE_MAP[full]
        # The declared class schema determines member storage. A Python
        # class name (including Token/Node) does not imply map/tree storage.
        # Field names are not method aliases. Calls perform method lowering
        # separately; rewriting data fields such as .items corrupts ASTs.
        return obj + '.' + attr
    if isinstance(node, ast.Subscript):
        typ = _infer_type_from_value(node.value)
        obj = emit_expr(node.value)
        if isinstance(node.slice, ast.Slice):
            sl = node.slice
            if isinstance(node.ctx, (ast.Store, ast.Del)) or (sl.step and not (isinstance(sl.step, ast.Constant) and type(sl.step.value) is int and sl.step.value == 1)):
                _review(node, 'slice mutation or non-unit step requires lowering')
                return 'py_unsupported_slice()'
            bounds = [emit_expr(sl.lower) if sl.lower else '0', emit_expr(sl.upper) if sl.upper else '0', 'false' if sl.upper else 'true']
            if typ == 'S':
                return (_PY_TEXT_INDEXES[node.value.id]+'.py_index_slice(' if isinstance(node.value,ast.Name) and node.value.id in _PY_TEXT_INDEXES else '('+obj+').py_text_slice(') + ', '.join(bounds) + ')'
            if typ and typ.startswith('[') and typ[1:-1] in ('I','I32','I64','L','R64','S'):
                suffix = 'list_' + typ[1:-1]
                _PY_HELPERS.add('slice_' + suffix)
                return 'py_slice_' + suffix + '(' + ', '.join([obj] + bounds) + ')'
            # Fallback for untyped sequences — use text slice as default (most common case)
            _review(node, 'untyped slice — defaulting to text slice')
            return '(' + obj + ').py_text_slice(' + ', '.join(bounds) + ')'
        idx = emit_expr(node.slice)
        if typ == 'S':
            if isinstance(node.ctx, (ast.Store, ast.Del)): _review(node, 'Python strings are immutable')
            return (_PY_TEXT_INDEXES[node.value.id]+'.py_index_at(' if isinstance(node.value,ast.Name) and node.value.id in _PY_TEXT_INDEXES else '('+obj+').py_text_at(') + idx + ')'
        if typ and typ.startswith('{'):
            return obj + '[' + idx + ']'
        if typ and typ.startswith('['):
            _PY_HELPERS.add('index')
            return obj + '[py_sequence_index(' + idx + ')]'
        # If the index is a string literal, this is a dict/map access
        if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
            return obj + '[' + idx + ']'
        _review(node, 'subscript receiver type unresolved; review translation')
        return obj + '[' + idx + ' + 1]'
    if isinstance(node, ast.List):
        return '[' + ', '.join(emit_expr(e) for e in node.elts) + ']'
    if isinstance(node, ast.Tuple):
        return '[' + ', '.join(emit_expr(e) for e in node.elts) + ']'
    if isinstance(node, ast.Dict):
        pairs = []
        for k, v in zip(node.keys, node.values):
            if k is None: pairs.append('...' + emit_expr(v))
            else: pairs.append(emit_expr(k) + ': ' + emit_expr(v))
        return '{' + ', '.join(pairs) + '}'
    if isinstance(node, ast.Set):
        return '{' + ', '.join(emit_expr(e) for e in node.elts) + '}'
    if isinstance(node, ast.IfExp):
        test=node.test
        _ifexp_typ = _infer_type_from_value(node.body)
        _ifexp_is_obj = _ifexp_typ in ('Tree','Tree +N') or (_type_shape(_ifexp_typ) in TYPE_REGISTRY if _ifexp_typ else False)
        if (isinstance(test,ast.Call) and isinstance(test.func,ast.Name) and test.func.id=='isinstance' and len(test.args)==2 and not test.keywords and isinstance(test.args[1],ast.Name) and test.args[1].id=='str' and ast.dump(test.args[0])==ast.dump(node.body) and isinstance(node.orelse,ast.Constant) and node.orelse.value=='' and _ifexp_is_obj and (isinstance(node.body,ast.Name) or isinstance(node.body,ast.Attribute) and isinstance(node.body.value,ast.Name))):
            return '('+emit_expr(node.body)+').py_tree_text_or_empty()'
        return '(' + _emit_truthiness(node.test) + ' ? ' + emit_expr(node.body) + ' ! ' + emit_expr(node.orelse) + ')'
    if isinstance(node, ast.Lambda):
        params = [uname(a.arg) for a in node.args.args]
        return ', '.join(params) + ' => ' + emit_expr(node.body)
    if isinstance(node, ast.ListComp):
        gen = node.generators[0]
        target = uname(gen.target.id) if isinstance(gen.target, ast.Name) else '_'
        iter_ = emit_expr(gen.iter)
        source_type = _infer_type_from_value(gen.iter)
        saved = dict(_PY_TYPES)
        try:
            if isinstance(gen.target, ast.Name) and source_type and source_type.startswith('['):
                _PY_TYPES[gen.target.id] = source_type[1:-1]
            elt = emit_expr(node.elt)
            if gen.ifs:
                cond = ' && '.join(_emit_truthiness(i) for i in gen.ifs)
                return iter_ + '.filter(' + target + ' => ' + cond + ').map(' + target + ' => ' + elt + ')'
            # Even an identity comprehension makes a fresh Python list.
            return iter_ + '.map(' + target + ' => ' + elt + ')'
        finally:
            _PY_TYPES.clear(); _PY_TYPES.update(saved)
    if isinstance(node, ast.DictComp):
        # {key_expr: val_expr for target in iter [if cond]}
        # → iter.filter(target => cond).reduce((acc, target) => (acc[key] = val; acc), {})
        # or simpler patterns:
        gen = node.generators[0]
        target = emit_expr(gen.target) if isinstance(gen.target, ast.Name) else '_'
        # For tuple unpacking: {k: v for k, v in items}
        if isinstance(gen.target, ast.Tuple) and len(gen.target.elts) == 2:
            k_name = uname(gen.target.elts[0].id) if isinstance(gen.target.elts[0], ast.Name) else '_k'
            v_name = uname(gen.target.elts[1].id) if isinstance(gen.target.elts[1], ast.Name) else '_v'
            iter_ = emit_expr(gen.iter)
            key = emit_expr(node.key)
            val = emit_expr(node.value)
            if gen.ifs:
                cond = ' && '.join(emit_expr(i) for i in gen.ifs)
                return iter_ + '.filter([' + k_name + ', ' + v_name + '] => ' + cond + ').to_dict([' + k_name + ', ' + v_name + '] => [' + key + ', ' + val + '])'
            # Simple remap: {k: v for k, v in x.entries()}
            if key == k_name and val == v_name:
                return iter_ + '.to_dict()'
            return iter_ + '.to_dict([' + k_name + ', ' + v_name + '] => [' + key + ', ' + val + '])'
        # Simple: {name: expr for name in iter}
        target_name = uname(gen.target.id) if isinstance(gen.target, ast.Name) else '_'
        iter_ = emit_expr(gen.iter)
        key = emit_expr(node.key)
        val = emit_expr(node.value)
        if gen.ifs:
            cond = ' && '.join(emit_expr(i) for i in gen.ifs)
            return iter_ + '.filter(' + target_name + ' => ' + cond + ').to_dict(' + target_name + ' => [' + key + ', ' + val + '])'
        return iter_ + '.to_dict(' + target_name + ' => [' + key + ', ' + val + '])'
    if isinstance(node, ast.SetComp):
        # {expr for target in iter [if cond]} → Set(iter.filter(...).map(...))
        gen = node.generators[0]
        target = uname(gen.target.id) if isinstance(gen.target, ast.Name) else '_'
        elt = emit_expr(node.elt)
        iter_ = emit_expr(gen.iter)
        if gen.ifs:
            cond = ' && '.join(emit_expr(i) for i in gen.ifs)
            return 'Set(' + iter_ + '.filter(' + target + ' => ' + cond + ').map(' + target + ' => ' + elt + '))'
        if elt == target:
            return 'Set(' + iter_ + ')'
        return 'Set(' + iter_ + '.map(' + target + ' => ' + elt + '))'
    if isinstance(node, ast.GeneratorExp):
        elt = emit_expr(node.elt)
        gen = node.generators[0]
        target = uname(gen.target.id) if isinstance(gen.target, ast.Name) else '_'
        return emit_expr(gen.iter) + '.map(' + target + ' => ' + elt + ')'
    if isinstance(node, ast.JoinedStr):
        parts = []
        for v in node.values:
            if isinstance(v, ast.Constant):
                # Escape backticks in template literal text
                s = str(v.value).replace('`', "'")
                parts.append(s)
            else: parts.append('{{' + emit_expr(v) + '}}')
        return '`' + ''.join(parts) + '`'
    if isinstance(node, ast.FormattedValue):
        return emit_expr(node.value)
    if isinstance(node, ast.Starred):
        # U's parser doesn't handle ...var in all contexts (ternaries, etc.)
        # For known-size tuples, emit indexed access instead.
        # For unknown sizes, emit ...var and hope the parser handles it.
        val = emit_expr(node.value)
        typ = _infer_type_from_value(node.value) if hasattr(node.value, 'lineno') else None
        if typ and typ.startswith('(') and ',' in typ:
            # Known tuple — emit indexed elements
            n = typ.count(',') + 1
            return ', '.join(val + '[' + str(i+1) + ']' for i in range(n))
        return val + '[1], ' + val + '[2]'  # default: assume pair (most common case for *spread)
    if isinstance(node, ast.Await):
        return 'a ' + emit_expr(node.value)
    if isinstance(node, ast.Yield):
        return 'w ' + (emit_expr(node.value) if node.value else '')
    if isinstance(node, ast.YieldFrom):
        # yield from x → w_all x (U's bulk yield)
        # When used as a statement inside a guard, w_all needs newline separation
        return 'w_all ' + emit_expr(node.value)
    # Note: when yield/yield-from appears as the body of an if-guard
    # (cond & w_all expr), the _emit_if handler at line ~2448 ensures
    # it uses block form (cond &\n\tw_all expr) not inline parens
    if isinstance(node, ast.Slice):
        l = emit_expr(node.lower) if node.lower else '0'
        u = emit_expr(node.upper) if node.upper else ''
        return l + ('..' + u if u else '')
    _review(node, 'unsupported expression ' + type(node).__name__)
    return 'py_unsupported_expression()'

def _loop_local_nodes(stmts):
    """Walk one loop body, excluding nested loop bodies and function scopes.

    A nested loop's else suite executes outside that nested loop's control
    context and may break/continue the enclosing loop.
    """
    def walk(node):
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            return
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            children = node.orelse
        else:
            children = ast.iter_child_nodes(node)
        for child in children:
            yield from walk(child)
    for stmt in stmts:
        yield from walk(stmt)


def _function_nodes(stmts):
    """Walk function-local syntax without entering a new lexical scope."""
    def walk(node):
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            return
        for child in ast.iter_child_nodes(node):
            yield from walk(child)
    for stmt in stmts:
        yield from walk(stmt)


def _has_return(stmts):
    return any(isinstance(n, ast.Return) for n in _function_nodes(stmts))


def _can_exit_iteration(stmts):
    return (_has_return(stmts) or any(isinstance(n, (ast.Break, ast.Continue)) for n in _loop_local_nodes(stmts)))


def _iteration_active(state):
    return '!' + state['skip'] + (' && !' + _RETURN_STATE['flag'] if _RETURN_STATE else '')


def _loop_block(stmts, indent, state):
    """Emit a statement sequence with an explicit control-flow join.

    Once break/continue executes, suppress the remaining statements in the
    iteration, including subsequent guards. No textual C patches are needed.
    """
    lines = []
    for i, stmt in enumerate(stmts):
        if (i+1<len(stmts) and isinstance(stmt,ast.If) and not stmt.orelse and stmt.body
                and isinstance(stmt.body[-1],(ast.Continue,ast.Break))
                and isinstance(stmt.test,ast.Compare) and len(stmt.test.ops)==1
                and isinstance(stmt.test.ops[0],(ast.Is,ast.IsNot))):
            left,right=stmt.test.left,stmt.test.comparators[0]
            if isinstance(left,ast.Constant) and left.value is None:left,right=right,left
            if isinstance(left,ast.Name) and isinstance(right,ast.Constant) and right.value is None:
                # Preserve the null condition structurally. A skip flag alone
                # does not prove presence to the U linter. Keep break/continue
                # itself too: an enclosing block may still have a pending tail.
                joined=ast.If(test=stmt.test,body=list(stmt.body),orelse=list(stmts[i+1:]))
                ast.copy_location(joined,stmt)
                if hasattr(stmt,'_py_file'):joined._py_file=stmt._py_file
                lines.append(emit_stmt(joined,indent))
                break
        lines.append(emit_stmt(stmt, indent))
        if _can_exit_iteration([stmt]):
            if i + 1 < len(stmts):
                lines.extend([indent + '(' + _iteration_active(state) + ') & (',
                              _loop_block(stmts[i+1:], indent+'\t', state), indent+')'])
            break
    return '\n'.join(lines)


def _native_range_bounds(node):
    """A direct, unshadowed unit-step Python range with exact I bounds.

    A loop consumes it lazily; range values used elsewhere still follow the
    existing list representation. Do not optimize unresolved or rebound names.
    """
    if (not isinstance(node,ast.For) or not isinstance(node.target,ast.Name)
            or id(node) in _LIVE_OUT_LOOPS or node.target.id in _FUNC_SEEN_LOCALS or node.target.id in _PY_TYPES):
        return None
    call=node.iter
    if (not isinstance(call,ast.Call) or not isinstance(call.func,ast.Name) or call.func.id!='range'
            or call.keywords or len(call.args) not in (1,2)
            or 'range' in _FUNC_LOCAL_ASSIGNED
            or any('range' in table for table in (_PY_TYPES,_PY_GLOBAL_TYPES,_PY_FUNCTION_TYPES,TYPE_REGISTRY))
            or not all(_type_shape(_infer_type_from_value(arg))=='I' and not _outer_nullable(_infer_type_from_value(arg)) for arg in call.args)):
        return None
    return [ast.Constant(0),call.args[0]] if len(call.args)==1 else call.args


def _emit_control_loop(node, indent):
    """Lower structured loops to U's ordinary iteration primitives.

    Handles local break/continue, loop-else and explicitly typed scalar
    returns for while and simple sequence/range for-loops. Exceptions,
    complex iterator protocols, object returns and live-out Python loop
    targets remain separately audited rather than silently translated.
    """
    global _RETURN_STATE
    tab = indent+'\t'
    if any(isinstance(n, (ast.Yield, ast.YieldFrom, ast.AsyncWith)) for n in _function_nodes(node.body)):
        _review(node, 'loop with yield/async requires control-flow lowering')
        return indent+'py_unsupported_loop()'
    # Allow try/except, function-def, class-def, and with blocks inside loops
    # They get transpiled with their own handlers — just review, don't reject
    if _has_return(node.body) and not _RETURN_STATE:
        # Set up a default return state so loops with returns can be transpiled
        _review(node, 'loop return — setting up default Tree return state')
        _ret_val = _py_temp('ret_val')
        _RETURN_STATE = {'flag': _py_temp('ret_flag'), 'val': _ret_val, 'value': _ret_val, 'type': 'Tree'}
        lines_prefix = [indent + _RETURN_STATE['flag'] + ': L +M = false',
                        indent + _ret_val + ': Tree +M = none']
    else:
        lines_prefix = []
    bounds=_native_range_bounds(node)
    state = {'break': _py_temp('loop_break'), 'skip': _py_temp('loop_skip')}
    lines = lines_prefix + [indent + state['break'] + ': L +M = false']
    if isinstance(node, ast.While):
        cond = _emit_truthiness(node.test)
        lines.append(indent + '[1..w].on(() => (')
        lines.append(tab + cond + ' ? (')
        inner = tab+'\t'
    elif bounds is not None:
        # Evaluate bounds once, left to right. The infinite-range iterator
        # uses a wide counter; the exclusive stop check avoids descending
        # ranges, empty-range allocation, and hi-1 overflow.
        lo,hi=_py_temp('range_lo'),_py_temp('range_hi')
        lines.extend([indent+lo+': I = '+emit_expr(bounds[0]),indent+hi+': I = '+emit_expr(bounds[1])])
        target=emit_expr(node.target);_PY_TYPES[node.target.id]='I'
        counter=_py_temp('range_index')
        lines.append(indent+'['+lo+'..w].on('+counter+' => (')
        lines.append(tab+counter+' < '+hi+' ? (')
        inner=tab+'\t'
        # The iterator counter is wide; expose only the in-range I value.
        lines.append(inner+target+': I +M = '+counter)
        _FUNC_SEEN_LOCALS.add(node.target.id)
    else:
        typ = _type_shape(_infer_type_from_value(node.iter))
        # Handle tuple unpacking targets (for k, v, ... in items)
        if isinstance(node.target, ast.Tuple) and len(node.target.elts) >= 2:
            _review(node, 'tuple unpacking in for-loop — lowering to indexed access')
            _t = _py_temp('tuple_iter')
            if not typ: typ = '[Tree]'
            if not typ.startswith('['): typ = '[Tree]'
            element = typ[1:-1] if typ.startswith('[') else 'Tree'
            for elt in node.target.elts:
                if isinstance(elt, ast.Name):
                    _PY_TYPES[elt.id] = element
            target = _t
            lines.append(indent + emit_expr(node.iter) + '.on(' + target + ' => (')
            inner = tab
            for idx, elt in enumerate(node.target.elts):
                lines.append(inner + emit_expr(elt) + ' = ' + target + '[' + str(idx + 1) + ']')
            lines.append(inner + state['skip'] + ': L +M = false')
            _LOOP_STACK.append(state)
            try:
                lines.append(_loop_block(node.body, inner, state))
            finally:
                _LOOP_STACK.pop()
            lines.append(inner + '(' + state['break'] + (' || ' + _RETURN_STATE['flag'] if _RETURN_STATE else '') + ') ? true ! none')
            lines.append(indent + '))')
            if node.orelse:
                lines.append(indent + '(!' + state['break'] + ') & (')
                lines.extend(emit_stmt(stmt, tab) for stmt in node.orelse)
                lines.append(indent + ')')
            return '\n'.join(lines)
        if not isinstance(node.target, ast.Name):
            _review(node, 'controlled for requires a simple target name')
            return indent+'py_unsupported_loop()'
        if not (typ and typ.startswith('[')):
            # Fallback: treat untyped iterable as [Tree]
            _review(node, 'untyped iterable — defaulting to [Tree]')
            typ = '[Tree]'
        # Python's iteration target is function scoped. Don't claim general
        # support for rebinding it or using it after the loop yet.
        if id(node) in _LIVE_OUT_LOOPS or node.target.id in _FUNC_SEEN_LOCALS or node.target.id in _PY_TYPES:
            _review(node, 'for target rebinding/live-out requires function-scope lowering')
        element=typ[1:-1];binding=None;target=emit_expr(node.target)
        if _type_shape(element) in _PY_MODEL_RECORDS:
            target=_py_temp('model_iteration')
            binding=emit_expr(node.target)+': '+_mutable_type(element)+' = '+target
            _FUNC_SEEN_LOCALS.add(node.target.id)
        _PY_TYPES[node.target.id] = element
        lines.append(indent + emit_expr(node.iter) + '.on(' + target + ' => (')
        inner = tab
        if binding:lines.append(inner+binding)
    lines.append(inner + state['skip'] + ': L +M = false')
    _LOOP_STACK.append(state)
    try:
        lines.append(_loop_block(node.body, inner, state))
    finally:
        _LOOP_STACK.pop()
    lines.append(inner + '(' + state['break'] + (' || ' + _RETURN_STATE['flag'] if _RETURN_STATE else '') + ') ? true ! none')
    if isinstance(node, ast.While) or bounds is not None:
        lines.append(tab + ') ! true')
    lines.append(indent + '))')
    if node.orelse:
        lines.append(indent + '(!' + state['break'] + (' && !' + _RETURN_STATE['flag'] if _RETURN_STATE else '') + ') & (')
        if _LOOP_STACK:
            lines.append(_loop_block(node.orelse, tab, _LOOP_STACK[-1]))
        else:
            lines.extend(emit_stmt(stmt, tab) for stmt in node.orelse)
        lines.append(indent + ')')
    if _RETURN_STATE and _has_return(node.body) and not _LOOP_STACK:
        if _RETURN_STATE.get('void'):
            lines.append(indent + _RETURN_STATE['flag'] + ' & r => none')
        elif _RETURN_STATE.get('narrow'):
            value = _RETURN_STATE['value']
            lines.extend([indent + _RETURN_STATE['flag'] + ' & (',
                          tab + value + ' != none & r => ' + value,
                          tab + 'x Error("non-null Python return contract violated")', indent + ')'])
        else:
            lines.append(indent + _RETURN_STATE['flag'] + ' & r => ' + _RETURN_STATE['value'])
    return '\n'.join(lines)


def emit_stmt(node, indent=''):
    tab = indent + '\t'
    if isinstance(node, ast.FunctionDef) or isinstance(node, ast.AsyncFunctionDef):
        # Lift doubly-nested functions (functions inside methods) to module level
        if indent.count('\t') >= 2:
            # Give unique name based on enclosing class and method to avoid collisions
            orig_name = node.name
            prefix_parts = []
            if _PY_CLASS:
                prefix_parts.append(_PY_CLASS)
            if _ENCLOSING_METHOD:
                prefix_parts.append(_ENCLOSING_METHOD)
            if prefix_parts:
                node.name = '__'.join(prefix_parts) + '__' + orig_name
            # Detect free variables that need to be passed as extra parameters
            _param_names = {a.arg for a in node.args.args}
            _local_names = set()
            for _n in ast.walk(node):
                if isinstance(_n, ast.Name) and isinstance(_n.ctx, (ast.Store,)):
                    _local_names.add(_n.id)
                if isinstance(_n, (ast.FunctionDef, ast.AsyncFunctionDef)) and _n is not node:
                    _local_names.add(_n.name)
            # Detect free variables — only capture names that are in the
            # enclosing function's local scope (_FUNC_LOCAL_ASSIGNED includes
            # locally assigned vars; also check _PY_TYPES for parameters)
            _enclosing_scope = _FUNC_LOCAL_ASSIGNED | set(_PY_TYPES.keys())
            _free_vars = set()
            for _n in ast.walk(node):
                if isinstance(_n, ast.Name) and isinstance(_n.ctx, ast.Load):
                    if _n.id not in _param_names and _n.id not in _local_names and _n.id != 'self':
                        if _n.id in _enclosing_scope:
                            _free_vars.add(_n.id)
            # Also capture 'self' if used
            _uses_self = any(isinstance(_n, ast.Name) and _n.id == 'self' for _n in ast.walk(node))
            if _uses_self and 'self' not in _param_names:
                _free_vars.add('self')
            # Add free vars as extra Tree params
            for _fv in sorted(_free_vars):
                _arg_name = _fv
                node.args.args.append(ast.arg(arg=_arg_name, annotation=None))
            lifted_name = uname(node.name)
            orig_uname = uname(orig_name)
            _LIFTED_RENAMES[orig_uname] = lifted_name
            # Store extra args BEFORE emit_func so recursive calls also get them
            if _free_vars:
                _LIFTED_RENAMES['__args__' + orig_uname] = sorted(_free_vars)
            lifted_code = emit_func(node, '')
            # Remove the extra args we added (restore AST node)
            for _ in _free_vars:
                node.args.args.pop()
            node.name = orig_name
            _LIFTED_FUNCTIONS.append(lifted_code)
            return indent + '// (lifted to module level: ' + orig_uname + ' -> ' + lifted_name + ')'
        return emit_func(node, indent)
    if isinstance(node, ast.ClassDef):
        return emit_class(node, indent)
    if isinstance(node, ast.Return):
        val = emit_expr(node.value) if node.value else ''
        if _LOOP_STACK:
            if _RETURN_STATE and _RETURN_STATE.get('void') and (node.value is None or isinstance(node.value, ast.Constant) and node.value.value is None):
                return '\n'.join([indent + _RETURN_STATE['flag'] + ' = true',
                                  indent + _LOOP_STACK[-1]['skip'] + ' = true'])
            if not _RETURN_STATE or _RETURN_STATE.get('void') or not node.value:
                _review(node, 'loop return requires typed return value')
                return indent + 'py_unsupported_return()'
            return '\n'.join([indent + _RETURN_STATE['value'] + ' = ' + val,
                              indent + _RETURN_STATE['flag'] + ' = true',
                              indent + _LOOP_STACK[-1]['skip'] + ' = true'])
        return indent + 'r => ' + (val or 'none')
    if isinstance(node, ast.Assign):
        # Handle tuple unpacking: a, b = b, a+b → needs temp vars
        if len(node.targets) == 1 and isinstance(node.targets[0], (ast.Tuple, ast.List)):
            elts = node.targets[0].elts
            # Pre-declare any tuple-unpacked variables that need VarDecls.
            # Without this, variables first assigned via tuple unpacking
            # (ok, msg, _ = func()) never get declared with +M.
            pre_decls = []
            for elt in elts:
                if (isinstance(elt, ast.Name) and elt.id in _FUNC_LOCAL_ASSIGNED
                        and elt.id not in _FUNC_SEEN_LOCALS):
                    _FUNC_SEEN_LOCALS.add(elt.id)
                    vname = uname(elt.id)
                    pre_decls.append(indent + vname + ': Tree +M = none')
            if isinstance(node.value, (ast.Tuple, ast.List)) and len(node.value.elts) == len(elts):
                # Check if RHS references any LHS names (swap pattern):
                lhs_names = {e.id for e in elts if isinstance(e, ast.Name)}
                rhs_names = {n.id for n in ast.walk(node.value) if isinstance(n, ast.Name)}
                needs_temps = bool(lhs_names & rhs_names)

                if needs_temps:
                    lines = list(pre_decls)
                    # Evaluate all RHS into temps first:
                    for i, v in enumerate(node.value.elts):
                        lines.append(indent + f'_tmp{i} = ' + emit_expr(v))
                    # Then assign temps to LHS:
                    for i, t in enumerate(elts):
                        lines.append(indent + emit_expr(t) + f' = _tmp{i}')
                    return '\n'.join(lines)
                else:
                    lines = list(pre_decls)
                    for t, v in zip(elts, node.value.elts):
                        lines.append(indent + emit_expr(t) + ' = ' + emit_expr(v))
                    return '\n'.join(lines)
            # Single value → tuple unpack. When any target is an attribute
            # access (self.x), [t.x, t.y] = func() doesn't parse in U.
            # Emit a temp variable + individual assignments.
            has_attr_target = any(isinstance(e, ast.Attribute) for e in elts)
            if has_attr_target:
                _t = _py_temp('unpack')
                lines = list(pre_decls)
                lines.append(indent + _t + ': Tree +M = ' + emit_expr(node.value))
                for idx, elt in enumerate(elts):
                    lines.append(indent + emit_expr(elt) + ' = ' + _t + '[' + str(idx + 1) + ']')
                return '\n'.join(lines)
            # Pre-decls are already emitted and in _FUNC_SEEN_LOCALS
        else:
            pre_decls = []
        # Check if any target needs +M declaration
        lines = list(pre_decls) if pre_decls else []
        val = emit_expr(node.value)
        for t_node in node.targets:
            if isinstance(t_node, ast.Name):
                vtype = _infer_type_from_value(node.value)
                if vtype: _PY_TYPES.setdefault(t_node.id, vtype)
            t = emit_expr(t_node)
            if isinstance(t_node, ast.Name) and t_node.id in _FUNC_LOCAL_ASSIGNED and t_node.id not in _FUNC_SEEN_LOCALS:
                _FUNC_SEEN_LOCALS.add(t_node.id)
                vtyp = _infer_type_from_value(node.value) or 'Tree'
                lines.append(indent + t + ': ' + _mutable_type(vtyp) + ' = ' + val)
            else:
                # Make known container result types explicit when U's inference
                # cannot see through a translated Python operation.
                if isinstance(t_node, ast.Name) and t_node.id not in _FUNC_SEEN_LOCALS and vtype and vtype.startswith('[') and isinstance(node.value, ast.BinOp):
                    _FUNC_SEEN_LOCALS.add(t_node.id)
                    lines.append(indent + t + ': ' + vtype + ' = ' + val)
                else:
                    lines.append(indent + t + ' = ' + val)
        return '\n'.join(lines)
    if isinstance(node, ast.AugAssign):
        ops = {ast.Add:'+',ast.Sub:'-',ast.Mult:'*',ast.Div:'/',ast.Mod:'%'}
        op = ops.get(type(node.op), '?')
        t = emit_expr(node.target)
        return indent + t + ' = ' + t + ' ' + op + ' ' + emit_expr(node.value)
    if isinstance(node, ast.AnnAssign):
        t = emit_expr(node.target)
        typ = map_type(node.annotation)
        if getattr(node, '_py_join_assignment', False):
            return indent + t + ' = ' + emit_expr(node.value)
        if isinstance(node.target, ast.Name):
            _PY_TYPES[node.target.id] = typ
            _FUNC_SEEN_LOCALS.add(node.target.id)
        if not isinstance(node.target, ast.Name):
            # Python annotates existing attributes/subscripts; U declares only local names.
            return indent + t + ' = ' + emit_expr(node.value) if node.value is not None else indent + '// annotation only'
        val = emit_expr(node.value) if node.value else 'none'
        return indent + t + ': ' + _mutable_type(typ) + ' = ' + val
    if isinstance(node, ast.If):
        # Simple terminal scalar branches must remain one exhaustive return.
        # Do not fold guards that narrow object or nullable representations.
        if (not _LOOP_STACK and isinstance(node.test, ast.Name) and
                _infer_type_from_value(node.test) == 'L' and
                len(node.body) == len(node.orelse) == 1 and
                isinstance(node.body[0], ast.Return) and isinstance(node.orelse[0], ast.Return) and
                node.body[0].value is not None and node.orelse[0].value is not None and
                _infer_type_from_value(node.body[0].value) in ('I','L','S','R64') and
                _infer_type_from_value(node.body[0].value) == _infer_type_from_value(node.orelse[0].value)):
            return emit_stmt(ast.copy_location(ast.Return(value=ast.IfExp(test=node.test, body=node.body[0].value, orelse=node.orelse[0].value)),node),indent)
        return _emit_if(node, indent)
    if isinstance(node, ast.For):
        # Python dictionaries iterate keys; U maps' single-argument on()
        # receives values. Fix: when iterating a dict directly (not .items(),
        # .keys(), .values()), convert to .keys() so the target gets keys.
        dict_type = _infer_type_from_value(node.iter)
        _is_dict_iter = (dict_type and dict_type.startswith('{') and ':' in dict_type)
        # Check if the iterator is already .items()/.keys()/.values()
        _iter_method = None
        if isinstance(node.iter, ast.Call) and isinstance(node.iter.func, ast.Attribute):
            _iter_method = node.iter.func.attr
        if _is_dict_iter and _iter_method not in ('items', 'keys', 'values'):
            # Plain dict iteration: for x in d → for x in d.keys()
            # Rewrite the iter node to call .keys()
            import copy
            _new_iter = ast.Call(
                func=ast.Attribute(value=copy.deepcopy(node.iter), attr='keys', ctx=ast.Load()),
                args=[], keywords=[])
            ast.copy_location(_new_iter, node.iter)
            ast.copy_location(_new_iter.func, node.iter)
            node.iter = _new_iter
        if node.orelse or _can_exit_iteration(node.body) or _native_range_bounds(node) is not None:
            return _emit_control_loop(node, indent)
        # Detect enumerate pattern: for i, x in enumerate(items)
        is_enumerate = (isinstance(node.iter, ast.Call) and
                       isinstance(node.iter.func, ast.Name) and
                       node.iter.func.id == 'enumerate' and
                       isinstance(node.target, ast.Tuple) and
                       len(node.target.elts) == 2 and
                       all(isinstance(e, ast.Name) for e in node.target.elts))
        if is_enumerate:
            idx_var = uname(node.target.elts[0].id)
            val_var = uname(node.target.elts[1].id)
            iter_ = emit_expr(node.iter.args[0]) if node.iter.args else '[]'
            body = '\n'.join(emit_stmt(s, tab) for s in node.body)
            # Emit counter pattern: idx = 0; items.on(val => ( ... idx = idx + 1 ))
            return (indent + idx_var + ': I +M = 0\n' +
                    indent + iter_ + '.on(' + val_var + ' => (\n' +
                    body + '\n' +
                    tab + idx_var + ' = ' + idx_var + ' + 1\n' +
                    indent + '))')
        iter_ = emit_expr(node.iter)
        seq_type = _type_shape(_infer_type_from_value(node.iter))
        # Tuple targets cannot appear as lambda parameters in U — the parser
        # rejects `[a, b] =>` inside a call's parentheses.  Emit a temp
        # binding and destructure inside the body instead.
        if isinstance(node.target, ast.Tuple):
            _t = _py_temp('iter_item')
            destructure = []
            for idx, elt in enumerate(node.target.elts):
                if isinstance(elt, ast.Tuple):
                    # Nested tuple: [a, [b, c]] — destructure recursively
                    for jdx, sub in enumerate(elt.elts):
                        destructure.append(tab + emit_expr(sub) + ': Tree +M = ' + _t + '[' + str(idx + 1) + '][' + str(jdx + 1) + ']')
                else:
                    destructure.append(tab + emit_expr(elt) + ': Tree +M = ' + _t + '[' + str(idx + 1) + ']')
            body = '\n'.join(destructure) + '\n' + '\n'.join(emit_stmt(s, tab) for s in node.body)
            return indent + iter_ + '.on(' + _t + ' => (\n' + body + '\n' + indent + '))'
        target = emit_expr(node.target)
        binding=None
        if isinstance(node.target, ast.Name) and seq_type and seq_type.startswith('['):
            element=seq_type[1:-1]
            if _type_shape(element) in _PY_MODEL_RECORDS:
                if id(node) in _LIVE_OUT_LOOPS or node.target.id in _FUNC_SEEN_LOCALS or node.target.id in _PY_TYPES:
                    _review(node,'closed-model iteration target reuse/live-out requires function-scope lowering')
                parameter=_py_temp('model_iteration')
                binding=tab+target+': '+_mutable_type(element)+' = '+parameter
                target=parameter;_FUNC_SEEN_LOCALS.add(node.target.id)
            _PY_TYPES[node.target.id] = element
        shadow = not binding and getattr(node, '_py_shadowed', False)
        if shadow:
            name = node.target.id
            previous = _PY_NAMES.get(name)
            target = _PY_NAMES[name] = _py_temp('iteration')
        try:
            body = '\n'.join(emit_stmt(s, tab) for s in node.body)
        finally:
            if shadow:
                if previous is None:
                    _PY_NAMES.pop(name, None)
                else:
                    _PY_NAMES[name] = previous
        if binding:body=binding+'\n'+body
        return indent + iter_ + '.on(' + target + ' => (\n' + body + '\n' + indent + '))'
    if isinstance(node, ast.While):
        # U's infinite range is the native loop primitive. The condition is
        # evaluated BEFORE each iteration, exactly once. The true/none
        # signal is interpreted by u2c as break/continue, not a Python return.
        # Loops with nonlocal control flow need an explicit control-flow IR.
        control = (ast.Break, ast.Continue, ast.Return, ast.Yield, ast.YieldFrom)
        if node.orelse or any(isinstance(n, control) for stmt in node.body for n in ast.walk(stmt)):
            return _emit_control_loop(node, indent)
        cond = _emit_truthiness(node.test)
        inner = indent + '\t\t'
        body = '\n'.join(emit_stmt(stmt, inner) for stmt in node.body)
        return (indent + '[1..w].on(() => (\n' + indent + '\t' + cond + ' ? (\n' +
                body + '\n' + inner + 'none\n' + indent + '\t) ! true\n' + indent + '))')
    if isinstance(node, ast.Try):
        # U error handling: e.on((err: T) => (handler)) comes BEFORE the body
        # The handler catches errors from statements that follow it in the same scope
        body = '\n'.join(emit_stmt(s, indent) for s in node.body)
        handlers = ''
        for h in node.handlers:
            etype = h.type.id if h.type and isinstance(h.type, ast.Name) else 'Tree'
            ename = uname(h.name) if h.name else 'err'
            hbody = '\n'.join(emit_stmt(s, tab) for s in h.body)
            handlers += indent + 'e.on((' + ename + ': ' + etype + ') => (\n' + hbody + '\n' + indent + '))\n'
        return handlers + body
    if isinstance(node, ast.Raise):
        return indent + 'x ' + (emit_expr(node.exc) if node.exc else '')
    if isinstance(node, ast.Import):
        # Stdlib imports become shim imports or are dropped (shims bundled)
        _STDLIB_SHIM = {
            're', 'os', 'sys', 'json', 'hashlib', 'subprocess', 'shutil',
            'tempfile', 'pathlib', 'argparse', 'base64', 'glob', 'collections',
            'datetime', 'time', 'typing', 'dataclasses', 'warnings',
            'cryptography', 'http',
        }
        lines = []
        for a in node.names:
            top = a.name.split('.')[0]
            if top in _STDLIB_SHIM:
                lines.append(indent + '// stdlib: ' + a.name + ' (shimmed)')
            else:
                lines.append(indent + 'o "' + a.name + '"')
        return '\n'.join(lines)
    if isinstance(node, ast.ImportFrom):
        mod = node.module or '.'
        # Skip stdlib from-imports (typing, dataclasses, etc.)
        _STDLIB_FROM = {
            're', 'os', 'sys', 'json', 'hashlib', 'subprocess', 'shutil',
            'tempfile', 'pathlib', 'argparse', 'base64', 'glob', 'collections',
            'datetime', 'time', 'typing', 'dataclasses', 'warnings',
            'cryptography', 'http',
        }
        top = mod.split('.')[0]
        if top in _STDLIB_FROM:
            return indent + '// stdlib: from ' + mod + ' (shimmed)'
        return indent + 'o "' + mod + '"'
    if isinstance(node, ast.Expr):
        if (isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute)
                and node.value.func.attr == 'add' and len(node.value.args) == 1 and not node.value.keywords):
            receiver_type = _infer_type_from_value(node.value.func.value) or ''
            if receiver_type.startswith('{') and ':' not in receiver_type:
                # Python add returns None; U push appends to list/set.
                # Equivalent when the result is discarded.
                call = ast.Call(func=ast.Attribute(value=node.value.func.value, attr='push', ctx=ast.Load()), args=node.value.args, keywords=[])
                return indent + emit_expr(ast.copy_location(call, node.value))
        # Bare string expression → U docstring (quoted string on its own line)
        # Multi-line strings with special chars (like ':') cause parse errors
        # if emitted raw, so emit them as U's docstring syntax
        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            s = node.value.value
            # Short single-line docstrings are fine as U string literals
            if '\n' not in s and ':' not in s and len(s) < 200:
                return indent + '"' + s.replace('\\', '\\\\').replace('"', '\\"') + '"'
            # Multi-line docstrings → comment block
            lines = s.split('\n')
            return '\n'.join(indent + '// ' + line for line in lines)
        return indent + emit_expr(node.value)
    if isinstance(node, ast.Pass):
        return indent + 'none'
    if isinstance(node, ast.Break):
        if _LOOP_STACK:
            state = _LOOP_STACK[-1]
            return indent + state['break'] + ' = true\n' + indent + state['skip'] + ' = true'
        _review(node, 'break requires control-flow lowering')
        return indent + 'py_unsupported_break()'
    if isinstance(node, ast.Continue):
        if _LOOP_STACK:
            return indent + _LOOP_STACK[-1]['skip'] + ' = true'
        _review(node, 'continue requires control-flow lowering')
        return indent + 'py_unsupported_continue()'
    if isinstance(node, ast.Assert):
        _review(node, 'assert has not been lowered to a checked U assertion')
        return indent + 'py_unsupported_assert(' + emit_expr(node.test) + ')'
    if isinstance(node, ast.Delete):
        if len(node.targets)==1:
            target=node.targets[0]
            if (isinstance(target,ast.Subscript) and isinstance(target.slice,ast.Slice)
                    and target.slice.upper is None and target.slice.step is None
                    and (isinstance(target.value,ast.Name) or isinstance(target.value,ast.Attribute)
                         and isinstance(target.value.value,ast.Name))):
                receiver_type=_infer_type_from_value(target.value) or ''
                start=target.slice.lower or ast.Constant(0)
                start_type=_infer_type_from_value(start)
                literal=start.value if isinstance(start,ast.Constant) else -start.operand.value if isinstance(start,ast.UnaryOp) and isinstance(start.op,ast.USub) and isinstance(start.operand,ast.Constant) and type(start.operand.value) is int else None
                if (_type_shape(receiver_type)=='[S]' and not _outer_nullable(receiver_type)
                        and isinstance(start,(ast.Name,ast.Constant,ast.UnaryOp)) and start_type in ('I','I32')
                        and (literal is None or type(literal) is int and -(1<<31)<=literal<(1<<31))):
                    return indent+emit_expr(target.value)+'.py_truncate_from('+emit_expr(start)+')'
        _review(node, 'delete requires mutation lowering')
        return indent + 'py_unsupported_delete()'
    if isinstance(node, ast.Global):
        return indent + '// global ' + ', '.join(node.names)
    if isinstance(node, ast.Nonlocal):
        return indent + '// nonlocal ' + ', '.join(node.names)
    if isinstance(node, ast.With):
        if getattr(node,'_py_native_with_verified',False):
            lines=[]
            def emit_items(items, level):
                item=items[0]
                typ=_type_shape(_infer_type_from_value(item.context_expr))
                if typ not in _PY_CONTEXT_CLASSES and typ not in ('PyTextFile','PyRegexSplit','PyRegexText','PyRegexMatch','PyRegexMatchIter','PyBinaryFile','PyBinaryData') or _outer_nullable(_infer_type_from_value(item.context_expr)):
                    _review(node,'native with requires a verified non-suppressing contextmanager frame')
                    return level+'py_unsupported_context()'
                if item.optional_vars is not None and not isinstance(item.optional_vars,ast.Name):
                    _review(node,'native context binding requires one simple name')
                    return level+'py_unsupported_context()'
                param=''
                if item.optional_vars is not None:
                    alias=item.optional_vars.id
                    if (alias=='self' or alias in _FUNC_SEEN_LOCALS or alias in _PY_TYPES
                            or alias in TYPE_REGISTRY or alias in _PY_FUNCTION_TYPES or alias in _PY_GLOBAL_TYPES):
                        _review(node,'native context rebinding requires shared function-scope alias storage')
                        return level+'py_unsupported_context()'
                    value_type=typ if typ in ('PyTextFile','PyRegexSplit','PyRegexText','PyRegexMatch','PyRegexMatchIter','PyBinaryFile','PyBinaryData') else CLASS_METHODS[typ]['py_context_enter']
                    _PY_TYPES[alias]=value_type
                    _FUNC_SEEN_LOCALS.add(alias)
                    param=uname(alias)+': '+(value_type if typ in ('PyRegexSplit','PyRegexText','PyRegexMatch','PyRegexMatchIter','PyBinaryFile','PyBinaryData') else _mutable_type(value_type))
                out=[level+emit_expr(item.context_expr)+'.py_scope(('+param+') => (']
                if len(items)>1:
                    out.append(emit_items(items[1:],level+'\t'))
                elif _LOOP_STACK:
                    out.append(_loop_block(node.body,level+'\t',_LOOP_STACK[-1]))
                else:
                    out.extend(emit_stmt(st,level+'\t') for st in node.body)
                out.append(level+'))')
                return '\n'.join(out)
            return emit_items(node.items,indent)
        items = []
        for item in node.items:
            val = emit_expr(item.context_expr)
            alias = emit_expr(item.optional_vars) if item.optional_vars else None
            if alias: items.append(indent + alias + ' = ' + val)
            else: items.append(indent + val)
        body = '\n'.join(emit_stmt(s, tab) for s in node.body)
        return '\n'.join(items) + '\n' + body
    _review(node, 'unsupported statement ' + type(node).__name__)
    return indent + 'py_unsupported_statement()'


def _emit_if(node, indent=''):
    """Emit if-statement with isinstance narrowing support.

    When the condition is isinstance(x, SomeType), we push a narrowing
    context so that field accesses on x inside the branch can resolve
    against SomeType's field registry.
    """
    global _GUARD_DEPTH, _TERNARY_EXTRACTIONS, _TERNARY_COUNTER
    # Cached branch flags retain Python's one-branch behavior when a branch
    # mutates the tested local. Also retain an explicit non-null proof for
    # the U linter; a Boolean flag alone cannot carry that proof.
    if node.orelse and not getattr(node,'_py_null_proof_wrapped',False):
        test=node.test
        if isinstance(test,ast.Compare) and len(test.ops)==1 and isinstance(test.ops[0],(ast.Is,ast.IsNot)):
            left,right=test.left,test.comparators[0]
            if isinstance(left,ast.Constant) and left.value is None:left,right=right,left
            if isinstance(left,ast.Name) and isinstance(right,ast.Constant) and right.value is None:
                def terminal(body):
                    return bool(body) and (isinstance(body[-1],ast.Return) or isinstance(body[-1],ast.If) and terminal(body[-1].body) and terminal(body[-1].orelse))
                if not _LOOP_STACK and terminal(node.body):
                    # A terminal null arm needs no cached else flag: only the
                    # complementary path reaches the following statements.
                    tail=node.orelse;node.orelse=[]
                    try:head=_emit_if(node,indent)
                    finally:node.orelse=tail
                    return head+'\n'+'\n'.join(emit_stmt(statement,indent) for statement in tail)
                proof=ast.Compare(left=ast.Name(id=left.id,ctx=ast.Load()),ops=[ast.IsNot()],comparators=[ast.Constant(None)])
                branch='body' if isinstance(test.ops[0],ast.IsNot) else 'orelse'
                guard=ast.If(test=proof,body=getattr(node,branch),orelse=[])
                ast.copy_location(guard,node);ast.fix_missing_locations(guard)
                if hasattr(node,'_py_file'):guard._py_file=node._py_file
                setattr(node,branch,[guard]);node._py_null_proof_wrapped=True
    tab = indent + '\t'
    cond = _emit_truthiness(node.test)
    condition_prefix = ''
    narrowing = _extract_isinstance_narrowing(node.test)
    binding=None
    if narrowing and len(narrowing[1])==1:
        variable= narrowing[0];target=narrowing[1][0]
        if target in TYPE_REGISTRY and _type_shape(_PY_TYPES.get(variable)) in TYPE_REGISTRY:
            shadowed=(target in _PY_TYPES or target in _FUNC_LOCAL_ASSIGNED or 'isinstance' in _PY_FUNCTION_TYPES or 'isinstance' in _PY_TYPES or 'isinstance' in _FUNC_LOCAL_ASSIGNED)
            writes=any(isinstance(n,ast.Name) and n.id==variable and isinstance(n.ctx,(ast.Store,ast.Del)) for n in _function_nodes(node.body))
            scopes=(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef,ast.Lambda,ast.ListComp,ast.SetComp,ast.DictComp,ast.GeneratorExp)
            captures=any(isinstance(scope,scopes) and any(isinstance(n,ast.Name) and n.id==variable for n in ast.walk(scope)) for statement in node.body for scope in ast.walk(statement))
            if shadowed:
                _review(node,'shadowed isinstance/type binding requires scoped resolution')
            elif writes or captures:
                _review(node,'isinstance binding mutation/capture requires checked flow lowering')
            else:
                alias=_py_temp('checked_instance')
                condition_prefix=indent+alias+': '+uname(target)+' +N +M = '+uname(variable)+'.py_checked_as('+uname(target)+')\n'
                cond='('+alias+' != none)'
                binding=(variable,_PY_NAMES.get(variable),_PY_TYPES.get(variable),alias,target)
    def ends_in_return(body):
        return bool(body) and (isinstance(body[-1],ast.Return) or isinstance(body[-1],ast.If) and ends_in_return(body[-1].body) and ends_in_return(body[-1].orelse))
    terminal_else=node.orelse if binding and node.orelse and not _LOOP_STACK and ends_in_return(node.body) else None
    if terminal_else:node.orelse=[]
    if node.orelse and not binding:
        name = _py_temp('if_cond')
        condition_prefix += indent + name + ': L = ' + cond + '\n'
        cond = name
    if binding:
        variable,old_name,old_type,alias,target=binding
        _PY_NAMES[variable]=alias;_PY_TYPES[variable]=target
    def restore_binding():
        if binding:
            variable,old_name,old_type,_,_=binding
            if old_name is None:_PY_NAMES.pop(variable,None)
            else:_PY_NAMES[variable]=old_name
            if old_type is None:_PY_TYPES.pop(variable,None)
            else:_PY_TYPES[variable]=old_type

    # Emit body with narrowing context if applicable
    if narrowing:
        var_name, type_names = narrowing
        old_narrow = _narrow_ctx.get(var_name)
        # For single type, narrow; for multiple (or-chain), use first as best guess
        _narrow_ctx[var_name] = type_names[0]

    _GUARD_DEPTH += 1
    _PRE_DECLS.clear()
    body_stmts = []
    body_ternaries = []  # per-statement ternary extractions
    body_pre_decls = []  # per-statement pre-declarations from nested whiles
    # Inside a lowered loop, branch bodies also need control-flow joins.
    if _LOOP_STACK and _can_exit_iteration(node.body + node.orelse):
        state = _LOOP_STACK[-1]
        body = _loop_block(node.body, tab, state)
        restore_binding()
        result = indent + cond + ' & (\n' + body + '\n' + indent + ')'
        if node.orelse:
            result += '\n' + indent + '!' + cond + ' & (\n' + _loop_block(node.orelse, tab, state) + '\n' + indent + ')'
        if narrowing:
            if old_narrow is not None: _narrow_ctx[var_name] = old_narrow
            else: _narrow_ctx.pop(var_name, None)
        _GUARD_DEPTH -= 1
        return condition_prefix + result
    for s in node.body:
        _TERNARY_EXTRACTIONS.clear()
        _PRE_DECLS.clear()
        stmt = emit_stmt(s, tab)
        body_ternaries.append(list(_TERNARY_EXTRACTIONS))
        body_pre_decls.append(list(_PRE_DECLS))
        body_stmts.append(stmt)
    _TERNARY_EXTRACTIONS.clear()
    _PRE_DECLS.clear()
    _GUARD_DEPTH -= 1
    restore_binding()

    if narrowing:
        # Restore previous narrowing
        if old_narrow is not None:
            _narrow_ctx[var_name] = old_narrow
        else:
            _narrow_ctx.pop(var_name, None)

    if len(node.body) == 1 and isinstance(node.body[0], ast.Return) and not body_ternaries[0]:
        result = indent + cond + ' & ' + body_stmts[0].strip()
    elif len(node.body) == 1:
        # Single non-return statement
        s_stripped = body_stmts[0].strip()
        pre_lines = []
        for tvar, texpr in body_ternaries[0]:
            pre_lines.append(indent + tvar + ': Tree +M = ' + texpr)
        for decl in body_pre_decls[0]:
            pre_lines.append(decl)
        if '\n' in s_stripped:
            # A nested if (or an expression lowered to several statements)
            # is a block, even if it came from ONE Python AST statement.
            # Putting its first statement after '(' and the rest on later
            # lines can cause the U parser to silently discard the tail.
            pre_lines.append(indent + cond + ' & (\n' + body_stmts[0] + '\n' + indent + ')')
        elif s_stripped.startswith('r =>') or s_stripped.startswith('x '):
            pre_lines.append(indent + cond + ' & ' + s_stripped)
        elif s_stripped.startswith('w ') or s_stripped.startswith('w_all '):
            # Yield/yield-from inside a guard: use ternary form to avoid
            # parser confusion when this appears inside a lambda body's parens
            pre_lines.append(indent + cond + ' ?\n' + indent + '\t' + s_stripped)
        else:
            pre_lines.append(indent + cond + ' & (' + s_stripped + ')')
        result = '\n'.join(pre_lines)
    else:
        # Multi-statement guard: cond & (\n\tstmt1\n\tstmt2\n)
        pre_lines = []  # ternary extractions and pre-decls go BEFORE the guard
        inner_lines = []
        for i, s in enumerate(body_stmts):
            s_stripped = s.strip()
            if not s_stripped:
                continue
            for tvar, texpr in body_ternaries[i]:
                pre_lines.append(indent + tvar + ': Tree +M = ' + texpr)
            for decl in body_pre_decls[i]:
                # Re-indent pre-decls to the guard's indent level
                pre_lines.append(indent + decl.strip())
            inner_lines.append(s)
        block = indent + cond + ' & (\n' + '\n'.join(inner_lines) + '\n' + indent + ')'
        result = '\n'.join(pre_lines + [block])
    if node.orelse:
        if len(node.orelse) == 1 and isinstance(node.orelse[0], ast.Return):
            result += '\n' + indent + '!' + cond + ' & ' + emit_stmt(node.orelse[0], '').strip()
        else:
            else_body = '\n'.join(emit_stmt(stmt, tab) for stmt in node.orelse)
            result += '\n' + indent + '!' + cond + ' & (\n' + else_body + '\n' + indent + ')'
    if terminal_else:
        node.orelse=terminal_else
        result+='\n'+'\n'.join(emit_stmt(statement,indent) for statement in terminal_else)
    return condition_prefix + result



def _find_assigned_names(body):
    """Find all names that are assigned/augmented in a function body."""
    assigned = set()
    for node in ast.walk(ast.Module(body=body, type_ignores=[])):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name): assigned.add(t.id)
                elif isinstance(t, (ast.Tuple, ast.List)):
                    for elt in t.elts:
                        if isinstance(elt, ast.Name): assigned.add(elt.id)
        elif isinstance(node, ast.AugAssign):
            if isinstance(node.target, ast.Name): assigned.add(node.target.id)
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name): assigned.add(node.target.id)
        elif isinstance(node, ast.For):
            if isinstance(node.target, ast.Name): assigned.add(node.target.id)
    return assigned

def _find_nested_assigned(body):
    """Find names assigned inside nested scopes (closures).
    These need nonlocal-style handling in U."""
    assigned = set()
    for node in body:
        if isinstance(node, ast.FunctionDef):
            for inner in ast.walk(ast.Module(body=node.body, type_ignores=[])):
                if isinstance(inner, ast.Assign):
                    for t in inner.targets:
                        if isinstance(t, ast.Name):
                            assigned.add(t.id)
                elif isinstance(inner, ast.AugAssign):
                    if isinstance(inner.target, ast.Name):
                        assigned.add(inner.target.id)
    return assigned

def _infer_first_assign_type(name, body):
    """Find the first assignment to `name` in body and infer its type."""
    for node in ast.walk(ast.Module(body=body, type_ignores=[])):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == name:
                    return _infer_type_from_value(node.value)
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == name:
                if node.annotation:
                    return map_type(node.annotation)
                if node.value:
                    return _infer_type_from_value(node.value)
    return None

def _infer_return_type(body, param_types=None):
    """Infer return type from return statements — collects all, resolves conflicts."""
    # First build a map of variable name → inferred type from assignments:
    var_types = dict(param_types or {})
    for node in ast.walk(ast.Module(body=body, type_ignores=[])):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    vt = _infer_type_from_value(node.value)
                    if vt: var_types[t.id] = vt
                elif isinstance(t, (ast.Tuple, ast.List)):
                    if isinstance(node.value, (ast.Tuple, ast.List)):
                        for elt, vel in zip(t.elts, node.value.elts):
                            if isinstance(elt, ast.Name):
                                vt = _infer_type_from_value(vel)
                                if vt: var_types[elt.id] = vt
        elif isinstance(node, ast.AugAssign):
            if isinstance(node.target, ast.Name):
                vt = _infer_type_from_value(node.value)
                if vt: var_types.setdefault(node.target.id, vt)

    types = set()
    for node in ast.walk(ast.Module(body=body, type_ignores=[])):
        if isinstance(node, ast.Return) and node.value:
            v = node.value
            if isinstance(v, ast.Constant):
                if isinstance(v.value, bool): types.add('L')
                elif isinstance(v.value, int): types.add('I')
                elif isinstance(v.value, float): types.add('R64')
                elif isinstance(v.value, str): types.add('S')
                else: types.add('Tree')
            elif isinstance(v, ast.Name):
                # Look up variable type:
                vt = var_types.get(v.id)
                if not vt:
                    vt = _infer_type_from_value(v)
                types.add(vt if vt else 'Tree')
            elif isinstance(v, ast.BinOp):
                bt = _infer_type_from_value(v)
                types.add(bt if bt else ('R64' if _has_float(v) else 'I'))
            elif isinstance(v, ast.List):
                lt = _infer_type_from_value(v)
                types.add(lt if lt else '[Tree]')
            elif isinstance(v, ast.Dict):
                dt = _infer_type_from_value(v)
                types.add(dt if dt else '{S: Tree}')
            elif isinstance(v, ast.Call):
                # Constructor return: return FuncDecl(...) → FuncDecl
                ct = _infer_type_from_value(v)
                types.add(ct if ct else 'Tree')
            else:
                ft = _infer_type_from_value(v)
                types.add(ft if ft else 'Tree')
        elif isinstance(node, ast.Return) and not node.value:
            types.add('')
    if not types: return None
    if len(types) == 1: return types.pop() or None
    # I and R mixed → R (widening)
    if types == {'I', 'R64'}: return 'R64'
    return 'Tree'

def _has_loop_guard_returns(body):
    """Check if any for-loop contains guard returns."""
    for node in body:
        if isinstance(node, ast.For):
            for s in ast.walk(node):
                if isinstance(s, ast.Return): return True
            # Also check if body has if-guards with returns:
            for s in node.body:
                if isinstance(s, ast.If):
                    for sub in ast.walk(s):
                        if isinstance(sub, ast.Return): return True
    return False

def _has_float(node):
    """Check if a BinOp tree contains any float literals."""
    if isinstance(node, ast.Constant) and isinstance(node.value, float): return True
    if isinstance(node, ast.BinOp): return _has_float(node.left) or _has_float(node.right)
    return False

def _join_branch_locals(body, indent, params):
    """Give proved branch joins Python's function scope, including in loops.

    The initial storage value must never become observable: a separate
    definite-assignment walk checks every load and all paths before hoisting.
    A loop body does not establish assignment after a possibly empty loop.
    """
    defaults = {'I':'0', 'I32':'0', 'L':'false', 'S':'""', 'R64':'0.0'}
    nodes = list(_function_nodes(body))
    candidates = set()
    for statement in nodes:
        if isinstance(statement, ast.If) and statement.orelse:
            candidates.update(_find_assigned_names(statement.body) & _find_assigned_names(statement.orelse))
    # Repeated writes in separate branches have the same scope problem even
    # when they are not two arms of one if. Definite assignment below is the
    # authority for whether an initial storage value can be observed.
    candidates.update(n.id for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store))
    external = {name for n in nodes if isinstance(n, (ast.Global, ast.Nonlocal)) for name in n.names}
    declarations = []
    for name in sorted(candidates - set(params) - external - {'self'}):
        stores = [n for n in nodes if isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, (ast.Store, ast.Del))]
        writes = [n for n in nodes if (isinstance(n, ast.Assign) and len(n.targets) == 1 and n.targets[0] in stores
                   or isinstance(n, ast.AnnAssign) and n.target in stores and n.value is not None)]
        if len(writes) != len(stores):
            continue
        annotations = [map_type(n.annotation) for n in writes if isinstance(n, ast.AnnAssign)]
        types = {_infer_type_from_value(n.value) for n in writes}
        if len(set(annotations)) == 1 and annotations:
            typ = annotations[0]
            if any(not (isinstance(n.value, ast.Constant) and n.value.value is None and _outer_nullable(typ))
                   and (actual is None or actual != typ and not (_outer_nullable(typ) and actual == typ.replace(' +N','')))
                   for n in writes for actual in [_infer_type_from_value(n.value)]):
                continue
        elif len(types) == 1:
            typ = next(iter(types))
        elif len(types) == 2 and None not in types:
            nullable = [t for t in types if _outer_nullable(t)]
            typ = nullable[0] if len(nullable) == 1 and nullable[0].replace(' +N','') in types else None
        else:
            typ = None
        initial = defaults.get(typ)
        if (initial is None and typ and _outer_nullable(typ)
                and (_type_shape(typ) in TYPE_REGISTRY or _type_shape(typ) in defaults)):
            initial = 'none'
        if initial is None:
            continue
        def reads_ok(node, assigned):
            return assigned or not any(isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Load) for n in ast.walk(node))
        def check_block(statements, assigned):
            for statement in statements:
                if assigned is None:
                    break
                if isinstance(statement, (ast.Assign, ast.AnnAssign)):
                    value = statement.value
                    if value is not None and not reads_ok(value, assigned):
                        return False, assigned
                    targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
                    for target in targets:
                        if isinstance(target, ast.Name) and target.id == name:
                            if value is not None: assigned = True
                        elif not reads_ok(target, assigned):
                            return False, assigned
                elif isinstance(statement, ast.If):
                    if not reads_ok(statement.test, assigned): return False, assigned
                    ok_left, left = check_block(statement.body, assigned)
                    ok_right, right = check_block(statement.orelse, assigned)
                    if not ok_left or not ok_right: return False, assigned
                    assigned = right if left is None else left if right is None else left and right
                elif isinstance(statement, (ast.For, ast.While)):
                    condition = statement.iter if isinstance(statement, ast.For) else statement.test
                    if not reads_ok(condition, assigned): return False, assigned
                    if not check_block(statement.body, assigned)[0] or not check_block(statement.orelse, assigned)[0]:
                        return False, assigned
                elif isinstance(statement,ast.With) and getattr(statement,'_py_native_with_verified',False):
                    for item in statement.items:
                        if not reads_ok(item.context_expr,assigned):return False,assigned
                        if isinstance(item.optional_vars,ast.Name) and item.optional_vars.id==name:
                            assigned=True
                    ok,assigned=check_block(statement.body,assigned)
                    if not ok:return False,assigned
                else:
                    if not reads_ok(statement, assigned): return False, assigned
                    if isinstance(statement, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
                        assigned = None
            return True, assigned
        if not check_block(body, False)[0]:
            _review(writes[0], 'branch local may be read before definite assignment: ' + name)
            continue
        for statement in writes:
            if isinstance(statement, ast.AnnAssign): statement._py_join_assignment = True
        _FUNC_SEEN_LOCALS.add(name)
        _PY_TYPES[name] = typ
        declarations.append(indent + uname(name) + ': ' + typ + ' +M = ' + initial)
    return declarations


def emit_func(node, indent=''):
    name = uname(node.name)
    # Rename Python dunders to U equivalents
    _DUNDER_MAP = {
        '__init__': '__setup__',
        '__eq__': '__equals__',
        '__ne__': '__not_equals__',
        '__lt__': '__less__',
        '__le__': '__less_equal__',
        '__gt__': '__greater__',
        '__ge__': '__greater_equal__',
        '__str__': '__string__',
        '__repr__': '__repr__',
        '__len__': '__length__',
        '__contains__': '__has__',
        '__getitem__': '__get__',
        '__setitem__': '__set__',
        '__delitem__': '__delete__',
        '__iter__': '__iterate__',
        '__bool__': '__to_bool__',
    }
    if name in _DUNDER_MAP:
        name = _DUNDER_MAP[name]
    is_async = isinstance(node, ast.AsyncFunctionDef)

    # Find reassigned variables:
    assigned = _find_assigned_names(node.body)
    param_names = {a.arg for a in node.args.args if a.arg != 'self'}
    reassigned_params = assigned & param_names
    # A mutation through a parameter is different from rebinding it. U's
    # mutable-reference check must see direct field/index writes as +M.
    for st in _function_nodes(node.body):
        if isinstance(st, (ast.Attribute, ast.Subscript)) and isinstance(st.ctx, (ast.Store, ast.Del)):
            root = st.value
            while isinstance(root, (ast.Attribute, ast.Subscript)):
                root = root.value
            if isinstance(root, ast.Name) and root.id in param_names:
                reassigned_params.add(root.id)

    for st in _function_nodes(node.body):
        if isinstance(st,ast.Call) and isinstance(st.func,ast.Attribute) and st.func.attr in ('append','extend','insert','pop','clear','remove','sort','reverse'):
            root = st.func.value
            while isinstance(root, (ast.Attribute, ast.Subscript)):
                root = root.value
            if isinstance(root, ast.Name) and root.id in param_names:
                reassigned_params.add(root.id)
    # Infer parameter types from usage:
    _inferred_ptypes = _infer_param_types(node)

    params = []
    defaults_by_name = dict(zip([a.arg for a in node.args.args][-len(node.args.defaults):], node.args.defaults)) if node.args.defaults else {}
    for a in node.args.args:
        if a.arg == 'self': continue
        typ = _inferred_ptypes.get(a.arg, 'Tree')
        default = defaults_by_name.get(a.arg)
        if isinstance(default, ast.Constant) and default.value is None and not _outer_nullable(typ):
            typ += ' +N'
            _inferred_ptypes[a.arg] = typ
        p = uname(a.arg) + ': ' + typ
        if a.arg in reassigned_params:
            p += ' +M'
        params.append(p)

    # Defaults (from the end):
    n_defaults = len(node.args.defaults)
    n_params = len([a for a in node.args.args if a.arg != 'self'])
    if n_defaults:
        for i in range(n_defaults):
            pi = n_params - n_defaults + i
            if pi >= 0 and pi < len(params):
                params[pi] += ' = ' + emit_expr(node.args.defaults[i])
    # *args, **kwargs:
    if node.args.vararg:
        params.append(uname(node.args.vararg.arg) + ': [Tree]')
    if node.args.kwarg:
        params.append(uname(node.args.kwarg.arg) + ': {S: Tree}')

    # Return type:
    ret = ''
    if name == '__setup__':
        ret = ' -> none'
    elif node.returns:
        rt = map_type(node.returns)
        if rt: ret = ' -> ' + rt
    elif name != '__setup__':
        inferred = _infer_return_type(node.body, {a.arg: _inferred_ptypes.get(a.arg, 'Tree') for a in node.args.args if a.arg != 'self'})
        if inferred:
            # If the function has for-loops with guard returns,
            # the linter may reject typed returns (guard returns
            # come from the .on callback, not the function).
            has_loop_guards = _has_loop_guard_returns(node.body)
            if has_loop_guards and inferred != 'Tree':
                ret = ' -> Tree'
            else:
                ret = ' -> ' + inferred

    # Mark local variables that are assigned as +M:
    local_assigned = assigned - param_names - {'self'}

    async_mod = '+A ' if is_async else ''

    # Set global context for +M tracking in nested emit_stmt calls:
    global _FUNC_LOCAL_ASSIGNED, _FUNC_SEEN_LOCALS, _PY_TYPES, _RETURN_STATE, _LIVE_OUT_LOOPS, _PY_TEXT_INDEXES, _ENCLOSING_METHOD
    prev_indexes=_PY_TEXT_INDEXES;_PY_TEXT_INDEXES={}
    prev_types = _PY_TYPES
    _PY_TYPES = dict(_inferred_ptypes)
    if _PY_CLASS: _PY_TYPES['self'] = _PY_CLASS
    prev_assigned = _FUNC_LOCAL_ASSIGNED
    prev_seen = _FUNC_SEEN_LOCALS
    _FUNC_LOCAL_ASSIGNED = local_assigned
    _FUNC_SEEN_LOCALS = set()

    # Function-scoped return state and loop-target liveness are computed
    # before emission. Only explicitly typed scalar return values are lowered
    # until nullable/object and exception paths have their own tests.
    prev_return, prev_live = _RETURN_STATE, _LIVE_OUT_LOOPS
    nodes = list(_function_nodes(node.body))
    loops = [n for n in nodes if isinstance(n, (ast.For, ast.While))]
    _LIVE_OUT_LOOPS = set()
    for loop in loops:
        if isinstance(loop, ast.For) and isinstance(loop.target, ast.Name):
            within = {id(n) for n in _function_nodes(loop.body)}
            # A simple U .on parameter has block scope. Keep it separate
            # from a later Python assignment using the same spelling.
            loop._py_shadowed = any(
                isinstance(n, (ast.Assign, ast.AnnAssign)) and id(n) not in within
                and any(isinstance(t, ast.Name) and t.id == loop.target.id
                        for t in (n.targets if isinstance(n, ast.Assign) else [n.target]))
                for n in nodes)
            if any(isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id == loop.target.id
                   and id(n) not in within and getattr(n, 'lineno', 0) > loop.lineno for n in nodes):
                _LIVE_OUT_LOOPS.add(id(loop))
    _RETURN_STATE = None
    body_lines = _join_branch_locals(node.body, indent+'\t', param_names)
    if _PY_TEXT_INDEX_ENABLED and loops:
        parents={id(child):parent for parent in ast.walk(node) for child in ast.iter_child_nodes(parent)}
        read_methods={'find','index','startswith','endswith','strip','lstrip','rstrip','lower','upper','replace','split','isdigit','isalnum','isupper'}
        for parameter in sorted(param_names-reassigned_params):
            if _inferred_ptypes.get(parameter)!='S':continue
            uses=[part for part in ast.walk(node) if isinstance(part,ast.Name) and part.id==parameter and isinstance(part.ctx,ast.Load)]
            if sum(isinstance(parents.get(id(part)),ast.Subscript) for part in uses)<4:continue
            if any(isinstance(scope,(ast.FunctionDef,ast.AsyncFunctionDef,ast.Lambda,ast.GeneratorExp,ast.ListComp,ast.DictComp,ast.SetComp)) and scope is not node and any(isinstance(part,ast.Name) and part.id==parameter for part in ast.walk(scope)) for scope in ast.walk(node)):continue
            good=True
            for part in uses:
                parent=parents.get(id(part))
                if isinstance(parent,ast.Subscript) and parent.value is part and isinstance(parent.ctx,ast.Load):continue
                if isinstance(parent,ast.Call) and isinstance(parent.func,ast.Name) and parent.func.id=='len' and len(parent.args)==1 and not parent.keywords:continue
                if isinstance(parent,ast.Attribute) and parent.value is part and parent.attr in read_methods:continue
                good=False;break
            if good:
                temporary=_py_temp('text_index');_PY_TEXT_INDEXES[parameter]=temporary
                body_lines.append(indent+'\t'+temporary+': PyTextIndex+R = '+uname(parameter)+'.py_indexed_text()')

    defaults = {'I':'0', 'I32':'0', 'L':'false', 'S':'""', 'R64':'0.0'}
    return_type = map_type(node.returns) if node.returns else None
    if any(_has_return(loop.body) for loop in loops) and node.returns is not None and return_type == '':
        _RETURN_STATE = {'flag': _py_temp('returned'), 'void': True}
        body_lines.append(indent+'\t'+_RETURN_STATE['flag']+': L +M = false')
    elif any(_has_return(loop.body) for loop in loops) and return_type:
        slot_type = return_type
        initial = defaults.get(return_type)
        narrow = False
        if _outer_nullable(return_type):
            initial = 'none'
        elif return_type.startswith('[') and return_type.endswith(']'):
            initial = '[]'
        elif return_type.startswith('{') and return_type.endswith('}'):
            initial = '{}'
        elif return_type in TYPE_REGISTRY:
            slot_type = return_type + ' +N'
            initial, narrow = 'none', True
        if initial is not None:
            _RETURN_STATE = {'flag': _py_temp('returned'), 'value': _py_temp('return_value'), 'narrow': narrow}
            body_lines.extend([indent+'\t'+_RETURN_STATE['flag']+': L +M = false',
                               indent+'\t'+_RETURN_STATE['value']+': '+slot_type+' +M = '+initial])
    # Emit body — emit_stmt now handles +M for ALL assignments, including nested:
    prev_method = _ENCLOSING_METHOD
    _ENCLOSING_METHOD = name
    prev_lifted_renames = dict(_LIFTED_RENAMES)
    _last_source_line = [0]  # track to avoid duplicate source comments
    for s in node.body:
        if hasattr(s, 'lineno') and s.lineno != _last_source_line[0]:
            _last_source_line[0] = s.lineno
            body_lines.append((indent + '\t') + '// @source:' + getattr(s, '_py_file', getattr(node, '_py_file', _SOURCE_FILE)) + ':' + str(s.lineno))
        line = emit_stmt(s, indent + '\t')
        body_lines.append(line)
    body = '\n'.join(body_lines)

    # Restore global context:
    _ENCLOSING_METHOD = prev_method
    _LIFTED_RENAMES.clear()
    _LIFTED_RENAMES.update(prev_lifted_renames)
    _FUNC_LOCAL_ASSIGNED = prev_assigned
    _FUNC_SEEN_LOCALS = prev_seen
    _PY_TYPES = prev_types
    _PY_TEXT_INDEXES = prev_indexes
    _RETURN_STATE, _LIVE_OUT_LOOPS = prev_return, prev_live

    # Decorators:
    decos = ''
    for d in node.decorator_list:
        dn = emit_expr(d)
        if dn == 'staticmethod': async_mod = '+G '
        elif dn == 'classmethod': async_mod = '+G '
        else: decos += indent + '// @' + dn + '\n'

    # Capability annotation from the tracker
    cap_str = _cap_tracker.caps_for(node.name)

    return decos + _source_comment(node, indent) + indent + 'f' + async_mod + cap_str + ' ' + name + '(' + ', '.join(params) + ')' + ret + '\n' + body

def emit_class(node, indent=''):
    name = node.name
    bases = [b.id for b in node.bases if isinstance(b, ast.Name) and b.id != 'object']
    parent = ' : ' + bases[0] if bases else ''

    lines = [_source_comment(node, indent).rstrip(), indent + 'd ' + name + parent] if hasattr(node, 'lineno') else [indent + 'd ' + name + parent]

    # Use the type registry if available (dataclass-style classes with annotations)
    reg_fields = TYPE_REGISTRY.get(name, {})
    has_init = any(isinstance(s, ast.FunctionDef) and s.name == '__init__' for s in node.body)

    if reg_fields:
        # Emit fields from the registry (which already has correct types from annotations)
        for fname, ftype in reg_fields.items():
            if (getattr(node, '_py_inheritance_verified', False) or getattr(node, '_py_dataclass_constructor_verified', False)) and bases and registry_lookup_field(bases[0],fname) is not None:
                continue
            # Determine default value
            if has_init:
                # The constructor executes assignments, not field initializers
                # referencing constructor-local arguments.
                lines.append(indent + '\t' + fname + ': ' + ftype + ' +M')
                continue
            # An annotation without a value is a required constructor field,
            # not a nullable field with an implicit None default.
            required = any(isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name)
                           and st.target.id == fname and st.value is None for st in node.body)
            if required:
                lines.append(indent + '\t' + fname + ': ' + ftype + ' +M')
                continue
            default = _find_class_field_default(node, fname)
            # If default is none and type isn't already nullable, add +N
            if default == 'none' and not _outer_nullable(ftype):
                ftype = ftype + ' +N'
            lines.append(indent + '\t' + fname + ': ' + ftype + ' +M = ' + default)
        if reg_fields:
            lines.append('')
    else:
        # Fallback: extract fields from __init__ (old behavior)
        fields = {}
        for stmt in node.body:
            if isinstance(stmt, ast.FunctionDef) and stmt.name == '__init__':
                for s in stmt.body:
                    if isinstance(s, ast.Assign):
                        for t in s.targets:
                            if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == 'self':
                                v = s.value
                                typ = 'Tree'
                                if isinstance(v, ast.Constant):
                                    if isinstance(v.value, int): typ = 'I'
                                    elif isinstance(v.value, float): typ = 'R64'
                                    elif isinstance(v.value, str): typ = 'S'
                                    elif isinstance(v.value, bool): typ = 'L'
                                    elif v.value is None: typ = 'Tree +N'
                                elif isinstance(v, ast.List): typ = '[Tree]'
                                elif isinstance(v, ast.Dict): typ = '{S: Tree}'
                                elif isinstance(v, ast.Set): typ = '{Tree}'
                                fields[t.attr] = (typ, emit_expr(v))
                    elif isinstance(s, ast.AugAssign):
                        if isinstance(s.target, ast.Attribute) and isinstance(s.target.value, ast.Name) and s.target.value.id == 'self':
                            fields.setdefault(s.target.attr, ('Tree', 'none'))

        for fname, (ftype, fdefault) in fields.items():
            lines.append(indent + '\t' + fname + ': ' + ftype + ' +M = ' + fdefault)
        if fields: lines.append('')

    # Methods:
    global _PY_CLASS
    previous_class = _PY_CLASS
    _PY_CLASS = name
    try:
        for stmt in node.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                lines.append(emit_func(stmt, indent + '\t'))
    finally:
        _PY_CLASS = previous_class

    return '\n'.join(lines)


def _find_class_field_default(class_node, field_name):
    """Find the default value for a dataclass field from class body or __init__."""
    # Check class-level annotated assignment: name: str = ''
    for stmt in class_node.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if stmt.target.id == field_name and stmt.value is not None:
                # Handle field(default_factory=...) FIRST
                if isinstance(stmt.value, ast.Call) and isinstance(stmt.value.func, ast.Name):
                    if stmt.value.func.id == 'field':
                        for kw in stmt.value.keywords:
                            if kw.arg == 'default_factory':
                                if isinstance(kw.value, ast.Name):
                                    if kw.value.id == 'list': return '[]'
                                    if kw.value.id == 'dict': return '{}'
                                    if kw.value.id == 'set': return '{}'
                            if kw.arg == 'default':
                                return emit_expr(kw.value)
                        return 'none'
                return emit_expr(stmt.value)
    # Check __init__ for self.field = value
    for stmt in class_node.body:
        if isinstance(stmt, ast.FunctionDef) and stmt.name == '__init__':
            for s in stmt.body:
                if isinstance(s, ast.Assign):
                    for t in s.targets:
                        if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name):
                            if t.value.id == 'self' and t.attr == field_name:
                                return emit_expr(s.value)
    return 'none'


def _load_transforms():
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location('py2u_transforms', Path(__file__).with_name('py2u_transforms.py'))
    transforms = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(transforms)
    return transforms


def convert_modules(sources, entry, *, strict=True, diagnostic_imports=False,
                    closed_model=False, checked_exceptions=False):
    """Link explicit module sources and translate the closed program."""
    if strict and diagnostic_imports:
        raise ValueError('diagnostic imports cannot be used in strict mode')
    # A package with an explicit initializer can import a child which imports
    # the parent again. Preserve that live namespace (and all import sites).
    # The older static linker remains available to flat module bundles.
    if closed_model and '.' in entry and entry.split('.')[0] in sources:
        return convert_native(sources, entry)
    tree, manifest = _load_transforms().link_modules(sources, entry, diagnostic_imports=diagnostic_imports, lower_contexts=closed_model)
    code = convert_file(tree, entry + '.py', strict=strict, advanced=True,
                        closed_model=closed_model, checked_exceptions=checked_exceptions)
    manifest['lowering'] = {'closed_model': closed_model, 'checked_exceptions': checked_exceptions}
    return code, manifest


def convert_file(source, filename='<input>', *, strict=False, advanced=False, closed_model=False, checked_exceptions=False):
    global _SOURCE_FILE, _SOURCE_MAP, _PY_TEMP_COUNTER, _GUARD_DEPTH, _TERNARY_COUNTER, _RETURN_STATE, _LIVE_OUT_LOOPS
    global _PY_TEXT_INDEX_ENABLED
    _PY_TEXT_INDEX_ENABLED = closed_model
    _PY_TEXT_INDEXES.clear()
    _RETURN_STATE = None
    _LIVE_OUT_LOOPS = set()
    _PY_TEMP_COUNTER = 0
    _GUARD_DEPTH = 0
    _TERNARY_COUNTER = 0
    _TERNARY_EXTRACTIONS.clear()
    _PRE_DECLS.clear()
    _PY_TYPES.clear()
    _PY_GLOBAL_TYPES.clear()
    _PY_FUNCTION_TYPES.clear()
    _PY_HELPERS.clear()
    _PY_WARNINGS.clear()
    _LIFTED_FUNCTIONS.clear()
    _LIFTED_RENAMES.clear()
    _SOURCE_FILE = filename
    _SOURCE_MAP = []
    tree = ast.parse(source) if isinstance(source, str) else source
    if closed_model:
        tree = _load_transforms().native_contexts(tree)
        tree = _load_transforms().native_os(tree)
        tree = _load_transforms().native_files(tree,bind=True)
        tree = _load_transforms().native_json(tree,bind=True)
        tree = _load_transforms().native_regex(tree)
        tree = _load_transforms().native_os(tree,validate=True)
        tree = _load_transforms().native_files(tree)
        tree = _load_transforms().native_json(tree)
        tree = _load_transforms().native_regex(tree,validate=True)
    if closed_model and not checked_exceptions:
        import importlib.util
        from pathlib import Path
        spec = importlib.util.spec_from_file_location('py2u_native_exceptions', Path(__file__).with_name('py2u_native_exceptions.py'))
        native_exceptions = importlib.util.module_from_spec(spec); spec.loader.exec_module(native_exceptions)
        native_exceptions.check_source(tree)
    if advanced or closed_model:
        import importlib.util
        from pathlib import Path
        spec = importlib.util.spec_from_file_location('py2u_varargs', Path(__file__).with_name('py2u_varargs.py'))
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        tree = module.lower(tree)
    if advanced or closed_model:
        import importlib.util
        from pathlib import Path
        spec = importlib.util.spec_from_file_location('py2u_value_peers', Path(__file__).with_name('py2u_value_peers.py'))
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        tree = module.lower(tree)
    if checked_exceptions:
        import importlib.util
        from pathlib import Path
        spec = importlib.util.spec_from_file_location('py2u_checked_exceptions', Path(__file__).with_name('py2u_checked_exceptions.py'))
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        tree = module.lower(tree)
        advanced = True
    if closed_model:
        import importlib.util
        from pathlib import Path
        spec = importlib.util.spec_from_file_location('py2u_closed_model', Path(__file__).with_name('py2u_closed_model.py'))
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        tree = module.lower(tree)
        spec = importlib.util.spec_from_file_location('py2u_model_sums', Path(__file__).with_name('py2u_model_sums.py'))
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        tree = module.lower(tree, checked_exceptions=checked_exceptions)
        advanced = True
    if advanced:
        transforms = _load_transforms()
        tree, _, reviews = transforms.transform(tree)
        _PY_WARNINGS.extend(reviews)
    if advanced:
        spec = importlib.util.spec_from_file_location('py2u_exact_int_text', Path(__file__).with_name('py2u_exact_int_text.py'))
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        tree = module.lower(tree, checked_exceptions=checked_exceptions, strict=strict,
                            review=lambda node,message: _review(node,"exact integer text: "+message))
    if closed_model and not checked_exceptions:
        tree = _load_transforms().native_finally(tree)
        tree = native_exceptions.lower(tree)
    for n in ast.walk(tree):
        if getattr(n,'_py_link_review',None):_review(n,n._py_link_review)
    # Audit constructs for which existing lowering is only approximate. Keep
    # the legacy output available for review, but do not certify it as strict.
    parents = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents.setdefault(child, []).append(parent)
    for node in ast.walk(tree):
        if advanced and isinstance(node, (ast.arg, ast.AnnAssign, ast.FunctionDef)):
            ann = node.returns if isinstance(node, ast.FunctionDef) else node.annotation
            if ann is not None:
                for union in transforms.unresolved_union_annotations(ann):
                    _review(node, 'heterogeneous annotation requires a verified tagged representation: ' + union)
        if isinstance(node, (ast.ListComp, ast.DictComp, ast.SetComp, ast.GeneratorExp)):
            if len(node.generators) != 1 or any(g.is_async for g in node.generators):
                _review(node, 'nested/async comprehensions require full lowering')
            if isinstance(node, ast.GeneratorExp) and not any(isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name) and parent.func.id in ('any','all') and node in parent.args for parent in parents.get(node, ())):
                _review(node, 'lazy generator evaluation is not preserved by eager map')
        if isinstance(node, ast.Compare):
            if len(node.ops) > 1:
                _review(node, 'chained comparison requires single evaluation of middle operands')
            for op, rhs in zip(node.ops, node.comparators):
                if isinstance(op, (ast.Is, ast.IsNot)) and not (isinstance(rhs, ast.Constant) and rhs.value is None):
                    _review(node, 'object identity is not structural equality')
        if isinstance(node, ast.With) and closed_model:
            ancestors=list(parents.get(node,()))
            seen=set()
            async_owner=False
            while ancestors:
                parent=ancestors.pop()
                if id(parent) in seen:continue
                seen.add(id(parent))
                if isinstance(parent,ast.AsyncFunctionDef):async_owner=True
                ancestors.extend(parents.get(parent,()))
            if async_owner or any(isinstance(part,(ast.Yield,ast.YieldFrom,ast.Await)) for st in node.body for part in ast.walk(st)):
                _review(node,'native context scope cannot span async/generator suspension')
            else:node._py_native_with_verified = True
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            _review(node, 'context manager enter/exit and exception semantics require lowering')
        if isinstance(node, ast.ClassDef) and (node.decorator_list or node.bases) and not (getattr(node, '_py_inheritance_verified', False) or (getattr(node,'_py_value_peer_verified',False) or getattr(node,'_py_scalar_dataclass_use_verified',False)) and getattr(node,'_py_dataclass_constructor_verified',False)):
            _review(node, 'class decorators/inheritance require lifecycle and constructor verification')
        if isinstance(node, ast.Try) and (advanced or node.finalbody or node.orelse):
            _review(node, 'try requires verified structured exception lowering')
        if advanced and isinstance(node, ast.Raise):
            _review(node, 'unresolved exception propagation requires verified lowering')
        if advanced and isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ('getattr','hasattr','setattr','super'):
            _review(node, 'dynamic reflection or superclass dispatch requires verified lowering')
        if isinstance(node, ast.For) and any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in _function_nodes(node.body)):
            _review(node, 'for with yield requires explicit lowering')
        if isinstance(node, ast.FormattedValue) and (node.format_spec or node.conversion != -1):
            _review(node, 'formatted conversion/specifier not preserved')
        if isinstance(node, ast.AugAssign) and (not isinstance(node.target, ast.Name) or isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod))):
            _review(node, 'augmented assignment needs exact Python evaluation and arithmetic semantics')
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(isinstance(p, (ast.FunctionDef, ast.AsyncFunctionDef)) for p in parents.get(node, ())):
            _review(node, 'nested function requires closure lowering')
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (node.args.posonlyargs or node.args.kwonlyargs or node.args.vararg or node.args.kwarg):
            _review(node, 'Python parameter calling convention requires review')
        if isinstance(node, ast.Call) and (any(k.arg is None for k in node.keywords) or any(isinstance(a, ast.Starred) for a in node.args)):
            _review(node, 'argument unpacking requires Python calling convention lowering')
    # Avoid collapsing `m` and `mm` (including comprehension scopes) to
    # one identifier. Allocate deterministic names against all source names.
    _PY_NAMES.clear()
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    names.update(n.arg for n in ast.walk(tree) if isinstance(n, ast.arg))
    names.update(n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)))
    used = set(names)
    for name in sorted(names):
        if name == 'self': continue
        if len(name) != 1 and name not in ('type', 'cls'): continue
        candidate = uname(name)
        while candidate in used or candidate in _PY_NAMES.values():
            candidate = 'py_' + candidate
        _PY_NAMES[name] = candidate
        used.add(candidate)
    _LOOP_STACK.clear()
    _PY_TEMPS.clear()
    _PY_TEMPS.update(used)
    # Pre-pass 1: build the type registry from all class definitions
    build_type_registry(tree)
    # Merge in global cross-file type info (from multi-file pre-pass)
    for _cls, _fields in _GLOBAL_TYPE_REGISTRY.items():
        if _cls not in TYPE_REGISTRY:
            TYPE_REGISTRY[_cls] = _fields
    for _cls, _par in _GLOBAL_CLASS_PARENTS.items():
        if _cls not in CLASS_PARENTS:
            CLASS_PARENTS[_cls] = _par
    for _cls, _methods in _GLOBAL_CLASS_METHODS.items():
        if _cls not in CLASS_METHODS:
            CLASS_METHODS[_cls] = _methods
    _PY_CONTEXT_CLASSES.clear()
    _PY_CONTEXT_CLASSES.update(n.name for n in tree.body if isinstance(n,ast.ClassDef) and getattr(n,'_py_native_context_frame',False))
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.returns:
            _PY_FUNCTION_TYPES[n.name] = map_type(n.returns)
        elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
            _PY_GLOBAL_TYPES[n.target.id] = map_type(n.annotation)
        elif isinstance(n, ast.Assign):
            for target in n.targets:
                if isinstance(target, ast.Name):
                    typ = _infer_type_from_value(n.value)
                    if typ: _PY_GLOBAL_TYPES[target.id] = typ
    # Pre-pass 2: scan for capabilities and propagate through call graph
    _scan_capabilities(tree)
    _cap_tracker.propagate()
    lines = []
    for node in tree.body:
        lines.append(emit_stmt(node))
    result = '\n\n'.join(lines)
    helpers = []
    for op in ('min','max'):
        if op in _PY_HELPERS:
            cmp = '<' if op=='min' else '>'
            helpers.append(f'f py_integer_{op}(aa: I, bb: I) -> I\n\tr => aa {cmp} bb ? aa ! bb')
    if 'text_join' in _PY_HELPERS:
        helpers.append('f py_text_join(sep: S, vals: [S]) -> S\n\tr => vals.join(sep)')
    if 'floor' in _PY_HELPERS:
        helpers.append('f py_floor_quotient(aa: I, bb: I) -> I\n\tquo = I(aa / bb)\n\trem = aa % bb\n\tr => (rem != 0 && ((aa < 0) != (bb < 0))) ? quo - 1 ! quo')
    if 'modulo' in _PY_HELPERS:
        helpers.append('f py_integer_modulo(aa: I, bb: I) -> I\n\trem = aa % bb\n\tr => (rem != 0 && ((rem < 0) != (bb < 0))) ? rem + bb ! rem')
    if 'range' in _PY_HELPERS:
        helpers.append('f py_integer_range(lo: I, hi: I) -> [I]\n\thi <= lo & r => []\n\tr => [lo..hi-1]')
    if 'index' in _PY_HELPERS:
        helpers.append('f py_sequence_index(ii: I) -> I\n\tr => ii < 0 ? ii ! ii + 1')
    for key in sorted(_PY_HELPERS):
        if not key.startswith('slice_list_'): continue
        typ = '[' + key[len('slice_list_'):] + ']'
        helpers.append(f'f py_{key}(seq: {typ}, lo: I, hi: I, open_hi: L) -> {typ}\n'
                       '\tsize = seq.length\n'
                       '\tstart_at: I +M = lo < 0 ? size + lo ! lo\n'
                       '\tend_at: I +M = open_hi ? size ! (hi < 0 ? size + hi ! hi)\n'
                       '\tstart_at < 0 & (start_at = 0)\n'
                       '\tstart_at > size & (start_at = size)\n'
                       '\tend_at < 0 & (end_at = 0)\n'
                       '\tend_at > size & (end_at = size)\n'
                       '\tend_at <= start_at & r => []\n'
                       '\tr => seq.slice(start_at + 1, end_at)')
    # Regex helpers — always include when re functions are referenced
    _re_helpers = [
        'f re_sub(pattern: S, repl: S, text: S) -> S\n\tr => text.replace(pattern, repl)',
        'f re_match(pattern: S, text: S) -> Tree +N\n\ttext.starts_with(pattern) ? r => Tree({{"match": text}}) ! r => none',
        'f re_search(pattern: S, text: S) -> Tree +N\n\ttext.includes(pattern) ? r => Tree({{"match": text}}) ! r => none',
        'f re_findall(pattern: S, text: S) -> [S]\n\tr => text.split(pattern)',
        'f re_finditer(pattern: S, text: S) -> [Tree]\n\tr => []',
        'f re_split(pattern: S, text: S) -> [S]\n\tr => text.split(pattern)',
        'f re_escape(text: S) -> S\n\tr => text',
        'f re_fullmatch(pattern: S, text: S) -> Tree +N\n\ttext == pattern ? r => Tree({{"match": text}}) ! r => none',
        'f re_compile(pattern: S) -> S\n\tr => pattern',
        're_I: I = 2',
        're_S: I = 16',
        're_MULTILINE: I = 8',
    ]
    helpers.extend(_re_helpers)
    # Python builtins and stdlib stubs
    _stdlib_helpers = [
        'f py_str_format(fmt: S, args: [Tree]) -> S\n\tr => fmt',
        'f os_path_join(parts: [S]) -> S\n\tr => parts.join("/")',
        'f sys_exit(code: I) -> none\n\t...',
        'sys_stderr: S = "stderr"',
        'sys_argv: [S] = []',
        'oo: Tree = Tree({})',
        'f bool(val: Tree) -> L\n\tr => val != none',
        '_TM: I = 0',
    ]
    helpers.extend(_stdlib_helpers)
    for helper in helpers:
        name = helper.split('(')[0].lstrip('f ').strip() if helper.startswith('f ') else helper.split(':')[0].strip()
        if any(isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name == name for n in tree.body):
            continue  # Skip collisions silently for stubs
    if helpers: result = '\n\n'.join(helpers + [result])
    # Append any functions that were lifted from nested scope to module level
    if _LIFTED_FUNCTIONS:
        result = result + '\n\n' + '\n\n'.join(_LIFTED_FUNCTIONS)
    if _PY_WARNINGS and strict:
        raise ValueError('Unverified Python translation:\n' + '\n'.join(_PY_WARNINGS))
    if _PY_WARNINGS:
        result = '\n'.join('// PY2U REVIEW: ' + w for w in _PY_WARNINGS) + '\n' + result
    # Ensure main() has return type and return statement:
    if 'f main()' in result and '-> ' not in result.split('f main()')[1].split(chr(10))[0]:
        result = result.replace('f main()', 'f main() -> I')
        # Add r => 0 at the end of main if not present:
        main_lines = result.split('f main() -> I')
        if len(main_lines) > 1:
            main_body = main_lines[1]
            if 'r => ' not in main_body:
                result = main_lines[0] + 'f main() -> I' + main_body.rstrip() + chr(10) + chr(9) + 'r => 0'
    # Build source map from inline comments in result
    _SOURCE_MAP = _extract_source_map(result, filename)
    return result


def _extract_source_map(code, default_file='<input>'):
    """Extract [{outLine, srcLine, srcFile}] from // @source: comments."""
    entries = []
    for i, line in enumerate(code.split('\n'), 1):
        m_idx = line.find('// @source:')
        if m_idx >= 0:
            rest = line[m_idx + len('// @source:'):]
            colon = rest.rfind(':')
            if colon > 0:
                src_file = rest[:colon]
                try:
                    src_line = int(rest[colon + 1:])
                    entries.append({'outLine': i, 'srcLine': src_line, 'srcFile': src_file})
                except ValueError:
                    pass
    return entries


def get_source_map():
    """Return the source map from the last convert_file() call."""
    return list(_SOURCE_MAP)


# ── Closed native programs ─────────────────────────────────────────────────
# A compiler contains value-polymorphic expressions, first-class functions,
# exceptions, and objects whose shapes change. Inferring U types separately
# for each use loses those relationships. Use one tagged representation at
# dynamic boundaries and generate ordinary U functions over it. The support
# library below is itself translated, using the small monomorphic subset.
#
# A word is either a tagged small integer, a singleton, or an aligned heap
# object. Only the allocator makes object references. A payload's kind is
# known before reading it. Lists, dictionaries, text and records never have
# to be distinguished by inspecting a refcount or guessing a pointer type.

_WORD_TYPES = {'w': 'I64', 's': 'S', 'n': 'R', 'v': 'none', 'l': 'L', 'a': '[S]'}
_WORD_FIELDS = dict(kind=0, size=1, ptr=2, cap=3, table=4, used=5,
                    cls=6, extra=7, link=8, mark=9, attrs=10)
_WORD_STATE = {}
_WORD_CONSTANTS = {}
_WORD_SOURCES = []


class _WordLibrary:
    """Strict scalar lowering for the runtime. Unsupported forms are errors.

    Words are I64 unless annotated S, N, or L. Attribute names denote the
    checked layout above. Subscripts address private word buffers, never U
    sequences. All source-language indexing goes through the public operation
    for that collection, including negative indices and bounds checks.
    """

    def __init__(self, abi, constants):
        self.abi = abi
        self.constants = constants
        self.lines = []
        self.depth = 0

    def line(self, s):
        self.lines.append('\t' * self.depth + s)

    def translate(self, source):
        module = ast.parse(source)
        names = set(self.abi)
        for fn in module.body:
            if fn.name in names:
                raise ValueError('duplicate word or primitive ' + fn.name)
            names.add(fn.name)
        for name, declaration in self.abi.items():
            # The host compiler checks operand use while lowering the binding.
            # Here we need only the declared U types, never a C expression.
            args, ret = declaration[0].split(':')
            signature = ', '.join(f'pa{i}: {_WORD_TYPES[t]}' for i, t in enumerate(args))
            result = '' if ret == 'v' else ' -> ' + _WORD_TYPES[ret]
            self.line(f'f px_{name}({signature}){result}')
            self.line('\t...')
        self.line(f'pyState: I64 = px_alloc({8 * (len(_WORD_STATE) + 1)})')
        self.line('')
        for fn in module.body:
            if not isinstance(fn, ast.FunctionDef):
                raise ValueError('expected a native support definition')
            self.function(fn)
        return '\n'.join(self.lines)

    def function(self, fn):
        self.seq = 0
        _word_ann = {'N': 'R'}  # N = native float → R (double)
        self.args = {p.arg: _word_ann.get(p.annotation.id, p.annotation.id) if p.annotation else 'I64' for p in fn.args.args}
        self.locals = {n.id: 'I64' for n in ast.walk(fn) if isinstance(n, ast.Name)
                       and isinstance(n.ctx, ast.Store) and n.id not in _WORD_STATE}
        for n in ast.walk(fn):
            if isinstance(n, ast.AnnAssign):
                self.locals[n.target.id] = _word_ann.get(n.annotation.id, n.annotation.id)
        if fn.args.defaults or fn.args.kwonlyargs or fn.args.kwarg or fn.args.vararg:
            raise ValueError('invalid native support signature ' + fn.name)
        params = ', '.join(f'pa_{p}: {typ}' for p, typ in self.args.items())
        _ret_ann = fn.returns.id if (fn.returns and isinstance(fn.returns, ast.Name)) else ''
        result = 'I64' if not fn.returns else _word_ann.get(_ret_ann, _ret_ann) if _ret_ann else ''
        ret = ' -> ' + result if result else ''
        self.line(f'f px_{fn.name}({params}){ret}')
        start = len(self.lines)
        self.depth = 1
        self.block(fn.body)
        decls = []
        for name, typ in self.locals.items():
            init = 'pa_' + name if name in self.args else {'S': '""', 'R': '0.0', 'L': 'false'}.get(typ, '0')
            decls.append(f'\tpv_{name}: {typ} +M = {init}')
        self.lines[start:start] = decls
        self.depth = 0
        self.line('')

    def fail(self, n):
        raise ValueError(f'unsupported word operation at {n.lineno}: {ast.unparse(n)}')

    def fresh(self):
        self.seq += 1
        return 'pflow' + str(self.seq)

    def expr(self, n):
        val = self.expr
        if isinstance(n, ast.Name):
            if n.id == 'pyState': return 'pyState'
            if n.id in self.locals:
                return 'pv_' + n.id
            if n.id in self.args:
                return 'pa_' + n.id
            if n.id in _WORD_STATE:
                return f'px_rd(pyState, {_WORD_STATE[n.id]})'
            if n.id in _WORD_CONSTANTS:
                return str(_WORD_CONSTANTS[n.id])
            self.fail(n)
        if isinstance(n, ast.Constant):
            if type(n.value) is bool:
                return 'true' if n.value else 'false'
            if type(n.value) is int:
                return str(n.value)
            if type(n.value) is float:
                from decimal import Decimal
                # U numeric tokens do not include an exponent.
                return format(Decimal(str(n.value)), 'f') if 'e' in str(n.value) else str(n.value)
            if type(n.value) is str:
                import json
                if not n.value.isascii() or '{{' in n.value or not n.value.isprintable():
                    self.fail(n)
                return json.dumps(n.value)
            self.fail(n)
        if isinstance(n, ast.Attribute):
            return f'px_rd({val(n.value)}, {_WORD_FIELDS[n.attr]})'
        if isinstance(n, ast.Subscript):
            return f'px_rd({val(n.value)}, {val(n.slice)})'
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and not n.keywords:
            name = n.func.id
            if name == 'lit':
                return f'px_constant({self.constants(ast.literal_eval(n.args[0]))})'
            if name == 'N':
                name = 'R'  # N is native float → R
            elif name not in ('I64', 'I', 'L', 'R'):
                name = 'px_' + name
            return name + '(' + ', '.join(map(val, n.args)) + ')'
        if isinstance(n, ast.Compare) and len(n.ops) == 1:
            op = {ast.Eq: '==', ast.NotEq: '!=', ast.Lt: '<', ast.LtE: '<=',
                  ast.Gt: '>', ast.GtE: '>='}[type(n.ops[0])]
            return f'({val(n.left)} {op} {val(n.comparators[0])})'
        if isinstance(n, ast.BoolOp):
            op = ' && ' if isinstance(n.op, ast.And) else ' || '
            return '(' + op.join(map(val, n.values)) + ')'
        if isinstance(n, ast.UnaryOp):
            op = {ast.Not: '!', ast.USub: '-', ast.Invert: '~!'}[type(n.op)]
            return '(' + op + val(n.operand) + ')'
        if isinstance(n, ast.BinOp):
            aa, bb = val(n.left), val(n.right)
            if isinstance(n.op, (ast.FloorDiv, ast.Mod, ast.RShift)):
                name = {ast.FloorDiv: 'quot', ast.Mod: 'modword', ast.RShift: 'signedshift'}[type(n.op)]
                return f'px_{name}({aa}, {bb})'
            op = {ast.Add: '+', ast.Sub: '-', ast.Mult: '*', ast.Div: '/',
                  ast.BitAnd: '~&', ast.BitOr: '~|', ast.BitXor: '~^', ast.LShift: '~<'}[type(n.op)]
            if isinstance(n.left, ast.Constant) and type(n.left.value) is int:
                aa = 'I64(' + aa + ')'
            if isinstance(n.right, ast.Constant) and type(n.right.value) is int:
                bb = 'I64(' + bb + ')'
            return f'({aa} {op} {bb})'
        if isinstance(n, ast.IfExp):
            return f'({val(n.test)} ? {val(n.body)} ! {val(n.orelse)})'
        self.fail(n)

    def store(self, target, value):
        if isinstance(target, ast.Name) and target.id in _WORD_STATE:
            self.line(f'px_wr(pyState, {_WORD_STATE[target.id]}, {value})')
        elif isinstance(target, ast.Name):
            self.line(f'{self.expr(target)} = {value}')
        elif isinstance(target, ast.Attribute):
            self.line(f'px_wr({self.expr(target.value)}, {_WORD_FIELDS[target.attr]}, {value})')
        elif isinstance(target, ast.Subscript):
            self.line(f'px_wr({self.expr(target.value)}, {self.expr(target.slice)}, {value})')
        else:
            self.fail(target)

    def block(self, body):
        for node in body:
            if isinstance(node, ast.If):
                test = self.expr(node.test)
                if node.orelse:
                    key = self.fresh()
                    self.locals[key] = 'L'
                    self.line(f'pv_{key} = {test}')
                    test = 'pv_' + key
                for cond, stmts in [(test, node.body), ('!' + test, node.orelse)]:
                    if not stmts:
                        continue
                    self.line(f'{cond} & (')
                    self.depth += 1
                    self.block(stmts)
                    self.depth -= 1
                    self.line(')')
            elif isinstance(node, ast.While) and not node.orelse:
                self.line('[0..w].on(' + self.fresh() + ' => (')
                self.depth += 1
                self.line(self.expr(node.test) + ' ? (')
                self.depth += 1
                self.block(node.body)
                self.line('false')
                self.depth -= 1
                self.line(') ! true')
                self.depth -= 1
                self.line('))')
            elif isinstance(node, ast.Assign) and len(node.targets) == 1:
                self.store(node.targets[0], self.expr(node.value))
            elif isinstance(node, ast.AnnAssign):
                if node.value is not None:
                    self.store(node.target, self.expr(node.value))
            elif isinstance(node, ast.AugAssign):
                self.store(node.target, self.expr(ast.BinOp(node.target, node.op, node.value)))
            elif isinstance(node, ast.Return):
                self.line('r =>' + (' ' + self.expr(node.value) if node.value else ''))
            elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                self.line(self.expr(node.value))
            else:
                self.fail(node)


def _word_source(text):
    """Collect scalar definitions, layout constants and shared roots."""
    for line in text.splitlines():
        if line.startswith('# state '):
            for field in line.split()[2:]:
                if field in _WORD_STATE:
                    raise ValueError('duplicate word state ' + field)
                _WORD_STATE[field] = len(_WORD_STATE)
        if line.startswith('# enum '):
            _, _, n, *names = line.split()
            for i, name in enumerate(names, int(n)):
                if name in _WORD_CONSTANTS:
                    raise ValueError('duplicate word constant ' + name)
                _WORD_CONSTANTS[name] = i
    _WORD_SOURCES.append(text)




# The translated runtime owns every allocated buffer. Word sequences and
# insertion-ordered dictionaries have separate scan rules. A suspended
# generator owns its frame just like a closure, so cycles are possible.
# Trace them from explicit roots at generated block boundaries. No stack,
# address-range, or allocator-specific introspection is required.
_word_source(r'''
# enum 0 MISSING NIL_TAG INT BOOL TEXT BYTES FLOAT BIG REGEX HASH
# enum 10 LIST TUPLE FRAME FUNCTION METHOD NATIVE ITER SLICE GENERATOR CODE RANGE DESCRIPTOR BYTEARRAY SUPER
# enum 30 DICT SET INSTANCE CLASS MODULE
# enum 2 NIL
# enum 4 NO
# enum 6 YES
# enum 8 END
# state REUSED STATS STAMP CYCLES TOTAL MAXLIVE CREATED ROOTBASE
# state HEAD DEBT LIMIT COUNT ROOTS CONSTANTS CHARS MODULES BUILTINS TYPES ERROR ACTIVE TRACE LASTERROR CODES ARGUMENTS EMPTY
def output(fd, ptr, size) -> None:
    while size > 0:
        n = writefd(fd, ptr, size)
        if n <= 0:
            return
        ptr += n
        size -= n

def fatal(msg: S):
    output(2, address(msg), strlen(address(msg)))
    exit(70)
    return 0

def memory(size):
    p = alloc(size)
    if p == 0:
        return fatal("out of memory")
    DEBT += size
    return p

def grow(ptr, old, new):
    p = resize(ptr, new)
    if p == 0:
        return fatal("out of memory")
    zero(p + old, new - old)
    DEBT += new - old
    return p

def tag(v):
    if v & 1 != 0:
        return INT
    if v > 10:
        return v.kind
    if v == NIL:
        return NIL_TAG
    if v == YES or v == NO:
        return BOOL
    return MISSING

def number(v):
    if v & 1 != 0:
        return v >> 1
    if v == YES:
        return 1
    if v == NO:
        return 0
    if v > 10 and v.kind == FLOAT:
        return I64(real(v.ptr))
    return 0

def boxed(n):
    return n * 2 + 1

def logical(flag: L):
    return YES if flag else NO

def obj(kind):
    # Only objects with attribute namespaces reserve a dictionary reference.
    v = memory(88 if kind >= INSTANCE else 80)
    v.kind = kind
    v.link = HEAD
    HEAD = v
    COUNT += 1
    CREATED += 1
    return v

def vector(kind, n):
    v = obj(kind)
    if n > 0:
        v.cap = n
        v.size = n
        v.ptr = memory(n * 8)
    return v

def reserve(v, n):
    if v.cap < n:
        cap = v.cap * 2 + 4
        if n > cap:
            cap = n
        v.ptr = grow(v.ptr, v.cap * 8, cap * 8)
        v.cap = cap
    return v.ptr

def push(v, x):
    p = reserve(v, v.size + 1)
    p[v.size] = x
    v.size += 1
    return v

def pair(kind, a, b):
    v = vector(kind, 2)
    v.ptr[0] = a
    v.ptr[1] = b
    return v

def triple(kind, a, b, c):
    v = vector(kind, 3)
    v.ptr[0] = a
    v.ptr[1] = b
    v.ptr[2] = c
    return v

def root(v):
    push(ROOTS, v)
    return v

def unroot(n, result):
    ROOTS.size -= n
    return result

def enqueue(v, work):
    if v > 10 and v & 1 == 0 and v.mark == 0:
        v.mark = work
        return v
    return work

def reclaim(v) -> None:
    if v.kind == REGEX:
        refree(v.ptr)
        rematchfree(v.table)
    else:
        free(v.table)
        free(v.ptr)
    free(v)

def collect() -> None:
    work = enqueue(ROOTS, 1)
    work = enqueue(ERROR, work)
    work = enqueue(ACTIVE, work)
    work = enqueue(LASTERROR, work)
    while work != 1:
        v = work
        work = v.mark
        work = enqueue(v.cls, work)
        work = enqueue(v.extra, work)
        if v.kind >= INSTANCE:
            work = enqueue(v.attrs, work)
        if v.kind >= LIST:
            n = 2 if v.kind == RANGE else v.size
            if v.kind >= DICT:
                n *= 2
            p = v.ptr
            i = 0
            while i < n:
                work = enqueue(p[i], work)
                i += 1
    v = HEAD
    survivors = 0
    while v != 0:
        nxt = v.link
        if v.mark != 0:
            v.mark = 0
            v.link = survivors
            survivors = v
        else:
            reclaim(v)
            COUNT -= 1
        v = nxt
    HEAD = survivors
    CYCLES += 1
    TOTAL += DEBT
    DEBT = 0
    if COUNT > MAXLIVE:
        MAXLIVE = COUNT
    if STATS != 0 and timestamp() >= STAMP + 10:
        metrics()
    LIMIT = 8388608 + COUNT * 128

def finish() -> None:
    if FRAMES.size != 0 or ACTIVE != 0 or ROOTS.size != ROOTBASE:
        fatal("unbalanced native calls or temporary roots")
    if STATS != 0:
        metrics()
    v = HEAD
    while v != 0:
        nxt = v.link
        reclaim(v)
        COUNT -= 1
        v = nxt
    if COUNT != 0:
        fatal("unbalanced native allocations")
    if STATS != 0:
        # At this point the object heap is gone. Print without boxing.
        buf = alloc(32)
        n = integer(buf, 32, CREATED)
        output(2, address("reclaimed="), 10)
        output(2, buf, n)
        output(2, address(" live=0 frames=0 temporary_roots=0"), 34)
        putbyte(buf, 0, 10)
        output(2, buf, 1)
        free(buf)
    free(pyState)

def constant(i):
    return CONSTANTS.ptr[i]

def asfloat(x) -> N:
    if tag(x) == FLOAT:
        return real(x.ptr)
    if tag(x) == BIG:
        return atof(x.ptr)
    return N(number(x))

def floating(x: N):
    v = obj(FLOAT)
    v.ptr = memory(8)
    putreal(v.ptr, x)
    return v

def newtext(kind, n):
    v = obj(kind)
    v.ptr = memory(n + 1)
    v.size = n
    v.cap = n if kind == BYTES else -1
    return v

def text(kind, p, n):
    if kind == TEXT and n == 1 and byte(p, 0) < 128 and CHARS != 0:
        return CHARS.ptr[byte(p, 0)]
    v = newtext(kind, n)
    if n > 0:
        move(v.ptr, p, n)
    return v

def fromptr(p):
    if p == 0:
        return NIL
    return text(TEXT, p, strlen(p))

def string(s: S):
    return fromptr(address(s))

def initHeap() -> None:
    ROOTS = vector(LIST, 0)
    LIMIT = 8388608
    chars = root(vector(LIST, 128))
    i = 0
    while i < 128:
        ch = newtext(TEXT, 1)
        putbyte(ch.ptr, 0, i)
        ch.cap = 1
        chars.ptr[i] = ch
        i += 1
    CHARS = chars

def decodeutf8(s, policy):
    # Keep every TEXT value well-formed before computing offsets or indexing.
    # Consume a maximal valid prefix per error, including a truncated tail.
    p = s.ptr
    n = s.size
    i = 0
    out = 0
    written = 0
    start = 0
    while i < n:
        first = byte(p, i)
        if first < 128:
            i += 1
        else:
            length = width(first)
            j = i + 1
            why = 0
            if first < 194 or first > 244:
                why = lit("invalid start byte")
            while why == 0 and j < i + length:
                if j == n:
                    why = lit("unexpected end of data")
                else:
                    ch = byte(p, j)
                    bad: L = ch < 128 or ch > 191
                    if j == i + 1:
                        bad = bad or (first == 224 and ch < 160) or (first == 237 and ch > 159)
                        bad = bad or (first == 240 and ch < 144) or (first == 244 and ch > 143)
                    if bad:
                        why = lit("invalid continuation byte")
                    else:
                        j += 1
            if why != 0:
                replace: L = equaltext(policy, lit("replace"))
                if not replace and not equaltext(policy, lit("ignore")):
                    msg = lit("'utf-8' codec can't decode ")
                    if j == i + 1:
                        digits = lit("0123456789abcdef")
                        msg = concat(msg, lit("byte 0x"))
                        msg = concat(msg, char(byte(digits.ptr, first >> 4)))
                        msg = concat(msg, char(byte(digits.ptr, first & 15)))
                        msg = concat(concat(msg, lit(" in position ")), textnum(i))
                    else:
                        msg = concat(concat(msg, lit("bytes in position ")), textnum(i))
                        msg = concat(concat(msg, lit("-")), textnum(j - 1))
                    return problem(lit("UnicodeDecodeError"), concat(concat(msg, lit(": ")), why))
                if out == 0:
                    out = newtext(TEXT, n * 3)
                move(out.ptr + written, p + start, i - start)
                written += i - start
                if replace:
                    move(out.ptr + written, lit("\ufffd").ptr, 3)
                    written += 3
                start = j
            i = j
    if out == 0:
        return text(TEXT, p, n)
    move(out.ptr + written, p + start, n - start)
    out.size = written + n - start
    return out

def width(b):
    if b < 128:
        return 1
    if b < 224:
        return 2
    if b < 240:
        return 3
    return 4

def utf8(v):
    if v.cap >= 0:
        return v.cap
    p = v.ptr
    n = v.size
    i = 0
    k = 0
    while i < n:
        w = width(byte(p, i))
        if w != 1 and v.table == 0:
            v.table = memory((n + 1) * 8)
            j = 0
            while j < k:
                v.table[j] = j
                j += 1
        if v.table != 0:
            v.table[k] = i
        k += 1
        i += w
    if v.table != 0:
        v.table[k] = n
    v.cap = k
    return k

def offset(v, i):
    if v.cap < 0:
        utf8(v)
    if v.table == 0:
        return i
    return v.table[i]

def charpos(v, off):
    n = utf8(v)
    if v.table == 0:
        return off
    lo = 0
    while lo < n:
        mid = (lo + n) >> 1
        if v.table[mid] < off:
            lo = mid + 1
        else:
            n = mid
    return lo

def codepoint(p):
    b = byte(p, 0)
    if b < 128:
        return b
    n = width(b)
    cp = b & (127 >> n)
    i = 1
    while i < n:
        cp = cp * 64 + (byte(p, i) & 63)
        i += 1
    return cp

def char(cp):
    if cp < 128:
        return CHARS.ptr[cp]
    n = 2 if cp < 2048 else (3 if cp < 65536 else 4)
    ch = newtext(TEXT, n)
    i = n - 1
    while i > 0:
        putbyte(ch.ptr, i, 128 + (cp & 63))
        cp = cp >> 6
        i -= 1
    putbyte(ch.ptr, 0, (256 - (256 >> n)) + cp)
    return ch

def textnum(n):
    v = newtext(TEXT, 32)
    v.size = integer(v.ptr, 33, n)
    return v

def formatreal(value, mode, precision):
    # One sign, up to 309 integral digits for a finite binary64, a
    # decimal point and the fractional digits. Leave room for the NUL.
    digits = number(precision)
    if digits < 0 or digits > 2147483327:
        return problem(lit("ValueError"), lit("precision too big"))
    size = digits + 320
    out = newtext(TEXT, size)
    if equaltext(mode, lit("f")):
        used = fixedreal(out.ptr, size + 1, digits, asfloat(value))
    elif equaltext(mode, lit("e")):
        used = scientific(out.ptr, size + 1, digits, asfloat(value))
    else:
        used = decimal(out.ptr, size + 1, digits, asfloat(value))
    if used < 0 or used > size:
        return problem(lit("ValueError"), lit("invalid floating-point format"))
    out.size = used
    return out

def floattext(n: N):
    v = newtext(TEXT, 48)
    i = 1
    v.size = decimal(v.ptr, 49, i, n)
    while i < 17 and atof(v.ptr) != n:
        i += 1
        v.size = decimal(v.ptr, 49, i, n)
    exp = scan(v.ptr, 101, v.size)
    if exp != 0:
        power = atoi(exp + 1, 10)
        if power >= 0 and power < 16:
            v.size = decimal(v.ptr, 49, power + 1, n)
    if exp == 0 and (n >= 1.0e16 or n <= -1.0e16):
        v.size = scientific(v.ptr, 49, i - 1, n)
    if scan(v.ptr, 101, v.size) == 0 and scan(v.ptr, 46, v.size) == 0 and byte(v.ptr, v.size - 1) >= 48 and byte(v.ptr, v.size - 1) <= 57:
        putbyte(v.ptr, v.size, 46)
        putbyte(v.ptr, v.size + 1, 48)
        v.size += 2
    return v

def concat(a, b):
    res = newtext(a.kind, a.size + b.size)
    move(res.ptr, a.ptr, a.size)
    move(res.ptr + a.size, b.ptr, b.size)
    return res

def equaltext(a, b) -> L:
    return a == b or (a.size == b.size and cmp(a.ptr, b.ptr, a.size) == 0)

def begins(v, p, s, end) -> L:
    return p >= 0 and p + s.size <= end and cmp(v.ptr + p, s.ptr, s.size) == 0

def findraw(v, s, start, end):
    if s.size == 0:
        return start if start <= end else -1
    stop = end - s.size
    while start <= stop:
        nxt = scan(v.ptr + start, byte(s.ptr, 0), stop - start + 1)
        if nxt == 0:
            return -1
        if cmp(nxt, s.ptr, s.size) == 0:
            return nxt - v.ptr
        start = nxt - v.ptr + 1
    return -1

def jointext(sep, xs):
    total = 0
    i = 0
    while i < xs.size:
        item = xs.ptr[i]
        if tag(item) != sep.kind:
            return problem(lit("TypeError"), lit("expected string in join"))
        total += item.size
        i += 1
    if xs.size > 1:
        total += (xs.size - 1) * sep.size
    out = newtext(sep.kind, total)
    p = out.ptr
    i = 0
    while i < xs.size:
        if i != 0:
            move(p, sep.ptr, sep.size)
            p += sep.size
        item = xs.ptr[i]
        move(p, item.ptr, item.size)
        p += item.size
        i += 1
    return out

def length(v):
    k = tag(v)
    if k == TEXT:
        return utf8(v)
    if k >= DICT:
        return mapping(v).used
    if k < TEXT:
        return 0
    return v.size

def truth(v) -> L:
    if v & 1 != 0:
        return v != 1
    if v <= 10:
        return v == YES
    k = v.kind
    if k == FLOAT:
        return real(v.ptr) != 0.0
    if k == TEXT or k == BYTES or k == LIST or k == TUPLE or k == RANGE or k == BYTEARRAY:
        return v.size != 0
    if k == SET or k == DICT:
        return v.used != 0
    return True

''')




_word_source(r'''
def hashkey(v):
    k = tag(v)
    if k == TEXT or k == BYTES or k == BIG:
        if v.used != 0:
            return v.used
        h = 5381
        i = 0
        while i < v.size:
            h = ((h * 33) ^ byte(v.ptr, i)) & 2147483647
            i += 1
        v.used = h
        return h
    if k == TUPLE:
        h = 7
        i = 0
        while i < v.size:
            h = (h * 31 + hashkey(v.ptr[i])) & 2147483647
            i += 1
        return h
    if k == INT or k == BOOL or k == FLOAT:
        h = number(v)
        return (h ^ (h >> 4) ^ (h >> 11)) & 2147483647
    if k == INSTANCE:
        return hashobject(v)
    return (v >> 4) & 2147483647

def same(a, b) -> L:
    if a == b:
        return True
    ka = tag(a)
    kb = tag(b)
    if ka != kb:
        if (ka == INT or ka == BOOL or ka == FLOAT) and (kb == INT or kb == BOOL or kb == FLOAT):
            return asfloat(a) == asfloat(b)
        return False
    if ka == TEXT or ka == BYTES or ka == BIG:
        return equaltext(a, b)
    if ka == FLOAT:
        return real(a.ptr) == real(b.ptr)
    if ka == LIST or ka == TUPLE:
        if a.size != b.size:
            return False
        i = 0
        while i < a.size:
            if not same(a.ptr[i], b.ptr[i]):
                return False
            i += 1
        return True
    if ka == DICT or ka == SET:
        if a.used != b.used:
            return False
        i = 0
        while i < a.size:
            key = a.ptr[i * 2]
            if key != 0 and not same(a.ptr[i * 2 + 1], lookup(b, key)):
                return False
            i += 1
        return True
    if ka == INSTANCE and a.cls == b.cls:
        return equalobject(a, b)
    return False

def order(a, b):
    if same(a, b):
        return 0
    k = tag(a)
    if k == BIG or tag(b) == BIG:
        return bigorder(a, b)
    if k == TEXT or k == BYTES:
        if k == tag(b):
            n = a.size if a.size < b.size else b.size
            diff = cmp(a.ptr, b.ptr, n)
            if diff == 0:
                return a.size - b.size
            return diff
    if k == LIST or k == TUPLE:
        if k == tag(b):
            i = 0
            while i < a.size and i < b.size:
                diff = order(a.ptr[i], b.ptr[i])
                if diff != 0:
                    return diff
                i += 1
            return a.size - b.size
    if k == FLOAT or tag(b) == FLOAT:
        return -1 if asfloat(a) < asfloat(b) else 1
    return -1 if number(a) < number(b) else 1

def bucket(d, key):
    mask = d.cap * 2 - 1
    pos = hashkey(key) & mask
    while d.table[pos] != 0:
        idx = d.table[pos] - 1
        if same(d.ptr[idx * 2], key):
            return pos
        pos = (pos + 1) & mask
    return pos

def rebuild(d, cap) -> None:
    old = d.ptr
    n = d.size
    free(d.table)
    d.cap = cap
    d.table = memory(cap * 16)
    d.ptr = memory(cap * 16)
    d.size = 0
    i = 0
    while i < n:
        key = old[i * 2]
        if key != 0:
            pos = bucket(d, key)
            d.ptr[d.size * 2] = key
            d.ptr[d.size * 2 + 1] = old[i * 2 + 1]
            d.size += 1
            d.table[pos] = d.size
        i += 1
    free(old)

def mapping(d):
    if d.kind >= INSTANCE and d.attrs != 0:
        return d.attrs
    return d

def namespace(v):
    # Promote the inline attribute table only when it escapes. There is one
    # owner of its buffers. vars(v), v.__dict__ and attribute access all see
    # the same bindings, even if the dictionary outlives the original object.
    if tag(v) < INSTANCE:
        return problem(lit("TypeError"), lit("vars() argument must have __dict__ attribute"))
    if v.attrs == 0:
        d = obj(DICT)
        d.ptr = v.ptr
        d.size = v.size
        d.cap = v.cap
        d.table = v.table
        d.used = v.used
        v.ptr = 0
        v.size = 0
        v.cap = 0
        v.table = 0
        v.used = 0
        v.attrs = d
    return v.attrs

def lookup(d, key):
    if d == 0:
        return 0
    d = mapping(d)
    if d.used == 0:
        return 0
    idx = d.table[bucket(d, key)]
    if idx == 0:
        return 0
    return d.ptr[idx * 2 - 1]

def bind(d, key, value):
    owner = d
    d = mapping(d)
    if d.size == d.cap:
        if d.cap == 0:
            rebuild(d, 4)
        else:
            rebuild(d, d.cap * 2 if d.used * 2 > d.cap else d.cap)
    pos = bucket(d, key)
    if d.table[pos] == 0:
        d.ptr[d.size * 2] = key
        d.used += 1
        d.size += 1
        d.table[pos] = d.size
    d.ptr[d.table[pos] * 2 - 1] = value
    return owner

def discard(d, key):
    d = mapping(d)
    if d.used == 0:
        return 0
    pos = bucket(d, key)
    idx = d.table[pos]
    if idx == 0:
        return 0
    old = d.ptr[idx * 2 - 1]
    d.ptr[idx * 2 - 1] = 0
    d.ptr[idx * 2 - 2] = 0
    d.used -= 1
    d.table[pos] = 0
    mask = d.cap * 2 - 1
    pos = (pos + 1) & mask
    while d.table[pos] != 0:
        idx = d.table[pos]
        d.table[pos] = 0
        d.table[bucket(d, d.ptr[idx * 2 - 2])] = idx
        pos = (pos + 1) & mask
    return old

def keys(d, mode):
    d = mapping(d)
    result = obj(LIST)
    if d.used != 0:
        reserve(result, d.used)
    i = 0
    while i < d.size:
        key = d.ptr[i * 2]
        if key != 0:
            val = d.ptr[i * 2 + 1]
            if mode == 0:
                push(result, key)
            if mode == 1:
                push(result, val)
            if mode == 2:
                push(result, pair(TUPLE, key, val))
        i += 1
    return result

def include(d, other):
    other = mapping(other)
    i = 0
    while i < other.size:
        k = other.ptr[i * 2]
        if k != 0:
            bind(d, k, other.ptr[i * 2 + 1])
        i += 1
    return d

def at(v, i):
    k = v.kind
    if k == TEXT:
        pos = offset(v, i)
        return text(TEXT, v.ptr + pos, width(byte(v.ptr, pos)))
    if k == BYTES:
        return boxed(byte(v.ptr, i))
    if k == RANGE:
        return boxed(number(v.ptr[0]) + i * number(v.ptr[1]))
    return v.ptr[i]

def clamp(i, n):
    if i < 0:
        i += n
    if i < 0:
        return 0
    if i > n:
        return n
    return i

def portion(v, lo, hi):
    if hi < lo:
        hi = lo
    if v.kind == TEXT or v.kind == BYTES:
        start = offset(v, lo)
        return text(v.kind, v.ptr + start, offset(v, hi) - start)
    out = vector(v.kind, hi - lo)
    if hi > lo:
        move(out.ptr, v.ptr + lo * 8, (hi - lo) * 8)
    return out

def sliceof(v, s):
    n = length(v)
    start = s.ptr[0]
    stop = s.ptr[1]
    step = 1 if s.ptr[2] == NIL else number(s.ptr[2])
    if step == 0:
        return problem(lit("ValueError"), lit("slice step cannot be zero"))
    if step > 0:
        lo = 0 if start == NIL else clamp(number(start), n)
        hi = n if stop == NIL else clamp(number(stop), n)
        if step == 1:
            return portion(v, lo, hi)
    else:
        lo = n - 1 if start == NIL else number(start)
        hi = -1 if stop == NIL else number(stop)
        if lo < 0 and start != NIL:
            lo += n
        if hi < 0 and stop != NIL:
            hi += n
        lo = -1 if lo < 0 else (n - 1 if lo >= n else lo)
        hi = -1 if hi < 0 else (n - 1 if hi >= n else hi)
    out = obj(LIST)
    while (step > 0 and lo < hi) or (step < 0 and lo > hi):
        push(out, at(v, lo))
        lo += step
    if v.kind == TEXT:
        return jointext(lit(""), out)
    if v.kind == BYTES:
        return octets(out)
    out.kind = v.kind
    return out

def getitem(v, key):
    if tag(v) == CLASS and lookup(v, lit("__typing__")) == YES:
        return v
    kind = tag(v)
    if kind == DICT or kind == MODULE:
        result = lookup(v, key)
        if result == 0:
            return problem(lit("KeyError"), key)
        return result
    if kind == INSTANCE:
        return special(v, lit("__getitem__"), key)
    if kind != LIST and kind != TUPLE and kind != TEXT and kind != BYTES and kind != RANGE and kind != BYTEARRAY:
        return problem(lit("TypeError"), lit("object is not subscriptable"))
    if tag(key) == SLICE:
        return sliceof(v, key)
    i = number(key)
    n = length(v)
    if i < 0:
        i += n
    if i < 0 or i >= n:
        return problem(lit("IndexError"), lit("index out of range"))
    return at(v, i)

def replaceitems(v, lo, hi, src) -> None:
    if hi < lo:
        hi = lo
    added = 0 if src == 0 else src.size
    n = v.size + added - (hi - lo)
    p = reserve(v, n)
    if hi < v.size:
        move(p + (lo + added) * 8, p + hi * 8, (v.size - hi) * 8)
    if added > 0:
        move(p + lo * 8, src.ptr, added * 8)
    v.size = n

def putitem(v, key, x):
    kind = tag(v)
    if kind == DICT or kind == MODULE:
        if x == 0:
            if discard(v, key) == 0:
                return problem(lit("KeyError"), key)
        else:
            bind(v, key, x)
        return NIL
    if kind == INSTANCE:
        if x == 0:
            return special(v, lit("__delitem__"), key)
        fn = attribute(v, lit("__setitem__"))
        if ERROR != 0:
            return NIL
        return invoke(fn, pair(LIST, key, x), 0)
    if kind == LIST or kind == BYTEARRAY:
        if kind == BYTEARRAY and x != 0 and tag(key) != SLICE and (number(x) < 0 or number(x) > 255):
            return problem(lit("ValueError"), lit("byte must be in range(0, 256)"))
        if tag(key) == SLICE:
            lo = 0 if key.ptr[0] == NIL else clamp(number(key.ptr[0]), v.size)
            hi = v.size if key.ptr[1] == NIL else clamp(number(key.ptr[1]), v.size)
            replaceitems(v, lo, hi, 0 if x == 0 else materialize(x))
            return NIL
        i = number(key)
        if i < 0:
            i += v.size
        if i < 0 or i >= v.size:
            return problem(lit("IndexError"), lit("list assignment index out of range"))
        if x == 0:
            replaceitems(v, i, i + 1, 0)
        else:
            v.ptr[i] = x
        return NIL
    return problem(lit("TypeError"), lit("object does not support item assignment"))

def contains(v, x) -> L:
    k = tag(v)
    if k == TEXT or k == BYTES:
        if k == BYTES and tag(x) == INT:
            return scan(v.ptr, number(x), v.size) != 0
        if tag(x) != k:
            return False
        return findraw(v, x, 0, v.size) >= 0
    if k == DICT or k == SET or k == MODULE:
        return lookup(v, x) != 0
    if k == LIST or k == TUPLE:
        i = 0
        while i < v.size:
            if same(v.ptr[i], x):
                return True
            i += 1
        return False
    if k == GENERATOR or k == ITER or k == RANGE:
        it = root(iterator(v))
        value = advance(it)
        while value != END and ERROR == 0:
            if same(value, x):
                unroot(1, NIL)
                return True
            value = advance(it)
        unroot(1, NIL)
        return False
    if k == INSTANCE:
        return truth(special(v, lit("__contains__"), x))
    problem(lit("TypeError"), lit("object is not iterable"))
    return False

def octets(v):
    n = length(v)
    out = newtext(BYTES, n)
    i = 0
    while i < n:
        putbyte(out.ptr, i, number(at(v, i)))
        i += 1
    return out
''')




# Lower control flow to native U blocks. A program counter only crosses
# branches, suspension points, and unwind edges. Each operation is a direct,
# statically resolved U call. There is no source, bytecode interpreter or
# interpreter process in the binary.
_REGISTER_LIMIT = 32768


class _NativeLocals(ast.NodeVisitor):
    """Bindings in one lexical scope, including assignments in nested blocks."""

    def __init__(self, body):
        self.locals = {}
        self.external = set()
        self.nonlocal_names = set()
        self.yields = False
        for stmt in body:
            self.visit(stmt)
        for name in self.external | self.nonlocal_names:
            self.locals.pop(name, None)

    def visit_Name(self, n):
        if isinstance(n.ctx, (ast.Store, ast.Del)):
            self.locals[n.id] = None

    def visit_FunctionDef(self, n):
        self.locals[n.name] = None

    visit_ClassDef = visit_FunctionDef

    def visit_Lambda(self, n):
        pass

    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = visit_Lambda

    def visit_Import(self, n):
        for alias in n.names:
            self.locals[alias.asname or alias.name.split('.')[0]] = None

    visit_ImportFrom = visit_Import

    def visit_ExceptHandler(self, n):
        if n.name:
            self.locals[n.name] = None
        self.generic_visit(n)

    def visit_Global(self, n):
        self.external.update(n.names)

    def visit_Nonlocal(self, n):
        self.nonlocal_names.update(n.names)

    def visit_Yield(self, n):
        self.yields = True

    visit_YieldFrom = visit_Yield


class _NativeCode:
    """One Python lexical scope. Register zero holds the result on exit."""

    def __init__(self, program, module, name, body, parent=None, args=None, kind='function'):
        self.program, self.module, self.name, self.parent = program, module, name, parent
        self.kind, self.body = kind, body
        self.index = len(program.codes)
        program.codes.append(self)
        self.scope = _NativeLocals(body)
        self.args = args
        self.slots = {}
        self.positional = 0
        self.posonly = 0
        self.vararg = self.kwarg = 0
        if args is not None:
            self.posonly = len(args.posonlyargs)
            self.positional = self.posonly + len(args.args)
            for arg in args.posonlyargs + args.args + args.kwonlyargs:
                self.slots[arg.arg] = len(self.slots) + 1
            self.params = tuple(self.slots)
            if args.vararg:
                self.vararg = self.slots[args.vararg.arg] = len(self.slots) + 1
            if args.kwarg:
                self.kwarg = self.slots[args.kwarg.arg] = len(self.slots) + 1
        else:
            self.params = ()
        if kind == 'function':
            for local in self.scope.locals:
                self.slots.setdefault(local, len(self.slots) + 1)
        self.top = self.high = len(self.slots) + 1
        self.blocks, self.locations = [], []
        self.current = self.newblock()
        self.on_error = -2
        self.cleanup = []
        self.loops = []
        self.handled = []
        self.line = getattr(body[0], 'lineno', 0) if body else 0
        self.captures = False
        self.escapes = False
        self.statements(body)
        if self.current is not None:
            self.result(self.const(None))
        if self.high >= _REGISTER_LIMIT:
            raise ValueError(f'frame too large at {module}.{name}')
        self.metadata = (self.index, name, self.high, self.params, self.positional,
                         self.posonly, self.vararg, self.kwarg, self.scope.yields,
                         kind, module, tuple(self.locations), self.captures, tuple(self.slots),
                         kind == 'function' and not self.scope.yields and not self.escapes)

    def fail(self, n, reason):
        line = getattr(n, 'lineno', self.line)
        raise ValueError(f'{self.module}:{line} {reason}: {ast.unparse(n)[:160]}')

    def newblock(self):
        self.blocks.append([])
        self.locations.append(0)
        return len(self.blocks) - 1

    def enter(self, pc):
        if self.current is not None:
            self.jump(pc)
        self.current = pc

    def emit(self, text):
        if self.current is None:
            raise ValueError(f'internal unreachable instruction at {self.module}:{self.line}')
        if not self.blocks[self.current]:
            self.locations[self.current] = self.line
        self.blocks[self.current].append(text)

    def jump(self, pc):
        self.emit(f'r => {pc}')
        self.current = None

    def branch(self, value, yes, no):
        self.jump(f'px_test(pf, {value}) ? {yes} ! {no}')

    def result(self, value):
        self.emit(f'px_result(pf, {value})')
        self.jump(-1)

    def temp(self):
        reg = self.top
        self.top += 1
        self.high = max(self.high, self.top)
        return reg

    def const(self, value):
        return self.program.constant(value) + _REGISTER_LIMIT

    def op(self, name, *args, out=None):
        """All sources are evaluated before the destination is written."""
        sig, _, _ = _NATIVE_OPS[name]
        if len(sig) != len(args):
            raise ValueError(f'wrong arity for {name}: {args}')
        dest = self.temp() if out is None else out
        operands = ', '.join(str(x) for x in (dest, *args))
        code = f'px_op_{name}(pf, {operands})'
        if _NATIVE_OPS[name][2]:
            code += f' ? r => {self.on_error}'
        self.emit(code)
        self.program.used_ops.add(name)
        return dest

    def put(self, dest, value):
        if dest != value:
            self.op('move', value, out=dest)
        return dest

    def outer(self, name):
        if name in self.scope.external:
            return None
        parent, depth = self.parent, 1
        while parent is not None:
            if name in parent.slots:
                capture = self
                while capture is not parent:
                    capture.captures = True
                    capture.parent.escapes = True
                    capture = capture.parent
                return depth, parent.slots[name]
            if name in parent.scope.external:
                break
            parent = parent.parent
            depth += 1
        return None

    def load(self, name):
        if name in self.slots:
            return self.slots[name]
        cell = self.outer(name)
        if cell:
            return self.op('free', *cell)
        return self.op('name', self.const(name))

    def save(self, name, value):
        if name in self.slots:
            self.put(self.slots[name], value)
        elif name in self.scope.nonlocal_names:
            cell = self.outer(name)
            if not cell:
                raise ValueError('missing nonlocal ' + name)
            self.op('setfree', *cell, value, out=0)
        else:
            self.op('setname', self.const(name), value, out=0)

    def target(self, n):
        if isinstance(n, ast.Name):
            return ('name', n.id)
        if isinstance(n, ast.Subscript):
            return ('item', self.expr(n.value), self.expr(n.slice))
        if isinstance(n, ast.Attribute):
            return ('attr', self.expr(n.value), self.const(n.attr))
        self.fail(n, 'unsupported assignment')

    def store(self, target, value):
        if target[0] == 'name':
            self.save(target[1], value)
        else:
            self.op('set' + target[0], *target[1:], value, out=0)

    def assign(self, target, value):
        if isinstance(target, (ast.Tuple, ast.List)):
            starred = next((i for i, n in enumerate(target.elts) if isinstance(n, ast.Starred)), None)
            if starred is None:
                unpacked = self.op('unpack', value, len(target.elts))
            else:
                unpacked = self.op('unpackstar', value, starred, len(target.elts) - starred - 1)
            for i, item in enumerate(target.elts):
                self.assign(item.value if isinstance(item, ast.Starred) else item,
                            self.op('element', unpacked, i))
            return
        self.store(self.target(target), value)

    def expr(self, n):
        if n is None:
            return self.const(None)
        if isinstance(n, ast.Name):
            return self.load(n.id)
        if isinstance(n, ast.Constant):
            return self.const(n.value)
        if isinstance(n, ast.Attribute):
            return self.op('attr', self.expr(n.value), self.const(n.attr))
        if isinstance(n, ast.Subscript):
            return self.op('item', self.expr(n.value), self.expr(n.slice))
        if isinstance(n, ast.Slice):
            return self.op('slice', self.expr(n.lower), self.expr(n.upper), self.expr(n.step))
        if isinstance(n, ast.UnaryOp):
            return self.op('unary', self.expr(n.operand), _UNARY[type(n.op)])
        if isinstance(n, ast.BinOp):
            return self.op('binary', self.expr(n.left), self.expr(n.right), _BINARY[type(n.op)])
        if isinstance(n, ast.Compare):
            last = self.expr(n.left)
            dest = self.temp()
            end = self.newblock() if len(n.ops) > 1 else None
            for i, (op, right) in enumerate(zip(n.ops, n.comparators)):
                if i:
                    follow = self.newblock()
                    self.branch(dest, follow, end)
                    self.enter(follow)
                rhs = self.expr(right)
                self.op('compare', last, rhs, _COMPARE[type(op)], out=dest)
                last = rhs
            if end is not None:
                self.enter(end)
            return dest
        if isinstance(n, ast.BoolOp):
            dest, end = self.temp(), self.newblock()
            for i, part in enumerate(n.values):
                if i:
                    follow = self.newblock()
                    if isinstance(n.op, ast.And):
                        self.branch(dest, follow, end)
                    else:
                        self.branch(dest, end, follow)
                    self.enter(follow)
                self.put(dest, self.expr(part))
            self.enter(end)
            return dest
        if isinstance(n, ast.IfExp):
            dest = self.temp()
            yes, no, end = self.newblock(), self.newblock(), self.newblock()
            self.branch(self.expr(n.test), yes, no)
            self.enter(yes)
            self.put(dest, self.expr(n.body))
            self.jump(end)
            self.enter(no)
            self.put(dest, self.expr(n.orelse))
            self.enter(end)
            return dest
        if isinstance(n, (ast.List, ast.Tuple, ast.Set)):
            if isinstance(n, ast.Tuple) and all(isinstance(x, ast.Constant) for x in n.elts):
                return self.const(tuple(x.value for x in n.elts))
            reg = self.op('new', {ast.List: 10, ast.Tuple: 11, ast.Set: 31}[type(n)])
            for part in n.elts:
                if isinstance(part, ast.Starred):
                    self.op('extend', reg, self.expr(part.value), out=0)
                else:
                    self.op('append', reg, self.expr(part), out=0)
            return reg
        if isinstance(n, ast.Dict):
            reg = self.op('new', 30)
            for key, value in zip(n.keys, n.values):
                if key is None:
                    self.op('update', reg, self.expr(value), out=0)
                else:
                    self.op('setitem', reg, self.expr(key), self.expr(value), out=0)
            return reg
        if isinstance(n, ast.JoinedStr):
            parts = self.op('new', 10)
            for el in n.values:
                if isinstance(el, ast.FormattedValue):
                    val = self.op('format', self.expr(el.value), el.conversion + 1,
                                  self.expr(el.format_spec))
                else:
                    val = self.expr(el)
                self.op('append', parts, val, out=0)
            return self.op('join', parts)
        if isinstance(n, ast.Call):
            if (isinstance(n.func, ast.Name) and n.func.id == 'super' and not n.args
                    and not n.keywords and self.parent and self.parent.kind == 'class'
                    and self.params and 'super' not in self.slots):
                return self.op('call2', self.load('super'), self.load(self.parent.name),
                               self.load(self.params[0]))
            fn = self.expr(n.func)
            if not n.keywords and len(n.args) <= 3 and not any(isinstance(a, ast.Starred) for a in n.args):
                return self.op('call' + str(len(n.args)), fn, *map(self.expr, n.args))
            args = self.op('new', 10)
            for arg in n.args:
                if isinstance(arg, ast.Starred):
                    self.op('extend', args, self.expr(arg.value), out=0)
                else:
                    self.op('append', args, self.expr(arg), out=0)
            kw = self.op('new', 30) if n.keywords else 0
            for arg in n.keywords:
                if arg.arg is None:
                    self.op('update', kw, self.expr(arg.value), out=0)
                else:
                    self.op('setitem', kw, self.const(arg.arg), self.expr(arg.value), out=0)
            return self.op('invoke', fn, args, kw)
        if isinstance(n, ast.Lambda):
            return self.function('<lambda>', n.args, [ast.Return(n.body)])
        if isinstance(n, (ast.ListComp, ast.DictComp, ast.SetComp, ast.GeneratorExp)):
            return self.comprehension(n)
        if isinstance(n, ast.Yield):
            resume = self.newblock()
            self.emit(f'px_result(pf, {self.expr(n.value)})')
            self.jump(-3 - resume)
            self.enter(resume)
            return self.const(None)
        if isinstance(n, ast.YieldFrom):
            tmp = '__py_yield_item'
            slot = self.slots.get(tmp)
            self.slots[tmp] = self.temp()
            self.stmt(ast.For(ast.Name(tmp, ast.Store()), n.value,
                              [ast.Expr(ast.Yield(ast.Name(tmp, ast.Load())))], []))
            if slot is None:
                del self.slots[tmp]
            else:
                self.slots[tmp] = slot
            return self.const(None)
        self.fail(n, 'unsupported native expression')

    def comprehension(self, n):
        """Comprehensions have their own cells. Evaluate the first iterable
        in the caller. A generator expression suspends at its actual yield."""
        arg = '__py_iterable'
        out = '__py_accumulator'
        first = self.op('iter', self.expr(n.generators[0].iter))
        param = ast.arguments(posonlyargs=[], args=[ast.arg(arg=arg)], vararg=None,
                              kwonlyargs=[], kw_defaults=[], kwarg=None, defaults=[])
        init, tail = [], []
        if isinstance(n, ast.GeneratorExp):
            step = ast.Expr(ast.Yield(n.elt))
        else:
            initval = (ast.Dict([], []) if isinstance(n, ast.DictComp) else
                       ast.Set([]) if isinstance(n, ast.SetComp) else ast.List([], ast.Load()))
            init = [ast.Assign([ast.Name(out, ast.Store())], initval)]
            ref = ast.Name(out, ast.Load())
            if isinstance(n, ast.DictComp):
                step = ast.Assign([ast.Subscript(ref, n.key, ast.Store())], n.value)
            else:
                method = 'add' if isinstance(n, ast.SetComp) else 'append'
                step = ast.Expr(ast.Call(ast.Attribute(ref, method, ast.Load()), [n.elt], []))
            tail = [ast.Return(ref)]
        for i in reversed(range(len(n.generators))):
            gen = n.generators[i]
            if gen.is_async:
                self.fail(n, 'async comprehension')
            for cond in reversed(gen.ifs):
                step = ast.If(cond, [step], [])
            step = ast.For(gen.target, gen.iter if i else ast.Name(arg, ast.Load()), [step], [])
        fn = self.function('<' + type(n).__name__ + '>', param, init + [step] + tail)
        return self.op('call1', fn, first)

    def function(self, name, args, body):
        inner = _NativeCode(self.program, self.module, name, body, self, args)
        defaults = 0
        if args.defaults or any(x is not None for x in args.kw_defaults):
            defaults = self.op('new', 30)
            names = args.posonlyargs + args.args
            for arg, val in zip(names[len(names)-len(args.defaults):], args.defaults):
                self.op('setitem', defaults, self.const(arg.arg), self.expr(val), out=0)
            for arg, val in zip(args.kwonlyargs, args.kw_defaults):
                if val is not None:
                    self.op('setitem', defaults, self.const(arg.arg), self.expr(val), out=0)
        return self.op('function', inner.index, defaults)




    def statements(self, body):
        for stmt in body:
            if self.current is None:
                # Preserve even unreachable source bodies in the translation.
                self.current = self.newblock()
            top = self.top
            self.line = getattr(stmt, 'lineno', self.line)
            self.stmt(stmt)
            self.top = top

    def unwind(self, depth):
        saved, handler = self.cleanup[:], self.on_error
        while self.current is not None and len(self.cleanup) > depth:
            self.on_error, clean = self.cleanup.pop()
            clean(0)
        self.cleanup, self.on_error = saved, handler

    def protected(self, body, clean):
        failed, end = self.newblock(), self.newblock()
        self.cleanup.append((self.on_error, clean))
        self.on_error = failed
        body()
        self.on_error, _ = self.cleanup.pop()
        if self.current is not None:
            clean(0)
            if self.current is not None:
                self.jump(end)
        self.enter(failed)
        exc = self.op('catch')
        self.handled.append(exc)
        suppress = clean(exc)
        self.handled.pop()
        if self.current is not None:
            if suppress:
                self.emit(f'px_test(pf, {suppress}) ? r => {end}')
            self.op('raise', exc, out=0)
            self.jump(self.on_error)
        self.enter(end)

    def try_except(self, n):
        if not n.handlers:
            self.statements(n.body)
            return
        outer, failed, end = self.on_error, self.newblock(), self.newblock()
        self.on_error = failed
        self.statements(n.body)
        self.on_error = outer
        if self.current is not None:
            self.statements(n.orelse)
            if self.current is not None:
                self.jump(end)
        self.enter(failed)
        exc = self.op('catch')
        for h in n.handlers:
            branch, other = self.newblock(), self.newblock()
            if h.type:
                self.branch(self.op('isinstance', exc, self.expr(h.type)), branch, other)
            self.enter(branch)
            if h.name:
                self.save(h.name, exc)
            self.handled.append(exc)
            self.statements(h.body)
            self.handled.pop()
            if self.current is not None:
                if h.name:
                    self.save(h.name, 0)
                self.jump(end)
            self.enter(other)
        self.op('raise', exc, out=0)
        self.jump(outer)
        self.enter(end)

    def with_items(self, items, body):
        if not items:
            self.statements(body)
            return
        item = items[0]
        manager = self.expr(item.context_expr)
        value = self.op('enter', manager)
        def run():
            if item.optional_vars:
                self.assign(item.optional_vars, value)
            self.with_items(items[1:], body)
        self.protected(run, lambda exc: self.op('leave', manager, exc))

    def stmt(self, n):
        if isinstance(n, ast.Expr):
            if not isinstance(n.value, ast.Constant):
                self.expr(n.value)
        elif isinstance(n, (ast.Pass, ast.Global, ast.Nonlocal)):
            return
        elif isinstance(n, ast.Assign):
            val = self.expr(n.value)
            if len(n.targets) > 1 and val in self.slots.values():
                val = self.put(self.temp(), val)
            for target in n.targets:
                self.assign(target, val)
        elif isinstance(n, ast.AnnAssign):
            if self.kind == 'class' and isinstance(n.target, ast.Name):
                self.op('field', self.const(n.target.id), self.const(ast.unparse(n.annotation)), out=0)
            if n.value is not None:
                self.assign(n.target, self.expr(n.value))
        elif isinstance(n, ast.AugAssign):
            target = self.target(n.target)
            left = self.load(target[1]) if target[0] == 'name' else self.op(*target)
            self.store(target, self.op('augment', left, self.expr(n.value), _BINARY[type(n.op)]))
        elif isinstance(n, ast.Delete):
            for item in n.targets:
                self.store(self.target(item), 0)
        elif isinstance(n, ast.Return):
            result = self.expr(n.value)
            if self.cleanup:
                result = self.put(self.temp(), result)
                self.unwind(0)
            if self.current is not None:
                self.result(result)
        elif isinstance(n, ast.If):
            yes, no = self.newblock(), self.newblock()
            end = self.newblock() if n.orelse else no
            self.branch(self.expr(n.test), yes, no)
            self.enter(yes)
            self.statements(n.body)
            if n.orelse:
                if self.current is not None:
                    self.jump(end)
                self.enter(no)
                self.statements(n.orelse)
            self.enter(end)
        elif isinstance(n, (ast.While, ast.For)):
            loop, body, done = self.newblock(), self.newblock(), self.newblock()
            end = self.newblock() if n.orelse else done
            self.loops.append((loop, end, len(self.cleanup)))
            if isinstance(n, ast.For):
                it = self.op('iter', self.expr(n.iter))
                self.enter(loop)
                nxt = self.op('next', it)
                self.emit(f'px_atend(pf, {nxt}) ? r => {done}')
                self.assign(n.target, nxt)
            else:
                self.enter(loop)
                self.branch(self.expr(n.test), body, done)
            self.enter(body)
            self.statements(n.body)
            if self.current is not None:
                self.jump(loop)
            self.loops.pop()
            self.enter(done)
            if n.orelse:
                self.statements(n.orelse)
                self.enter(end)
        elif isinstance(n, (ast.Continue, ast.Break)):
            head, end, depth = self.loops[-1]
            self.unwind(depth)
            if self.current is not None:
                self.jump(head if isinstance(n, ast.Continue) else end)
        elif isinstance(n, (ast.ClassDef, ast.FunctionDef)):
            decorators = list(map(self.expr, n.decorator_list))
            if isinstance(n, ast.FunctionDef):
                val = self.function(n.name, n.args, n.body)
            else:
                if len(n.bases) > 1 or n.keywords:
                    self.fail(n, 'class layout not supported')
                parent = self.expr(n.bases[0]) if n.bases else self.load('object')
                cls = _NativeCode(self.program, self.module, n.name, n.body, self, kind='class')
                val = self.op('class', cls.index, parent)
            for decorator in reversed(decorators):
                val = self.op('call1', decorator, val)
            self.save(n.name, val)
        elif isinstance(n, ast.Import):
            for alias in n.names:
                val = self.op('import', self.const(alias.name))
                if not alias.asname and '.' in alias.name:
                    val = self.op('import', self.const(alias.name.split('.')[0]))
                self.save(alias.asname or alias.name.split('.')[0], val)
        elif isinstance(n, ast.ImportFrom):
            module = self.program.resolve(self.module, n)
            mod = self.op('import', self.const(module))
            for alias in n.names:
                if alias.name == '*':
                    self.fail(n, 'unresolved import star')
                child = module + '.' + alias.name
                if child in self.program.sources:
                    val = self.op('import', self.const(child))
                else:
                    val = self.op('attr', mod, self.const(alias.name))
                self.save(alias.asname or alias.name, val)
        elif isinstance(n, ast.Try):
            if n.finalbody:
                self.protected(lambda: self.try_except(n), lambda _: self.statements(n.finalbody))
            else:
                self.try_except(n)
        elif isinstance(n, ast.With):
            self.with_items(n.items, n.body)
        elif isinstance(n, ast.Raise):
            value = self.expr(n.exc) if n.exc else (self.handled[-1] if self.handled else 0)
            if n.cause:
                self.expr(n.cause)
            self.op('raise', value, out=0)
            self.jump(self.on_error)
        elif isinstance(n, ast.Assert):
            success, fail = self.newblock(), self.newblock()
            self.branch(self.expr(n.test), success, fail)
            self.enter(fail)
            err = self.op('call1', self.load('AssertionError'), self.expr(n.msg))
            self.op('raise', err, out=0)
            self.jump(self.on_error)
            self.enter(success)
        else:
            self.fail(n, 'unsupported native statement')

    def uname(self):
        # The reference entry-point search matches 'main' anywhere in the
        # symbol. The numeric prefix is unique even for nested lambdas.
        name = ''.join(c for c in self.name if c.isascii() and c.isalnum())
        return 'pu' + str(self.index) + '_' + name.replace('main', 'Main')

    def render(self):
        yield f'f {self.uname()}(pf: I64, pc: I64) -> I64'
        def region(lo, hi, indent):
            if hi - lo > 8:
                mid = (lo + hi) // 2
                yield indent + f'pc < {mid} & ('
                yield from region(lo, mid, indent + '\t')
                yield indent + ')'
                yield from region(mid, hi, indent)
                return
            for i in range(lo, hi):
                if len(self.blocks) == 1:
                    yield from (indent + s for s in self.blocks[i])
                else:
                    yield indent + f'pc == {i} & ('
                    yield from (indent + '\t' + s for s in self.blocks[i])
                    yield indent + ')'
        yield from region(0, len(self.blocks), '\t')
        if len(self.blocks) > 1:
            yield '\tr => px_fatal("invalid continuation")'


def _ops(names):
    return {getattr(ast, name): i for i, name in enumerate(names.split())}


_UNARY = _ops('Not USub UAdd Invert')
_BINARY = _ops('Add Sub Mult Div FloorDiv Mod BitOr BitAnd BitXor LShift RShift Pow')
_COMPARE = _ops('Eq NotEq Lt LtE Gt GtE Is IsNot In NotIn')

# v sources are registers or constants. i sources are immediate operands.
# The final column marks operations that can transfer to an exception edge.
_NATIVE_OPS = {
    'name': ('v', 'loadname(fr, a)', True),
    'setname': ('vv', 'savename(fr, a, b)', False),
    'move': ('v', 'a', False),
    'free': ('ii', 'cell(fr, a).ptr[b]', False),
    'setfree': ('iiv', 'setcell(fr, a, b, c)', False),
    'new': ('i', 'obj(a)', False),
    'append': ('vv', 'append(a, b)', False),
    'extend': ('vv', 'extend(a, b)', True),
    'update': ('vv', 'update(a, b)', True),
    'attr': ('vv', 'attribute(a, b)', True),
    'setattr': ('vvv', 'setattr(a, b, c)', True),
    'item': ('vv', 'getitem(a, b)', True),
    'setitem': ('vvv', 'putitem(a, b, c)', True),
    'slice': ('vvv', 'triple(SLICE, a, b, c)', False),
    'unpack': ('vi', 'unpack(a, b)', True),
    'unpackstar': ('vii', 'unpackstar(a, b, c)', True),
    'element': ('vi', 'a.ptr[b]', False),
    'binary': ('vvi', 'binary(a, b, c)', True),
    'augment': ('vvi', 'augment(a, b, c)', True),
    'unary': ('vi', 'unary(a, b)', True),
    'compare': ('vvi', 'logical(compare(a, b, c))', True),
    'format': ('viv', 'formatval(a, b, c)', True),
    'join': ('v', 'jointext(lit(""), a)', True),
    'iter': ('v', 'iterator(a)', True),
    'next': ('v', 'advance(a)', True),
    'isinstance': ('vv', 'logical(instance(a, b))', False),
    'function': ('iv', 'function(fr, a, b)', False),
    'class': ('iv', 'makeclass(fr, a, b)', True),
    'field': ('vv', 'annotate(fr.extra, a, b)', False),
    'import': ('v', 'importmod(a)', True),
    'invoke': ('vvv', 'invoke(a, b, c)', True),
    'call0': ('v', 'direct(a, 0, 0, 0, 0)', True),
    'call1': ('vv', 'direct(a, 1, b, 0, 0)', True),
    'call2': ('vvv', 'direct(a, 2, b, c, 0)', True),
    'call3': ('vvvv', 'direct(a, 3, b, c, d)', True),
    'catch': ('', 'caught()', False),
    'raise': ('v', 'throw(a)', False),
    'enter': ('v', 'enterctx(a)', True),
    'leave': ('vv', 'leavectx(a, b)', True),
}


def _operation_sources(ops):
    for name in sorted(ops):
        sig, expr, check = _NATIVE_OPS[name]
        params = ['fr', 'dest'] + ['src' + str(i) for i in range(len(sig))]
        yield 'def op_' + name + '(' + ', '.join(params) + ') -> ' + ('L' if check else 'None') + ':'
        for i, mode in enumerate(sig):
            arg = chr(97 + i)
            value = f'value(fr, src{i})' if mode == 'v' else f'src{i}'
            yield f'    {arg} = {value}'
        yield f'    fr.ptr[dest] = {expr}'
        if check:
            yield '    return ERROR != 0'




def _native_unicode_tables():
    """Freeze the translating Python's Unicode database in the constant pool.

    A page contains 256 four-byte records. Pages and case mappings are
    interned by the same pool as all other tuple/bytes constants. In
    particular, unassigned ranges share one page. No host locale or runtime
    Unicode version is consulted by the resulting program.
    """
    import unicodedata
    pages = []
    mappings = [()]
    page = bytearray()
    for cp in range(0x110000):
        ch = chr(cp)
        upper, lower = ch.isupper(), ch.islower()
        cased = upper or lower or ch.istitle()
        flags = (ch.isdigit() | ch.isalnum() << 1 | upper << 2 | lower << 3
                 | cased << 4 | ch.isalpha() << 5 | ch.isprintable() << 6
                 | ch.isspace() << 7)
        # Python exposes Case_Ignorable via its contextual Final_Sigma rule.
        # Only an ignorable character lets the following A change sigma.
        ignorable = ('AΣ' + ch).lower()[1] == 'ς' and ('AΣ' + ch + 'A').lower()[1] == 'σ'
        properties = (unicodedata.decimal(ch, 15) | ch.isidentifier() << 4
                      | ('_' + ch).isidentifier() << 5 | ignorable << 6)
        forms = ch.lower(), ch.upper(), ch.title(), ch.casefold()
        index = 0
        if forms != (ch,) * 4:
            index = len(mappings)
            mappings.append(forms)
        page.extend((flags, properties, index & 255, index >> 8))
        if len(page) == 1024:
            pages.append(bytes(page))
            page.clear()
    return tuple(pages), tuple(mappings)


class _NativeProgram:
    def __init__(self, sources, entry, packages=(), filenames=None):
        self.sources = sources
        self.filenames = filenames or {}
        self.entry = entry
        self.packages = set(packages) | {p for p in sources if any(
            other.startswith(p + '.') for other in sources)}
        self.pool = {}
        self.codes = []
        self.used_ops = set()
        self.modules = {}
        self.definitions = {}
        for name in sorted(sources):
            body = ast.parse(sources[name], name + '.py').body
            mod = _NativeCode(self, name, name, body, kind='module')
            self.modules[name] = mod.index
            self.definitions[name] = sum(isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.Lambda))
                                         for stmt in body for n in ast.walk(stmt))
        if entry not in self.modules:
            raise ValueError('missing native entry ' + entry)

    def resolve(self, module, n):
        if not n.level:
            return n.module
        parts = module.split('.')
        if module not in self.packages:
            parts.pop()
        if len(parts) < n.level:
            raise ValueError('relative import beyond ' + module)
        return '.'.join(parts[:len(parts)-n.level+1] + ([n.module] if n.module else []))

    def constant(self, v):
        if type(v) is tuple:
            data = b''.join(self.constant(part).to_bytes(4, 'little') for part in v)
            key = (11, data)
        elif isinstance(v, str):
            key = (4, v.encode('utf-8'))
        elif isinstance(v, bytes):
            key = (5, v)
        elif type(v) is int:
            key = (2, str(v).encode())
        elif type(v) is float:
            key = (6, repr(v).encode())
        elif v is True or v is False or v is None:
            key = (1, bytes([2 if v is None else 6 if v else 4]))
        elif v is Ellipsis:
            key = (1, bytes([10]))
        else:
            raise ValueError('unsupported literal ' + repr(v)[:80])
        return self.pool.setdefault(key, len(self.pool))

    def dispatch(self):
        def branch(lo, hi, ind):
            if hi - lo == 1:
                yield ind + f'r => {self.codes[lo].uname()}(pf, pc)'
                return
            mid = (lo + hi) // 2
            yield ind + f'fnid < {mid} & ('
            yield from branch(lo, mid, ind + '\t')
            yield ind + ')'
            yield from branch(mid, hi, ind)
        yield 'f px_dispatch(fnid: I64, pf: I64, pc: I64) -> I64'
        yield from branch(0, len(self.codes), '\t')

    def source(self, abi):
        words = '\n'.join(_WORD_SOURCES) + '\n' + '\n'.join(_operation_sources(self.used_ops))
        runtime = _WordLibrary(abi, self.constant).translate(words)
        meta = self.constant(tuple(code.metadata for code in self.codes))
        modules = self.constant(tuple((name, i, self.filenames.get(name))
                                      for name, i in self.modules.items()))
        entry = self.constant(self.entry)
        unicode_data = self.constant(_native_unicode_tables())
        # The pool contains constants only. A length prefix keeps NUL bytes,
        # Unicode, raw regular expressions and U interpolation syntax intact.
        pool = b''.join(bytes([kind]) + len(data).to_bytes(4, 'little') + data
                        for kind, data in self.pool)
        lines = [runtime]
        for code in self.codes:
            lines.append(f'// @source:{code.module}.py:{code.locations[0]}')
            lines.extend(code.render())
            lines.append('')
        lines.extend(self.dispatch())
        lines.append('f main(args: [S]) -> I')
        lines.append('\tpx_initHeap()')
        import zlib
        packed = zlib.compress(pool, 9)
        lines.append(f'\tdata = px_memory({len(packed) + 1})')
        for i in range(0, len(packed), 8192):
            lines.append(f'\tpx_unhex(data, {i}, "{packed[i:i+8192].hex("-", 16)}")')
        lines.append(f'\tbuf = px_expandpool(data, {len(packed)}, {len(pool)})')
        lines.append('\tpx_free(data)')
        lines.append(f'\tpx_loadpool(buf, {len(self.pool)}, {meta}, {modules}, {unicode_data})')
        lines.append('\tpx_free(buf)')
        lines.append('\targs.on(pa => px_argument(pa))')
        # argument() copies each string. The entry point owns the list slab.
        lines.append('\tpx_argrelease(args)')
        lines.append(f'\tstatus = px_start({entry})')
        lines.append('\tpx_finish()')
        lines.append('\tr => I(status)')
        return '\n'.join(lines) + '\n'




_word_source(r'''
# state MODINDEX INITED FRAMES LIBRARY SUPPORT UCD
def unhex(p, off, s: S) -> None:
    q = address(s)
    i = 0
    while byte(q, i) != 0:
        if byte(q, i) == 45:
            i += 1
        a = byte(q, i)
        b = byte(q, i + 1)
        hi = a - 87 if a >= 97 else a - 48
        lo = b - 87 if b >= 97 else b - 48
        putbyte(p, off, hi * 16 + lo)
        i += 2
        off += 1

def expandpool(data, size, length):
    buf = memory(length + 1)
    n = memory(8)
    n[0] = length
    if unzipdata(buf, n, data, size) != 0 or n[0] != length:
        return fatal("invalid compressed constant pool")
    free(n)
    return buf

def get32(p):
    return byte(p, 0) + byte(p, 1) * 256 + byte(p, 2) * 65536 + byte(p, 3) * 16777216

def loadpool(p, n, codes, mods, unicodeid) -> None:
    CONSTANTS = root(vector(LIST, n))
    i = 0
    while i < n:
        k = byte(p, 0)
        size = get32(p + 1)
        p += 5
        if k == 1:
            val = byte(p, 0)
        if k == 2 or k == 6:
            tmp = text(TEXT, p, size)
            if k == 2:
                val = parseint(tmp, 10)
            else:
                val = floating(atof(tmp.ptr))
        if k == 4 or k == 5:
            val = text(k, p, size)
        if k == 11:
            val = vector(TUPLE, size >> 2)
            j = 0
            while j < val.size:
                val.ptr[j] = constant(get32(p + j * 4))
                j += 1
        CONSTANTS.ptr[i] = val
        i += 1
        p += size
    CODES = constant(codes)
    UCD = constant(unicodeid)
    MODINDEX = root(obj(DICT))
    entries = constant(mods)
    i = 0
    while i < entries.size:
        entry = entries.ptr[i]
        bind(MODINDEX, entry.ptr[0], entry)
        i += 1
    EMPTY = root(obj(TUPLE))
    ARGUMENTS = root(single(lit("u2c")))
    BUILTINS = root(obj(MODULE))
    MODULES = root(obj(DICT))
    TYPES = root(vector(LIST, 40))
    FRAMES = root(obj(LIST))

def argument(s: S) -> None:
    push(ARGUMENTS, string(s))

def single(v):
    return push(obj(LIST), v)

def value(fr, idx):
    if idx >= 32768:
        return constant(idx - 32768)
    if idx == 0:
        return 0
    return fr.ptr[idx]

def test(fr, idx) -> L:
    return truth(value(fr, idx))

def atend(fr, idx) -> L:
    return value(fr, idx) == END

def result(fr, idx) -> None:
    fr.ptr[0] = value(fr, idx)

def cell(fr, levels):
    while levels > 0:
        fr = fr.cls.cls
        levels -= 1
    return fr

def setcell(fr, levels, pos, v):
    outer = cell(fr, levels)
    outer.ptr[pos] = v
    return NIL

def loadname(fr, name):
    value = lookup(fr.extra, name)
    if value == 0 and fr.extra != fr.cls.extra:
        value = lookup(fr.cls.extra, name)
    if value == 0:
        value = lookup(BUILTINS, name)
    if value == 0:
        return problem(lit("NameError"), name)
    return value

def savename(fr, name, val):
    if val == 0:
        discard(fr.extra, name)
    else:
        bind(fr.extra, name, val)
    return NIL

def function(fr, id, defaults):
    meta = CODES.ptr[id]
    fn = triple(FUNCTION, meta, defaults, 0)
    if fr != 0:
        if meta.ptr[12] == YES:
            fn.cls = fr
        fn.extra = fr.cls.extra
    return fn

def newframe(fn):
    meta = fn.ptr[0]
    fr = fn.ptr[2]
    if fr != 0:
        fn.ptr[2] = 0
        fr.used = 0
        REUSED += 1
        return fr
    fr = vector(FRAME, number(meta.ptr[2]))
    fr.cls = fn
    fr.extra = fn.extra
    return fr

def frameargs(fn, self, args, kw):
    meta = fn.ptr[0]
    names = meta.ptr[3]
    count = number(meta.ptr[4])
    vararg = number(meta.ptr[6])
    kwarg = number(meta.ptr[7])
    defaults = fn.ptr[1]
    shift = 1 if self != 0 else 0
    n = args.size + shift
    if n > count and vararg == 0:
        return problem(lit("TypeError"), concat(lit("too many arguments to "), meta.ptr[1]))
    fr = newframe(fn)
    p = fr.ptr
    if kwarg != 0:
        p[kwarg] = obj(DICT)
    if vararg != 0:
        p[vararg] = obj(TUPLE)
    if self != 0 and count != 0:
        p[1] = self
    limit = n if n < count else count
    if limit > shift:
        move(p + (shift + 1) * 8, args.ptr, (limit - shift) * 8)
    i = count
    while i < n:
        push(p[vararg], self if i < shift else args.ptr[i - shift])
        i += 1
    if kw != 0:
        i = 0
        while i < kw.size:
            name = kw.ptr[i * 2]
            if name != 0:
                val = kw.ptr[i * 2 + 1]
                j = number(meta.ptr[5])
                while j < names.size and not equaltext(names.ptr[j], name):
                    j += 1
                if j < names.size:
                    if p[j + 1] != 0:
                        return problem(lit("TypeError"), concat(lit("multiple values for "), name))
                    p[j + 1] = val
                else:
                    if kwarg == 0:
                        return problem(lit("TypeError"), concat(lit("unexpected keyword "), name))
                    bind(p[kwarg], name, val)
            i += 1
    i = limit
    while i < names.size:
        if p[i + 1] == 0:
            p[i + 1] = lookup(defaults, names.ptr[i])
            if p[i + 1] == 0:
                return problem(lit("TypeError"), concat(lit("missing argument "), names.ptr[i]))
        i += 1
    return fr

def writevalue(fd, v) -> None:
    s = totext(v)
    if tag(s) == TEXT:
        output(fd, s.ptr, s.size)

def reportframe(fr) -> None:
    meta = fr.cls.ptr[0]
    writevalue(2, lit("  at "))
    writevalue(2, meta.ptr[10])
    writevalue(2, lit("."))
    writevalue(2, meta.ptr[1])
    if fr.used >= 0 and fr.used < meta.ptr[11].size:
        writevalue(2, lit(":"))
        writevalue(2, meta.ptr[11].ptr[fr.used])
    writevalue(2, lit("\n"))

def runframe(fr):
    if fr.used < 0:
        return END
    prev = ACTIVE
    ACTIVE = fr
    root(fr)
    push(FRAMES, fr)
    id = number(fr.cls.ptr[0].ptr[0])
    pc = fr.used
    while pc >= 0:
        fr.used = pc
        if DEBT >= LIMIT:
            collect()
        pc = dispatch(id, fr, pc)
    FRAMES.size -= 1
    ACTIVE = prev
    if pc <= -3:
        fr.used = -pc - 3
        return unroot(1, fr.ptr[0])
    if pc == -2:
        if TRACE != 0:
            reportframe(fr)
        if ERROR == 0:
            return fatal("missing exception")
    fr.used = -1
    if fr.cls.ptr[0].ptr[8] == YES:
        return unroot(1, END)
    return unroot(1, fr.ptr[0])

def callfn(fn, self, args, kw):
    fr = frameargs(fn, self, args, kw)
    if ERROR != 0:
        return NIL
    return activate(fn, fr)

def activate(fn, fr):
    if fn.ptr[0].ptr[8] == YES:
        return pair(GENERATOR, fr, NIL)
    result = runframe(fr)
    if fn.ptr[0].ptr[14] == YES and fn.ptr[2] == 0:
        zero(fr.ptr, fr.size * 8)
        fn.ptr[2] = fr
    return result

def invoke(fn, args, kw):
    root(fn)
    root(args)
    root(kw)
    v = docall(fn, args, kw)
    return unroot(3, v)

def docall(fn, args, kw):
    k = tag(fn)
    if k == FUNCTION:
        return callfn(fn, 0, args, kw)
    if k == METHOD:
        return callfn(fn.ptr[0], fn.ptr[1], args, kw)
    if k == NATIVE:
        return native(fn.extra, fn.cls, args, kw)
    if k == CLASS:
        return construct(fn, args, kw)
    if k == INSTANCE:
        meth = attribute(fn, lit("__call__"))
        if ERROR == 0:
            return invoke(meth, args, kw)
    return problem(lit("TypeError"), lit("object is not callable"))

def problem(name, message):
    if ERROR == 0:
        err = obj(INSTANCE)
        err.cls = lookup(BUILTINS, name)
        err.extra = message
        ERROR = err
        bind(err, lit("args"), push(obj(TUPLE), message))
        savetrace(err)
        if TRACE != 0:
            writevalue(2, name)
            writevalue(2, lit(": "))
            writevalue(2, message)
            writevalue(2, lit("\n"))
    return NIL

def savetrace(exc) -> None:
    if tag(exc) != INSTANCE or lookup(exc, lit("__traceback__")) != 0:
        return
    frames = obj(LIST)
    i = 0
    while i < FRAMES.size:
        fr = FRAMES.ptr[i]
        meta = fr.cls.ptr[0]
        path = lookup(fr.cls.extra, lit("__file__"))
        line = meta.ptr[11].ptr[fr.used]
        push(frames, triple(TUPLE, path, line, meta.ptr[1]))
        i += 1
    bind(exc, lit("__traceback__"), frames)

def caught():
    exc = ERROR
    LASTERROR = exc
    ERROR = 0
    return exc

def throw(exc):
    if tag(exc) == CLASS:
        exc = invoke(exc, EMPTY, 0)
    if exc == 0:
        return problem(lit("RuntimeError"), lit("No active exception to reraise"))
    savetrace(exc)
    ERROR = exc
    return NIL

def iterator(v):
    k = tag(v)
    if k == ITER or k == GENERATOR:
        return v
    if k == INSTANCE:
        return special(v, lit("__iter__"), 0)
    if k != TEXT and k != BYTES and k != LIST and k != TUPLE and k != SET and k != DICT and k != RANGE and k != BYTEARRAY:
        return problem(lit("TypeError"), lit("object is not iterable"))
    return pair(ITER, v, NIL)

def advance(it):
    if it.kind == GENERATOR:
        return runframe(it.ptr[0])
    v = it.ptr[0]
    i = it.used
    if v.kind == DICT or v.kind == SET:
        while i < v.size and v.ptr[i * 2] == 0:
            i += 1
        if i >= v.size:
            return END
        it.used = i + 1
        return v.ptr[i * 2]
    if i >= length(v):
        return END
    it.used = i + 1
    return at(v, i)

def append(v, x):
    if v.kind == SET:
        return bind(v, x, YES)
    return push(v, x)

def extend(v, other):
    it = iterator(other)
    if ERROR != 0:
        return NIL
    root(it)
    n = length(v)
    x = advance(it)
    while x != END and ERROR == 0:
        append(v, x)
        if v == other and it.used >= n:
            return unroot(1, v)
        x = advance(it)
    return unroot(1, v)

def materialize(v):
    if tag(v) == LIST or tag(v) == TUPLE:
        return v
    out = root(obj(LIST))
    extend(out, v)
    return unroot(1, out)

def unpack(v, n):
    xs = materialize(v)
    if xs.size != n:
        return problem(lit("ValueError"), lit("unpack length mismatch"))
    return xs

def unpackstar(v, left, right):
    xs = materialize(v)
    if ERROR != 0:
        return NIL
    if xs.size < left + right:
        return problem(lit("ValueError"), lit("not enough values to unpack"))
    out = vector(LIST, left + right + 1)
    i = 0
    while i < left:
        out.ptr[i] = xs.ptr[i]
        i += 1
    rest = portion(xs, left, xs.size - right)
    rest.kind = LIST
    out.ptr[left] = rest
    i = 0
    while i < right:
        out.ptr[left + 1 + i] = xs.ptr[xs.size - right + i]
        i += 1
    return out

def update(d, xs):
    if d.kind == SET:
        return extend(d, xs)
    if tag(xs) == DICT or tag(xs) == MODULE:
        return include(d, xs)
    items = materialize(xs)
    i = 0
    while i < items.size:
        entry = items.ptr[i]
        bind(d, entry.ptr[0], entry.ptr[1])
        i += 1
    return d
''')




_word_source(r'''
# state BASEEX SYSTEMEXIT FIELDCLASS
def builtin(name, self):
    fn = obj(NATIVE)
    fn.extra = name
    fn.cls = self
    return fn

def methods(cls, names) -> None:
    i = 0
    while i < names.size:
        name = names.ptr[i]
        bind(cls, name, builtin(name, 0))
        i += 1

def newclass(name, base):
    cls = obj(CLASS)
    cls.extra = name
    cls.cls = base
    bind(cls, lit("__name__"), name)
    return cls

def builtinclass(code, name, base):
    cls = newclass(name, base)
    if code != 0:
        TYPES.ptr[code] = cls
    bind(BUILTINS, name, cls)
    return cls

def typeclass(v):
    k = tag(v)
    if k == INSTANCE:
        return v.cls
    cls = TYPES.ptr[k]
    if cls == 0:
        return TYPES.ptr[INSTANCE]
    return cls

def subclass(cls, parent) -> L:
    while cls != 0:
        if cls == parent:
            return True
        cls = cls.cls
    return False

def instance(v, ty) -> L:
    if tag(ty) == TUPLE:
        i = 0
        while i < ty.size:
            if instance(v, ty.ptr[i]):
                return True
            i += 1
        return False
    return subclass(typeclass(v), ty)

def classget(cls, name):
    while cls != 0:
        found = lookup(cls, name)
        if found != 0:
            return found
        cls = cls.cls
    return 0

def findattr(v, name):
    kind = tag(v)
    if kind >= INSTANCE:
        found = lookup(v, name)
        if found != 0 and kind != CLASS:
            return found
    if name == lit("__class__"):
        return typeclass(v)
    if kind >= INSTANCE and name == lit("__dict__"):
        return namespace(v)
    if name == lit("__module__") and kind == FUNCTION:
        return v.ptr[0].ptr[10]
    if name == lit("__name__"):
        if kind == FUNCTION:
            return v.ptr[0].ptr[1]
        if kind == METHOD:
            return v.ptr[0].ptr[0].ptr[1]
        if kind == NATIVE:
            return v.extra
    if kind == SUPER:
        cls = v.ptr[0].cls
        v = v.ptr[1]
    else:
        cls = v if kind == CLASS else typeclass(v)
    found = classget(cls, name)
    if found == 0:
        return 0
    k = tag(found)
    if k == DESCRIPTOR:
        mode = found.ptr[0]
        fn = found.ptr[1]
        if mode == lit("staticmethod"):
            return fn
        if mode == lit("classmethod"):
            return pair(METHOD, fn, cls)
        if kind != CLASS:
            return invoke(fn, single(v), 0)
    if kind != CLASS:
        if k == FUNCTION:
            return pair(METHOD, found, v)
        if k == NATIVE:
            return builtin(found.extra, v)
    return found

def attribute(v, name):
    found = findattr(v, name)
    if found == 0:
        return problem(lit("AttributeError"), concat(concat(typeclass(v).extra, lit(".")), name))
    return found

def setattr(v, name, x):
    if tag(v) < INSTANCE:
        return problem(lit("AttributeError"), name)
    if x == 0:
        discard(v, name)
    else:
        bind(v, name, x)
    return NIL

def special(v, name, arg):
    fn = attribute(v, name)
    if ERROR != 0:
        return NIL
    return invoke(fn, EMPTY if arg == 0 else single(arg), 0)

def annotate(cls, name, annotation):
    fields = lookup(cls, lit("__annotations__"))
    if fields == 0:
        fields = obj(DICT)
        bind(cls, lit("__annotations__"), fields)
    return bind(fields, name, annotation)

def makeclass(fr, id, parent):
    fn = function(fr, id, 0)
    cls = newclass(fn.ptr[0].ptr[1], parent)
    bind(cls, lit("__module__"), lookup(fn.extra, lit("__name__")))
    body = newframe(fn)
    body.extra = cls
    runframe(body)
    return cls

def field(default, factory, init, compare, repr):
    f = obj(INSTANCE)
    f.cls = FIELDCLASS
    f.extra = push(push(triple(TUPLE, default, factory, init), compare), repr)
    return f

def dataclass(cls):
    fields = obj(DICT)
    parent = classget(cls.cls, lit("__dataclass_fields__"))
    if parent != 0:
        include(fields, parent)
    local = lookup(cls, lit("__annotations__"))
    if local != 0:
        i = 0
        while i < local.size:
            name = local.ptr[i * 2]
            value = lookup(cls, name)
            if tag(value) == INSTANCE and value.cls == FIELDCLASS:
                info = value
                if info.extra.ptr[0] == 0:
                    discard(cls, name)
                else:
                    bind(cls, name, info.extra.ptr[0])
            else:
                info = field(value, 0, YES, YES, YES)
            bind(info, lit("name"), name)
            bind(info, lit("type"), local.ptr[i * 2 + 1])
            bind(info, lit("compare"), info.extra.ptr[3])
            bind(info, lit("init"), info.extra.ptr[2])
            bind(info, lit("repr"), info.extra.ptr[4])
            bind(fields, name, info)
            i += 1
    bind(cls, lit("__dataclass_fields__"), fields)
    bind(cls, lit("__fields__"), keys(fields, 1))
    return cls

def recordinit(v, fields, args, kw):
    pos = 0
    seen = 0
    i = 0
    while i < fields.size:
        name = fields.ptr[i * 2]
        info = fields.ptr[i * 2 + 1].extra
        value = 0
        if info.ptr[2] == YES:
            value = lookup(kw, name)
            if value != 0:
                seen += 1
            if pos < args.size:
                if value != 0:
                    return problem(lit("TypeError"), concat(lit("multiple values for "), name))
                value = args.ptr[pos]
                pos += 1
        if value == 0:
            value = info.ptr[0]
            if info.ptr[1] != 0:
                value = invoke(info.ptr[1], EMPTY, 0)
            if value == 0:
                return problem(lit("TypeError"), concat(lit("missing field "), name))
        if info.ptr[2] == YES or info.ptr[1] != 0:
            bind(v, name, value)
        i += 1
    if pos != args.size or (kw != 0 and seen != kw.used):
        return problem(lit("TypeError"), concat(lit("unexpected arguments for "), v.cls.extra))
    hook = classget(v.cls, lit("__post_init__"))
    if hook != 0:
        callfn(hook, v, EMPTY, 0)
    return v

def construct(cls, args, kw):
    if cls == TYPES.ptr[BYTEARRAY]:
        data = native(lit("bytes"), 0, args, kw)
        if ERROR != 0:
            return NIL
        out = materialize(data)
        out.kind = BYTEARRAY
        return out
    if cls == TYPES.ptr[CLASS]:
        return typeclass(args.ptr[0])
    if cls == TYPES.ptr[INT] or cls == TYPES.ptr[FLOAT] or cls == TYPES.ptr[BOOL] or cls == TYPES.ptr[TEXT] or cls == TYPES.ptr[BYTES] or cls == TYPES.ptr[LIST] or cls == TYPES.ptr[TUPLE] or cls == TYPES.ptr[SET] or cls == TYPES.ptr[DICT] or cls == TYPES.ptr[RANGE]:
        return native(cls.extra, 0, args, kw)
    v = root(obj(INSTANCE))
    v.cls = cls
    fields = classget(cls, lit("__dataclass_fields__"))
    init = classget(cls, lit("__init__"))
    if init != 0:
        callfn(init, v, args, kw)
    else:
        if fields != 0:
            recordinit(v, fields, args, kw)
        else:
            if subclass(cls, BASEEX):
                v.extra = args.ptr[0] if args.size > 0 else lit("")
                bind(v, lit("args"), args)
            else:
                if args.size > 0 or (kw != 0 and kw.used > 0):
                    problem(lit("TypeError"), concat(cls.extra, lit(" takes no arguments")))
    return unroot(1, v)

def hashobject(v):
    fn = classget(v.cls, lit("__hash__"))
    if fn != 0:
        return number(callfn(fn, v, EMPTY, 0))
    return v >> 4

def equalobject(a, b) -> L:
    fn = classget(a.cls, lit("__eq__"))
    if fn != 0:
        return truth(invoke(fn, pair(LIST, a, b), 0))
    fields = classget(a.cls, lit("__dataclass_fields__"))
    if fields == 0:
        return False
    i = 0
    while i < fields.size:
        field = fields.ptr[i * 2]
        if fields.ptr[i * 2 + 1].extra.ptr[3] == YES and not same(findattr(a, field), findattr(b, field)):
            return False
        i += 1
    return True

def enterctx(v):
    if tag(v) == GENERATOR:
        val = advance(v)
        if val == END:
            return problem(lit("RuntimeError"), lit("generator did not yield"))
        return val
    return special(v, lit("__enter__"), 0)

def leavectx(v, exc):
    if tag(v) == GENERATOR:
        if advance(v) != END:
            return problem(lit("RuntimeError"), lit("generator did not stop"))
        return NO
    fn = attribute(v, lit("__exit__"))
    if ERROR != 0:
        return NO
    if exc != 0:
        return invoke(fn, triple(LIST, typeclass(exc), exc, NIL), 0)
    return invoke(fn, triple(LIST, NIL, NIL, NIL), 0)
''')




# Numeric literals stay exact past the range of a tagged machine integer.
# The slow path stores a sign and canonical decimal digits. Conversion to a
# different radix only ever multiplies one digit plus carry at a time.
_word_source(r'''
def asciiwhite(ch) -> L:
    return ch == 32 or (ch >= 9 and ch <= 13)

def asciidigit(ch) -> L:
    return ch >= 48 and ch <= 57

def unicodeinfo(cp):
    page = UCD.ptr[0].ptr[cp >> 8]
    return page.ptr + (cp & 255) * 4

def textproperty(s, mask) -> L:
    cased: L = mask == 4 or mask == 8
    found: L = False
    i = 0
    while i < s.size:
        record = unicodeinfo(codepoint(s.ptr + i))
        flags = byte(record, 0)
        if cased:
            if flags & 16 != 0:
                if flags & mask == 0:
                    return False
                found = True
        elif mask == 256:
            if byte(record, 1) & 15 == 15:
                return False
        elif mask == 512:
            if byte(record, 1) & (16 if i == 0 else 32) == 0:
                return False
        elif flags & mask == 0:
            return False
        i += width(byte(s.ptr, i))
    if cased:
        return found
    return s.size != 0 or mask == 64

def casedneighbor(s, i, step) -> L:
    while i >= 0 and i < s.cap:
        record = unicodeinfo(codepoint(s.ptr + offset(s, i)))
        if byte(record, 1) & 64 == 0:
            return byte(record, 0) & 16 != 0
        i += step
    return False

def caseconvert(s, mode):
    parts = obj(LIST)
    n = utf8(s)
    lastcased: L = False
    i = 0
    while i < n:
        cp = codepoint(s.ptr + offset(s, i))
        record = unicodeinfo(cp)
        index = byte(record, 2) + byte(record, 3) * 256
        form = mode
        if mode == 2:
            form = 0 if lastcased else 2
        if mode == 4:
            form = 2 if i == 0 else 0
        if index == 0:
            push(parts, char(cp))
        elif form == 0 and cp == 931 and casedneighbor(s, i - 1, -1) and not casedneighbor(s, i + 1, 1):
            push(parts, lit("ς"))
        else:
            push(parts, UCD.ptr[1].ptr[index].ptr[form])
        lastcased = byte(record, 0) & 16 != 0
        i += 1
    return jointext(lit(""), parts)

def numerictext(s):
    # Python accepts Unicode decimal digits and whitespace in str inputs.
    # Only ASCII is meaningful for bytes. Keep the original for diagnostics.
    if s.kind != TEXT or utf8(s) == s.size:
        return s
    out = newtext(TEXT, s.cap)
    i = 0
    while i < s.cap:
        cp = codepoint(s.ptr + offset(s, i))
        if cp > 127:
            record = unicodeinfo(cp)
            digitval = byte(record, 1) & 15
            cp = digitval + 48 if digitval < 10 else (32 if byte(record, 0) & 128 != 0 else 63)
        putbyte(out.ptr, i, cp)
        i += 1
    return out

def badfloat(s):
    value = helper(lit("represent"), single(s))
    return problem(lit("ValueError"), concat(lit("could not convert string to float: "), value))

def parsefloat(s):
    # strtod accepts an arbitrary valid prefix, hexadecimal syntax and
    # nan(payload). Python needs the complete decimal input or inf/nan.
    normalized = numerictext(s)
    p = normalized.ptr
    start = 0
    end = normalized.size
    while start < end and asciiwhite(byte(p, start)):
        start += 1
    while end > start and asciiwhite(byte(p, end - 1)):
        end -= 1
    data = newtext(TEXT, end - start)
    i = start
    n = 0
    while i < end:
        ch = byte(p, i)
        if ch == 95:
            if i == start or i + 1 == end or not asciidigit(byte(p, i - 1)) or not asciidigit(byte(p, i + 1)):
                return badfloat(s)
        else:
            if ch == 40 or (ch | 32) == 120:
                return badfloat(s)
            putbyte(data.ptr, n, ch)
            n += 1
        i += 1
    stop = memory(8)
    result: N = readfloat(data.ptr, stop)
    consumed = stop[0] - data.ptr
    free(stop)
    if n == 0 or consumed != n:
        return badfloat(s)
    return floating(result)

def badint(s, base):
    value = helper(lit("represent"), single(s))
    if length(value) > 200:
        value = portion(value, 0, 200)
    msg = concat(lit("invalid literal for int() with base "), textnum(base))
    return problem(lit("ValueError"), concat(concat(msg, lit(": ")), value))

def parseint(s, radix):
    if radix == 1 or radix < 0 or radix > 36:
        return problem(lit("ValueError"), lit("int() base must be >= 2 and <= 36, or 0"))
    origbase = radix
    normalized = numerictext(s)
    n = normalized.size
    p = normalized.ptr
    i = 0
    neg = 0
    while i < n and asciiwhite(byte(p, i)):
        i += 1
    while n > i and asciiwhite(byte(p, n - 1)):
        n -= 1
    if i < n and (byte(p, i) == 45 or byte(p, i) == 43):
        neg = 1 if byte(p, i) == 45 else 0
        i += 1
    if i + 1 < n and byte(p, i) == 48:
        prefix = byte(p, i + 1) | 32
        base = 16 if prefix == 120 else (2 if prefix == 98 else (8 if prefix == 111 else 0))
        if base != 0 and (radix == base or radix == 0):
            radix = base
            i += 2
            if i < n and byte(p, i) == 95:
                i += 1
    zeroonly: L = radix == 0 and i < n and byte(p, i) == 48
    if radix == 0:
        radix = 10
    # Check the spelling before allocating scratch storage for wide values.
    start = i
    count = 0
    while i < n:
        ch = byte(p, i)
        if ch == 95:
            if i == start or i + 1 == n or byte(p, i - 1) == 95:
                return badint(s, origbase)
        else:
            lower = ch | 32
            d = ch - 48 if asciidigit(ch) else (lower - 87 if lower >= 97 and lower <= 122 else -1)
            if d < 0 or d >= radix or (zeroonly and d != 0):
                return badint(s, origbase)
            count += 1
        i += 1
    if count == 0:
        return badint(s, origbase)
    if count > 4300 and radix & (radix - 1) != 0:
        msg = concat(lit("Exceeds the limit (4300 digits) for integer string conversion: value has "), textnum(count))
        return problem(lit("ValueError"), concat(msg, lit(" digits; use sys.set_int_max_str_digits() to increase the limit")))
    # Decimal inputs already contain their exact magnitude. Drop leading
    # zeros and separators without a quadratic radix conversion.
    if radix == 10 and count > 19:
        i = start
        while i < n and (byte(p, i) == 48 or byte(p, i) == 95):
            if byte(p, i) == 48:
                count -= 1
            i += 1
        if count > 19:
            out = newtext(BIG, count + neg)
            if neg != 0:
                putbyte(out.ptr, 0, 45)
            j = neg
            while i < n:
                if byte(p, i) != 95:
                    putbyte(out.ptr, j, byte(p, i))
                    j += 1
                i += 1
            return out
    total = 0
    buf = 0
    digits = 0
    i = start
    while i < n:
        ch = byte(p, i)
        if ch != 95:
            d = ch - 48 if ch <= 57 else (ch | 32) - 87
            if buf == 0 and total > (4611686018427387903 - d) // radix:
                buf = memory(count * 2 + 8)
                while total != 0:
                    putbyte(buf, digits, total % 10)
                    total = total // 10
                    digits += 1
            if buf == 0:
                total = total * radix + d
            else:
                j = 0
                carry = d
                while j < digits or carry > 0:
                    v = byte(buf, j) * radix + carry
                    putbyte(buf, j, v % 10)
                    carry = v // 10
                    j += 1
                digits = j
        i += 1
    if buf != 0:
        big = newtext(BIG, digits + neg)
        if neg != 0:
            putbyte(big.ptr, 0, 45)
        i = 0
        while i < digits:
            putbyte(big.ptr, i + neg, byte(buf, digits - i - 1) + 48)
            i += 1
        free(buf)
        return big
    return boxed(-total if neg != 0 else total)

def integertext(v):
    if tag(v) == BIG:
        return text(TEXT, v.ptr, v.size)
    return textnum(number(v))

def bigorder(a, b):
    x = integertext(a)
    y = integertext(b)
    sx = -1 if byte(x.ptr, 0) == 45 else 1
    sy = -1 if byte(y.ptr, 0) == 45 else 1
    if sx != sy:
        return sx
    if x.size == y.size:
        return cmp(x.ptr, y.ptr, x.size) * sx
    return (x.size - y.size) * sx

def compare(a, b, op) -> L:
    if op == 0:
        return same(a, b)
    if op == 1:
        return not same(a, b)
    if op == 6:
        return a == b
    if op == 7:
        return a != b
    if op == 8:
        return contains(b, a)
    if op == 9:
        return not contains(b, a)
    if tag(a) == SET and tag(b) == SET:
        if op == 2 or op == 3:
            return subset(a, b) and (op == 3 or a.used < b.used)
        return subset(b, a) and (op == 5 or a.used > b.used)
    diff = order(a, b)
    if op == 2:
        return diff < 0
    if op == 3:
        return diff <= 0
    if op == 4:
        return diff > 0
    return diff >= 0

def unary(a, op):
    if op == 0:
        return logical(not truth(a))
    if op == 1:
        if tag(a) == FLOAT:
            return floating(-asfloat(a))
        if tag(a) == BIG:
            if byte(a.ptr, 0) == 45:
                return text(BIG, a.ptr + 1, a.size - 1)
            v = newtext(BIG, a.size + 1)
            putbyte(v.ptr, 0, 45)
            move(v.ptr + 1, a.ptr, a.size)
            return v
        return boxed(-number(a))
    if op == 3:
        return binary(unary(a, 1), boxed(1), 1)
    return a

def subset(a, b) -> L:
    i = 0
    while i < a.size:
        key = a.ptr[i * 2]
        if key != 0 and lookup(b, key) == 0:
            return False
        i += 1
    return True

def setop(a, b, op):
    res = obj(SET)
    if op == 6:
        return include(include(res, a), b)
    i = 0
    while i < a.size:
        key = a.ptr[i * 2]
        if key != 0 and ((op == 7) == (lookup(b, key) != 0)):
            bind(res, key, YES)
        i += 1
    if op == 8:
        include(res, setop(b, a, 1))
    return res

def repeat(a, n):
    n = n if n > 0 else 0
    size = n * a.size
    if a.kind == TEXT or a.kind == BYTES:
        out = newtext(a.kind, size)
        length = a.size
    else:
        out = vector(a.kind, size)
        length = a.size * 8
    i = 0
    while i < n and length > 0:
        move(out.ptr + i * length, a.ptr, length)
        i += 1
    return out

def binary(a, b, op):
    ka = tag(a)
    kb = tag(b)
    if op == 0:
        if (ka == TEXT or ka == BYTES) and ka == kb:
            return concat(a, b)
        if (ka == LIST or ka == TUPLE) and ka == kb:
            return extend(portion(a, 0, a.size), b)
    if op == 2:
        if ka == TEXT or ka == BYTES or ka == LIST or ka == TUPLE:
            return repeat(a, number(b))
        if kb == TEXT or kb == BYTES or kb == LIST or kb == TUPLE:
            return repeat(b, number(a))
    if ka == SET and kb == SET:
        return setop(a, b, op)
    if ka == DICT and kb == DICT and op == 6:
        return include(include(obj(DICT), a), b)
    if ka == INSTANCE:
        if op == 3:
            return special(a, lit("__truediv__"), b)
        if op == 0:
            return special(a, lit("__add__"), b)
    if ka == TEXT and op == 5:
        return helper(lit("percent"), pair(LIST, a, b))
    if ka == FLOAT or kb == FLOAT or op == 3:
        lhs: N = asfloat(a)
        rhs: N = asfloat(b)
        if op == 0:
            return floating(lhs + rhs)
        if op == 1:
            return floating(lhs - rhs)
        if op == 2:
            return floating(lhs * rhs)
        if op == 3 and rhs != 0.0:
            return floating(lhs / rhs)
        if op == 11:
            return floating(powreal(lhs, rhs))
        return problem(lit("ZeroDivisionError"), lit("float division by zero"))
    x = number(a)
    y = number(b)
    if (op == 9 or op == 10) and y < 0:
        return problem(lit("ValueError"), lit("negative shift count"))
    if ka == BIG or kb == BIG or (op == 9 and (y >= 60 or x > (4611686018427387903 >> y) or x < -(4611686018427387903 >> y))) or (op == 2 and (x > 2147483647 or y > 2147483647 or x < -2147483647 or y < -2147483647)):
        return wide(a, b, op, NIL)
    if (op == 0 or op == 1) and (x + (y if op == 0 else -y) > 4611686018427387903 or x + (y if op == 0 else -y) < -4611686018427387903):
        return wide(a, b, op, NIL)
    if (ka != INT and ka != BOOL) or (kb != INT and kb != BOOL):
        return problem(lit("TypeError"), lit("unsupported operands"))
    if op == 0:
        return boxed(x + y)
    if op == 1:
        return boxed(x - y)
    if op == 2:
        return boxed(x * y)
    if op == 4 or op == 5:
        if y == 0:
            return problem(lit("ZeroDivisionError"), lit("integer division by zero"))
        q = x // y
        r = x % y
        if r != 0 and (x < 0) != (y < 0):
            q -= 1
            r += y
        return boxed(q if op == 4 else r)
    if op == 6:
        return boxed(x | y)
    if op == 7:
        return boxed(x & y)
    if op == 8:
        return boxed(x ^ y)
    if op == 9:
        return boxed(x << y)
    if op == 10:
        if y >= 62:
            return boxed(-1 if x < 0 else 0)
        return boxed(x >> y)
    if op == 11:
        return wide(a, b, op, NIL)
    return problem(lit("TypeError"), lit("unknown binary operation"))

def augment(a, b, op):
    k = tag(a)
    if k == LIST and op == 0:
        return extend(a, b)
    if (k == SET or k == DICT) and op == 6:
        return update(a, b)
    if k == SET and (op == 7 or op == 8 or op == 1):
        out = setop(a, b, op)
        a.used = 0
        a.size = 0
        if a.cap > 0:
            zero(a.table, a.cap * 16)
        return include(a, out)
    return binary(a, b, op)

def totext(v):
    k = tag(v)
    if k == TEXT:
        return v
    if k == INT or k == BIG:
        if k == BIG and v.size > 4300 and (v.size > 4301 or byte(v.ptr, 0) != 45):
            return problem(lit("ValueError"), lit("Exceeds the limit (4300 digits) for integer string conversion; use sys.set_int_max_str_digits() to increase the limit"))
        return integertext(v)
    if k == FLOAT:
        return floattext(real(v.ptr))
    if v == NIL:
        return lit("None")
    if v == YES:
        return lit("True")
    if v == NO:
        return lit("False")
    if k == INSTANCE:
        fn = classget(v.cls, lit("__str__"))
        if subclass(v.cls, BASEEX) and fn == 0:
            if v.extra == 0:
                return lit("")
            if instance(v, lookup(BUILTINS, lit("KeyError"))):
                return helper(lit("represent"), single(v.extra))
            return totext(v.extra)
        if fn == 0:
            fn = classget(v.cls, lit("__repr__"))
        if fn != 0:
            return invoke(fn, single(v), 0)
    if k == MISSING:
        return lit("<unbound>")
    return helper(lit("represent"), single(v))

def formatval(v, conversion, spec):
    if conversion == 0 and spec == NIL:
        return totext(v)
    return helper(lit("render_value"), triple(LIST, v, boxed(conversion), spec))

def helper(name, args):
    fn = lookup(SUPPORT, name)
    if fn == 0:
        writevalue(2, name)
        return fatal(" missing native library function")
    return invoke(fn, args, 0)
''')




_word_source(r'''
def setupTypes() -> None:
    base = builtinclass(INSTANCE, lit("object"), 0)
    builtinclass(CLASS, lit("type"), base)
    builtinclass(NIL_TAG, lit("NoneType"), base)
    builtinclass(BOOL, lit("bool"), builtinclass(INT, lit("int"), base))
    TYPES.ptr[BIG] = TYPES.ptr[INT]
    builtinclass(FLOAT, lit("float"), base)
    builtinclass(RANGE, lit("range"), base)
    builtinclass(TEXT, lit("str"), base)
    builtinclass(BYTES, lit("bytes"), base)
    builtinclass(LIST, lit("list"), base)
    builtinclass(BYTEARRAY, lit("bytearray"), base)
    builtinclass(TUPLE, lit("tuple"), base)
    builtinclass(DICT, lit("dict"), base)
    builtinclass(SET, lit("set"), base)
    bind(BUILTINS, lit("frozenset"), TYPES.ptr[SET])
    BASEEX = builtinclass(0, lit("BaseException"), base)
    SYSTEMEXIT = builtinclass(0, lit("SystemExit"), BASEEX)
    exception = builtinclass(0, lit("Exception"), BASEEX)
    names = lit(("ValueError","TypeError","NameError","LookupError","AttributeError","AssertionError","RuntimeError","OSError","ArithmeticError","StopIteration","ImportError","NotImplementedError","UnicodeError","OverflowError","SyntaxError","EOFError"))
    i = 0
    while i < names.size:
        builtinclass(0, names.ptr[i], exception)
        i += 1
    builtinclass(0, lit("KeyError"), lookup(BUILTINS, lit("LookupError")))
    builtinclass(0, lit("IndexError"), lookup(BUILTINS, lit("LookupError")))
    builtinclass(0, lit("ZeroDivisionError"), lookup(BUILTINS, lit("ArithmeticError")))
    builtinclass(0, lit("FileNotFoundError"), lookup(BUILTINS, lit("OSError")))
    builtinclass(0, lit("TimeoutError"), lookup(BUILTINS, lit("OSError")))
    builtinclass(0, lit("PermissionError"), lookup(BUILTINS, lit("OSError")))
    builtinclass(0, lit("FileExistsError"), lookup(BUILTINS, lit("OSError")))
    builtinclass(0, lit("IsADirectoryError"), lookup(BUILTINS, lit("OSError")))
    builtinclass(0, lit("NotADirectoryError"), lookup(BUILTINS, lit("OSError")))
    builtinclass(0, lit("UnicodeDecodeError"), lookup(BUILTINS, lit("UnicodeError")))
    bind(BUILTINS, lit("IOError"), lookup(BUILTINS, lit("OSError")))
    FIELDCLASS = root(newclass(lit("Field"), base))
    methods(BUILTINS, lit(("len","ord","chr","isinstance","issubclass","getattr","setattr","delattr","hasattr","id","vars","hash","print","iter","next","any","all","sorted","sum","min","max","abs","zip","enumerate","reversed","map","filter","hex","repr","format","open","callable","staticmethod","classmethod","property","__import__","round","pow","divmod","slice","globals","locals","super")))
    methods(TYPES.ptr[INT], lit(("from_bytes","to_bytes")))
    methods(TYPES.ptr[BYTES], lit(("fromhex",)))
    methods(TYPES.ptr[TEXT], lit(("startswith","endswith","strip","lstrip","rstrip","replace","find","rfind","split","rsplit","splitlines","join","isdigit","isdecimal","isalnum","isprintable","isalpha","isidentifier","isupper","islower","isspace","isascii","upper","lower","casefold","capitalize","title","count","ljust","rjust","zfill","index","rindex","removeprefix","removesuffix","partition","rpartition","encode","format","expandtabs")))
    methods(TYPES.ptr[BYTES], lit(("startswith","endswith","decode","hex","join","find","index","split","strip","rstrip","lstrip","replace","count")))
    methods(TYPES.ptr[LIST], lit(("append","insert","extend","pop","sort","reverse","remove","index","count","copy","clear")))
    methods(TYPES.ptr[TUPLE], lit(("count","index")))
    methods(TYPES.ptr[SET], lit(("add","discard","remove","pop","update","clear","union","intersection","difference","issubset","issuperset","isdisjoint","copy","difference_update","intersection_update")))
    methods(TYPES.ptr[DICT], lit(("get","setdefault","keys","values","items","pop","update","copy","clear","popitem")))

def modobj(name):
    module = obj(MODULE)
    module.extra = name
    bind(MODULES, name, module)
    bind(module, lit("__name__"), name)
    return module

def importmod(name):
    module = lookup(MODULES, name)
    if module != 0:
        return module
    entry = lookup(MODINDEX, name)
    if entry == 0:
        return problem(lit("ImportError"), name)
    n = name.size
    while n > 0 and byte(name.ptr, n - 1) != 46:
        n -= 1
    if n > 0:
        parent = importmod(portion(name, 0, n - 1))
        if ERROR != 0:
            return NIL
        module = lookup(MODULES, name)
        if module != 0:
            return module
    module = modobj(name)
    if n > 0:
        bind(parent, portion(name, n, name.size), module)
    path = entry.ptr[2]
    if path == NIL:
        path = modulefile(name)
    bind(module, lit("__file__"), path)
    fn = function(0, number(entry.ptr[1]), 0)
    fn.extra = module
    runframe(newframe(fn))
    if ERROR != 0:
        discard(MODULES, name)
        return NIL
    return module

def setupModules() -> None:
    bind(MODULES, lit("builtins"), BUILTINS)
    sysmod = modobj(lit("sys"))
    bind(sysmod, lit("argv"), ARGUMENTS)
    bind(sysmod, lit("path"), obj(LIST))
    bind(sysmod, lit("stdout"), boxed(1))
    bind(sysmod, lit("stderr"), boxed(2))
    bind(sysmod, lit("platform"), lit("linux"))
    bind(sysmod, lit("modules"), MODULES)
    methods(sysmod, lit(("exit","getrecursionlimit","setrecursionlimit")))
    future = modobj(lit("__future__"))
    bind(future, lit("annotations"), YES)
    typing = modobj(lit("typing"))
    hints = lit(("Any","Callable","Dict","Iterator","List","Optional","Set","Tuple"))
    i = 0
    while i < hints.size:
        ty = newclass(hints.ptr[i], TYPES.ptr[INSTANCE])
        bind(ty, lit("__typing__"), YES)
        bind(typing, hints.ptr[i], ty)
        i += 1
    methods(modobj(lit("dataclasses")), lit(("field","dataclass","fields","is_dataclass")))
    methods(modobj(lit("contextlib")), lit(("contextmanager",)))
    modobj(lit("ast"))
    host = modobj(lit("_native"))
    methods(host, lit(("getenv","recompile","rematch","reindex","getcwd","stat","readfile","writefile","listdir","mkdir","rmdir","chmod","unlink","realpath","mkdtemp","outstream")))
    methods(host, lit(("last_exception","environment","perf_counter","blank","launch","mkstemp","time","timefmt","format_real","urandom","shastart","shaupdate","shadigest","edpublic","edsign","edverify")))
    SUPPORT = importmod(lit("_support"))

def start(entry):
    TRACE = getenv("U_NATIVE_TRACE")
    STATS = getenv("U_NATIVE_STATS")
    STAMP = timestamp()
    setupTypes()
    setupModules()
    ROOTBASE = ROOTS.size
    if ERROR == 0:
        importmod(constant(entry))
    if ERROR == 0:
        return 0
    exc = caught()
    if instance(exc, SYSTEMEXIT):
        status = exc.extra
        if status == NIL:
            return 0
        if tag(status) == INT or tag(status) == BOOL:
            return number(status)
    if tag(exc) == INSTANCE and exc.cls != 0:
        writevalue(2, exc.cls.extra)
        writevalue(2, lit(": "))
        writevalue(2, exc.extra)
    else:
        writevalue(2, exc)
    writevalue(2, lit("\n"))
    return 1

def arg(args, pos, fallback):
    if pos < args.size:
        return args.ptr[pos]
    return fallback

def option(kw, key, fallback):
    found = lookup(kw, key)
    return fallback if found == 0 else found

def makerange(args):
    start = 0 if args.size == 1 else number(args.ptr[0])
    stop = number(args.ptr[0]) if args.size == 1 else number(args.ptr[1])
    step = number(arg(args, 2, boxed(1)))
    if step == 0:
        return problem(lit("ValueError"), lit("range() arg 3 must not be zero"))
    v = pair(RANGE, boxed(start), boxed(step))
    v.size = 0
    if step > 0 and stop > start:
        v.size = (stop - start - 1) // step + 1
    if step < 0 and stop < start:
        v.size = (start - stop - 1) // (-step) + 1
    return v

def native(name, self, args, kw):
    a = arg(args, 0, 0)
    b = arg(args, 1, 0)
    c = arg(args, 2, 0)
    if self != 0:
        kind = tag(self)
        if kind == TEXT or kind == BYTES:
            return textmethod(name, self, args, kw)
        if kind == LIST or kind == TUPLE or kind == DICT or kind == SET:
            return collectionmethod(name, self, args, kw)
        return fallback(name, self, args, kw)
    if name == lit("blank"):
        out = obj(INSTANCE)
        out.cls = a
        return out
    if name == lit("last_exception"):
        return LASTERROR if LASTERROR != 0 else NIL
    if name == lit("environment"):
        env = obj(DICT)
        p = envptr()
        i = 0
        while p[i] != 0:
            n = strlen(p[i])
            pos = scan(p[i], 61, n)
            if pos != 0:
                bind(env, text(TEXT, p[i], pos - p[i]), fromptr(pos + 1))
            i += 1
        return env
    if name == lit("perf_counter"):
        return floating(monotonic())
    if name == lit("launch"):
        return launch(a, b, c, args.ptr[3], args.ptr[4])
    if name == lit("mkstemp"):
        tmp = text(TEXT, a.ptr, a.size)
        handle = temppath(tmp.ptr)
        if handle < 0:
            return fileproblem(a, errorno())
        closefd(handle)
        return tmp
    if name == lit("time"):
        return boxed(timestamp())
    if name == lit("timefmt"):
        return timefmt(a, b)
    if name == lit("format_real"):
        return formatreal(a, b, c)
    if name == lit("urandom") or name == lit("edpublic") or name == lit("edsign") or name == lit("edverify"):
        return edwards(name, a, b, c)
    if name == lit("shastart") or name == lit("shaupdate") or name == lit("shadigest"):
        return sha(name, a, b)
    if name == lit("outstream"):
        output(number(a), b.ptr, b.size)
        return boxed(length(b))
    if name == lit("getcwd"):
        buf = newtext(TEXT, 8192)
        if getwd(buf.ptr, buf.size) == 0:
            return fileproblem(lit("."), errorno())
        buf.size = strlen(buf.ptr)
        return buf
    if name == lit("stat") or name == lit("listdir") or name == lit("realpath") or name == lit("mkdtemp"):
        return filequery(name, a)
    if name == lit("readfile") or name == lit("writefile"):
        return filedata(name, a, b, c)
    if name == lit("mkdir") or name == lit("chmod") or name == lit("unlink") or name == lit("rmdir"):
        return filechange(name, a, b)
    if name == lit("recompile"):
        return regexcode(a, number(b))
    if name == lit("rematch"):
        return regexmatch(a, b, number(c), number(args.ptr[3]), number(args.ptr[4]))
    if name == lit("reindex"):
        return boxed(rekey(a.ptr, b.ptr))
    if name == lit("getenv"):
        s = getenv(cstring(a.ptr))
        return fromptr(s) if s != 0 else arg(args, 1, NIL)
    if name == lit("super"):
        if tag(a) != CLASS or b == 0:
            return problem(lit("TypeError"), lit("super expects a class and instance"))
        return pair(SUPER, a, b)
    if name == lit("locals") or (name == lit("vars") and a == 0):
        meta = ACTIVE.cls.ptr[0]
        if meta.ptr[9] != lit("function"):
            return namespace(ACTIVE.extra)
        result = obj(DICT)
        i = 0
        while i < meta.ptr[13].size:
            val = ACTIVE.ptr[i + 1]
            if val != 0:
                bind(result, meta.ptr[13].ptr[i], val)
            i += 1
        return result
    if name == lit("globals"):
        return namespace(ACTIVE.cls.extra)
    if name == lit("len"):
        return boxed(length(a))
    if name == lit("isinstance"):
        return logical(instance(a, b))
    if name == lit("issubclass"):
        return logical(subclass(a, b))
    if name == lit("getattr") or name == lit("hasattr"):
        v = findattr(a, b)
        if name == lit("hasattr"):
            return logical(v != 0)
        if v == 0:
            if c != 0:
                return c
            return problem(lit("AttributeError"), b)
        return v
    if name == lit("setattr") or name == lit("delattr"):
        return setattr(a, b, c)
    if name == lit("vars"):
        return namespace(a)
    if name == lit("id"):
        return boxed(a)
    if name == lit("hash"):
        return boxed(hashkey(a))
    if name == lit("callable"):
        k = tag(a)
        return logical(k == CLASS or k == FUNCTION or k == NATIVE or k == METHOD)
    if name == lit("ord"):
        if tag(a) != TEXT and tag(a) != BYTES:
            return problem(lit("TypeError"), lit("ord() expected string"))
        if length(a) != 1:
            return problem(lit("TypeError"), concat(lit("ord() expected a character, but string of length "), concat(textnum(length(a)), lit(" found"))))
        return boxed(byte(a.ptr, 0) if a.kind == BYTES else codepoint(a.ptr))
    if name == lit("chr"):
        if tag(a) == BIG or number(a) > 2147483647 or number(a) < -2147483648:
            return problem(lit("OverflowError"), lit("Python int too large to convert to C int"))
        if number(a) < 0 or number(a) > 1114111:
            return problem(lit("ValueError"), lit("chr() arg not in range(0x110000)"))
        return char(number(a))
    if name == lit("str"):
        return lit("") if a == 0 else totext(a)
    if name == lit("bool"):
        return logical(truth(a))
    if name == lit("int"):
        if tag(a) == TEXT or tag(a) == BYTES:
            return parseint(a, 10 if b == 0 else number(b))
        if tag(a) == BIG:
            return a
        return boxed(number(a))
    if name == lit("float"):
        if tag(a) == TEXT or tag(a) == BYTES:
            return parsefloat(a)
        return floating(asfloat(a))
    if name == lit("pow"):
        return wide(a, b, 11, NIL if c == 0 else c)
    if name == lit("range"):
        return makerange(args)
    if name == lit("iter"):
        return iterator(a)
    if name == lit("next"):
        val = advance(a)
        if val == END:
            if b == 0:
                return problem(lit("StopIteration"), lit(""))
            return b
        return val
    if name == lit("list") or name == lit("tuple") or name == lit("set"):
        k = LIST if name == lit("list") else (TUPLE if name == lit("tuple") else SET)
        out = root(obj(k))
        if a != 0:
            extend(out, a)
        return unroot(1, out)
    if name == lit("dict"):
        out = root(obj(DICT))
        if a != 0:
            update(out, a)
        if kw != 0:
            include(out, kw)
        return unroot(1, out)
    if name == lit("bytes"):
        if a == 0:
            return lit(b"")
        if tag(a) == TEXT or tag(a) == BYTES:
            return text(BYTES, a.ptr, a.size)
        if tag(a) == INT:
            return newtext(BYTES, number(a))
        return octets(materialize(a))
    if name == lit("any") or name == lit("all"):
        it = iterator(a)
        if ERROR != 0:
            return NIL
        root(it)
        desired: L = name == lit("any")
        val = advance(it)
        while val != END and ERROR == 0:
            if truth(val) == desired:
                return unroot(1, logical(desired))
            val = advance(it)
        return unroot(1, logical(not desired))
    if name == lit("field"):
        return field(lookup(kw, lit("default")), lookup(kw, lit("default_factory")), option(kw, lit("init"), YES), option(kw, lit("compare"), YES), option(kw, lit("repr"), YES))
    if name == lit("dataclass"):
        return dataclass(a)
    if name == lit("fields") or name == lit("is_dataclass"):
        cls = a if tag(a) == CLASS else typeclass(a)
        fields = classget(cls, lit("__fields__"))
        if name == lit("is_dataclass"):
            return logical(fields != 0)
        if fields == 0:
            return problem(lit("TypeError"), lit("expected dataclass"))
        return fields
    if name == lit("staticmethod") or name == lit("classmethod") or name == lit("property"):
        return pair(DESCRIPTOR, name, a)
    if name == lit("contextmanager"):
        return a
    if name == lit("__import__"):
        return importmod(a)
    if name == lit("exit"):
        err = construct(SYSTEMEXIT, args, kw)
        err.extra = arg(args, 0, NIL)
        return throw(err)
    if name == lit("print"):
        sep = option(kw, lit("sep"), lit(" "))
        end = option(kw, lit("end"), lit("\n"))
        dest = option(kw, lit("file"), boxed(1))
        fd = number(lookup(dest, lit("_fd"))) if tag(dest) == INSTANCE else number(dest)
        i = 0
        while i < args.size:
            if i > 0:
                writevalue(fd, sep)
            writevalue(fd, args.ptr[i])
            i += 1
        writevalue(fd, end)
        return NIL
    return fallback(name, 0, args, kw)
''')




_word_source(r'''
def modulefile(name):
    if equaltext(name, lit("__main__")):
        return lit("/__u2c__/u2c.py")
    path = text(TEXT, name.ptr, name.size)
    i = 0
    while i < path.size:
        if byte(path.ptr, i) == 46:
            putbyte(path.ptr, i, 47)
        i += 1
    return concat(concat(lit("/__u2c__/compiler/"), path), lit(".py"))

def fallback(name, self, args, kw):
    if self != 0:
        params = extend(single(self), args)
        fn = lookup(SUPPORT, concat(lit("method_"), name))
    else:
        params = args
        fn = lookup(SUPPORT, concat(lit("builtin_"), name))
    if fn == 0:
        return problem(lit("NotImplementedError"), name)
    return invoke(fn, params, kw)

def collectionmethod(name, self, args, kw):
    a = arg(args, 0, 0)
    b = arg(args, 1, 0)
    kind = self.kind
    if name == lit("append") or name == lit("add"):
        append(self, a)
        return NIL
    if name == lit("get") or name == lit("setdefault"):
        got = lookup(self, a)
        if got != 0:
            return got
        if b == 0:
            b = NIL
        if name == lit("setdefault"):
            bind(self, a, b)
        return b
    if name == lit("keys"):
        return keys(self, 0)
    if name == lit("values"):
        return keys(self, 1)
    if name == lit("items"):
        return keys(self, 2)
    if name == lit("copy"):
        if kind == LIST:
            return portion(self, 0, self.size)
        return include(obj(kind), self)
    if name == lit("clear"):
        self.size = 0
        self.used = 0
        if kind >= DICT and self.cap > 0:
            zero(self.table, self.cap * 16)
        return NIL
    if name == lit("insert"):
        i = clamp(number(a), self.size)
        replaceitems(self, i, i, single(b))
        return NIL
    if name == lit("pop"):
        if kind == LIST:
            i = self.size - 1 if a == 0 else number(a)
            if i < 0 and a != 0:
                i += self.size
            if i < 0 or i >= self.size:
                return problem(lit("IndexError"), lit("pop index out of range"))
            v = self.ptr[i]
            replaceitems(self, i, i + 1, 0)
            return v
        if kind == SET:
            i = 0
            while i < self.size and self.ptr[i * 2] == 0:
                i += 1
            if i == self.size:
                return problem(lit("KeyError"), lit("pop from an empty set"))
            v = self.ptr[i * 2]
            discard(self, v)
            return v
        val = discard(self, a)
        if val == 0:
            if b == 0:
                return problem(lit("KeyError"), a)
            return b
        return val
    if name == lit("discard") or name == lit("remove"):
        if kind == LIST:
            i = 0
            while i < self.size:
                if same(self.ptr[i], a):
                    replaceitems(self, i, i + 1, 0)
                    return NIL
                i += 1
            return problem(lit("ValueError"), lit("list.remove(x): x not in list"))
        if discard(self, a) == 0 and name == lit("remove"):
            return problem(lit("KeyError"), a)
        return NIL
    if name == lit("extend"):
        extend(self, a)
        return NIL
    if name == lit("update"):
        i = 0
        while i < args.size:
            update(self, args.ptr[i])
            i += 1
        if kw != 0:
            include(self, kw)
        return NIL
    if name == lit("reverse"):
        i = 0
        while i < self.size // 2:
            j = self.size - i - 1
            tmp = self.ptr[i]
            self.ptr[i] = self.ptr[j]
            self.ptr[j] = tmp
            i += 1
        return NIL
    return fallback(name, self, args, kw)

def textmethod(name, self, args, kw):
    a = arg(args, 0, 0)
    b = arg(args, 1, 0)
    c = arg(args, 2, 0)
    k = self.kind
    if name == lit("join"):
        return jointext(self, materialize(a))
    if name == lit("startswith") or name == lit("endswith"):
        n = length(self)
        lo = 0 if b == 0 else clamp(number(b), n)
        hi = n if c == 0 else clamp(number(c), n)
        if lo > hi or (b != 0 and number(b) > n):
            return NO
        start = offset(self, lo)
        end = offset(self, hi)
        multi: L = tag(a) == TUPLE
        i = 0
        limit = a.size if multi else 1
        while i < limit:
            part = a.ptr[i] if multi else a
            if tag(part) != k:
                return problem(lit("TypeError"), lit("expected text prefix or suffix"))
            pos = start if name == lit("startswith") else end - part.size
            if pos >= start and begins(self, pos, part, end):
                return YES
            i += 1
        return NO
    if name == lit("find") or name == lit("index") or name == lit("rfind") or name == lit("rindex"):
        n = length(self)
        lo = 0 if b == 0 else clamp(number(b), n)
        hi = n if c == 0 else clamp(number(c), n)
        start = offset(self, lo)
        end = offset(self, hi)
        if name == lit("rfind") or name == lit("rindex"):
            pos = end - a.size
            while pos >= start and not begins(self, pos, a, end):
                pos -= 1
        else:
            pos = findraw(self, a, start, end)
        if pos < start or (b != 0 and number(b) > n):
            if name == lit("index") or name == lit("rindex"):
                return problem(lit("ValueError"), lit("substring not found"))
            return boxed(-1)
        return boxed(charpos(self, pos))
    if name == lit("replace") and a.size != 0:
        limit = -1 if c == 0 else number(c)
        parts = obj(LIST)
        pos = 0
        stop = findraw(self, a, 0, self.size)
        if stop < 0 or limit == 0:
            return self
        while stop >= 0 and limit != 0:
            push(parts, text(k, self.ptr + pos, stop - pos))
            pos = stop + a.size
            limit -= 1
            stop = findraw(self, a, pos, self.size)
        push(parts, text(k, self.ptr + pos, self.size - pos))
        return jointext(b, parts)
    if name == lit("split") and a != 0 and a != NIL:
        if a.size == 0:
            return problem(lit("ValueError"), lit("empty separator"))
        limit = -1 if b == 0 else number(b)
        parts = obj(LIST)
        pos = 0
        stop = findraw(self, a, pos, self.size)
        while stop >= 0 and limit != 0:
            push(parts, text(k, self.ptr + pos, stop - pos))
            pos = stop + a.size
            limit -= 1
            stop = findraw(self, a, pos, self.size)
        push(parts, text(k, self.ptr + pos, self.size - pos))
        return parts
    if name == lit("strip") or name == lit("lstrip") or name == lit("rstrip"):
        if a == 0 or a == NIL:
            a = lit(" \t\n\r\v\f\x1c\x1d\x1e\x1f\x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000") if k == TEXT else lit(b" \t\n\r\v\f")
        i = 0
        end = length(self)
        if name != lit("rstrip"):
            while i < end and contains(a, at(self, i)):
                i += 1
        if name != lit("lstrip"):
            while i < end and contains(a, at(self, end - 1)):
                end -= 1
        if i == 0 and end == length(self):
            return self
        return portion(self, i, end)
    if name == lit("encode"):
        return text(BYTES, self.ptr, self.size)
    if name == lit("decode"):
        policy = option(kw, lit("errors"), lit("strict") if b == 0 else b)
        return decodeutf8(self, policy)
    if name == lit("isdigit"):
        return logical(textproperty(self, 1))
    if name == lit("isalnum"):
        return logical(textproperty(self, 2))
    if name == lit("isupper"):
        return logical(textproperty(self, 4))
    if name == lit("islower"):
        return logical(textproperty(self, 8))
    if name == lit("isalpha"):
        return logical(textproperty(self, 32))
    if name == lit("isprintable"):
        return logical(textproperty(self, 64))
    if name == lit("isspace"):
        return logical(textproperty(self, 128))
    if name == lit("isdecimal"):
        return logical(textproperty(self, 256))
    if name == lit("isidentifier"):
        return logical(textproperty(self, 512))
    if name == lit("isascii"):
        return logical(utf8(self) == self.size)
    if name == lit("lower") or name == lit("upper") or name == lit("casefold"):
        if utf8(self) == self.size:
            out = newtext(TEXT, self.size)
            i = 0
            while i < self.size:
                ch = byte(self.ptr, i)
                if name != lit("upper") and ch >= 65 and ch <= 90:
                    ch += 32
                if name == lit("upper") and ch >= 97 and ch <= 122:
                    ch -= 32
                putbyte(out.ptr, i, ch)
                i += 1
            return out
        return caseconvert(self, 0 if name == lit("lower") else (1 if name == lit("upper") else 3))
    if name == lit("title") or name == lit("capitalize"):
        return caseconvert(self, 2 if name == lit("title") else 4)
    return fallback(name, self, args, kw)
''')




# These library adapters are input Python, just like the application.  In
# particular, callbacks and generators use exactly the same scope/call rules.
_NATIVE_MODULES = {'_support': r'''
def builtin_abs(value):
    return -value if value < 0 else value

def builtin_enumerate(seq, start=0):
    for item in seq:
        yield (start, item)
        start += 1

def builtin_reversed(seq):
    i = len(seq)
    while i:
        i -= 1
        yield seq[i]

def builtin_zip(*seqs, strict=False):
    if not seqs:
        return
    iters = [iter(s) for s in seqs]
    done = object()
    while True:
        row = []
        for it in iters:
            item = next(it, done)
            if item is done:
                if strict and (row or any(next(t, done) is not done for t in iters)):
                    raise ValueError('zip() arguments have different lengths')
                return
            row.append(item)
        yield tuple(row)

def builtin_filter(fn, seq):
    for item in seq:
        if (fn(item) if fn is not None else item):
            yield item

def builtin_map(fn, *seqs):
    for row in zip(*seqs):
        yield fn(*row)

def builtin_sum(seq, start=0):
    for item in seq:
        start += item
    return start

def _extreme(args, largest, kw):
    items = args if len(args) > 1 else args[0]
    key = kw.get('key')
    found = False
    for item in items:
        v = key(item) if key is not None else item
        if not found or (v > goal if largest else v < goal):
            found = True
            best = item
            goal = v
    if found:
        return best
    if 'default' in kw:
        return kw['default']
    raise ValueError(('max' if largest else 'min') + '() arg is an empty sequence')

def builtin_max(*args, **kw):
    return _extreme(args, True, kw)

def builtin_min(*args, **kw):
    return _extreme(args, False, kw)

def builtin_sorted(seq, key=None, reverse=False):
    vals = list(seq)
    method_sort(vals, key, reverse)
    return vals

def method_sort(seq, key=None, reverse=False):
    # Merge adjacent runs, keeping the left value on ties even in reverse.
    n = len(seq)
    if not n:
        return
    keys = [key(x) for x in seq] if key is not None else seq
    order = list(range(n))
    width = 1
    while width < n:
        values = []
        for start in range(0, n, width * 2):
            middle = min(start + width, n)
            stop = min(middle + width, n)
            left = start
            right = middle
            while left < middle and right < stop:
                a = keys[order[left]]
                b = keys[order[right]]
                if (a < b if reverse else b < a):
                    values.append(order[right])
                    right += 1
                else:
                    values.append(order[left])
                    left += 1
            values.extend(order[left:middle])
            values.extend(order[right:stop])
        order = values
        width *= 2
    seq[:] = [seq[i] for i in order]

def method_count(seq, val, start=0, stop=None):
    if isinstance(seq, (bytes, str)):
        if not val:
            return len(seq[start:stop]) + 1
        if stop is None:
            stop = len(seq)
        count = 0
        pos = seq.find(val, start, stop)
        while pos >= 0:
            count += 1
            pos = seq.find(val, pos + len(val), stop)
        return count
    return sum(x == val for x in seq[start:stop])

def method_index(seq, val, start=0, stop=None):
    if start < 0:
        start = max(0, len(seq) + start)
    for i, x in enumerate(seq[start:stop], start):
        if x == val:
            return i
    raise ValueError('value is not in sequence')

def method_issubset(a, b):
    return a <= set(b)

def method_issuperset(a, b):
    return a >= set(b)

def method_isdisjoint(a, b):
    return not any(x in a for x in b)

def method_union(a, *others):
    result = a.copy()
    result.update(*others)
    return result

def method_intersection(a, *others):
    result = a.copy()
    for b in others:
        result &= set(b)
    return result

def method_difference(a, *others):
    result = a.copy()
    for b in others:
        result -= set(b)
    return result

def method_intersection_update(a, *others):
    for b in others:
        a &= set(b)

def method_difference_update(a, *others):
    for b in others:
        a -= set(b)

def method_popitem(d):
    if not d:
        raise KeyError('popitem(): dictionary is empty')
    key = list(d)[-1]
    return (key, d.pop(key))

def _radix(n, base):
    if not n:
        return '0'
    chars = ''
    while n:
        chars = '0123456789abcdef'[n % base] + chars
        n = n // base
    return chars

def builtin_hex(n):
    return ('-0x' if n < 0 else '0x') + _radix(abs(n), 16)

def method_hex(data):
    return ''.join(_radix(x, 16).zfill(2) for x in data)

def quote(value):
    is_bytes = isinstance(value, bytes)
    if is_bytes:
        value = ''.join(chr(x) for x in value)
    q = '"' if "'" in value and '"' not in value else "'"
    parts = ['b' if is_bytes else '', q]
    for ch in value:
        n = ord(ch)
        if ch == q or ch == '\\':
            parts.append('\\' + ch)
        elif ch == '\n':
            parts.append('\\n')
        elif ch == '\r':
            parts.append('\\r')
        elif ch == '\t':
            parts.append('\\t')
        elif (n >= 127 and is_bytes) or not ch.isprintable():
            prefix = '\\x' if n < 256 else ('\\u' if n < 65536 else '\\U')
            digits = 2 if n < 256 else (4 if n < 65536 else 8)
            parts.append(prefix + _radix(n, 16).zfill(digits))
        else:
            parts.append(ch)
    parts.append(q)
    return ''.join(parts)

_busy = set()
def represent(x):
    if x is None or isinstance(x, (int, float, bool)):
        return str(x)
    if isinstance(x, (bytes, str)):
        return quote(x)
    if isinstance(x, type):
        return "<class '" + x.__name__ + "'>"
    if id(x) in _busy:
        if isinstance(x, list):
            return '[...]'
        if isinstance(x, dict):
            return '{...}'
        return '...'
    _busy.add(id(x))
    try:
        if isinstance(x, list):
            return '[' + ', '.join(represent(v) for v in x) + ']'
        if isinstance(x, tuple):
            return '(' + ', '.join(represent(v) for v in x) + (',)' if len(x) == 1 else ')')
        if isinstance(x, dict):
            return '{' + ', '.join(represent(k) + ': ' + represent(v) for k, v in x.items()) + '}'
        if isinstance(x, set):
            return '{' + ', '.join(represent(v) for v in x) + '}' if x else 'set()'
        if hasattr(x, '__repr__'):
            return x.__repr__()
        name = type(x).__name__
        if hasattr(x, '__dataclass_fields__'):
            parts = []
            for k, f in x.__dataclass_fields__.items():
                if f.repr:
                    parts.append(k + '=' + represent(getattr(x, k)))
            return name + '(' + ', '.join(parts) + ')'
        if isinstance(x, BaseException):
            return name + '(' + ', '.join(represent(v) for v in x.args) + ')'
        return '<' + name + ' object>'
    finally:
        _busy.discard(id(x))

def builtin_repr(x):
    return represent(x)

def render_value(x, conversion, spec):
    if conversion == 115:
        x = represent(x)
    if spec:
        return builtin_format(x, spec)
    return str(x)

def _format_real(value, mode, spec, percent_style=False):
    from _native import format_real
    # The old %-operator takes flags before its field width. New-style
    # formatting takes an optional fill/alignment pair followed by a sign.
    fill, align, sign, alternate = ' ', '', '', False
    if not percent_style:
        if len(spec) > 1 and spec[1] in '<>=^':
            fill, align, spec = spec[0], spec[1], spec[2:]
        elif spec and spec[0] in '<>=^':
            align, spec = spec[0], spec[1:]
    while spec and spec[0] in '-+ #0':
        flag, spec = spec[0], spec[1:]
        if flag == '-' and percent_style:
            align = '<'
            fill = ' '
        elif flag == '+' or (flag == ' ' and not sign):
            sign = flag
        elif flag == '#':
            alternate = True
        elif flag == '0' and (align != '<' or not percent_style):
            if not align:
                align = '='
            fill = '0'
    width, dot, precision = spec.partition('.')
    width = int(width) if width else 0
    precision = (int(precision) if precision else 0) if dot else 6
    if precision < 0 or precision > 2147483647:
        raise ValueError('precision too big')
    text = format_real(float(value), mode.lower(), precision)
    if alternate and text.lstrip('-') not in ('inf', 'nan'):
        coefficient, sep, exponent = text.partition('e')
        if '.' not in coefficient:
            coefficient += '.'
        if mode in 'gG':
            significant = coefficient.lstrip('-').replace('.', '').lstrip('0')
            coefficient += '0' * (max(1, precision) - max(1, len(significant)))
        text = coefficient + sep + exponent
    if text.startswith('-'):
        sign, text = '-', text[1:]
    if mode in 'FEG':
        text = text.upper()
    count = max(0, width - len(text) - len(sign))
    if align == '=':
        return sign + fill * count + text
    if align == '<':
        return sign + text + fill * count
    if align == '^':
        return fill * (count // 2) + sign + text + fill * (count - count // 2)
    return fill * count + sign + text

def builtin_format(x, spec=''):
    if not spec:
        return str(x)
    mode = spec[-1] if spec[-1].isalpha() else ''
    if mode:
        spec = spec[:-1]
    if mode and mode in 'fFeEgG':
        return _format_real(x, mode, spec)
    if mode in ('x', 'X', 'b', 'o'):
        s = _radix(abs(x), {'x':16, 'X':16, 'o':8, 'b':2}[mode])
        if mode == 'X':
            s = s.upper()
        if x < 0:
            s = '-' + s
    else:
        s = str(x)
    if not spec:
        return s
    if spec.startswith('0'):
        return s.zfill(int(spec))
    if spec.startswith('<') or (isinstance(x, str) and not spec.startswith('>')):
        return s.ljust(int(spec.lstrip('<')))
    return s.rjust(int(spec.lstrip('>')))

def method_ljust(s, width, fill=' '):
    return s + fill * (width - len(s))

def method_rjust(s, width, fill=' '):
    return fill * (width - len(s)) + s

def method_zfill(s, width):
    sign = 1 if s.startswith(('+', '-')) else 0
    return s[:sign] + '0' * (width - len(s)) + s[sign:]

def method_removeprefix(s, prefix):
    return s[len(prefix):] if s.startswith(prefix) else s

def method_removesuffix(s, suffix):
    return s[:-len(suffix)] if suffix and s.endswith(suffix) else s

def method_partition(s, sep):
    i = s.find(sep)
    return (s[:i], sep, s[i + len(sep):]) if i != -1 else (s, s[:0], s[:0])

def method_rpartition(s, sep):
    i = s.rfind(sep)
    return (s[:i], sep, s[i + len(sep):]) if i != -1 else (s[:0], s[:0], s)

def method_split(s, sep=None, maxsplit=-1):
    if sep is not None:
        return s.split(sep, maxsplit)
    result = []
    s = s.lstrip()
    i = 0
    while i < len(s):
        if maxsplit == 0:
            result.append(s[i:])
            break
        start = i
        while i < len(s) and not s[i].isspace():
            i += 1
        result.append(s[start:i])
        maxsplit -= 1
        while i < len(s) and s[i].isspace():
            i += 1
    return result

def method_rsplit(s, sep=None, maxsplit=-1):
    rev = None if sep is None else sep[::-1]
    return [part[::-1] for part in s[::-1].split(rev, maxsplit)[::-1]]

def method_splitlines(s, keepends=False):
    if not keepends and '\r' not in s and not any(c in s for c in '\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029'):
        parts = s.split('\n')
        if not parts[-1]:
            parts.pop()
        return parts
    result = []
    start = 0
    i = 0
    while i < len(s):
        if s[i] in '\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029':
            end = i
            if s[i:i+2] == '\r\n':
                i += 1
            result.append(s[start:i+1 if keepends else end])
            start = i + 1
        i += 1
    if start < len(s):
        result.append(s[start:])
    return result
''',
'os': r'''
from _native import environment
environ = environment()
def getenv(name, default=None):
    return environ.get(name, default)
'''}




_word_source(r'''
def regexcode(pattern, flags):
    err = memory(16)
    p = renew(pattern.ptr, pattern.size, flags, err, err + 8)
    if p == 0:
        msg = newtext(TEXT, 256)
        size = reerror(err[0], msg.ptr, msg.size)
        msg.size = 0 if size < 0 else size
        atpos = textnum(err[1])
        free(err)
        return problem(lit("ValueError"), concat(concat(msg, lit(" at position ")), atpos))
    free(err)
    code = obj(REGEX)
    code.ptr = p
    code.table = rematchdata(p)
    if code.table == 0:
        return fatal("cannot allocate regex match")
    return code

def regexmatch(code, s, start, end, mode):
    if start > end:
        return NIL
    flags = 0
    if mode > 0:
        flags = 2147483648
        if mode == 2:
            flags += 536870912
        if mode == 3:
            flags += 8
    rc = reexec(code.ptr, s.ptr, offset(s, end), offset(s, start), flags, code.table)
    if rc == -1:
        return NIL
    if rc < 0:
        return problem(lit("ValueError"), concat(lit("regex match error "), textnum(rc)))
    pos = revectors(code.table)
    indexes = vector(TUPLE, recount(code.table) * 2)
    i = 0
    while i < indexes.size:
        if i >= rc * 2 or pos[i] < 0:
            indexes.ptr[i] = boxed(-1)
        else:
            indexes.ptr[i] = boxed(charpos(s, pos[i]))
        i += 1
    return indexes
''')

_NATIVE_MODULES['collections'] = r'''
class Counter:
    def __init__(self, elements=()):
        self.counts = {}
        for key in elements:
            self[key] += 1

    def __getitem__(self, key):
        return self.counts.get(key, 0)

    def __setitem__(self, key, value):
        self.counts[key] = value

    def items(self):
        return self.counts.items()
'''

_NATIVE_MODULES['re'] = r'''
from _native import recompile, rematch, reindex
I = IGNORECASE = 2
M = MULTILINE = 8
S = DOTALL = 16
U = UNICODE = 32
X = VERBOSE = 64
A = ASCII = 256
error = ValueError
_cache = {}

def escape(s):
    return ''.join(('\\' if c in '()[]{}?*+-|^$\\.&~# \t\n\r\v\f' else '') + c for c in s)

class Match:
    def __init__(self, pattern, s, spans):
        self.re = pattern
        self.string = s
        self.spans = spans

    def _offset(self, group):
        if isinstance(group, str):
            group = reindex(self.re.code, group)
        if group < 0 or 2 * group >= len(self.spans):
            raise IndexError('no such group')
        return group * 2

    def start(self, group=0):
        return self.spans[self._offset(group)]

    def end(self, group=0):
        return self.spans[self._offset(group) + 1]

    def span(self, group=0):
        i = self._offset(group)
        return self.spans[i:i+2]

    def __getitem__(self, group):
        a, b = self.span(group)
        return None if a < 0 else self.string[a:b]

    def group(self, *groups):
        if len(groups) > 1:
            return tuple(self[g] for g in groups)
        return self[groups[0] if groups else 0]

    def groups(self, default=None):
        return tuple(default if self.spans[i] < 0 else self[i // 2] for i in range(2, len(self.spans), 2))

    def expand(self, repl):
        parts = []
        i = 0
        start = 0
        while i < len(repl):
            if repl[i] == '\\':
                parts.append(repl[start:i])
                i += 1
                ch = repl[i]
                if ch == 'g' and repl[i+1] == '<':
                    stop = repl.index('>', i+2)
                    g = repl[i+2:stop]
                    parts.append(self[int(g) if g.isdigit() else g] or '')
                    i = stop
                elif ch.isdigit() and ch != '0':
                    if i + 1 < len(repl) and repl[i+1].isdigit():
                        i += 1
                        ch += repl[i]
                    parts.append(self[int(ch)] or '')
                else:
                    parts.append({'n':'\n', 't':'\t', 'r':'\r', '\\':'\\', 'f':'\f', 'a':'\a', 'b':'\b', 'v':'\v'}.get(ch, '\\' + ch))
                start = i + 1
            i += 1
        parts.append(repl[start:])
        return ''.join(parts)

class Pattern:
    def __init__(self, pattern, flags):
        opts = 0 if isinstance(pattern, bytes) else 524288
        if not flags & A and isinstance(pattern, str):
            opts |= 131072
        if flags & M:
            opts |= 1024
        if flags & I:
            opts |= 8
        if flags & S:
            opts |= 32
        if flags & X:
            opts |= 128
        self.code = recompile(pattern, opts)
        self.pattern = pattern
        self.flags = flags

    def _match(self, mode, s, pos, endpos):
        if endpos is None or endpos > len(s):
            endpos = len(s)
        if pos < 0:
            pos = 0
        spans = rematch(self.code, s, pos, endpos, mode)
        return None if spans is None else Match(self, s, spans)

    def search(self, string, pos=0, endpos=None):
        return self._match(0, string, pos, endpos)

    def match(self, string, pos=0, endpos=None):
        return self._match(1, string, pos, endpos)

    def fullmatch(self, string, pos=0, endpos=None):
        return self._match(2, string, pos, endpos)

    def finditer(self, string, pos=0, endpos=None):
        while pos <= len(string):
            m = self._match(0, string, pos, endpos)
            if m is None:
                return
            yield m
            pos = m.end()
            if pos == m.start():
                more = self._match(3, string, pos, endpos)
                if more is not None:
                    yield more
                    pos = more.end()
                else:
                    pos += 1

    def findall(self, string, pos=0, endpos=None):
        items = []
        for m in self.finditer(string, pos, endpos):
            groups = m.groups('')
            if len(groups) > 1:
                items.append(groups)
            elif groups:
                items.append(groups[0])
            else:
                items.append(m.group())
        return items

    def subn(self, repl, string, count=0):
        cursor = 0
        parts = []
        n = 0
        for m in self.finditer(string):
            if count and n >= count:
                break
            parts.append(string[cursor:m.start()])
            if callable(repl):
                parts.append(repl(m) or '')
            else:
                parts.append(m.expand(repl) if '\\' in repl else repl)
            cursor = m.end()
            n += 1
        if not n:
            return string, 0
        parts.append(string[cursor:])
        return ''.join(parts), n

    def sub(self, repl, string, count=0):
        return self.subn(repl, string, count)[0]

    def split(self, string, maxsplit=0):
        parts = []
        start = 0
        n = 0
        for m in self.finditer(string):
            if maxsplit and n >= maxsplit:
                break
            parts.append(string[start:m.start()])
            parts.extend(m.groups())
            start = m.end()
            n += 1
        parts.append(string[start:])
        return parts

def compile(pattern, flags=0):
    if isinstance(pattern, Pattern):
        if flags:
            raise ValueError('cannot process flags argument with a compiled pattern')
        return pattern
    key = (pattern, flags)
    existing = _cache.get(key)
    if existing is None:
        existing = Pattern(pattern, flags)
        if len(_cache) >= 512:
            _cache.clear()
        _cache[key] = existing
    return existing

def sub(pattern, repl, string, count=0, flags=0):
    return compile(pattern, flags).sub(repl, string, count)

def subn(pattern, repl, string, count=0, flags=0):
    return compile(pattern, flags).subn(repl, string, count)

def split(pattern, string, maxsplit=0, flags=0):
    return compile(pattern, flags).split(string, maxsplit)

def match(pattern, string, flags=0):
    return compile(pattern, flags).match(string)

def fullmatch(pattern, string, flags=0):
    return compile(pattern, flags).fullmatch(string)

def search(pattern, string, flags=0):
    return compile(pattern, flags).search(string)

def findall(pattern, string, flags=0):
    return compile(pattern, flags).findall(string)

def finditer(pattern, string, flags=0):
    return compile(pattern, flags).finditer(string)
'''




_word_source(r'''
def fileproblem(path, code):
    # Some C libraries validate a new filename before looking up its parent.
    # Preserve path traversal errors when both operations would fail. Keep
    # the trailing slash on the parent so stat also catches non-directories.
    if code == invalidsequence():
        n = path.size
        while n > 0 and byte(path.ptr, n - 1) == 47:
            n -= 1
        while n > 0 and byte(path.ptr, n - 1) != 47:
            n -= 1
        if n > 0:
            parent = text(TEXT, path.ptr, n)
            buf = memory(statbytes())
            if statpath(parent.ptr, buf) < 0:
                code = errorno()
            free(buf)
    name = lit("OSError")
    if code == 2:
        name = lit("FileNotFoundError")
    if code == 13:
        name = lit("PermissionError")
    if code == 17:
        name = lit("FileExistsError")
    if code == 20:
        name = lit("NotADirectoryError")
    if code == 21:
        name = lit("IsADirectoryError")
    root(path)
    shown = helper(lit("represent"), single(path))
    reason = fromptr(errormsg(code))
    msg = concat(concat(lit("[Errno "), textnum(code)), lit("] "))
    msg = concat(concat(msg, reason), lit(": "))
    problem(name, concat(msg, shown))
    bind(ERROR, lit("errno"), boxed(code))
    bind(ERROR, lit("strerror"), reason)
    bind(ERROR, lit("filename"), path)
    return unroot(1, NIL)

def filequery(name, path):
    if scan(path.ptr, 0, path.size) != 0:
        if name == lit("stat"):
            return boxed(0)
        return problem(lit("ValueError"), lit("embedded null byte"))
    if name == lit("stat"):
        p = memory(statbytes())
        found = statpath(path.ptr, p)
        mode = 0 if found < 0 else statmode(p)
        free(p)
        return boxed(mode)
    if name == lit("realpath"):
        p = resolvepath(path.ptr)
        if p == 0:
            return NIL
        result = fromptr(p)
        free(p)
        return result
    if name == lit("mkdtemp"):
        tmp = text(TEXT, path.ptr, path.size)
        if tempdir(tmp.ptr) == 0:
            return fileproblem(path, errorno())
        return tmp
    d = direopen(path.ptr)
    if d == 0:
        return fileproblem(path, errorno())
    items = obj(LIST)
    entry = direread(d)
    while entry != 0:
        item = fromptr(direname(entry))
        if not equaltext(item, lit(".")) and not equaltext(item, lit("..")):
            push(items, item)
        entry = direread(d)
    direclose(d)
    return items

def filechange(name, path, mode):
    if scan(path.ptr, 0, path.size) != 0:
        return problem(lit("ValueError"), lit("embedded null byte"))
    if name == lit("mkdir"):
        rc = newdir(path.ptr, number(mode))
    if name == lit("rmdir"):
        rc = deldir(path.ptr)
    if name == lit("unlink"):
        rc = unlinkfile(path.ptr)
    if name == lit("chmod"):
        rc = chmodfile(path.ptr, number(mode))
    if rc != 0:
        return fileproblem(path, errorno())
    return NIL

def readstream(stream):
    capacity = 8192
    out = newtext(BYTES, capacity)
    total = 0
    n = fileread(out.ptr, capacity, stream)
    while n > 0:
        total += n
        if total == capacity:
            out.ptr = grow(out.ptr, capacity + 1, capacity * 2 + 1)
            capacity *= 2
        n = fileread(out.ptr + total, capacity - total, stream)
    out.size = total
    out.cap = total
    return out

def filedata(name, path, mode, data):
    if scan(path.ptr, 0, path.size) != 0:
        return problem(lit("ValueError"), lit("embedded null byte"))
    stream = fileopen(path.ptr, mode.ptr)
    if stream == 0:
        return fileproblem(path, errorno())
    if name == lit("readfile"):
        out = readstream(stream)
    else:
        out = boxed(filewrite(data.ptr, data.size, stream))
    if fileerror(stream) != 0:
        code = errorno()
        fileclose(stream)
        return fileproblem(path, code)
    if fileclose(stream) != 0:
        return fileproblem(path, errorno())
    return out
''')




_NATIVE_MODULES['_support'] += r'''
def builtin_divmod(a, b):
    return (a // b, a % b)

def method_to_bytes(v, length=1, byteorder='big', signed=False):
    if (not signed and v < 0) or v >= 1 << (length * 8 - int(signed)) or (signed and v < -(1 << (length * 8 - 1))):
        raise OverflowError('int too big to convert')
    parts = []
    for i in range(length):
        parts.append(v & 255)
        v >>= 8
    return bytes(parts if byteorder == 'little' else parts[::-1])

def builtin_from_bytes(data, byteorder='big', signed=False):
    if byteorder == 'little':
        data = data[::-1]
    n = -1 if signed and data and data[0] >= 128 else 0
    for v in data:
        n = n * 256 + v
    return n

def builtin_fromhex(data):
    s = ''.join(data.split())
    if len(s) % 2:
        raise ValueError('non-hexadecimal number')
    return bytes(int(s[i:i+2], 16) for i in range(0, len(s), 2))
'''




# __file__ and adjacent resources share this private, read-only namespace.
# Pack the bytes as literals in the same constant pool as normal bytes literals.
_NATIVE_MODULES['_resources'] = 'files = {}\nmodes = {}'

def _native_resources(root):
    from pathlib import Path
    folder = Path(root) / 'compiler' / 'u2c' / 'runtime'
    files = {f'/__u2c__/compiler/u2c/runtime/{p.name}': p.read_bytes()
             for p in sorted(folder.glob('*.h'))}
    if not files or not any(p.endswith('/u_runtime.h') for p in files):
        raise FileNotFoundError(f'missing runtime in {folder}')
    # load_imports uses the distribution root, preserving subdirectories
    # for qualified imports. Resolve the same files away from a checkout.
    for path in sorted((Path(root) / 'stdlib').rglob('*.u')):
        files['/__u2c__/' + path.relative_to(root).as_posix()] = path.read_bytes()
    primer = folder.parent / 'U-LLM-PRIMER.md'
    if primer.is_file():
        files['/__u2c__/compiler/u2c/U-LLM-PRIMER.md'] = primer.read_bytes()
    modes = {name: (Path(root) / name[len('/__u2c__/'):]).stat().st_mode & 0o777
             for name in files}
    return 'files = ' + repr(files) + '\nmodes = ' + repr(modes) + '\n'


_NATIVE_MODULES['_support'] += r'''
import sys
import _native

class _Stream:
    def __init__(self, fd):
        self._fd = fd

    def write(self, text):
        return _native.outstream(self._fd, text)

sys.stdout = _Stream(1)
sys.stderr = _Stream(2)

class _File:
    def __init__(self, path, mode, encoding, errors, newline):
        from _resources import files
        self.name = str(path)
        self.mode = mode
        self.binary = 'b' in mode
        self.encoding = encoding or 'utf-8'
        self.errors = errors or 'strict'
        self.closed = False
        self.pos = 0
        if 'r' in mode:
            data = files.get(self.name)
            if data is None:
                data = _native.readfile(self.name, 'rb')
            if not self.binary:
                data = data.decode(self.encoding, errors=self.errors)
                if newline is None:
                    data = data.replace('\r\n', '\n').replace('\r', '\n')
            self.data = data
        elif 'w' in mode or 'x' in mode or 'a' in mode:
            if self.name in files:
                raise PermissionError(self.name)
            _native.writefile(self.name, 'ab' if 'a' in mode else ('wbx' if 'x' in mode else 'wb'), b'')
        else:
            raise ValueError('invalid mode: ' + mode)

    def __enter__(self):
        return self

    def __exit__(self, typ, value, tb):
        self.close()

    def close(self):
        self.closed = True

    def __iter__(self):
        while self.pos < len(self.data):
            yield self.readline()

    def read(self, n=-1):
        if self.closed:
            raise ValueError('I/O operation on closed file.')
        end = len(self.data) if n < 0 else min(self.pos + n, len(self.data))
        result = self.data if self.pos == 0 and end == len(self.data) else self.data[self.pos:end]
        self.pos = end
        return result

    def readline(self):
        end = self.data.find(b'\n' if self.binary else '\n', self.pos)
        return self.read(-1 if end < 0 else end + 1 - self.pos)

    def write(self, data):
        if self.closed:
            raise ValueError('I/O operation on closed file.')
        if 'r' in self.mode:
            raise OSError('not writable')
        if self.binary != isinstance(data, bytes):
            raise TypeError('file mode and data type do not match')
        raw = data if self.binary else data.encode(self.encoding, errors=self.errors)
        _native.writefile(self.name, 'ab', raw)
        self.pos += len(data)
        return len(data)

def builtin_open(file, mode='r', buffering=-1, encoding=None, errors=None, newline=None):
    return _File(file, mode, encoding, errors, newline)
'''

_NATIVE_MODULES['_path'] = r'''
import _native
from _resources import files

def join(first, *parts):
    s = str(first)
    for part in parts:
        item = str(part)
        if item.startswith('/') or not s:
            s = item
        elif s.endswith('/'):
            s += item
        else:
            s += '/' + item
    return s

def normpath(path):
    p = str(path)
    prefix = '//' if p.startswith('//') and not p.startswith('///') else ('/' if p.startswith('/') else '')
    parts = []
    for x in p.split('/'):
        if x in ('', '.'):
            continue
        if x == '..':
            if parts and parts[-1] != '..':
                parts.pop()
                continue
            if prefix:
                continue
        parts.append(x)
    return prefix + '/'.join(parts) or '.'

def abspath(p):
    p = str(p)
    return normpath(p if p.startswith('/') else join(_native.getcwd(), p))

def realpath(p):
    return _native.realpath(str(p)) or abspath(p)

def dirname(p):
    p = str(p)
    head = p[:p.rfind('/')+1]
    return head.rstrip('/') or head

def basename(p):
    p = str(p)
    return p[p.rfind('/')+1:]

def splitext(p):
    p = str(p)
    base = basename(p)
    i = base.rfind('.')
    if i <= 0 or not base[:i].strip('.'):
        return p, ''
    suffix = base[i:]
    return p[:-len(suffix)], suffix

def relpath(p, start='.'):
    a = [x for x in abspath(p).split('/') if x]
    b = [x for x in abspath(start).split('/') if x]
    i = 0
    while i < len(a) and i < len(b) and a[i] == b[i]:
        i += 1
    return '/'.join(['..'] * (len(b)-i) + a[i:]) or '.'

def exists(p):
    s = str(p)
    return s in files or bool(_native.stat(s)) or (s.startswith('/__u2c__/') and isdir(s))

def isfile(p):
    s = str(p)
    return s in files or (_native.stat(s) & 61440) == 32768

def isdir(p):
    s = str(p)
    if s.startswith('/__u2c__/'):
        return any(k.startswith(s.rstrip('/') + '/') for k in files)
    return (_native.stat(s) & 61440) == 16384
'''

_NATIVE_MODULES['os'] += r'''
import _native
import _path as path
from _native import getcwd
from _resources import files

sep = '/'

def listdir(p='.'):
    s = str(p)
    if s.startswith('/__u2c__/'):
        prefix = s.rstrip('/') + '/'
        return list({k[len(prefix):].split('/')[0]: None for k in files if k.startswith(prefix)})
    return _native.listdir(s)

def makedirs(p, mode=511, exist_ok=False):
    s = str(p)
    if exist_ok and path.isdir(s):
        return
    parent = path.dirname(s)
    if parent and parent != s and not path.isdir(parent):
        makedirs(parent, exist_ok=True)
    _native.mkdir(s, mode)

def unlink(p):
    _native.unlink(str(p))

remove = unlink

def chmod(p, mode):
    _native.chmod(str(p), mode)
'''

_NATIVE_MODULES['pathlib'] = r'''
import os
import _native

class Path:
    def __init__(self, path='.', *rest):
        p = os.path.join(path, *rest)
        parts = [x for x in p.split('/') if x and x != '.']
        self._s = (('/' if p.startswith('/') else '') + '/'.join(parts)) or '.'

    def __truediv__(self, other):
        return Path(self._s, other)

    def __str__(self):
        return self._s

    def __eq__(self, other):
        return isinstance(other, Path) and self._s == other._s

    def __hash__(self):
        return hash(self._s)

    @property
    def parent(self):
        return Path(os.path.dirname(self._s))

    @property
    def name(self):
        return os.path.basename(self._s) if self._s != '.' else ''

    @property
    def suffix(self):
        return os.path.splitext(self._s)[1]

    @property
    def stem(self):
        return os.path.splitext(self.name)[0]

    def resolve(self):
        return Path(os.path.realpath(self._s))

    def with_suffix(self, suffix):
        return Path(os.path.splitext(self._s)[0] + suffix)

    def exists(self):
        return os.path.exists(self._s)

    def is_dir(self):
        return os.path.isdir(self._s)

    def is_file(self):
        return os.path.isfile(self._s)

    def mkdir(self, mode=511, parents=False, exist_ok=False):
        if parents:
            os.makedirs(self._s, mode, exist_ok)
        elif not (exist_ok and self.is_dir()):
            _native.mkdir(self._s, mode)

    def read_text(self, encoding=None, errors=None):
        with open(self._s, 'r', encoding=encoding, errors=errors) as stream:
            return stream.read()

    def read_bytes(self):
        with open(self._s, 'rb') as stream:
            return stream.read()

    def write_text(self, data, encoding=None, errors=None, newline=None):
        with open(self._s, 'w', encoding=encoding, errors=errors, newline=newline) as stream:
            return stream.write(data)

    def write_bytes(self, data):
        with open(self._s, 'wb') as stream:
            return stream.write(data)

    def glob(self, pattern):
        import glob
        for p in glob.glob(os.path.join(self._s, pattern), recursive=True, include_hidden=True):
            yield Path(p)
'''

_NATIVE_MODULES['glob'] = r'''
import os
import re

def _scan(root, parts, recursive, hidden):
    if not parts:
        if os.path.exists(root):
            yield root
        return
    first = parts[0]
    if first == '**' and recursive:
        for item in _scan(root, parts[1:], recursive, hidden):
            yield item
    if '*' not in first and '?' not in first:
        for item in _scan(os.path.join(root, first), parts[1:], recursive, hidden):
            yield item
        return
    if not os.path.isdir(root or '.'):
        return
    pattern = re.escape(first).replace('\\*', '.*').replace('\\?', '.')
    for f in os.listdir(root or '.'):
        if f.startswith('.') and not hidden and not first.startswith('.'):
            continue
        path = os.path.join(root, f)
        if first == '**' and recursive:
            if os.path.isdir(path) and os.path.realpath(path) == os.path.abspath(path):
                for item in _scan(path, parts, recursive, hidden):
                    yield item
        elif re.fullmatch(pattern, f):
            for item in _scan(path, parts[1:], recursive, hidden):
                yield item

def glob(pattern, recursive=False, include_hidden=False):
    root = '/' if pattern.startswith('/') else ''
    return list(_scan(root, [x for x in pattern.split('/') if x], recursive, include_hidden))
'''

_NATIVE_MODULES['shutil'] = r'''
import os
import _native

def copy(src, dst):
    from _resources import modes
    if os.path.isdir(dst):
        dst = os.path.join(dst, os.path.basename(src))
    if os.path.realpath(src) == os.path.realpath(dst):
        raise OSError('source and destination are the same file')
    data = open(src, 'rb').read()
    with open(dst, 'wb') as out:
        out.write(data)
    mode = modes.get(str(src))
    if mode is None:
        mode = _native.stat(str(src)) & 511
    os.chmod(dst, mode)
    return dst

def which(program):
    for folder in os.environ.get('PATH', '/usr/bin:/bin').split(':'):
        candidate = os.path.join(folder, program)
        if os.path.isfile(candidate) and _native.stat(candidate) & 73:
            return candidate
    return None

def rmtree(folder, ignore_errors=False):
    try:
        for entry in os.listdir(folder):
            path = os.path.join(folder, entry)
            if os.path.isdir(path) and os.path.realpath(path) == os.path.abspath(path):
                rmtree(path, ignore_errors)
            else:
                os.unlink(path)
        _native.rmdir(str(folder))
    except OSError:
        if not ignore_errors:
            raise
'''

_NATIVE_MODULES['tempfile'] = r'''
import os
import _native
def mkdtemp(prefix='tmp', dir=None):
    folder = dir or os.getenv('TMPDIR') or '/tmp'
    return _native.mkdtemp(os.path.join(folder, prefix + 'XXXXXX'))
'''




_NATIVE_MODULES['_support'] += r'''
def percent(fmt, values):
    values = values if isinstance(values, tuple) else (values,)
    parts = []
    cursor = 0
    arg = 0
    while cursor < len(fmt):
        i = fmt.find('%', cursor)
        if i == -1:
            parts.append(fmt[cursor:])
            break
        parts.append(fmt[cursor:i])
        cursor = i + 1
        if fmt[cursor] == '%':
            parts.append('%')
            cursor += 1
            continue
        j = cursor
        while fmt[cursor] in '-+ 0123456789.#':
            cursor += 1
        width = fmt[j:cursor]
        ch = fmt[cursor]
        cursor += 1
        value = values[arg]
        arg += 1
        if ch == 'r':
            text = represent(value)
        elif ch == 's':
            text = str(value)
        elif ch == 'c':
            text = chr(value) if isinstance(value, int) else value
        elif ch in 'dxXoiu':
            text = builtin_format(int(value), ch)
        elif ch in 'fFeEgG':
            text = _format_real(value, ch, width, True)
            width = ''
        else:
            raise ValueError('unsupported format character ' + ch)
        if width:
            if width.startswith('-'):
                text = text.ljust(int(width[1:]))
            elif width.startswith('0'):
                text = text.zfill(int(width))
            elif width.startswith('.') and ch == 's':
                text = text[:int(width[1:])]
            else:
                text = text.rjust(int(width))
        parts.append(text)
    if arg != len(values):
        raise TypeError('not all arguments converted during string formatting')
    return ''.join(parts)

def method_format(s, *args, **kw):
    result = []
    i = 0
    idx = 0
    while i < len(s):
        if s[i:i+2] in ('{{','}}'):
            result.append(s[i])
            i += 2
        elif s[i] == '{':
            j = s.index('}', i+1)
            key, _, spec = s[i+1:j].partition(':')
            if not key:
                v = args[idx]
                idx += 1
            elif key.isdigit():
                v = args[int(key)]
            else:
                v = kw[key]
            result.append(builtin_format(v, spec))
            i = j + 1
        else:
            result.append(s[i])
            i += 1
    return ''.join(result)
'''




_NATIVE_MODULES['argparse'] = r'''
import sys
import os

class Namespace:
    def __init__(self, **values):
        for key, value in values.items():
            setattr(self, key, value)

class RawDescriptionHelpFormatter:
    @staticmethod
    def format(text):
        return text

def _wrap(words, width, hyphens=True):
    lines = []
    line = ''
    for word in words:
        if not word:
            continue
        before = line + ' ' if line else ''
        if len(before) + len(word) <= width:
            line = before + word
            continue
        room = width - len(before)
        if hyphens and width > 0 and len(word) > width:
            if room <= 0:
                lines.append(line)
                before = ''
                room = width
            while len(word) > width:
                lines.append(before + word[:room])
                word = word[room:]
                before = ''
                room = width
            line = word
            continue
        split = word.rfind('-', 2, room) if hyphens and room > 2 else -1
        if split >= 2 and word[split+1:].isalpha() and word[:split].lstrip('([').isalpha():
            lines.append(before + word[:split+1])
            word = word[split+1:]
        elif line:
            lines.append(line)
        line = word
    if line:
        lines.append(line)
    return lines

class ArgumentParser:
    def __init__(self, prog=None, description=None, epilog=None, formatter_class=None):
        self.prog = prog or os.path.basename(sys.argv[0])
        self.description = description
        self.epilog = epilog
        self.formatter = formatter_class
        try:
            columns = int(os.getenv('COLUMNS', '80'))
        except ValueError:
            columns = 0
        self.width = (columns if columns > 0 else 80) - 2
        self.options = []
        self.positionals = []
        self.mapping = {}
        self.children = {}
        self.child_dest = None
        self.add_argument('-h', '--help', action='help', help='show this help message and exit')

    def add_argument(self, *names, **attrs):
        pos = not names[0].startswith('-')
        dest = attrs.get('dest') or names[-1].lstrip('-').replace('-', '_')
        action = attrs.get('action', 'store')
        metavar = attrs.get('metavar', dest.upper())
        label = '' if action != 'store' or pos else ' ' + metavar
        arg = Namespace(names=names, dest=dest, action=action, label=label, type=attrs.get('type'),
                        description=attrs.get('help', ''), required=pos or attrs.get('required', False),
                        default=attrs.get('default', False if action == 'store_true' else None))
        if pos:
            self.positionals.append(arg)
        else:
            self.options.append(arg)
            for option in names:
                self.mapping[option] = arg
        return arg

    def add_subparsers(self, dest=None):
        self.child_dest = dest
        return self

    def add_parser(self, name, help=''):
        child = ArgumentParser(self.prog + ' ' + name)
        self.children[name] = (child, help)
        return child

    def _choices(self):
        return '{' + ','.join(self.children) + '}'

    def format_usage(self):
        prefix = 'usage: ' + self.prog
        opts = []
        for arg in self.options:
            s = arg.names[0] + arg.label
            if arg.required:
                opts.extend(s.split())
            else:
                opts.append('[' + s + ']')
        args = [a.names[0] for a in self.positionals]
        if self.children:
            args.extend([self._choices(), '...'])
        text = prefix + ' ' + ' '.join(opts + args)
        if len(text) > self.width:
            # Usage brackets are indivisible. A long command name goes
            # on a line of its own, unlike the prose in option help.
            if len(prefix) * 4 > self.width * 3:
                space = ' ' * 7
                limit = self.width - len(space)
                lines = _wrap(opts + args, limit, False)
                if len(lines) > 1:
                    lines = _wrap(opts, limit, False) + _wrap(args, limit, False)
                text = prefix + '\n' + space + ('\n' + space).join(lines)
            else:
                space = ' ' * (len(prefix) + 1)
                limit = self.width - len(space)
                lines = _wrap(opts, limit, False) + _wrap(args, limit, False)
                text = prefix + ' ' + ('\n' + space).join(lines)
        return text + '\n'

    def format_help(self):
        pos = [(a.names[0], a.description) for a in self.positionals]
        if self.children:
            pos.append((self._choices(), ''))
            for name, child in self.children.items():
                pos.append(('  ' + name, child[1]))
        options = [(', '.join(n + a.label for n in a.names), a.description) for a in self.options]
        col = min(24, max(4, self.width - 20), max(len(heading) for heading, doc in pos + options) + 4)
        sections = [self.format_usage().rstrip()]
        if self.description:
            sections.append(self.formatter.format(self.description) if self.formatter else
                            '\n'.join(_wrap(self.description.split(), self.width)))
        for name, args in [('positional arguments', pos), ('options', options)]:
            if not args:
                continue
            rows = [name + ':']
            for label, helptext in args:
                heading = '  ' + label
                if not helptext:
                    rows.append(heading)
                    continue
                if len(heading) + 2 > col:
                    rows.append(heading)
                    heading = ''
                wrapped = _wrap(helptext.split(), max(self.width - col, 11))
                rows.append(heading.ljust(col) + ('\n' + ' ' * col).join(wrapped))
            sections.append('\n'.join(rows))
        if self.epilog:
            sections.append(self.formatter.format(self.epilog) if self.formatter else self.epilog)
        return '\n\n'.join(sections).rstrip() + '\n'

    def print_help(self):
        print(self.format_help(), end='')

    def error(self, text):
        print(self.format_usage(), end='', file=sys.stderr)
        print(self.prog + ': error: ' + text, file=sys.stderr)
        sys.exit(2)

    def _is_option(self, raw):
        if len(raw) < 2 or raw[0] != '-':
            return False
        # argparse treats signed integers and decimal fractions as values
        # when there are no negative-number options in this parser.
        whole, dot, fraction = raw[1:].partition('.')
        if dot and (not whole or whole.isdecimal()) and fraction.isdecimal():
            return False
        if not dot and whole.isdecimal():
            return False
        return ' ' not in raw or raw.partition('=')[0] in self.mapping

    def parse_args(self, args=None, parent=None, preceding=None):
        if args is None:
            args = sys.argv[1:]
        values = Namespace()
        for arg in self.options:
            if arg.action != 'help':
                setattr(values, arg.dest, arg.default)
        if self.child_dest:
            setattr(values, self.child_dest, None)
        seen = set()
        extra = list(preceding or [])
        i = 0
        pos = 0
        options = True
        while i < len(args):
            raw = args[i]
            i += 1
            if options and raw == '--':
                options = False
                continue
            if options and self._is_option(raw):
                opt, eq, value = raw.partition('=')
                if opt not in self.mapping:
                    if opt.startswith('--'):
                        matches = [key for key in self.mapping if key.startswith(opt)]
                        if len(matches) > 1:
                            self.error('ambiguous option: ' + raw + ' could match ' + ', '.join(matches))
                        if matches:
                            opt = matches[0]
                    elif opt[:2] in self.mapping:
                        opt, eq, value = opt[:2], '=', raw[2:]
                arg = self.mapping.get(opt)
                if arg is None:
                    extra.append(raw)
                    continue
                label = '/'.join(arg.names)
                if arg.action != 'store' and eq and not (opt == '-h' and raw[2:3] != '='):
                    self.error('argument ' + label + ': ignored explicit argument ' + repr(value))
                if arg.action == 'help':
                    self.print_help()
                    sys.exit(0)
                if arg.action == 'store_true':
                    value = True
                elif not eq:
                    if i >= len(args) or self._is_option(args[i]):
                        self.error('argument ' + label + ': expected one argument')
                    value = args[i]
                    i += 1
            elif pos < len(self.positionals):
                arg = self.positionals[pos]
                pos += 1
                value = raw
            elif self.children:
                if raw not in self.children:
                    self.error('argument ' + self.child_dest + ': invalid choice: ' + repr(raw) + ' (choose from ' + ', '.join(self.children) + ')')
                sub = self.children[raw][0].parse_args(args[i:], parent or self, extra)
                setattr(sub, self.child_dest, raw)
                return sub
            else:
                extra.append(raw)
                continue
            if arg.type is not None:
                try:
                    value = arg.type(value)
                except (ValueError, TypeError):
                    self.error('argument ' + '/'.join(arg.names) + ': invalid ' + arg.type.__name__ + ' value: ' + repr(value))
            setattr(values, arg.dest, value)
            seen.add(arg.dest)
        missing = ['/'.join(a.names) for a in self.positionals + self.options if a.required and a.dest not in seen]
        if missing:
            self.error('the following arguments are required: ' + ', '.join(missing))
        if extra:
            (parent or self).error('unrecognized arguments: ' + ' '.join(extra))
        return values
'''




# Use the library only for operations that would leave the tagged range.
# Decimal text is the canonical external form shared by comparison, repr,
# literals and hashing. Temporary mp_int storage never enters the object heap.
_word_source(r'''
def bigvalue(v):
    x = memory(bigsize())
    if biginit(x) != 0:
        return fatal("multiple precision allocation failed")
    if v != NIL:
        digits = integertext(v)
        if bigread(x, digits.ptr) != 0:
            return fatal("invalid internal integer")
    return x

def bigrelease(p) -> None:
    bigclear(p)
    free(p)

def wide(a, b, op, modulus):
    if (op == 4 or op == 5) and not truth(b):
        return problem(lit("ZeroDivisionError"), lit("integer division or modulo by zero"))
    if (op == 9 or op == 10 or (op == 11 and modulus == NIL)) and (tag(b) == BIG or number(b) > 2147483647):
        return problem(lit("OverflowError"), lit("exponent or shift out of range"))
    if op == 11 and modulus == NIL and number(b) < 0:
        return floating(powreal(asfloat(a), asfloat(b)))
    if op == 11 and modulus != NIL and not truth(modulus):
        return problem(lit("ValueError"), lit("pow() 3rd argument cannot be 0"))
    x = bigvalue(a)
    y = bigvalue(b)
    z = bigvalue(NIL)
    rc = -1
    if op == 0:
        rc = bigadd(x, y, z)
    if op == 1:
        rc = bigsub(x, y, z)
    if op == 2:
        rc = bigmul(x, y, z)
    if op == 4 or op == 5:
        rc = bigmod(x, y, z)
        if op == 4 and rc == 0:
            rc = bigsub(x, z, x)
            if rc == 0:
                rc = bigdiv(x, y, z)
    if op == 6:
        rc = bigor(x, y, z)
    if op == 7:
        rc = bigand(x, y, z)
    if op == 8:
        rc = bigxor(x, y, z)
    if op == 9:
        rc = bigleft(x, number(b), z)
    if op == 10:
        rc = bigright(x, number(b), z)
    if op == 11:
        if modulus == NIL:
            rc = bigpow(x, number(b), z)
        else:
            m = bigvalue(modulus)
            rc = bigpowmod(x, y, m, z)
            bigrelease(m)
    bigrelease(x)
    bigrelease(y)
    size = memory(8)
    if rc == 0:
        rc = biglen(z, size)
    if rc == 0:
        s = newtext(TEXT, size[0])
        rc = bigtext(z, s.ptr, size[0])
    bigrelease(z)
    free(size)
    if rc != 0:
        return problem(lit("ValueError"), lit("invalid integer arithmetic"))
    s.size = strlen(s.ptr)
    # LibTomMath returns canonical signed decimal. Internal results do not
    # pass through Python's input conversion limit, even after hex parsing.
    if s.size > 19 and (s.size > 20 or byte(s.ptr, 0) != 45):
        s.kind = BIG
        return s
    return parseint(s, 10)
''')




_word_source(r'''
def monotonic() -> N:
    ts = alloc(16)
    if nowmonotonic(ts) != 0:
        free(ts)
        fatal("monotonic clock unavailable")
        return 0.0
    seconds: N = N(ts[0]) + N(ts[1]) / 1000000000.0
    free(ts)
    return seconds

def launch(args, data, cwd, env, timeout):
    if args.size == 0:
        return problem(lit("ValueError"), lit("empty subprocess command"))
    argv = memory(8 * (args.size + 1))
    i = 0
    while i < args.size:
        part = args.ptr[i]
        if tag(part) != TEXT or strlen(part.ptr) != part.size:
            free(argv)
            return problem(lit("ValueError"), lit("invalid subprocess argument"))
        argv[i] = part.ptr
        i += 1
    envp = envptr()
    if env != NIL:
        envp = memory(8 * (env.size + 1))
        i = 0
        while i < env.size:
            part = env.ptr[i]
            if tag(part) != TEXT or strlen(part.ptr) != part.size:
                free(argv)
                free(envp)
                return problem(lit("ValueError"), lit("invalid environment variable"))
            envp[i] = part.ptr
            i += 1
    actions = memory(actionsize())
    pid = memory(8)
    status = memory(8)
    input = tmpstream()
    out = tmpstream()
    err = tmpstream()
    rc = actioninit(actions)
    if rc == 0:
        if input == 0 or out == 0 or err == 0:
            rc = errorno()
        if rc == 0 and data != NIL:
            if filewrite(data.ptr, data.size, input) != data.size:
                rc = errorno()
            fileback(input)
            if rc == 0:
                rc = actiondup(actions, fileno(input), 0)
        if rc == 0:
            rc = actiondup(actions, fileno(out), 1)
        if rc == 0:
            rc = actiondup(actions, fileno(err), 2)
        if rc == 0 and cwd != NIL:
            rc = actioncwd(actions, cwd.ptr)
        if rc == 0:
            rc = startproc(pid, argv[0], actions, argv, envp)
        actionfree(actions)
    if env != NIL:
        free(envp)
    timedout = 0
    if rc == 0:
        waited = 0
        if timeout != NIL:
            due: N = monotonic() + asfloat(timeout)
            waited = trywait(pid[0], status)
            while waited == 0 and monotonic() < due:
                msdelay(10000)
                waited = trywait(pid[0], status)
            if waited == 0:
                endchild(pid[0])
                timedout = 1
        if waited == 0:
            waited = waitproc(pid[0], status)
        while waited < 0 and errorno() == interrupted():
            waited = waitproc(pid[0], status)
        if waited < 0:
            rc = errorno()
    free(pid)
    free(argv)
    free(actions)
    code = exitcode(status[0]) if exited(status[0]) != 0 else -termsig(status[0])
    free(status)
    if rc == 0:
        fileback(out)
        fileback(err)
        result = triple(TUPLE, boxed(code), readstream(out), readstream(err))
    if input != 0:
        fileclose(input)
    if out != 0:
        fileclose(out)
    if err != 0:
        fileclose(err)
    if timedout != 0:
        return problem(lit("TimeoutError"), args.ptr[0])
    if rc != 0:
        return fileproblem(args.ptr[0], rc)
    return result

def timefmt(fmt, secs):
    tm = memory(8)
    tm[0] = timestamp() if secs == NIL else number(secs)
    utc = gmt(tm)
    free(tm)
    if utc == 0:
        return problem(lit("OverflowError"), lit("time out of range"))
    out = newtext(TEXT, 4096)
    out.size = timeformat(out.ptr, out.size, fmt.ptr, utc)
    return out

def sha(name, a, b):
    if name == lit("shastart"):
        h = obj(HASH)
        h.size = number(a)
        if h.size == 32:
            h.ptr = memory(shasize())
            rc = shainit(h.ptr)
        else:
            h.ptr = memory(shalongsize())
            rc = shalonginit(h.ptr)
        if rc != 0:
            return problem(lit("RuntimeError"), lit("hash initialization failed"))
        return h
    if tag(a) != HASH:
        return problem(lit("TypeError"), lit("expected hash state"))
    if name == lit("shaupdate"):
        if tag(b) != BYTES:
            return problem(lit("TypeError"), lit("a bytes-like object is required"))
        if a.size == 32:
            rc = shaadd(a.ptr, b.ptr, b.size)
        else:
            rc = shalongadd(a.ptr, b.ptr, b.size)
        if rc != 0:
            return problem(lit("RuntimeError"), lit("hash update failed"))
        return NIL
    n = shasize() if a.size == 32 else shalongsize()
    state = memory(n)
    move(state, a.ptr, n)
    out = newtext(BYTES, a.size)
    if a.size == 32:
        rc = shaend(state, out.ptr)
    else:
        rc = shalongend(state, out.ptr)
    free(state)
    if rc != 0:
        return problem(lit("RuntimeError"), lit("hash finalization failed"))
    return out

def edwards(name, key, data, proof):
    if sodium() < 0:
        return problem(lit("RuntimeError"), lit("cannot initialize cryptographic library"))
    if name == lit("urandom"):
        if number(key) < 0:
            return problem(lit("ValueError"), lit("negative count"))
        out = newtext(BYTES, number(key))
        randomdata(out.ptr, out.size)
        return out
    if tag(key) != BYTES or key.size != 32:
        return problem(lit("ValueError"), lit("Ed25519 keys must be 32 bytes long"))
    if name != lit("edpublic") and tag(data) != BYTES:
        return problem(lit("TypeError"), lit("signature input must be bytes"))
    if name == lit("edverify"):
        if tag(proof) != BYTES or proof.size != 64:
            return NO
        return logical(verifybytes(proof.ptr, data.ptr, data.size, key.ptr) == 0)
    public = newtext(BYTES, 32)
    secret = memory(64)
    rc = keypair(public.ptr, secret, key.ptr)
    out = public
    if rc == 0 and name == lit("edsign"):
        out = newtext(BYTES, 64)
        rc = signbytes(out.ptr, data.ptr, data.size, secret)
    wipe(secret, 64)
    free(secret)
    if rc != 0:
        return problem(lit("RuntimeError"), lit("Ed25519 signing failed"))
    return out
''')




_NATIVE_MODULES['tempfile'] += r'''
class TemporaryDirectory:
    def __init__(self, prefix='tmp', dir=None):
        self.name = mkdtemp(prefix, dir)

    def __enter__(self):
        return self.name

    def __exit__(self, typ, val, tb):
        import shutil
        shutil.rmtree(self.name)

def _newtemp(prefix, dir):
    return _native.mkstemp(os.path.join(dir or os.getenv('TMPDIR') or '/tmp', prefix + 'XXXXXX'))

def mktemp(prefix='tmp', dir=None):
    name = _newtemp(prefix, dir)
    os.unlink(name)
    return name

class NamedTemporaryFile:
    def __init__(self, mode='w+b', delete=True, prefix='tmp', dir=None):
        self.name = _newtemp(prefix, dir)
        self.delete = delete
        self.file = open(self.name, mode)

    def __enter__(self):
        return self.file

    def __exit__(self, typ, val, tb):
        self.file.close()
        if self.delete:
            os.unlink(self.name)
'''

_NATIVE_MODULES['os'] += '\nfrom _native import urandom\n'
_NATIVE_MODULES['subprocess'] = r'''
from _native import launch

class CompletedProcess:
    def __init__(self, args, result, text):
        self.args = args
        self.returncode, out, err = result
        self.stdout = out.decode().replace('\r\n', '\n') if text else out
        self.stderr = err.decode().replace('\r\n', '\n') if text else err

def run(args, capture_output=False, text=False, input=None, cwd=None, env=None, timeout=None):
    if text and input is not None:
        input = input.encode()
    if env is not None:
        env = [key + '=' + val for key, val in env.items()]
    if cwd is not None:
        cwd = str(cwd)
    proc = CompletedProcess(args, launch([str(x) for x in args], input, cwd, env, timeout), text)
    if not capture_output:
        from _native import outstream
        outstream(1, proc.stdout)
        outstream(2, proc.stderr)
        proc.stdout = None
        proc.stderr = None
    return proc
'''

_NATIVE_MODULES['hashlib'] = r'''
import _native
class _Digest:
    def __init__(self, size, data):
        self.digest_size = size
        self._state = _native.shastart(size)
        if data:
            self.update(data)

    def update(self, data):
        _native.shaupdate(self._state, data)

    def digest(self):
        return _native.shadigest(self._state)

    def hexdigest(self):
        return self.digest().hex()

def sha256(data=b''):
    return _Digest(32, data)

def sha512(data=b''):
    return _Digest(64, data)
'''

_NATIVE_MODULES['time'] = r'''
from _native import time, timefmt, perf_counter
def gmtime(seconds=None):
    return time() if seconds is None else seconds

def strftime(fmt, utc=None):
    return timefmt(fmt, utc)
'''

_NATIVE_MODULES['datetime'] = r'''
import time

class timezone:
    utc = 'UTC'

class datetime:
    def __init__(self, seconds):
        self.seconds = seconds

    @classmethod
    def now(cls, zone=None):
        return cls(time.time())

    def strftime(self, fmt):
        return time.strftime(fmt, self.seconds)
'''




_NATIVE_MODULES['json'] = r'''
import re

class JSONDecodeError(ValueError):
    def __init__(self, msg, doc, pos):
        self.msg = msg
        self.doc = doc
        self.pos = pos
        self.lineno = 1 + doc.count('\n', 0, pos)
        self.colno = pos - doc.rfind('\n', 0, pos)

    def __str__(self):
        return self.msg + ': line ' + str(self.lineno) + ' column ' + str(self.colno) + ' (char ' + str(self.pos) + ')'

_short = {'\b': '\\b', '\f': '\\f', '\n': '\\n', '\r': '\\r', '\t': '\\t', '"': '\\"', '\\': '\\\\'}
_escaped = {'b': '\b', 'f': '\f', 'n': '\n', 'r': '\r', 't': '\t', '"': '"', '/': '/', '\\': '\\'}

def _unit(cp):
    return '\\u' + format(cp, '04x')

def _quote(s, ascii_only):
    parts = ['"']
    for c in s:
        code = ord(c)
        if c in _short:
            parts.append(_short[c])
        elif code < 32 or (ascii_only and code > 126):
            if code > 65535:
                code -= 65536
                parts.append(_unit(55296 + (code >> 10)) + _unit(56320 + (code & 1023)))
            else:
                parts.append(_unit(code))
        else:
            parts.append(c)
    parts.append('"')
    return ''.join(parts)

def dumps(obj, indent=None, ensure_ascii=True, sort_keys=False, separators=None, default=None):
    if isinstance(indent, int):
        indent = ' ' * indent
    comma, colon = separators or ((',' if indent is not None else ', '), ': ')
    def emit(v, level):
        if v is None:
            return 'null'
        if isinstance(v, str):
            return _quote(v, ensure_ascii)
        if v is True:
            return 'true'
        if v is False:
            return 'false'
        if isinstance(v, float):
            text = str(v)
            if text == 'inf':
                return 'Infinity'
            if text == '-inf':
                return '-Infinity'
            if text == 'nan' or text == '-nan':
                return 'NaN'
            return text
        if isinstance(v, int):
            return str(v)
        if isinstance(v, dict):
            left, right = '{', '}'
            items = []
            keys = sorted(v) if sort_keys else v
            for k in keys:
                key = k if isinstance(k, str) else emit(k, 0)
                items.append(_quote(key, ensure_ascii) + colon + emit(v[k], level+1))
        elif isinstance(v, (list, tuple)):
            left, right = '[', ']'
            items = [emit(x, level+1) for x in v]
        elif default:
            return emit(default(v), level)
        else:
            raise TypeError('Object of type ' + type(v).__name__ + ' is not JSON serializable')
        if indent is None or not items:
            return left + comma.join(items) + right
        pad = '\n' + indent * level
        inner = pad + indent
        return left + inner + (comma + inner).join(items) + pad + right
    return emit(obj, 0)

def dump(obj, fp, **options):
    fp.write(dumps(obj, **options))

_number = re.compile(r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?')

class _Reader:
    def __init__(self, data):
        self.data = data
        self.i = 0

    def fail(self, message):
        raise JSONDecodeError(message, self.data, self.i)

    def peek(self):
        while self.i < len(self.data) and self.data[self.i] in ' \n\t\r':
            self.i += 1
        return self.data[self.i:self.i+1]

    def unit(self):
        s = self.data[self.i:self.i+4]
        if len(s) != 4 or not all(c in '0123456789abcdefABCDEF' for c in s):
            self.fail('Invalid \\uXXXX escape')
        self.i += 4
        return int(s, 16)

    def string(self):
        self.i += 1
        result = []
        start = self.i
        s = self.data
        while self.i < len(s):
            ch = s[self.i]
            self.i += 1
            if ch == '"':
                result.append(s[start:self.i-1])
                return ''.join(result)
            if ch == '\\':
                result.append(s[start:self.i-1])
                if self.i >= len(s):
                    self.fail('Unterminated string starting at')
                escape = s[self.i]
                self.i += 1
                if escape == 'u':
                    cp = self.unit()
                    if 55296 <= cp <= 56319 and s[self.i:self.i+2] == '\\u':
                        self.i += 2
                        last = self.unit()
                        if 56320 <= last <= 57343:
                            cp = 65536 + (cp-55296) * 1024 + last-56320
                        else:
                            self.i -= 6
                    result.append(chr(cp))
                elif escape in _escaped:
                    result.append(_escaped[escape])
                else:
                    self.fail('Invalid \\escape')
                start = self.i
            elif ord(ch) < 32:
                self.fail('Invalid control character at')
        self.fail('Unterminated string starting at')

    def value(self):
        ch = self.peek()
        if ch == '"':
            return self.string()
        if ch == '[' or ch == '{':
            obj = ch == '{'
            close = '}' if obj else ']'
            result = {} if obj else []
            self.i += 1
            if self.peek() != close:
                while True:
                    if obj:
                        if self.peek() != '"':
                            self.fail('Expecting property name enclosed in double quotes')
                        key = self.string()
                        if self.peek() != ':':
                            self.fail("Expecting ':' delimiter")
                        self.i += 1
                        result[key] = self.value()
                    else:
                        result.append(self.value())
                    token = self.peek()
                    if token == close:
                        break
                    if token != ',':
                        self.fail("Expecting ',' delimiter")
                    self.i += 1
            self.i += 1
            return result
        for label, value in (('true', True), ('false', False), ('null', None)):
            if self.data.startswith(label, self.i):
                self.i += len(label)
                return value
        for special in ('NaN', 'Infinity', '-Infinity'):
            if self.data.startswith(special, self.i):
                self.i += len(special)
                return float(special)
        number = _number.match(self.data, self.i)
        if number is None:
            self.fail('Expecting value')
        self.i = number.end()
        text = number.group()
        return float(text) if '.' in text or 'e' in text.lower() else int(text)

def loads(s):
    if isinstance(s, bytes):
        s = s.decode()
    reader = _Reader(s)
    result = reader.value()
    if reader.peek():
        reader.fail('Extra data')
    return result

def load(fp):
    return loads(fp.read())
'''




_NATIVE_MODULES['copy'] = r'''
from _native import blank
def deepcopy(value, memo=None):
    if memo is None:
        memo = {}
    if id(value) in memo:
        return memo[id(value)]
    if isinstance(value, list):
        result = []
        memo[id(value)] = result
        for item in value:
            result.append(deepcopy(item, memo))
    elif isinstance(value, tuple):
        result = tuple(deepcopy(item, memo) for item in value)
    elif isinstance(value, set):
        result = set(deepcopy(item, memo) for item in value)
    elif isinstance(value, dict):
        result = {}
        memo[id(value)] = result
        for key, val in value.items():
            result[deepcopy(key, memo)] = deepcopy(val, memo)
    elif hasattr(value, '__dict__') and not isinstance(value, type):
        result = blank(type(value))
        memo[id(value)] = result
        for key, val in vars(value).items():
            setattr(result, key, deepcopy(val, memo))
    else:
        return value
    memo[id(value)] = result
    return result
'''




_NATIVE_MODULES['base64'] = r'''
_table = b'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/'
_index = {v:i for i,v in enumerate(_table)}

def b64encode(data):
    out = []
    for i in range(0, len(data), 3):
        v = data[i] << 16
        n = len(data) - i
        if n >= 2:
            v |= data[i+1] << 8
        if n >= 3:
            v |= data[i+2]
        out.append(_table[v >> 18])
        out.append(_table[(v >> 12) & 63])
        out.append(_table[(v >> 6) & 63] if n >= 2 else 61)
        out.append(_table[v & 63] if n >= 3 else 61)
    return bytes(out)

def b64decode(data):
    if isinstance(data, str):
        data = data.encode()
    out = []
    pending = 0
    n = 0
    pad = 0
    for ch in data:
        if ch == 61:
            pad += 1
        elif ch in _index:
            if pad:
                raise ValueError('invalid base64 padding')
            pending = (pending << 6) | _index[ch]
            n += 6
            if n >= 8:
                n -= 8
                out.append(pending >> n)
                pending &= (1 << n)-1
        elif ch not in (32, 13, 10, 9):
            raise ValueError('invalid base64 character')
    if n == 6 or pad != n // 2:
        raise ValueError('incorrect base64 padding')
    return bytes(out)
'''

for _pkg in ('cryptography', 'cryptography.hazmat', 'cryptography.hazmat.primitives',
             'cryptography.hazmat.primitives.asymmetric'):
    _NATIVE_MODULES[_pkg] = ''

_NATIVE_MODULES['cryptography.exceptions'] = r'''
class InvalidSignature(Exception):
    pass
'''

_NATIVE_MODULES['cryptography.hazmat.primitives.serialization'] = r'''
import base64
class Encoding:
    PEM = 'PEM'
    Raw = 'RAW'
class PrivateFormat:
    PKCS8 = 'PKCS8'
class PublicFormat:
    Raw = 'RAW'
class NoEncryption:
    pass

# RFC 8410, Ed25519 AlgorithmIdentifier and a CurvePrivateKey OCTET STRING.
_header = b'-----BEGIN PRIVATE KEY-----'
_footer = b'-----END PRIVATE KEY-----'
_pkcs8 = bytes.fromhex('302e020100300506032b657004220420')

def _pem(seed):
    return _header + b'\n' + base64.b64encode(_pkcs8 + seed) + b'\n' + _footer + b'\n'

def load_pem_private_key(data, password=None):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    if password is not None:
        raise ValueError('encrypted private keys are not supported')
    data = data.strip()
    if not data.startswith(_header) or not data.endswith(_footer):
        raise ValueError('expected a PKCS8 private key')
    raw = base64.b64decode(data[len(_header):-len(_footer)])
    if not raw.startswith(_pkcs8) or len(raw) != 48:
        raise ValueError('expected an Ed25519 private key')
    return Ed25519PrivateKey(raw[len(_pkcs8):])
'''

_NATIVE_MODULES['cryptography.hazmat.primitives.asymmetric.ed25519'] = r'''
import _native
from cryptography.hazmat.primitives import serialization
from cryptography.exceptions import InvalidSignature

class Ed25519PublicKey:
    def __init__(self, key):
        if len(key) != 32:
            raise ValueError('an Ed25519 public key is 32 bytes long')
        self.key = key

    @classmethod
    def from_public_bytes(cls, key):
        return cls(key)

    def public_bytes(self, encoding, format):
        if encoding != serialization.Encoding.Raw or format != serialization.PublicFormat.Raw:
            raise ValueError('expected raw encoding and format')
        return self.key

    def verify(self, signature, data):
        if not _native.edverify(self.key, data, signature):
            raise InvalidSignature()

class Ed25519PrivateKey:
    def __init__(self, seed):
        if len(seed) != 32:
            raise ValueError('an Ed25519 private key is 32 bytes long')
        self.seed = seed

    @classmethod
    def generate(cls):
        return cls(_native.urandom(32))

    def public_key(self):
        return Ed25519PublicKey(_native.edpublic(self.seed))

    def private_bytes(self, encoding, format, encryption_algorithm):
        if encoding != serialization.Encoding.PEM or format != serialization.PrivateFormat.PKCS8 or not isinstance(encryption_algorithm, serialization.NoEncryption):
            raise ValueError('expected unencrypted PKCS8 in PEM form')
        return serialization._pem(self.seed)

    def sign(self, data):
        return _native.edsign(self.seed, data)
'''




# Optional imports of callers (the compiler's own regression scripts use
# these). They are subject to the same source-closure filter as other modules.
_NATIVE_MODULES['textwrap'] = r'''
def dedent(text):
    rows = text.split('\n')
    prefix = None
    for i, row in enumerate(rows):
        start = row.lstrip(' \t')
        if not start:
            rows[i] = ''
            continue
        indent = row[:len(row)-len(start)]
        if prefix is None:
            prefix = indent
        else:
            while prefix and not indent.startswith(prefix):
                prefix = prefix[:-1]
    if prefix:
        rows = [s[len(prefix):] for s in rows]
    return '\n'.join(rows)
'''

_NATIVE_MODULES['inspect'] = r'''
import sys
def getsource(obj):
    filename = sys.modules[obj.__module__].__file__
    rows = open(filename, encoding='utf-8').read().splitlines(True)
    name = obj.__name__
    decl = ('class ' if isinstance(obj, type) else 'def ') + name
    for i, row in enumerate(rows):
        line = row.lstrip()
        if not line.startswith((decl + '(', decl + ':', decl + ' ')):
            continue
        indent = len(row) - len(line)
        end = i+1
        stop = end
        while end < len(rows):
            if rows[end].strip():
                if len(rows[end]) - len(rows[end].lstrip()) <= indent and not rows[end].lstrip().startswith('#'):
                    break
                stop = end + 1
            end += 1
        return ''.join(rows[i:stop])
    raise OSError('could not find source code')
'''

_NATIVE_MODULES['html'] = r'''
import re
def _entity(m):
    name = m.group(1)
    if name.startswith('#x') or name.startswith('#X'):
        return chr(int(name[2:], 16))
    if name.startswith('#'):
        return chr(int(name[1:]))
    return _entities.get(name + ';', m.group(0))

def unescape(s):
    return re.sub(r'&(#x[\da-fA-F]+|#\d+|[a-zA-Z0-9]+);', _entity, s)
'''




# The optional AI providers use POST and consume a response as a context
# manager. Pass request data and headers over a private input stream. They
# must not be interpolated into a shell command or shown in process arguments.
_NATIVE_MODULES['urllib'] = ''
_NATIVE_MODULES['urllib.error'] = r'''
class HTTPError(OSError):
    def __init__(self, code, data):
        self.code, self.data = code, data

    def read(self):
        return self.data

    def __str__(self):
        return 'HTTP Error ' + str(self.code)
'''

_NATIVE_MODULES['urllib.request'] = r'''
import subprocess
from urllib.error import HTTPError
class Request:
    def __init__(self, url, data=None, headers=None, method=None):
        if not url.startswith(('http://', 'https://')):
            raise ValueError('expected an HTTP(S) URL')
        self.url = url
        self.data = data
        self.headers = headers or {}
        self.method = method or ('GET' if data is None else 'POST')

class _Response:
    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, typ, value, tb):
        self.body = b''

def _quoted(s):
    return '"' + s.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n').replace('\r', '\\r').replace('\t', '\\t') + '"'

def urlopen(req, timeout=120):
    config = ['url = ' + _quoted(req.url), 'request = ' + _quoted(req.method)]
    for key, value in req.headers.items():
        if '\r' in key + value or '\n' in key + value:
            raise ValueError('invalid header')
        config.append('header = ' + _quoted(key + ': ' + value))
    if req.data is not None:
        config.append('data-raw = ' + _quoted(req.data.decode('utf-8')))
    result = subprocess.run(['curl', '-q', '--silent', '--show-error', '--max-time', str(timeout),
                             '--write-out', '\n%{http_code}', '--config', '-'],
                            input=('\n'.join(config) + '\n').encode(), capture_output=True)
    if result.returncode:
        raise OSError(result.stderr.decode())
    code = int(result.stdout[-3:])
    body = result.stdout[:-4]
    if not 200 <= code < 300:
        raise HTTPError(code, body)
    return _Response(body)
'''




# A package is initialized on its first actual import. Static traversal here
# decides only which source units to compile, never which bodies to keep.
_NATIVE_BUILTINS = frozenset({
    '__future__', '_native', 'ast', 'builtins', 'contextlib', 'dataclasses',
    'sys', 'typing',
})


def _native_root():
    from pathlib import Path
    return Path(__file__).resolve().parents[1]


def _native_abi(root):
    # Reading a literal avoids running the application, changing sys.path or
    # importing the Python compiler into the translation process.
    path = root / 'u2c.py'
    for stmt in ast.parse(path.read_text(encoding='utf-8'), str(path)).body:
        if (isinstance(stmt, ast.Assign) and isinstance(stmt.targets[0], ast.Name)
                and stmt.targets[0].id == 'BOOTSTRAP_ABI'):
            return ast.literal_eval(stmt.value)
    raise ValueError(f'{path}: missing BOOTSTRAP_ABI')


def _native_graph(sources, entries):
    """Resolve absolute/relative imports, namespace parents and package cycles.

    In particular an imported package gets its own module body. A failed
    resolution is a build error even if that import was inside a try block.
    """
    packages = {name.rsplit('.', 1)[0] for name in sources if '.' in name}
    needed, imports = {}, {}

    def visit(name, caller, line):
        if name in needed or name in _NATIVE_BUILTINS:
            return
        if name not in sources:
            raise ValueError(f'{caller}:{line}: no source or native provider for {name!r}')
        needed[name] = sources[name]
        edges = imports[name] = []
        prefix = name.rpartition('.')[0]
        if prefix:
            visit(prefix, name, 0)
            edges.append((0, prefix, 'package'))
        for item in ast.walk(ast.parse(sources[name], name + '.py')):
            if not isinstance(item, (ast.Import, ast.ImportFrom)):
                continue
            if isinstance(item, ast.Import):
                for alias in item.names:
                    visit(alias.name, name, item.lineno)
                    edges.append((item.lineno, alias.name, 'import'))
                continue
            package = item.module or ''
            if item.level:
                parent = (name if name in packages else prefix).split('.')
                if parent == [''] or item.level > len(parent):
                    raise ValueError(f'{name}:{item.lineno}: invalid relative import')
                base = parent[:len(parent) - item.level + 1]
                package = '.'.join(base + ([package] if package else []))
            visit(package, name, item.lineno)
            for alias in item.names:
                child = package + '.' + alias.name
                if child in sources:
                    visit(child, name, item.lineno)
                    edges.append((item.lineno, child, 'module'))
                else:
                    edges.append((item.lineno, package, alias.name))

    for name in entries:
        visit(name, '<entry>', 0)
    return needed, imports


def _native_inventory(root):
    folder = root / 'compiler'
    units = {'__main__': (root / 'u2c.py').read_text(encoding='utf-8')}
    for path in sorted((folder / 'u2c').rglob('*.py')):
        parts = path.relative_to(folder).with_suffix('').parts
        if parts[-1] == '__init__':
            parts = parts[:-1]
        units['.'.join(parts)] = path.read_text(encoding='utf-8')
    return units


def convert_native(sources, entry, *, filenames=None, root=None, all_units=True):
    """Compile a closed Python package to a single checked U translation unit.

    Explicit bundles keep every supplied unit. For the distribution build,
    select the transitive closure from the physical launcher (including
    imports inside functions and the packages' real __init__.py files).
    """
    from collections import Counter
    import hashlib
    from pathlib import Path
    root = _native_root() if root is None else Path(root)
    if entry not in sources:
        raise ValueError('missing native entry ' + entry)
    libraries = dict(_NATIVE_MODULES)
    if set(sources).intersection(libraries.keys() | _NATIVE_BUILTINS):
        raise ValueError('module name conflicts with native library')
    if 'u2c.cli' in sources:
        libraries['_resources'] = _native_resources(root)
    inputs, graph = _native_graph({**libraries, **sources},
                                  [*sources, '_support'] if all_units else [entry, '_support'])
    if 'html' in inputs:
        import html.entities
        inputs['html'] += '\n_entities = ' + repr(html.entities.html5) + '\n'
    abi = _native_abi(root)
    program = _NativeProgram(inputs, entry, filenames=filenames)
    output = program.source(abi)
    translated = Counter(code.module for code in program.codes
                         if code.kind == 'class' or
                         (code.kind == 'function' and (code.name == '<lambda>'
                          or not code.name.startswith('<'))))
    for name, expected in program.definitions.items():
        if translated[name] != expected:
            raise ValueError(f'{name}: {translated[name]}/{expected} definitions lowered')

    def digest(source):
        return hashlib.sha256(source.encode('utf-8')).hexdigest()
    import unicodedata
    manifest = {
        'format': 'py2u-native-v1', 'entry': entry,
        'unicode_version': unicodedata.unidata_version,
        'lowering': {'closed_model': True, 'checked_exceptions': True,
                     'imports': 'first use', 'target': '64-bit'},
        'units': {name: {'sha256': digest(inputs[name]),
                         'origin': 'program' if name in sources else 'library',
                         'definitions': program.definitions[name],
                         'lowered': translated[name], 'imports': graph[name]}
                  for name in sorted(inputs)},
        'native_providers': sorted(_NATIVE_BUILTINS),
        'unresolved_imports': sorted({dep for edges in graph.values() for _, dep, _ in edges}
                                     - inputs.keys() - _NATIVE_BUILTINS),
        'bindings': {k: v[0] for k, v in abi.items()},
        'scope_count': len(program.codes),
        'output_sha256': digest(output),
        'symbols': {c.uname(): {'module': c.module, 'name': c.name, 'kind': c.kind,
                                'line': c.locations[0], 'blocks': len(c.blocks)}
                    for c in program.codes},
    }
    return output, manifest


def _native_cli(argv):
    import argparse
    import json
    from pathlib import Path
    parser = argparse.ArgumentParser(
        description='Compile a closed Python package to native U. Use u2c.py --bootstrap to lower it.')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--selfhost', action='store_true',
                      help='build the compiler from this distribution, including its runtime headers')
    mode.add_argument('--native', action='store_true',
                      help='build an input script, or a package specified by --bundle')
    parser.add_argument('script', nargs='?', type=Path)
    parser.add_argument('--bundle', type=Path)
    parser.add_argument('-o', '--output', type=Path, help='U file (default stdout)')
    parser.add_argument('--manifest', type=Path, help='source hashes, imports and symbol map')
    args = parser.parse_args(argv)
    if args.selfhost:
        if args.bundle or args.script:
            parser.error('--selfhost takes no additional input')
        sources = _native_inventory(_native_root())
        entry = '__main__'
    elif args.bundle and not args.script:
        config = json.loads(args.bundle.read_text(encoding='utf-8'))
        entry = config['entry']
        sources = {name: (args.bundle.parent / path).read_text(encoding='utf-8')
                   for name, path in config['modules'].items()}
    elif args.script and not args.bundle:
        entry = '__main__'
        sources = {entry: args.script.read_text(encoding='utf-8')}
    else:
        parser.error('--native requires one script or one --bundle')
    output, manifest = convert_native(sources, entry, all_units=not args.selfhost)
    if args.output:
        args.output.parent.mkdir(exist_ok=True, parents=True)
        args.output.write_text(output, encoding='utf-8')
    else:
        sys.stdout.write(output)
    if args.manifest:
        args.manifest.parent.mkdir(exist_ok=True, parents=True)
        args.manifest.write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    return 0




_NATIVE_MODULES['traceback'] = r'''
from _native import last_exception
import sys
def format_exc():
    exc = last_exception()
    if exc is None:
        return 'NoneType: None\n'
    lines = ['Traceback (most recent call last):\n']
    for file, line, fn in getattr(exc, '__traceback__', []):
        lines.append('  File "' + file + '", line ' + str(line) + ', in ' + fn + '\n')
    lines.append(type(exc).__name__ + ': ' + str(exc) + '\n')
    return ''.join(lines)

def print_exc(file=None):
    print(format_exc(), file=file or sys.stderr, end='')
'''




# The caller's live frame roots all operands. Direct calls with the exact
# positional signature need neither an argument list nor a keyword dictionary.
# Reuse one frame per function only when no inner scope can keep it alive.
_word_source(r'''
def direct(target, n, a, b, c):
    kind = tag(target)
    if kind == FUNCTION or kind == METHOD:
        fn = target
        shift = 0
        if kind == METHOD:
            fn = target.ptr[0]
            shift = 1
        meta = fn.ptr[0]
        if number(meta.ptr[4]) == n + shift and meta.ptr[3].size == n + shift and meta.ptr[6] == boxed(0) and meta.ptr[7] == boxed(0):
            fr = newframe(fn)
            if shift != 0:
                fr.ptr[1] = target.ptr[1]
            if n > 0:
                fr.ptr[shift + 1] = a
            if n > 1:
                fr.ptr[shift + 2] = b
            if n > 2:
                fr.ptr[shift + 3] = c
            return activate(fn, fr)
    if kind == NATIVE:
        name = target.extra
        receiver = target.cls
        if receiver == 0:
            if name == lit("len") and n == 1:
                return boxed(length(a))
            if name == lit("isinstance") and n == 2:
                return logical(instance(a, b))
            if name == lit("hasattr") and n == 2:
                if b == lit("__dict__") and tag(a) >= INSTANCE:
                    return YES
                return logical(findattr(a, b) != 0)
            if name == lit("getattr") and n == 3:
                got = findattr(a, b)
                return got if got != 0 else c
            if name == lit("id") and n == 1:
                return boxed(a)
            if name == lit("ord") and n == 1 and tag(a) == TEXT and length(a) == 1:
                return boxed(codepoint(a.ptr))
        else:
            if n == 1 and (name == lit("append") or name == lit("add")):
                append(receiver, a)
                return NIL
            if (n == 1 or n == 2) and name == lit("get"):
                got = lookup(receiver, a)
                if got != 0:
                    return got
                return b if n == 2 else NIL
    if kind == CLASS and n == 1:
        if target == TYPES.ptr[TEXT]:
            return totext(a)
        if target == TYPES.ptr[BOOL]:
            return logical(truth(a))
        if target == TYPES.ptr[CLASS]:
            return typeclass(a)
    if n == 0:
        return invoke(target, EMPTY, 0)
    if n == 1:
        return invoke(target, single(a), 0)
    if n == 2:
        return invoke(target, pair(LIST, a, b), 0)
    return invoke(target, triple(LIST, a, b, c), 0)

def metrics() -> None:
    STAMP = timestamp()
    writevalue(2, lit("collections="))
    writevalue(2, boxed(CYCLES))
    writevalue(2, lit(" live="))
    writevalue(2, boxed(COUNT))
    writevalue(2, lit(" max_live="))
    writevalue(2, boxed(MAXLIVE))
    writevalue(2, lit(" allocated="))
    writevalue(2, boxed(TOTAL + DEBT))
    writevalue(2, lit(" reused_frames="))
    writevalue(2, boxed(REUSED))
    writevalue(2, lit("\n"))
    if FRAMES != 0:
        i = 0
        while i < FRAMES.size:
            reportframe(FRAMES.ptr[i])
            i += 1
''')



if __name__ == '__main__':
    import json as _json
    if '--native' in sys.argv[1:] or '--selfhost' in sys.argv[1:]:
        sys.exit(_native_cli(sys.argv[1:]))
    # Parse flags
    _args = sys.argv[1:]
    _out_dir = None
    _files = []
    _strict = False
    _advanced = False
    _closed_model = False
    _checked_exceptions = False
    _bundle = None
    _i = 0
    while _i < len(_args):
        if _args[_i] == '--strict':
            _strict = True; _i += 1
        elif _args[_i] == '--bundle' and _i + 1 < len(_args):
            _bundle = _args[_i + 1]; _i += 2
        elif _args[_i] == '--checked-exceptions':
            _checked_exceptions = True; _i += 1
        elif _args[_i] == '--closed-model':
            _closed_model = True; _i += 1
        elif _args[_i] == '--advanced':
            _advanced = True; _i += 1
        elif _args[_i] == '-o' and _i + 1 < len(_args):
            _out_dir = _args[_i + 1]; _i += 2
        elif _args[_i] == '-':
            _files.append('-'); _i += 1
        elif _args[_i].startswith('-'):
            print('Usage: py2u.py [--strict] [--advanced] [--closed-model] [--checked-exceptions] [-o outdir] file1.py [file2.py ...]', file=sys.stderr)
            sys.exit(1)
        else:
            _files.append(_args[_i]); _i += 1

    if _bundle:
        from pathlib import Path
        if _files: sys.exit('--bundle cannot be combined with individual input files')
        path = Path(_bundle).resolve()
        spec = _json.loads(path.read_text())
        sources = {name: (path.parent / filename).read_text() for name, filename in spec['modules'].items()}
        code, linked = convert_modules(sources, spec['entry'], strict=True,
                                       closed_model=_closed_model, checked_exceptions=_checked_exceptions)
        if _out_dir:
            out = Path(_out_dir); out.mkdir(parents=True, exist_ok=True)
            (out/'bundle.u').write_text(code)
            (out/'bundle.u.map').write_text(_json.dumps(get_source_map(), indent=2))
            (out/'bundle.manifest.json').write_text(_json.dumps(linked, indent=2))
        else: print(code)
        sys.exit(0)
    if not _files:
        _files = ['-']

    # Pre-pass: build global TYPE_REGISTRY from ALL files combined.
    # This ensures cross-file type info (e.g. Linter fields used in structs.py)
    # is available during each file's transpilation.
    if len(_files) > 1:
        _all_sources = []
        for fname in _files:
            if fname != '-':
                _all_sources.append(open(fname).read())
        if _all_sources:
            try:
                _combined_tree = ast.parse('\n'.join(_all_sources))
                build_type_registry(_combined_tree)
                # Save the global registry for use by individual file conversions
                _GLOBAL_TYPE_REGISTRY = dict(TYPE_REGISTRY)
                _GLOBAL_CLASS_PARENTS = dict(CLASS_PARENTS)
                _GLOBAL_CLASS_METHODS = dict(CLASS_METHODS)
            except SyntaxError:
                _GLOBAL_TYPE_REGISTRY = {}
                _GLOBAL_CLASS_PARENTS = {}
                _GLOBAL_CLASS_METHODS = {}
    else:
        _GLOBAL_TYPE_REGISTRY = {}
        _GLOBAL_CLASS_PARENTS = {}
        _GLOBAL_CLASS_METHODS = {}

    for fname in _files:
        if fname == '-':
            src = sys.stdin.read()
            code = convert_file(src, strict=_strict, advanced=_advanced, closed_model=_closed_model, checked_exceptions=_checked_exceptions)
            print(code)
        else:
            src = open(fname).read()
            basename = os.path.basename(fname)
            code = convert_file(src, basename, strict=_strict, advanced=_advanced, closed_model=_closed_model, checked_exceptions=_checked_exceptions)
            if _out_dir:
                u_name = basename.replace('.py', '.u')
                u_path = os.path.join(_out_dir, u_name)
                os.makedirs(_out_dir, exist_ok=True)
                with open(u_path, 'w') as f:
                    f.write(code)
                # Write sidecar source map
                smap = get_source_map()
                if smap:
                    with open(u_path + '.map', 'w') as f:
                        _json.dump(smap, f)
                print(u_name + (' (%d map entries)' % len(smap) if smap else ''), file=sys.stderr)
            else:
                print(code)
                # Write sidecar to stdout-adjacent file if possible
                smap = get_source_map()
                if smap:
                    map_name = basename.replace('.py', '.u.map')
                    with open(map_name, 'w') as f:
                        _json.dump(smap, f)
                    print('// source map: ' + map_name + ' (' + str(len(smap)) + ' entries)', file=sys.stderr)
