import os

from .find import is_test_file
from .graph import neighbors
from .map import repo_map
from .rank import _tokens, rank_files

_TEST_INTENT_WORDS = frozenset({
    "test", "tests", "testing", "spec", "specs", "pytest", "unittest",
    "jest", "vitest", "cypress", "e2e", "mock", "fixture", "assert",
})


def _auto_no_tests(query):
    low = (query or "").lower()
    if "test_" in low or "_test" in low:
        return False
    return not any(t in _TEST_INTENT_WORDS for t in _tokens(query or ""))


def _symbol_hits(name, toks):
    low = (name or "").lower()
    return sum(1 for t in toks if t in low)


def _file_symbols(con, path, toks, limit=20):
    rows = con.execute(
        "SELECT kind, name, lineno FROM symbols WHERE file=? AND kind IN ('class','function') ORDER BY lineno",
        (path,),
    ).fetchall()
    matched, rest = [], []
    matched_lines = []
    for r in rows:
        label = "%s %s (line %d)" % (r["kind"], r["name"], r["lineno"])
        hits = _symbol_hits(r["name"], toks) if toks else 0
        if hits:
            matched.append(label)
            matched_lines.append((r["lineno"], hits))
        else:
            rest.append(label)
    ordered = (matched + rest)[:limit]
    if len(rows) > limit:
        ordered.append("... (+%d more)" % (len(rows) - limit))
    return ordered, matched_lines


def _linked_files(con, path, exclude_tests=False):
    rels = neighbors(con, path)
    rels.sort(key=lambda r: (0 if r["kind"] == "import" else 1, r["other"]))
    seen, out = set(), []
    for r in rels:
        other = r["other"]
        if exclude_tests and is_test_file(other):
            continue
        if other not in seen:
            seen.add(other)
            out.append(other)
    return out


def _merge_intervals(intervals, gap=4):
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged = [list(ordered[0])]
    for start, end in ordered[1:]:
        if start <= merged[-1][1] + gap:
            if end > merged[-1][1]:
                merged[-1][1] = end
        else:
            merged.append([start, end])
    return [(s, e) for s, e in merged]


def _estimate_chars(lines, intervals):
    total = 0
    for s, e in intervals:
        for ln in range(s, e + 1):
            total += len(lines[ln - 1]) + 8
    return total


def _render_ranges(lines, ranges, budget):
    total_lines = len(lines)
    out = []
    used = 0

    def push(line):
        nonlocal used
        add = len(line) + (1 if out else 0)
        if budget > 0 and used + add > budget:
            return False
        out.append(line)
        used += add
        return True

    prev_end = 0
    for start, end in ranges:
        if start > prev_end + 1:
            if not push("# ... (lines %d-%d omitted)" % (prev_end + 1, start - 1)):
                break
        for ln in range(start, end + 1):
            if not push("%4d | %s" % (ln, lines[ln - 1])):
                return "\n".join(out)
        prev_end = end
    if prev_end < total_lines:
        push("# ... (lines %d-%d omitted)" % (prev_end + 1, total_lines))
    return "\n".join(out)


def _smart_excerpt(content, toks, symbol_hits, budget):
    if not content:
        return ""
    lines = content.splitlines()
    if not lines:
        return ""
    if budget <= 0 or (len(content) + len(lines) * 8) <= budget:
        return _render_ranges(lines, [(1, len(lines))], budget)

    n = len(lines)
    candidates = []
    for lineno, hits in symbol_hits:
        candidates.append((100 + hits * 15, max(1, lineno - 2), min(n, lineno + 32)))

    if toks:
        line_hits = []
        for idx, line in enumerate(lines, 1):
            low = line.lower()
            hits = sum(1 for t in toks if t in low)
            if hits:
                line_hits.append((hits, idx))
        line_hits.sort(key=lambda x: (-x[0], x[1]))
        for hits, idx in line_hits[:12]:
            candidates.append((hits * 10, max(1, idx - 5), min(n, idx + 20)))

    if not candidates:
        return _render_ranges(lines, [(1, n)], budget)

    candidates.sort(key=lambda x: (-x[0], x[1]))
    picked = []
    for _score, s, e in candidates:
        trial = _merge_intervals(picked + [(s, e)])
        if picked and _estimate_chars(lines, trial) > budget:
            continue
        picked = trial
    return _render_ranges(lines, picked, budget)


def build_pack(con, root, query, top_k=8, max_chars_per_file=4000,
               max_total_chars=24000, include_map=True, include_links=True,
               pattern=None, only_lang=None, only_dirs=None, only_exts=None,
               exclude_exts=None, exclude_dirs=None, recent_bias=False,
               no_tests=None):
    eff_no_tests = _auto_no_tests(query) if no_tests is None else bool(no_tests)
    filter_kwargs = dict(
        top_k=top_k,
        pattern=pattern, only_lang=only_lang, only_dirs=only_dirs,
        only_exts=only_exts, exclude_exts=exclude_exts,
        exclude_dirs=exclude_dirs, recent_bias=recent_bias,
    )
    ranked = rank_files(con, query, no_tests=eff_no_tests, **filter_kwargs)
    if not ranked and no_tests is None and eff_no_tests:
        ranked = rank_files(con, query, no_tests=False, **filter_kwargs)

    toks = _tokens(query or "")
    lines = [
        "# Context Pack",
        "",
        "## Root",
        "`%s`" % root,
        "",
        "## Task",
        query,
        "",
        "## Relevant files",
    ]
    for path, score, reasons in ranked:
        lines.append("- `%s` (score %.2f) — %s" % (path, score, ", ".join(reasons[:3])))
    lines.append("")
    if include_map:
        lines.append("## Repo map")
        lines.append("```")
        lines.append(repo_map(con, max_per_dir=8, include_files_list=False).rstrip())
        lines.append("```")
        lines.append("")
    lines.append("## File excerpts")

    used_chars = 0
    total_cap = int(max_total_chars or 0)
    per_file_cap = int(max_chars_per_file or 0)
    for path, score, _reasons in ranked:
        lines.append("### `%s` (score %.2f)" % (path, score))
        outline, sym_hits = _file_symbols(con, path, toks, limit=20)
        if outline:
            lines.append("Symbols: " + "; ".join(outline))
        if include_links:
            linked = _linked_files(con, path, exclude_tests=eff_no_tests)
            if linked:
                lines.append("Linked: " + ", ".join(linked))

        rem = (total_cap - used_chars) if total_cap > 0 else None
        if rem is not None and rem < 80:
            lines.append("*(excerpt omitted: pack budget reached)*")
            lines.append("")
            continue

        file_budget = per_file_cap
        if rem is not None:
            file_budget = rem if file_budget <= 0 else min(file_budget, rem)

        try:
            with open(os.path.join(root, path), encoding="utf-8", errors="ignore") as fh:
                content = fh.read()
        except OSError:
            content = ""
        excerpt = _smart_excerpt(content, toks, sym_hits, file_budget)
        if not excerpt.strip() and rem is not None:
            lines.append("*(excerpt omitted: pack budget reached)*")
            lines.append("")
            continue
        used_chars += len(excerpt)
        lines.append("```")
        lines.append(excerpt)
        lines.append("```")
        lines.append("")
    return "\n".join(lines)