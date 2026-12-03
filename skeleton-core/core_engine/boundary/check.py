"""AST Boundary_Check (Requirement 20, design "Boundary_Check").

``run_boundary_check(repo_root)`` scans every ``*.py`` module under
``/skeleton-core``, ``/app1-yard-dispatcher``, and ``/app2-drone-dfr-utm``
(skipping ``.venv``, ``build``, ``node_modules`` and tool caches) and returns
one :class:`Violation` per finding. It uses only the standard library ``ast``
module and never imports the code it checks.

Rules (see ``.kiro/steering/boneyard-architecture.md``):

========================  ===============================  =======
Rule                      Scope                            Req
========================  ===============================  =======
``APP_MQTT``              app modules                      20.2
``CORE_IMPORTS_APP``      ``/skeleton-core``               20.3
``GATE_OVERRIDE``         app modules                      20.4
``APP_CROSS_IMPORT``      app modules                      20.6
``PUBLISHER_PRIVATE``     app modules                      20.7
``BRIDGE_PUBLISH``        ``edge_nodes/mavlink_bridge``    20.9
``RUNNER_ISOLATION``      ``core_engine/scenarios``        20.10
``PARSE_ERROR``           every scanned module             20.8
========================  ===============================  =======
"""

from __future__ import annotations

import ast
import os
import re
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

__all__ = ["RULES", "Violation", "run_boundary_check"]

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

CORE_FOLDER = "skeleton-core"
APP1_FOLDER = "app1-yard-dispatcher"
APP2_FOLDER = "app2-drone-dfr-utm"
SCANNED_FOLDERS = (CORE_FOLDER, APP1_FOLDER, APP2_FOLDER)

EXCLUDED_DIRS = frozenset(
    {
        ".venv",
        "build",
        "node_modules",
        "__pycache__",
        ".git",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".hypothesis",
    }
)

# Folder (relative to the member folder) -> Python package name. Mirrors the
# package boundary table of the steering file and skeleton-core/pyproject.toml.
PACKAGE_ROOTS: dict[str, dict[str, str]] = {
    CORE_FOLDER: {
        "contracts": "contracts",
        "core_engine": "core_engine",
        "ui_components": "ui_components",
        "edge_nodes/virtual_hardware": "virtual_hardware",
        "edge_nodes/mavlink_bridge": "mavlink_bridge",
        "testkit": "boneyard_testkit",
    },
    APP1_FOLDER: {"yard_dispatcher": "yard_dispatcher"},
    APP2_FOLDER: {"drone_dfr_utm": "drone_dfr_utm"},
}

APP_PACKAGES = {APP1_FOLDER: "yard_dispatcher", APP2_FOLDER: "drone_dfr_utm"}

MQTT_LIBRARIES = ("paho", "aiomqtt", "asyncio_mqtt", "gmqtt", "amqtt", "hbmqtt", "mqtt5")
CORE_MQTT_MODULE = "core_engine.mqtt"
PUBLISH_FUNCTIONS = frozenset({"publish", "publish_single", "single", "multiple"})

COMMAND_PUBLISHER_MODULE = "core_engine.publishing.command_publisher"
BASE_GATE_CLASS = "core_engine.gate.base_policy_gate.BasePolicyGate"
BASE_GATE_FILE = PurePosixPath(CORE_FOLDER, "core_engine", "gate", "base_policy_gate.py")
# Always protected (steering Rule 4); core-rule names are added from the base file.
ALWAYS_FINAL_GATE_MEMBERS = frozenset({"validate_action", "_result", "_decide_halt"})
CORE_RULE_DECORATORS = frozenset({"core_rule", "final"})

RUNNER_FORBIDDEN_MODULES = ("core_engine.publishing", "core_engine.agent", "core_engine.actions")

RUNNER_SCOPE = (CORE_FOLDER, "core_engine", "scenarios")
BRIDGE_SCOPE = (CORE_FOLDER, "edge_nodes", "mavlink_bridge")
BRIDGE_PUBLISHER_FILE = PurePosixPath(*BRIDGE_SCOPE, "publisher.py")
BRIDGE_PUBLISHER_CLASS = "BridgeTelemetryEventPublisher"

CMD_TOPIC_RE = re.compile(r"^fleet/(units|sectors)/.*/cmd$")
CMD_TOPIC_PREFIXES = ("fleet/units/", "fleet/sectors/")

RULES = (
    "APP_MQTT",
    "CORE_IMPORTS_APP",
    "GATE_OVERRIDE",
    "APP_CROSS_IMPORT",
    "PUBLISHER_PRIVATE",
    "BRIDGE_PUBLISH",
    "RUNNER_ISOLATION",
    "PARSE_ERROR",
)


@dataclass(frozen=True, order=True)
class Violation:
    """One Boundary_Check finding. ``path`` is POSIX, relative to the repo root."""

    rule: str
    path: str
    line: int
    detail: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.rule}: {self.detail}"


# ---------------------------------------------------------------------------
# Module discovery and naming
# ---------------------------------------------------------------------------


@dataclass
class _Module:
    rel: PurePosixPath
    folder: str
    name: str
    is_package: bool
    tree: ast.Module | None = None
    # local name -> fully qualified dotted target (module or module attribute)
    bindings: dict[str, str] = field(default_factory=dict)
    imports: list[_ImportRecord] = field(default_factory=list)

    @property
    def is_app(self) -> bool:
        return self.folder in APP_PACKAGES

    def in_scope(self, scope: tuple[str, ...]) -> bool:
        return self.rel.parts[: len(scope)] == scope


@dataclass(frozen=True)
class _ImportRecord:
    line: int
    candidates: tuple[str, ...]  # absolute module names (and module.attr) this import touches
    imported_names: tuple[str, ...] = ()  # names in ``from m import a, b`` (empty otherwise)
    base_module: str | None = None  # resolved ``m`` of ``from m import ...``


def _iter_python_files(repo_root: Path) -> Iterator[Path]:
    for folder in SCANNED_FOLDERS:
        top = repo_root / folder
        if not top.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
            dirnames[:] = sorted(
                d for d in dirnames if d not in EXCLUDED_DIRS and not d.endswith(".egg-info")
            )
            for fname in sorted(filenames):
                if fname.endswith(".py"):
                    yield Path(dirpath, fname)


def _module_name(rel: PurePosixPath) -> tuple[str, bool]:
    folder = rel.parts[0]
    inner = PurePosixPath(*rel.parts[1:])
    is_package = inner.name == "__init__.py"
    stem_parts = list(inner.with_suffix("").parts)
    if is_package:
        stem_parts = stem_parts[:-1]
    inner_str = "/".join(stem_parts)
    roots = PACKAGE_ROOTS.get(folder, {})
    for root in sorted(roots, key=len, reverse=True):
        if inner_str == root or inner_str.startswith(root + "/"):
            rest = inner_str[len(root) :].strip("/")
            parts = [roots[root], *(rest.split("/") if rest else [])]
            return ".".join(parts), is_package
    # Not inside a declared package (tests, conformance, scripts): give it a
    # folder-unique pseudo name so suites with equal basenames do not collide.
    return ".".join([f"<{folder}>", *stem_parts]), is_package


# ---------------------------------------------------------------------------
# AST helpers
# ---------------------------------------------------------------------------


def _dotted(expr: ast.expr) -> str | None:
    """``a.b.c`` for a pure Name/Attribute chain, else None."""
    parts: list[str] = []
    node = expr
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _dotted_prefixes(dotted: str) -> Iterator[str]:
    parts = dotted.split(".")
    for i in range(1, len(parts) + 1):
        yield ".".join(parts[:i])


def _root_expr_dotted(expr: ast.expr) -> str | None:
    """Dotted name of the receiver chain, looking through calls/subscripts/awaits."""
    node = expr
    while True:
        dotted = _dotted(node)
        if dotted is not None:
            return dotted
        if isinstance(node, ast.Call):
            node = node.func
        elif isinstance(node, ast.Subscript | ast.Await | ast.Starred | ast.Attribute):
            node = node.value
        else:
            return None


def _matches_module(name: str, prefixes: Iterable[str]) -> bool:
    return any(name == p or name.startswith(p + ".") for p in prefixes)


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__") and len(name) > 4


def _resolve_relative(mod: _Module, level: int, target: str | None) -> str | None:
    if level == 0:
        return target
    parts = mod.name.split(".")
    pkg = parts if mod.is_package else parts[:-1]
    up = level - 1
    if up > len(pkg):
        return None
    base = pkg[: len(pkg) - up]
    if target:
        base = [*base, *target.split(".")]
    return ".".join(base) or None


def _literal_str(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _string_parts(node: ast.expr) -> list[ast.expr] | None:
    """Ordered parts of an f-string / t-string / ``+`` concatenation, else None."""
    template_str = getattr(ast, "TemplateStr", None)
    if isinstance(node, ast.JoinedStr) or (template_str and isinstance(node, template_str)):
        return list(node.values)  # type: ignore[attr-defined]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _string_parts(node.left) or [node.left]
        right = _string_parts(node.right) or [node.right]
        return [*left, *right]
    return None


def _is_dynamic_cmd_topic(node: ast.expr) -> bool:
    parts = _string_parts(node)
    if not parts:
        return False
    first, last = _literal_str(parts[0]), _literal_str(parts[-1])
    return (
        first is not None
        and last is not None
        and first.startswith(CMD_TOPIC_PREFIXES)
        and last.endswith("/cmd")
    )


def _topic_ends_with_cmd(node: ast.expr | None) -> bool:
    if node is None:
        return False
    literal = _literal_str(node)
    if literal is not None:
        return literal.endswith("/cmd")
    parts = _string_parts(node)
    if parts:
        last = _literal_str(parts[-1])
        return last is not None and last.endswith("/cmd")
    return False


def _call_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


# ---------------------------------------------------------------------------
# Import collection
# ---------------------------------------------------------------------------


def _dynamic_import_target(mod: _Module, call: ast.Call) -> str | None:
    """Module literal of ``importlib.import_module('x')`` / ``__import__('x')``."""
    func = call.func
    is_import_module = False
    if isinstance(func, ast.Name):
        if func.id == "__import__" or mod.bindings.get(func.id) == "importlib.import_module":
            is_import_module = True
    elif isinstance(func, ast.Attribute) and func.attr == "import_module":
        receiver = _dotted(func.value)
        if receiver is not None and _resolve_dotted(mod, receiver) == "importlib":
            is_import_module = True
    if not is_import_module or not call.args:
        return None
    name = _literal_str(call.args[0])
    if name is None:
        return None
    if name.startswith("."):
        package = _literal_str(call.args[1]) if len(call.args) > 1 else None
        for kw in call.keywords:
            if kw.arg == "package":
                package = _literal_str(kw.value)
        if not package:
            return None
        level = len(name) - len(name.lstrip("."))
        base = package.split(".")
        if level - 1 > len(base):
            return None
        base = base[: len(base) - (level - 1)]
        rest = name.lstrip(".")
        return ".".join([*base, *([rest] if rest else [])])
    return name


def _collect_imports(mod: _Module) -> None:
    assert mod.tree is not None
    # Pass 1: static imports and their bindings.
    for node in ast.walk(mod.tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    mod.bindings[alias.asname] = alias.name
                else:
                    root = alias.name.split(".")[0]
                    mod.bindings.setdefault(root, root)
                mod.imports.append(_ImportRecord(node.lineno, (alias.name,)))
        elif isinstance(node, ast.ImportFrom):
            base = _resolve_relative(mod, node.level, node.module)
            if base is None:
                continue
            names = tuple(a.name for a in node.names)
            cands = [base]
            for alias in node.names:
                if alias.name == "*":
                    continue
                cands.append(f"{base}.{alias.name}")
                mod.bindings[alias.asname or alias.name] = f"{base}.{alias.name}"
            mod.imports.append(_ImportRecord(node.lineno, tuple(cands), names, base))
    # Pass 2: literal dynamic imports (needs bindings for ``importlib``).
    for node in ast.walk(mod.tree):
        if isinstance(node, ast.Call):
            target = _dynamic_import_target(mod, node)
            if target:
                mod.imports.append(_ImportRecord(node.lineno, (target,)))


def _resolve_dotted(mod: _Module, dotted: str) -> str:
    root, _, rest = dotted.partition(".")
    target = mod.bindings.get(root)
    if target is None:
        return dotted
    return f"{target}.{rest}" if rest else target


def _taint(mod: _Module, seeds: set[str]) -> set[str]:
    """Names / dotted attribute targets that (transitively) hold a seeded object."""
    assert mod.tree is not None
    tainted = set(seeds)

    def holds_taint(expr: ast.expr | None) -> bool:
        if expr is None:
            return False
        for sub in ast.walk(expr):
            if isinstance(sub, ast.Name | ast.Attribute):
                dotted = _dotted(sub)
                if dotted and any(p in tainted for p in _dotted_prefixes(dotted)):
                    return True
        return False

    def target_names(target: ast.expr) -> Iterator[str]:
        if isinstance(target, ast.Tuple | ast.List):
            for elt in target.elts:
                yield from target_names(elt)
        elif isinstance(target, ast.Starred):
            yield from target_names(target.value)
        else:
            dotted = _dotted(target)
            if dotted:
                yield dotted

    pairs: list[tuple[list[ast.expr], ast.expr | None]] = []
    for node in ast.walk(mod.tree):
        if isinstance(node, ast.Assign):
            pairs.append((list(node.targets), node.value))
        elif isinstance(node, ast.AnnAssign | ast.AugAssign | ast.NamedExpr):
            pairs.append(([node.target], node.value))
        elif isinstance(node, ast.With | ast.AsyncWith):
            for item in node.items:
                if item.optional_vars is not None:
                    pairs.append(([item.optional_vars], item.context_expr))
        elif isinstance(node, ast.For | ast.AsyncFor | ast.comprehension):
            pairs.append(([node.target], node.iter))

    changed = True
    while changed:
        changed = False
        for targets, value in pairs:
            if not holds_taint(value):
                continue
            for target in targets:
                for name in target_names(target):
                    if name not in tainted:
                        tainted.add(name)
                        changed = True
    return tainted


# ---------------------------------------------------------------------------
# Per-rule checks
# ---------------------------------------------------------------------------


class _Reporter:
    def __init__(self) -> None:
        self._seen: set[tuple[str, str, int]] = set()
        self.violations: list[Violation] = []

    def add(self, rule: str, mod: _Module | PurePosixPath, line: int, detail: str) -> None:
        rel = mod.rel if isinstance(mod, _Module) else mod
        path = rel.as_posix()
        key = (rule, path, line)
        if key in self._seen:
            return
        self._seen.add(key)
        self.violations.append(Violation(rule, path, line, detail))


def _mqtt_seed_names(mod: _Module) -> set[str]:
    prefixes = (*MQTT_LIBRARIES, CORE_MQTT_MODULE)
    return {local for local, target in mod.bindings.items() if _matches_module(target, prefixes)}


def _import_hits(mod: _Module, prefixes: Iterable[str]) -> Iterator[tuple[_ImportRecord, str]]:
    prefixes = tuple(prefixes)
    for rec in mod.imports:
        for cand in rec.candidates:
            if _matches_module(cand, prefixes):
                yield rec, cand
                break


def _is_mqtt_publish_call(call: ast.Call, mqtt_tainted: set[str], mod: _Module) -> bool:
    func = call.func
    if isinstance(func, ast.Attribute) and func.attr in PUBLISH_FUNCTIONS:
        receiver = _root_expr_dotted(func.value)
        return receiver is not None and any(p in mqtt_tainted for p in _dotted_prefixes(receiver))
    if isinstance(func, ast.Name) and func.id in mqtt_tainted:
        target = mod.bindings.get(func.id, "")
        return target.rsplit(".", 1)[-1] in PUBLISH_FUNCTIONS
    return False


def _check_mqtt_imports(mod: _Module, rule: str, rep: _Reporter) -> None:
    for rec, cand in _import_hits(mod, (*MQTT_LIBRARIES, CORE_MQTT_MODULE)):
        rep.add(rule, mod, rec.line, f"imports MQTT client module '{cand}'")


def _check_app_mqtt(mod: _Module, rep: _Reporter) -> None:
    assert mod.tree is not None
    _check_mqtt_imports(mod, "APP_MQTT", rep)
    tainted = _taint(mod, _mqtt_seed_names(mod))
    for node in ast.walk(mod.tree):
        if isinstance(node, ast.Call) and _is_mqtt_publish_call(node, tainted, mod):
            rep.add(
                "APP_MQTT",
                mod,
                node.lineno,
                f"calls MQTT publish function '{_call_name(node.func)}'",
            )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if CMD_TOPIC_RE.match(node.value):
                rep.add("APP_MQTT", mod, node.lineno, f"command topic literal '{node.value}'")
        elif isinstance(node, ast.expr) and _is_dynamic_cmd_topic(node):
            rep.add("APP_MQTT", mod, node.lineno, "command topic f-string or concatenation")


def _check_core_imports_app(mod: _Module, rep: _Reporter) -> None:
    for rec, cand in _import_hits(mod, APP_PACKAGES.values()):
        rep.add("CORE_IMPORTS_APP", mod, rec.line, f"Skeleton_Core imports app module '{cand}'")


def _check_cross_import(mod: _Module, rep: _Reporter) -> None:
    own = APP_PACKAGES[mod.folder]
    others = [pkg for pkg in APP_PACKAGES.values() if pkg != own]
    for rec, cand in _import_hits(mod, others):
        rep.add("APP_CROSS_IMPORT", mod, rec.line, f"{own} imports other app module '{cand}'")


def _private_member_of_publisher(name: str) -> str | None:
    """Underscore member named by a dotted path inside the Command_Publisher module."""
    if not name.startswith(COMMAND_PUBLISHER_MODULE + "."):
        return None
    for part in name[len(COMMAND_PUBLISHER_MODULE) + 1 :].split("."):
        if part.startswith("_") and not _is_dunder(part):
            return part
    return None


def _check_publisher_private(mod: _Module, rep: _Reporter) -> None:
    assert mod.tree is not None
    for rec in mod.imports:
        for cand in rec.candidates:
            member = _private_member_of_publisher(cand)
            if member:
                rep.add(
                    "PUBLISHER_PRIVATE",
                    mod,
                    rec.line,
                    f"imports private Command_Publisher member '{member}'",
                )
                break
    seeds = {
        local
        for local, target in mod.bindings.items()
        if _matches_module(target, (COMMAND_PUBLISHER_MODULE,))
    }
    tainted = _taint(mod, seeds)
    for node in ast.walk(mod.tree):
        if not isinstance(node, ast.Attribute):
            continue
        if not node.attr.startswith("_") or _is_dunder(node.attr):
            continue
        receiver = _root_expr_dotted(node.value)
        if receiver is None:
            continue
        resolved = _resolve_dotted(mod, receiver)
        if any(p in tainted for p in _dotted_prefixes(receiver)) or _matches_module(
            resolved, (COMMAND_PUBLISHER_MODULE,)
        ):
            rep.add(
                "PUBLISHER_PRIVATE",
                mod,
                node.lineno,
                f"accesses private Command_Publisher member '{node.attr}'",
            )


def _publish_topic_arg(call: ast.Call) -> ast.expr | None:
    for kw in call.keywords:
        if kw.arg == "topic":
            return kw.value
    return call.args[0] if call.args else None


def _check_bridge_publish(mod: _Module, rep: _Reporter) -> None:
    assert mod.tree is not None
    is_publisher_file = mod.rel == BRIDGE_PUBLISHER_FILE

    def visit(node: ast.AST, in_publisher_class: bool) -> None:
        for child in ast.iter_child_nodes(node):
            inside = in_publisher_class or (
                is_publisher_file
                and isinstance(child, ast.ClassDef)
                and child.name == BRIDGE_PUBLISHER_CLASS
            )
            if isinstance(child, ast.Call) and _call_name(child.func) in PUBLISH_FUNCTIONS:
                name = _call_name(child.func)
                if _topic_ends_with_cmd(_publish_topic_arg(child)):
                    rep.add("BRIDGE_PUBLISH", mod, child.lineno, f"'{name}' call to a /cmd topic")
                elif not inside:
                    rep.add(
                        "BRIDGE_PUBLISH",
                        mod,
                        child.lineno,
                        f"'{name}' call outside {BRIDGE_PUBLISHER_CLASS} in publisher.py",
                    )
            visit(child, inside)

    visit(mod.tree, False)


def _check_runner_isolation(mod: _Module, rep: _Reporter) -> None:
    assert mod.tree is not None
    _check_mqtt_imports(mod, "RUNNER_ISOLATION", rep)
    for rec, cand in _import_hits(mod, RUNNER_FORBIDDEN_MODULES):
        rep.add("RUNNER_ISOLATION", mod, rec.line, f"Demo_Scenario_Runner imports '{cand}'")
    for node in ast.walk(mod.tree):
        if isinstance(node, ast.Call) and _call_name(node.func) in PUBLISH_FUNCTIONS:
            rep.add(
                "RUNNER_ISOLATION",
                mod,
                node.lineno,
                f"Demo_Scenario_Runner calls '{_call_name(node.func)}'",
            )


# ---------------------------------------------------------------------------
# GATE_OVERRIDE: class index across all scanned modules
# ---------------------------------------------------------------------------


@dataclass
class _ClassInfo:
    qualname: str
    node: ast.ClassDef
    mod: _Module
    bases: list[str]


def _decorator_name(dec: ast.expr) -> str | None:
    if isinstance(dec, ast.Call):
        dec = dec.func
    if isinstance(dec, ast.Attribute):
        return dec.attr
    if isinstance(dec, ast.Name):
        return dec.id
    return None


def _protected_gate_members(modules: dict[PurePosixPath, _Module]) -> frozenset[str]:
    names = set(ALWAYS_FINAL_GATE_MEMBERS)
    base = modules.get(BASE_GATE_FILE)
    if base is None or base.tree is None:
        return frozenset(names)
    for cls in ast.walk(base.tree):
        if not isinstance(cls, ast.ClassDef):
            continue
        for item in cls.body:
            if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef) and any(
                _decorator_name(d) in CORE_RULE_DECORATORS for d in item.decorator_list
            ):
                names.add(item.name)
    return frozenset(names)


def _build_class_index(modules: Iterable[_Module]) -> dict[str, _ClassInfo]:
    index: dict[str, _ClassInfo] = {}
    for mod in modules:
        if mod.tree is None:
            continue
        def walk(body: list[ast.stmt], prefix: str, mod: _Module = mod) -> None:
            for stmt in body:
                if isinstance(stmt, ast.ClassDef):
                    qual = f"{prefix}.{stmt.name}"
                    bases = []
                    for base in stmt.bases:
                        expr = base.value if isinstance(base, ast.Subscript) else base
                        dotted = _dotted(expr)
                        if dotted is None:
                            continue
                        # Imported names resolve through the module's bindings; any other
                        # name is taken as a class defined in this module.
                        if dotted.split(".")[0] in mod.bindings:
                            bases.append(_resolve_dotted(mod, dotted))
                        else:
                            bases.append(f"{mod.name}.{dotted}")
                    index[qual] = _ClassInfo(qual, stmt, mod, bases)
                    walk(stmt.body, qual)
                elif isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
                    walk(stmt.body, f"{prefix}.{stmt.name}")
                else:
                    for field_name in ("body", "orelse", "finalbody", "handlers"):
                        sub = getattr(stmt, field_name, None)
                        if isinstance(sub, list):
                            walk([s for s in sub if isinstance(s, ast.stmt)], prefix)
                    for handler in getattr(stmt, "handlers", []) or []:
                        walk(handler.body, prefix)
                    for case in getattr(stmt, "cases", []) or []:
                        walk(case.body, prefix)

        walk(mod.tree.body, mod.name)
    return index


def _canonical(name: str, index: dict[str, _ClassInfo], by_name: dict[str, _Module]) -> str:
    """Follow re-exports (``from .x import C`` in a package) to the defining module."""
    for _ in range(32):
        if name in index:
            return name
        parts = name.split(".")
        for i in range(len(parts) - 1, 0, -1):
            module_name = ".".join(parts[:i])
            mod = by_name.get(module_name)
            if mod is not None and parts[i] in mod.bindings:
                target = mod.bindings[parts[i]]
                new = ".".join([target, *parts[i + 1 :]])
                if new != name:
                    name = new
                    break
        else:
            return name
    return name


def _check_gate_override(modules: dict[PurePosixPath, _Module], rep: _Reporter) -> None:
    parsed = [m for m in modules.values() if m.tree is not None]
    by_name = {m.name: m for m in parsed}
    index = _build_class_index(parsed)
    canon_bases = {
        q: [_canonical(b, index, by_name) for b in info.bases] for q, info in index.items()
    }
    subclasses: set[str] = set()
    changed = True
    while changed:
        changed = False
        for qual, bases in canon_bases.items():
            if qual not in subclasses and any(
                b == BASE_GATE_CLASS or b in subclasses for b in bases
            ):
                subclasses.add(qual)
                changed = True

    protected = _protected_gate_members(modules)
    for qual in sorted(subclasses):
        info = index[qual]
        if not info.mod.is_app:
            continue
        for item in info.node.body:
            names: list[tuple[str, int]] = []
            if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
                names.append((item.name, item.lineno))
            elif isinstance(item, ast.Assign):
                for target in item.targets:
                    for sub in ast.walk(target):
                        if isinstance(sub, ast.Name):
                            names.append((sub.id, item.lineno))
            elif isinstance(item, ast.AnnAssign | ast.AugAssign) and isinstance(
                item.target, ast.Name
            ):
                names.append((item.target.id, item.lineno))
            for name, line in names:
                if name in protected:
                    rep.add(
                        "GATE_OVERRIDE",
                        info.mod,
                        line,
                        f"{info.node.name} overrides BasePolicyGate.{name}",
                    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def run_boundary_check(repo_root: str | os.PathLike[str]) -> list[Violation]:
    """Scan the repository and return every boundary violation, sorted by path and line."""
    root = Path(repo_root).resolve()
    rep = _Reporter()
    modules: dict[PurePosixPath, _Module] = {}

    for file in _iter_python_files(root):
        rel = PurePosixPath(file.relative_to(root).as_posix())
        name, is_package = _module_name(rel)
        mod = _Module(rel=rel, folder=rel.parts[0], name=name, is_package=is_package)
        modules[rel] = mod
        try:
            source = file.read_bytes()
            mod.tree = ast.parse(source, filename=str(rel))
        except SyntaxError as exc:
            rep.add("PARSE_ERROR", mod, exc.lineno or 0, f"cannot parse module: {exc.msg}")
            continue
        except (ValueError, OSError) as exc:
            rep.add("PARSE_ERROR", mod, 0, f"cannot parse module: {exc}")
            continue
        _collect_imports(mod)

    for mod in modules.values():
        if mod.tree is None:
            continue
        if mod.is_app:
            _check_app_mqtt(mod, rep)
            _check_cross_import(mod, rep)
            _check_publisher_private(mod, rep)
        if mod.folder == CORE_FOLDER:
            _check_core_imports_app(mod, rep)
        if mod.in_scope(BRIDGE_SCOPE):
            _check_bridge_publish(mod, rep)
        if mod.in_scope(RUNNER_SCOPE):
            _check_runner_isolation(mod, rep)

    _check_gate_override(modules, rep)
    return sorted(rep.violations, key=lambda v: (v.path, v.line, v.rule, v.detail))


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    root = Path(args[0]) if args else Path.cwd()
    violations = run_boundary_check(root)
    for v in violations:
        print(v)
    print(f"Boundary_Check: {len(violations)} violation(s)")
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
