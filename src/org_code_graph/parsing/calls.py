"""Call extraction with tree-sitter: which names each symbol calls.

ctags gives definitions only. Here every call site of a file (``f()``, ``obj.m()``, ``pkg.Func()``,
``new Foo()``) is reduced to the callee's simple name (the last identifier of the called expression) and
attributed to the innermost enclosing symbol by line range. Names are resolved to definitions at query
time (see ``db.queries.trace_calls``), because symbols are shared by blob across branches and repositories.

Recursion is kept (a function calling itself lists its own name). No builtin filtering: unresolved names
(stdlib, third party, builtins) show up as ``external`` at query time.

Grammars come from ``tree-sitter-language-pack``, which downloads them on first use. When a grammar is not
available (offline, unsupported language) call extraction is skipped for that file: the sync never fails.
"""

from __future__ import annotations

import logging
from typing import Iterable, Protocol

log = logging.getLogger(__name__)

MAX_CALLS = 200
DOWNLOAD_TIMEOUT_S = 20.0

# ctags language name -> tree-sitter grammar name
CTAGS_TO_GRAMMAR = {
    "Python": "python",
    "JavaScript": "javascript",
    "TypeScript": "typescript",
    "Go": "go",
    "Java": "java",
    "Rust": "rust",
    "Ruby": "ruby",
    "PHP": "php",
    "Kotlin": "kotlin",
    "C": "c",
    "C++": "cpp",
    "C#": "csharp",
}
GRAMMARS = sorted(set(CTAGS_TO_GRAMMAR.values()) | {"tsx"})

_JS = {"call_expression": "function", "new_expression": "constructor"}
# grammar -> {call node type: field holding the called expression (None: first named child)}
CALL_NODES: dict[str, dict[str, str | None]] = {
    "python": {"call": "function"},
    "javascript": _JS,
    "typescript": _JS,
    "tsx": _JS,
    "go": {"call_expression": "function", "type_conversion_expression": "type"},  # pkg.Func[T](x)
    "java": {"method_invocation": "name", "object_creation_expression": "type"},
    "rust": {"call_expression": "function", "macro_invocation": "macro"},
    "ruby": {"call": "method"},
    "php": {"function_call_expression": "function", "member_call_expression": "name",
            "nullsafe_member_call_expression": "name", "scoped_call_expression": "name",
            "object_creation_expression": None},
    "kotlin": {"call_expression": None},
    "c": {"call_expression": "function"},
    "cpp": {"call_expression": "function", "new_expression": "type"},
    "csharp": {"invocation_expression": "function", "object_creation_expression": "type"},
}

# leaf node types that name something
_NAME_TYPES = {"identifier", "name", "constant", "simple_identifier", "type_identifier", "field_identifier",
               "property_identifier", "shorthand_property_identifier", "private_property_identifier",
               "constructor", "namespace_identifier", "word"}


class _SymbolLike(Protocol):
    kind: str
    start_line: int
    end_line: int


_FUNCTION_KINDS = {"function", "method"}


def grammar_for(language: str | None, path: str = "") -> str | None:
    """tree-sitter grammar for a ctags language (``.tsx`` files use the tsx grammar)."""
    if path.endswith(".tsx"):
        return "tsx"
    return CTAGS_TO_GRAMMAR.get(language or "")


_parsers: dict[str, object | None] = {}


def _load_parser(grammar: str):
    """A parser from the local grammar cache, downloading the grammar once if missing (may raise)."""
    import tree_sitter_language_pack as tslp
    from tree_sitter import Parser

    try:
        lang = tslp.get_language_cache_only(grammar)
    except Exception:  # noqa: BLE001 - cache miss: try one download with a deadline
        lang = tslp.get_language_with_deadline(grammar, DOWNLOAD_TIMEOUT_S)
    return Parser(lang)


def get_parser(grammar: str):
    """Cached parser per grammar; None (cached too) when the grammar cannot be loaded."""
    if grammar not in _parsers:
        try:
            _parsers[grammar] = _load_parser(grammar)
        except Exception as e:  # noqa: BLE001 - offline / unsupported: skip call extraction
            log.debug("tree-sitter grammar %r unavailable, skipping call extraction: %s", grammar, e)
            _parsers[grammar] = None
    return _parsers[grammar]


def _name_of(node, depth: int = 0) -> str | None:
    """Last identifier of a called expression: ``obj.h`` -> h, ``pkg.Func`` -> Func, ``Foo<T>`` -> Foo."""
    if node is None or depth > 12:
        return None
    if node.type in _NAME_TYPES or (node.named_child_count == 0 and node.type.endswith("identifier")):
        text = node.text.decode("utf-8", "replace")
        return text if text and (text[0].isalpha() or text[0] in "_$") else None
    for field in ("name", "property", "field", "attribute"):
        child = node.child_by_field_name(field)
        if child is not None:
            return _name_of(child, depth + 1)
    if node.type in {"generic_function", "generic_type", "generic_name"}:  # rust / java / c#: Foo<T>
        for child in node.named_children:
            if "argument" not in child.type:
                return _name_of(child, depth + 1)
    named = [c for c in node.named_children
             if "argument" not in c.type and "parameter" not in c.type and c.type != "comment"]
    return _name_of(named[-1], depth + 1) if named else None


def _callee(grammar: str, node, field: str | None) -> str | None:
    target = node.child_by_field_name(field) if field else next(iter(node.named_children), None)
    name = _name_of(target)
    if grammar == "ruby" and name == "new":  # Foo.new -> Foo
        name = _name_of(node.child_by_field_name("receiver")) or name
    if name and name.endswith("!"):
        name = name[:-1]
    return name


def iter_calls(grammar: str, tree) -> Iterable[tuple[int, str]]:
    """(1-based line, callee name) for every call site in the tree."""
    table = CALL_NODES.get(grammar, {})
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type in table:
            name = _callee(grammar, node, table[node.type])
            if name:
                yield node.start_point[0] + 1, name
        stack.extend(node.children)


def extract_calls(content: bytes, language: str | None, symbols: list[_SymbolLike],
                  path: str = "") -> list[list[str]] | None:
    """Callee names per symbol (same order as ``symbols``), or None when calls cannot be extracted.

    Each call is attributed to the innermost symbol whose line range contains the call's first line, and also
    to the functions/methods enclosing a nested function (a closure's calls are part of its outer function, e.g.
    a decorator's inner ``wrapper``); class bodies do not absorb their methods' calls. Calls outside every
    symbol (module level) are dropped. Lists are sorted, distinct, capped at MAX_CALLS.
    """
    grammar = grammar_for(language, path)
    if grammar is None or not symbols:
        return None
    parser = get_parser(grammar)
    if parser is None:
        return None
    try:
        tree = parser.parse(content)
    except Exception as e:  # noqa: BLE001
        log.debug("tree-sitter failed on %s: %s", path, e)
        return None
    # innermost = smallest range; index by line for the (few) symbols of a file
    order = sorted(range(len(symbols)), key=lambda i: (symbols[i].end_line - symbols[i].start_line, -symbols[i].start_line))
    found: list[set[str]] = [set() for _ in symbols]
    owners_of_line: dict[int, list[int]] = {}
    for line, name in iter_calls(grammar, tree):
        if line not in owners_of_line:
            owners_of_line[line] = _owners(symbols, order, line)
        for i in owners_of_line[line]:
            found[i].add(name)
    return [sorted(s)[:MAX_CALLS] for s in found]


def _owners(symbols: list[_SymbolLike], order: list[int], line: int) -> list[int]:
    """Innermost symbol containing ``line``, plus enclosing functions/methods while the chain is functions."""
    chain = [i for i in order if symbols[i].start_line <= line <= symbols[i].end_line]
    owners = chain[:1]
    for inner, outer in zip(chain, chain[1:]):
        if symbols[inner].kind not in _FUNCTION_KINDS or symbols[outer].kind not in _FUNCTION_KINDS:
            break
        owners.append(outer)
    return owners


def download_grammars(names: Iterable[str] | None = None) -> tuple[list[str], list[str]]:
    """Pre-download grammars (default: every grammar used for call extraction). Returns (ok, failed)."""
    import tree_sitter_language_pack as tslp

    ok, failed = [], []
    for name in names or GRAMMARS:
        try:
            tslp.download([name])
            ok.append(name)
        except Exception as e:  # noqa: BLE001
            log.debug("cannot download grammar %s: %s", name, e)
            failed.append(name)
    _parsers.clear()
    return ok, failed


def available_grammars() -> list[str]:
    """Grammars already in the local cache (usable offline)."""
    try:
        import tree_sitter_language_pack as tslp

        cached = set(tslp.downloaded_languages())
    except Exception:  # noqa: BLE001
        return []
    return [g for g in GRAMMARS if g in cached]
