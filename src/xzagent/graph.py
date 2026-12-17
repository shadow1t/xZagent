import os
import re

_PY_CANDIDATE_EXTS = (".py",)
_JS_CANDIDATE_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
_GENERIC_CALL_NAMES = frozenset({
    "__init__", "__str__", "__repr__", "__len__", "__iter__", "__next__",
    "__enter__", "__exit__", "get", "set", "keys", "values", "items",
    "append", "extend", "pop", "push", "clear", "copy", "join", "split",
    "strip", "trim", "replace", "format", "toString", "valueOf", "forEach",
    "indexOf", "includes", "len", "str", "int", "float", "bool", "dict",
    "tuple", "print", "range", "enumerate", "zip", "sorted", "any", "all",
    "min", "max", "sum",
})
_MAX_CALL_DEFINERS = 10
_MAX_CALL_CALLERS = 50
_MAX_CALL_PRODUCT = 150


def _try_candidates(base_no_ext, exts, is_dir_pkg=False, dir_entry="__init__"):
    for ext in exts:
        if os.path.isfile(base_no_ext + ext):
            return base_no_ext + ext
    if is_dir_pkg:
        for ext in exts:
            init = os.path.join(base_no_ext, dir_entry + ext)
            if os.path.isfile(init):
                return init
    return None


def resolve_python_import(root, from_file, module):
    """Resolve a python import module string to a project-relative file, or None."""
    parts = module.split(".")
    level = 0
    while parts and parts[0] == "":
        level += 1
        parts = parts[1:]
    if level:
        base_dir = os.path.dirname(os.path.join(root, from_file))
        for _ in range(level - 1):
            base_dir = os.path.dirname(base_dir)
        base = os.path.join(base_dir, *parts) if parts else base_dir
    else:
        base = os.path.join(root, *parts) if parts else None
    if base is None:
        return None
    rel = os.path.relpath(base, root).replace(os.sep, "/")
    hit = _try_candidates(base, _PY_CANDIDATE_EXTS, is_dir_pkg=True)
    return os.path.relpath(hit, root).replace(os.sep, "/") if hit else None


def _resolve_js_base(root_abs, base):
    root_nc = os.path.normcase(root_abs)
    base_nc = os.path.normcase(base)
    if base_nc != root_nc and not base_nc.startswith(root_nc + os.sep):
        return None
    if os.path.isfile(base):
        return os.path.relpath(base, root_abs).replace(os.sep, "/")
    hit = _try_candidates(base, _JS_CANDIDATE_EXTS, is_dir_pkg=True, dir_entry="index")
    return os.path.relpath(hit, root_abs).replace(os.sep, "/") if hit else None


def resolve_js_import(root, from_file, spec):
    root_abs = os.path.abspath(root)
    if spec.startswith("."):
        base_dir = os.path.dirname(os.path.join(root_abs, from_file))
        base = os.path.normpath(os.path.join(base_dir, spec))
        return _resolve_js_base(root_abs, base)
    if spec.startswith(("@/", "~/")) or spec.startswith("src/"):
        sub = spec[2:] if spec.startswith(("@/", "~/")) else spec
        cur = os.path.dirname(os.path.join(root_abs, from_file))
        while True:
            candidates = (
                (os.path.join(cur, sub),)
                if spec.startswith("src/")
                else (os.path.join(cur, "src", sub), os.path.join(cur, sub))
            )
            for cand in candidates:
                hit = _resolve_js_base(root_abs, os.path.normpath(cand))
                if hit:
                    return hit
            if os.path.normpath(cur) == root_abs or os.path.dirname(cur) == cur:
                break
            cur = os.path.dirname(cur)
    return None


def resolve_dart_import(root, from_file, spec, all_paths):
    if spec.startswith("dart:"):
        return None
    if spec.startswith("package:"):
        rest = spec.split("/", 1)[1] if "/" in spec else ""
        cand = "lib/" + rest
        return cand if cand in all_paths else None
    if spec.startswith("file:"):
        spec = spec[5:]
    base_dir = os.path.dirname(os.path.join(root, from_file))
    cand = os.path.normpath(os.path.join(base_dir, spec))
    rel = os.path.relpath(cand, root).replace(os.sep, "/")
    if not rel.endswith(".dart"):
        rel += ".dart"
    return rel if rel in all_paths else None


def resolve_dotted_import(module, ext, all_paths):
    rel = module.replace(".", "/") + ext
    if rel in all_paths:
        return rel
    suffix = "/" + rel
    for p in all_paths:
        if p.endswith(suffix):
            return p
    return None


def resolve_import(root, from_file, module, lang, all_paths):
    if lang == "python":
        return resolve_python_import(root, from_file, module)
    if lang in ("javascript", "typescript"):
        return resolve_js_import(root, from_file, module)
    if lang == "dart":
        return resolve_dart_import(root, from_file, module, all_paths)
    if lang in ("kotlin", "java"):
        return resolve_dotted_import(module, ".kt" if lang == "kotlin" else ".java", all_paths)
    return None


def build_edges(con, root):
    """Persist import edges (file->file) and call edges (file->file, label=symbol)."""
    seen = set()

    def add_edge(src, dst, kind, label):
        key = (src, dst, kind, label)
        if dst and dst != src and key not in seen:
            seen.add(key)
            con.execute("INSERT INTO edges VALUES (?,?,?,?)", key)

    all_paths = {r["path"] for r in con.execute("SELECT path FROM files").fetchall()}
    rows = con.execute("SELECT f.path, f.lang, i.module FROM imports i JOIN files f ON f.path = i.file").fetchall()
    for row in rows:
        target = resolve_import(root, row["path"], row["module"], row["lang"], all_paths)
        add_edge(row["path"], target, "import", row["module"])

    func_files = {}
    for row in con.execute("SELECT file, name FROM symbols WHERE kind='function'").fetchall():
        func_files.setdefault(row["name"], set()).add(row["file"])
    call_files = {}
    for row in con.execute("SELECT file, name FROM symbols WHERE kind='call'").fetchall():
        call_files.setdefault(row["name"], set()).add(row["file"])
    for name, callers in call_files.items():
        if name in _GENERIC_CALL_NAMES:
            continue
        definers = func_files.get(name)
        if not definers:
            continue
        if (
            len(definers) > _MAX_CALL_DEFINERS
            or len(callers) > _MAX_CALL_CALLERS
            or len(definers) * len(callers) > _MAX_CALL_PRODUCT
        ):
            continue
        for caller in callers:
            for target in definers:
                add_edge(caller, target, "call", name)
    con.commit()


def neighbors(con, path):
    rows = con.execute(
        "SELECT to_file AS other, kind, label FROM edges WHERE from_file=? "
        "UNION SELECT from_file, kind, label FROM edges WHERE to_file=?",
        (path, path),
    ).fetchall()
    return [dict(r) for r in rows]


def _symbol_phrase(symbol):
    return '"' + symbol.replace('"', '""') + '"' if symbol else None


def call_graph(con, symbol):
    defs = [dict(r) for r in con.execute(
        "SELECT file, lineno FROM symbols WHERE name=? AND kind IN ('function','class') ORDER BY file", (symbol,)
    ).fetchall()]
    callers = sorted({r["from_file"] for r in con.execute(
        "SELECT from_file FROM edges WHERE kind='call' AND label=?", (symbol,)
    ).fetchall()})
    callees = sorted({r["to_file"] for r in con.execute(
        "SELECT to_file FROM edges WHERE kind='call' AND label=?", (symbol,)
    ).fetchall()})
    references = []
    phrase = _symbol_phrase(symbol)
    if phrase:
        references = sorted({r["path"] for r in con.execute(
            "SELECT path FROM content_fts WHERE content_fts MATCH ?",
            (phrase,),
        ).fetchall()})[:50]
    callers = sorted(set(callers) | set(references))
    return {"symbol": symbol, "definitions": defs, "callers": callers, "callees": callees, "references": references}
