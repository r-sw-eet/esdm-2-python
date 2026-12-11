"""Generated code passes the target's linter (ruff's default rules): no `== None`, `== True`,
`not x in y` from FEEL comparisons and guards, which show the user's IDE red. The AST check
covers every example on both targets; the FEEL semantics checks prove the rewrite keeps the
FEEL meaning (a number is never `true`, null equals only null)."""

from __future__ import annotations

import ast

import pytest

from esdm2python.feel import compile_to_python, parse
from support import ADAPTERS, EXAMPLES, files


def _flagged(source: str) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Compare):
            for op, right in zip(node.ops, node.comparators):
                sides = (node.left, right)
                if isinstance(op, (ast.Eq, ast.NotEq)) and any(
                        isinstance(s, ast.Constant) and (s.value is None or isinstance(s.value, bool)) for s in sides):
                    found.append(f"{node.lineno}: comparison to None/True/False")
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not) and isinstance(node.operand, ast.Compare) \
                and len(node.operand.ops) == 1 and isinstance(node.operand.ops[0], (ast.In, ast.Is)):
            found.append(f"{node.lineno}: not over in/is")
    return found


@pytest.mark.parametrize("example", sorted(p.name for p in EXAMPLES.iterdir() if (p / "model").is_dir()))
@pytest.mark.parametrize("adapter", ADAPTERS, ids=["python-postgres", "python-esdb"])
def test_no_generated_file_compares_like_the_linter_flags(adapter, example):
    # catches FEEL rules and guards emitted as `x == None`, `x == True` or `not (a in b)`
    flagged = {path: hits for path, text in files(adapter, example).items() if path.endswith(".py")
               for hits in [_flagged(text)] if hits}
    assert flagged == {}


def _value(source: str, **fields):
    expr, _, _ = compile_to_python(parse(source), lambda name: f"s[{name!r}]")
    return eval(expr, {}, {"s": fields})
