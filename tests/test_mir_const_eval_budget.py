from __future__ import annotations

import pytest

from piton.hir import HIRKind, UnOp, hir_binop, hir_const
from piton.lower import lower_cst_to_hir
from piton.mir import MIRLowerer, MIRLoweringError, lower_hir_to_mir
from piton.parser import parse


def _lower_source(source: str):
    return lower_hir_to_mir(lower_cst_to_hir(parse(source)))


@pytest.mark.parametrize(
    "expression",
    [
        hir_binop(hir_const(2), "**", hir_const(1_000_000_000)),
        hir_binop(hir_const(1), "<<", hir_const(1_000_000_000)),
        hir_binop(hir_const("x"), "*", hir_const(1_000_000_000)),
        hir_binop(hir_const("%1000000000s"), "%", hir_const("x")),
    ],
    ids=["power", "left-shift", "string-repeat", "percent-width"],
)
def test_amplifying_operations_are_rejected_before_evaluation(expression):
    with pytest.raises(MIRLoweringError, match="compile-time evaluation budget"):
        MIRLowerer()._try_fold_const_expr(expression)


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        (hir_binop(hir_const(2), "**", hir_const(18)), 262_144),
        (hir_binop(hir_const("ab"), "*", hir_const(3)), "ababab"),
        (hir_binop(hir_const("x"), "+", hir_const("y")), "xy"),
        (hir_binop(hir_const(9), "//", hir_const(2)), 4),
        (hir_binop(hir_const("%04d"), "%", hir_const(7)), "0007"),
    ],
    ids=["power", "string-repeat", "concatenation", "division", "percent-format"],
)
def test_bounded_constant_defaults_still_fold(expression, expected):
    assert MIRLowerer()._try_fold_const_expr(expression) == (True, expected)


def test_nested_expression_depth_is_bounded():
    expression = hir_const(1)
    for _ in range(65):
        expression = UnOp(kind=HIRKind.UNOP, op="+", operand=expression)

    with pytest.raises(MIRLoweringError, match="compile-time evaluation budget"):
        MIRLowerer()._try_fold_const_expr(expression)


def test_signature_prescan_reuses_cached_fold():
    expression = hir_binop(hir_const(2), "**", hir_const(18))
    lowerer = MIRLowerer()

    assert lowerer._try_fold_const_expr(expression) == (True, 262_144)
    operations_left = lowerer._const_eval_budget.operations_left
    retained_bytes_left = lowerer._const_eval_budget.retained_bytes_left
    assert lowerer._try_fold_const_expr(expression) == (True, 262_144)
    assert lowerer._const_eval_budget.operations_left == operations_left
    assert lowerer._const_eval_budget.retained_bytes_left == retained_bytes_left


def test_over_budget_default_stops_mir_lowering():
    source = "funcion f(valor=2 ** 1000000000):\n    devolver valor\n"

    with pytest.raises(MIRLoweringError, match="compile-time evaluation budget"):
        _lower_source(source)


def test_bounded_default_remains_in_mir():
    source = "funcion f(valor=2 ** 18):\n    devolver valor\n"

    module = _lower_source(source)
    function = next(item for item in module.functions if item.name == "f")
    assert function.defaults == [262_144]
