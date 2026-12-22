"""
The route table and the start/stop order of the application, read from source.

`extract_routes` starts at backend/main.py, reads every decorator on the `app` object and
follows every `app.include_router(...)` into the file that builds the router (today
backend/scanner/api.py). For each route it records the method, the path, `def` or
`async def`, whether an admin dependency guards it, and two orders:

  source_order         the order a reader meets the decorators, top to bottom
  registration_order   the order the framework registers them, which is the order it
                       matches a request against. The two differ where one handler
                       carries several decorators: decorators apply bottom-up.

The WebSocket route and the mounts are in the same list, because they share that order
(the mount at `/` answers anything no earlier route took).

`extract_lifecycle` reads the lifespan function of the app: the calls before its `yield`
(start) and after it (stop), in order, as the names called. Since step 10 the lifespan hands the
two lists to backend/app/lifecycle.py (`lifecycle.start_all(...)` / `lifecycle.stop_all(...)`);
such a call is replaced by the statements of the production list there (`start_production`,
`stop_production`), read with the services parameter left out of the names, so the golden reads
as it did when the lists stood in backend/main.py.

Nothing is imported and nothing is run.
"""
from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple

from .common import (
    ENTRY_MODULE, REPO_ROOT, ContractError, FunctionNode, const_str, dotted, keyword, last_segment, parse, rel,
    statements,
)

HTTP_METHODS = ("get", "post", "put", "patch", "delete", "head", "options", "trace")
ADMIN_DEPENDENCY = "require_admin"        # the name of the admin guard in the product
UNSUPPORTED_CALLS = ("add_api_route", "add_api_websocket_route", "add_route", "add_websocket_route",
                     "add_exception_handler", "add_event_handler")
UNSUPPORTED_DECORATORS = ("on_event", "route", "websocket_route")


# ── imports of a module, resolved to files of this repository ─────

class _Module:
    def __init__(self, root: Path, path: Path):
        self.root, self.path, self.tree = root, path, parse(path)
        self.defs: Dict[str, ast.AST] = {}
        self.imports: Dict[str, Tuple[str, Optional[str]]] = {}      # local name -> (module, name in it or None)
        package = list(path.relative_to(root).with_suffix("").parts[:-1])
        for stmt in statements(self.tree.body):
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self.defs[stmt.name] = stmt
            elif isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        self.defs[target.id] = stmt
            elif isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    if alias.asname:
                        self.imports[alias.asname] = (alias.name, None)
                    else:
                        self.imports[alias.name.split(".")[0]] = (alias.name.split(".")[0], None)
            elif isinstance(stmt, ast.ImportFrom):
                base = package[:len(package) - (stmt.level - 1)] if stmt.level else []
                module = ".".join(base + ([stmt.module] if stmt.module else []))
                for alias in stmt.names:
                    self.imports[alias.asname or alias.name] = (module, alias.name)

    def admin_names(self) -> Set[str]:
        """The names that mean the admin guard in this file (its definition, or an import of it under any name)."""
        names = {ADMIN_DEPENDENCY} if ADMIN_DEPENDENCY in self.defs else set()
        names |= {local for local, (_module, original) in self.imports.items() if original == ADMIN_DEPENDENCY}
        return names


class _Resolver:
    def __init__(self, root: Path):
        self.root = root
        self._modules: Dict[Path, _Module] = {}

    def module(self, path: Path) -> _Module:
        if path not in self._modules:
            self._modules[path] = _Module(self.root, path)
        return self._modules[path]

    def module_file(self, name: str) -> Optional[Path]:
        base = self.root.joinpath(*name.split("."))
        for candidate in (base.with_suffix(".py"), base / "__init__.py"):
            if candidate.is_file():
                return candidate
        return None

    def symbol(self, module: _Module, name: str, depth: int = 0) -> Optional[Tuple[_Module, ast.AST]]:
        """Where `name`, as seen in `module`, is defined: follows `from x import name` through re-exports."""
        if depth > 8:
            raise ContractError(f"import chain too long while looking for {name}")
        if name in module.defs:
            return module, module.defs[name]
        if name in module.imports:
            source, original = module.imports[name]
            path = self.module_file(source)
            if path is not None and original is not None:
                found = self.symbol(self.module(path), original, depth + 1)
                if found is None and path.name == "__init__.py":
                    found = self._in_package(path.parent, original)
                return found
        return None

    def _in_package(self, package: Path, name: str) -> Optional[Tuple[_Module, ast.AST]]:
        """
        A package may hand out a name without importing it at the top (backend/scanner loads
        its routes on first use through a module `__getattr__`). Then the name is looked for
        in the files of that package; it must be defined in exactly one of them.
        """
        found = [(module, module.defs[name])
                 for module in (self.module(p) for p in sorted(package.rglob("*.py")) if "__pycache__" not in p.parts)
                 if isinstance(module.defs.get(name), (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
        if len(found) > 1:
            raise ContractError(f"`{name}` is defined in more than one file of {rel(self.root, package)}")
        return found[0] if found else None

    def expression(self, module: _Module, node: ast.AST) -> Optional[Tuple[_Module, ast.AST]]:
        """The definition behind `name` or `imported_module.name`."""
        if isinstance(node, ast.Name):
            return self.symbol(module, node.id)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in module.imports:
            source, original = module.imports[node.value.id]
            path = self.module_file(source if original is None else f"{source}.{original}")
            if path is not None:
                return self.symbol(self.module(path), node.attr)
        return None


# ── the admin guard ───────────────────────────────────────────────

def _guards(node: Optional[ast.AST], admin_names: Set[str]) -> bool:
    """True when `Depends(<the admin guard>)` occurs anywhere in this piece of syntax."""
    if node is None:
        return False
    for child in ast.walk(node):
        if isinstance(child, ast.Call) and last_segment(child.func) == "Depends":
            target = child.args[0] if child.args else keyword(child, "dependency")
            if isinstance(target, ast.Name) and target.id in admin_names:
                return True
    return False


def _options(call: ast.Call, skip: Sequence[str]) -> Dict[str, str]:
    """The other keyword arguments of a decorator, as source text (response_model, status_code, include_in_schema)."""
    return {kw.arg: ast.unparse(kw.value) for kw in call.keywords if kw.arg and kw.arg not in skip}


# ── routes ────────────────────────────────────────────────────────

class _RouteWalk:
    def __init__(self, root: Path):
        self.root = root
        self.resolver = _Resolver(root)
        self.routes: List[Dict[str, Any]] = []
        self.middleware: List[str] = []
        self.exception_handlers: List[Dict[str, str]] = []
        self.router_lifespans: List[Tuple[str, FunctionNode]] = []
        self._source = 0
        self._registration = 0

    def _add(self, record: Dict[str, Any], registration: Optional[int] = None) -> None:
        record = {"source_order": self._source, "registration_order": registration, **record}
        self._source += 1
        if registration is None:
            record["registration_order"] = self._registration
            self._registration += 1
        self.routes.append(record)

    def walk(self, module: _Module, body: Sequence[ast.stmt], var: str, prefix: str, guarded: bool,
             admin_names: Set[str]) -> None:
        """Every route added to the object called `var` by the statements of `body`, in order."""
        for stmt in statements(body):
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self._decorated(stmt, var, prefix, guarded, admin_names)
            elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                call = stmt.value
                func = call.func
                if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == var):
                    continue
                if func.attr == "include_router":
                    self._include(module, call, prefix, guarded, admin_names)
                elif func.attr == "mount":
                    self._mount(call, prefix)
                elif func.attr == "add_middleware":
                    self.middleware.append(dotted(call.args[0]) or ast.unparse(call.args[0]))
                elif func.attr in UNSUPPORTED_CALLS:
                    raise ContractError(f"{var}.{func.attr}(...) is not read by this extractor yet: extend it")

    def _decorated(self, func: FunctionNode, var: str, prefix: str, guarded: bool, admin_names: Set[str]) -> None:
        kind = "async def" if isinstance(func, ast.AsyncFunctionDef) else "def"
        mine: List[Tuple[str, ast.Call]] = []
        for deco in func.decorator_list:
            if (isinstance(deco, ast.Call) and isinstance(deco.func, ast.Attribute)
                    and isinstance(deco.func.value, ast.Name) and deco.func.value.id == var):
                attr = deco.func.attr
                if attr in UNSUPPORTED_DECORATORS:
                    raise ContractError(f"@{var}.{attr} on {func.name} is not read by this extractor yet: extend it")
                if attr == "exception_handler":
                    self.exception_handlers.append({"handles": ast.unparse(deco.args[0]), "handler": func.name,
                                                    "def": kind})
                elif attr == "middleware":
                    self.middleware.append(f"@{func.name}")
                elif attr in HTTP_METHODS or attr in ("api_route", "websocket"):
                    mine.append((attr, deco))
        guarded_by_signature = _guards(func.args, admin_names)
        first_registration = self._registration
        self._registration += len(mine)
        for position, (attr, deco) in enumerate(mine):
            path = const_str(deco.args[0] if deco.args else keyword(deco, "path"))
            if path is None:
                raise ContractError(f"route path of {func.name} is not a plain text literal")
            record: Dict[str, Any] = {"kind": "websocket" if attr == "websocket" else "http"}
            if attr == "api_route":
                methods = keyword(deco, "methods")
                record["method"] = ",".join(sorted(m.upper() for m in ast.literal_eval(methods))) if methods else "GET"
            elif attr != "websocket":
                record["method"] = attr.upper()
            record.update({
                "path": prefix + path,
                "handler": func.name,
                "def": kind,
                "admin": guarded or guarded_by_signature or _guards(keyword(deco, "dependencies"), admin_names),
                "options": _options(deco, skip=("dependencies", "path", "methods")),
            })
            # Decorators apply bottom-up: the lowest one is registered first.
            self._add(record, registration=first_registration + (len(mine) - 1 - position))

    def _mount(self, call: ast.Call, prefix: str) -> None:
        path = const_str(call.args[0] if call.args else keyword(call, "path"))
        mounted = call.args[1] if len(call.args) > 1 else keyword(call, "app")
        if path is None or mounted is None:
            raise ContractError(f"mount not understood: {ast.unparse(call)}")
        record: Dict[str, Any] = {"kind": "mount", "path": prefix + path,
                                  "app": last_segment(mounted.func) if isinstance(mounted, ast.Call)
                                  else (dotted(mounted) or ast.unparse(mounted)),
                                  "name": const_str(keyword(call, "name"))}
        # `directory` is where the files are on this machine, not part of the contract.
        record["options"] = _options(mounted, skip=("directory",)) if isinstance(mounted, ast.Call) else {}
        self._add(record)

    def _include(self, module: _Module, call: ast.Call, prefix: str, guarded: bool, admin_names: Set[str]) -> None:
        target = call.args[0] if call.args else keyword(call, "router")
        prefix = prefix + (const_str(keyword(call, "prefix")) or "")
        guarded = guarded or _guards(keyword(call, "dependencies"), admin_names)
        if isinstance(target, ast.Call):
            # A function that builds the router: `app.include_router(build_router(service, require_admin, deps))`
            found = self.resolver.expression(module, target.func)
            if found is None or not isinstance(found[1], (ast.FunctionDef, ast.AsyncFunctionDef)):
                raise ContractError(f"cannot find the function behind {ast.unparse(target.func)}")
            home, factory = found
            names = home.admin_names() - {a.arg for a in ast.walk(factory.args) if isinstance(a, ast.arg)}
            names |= {param for param, value in _bind(factory, target).items()
                      if isinstance(value, ast.Name) and value.id in admin_names}
            var, router_call = _router_built_in(factory)
            body: Sequence[ast.stmt] = factory.body
            local_functions = {s.name: s for s in statements(factory.body)
                               if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))}
        elif isinstance(target, (ast.Name, ast.Attribute)):
            # A router object of a module: `app.include_router(errors.router)`
            found = self.resolver.expression(module, target)
            if found is None or not _is_router_call(getattr(found[1], "value", None)):
                raise ContractError(f"cannot find the APIRouter behind {ast.unparse(target)}")
            home, assignment = found
            names = home.admin_names()
            var = next(t.id for t in assignment.targets if isinstance(t, ast.Name))   # type: ignore[attr-defined]
            router_call = assignment.value                                             # type: ignore[attr-defined]
            body = home.tree.body
            local_functions = {}
        else:
            raise ContractError(f"include_router argument not understood: {ast.unparse(call)}")

        prefix = prefix + (const_str(keyword(router_call, "prefix")) or "")
        guarded = guarded or _guards(keyword(router_call, "dependencies"), names)
        lifespan = keyword(router_call, "lifespan")
        if lifespan is not None:
            node = local_functions.get(lifespan.id) if isinstance(lifespan, ast.Name) else None
            if node is None:
                resolved = self.resolver.expression(home, lifespan)
                node = resolved[1] if resolved else None                               # type: ignore[assignment]
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                raise ContractError(f"cannot find the router lifespan {ast.unparse(lifespan)}")
            self.router_lifespans.append((prefix, node))
        self.walk(home, body, var, prefix, guarded, names)


def _is_router_call(node: Optional[ast.AST]) -> bool:
    return isinstance(node, ast.Call) and last_segment(node.func) == "APIRouter"


def _router_built_in(factory: FunctionNode) -> Tuple[str, ast.Call]:
    """The `x = APIRouter(...)` of a router-building function; the one it returns when there are several."""
    built = {t.id: s.value for s in statements(factory.body) if isinstance(s, ast.Assign) and _is_router_call(s.value)
             for t in s.targets if isinstance(t, ast.Name)}
    returned = [s.value.id for s in statements(factory.body)
                if isinstance(s, ast.Return) and isinstance(s.value, ast.Name) and s.value.id in built]
    if not returned:
        raise ContractError(f"{factory.name} does not return an APIRouter it built")
    return returned[-1], built[returned[-1]]          # type: ignore[return-value]


def _bind(func: FunctionNode, call: ast.Call) -> Dict[str, ast.AST]:
    """Which argument of the call goes to which parameter of the function."""
    params = [a.arg for a in func.args.posonlyargs + func.args.args]
    bound: Dict[str, ast.AST] = dict(zip(params, call.args))
    bound.update({kw.arg: kw.value for kw in call.keywords if kw.arg})
    return bound


def _app_assignment(module: _Module, app_name: str) -> ast.Call:
    stmt = module.defs.get(app_name)
    value = getattr(stmt, "value", None)
    if not (isinstance(value, ast.Call) and last_segment(value.func) == "FastAPI"):
        raise ContractError(f"`{app_name} = FastAPI(...)` not found in {rel(module.root, module.path)}")
    return value


def _walk_app(root: Path, entry: str, app_name: str) -> Tuple[_RouteWalk, _Module, ast.Call]:
    walk = _RouteWalk(root)
    main = walk.resolver.module(root / entry)
    app_call = _app_assignment(main, app_name)
    names = main.admin_names()
    walk.walk(main, main.tree.body, app_name, "", _guards(keyword(app_call, "dependencies"), names), names)
    return walk, main, app_call


def extract_routes(root: Path = REPO_ROOT, entry: str = ENTRY_MODULE, app_name: str = "app") -> Dict[str, Any]:
    walk, _main, _app_call = _walk_app(root, entry, app_name)
    return {
        "routes": walk.routes,
        "middleware_in_add_order": walk.middleware,
        "exception_handlers": walk.exception_handlers,
    }


# ── lifecycle ─────────────────────────────────────────────────────

def _outer_calls(node: ast.AST, awaited: bool = False) -> Iterator[Tuple[ast.Call, bool]]:
    """The calls of an expression that are not arguments of another call, left to right."""
    if isinstance(node, ast.Await):
        yield from _outer_calls(node.value, True)
    elif isinstance(node, ast.Call):
        yield node, awaited
    elif not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
        for child in ast.iter_child_nodes(node):
            yield from _outer_calls(child, False)


def _call_entry(call: ast.Call, awaited: bool) -> Dict[str, Any]:
    how = "await" if awaited else "call"
    kept_in: Optional[str] = None
    # `_bg_tasks.append(asyncio.create_task(x.loop()))` and `asyncio.create_task(x.loop())` start x.loop as a task.
    # Only the first keeps the task where the stop list can cancel it: `kept_in` names that list.
    if last_segment(call.func) == "append" and call.args and isinstance(call.args[0], ast.Call):
        inner = call.args[0]
        if last_segment(inner.func) in ("create_task", "ensure_future"):
            kept_in = dotted(getattr(call.func, "value", None)) or "<expression>"
            call = inner
    if last_segment(call.func) in ("create_task", "ensure_future") and call.args and isinstance(call.args[0], ast.Call):
        call, how = call.args[0], "task"
    entry: Dict[str, Any] = {"call": dotted(call.func) or ast.unparse(call.func), "how": how}
    if kept_in is not None and how == "task":
        entry["kept_in"] = kept_in
    inside = [dotted(c.func) or ast.unparse(c.func)
              for part in list(call.args) + [kw.value for kw in call.keywords]
              for c in ast.walk(part) if isinstance(c, ast.Call)]
    if inside:
        entry["calls_in_arguments"] = inside
    return entry


def _entries(body: Sequence[ast.stmt]) -> Iterator[Dict[str, Any]]:
    for stmt in body:
        if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
            loop = ast.unparse(stmt.iter) if not isinstance(stmt, ast.While) else f"while {ast.unparse(stmt.test)}"
            for entry in _entries(stmt.body):
                yield {**entry, "for_each": loop}
        elif isinstance(stmt, ast.Try):
            # The error branches are not part of the order; what runs when nothing fails is.
            yield from _entries(stmt.body)
            yield from _entries(stmt.orelse)
            yield from _entries(stmt.finalbody)
        elif isinstance(stmt, ast.If):
            for entry in _entries(stmt.body):
                yield {**entry, "when": ast.unparse(stmt.test)}
            for entry in _entries(stmt.orelse):
                yield {**entry, "when": f"not ({ast.unparse(stmt.test)})"}
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                for call, awaited in _outer_calls(item.context_expr):
                    yield _call_entry(call, awaited)
            yield from _entries(stmt.body)
        elif (isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Constant)
              and all(isinstance(t, (ast.Name, ast.Attribute)) and dotted(t) for t in stmt.targets)):
            for target in stmt.targets:
                yield {"set": dotted(target), "to": repr(stmt.value.value)}
        else:
            for call, awaited in _outer_calls(stmt):
                yield _call_entry(call, awaited)


def _is_yield(stmt: ast.stmt) -> bool:
    return isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Yield)


def _split_at_yield(func: FunctionNode) -> Tuple[List[ast.stmt], List[ast.stmt]]:
    """The statements before and after the `yield` of a lifespan function (also when the yield sits in a try)."""
    body = list(func.body)
    for index, stmt in enumerate(body):
        if _is_yield(stmt):
            return body[:index], body[index + 1:]
        if isinstance(stmt, ast.Try):
            for inner_index, inner in enumerate(stmt.body):
                if _is_yield(inner):
                    return (body[:index] + stmt.body[:inner_index],
                            stmt.body[inner_index + 1:] + stmt.orelse + stmt.finalbody + body[index + 1:])
    raise ContractError(f"no `yield` statement found in lifespan function {func.name}")


def _start_stop(func: FunctionNode) -> Dict[str, List[Dict[str, Any]]]:
    before, after = _split_at_yield(func)
    return {"start": list(_entries(before)), "stop": list(_entries(after))}


# ── the lists in backend/app/lifecycle.py (step 10) ───────────────

LIFECYCLE_PROFILE = "production"                  # the profile the golden describes
LIFECYCLE_DELEGATES = {"start_all": "start", "stop_all": "stop"}     # call in the lifespan -> list
# Names that changed when step 10 moved the lists out of backend/main.py; the golden keeps the old ones.
LIFECYCLE_MOVED_NAMES = {
    "shutdown.is_shutting_down": "_is_shutting_down",       # the module flag became lifecycle.ShutdownState
    "install_crash_logging": "_install_crash_logging",      # now backend/app/crash_logging.py
    "config_sync_loop": "_config_sync_loop",                # backend/main.py hands it over
    "bg_tasks": "_bg_tasks",                                # backend/main.py's list, handed over
}


def _delegate(resolver: "_Resolver", module: "_Module", stmt: ast.stmt) -> Optional[FunctionNode]:
    """The list function of backend/app/lifecycle.py that `stmt` hands over to, or None."""
    calls = list(_outer_calls(stmt))
    if len(calls) != 1 or last_segment(calls[0][0].func) not in LIFECYCLE_DELEGATES:
        return None
    found = resolver.expression(module, calls[0][0].func)
    if found is None:
        return None
    home, _dispatcher = found
    name = f"{LIFECYCLE_DELEGATES[last_segment(calls[0][0].func)]}_{LIFECYCLE_PROFILE}"
    target = home.defs.get(name)
    if not isinstance(target, (ast.FunctionDef, ast.AsyncFunctionDef)):
        raise ContractError(f"{rel(home.root, home.path)} has no function {name}")
    return target


def _renamed(entry: Dict[str, Any], services: str) -> Dict[str, Any]:
    """An entry of a list function, written as it was in backend/main.py."""
    def name(text: str) -> str:
        text = text[len(services) + 1:] if text.startswith(services + ".") else text
        return LIFECYCLE_MOVED_NAMES.get(text, text)
    out: Dict[str, Any] = {}
    for key, value in entry.items():
        if key in ("call", "kept_in", "for_each", "set"):
            out[key] = name(value)
        elif key == "calls_in_arguments":
            out[key] = [name(v) for v in value]
        else:
            out[key] = value
    return out


def _expanded(resolver: "_Resolver", module: "_Module", body: Sequence[ast.stmt]) -> Iterator[Dict[str, Any]]:
    for stmt in body:
        target = _delegate(resolver, module, stmt)
        if target is None:
            yield from _entries([stmt])
            continue
        params = target.args.posonlyargs + target.args.args
        if not params:
            raise ContractError(f"{target.name} takes no services parameter")
        for entry in _entries(target.body):
            yield _renamed(entry, params[0].arg)


def _app_start_stop(resolver: "_Resolver", module: "_Module", func: FunctionNode) -> Dict[str, List[Dict[str, Any]]]:
    before, after = _split_at_yield(func)
    return {"start": list(_expanded(resolver, module, before)), "stop": list(_expanded(resolver, module, after))}


def extract_lifecycle(root: Path = REPO_ROOT, entry: str = ENTRY_MODULE, app_name: str = "app") -> Dict[str, Any]:
    walk, main, app_call = _walk_app(root, entry, app_name)
    lifespan = keyword(app_call, "lifespan")
    found = walk.resolver.expression(main, lifespan) if lifespan is not None else None
    if found is None or not isinstance(found[1], (ast.FunctionDef, ast.AsyncFunctionDef)):
        raise ContractError("the function given to FastAPI(lifespan=...) was not found")
    return {
        **_app_start_stop(walk.resolver, found[0], found[1]),
        "included_router_lifespans": [{"router": prefix, **_start_stop(func)} for prefix, func in walk.router_lifespans],
        "nesting": ("The framework runs the lifespan of an included router inside the app's: its start part "
                    "runs after the app's start list, its stop part runs BEFORE the app's stop list."),
    }
