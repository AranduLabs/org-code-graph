"""HTTP contracts: which symbols expose an endpoint (server routes) and which call one (clients).

Endpoints are the bridges between repositories: a React hook in the front-end calling ``GET /api/courses/{id}``
and the ASP.NET / FastAPI / Express handler exposing it live in different repos and share no call names, but they
share the route. Each symbol gets ``exposes`` / ``consumes`` lists of endpoint keys (``"GET /api/courses/{}"``);
the indexer links them to global ``(:Endpoint {key})`` nodes and queries match consumers to exposers at query time
(see :func:`paths_match`: a client calling ``/courses/{}`` through a base URL matches a server's
``/api/courses/{}``).

Regex heuristics, deliberately conservative. Recognized:

* servers: Flask/FastAPI/Bottle decorators (``@app.get("/x")``, ``@bp.route("/x", methods=[...])``),
  Spring (``@GetMapping``, ``@RequestMapping`` on class + method), NestJS (``@Controller('x')`` + ``@Get(':id')``),
  ASP.NET (``[Route("api/[controller]")]`` + ``[HttpGet("{id}")]``, minimal APIs ``app.MapGet("/x", ...)``),
  Express/Koa/Fastify/Hono/gin/echo/chi registrations (``router.get('/x', h)``, ``r.GET("/x", h)``,
  ``http.HandleFunc("/x", h)``), attributed to the named handler when it is defined in the file, else to the
  enclosing symbol.
* clients: ``fetch(url, {method})``, axios / ky / got / requests / httpx / HttpClient style
  ``<client>.get("/x")``, ``GetAsync("x")`` / ``PostAsJsonAsync("x")`` and ``@hey-api/openapi-ts`` /
  openapi-fetch generated clients (``client.get({ url: '/api/x/{id}' })``, ``GET("/api/x")``).

Paths are normalized: scheme/host, query string and a leading base-URL placeholder are dropped, parameters
(``{id}``, ``:id``, ``<int:id>``, ``${id}``, ``[id]``) become ``{}``, case is lowered.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Iterable, Sequence
from typing import Any

METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
ANY = "ANY"
_VERBS = "get|post|put|patch|delete|head|options"

# --- normalization ------------------------------------------------------------------
_SCHEME_HOST = re.compile(r"^[a-z][a-z0-9+.-]*://[^/]*", re.IGNORECASE)
_PARAM_SEG = re.compile(r"^(\{[^}]*\}|:[\w-]+\??|<[^>]*>|\$\{[^}]*\}|\[[^\]]*\]|\*\*?|%s|%d|\{\})$")
_INLINE_PARAM = re.compile(r"\$\{[^}]*\}|\{[^}]*\}|<[^>]*>")
_FILE_EXT = re.compile(r"\.(json|html?|css|js|mjs|ts|tsx|png|jpe?g|svg|ico|txt|xml|map|md|ya?ml|woff2?)$", re.IGNORECASE)


def normalize_path(raw: str, server: bool = False) -> str | None:
    """``"https://api.x.com/v1/Courses/{courseId}?x=1"`` -> ``"/v1/courses/{}"``; None if it is not a route.

    ``server``: a route declared by a server (decorator, attribute, registration) may be parameters only
    (``@router.get("/{id}")`` behind a prefix); client literals need a literal segment to count as a URL.
    """
    p = raw.strip().strip("'\"`")
    if not p or any(c.isspace() for c in p):
        return None
    p = _SCHEME_HOST.sub("", p)
    p = p.split("?", 1)[0].split("#", 1)[0]
    if p.startswith("~/"):
        p = p[1:]
    segs = []
    for seg in p.split("/"):
        if not seg:
            continue
        if _PARAM_SEG.match(seg):
            segs.append("{}")
            continue
        seg = _INLINE_PARAM.sub("{}", seg)  # "user-${id}" -> "user-{}"
        segs.append(seg.lower())
    # a leading placeholder is a base URL variable: `${API_URL}/courses`, f"{BASE}/x"
    if not server and segs and segs[0] == "{}" and raw.strip().lstrip("'\"`").startswith(("${", "{")):
        segs.pop(0)
    if not segs:
        return "/" if p.startswith("/") else None
    if _FILE_EXT.search(segs[-1]):
        return None
    if not server and not any(any(ch.isalpha() for ch in s) for s in segs if s != "{}"):
        return None
    return "/" + "/".join(segs)


def endpoint_key(method: str | None, path: str) -> str:
    m = (method or ANY).upper()
    return f"{m if m in METHODS else ANY} {path}"


def split_key(key: str) -> tuple[str, str]:
    method, _, path = key.partition(" ")
    return method, path


def join_paths(prefix: str | None, path: str | None) -> str:
    a = (prefix or "").strip().strip("/")
    b = (path or "").strip()
    if b.startswith(("/", "~/")) and a and not b.startswith("~/"):
        # Spring/Nest/Flask: method paths are relative even with a leading slash
        b = b.lstrip("/")
    elif b.startswith("~/"):
        return b[1:]
    b = b.strip("/")
    return "/" + "/".join(x for x in (a, b) if x)


def paths_match(a: str, b: str) -> int:
    """Match strength between two normalized paths (0 = no match).

    3: identical; 2: equal modulo parameters (``{}`` matches a literal segment); 1: one is a segment-suffix of
    the other (a client behind a base URL: ``/courses/{}`` vs ``/api/courses/{}``) with at least one literal
    segment in common.
    """
    if a == b:
        return 3
    sa, sb = a.strip("/").split("/"), b.strip("/").split("/")

    def seg_eq(x: str, y: str) -> bool:
        return x == y or x == "{}" or y == "{}"

    if len(sa) == len(sb):
        if all(seg_eq(x, y) for x, y in zip(sa, sb)) and any(x == y and x != "{}" for x, y in zip(sa, sb)):
            return 2
        return 0
    short, long_ = (sa, sb) if len(sa) < len(sb) else (sb, sa)
    tail = long_[-len(short):]
    literal = sum(1 for x, y in zip(short, tail) if x == y and x != "{}")
    if literal >= 1 and all(seg_eq(x, y) for x, y in zip(short, tail)) and len(short) >= 2 - (literal >= 2):
        return 1
    return 0


def keys_match(consumer: str, exposer: str) -> int:
    mc, pc = split_key(consumer)
    me, pe = split_key(exposer)
    if mc != me and ANY not in (mc, me):
        return 0
    return paths_match(pc, pe)


# --- extraction ------------------------------------------------------------------------
_STR = r"""[rbfu]?(?:"([^"\n]*)"|'([^'\n]*)'|`([^`\n]*)`)"""

# decorators / attributes (attached to the next definition)
_PY_DECORATOR = re.compile(rf"@([\w.]*)\.(route|{_VERBS}|api_route|websocket)\s*\(\s*{_STR}", re.IGNORECASE)
# FastAPI `router = APIRouter(prefix="/x")`, Flask `bp = Blueprint("x", __name__, url_prefix="/x")`
_ROUTER_PREFIX = re.compile(r"\b([A-Za-z_]\w*)\s*=\s*(?:\w+\.)?(?:APIRouter|Blueprint)\s*\(([^)]*)\)", re.DOTALL)
_PREFIX_ARG = re.compile(r"""(?:url_)?prefix\s*=\s*[rf]?["']([^"']*)["']""")
_PY_METHODS = re.compile(r"methods\s*=\s*[\[(]([^\])]*)[\])]")
_SPRING = re.compile(r"@(Get|Post|Put|Patch|Delete|Request)Mapping\b(?:\s*\(\s*(?:(?:value|path)\s*=\s*)?\{?\s*"
                     r"(?:\"([^\"]*)\")?[^)]*\))?")
_SPRING_METHOD = re.compile(r"RequestMethod\.(\w+)")
_NEST = re.compile(rf"@(Get|Post|Put|Patch|Delete|Head|Options|All)\s*\(\s*(?:{_STR})?\s*\)")
_NEST_CONTROLLER = re.compile(rf"@Controller\s*\(\s*(?:{_STR})?")
_ASP_VERB = re.compile(r"\[\s*(?:[\w.]*\.)?Http(Get|Post|Put|Patch|Delete|Head|Options)\s*(?:\(\s*(?:template\s*:\s*)?"
                       r"\"([^\"]*)\"[^)]*\))?")
_ASP_ROUTE = re.compile(r"\[\s*(?:[\w.]*\.)?Route\s*\(\s*\"([^\"]*)\"")

# route registrations (statements)
_REGISTER = re.compile(
    rf"(?<![\w$])([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)\s*\.\s*"
    rf"({_VERBS}|GET|POST|PUT|PATCH|DELETE|Get|Post|Put|Patch|Delete|all|any|"
    rf"Map(?:Get|Post|Put|Patch|Delete|Methods)|HandleFunc|Handle|route|add_url_rule|add_route)\s*"
    rf"(?:<[^()\n]*?>)?\s*\(\s*(?:[\w.]+\s*\+\s*)?{_STR}\s*(?:,\s*([A-Za-z_$][\w$.]*))?")
# server receivers: by suffix (userRouter, authRoutes, apiRouter, adminApp); single letters (gin/echo/chi `r`, `e`,
# `g`) only count with a handler argument, since `r = requests.Session(); r.get(...)` is a client
_SERVER_RECEIVER = re.compile(r"(router|routes?|app|server|srv|mux|engine|group|grp|fastify|hono|koa|bp|blueprint|"
                              r"endpoints?|^v\d+)$", re.IGNORECASE)
_SHORT_SERVER = re.compile(r"^(r|e|g)$")
_CLIENT_RECEIVER = re.compile(r"(axios|https?|client|fetcher|requests?|httpx|session|^ky$|^got$|superagent|"
                              r"instance|^api$|\$http|_http|webclient|resttemplate|backend)$", re.IGNORECASE)
_GO_HANDLE_RECEIVER = re.compile(r"^(http|mux|router|r|m|sm|serveMux|\w*[mM]ux|\w*[rR]outer)$")

# client calls
_FETCH = re.compile(rf"(?<![\w$.])(?:fetch|useFetch|\$fetch|ofetch)\s*(?:<[^()\n]*?>)?\s*\(\s*(?:[\w.]+\s*\+\s*)?{_STR}")
_OPTION_METHOD = re.compile(r"""method\s*:\s*['"`](\w+)['"`]""", re.IGNORECASE)
_GENERATED = re.compile(rf"\.\s*({_VERBS})\s*(?:<[^()]*?>)?\s*\(\s*\{{[^()]{{0,400}}?\burl\s*:\s*{_STR}", re.IGNORECASE | re.DOTALL)
_OPENAPI_FETCH = re.compile(rf"(?<![\w$.])(GET|POST|PUT|PATCH|DELETE)\s*\(\s*{_STR}")
_DOTNET_CLIENT = re.compile(rf"([\w$]+)\s*\.\s*(Get|Post|Put|Patch|Delete)(?:Async|AsJsonAsync|FromJsonAsync|StringAsync|"
                            rf"StreamAsync|ByteArrayAsync)\s*(?:<[^()\n]*?>)?\s*\(\s*(?:\$|@)?{_STR}")
_AXIOS_CONFIG = re.compile(rf"(?<![\w$])axios\s*\(\s*\{{[^()]{{0,300}}?\burl\s*:\s*{_STR}", re.DOTALL)


def _s(m: re.Match, first: int) -> str | None:
    """The string literal captured by the 3 alternatives of ``_STR`` starting at group ``first``."""
    for i in range(first, first + 3):
        if m.group(i) is not None:
            return m.group(i)
    return None


class _Lines:
    def __init__(self, text: str):
        self.starts = [0]
        for i, ch in enumerate(text):
            if ch == "\n":
                self.starts.append(i + 1)

    def line(self, offset: int) -> int:
        return bisect_right(self.starts, offset)  # 1-based


def _innermost(symbols: Sequence[Any], line: int) -> int | None:
    best, span = None, None
    for i, s in enumerate(symbols):
        if s.start_line <= line <= (s.end_line or s.start_line):
            sp = (s.end_line or s.start_line) - s.start_line
            if span is None or sp < span:
                best, span = i, sp
    return best


def _decorated(symbols: Sequence[Any], line: int, lines: list[str]) -> int | None:
    """The definition a decorator/attribute on ``line`` belongs to: the first symbol starting after it with
    only decorators, attributes, comments or blank lines in between (at most 12 lines)."""
    cands = sorted((s.start_line, i) for i, s in enumerate(symbols) if line < s.start_line <= line + 12)
    for start, i in cands:
        between = lines[line:start - 1]
        if all(not ln.strip() or ln.strip().startswith(("@", "[", "#", "//", "*", "/*", ")", "]")) or
               ln.strip().endswith((")", "]", ",")) for ln in between):
            return i
        break
    return None


def _class_prefixes(symbols: Sequence[Any], lines: list[str], text: str, index: _Lines) -> dict[int, str]:
    """Route prefix of controller classes: ASP.NET ``[Route]``, Spring ``@RequestMapping``, Nest ``@Controller``."""
    prefixes: dict[int, str] = {}
    for rx, grp in ((_ASP_ROUTE, 1), (_NEST_CONTROLLER, 1), (_SPRING, 2)):
        for m in rx.finditer(text):
            if rx is _SPRING and m.group(1) != "Request":
                continue
            i = _decorated(symbols, index.line(m.start()), lines)
            if i is None or symbols[i].kind not in {"class", "struct", "interface"}:
                continue
            raw = _s(m, grp) if rx is _NEST_CONTROLLER else m.group(grp)
            if raw is None:
                continue
            name = symbols[i].name
            raw = raw.replace("[controller]", re.sub(r"Controller$", "", name)).replace("[Controller]", name)
            prefixes.setdefault(i, raw)
    return prefixes


def extract_endpoints(content: bytes | str, language: str | None, symbols: Sequence[Any]) -> list[dict[str, list[str]]]:
    """For each symbol (same order): ``{"exposes": [keys], "consumes": [keys]}`` (empty dicts when none)."""
    text = content.decode("utf-8", "replace") if isinstance(content, bytes) else content
    out: list[dict[str, list[str]]] = [{} for _ in symbols]
    if not symbols or not text:
        return out
    lines = text.splitlines()
    index = _Lines(text)
    prefixes = _class_prefixes(symbols, lines, text, index)
    router_prefix: dict[str, str] = {}
    for m in _ROUTER_PREFIX.finditer(text):
        pm = _PREFIX_ARG.search(m.group(2))
        if pm:
            router_prefix[m.group(1)] = pm.group(1)
    by_name: dict[str, int] = {}
    for i, s in enumerate(symbols):
        by_name.setdefault(s.name, i)

    def add(i: int | None, kind: str, method: str | None, path: str | None) -> None:
        if i is None or path is None:
            return
        norm = normalize_path(path, server=kind == "exposes")
        if norm is None:
            return
        key = endpoint_key(method, norm)
        lst = out[i].setdefault(kind, [])
        if key not in lst:
            lst.append(key)

    def owner_prefix(i: int) -> str:
        scope = getattr(symbols[i], "scope", "") or ""
        for j, pre in prefixes.items():
            if symbols[j].name == scope.split(".")[-1] or symbols[j].qualified_name == scope:
                return pre
        return ""

    def action(path: str, i: int) -> str:
        return path.replace("[action]", symbols[i].name)

    # -- decorators / attributes on definitions ---------------------------------------------------
    for m in _PY_DECORATOR.finditer(text):
        i = _decorated(symbols, index.line(m.start()), lines)
        if i is None:
            continue
        receiver, verb = m.group(1), m.group(2).lower()
        if verb in ("route", "api_route"):
            tail = text[m.end(): m.end() + 300].split("\n@", 1)[0]
            mm = _PY_METHODS.search(tail.split(")\n", 1)[0])
            methods = re.findall(r"\w+", mm.group(1)) if mm else ["GET"]
        elif verb == "websocket":
            methods = [ANY]
        else:
            methods = [verb]
        prefix = router_prefix.get(receiver.split(".")[-1]) or owner_prefix(i)
        for meth in methods:
            add(i, "exposes", meth, join_paths(prefix, _s(m, 3)))
    for m in _SPRING.finditer(text):
        i = _decorated(symbols, index.line(m.start()), lines)
        if i is None or symbols[i].kind in {"class", "struct", "interface"}:
            continue
        verb = m.group(1)
        if verb == "Request":
            mm = _SPRING_METHOD.search(m.group(0))
            verb = mm.group(1) if mm else ANY
        add(i, "exposes", verb, join_paths(owner_prefix(i), m.group(2) or ""))
    for m in _NEST.finditer(text):
        i = _decorated(symbols, index.line(m.start()), lines)
        if i is None or symbols[i].kind in {"class", "struct", "interface"}:
            continue
        verb = m.group(1)
        add(i, "exposes", ANY if verb == "All" else verb, join_paths(owner_prefix(i), _s(m, 2) or ""))
    method_routes: dict[int, str] = {}
    for m in _ASP_ROUTE.finditer(text):
        i = _decorated(symbols, index.line(m.start()), lines)
        if i is not None and symbols[i].kind not in {"class", "struct", "interface"}:
            method_routes.setdefault(i, m.group(1))
    asp_verbs: set[int] = set()
    for m in _ASP_VERB.finditer(text):
        i = _decorated(symbols, index.line(m.start()), lines)
        if i is None or symbols[i].kind in {"class", "struct", "interface"}:
            continue
        asp_verbs.add(i)
        sub = m.group(2) if m.group(2) is not None else method_routes.get(i, "")
        add(i, "exposes", m.group(1), action(join_paths(owner_prefix(i), sub), i))
    for i, route in method_routes.items():
        if i not in asp_verbs:
            add(i, "exposes", ANY, action(join_paths(owner_prefix(i), route), i))

    # -- route registrations ------------------------------------------------------------------
    for m in _REGISTER.finditer(text):
        receiver, verb, handler = m.group(1), m.group(2), m.group(6)
        path = _s(m, 3)
        line = index.line(m.start())
        lower = verb.lower()
        last = receiver.split(".")[-1]
        if text[max(0, m.start() - 1): m.start()] == "@" or not path or not path.startswith(("/", "{", ":")):
            continue  # decorators are handled above; a route starts with "/"
        if lower.startswith("map"):
            method = verb[3:] if verb != "MapMethods" else ANY
        elif lower in ("handlefunc", "handle"):
            if not _GO_HANDLE_RECEIVER.search(last):
                continue
            method = ANY
        else:
            method = ANY if lower in ("all", "any", "route", "add_url_rule", "add_route") else verb
            server = _SERVER_RECEIVER.search(last) or (_SHORT_SERVER.match(last) and handler)
            if not server:
                continue  # axios.get / requests.get / this.http.get are clients, handled below
        target = by_name.get(handler.split(".")[-1]) if handler else None
        if target is None:
            target = _innermost(symbols, line)
        add(target, "exposes", method, path)

    # -- client calls ---------------------------------------------------------------------------
    def window(m: re.Match, size: int = 400) -> str:
        return text[m.end(): m.end() + size]

    for m in _FETCH.finditer(text):
        mm = _OPTION_METHOD.search(window(m).split(";", 1)[0])
        add(_innermost(symbols, index.line(m.start())), "consumes", mm.group(1) if mm else "GET", _s(m, 1))
    for m in _AXIOS_CONFIG.finditer(text):
        mm = _OPTION_METHOD.search(m.group(0) + window(m, 200))
        add(_innermost(symbols, index.line(m.start())), "consumes", mm.group(1) if mm else "GET", _s(m, 1))
    for m in _GENERATED.finditer(text):
        add(_innermost(symbols, index.line(m.start())), "consumes", m.group(1), _s(m, 2))
    for m in _OPENAPI_FETCH.finditer(text):
        path = _s(m, 2)
        if path and path.startswith("/"):
            add(_innermost(symbols, index.line(m.start())), "consumes", m.group(1), path)
    for m in _DOTNET_CLIENT.finditer(text):
        path = _s(m, 3)
        # caches, repositories and settings readers also have GetAsync("key"): need an HTTP client or a URL
        if path and ("/" in path or re.search(r"http|client", m.group(1), re.IGNORECASE)):
            add(_innermost(symbols, index.line(m.start())), "consumes", m.group(2), path)
    for m in _REGISTER.finditer(text):
        receiver, verb = m.group(1), m.group(2)
        last = receiver.split(".")[-1]
        if verb.lower() not in _VERBS.split("|") or text[max(0, m.start() - 1): m.start()] == "@":
            continue
        if _CLIENT_RECEIVER.search(last) and not _SERVER_RECEIVER.search(last):
            path = _s(m, 3)
            if path and "/" in path:
                add(_innermost(symbols, index.line(m.start())), "consumes", verb, path)
    return out


def endpoint_rows(keys: Iterable[str]) -> list[dict[str, str]]:
    rows = []
    for k in sorted(set(keys)):
        method, path = split_key(k)
        rows.append({"key": k, "method": method, "path": path})
    return rows
