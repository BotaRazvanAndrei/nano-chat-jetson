#!/usr/bin/env python3
"""
Static check that a file stays Python 3.6 compatible (the Jetson runs 3.6.9).
Needs Python 3.8+ to run (uses ast feature_version). Usage:
    python3 tests/check_py36.py nano_chat.py [more.py ...]
1) parses with feature_version=(3, 6): catches 3.7+ syntax (walrus, positional-only
   params, parenthesised context managers, match, etc.);
2) walks the AST for APIs/keywords added after 3.6;
3) looks for f-string '=' specifiers (3.8).
"""
import ast
import io
import re
import sys
import tokenize

BAD_ATTRS = {
    "ThreadingHTTPServer": "3.7", "fromisoformat": "3.7", "nullcontext": "3.7",
    "SimpleQueue": "3.7", "time_ns": "3.7", "monotonic_ns": "3.7", "perf_counter_ns": "3.7",
    "isascii": "3.7", "removeprefix": "3.9", "removesuffix": "3.9", "cached_property": "3.8",
    "reconfigure": "3.7", "create_task": "3.7", "get_running_loop": "3.7",
    "create_server": "3.8", "is_relative_to": "3.9", "prod": "3.8", "bit_count": "3.10",
    "block_on_close": "3.7", "waitstatus_to_exitcode": "3.9", "add_dll_directory": "3.8",
    "readlink": "3.9 (pathlib)", "TLSVersion": "3.7", "minimum_version": "3.7",
}
BAD_MODULES = {"dataclasses": "3.7", "contextvars": "3.7", "zoneinfo": "3.9", "graphlib": "3.9",
               "importlib.resources": "3.7", "importlib.metadata": "3.8", "tomllib": "3.11"}
BAD_KWARGS = {"capture_output": "3.7", "text": "3.7 (subprocess)", "dirs_exist_ok": "3.8",
              "missing_ok": "3.8", "blocksize": "3.7", "exist_ok_": "-"}
SUBPROCESS_FUNCS = {"run", "Popen", "check_output", "check_call", "call"}


def check(path):
    src = open(path, encoding="utf-8").read()
    problems = []
    try:
        tree = ast.parse(src, filename=path, feature_version=(3, 6))
    except SyntaxError as e:
        return ["%s:%s: syntax not valid on 3.6: %s" % (path, e.lineno, e.msg)]
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in BAD_ATTRS:
            problems.append("%s:%d: .%s needs Python %s" % (path, node.lineno, node.attr, BAD_ATTRS[node.attr]))
        if isinstance(node, ast.Name) and node.id in ("breakpoint",):
            problems.append("%s:%d: breakpoint() needs 3.7" % (path, node.lineno))
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names]
            mod = getattr(node, "module", None)
            for n in ([mod] if mod else []) + names:
                for bad, ver in BAD_MODULES.items():
                    if n == bad or (mod and mod + "." + n == bad):
                        problems.append("%s:%d: module %s needs %s" % (path, node.lineno, bad, ver))
            if isinstance(node, ast.ImportFrom) and node.module == "__future__" and "annotations" in names:
                problems.append("%s:%d: from __future__ import annotations needs 3.7" % (path, node.lineno))
        if isinstance(node, ast.Call):
            fname = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            for kw in node.keywords:
                if kw.arg in ("capture_output", "dirs_exist_ok", "missing_ok", "blocksize"):
                    problems.append("%s:%d: keyword %s= needs %s" % (path, node.lineno, kw.arg, BAD_KWARGS[kw.arg]))
                if kw.arg == "text" and fname in SUBPROCESS_FUNCS:
                    problems.append("%s:%d: subprocess text= needs 3.7 (use universal_newlines=)" % (path, node.lineno))
            if fname == "hex" and node.args:
                problems.append("%s:%d: bytes.hex(sep) needs 3.8" % (path, node.lineno))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for d in node.decorator_list:
                if isinstance(d, (ast.Name, ast.Attribute)) and (getattr(d, "id", None) or getattr(d, "attr", None)) == "lru_cache":
                    problems.append("%s:%d: bare @lru_cache needs 3.8" % (path, node.lineno))
                if (getattr(d, "id", None) or getattr(d, "attr", None)) == "dataclass":
                    problems.append("%s:%d: dataclass needs 3.7" % (path, node.lineno))
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr) and isinstance(node.left, ast.Dict):
            problems.append("%s:%d: dict | dict needs 3.9" % (path, node.lineno))
    for tok in tokenize.generate_tokens(io.StringIO(src).readline):
        if tok.type == tokenize.STRING and re.match(r"^[rRbB]*[fF]", tok.string):
            if re.search(r"\{[^{}]*?=\s*(![rsa])?(:[^{}]*)?\}", tok.string):
                problems.append("%s:%d: f-string '=' specifier needs 3.8" % (path, tok.start[0]))
    return problems


if __name__ == "__main__":
    files = sys.argv[1:] or ["nano_chat.py"]
    allp = []
    for f in files:
        allp += check(f)
    for p in allp:
        print(p)
    print("py3.6 check: %d problem(s) in %d file(s)" % (len(allp), len(files)))
    sys.exit(1 if allp else 0)
