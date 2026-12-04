"""Universal Ctags runner + docstring / leading-comment extraction."""

from __future__ import annotations

import functools
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

# ctags kinds we index as symbols (kind -> normalized kind)
KIND_MAP = {
    "class": "class",
    "function": "function",
    "method": "method",
    "member": "method",
    "interface": "interface",
    "struct": "struct",
    "enum": "enum",
    "trait": "trait",
    "implementation": "impl",
    "module": "module",
    "namespace": "namespace",
    "typedef": "type",
    "type": "type",
    "alias": "type",
    "singletonMethod": "method",
    "constructor": "method",
    "func": "function",
    "subroutine": "function",
}
# JS/TS arrow functions show up as constant/variable/property
_CALLABLE_VALUE_KINDS = {"constant", "variable", "property", "field"}
_ARROW_RE = re.compile(r"=\s*(async\s+)?(\([^)]*\)|[A-Za-z_$][\w$]*)\s*(:\s*[^=]+)?=>|=\s*(async\s+)?function\b")

# import statements / aliases (`import typing as t`, `import { a as b }`) are references, not definitions
_IMPORT_RE = re.compile(r"^\s*(import|from)\s")

MAX_DESCRIPTION = 600
MAX_SIGNATURE = 240


@dataclass
class ParsedSymbol:
    name: str
    kind: str
    language: str
    start_line: int
    end_line: int
    signature: str = ""
    scope: str = ""
    description: str = ""

    @property
    def qualified_name(self) -> str:
        return f"{self.scope}.{self.name}" if self.scope else self.name

    def embedding_text(self, body: str = "", calls: list[str] | None = None) -> str:
        """Name + signature + docstring, then what the code does: the names it calls and a whitespace-collapsed
        excerpt of its body (so undocumented or badly named code is still found by what it does)."""
        parts = [f"{self.kind} {self.qualified_name}{self.signature}"]
        if self.description:
            parts.append(self.description)
        if calls:
            parts.append("calls: " + " ".join(calls[:40]))
        if body:
            parts.append(body)
        return "\n".join(parts).strip()


@dataclass
class ParsedFile:
    language: str | None
    symbols: list[ParsedSymbol] = field(default_factory=list)


class CtagsNotFound(RuntimeError):
    pass


@functools.lru_cache(maxsize=None)
def find_ctags(explicit: str | None = None) -> str:
    """Return a Universal Ctags binary (macOS ships BSD ctags first on PATH)."""
    candidates = [explicit, os.environ.get("ORG_CODE_GRAPH_CTAGS"), shutil.which("ctags"),
                  shutil.which("universal-ctags"), "/opt/homebrew/bin/ctags", "/usr/local/bin/ctags"]
    for c in candidates:
        if not c or not Path(c).exists():
            continue
        try:
            out = subprocess.run([c, "--version"], capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        if "Universal Ctags" in out:
            return c
    raise CtagsNotFound("Universal Ctags not found (brew install universal-ctags / apt install universal-ctags)")


def parse_files(files: list[tuple[str, bytes]], ctags: str | None = None) -> list[ParsedFile]:
    """Parse many files in one ctags invocation.

    ``files`` is a list of ``(path_or_filename, content)``; results keep input order.
    """
    if not files:
        return []
    binary = find_ctags(ctags)
    with tempfile.TemporaryDirectory(prefix="org-code-graph-ctags-") as tmp:
        rel_paths: list[str] = []
        for i, (name, content) in enumerate(files):
            rel = f"{i}/{PurePosixPath(name).name or 'file'}"
            target = Path(tmp, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            rel_paths.append(rel)
        list_file = Path(tmp, "_files.txt")
        list_file.write_text("\n".join(rel_paths))
        proc = subprocess.run(
            [binary, "--output-format=json", "--fields=+nKSzeEl", "--extras=-F",
             "-f", "-", "-L", str(list_file)],
            cwd=tmp, capture_output=True, timeout=600,
        )
        tags_by_path: dict[str, list[dict]] = {}
        for line in proc.stdout.decode("utf-8", "replace").splitlines():
            try:
                tag = json.loads(line)
            except json.JSONDecodeError:
                continue
            if tag.get("_type") == "tag":
                tags_by_path.setdefault(tag["path"], []).append(tag)
        langs = _detect_languages(binary, tmp, list_file)

    results = []
    for rel, (_, content) in zip(rel_paths, files):
        tags = tags_by_path.get(rel, [])
        language = langs.get(rel) or (tags[0].get("language") if tags else None)
        lines = content.decode("utf-8", "replace").splitlines()
        symbols = _build_symbols(tags, lines)
        if language == "C#":
            from org_code_graph.parsing.supplement import supplement_csharp

            symbols = supplement_csharp(content, symbols, lines)
        results.append(ParsedFile(language=language, symbols=symbols))
    return results


def parse_file(name: str, content: bytes, ctags: str | None = None) -> ParsedFile:
    return parse_files([(name, content)], ctags)[0]


def _detect_languages(binary: str, cwd: str, list_file: Path) -> dict[str, str]:
    """Map each file to the ctags language, even files with no tags."""
    proc = subprocess.run([binary, "--print-language", "-L", str(list_file)],
                          cwd=cwd, capture_output=True, text=True, timeout=120)
    out: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        path, _, lang = line.rpartition(": ")
        if path and lang and lang != "NONE":
            out[path] = lang
    return out


def is_import_tag(tag: dict) -> bool:
    """True for tags that name an import or alias rather than define something (any language)."""
    if tag.get("nameref"):
        return True
    roles = tag.get("roles")
    if roles and roles != "def":
        return True
    return bool(_IMPORT_RE.match(_pattern_text(tag.get("pattern", ""))))


def _build_symbols(tags: list[dict], lines: list[str]) -> list[ParsedSymbol]:
    symbols: list[ParsedSymbol] = []
    tags = [t for t in tags if not is_import_tag(t)]
    for tag in sorted(tags, key=lambda t: t.get("line", 0)):
        raw_kind = tag.get("kind", "")
        pattern = _pattern_text(tag.get("pattern", ""))
        kind = KIND_MAP.get(raw_kind)
        if kind is None and raw_kind in _CALLABLE_VALUE_KINDS and _ARROW_RE.search(pattern):
            kind = "method" if tag.get("scope") else "function"
        if kind is None:
            continue
        if kind == "function" and tag.get("scopeKind") in {"class", "struct", "interface"}:
            kind = "method"
        start = int(tag.get("line", 1))
        end = int(tag["end"]) if "end" in tag else _infer_end(tags, tag, start, len(lines))
        signature = tag.get("signature") or ""
        if not signature and kind in {"function", "method"}:
            signature = _signature_from_pattern(pattern, tag["name"])
        if tag.get("typeref", "").startswith("typename:") and signature:
            signature = f"{signature} -> {tag['typeref'][9:]}"
        symbols.append(ParsedSymbol(
            name=tag["name"], kind=kind, language=tag.get("language", ""),
            start_line=start, end_line=max(end, start),
            signature=signature[:MAX_SIGNATURE], scope=tag.get("scope", "") or "",
            description=extract_description(lines, start, max(end, start), tag.get("language", "")),
        ))
    return symbols


def _infer_end(tags: list[dict], tag: dict, start: int, n_lines: int) -> int:
    """Without ctags ``end``: up to the line before the next non-nested tag (or EOF)."""
    qual = f"{tag['scope']}.{tag['name']}" if tag.get("scope") else tag["name"]
    nxt = [t.get("line", 0) for t in tags
           if t.get("line", 0) > start and not (t.get("scope") or "").startswith(qual)]
    end = (min(nxt) - 1) if nxt else n_lines
    return max(start, end)


def _pattern_text(pattern: str) -> str:
    p = pattern
    if p.startswith("/^"):
        p = p[2:]
    if p.endswith("$/"):
        p = p[:-2]
    return p.replace("\\/", "/").strip()


def _signature_from_pattern(pattern: str, name: str) -> str:
    idx = pattern.find(name)
    if idx < 0:
        return ""
    rest = pattern[idx + len(name):]
    m = re.match(r"\s*(=\s*(async\s+)?)?(\(.*?\))", rest)
    return m.group(3) if m else ""


# -- descriptions ----------------------------------------------------------------
_COMMENT_PREFIXES = ("///", "//!", "//", "#", "--", ";;")


def extract_description(lines: list[str], start: int, end: int, language: str) -> str:
    """Docstring (Python-style) or the comment block right above the definition."""
    doc = ""
    if language == "Python":
        doc = _python_docstring(lines, start, end)
    if not doc:
        doc = _leading_comment(lines, start)
    doc = re.sub(r"\s+", " ", doc).strip()
    return doc[:MAX_DESCRIPTION]


def _python_docstring(lines: list[str], start: int, end: int) -> str:
    # find the end of the (possibly multi-line) def/class header
    i = start - 1
    limit = min(len(lines), max(end, start) + 1, start + 20)
    while i < limit and not lines[i].rstrip().endswith(":"):
        i += 1
    i += 1
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i >= len(lines):
        return ""
    first = lines[i].strip()
    m = re.match(r'^[rubfRUBF]*("""|\'\'\'|"|\')', first)
    if not m:
        return ""
    quote = m.group(1)
    body = first[m.end():]
    if quote in body:
        return body[: body.index(quote)]
    collected = [body]
    for j in range(i + 1, min(len(lines), i + 60)):
        if quote in lines[j]:
            collected.append(lines[j][: lines[j].index(quote)])
            break
        collected.append(lines[j])
    return "\n".join(collected)


def _leading_comment(lines: list[str], start: int) -> str:
    i = start - 2  # line above the definition (0-based)
    # skip decorators / annotations
    while i >= 0 and lines[i].strip().startswith("@"):
        i -= 1
    if i < 0:
        return ""
    stripped = lines[i].strip()
    collected: list[str] = []
    if stripped.endswith("*/"):
        while i >= 0:
            text = lines[i].strip()
            collected.append(text)
            if text.startswith("/*"):
                break
            i -= 1
        collected.reverse()
        cleaned = []
        for text in collected:
            text = re.sub(r"^/\*+!?", "", text)
            text = re.sub(r"\*+/$", "", text)
            text = re.sub(r"^\*\s?", "", text.strip())
            cleaned.append(text)
        return "\n".join(t for t in cleaned if t)
    while i >= 0:
        text = lines[i].strip()
        prefix = next((p for p in _COMMENT_PREFIXES if text.startswith(p)), None)
        if prefix is None or text.startswith("#!") or text.startswith("#include"):
            break
        collected.append(text[len(prefix):].strip())
        i -= 1
    collected.reverse()
    return "\n".join(t for t in collected if t)
