#!/usr/bin/env python3
"""Post-process U->C codegen output for gcc compilation."""
import re, sys

def postprocess(infile, outfile=None):
    if outfile is None:
        outfile = infile
    with open(infile) as f:
        lines = f.readlines()
    out = []
    removed = 0
    runtime_fns = {'u_event_loop_run', 'u_timer_add', 'u_timer_cancel'}
    i = 0
    while i < len(lines):
        line = lines[i]
        s = line.strip()
        if s == 'else {' and i+1 < len(lines) and lines[i+1].strip() == '}':
            i += 2; removed += 1; continue
        if re.match(r'^\s*else\s*\{\s*\}\s*$', line):
            i += 1; removed += 1; continue
        fn_match = re.match(r'^static\s+(?:inline\s+)?(?:void|int|int32_t|char\*?|UTree\*?|bool)\s+(\w+)\s*\(', line)
        if fn_match and fn_match.group(1) in runtime_fns:
            depth = line.count('{') - line.count('}')
            i += 1
            while i < len(lines) and depth > 0:
                depth += lines[i].count('{') - lines[i].count('}')
                i += 1
            removed += 1; continue
        if s.startswith('#define u_tree_get(') or s.startswith('#define u_tree_set('):
            i += 1; removed += 1; continue
        line = re.sub(r'typedef struct const (\w+) const (\w+);', r'typedef struct \1 \1;', line)
        if re.match(r'^U_BOX_DECLARE\(\(', s) or re.match(r'^U_SET_DECLARE\(void\b', s):
            out.append('/* ' + s + ' */\n'); i += 1; continue
        if re.match(r'^U_SET_DECLARE\(Node_\b', s):
            out.append('/* ' + s + ' */\n'); i += 1; continue
        if re.match(r'^U_BOX_DECLARE\((class_mime|UQ)\)', s):
            out.append('/* ' + s + ' */\n'); i += 1; continue
        line = line.replace("'\\\\n'", "'\\n'").replace("'\\\\t'", "'\\t'")
        line = line.replace("'\\\\r'", "'\\r'").replace("'\\\\0'", "'\\0'")
        out.append(line)
        i += 1
    with open(outfile, 'w') as f:
        f.writelines(out)
    print(f'Post-processed: {len(lines)} -> {len(out)} lines, removed {removed} blocks')

if __name__ == '__main__':
    infile = sys.argv[1] if len(sys.argv) > 1 else 'build/u_webserver.c'
    outfile = sys.argv[2] if len(sys.argv) > 2 else infile
    postprocess(infile, outfile)
