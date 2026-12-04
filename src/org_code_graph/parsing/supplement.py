"""Definitions Universal Ctags misses, recovered with tree-sitter.

Ctags' C# parser drops methods whose parameter lists span several lines with attributes and nullable defaults
(``[FromQuery] Guid? id = null``): typical ASP.NET controller actions. Every missing method is invisible to
search, ``trace_calls`` and the HTTP contract map. For C# the file is also parsed with tree-sitter and methods,
constructors and local functions that ctags did not report are added (same scope naming as ctags: the enclosing
type's qualified name). Without the grammar (offline) nothing is added.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

from org_code_graph.parsing.calls import get_parser

if TYPE_CHECKING:
    from org_code_graph.parsing.ctags import ParsedSymbol

log = logging.getLogger(__name__)

_CS_METHODS = {"method_declaration": "method", "constructor_declaration": "method",
               "local_function_statement": "function"}
_CS_TYPES = {"class_declaration", "struct_declaration", "interface_declaration", "record_declaration",
             "enum_declaration"}
MAX_SIGNATURE = 240


def supplement_csharp(content: bytes, symbols: list[ParsedSymbol], lines: list[str]) -> list[ParsedSymbol]:
    """``symbols`` plus the C# methods ctags missed, sorted by line."""
    from org_code_graph.parsing.ctags import ParsedSymbol, extract_description

    parser = get_parser("csharp")
    if parser is None:
        return symbols
    try:
        tree = parser.parse(content)
    except Exception as e:  # noqa: BLE001
        log.debug("tree-sitter C# failed: %s", e)
        return symbols
    known = {(s.name, s.start_line) for s in symbols}
    types = [s for s in symbols if s.kind in {"class", "struct", "interface", "enum", "type"}]
    added: list[ParsedSymbol] = []
    stack = [(tree.root_node, "")]
    while stack:
        node, enclosing = stack.pop()
        if node.type in _CS_TYPES:
            name = node.child_by_field_name("name")
            if name is not None:
                ident = name.text.decode("utf-8", "replace")
                enclosing = f"{enclosing}.{ident}" if enclosing else ident
        elif node.type in _CS_METHODS:
            name = node.child_by_field_name("name")
            if name is not None:
                start = name.start_point[0] + 1
                ident = name.text.decode("utf-8", "replace")
                if (ident, start) not in known:
                    end = node.end_point[0] + 1
                    scope = _ctags_scope(types, start) or enclosing
                    params = node.child_by_field_name("parameters")
                    sig = re.sub(r"\s+", " ", params.text.decode("utf-8", "replace")) if params is not None else ""
                    added.append(ParsedSymbol(
                        name=ident, kind=_CS_METHODS[node.type] if scope else "function", language="C#",
                        start_line=start, end_line=max(end, start), signature=sig[:MAX_SIGNATURE], scope=scope,
                        description=extract_description(lines, start, end, "C#")))
                    known.add((ident, start))
        stack.extend((c, enclosing) for c in node.named_children)
    if not added:
        return symbols
    return sorted(symbols + added, key=lambda s: (s.start_line, -(s.end_line - s.start_line)))


def _ctags_scope(types: list[ParsedSymbol], line: int) -> str:
    """Qualified name of the innermost type ctags reported around ``line`` (keeps scopes consistent)."""
    inner = [t for t in types if t.start_line <= line <= t.end_line]
    if not inner:
        return ""
    t = min(inner, key=lambda t: t.end_line - t.start_line)
    return t.qualified_name
