#!/usr/bin/env python3
"""Zero-dependency AST / JS section-index CLI for targeted line-range reads.

Usage:
    python3 ops/code_index.py dashboard/static/mcx_dashboard.js
    python3 ops/code_index.py daemon.py --grep exit
"""
from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

_JS_FUNC_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?:export\s+)?(?:async\s+)?function\s+(?P<name>[A-Za-z_$][\w$]*)\s*\("
)
_JS_CONST_FN_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?:export\s+)?(?:const|let|var)\s+(?P<name>[A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"
)
_JS_BANNER_RE = re.compile(
    r"^[ \t]*(?://\s*[-=]{3,}\s*(.+?)\s*[-=]*|/\*\s*[-=]{2,}\s*(.+?)\s*[-=]*\*/)\s*$"
)
_REGEX_PREV_CHARS = set("([{:;,=!?&|~+-*%^\n")
_REGEX_PREV_WORDS = frozenset(
    {"return", "case", "throw", "in", "of", "typeof", "void", "delete", "new", "else", "do"}
)


def _approx_tokens(lines: list[str], start: int, end: int) -> int:
    return max(1, sum(len(ln) for ln in lines[start - 1 : end]) // 4)


def _index_python(path: Path) -> list[tuple[str, int, int, int]]:
    src = path.read_text(encoding="utf-8", errors="replace")
    lines = src.splitlines(keepends=True)
    tree = ast.parse(src, filename=str(path))
    rows: list[tuple[str, int, int, int]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            s, e = node.lineno, int(node.end_lineno or node.lineno)
            rows.append((f"def {node.name}", s, e, _approx_tokens(lines, s, e)))
        elif isinstance(node, ast.ClassDef):
            s, e = node.lineno, int(node.end_lineno or node.lineno)
            rows.append((f"class {node.name}", s, e, _approx_tokens(lines, s, e)))
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    ms, me = sub.lineno, int(sub.end_lineno or sub.lineno)
                    rows.append((f"  {node.name}.{sub.name}", ms, me, _approx_tokens(lines, ms, me)))
    return rows


def _scan_js_braces(src: str) -> tuple[list[int], list[list[int]]]:
    """Single-pass JS lexer returning (line_start_depth, per_line_depths) for 1-indexed lines.

    Tracks // comments, /* */ block comments, single/double-quoted strings,
    regex literals, and multi-line template literals with nested ${...} expressions.
    """
    lines = src.splitlines(keepends=True)
    n_lines = len(lines)
    line_start_depth = [0] * (n_lines + 1)
    line_depths: list[list[int]] = [[] for _ in range(n_lines + 1)]

    mode_stack: list[object] = ["code"]
    code_depth = 0
    in_block_comment = False
    line_no = 1
    i = 0
    n = len(src)
    prev_sig_ch = "\n"
    prev_word = ""
    word_buf: list[str] = []

    if n_lines >= 1:
        line_start_depth[1] = 0

    def _flush_word() -> None:
        nonlocal prev_word
        if word_buf:
            prev_word = "".join(word_buf)
            word_buf.clear()

    while i < n:
        ch = src[i]
        nxt = src[i + 1] if i + 1 < n else ""

        if ch == "\n":
            _flush_word()
            line_no += 1
            if line_no <= n_lines:
                line_start_depth[line_no] = code_depth
            i += 1
            continue

        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
            else:
                i += 1
            continue

        top = mode_stack[-1]

        if top == "template":
            if ch == "\\":
                i += 2
                continue
            if ch == "`":
                mode_stack.pop()
                prev_sig_ch = "`"
                prev_word = ""
                i += 1
                continue
            if ch == "$" and nxt == "{":
                mode_stack.append(["tpl_expr", 0])
                prev_sig_ch = "{"
                prev_word = ""
                i += 2
                continue
            i += 1
            continue

        if ch.isalnum() or ch in ("_", "$"):
            word_buf.append(ch)
            prev_sig_ch = ch
            i += 1
            continue
        _flush_word()

        if ch in (" ", "\t", "\r"):
            i += 1
            continue

        if ch == "/" and nxt == "/":
            nl = src.find("\n", i + 2)
            i = n if nl == -1 else nl
            continue

        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue

        if ch in ("'", '"'):
            quote = ch
            i += 1
            while i < n:
                sc = src[i]
                if sc == "\\":
                    i += 2
                    continue
                if sc == quote or sc == "\n":
                    if sc == quote:
                        i += 1
                    break
                i += 1
            prev_sig_ch = quote
            prev_word = ""
            continue

        if ch == "`":
            mode_stack.append("template")
            i += 1
            continue

        if ch == "/" and (prev_sig_ch in _REGEX_PREV_CHARS or prev_word in _REGEX_PREV_WORDS):
            i += 1
            in_class = False
            while i < n:
                rc = src[i]
                if rc == "\\":
                    i += 2
                    continue
                if rc == "\n":
                    break
                if rc == "[":
                    in_class = True
                elif rc == "]":
                    in_class = False
                elif rc == "/" and not in_class:
                    i += 1
                    break
                i += 1
            prev_sig_ch = "/"
            prev_word = ""
            continue

        if ch == "{":
            if isinstance(top, list):
                top[1] += 1
            else:
                code_depth += 1
                if line_no <= n_lines:
                    line_depths[line_no].append(code_depth)
            prev_sig_ch = "{"
            prev_word = ""
            i += 1
            continue

        if ch == "}":
            if isinstance(top, list):
                if top[1] == 0:
                    mode_stack.pop()
                else:
                    top[1] -= 1
            else:
                code_depth = max(0, code_depth - 1)
                if line_no <= n_lines:
                    line_depths[line_no].append(code_depth)
            prev_sig_ch = "}"
            prev_word = ""
            i += 1
            continue

        prev_sig_ch = ch
        prev_word = ""
        i += 1

    return line_start_depth, line_depths


def _index_js(path: Path) -> list[tuple[str, int, int, int]]:
    src = path.read_text(encoding="utf-8", errors="replace")
    lines = src.splitlines(keepends=True)
    line_start_depth, line_depths = _scan_js_braces(src)
    rows: list[tuple[str, int, int, int]] = []
    total = len(lines)
    for idx, raw in enumerate(lines, start=1):
        bm = _JS_BANNER_RE.match(raw)
        if bm:
            label = (bm.group(1) or bm.group(2) or "").strip(" -*=/*")
            if label:
                rows.append((f"[SECTION] {label}", idx, idx, 0))
            continue
        m = _JS_FUNC_RE.match(raw) or _JS_CONST_FN_RE.match(raw)
        if not m or len(m.group("indent")) > 2:
            continue
        name = m.group("name")
        base_depth = line_start_depth[idx]
        end = idx
        opened = False
        for j in range(idx, total + 1):
            for d in line_depths[j]:
                if not opened and d > base_depth:
                    opened = True
                elif opened and d <= base_depth:
                    end = j
                    break
            else:
                if not opened and j - idx >= 2:
                    end = j
                    break
                continue
            break
        else:
            if opened:
                end = total
        rows.append((f"fn {name}", idx, end, _approx_tokens(lines, idx, end)))
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print exact symbol/section line ranges for .py and .js files.")
    parser.add_argument("files", nargs="+", help="One or more .py or .js files to index")
    parser.add_argument("--grep", default="", help="Optional case-insensitive substring filter on symbol name")
    parser.add_argument("--min-lines", type=int, default=1, help="Only show entries with at least N lines")
    args = parser.parse_args(argv)

    needle = args.grep.lower().strip()
    for f_arg in args.files:
        p = Path(f_arg)
        if not p.is_file():
            print(f"[error] file not found: {f_arg}", file=sys.stderr)
            return 1
        if p.suffix == ".py":
            rows = _index_python(p)
        elif p.suffix in (".js", ".mjs", ".cjs"):
            rows = _index_js(p)
        else:
            print(f"[skip] unsupported extension: {p.name}", file=sys.stderr)
            continue
        total_lines = len(p.read_text(encoding="utf-8", errors="replace").splitlines())
        print(f"=== {f_arg} ({total_lines} lines) ===")
        for name, start, end, toks in rows:
            span = end - start + 1
            if span < args.min_lines and not name.startswith("[SECTION]"):
                continue
            if needle and needle not in name.lower():
                continue
            if name.startswith("[SECTION]"):
                print(f"  L{start:<5d}           {name}")
            else:
                print(f"  L{start:<5d}-L{end:<5d}  ({span:4d}L, ~{toks:5d} tok)  {name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
