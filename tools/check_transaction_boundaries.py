#!/usr/bin/env python3
"""Run on demand to find code-review candidates. See tools/transaction-review.md."""

import argparse
import ast
from pathlib import Path
import subprocess  # nosec B404


def name(node):
    return ast.unparse(node) if node is not None else ""


def called(node):
    return name(node.func).rsplit(".", 1)[-1] if isinstance(node, ast.Call) else ""


def is_lookup(node):
    return called(node) in {"get_object", "get_object_or_404"} or (
        called(node) in {"get", "first", "last", "latest", "earliest"}
        and ".objects." in name(node))


def merge(*states):
    keys = set().union(*(state.keys() for state in states))
    return {key: set().union(*(state.get(key, set()) for state in states)) for key in keys}


class FunctionScan:
    def __init__(self, function):
        self.function = function
        self.arguments = {arg.arg for arg in function.args.posonlyargs + function.args.args + function.args.kwonlyargs}
        self.findings = set()
        self.next_transaction = 0

    def value(self, node, state, transaction):
        if is_lookup(node):
            return {(node.lineno, transaction)}
        if isinstance(node, ast.Call):
            instance = next((kw.value for kw in node.keywords if kw.arg == "instance"), None)
            if instance is None and (called(node) == "get_serializer" or called(node).endswith("Serializer")):
                instance = node.args[0] if node.args else None
            if instance is not None:
                # A bound form/serializer may receive an object loaded by a decorator or caller.
                if isinstance(instance, ast.Name) and instance.id in self.arguments:
                    return state.get(instance.id, {(node.lineno, 0)})
                return self.value(instance, state, transaction)
        return state.get(name(node), set())

    def expressions(self, node, state, transaction):
        if isinstance(node, (ast.Lambda, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            receiver = name(node.func.value)
            if node.func.attr == "save" and transaction:
                no_write = any(kw.arg == "commit" and isinstance(kw.value, ast.Constant)
                               and kw.value.value is False for kw in node.keywords)
                if not no_write:
                    for origin, previous in state.get(receiver, set()):
                        if previous != transaction:
                            self.findings.add((node.lineno, origin))
        for child in ast.iter_child_nodes(node):
            self.expressions(child, state, transaction)

    def block(self, statements, state, transaction):
        state = state.copy()
        for statement in statements:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(statement, (ast.With, ast.AsyncWith)):
                inner_transaction = transaction
                if any(called(item.context_expr) == "immediate_atomic" for item in statement.items):
                    if not transaction:
                        self.next_transaction += 1
                        inner_transaction = self.next_transaction
                state = self.block(statement.body, state, inner_transaction)
            elif isinstance(statement, ast.If):
                self.expressions(statement.test, state, transaction)
                state = merge(self.block(statement.body, state, transaction),
                              self.block(statement.orelse, state, transaction))
            elif isinstance(statement, (ast.For, ast.AsyncFor, ast.While, ast.Try, ast.TryStar, ast.Match)):
                # Keep the unrefreshed path: these constructs need more control-flow analysis to prove a refetch.
                bodies = [getattr(statement, attr, []) for attr in ("body", "orelse", "finalbody")]
                bodies += [handler.body for handler in getattr(statement, "handlers", [])]
                bodies += [case.body for case in getattr(statement, "cases", [])]
                state = merge(state, *(self.block(body, state, transaction) for body in bodies))
            elif isinstance(statement, (ast.Assign, ast.AnnAssign)):
                if statement.value is None:
                    continue
                self.expressions(statement.value, state, transaction)
                value = self.value(statement.value, state, transaction)
                targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
                for target in targets:
                    key = name(target)
                    if key.endswith(".instance"):
                        key = key[:-len(".instance")]
                    state[key] = value
            else:
                if (isinstance(statement, ast.Expr) and called(statement.value) == "refresh_from_db"
                        and isinstance(statement.value.func, ast.Attribute)):
                    receiver = name(statement.value.func.value)
                    state[receiver] = {(statement.lineno, transaction)}
                self.expressions(statement, state, transaction)
        return state


def scan(source):
    findings = []
    for function in ast.walk(ast.parse(source)):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        # All local reads already happen under the writer lock in a decorated function.
        if any(called(decorator) in {"immediate_atomic", "atomic_for_request_method"}
               for decorator in function.decorator_list):
            continue
        scanner = FunctionScan(function)
        scanner.block(function.body, {}, 0)
        findings.extend((line, origin, function.name) for line, origin in sorted(scanner.findings))
    return sorted(findings)


def git(*args):
    # Local developer command: use their Git executable and pass arguments without a shell.
    return subprocess.check_output(["git", *args], text=True)  # nosec B603 B607


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", help="files or directories, relative to the repository root")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--base", help="scan working-tree files changed since the merge base with this ref")
    selection.add_argument("--revision", help="scan committed source at this ref instead of the working tree")
    args = parser.parse_args()
    if args.base and args.paths:
        parser.error("use --base or paths, not both")
    root = Path(__file__).resolve().parent.parent
    if Path.cwd() != root:
        parser.error("run from the repository root")
    if args.base:
        base = git("merge-base", args.base, "HEAD").strip()
        paths = git("diff", "--name-only", "--diff-filter=ACMR", "-z", base, "--", "*.py").split("\0")
        paths += git("ls-files", "--others", "--exclude-standard", "-z", "--", "*.py").split("\0")
    elif args.revision:
        paths = git("ls-tree", "-r", "--name-only", "-z", args.revision, "--", *args.paths).split("\0")
    else:
        paths = git("ls-files", "--cached", "--others", "--exclude-standard", "-z", "--",
                    *(args.paths or ["."])).split("\0")
    count = 0
    scanned = 0
    for path in sorted(set(paths)):
        parts = Path(path).parts
        if not path.endswith(".py") or any(part in {"migrations", "sentry", "tests"} for part in parts):
            continue
        if Path(path).name == "admin.py" or Path(path).stem.startswith(("test_", "tests")):
            continue
        source = git("show", f"{args.revision}:{path}") if args.revision else Path(path).read_text()
        scanned += 1
        lines = source.splitlines()
        for line, origin, function in scan(source):
            count += 1
            print(f"{path}:{line}: {function}: save uses an object read or bound at line {origin}")
            print(f"  {origin}: {lines[origin - 1].strip()}")
            print(f"  {line}: {lines[line - 1].strip()}")
    print(f"{count} review candidates in {scanned} files. See tools/transaction-review.md; absence proves nothing.")


if __name__ == "__main__":
    main()
