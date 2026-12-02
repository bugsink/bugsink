"""Experimental source check for per-item ORM reads, including calls through helpers.

Run: python tools/check_n_plus_one.py [paths ...]
No Django setup or database is needed. Reports are review candidates, not proof
of a performance problem. It does not infer implicit relation/deferred-field
loads, inspect templates or resolve dynamic calls. Runtime checks remain necessary.
"""

import argparse
import ast
from collections import defaultdict
from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import subprocess  # nosec B404


READS = {
    "get", "first", "last", "exists", "count", "aggregate", "in_bulk", "get_or_create",
    "update_or_create", "earliest", "latest",
}
BUILDERS = {
    "all", "filter", "exclude", "order_by", "select_related", "prefetch_related", "only", "defer",
    "distinct", "using", "select_for_update", "annotate", "alias", "reverse", "none",
}
MATERIALIZE = {"list", "tuple", "set", "dict", "sorted"}
EVALUATE = MATERIALIZE | {"len", "bool", "sum", "any", "all"}
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
LOOPS = (ast.For, ast.AsyncFor, ast.While) + COMPREHENSIONS


def name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return name(node.value) + "." + node.attr
    return ""


@dataclass(frozen=True)
class Value:
    kind: str
    model: str


@dataclass
class Function:
    module: str
    node: ast.AST
    cls: str = ""

    @property
    def key(self):
        return ".".join(part for part in (self.module, self.cls, self.node.name) if part)


class Scanner:
    def __init__(self, sources):
        self.paths = {}
        self.aliases = {}
        self.models = set()
        self.parents = {}
        self.owners = {}
        self.nodes = defaultdict(list)
        self.functions = {}
        for path, source in sources.items():
            module = ".".join(Path(path).with_suffix("").parts)
            if module.endswith(".__init__"):
                module = module[:-9]
            tree = ast.parse(source, filename=path)
            self.paths[module] = path
            aliases = {}
            for node in ast.walk(tree):
                for child in ast.iter_child_nodes(node):
                    self.parents[child] = node
                if isinstance(node, ast.ImportFrom):
                    package = module.split(".") if Path(path).name == "__init__.py" else module.split(".")[:-1]
                    prefix = ".".join(package[:len(package) - node.level + 1]) if node.level else ""
                    target = ".".join(part for part in (prefix, node.module) if part)
                    for alias in node.names:
                        aliases[alias.asname or alias.name] = target + "." + alias.name
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        aliases[alias.asname or alias.name.split(".")[0]] = (
                            alias.name if alias.asname else alias.name.split(".")[0])
            self.aliases[module] = aliases
            for node in tree.body:
                if isinstance(node, ast.ClassDef):
                    if any(name(base).split(".")[-1] in {"Model", "AbstractUser", "AbstractBaseUser"}
                           for base in node.bases):
                        self.models.add(module + "." + node.name)
                    for method in node.body:
                        if isinstance(method, FUNCTIONS):
                            self.add_function(Function(module, method, node.name))
                elif isinstance(node, FUNCTIONS):
                    self.add_function(Function(module, node))

    def add_function(self, function):
        self.functions[function.key] = function

        def visit(node):
            self.owners[node] = function
            self.nodes[function.key].append(node)
            for child in ast.iter_child_nodes(node):
                if not isinstance(child, FUNCTIONS + (ast.ClassDef, ast.Lambda)):
                    visit(child)

        for statement in function.node.body:
            visit(statement)

    def assignments(self, variable, before, function):
        for node in reversed(self.nodes[function.key]):
            if getattr(node, "lineno", 0) >= before:
                continue
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any(isinstance(target, ast.Name) and target.id == variable for target in targets):
                    yield node.value

    def infer(self, expr, function, bindings, depth=0):
        if expr is None or depth > 10:
            return None
        infer = lambda node: self.infer(node, function, bindings, depth + 1)
        if isinstance(expr, ast.Name):
            assigned = next(self.assignments(expr.id, expr.lineno, function), None)
            if assigned is not None:
                return infer(assigned)
            if expr.id in bindings:
                return bindings[expr.id]
            target = self.aliases[function.module].get(expr.id, function.module + "." + expr.id)
            if target in self.models:
                return Value("model", target)
        elif isinstance(expr, ast.Attribute):
            value = infer(expr.value)
            if value and value.kind == "model" and expr.attr in {"objects", "_default_manager"}:
                return Value("queryset", value.model)
        elif isinstance(expr, ast.Subscript) and isinstance(expr.slice, ast.Slice):
            return infer(expr.value)
        elif isinstance(expr, ast.Call):
            if isinstance(expr.func, ast.Name) and expr.args and expr.func.id in MATERIALIZE:
                value = infer(expr.args[0])
                if value:
                    return Value("materialized", value.model)
            if isinstance(expr.func, ast.Attribute):
                value = infer(expr.func.value)
                if value and value.kind == "queryset" and expr.func.attr in BUILDERS | {"values", "values_list"}:
                    return value
        return None

    def loop(self, node):
        child = node
        parent = self.parents.get(child)
        while parent is not None:
            if isinstance(parent, FUNCTIONS + (ast.Lambda,)):
                return None
            if isinstance(parent, LOOPS):
                if isinstance(parent, (ast.For, ast.AsyncFor)) and child in [parent.iter, *parent.orelse]:
                    pass
                elif isinstance(parent, COMPREHENSIONS) and child in parent.generators:
                    if child is not parent.generators[0]:
                        return parent
                else:
                    return parent
            child, parent = parent, self.parents.get(parent)
        return None

    def depends(self, node, function, dependencies, seen=frozenset()):
        if node is None:
            return False
        for part in ast.walk(node):
            if not isinstance(part, ast.Name):
                continue
            if part.id in dependencies:
                return True
            if part.id not in seen:
                assigned = next(self.assignments(part.id, node.lineno, function), None)
                if assigned is not None and self.depends(assigned, function, dependencies, seen | {part.id}):
                    return True
        return False

    def reviewed(self, node, function, loop=None):
        for decorator in function.node.decorator_list:
            called = decorator.func if isinstance(decorator, ast.Call) else decorator
            if name(called).split(".")[-1] in {"ignore_query_checks", "query_location_limit"}:
                return True
        crossed_loop = False
        parent = self.parents.get(node)
        while parent is not None and parent is not function.node:
            crossed_loop |= parent is loop
            if isinstance(parent, ast.With):
                for item in parent.items:
                    expr = item.context_expr
                    called = name(expr.func) if isinstance(expr, ast.Call) else name(expr)
                    if called.split(".")[-1] in {"ignore_query_checks", "query_location_limit"}:
                        return True
                    if not crossed_loop and called.split(".")[-1] == "count_query_locations":
                        return True
            parent = self.parents.get(parent)
        return False

    def query(self, node, function, bindings):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr in READS:
                receiver = self.infer(node.func.value, function, bindings)
                if receiver and receiver.kind == "queryset":
                    return receiver.model + "." + node.func.attr + "()"
            if isinstance(node.func, ast.Name) and node.func.id in EVALUATE and node.args:
                receiver = self.infer(node.args[0], function, bindings)
                if receiver and receiver.kind == "queryset":
                    return f"{node.func.id}({receiver.model} queryset)"
        parent = self.parents.get(node)
        if isinstance(parent, (ast.For, ast.AsyncFor, ast.comprehension)) and node is parent.iter:
            receiver = self.infer(node, function, bindings)
            if receiver and receiver.kind == "queryset":
                return f"iterate {receiver.model} queryset"
        return None

    def resolve(self, call, function, bindings, dependencies):
        parts = name(call.func).split(".")
        method = len(parts) == 2 and parts[0] == "self" and function.cls
        if method:
            key = ".".join((function.module, function.cls, parts[1]))
        else:
            key = self.aliases[function.module].get(parts[0], function.module + "." + parts[0])
            if len(parts) > 1:
                key += "." + ".".join(parts[1:])
        target = self.functions.get(key)
        if target is None:
            return None, {}, set()
        formals = target.node.args.posonlyargs + target.node.args.args
        if method:
            formals = formals[1:]
        actuals = dict(zip((formal.arg for formal in formals), call.args))
        actuals.update({kw.arg: kw.value for kw in call.keywords if kw.arg})
        child_bindings = {arg: value for arg, expr in actuals.items()
                          if (value := self.infer(expr, function, bindings)) is not None}
        child_deps = {arg for arg, expr in actuals.items() if self.depends(expr, function, dependencies)}
        return target, child_bindings, child_deps

    def effects(self, function, bindings, dependencies, depth, chain):
        if any(isinstance(decorator, ast.Call) and name(decorator.func).split(".")[-1] == "count_query_locations"
               for decorator in function.node.decorator_list):
            return
        for node in self.nodes[function.key]:
            if self.reviewed(node, function):
                continue
            query = self.query(node, function, bindings)
            if query and self.depends(node, function, dependencies):
                yield function, node, query, chain
            if depth and isinstance(node, ast.Call):
                target, child_bindings, child_deps = self.resolve(node, function, bindings, dependencies)
                if target and target.key not in [key for key, _ in chain]:
                    yield from self.effects(target, child_bindings, child_deps, depth - 1,
                                            chain + [(target.key, node.lineno)])

    def scan(self, helper_depth=2):
        reports = {}
        for node, function in self.owners.items():
            loop = self.loop(node)
            if loop is None or isinstance(loop, ast.While) or self.reviewed(node, function, loop):
                continue
            targets = ([generator.target for generator in loop.generators]
                       if isinstance(loop, COMPREHENSIONS) else [loop.target])
            dependencies = {part.id for target in targets for part in ast.walk(target) if isinstance(part, ast.Name)}
            effects = []
            query = self.query(node, function, {})
            if query and self.depends(node, function, dependencies):
                effects.append((function, node, query, []))
            if helper_depth and isinstance(node, ast.Call):
                target, bindings, child_deps = self.resolve(node, function, {}, dependencies)
                if target:
                    effects.extend(self.effects(target, bindings, child_deps, helper_depth - 1,
                                                [(target.key, node.lineno)]))
            for owner, sink, effect, chain in effects:
                key = (self.paths[function.module], loop.lineno)
                report = reports.setdefault(
                    key, {"file": key[0], "line": key[1], "function": function.key, "queries": []})
                evidence = {"file": self.paths[owner.module], "line": sink.lineno, "query": effect,
                            "via": [{"function": fn, "line": line} for fn, line in chain]}
                if evidence not in report["queries"]:
                    report["queries"].append(evidence)
        return [reports[key] for key in sorted(reports)]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="*", help="Limit reports to these files/directories; helpers are still indexed.")
    parser.add_argument("--json", action="store_true", help="Print structured reports.")
    parser.add_argument("--helper-depth", type=int, default=2, choices=range(5),
                        help="Follow 0–4 helper calls (default: 2).")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    git_executable = shutil.which("git")
    if git_executable is None:
        parser.error("Git is required to list tracked source files.")
    # Fixed, read-only Git command; no shell or user-controlled arguments.
    files = subprocess.check_output(  # nosec B603
        [git_executable, "ls-files", "*.py"], cwd=root, text=True).splitlines()
    sources = {}
    for file in files:
        path = Path(file)
        if path.stem.startswith(("test_", "tests")) or path.name == "admin.py":
            continue
        if any(part in {"migrations", "tests", "sentry", "tools"} for part in path.parts):
            continue
        sources[file] = (root / file).read_text()
    try:
        reports = Scanner(sources).scan(args.helper_depth)
    except SyntaxError as exc:
        parser.error(f"{exc.filename}:{exc.lineno}: {exc.msg}")
    if args.paths:
        try:
            paths = [Path(path).resolve().relative_to(root) for path in args.paths]
        except ValueError:
            parser.error("Report paths must be inside the repository.")
        reports = [report for report in reports if any(Path(report["file"]).is_relative_to(path) for path in paths)]
    if args.json:
        print(json.dumps(reports, indent=2))
    else:
        for report in reports:
            print(f"{report['file']}:{report['line']}: N101 per-item queries in {report['function']}")
            for query in report["queries"]:
                via = " -> ".join(f"{step['function']}:{step['line']}" for step in query["via"])
                print(f"  {query['file']}:{query['line']}: {query['query']}" + (f" via {via}" if via else ""))
        print(f"{len(reports)} loops to review.")
    return bool(reports)


if __name__ == "__main__":
    raise SystemExit(main())
