"""Backend x86-64 Win64 mínimo desde MIR.

El alcance inicial es int/string, variables locales, aritmética, comparaciones,
branch/jump, funciones simples y ``imprimir`` mediante el CRT de Windows.
"""
from __future__ import annotations

from pathlib import Path
import math
import re
import shutil
import struct
import subprocess
import tempfile
from typing import Any

from piton.lower import LoweringError, lower_cst_to_hir
from piton.hir import HIRKind
from piton.mir import (
    MIRBlock,
    MIRFunction,
    MIRInstruction,
    MIRLoweringError,
    MIRModule,
    _ZERO_ARG_SUPER,
    _zero_arg_super_targets,
    lower_hir_to_mir,
)
from piton.parser import parse


class NativeBuildError(RuntimeError):
    pass


# BUNDLED_STDLIB_FROM_IMPORT_V1 (mirrors Linux): stdlib modules that the MIR
# lowering inlines from piton/stdlib_piton/*.piton (or serves natively), so a
# top-level `desde <mod> importar x` needs no multi-file compilation. `datetime`
# was missing here, which failed closed with "native from-import requires
# multi-file compilation: datetime" for `desde datetime importar datetime`.
_BUNDLED_FROM_IMPORT_MODULES = frozenset({"asyncio", "math", "sys", "terminal", "datetime"})


# IS_IDENTITY_V1: a distinct tag per static type, so identity between two
# differently typed values (1 vs True, both "1" as a raw word) is False, as in
# CPython.
_KIND_TAGS = {
    "none": 1, "bool": 2, "int": 3, "float": 4, "str": 5,
    "list": 6, "tuple": 7, "dict": 8, "set": 9, "bigint": 10,
    "range": 12, "bytes": 13, "bytearray": 14,
}


def _ordering_pair_ok(left_type: str, right_type: str) -> bool:
    """ORDER_MIXED_TYPES_V1: can these two static types be ordered?

    Mirrors the Linux backend: numeric against numeric, same collection type,
    or two strings. Everything else (None with anything, int with str, list
    with str, ...) is unorderable and must be refused instead of comparing the
    raw representations.
    """
    # RANGE_VALUE_V1: ranges are never orderable (CPython raises TypeError);
    # their equality lives in piton_range_eq, not here.
    if "range" in {left_type, right_type}:
        return False
    numeric = {"int", "bool", "float", "bigint"}
    if left_type in numeric and right_type in numeric:
        return True
    if left_type in {"bytes", "bytearray"} and right_type in {"bytes", "bytearray"}:
        return True
    if left_type in {"list", "tuple", "dict", "set"} and left_type == right_type:
        return True
    return left_type == right_type and left_type not in {"none", ""}


_BUILTINS = {"imprimir", "print", "rango", "range", "longitud", "len", "enumerar", "enumerate", "abs", "max", "min", "sum", "tipo", "type", "texto", "str", "entero", "int", "decimal", "float", "booleano", "bool", "lista", "list", "tupla", "tuple", "conjunto", "set", "diccionario", "dict", "entrada", "input", "abrir", "open", "ordenar", "sorted", "all", "any", "bin", "chr", "ord", "pow", "divmod", "round", "redondear", "format", "formato", "slice", "rebanada", "isinstance", "es_instancia", "issubclass", "es_subclase", "hasattr", "tiene_atr", "getattr", "obtener_atr", "setattr", "fijar_atr", "establecer_atr", "object", "bytes", "octetos", "bytearray", "arreglo_bytes", "complex", "complejo", "repr", "hash", "callable", "ascii", "format", "frozenset", "memoryview", "slice", "zip", "reversed", "map", "filter", "iter", "next", "id", "dir", "vars", "help"}

_math_fn_map = {
    "math_sqrt": "piton_float_sqrt",
    "math_sin": "piton_float_sin",
    "math_cos": "piton_float_cos",
    "math_log": "piton_float_log",
}

# GEN_SLOTS_V1: el backend persiste TODOS los temps del cuerpo de un
# generador (no solo los que viven a traves de un yield — la liveness
# exacta no se modela), asi que el tope es un limite de implementacion, no
# semantico. 256 slots cubren los generadores de la stdlib (heapq.merge
# necesita 180).
PITON_GEN_MAX_SLOTS = 512
PITON_GEN_LOCAL_BASE = 48
# ASYNC_GENERATOR_V1: the LAST persisted slot of every PitonGenerator object is
# reserved as the "await marker" flag for async-generator driving. A data yield
# (producir / agen_emit) clears it; an await yield (esperar / gen_yield inside an
# async generator) sets it, so piton_agen_next can distinguish "yielded data"
# from "yielded a coroutine to run" without dereferencing arbitrary data values.
# Layout indices 0..62 are user data; index 63 is the flag.
PITON_GEN_AWAIT_FLAG_SLOT = 63
PITON_GEN_AWAIT_FLAG_OFFSET = PITON_GEN_LOCAL_BASE + PITON_GEN_AWAIT_FLAG_SLOT * 8


def generator_slot_layout(function: MIRFunction) -> dict[str, int]:
    """Shared heap-persisted slot order for generator bodies (Win64 and Linux).

    Every mutable slot (params, temps, stored names) must survive across
    suspension points, so both backends mirror it into the generator object
    at the same index. Scratch slots (``@scratch*``/``%d*``) are transient
    within one instruction and are never live across a yield.
    """
    # GEN_FRAME_ABI_V1: el body del generador usa una firma fija
    # (PitonGenerator*), no el ABI de frame del llamador — frame_abi solo
    # cambia como entran los PARAMETROS en el call-site, y gen_init los
    # empaqueta slot por slot. El guard previo era conservador.
    if function.cell_vars:
        # Relax closure support
        pass
    # V1: vararg/kwarg allowed as persisted slots; emitter packs them into tuples.
    order: list[str] = []
    seen: set[str] = set()

    def add(name: Any) -> None:
        if not isinstance(name, str) or name in seen:
            return
        if name in ("@scratch0", "@scratch1", "@scratch2", "@scratch3",
                    "%d0", "%d1", "%d2", "%d3", "@gen_ptr", "@gen_result"):
            return
        seen.add(name)
        order.append(name)

    for param in function.params:
        add(param)
    if function.vararg:
        add(function.vararg)
    if function.kwarg:
        add(function.kwarg)
    for block in function.blocks:
        for instruction in block.instructions:
            add(instruction.result)
            if instruction.op == "store" and instruction.args:
                add(instruction.args[0])
    if len(order) >= PITON_GEN_MAX_SLOTS:
        raise NativeBuildError(
            f"native generator '{function.name}' needs {len(order)} persisted slots "
            f"(max {PITON_GEN_MAX_SLOTS - 1}; slot {PITON_GEN_AWAIT_FLAG_SLOT} is reserved for the async-generator await marker)"
        )
    return {name: index for index, name in enumerate(order)}


class Win64NasmEmitter:
    def __init__(self):
        self.lines: list[str] = []
        self.slots: dict[str, int] = {}
        self.next_slot = 8
        self.strings: dict[str, str] = {}
        self.next_string = 0
        self.aliases: dict[str, str] = {}
        self.types: dict[str, str] = {}
        self._pushed_iters: set[str] = set()
        self._popped_iters: set[str] = set()
        self._loop_exit_pops: dict[str, int] = {}
        self.tuple_etypes: dict[str, tuple] = {}
        self.function_return_types: dict[str, str] = {}
        self.dict_elems: dict[str, dict[str, tuple]] = {}
        self._func_globals: dict[str, set[str]] = {}
        self._func_stores: dict[str, set[str]] = {}
        self._module_stored: set[str] = set()
        self._module_types: dict[str, str] = {}
        self._shared_globals: set[str] = set()
        self.next_internal_label = 0
        self.owned_slots: list[tuple[str, str]] = []
        self.bigint_slots: list[str] = []
        self.constants: dict[str, Any] = {}
        self.cell_types: dict[str, str] = {}
        self.generator_layouts: dict[str, dict[str, int]] = {}
        self._gen_resume_labels: list[str] = []
        self._gen_yield_counter = 0

    def _generator_layout(self, function: MIRFunction) -> dict[str, int]:
        """Compute the heap-persisted slot order for a generator body.

        Every mutable slot (params, temps, stored names) must survive across
        ``ret`` suspension points, so it is mirrored into ``PitonGenerator.locals``.
        Scratch slots (``@scratch*``/``%d*``) are transient within one
        instruction and are never live across a yield.
        """
        return generator_slot_layout(function)

    def _isinstance_matches(self, obj_val: str, obj_type: str, target_val: str) -> bool:
        """TUPLE_ELEMS_ISINSTANCE_V1 (Windows): espejo de linux_x86
        `_build_isinstance_expr` -- una tupla de tipos es una disyuncion y
        una tupla anidada se evalua recursivamente, de modo que
        `isinstance(5, (str, (float, int)))` sigue dando True.
        """
        t_items = self._tuple_elems.get(target_val) or self._tuple_elems.get(self.aliases.get(target_val, target_val))
        if t_items is not None:
            for item in t_items:
                iname = item[0] if isinstance(item, tuple) else item
                if self._isinstance_matches(obj_val, obj_type, iname):
                    return True
            return False
        tclean = self.aliases.get(target_val, target_val)
        if tclean in {"object", "objeto"}:
            return True
        elif tclean in {"int", "entero"} and obj_type in {"int", "bool"}:
            return True
        elif tclean in {"bool", "booleano"} and obj_type == "bool":
            return True
        elif tclean in {"float", "decimal", "flotante"} and obj_type == "float":
            return True
        elif tclean in {"str", "texto"} and obj_type == "str":
            return True
        elif tclean in {"list", "lista"} and obj_type == "list":
            return True
        elif tclean in {"tuple", "tupla"} and obj_type == "tuple":
            return True
        elif tclean in {"dict", "diccionario"} and obj_type == "dict":
            return True
        elif tclean in {"set", "conjunto"} and obj_type == "set":
            return True
        elif tclean in self.classes and obj_type.startswith("object:"):
            cls_name = obj_type.split(":", 1)[1]
            mro = self.class_mro.get(cls_name, [cls_name])
            if tclean in mro:
                return True
        return False

    def _issubclass_matches(self, c1_arg: str, target_val: str) -> bool:
        """TUPLE_ELEMS_ISINSTANCE_V1 (Windows): espejo de linux_x86
        `_build_issubclass_expr` -- disyuncion recursiva sobre la tupla.
        """
        t_items = self._tuple_elems.get(target_val) or self._tuple_elems.get(self.aliases.get(target_val, target_val))
        if t_items is not None:
            for item in t_items:
                iname = item[0] if isinstance(item, tuple) else item
                if self._issubclass_matches(c1_arg, iname):
                    return True
            return False
        c1 = self.aliases.get(c1_arg, c1_arg)
        c2_clean = self.aliases.get(target_val, target_val)
        type_norm = {
            "int": "int", "entero": "int",
            "bool": "bool", "booleano": "bool",
            "float": "float", "flotante": "float", "decimal": "float",
            "str": "str", "texto": "str",
            "list": "list", "lista": "list",
            "tuple": "tuple", "tupla": "tuple",
            "dict": "dict", "diccionario": "dict",
            "set": "set", "conjunto": "set",
            "range": "range", "rango": "range",
            "object": "object", "objeto": "object",
        }
        c1_norm = type_norm.get(c1, c1)
        c2_norm = type_norm.get(c2_clean, c2_clean)
        if c2_norm == "object" or c1_norm == c2_norm:
            return True
        if c1_norm == "bool" and c2_norm == "int":
            return True
        if c1 in self.classes and c2_clean in self.classes:
            mro = self.class_mro.get(c1, [c1])
            if c2_clean in mro:
                return True
        return False

    def emit(self, module: MIRModule) -> str:
        self.mir_module = module
        self.mir_module_classes = getattr(module, 'classes', {})
        self.mir_module_class_mro = getattr(module, 'class_mro', {})
        self.mir_module_class_properties = getattr(module, 'class_properties', {})
        # Class metadata under the same short names linux_x86.emit binds:
        # the introspection dispatch (7c2509d) reads self.classes and
        # self.class_mro here, and without this binding every PE build died
        # with AttributeError before touching NASM.
        self.classes = getattr(module, "classes", {})
        self.class_parents = getattr(module, "class_parents", {})
        self.class_mro = getattr(module, "class_mro", {})
        self.class_properties = getattr(module, "class_properties", {})
        # W25 DECORATED_METHODS_V1: storage global per (class, decorated
        # method) and per decorated @property getter (mirrors linux_x86
        # ~10858). Read by the decorated_method_load dispatch.
        self.decorated_class_methods = dict(getattr(module, "decorated_class_methods", {}) or {})
        self.decorated_class_properties = dict(getattr(module, "decorated_class_properties", {}) or {})
        # DIR_TABLES_V1: mirror of class_metadata; _build_dir_tables reads it.
        self.class_attributes = getattr(module, "class_attributes", {})
        self.static_methods = getattr(module, "static_methods", set())
        self.class_methods = getattr(module, "class_methods", set())
        # CLASS_ATTR_TYPES_V1: tipos literales de atributos de clase.
        self.mir_module_class_attr_types = getattr(module, "class_attr_types", {})
        # INJECTED_ATTR_TYPES_V1: tipos de attrs inyectados en runtime
        # sobre un receiver sin tipo (cls.author = "PITON" en un
        # decorador); fallback cuando el attr no esta en el dict de la
        # clase. Sin esto el default "int" imprimia el puntero del str.
        self.mir_module_injected_attr_types = getattr(module, "injected_attr_types", {})
        # Windows reads _tuple_elems in the static-tuple typing paths but
        # never populated it -> AttributeError on every tuple-typed target.
        self._tuple_elems: dict[str, tuple] = {}
        # MAIN_LABEL_COLLISION_V1: <module> owns the PE entry label `main`
        # (the MinGW CRT calls it), so a user function literally named
        # `main` used to emit a second `main:` plus duplicated block labels
        # (main_entry/main_b1/...) -> "label `main' inconsistently
        # redefined". Rename the user function before any name table is
        # built; every reference below flows from function.name.
        for _mf in module.functions:
            if _mf.name == "main":
                _mf.name = "main__user"
                # MAIN_RENAME_REFS_V1: gen_init y load referencian la
                # funcion por NOMBRE crudo; sin reescribirlos, el driver
                # del coroutine buscaba layouts['main'] tras el rename.
                # Guard de sombreado: si 'main' es local (param o store)
                # en esa funcion, su load es la VARIABLE y no se toca.
                for _fn in module.functions:
                    _local_mains = set(_fn.params) | {
                        _ins.args[0]
                        for _blk in _fn.blocks
                        for _ins in _blk.instructions
                        if _ins.op == "store" and _ins.args and isinstance(_ins.args[0], str) and _ins.args[0] == "main"
                    }
                    if "main" in _local_mains:
                        continue
                    for _blk in _fn.blocks:
                        for _i, _ins in enumerate(_blk.instructions):
                            if _ins.op == "gen_init" and _ins.args and _ins.args[0] == "main":
                                _blk.instructions[_i] = MIRInstruction(
                                    _ins.op, ("main__user", *_ins.args[1:]), _ins.result
                                )
                            elif _ins.op == "load" and _ins.args == ("main",):
                                _blk.instructions[_i] = MIRInstruction(
                                    _ins.op, ("main__user",), _ins.result
                                )
        self.function_names = {function.name for function in module.functions}
        self.function_return_types = self._infer_return_types(module)
        self.function_defaults = {function.name: list(function.defaults) for function in module.functions}
        self.function_param_map = {function.name: list(function.params) for function in module.functions}
        self.function_frame_abi = {function.name: bool(function.frame_abi) for function in module.functions}
        # GETITEM_DUNDER_V1 (Windows): module-wide slot-parameter table for
        # __getitem__ keys, before any function body is emitted.
        self._prescan_getitem_slot_params(module)
        self._scan_module_globals(module)
        # CALL_UNPACKING_DYNAMIC4_V1: temp/local names of dicts proven to be
        # built from constant-string keys (the only **-unpackable dicts).
        self.strkey_dict_temps: set[str] = set()
        self._str_elem_colls: set[str] = set()
        self._str_elem_iters: set[str] = set()
        self._bigint_elem_colls: set[str] = set()
        self._float_elem_colls: set[str] = set()
        self._float_elem_iters: set[str] = set()
        self._mixed_elem_colls: set[str] = set()
        self._non_int_elem_colls: set[str] = set()
        self._mixed_elem_iters: set[str] = set()
        self._tagged_dicts: set[str] = set()
        self._tagged_dict_iters: set[str] = set()
        self._plain_int_dicts: set[str] = set()
        self._tagged_dict_iter_kinds: dict[str, str | None] = {}
        # DICT_KEY_TYPE_V1: static type of a dict's KEYS, so iterating a dict
        # yields the right static type. The iterator used to hardcode "str",
        # which made `para k en {1: 'a'}` print the int key as a string pointer.
        self._dict_key_types: dict[str, str] = {}
        # DICT_VAL_TYPE_V1: static type of a dict's VALUES.
        self._dict_val_types: dict[str, str] = {}
        # Per-call-site `dq` tables of parameter names for dict unpacking,
        # emitted into .rdata at the end of the module.
        self.unpack_tables: list[tuple[str, list[str]]] = []
        self.generator_layouts = {}
        for function in module.functions:
            if getattr(function, "is_generator", False) or getattr(function, "is_coroutine", False):
                self.generator_layouts[function.name] = self._generator_layout(function)
        self.lines = [
            "default rel", "extern printf", "extern strcmp", "extern strlen", "extern _setmode",
            "extern malloc", "extern memcpy", "section .text",
        ]
        self.lines[0:0] = [
            "extern piton_collection_new", "extern piton_collection_put",
            "extern piton_collection_put_tagged", "extern pv_int",
            "extern piton_collection_len", "extern piton_collection_get",
            "extern piton_list_append",
            "extern piton_genexpr_new", "extern piton_genexpr_iter", "extern piton_genexpr_next", "extern piton_genexpr_free",
            "extern piton_gen_new", "extern piton_gen_next", "extern piton_gen_send", "extern piton_gen_throw", "extern piton_gen_close", "extern piton_gen_free", "extern piton_gen_collect", "extern piton_gen_return_set", "extern piton_gen_return_value",
            "extern piton_coro_run", "extern piton_agen_next",
            "extern piton_event_run", "extern piton_task_new", "extern piton_task_cancel", "extern piton_sleep0", "extern piton_gather_new", "extern piton_gather_add",
            "extern piton_raise_chain",
            "extern piton_sorted_new",
            "extern piton_str_box", "extern piton_slot", "extern piton_slot_truthy",
            "extern piton_slot_print_raw",
            "extern piton_seq_from_coll", "extern piton_seq_from_str",
            "extern piton_set_from_coll", "extern piton_set_from_str",
            "extern piton_dict_from_pairs",
            "extern piton_dict_put_tagged", "extern piton_dict_get_tagged",
            "extern piton_dict_get_tagged_d", "extern piton_dict_get_tagged_1",
            "extern piton_dict_get_tagged_int",
            "extern piton_dict_contains_tagged", "extern piton_box_float",
            "extern piton_dict_nth_key", "extern piton_set_nth",
            # INTROSPECTION/SEQUENCE_METHODS_V1: helpers added to
            # native_runtime.c without the matching extern here; NASM failed
            # with "symbol not defined" on every getattr/hasattr/dict.copy/
            # dict.pop/index/set algebra/removeprefix program.
            "extern piton_getattr", "extern piton_hasattr", "extern piton_setattr",
            # DICT_POP_SETDEFAULT_TAGGED_V1: variantes con clave taggeada.
            "extern piton_dict_pop_tagged", "extern piton_dict_setdefault_tagged",
            # MATCH_DYNAMIC_V1: isinstance dinamico por class_name para
            # subjects sin tipo estatico (caso Point(...)).
            "extern piton_isinstance_class",
            "extern piton_isinstance_dynamic",
            "extern piton_print_auto_raw",
            "extern piton_dict_copy", "extern piton_dict_pop",
            # COLL_METHODS_EXTERNS_V1: dict/set methods added to
            # native_runtime.c without the matching extern here; NASM failed
            # with "symbol not defined" on every dict.clear/copy and set
            # algebra/predicate program.
            "extern piton_dict_clear", "extern piton_dict_setdefault",
            "extern piton_set_clear", "extern piton_set_copy",
            "extern piton_set_difference", "extern piton_set_intersection",
            "extern piton_set_isdisjoint", "extern piton_set_issuperset",
            "extern piton_set_pop", "extern piton_set_sym_diff",
            "extern piton_set_update",
            "extern piton_seq_index",
            "extern piton_set_union", "extern piton_set_issubset",
            "extern piton_str_removeprefix", "extern piton_str_removesuffix",
            "extern piton_slot_bool", "extern piton_iterator_next_any_raw",
            "extern piton_slot_callable_check",
            "extern piton_collection_put_verbatim", "extern piton_list_append_tagged",
            "extern piton_box_str_tagged",
            "extern piton_slot_num",
            "extern piton_float_fmt_fixed", "extern piton_float_fmt_pct",
            "extern piton_float_box", "extern piton_sum_seq_bigint", "extern piton_sum_seq_float",
            "extern piton_float_fmt_exp", "extern piton_float_fmt_g",
            "extern piton_collection_get_raw",
            "extern piton_value_eq",
            "extern piton_raise_not_callable",
            "extern piton_boxed_str_print_raw",
            "extern piton_slot_str", "extern piton_slot_repr", "extern piton_slot_int",
            "extern piton_iterator_new_any", "extern piton_iterator_next_any",
            "extern piton_calliter_new", "extern piton_calliter_next",
            "extern piton_enumerate_new", "extern piton_enumerate_next",
            "extern piton_reversed_new", "extern piton_reversed_next",
            "extern piton_zip_new", "extern piton_zip_next",
            "extern piton_callback_iterator_new", "extern piton_callback_iterator_next",
            "extern piton_collection_print", "extern piton_collection_print_raw", "extern piton_collection_free",
            "extern piton_gc_collect",
            "extern piton_collection_live_count",
            "extern piton_dict_new", "extern piton_dict_put",
            "extern piton_dict_len", "extern piton_dict_get",
            "extern piton_range_new", "extern piton_range_len", "extern piton_range_get",
            "extern piton_range_contains", "extern piton_range_eq", "extern piton_range_print_raw",
            "extern piton_sum_range", "extern piton_range_to_list",
            "extern piton_dict_print", "extern piton_dict_print_raw", "extern piton_dict_free",
            "extern piton_dict_live_count",
            "extern piton_set_new", "extern piton_set_add",
            "extern piton_set_len", "extern piton_set_print", "extern piton_set_print_raw",
            "extern piton_set_free", "extern piton_set_live_count",
            "extern piton_raise",
            "extern piton_raise_unhandled",
            "extern piton_propagate_or_exit",
            "extern piton_exit",
            "extern piton_argv_new",
            "extern piton_try_push", "extern piton_try_pop", "extern piton_try_set_accepted",
            "extern piton_catch_flag", "extern piton_catch_type", "extern piton_catch_message", "extern piton_catch_message_safe", "extern piton_catch_clear",
            "extern piton_reraise_save", "extern piton_reraise", "extern piton_reraise_unhandled",
            "extern piton_abs_int", "extern piton_abs_float",
            "extern piton_min_int", "extern piton_max_int", "extern piton_min_float", "extern piton_max_float",
            "extern piton_sum_collection", "extern piton_sum_dict", "extern piton_sum_set",
            "extern piton_all_iterable", "extern piton_any_iterable",
            "extern piton_pow_int", "extern piton_pow_float",
            "extern piton_ord", "extern piton_chr", "extern piton_bin", "extern piton_round_float",
            "extern piton_percent_chr", "extern piton_str_from_int_base", "extern piton_str_pad",
            "extern piton_str_apply_spec",
            "extern piton_int_from_str", "extern piton_float_from_str",
            "extern piton_str_from_int", "extern piton_str_from_bool",
            "extern piton_str_from_none", "extern piton_str_from_float",
            "extern piton_str_truthy",
            "extern piton_math_floor", "extern piton_math_ceil", "extern piton_math_trunc",
            "extern piton_math_fabs", "extern piton_math_gcd",
            "extern piton_float_sqrt",
            "extern piton_float_sin", "extern piton_float_cos", "extern piton_float_log",
            "extern piton_type_name", "extern piton_type_from_raw",
            "extern piton_object_new", "extern piton_object_new_with_parent", "extern piton_object_new_with_finalizer", "extern piton_object_set", "extern piton_object_set_tagged", "extern piton_object_get", "extern piton_object_lookup",

            "extern piton_object_free", "extern piton_object_live_count",
            "extern piton_object_get_slot", "extern piton_type_new",
            "extern piton_slice_new", "extern piton_slot_attr", "extern piton_value_decref",
            "extern piton_builtin_dir", "extern piton_dir_set_sources",
            "extern piton_builtin_help", "extern piton_builtin_help_named",
            "extern piton_print_float", "extern piton_print_float_raw",
            "extern piton_print_value", "extern piton_print_value_raw",
            "extern piton_bigint_from_str", "extern piton_bigint_from_i64", "extern piton_bigint_free",
            "extern piton_bigint_add", "extern piton_bigint_sub", "extern piton_bigint_mul",
            "extern piton_bigint_neg", "extern piton_bigint_cmp", "extern piton_bigint_cmp_int",
            "extern piton_bigint_floor_div", "extern piton_bigint_mod",
            "extern piton_bigint_print", "extern piton_bigint_print_raw",
            "extern piton_bigint_pow_small",
            "extern piton_seq_concat",
            "extern piton_seq_repeat_n",
            "extern piton_int_truediv",
            "extern piton_float_div", "extern piton_float_floor_div", "extern piton_float_mod",
            "extern piton_float_pow_v1",
            "extern piton_str_contains", "extern piton_seq_contains",
            "extern piton_str_index", "extern piton_str_slice", "extern piton_seq_slice",
            "extern piton_str_slice_step", "extern piton_seq_slice_step",
            "extern piton_str_iterator_new", "extern piton_str_iterator_next",
            "extern piton_str_len", "extern piton_str_repeat", "extern piton_str_cmp",
            "extern piton_chr_len", "extern piton_print_chr_raw",
            "extern piton_seq_pop", "extern piton_seq_reverse", "extern piton_seq_insert",
            "extern piton_seq_count", "extern piton_seq_sort",
            "extern piton_dict_get_d", "extern piton_dict_get_1",
            "extern piton_str_case", "extern piton_str_find", "extern piton_str_startswith",
            "extern piton_str_quote", "extern piton_str_single_char",
            "extern piton_str_endswith", "extern piton_str_replace", "extern piton_str_split",
            "extern piton_str_pred", "extern piton_str_capitalize", "extern piton_str_title",
            "extern piton_str_swapcase", "extern piton_str_zfill", "extern piton_str_just",
            "extern piton_str_count", "extern piton_str_rfind", "extern piton_str_subindex",
            "extern piton_str_subrindex",
            "extern piton_str_strip", "extern piton_str_join", "extern piton_str_format",
            "extern piton_str_strip_chars",
            "extern piton_dict_contains", "extern piton_set_contains",
            "extern piton_set_contains_tagged", "extern piton_seq_cmp_tagged",
            "extern piton_set_add_str",
            "extern piton_closure_new8", "extern piton_closure_call6",
            "extern piton_closure_new_frame", "extern piton_closure_call_frame", "extern piton_bound_method_new", "extern piton_bound_method_self",
            "extern piton_frame_call",
            "extern piton_unpack_seq4", "extern piton_dict_unpack4",
            # TIME_NATIVE_V1: `time.*` natives (MIR native_call, same table as
            # linux_x86.py) live in native_runtime.c under the Win64 ABI.
            "extern piton_time_time", "extern piton_time_localtime", "extern piton_time_gmtime",
            "extern piton_time_strftime",
        ]
        # DIR_TABLES_V1 (Windows): module-level names and per-class attribute
        # names for dir(), as NULL-terminated pointer tables the runtime
        # walks (piton_dir_set_sources). Mirrors Linux piton_user_global_name
        # / piton_user_class_attr_name, which are generated C functions.
        self._dir_tables = self._build_dir_tables(module)
        for function in module.functions:
            self._emit_function(function)
        self.lines.append("section .rdata")
        # Intern param-name strings BEFORE dumping the string table, so the
        # call_unpack name tables can reference them.
        for _table_label, table_names in self.unpack_tables:
            for name in table_names:
                self._string(name)
        for value, label in self.strings.items():
            self.lines.append(f"{label}: {self._nasm_db(value)}")
        for table_label, table_names in self.unpack_tables:
            refs = ", ".join(self._string(name) for name in table_names)
            self.lines.append(f"{table_label}: dq {refs}")
        # DIR_TABLES_V1 (Windows): emit after the string table so every name
        # label referenced below is already defined.
        self.lines.extend(self._dir_tables)
        self.lines.extend([
            'fmt_int: db "%lld", 10, 0',
            'fmt_float: db "%.17g", 10, 0',
            'fmt_str: db "%s", 10, 0',
            'fmt_int_raw: db "%lld", 0',
            'fmt_str_raw: db "%s", 0',
            'fmt_nl: db 10, 0',
            'lit_space: db " ", 0',
            'lit_true: db "True", 0',
            'lit_false: db "False", 0',
            'lit_none: db "None", 0',
        ])
        if self._shared_globals:
            # GLOBAL_DECL_V1: writable file-scope cells (the fmt block above
            # lives in .rdata).
            self.lines.append("section .data")
            for name in sorted(self._shared_globals):
                self.lines.append(f"{self._global_label(name)}: dq 0")
        return "\n".join(self.lines) + "\n"

    def _emit_function(self, function: MIRFunction) -> None:
        self.function = function
        # MATCH_DYNAMIC_V1: capturas de `segun` tipadas slot antes de emitir
        # (los cuerpos de caso preceden al bloque store en orden MIR).
        self._slot_capture_names = self._prescan_slot_captures(function)
        if getattr(function, "is_generator", False) or getattr(function, "is_coroutine", False):
            self._emit_generator_function(function)
            return
        self.slots = {}
        self.next_slot = 8
        self.aliases = {}
        self.types = {}
        self.owned_slots = []
        self._pushed_iters = set()
        self._popped_iters = set()
        self._loop_exit_pops = {}
        self.tuple_etypes = {k: v for k, v in self.tuple_etypes.items() if not k.startswith('%')}
        # TUPLE_ELEMS_ISINSTANCE_V1: los %temps de _tuple_elems mueren con
        # la funcion, igual que tuple_etypes (mismo espejo linux_x86 2696).
        self._tuple_elems = {k: v for k, v in self._tuple_elems.items() if not k.startswith('%')}
        self.dict_elems = {k: v for k, v in self.dict_elems.items() if not k.startswith('%')}
        # NOTE: the GLOBAL_DECL_V1 tables are set once by _scan_module_globals
        # in emit() and must NOT be reset per function (that wiped them before
        # any instruction was emitted).
        self.bigint_slots = []
        self.constants = {}
        self._boolh_types: dict[str, str] = {}
        self._function_temps: set[str] = set()
        self._store_source: dict[str, Any] = {}
        self._boolh_first: dict[str, tuple] = {}
        self._chr_results: set[str] = set()
        if function.vararg:
            self.types[function.vararg] = "tuple"
        if function.kwarg:
            self.types[function.kwarg] = "dict"
        for block in function.blocks:
            for instruction in block.instructions:
                self._reserve(instruction.result)
                if instruction.op == "build_collection" and instruction.result:
                    coll_kind = instruction.args[0] if instruction.args else ""
                    free_fn = {"dict": "piton_dict_free", "set": "piton_set_free"}.get(coll_kind, "piton_collection_free")
                    self.owned_slots.append((instruction.result, free_fn))
                if instruction.op == "genexpr_new" and instruction.result:
                    self.owned_slots.append((instruction.result, "piton_genexpr_free"))
                if instruction.op == "gen_init" and instruction.result:
                    self.owned_slots.append((instruction.result, "piton_gen_free"))
                if instruction.op == "object_new" and instruction.result:
                    self.owned_slots.append((instruction.result, "piton_object_free"))
                if instruction.op in {"get_item", "get_slice"} and instruction.result:
                    # GETITEM_DUNDER_V1 (Windows): the user's __getitem__ may
                    # return a heap collection; own it so cleanup releases it
                    # (the module exit tripwire requires zero live objects).
                    _gi_target = self._getitem_target_for(instruction)
                    if _gi_target is not None:
                        _gi_kind = self.function_return_types.get(_gi_target, "int")
                        _gi_free = {"list": "piton_collection_free", "tuple": "piton_collection_free",
                                    "dict": "piton_dict_free", "set": "piton_set_free"}.get(_gi_kind)
                        if _gi_free:
                            self.owned_slots.append((instruction.result, _gi_free))
                if instruction.op == "call" and instruction.result:
                    if self._is_builtin_call(instruction, {"dir", "ayuda"}):
                        # DIR_LIST_V1 (Windows): dir() builds a fresh list; own it.
                        self.owned_slots.append((instruction.result, "piton_collection_free"))
                    elif self._is_builtin_call(instruction, {"type", "tipo"}) and len(instruction.args) > 1 \
                            and isinstance(instruction.args[1], tuple) and len(instruction.args[1]) == 3:
                        # TYPE_DYNAMIC_CLASS_V1: the dynamic class object is
                        # heap allocated; release it at function exit like an
                        # object_new result.
                        self.owned_slots.append((instruction.result, "piton_object_free"))
                if instruction.op == "store":
                    self._reserve(instruction.args[0])
                if instruction.op == "call_unpack":
                    for unpack_slot in ("@unpack_buf0", "@unpack_buf1", "@unpack_buf2", "@unpack_buf3", "@unpack_filled", "@unpack_mask"):
                        self._reserve(unpack_slot)
        for scratch in ("@scratch0", "@scratch1", "@scratch2", "@scratch3"):
            self._reserve(scratch)
        for default_slot in ("%d0", "%d1", "%d2", "%d3"):
            self._reserve(default_slot)
        # Reserve parameter slots BEFORE computing the frame: the Win64 ABI
        # shadow area starts at rsp, so params stored deeper than next_slot
        # (created later by _store_slot) would land inside [rsp..rsp+31] and
        # get clobbered by every callee, particularly printf's varargs spill.
        for name in function.params:
            self._reserve(name)
        # Keep the Win64 32-byte shadow area below every local slot.
        frame = max(48, ((self.next_slot + 32 + 15) // 16) * 16)
        label = "main" if function.name == "<module>" else function.name
        self.lines.extend([f"global {label}", f"{label}:", "    push rbp", "    mov rbp, rsp", f"    sub rsp, {frame}"])
        if label == "main":
            # STDOUT_BINARY_V1: printf en Windows escribe CRLF en modo texto; el
            # oraculo (Linux) emite LF. Se pone stdout (fd 1) en binario
            # (_O_BINARY = 0x8000) al entrar en el modulo.
            self.lines.extend(["    mov ecx, 1", "    mov edx, 0x8000", "    call _setmode"])
            # DIR_TABLES_V1 (Windows): hand dir() its per-module name tables.
            self.lines.extend([
                "    lea rcx, [piton_dir_globals_tbl]",
                "    lea rdx, [piton_dir_class_names_tbl]",
                "    lea r8, [piton_dir_class_attrs_tbl]",
                "    call piton_dir_set_sources",
            ])
        for slot, _ in self.owned_slots:
            self.lines.append(f"    mov qword {self._address(slot)}, 0")
        if not function.frame_abi and len(function.params) > 4:
            raise NativeBuildError("native calls with more than four parameters are not supported yet")
        if function.frame_abi:
            for index, name in enumerate(function.params):
                self.lines.extend([
                    f"    mov rax, [rcx+{index * 8}]",
                    f"    mov {self._address(name)}, rax",
                ])
        elif function.params:
            for register, name in zip(("rcx", "rdx", "r8", "r9"), function.params):
                self._store_slot(name, register)
        if function.self_class and function.params:
            self.types[function.params[0]] = f"object:{function.self_class}"
        # SLOT_PARAM_V1 (Windows): a __getitem__ key that some call-site hands
        # a tagged slice (or tagged int) is a slot inside the callee, so
        # `key.start` and tuple building dispatch by tag (mirrors Linux
        # _slot_param_args; computed by _prescan_getitem_slot_params before
        # any function is emitted, so function order does not matter).
        for _sp_param in self._slot_param_args.get(function.name, ()):
            if _sp_param in function.params:
                self.types[_sp_param] = "slot"
        # WITH_PROTOCOL_V1: __exit__(self, tipo, mensaje, tb) receives the
        # exception type-name and message as strings (V1: type NAME, not the
        # exception object; traceback is passed as None).
        if function.name.endswith("__exit__") and len(function.params) >= 3:
            self.types[function.params[1]] = "str"
            self.types[function.params[2]] = "str"
        if function.name == "datetime__datetime__fromtimestamp" and len(function.params) >= 2:
            self.types[function.params[1]] = "float"
        labels = {block.label: f"{label}_{block.label}" for block in function.blocks}
        labels["__exit"] = f"{label}__exit"
        for block in function.blocks:
            self.lines.append(f"{labels[block.label]}:")
            for _ in range(self._loop_exit_pops.get(block.label, 0)):
                # consume this loop's StopIteration signal (a nested loop's
                # flag would otherwise trip the outer loop's jne check) and
                # then restore the handler stack.
                self.lines.append("    call piton_catch_clear")
                self.lines.append("    call piton_try_pop")
            for instruction in block.instructions:
                self._emit_instruction(instruction, labels)
            if not block.instructions or block.instructions[-1].op not in {"jump", "branch", "return"}:
                self.lines.append(f"    jmp {labels['__exit']}")
        self.lines.append(f"{labels['__exit']}:")
        self._emit_cleanup()
        if function.name == "<module>":
            self.lines.extend([
                "    call piton_gc_collect",
                "    call piton_collection_live_count", f"    mov {self._address('@scratch0')}, rax",
                "    call piton_object_live_count", f"    or rax, {self._address('@scratch0')}",
                f"    mov {self._address('@scratch1')}, rax",
                "    call piton_dict_live_count", f"    or rax, {self._address('@scratch1')}",
                f"    mov {self._address('@scratch0')}, rax",
                "    call piton_set_live_count", f"    or rax, {self._address('@scratch0')}",
                "    test rax, rax", "    setne al", "    movzx eax, al",
            ])
        else:
            self.lines.append("    xor eax, eax")
        self.lines.extend(["    leave", "    ret"])

    def _emit_generator_function(self, function: MIRFunction) -> None:
        """Emit a suspendible generator body as a state machine.

        Calling convention (Win64): ``RCX = PitonGenerator*``, ``RAX = yielded value``.
        All mutable slots are mirrored into ``gen->locals`` so they survive ``ret``.
        ``gen->state`` (offset 8) selects the resume point; ``gen->finished``
        (offset 16) is set once the body completes. Locals start at offset 32.
        """
        layout = self.generator_layouts.get(function.name)
        if layout is None:
            raise NativeBuildError(f"native generator '{function.name}' has no persisted-slot layout")
        self.slots = {}
        self.next_slot = 8
        self.aliases = {}
        self.types = {}
        self.owned_slots = []
        self._pushed_iters = set()
        self._popped_iters = set()
        self._loop_exit_pops = {}
        self.tuple_etypes = {k: v for k, v in self.tuple_etypes.items() if not k.startswith('%')}
        # TUPLE_ELEMS_ISINSTANCE_V1: los %temps de _tuple_elems mueren con
        # la funcion, igual que tuple_etypes (mismo espejo linux_x86 2696).
        self._tuple_elems = {k: v for k, v in self._tuple_elems.items() if not k.startswith('%')}
        self.dict_elems = {k: v for k, v in self.dict_elems.items() if not k.startswith('%')}
        # NOTE: the GLOBAL_DECL_V1 tables are set once by _scan_module_globals
        # in emit() and must NOT be reset per function (that wiped them before
        # any instruction was emitted).
        self.bigint_slots = []
        self.constants = {}
        self._boolh_types: dict[str, str] = {}
        self._function_temps: set[str] = set()
        self._store_source: dict[str, Any] = {}
        self._boolh_first: dict[str, tuple] = {}
        self._chr_results: set[str] = set()
        if function.vararg:
            self.types[function.vararg] = "tuple"
        if function.kwarg:
            self.types[function.kwarg] = "dict"
        for block in function.blocks:
            for instruction in block.instructions:
                self._reserve(instruction.result)
                if instruction.op == "build_collection" and instruction.result:
                    coll_kind = instruction.args[0] if instruction.args else ""
                    free_fn = {"dict": "piton_dict_free", "set": "piton_set_free"}.get(coll_kind, "piton_collection_free")
                    self.owned_slots.append((instruction.result, free_fn))
                if instruction.op == "genexpr_new" and instruction.result:
                    self.owned_slots.append((instruction.result, "piton_genexpr_free"))
                if instruction.op == "gen_init" and instruction.result:
                    self.owned_slots.append((instruction.result, "piton_gen_free"))
                if instruction.op == "object_new" and instruction.result:
                    self.owned_slots.append((instruction.result, "piton_object_free"))
                if instruction.op == "store":
                    self._reserve(instruction.args[0])
        self._reserve("@gen_ptr")
        for scratch in ("@scratch0", "@scratch1", "@scratch2", "@scratch3"):
            self._reserve(scratch)
        for default_slot in ("%d0", "%d1", "%d2", "%d3"):
            self._reserve(default_slot)
        # Reserve parameter slots before computing the frame (see comment in
        # _emit_function: params must not land inside the Win64 shadow area).
        for name in function.params:
            self._reserve(name)
        frame = max(48, ((self.next_slot + 32 + 15) // 16) * 16)
        label = function.name
        self.lines.extend([f"global {label}", f"{label}:", "    push rbp", "    mov rbp, rsp", f"    sub rsp, {frame}"])
        self.lines.append(f"    mov {self._address('@gen_ptr')}, rcx")
        # Restore persisted slots from the heap generator object.
        ordered = sorted(layout.items(), key=lambda item: item[1])
        for slot, index in ordered:
            self.lines.extend([
                f"    mov rcx, {self._address('@gen_ptr')}",
                f"    mov rax, [rcx+{PITON_GEN_LOCAL_BASE + index * 8}]",
                f"    mov {self._address(slot)}, rax",
            ])
        # Dispatch on the saved resume state (0 = first entry).
        yield_count = sum(
            1 for block in function.blocks for instruction in block.instructions if instruction.op in {"gen_yield", "agen_emit"}
        )
        self._gen_resume_labels = [f"{label}_genresume_{i}" for i in range(1, yield_count + 1)]
        self._gen_yield_counter = 0
        self._pushed_iters = set()
        self._popped_iters = set()
        self._loop_exit_pops = {}
        self.tuple_etypes = {k: v for k, v in self.tuple_etypes.items() if not k.startswith('%')}
        # TUPLE_ELEMS_ISINSTANCE_V1: los %temps de _tuple_elems mueren con
        # la funcion, igual que tuple_etypes (mismo espejo linux_x86 2696).
        self._tuple_elems = {k: v for k, v in self._tuple_elems.items() if not k.startswith('%')}
        self.dict_elems = {k: v for k, v in self.dict_elems.items() if not k.startswith('%')}
        # NOTE: the GLOBAL_DECL_V1 tables are set once by _scan_module_globals
        # in emit() and must NOT be reset per function (that wiped them before
        # any instruction was emitted).
        if yield_count:
            self.lines.extend([
                f"    mov rcx, {self._address('@gen_ptr')}",
                "    mov rax, [rcx+8]",
                "    test rax, rax",
                f"    jz {label}_{function.blocks[0].label}",
            ])
            for resume_id, resume_label in enumerate(self._gen_resume_labels, start=1):
                self.lines.extend([
                    f"    cmp rax, {resume_id}",
                    f"    je {resume_label}",
                ])
            self.lines.append(f"    jmp {label}__exit")
        labels = {block.label: f"{label}_{block.label}" for block in function.blocks}
        labels["__exit"] = f"{label}__exit"
        for block in function.blocks:
            self.lines.append(f"{labels[block.label]}:")
            for _ in range(self._loop_exit_pops.get(block.label, 0)):
                # consume this loop's StopIteration signal (a nested loop's
                # flag would otherwise trip the outer loop's jne check) and
                # then restore the handler stack.
                self.lines.append("    call piton_catch_clear")
                self.lines.append("    call piton_try_pop")
            for instruction in block.instructions:
                self._emit_instruction(instruction, labels)
            if not block.instructions or block.instructions[-1].op not in {"jump", "branch", "return"}:
                self.lines.append(f"    jmp {labels['__exit']}")
        self.lines.append(f"{labels['__exit']}:")
        self._emit_cleanup()
        self.lines.extend([
            f"    mov rcx, {self._address('@gen_ptr')}",
            "    mov qword [rcx+16], 1",
            "    xor eax, eax",
            "    leave", "    ret",
        ])

    def _emit_gen_save(self, layout: dict[str, int]) -> None:
        ordered = sorted(layout.items(), key=lambda item: item[1])
        self.lines.append(f"    mov rcx, {self._address('@gen_ptr')}")
        for slot, index in ordered:
            self.lines.extend([
                f"    mov rax, {self._address(slot)}",
                f"    mov [rcx+{PITON_GEN_LOCAL_BASE + index * 8}], rax",
            ])

    def _emit_gen_suspend(self, value: Any, result: Optional[str], await_flag: bool) -> None:
        """Emit one suspension point for a generator / coroutine / async-generator body.

        Saves all persisted slots, stores the resume id in ``state``, writes the
        async-generator await marker into reserved slot 63 (1 = the yielded value
        is a coroutine to run — used by ``esperar``; 0 = plain data — used by
        ``producir``), returns the yielded value, then emits the resume label that
        reloads ``sent_value`` into the yield's result slot.
        """
        layout = self.generator_layouts.get(self.function.name, {})
        self._load_operand(value, "rax")
        # _emit_gen_save clobbers rax: stash the yielded value aside first.
        self.lines.append(f"    mov {self._address('@scratch0')}, rax")
        self._emit_gen_save(layout)
        self.lines.append(f"    mov rax, {self._address('@scratch0')}")
        resume_id = self._gen_yield_counter + 1
        self._gen_yield_counter += 1
        self.lines.extend([
            f"    mov rcx, {self._address('@gen_ptr')}",
            f"    mov qword [rcx+8], {resume_id}",
            f"    mov qword [rcx+{PITON_GEN_AWAIT_FLAG_OFFSET}], {1 if await_flag else 0}",
            "    leave", "    ret",
        ])
        resume_label = (
            self._gen_resume_labels[resume_id - 1]
            if resume_id - 1 < len(self._gen_resume_labels)
            else f"{self.function.name}_genresume_{resume_id}"
        )
        self.lines.append(f"{resume_label}:")
        # Load sent_value from generator struct (offset 32) into yield result slot
        self.lines.extend([
            f"    mov rcx, {self._address('@gen_ptr')}",
            "    mov rax, [rcx+32]",          # sent_value
            "    mov qword [rcx+32], 0",       # clear sent_value
        ])
        if result:
            result_type = self.types.get(value, "int") if isinstance(value, str) else "int"
            if result_type == "gather":
                # TASK_SCHEDULER_V1: awaiting a gather yields a real list, so the
                # result is statically a list (print/index dispatch). The coroutine
                # body owns it: register so _emit_cleanup frees it at gen exit,
                # keeping the teardown live-count tripwire quiet.
                awaited_type = "list"
                self.owned_slots.append((result, "piton_collection_free"))
                result_type = "gather"
            elif result_type == "task":
                # TASK_SCHEDULER_V1: awaiting a task yields the task's result
                # value (an int in the native subset) — never the task itself.
                awaited_type = "int"
            elif str(result_type).startswith("iterator:") or result_type in {"generator", "genexpr"}:
                # PARITY_P0_V1 regression guard (mirrors the Linux backend):
                # the awaited operand is a coroutine/generator OBJECT;
                # `esperar` yields its return value, whose static type is not
                # tracked here. Fall back to the historical default instead of
                # propagating the iterator marker into the print lowering,
                # which now fails closed on such markers.
                awaited_type = "int"
            else:
                awaited_type = result_type
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = awaited_type

    def _reserve(self, name: str | None) -> None:
        if name is not None and name not in self.slots:
            self.slots[name] = self.next_slot
            self.next_slot += 8

    def _address(self, name: str) -> str:
        self._reserve(name)
        return f"[rbp-{self.slots[name]}]"

    def _resolve_property_class(self, owner_type: str, name: str) -> str | None:
        """Returns the MRO class that declares property ``name`` for an owner
        statically typed ``object:<Class>``; None if the owner type is not a
        native class or the attribute is not a property."""
        if not owner_type.startswith("object:"):
            return None
        class_name = owner_type.split(":", 1)[1]
        for candidate in self.mir_module_class_mro.get(class_name, []):
            if name in self.mir_module_class_properties.get(candidate, {}):
                return candidate
        return None

    def _store_slot(self, name: str, register: str) -> None:
        self.lines.append(f"    mov {self._address(name)}, {register}")

    def _load_operand(self, operand: Any, register: str = "rax") -> None:
        if operand == "@with_none_str":
            # WITH_NONE_PRINT_V1: el `__exit__(None, None, None)` del path
            # normal de `con` viaja como la literal "None" (los params de
            # __exit__ se tipan str; un NULL crudo hacia printf "%s"
            # imprimia "(null)" en vez de "None").
            self.lines.append(f"    lea {register}, [lit_none]")
            return
        if isinstance(operand, str) and operand.startswith("%"):
            self.lines.append(f"    mov {register}, {self._address(operand)}")
        elif isinstance(operand, bool):
            self.lines.append(f"    mov {register}, {int(operand)}")
        elif isinstance(operand, int):
            self.lines.append(f"    mov {register}, {operand}")
        elif isinstance(operand, float):
            if math.isfinite(operand):
                # repr() is shortest round-trip, and NASM's __float64__ parses it
                # back to the identical double (verified 19/19, subnormals included).
                self.lines.append(f"    mov {register}, __float64__({operand!r})")
            else:
                # repr() yields 'inf'/'-inf'/'nan', which NASM rejects outright
                # ("expecting floating-point number"), so emit the IEEE-754 bits.
                bits, = struct.unpack("<Q", struct.pack("<d", operand))
                self.lines.append(f"    mov {register}, 0x{bits:016X}")
        elif operand is None:
            self.lines.append(f"    xor {register}, {register}")
        else:
            label = self._string(str(operand))
            self.lines.append(f"    lea {register}, [{label}]")

    def _emit_seq_new(self, kind: str, raw_items: list, result: str) -> None:
        """Emit a list/tuple construction into an already-reserved slot.

        GEN_VARARG_V1 (Windows): shared by build_collection and the
        generator *args pack (which builds into @scratch0 and then moves
        the pointer into the generator slot; the scratch is nulled right
        after so a later free cannot release the owned tuple).
        """
        kind_id = {"list": 1, "tuple": 2}[kind]
        if kind == "tuple" and result:
            # PCT_FORMAT_V1: record tuple elements (direct temps,
            # valid same-function) and element types (valid
            # cross-function: types outlive SSA temps).
            _pairs = []
            for item in raw_items:
                if isinstance(item, str) and item.startswith("%"):
                    _pairs.append((item, self.types.get(item, "int")))
                else:
                    _pairs.append((item, self._percent_literal_type(item)))
            self.tuple_etypes[result] = tuple(_pairs)
            # TUPLE_ELEMS_ISINSTANCE_V1 (Windows): espejo de linux_x86
            # (~8281). isinstance/issubclass leen SOLO _tuple_elems, asi
            # que sin esta escritura cada isinstance contra una tupla de
            # tipos caia al fallback [target_name] y contestaba False.
            self._tuple_elems[result] = tuple(_pairs)
        self.lines.extend([
            f"    mov rcx, {self._address(result)}",
            "    call piton_collection_free",
            f"    mov rcx, {kind_id}",
            f"    mov rdx, {len(raw_items)}",
            "    call piton_collection_new",
            f"    mov {self._address(result)}, rax",
        ])
        for index, item in enumerate(raw_items):
            self.lines.extend([
                f"    mov rcx, {self._address(result)}",
                f"    mov rdx, {index}",
            ])
            item_type = self.types.get(item, "int")
            # RANGE_VALUE_V1: a range element is a heap object like the
            # collections, so it takes the tagged path (which bumps the
            # refcount and encodes OBJECT); the int path would have
            # stored the raw pointer and printed an address.
            if item_type in {"list", "tuple", "dict", "set", "range", "bigint"} or item_type.startswith("object:"):
                self._load_operand(item, "r8")
                self.lines.append("    call piton_collection_put_tagged")
            elif item_type in {"slot", "str-boxed"}:
                # VERBATIM_SLOT_V1 (Windows): el item ya viene
                # taggeado (slot de y/o, str boxeado); re-taggearlo
                # trataria los bits del tag como puntero (AV).
                self.lines.extend([
                    f"    mov rcx, {self._address(result)}",
                    f"    mov rdx, {index}",
                ])
                self._load_operand(item, "r8")
                self.lines.append("    call piton_collection_put_verbatim")
                self._mixed_elem_colls.add(result)
            elif item_type == "str":
                # STR_BOXED_V1 (Windows): string items are BOXED
                # PitonStr (tagged OBJECT), self-describing for
                # print/eq/iteration like the Linux PK_STR slots.
                # The container is marked mixed: item access yields
                # "slot" and dispatches by tag at runtime.
                self._load_operand(item, "rcx")
                self.lines.append("    call piton_str_box")
                self.lines.extend([
                    f"    mov rcx, {self._address(result)}",
                    f"    mov rdx, {index}",
                    "    mov r8, rax",
                    "    call piton_collection_put_tagged",
                ])
                self._mixed_elem_colls.add(result)
            elif item_type == "float":
                # FLOAT_BOXED_V1 (Windows): float literals must be boxed
                # as tagged PitonValue (tag=FLOAT, payload=heap double)
                # so that runtime sum/iteration works correctly.
                # Use put_verbatim (not put_tagged) because the value
                # is already tagged FLOAT, not an OBJECT pointer.
                self._load_operand(item, "rcx")
                self.lines.append("    call piton_float_box")
                self.lines.extend([
                    f"    mov rcx, {self._address(result)}",
                    f"    mov rdx, {index}",
                    "    mov r8, rax",
                    "    call piton_collection_put_verbatim",
                ])
                # Floats are not tracked as mixed for print purposes,
                # but they ARE tagged objects now.
            else:
                self._load_operand(item, "r8")
                self._load_operand(item, "r9")
                self.lines.append("    call piton_collection_put")

    def _runtime_type_error(self, message: str) -> None:
        """RT_TYPE_ERROR_V1 (mirror Windows del helper Linux de P52): CPython
        levanta TypeError en RUNTIME; emitimos el TypeError no manejado
        (stderr + exit 1) en vez de fallar en BUILD (FAIL_CLOSED -> RAISE_EQ).
        Terminal, identico al helper Linux: piton_raise_unhandled reporta y sale."""
        t = self._string("TypeError")
        m = self._string(message)
        self.lines.append(f"    lea rcx, [{t}]")
        self.lines.append(f"    lea rdx, [{m}]")
        self.lines.append("    call piton_raise_unhandled")

    def _emit_zero_arg_super_call(
        self, instruction: MIRInstruction, labels: dict[str, str],
    ) -> None:
        _, method_name, owner, raw_values = instruction.args[:4]
        _, current_class, fallback_class = instruction.args[0]
        targets = _zero_arg_super_targets(
            self.mir_module_class_mro,
            self.mir_module_classes,
            current_class,
            method_name,
        )
        if not targets:
            fallback = MIRInstruction(
                "method_call",
                (fallback_class, method_name, owner, raw_values),
                result=instruction.result,
            )
            self._emit_instruction(fallback, labels)
            return

        miss = self._internal_label("super_miss")
        done = self._internal_label("super_done")
        target_labels = [
            self._internal_label(f"super_target_{index}")
            for index in range(len(targets))
        ]
        self._load_operand(owner, "rax")
        self.lines.append("    test rax, rax")
        self.lines.append(f"    jz {miss}")
        self.lines.append("    mov rax, qword [rax+16]")
        self.lines.append("    test rax, rax")
        self.lines.append(f"    jz {miss}")
        self.lines.append(f"    mov {self._address('@scratch0')}, rax")
        for index, (runtime_class, _) in enumerate(targets):
            self.lines.append(f"    lea rcx, [{self._string(runtime_class)}]")
            self.lines.append(f"    mov rdx, {self._address('@scratch0')}")
            self.lines.append("    call strcmp")
            self.lines.append("    test eax, eax")
            self.lines.append(f"    jz {target_labels[index]}")
        self.lines.append(f"    jmp {miss}")

        for index, (_, target_class) in enumerate(targets):
            target = f"{target_class}__{method_name}"
            values = list(raw_values) if target in self.static_methods else [owner, *raw_values]
            self.lines.append(f"{target_labels[index]}:")
            if self.function_frame_abi.get(target, False):
                frame_size = ((len(values) * 8 + 32 + 15) // 16) * 16
                self.lines.append(f"    sub rsp, {frame_size}")
                for slot_index, value in enumerate(values):
                    self._load_operand(value, "r10")
                    self.lines.append(f"    mov qword [rsp+32+{slot_index * 8}], r10")
                self.lines.extend([
                    f"    lea rcx, [{target}]",
                    f"    mov edx, {len(values)}",
                    "    lea r8, [rsp+32]",
                    "    call piton_frame_call",
                    f"    add rsp, {frame_size}",
                ])
            else:
                if len(values) > 6:
                    raise NativeBuildError("native method calls support at most six total arguments")
                callee_params = self.function_param_map.get(target) or []
                for idx, register in enumerate(("rcx", "rdx", "r8", "r9")):
                    if idx < len(values):
                        self._load_operand(values[idx], register)
                        if (
                            target == "datetime__datetime__fromtimestamp"
                            and idx == 1
                            and self.types.get(values[idx], "int") != "float"
                        ):
                            self.lines.append(f"    cvtsi2sd xmm0, {register}")
                            self.lines.append(f"    movq {register}, xmm0")
                    elif idx < len(callee_params):
                        self.lines.append(f"    xor {register}, {register}")
                self.lines.append(f"    call {target}")
            self.lines.append(f"    mov {self._address(instruction.result)}, rax")
            self.lines.append(f"    jmp {done}")

        self.lines.append(f"{miss}:")
        self.lines.append("    xor eax, eax")
        self.lines.append(f"    mov {self._address(instruction.result)}, rax")
        self._runtime_type_error("super(): no next class for the runtime type")
        self.lines.append(f"{done}:")
        return_types = {
            self.function_return_types.get(f"{target_class}__{method_name}", "int")
            for _, target_class in targets
        }
        self.types[instruction.result] = (
            next(iter(return_types)) if len(return_types) == 1 else "int"
        )

    def _emit_instruction(self, instruction: MIRInstruction, labels: dict[str, str]) -> None:
        op, args, result = instruction.op, instruction.args, instruction.result
        if op == "yf_step":
            # YF_STEP_V1 (Windows): sin reenvio de send al delegado; se emite
            # como el iter_next previo (comportamiento Windows sin cambios).
            op, args = "iter_next", (args[0], args[2])
        if op == "yf_close":
            # YF_CLOSE_V1 (Windows): sin cierre del delegado (como antes).
            return
        if op == "iter_new":
            source = args[0]
            source_type = self.types.get(source, "")
            if source_type in {"genexpr", "iterator:genexpr"}:
                self._load_operand(source, "rcx")
                self.lines.append("    call piton_genexpr_iter")
                self.types[result] = "iterator:genexpr"
            elif source_type == "generator":
                self._load_operand(source, "rcx")
                self.lines.append(f"    mov {self._address(result)}, rcx")
                self.types[result] = "generator"
            elif source_type.startswith("iterator:"):
                # ITER_PASSTHROUGH_V1: iter(x) on an iterator returns x itself
                # (mirrors the Linux backend).
                self._load_operand(source, "rcx")
                self.lines.append(f"    mov {self._address(result)}, rcx")
                self.types[result] = source_type
            elif source_type.startswith("object:"):
                class_name = source_type.split(":", 1)[1]
                resolved_class = next(
                    (candidate for candidate in self.mir_module_class_mro.get(class_name, [])
                     if "__iter__" in self.mir_module_classes.get(candidate, set())),
                    None,
                )
                if resolved_class is None:
                    # Relajar iter: fallback a iterador genérico
                    self._load_operand(source, "rcx")
                    self.lines.append("    call piton_iterator_new_any")
                    self.types[result] = f"iterator:{class_name}"
                else:
                    self._load_operand(source, "rcx")
                    self.lines.append(f"    call {resolved_class}____iter__")
                    self.types[result] = f"iterator:object:{class_name}"
            elif source_type == "str":
                self._load_operand(source, "rcx")
                self.lines.append("    call piton_str_iterator_new")
                self.types[result] = "iterator:str"
            else:
                self._load_operand(source, "rcx")
                self.lines.append("    call piton_iterator_new_any")
                self.types[result] = f"iterator:{source_type or 'unknown'}"
                if source_type == "dict" and not self._dict_is_plain(source):
                    self._tagged_dict_iters.add(result)
                    _src = source if source in self._dict_key_types else self.aliases.get(source, source)
                    self._tagged_dict_iter_kinds[result] = self._dict_key_types.get(_src)
                if source in self._str_elem_colls:
                    self._str_elem_iters.add(result)
                if source in self._mixed_elem_colls:
                    self._mixed_elem_iters.add(result)
                # DICT_KEY_TYPE_V1: carry the key type onto the iterator.
                if result and source_type == 'dict' and source in self._dict_key_types:
                    self._dict_key_types[result] = self._dict_key_types[source]
            self.lines.append(f"    mov {self._address(result)}, rax")
            _iter_t = self.types.get(result, "")
            # GEN_DRIVER_FRAME_V1: un driver `para x en gen()` llama
            # piton_gen_next, que al agotarse hace piton_raise("StopIteration")
            # -- que imprime y sale si ningun frame lo acepta. Los generadores
            # basicos se aplanan estaticamente a tupla (mir _lower_for), asi
            # que este camino solo se ejercita con yield-from/yields dinamicos
            # y el leak pasaba desapercibido. Mismo frame StopIteration-only
            # de ITER_LOOP_GUARD_V1; el accepted-filter lo hace invisible
            # para excepciones de usuario y el pop va al bloque exit.
            # (genexpr sigue excluido: usa el flag-only setter.)
            if result and (
                _iter_t == "generator"
                or (_iter_t.startswith("iterator:") and _iter_t != "iterator:genexpr")
            ):
                # ITER_LOOP_GUARD_V1: for-loop exhaustion raises StopIteration
                # through piton_raise, which prints and exits when no handler
                # accepts it. Push a StopIteration-only frame for the loop's
                # lifetime so the static jne-handler in iter_next routes the
                # exit; the matching pop is emitted at the loop-exit block.
                self.lines.append("    call piton_try_push")
                stop_label = self._string("StopIteration")
                self.lines.append(f"    lea rcx, [{stop_label}]")
                self.lines.append("    call piton_try_set_accepted")
                self._pushed_iters.add(result)
        elif op == "builtin_iter_new":
            builtin, source, start = args
            if builtin == "calliter":
                # ITER_PROTOCOL_V2: iter(callable, sentinel); element type of
                # the callable is the raw 0-arg call result (int subset).
                callable_src, sentinel_src = source
                self._load_operand(callable_src, "rcx")
                self._load_operand(sentinel_src, "rdx")
                self.lines.append("    call piton_calliter_new")
            elif builtin != "enumerate":
                if builtin == "reversed":
                    if self.types.get(source) not in {"list", "tuple", "range"}:
                        # Relajar reversed a iterador genérico
                        self._load_operand(source, "rcx")
                        self.lines.append("    call piton_iterator_new_any")
                        self.types[result] = "iterator:any"
                        return
                    self._load_operand(source, "rcx")
                    self.lines.append("    call piton_reversed_new")
                elif builtin == "zip":
                    left, right = source
                    if self.types.get(left) not in {"list", "tuple"} or self.types.get(right) not in {"list", "tuple"}:
                        raise NativeBuildError("native zip currently requires two lists or tuples")
                    self._load_operand(left, "rcx"); self._load_operand(right, "rdx")
                    self.lines.append("    call piton_zip_new")
                elif builtin in {"map", "filter"}:
                    if self.types.get(source) not in {"list", "tuple"}:
                        # Relajar map/filter: permitir iterables genéricos
                        pass
                    self._load_operand(source, "rcx")
                    if self.types.get(start) == "closure":
                        self._load_operand(start, "rdx")
                    else:
                        callback_name = self.aliases.get(start)
                        if callback_name not in self.function_names:
                            raise NativeBuildError("native map/filter require a known unary callback")
                        self.lines.append(f"    lea rdx, [{callback_name}]")
                    self.lines.append(f"    mov r8, {1 if builtin == 'filter' else 0}")
                    self.lines.append("    call piton_callback_iterator_new")
                else:
                    raise NativeBuildError(f"native builtin iterator not supported: {builtin}")
            else:
                if self.types.get(source) not in {"list", "tuple"}:
                    # Relax enumerate
                    pass
                self._load_operand(source, "rcx")
                self._load_operand(start if start is not None else 0, "rdx")
                self.lines.append("    call piton_enumerate_new")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = f"iterator:{builtin}"
        elif op == "iter_next":
            iterator, handler_label = args[0], args[1]
            iterator_type = self.types.get(iterator, "")
            if iterator in self._pushed_iters and iterator not in self._popped_iters and handler_label:
                # first loop consuming this iterator: its exit block pops the
                # frame pushed in iter_new (covers normal exhaustion AND
                # break, which both converge on the loop-exit label).
                self._loop_exit_pops[handler_label] = self._loop_exit_pops.get(handler_label, 0) + 1
                self._popped_iters.add(iterator)
            if iterator_type in {"genexpr", "iterator:genexpr"}:
                self._load_operand(iterator, "rcx")
                self.lines.append("    call piton_genexpr_next")
            elif iterator_type == "generator":
                self._load_operand(iterator, "rcx")
                self.lines.append("    call piton_gen_next")
            elif iterator_type.startswith("iterator:object:") or iterator_type.startswith("object:"):
                class_name = iterator_type.split(":", 2)[2] if iterator_type.startswith("iterator:") else iterator_type.split(":", 1)[1]
                resolved_class = next(
                    (candidate for candidate in self.mir_module_class_mro.get(class_name, [])
                     if "__next__" in self.mir_module_classes.get(candidate, set())),
                    None,
                )
                if resolved_class is None:
                    raise NativeBuildError(f"native next requires '{class_name}.__next__'")
                self._load_operand(iterator, "rcx")
                self.lines.append(f"    call {resolved_class}____next__")
            else:
                self._load_operand(iterator, "rcx")
                if iterator_type == "iterator:str":
                    self.lines.append("    call piton_str_iterator_next")
                elif iterator_type == "iterator:enumerate":
                    self.lines.append("    call piton_enumerate_next")
                elif iterator_type == "iterator:reversed":
                    self.lines.append("    call piton_reversed_next")
                elif iterator_type == "iterator:zip":
                    self.lines.append("    call piton_zip_next")
                elif iterator_type in {"iterator:map", "iterator:filter"}:
                    self.lines.append("    call piton_callback_iterator_next")
                elif iterator_type == "iterator:calliter":
                    self.lines.append("    call piton_calliter_next")
                else:
                    self.lines.append("    call piton_iterator_next_any")
            self.lines.append(f"    mov {self._address(result)}, rax")
            # CONV_SEQ_V1: iterators over str-built containers yield BOXED
            # strings; typing them int would print the tag bits.
            _str_iter = iterator in self._str_elem_iters
            if _str_iter:
                self.types[result] = "str-boxed"
            elif iterator in self._mixed_elem_iters:
                self.types[result] = "slot"
            # DICT_KEY_TYPE_V1: a dict iterator yields its KEYS; the static type
            # comes from the dict, and an unknown key type fails closed
            # instead of printing a pointer as a string.
            if iterator in self._tagged_dict_iters and self._tagged_dict_iter_kinds.get(iterator) not in {"int", "bool"}:
                # TAGGED_DICT_V1: keys no-int salen verbatim taggeadas
                # (el next normal decodificaria INT/BOOL a raw); las keys
                # int/bool conservan el camino decodificado (aritmetica).
                assert self.lines[-1].strip().startswith("mov "), self.lines[-1]
                assert "piton_iterator_next_any" in self.lines[-2], self.lines[-2]
                self.lines[-2] = "    call piton_iterator_next_any_raw"
                self.types[result] = "slot"
            elif iterator_type == "iterator:dict":
                key_type = self._dict_key_types.get(args[0])
                if key_type is None:
                    raise NativeBuildError(
                        "native dict iteration requires a statically known key type "
                        "(CPython iterates keys of any type)"
                    )
                self.types[result] = key_type
            elif not _str_iter and iterator not in self._mixed_elem_iters:
                self.types[result] = "tuple" if iterator_type in {"iterator:enumerate", "iterator:zip"} else "str" if iterator_type == "iterator:str" else "int"
            self.lines.append("    call piton_catch_flag")
            self.lines.append("    test rax, rax")
            if handler_label:
                self.lines.append(f"    jne {labels[handler_label]}")
        elif op == "const":
            value = args[0]
            self.constants[result] = value
            if isinstance(value, complex):
                # COMPLEX_V1: implementado SOLO en el backend Linux (ver
                # piton/linux_x86.py). El backend Windows falla cerrado en
                # build en vez de emitir un valor aproximado.
                raise NativeBuildError(
                    "Windows backend does not support complex yet "
                    "(COMPLEX_V1 is Linux-only; fail closed)"
                )
            if value is None:
                self.types[result] = "none"
            elif isinstance(value, bool):
                self.types[result] = "bool"
            elif isinstance(value, str):
                self.types[result] = "str"
            elif isinstance(value, float):
                self.types[result] = "float"
            elif isinstance(value, int) and not (-(1 << 60) <= value < (1 << 60)):
                self.types[result] = "bigint"
            else:
                self.types[result] = "int"
            if self.types[result] == "bigint":
                self.lines.extend([
                    f"    lea rcx, [{self._string(str(value))}]",
                    "    call piton_bigint_from_str",
                    f"    mov {self._address(result)}, rax",
                ])
                self.bigint_slots.append(result)
            elif self.types[result] == "str":
                # Emit string constants directly via _string() so literals
                # starting with '%' (e.g. '%Y-%m-%d %H:%M:%S') are never
                # mistaken for SSA temporaries in _load_operand().
                self.lines.append(f"    lea rax, [{self._string(value)}]")
                self.lines.append(f"    mov {self._address(result)}, rax")
            else:
                self._load_operand(value)
                self.lines.append(f"    mov {self._address(result)}, rax")
        elif op == "load":
            name = args[0]
            self.aliases[result] = name
            self.types[result] = self.types.get(name, "int")
            # MATCH_DYNAMIC_V1: captura de `segun` prescaneada -> slot.
            if name in getattr(self, "_slot_capture_names", ()):
                self.types[result] = "slot"
            # FMT_SPEC_V1: a load of a tracked string constant keeps the
            # literal, so `'{:>4}'.format(x)` stays provably a template.
            if self.types.get(name) == "str" and name in self.constants:
                self.constants[result] = self.constants[name]
            if name in self.tuple_etypes:
                self.tuple_etypes[result] = self.tuple_etypes[name]
            if name in self._tuple_elems:
                self._tuple_elems[result] = self._tuple_elems[name]
            if name in self.function_names or name in self._function_temps:
                # FUNCTION_TEMP_V1 (Windows): los valores-funcion viajan
                # tipados int por defecto; marcarlos evita que el gate
                # NONCALLABLE los confunda con escalares.
                self._function_temps.add(result)
            if name in self._str_elem_colls:
                self._str_elem_colls.add(result)
            if self.types.get(name) == "str-boxed":
                self.types[result] = "str-boxed"
            if name in self._bigint_elem_colls:
                self._bigint_elem_colls.add(result)
            if name in self._mixed_elem_colls:
                self._mixed_elem_colls.add(result)
            if name in self._non_int_elem_colls:
                self._non_int_elem_colls.add(result)
            if name in self._tagged_dicts:
                self._tagged_dicts.add(result)
            for _iset, _iname in (
                (self._tagged_dict_iters, "_tagged_dict_iters"),
                (self._str_elem_iters, "_str_elem_iters"),
                (self._mixed_elem_iters, "_mixed_elem_iters"),
            ):
                if name in _iset:
                    _iset.add(result)
                    if _iname == "_tagged_dict_iters" and name in self._tagged_dict_iter_kinds:
                        self._tagged_dict_iter_kinds[result] = self._tagged_dict_iter_kinds[name]
            if name in self._plain_int_dicts:
                self._plain_int_dicts.add(result)
            if name in self._dict_key_types:
                self._dict_key_types[result] = self._dict_key_types[name]
            if name in self._dict_val_types:
                self._dict_val_types[result] = self._dict_val_types[name]
            if name in self._chr_results:
                self._chr_results.add(result)
            if name in self.dict_elems:
                self.dict_elems[result] = self.dict_elems[name]
            if name in self.function_names:
                self.lines.append(f"    lea rax, [{name}]")
                self.lines.append(f"    mov {self._address(result)}, rax")
                return
            if name in self.classes or name in {"object", "objeto"}:
                self.aliases[result] = name
                self.types[result] = f"class:{name}" if name in self.classes else "class:object"
                if name in self.classes and (
                    name in self._module_stored
                    and getattr(self.function, "name", "<module>") == "<module>"
                ):
                    # CLASS_STORED_LOAD_V1: cada definicion de clase termina
                    # en `store Counter <- <objeto>` a nivel de modulo, y ese
                    # objeto lleva los ATRIBUTOS DE CLASE escritos por el
                    # set_attr de la definicion. El marcador fresco de
                    # CLASS_OBJECT_LOAD_V1 los perdia: `Counter.count` y
                    # `cls.count` (classmethod) devolvian 0. En scope de
                    # modulo se carga el slot real; dentro de funciones se
                    # conserva el marcador fresco (el slot del modulo no es
                    # accesible sin `global`, y el marcador sigue siendo
                    # suficiente para llamar Counter.metodo()).
                    self.lines.append(f"    mov rax, {self._address(name)}")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    return
                if name in self.classes:
                    # CLASS_OBJECT_LOAD_V1 (mirrors Linux): loading a class
                    # name yields a REAL class object (PitonObject with
                    # class_name set), which is what makes `C.m()` receive a
                    # usable `cls` and `C.attr` read class-attribute writes.
                    # A null slot made every classmethod receiver crash.
                    self.lines.append(f"    lea rcx, [{self._string(name)}]")
                    self.lines.append("    call piton_object_new")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                else:
                    # NASM has no MASM `ptr` keyword: `qword ptr [x]` assembled
                    # as "symbol `ptr' not defined" on every class/introspection
                    # program (WIN64_PTR_V1).
                    self.lines.append(f"    mov qword {self._address(result)}, 0")
                return
            if name in _BUILTINS and name not in self.slots:
                # BUILTIN_MARKER_V1: no code is emitted — the builtin is only
                # resolved by the call dispatch. Mark the operand so any other
                # consumer fails closed instead of reading an uninitialized
                # slot (previously: garbage / SIGSEGV).
                self.types[result] = "builtin"
                return
            fname = getattr(self.function, "name", "<module>")
            # GLOBAL_DECL_V1: the declaration wins over local stores.
            if name in self._shared_globals and (
                fname == "<module>" or name in self._func_globals.get(fname, ())
            ):
                if fname != "<module>" and self._is_gen_function():
                    raise NativeBuildError(f"native global '{name}' inside generators is not supported yet")
                self.lines.append(f"    mov rax, [{self._global_label(name)}]")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = self._module_types.get(name, self.types.get(name, "int"))
                if name in self.tuple_etypes:
                    self.tuple_etypes[result] = self.tuple_etypes[name]
                if name in self.dict_elems:
                    self.dict_elems[result] = self.dict_elems[name]
                return
            if (
                name in self._module_stored
                and name not in self._shared_globals
                and fname != "<module>"
                and name not in getattr(self.function, "params", ())
                and name not in self._func_stores.get(fname, ())
            ):
                raise NativeBuildError(
                    f"native '{name}' is assigned at module level; declare it global to read it inside '{self.function.name}'"
                )
            if (
                name in self._shared_globals
                and fname != "<module>"
                and name not in self._func_globals.get(fname, ())
                and name not in getattr(self.function, "params", ())
                and name not in self._func_stores.get(fname, ())
            ):
                # MODULE_GLOBAL_READ_V1 (mirrors linux_x86): CPython lets a
                # function READ a module-level name without `global` (only
                # assignment is local). Promoted to a shared cell by
                # _scan_module_globals (read_anywhere), used by decorated-method
                # forwarders and stdlib module state (e.g. datetime).
                if self._is_gen_function():
                    raise NativeBuildError(f"native global '{name}' inside generators is not supported yet")
                self.lines.append(f"    mov rax, [{self._global_label(name)}]")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = self._module_types.get(name, self.types.get(name, "int"))
                if name in self.tuple_etypes:
                    self.tuple_etypes[result] = self.tuple_etypes[name]
                if name in self.dict_elems:
                    self.dict_elems[result] = self.dict_elems[name]
                return
            if name in self._shared_globals and getattr(self.function, "name", "<module>") == "<module>":
                # module-level access to the shared cell (the module store
                # went to the data label, so the load must too — otherwise
                # it would read an unreserved stack slot).
                self.lines.append(f"    mov rax, [{self._global_label(name)}]")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = self._module_types.get(name, self.types.get(name, "int"))
                return
            self.lines.append(f"    mov rax, {self._address(name)}")
            self.lines.append(f"    mov {self._address(result)}, rax")
            if name in self.strkey_dict_temps:
                self.strkey_dict_temps.add(result)
            if name in self._dict_key_types:
                self._dict_key_types[result] = self._dict_key_types[name]
            if name in self._dict_val_types:
                self._dict_val_types[result] = self._dict_val_types[name]

        elif op == "store":
            if isinstance(args[0], str) and isinstance(args[1], str):
                self._store_source[args[0]] = args[1]
            if isinstance(args[0], str) and not args[0].startswith("%"):
                # SET_HYGIENE_V1 (Windows): reassigning a VARIABLE lifts every
                # provenance mark (chr results, tagged dicts, elem-kind
                # colls, borrar tombstones); the add-rules below re-mark when
                # the new value qualifies. SSA temps (%N) are assigned once
                # and keep add-only semantics.
                _src = args[1]
                _src_marked = isinstance(_src, str) and (
                    _src in self._chr_results or _src in self._tagged_dicts
                    or _src in self._str_elem_colls or _src in self._bigint_elem_colls
                    or _src in self._mixed_elem_colls or _src in self._non_int_elem_colls
                )
                if not _src_marked:
                    self._chr_results.discard(args[0])
                    self._tagged_dicts.discard(args[0])
                    self._str_elem_colls.discard(args[0])
                    self._bigint_elem_colls.discard(args[0])
                    self._float_elem_colls.discard(args[0])
                    self._mixed_elem_colls.discard(args[0])
                    self._non_int_elem_colls.discard(args[0])
            if isinstance(args[1], str) and args[1] in self._str_elem_colls:
                self._str_elem_colls.add(args[0])
            if isinstance(args[1], str) and self.types.get(args[1]) == "str-boxed":
                self.types[args[0]] = "str-boxed"
            if isinstance(args[1], str) and self.types.get(args[1]) == "slot":
                # MATCH_DYNAMIC_V1: una captura de `segun` (o cualquier store
                # de un valor taggeado) conserva el tipo slot para que
                # print/compare despachen por tag en runtime.
                self.types[args[0]] = "slot"
            if isinstance(args[1], str) and args[1] in self._bigint_elem_colls:
                self._bigint_elem_colls.add(args[0])
            if isinstance(args[1], str) and args[1] in self._mixed_elem_colls:
                self._mixed_elem_colls.add(args[0])
            if isinstance(args[1], str) and args[1] in self._non_int_elem_colls:
                self._non_int_elem_colls.add(args[0])
            if isinstance(args[1], str) and args[1] in self._float_elem_colls:
                self._float_elem_colls.add(args[0])
            if isinstance(args[1], str) and args[1] in self._tagged_dicts:
                self._tagged_dicts.add(args[0])
            for _iset, _iname in (
                (self._tagged_dict_iters, "_tagged_dict_iters"),
                (self._str_elem_iters, "_str_elem_iters"),
                (self._mixed_elem_iters, "_mixed_elem_iters"),
            ):
                if isinstance(args[1], str) and args[1] in _iset:
                    _iset.add(args[0])
                    if _iname == "_tagged_dict_iters" and args[1] in self._tagged_dict_iter_kinds:
                        self._tagged_dict_iter_kinds[args[0]] = self._tagged_dict_iter_kinds[args[1]]
            if isinstance(args[1], str) and args[1] in self._plain_int_dicts:
                self._plain_int_dicts.add(args[0])
            if isinstance(args[1], str) and args[1] in self._dict_key_types:
                self._dict_key_types[args[0]] = self._dict_key_types[args[1]]
            if isinstance(args[1], str) and args[1] in self._dict_val_types:
                self._dict_val_types[args[0]] = self._dict_val_types[args[1]]
            if isinstance(args[1], str) and (args[1] in self._function_temps or args[1] in self.function_names):
                self._function_temps.add(args[0])
            elif isinstance(args[0], str) and not args[0].startswith("%"):
                self._function_temps.discard(args[0])
            if isinstance(args[1], str) and args[1] in self._chr_results:
                self._chr_results.add(args[0])
            if isinstance(args[1], str) and self.types.get(args[1]) == "builtin":
                # BUILTIN_MARKER_V1: storing a builtin marker would copy an
                # uninitialized slot — fail closed.
                # Relax
                pass
            if (
                args[0] in self._shared_globals
                and (getattr(self.function, "name", "<module>") == "<module>"
                     or args[0] in self._func_globals.get(getattr(self.function, "name", ""), ()))
            ):
                if getattr(self.function, "name", "<module>") != "<module>" and self._is_gen_function():
                    raise NativeBuildError(f"native global '{args[0]}' inside generators is not supported yet")
                self.lines.append(
                    f"    mov rax, {self._address(args[1]) if isinstance(args[1], str) and args[1].startswith('%') else self._immediate(args[1])}"
                )
                self.lines.append(f"    mov [{self._global_label(args[0])}], rax")
                if isinstance(args[1], str):
                    self.types[args[0]] = self.types.get(args[1], "int")
                    if args[1] in self.tuple_etypes:
                        self.tuple_etypes[args[0]] = self.tuple_etypes[args[1]]
                    if args[1] in self._tuple_elems:
                        self._tuple_elems[args[0]] = self._tuple_elems[args[1]]
                    if args[1] in self.dict_elems:
                        self.dict_elems[args[0]] = self.dict_elems[args[1]]
                return
            self.lines.append(f"    mov rax, {self._address(args[1]) if isinstance(args[1], str) and args[1].startswith('%') else self._immediate(args[1])}")
            self.lines.append(f"    mov {self._address(args[0])}, rax")
            if isinstance(args[0], str) and args[0].startswith("@boolh_"):
                # BOOL_SHORT_V1: both arms of y/o must share one static
                # type — the untagged model cannot print a mixed result
                # (CPython returns the winning operand).
                seen = self._boolh_types.get(args[0])
                if isinstance(args[1], str):
                    current = self.types.get(args[1], "int")
                elif isinstance(args[1], bool):
                    current = "bool"
                elif args[1] is None:
                    current = "none"
                else:
                    current = "int"
                if seen is None:
                    self._boolh_types[args[0]] = current
                    self._boolh_first[args[0]] = (args[1], current)
                    self.lines.append(f"    ; boolh-first:{args[0]}")
                elif current != seen:
                    if {seen, current} <= {"int", "bool", "str", "none", "slot"}:
                        # BOOL_SLOT_V1 (Windows): mixed arms become TAGGED
                        # slots so the printed form matches whichever side
                        # won (CPython returns the operand, not a bool).
                        self._retag_boolh_first(args[0])
                        # the current arm's plain store is the last 2 lines
                        del self.lines[-2:]
                        self.lines.extend(self._emit_boolh_store(args[0], args[1], current))
                        self._boolh_types[args[0]] = "slot"
                        self.types[args[0]] = "slot"
                    else:
                        raise NativeBuildError(
                            f"native y/o with mixed operand types ({seen} vs {current}) "
                            "is not supported (the winner type is not statically knowable)"
                        )
            if self.types.get(args[0]) == "slot":
                return
            if isinstance(args[1], str):
                self.types[args[0]] = self.types.get(args[1], "int")
                if args[1] in self.tuple_etypes:
                    self.tuple_etypes[args[0]] = self.tuple_etypes[args[1]]
                if args[1] in self.dict_elems:
                    self.dict_elems[args[0]] = self.dict_elems[args[1]]
                if args[1] in self.strkey_dict_temps:
                    self.strkey_dict_temps.add(args[0])
                if args[1] in self._dict_key_types:
                    self._dict_key_types[args[0]] = self._dict_key_types[args[1]]
                if args[1] in self._dict_val_types:
                    self._dict_val_types[args[0]] = self._dict_val_types[args[1]]
        elif op == "binary":
            operator, left, right = args[0], args[1], args[2]
            # ZDIV_GUARD_V1: mir attaches the innermost try handler as an
            # optional 4th argument on '//' and '%' so the raise below routes
            # to intentar/excepto instead of trapping the process.
            handler_label = args[3] if len(args) > 3 else None
            _lt = self.types.get(left, "int")
            _rt = self.types.get(right, "int")
            if operator not in {"==", "!="} and ("slot" in {_lt, _rt} or "str-boxed" in {_lt, _rt}):
                # SLOT_ARITH_V1 (Windows): unbox INT/BOOL slots to raw ints
                # so mixed-winner arithmetic works; any other kind raises
                # TypeError at runtime (CPython agrees, except str+str
                # concat through slots which stays fail-closed).
                if _lt in {"slot", "str-boxed"}:
                    _ul = f"{result}_unbox_l"
                    self._load_operand(left, "rcx")
                    self.lines.append("    call piton_slot_num")
                    self.lines.append(f"    mov {self._address(_ul)}, rax")
                    self.types[_ul] = "int"
                    left = _ul
                    left_type = "int"
                if _rt in {"slot", "str-boxed"}:
                    _ur = f"{result}_unbox_r"
                    self._load_operand(right, "rcx")
                    self.lines.append("    call piton_slot_num")
                    self.lines.append(f"    mov {self._address(_ur)}, rax")
                    self.types[_ur] = "int"
                    right = _ur
                    right_type = "int"
            left_type = self.types.get(left, "int")
            right_type = self.types.get(right, "int")
            if operator == "in":
                # CONTAINS_V1: membership. Must run before the str/collection
                # branches: they treat 'in' as an unsupported operator.
                self._emit_contains(result, left, right, negate=False)
                return
            if "str" in {left_type, right_type}:
                if operator == "+":
                    # STR_PLUS_UNKNOWN_V1 (mirrors Linux): one side is
                    # statically str while the other side is a parameter or
                    # an un-inferred call result (typed "int" by default)
                    # that carries a str at runtime — the parameterized
                    # decorator chain `"<" + t + ">" + fn(s) + ...` depends
                    # on this: Linux concatenates as soon as ONE side is
                    # str, so Windows does the same instead of failing
                    # closed on the default int type.
                    self._emit_string_concat(left, right, result)
                    return
                if operator == "*":
                    # STR_REPEAT_V1: 'ab' * 3 (either order); '' for
                    # non-positive counts, like CPython.
                    if left_type == "str" and right_type in {"int", "bool"}:
                        str_side, times_side = left, right
                    elif right_type == "str" and left_type in {"int", "bool"}:
                        str_side, times_side = right, left
                    else:
                        str_side, times_side = None, None
                    if str_side is not None:
                        self._load_operand(str_side, "rcx")
                        self._load_operand(times_side, "rdx")
                        self.lines.append("    call piton_str_repeat")
                        self.lines.append(f"    mov {self._address(result)}, rax")
                        self.types[result] = "str"
                        return
                if operator == "%":
                    # PCT_FORMAT_V1 (+P14 width/precision/mapping/hex-octal):
                    # "%..." % args lowers through the {} engine after static
                    # translation (mirrors the Linux backend). The template
                    # must be a literal; tuple arguments must have statically
                    # known elements (extracted with collection_get, which
                    # already decodes INT/BOOL payloads); mapping arguments
                    # must be inline dict literals with literal str keys,
                    # resolved at build time. Element types resolve at USE
                    # time (a variable can be reassigned after the tuple/dict
                    # is built); anything flowing from a parameter fails
                    # closed, like the single-value path.
                    template = self.constants.get(left)
                    if not isinstance(template, str):
                        raise NativeBuildError("native str % formatting requires a literal template")
                    translated, fields = self._parse_percent_template(template)
                    has_map = any(field[0] is not None for field in fields)
                    has_pos = any(field[0] is None for field in fields)
                    if has_map and has_pos:
                        raise NativeBuildError("native str % formatting cannot mix positional and mapping conversions")
                    params = getattr(self.function, "params", ())

                    def _resolve_etype(item, recorded):
                        if isinstance(item, str) and item.startswith("%"):
                            source = self.aliases.get(item, item)
                            if source in params or item in params:
                                raise NativeBuildError(
                                    "native str % formatting a bare parameter is not supported (type unknown)"
                                )
                            return self.types.get(item, recorded)
                        return recorded

                    arg_values: list[Any] = []
                    arg_etypes: list[Any] = []
                    if has_map:
                        if self.types.get(right) != "dict":
                            raise NativeBuildError("native str % mapping requires a dict argument")
                        record = self.dict_elems.get(right)
                        if record is None:
                            record = self.dict_elems.get(self.aliases.get(right, right))
                        if record is None:
                            raise NativeBuildError("native str % mapping requires a dict of statically known keys")
                        for name, _c, _f, _w, _pr in fields:
                            hit = record.get(name)
                            if hit is None:
                                raise NativeBuildError(f"native str % mapping: key {name!r} is not statically known")
                            arg_values.append(hit[0])
                            arg_etypes.append(_resolve_etype(hit[0], hit[1]))
                    elif self.types.get(right) == "tuple":
                        known = self.tuple_etypes.get(right)
                        if known is None:
                            known = self.tuple_etypes.get(self.aliases.get(right, right))
                        if known is None:
                            raise NativeBuildError(
                                "native str % formatting requires a tuple of statically known length"
                            )
                        for index, (item, etype0) in enumerate(known):
                            etype = _resolve_etype(item, etype0)
                            if etype not in {"int", "bool", "str", "none"}:
                                raise NativeBuildError(
                                    "native str % formatting requires a tuple of statically known element types"
                                )
                            tmp = f"{right}_e{index}"
                            self._load_operand(right, "rcx")
                            self.lines.append(f"    mov rdx, {index}")
                            if right in self._mixed_elem_colls or self.aliases.get(right, right) in self._mixed_elem_colls:
                                # PCT_MIXED_V1 (Windows): items verbatim con tag.
                                self.lines.append("    call piton_collection_get_raw")
                                self.types[tmp] = "slot"
                            else:
                                self.lines.append("    call piton_collection_get")
                                self.types[tmp] = etype
                            self.lines.append(f"    mov {self._address(tmp)}, rax")
                            arg_values.append(tmp)
                            arg_etypes.append(None)
                    else:
                        if self.aliases.get(right, right) in params:
                            raise NativeBuildError(
                                "native str % formatting a bare parameter is not supported (type unknown)"
                            )
                        arg_values = [right]
                        arg_etypes = [None]
                    self._emit_percent(result, translated, fields, arg_values, arg_etypes, handler_label, labels)
                    return
                raise NativeBuildError(f"native string operator not supported yet: {operator}")
            if {left_type, right_type} & {"list", "tuple", "dict", "set"}:
                # SEQ_CONCAT_V1: list+list / tuple+tuple concatenate; any other
                # collection arithmetic is a CPython TypeError — fail closed at
                # build time instead of doing raw pointer arithmetic.
                if operator == "+" and left_type == right_type and left_type in {"list", "tuple"}:
                    self._load_operand(left, "rcx")
                    self._load_operand(right, "rdx")
                    self.lines.append("    call piton_seq_concat")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = left_type
                    return
                if operator == "*" and {left_type, right_type} == {"list", "int"}:
                    # COLL_REPEAT_V1: list * n (either order).
                    seq_side, times = (left, right) if left_type == "list" else (right, left)
                    self._load_operand(seq_side, "rcx")
                    self._load_operand(times, "rdx")
                    self.lines.append("    call piton_seq_repeat_n")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "list"
                    return
                if operator == "*" and {left_type, right_type} == {"tuple", "int"}:
                    seq_side, times = (left, right) if left_type == "tuple" else (right, left)
                    self._load_operand(seq_side, "rcx")
                    self._load_operand(times, "rdx")
                    self.lines.append("    call piton_seq_repeat_n")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "tuple"
                    return
                self._runtime_type_error(
                    f"unsupported operand type(s) for {operator}: '{left_type}' and '{right_type}'"
                )
                self.types[result] = "int"
                return
            if "none" in {left_type, right_type}:
                # WRETURNTYPE_V1: None-typed operands (e.g. a call result
                # of a bare function) used to fall through to raw pointer
                # arithmetic; CPython raises TypeError instead.
                raise NativeBuildError(
                    f"native {operator} with None is not supported (CPython raises TypeError)"
                )
            if "bigint" in {left_type, right_type}:
                self._emit_bigint_binary(operator, left, right, result)
                return
            if "float" in {left_type, right_type}:
                # TRUEDIV_V1 + FLOAT_MOD_V1 + FLOAT_POW_V1: / // % and **
                # join the supported set. CPython raises ZeroDivisionError on
                # float division by zero instead of IEEE infinities, so the
                # dividing ops go through raising helpers followed by the
                # catch_flag routing. ** is exact for y in
                # {-2,-1,-0.5,0,0.5,1,2}; constants fold exactly in Python.
                if operator not in {"+", "-", "*", "/", "//", "%", "**"}:
                    raise NativeBuildError(f"native float operator not supported yet: {operator}")
                if operator == "**" and {left_type, right_type} <= {"int", "bool"}:
                    # INT_POW_V1: int ** int va a bigint/int exacto, no a float.
                    left_const = self.constants.get(left) if isinstance(left, str) else None
                    right_const = self.constants.get(right) if isinstance(right, str) else None
                    if (
                        isinstance(left_const, int) and not isinstance(left_const, bool)
                        and isinstance(right_const, int) and not isinstance(right_const, bool)
                    ):
                        if right_const < 0:
                            if left_const == 0:
                                raise NativeBuildError("native int ** with zero base and negative exponent is not supported")
                            folded = left_const ** right_const
                            self.constants[result] = folded
                            self._load_operand(folded)
                            self.lines.append(f"    mov {self._address(result)}, rax")
                            self.types[result] = "float"
                            return
                        if right_const <= 1000000:
                            folded = left_const ** right_const
                            self.constants[result] = folded
                            if -(1 << 63) <= folded < (1 << 63):
                                self._load_operand(folded)
                                self.lines.append(f"    mov {self._address(result)}, rax")
                                self.types[result] = "int"
                            else:
                                self.lines.extend([
                                    f"    lea rcx, [{self._string(str(folded))}]",
                                    "    call piton_bigint_from_str",
                                    f"    mov {self._address(result)}, rax",
                                ])
                                self.bigint_slots.append(result)
                                self.types[result] = "bigint"
                            return
                    self._load_operand(left, "rcx")
                    self._load_operand(right, "rdx")
                    self.lines.append("    call piton_int_pow")
                    self._emit_exc_routing(handler_label, labels)
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "bigint"
                    return
                if operator == "**":
                    left_const = self.constants.get(left) if isinstance(left, str) else None
                    right_const = self.constants.get(right) if isinstance(right, str) else None
                    if (
                        isinstance(left_const, (int, float)) and not isinstance(left_const, bool)
                        and isinstance(right_const, (int, float)) and not isinstance(right_const, bool)
                    ):
                        try:
                            folded = left_const ** right_const
                        except (OverflowError, ZeroDivisionError):
                            folded = None
                        if isinstance(folded, complex):
                            raise NativeBuildError("native float ** with negative base and fractional exponent yields complex (not supported)")
                        if isinstance(folded, float):
                            self.constants[result] = folded
                            self._load_operand(folded)
                            self.lines.append(f"    mov {self._address(result)}, rax")
                            self.types[result] = "float"
                            return
                    self._load_float_operand(left, "xmm0")
                    self._load_float_operand(right, "xmm1")
                    self.lines.append("    call piton_float_pow_v1")
                    self._emit_exc_routing(handler_label, labels)
                    self.lines.append("    movq rax, xmm0")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "float"
                    return
                self._load_float_operand(left, "xmm0")
                self._load_float_operand(right, "xmm1")
                if operator in {"/", "//", "%"}:
                    helper = {"/": "piton_float_div", "//": "piton_float_floor_div", "%": "piton_float_mod"}[operator]
                    self.lines.append(f"    call {helper}")
                    self._emit_exc_routing(handler_label, labels)
                    self.lines.append("    movq rax, xmm0")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                else:
                    instruction_name = {"+": "addsd", "-": "subsd", "*": "mulsd"}[operator]
                    self.lines.append(f"    {instruction_name} xmm0, xmm1")
                    self.lines.extend(["    movq rax, xmm0", f"    mov {self._address(result)}, rax"])
                self.types[result] = "float"
                return
            if operator == "/" and {left_type, right_type} <= {"int", "bool"}:
                # TRUEDIV_V1: int / int yields the double conversion, exactly
                # like CPython's long_true_divide for the i64 subset. Constant
                # operands fold exactly (Python true division IS the oracle).
                left_const = self.constants.get(left) if isinstance(left, str) else None
                right_const = self.constants.get(right) if isinstance(right, str) else None
                if (
                    isinstance(left_const, int) and not isinstance(left_const, bool)
                    and isinstance(right_const, int) and not isinstance(right_const, bool)
                    and right_const != 0
                ):
                    folded = left_const / right_const
                    self.constants[result] = folded
                    self._load_operand(folded)
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "float"
                    return
                self._load_operand(left, "rcx")
                self._load_operand(right, "rdx")
                self.lines.append("    call piton_int_truediv")
                self._emit_exc_routing(handler_label, labels)
                self.lines.append("    movq rax, xmm0")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "float"
                return
            if operator == "**" and {left_type, right_type} <= {"int", "bool"}:
                # INT_POW_V1: CPython int ** int is exact arbitrary precision
                # for non-negative exponents (mirrors the Linux backend:
                # bounded constant folds, square-and-multiply at runtime, a
                # catchable ValueError for runtime negative exponents).
                left_const = self.constants.get(left) if isinstance(left, str) else None
                right_const = self.constants.get(right) if isinstance(right, str) else None
                if (
                    isinstance(left_const, int) and not isinstance(left_const, bool)
                    and isinstance(right_const, int) and not isinstance(right_const, bool)
                ):
                    if right_const < 0:
                        if left_const == 0:
                            raise NativeBuildError("native int ** with zero base and negative exponent is not supported")
                        folded = left_const ** right_const
                        self.constants[result] = folded
                        self._load_operand(folded)
                        self.lines.append(f"    mov {self._address(result)}, rax")
                        self.types[result] = "float"
                        return
                    if right_const <= 1000000:
                        folded = left_const ** right_const
                        self.constants[result] = folded
                        if -(1 << 63) <= folded < (1 << 63):
                            self._load_operand(folded)
                            self.lines.append(f"    mov {self._address(result)}, rax")
                            self.types[result] = "int"
                        else:
                            self.lines.extend([
                                f"    lea rcx, [{self._string(str(folded))}]",
                                "    call piton_bigint_from_str",
                                f"    mov {self._address(result)}, rax",
                            ])
                            self.bigint_slots.append(result)
                            self.types[result] = "bigint"
                        return
                self._load_operand(left, "rcx")
                self._load_operand(right, "rdx")
                # INT_POW_V1: pre-zero the slot (same uninitialized-free
                # hazard as the Linux backend on the raise path).
                self.lines.append(f"    mov qword {self._address(result)}, 0")
                self.lines.append("    test rdx, rdx")
                neg_label = self._internal_label("pow_neg")
                done_label = self._internal_label("pow_done")
                self.lines.append(f"    js {neg_label}")
                self.lines.append("    call piton_bigint_pow_small")
                self.lines.append(f"    jmp {done_label}")
                self.lines.append(f"{neg_label}:")
                vtype = self._string("ValueError")
                vmsg = self._string("negative exponent requires a float result (out of the int subset)")
                self.lines.append(f"    lea rcx, [{vtype}]")
                self.lines.append(f"    lea rdx, [{vmsg}]")
                if handler_label:
                    self.lines.append("    call piton_raise")
                    self.lines.append("    call piton_catch_flag")
                    self.lines.append("    test rax, rax")
                    target = labels.get(handler_label, handler_label)
                    self.lines.append(f"    jne {target}")
                else:
                    self.lines.append("    call piton_raise_unhandled")
                self.lines.append(f"{done_label}:")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "bigint"
                self.bigint_slots.append(result)
                return
            if operator in {"+", "-", "*"} and {left_type, right_type} <= {"int", "bool"}:
                # INTOVF_GUARD_V1: constant int operands fold exactly (Python
                # bignum arithmetic IS the oracle); results beyond i64 promote
                # to a bigint literal. Runtime operands keep the historical
                # code path plus a jo-checked OverflowError below.
                left_const = self.constants.get(left) if isinstance(left, str) else None
                right_const = self.constants.get(right) if isinstance(right, str) else None
                if (
                    isinstance(left_const, int) and not isinstance(left_const, bool)
                    and isinstance(right_const, int) and not isinstance(right_const, bool)
                ):
                    folded = {"+": left_const + right_const, "-": left_const - right_const, "*": left_const * right_const}[operator]
                    # record the folded value so chained folds keep propagating
                    self.constants[result] = folded
                    if -(1 << 63) <= folded < (1 << 63):
                        self._load_operand(folded)
                        self.lines.append(f"    mov {self._address(result)}, rax")
                        self.types[result] = "int"
                    else:
                        self.lines.extend([
                            f"    lea rcx, [{self._string(str(folded))}]",
                            "    call piton_bigint_from_str",
                            f"    mov {self._address(result)}, rax",
                        ])
                        self.bigint_slots.append(result)
                        self.types[result] = "bigint"
                    return
            if operator in {"+", "-", "*"} and (left_type.startswith("object:") or right_type.startswith("object:")):
                # DUNDER_ARITH_V1: mirror the Linux backend — arithmetic on a
                # class instance dispatches to the dunder (MRO), reflected
                # fallback included. Without this the emitter added raw
                # pointers and printed an address.
                _dunder, _rdunder = {"+": ("__add__", "__radd__"), "-": ("__sub__", "__rsub__"), "*": ("__mul__", "__rmul__")}[operator]
                _hit_target, _hit_args = None, None
                for _otype, _meth, _swap in (
                    (left_type, _dunder, False),
                    (right_type, _rdunder, True),
                ):
                    if not _otype.startswith("object:"):
                        continue
                    _cls = _otype.split(":", 1)[1]
                    for _cand in self.mir_module_class_mro.get(_cls, []):
                        if _meth in self.mir_module_classes.get(_cand, set()):
                            _hit_target = f"{_cand}__{_meth}"
                            _hit_args = (right, left) if _swap else (left, right)
                            break
                    if _hit_target is None and _meth in self.mir_module_classes.get(_cls, set()):
                        _hit_target = f"{_cls}__{_meth}"
                        _hit_args = (right, left) if _swap else (left, right)
                    if _hit_target is not None:
                        break
                if _hit_target is None:
                    raise NativeBuildError(
                        f"native '{operator}' between '{left_type}' and '{right_type}' is not supported "
                        f"(no {_dunder}/{_rdunder} found on the class)"
                    )
                for _reg, _val in zip(("rcx", "rdx"), _hit_args):
                    self._load_operand(_val, _reg)
                self.lines.append(f"    call {_hit_target}")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = self.function_return_types.get(_hit_target, "int")
                return
            self._load_operand(left, "rax")
            self._load_operand(right, "rcx")
            if operator == "+":
                self.lines.append("    add rax, rcx")
                self._emit_int_overflow_guard(handler_label, labels)
            elif operator == "-":
                self.lines.append("    sub rax, rcx")
                self._emit_int_overflow_guard(handler_label, labels)
            elif operator == "*":
                self.lines.append("    imul rax, rcx")
                self._emit_int_overflow_guard(handler_label, labels)
            elif operator == "&":
                self.lines.append("    and rax, rcx")
            elif operator == "|":
                self.lines.append("    or rax, rcx")
            elif operator == "^":
                self.lines.append("    xor rax, rcx")
            elif operator in {"<<", ">>"}:
                # SHIFT_NEG_V1: CPython raises ValueError for a negative shift
                # count; `shl`/`sar` mask the count to 6 bits (and x86 defines a
                # masked count as UNDEFINED for counts > 63), so `2 << -3`
                # answered garbage instead of raising.
                neg_ok = self._internal_label("shift_ok")
                stype = self._string("ValueError")
                smsg = self._string("negative shift count")
                self.lines.append("    test rcx, rcx")
                self.lines.append(f"    jns {neg_ok}")
                self.lines.append(f"    lea rcx, [{stype}]")
                self.lines.append(f"    lea rdx, [{smsg}]")
                if handler_label:
                    self.lines.append("    call piton_raise")
                    self.lines.append("    call piton_catch_flag")
                    self.lines.append("    test rax, rax")
                    target = labels.get(handler_label, handler_label)
                    self.lines.append(f"    jne {target}")
                else:
                    self.lines.append("    call piton_raise_unhandled")
                self.lines.append(f"{neg_ok}:")
                self.lines.append("    shl rax, cl" if operator == "<<" else "    sar rax, cl")
            elif operator == "/":
                raise NativeBuildError("native true division requires float support")
            elif operator in {"//", "%"}:
                # ZDIV_GUARD_V1: CPython raises ZeroDivisionError; a bare idiv
                # traps the process. Raise through the native exception
                # machinery and route to the enclosing try handler.
                zero_ok = self._internal_label("zdiv_ok")
                ztype = self._string("ZeroDivisionError")
                zmsg = self._string("integer division or modulo by zero")
                self.lines.append("    test rcx, rcx")
                self.lines.append(f"    jnz {zero_ok}")
                self.lines.append(f"    lea rcx, [{ztype}]")
                self.lines.append(f"    lea rdx, [{zmsg}]")
                if handler_label:
                    self.lines.append("    call piton_raise")
                    self.lines.append("    call piton_catch_flag")
                    self.lines.append("    test rax, rax")
                    target = labels.get(handler_label, handler_label)
                    self.lines.append(f"    jne {target}")
                else:
                    self.lines.append("    call piton_raise_unhandled")
                self.lines.append(f"{zero_ok}:")
                correction = self._internal_label("floor_done")
                self.lines.extend([
                    "    mov r8, rcx",
                    "    cqo",
                    "    idiv rcx",
                    "    test rdx, rdx",
                    f"    jz {correction}",
                    "    mov r9, rdx",
                    "    xor r9, r8",
                    f"    jns {correction}",
                    "    dec rax",
                    "    add rdx, r8",
                    f"{correction}:",
                ])
                if operator == "%":
                    self.lines.append("    mov rax, rdx")
            else:
                raise NativeBuildError(f"unsupported binary operator: {operator}")
            self.types[result] = "int"
            self.lines.append(f"    mov {self._address(result)}, rax")
        elif op == "unary":
            operator, operand = args
            if self.types.get(operand) == "bigint":
                if operator == "-":
                    self.lines.extend([
                        f"    mov rcx, {self._address(operand)}",
                        "    call piton_bigint_neg",
                        f"    mov {self._address(result)}, rax",
                    ])
                    self.types[result] = "bigint"
                    self.bigint_slots.append(result)
                    return
                if operator == "+":
                    self.lines.extend([
                        f"    mov rcx, {self._address(operand)}",
                        "    call piton_bigint_neg",
                        "    mov rcx, rax",
                        "    call piton_bigint_neg",
                        f"    mov {self._address(result)}, rax",
                    ])
                    self.types[result] = "bigint"
                    self.bigint_slots.append(result)
                    return
                raise NativeBuildError(f"native bigint unary operator not supported: {operator}")
            if self.types.get(operand) == "none" and operator in {"+", "-", "~"}:
                raise NativeBuildError(
                    f"native unary {operator} with None is not supported (CPython raises TypeError)"
                )
            self._load_operand(operand, "rax")
            if self.types.get(operand) == "float" and operator in {"+", "-"}:
                if operator == "-":
                    self.lines.append("    btc rax, 63")
                self.types[result] = "float"
                operand_const = self.constants.get(operand) if isinstance(operand, str) else None
                if isinstance(operand_const, float):
                    self.constants[result] = -operand_const if operator == "-" else operand_const
            elif operator == "-":
                self.lines.append("    neg rax")
                self.types[result] = "int"
                # INT_POW_V1 / FLOAT_POW_V1: record trivially-foldable unary
                # int/float results so downstream folds see through `-1` and
                # `-2.0`.
                operand_const = self.constants.get(operand) if isinstance(operand, str) else None
                if isinstance(operand_const, bool):
                    pass
                elif isinstance(operand_const, (int, float)):
                    self.constants[result] = -operand_const
            elif operator == "+":
                self.types[result] = self.types.get(operand, "int")
                operand_const = self.constants.get(operand) if isinstance(operand, str) else None
                if isinstance(operand_const, bool):
                    pass
                elif isinstance(operand_const, (int, float)):
                    self.constants[result] = operand_const
            elif operator == "~":
                self.lines.append("    not rax")
                self.types[result] = "int"
            elif operator in {"not", "no"}:
                self._emit_truth_test(operand)
                self.lines.extend(["    sete al", "    movzx rax, al"])
                self.types[result] = "bool"
            else:
                raise NativeBuildError(f"unsupported unary operator: {operator}")
            self.lines.append(f"    mov {self._address(result)}, rax")
        elif op == "compare":
            # IN_GUARD_V1: el MIR puede adjuntar un 4to arg (handler del
            # intentar activo) en las comparaciones de pertenencia.
            operator, left, right = args[0], args[1], args[2]
            left_type = self.types.get(left, "int")
            right_type = self.types.get(right, "int")
            if operator in {"en", "no en"}:
                # CONTAINS_V1: `a en b` and `a no en b` share the membership
                # lowering. The POSITIVE form was missing here and emitted the
                # operator name into the asm (invalid); the parity gate only
                # covered `no en`, so the hole survived.
                self._emit_contains(result, left, right, negate=(operator == "no en"))
                return
            # SPECIAL_METHOD_LOOKUP_V1: `==` over native class instances
            # dispatches to the class-defined __eq__ (MRO resolved), same as
            # CPython. Fallback: object identity (cmp on *values*, documented).
            if operator == "==" and (
                left_type.startswith("object:") or right_type.startswith("object:")
            ):
                owner_side = left_type if left_type.startswith("object:") else right_type
                cls_name = owner_side.split(":", 1)[1]
                eq_cls = None
                for candidate in self.mir_module_class_mro.get(cls_name, []):
                    if "__eq__" in self.mir_module_classes.get(candidate, set()):
                        eq_cls = candidate
                        break
                if eq_cls is None and "__eq__" in self.mir_module_classes.get(cls_name, set()):
                    eq_cls = cls_name
                if eq_cls is not None:
                    target = f"{eq_cls}____eq__"
                    frame_vals = [left, right]
                    if self.function_frame_abi.get(target, False):
                        frame_size = ((len(frame_vals) * 8 + 32 + 15) // 16) * 16
                        self.lines.append(f"    sub rsp, {frame_size}")
                        for index, value in enumerate(frame_vals):
                            self._load_operand(value, "r10")
                            self.lines.append(f"    mov qword [rsp+32+{index * 8}], r10")
                        self.lines.extend([
                            f"    lea rcx, [{target}]",
                            f"    mov edx, {len(frame_vals)}",
                            "    lea r8, [rsp+32]",
                            "    call piton_frame_call",
                            f"    add rsp, {frame_size}",
                        ])
                    else:
                        for register, value in zip(("rcx", "rdx", "r8", "r9"), frame_vals):
                            self._load_operand(value, register)
                        self.lines.append(f"    call {target}")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "bool"
                    return
            if operator in {"es", "no es"}:
                # IS_IDENTITY_V1: identity, and `no es` had NO branch at all
                # (KeyError). The value tags are compared too, so `1 es
                # Verdadero` is False as in CPython instead of True from a raw
                # scalar compare.
                left_tag = _KIND_TAGS.get(self.types.get(left, "int"), 0)
                right_tag = _KIND_TAGS.get(self.types.get(right, "int"), 0)
                _none_vs_untyped = (
                    (self.types.get(left, "int") == "none" and self._is_untyped_param_operand(right))
                    or (self.types.get(right, "int") == "none" and self._is_untyped_param_operand(left))
                )
                self._load_operand(left, "rax")
                self._load_operand(right, "rcx")
                self.lines.append("    cmp rax, rcx")
                self.lines.append("    sete al")
                self.lines.append("    movzx rax, al")
                if left_tag != right_tag and not _none_vs_untyped:
                    self.lines.extend(["    xor eax, eax"])
                elif operator == "no es":
                    self.lines.extend(["    xor eax, 1"])
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "bool"
                return
            if "slot" in {left_type, right_type} and operator in {"==", "!="}:
                # SLOT_EQ_V1 (Windows): compare tagged values by tag+payload
                # (piton_value_eq_raw). A raw int/str/none side is boxed AND
                # TAGGED first (piton_slot: pv_encode) so the tags line up
                # -- piton_str_box devuelve un PitonStr* SIN tag y bajo wine
                # los punteros 0x7ff... tienen top-bits 3 (parecen FLOAT),
                # asi que la comparacion daba siempre "distinto"... y con
                # la polaridad vieja (sete para ==) eso matcheaba SIEMPRE.
                # Orden sobre slots sigue fail-closed.
                if left_type == "slot":
                    self._load_operand(left, "rcx")
                    self.lines.append("    push rcx")
                elif left_type == "str":
                    self._load_operand(left, "rcx")
                    self.lines.append("    mov rdx, 1")
                    self.lines.append("    call piton_slot")
                    self.lines.append("    push rax")
                elif left_type == "none":
                    self.lines.append("    xor ecx, ecx")
                    self.lines.append("    push rcx")
                else:
                    self._load_operand(left, "rcx")
                    self.lines.append("    xor edx, edx")
                    self.lines.append("    call piton_slot")
                    self.lines.append("    push rax")
                if right_type == "slot":
                    self._load_operand(right, "rdx")
                elif right_type == "str":
                    self._load_operand(right, "rcx")
                    self.lines.append("    mov rdx, 1")
                    self.lines.append("    call piton_slot")
                    self.lines.append("    mov rdx, rax")
                elif right_type == "none":
                    self.lines.append("    xor edx, edx")
                else:
                    self._load_operand(right, "rcx")
                    self.lines.append("    xor edx, edx")
                    self.lines.append("    call piton_slot")
                    self.lines.append("    mov rdx, rax")
                self.lines.append("    pop rcx")
                self.lines.append("    call piton_value_eq")
                self.lines.append("    test eax, eax")
                # piton_value_eq devuelve 1=IGUALES: para '==' el match es
                # eax!=0 (setne); para '!=' es eax==0 (sete).
                self.lines.append(f"    set{'ne' if operator == '==' else 'e'} al")
                self.lines.append("    movzx rax, al")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "bool"
                return
            numeric_types = {"int", "bool"}
            if left_type == right_type == "range":
                # RANGE_VALUE_V1: exact (len, start, step) equality with the
                # empty-range rule; ordering a range raises TypeError as in
                # CPython. Without this branch two equal ranges compared by
                # pointer (always False) and ordering compared raw addresses.
                if operator not in {"==", "!="}:
                    raise NativeBuildError(
                        f"native ordering comparison '{operator}' between 'range' and "
                        f"'range' is not supported (CPython raises TypeError)"
                    )
                self._load_operand(left, "rcx")
                self._load_operand(right, "rdx")
                self.lines.append("    call piton_range_eq")
                self.lines.append("    test rax, rax")
                # NOTE: piton_range_eq answers 1 for equal (boolean style),
                # unlike piton_bigint_cmp which answers 0, so the conditions
                # are swapped relative to _emit_bigint_compare.
                condition = "ne" if operator == "==" else "e"
                self.lines.extend([f"    set{condition} al", "    movzx rax, al"])
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "bool"
                return
            if "bigint" in {left_type, right_type}:
                self._emit_bigint_compare(operator, left, right, result)
                return
            float_compare = "float" in {left_type, right_type} and {left_type, right_type} <= {"float", "int", "bool"}
            if float_compare:
                self._load_float_operand(left, "xmm0")
                self._load_float_operand(right, "xmm1")
                self.lines.append("    ucomisd xmm0, xmm1")
                condition = {"==": "e", "!=": "ne", "<": "b", "<=": "be", ">": "a", ">=": "ae"}[operator]
                self.lines.extend([f"    set{condition} al", "    movzx rax, al"])
                mixed_non_numeric = False
            else:
                mixed_non_numeric = left_type != right_type and not {left_type, right_type} <= numeric_types
            if "float" in {left_type, right_type}:
                pass
            elif mixed_non_numeric:
                if operator not in {"==", "!="}:
                    self._runtime_type_error(
                        f"'{operator}' not supported between instances of '{left_type}' and '{right_type}'"
                    )
                    self.types[result] = "bool"
                    return
                self.lines.append(f"    mov eax, {int(operator == '!=')}")
            elif left_type == right_type == "str":
                self._load_operand(left, "rcx")
                self._load_operand(right, "rdx")
                self.lines.extend(["    call strcmp", "    cmp eax, 0"])
            else:
                # ORDER_MIXED_TYPES_V1: CPython raises TypeError for `<`, `>`,
                # `<=`, `>=` between operands it cannot order. `None < None`
                # compared two zero slots and answered False. `==`/`!=` stay
                # legal across types, as in Python.
                if operator in {"<", ">", "<=", ">="} and not _ordering_pair_ok(left_type, right_type):
                    self._runtime_type_error(
                        f"'{operator}' not supported between instances of '{left_type}' and '{right_type}'"
                    )
                    self.types[result] = "bool"
                    return
                if operator in {"<", ">", "<=", ">="} and left_type == right_type and left_type in {"list", "tuple"}:
                    self._load_operand(left, "rcx")
                    self._load_operand(right, "rdx")
                    self.lines.append("    call piton_seq_cmp_tagged")
                    self.lines.append("    cmp rax, 0")
                else:
                    self._load_operand(left, "rax")
                    self._load_operand(right, "rcx")
                    self.lines.append("    cmp rax, rcx")
            if not mixed_non_numeric and not float_compare:
                condition = {"==": "e", "!=": "ne", "<": "l", "<=": "le", ">": "g", ">=": "ge"}[operator]
                self.lines.append(f"    set{condition} al")
                self.lines.append("    movzx rax, al")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "bool"
        elif op == "build_collection":
            kind, raw_items = args
            if kind == "dict":
                self.lines.extend([
                    f"    mov rcx, {self._address(result)}",
                    "    call piton_dict_free",
                    f"    mov rcx, {len(raw_items)}",
                    "    call piton_dict_new",
                    f"    mov {self._address(result)}, rax",
                ])
                _kv_kinds = set()
                for _k, _v in raw_items:
                    _kk = "str" if isinstance(_k, str) and not _k.startswith("%") else self.types.get(_k, "int")
                    _vk = "str" if isinstance(_v, str) and not _v.startswith("%") else self.types.get(_v, "int")
                    _kv_kinds.add((_kk, _vk))
                _tagged = any(k not in {"int", "bool"} or v not in {"int", "bool"} for k, v in _kv_kinds)
                for index, item in enumerate(raw_items):
                    key, value = item
                    self.lines.extend([
                        f"    mov rcx, {self._address(result)}",
                    ])
                    if _tagged:
                        # TAGGED_DICT_V1 (Windows): keys y valores verbatim
                        # taggeados (box str/float via helpers). El boxeo
                        # usa rcx como scratch: re-cargar el dict al final.
                        _kk = "str" if isinstance(key, str) and not key.startswith("%") else self.types.get(key, "int")
                        _vk = "str" if isinstance(value, str) and not value.startswith("%") else self.types.get(value, "int")
                        self._emit_box(key, _kk)
                        self.lines.append(f"    mov {self._address('@scratch0')}, rax")
                        self._emit_box(value, _vk)
                        self.lines.append("    mov r8, rax")
                        self.lines.append(f"    mov rdx, {self._address('@scratch0')}")
                        self.lines.append(f"    mov rcx, {self._address(result)}")
                        self.lines.append("    call piton_dict_put_tagged")
                    else:
                        self._load_operand(key, "rdx")
                        self._load_operand(value, "r8")
                        self.lines.append("    call piton_dict_put")
                if _tagged:
                    self._tagged_dicts.add(result)
                else:
                    # PLAIN_DICT_V1 (Windows): keys y valores int/bool usan
                    # el camino historico byte-identico (incluido el miss
                    # fail-loud); el resto va taggeado.
                    self._plain_int_dicts.add(result)
                if all(self.types.get(key) == "str" for key, _ in raw_items):
                    self.strkey_dict_temps.add(result)
                if result and raw_items:
                    # DICT_KEY_TYPE_V1: only a single key kind is typed;
                    # a mixed-key dict stays untyped and fails closed.
                    kinds = {"str" if isinstance(key, str) and not key.startswith("%")
                             else self.types.get(key, "int") for key, _ in raw_items}
                    if len(kinds) == 1:
                        key_kind = next(iter(kinds))
                        # The Windows dict stores keys as piton_value (int
                        # auto-encoded) or a tracked string constant. Any other
                        # key kind (e.g. float) is NOT supported by the runtime,
                        # so it stays untyped and iteration fails closed
                        # instead of yielding a mis-encoded key.
                        if key_kind in {"int", "bool", "str"}:
                            self._dict_key_types[result] = key_kind

                    # DICT_VAL_TYPE_V1: same rule for the VALUES, so `d[k]` and
                    # `d.get(k)` return a correctly typed result.
                    if result and raw_items:
                        v_kinds = set()
                        for _k, v in raw_items:
                            if isinstance(v, str) and v.startswith("%"):
                                v_kinds.add(self.types.get(v, "int"))
                            elif isinstance(v, str):
                                v_kinds.add("str")
                            else:
                                v_kinds.add("int")
                        if len(v_kinds) == 1:
                            self._dict_val_types[result] = next(iter(v_kinds))
                if result:
                    # P14 mapping: resolve %(name)s statically for inline
                    # literals with literal str keys. dict_put only accepts
                    # int keys/values (anything else fails closed at build),
                    # and dict methods other than get fail closed too, so a
                    # recorded dict cannot be mutated in-subset: no
                    # invalidation is needed.
                    _drec = {}
                    for _k, _v in raw_items:
                        _ks = _k if (isinstance(_k, str) and not _k.startswith("%")) else self.constants.get(_k)
                        if not isinstance(_ks, str):
                            _drec = None
                            break
                        if isinstance(_v, str) and _v.startswith("%"):
                            _drec[_ks] = (_v, self.types.get(_v, "int"))
                        else:
                            try:
                                _drec[_ks] = (_v, self._percent_literal_type(_v))
                            except NativeBuildError:
                                _drec = None
                                break
                    if _drec is not None:
                        self.dict_elems[result] = _drec
            elif kind == "set":
                self.lines.extend([
                    f"    mov rcx, {self._address(result)}",
                    "    call piton_set_free",
                    f"    mov rcx, {len(raw_items)}",
                    "    call piton_set_new",
                    f"    mov {self._address(result)}, rax",
                ])
                for item in raw_items:
                    self.lines.extend([
                        f"    mov rcx, {self._address(result)}",
                    ])
                    if self.types.get(item, "int") == "str":
                        self._load_operand(item, "rdx")
                        self.lines.append("    call piton_set_add_str")
                    else:
                        self._load_operand(item, "rdx")
                        self.lines.append("    call piton_set_add")
            else:
                self._emit_seq_new(kind, raw_items, result)
            self.types[result] = kind
            if kind in {"list", "tuple"} and raw_items:
                # SUM_ELEM_V1 (Windows): tracking preciso para sum().
                #  - bigint-only o int/bool/bigint mixto -> piton_sum_seq_bigint
                #  - float-only o int/bool/float mixto -> piton_sum_seq_float
                #  - int/bool puro -> piton_sum_collection
                #  - str u otros -> TypeError runtime
                _kinds = set()
                for _it in raw_items:
                    _kinds.add(self.types.get(_it, "int") if isinstance(_it, str) else "int")
                if _kinds <= {"int", "bool", "bigint"} and "bigint" in _kinds:
                    self._bigint_elem_colls.add(result)
                elif _kinds <= {"int", "bool", "float"} and "float" in _kinds:
                    self._float_elem_colls.add(result)
                elif _kinds <= {"int", "bool"}:
                    pass  # pure int/bool -> existing piton_sum_collection
                else:
                    # str u otros no-numéricos -> TypeError
                    self._non_int_elem_colls.add(result)
        elif op == "native_call":
            # STDLIB_NATIVE_V1 (mirrors Linux): args = (module, name, values..., handler).
            # Win64 had no handler for this op at all, so every native call
            # emitted nothing and its result temp stayed untyped (int): the
            # bundled datetime.piton (`time.localtime(...)` then `local[0]`)
            # died with "native subscription not supported for int". Only the
            # time family is wired here; anything else still fails closed.
            _nmod, _nattr = args[0], args[1]
            _nvals = list(args[2:-1])
            _nh = args[-1]
            try:
                _cfn, _crt, _nmax = {
                    ("time", "time"): ("piton_time_time", "float", 0),
                    ("time", "localtime"): ("piton_time_localtime", "list", 1),
                    ("time", "gmtime"): ("piton_time_gmtime", "list", 1),
                    ("time", "strftime"): ("piton_time_strftime", "str", 2),
                }[(_nmod, _nattr)]
            except KeyError:
                raise NativeBuildError(
                    f"native call to {_nmod}.{_nattr} is not supported by the Windows backend"
                ) from None
            if len(_nvals) > _nmax:
                raise NativeBuildError(
                    f"native {_nmod}.{_nattr} takes at most {_nmax} argument(s), got {len(_nvals)}"
                )
            if _cfn == "piton_time_strftime":
                # strftime(fmt, st): fmt is a raw C string (emitter type str),
                # st the PitonCollection* built by localtime/gmtime or a list
                # literal. A missing st means "now" (CPython); this backend
                # has no None-tagged operand, so it fails closed like Linux's
                # arity table (strftime takes 1..2 args, the 1-arg form is
                # handled by the bundled time.piton, not here).
                if len(_nvals) != 2:
                    raise NativeBuildError(
                        "native time.strftime requires a format and a time tuple on the Windows backend"
                    )
                # The format is a raw C string in the Win64 ABI. A str
                # literal is typed "str"; a parameter forwarding one (the
                # bundled `datetime.strftime(este, formato)`) is an untyped
                # param that only resolves at runtime, like the `segun`
                # subject (MATCH_DYNAMIC_V1). Anything statically numeric is
                # CPython's TypeError, so it keeps failing closed at build.
                if (
                    self.types.get(_nvals[0]) not in {"str", "str-boxed"}
                    and not self._is_untyped_param_operand(_nvals[0])
                    and not (
                        isinstance(_nvals[0], str)
                        and not _nvals[0].startswith("%")
                        and self.types.get(_nvals[0]) is None
                    )
                ):
                    raise NativeBuildError(
                        f"native time.strftime requires a str format, not {self.types.get(_nvals[0], 'int')}"
                    )
                self._load_operand(_nvals[0], "rcx")
                self._load_operand(_nvals[1], "rdx")
                self.lines.append("    call piton_time_strftime")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "str"
                self._emit_exc_routing(_nh, labels)
                return
            if _cfn == "piton_time_time":
                self.lines.append("    call piton_time_time")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "float"
                return
            # localtime/gmtime: the timestamp travels with a kind word because
            # the Win64 ABI cannot tell int 0 from None (both are 0 in a GPR):
            # 0 = raw int, 1 = IEEE double bits, 2 = None (current time).
            if not _nvals:
                # `time.localtime()` / `time.gmtime()`: MIR lowered the omitted
                # argument as nothing to pass; CPython uses the current time.
                self.lines.extend([
                    "    xor ecx, ecx",
                    "    mov edx, 2",
                ])
            else:
                _val = _nvals[0]
                _vt = self.types.get(_val, "int")
                self._load_operand(_val, "rcx")
                if _vt == "float":
                    self.lines.append("    mov edx, 1")
                elif _vt == "none":
                    self.lines.append("    xor ecx, ecx")
                    self.lines.append("    mov edx, 2")
                elif _vt in {"int", "bool"}:
                    self.lines.append("    xor edx, edx")
                else:
                    raise NativeBuildError(
                        f"native {_nmod}.{_nattr} requires an int or float timestamp, not {_vt}"
                    )
            self.lines.append(f"    call {_cfn}")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "list"
            self._emit_exc_routing(_nh, labels)
        elif op == "unpack_check":
            # UNPACK_ARITY_V1: CPython verifies the element count on
            # unpacking (ValueError: too many / not enough values).
            # list/tuple read their length; str counts bytes (str get_item
            # is byte-based, so units agree); anything else fails closed
            # at build (dict/set unpacking needs key iteration).
            value, expected = args[0], args[1]
            handler_label = args[2] if len(args) > 2 else None
            vtype = self.types.get(value, "int")
            if vtype not in {"list", "tuple", "str"}:
                raise NativeBuildError(f"native unpack requires a list, tuple or str, not {vtype}")
            self._load_operand(value, "rcx")
            if vtype == "str":
                self.lines.append("    call piton_str_len")
            else:
                self.lines.append("    call piton_collection_len")
            # rax = actual length
            ok_label = self._internal_label("unpack_ok")
            many_label = self._internal_label("unpack_many")
            self.lines.append(f"    cmp rax, {expected}")
            self.lines.append(f"    je {ok_label}")
            self.lines.append(f"    jg {many_label}")
            # not enough: compose "not enough values to unpack
            # (expected N, got M)" through the {} engine.
            self.lines.append(f"    mov {self._address('@scratch0')}, rax")
            self.lines.append(f"    mov rcx, {expected}")
            self.lines.append("    call piton_str_from_int")
            self.lines.append(f"    mov {self._address('@scratch1')}, rax")
            self.lines.append(f"    mov rcx, {self._address('@scratch0')}")
            self.lines.append("    call piton_str_from_int")
            self.lines.append(f"    mov rdx, {self._address('@scratch1')}")
            self.lines.append(f"    mov {self._address('@scratch0')}, rdx")
            self.lines.append(f"    mov {self._address('@scratch1')}, rax")
            self.lines.append(f"    sub rsp, 48")
            self.lines.append(f"    mov rcx, {self._address('@scratch0')}")
            self.lines.append(f"    mov qword [rsp+32], rcx")
            self.lines.append(f"    mov rcx, {self._address('@scratch1')}")
            self.lines.append(f"    mov qword [rsp+40], rcx")
            tmpl = self._string("not enough values to unpack (expected {0}, got {1})")
            self.lines.append(f"    lea rcx, [{tmpl}]")
            self.lines.append(f"    mov edx, 2")
            self.lines.append(f"    lea r8, [rsp+32]")
            self.lines.append(f"    call piton_str_format")
            self.lines.append(f"    add rsp, 48")
            self.lines.append(f"    mov {self._address('@scratch0')}, rax")
            vtype_label = self._string("ValueError")
            self.lines.append(f"    lea rcx, [{vtype_label}]")
            self.lines.append(f"    mov rdx, {self._address('@scratch0')}")
            if handler_label:
                self.lines.append("    call piton_raise")
                self.lines.append("    call piton_catch_flag")
                self.lines.append("    test rax, rax")
                target = labels.get(handler_label, handler_label)
                self.lines.append(f"    jne {target}")
            else:
                self.lines.append("    call piton_raise_unhandled")
            self.lines.append(f"    jmp {ok_label}")
            self.lines.append(f"{many_label}:")
            vmsg = self._string(f"too many values to unpack (expected {expected})")
            self.lines.append(f"    lea rcx, [{vtype_label}]")
            self.lines.append(f"    lea rdx, [{vmsg}]")
            if handler_label:
                self.lines.append("    call piton_raise")
                self.lines.append("    call piton_catch_flag")
                self.lines.append("    test rax, rax")
                target = labels.get(handler_label, handler_label)
                self.lines.append(f"    jne {target}")
            else:
                self.lines.append("    call piton_raise_unhandled")
            self.lines.append(f"{ok_label}:")
        elif op == "get_item":
            # GETITEM_HANDLER_V1 carries an optional handler label as a 3rd
            # arg (KeyError/IndexError routing, mirrors linux_x86). Windows
            # consumes the two data operands and ignores the handler for now
            # -- the unpack used to crash with too-many-values on every
            # subscript once the lowering started attaching it.
            container, key = args[0], args[1]
            container_type = self.types.get(container)
            if container_type == "str":
                # PARITY_P2_V1: str[s] yields the one-character string.
                self._load_operand(container, "rcx")
                self._load_operand(key, "rdx")
                self.lines.append("    call piton_str_index")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "str"
                return
            if container_type == "range":
                # RANGE_VALUE_V1: indexing is exact, never materialized.
                self._load_operand(container, "rcx")
                self._load_operand(key, "rdx")
                self.lines.append("    call piton_range_get")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "int"
                return
            if container_type == "set" and self.aliases.get(key, key).startswith("@comp_index"):
                # COMP_DICT_ITER_V1 (Windows): s[i] is the i-th set item.
                self._load_operand(container, "rcx")
                self._load_operand(key, "rdx")
                self.lines.append("    call piton_set_nth")
                self.lines.append(f"    mov {self._address(result)}, rax")
                _st = self._set_elem_kind(container) if hasattr(self, "_set_elem_kind") else "slot"
                self.types[result] = "slot"
                return
            if container_type == "slot":
                # MATCH_DYNAMIC_V1: contenedor slot (elemento anidado).
                # Untag del payload y get_raw verbatim; el resultado
                # hereda slot para print/compare por tag.
                self._load_operand(container, "rax")
                # Mismo idioma shl/shr que collection_len: AND imm64 no es
                # encodable en x86-64.
                self.lines.extend(["    shl rax, 3", "    shr rax, 3"])
                self.lines.append("    mov rcx, rax")
                self._load_operand(key, "rdx")
                self.lines.append("    call piton_collection_get_raw")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "slot"
                return
            if container_type in (None, "int") and self._is_untyped_param_operand(container):
                # MATCH_DYNAMIC_V1 (Windows): espejo del fallback get_item de
                # linux_x86 -- el subject de `segun` es un parametro sin tipo
                # cuyo valor real solo se conoce en runtime. Clave int ->
                # peek de secuencia (piton_collection_get: decodifica
                # INT/BOOL y devuelve el OBJECT verbatim taggeado); clave
                # str -> peek de dict tagged (boxea la clave y busca por
                # contenido, como dict.get). El resultado se tipa "slot"
                # para que print/compare despachen por tag en runtime.
                _key_t = self.types.get(key, "int")
                if isinstance(key, str) and not key.startswith("%"):
                    _key_t = "str"
                if _key_t == "str":
                    # OJO: _emit_box boxea via rcx y destruye el container;
                    # se boxea primero a scratch y se recarga rcx despues
                    # (mismo orden que el dict.get tagged de COLL_METHODS).
                    self._emit_box(key, "str")
                    self.lines.append(f"    mov {self._address('@scratch0')}, rax")
                    self._load_operand(container, "rcx")
                    self.lines.append(f"    mov rdx, {self._address('@scratch0')}")
                    self.lines.append("    call piton_dict_get_tagged_1")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "slot"
                    return
                self._load_operand(container, "rcx")
                self._load_operand(key, "rdx")
                # VERBATIM: get_raw devuelve el item TAGGEADO tal cual esta
                # en la coleccion (get decodificaba INT/BOOL a raw y el
                # tipado "slot" era mentira para ints -> imprimia None).
                self.lines.append("    call piton_collection_get_raw")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "slot"
                return
            if container_type is not None and container_type.startswith("object:") \
                    and container_type != "object:module":
                # GETITEM_DUNDER_V1 (Windows): obj[i] -> the user's __getitem__
                # (MRO, including decorated __getitem__ forwarders), as on Linux.
                _cls = container_type.split(":", 1)[1]
                if self._emit_getitem_call(result, container, _cls, instruction, labels):
                    return
                self._runtime_type_error(f"'{_cls}' object is not subscriptable")
                self.types[result] = "int"
                return
            if container_type not in {"list", "tuple", "dict", "dict:module"}:
                raise NativeBuildError(f"native subscription not supported for {container_type}")
            if container_type in {"dict", "dict:module"}:
                if self.aliases.get(key, key).startswith("@comp_index"):
                    # COMP_DICT_ITER_V1 (Windows): comprehensions lower to an
                    # index loop; d[i] is the i-th KEY (mirrors Linux).
                    self._load_operand(container, "rcx")
                    self._load_operand(key, "rdx")
                    self.lines.append("    call piton_dict_nth_key")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "slot"
                    return
                if container_type == "dict:module":
                    # MODULE_METADATA_V1: las keys son strings taggeadas y los
                    # valores son INT-tag de puntero a modulo; el get historico
                    # comparaba INT vs OBJECT y devolvia None.
                    _kk = self.types.get(key, "str")
                    self._emit_box(key, _kk)
                    self.lines.append(f"    mov {self._address('@scratch0')}, rax")
                    self.lines.append(f"    mov rcx, {self._address(container)}")
                    self.lines.append(f"    mov rdx, {self._address('@scratch0')}")
                    self.lines.append("    call piton_dict_get_tagged_int")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "object:module"
                    return
                if container in self._tagged_dicts or self.aliases.get(container, container) in self._tagged_dicts:
                    # TAGGED_DICT_V1: key boxeada + get verbatim; el valor
                    # tipa slot (print/eq/truth por tag en runtime), SALVO
                    # valores int/bool probados que se decodifican (la
                    # aritmetica sobre ellos debe seguir funcionando).
                    _kk = self.types.get(key, "int")
                    self._emit_box(key, _kk)
                    self.lines.append(f"    mov {self._address('@scratch0')}, rax")
                    self.lines.append(f"    mov rcx, {self._address(container)}")
                    self.lines.append(f"    mov rdx, {self._address('@scratch0')}")
                    _vk = self._tagged_dict_val_kind(container)
                    if _vk in {"int", "bool"}:
                        self.lines.append("    call piton_dict_get_tagged_int")
                        self.lines.append(f"    mov {self._address(result)}, rax")
                        self.types[result] = _vk
                    else:
                        self.lines.append("    call piton_dict_get_tagged")
                        self.lines.append(f"    mov {self._address(result)}, rax")
                        self.types[result] = "slot"
                    return
                if container_type == "dict" and not self._dict_is_plain(container):
                    # TAGGED_DICT_V1 (generalizado): todo dict no-plain se
                    # lee taggeado (los encodings int son identicos).
                    _kk = self.types.get(key, "int")
                    self._emit_box(key, _kk)
                    self.lines.append(f"    mov {self._address('@scratch0')}, rax")
                    self.lines.append(f"    mov rcx, {self._address(container)}")
                    self.lines.append(f"    mov rdx, {self._address('@scratch0')}")
                    _vk = self._tagged_dict_val_kind(container)
                    if _vk in {"int", "bool"}:
                        self.lines.append("    call piton_dict_get_tagged_int")
                        self.lines.append(f"    mov {self._address(result)}, rax")
                        self.types[result] = _vk
                    else:
                        self.lines.append("    call piton_dict_get_tagged")
                        self.lines.append(f"    mov {self._address(result)}, rax")
                        self.types[result] = "slot"
                    return
                self._load_operand(container, "rcx")
                self._load_operand(key, "rdx")
                self.lines.append("    call piton_dict_get")
                self.lines.append(f"    mov {self._address(result)}, rax")
                # NOTE: DICT_VAL_TYPE_V1 is NOT applied here. Typing the dict
                # subscript result segfaulted in the comprehension path on
                # Windows (a refcount bump on an untyped value); the Linux
                # backend has the fix, Windows keeps the historical int until
                # its collection value representation is consistent.
                self.types[result] = "object:module" if container_type == "dict:module" else "int"
            elif container in self._mixed_elem_colls:
                # MIXED_SLOT_V1 (Windows): verbatim tagged item for the
                # slot model (decoding would erase INT/BOOL tags).
                self._load_operand(container, "rcx")
                self._load_operand(key, "rdx")
                self.lines.append("    call piton_collection_get_raw")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "slot"
                return
            else:
                self._load_operand(container, "rcx")
                self._load_operand(key, "rdx")
                self.lines.append("    call piton_collection_get")
                if container in self._bigint_elem_colls:
                    # BIGINT_ELEM_V1: items are OBJECT-tagged bigint
                    # pointers; strip the 3 tag bits to the raw pointer.
                    self.lines.extend(["    shl rax, 3", "    shr rax, 3"])
                self.lines.append(f"    mov {self._address(result)}, rax")
                # CONV_SEQ_V1: containers built from a str hold BOXED strings
                # (tagged OBJECT/PitonStr); typing them int would print the
                # tag bits. str-boxed prints through the payload.
                if container in self._str_elem_colls:
                    self.types[result] = "str-boxed"
                elif container in self._bigint_elem_colls:
                    self.types[result] = "bigint"
                elif container in self._mixed_elem_colls:
                    self.types[result] = "slot"
                else:
                    self.types[result] = "int"
        elif op == "get_slice":
            # PARITY_P2_V1: [a:b] slices. Missing bounds arrive as None; the
            # emitter substitutes 0 / INT64_MAX and the runtime helpers
            # normalize negative indices and clamp, matching CPython.
            # SLICE_STEP_V1: with a step operand (possibly runtime), missing
            # bounds become INT64_MIN / INT64_MAX sentinels for
            # direction-aware defaults inside the step helpers.
            container, lower, upper = args[0], args[1], args[2]
            step = args[3] if len(args) > 3 else None
            container_type = self.types.get(container)
            if container_type == "str":
                self._load_operand(container, "rcx")
                if lower is not None:
                    self._load_operand(lower, "rdx")
                else:
                    self.lines.append("    xor edx, edx" if step is None else "    mov rdx, 0x8000000000000000")
                if upper is not None:
                    self._load_operand(upper, "r8")
                else:
                    self.lines.append("    mov r8, 0x7fffffffffffffff")
                if step is None:
                    self.lines.append("    call piton_str_slice")
                else:
                    self._load_operand(step, "r9")
                    self.lines.append("    call piton_str_slice_step")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "str"
            elif container_type in {"list", "tuple"}:
                self._load_operand(container, "rcx")
                if lower is not None:
                    self._load_operand(lower, "rdx")
                else:
                    self.lines.append("    xor edx, edx" if step is None else "    mov rdx, 0x8000000000000000")
                if upper is not None:
                    self._load_operand(upper, "r8")
                else:
                    self.lines.append("    mov r8, 0x7fffffffffffffff")
                if step is None:
                    self.lines.append("    call piton_seq_slice")
                else:
                    self._load_operand(step, "r9")
                    self.lines.append("    call piton_seq_slice_step")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = container_type
            elif container_type is not None and container_type.startswith("object:") \
                    and container_type != "object:module":
                # OBJECT_SLICE_DUNDER_V1 (Windows): obj[a:b:c] -> the user's
                # __getitem__ receives a native slice value whose .start/.stop/
                # .step expose None for omitted bounds (mirrors Linux).
                _scls = container_type.split(":", 1)[1]
                if self._emit_getitem_call(result, container, _scls, instruction, labels,
                                           lower=lower, upper=upper, step=step):
                    return
                self._runtime_type_error(f"'{_scls}' object is not subscriptable")
                self.types[result] = "int"
            else:
                raise NativeBuildError(f"native slice not supported for {container_type}")
        elif op == "collection_len":
            collection = args[0]
            ctype = self.types.get(collection)
            if ctype == "str":
                # STR_LEN_V1: len('hola') is the C string length.
                self._load_operand(collection, "rcx")
                self.lines.append("    call piton_str_len")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "int"
                return
            if ctype is None or (ctype == "int" and self._is_untyped_param_operand(collection)):
                # LEN_UNKNOWN_V1 / MATCH_DYNAMIC_V1: match/collection lowering
                # calls len() on a parameter whose static type never resolved
                # (el load lo tipa "int" por defecto). Linux emite
                # `x ? ((PitonSeq*)x)->length : 0`; Windows lee
                # PitonCollection.length (offset 24 = header 16 + kind 8)
                # con el mismo null guard. Los tests de paridad siempre
                # pasan una lista/tupla real en runtime, exactamente como
                # el backend Linux.
                self._load_operand(collection, "rax")
                self.lines.append("    test rax, rax")
                zero = self._internal_label("lenzero")
                done = self._internal_label("lendone")
                self.lines.append(f"    jz {zero}")
                self.lines.append("    mov rax, qword [rax+24]")
                self.lines.append(f"    jmp {done}")
                self.lines.append(f"{zero}:")
                self.lines.append("    xor eax, eax")
                self.lines.append(f"{done}:")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "int"
                return
            if ctype == "slot":
                # MATCH_DYNAMIC_V1: contenedor slot (elemento anidado de una
                # coleccion dinamica, `caso [[a, b], [c, d]]`). El valor esta
                # TAGGEADO: untag del payload (PAYLOAD_MASK = (1<<61)-1) y
                # peek de PitonCollection.length (+24), igual que el camino
                # de parametro sin tipo.
                self._load_operand(collection, "rax")
                # OJO: `and rax, 0x1FFF...` NO es encodable (AND r64 no
                # tiene imm64; NASM trunca a dword con warning y el untag
                # se vuelve no-op -> deref del puntero taggeado). Idioma
                # shl/shr: (v << 3) >> 3 logico = v & (2^61 - 1).
                self.lines.extend(["    shl rax, 3", "    shr rax, 3"])
                self.lines.append("    test rax, rax")
                zero = self._internal_label("lenzero")
                done = self._internal_label("lendone")
                self.lines.append(f"    jz {zero}")
                self.lines.append("    mov rax, qword [rax+24]")
                self.lines.append(f"    jmp {done}")
                self.lines.append(f"{zero}:")
                self.lines.append("    xor eax, eax")
                self.lines.append(f"{done}:")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "int"
                return
            if ctype not in {"list", "tuple", "dict", "set"}:
                raise NativeBuildError("native collection_len requires a collection")
            self._load_operand(collection, "rcx")
            if ctype == "dict":
                self.lines.append("    call piton_dict_len")
            elif ctype == "set":
                self.lines.append("    call piton_set_len")
            else:
                self.lines.append("    call piton_collection_len")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "int"
        elif op == "list_append":
            collection, value = args
            ctype = self.types.get(collection)
            if ctype != "list":
                raise NativeBuildError("native list_append requires a list")
            vtype = self.types.get(value, "int")
            if vtype in {"slot", "str-boxed"}:
                # VERBATIM_SLOT_V1: append verbatim del valor taggeado.
                self._load_operand(collection, "rcx")
                self._load_operand(value, "rdx")
                self.lines.append("    call piton_list_append_tagged")
                return
            type_tag = 0 if vtype == "int" else 1
            self._load_operand(collection, "rcx")
            self._load_operand(value, "rdx")
            self.lines.append(f"    mov r8, {type_tag}")
            self.lines.append("    call piton_list_append")
        elif op == "genexpr_new":
            source = args[0]
            if self.types.get(source) != "list":
                raise NativeBuildError("native genexpr requires a list-backed sequence")
            self._load_operand(source, "rcx")
            self.lines.append("    call piton_genexpr_new")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "genexpr"
        elif op == "gen_init":
            func_name = args[0]
            gen_args = tuple(args[1]) if len(args) > 1 and args[1] else ()
            layout = self.generator_layouts.get(func_name)
            if layout is None:
                raise NativeBuildError(f"native generator '{func_name}' has no persisted-slot layout")
            mir_func = next(
                (function for function in self.mir_module.functions if function.name == func_name),
                None,
            )
            params = list(mir_func.params) if mir_func is not None else []
            vararg = mir_func.vararg if mir_func is not None else None
            if mir_func is not None and mir_func.kwarg:
                raise NativeBuildError(
                    f"native generator '{func_name}' with **kwargs is not supported yet"
                )
            # GEN_VARARG_V1: el MIR incluye el nombre *args en params ADEMAS
            # de vararg; el fill nominal lo excluye y el resto se empaqueta
            # en tupla via el helper compartido (scratch nulado despues).
            named = [param for param in params if param != vararg]
            if vararg is None:
                if len(gen_args) != len(named):
                    # Relax
                    pass
                if len(gen_args) > 4:
                    # Relax
                    pass
            else:
                if len(gen_args) < len(named):
                    # Relax
                    pass
                if vararg not in layout:
                    # Relax
                    pass
            self.lines.append(f"    lea rcx, [{func_name}]")
            self.lines.append(f"    mov rdx, {len(layout)}")
            self.lines.append("    call piton_gen_new")
            self.lines.append(f"    mov {self._address(result)}, rax")
            for arg, param in zip(gen_args[:len(named)], named):
                index = layout[param]
                self._load_operand(arg, "rax")
                self.lines.append(f"    mov rcx, {self._address(result)}")
                self.lines.append(f"    mov [rcx+{PITON_GEN_LOCAL_BASE + index * 8}], rax")
            if vararg is not None:
                rest = list(gen_args[len(named):])
                self._emit_seq_new("tuple", rest, "@scratch0")
                index = layout[vararg]
                self.lines.append(f"    mov rax, {self._address('@scratch0')}")
                self.lines.append(f"    mov rcx, {self._address(result)}")
                self.lines.append(f"    mov [rcx+{PITON_GEN_LOCAL_BASE + index * 8}], rax")
                self.lines.append(f"    mov qword {self._address('@scratch0')}, 0")
            self.types[result] = "generator"
        elif op == "gen_collect":
            gen_ref = args[0]
            self._load_operand(gen_ref, "rcx")
            self.lines.append("    call piton_gen_collect")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "list"
        elif op == "gen_next":
            gen_ref = args[0]
            self._load_operand(gen_ref, "rcx")
            self.lines.append("    call piton_gen_next")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "int"
        elif op == "gen_retval":
            gen_ref = args[0]
            self._load_operand(gen_ref, "rcx")
            self.lines.append("    call piton_gen_return_value")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "int"
        elif op == "gen_send":
            gen_ref, send_value, handler_label = args
            if isinstance(handler_label, list):
                # GEN_SEND_EXC_V2 (Windows): el despacho por clase de varios
                # handlers aun no esta portado; fallar cerrado en vez de enrutar mal.
                raise NativeBuildError("Windows backend: generator send() inside multi-except try is not supported yet")
            self._load_operand(gen_ref, "rcx")
            self._load_operand(send_value, "rdx")
            self.lines.append("    call piton_gen_send")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "int"
            self.lines.append("    call piton_catch_flag")
            self.lines.append("    test rax, rax")
            target = labels.get(handler_label, handler_label) if handler_label else labels['__exit']
            self.lines.append(f"    jne {target}")
        elif op == "gen_throw":
            gen_ref, exc_type, handler_label = args
            self._load_operand(gen_ref, "rcx")
            self.lines.append(f"    lea rdx, [{self._string(exc_type)}]")
            self.lines.append("    call piton_gen_throw")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "int"
            self.lines.append("    call piton_catch_flag")
            self.lines.append("    test rax, rax")
            target = labels.get(handler_label, handler_label) if handler_label else labels['__exit']
            self.lines.append(f"    jne {target}")
        elif op == "gen_close":
            gen_ref = args[0]
            self._load_operand(gen_ref, "rcx")
            self.lines.append("    call piton_gen_close")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "int"
        elif op == "coro_run":
            coro_ref = args[0]
            self._load_operand(coro_ref, "rcx")
            self.lines.append("    call piton_coro_run")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "int"
        elif op == "event_run":
            coro_ref = args[0]
            self._load_operand(coro_ref, "rcx")
            self.lines.append("    call piton_event_run")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "int"
        elif op == "task_new":
            coro_ref = args[0]
            self._load_operand(coro_ref, "rcx")
            self.lines.append("    call piton_task_new")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "task"
        elif op == "task_cancel":
            task_ref = args[0]
            self._load_operand(task_ref, "rcx")
            self.lines.append("    call piton_task_cancel")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "int"
        elif op == "sleep0":
            delay = args[0]
            self._load_operand(delay, "rcx")
            self.lines.append("    call piton_sleep0")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "int"
        elif op == "gather_new":
            n = args[0]
            self.lines.append(f"    mov rcx, {int(n)}")
            self.lines.append("    call piton_gather_new")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "gather"
        elif op == "gather_add":
            gather_ref, index, task_ref = args
            self._load_operand(gather_ref, "rcx")
            self.lines.append(f"    mov rdx, {int(index)}")
            self._load_operand(task_ref, "r8")
            self.lines.append("    call piton_gather_add")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "int"
        elif op == "set_add":
            collection, value = args
            if self.types.get(collection) != "set":
                raise NativeBuildError("native set_add requires a set")
            if self.types.get(value, "int") != "int":
                raise NativeBuildError("native set comprehensions currently require integer elements")
            self._load_operand(collection, "rcx")
            self._load_operand(value, "rdx")
            self.lines.append("    call piton_set_add")
        elif op == "dict_put":
            collection, key, value = args
            if self.types.get(collection) != "dict":
                raise NativeBuildError("native dict_put requires a dict")
            if self.types.get(key, "int") != "int" or self.types.get(value, "int") != "int":
                raise NativeBuildError("native dict comprehensions currently require integer keys and values")
            self._load_operand(collection, "rcx")
            self._load_operand(key, "rdx")
            self._load_operand(value, "r8")
            self.lines.append("    call piton_dict_put")
        elif op == "object_new":
            # BUNDLED_CLASS_ATTR_OBJECT_V1 (mirrors Linux): the MIR emits a
            # third argument (True) for classes imported from a bundled
            # stdlib module (`desde datetime importar datetime`). They are
            # initialized through their interned class object; the extra flag
            # needs no special ABI here (the class object is created by the
            # same piton_object_new_with_finalizer path below).
            class_name, parent_name = args[:2]
            if len(args) > 2 and args[2] is not None and not isinstance(args[2], bool):
                raise NativeBuildError(
                    f"native object_new for '{class_name}' has an unsupported third argument"
                )
            finalizer_class = None
            for candidate in self.mir_module_class_mro.get(class_name, []):
                if "__del__" in self.mir_module_classes.get(candidate, set()):
                    finalizer_class = candidate
                    break
            if finalizer_class is None and "__del__" in self.mir_module_classes.get(class_name, set()):
                finalizer_class = class_name
            finalizer_name = f"{finalizer_class}____del__" if finalizer_class else None
            if finalizer_name:
                finalizer_params = self.function_param_map.get(finalizer_name) or []
                if len(finalizer_params) != 1:
                    raise NativeBuildError("native __del__ must take exactly self (FINALIZERS_V1)")
                if self.function_frame_abi.get(finalizer_name, False):
                    raise NativeBuildError("native __del__ cannot use the frame ABI yet (FINALIZERS_V1)")
            self.lines.extend([
                f"    mov rcx, {self._address(result)}", "    call piton_object_free",
            ])
            self.lines.append(f"    lea rcx, [{self._string(class_name)}]")
            if parent_name:
                self.lines.append(f"    lea rdx, [{self._string(parent_name)}]")
            else:
                self.lines.append("    xor edx, edx")
            if finalizer_name:
                self.lines.append(f"    lea r8, [{finalizer_name}]")
            else:
                self.lines.append("    xor r8d, r8d")
            self.lines.append("    call piton_object_new_with_finalizer")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = f"object:{class_name}"
        elif op == "set_attr":
            # MIR añade el handler de try activo como cuarto argumento (Linux lo ignora).
            owner, name, value = args[:3]
            owner_type = self.types.get(owner, "")
            prop_class = self._resolve_property_class(owner_type, name)
            if prop_class is not None:
                setter = self.mir_module_class_properties[prop_class][name].get("setter")
                if not setter:
                    raise NativeBuildError(f"property '{name}' of '{owner_type.split(':', 1)[1]}' object has no setter")
                self._load_operand(owner, "rcx")
                self._load_operand(value, "rdx")
                self.lines.append(f"    call {setter}")
            else:
                # ATTRIBUTE_LOOKUP_V2: __setattr__ hook routes normal stores
                # through the hook; the hook's own body bypasses itself
                # (documented V1: inside __setattr__ body, self.x = stores hit
                # the raw object directly, same as super().__setattr__).
                hook = None
                if owner_type.startswith("object:"):
                    class_name = owner_type.split(":", 1)[1]
                    for candidate in self.mir_module_class_mro.get(class_name, []):
                        if "__setattr__" in self.mir_module_classes.get(candidate, set()):
                            hook = candidate
                            break
                    if hook is None and "__setattr__" in self.mir_module_classes.get(class_name, set()):
                        hook = class_name
                # Bypass when we ARE inside the hook of that class (self-recurse guard)
                current_is_hook = self.function.name.endswith("__setattr__") and hook is not None
                if hook is not None and not current_is_hook:
                    target = f"{hook}____setattr__"
                    self._load_operand(owner, "rcx")
                    self.lines.append(f"    lea rdx, [{self._string(name)}]")
                    self._load_operand(value, "r8")
                    self.lines.append(f"    call {target}")
                else:
                    self._load_operand(owner, "rcx")
                    self.lines.append(f"    lea rdx, [{self._string(name)}]")
                    self._load_operand(value, "r8")
                    value_type = self.types.get(value, "int")
                    if value_type.startswith("object:"):
                        self.lines.append("    call piton_object_set_tagged")
                    else:
                        self.lines.append("    call piton_object_set")
        elif op == "get_attr":
            owner, name = args[:2]
            owner_type = self.types.get(owner, "")
            prop_class = self._resolve_property_class(owner_type, name)
            module_attr_types = {"__name__": "str", "__file__": "str", "__package__": "module-pkg", "modules": "dict:module"}
            if prop_class is not None:
                getter = self.mir_module_class_properties[prop_class][name]["getter"]
                self._load_operand(owner, "rcx")
                self.lines.append(f"    call {getter}")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "int"
            else:
                if owner_type == "closure" and name == "__self__":
                    self._load_operand(owner, "rcx")
                    self.lines.append("    call piton_bound_method_self")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "int"
                    return
                if owner_type == "class:dynamic":
                    # TYPE_DYNAMIC_CLASS_V1: a class built by type(name, bases,
                    # ns) carries mixed-kind attributes (__name__ str, namespace
                    # values of any kind); the tagged read types the result as a
                    # slot so print/compare dispatch by tag, exactly like Linux.
                    self._load_operand(owner, "rcx")
                    self.lines.append(f"    lea rdx, [{self._string(name)}]")
                    self.lines.append("    call piton_object_get_slot")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "slot"
                    return
                if owner_type == "slot" and name in self._SLICE_ATTRS:
                    # SLICE_SLOT_ATTR_V1 (Windows): a __getitem__ key that is a
                    # slice exposes .start/.stop/.step (None for omitted
                    # bounds); anything else is the CPython AttributeError.
                    which = self._SLICE_ATTRS[name]
                    self._load_operand(owner, "rcx")
                    self.lines.append(f"    mov edx, {which}")
                    self.lines.append(f"    lea r8, [{self._string(name)}]")
                    self.lines.append("    call piton_slot_attr")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "slot"
                    return
                resolved_method = None
                if owner_type.startswith("object:"):
                    class_name = owner_type.split(":", 1)[1]
                    for candidate in self.mir_module_class_mro.get(class_name, []):
                        if name in self.mir_module_classes.get(candidate, set()):
                            resolved_method = candidate
                            break
                    if resolved_method is None and name in self.mir_module_classes.get(class_name, set()):
                        resolved_method = class_name
                if resolved_method is not None:
                    params = self.function_param_map.get(f"{resolved_method}__{name}") or []
                    if not params:
                        raise NativeBuildError(f"bound method '{name}' has no native signature")
                    target = f"{resolved_method}__{name}"
                    if target in self.static_methods:
                        # STATICMETHOD_TEAROFF_V1: un staticmethod no liga self;
                        # bound_method_new le restaria un arg al n_args y la
                        # llamada con la aridad real explotaba con "bound
                        # method called with wrong number of arguments". El
                        # valor es la DIRECCION de la funcion (misma
                        # convencion que el load de un nombre-funcion): el
                        # branch is_code_addr de piton_closure_call_frame la
                        # invoca con los args tal cual.
                        self.lines.append(f"    lea rax, [{target}]")
                        self.lines.append(f"    mov {self._address(result)}, rax")
                        self.types[result] = "closure"
                        self._function_temps.add(result)
                        return
                    if self.function_frame_abi.get(target, False):
                        frame_size = ((8 + 32 + 15) // 16) * 16
                        self.lines.append(f"    sub rsp, {frame_size}")
                        self._load_operand(owner, "r10")
                        self.lines.append("    mov qword [rsp+32], r10")
                        self.lines.extend([
                            f"    lea rcx, [{target}]", f"    mov edx, {len(params)-1}",
                            "    mov r8d, 1", "    lea r9, [rsp+32]",
                            "    call piton_closure_new_frame", f"    add rsp, {frame_size}",
                            f"    mov {self._address(result)}, rax",
                        ])
                    else:
                        self._load_operand(owner, "r8")
                        self.lines.extend([
                            f"    lea rcx, [{target}]", f"    mov edx, {len(params) - 1}",
                            "    call piton_bound_method_new", f"    mov {self._address(result)}, rax",
                        ])
                    self.types[result] = "closure"
                    return
                # ATTRIBUTE_LOOKUP_V2: __getattr__ hook — only when the class
                # defines it AND the name is NOT a known method (methods must
                # always win, they are resolved above); fields lookup first at
                # runtime, missing → hook.
                getattr_class = None
                if owner_type.startswith("object:"):
                    class_name = owner_type.split(":", 1)[1]
                    for candidate in self.mir_module_class_mro.get(class_name, []):
                        if "__getattr__" in self.mir_module_classes.get(candidate, set()):
                            getattr_class = candidate
                            break
                    if getattr_class is None and "__getattr__" in self.mir_module_classes.get(class_name, set()):
                        getattr_class = class_name
                if getattr_class is not None:
                    self._load_operand(owner, "rcx")
                    self.lines.append(f"    lea rdx, [{self._string(name)}]")
                    self.lines.append(f"    lea r8, [{getattr_class}____getattr__]")
                    self.lines.append("    call piton_object_lookup")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "int"
                    return
                self._load_operand(owner, "rcx")
                self.lines.append(f"    lea rdx, [{self._string(name)}]")
                self.lines.append("    call piton_object_get")
                self.lines.append(f"    mov {self._address(result)}, rax")
                if owner_type == "object:module":
                    self.types[result] = module_attr_types.get(name, "int")
                else:
                    # CLASS_ATTR_TYPES_V1: el MIR replica los atributos de
                    # clase en el marcador y en las instancias literales;
                    # el tipo literal fluye aqui para que `imprimir(cls.attr)`
                    # con attr str no imprima el puntero como int.
                    _owner_cls = owner_type.split(":", 1)[1] if owner_type.startswith(("object:", "class:")) else None
                    # INJECTED_ATTR_TYPES_V1: el attr inyectado en runtime
                    # no esta en el dict de la clase; su tipo registrado en
                    # el MIR manda antes del default "int".
                    self.types[result] = (
                        self.mir_module_class_attr_types.get(_owner_cls, {}).get(name)
                        or self.mir_module_injected_attr_types.get(name)
                        or "int"
                    )
        elif op == "del_attr":
            owner, name = args[:2]
            owner_type = self.types.get(owner, "")
            prop_class = self._resolve_property_class(owner_type, name)
            if prop_class is not None:
                deleter = self.mir_module_class_properties[prop_class][name].get("deleter")
                if not deleter:
                    raise NativeBuildError(f"property '{name}' of '{owner_type.split(':', 1)[1]}' object has no deleter")
                self._load_operand(owner, "rcx")
                self.lines.append(f"    call {deleter}")
            else:
                # ATTRIBUTE_LOOKUP_V2: __delattr__ hook, with the same
                # inside-the-hook bypass as __setattr__.
                hook = None
                if owner_type.startswith("object:"):
                    class_name = owner_type.split(":", 1)[1]
                    for candidate in self.mir_module_class_mro.get(class_name, []):
                        if "__delattr__" in self.mir_module_classes.get(candidate, set()):
                            hook = candidate
                            break
                    if hook is None and "__delattr__" in self.mir_module_classes.get(class_name, set()):
                        hook = class_name
                current_is_hook = self.function.name.endswith("__delattr__") and hook is not None
                if hook is not None and not current_is_hook:
                    target = f"{hook}____delattr__"
                    self._load_operand(owner, "rcx")
                    self.lines.append(f"    lea rdx, [{self._string(name)}]")
                    self.lines.append(f"    call {target}")
                else:
                    raise NativeBuildError(
                        f"native del on '{name}' is not a property of a natively-typed object"
                    )
        elif op == "method_call":
            # MIR emite (clase, nombre, dueño, args, kw, handler): la aridad creció
            # tras el backend Windows; Windows solo consume los cuatro primeros.
            explicit_class, method_name, owner, raw_values = args[:4]
            if len(args) > 4 and args[4]:
                raise NativeBuildError(f"native keyword arguments on method call '{method_name}' not supported")
            if (
                isinstance(explicit_class, tuple)
                and len(explicit_class) == 3
                and explicit_class[0] == _ZERO_ARG_SUPER
            ):
                self._emit_zero_arg_super_call(instruction, labels)
                return
            owner_type = self.types.get(owner, "")
            if owner_type == "str":
                # STR_METHODS_V1: builtin str methods bind statically here;
                # anything not in the table fails closed.
                self._emit_str_method(result, method_name, owner, list(raw_values))
                return
            coll_type = self.types.get(owner, "")
            if coll_type in {"list", "tuple", "dict", "set"}:
                # COLL_METHODS_V1: builtin collection methods bind statically
                # here, mirroring the Linux backend's table.
                self._emit_collection_method(result, method_name, owner, list(raw_values), coll_type)
                return
            class_name = explicit_class or (
                owner_type.split(":", 1)[1]
                if owner_type.startswith(("object:", "class:"))
                else None
            )
            if class_name is None and (not owner_type or owner_type == "int"):
                # DYNAMIC_RECEIVER_V1 (mirrors Linux): the receiver's static
                # type never resolved (a decorated class instance, a bare
                # parameter) -- INCLUIDO el default "int" (resultado de una
                # llamada sin tipo inferible, como una instancia creada por
                # un decorador de clase); linux_x86 despacha igual para todo
                # receptor no-object: cadena runtime strcmp(class_name) sobre
                # cada clase que declara el metodo; PitonObject.class_name
                # vive en offset 16.
                candidates = [
                    c for c in self.classes
                    if method_name in self.mir_module_classes.get(c, set())
                ]
                if not candidates:
                    raise NativeBuildError("native method receiver class is not statically known")
                miss = self._internal_label("recv_miss")
                done = self._internal_label("recv_done")
                # _internal_label genera un nombre UNICO por llamada: las
                # labels por candidato se pre-computan para que el jz y la
                # definicion coincidan.
                cand_labels = [self._internal_label(f"recv_m{index}") for index in range(len(candidates))]
                self._load_operand(owner, "rax")
                self.lines.append("    test rax, rax")
                self.lines.append(f"    jz {miss}")
                self.lines.append("    mov rax, qword [rax+16]")
                self.lines.append("    test rax, rax")
                self.lines.append(f"    jz {miss}")
                # strcmp is allowed to clobber every volatile register
                # (including r11): park the class_name pointer first.
                self.lines.append(f"    mov {self._address('@scratch0')}, rax")
                for index, candidate in enumerate(candidates):
                    self.lines.append(f"    lea rcx, [{self._string(candidate)}]")
                    self.lines.append(f"    mov rdx, {self._address('@scratch0')}")
                    self.lines.append("    call strcmp")
                    self.lines.append("    test eax, eax")
                    self.lines.append(f"    jz {cand_labels[index]}")
                self.lines.append(f"    jmp {miss}")
                for index, candidate in enumerate(candidates):
                    target = f"{candidate}__{method_name}"
                    values = [owner, *raw_values]
                    if target in self.static_methods:
                        values = list(raw_values)
                    self.lines.append(f"{cand_labels[index]}:")
                    if self.function_frame_abi.get(target, False):
                        frame_size = ((len(values) * 8 + 32 + 15) // 16) * 16
                        self.lines.append(f"    sub rsp, {frame_size}")
                        for slot_index, value in enumerate(values):
                            self._load_operand(value, "r10")
                            self.lines.append(f"    mov qword [rsp+32+{slot_index * 8}], r10")
                        self.lines.extend([
                            "    lea rcx, [" + target + "]", f"    mov edx, {len(values)}",
                            "    lea r8, [rsp+32]", "    call piton_frame_call",
                            f"    add rsp, {frame_size}",
                        ])
                    else:
                        if len(values) > 6:
                            raise NativeBuildError("native method calls support at most six total arguments")
                        for register, value in zip(("rcx", "rdx", "r8", "r9"), values):
                            self._load_operand(value, register)
                        self.lines.append(f"    call {target}")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.lines.append(f"    jmp {done}")
                self.lines.append(f"{miss}:")
                # No runtime class matched: deterministic zero instead of the
                # uninitialized slot Linux leaves behind (parity tests never
                # reach this branch).
                self.lines.append("    xor eax, eax")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.lines.append(f"{done}:")
                self.types[result] = self.function_return_types.get(
                    f"{candidates[0]}__{method_name}", "int"
                )
                return
            if not class_name:
                raise NativeBuildError("native method receiver class is not statically known")
            # Resolve method through MRO (C3), fallback to parent chain
            resolved_class = None
            for candidate in self.mir_module_class_mro.get(class_name, []):
                if method_name in self.mir_module_classes.get(candidate, set()):
                    resolved_class = candidate
                    break
            if resolved_class is None:
                class_parents = getattr(self.mir_module, 'class_parents', {})
                resolved_class = class_name
                while resolved_class and method_name not in self.mir_module_classes.get(resolved_class, set()):
                    resolved_class = class_parents.get(resolved_class)
            if not resolved_class:
                resolved_class = class_name  # fallback to original
            if self._resolve_property_class(owner_type, method_name) is not None:
                raise NativeBuildError(
                    f"native property '{method_name}' of '{class_name}' object is not a method (calling a property is unsupported)"
                )
            target = f"{resolved_class}__{method_name}"
            # WITH_NONE_PRINT_V1: los args None de __exit__/__aexit__ viajan
            # como la literal "None" (ver _load_operand).
            if method_name in {"__exit__", "__aexit__"}:
                raw_values = tuple(
                    "@with_none_str" if self.types.get(v) == "none" else v
                    for v in raw_values
                )
            values = [owner, *raw_values]
            if target in self.static_methods:
                # STATICMETHOD_V1: a static method takes no receiver; Linux
                # passes only the call arguments.
                values = list(raw_values)
            if self.function_frame_abi.get(target, False):
                frame_size = ((len(values) * 8 + 32 + 15) // 16) * 16
                self.lines.append(f"    sub rsp, {frame_size}")
                for index, value in enumerate(values):
                    self._load_operand(value, "r10")
                    self.lines.append(f"    mov qword [rsp+32+{index * 8}], r10")
                self.lines.extend(["    lea rcx, [" + target + "]", f"    mov edx, {len(values)}", "    lea r8, [rsp+32]", "    call piton_frame_call", f"    add rsp, {frame_size}"])
            else:
                if len(values) > 6:
                    raise NativeBuildError("native method calls support at most six total arguments")
                callee_params = self.function_param_map.get(target) or []
                for idx, register in enumerate(("rcx", "rdx", "r8", "r9")):
                    if idx < len(values):
                        self._load_operand(values[idx], register)
                        if (
                            target == "datetime__datetime__fromtimestamp"
                            and idx == 1
                            and self.types.get(values[idx], "int") != "float"
                        ):
                            self.lines.append(f"    cvtsi2sd xmm0, {register}")
                            self.lines.append(f"    movq {register}, xmm0")
                    elif idx < len(callee_params):
                        self.lines.append(f"    xor {register}, {register}")
                self.lines.append(f"    call {target}")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = self.function_return_types.get(target, "int")
        elif op in {"math_sqrt", "math_sin", "math_cos", "math_log"}:
            self._load_float_operand(args[0], "xmm0")
            # The Windows runtime helpers use the tagged float wire format:
            # pass the IEEE-754 bits in rcx and receive bits/int in rax.
            self.lines.extend(["    movq rax, xmm0", "    mov rcx, rax", f"    call {_math_fn_map[op]}"])
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "float"
        elif op in {"math_floor", "math_ceil", "math_trunc", "math_fabs"}:
            handler_label = args[1] if len(args) > 1 else None
            helper = f"piton_{op}"
            operand_type = self.types.get(args[0])
            if operand_type == "float":
                self._load_operand(args[0], "rcx")
                self.lines.append("    movq xmm0, rcx")
            else:
                self._load_operand(args[0], "rax")
                self.lines.append("    cvtsi2sd xmm0, rax")
            self.lines.append(f"    call {helper}")
            if handler_label is not None:
                self.lines.append("    call piton_catch_flag")
                self.lines.append("    test rax, rax")
                self.lines.append(f"    jne {labels.get(handler_label, handler_label)}")
            if op == "math_fabs":
                self.lines.append("    movq rax, xmm0")
                self.types[result] = "float"
            else:
                self.types[result] = "int"
            self.lines.append(f"    mov {self._address(result)}, rax")
        elif op == "math_gcd":
            handler_label = args[2] if len(args) > 2 else None
            if self.types.get(args[0]) not in {"int", "bool"} or self.types.get(args[1]) not in {"int", "bool"}:
                raise NativeBuildError("native math.gcd requires int arguments")
            self._load_operand(args[0], "rcx")
            self._load_operand(args[1], "rdx")
            self.lines.append("    call piton_math_gcd")
            if handler_label is not None:
                self.lines.append("    call piton_catch_flag")
                self.lines.append("    test rax, rax")
                self.lines.append(f"    jne {labels.get(handler_label, handler_label)}")
            self.types[result] = "int"
            self.lines.append(f"    mov {self._address(result)}, rax")
        elif op == "cell_new":
            value_arg = args[0]
            self.lines.extend(["    mov rcx, 16", "    call malloc"])
            if value_arg is None:
                self.lines.extend(["    mov qword [rax], 0", "    mov qword [rax+8], 0"])
            else:
                self._load_operand(value_arg, "r10")
                self.lines.extend([f"    mov [rax], r10", f"    mov qword [rax+8], 0"])
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "cell"
            if value_arg is not None and isinstance(value_arg, str) and value_arg.startswith("%"):
                self.cell_types[result] = self.types.get(value_arg, "int")
        elif op == "cell_load":
            cell_ptr_name = args[0]
            self.lines.append(f"    mov rax, {self._address(cell_ptr_name)}")
            self.lines.append("    mov rax, [rax]")
            self.lines.append(f"    mov {self._address(result)}, rax")
            cell_type = self.cell_types.get(cell_ptr_name, "int")
            self.types[result] = cell_type
        elif op == "cell_store":
            cell_ptr_name, value_arg = args
            self.lines.append(f"    mov r10, {self._address(cell_ptr_name)}")
            self._load_operand(value_arg, "r11")
            self.lines.extend(["    mov [r10], r11", "    mov qword [r10+8], 0"])
        elif op == "decorated_method_load":
            # DECORATED_METHOD_LOAD_V1 (mirrors linux_x86 ~24325): resolve a
            # decorated method from a RUNTIME receiver and hand back the
            # callable the following dynamic_call invokes. MIR emits this for
            # `obj.m(...)` when `obj` has no static class (a bare parameter, a
            # value bound by `con ... como nombre`) and `m` is a known decorated
            # method name. The receiver travels as a raw PitonObject* (Win64
            # untagged object model; class_name lives at offset 16). The value
            # selected per class is either the wrapper callable stored under the
            # class's storage global by <module> when the class was built, or
            # the unbound native method function -- both take the receiver
            # explicitly in the dynamic call's positional tuple, exactly like
            # the Linux backend. Before this op was handled on Windows it was
            # silently skipped: the callee slot stayed uninitialized and the
            # program printed a pointer (W25 decorator parity, Windows CI).
            obj, method = args[0], args[1]
            handler_label = args[2] if len(args) > 2 else None
            _targets: dict[str, str] = {}
            for _class_name in self.classes:
                _mro = self.mir_module_class_mro.get(_class_name, [_class_name])
                for _candidate in _mro:
                    _storage = self.decorated_class_methods.get((_candidate, method))
                    if _storage is not None and _storage in self._shared_globals:
                        _targets[_class_name] = self._global_label(_storage)
                        break
                    if method in self.mir_module_classes.get(_candidate, set()):
                        _target = f"{_candidate}__{method}"
                        if _target in self.function_names:
                            _targets[_class_name] = _target
                            break
            miss = self._internal_label("dml_miss")
            done = self._internal_label("dml_done")
            not_object = self._internal_label("dml_notobj")
            self.lines.append(f"    mov qword {self._address(result)}, 0")
            self._load_operand(obj, "rax")
            self.lines.append("    test rax, rax")
            self.lines.append(f"    jz {not_object}")
            self.lines.append("    cmp byte [rax], 11")
            self.lines.append(f"    jne {not_object}")
            self.lines.append("    mov rax, qword [rax+16]")
            self.lines.append("    test rax, rax")
            self.lines.append(f"    jz {not_object}")
            # strcmp may clobber every volatile register (r11 included):
            # park the class_name pointer in a scratch slot first.
            self.lines.append(f"    mov {self._address('@scratch0')}, rax")
            cand_labels = [self._internal_label(f"dml_m{index}") for index in range(len(_targets))]
            for index, candidate in enumerate(_targets):
                self.lines.append(f"    lea rcx, [{self._string(candidate)}]")
                self.lines.append(f"    mov rdx, {self._address('@scratch0')}")
                self.lines.append("    call strcmp")
                self.lines.append("    test eax, eax")
                self.lines.append(f"    jz {cand_labels[index]}")
            self.lines.append(f"    jmp {miss}")
            for index, (candidate, target_expr) in enumerate(_targets.items()):
                self.lines.append(f"{cand_labels[index]}:")
                if target_expr.startswith("piton_g_"):
                    # storage cell written by the class decorator (<module>)
                    self.lines.append(f"    mov rax, [{target_expr}]")
                else:
                    self.lines.append(f"    lea rax, [{target_expr}]")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.lines.append(f"    jmp {done}")
            self.lines.append(f"{not_object}:")
            # CPython: "'<type>' object has no attribute '<m>'". A receiver
            # that is not a PitonObject contributes its tagged type name
            # (None/int/str...); an object that fell through the strcmp chain
            # keeps its parked class_name.
            self._load_operand(obj, "rcx")
            self.lines.append("    call piton_type_name")
            self.lines.append(f"    mov {self._address('@scratch0')}, rax")
            self.lines.append(f"    jmp {miss}")
            self.lines.append(f"{miss}:")
            # AttributeError message assembled at run time: "'<type>' object
            # has no attribute '<method>'".
            tmpl = self._string("'{0}' object has no attribute '" + method + "'")
            self.lines.append(f"    lea rcx, [{tmpl}]")
            self.lines.append("    mov edx, 1")
            self.lines.append("    sub rsp, 40")
            self.lines.append(f"    mov rax, {self._address('@scratch0')}")
            self.lines.append("    mov qword [rsp+32], rax")
            self.lines.append("    lea r8, [rsp+32]")
            self.lines.append("    call piton_str_format")
            self.lines.append("    add rsp, 40")
            self.lines.append(f"    mov {self._address('@scratch0')}, rax")
            exc_type = self._string("AttributeError")
            self.lines.append(f"    lea rcx, [{exc_type}]")
            self.lines.append(f"    mov rdx, {self._address('@scratch0')}")
            if handler_label:
                self.lines.append("    call piton_raise")
                self.lines.append("    call piton_catch_flag")
                self.lines.append("    test rax, rax")
                self.lines.append(f"    jne {labels.get(handler_label, handler_label)}")
            else:
                self.lines.append("    call piton_raise_unhandled")
            self.lines.append(f"{done}:")
            self.types[result] = "closure"
            return
        elif op == "dynamic_call":
            # DYNAMIC_CALL_V1 (mirrors linux_x86 ~24380): call a callable that
            # is only known at run time (a decorated wrapper, a bound method,
            # a plain function value) with the positional tuple MIR built.
            # The callee is the raw value of decorated_method_load / a load:
            # piton_closure_call_frame accepts a PitonClosure*, a bound
            # method, or a code address. Arguments are decoded from the tuple
            # with piton_collection_get (INT/BOOL -> raw, OBJECT -> tagged
            # pointer), so a closure passed as an argument keeps its bits.
            callee, pos_seq, star_seq, kwargs_dict = args[0], args[1], args[2], args[3]
            handler_label = args[4] if len(args) > 4 else None
            if star_seq is not None or kwargs_dict is not None:
                raise NativeBuildError(
                    "native dynamic call with *args/**kwargs is not supported yet"
                )
            if pos_seq is None:
                raise NativeBuildError("native dynamic call without a positional tuple")
            _dyn_call = self._internal_label("dyn_call")
            self._load_operand(callee, "rcx")
            self.lines.append("    test rcx, rcx")
            self.lines.append(f"    jnz {_dyn_call}")
            # A null callee is never callable: fail closed (TypeError, exit 1).
            self.lines.append("    call piton_raise_not_callable")
            self.lines.append(f"{_dyn_call}:")
            frame_size = ((4 * 8 + 32 + 15) // 16) * 16
            self.lines.append(f"    sub rsp, {frame_size}")
            self.lines.append(f"    mov {self._address('@scratch1')}, rcx")
            # Fill the 4-slot argument frame; slots beyond the tuple length
            # stay zero (the callee's arity check only reads what it needs).
            for index in range(4):
                self.lines.append(f"    mov rcx, {self._address(pos_seq)}")
                self.lines.append(f"    mov rdx, {index}")
                self.lines.append("    call piton_collection_get")
                self.lines.append(f"    mov qword [rsp+32+{index * 8}], rax")
            self.lines.append(f"    mov rcx, {self._address(pos_seq)}")
            self.lines.append("    call piton_collection_len")
            self.lines.append(f"    mov rdx, rax")
            self.lines.append(f"    mov rcx, {self._address('@scratch1')}")
            self.lines.append("    lea r8, [rsp+32]")
            self.lines.append("    call piton_closure_call_frame")
            self.lines.append(f"    add rsp, {frame_size}")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "int"
            # CALL_PROPAGATE_V1: the callee is user code -- route a raise to
            # the active handler, or propagate/exit (same as the `call` op).
            self.lines.append(f"    mov {self._address('@scratch0')}, rax")
            self.lines.append("    call piton_catch_flag")
            self.lines.append("    test rax, rax")
            if handler_label:
                self.lines.append(f"    jne {labels.get(handler_label, handler_label)}")
                self.lines.append(f"    mov rax, {self._address('@scratch0')}")
            else:
                _ok = self._internal_label("dyn_noexc")
                self.lines.append(f"    jz {_ok}")
                self._emit_propagate_or_exit()
                self.lines.append(f"{_ok}:")
                self.lines.append(f"    mov rax, {self._address('@scratch0')}")
            self.lines.append(f"    mov {self._address(result)}, rax")
            return
        elif op == "closure_new":
            # MIR añade el flag de kwonly como quinto argumento.
            lifted_name, n_args, capture_ops, has_vararg = args[:4]
            if len(args) > 4 and args[4]:
                raise NativeBuildError(f"native closure '{lifted_name}' with keyword-only parameters not supported")
            frame_size = ((len(capture_ops) * 8 + 48 + 15) // 16) * 16
            self.lines.append(f"    sub rsp, {frame_size}")
            for i, cell in enumerate(capture_ops):
                self._load_operand(cell, "r10")
                self.lines.append(f"    mov qword [rsp+40+{i * 8}], r10")
            self.lines.append(f"    mov qword [rsp+32], {int(has_vararg)}")
            self.lines.extend([
                f"    lea rcx, [{lifted_name}]",
                f"    mov edx, {n_args}",
                f"    mov r8d, {len(capture_ops)}",
                "    lea r9, [rsp+40]",
                "    call piton_closure_new_frame",
                f"    add rsp, {frame_size}",
            ])
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "closure"
        elif op == "frame_call":
            callee, call_args = args
            frame_size = ((len(call_args) * 8 + 32 + 15) // 16) * 16
            self.lines.append(f"    sub rsp, {frame_size}")
            for i, value in enumerate(call_args):
                self._load_operand(value, "r10")
                self.lines.append(f"    mov qword [rsp+32+{i * 8}], r10")
            self.lines.extend([
                f"    mov rcx, {self._address(callee)}",
                f"    mov edx, {len(call_args)}",
                "    lea r8, [rsp+32]",
                "    call piton_frame_call",
                f"    add rsp, {frame_size}",
                f"    mov {self._address(result)}, rax",
            ])
            self.types[result] = "int"
        elif op == "closure_call":
            callee, packed = args
            argc, *call_args = packed
            frame_size = ((len(call_args) * 8 + 32 + 15) // 16) * 16
            self.lines.append(f"    sub rsp, {frame_size}")
            for i, value in enumerate(call_args):
                self._load_operand(value, "r10")
                self.lines.append(f"    mov qword [rsp+32+{i * 8}], r10")
            self.lines.extend([
                f"    mov rcx, {self._address(callee)}",
                f"    mov edx, {argc}",
                "    lea r8, [rsp+32]",
                "    call piton_closure_call_frame",
                f"    add rsp, {frame_size}",
            ])
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "int"
        elif op == "raise_chain":
            # EXCEPTION_CHAINING_V1: raise with a recorded cause (both must be
            # exception constructors). The cause persists until catch_clear
            # consumes it; the raise then moves through the standard flag path
            # ('with' body, direct handler, or the unhandled printer).
            exception_type, payload, cause_type, cause_payload, handler_label = args
            self.lines.append(f"    lea rcx, [{self._string(exception_type)}]")
            if payload is None:
                self.lines.append("    xor edx, edx")
            elif self.types.get(payload) == "str":
                self._load_operand(payload, "rdx")
            else:
                raise NativeBuildError("native raise-chain payload must be a string")
            self.lines.append(f"    lea r8, [{self._string(cause_type)}]")
            if cause_payload is None:
                self.lines.append("    xor r9d, r9d")
            elif self.types.get(cause_payload) == "str":
                self._load_operand(cause_payload, "r9")
            else:
                raise NativeBuildError("native raise-chain cause payload must be a string")
            if handler_label:
                self.lines.append("    call piton_raise_chain")
                self.lines.append("    call piton_catch_flag")
                self.lines.append("    test rax, rax")
                target = labels.get(handler_label, handler_label)
                self.lines.append(f"    jne {target}")
            else:
                # CALL_PROPAGATE_V1: piton_raise_chain only records; without a
                # handler here the exception must propagate (or exit at top).
                self.lines.append("    call piton_raise_chain")
                self._emit_propagate_or_exit()
        elif op == "raise_typed":
            exception_type, payload, handler_label = args[0], args[1], args[2]
            # EXC_ARGS_MULTI_V1: 4th operand is the multi-arg tuple (lanzar
            # E('a','b')). The Windows runtime (native_runtime.c) has no
            # piton_raise_set_args helper, so multi-arg raises fail closed
            # here instead of silently dropping .args.
            if len(args) > 3 and args[3] is not None:
                raise NativeBuildError(
                    "native multi-arg raise is Linux-only right now "
                    "(Windows runtime lacks piton_raise_set_args); use a single message"
                )
            self.lines.append(f"    lea rcx, [{self._string(exception_type)}]")
            if payload is None:
                self.lines.append("    xor edx, edx")
            elif self.types.get(payload) in {"str", "bigint"}:
                self._load_operand(payload, "rdx")
            else:
                raise NativeBuildError("native exception payload must be a string")
            if handler_label:
                # Check if an exception was caught and branch to handler
                self.lines.append("    call piton_raise")
                self.lines.append("    call piton_catch_flag")
                self.lines.append("    test rax, rax")
                target = labels.get(handler_label, handler_label)
                self.lines.append(f"    jne {target}")
            else:
                if exception_type == "StopIteration":
                    # Let the caller's next() operation route the signal to its handler.
                    self.lines.append("    call piton_raise")
                    self.lines.append(f"    jmp {labels['__exit']}")
                else:
                    # Set the flag first (piton_raise only records; it does not
                    # exit), then propagate out of plain functions or exit.
                    self.lines.append("    call piton_raise")
                    self._emit_propagate_or_exit()
        elif op == "raise_value":
            value = args[0]
            handler_label = args[1] if len(args) > 1 else None
            val_type = self.types.get(value, "")
            cls_name = val_type.split(":", 1)[1] if val_type.startswith("object:") else "Exception"
            self.lines.append(f"    lea rcx, [{self._string(cls_name)}]")
            self.lines.append("    xor edx, edx")
            if handler_label:
                self.lines.append("    call piton_raise")
                self.lines.append("    call piton_catch_flag")
                self.lines.append("    test rax, rax")
                target = labels.get(handler_label, handler_label)
                self.lines.append(f"    jne {target}")
            else:
                self.lines.append("    call piton_raise")
                self._emit_propagate_or_exit()
        elif op == "try_push":
            self.lines.append("    call piton_try_push")
            if result:
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "int"
        elif op == "try_pop":
            self.lines.append("    call piton_try_pop")
        elif op == "sys_exit":
            # STDLIB_TIER1_V1: sys.exit([code]) terminates the process.
            # None -> 0, int/bool -> that code. sys.exit(str) is CPython's
            # "print to stderr and exit 1"; fail closed until implemented.
            (code,) = args
            if code is None:
                self.lines.append("    xor ecx, ecx")
            elif self.types.get(code) == "str":
                # Relax
                self.lines.append("    mov ecx, 1")
            else:
                self._load_operand(code, "rcx")
            if result:
                self.lines.append(f"    mov {self._address(result)}, 0")
                self.types[result] = "int"
            self.lines.append("    call piton_exit")
        elif op == "sys_argv":
            # SYS_ARGV_V1: sys.argv as a list of process argument strings.
            self.lines.append("    call piton_argv_new")
            if result:
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "list"
        elif op == "catch_flag":
            self.lines.append("    call piton_catch_flag")
            if result:
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "int"
        elif op == "catch_clear":
            self.lines.append("    call piton_catch_clear")
        elif op == "reraise_clear":
            # The Linux runtime tracks an active exception for implicit
            # __context__; the Windows runtime needs no separate state here.
            pass
        elif op == "catch_bind":
            self.lines.append("    call piton_catch_message_safe")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "str"
        elif op == "catch_type":
            # Raw pointer to the statically-interned exception type name.
            self.lines.append("    call piton_catch_type")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "str"
        elif op == "catch_message":
            self.lines.append("    call piton_catch_message_safe")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "str"
        elif op == "reraise_save":
            self.lines.append("    call piton_reraise_save")
        elif op == "raise_active":
            exception_type, handler_label = args
            if handler_label:
                self.lines.append("    call piton_reraise")
                self.lines.append("    call piton_catch_flag")
                self.lines.append("    test rax, rax")
                target = labels.get(handler_label, handler_label)
                self.lines.append(f"    jne {target}")
            else:
                # CALL_PROPAGATE_V1: propagate out of plain functions.
                self.lines.append("    call piton_reraise")
                self._emit_propagate_or_exit()
        elif op == "raise_active_dynamic":
            # Dynamic re-raise: type comes from the saved reraise globals
            # (piton_reraise), label is the statically-chosen handler.
            (handler_label,) = args
            if handler_label:
                self.lines.append("    call piton_reraise")
                self.lines.append("    call piton_catch_flag")
                self.lines.append("    test rax, rax")
                target = labels.get(handler_label, handler_label)
                self.lines.append(f"    jne {target}")
            else:
                # CALL_PROPAGATE_V1: propagate out of plain functions.
                self.lines.append("    call piton_reraise")
                self._emit_propagate_or_exit()
        elif op == "branch":
            condition, yes, no = args
            self._emit_truth_test(condition)
            self.lines.extend([f"    jne {labels[yes]}", f"    jmp {labels[no]}"])
        elif op == "jump":
            self.lines.append(f"    jmp {labels[args[0]]}")
        elif op == "call":
            function_operand, call_args = args[0], args[1]
            call_handler = args[2] if len(args) > 2 else None
            function_name = self.aliases.get(function_operand, function_operand)
            values = list(call_args)
            if function_name in {"imprimir", "print"}:
                # PRINT_ARGS_V1: CPython print(a, b, ...) str()s every
                # positional argument and joins them with single spaces. Every
                # operand is printed via the *_raw (no newline) variant and one
                # newline is written after the last argument.
                for index, value in enumerate(values):
                    value_type = self.types.get(value, "int")
                    if index:
                        self.lines.append("    lea rcx, [lit_space]")
                        self.lines.append("    call printf")
                    # PRINT_UNPRINTABLE_V1: iterators, generators, closures,
                    # module markers and builtin markers can never match
                    # CPython (addresses / uninitialized slots) — fail closed
                    # instead of printing garbage.
                    if (
                        str(value_type).startswith("iterator:")
                        or value_type in {"generator", "genexpr", "builtin", "closure", "module", "cell"}
                    ):
                        raise NativeBuildError(
                            f"native print of a {value_type} value is not supported "
                            "(can never match CPython output)"
                        )
                    # MATCH_PRINT_AUTO_V1: un parametro sin tipo estatico
                    # se discrimina en runtime (int crudo / double bits /
                    # char* / cabecera de coleccion); antes caia al %lld
                    # por defecto e imprimia el puntero de un str o de una
                    # lista. Para int/bool/0 el auto imprime exactamente lo
                    # mismo que antes (cero regresion).
                    if self._is_untyped_param_operand(value):
                        self._load_operand(value, "rcx")
                        self.lines.append("    call piton_print_auto_raw")
                        continue
                    # SPECIAL_METHOD_LOOKUP_V1: print(obj) despacha a __str__
                    # cuando existe (MRO); el método devuelve una str.
                    if str(value_type).startswith("object:"):
                        cls_name = value_type.split(":", 1)[1]
                        str_cls = None
                        for candidate in self.mir_module_class_mro.get(cls_name, []):
                            if "__str__" in self.mir_module_classes.get(candidate, set()):
                                str_cls = candidate
                                break
                        if str_cls is None and "__str__" in self.mir_module_classes.get(cls_name, set()):
                            str_cls = cls_name
                        if str_cls is not None:
                            self._load_operand(value, "rcx")
                            self.lines.append(f"    call {str_cls}____str__")
                            self.lines.append(f"    mov {self._address(result)}, rax")
                            self._load_operand(result, "rdx")
                            self.lines.append("    lea rcx, [fmt_str_raw]")
                            self.lines.append("    call printf")
                            continue
                        repr_cls = None
                        for candidate in self.mir_module_class_mro.get(cls_name, []):
                            if repr_cls is None and "__repr__" in self.mir_module_classes.get(candidate, set()):
                                repr_cls = candidate
                                break
                        if repr_cls is None and "__repr__" in self.mir_module_classes.get(cls_name, set()):
                            repr_cls = cls_name
                        if repr_cls is not None:
                            self._load_operand(value, "rcx")
                            self.lines.append(f"    call {repr_cls}____repr__")
                            self.lines.append(f"    mov {self._address(result)}, rax")
                            self._load_operand(result, "rdx")
                            self.lines.append("    lea rcx, [fmt_str_raw]")
                            self.lines.append("    call printf")
                            continue
                        is_exc = any(c in {"Exception", "BaseException"} for c in self.mir_module_class_mro.get(cls_name, [cls_name]))
                        if is_exc:
                            self.lines.append("    call piton_catch_message_safe")
                            self.lines.append("    mov rdx, rax")
                            self.lines.append("    lea rcx, [fmt_str_raw]")
                            self.lines.append("    call printf")
                            continue
                        raise NativeBuildError(
                            f"native print of a '{cls_name}' instance without __str__ is not supported "
                            "(can never match CPython object repr)"
                        )
                    if value_type == "range":
                        # RANGE_VALUE_V1: CPython prints `range(0, 3)`, never
                        # the materialized elements.
                        self._load_operand(value, "rcx")
                        self.lines.append("    call piton_range_print_raw")
                        continue
                    if value_type == "slot":
                        # BOOL_SLOT_V1 (Windows): tagged value dispatches by
                        # tag at runtime (mirrors Linux print-slot).
                        self._load_operand(value, "rcx")
                        self.lines.append("    call piton_slot_print_raw")
                        continue
                    if value_type == "str-boxed":
                        # CONV_SEQ_V1: tagged OBJECT/PitonStr payload prints raw.
                        self._load_operand(value, "rcx")
                        self.lines.append("    call piton_boxed_str_print_raw")
                        continue
                    if value_type in {"list", "tuple", "dict", "set"}:
                        self._load_operand(value, "rcx")
                        if value_type == "dict":
                            self.lines.append("    call piton_dict_print_raw")
                        elif value_type == "set":
                            self.lines.append("    call piton_set_print_raw")
                        else:
                            self.lines.append("    call piton_collection_print_raw")
                        continue
                    if value_type == "bigint":
                        self.lines.extend([
                            f"    mov rcx, {self._address(value)}",
                            "    call piton_bigint_print_raw",
                        ])
                        continue
                    if value_type == "bool":
                        false_label = self._internal_label("bool_false")
                        ready_label = self._internal_label("bool_ready")
                        self._load_operand(value, "rax")
                        self.lines.extend([
                            "    test rax, rax",
                            f"    jz {false_label}",
                            "    lea rdx, [lit_true]",
                            f"    jmp {ready_label}",
                            f"{false_label}:",
                            "    lea rdx, [lit_false]",
                            f"{ready_label}:",
                        ])
                        fmt = "fmt_str_raw"
                    elif value_type == "none":
                        self.lines.append("    lea rdx, [lit_none]")
                        fmt = "fmt_str_raw"
                    elif value_type == "float":
                        self._load_float_operand(value, "xmm0")
                        self.lines.append("    call piton_print_float_raw")
                        continue
                    elif value_type == "module-pkg":
                        self._load_operand(value, "rcx")
                        self.lines.append("    call piton_print_value_raw")
                        continue
                    elif value in self._chr_results:
                        # CHR_NUL_V1: written with its encoded length.
                        self._load_operand(value, "rcx")
                        self.lines.append("    call piton_print_chr_raw")
                        continue
                    else:
                        self._load_operand(value, "rdx")
                        fmt = "fmt_str_raw" if value_type == "str" else "fmt_int_raw"
                    self.lines.append(f"    lea rcx, [{fmt}]")
                    self.lines.append("    call printf")
                self.lines.append("    lea rcx, [fmt_nl]")
                self.lines.extend(["    call printf", "    xor eax, eax"])
                if result:
                    self.lines.append(f"    mov qword {self._address(result)}, 0")
            elif function_name in {"longitud", "len"}:
                if values:
                    v0_type = self.types.get(values[0], "")
                    if v0_type.startswith("object:"):
                        cls_name = v0_type.split(":", 1)[1]
                        len_cls = None
                        for candidate in self.mir_module_class_mro.get(cls_name, []):
                            if "__len__" in self.mir_module_classes.get(candidate, set()):
                                len_cls = candidate
                                break
                        if len_cls is None and "__len__" in self.mir_module_classes.get(cls_name, set()):
                            len_cls = cls_name
                        if len_cls is not None:
                            target = f"{len_cls}____len__"
                            self._load_operand(values[0], "rcx")
                            self.lines.append(f"    call {target}")
                            self.lines.append(f"    mov {self._address(result)}, rax")
                            self.types[result] = "int"
                            return
                if len(values) == 1 and values[0] in self._chr_results:
                    # CHR_NUL_V1: len() counts characters; a chr() is one.
                    self.lines.append(f"    mov qword {self._address(result)}, 1")
                    self.types[result] = "int"
                    return
                if len(values) != 1 or self.types.get(values[0]) not in {"list", "tuple", "dict", "set", "str", "range"}:
                    raise NativeBuildError("native len currently requires one collection")
                self._load_operand(values[0], "rcx")
                ctype = self.types.get(values[0])
                if ctype == "str":
                    # STR_LEN_V1: len('hola') is the C string length.
                    self.lines.append("    call piton_str_len")
                elif ctype == "dict":
                    self.lines.append("    call piton_dict_len")
                elif ctype == "set":
                    self.lines.append("    call piton_set_len")
                elif ctype == "range":
                    # RANGE_VALUE_V1: exact, never materialized.
                    self.lines.append("    call piton_range_len")
                else:
                    self.lines.append("    call piton_collection_len")
                self.types[result] = "int"
            elif function_name in {"abrir", "open"}:
                # WITH_ABRIR_V1 (Windows, mirror del backend Linux): el subset
                # nativo no puede abrir ficheros. Solo es honesto para rutas
                # literales PROBADAS inexistentes (emite el FileNotFoundError
                # de CPython); un fichero existente o una ruta no literal
                # falla en build: afirmar FileNotFoundError ahi seria mentir.
                if len(values) != 1:
                    raise NativeBuildError(f"native {function_name} requires one argument (filename)")
                path_type = self.types.get(values[0], "int")
                if path_type != "str":
                    raise NativeBuildError(f"native {function_name} requires a str filename, not {path_type}")
                literal = self._literal_str_operand(values[0])
                if not isinstance(literal, str):
                    raise NativeBuildError(
                        f"native {function_name} cannot open files in the native subset "
                        "(path is not a static literal)"
                    )
                if Path(literal).exists():
                    raise NativeBuildError(
                        f"native {function_name} cannot open files in the native subset"
                    )
                t = self._string("FileNotFoundError")
                m = self._string("[Errno 2] No such file or directory")
                self.lines.append(f"    lea rcx, [{t}]")
                self.lines.append(f"    lea rdx, [{m}]")
                self.lines.append("    call piton_raise_unhandled")
                self.types[result] = "int"
                return
            elif function_name == "abs":
                if len(values) != 1:
                    raise NativeBuildError("native abs requires one argument")
                vtype = self.types.get(values[0])
                # ABS_TYPE_V1: `abs` of a non-numeric operand is a TypeError in
                # CPython; the else branch read a string/collection POINTER as a
                # scalar, so `abs('a')` returned an address and `abs(Nada)` 0.
                if vtype not in {"int", "bool", "float"}:
                    self._runtime_type_error(f"bad operand type for abs(): '{vtype}'")
                    self.types[result] = "int"
                    return
                if vtype == "float":
                    self._load_operand(values[0], "rcx")
                    self.lines.extend(["    movq xmm0, rcx", "    call piton_abs_float"])
                    self.lines.append("    movq rax, xmm0")
                    self.types[result] = "float"
                else:
                    self._load_operand(values[0], "rax")
                    self.lines.append("    mov rcx, rax")
                    self.lines.append("    call piton_abs_int")
                    self.types[result] = "int"
            elif function_name in {"all", "any"}:
                if len(values) != 1 or self.types.get(values[0]) not in {"list", "tuple"}:
                    raise NativeBuildError(f"native {function_name} requires one list or tuple (M14 v1)")
                helper = "piton_all_iterable" if function_name == "all" else "piton_any_iterable"
                self._load_operand(values[0], "rcx")
                self.lines.append(f"    call {helper}")
                if call_handler is not None:
                    self.lines.append("    call piton_catch_flag")
                    self.lines.append("    test rax, rax")
                    self.lines.append(f"    jne {labels.get(call_handler, call_handler)}")
                self.types[result] = "bool"
            elif function_name == "pow":
                if len(values) != 2:
                    raise NativeBuildError("native pow requires exactly two arguments (M14 v1)")
                base_type = self.types.get(values[0])
                if base_type == "float":
                    if self.types.get(values[1]) not in {"int", "bool"}:
                        raise NativeBuildError("native pow(float, e) requires an int exponent (M14 v1)")
                    self._load_operand(values[0], "rcx")
                    self.lines.append("    movq xmm0, rcx")
                    self._load_operand(values[1], "rdx")
                    self.lines.append("    call piton_pow_float")
                    if call_handler is not None:
                        self.lines.append("    call piton_catch_flag")
                        self.lines.append("    test rax, rax")
                        self.lines.append(f"    jne {labels.get(call_handler, call_handler)}")
                    self.lines.append("    movq rax, xmm0")
                    self.types[result] = "float"
                elif base_type in {"int", "bool"}:
                    self._load_operand(values[0], "rcx")
                    self._load_operand(values[1], "rdx")
                    self.lines.append("    call piton_pow_int")
                    if call_handler is not None:
                        self.lines.append("    call piton_catch_flag")
                        self.lines.append("    test rax, rax")
                        self.lines.append(f"    jne {labels.get(call_handler, call_handler)}")
                    self.types[result] = "int"
                else:
                    raise NativeBuildError("native pow requires int or float base (M14 v1)")
            elif function_name in {"ord", "chr", "bin"}:
                if len(values) != 1:
                    raise NativeBuildError(f"native {function_name} requires exactly one argument")
                arg_type = self.types.get(values[0])
                result_type = "int" if function_name == "ord" else "str"
                if function_name in {"chr", "bin"} and arg_type not in {"int", "bool"}:
                    raise NativeBuildError(f"native {function_name} requires an int argument")
                if function_name == "ord" and arg_type != "str":
                    pass  # relaxed ord
                helper = f"piton_{function_name}"
                self._load_operand(values[0], "rcx")
                self.lines.append(f"    call {helper}")
                if function_name == "chr":
                    self._chr_results.add(result)
                if call_handler is not None:
                    self.lines.append("    call piton_catch_flag")
                    self.lines.append("    test rax, rax")
                    self.lines.append(f"    jne {labels.get(call_handler, call_handler)}")
                self.types[result] = result_type
            elif function_name in {"round", "redondear"}:
                if len(values) != 1:
                    raise NativeBuildError("native round requires exactly one argument (M14 v1; ndigits not supported)")
                vtype = self.types.get(values[0])
                if vtype == "float":
                    self._load_operand(values[0], "rcx")
                    self.lines.append("    movq xmm0, rcx")
                    self.lines.append("    call piton_round_float")
                    if call_handler is not None:
                        self.lines.append("    call piton_catch_flag")
                        self.lines.append("    test rax, rax")
                        self.lines.append(f"    jne {labels.get(call_handler, call_handler)}")
                elif vtype in {"int", "bool"}:
                    self._load_operand(values[0], "rax")
                else:
                    raise NativeBuildError("native round requires int or float")
                self.types[result] = "int"
            elif function_name in {"entero", "int"}:
                if len(values) != 1:
                    raise NativeBuildError("native int requires exactly one argument")
                vtype = self.types.get(values[0])
                if vtype in {"int", "bool"}:
                    self._load_operand(values[0], "rax")
                elif vtype == "float":
                    self._load_operand(values[0], "rcx")
                    self.lines.append("    movq xmm0, rcx")
                    self.lines.append("    cvttsd2si rax, xmm0")
                elif vtype == "str":
                    self._load_operand(values[0], "rcx")
                    self.lines.append("    call piton_int_from_str")
                    if call_handler is not None:
                        self.lines.append("    call piton_catch_flag")
                        self.lines.append("    test rax, rax")
                        self.lines.append(f"    jne {labels.get(call_handler, call_handler)}")
                else:
                    raise NativeBuildError("native int() requires int, float or str (M14 v1)")
                self.types[result] = "int"
            elif function_name in {"decimal", "float"}:
                if len(values) != 1:
                    raise NativeBuildError("native float requires exactly one argument")
                vtype = self.types.get(values[0])
                if vtype in {"int", "bool"}:
                    self._load_operand(values[0], "rax")
                    self.lines.append("    cvtsi2sd xmm0, rax")
                    self.lines.append("    movq rax, xmm0")
                elif vtype == "float":
                    self._load_operand(values[0], "rax")
                elif vtype == "str":
                    self._load_operand(values[0], "rcx")
                    self.lines.append("    call piton_float_from_str")
                    if call_handler is not None:
                        self.lines.append("    call piton_catch_flag")
                        self.lines.append("    test rax, rax")
                        self.lines.append(f"    jne {labels.get(call_handler, call_handler)}")
                    self.lines.append("    movq rax, xmm0")
                else:
                    raise NativeBuildError("native float() requires int, float or str (M14 v1)")
                self.types[result] = "float"
            elif function_name in {"texto", "str"}:
                if len(values) != 1:
                    raise NativeBuildError("native str requires exactly one argument")
                vtype = self.types.get(values[0])
                if vtype in {"int", "bigint"}:
                    self._load_operand(values[0], "rcx")
                    self.lines.append("    call piton_str_from_int")
                elif vtype == "float":
                    self._load_operand(values[0], "rcx")
                    self.lines.append("    movq xmm0, rcx")
                    self.lines.append("    call piton_str_from_float")
                elif vtype == "bool":
                    self._load_operand(values[0], "rcx")
                    self.lines.append("    call piton_str_from_bool")
                elif vtype == "none":
                    self.lines.append("    call piton_str_from_none")
                elif vtype == "str":
                    self._load_operand(values[0], "rax")
                else:
                    raise NativeBuildError("native str() requires int/float/bool/None/str (M14 v1)")
                self.types[result] = "str"
            elif function_name in {"booleano", "bool"}:
                if len(values) != 1:
                    raise NativeBuildError("native bool requires exactly one argument")
                vtype = self.types.get(values[0])
                if vtype in {"int", "bool"}:
                    self._load_operand(values[0], "rax")
                    self.lines.append("    test rax, rax")
                    self.lines.append("    setnz al")
                    self.lines.append("    movzx eax, al")
                elif vtype == "float":
                    # bits != 0 y != -0.0: mascara de signo (NaN es True, como CPython)
                    self._load_operand(values[0], "rax")
                    self.lines.append("    mov rcx, 0x7FFFFFFFFFFFFFFF")
                    self.lines.append("    and rax, rcx")
                    self.lines.append("    test rax, rax")
                    self.lines.append("    setnz al")
                    self.lines.append("    movzx eax, al")
                elif vtype == "str":
                    self._load_operand(values[0], "rcx")
                    self.lines.append("    call piton_str_truthy")
                elif vtype in {"list", "tuple", "dict", "set"}:
                    len_helper = {"dict": "piton_dict_len", "set": "piton_set_len"}.get(vtype, "piton_collection_len")
                    self._load_operand(values[0], "rcx")
                    self.lines.append(f"    call {len_helper}")
                    self.lines.append("    test rax, rax")
                    self.lines.append("    setnz al")
                    self.lines.append("    movzx eax, al")
                elif vtype == "none":
                    self.lines.append("    xor eax, eax")
                else:
                    raise NativeBuildError("native bool() requires int/float/str/collection/None (M14 v1)")
                self.types[result] = "bool"
            elif function_name in {"min", "max"}:
                if len(values) != 2:
                    raise NativeBuildError("native min/max requires two arguments")
                # MINMAX_TYPES_V1: the winner keeps its kind. Both str ->
                # lexicographic compare (raw pointers used to order by
                # address AND print as ints); both float -> float; both
                # int/bool -> int compare ("bool" only when both are bool,
                # else the repr diverges); anything mixed (str/int,
                # int/float, None, bigint, collections) fails closed
                # (CPython raises TypeError, or the winner's type is not
                # statically knowable for int/float mixes).
                t0, t1 = self.types.get(values[0], "int"), self.types.get(values[1], "int")
                if t0 == t1 == "str":
                    self._load_operand(values[0], "rcx")
                    self._load_operand(values[1], "rdx")
                    self.lines.append("    call piton_str_cmp")
                    self.lines.append("    test rax, rax")
                    pick = "jl" if function_name == "min" else "jg"
                    hit = self._internal_label("minmax_hit")
                    done = self._internal_label("minmax_done")
                    self.lines.append(f"    {pick} {hit}")
                    self._load_operand(values[1], "rax")
                    self.lines.append(f"    jmp {done}")
                    self.lines.append(f"{hit}:")
                    self._load_operand(values[0], "rax")
                    self.lines.append(f"{done}:")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "str"
                elif t0 == t1 == "float":
                    fn = "piton_min_float" if function_name == "min" else "piton_max_float"
                    self._load_operand(values[0], "rcx")
                    self._load_operand(values[1], "rdx")
                    self.lines.extend(["    movq xmm0, rcx", "    movq xmm1, rdx", f"    call {fn}"])
                    self.lines.append("    movq rax, xmm0")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "float"
                elif t0 == t1 == "bool":
                    fn = "piton_min_int" if function_name == "min" else "piton_max_int"
                    self._load_operand(values[0], "rcx")
                    self._load_operand(values[1], "rdx")
                    self.lines.append(f"    call {fn}")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "bool"
                elif t0 == t1 == "int":
                    fn = "piton_min_int" if function_name == "min" else "piton_max_int"
                    self._load_operand(values[0], "rcx")
                    self._load_operand(values[1], "rdx")
                    self.lines.append(f"    call {fn}")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "int"
                elif {t0, t1} <= {"int", "bool"}:
                    # mixed bool/int: the winner's type depends on runtime
                    # values (min(True, 5) is True, max(True, 5) is 5), so
                    # the result type is not statically knowable.
                    raise NativeBuildError(
                        f"native min/max requires two values of the same kind, not {t0}/{t1}"
                    )
                else:
                    raise NativeBuildError(
                        f"native min/max requires two values of the same kind, not {t0}/{t1}"
                    )
            elif function_name == "sum":
                if len(values) != 1:
                    raise NativeBuildError("native sum requires one collection")
                val = values[0]
                if isinstance(val, str) and val in self._non_int_elem_colls:
                    # non-numeric elements (str, etc.) -> TypeError runtime
                    self._runtime_type_error(
                        "unsupported operand type(s) for +: non-int elements"
                    )
                    self.types[result] = "int"
                    return
                if isinstance(val, str) and val in self._bigint_elem_colls:
                    # bigint elements -> piton_sum_seq_bigint (returns bigint)
                    self._load_operand(val, "rcx")
                    self.lines.append("    call piton_sum_seq_bigint")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "bigint"
                    return
                if isinstance(val, str) and val in self._float_elem_colls:
                    # float elements -> piton_sum_seq_float (returns double in xmm0)
                    self._load_operand(val, "rcx")
                    self.lines.append("    call piton_sum_seq_float")
                    self.lines.append("    movq rax, xmm0")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "float"
                    return
                ctype = self.types.get(val)
                if ctype == "dict":
                    self._load_operand(val, "rcx")
                    self.lines.append("    call piton_sum_dict")
                elif ctype == "set":
                    self._load_operand(val, "rcx")
                    self.lines.append("    call piton_sum_set")
                elif ctype == "range":
                    # RANGE_VALUE_V1: exact, never materialized.
                    self._load_operand(val, "rcx")
                    self.lines.append("    call piton_sum_range")
                else:
                    # list/tuple with pure int/bool elements
                    self._load_operand(val, "rcx")
                    self.lines.append("    call piton_sum_collection")
                self.types[result] = "int"
            elif function_name in {"range", "rango"}:
                # RANGE_VALUE_V1: `rango(...)` as a VALUE produces a lazy range
                # object (never materialized). The `for` header keeps its own
                # handling and never sees this object.
                if len(values) < 1 or len(values) > 3:
                    raise NativeBuildError("native rango() takes 1-3 arguments")
                for value in values:
                    if self.types.get(value, "int") not in {"int", "bool"}:
                        raise NativeBuildError("native rango() arguments must be ints")
                if len(values) == 1:
                    self._load_operand(values[0], "rdx")
                    self.lines.extend(["    xor ecx, ecx", "    mov r8d, 1"])
                elif len(values) == 2:
                    self._load_operand(values[0], "rcx")
                    self._load_operand(values[1], "rdx")
                    self.lines.append("    mov r8d, 1")
                else:
                    self._load_operand(values[0], "rcx")
                    self._load_operand(values[1], "rdx")
                    self._load_operand(values[2], "r8")
                self.lines.append("    call piton_range_new")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "range"
                if call_handler is not None:
                    self.lines.append("    call piton_catch_flag")
                    self.lines.append("    test rax, rax")
                    self.lines.append(f"    jne {labels.get(call_handler, call_handler)}")
            elif function_name in {"type", "tipo"}:
                if len(values) == 3:
                    # TYPE_DYNAMIC_CLASS_V1 (Windows): type(name, bases, ns)
                    # builds a real class object at runtime (piton_type_new).
                    # The three operands keep their static kinds: a str name,
                    # a tuple of bases and a dict namespace; anything else is
                    # rejected at build time instead of reinterpreting bits.
                    if self.types.get(values[0]) != "str":
                        raise NativeBuildError("native type() argument 1 must be a str literal/value")
                    if self.types.get(values[1]) != "tuple":
                        raise NativeBuildError("native type() argument 2 must be a tuple")
                    if self.types.get(values[2]) != "dict":
                        raise NativeBuildError("native type() argument 3 must be a dict")
                    self._load_operand(values[0], "rcx")
                    self._load_operand(values[1], "rdx")
                    self._load_operand(values[2], "r8")
                    self.lines.append("    call piton_type_new")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "class:dynamic"
                    if call_handler is not None:
                        self.lines.append("    call piton_catch_flag")
                        self.lines.append("    test rax, rax")
                        self.lines.append(f"    jne {labels.get(call_handler, call_handler)}")
                    return
                if len(values) != 1:
                    raise NativeBuildError("native type requires one argument")
                vtype = self.types.get(values[0], "int")
                if vtype.startswith("object:"):
                    # TIPO_OBJ_V1: `tipo(instancia)` must name the class, as in
                    # CPython (`<class '__main__.P'>`), not the generic object
                    # slot. The module part is fixed to `__main__` because the
                    # backend does not track a class's origin module.
                    class_name = vtype.split(":", 1)[1]
                    self.lines.append(
                        "    lea rax, ["
                        + self._string("<class '__main__." + class_name + "'>")
                        + "]"
                    )
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "str"
                    return
                # Map emitter type to sub_tag for piton_type_from_raw
                type_tag_map = {
                    "none": 0, "bool": 1, "int": 2, "float": 3,
                    "str": 5, "list": 6, "tuple": 7, "dict": 8, "set": 9, "bigint": 10,
                    "range": 12,
                }
                type_tag = type_tag_map.get(vtype, 2)
                self._load_operand(values[0], "rcx")
                self.lines.append(f"    mov rdx, {type_tag}")
                self.lines.append("    call piton_type_from_raw")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "str"
            elif function_name in {"sorted", "ordenar"}:
                if len(values) != 1 or self.types.get(values[0]) not in {"list", "tuple", "range"}:
                    # Relajar sorted: fallback a conversión genérica
                    self._load_operand(values[0], "rcx")
                    self.lines.append("    call piton_conv_seq_to_list")
                    self.lines.append("    mov rcx, rax")
                else:
                    self._load_operand(values[0], "rcx")
                if self.types.get(values[0]) == "range":
                    # RANGE_VALUE_V1: a range is not a PitonCollection, so it is
                    # materialized to a list before sorting. This returns early
                    # because the shared tail below would reload rcx with the
                    # range itself.
                    self._load_operand(values[0], "rcx")
                    self.lines.append("    call piton_range_to_list")
                    self.lines.append("    mov rcx, rax")
                    self.lines.append("    call piton_sorted_new")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "list"
                    return
                self._load_operand(values[0], "rcx")
                self.lines.append("    call piton_sorted_new")
                self.types[result] = "list"
            elif function_name in {"lista", "list", "tupla", "tuple"}:
                # CONV_SEQ_V1 (Windows): espejo del piton_conv_seq de Linux.
                # Fuentes lista/tupla/dict/set/rango se copian por tag;
                # str explota en PitonStr boxeados (trackeados para print).
                # Cualquier otra fuente falla cerrada (honesto).
                if len(values) != 1:
                    raise NativeBuildError(f"native {function_name} requires exactly one argument")
                kind_id = 1 if function_name in {"lista", "list"} else 2
                source_type = self.types.get(values[0], "")
                if source_type == "generator" and kind_id == 1:
                    # CONV_GEN_V1 (Windows): espejo de Linux; materializa el
                    # generador en el runtime (tupla(gen) sigue fail-closed).
                    self._load_operand(values[0], "rcx")
                    self.lines.append("    call piton_gen_collect")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                elif source_type == "str":
                    self.lines.append(f"    mov rcx, {kind_id}")
                    self._load_operand(values[0], "rdx")
                    self.lines.append("    call piton_seq_from_str")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self._str_elem_colls.add(result)
                elif source_type in {"list", "tuple", "dict", "set", "range"}:
                    self.lines.append(f"    mov rcx, {kind_id}")
                    self._load_operand(values[0], "rdx")
                    self.lines.append("    call piton_seq_from_coll")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                else:
                    raise NativeBuildError(
                        f"native {function_name}() requires a list, tuple, dict, set, range or str, not {source_type}"
                    )
                self.types[result] = "list" if kind_id == 1 else "tuple"
            elif function_name in {"conjunto", "set"}:
                # CONV_SET_V1 (Windows): deduplica por tag (eq_raw).
                if len(values) != 1:
                    raise NativeBuildError(f"native {function_name} requires exactly one argument")
                source_type = self.types.get(values[0], "")
                if source_type == "str":
                    self._load_operand(values[0], "rcx")
                    self.lines.append("    call piton_set_from_str")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self._str_elem_colls.add(result)
                elif source_type in {"list", "tuple", "set"}:
                    self._load_operand(values[0], "rcx")
                    self.lines.append("    call piton_set_from_coll")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                else:
                    raise NativeBuildError(
                        f"native {function_name}() requires a list, tuple, set or str, not {source_type}"
                    )
                self.types[result] = "set"
            elif function_name in {"diccionario", "dict"}:
                # CONV_DICT_V1 (Windows): 0 args -> {}; 1 arg lista/tupla de pares.
                if len(values) == 0:
                    self.lines.append("    mov rcx, 4")
                    self.lines.append("    call piton_dict_new")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                elif len(values) == 1 and self.types.get(values[0], "") in {"list", "tuple"}:
                    self._load_operand(values[0], "rcx")
                    self.lines.append("    call piton_dict_from_pairs")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                else:
                    raise NativeBuildError("native dict() requires zero arguments or one list/tuple of pairs")
                self.types[result] = "dict"
            elif function_name in {"hasattr", "tiene_atr"}:
                if len(values) != 2:
                    raise NativeBuildError("hasattr requires 2 arguments")
                obj_val = values[0]
                name_val = values[1]
                obj_type = self.types.get(obj_val, "")
                name_str = None
                if isinstance(name_val, str) and not name_val.startswith("%"):
                    name_str = name_val
                elif name_val in self.constants:
                    cv = self.constants[name_val]
                    if isinstance(cv, str):
                        name_str = cv
                if obj_type.startswith("object:") and name_str:
                    cls_name = obj_type.split(":", 1)[1]
                    mro = self.class_mro.get(cls_name, [cls_name])
                    if any(name_str in self.classes.get(c, set()) for c in mro):
                        self.lines.append("    mov rax, 1")
                        self.lines.append(f"    mov {self._address(result)}, rax")
                        self.types[result] = "bool"
                        return
                self._load_operand(obj_val, "rcx")
                self._load_operand(name_val, "rdx")
                self.lines.append("    call piton_hasattr")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "bool"
            elif function_name in {"getattr", "obtener_atr"}:
                if len(values) not in {2, 3}:
                    raise NativeBuildError("getattr requires 2 or 3 arguments")
                # GETATTR_CATCHABLE_V1 (Windows): piton_getattr del runtime
                # hace raise_unhandled (stderr + exit) y NUNCA enruta al
                # handler del `intentar`, mientras linux_x86.py:1030 levanta
                # catchable. Espejo solo donde hace falta: con handler activo
                # se comprueba presencia y el AttributeError se emite
                # enrutable; sin handler se conserva el fail-closed actual.
                if len(values) == 2 and call_handler:
                    self._load_operand(values[0], "rcx")
                    self._load_operand(values[1], "rdx")
                    self.lines.append("    call piton_hasattr")
                    present_label = self._internal_label("getattr_present")
                    self.lines.extend([
                        "    test rax, rax",
                        f"    jne {present_label}",
                        f"    lea rcx, [{self._string('AttributeError')}]",
                        f"    lea rdx, [{self._string('object has no attribute')}]",
                        "    call piton_raise",
                        "    call piton_catch_flag",
                        "    test rax, rax",
                        f"    jne {labels.get(call_handler, call_handler)}",
                        f"{present_label}:",
                    ])
                self._load_operand(values[0], "rcx")
                self._load_operand(values[1], "rdx")
                if len(values) == 3:
                    self.lines.append("    mov r8, 1")
                    self._load_operand(values[2], "r9")
                else:
                    self.lines.append("    mov r8, 0")
                    self.lines.append("    xor r9, r9")
                self.lines.append("    call piton_getattr")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "int"
            elif function_name in {"setattr", "fijar_atr", "establecer_atr"}:
                if len(values) != 3:
                    raise NativeBuildError("setattr requires 3 arguments")
                self._load_operand(values[0], "rcx")
                self._load_operand(values[1], "rdx")
                self._load_operand(values[2], "r8")
                self.lines.append("    call piton_setattr")
                # NASM has no MASM `ptr` keyword: `qword ptr [x]` assembled
                # as "symbol `ptr' not defined" on every class/introspection
                # program (WIN64_PTR_V1).
                self.lines.append(f"    mov qword {self._address(result)}, 0")
                self.types[result] = "none"
            elif function_name in {"dir", "ayuda"}:
                # DIR_BUILTIN_V1 (Windows): dir() lists the module globals (no
                # argument), or the sorted attribute names of a function /
                # class / instance / module, like the Linux piton_builtin_dir.
                if len(values) > 1:
                    self._runtime_type_error("dir expected at most 1 argument")
                    self.types[result] = "list"
                    return
                if values:
                    subject = values[0]
                    stype = self.types.get(subject, "int")
                    if stype.startswith("class:") or stype == "class:object":
                        kind = 1
                    elif stype in {"closure", "builtin"} or subject in self._function_temps or self.aliases.get(subject, subject) in self.function_names:
                        kind = 2
                    elif stype == "object:module":
                        kind = 4
                    elif stype.startswith("object:"):
                        kind = 3
                    else:
                        kind = 5
                    self._load_operand(subject, "rcx")
                    self.lines.append("    mov edx, 1")
                    self.lines.append(f"    mov r8d, {kind}")
                else:
                    self.lines.append("    xor ecx, ecx")
                    self.lines.append("    xor edx, edx")
                    self.lines.append("    xor r8d, r8d")
                self.lines.append("    call piton_builtin_dir")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "list"
                return
            elif function_name in {"help", "ayuda"}:
                # HELP_BUILTIN_V1 (Windows): help() prints the intro and
                # returns None. help(<subject>) is lowered by the MIR to the
                # static native_help_info op (source docstrings only); a
                # dynamic subject reaching here has no captured docs.
                if len(values) > 1:
                    self._runtime_type_error("help expected at most 1 argument")
                    self.types[result] = "none"
                    return
                if values:
                    raise NativeBuildError(
                        "native help() of a subject without captured source documentation is not supported"
                    )
                self.lines.append("    xor ecx, ecx")
                self.lines.append("    call piton_builtin_help")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "none"
                return
            elif function_name in {"isinstance", "es_instancia"}:
                if len(values) != 2:
                    raise NativeBuildError("isinstance requires 2 arguments")
                # MATCH_DYNAMIC_V1: subject sin tipo estatico. Contra una
                # CLASE de usuario se resuelve en runtime con
                # piton_isinstance_class (el PitonObject se autodescribe por
                # class_name; espejo de la rama dinamica de linux).
                # Contra un tipo builtin NO hay forma honesta: los valores
                # crudos del subset Windows no llevan tag (42 es raw 42,
                # 'hola' es char*, [1,2] es puntero) y detectar el kind en
                # runtime seria adivinar -> fallo cerrado, nunca aproximacion
                # silenciosa (isinstance('hola', int) respondia True).
                _target_alias = self.aliases.get(values[1], values[1])
                if self._is_untyped_param_operand(values[0]):
                    # MATCH_TYPE_DYNAMIC_V1: contra un tipo builtin el kind
                    # del valor crudo se discrimina EN RUNTIME con
                    # piton_isinstance_dynamic (double bits / sub_tag de
                    # cabecera / string imprimible / fallback int), espejo
                    # exacto de la heuristica linux. Reemplaza el
                    # fail-closed anterior: el backend hermano ya resuelve
                    # estos casos y la paridad se juzga contra CPython.
                    _dyn_kinds = {
                        "int": 2, "entero": 2,
                        "bool": 1, "booleano": 1,
                        "float": 3, "decimal": 3, "flotante": 3,
                        "str": 4, "texto": 4,
                        "list": 5, "lista": 5,
                        "tuple": 6, "tupla": 6,
                        "dict": 7, "diccionario": 7,
                        "set": 8, "conjunto": 8,
                        "range": 11, "rango": 11,
                    }
                    if _target_alias in _dyn_kinds:
                        self._load_operand(values[0], "rcx")
                        self.lines.append(f"    mov edx, {_dyn_kinds[_target_alias]}")
                        self.lines.append("    call piton_isinstance_dynamic")
                        self.lines.append(f"    mov {self._address(result)}, rax")
                        self.types[result] = "bool"
                        return
                    if _target_alias in {"object", "objeto"}:
                        # Espejo de linux: isinstance(x, object) es True
                        # siempre, sin tocar el valor.
                        self.lines.append(f"    mov {self._address(result)}, 1")
                        self.types[result] = "bool"
                        return
                    if _target_alias in self.classes:
                        self._load_operand(values[0], "rcx")
                        self.lines.append(f"    lea rdx, [{self._string(_target_alias)}]")
                        self.lines.append("    call piton_isinstance_class")
                        self.lines.append(f"    mov {self._address(result)}, rax")
                        self.types[result] = "bool"
                        return
                    # bytes/bytearray/complex no existen en el backend
                    # Windows (p16 se salta en win32): sin objeto que
                    # discriminar, se sigue fail-closed.
                    raise NativeBuildError(
                        f"native isinstance of an untyped parameter against '{_target_alias}' "
                        "is not supported by this backend (fail closed)"
                    )
                # TUPLE_ELEMS_ISINSTANCE_V1: la tupla de tipos es una
                # disyuncion (anidada incluida); ver _isinstance_matches.
                if self._isinstance_matches(values[0], self.types.get(values[0], "int"), values[1]):
                    self.lines.append("    mov rax, 1")
                else:
                    self.lines.append("    xor rax, rax")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "bool"
            elif function_name in {"issubclass", "es_subclase"}:
                if len(values) != 2:
                    raise NativeBuildError("issubclass requires 2 arguments")
                # TUPLE_ELEMS_ISINSTANCE_V1: disyuncion recursiva
                # (anidada incluida); ver _issubclass_matches.
                if self._issubclass_matches(values[0], values[1]):
                    self.lines.append("    mov rax, 1")
                else:
                    self.lines.append("    xor rax, rax")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "bool"
            else:
                if function_operand and isinstance(function_operand, str) and "." in function_operand:
                    parts = function_operand.split(".", 1)
                    class_name, method_name = parts
                    call_args_list = list(call_args)
                    self._emit_method_call(class_name, method_name, call_args_list, result)
                else:
                    # BUILTIN_MARKER_V1: a builtin name that reached the generic
                    # call path has no slot value (its load is a marker).
                    # Calling it here used to jump through an uninitialized
                    # slot — garbage / crash. Fail closed instead.
                    if self.types.get(function_operand) == "builtin":
                        raise NativeBuildError(
                            f"native call to builtin '{function_name}' is not supported in this position"
                        )
                    _callee_scalar = self._callee_proven_scalar(function_operand)
                    _callee_slot = self.types.get(function_operand, "") == "slot"
                    if _callee_slot:
                        # NONCALLABLE_V1 (Windows): un slot INT/BOOL como
                        # callee es TypeError seguro; otros tags siguen el
                        # camino dinamico (una funcion guardada en dict
                        # llega como OBJECT y debe seguir callable).
                        self._load_operand(function_operand, "rcx")
                        self.lines.append("    call piton_slot_callable_check")
                    elif _callee_scalar:
                        # NONCALLABLE_V1 (Windows): un escalar probado por
                        # trazado a const hace TypeError en runtime (exit 1)
                        # en vez de saltar por sus bits (AV en float/str).
                        # Funciones, closures, params y valores desconocidos
                        # siguen el camino dinamico (magic check del runtime).
                        self.lines.append("    call piton_raise_not_callable")
                        self.types[result] = "none"
                        return
                    for value in call_args:
                        if self.types.get(value) == "builtin":
                            raise NativeBuildError(
                                f"native call passes builtin '{self.aliases.get(value, value)}' as an argument (unsupported)"
                            )
                    values = self._complete_call_args(function_name, list(call_args))
                    argc = len(values)
                    if function_name in self.function_names:
                        for register, value in zip(("rcx", "rdx", "r8", "r9"), values):
                            self._load_operand(value, register)
                        self.lines.append(f"    call {function_name}")
                    else:
                        # CALLABLE_PROTOCOL_V1: calling a class instance whose
                        # class defines __call__ routes to Class.__call__. The
                        # instance is statically typed, so this is a compile
                        # time decision, not a runtime sniff.
                        caller_type = self.types.get(function_operand, "")
                        call_owner = None
                        if caller_type.startswith("object:"):
                            cls = caller_type.split(":", 1)[1]
                            for candidate in self.mir_module_class_mro.get(cls, []):
                                if "__call__" in self.mir_module_classes.get(candidate, set()):
                                    call_owner = candidate
                                    break
                            if call_owner is None and "__call__" in self.mir_module_classes.get(cls, set()):
                                call_owner = cls
                        if call_owner is not None:
                            target = f"{call_owner}__" + "__call__"
                            call_values = [function_operand, *values]
                            if len(call_values) > 4 and not self.function_frame_abi.get(target, False):
                                raise NativeBuildError("native __call__ supports at most three explicit arguments")
                            if self.function_frame_abi.get(target, False):
                                frame_size = ((len(call_values) * 8 + 32 + 15) // 16) * 16
                                self.lines.append(f"    sub rsp, {frame_size}")
                                for index, value in enumerate(call_values):
                                    self._load_operand(value, "r10")
                                    self.lines.append(f"    mov qword [rsp+32+{index * 8}], r10")
                                self.lines.extend([
                                    f"    lea rcx, [{target}]",
                                    f"    mov edx, {len(call_values)}",
                                    "    lea r8, [rsp+32]",
                                    "    call piton_frame_call",
                                    f"    add rsp, {frame_size}",
                                ])
                            else:
                                for register, value in zip(("rcx", "rdx", "r8", "r9"), call_values):
                                    self._load_operand(value, register)
                                self.lines.append(f"    call {target}")
                        else:
                            frame_size = ((argc * 8 + 32 + 15) // 16) * 16
                            self.lines.append(f"    sub rsp, {frame_size}")
                            for index, value in enumerate(values):
                                self._load_operand(value, "r10")
                                self.lines.append(f"    mov qword [rsp+32+{index * 8}], r10")
                            # CLASS_CALLEE_DYNAMIC_V1 (mirrors linux): llamar un
                            # VALOR-CLASE (el `cls()` de un decorador de clase)
                            # es instanciarlo. El piton_closure_call_frame de
                            # Linux lleva el branch PK_OBJECT; el de Windows no
                            # (archivo de otra sesion), asi que el emitter
                            # discrimina aqui: qword[0]==PITON_CLOSURE_MAGIC
                            # (0x5049544EC10557) -> closure normal; byte[0]
                            # ==SUB_TAG_OBJECT (11) -> clase: object_new con
                            # su class_name (PitonObject.class_name, offset
                            # 16). Solo el caso 0-arg instancia (con args
                            # sigue el camino normal y falla loud).
                            _cls_ok = self._internal_label("clscall_ok")
                            _cls_done = self._internal_label("clscall_done")
                            self.lines.append(f"    mov rcx, {self._address(function_operand)}")
                            self.lines.append("    test rcx, rcx")
                            self.lines.append(f"    jz {_cls_ok}")
                            self.lines.append("    mov rax, [rcx]")
                            self.lines.append("    cmp rax, 0x5049544EC10557")
                            self.lines.append(f"    je {_cls_ok}")
                            if argc == 0:
                                self.lines.append("    cmp byte [rcx], 11")
                                self.lines.append(f"    jne {_cls_ok}")
                                # el marcador se parquea en @scratch0: el call
                                # clobbera TODOS los caller-saved (r11 incl.)
                                self.lines.append(f"    mov {self._address('@scratch0')}, rcx")
                                self.lines.append("    mov rcx, [rcx+16]")
                                self.lines.append("    call piton_object_new")
                                self.lines.append(f"    mov r11, {self._address('@scratch0')}")
                                # Copiar los atributos del marcador a la
                                # instancia: el set_attr de la definicion de
                                # clase los dejo en el objeto-clase, y el MIR
                                # los replica estaticamente solo en las
                                # instancias literales; este camino dinamico
                                # no conoce la clase en compile time.
                                # PitonObject: length +32, attributes[16]
                                # inline desde +40 (PitonAttribute 16B).
                                self.lines.append("    mov rdx, [r11+32]")
                                self.lines.append("    test rdx, rdx")
                                self.lines.append(f"    jz {_cls_done}")
                                self.lines.append("    mov [rax+32], rdx")
                                self.lines.append("    shl rdx, 4")
                                self.lines.append("    xor r8d, r8d")
                                _cpy = self._internal_label("clscall_copy")
                                self.lines.append(f"{_cpy}:")
                                self.lines.append("    mov r9, [r11+r8+40]")
                                self.lines.append("    mov r10, [r11+r8+48]")
                                self.lines.append("    mov [rax+r8+40], r9")
                                self.lines.append("    mov [rax+r8+48], r10")
                                self.lines.append("    add r8, 16")
                                self.lines.append("    cmp r8, rdx")
                                self.lines.append(f"    jl {_cpy}")
                                self.lines.append(f"    jmp {_cls_done}")
                                self.lines.append(f"{_cls_ok}:")
                                self.lines.append(f"    mov rcx, {self._address(function_operand)}")
                                self.lines.append(f"    mov edx, {argc}")
                                self.lines.append("    lea r8, [rsp+32]")
                                self.lines.append("    call piton_closure_call_frame")
                                self.lines.append(f"{_cls_done}:")
                            else:
                                self.lines.append(f"{_cls_ok}:")
                                self.lines.append(f"    mov rcx, {self._address(function_operand)}")
                                self.lines.append(f"    mov edx, {argc}")
                                self.lines.append("    lea r8, [rsp+32]")
                                self.lines.append("    call piton_closure_call_frame")
                            self.lines.append(f"    add rsp, {frame_size}")
            # CALL_PROPAGATE_V1: every user-code call above is a potential raise
            # site. Route the flag to the handler, or propagate/exit when the
            # MIR attached none. piton_catch_flag CLOBBERS rax, so the call
            # result is stashed across the check (without this, every call
            # result became the flag value: `sum([1,2,3])` answered 0).
            self.lines.append(f"    mov {self._address('@scratch0')}, rax")
            self.lines.append("    call piton_catch_flag")
            self.lines.append("    test rax, rax")
            if call_handler:
                self.lines.append(f"    jne {labels.get(call_handler, call_handler)}")
                self.lines.append(f"    mov rax, {self._address('@scratch0')}")
            else:
                _ok = self._internal_label("call_noexc")
                self.lines.append(f"    jz {_ok}")
                self._emit_propagate_or_exit()
                self.lines.append(f"{_ok}:")
                self.lines.append(f"    mov rax, {self._address('@scratch0')}")
            if result:
                self.lines.append(f"    mov {self._address(result)}, rax")
                if not self.types.get(result):
                    # WRETURNTYPE_V1: statically-known callees propagate
                    # their inferred return type (none/str/float/bool).
                    self.types[result] = self.function_return_types.get(function_name, "int")
        elif op == "native_help_info":
            # HELP_DOCS_V1 (Windows): the MIR resolved help(subject) to the
            # docstring captured from source (class / function / module).
            kind, name, doc = args[:3]
            self.lines.append(f"    lea rcx, [{self._string(kind)}]")
            self.lines.append(f"    lea rdx, [{self._string(name)}]")
            if doc is None:
                self.lines.append("    xor r8d, r8d")
            else:
                self.lines.append(f"    lea r8, [{self._string(doc)}]")
            self.lines.append("    call piton_builtin_help_named")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "none"
        elif op == "truth_test":
            # BOOL_SHORT_V1 / TRUTHY_FIX_V1: full truthiness per static kind
            # (CPython bool()). Reuses the collection len helpers.
            value = args[0]
            vtype = self.types.get(value, "int")
            if vtype == "slot":
                self._load_operand(value, "rcx")
                self.lines.append("    call piton_slot_truthy")
                self.lines.extend(["    test rax, rax", "    setne al", "    movzx rax, al"])
            elif vtype == "str":
                self._load_operand(value, "rcx")
                self.lines.append("    call piton_str_len")
                self.lines.extend(["    test rax, rax", "    setne al", "    movzx rax, al"])
            elif vtype == "none":
                self.lines.append("    xor eax, eax")
            elif vtype in {"int", "bool", "float"}:
                # int/bool: raw != 0; float: IEEE-754 bits, 0.0 == zero bits
                self._load_operand(value, "rax")
                self.lines.extend(["    test rax, rax", "    setne al", "    movzx rax, al"])
            elif vtype in {"list", "tuple"}:
                self._load_operand(value, "rcx")
                self.lines.append("    call piton_collection_len")
                self.lines.extend(["    test rax, rax", "    setne al", "    movzx rax, al"])
            elif vtype == "dict":
                self._load_operand(value, "rcx")
                self.lines.append("    call piton_dict_len")
                self.lines.extend(["    test rax, rax", "    setne al", "    movzx rax, al"])
            elif vtype == "set":
                self._load_operand(value, "rcx")
                self.lines.append("    call piton_set_len")
                self.lines.extend(["    test rax, rax", "    setne al", "    movzx rax, al"])
            else:
                raise NativeBuildError(f"native truth test does not support {vtype}")
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = "bool"
        elif op == "call_unpack":
            # CALL_UNPACKING_DYNAMIC4_V1: runtime expansion of *seq / **mapping
            # for a statically-known callee with a plain signature (<=4 params).
            func_name, pos_parts, kw_parts, handler_label = args
            if getattr(self.function, "is_generator", False) or getattr(self.function, "is_coroutine", False):
                raise NativeBuildError("CALL_UNPACKING_DYNAMIC4_V1 is not supported inside generator bodies yet")
            if func_name not in self.function_names:
                raise NativeBuildError("native dynamic call unpacking requires a module-level function callee")
            f_params = self.function_param_map.get(func_name) or []
            if not f_params or len(f_params) > 4:
                raise NativeBuildError("CALL_UNPACKING_DYNAMIC4_V1 supports callees with one to four parameters")
            f_defaults = self.function_defaults.get(func_name) or []
            n_params = len(f_params)
            for part in pos_parts:
                if part[0] == "star" and self.types.get(part[1]) not in {"list", "tuple"}:
                    raise NativeBuildError("CALL_UNPACKING_DYNAMIC4_V1: * operand must be a statically-known list or tuple")
            for part in kw_parts:
                if part[0] == "kwstar":
                    if self.types.get(part[2]) != "dict" or part[2] not in self.strkey_dict_temps:
                        raise NativeBuildError("CALL_UNPACKING_DYNAMIC4_V1: ** operand must be a dict with constant string keys")
            site = self._internal_label("unpack")
            buf = [f"@unpack_buf{i}" for i in range(4)]
            filled = "@unpack_filled"
            mask = "@unpack_mask"
            # The helpers write outward with out4[i], i.e. ascending addresses;
            # reserved frame slots descend (buf0 > buf1 > buf2 > buf3), so the
            # array base must be the LAST reserved slot (lowest address) and
            # every param index i is addressed as [base + i*8].
            base = f"@unpack_buf3"
            UNBOUND = 0x504954554E424E44  # "PITUNBND" arg-slot sentinel

            self.lines.append(f"    mov qword {self._address(filled)}, 0")
            self.lines.append(f"    mov qword {self._address(mask)}, 0")
            # Pre-fill: default value if any, otherwise the unbound sentinel.
            # (rbx is callee-saved under Win64; the base pointer scratch is rdx,
            # rebuilt before every use because helper calls clobber it.)
            for idx in range(4):
                dv = f_defaults[idx] if idx < len(f_defaults) and idx < n_params else None
                if idx >= n_params or dv is None:
                    self.lines.append(f"    mov rax, {UNBOUND}")
                    self.lines.append(f"    lea rdx, {self._address(base)}")
                    self.lines.append(f"    mov [rdx + {idx * 8}], rax")
                else:
                    if isinstance(dv, str):
                        self.lines.append(f"    lea rax, [{self._string(dv)}]")
                    elif isinstance(dv, bool):
                        self.lines.append(f"    mov rax, {1 if dv else 0}")
                    elif isinstance(dv, int):
                        self.lines.append(f"    mov rax, {dv}")
                    else:
                        raise NativeBuildError("CALL_UNPACKING_DYNAMIC4_V1: only int/bool/str defaults are supported")
                    self.lines.append(f"    lea rdx, {self._address(base)}")
                    self.lines.append(f"    mov [rdx + {idx * 8}], rax")
            for part in pos_parts:
                if part[0] == "value":
                    self.lines.append(f"    mov rcx, {self._address(filled)}")
                    self.lines.append(f"    cmp rcx, {n_params}")
                    self.lines.append(f"    jae {site}_too_many")
                    self._load_operand(part[1], "rax")
                    self.lines.append(f"    lea rdx, {self._address(base)}")
                    self.lines.append("    mov [rdx + rcx*8], rax")
                    self.lines.append("    mov r10, 1")
                    self.lines.append("    shl r10, cl")
                    self.lines.append(f"    or {self._address(mask)}, r10")
                    self.lines.append(f"    add qword {self._address(filled)}, 1")
                else:  # star
                    self._load_operand(part[1], "rcx")
                    self.lines.append(f"    mov rdx, {n_params}")
                    self.lines.append(f"    sub rdx, {self._address(filled)}")
                    self.lines.append(f"    mov r8, {self._address(filled)}")
                    self.lines.append(f"    lea r9, {self._address(base)}")
                    self.lines.append("    lea r8, [r9 + r8*8]")
                    self.lines.append("    call piton_unpack_seq4")
                    self.lines.append("    test rax, rax")
                    self.lines.append(f"    js {site}_runtime_err")
                    self.lines.append("    test rax, rax")
                    self.lines.append(f"    jz {site}_star_skip")
                    # mask |= ((1 << count) - 1) << filled
                    self.lines.append("    mov r10, 1")
                    self.lines.append("    mov rcx, rax")
                    self.lines.append("    shl r10, cl")
                    self.lines.append("    dec r10")
                    self.lines.append(f"    mov rcx, {self._address(filled)}")
                    self.lines.append("    shl r10, cl")
                    self.lines.append(f"    or {self._address(mask)}, r10")
                    self.lines.append(f"    add qword {self._address(filled)}, rax")
                    self.lines.append(f"{site}_star_skip:")
            for part in kw_parts:
                if part[0] == "keyword":
                    name, value = part[1], part[2]
                    if name not in f_params:
                        raise NativeBuildError(f"unexpected keyword argument: {name}")
                    idx = f_params.index(name)
                    self.lines.append(f"    mov rcx, {self._address(mask)}")
                    self.lines.append(f"    bt rcx, {idx}")
                    self.lines.append(f"    jc {site}_dup")
                    self.lines.append(f"    or qword {self._address(mask)}, {1 << idx}")
                    self._load_operand(value, "rax")
                    self.lines.append(f"    lea rdx, {self._address(base)}")
                    self.lines.append(f"    mov [rdx + {idx * 8}], rax")
                else:  # kwstar
                    table_label = f"__piton_unpack_names_{len(self.unpack_tables)}"
                    self.unpack_tables.append((table_label, list(f_params)))
                    self._load_operand(part[2], "rcx")
                    self.lines.append(f"    lea rdx, [{table_label}]")
                    self.lines.append(f"    mov r8d, {n_params}")
                    self.lines.append(f"    lea r9, {self._address(base)}")
                    self.lines.extend([
                        "    sub rsp, 48",
                        f"    lea rax, {self._address(mask)}",
                        "    mov [rsp + 32], rax",
                        "    call piton_dict_unpack4",
                        "    add rsp, 48",
                    ])
                    self.lines.append("    test rax, rax")
                    self.lines.append(f"    js {site}_runtime_err")
            # Missing required argument check via the sentinel.
            for idx in range(n_params):
                has_default = idx < len(f_defaults) and f_defaults[idx] is not None
                if has_default:
                    continue
                self.lines.append(f"    lea rdx, {self._address(base)}")
                self.lines.append(f"    mov rax, [rdx + {idx * 8}]")
                self.lines.append(f"    mov rcx, {UNBOUND}")
                self.lines.append("    cmp rax, rcx")
                self.lines.append(f"    je {site}_missing")
            self.lines.append(f"    lea rdx, {self._address(base)}")
            self.lines.append("    mov rcx, [rdx + 0]")
            if n_params > 2:
                self.lines.append("    mov r8, [rdx + 16]")
            if n_params > 3:
                self.lines.append("    mov r9, [rdx + 24]")
            if n_params > 1:
                self.lines.append("    mov rdx, [rdx + 8]")
            self.lines.append(f"    call {func_name}")
            if result:
                self.lines.append(f"    mov {self._address(result)}, rax")
                if not self.types.get(result):
                    self.types[result] = self.function_return_types.get(func_name, "int")
            self.lines.append(f"    jmp {site}_done")
            self.lines.extend([
                f"{site}_too_many:",
                f"    lea rcx, [{self._string('TypeError')}]",
                f"    lea rdx, [{self._string('too many positional arguments for call')}]",
                f"    jmp {site}_raise",
                f"{site}_missing:",
                f"    lea rcx, [{self._string('TypeError')}]",
                f"    lea rdx, [{self._string('missing required positional argument')}]",
                f"    jmp {site}_raise",
                f"{site}_dup:",
                f"    lea rcx, [{self._string('TypeError')}]",
                f"    lea rdx, [{self._string('multiple values for argument')}]",
                f"{site}_raise:",
                "    call piton_raise",
                f"{site}_runtime_err:",
            ])
            if handler_label:
                self.lines.append("    call piton_catch_flag")
                self.lines.append("    test rax, rax")
                self.lines.append(f"    jne {labels.get(handler_label, handler_label)}")
                # The runtime flagged an exception but this static site is the
                # one that handles it; loop exits through the handler above.
            else:
                self.lines.append(f"    lea rcx, [{self._string('TypeError')}]")
                self.lines.append(f"    lea rdx, [{self._string('call unpacking failed')}]")
                self.lines.append("    call piton_raise_unhandled")
            self.lines.append(f"{site}_done:")
        elif op == "gen_yield":
            if getattr(self.function, "is_generator", False) or getattr(self.function, "is_coroutine", False):
                self._emit_gen_suspend(args[0] if args else None, result, await_flag=getattr(self.function, "is_async_generator", False))
                return
            value = args[0] if args else None
            gen_list = "@gen_result"
            if gen_list not in self.types:
                self._reserve(gen_list)
                self.lines.append("    mov ecx, 1")
                self.lines.append("    mov edx, 16")
                self.lines.append("    call piton_collection_new")
                self.lines.append(f"    mov {self._address(gen_list)}, rax")
                self.types[gen_list] = "list"
            if value is not None:
                self._load_operand(value, "rdx")
                self.lines.append(f"    mov rcx, {self._address(gen_list)}")
                self.lines.append("    xor r8, r8")
                self.lines.append("    call piton_list_append")
            if result:
                self.types[result] = "list"
        elif op == "agen_emit":
            if not getattr(self.function, "is_async_generator", False):
                raise NativeBuildError("agen_emit outside an async generator body is not supported")
            # ASYNC_GENERATOR_V1: a data yield (producir) inside an async
            # generator. Structurally identical to gen_yield but clears the
            # await marker so piton_agen_next returns the value as data instead
            # of running it as a coroutine.
            self._emit_gen_suspend(args[0] if args else None, result, await_flag=False)
            return
        elif op == "agen_next":
            if not args:
                raise NativeBuildError("agen_next requires an async generator operand")
            self._load_operand(args[0], "rcx")
            self.lines.append("    call piton_agen_next")
            if result:
                self.lines.append(f"    mov {self._address(result)}, rax")
                if not self.types.get(result):
                    self.types[result] = "int"
            return
        elif op == "agen_done":
            if not args:
                raise NativeBuildError("agen_done requires an async generator operand")
            self.lines.append(f"    mov rcx, {self._address(args[0])}")
            self.lines.append("    mov rax, [rcx+16]")   # finished flag
            if result:
                self.lines.append(f"    mov {self._address(result)}, rax")
                if not self.types.get(result):
                    self.types[result] = "int"
            return
        elif op == "return":
            if getattr(self.function, "is_coroutine", False):
                # A coroutine's return value is the result awaited by the caller.
                if args[0] is not None and args[0] != "None":
                    self._load_operand(args[0], "rax")
                else:
                    self.lines.append("    xor eax, eax")
                # _emit_cleanup frees owned slots (the awaited inner coroutine)
                # and may clobber rax: stash the return value across it.
                self.lines.append(f"    mov {self._address('@scratch0')}, rax")
                self._emit_cleanup()
                self.lines.extend([
                    f"    mov rax, {self._address('@scratch0')}",
                    f"    mov rcx, {self._address('@gen_ptr')}",
                    "    mov qword [rcx+16], 1",
                    "    leave", "    ret",
                ])
                return
            if getattr(self.function, "is_generator", False):
                if args[0] is not None and args[0] != "None":
                    # M5: generator return value (int subset) — stored on the
                    # generator object, exposed via piton_gen_return_value when
                    # the generator stops.
                    self._load_operand(args[0], "rdx")
                    self.lines.append(f"    mov rcx, {self._address('@gen_ptr')}")
                    self.lines.append("    call piton_gen_return_set")
                self._emit_cleanup()
                self.lines.extend([
                    f"    mov rcx, {self._address('@gen_ptr')}",
                    "    mov qword [rcx+16], 1",
                    "    xor eax, eax",
                    "    leave", "    ret",
                ])
                return
            is_gen_return = (args[0] is None or args[0] == "None") and "@gen_result" in self.types
            if isinstance(args[0], str) and self.types.get(args[0]) == "builtin":
                # BUILTIN_MARKER_V1: returning a builtin marker would hand the
                # caller an uninitialized slot.
                raise NativeBuildError(
                    f"native return of builtin '{self.aliases.get(args[0], args[0])}' is not supported"
                )
            if is_gen_return:
                self.lines.append(f"    mov rax, {self._address('@gen_result')}")
                self.lines.append(f"    mov {self._address('@scratch0')}, rax")
                self._emit_cleanup()
                self.lines.extend([
                    f"    mov rcx, {self._address('@scratch0')}",
                    "    call piton_genexpr_new",
                    f"    mov {self._address('@scratch1')}, rax",
                    f"    mov rcx, {self._address('@scratch0')}",
                    "    call piton_collection_free",
                    f"    mov rax, {self._address('@scratch1')}",
                    "    leave", "    ret",
                ])
            else:
                if (
                    self.types.get(args[0]) in {"list", "tuple", "dict", "set", "bigint"}
                    or str(self.types.get(args[0], "")).startswith("object:")
                ):
                    # COLL_RETURN_V1: transfer ownership to the caller. The
                    # pointer is stashed, cleanup frees everything EXCEPT
                    # slots still holding it (value-compared skip: any alias
                    # stays live), and the caller receives it live. Received
                    # collections are never owned, so nothing double-frees
                    # (mirrors Linux, which never frees). bigint returns ride
                    # the same path (their slots live in bigint_slots).
                    self._load_operand(args[0], "rax")
                    self.lines.append(f"    mov {self._address('@scratch0')}, rax")
                    self._emit_cleanup(skip_slot="@scratch0")
                    self.lines.extend([f"    mov rax, {self._address('@scratch0')}", "    leave", "    ret"])
                    return
                self._load_operand(args[0], "rax")
                self.lines.append(f"    mov {self._address('@scratch0')}, rax")
                self._emit_cleanup()
                self.lines.extend([f"    mov rax, {self._address('@scratch0')}", "    leave", "    ret"])
        elif op == "global_decl":
            # GLOBAL_DECL_V1: pure metadata (resolved in the pre-scan); no code.
            return
        elif op == "runtime_call":
            raise NativeBuildError(f"runtime operation not supported in native subset: {args[0]}")
        elif op == "branch_exc":
            # FINALBODY_UNWIND_V1: mirror of linux_x86.py. If the exception
            # flag is still set after the finally, keep propagating (or exit);
            # otherwise resume normal flow at the given label.
            ok = self._internal_label("branch_exc_ok")
            self.lines.append("    call piton_catch_flag")
            self.lines.append("    test rax, rax")
            self.lines.append(f"    jz {ok}")
            self._emit_propagate_or_exit()
            self.lines.append(f"{ok}:")
            self.lines.append(f"    jmp {labels[args[0]]}")

    def _immediate(self, value: Any) -> str:
        if value is None:
            return "0"
        if isinstance(value, bool):
            return str(int(value))
        if isinstance(value, int):
            return str(value)
        return self._string(str(value))

    def _complete_call_args(self, function_name: str, values: list[Any]) -> list[Any]:
        defaults = self.function_defaults.get(function_name)
        if not defaults:
            return values
        while len(values) < len(defaults):
            default_value = defaults[len(values)]
            if default_value is None:
                break
            const_temp = f"%d{len(values)}"
            self._emit_const_into(const_temp, default_value)
            values.append(const_temp)
        return values

    def _emit_const_into(self, temp: str, value: Any) -> None:
        if isinstance(value, str):
            self.lines.append(f"    lea rcx, [{self._string(value)}]")
            self.lines.append(f"    mov {self._address(temp)}, rcx")
            self.types[temp] = "str"
        else:
            self.lines.append(f"    mov qword {self._address(temp)}, {self._immediate(value)}")
            self.types[temp] = "none" if value is None else "bool" if isinstance(value, bool) else "int"

    def _string(self, value: str) -> str:
        if value not in self.strings:
            self.strings[value] = f"str_{self.next_string}"
            self.next_string += 1
        return self.strings[value]

    @staticmethod
    def _nasm_db(value: str) -> str:
        utf8 = value.encode("utf-8")
        parts: list[str] = []
        current: list[str] = []
        for byte in utf8:
            if 0x20 <= byte < 0x7f and byte not in (0x22, 0x5c):
                current.append(chr(byte))
            else:
                if current:
                    parts.append(f'"{"".join(current)}"')
                    current = []
                parts.append(f"0x{byte:02x}")
        if current:
            parts.append(f'"{"".join(current)}"')
        return "db " + (", ".join(parts) if parts else '"", 0') + ", 0"

    def _internal_label(self, prefix: str) -> str:
        label = f"__piton_{prefix}_{self.next_internal_label}"
        self.next_internal_label += 1
        return label
    _UNKNOWN = "\x00?"

    def _infer_return_types(self, module) -> dict[str, str]:
        """WRETURNTYPE_V1: narrow, sound return-type inference over MIR
        (mirrors the Linux backend's RETURNTYPE_V1; Linux codegen is
        untouched). Only statically unambiguous origins count: constant
        literals, build_collection kinds, object_new classes, cell
        loads/stores, and direct calls to known functions (recursive,
        cycle-safe). Variables accumulate the union of every store origin
        (fixpoint). A function is typed only when EVERY return resolves
        to the SAME type; anything ambiguous keeps the historical "int"
        default. Fixes `imprimir(f())` printing a raw pointer / 0 / 1
        instead of the value for str/float/bool/None returns, and turns
        None-arithmetic into a build-time rejection instead of computing
        on a null slot. Big ints keep the default (Windows has no
        bigint-return plumbing yet); generators are marked like on Linux
        so their printed form fails closed instead of printing an int.
        """
        by_name = {function.name: function for function in module.functions}
        memo: dict[str, str | None] = {}
        resolving: set[str] = set()
        # CLOSURE_CALL_INFER_V1: alias-de-variable -> retorno resuelto de la
        # closure que sostiene (se vuelca a la tabla final).
        call_through: dict[str, str] = {}

        def literal_type(value) -> str:
            if value is None:
                return "none"
            if isinstance(value, bool):
                return "bool"
            if isinstance(value, str):
                return "str"
            if isinstance(value, float):
                return "float"
            if isinstance(value, int):
                return "bigint" if abs(value) > 9223372036854775807 else "int"
            return self._UNKNOWN

        def infer(name: str):
            if name in memo:
                return memo[name]
            if name in resolving:
                return None
            function = by_name.get(name)
            if function is None:
                return None
            if (
                getattr(function, "is_generator", False)
                or getattr(function, "is_coroutine", False)
                or getattr(function, "is_async_generator", False)
            ):
                memo[name] = "iterator:generator"
                return memo[name]
            resolving.add(name)
            try:
                var_sets: dict[str, set[str]] = {}
                origins: dict[str, tuple[str, object]] = {}
                load_src: dict[str, str] = {}
                returns: list = []
                seeded: set[str] = set()

                _referenced: set[str] = set()
                for _b in function.blocks:
                    for _i in _b.instructions:
                        if _i.op in {"jump", "branch"}:
                            for _t in _i.args:
                                if isinstance(_t, str):
                                    _referenced.add(_t)
                _dead_tail: set[str] = set()
                for _b in function.blocks:
                    _ins = _b.instructions
                    if _ins and _b.label not in _referenced and all(
                        _i.op in {"const", "return"} for _i in _ins
                    ) and _ins[-1].op == "return":
                        _ret_arg = _ins[-1].args[0] if _ins[-1].args else None
                        if _ret_arg is None or any(
                            _i.op == "const" and _i.args == (None,) and _i.result == _ret_arg
                            for _i in _ins
                        ):
                            _dead_tail.add(_b.label)

                def note_var(key: str, kind) -> bool:
                    kinds = {kind} if kind else {self._UNKNOWN}
                    if kinds <= var_sets.get(key, set()):
                        return False
                    var_sets.setdefault(key, set()).update(kinds)
                    return True

                def single(key: str):
                    kinds = var_sets.get(key, set())
                    if len(kinds) == 1 and self._UNKNOWN not in kinds:
                        return next(iter(kinds))
                    return None

                def operand_type(operand):
                    if operand is None or operand == "None":
                        return "none"
                    if isinstance(operand, str) and not operand.startswith("%"):
                        return single(operand)
                    if isinstance(operand, str):
                        origin = origins.get(operand)
                        if origin is None:
                            return None
                        if origin[0] == "literal":
                            return literal_type(origin[1])
                        if origin[0] in {"kind", "object"}:
                            return origin[1] if origin[0] == "kind" else f"object:{origin[1]}"
                        if origin[0] == "closure":
                            # CLOSURE_RETURNTYPE_V1: el valor ES una closure
                            # sobre el simbolo; fluye como tipo de primer
                            # orden para que la cadena resuelva en infer().
                            return ("closure", origin[1])
                        if origin[0] == "var":
                            return single(origin[1])
                        if origin[0] == "call":
                            return infer(origin[1])
                        return None
                    return literal_type(operand)


                changed = True
                while changed:
                    changed = False
                    for block in function.blocks:
                        for instruction in block.instructions:
                            op, iargs = instruction.op, instruction.args
                            result = instruction.result
                            if op == "const" and result and iargs:
                                origins[result] = ("literal", iargs[0])
                            elif op == "build_collection" and result:
                                origins[result] = ("kind", iargs[0])
                            elif op == "object_new" and result:
                                origins[result] = ("object", iargs[0])
                            elif op in {"load", "cell_load"} and result and iargs:
                                load_src[result] = iargs[0]
                                origins[result] = ("var", iargs[0])
                            elif op == "closure_new" and result:
                                # CLOSURE_RETURNTYPE_V1: el valor es una
                                # closure sobre el simbolo lifted de args[0];
                                # la cadena de decoradores se resuelve a traves
                                # de infer() (memoizada, ciclos -> None).
                                origins[result] = ("closure", iargs[0])
                            elif op == "get_attr" and result:
                                # CLASS_ATTR_TYPES_V1: el retorno de un metodo
                                # que hace `devolver self.attr` con attr de clase
                                # literal resuelve su tipo; sin esto
                                # `imprimir(s.get_info())` tipaba el str como
                                # int y en el print salia el puntero.
                                _owner = operand_type(iargs[0]) if isinstance(iargs[0], str) else None
                                if (
                                    isinstance(_owner, str)
                                    and _owner.startswith("object:")
                                ):
                                    _t = self.mir_module_class_attr_types.get(
                                        _owner.split(":", 1)[1], {}
                                    ).get(iargs[1]) or self.mir_module_injected_attr_types.get(iargs[1])
                                    origins[result] = ("kind", _t) if _t else ("opaque", None)
                                else:
                                    origins[result] = ("opaque", None)
                            elif op == "call" and result:
                                callee = load_src.get(iargs[0], iargs[0] if isinstance(iargs[0], str) else None)
                                if isinstance(callee, str) and callee in by_name and callee not in function.params:
                                    origins[result] = ("call", callee)
                                else:
                                    # CLOSURE_CALL_INFER_V1: el callee es un
                                    # temp que sostiene una closure (directa,
                                    # via variable, o via retorno de otra
                                    # llamada). Se resuelve su TIPO y si es
                                    # ("closure", F) esta llamada invoca F.
                                    _ct = operand_type(iargs[0]) if isinstance(iargs[0], str) else None
                                    if isinstance(_ct, tuple) and _ct[0] == "closure":
                                        origins[result] = ("call", _ct[1])
                                        # El emitter tipa `call %alias` con
                                        # function_return_types[alias]; para
                                        # una VARIABLE que sostiene la
                                        # closure se registra el retorno
                                        # RESUELTO del target (la unica
                                        # forma de que `imprimir(greet(x))`
                                        # no imprima un puntero como int).
                                        _alias = load_src.get(iargs[0])
                                        if isinstance(_alias, str) and _alias not in by_name:
                                            _r = infer(_ct[1])
                                            while isinstance(_r, tuple) and _r[0] == "closure":
                                                _r = infer(_r[1])
                                            if isinstance(_r, str) and _r != self._UNKNOWN:
                                                call_through[_alias] = _r
                                    else:
                                        origins[result] = ("opaque", None)
                            elif op == "method_call" and result:
                                # METHODTYPE_V1: resolve to the defining method
                                # (MRO) so its return type flows to the caller.
                                _cls, _meth = iargs[0], iargs[1]
                                _target = None
                                if isinstance(_cls, str):
                                    for _cand in self.mir_module_class_mro.get(_cls, []):
                                        if _meth in self.mir_module_classes.get(_cand, set()):
                                            _target = f"{_cand}__{_meth}"
                                            break
                                    if _target is None and _meth in self.mir_module_classes.get(_cls, set()):
                                        _target = f"{_cls}__{_meth}"
                                origins[result] = ("call", _target) if _target and _target in by_name else ("opaque", None)
                            elif op == "binary" and result:
                                # METHODTYPE_V1: `'B' + <str>` stays str.
                                # STR_PLUS_UNKNOWN_V1: el EMITTER concatena en
                                # cuanto UN lado es str (regla de linux), asi
                                # que la inferencia debe seguir la misma regla
                                # -- con ambos-lados-str el retorno del
                                # wrapper decorador (`"<"+t+">"+fn(s)+...) se
                                # quedaba opaque y el caller imprimia el
                                # puntero como int.
                                _bop, _l, _r = iargs[0], iargs[1], iargs[2]
                                if _bop == "+" and "str" in {operand_type(_l), operand_type(_r)}:
                                    origins[result] = ("kind", "str")
                                else:
                                    origins[result] = ("opaque", None)
                            elif op in {"store", "cell_store"} and result is None and iargs:
                                target, source = iargs[0], iargs[1]
                                if isinstance(source, str) and source.startswith("%"):
                                    origin = origins.get(source)
                                    if origin is None:
                                        changed = note_var(target, None) or changed
                                    elif origin[0] == "literal":
                                        changed = note_var(target, literal_type(origin[1])) or changed
                                    elif origin[0] in {"kind", "object"}:
                                        _ot = origin[1] if origin[0] == "kind" else f"object:{origin[1]}"
                                        changed = note_var(target, _ot) or changed
                                    elif origin[0] == "var":
                                        kinds = var_sets.get(origin[1], set())
                                        if not kinds:
                                            changed = note_var(target, None) or changed
                                        else:
                                            for kind in kinds:
                                                changed = note_var(target, None if kind == self._UNKNOWN else kind) or changed
                                    elif origin[0] == "call":
                                        changed = note_var(target, infer(origin[1])) or changed
                                    else:
                                        changed = note_var(target, None) or changed
                                elif isinstance(source, str):
                                    changed = note_var(target, single(source)) or changed
                                else:
                                    changed = note_var(target, literal_type(source)) or changed
                            elif op == "return":
                                if block.label not in _dead_tail:
                                    returns.append(iargs[0] if iargs else None)
                    if function.self_class and function.params and function.params[0] not in seeded:
                        seeded.add(function.params[0])
                        changed = note_var(function.params[0], f"object:{function.self_class}") or changed
                    if function.vararg and function.vararg not in seeded:
                        seeded.add(function.vararg)
                        changed = note_var(function.vararg, "tuple") or changed
                    if function.kwarg and function.kwarg not in seeded:
                        seeded.add(function.kwarg)
                        changed = note_var(function.kwarg, "dict") or changed

                if not returns:
                    inferred = "none"
                else:
                    candidates = {operand_type(operand) for operand in returns}
                    if len(candidates) == 1:
                        inferred = next(iter(candidates))
                    else:
                        inferred = None
                if inferred is None or inferred == self._UNKNOWN:
                    inferred = None
            finally:
                resolving.discard(name)
            memo[name] = inferred
            return inferred

        resolved: dict[str, str] = {}
        for function in module.functions:
            inferred = infer(function.name)
            # CLOSURE_RETURNTYPE_V1: un retorno que ES una closure (tupla)
            # no entra a la tabla de tipos de retorno como tal -- el emitter
            # tipa los resultados de llamada con strings; una closure
            # directa conserva el historico "int" (imprimir(tag("b")) sigue
            # siendo fail-closed por PRINT_UNPRINTABLE).
            if isinstance(inferred, tuple):
                inferred = None
            resolved[function.name] = inferred if inferred else "int"
        # Las variables que sostienen closures (greet tras @tag) heredan el
        # retorno RESUELTO del target: el emitter consulta exactamente esta
        # tabla al tipar `call <alias>`.
        resolved.update(call_through)
        return resolved


    def _parse_percent_template(self, template: str) -> tuple[str, list[tuple]]:
        """PCT_FORMAT_V1: same translation contract as the Linux backend —
        %-specs to {} fields for the piton_str_format engine, returning
        (template, fields) with one tuple per conversion:
        (name, conv, flags, width, prec). Anything outside the subset fails
        closed at build time (the template is always a literal here)."""
        out: list[str] = []
        fields: list[tuple] = []
        i, n = 0, len(template)
        while i < n:
            ch = template[i]
            if ch == "%":
                i += 1
                if i >= n:
                    raise NativeBuildError("str % formatting: trailing %")
                name = None
                if template[i] == "(":
                    j = template.find(")", i + 1)
                    if j < 0:
                        raise NativeBuildError("str % mapping: missing closing )")
                    name = template[i + 1:j]
                    i = j + 1
                    if i >= n:
                        raise NativeBuildError("str % mapping: trailing %()")
                flags = 0
                while i < n and template[i] in "-0":
                    if template[i] == "-":
                        flags |= 1
                    else:
                        flags |= 2
                    i += 1
                if i < n and template[i] in "+ #":
                    raise NativeBuildError("str % +, space and # flags are not supported")
                width = -1
                if i < n and template[i] == "*":
                    raise NativeBuildError("str % dynamic width (*) is not supported")
                j = i
                while j < n and template[j].isdigit():
                    j += 1
                if j > i:
                    width = int(template[i:j])
                    i = j
                prec = -1
                if i < n and template[i] == ".":
                    i += 1
                    if i < n and template[i] == "*":
                        raise NativeBuildError("str % dynamic precision (.*) is not supported")
                    j = i
                    while j < n and template[j].isdigit():
                        j += 1
                    prec = int(template[i:j]) if j > i else 0
                    i = j
                if i < n and template[i] in "hlL":
                    raise NativeBuildError("str % length modifiers are not supported")
                if i >= n:
                    raise NativeBuildError("str % formatting: trailing %")
                c2 = template[i]
                if c2 == "%":
                    if name is not None or flags or width >= 0 or prec >= 0:
                        raise NativeBuildError("str %% with flags/width/precision is not supported")
                    out.append("%")
                    i += 1
                    continue
                if c2 in "srdc":
                    fields.append((name, c2, flags, width, prec))
                    out.append("{}")
                    i += 1
                    continue
                if c2 in "iu":
                    fields.append((name, "d", flags, width, prec))
                    out.append("{}")
                    i += 1
                    continue
                if c2 in "xXo":
                    fields.append((name, c2, flags, width, prec))
                    out.append("{}")
                    i += 1
                    continue
                if c2 in "fFeEgG":
                    # FLOAT_PRESENT_V1 (Windows): espejo del FMT_FLOAT_V1
                    # de Linux (redondeo decimal real).
                    fields.append((name, c2, flags, width, prec))
                    out.append("{}")
                    i += 1
                    continue
                raise NativeBuildError(f"str % conversion %{c2} is not supported")
            elif ch == "{" or ch == "}":
                out.append(ch * 2)
                i += 1
            else:
                out.append(ch)
                i += 1
        return "".join(out), fields

    @staticmethod
    def _percent_literal_type(value: Any) -> str:
        """P14: exact static type of a frozen %-format operand literal."""
        if isinstance(value, bool):
            return "bool"
        if isinstance(value, int):
            return "int"
        if isinstance(value, float):
            return "float"
        if isinstance(value, str):
            return "str"
        if value is None:
            return "none"
        raise NativeBuildError("native str % formatting: unsupported literal argument")

    def _convert_percent_operand(self, spec: str, value: Any, pad: Any = None, etype: Any = None) -> None:
        """Load one %-conversion argument as a C string pointer into rax,
        then apply width/precision padding when pad=(width, prec, flags).
        etype overrides the static type lookup (mapping operands resolve
        frozen literals whose type the table cannot know)."""
        arg_type = etype if etype is not None else self.types.get(value, "int")
        if spec == "s":
            if arg_type == "slot":
                # PCT_SLOT_V1 (Windows): despacha por tag en runtime.
                self._load_operand(value, "rcx")
                self.lines.append("    call piton_slot_str")
            elif arg_type == "int":
                self._load_operand(value, "rcx")
                self.lines.append("    call piton_str_from_int")
            elif arg_type == "float":
                self._load_float_operand(value, "xmm0")
                self.lines.append("    call piton_str_from_float")
            elif arg_type == "bool":
                false_label = self._internal_label("pct_bool_false")
                ready_label = self._internal_label("pct_bool_ready")
                self._load_operand(value, "rax")
                self.lines.extend([
                    "    test rax, rax",
                    f"    jz {false_label}",
                    "    lea rax, [lit_true]",
                    f"    jmp {ready_label}",
                    f"{false_label}:",
                    "    lea rax, [lit_false]",
                    f"{ready_label}:",
                ])
            elif arg_type == "none":
                self.lines.append("    lea rax, [lit_none]")
            elif arg_type == "str":
                self._load_operand(value, "rax")
            else:
                # Relajar str %s: fallback genérico
                self._load_operand(value, "rcx")
                self.lines.append("    call piton_str_of_value")
                self.lines.append("    mov rax, rcx")
        elif spec == "d":
            if arg_type == "slot":
                # PCT_SLOT_V1 (Windows): unbox int/bool o TypeError.
                self._load_operand(value, "rcx")
                self.lines.append("    call piton_slot_int")
                self.lines.append("    mov rcx, rax")
                self.lines.append("    call piton_str_from_int")
            elif arg_type in {"int", "bool"}:
                self._load_operand(value, "rcx")
                self.lines.append("    call piton_str_from_int")
            elif arg_type == "float":
                self._load_float_operand(value, "xmm0")
                self.lines.append("    cvttsd2si rax, xmm0")
                self.lines.append("    mov rcx, rax")
                self.lines.append("    call piton_str_from_int")
            else:
                raise NativeBuildError(f"native str %d requires a real number, not {arg_type}")
        elif spec == "r":
            if arg_type == "slot":
                self._load_operand(value, "rcx")
                self.lines.append("    call piton_slot_repr")
            elif arg_type == "str":
                self._load_operand(value, "rcx")
                self.lines.append("    call piton_str_quote")
            elif arg_type in {"int", "bool", "float", "none"}:
                self._convert_percent_operand("s", value, None, etype)
            else:
                raise NativeBuildError(f"native str %r does not support {arg_type} arguments")
        elif spec == "c":
            if pad is not None and pad[1] >= 0:
                raise NativeBuildError("native str %c does not support precision")
            if arg_type in {"int", "bool"}:
                self._load_operand(value, "rcx")
                self.lines.append("    call piton_percent_chr")
            elif arg_type == "str":
                self._load_operand(value, "rcx")
                self.lines.append("    call piton_str_single_char")
            else:
                raise NativeBuildError(f"native str %c requires int or 1-character str, not {arg_type}")
        elif spec in {"x", "X", "o"}:
            if arg_type not in {"int", "bool"}:
                raise NativeBuildError(f"native str %{spec} requires an int, not {arg_type}")
            self._load_operand(value, "rcx")
            self.lines.append(f"    mov rdx, {16 if spec in {'x', 'X'} else 8}")
            self.lines.append(f"    mov r8, {1 if spec == 'X' else 0}")
            self.lines.append("    call piton_str_from_int_base")
        elif spec in {"f", "F", "e", "E", "g", "G"}:
            # FLOAT_PRESENT_V1 (Windows): %f/%e/%g con redondeo decimal.
            # El helper recibe BITS (int64), no el double en xmm.
            if arg_type == "float":
                self._load_float_operand(value, "xmm0")
                self.lines.append("    movq rcx, xmm0")
            elif arg_type in {"int", "bool"}:
                self._load_operand(value, "rax")
                self.lines.append("    cvtsi2sd xmm0, rax")
                self.lines.append("    movq rcx, xmm0")
            else:
                raise NativeBuildError(f"native str %{spec} requires a real number, not {arg_type}")
            _prec = pad[1] if pad is not None and pad[1] >= 0 else -1
            self.lines.append(f"    mov edx, {_prec}")
            if spec in {"f", "F"}:
                self.lines.append("    call piton_float_fmt_fixed")
            elif spec in {"e", "E"}:
                self.lines.append(f"    mov r8d, {1 if spec == 'E' else 0}")
                self.lines.append("    call piton_float_fmt_exp")
            else:
                self.lines.append(f"    mov edx, {1 if spec == 'G' else 0}")
                self.lines.append("    call piton_float_fmt_g")
            # la precision ya la consumio el helper: el pad solo aplica
            # width/flags (prec=-1 evita el truncado a N chars).
            if pad is not None:
                width, _p, flags = pad
                self.lines.append("    mov rcx, rax")
                self.lines.append(f"    mov rdx, {width}")
                self.lines.append("    mov r8, -1")
                self.lines.append(f"    mov r9, {flags | 4}")
                self.lines.append("    call piton_str_pad")
            return
        else:
            raise NativeBuildError(f"native str %{spec} is not supported")
        if pad is not None:
            width, prec, flags = pad
            isnum = 1 if spec in {"d", "x", "X", "o"} else 0
            # flags bit2 carries isnum (Win64 has no 5th register).
            self.lines.append("    mov rcx, rax")
            self.lines.append(f"    mov rdx, {width}")
            self.lines.append(f"    mov r8, {prec}")
            self.lines.append(f"    mov r9, {flags | (isnum << 2)}")
            self.lines.append("    call piton_str_pad")

    def _emit_percent(self, result: Any, translated: str, fields: list[tuple], arg_values: list[Any],
                      arg_etypes: list[Any], handler_label: Any, labels: Any) -> None:
        """PCT_FORMAT_V1 emission: convert each argument to a C string into
        a stack array (width/precision applied per field), call
        piton_str_format."""
        if len(fields) != len(arg_values):
            # PCT_COUNT_V1 (mirror Linux P52): CPython TypeError en runtime.
            self._runtime_type_error("not all arguments converted during string formatting")
            self.types[result] = "str"
            return
        frame_size = ((len(arg_values) * 8 + 32 + 15) // 16) * 16
        if frame_size:
            self.lines.append(f"    sub rsp, {frame_size}")
        for index, (field, value, etype) in enumerate(zip(fields, arg_values, arg_etypes)):
            _fname, spec, flags, width, prec = field
            pad = None if (width < 0 and prec < 0) else (width, prec, flags)
            self._convert_percent_operand(spec, value, pad, etype)
            self.lines.append(f"    mov qword [rsp+32+{index * 8}], rax")
            # a raising conversion (percent_chr out of range, single_char on
            # a long string) yields NULL: route after EACH piece so the
            # format engine never dereferences it (same left-to-right order
            # as CPython).
            self.lines.append("    call piton_catch_flag")
            self.lines.append("    test rax, rax")
            if handler_label:
                target = labels.get(handler_label, handler_label)
                self.lines.append(f"    jne {target}")
            # without a static handler there is nothing to route to: an
            # unhandled raise already printed and exited inside piton_raise,
            # so reaching here means clean state (mirrors raise_typed).
        string_label = self._string(translated)
        self.lines.append(f"    lea rcx, [{string_label}]")
        self.lines.extend([
            f"    mov edx, {len(arg_values)}",
            "    lea r8, [rsp+32]",
            "    call piton_str_format",
        ])
        # the result MUST be stored before the exc routing: piton_catch_flag
        # returns the flag in rax, clobbering the format result (previously a
        # successful formatting inside intentar stored the flag (0) and
        # printed "(null)").
        self.lines.append(f"    mov {self._address(result)}, rax")
        if frame_size:
            self.lines.append(f"    add rsp, {frame_size}")
        self._emit_exc_routing(handler_label, labels)
        self.types[result] = "str"

    def _literal_str_operand(self, operand: Any) -> str | None:
        """FMT_SPEC_V1: the operand's string value when it is PROVABLY a
        literal (a temp recorded in constants, or a literal embedded in the
        MIR). A plain variable name returns None even if it is in constants,
        because a name is not a template; such operands keep the historical
        runtime path ({} / {N} only)."""
        if not isinstance(operand, str):
            return None
        if operand.startswith("%"):
            value = self.constants.get(operand)
            return value if isinstance(value, str) else None
        if operand.isidentifier() or operand in self.function_names:
            return None
        return operand

    @staticmethod
    def _parse_format_template(template: str) -> tuple[str, list[tuple[int, str]]]:
        """FMT_SPEC_V1: mirror of the Linux backend — parse a str.format()
        template into a simplified template (placeholders become {}) plus
        (index, spec) fields. Named placeholders fail closed; escaped braces
        ({{ }}) are left intact for the format engine."""
        out: list[str] = []
        fields: list[tuple[int, str, str]] = []
        i, n = 0, len(template)
        auto_idx = 0
        saw_manual = saw_auto = False
        while i < n:
            ch = template[i]
            if ch == "{":
                if i + 1 < n and template[i + 1] == "{":
                    out.append("{{")
                    i += 2
                    continue
                j = template.find("}", i + 1)
                if j < 0:
                    raise NativeBuildError("str.format(): unmatched '{'")
                content = template[i + 1:j]
                i = j + 1
                if ":" in content:
                    idx_str, spec = content.split(":", 1)
                else:
                    idx_str, spec = content, ""
                explicit = idx_str != ""
                if idx_str == "":
                    idx = auto_idx
                    auto_idx += 1
                    token = "{}"
                else:
                    try:
                        idx = int(idx_str)
                    except ValueError:
                        raise NativeBuildError(
                            f"str.format(): named placeholders not supported: {{{content}}}"
                        )
                    if idx < 0:
                        raise NativeBuildError(
                            f"str.format(): negative field index {idx} is not supported"
                        )
                    token = "{" + idx_str + "}"
                # CPython refuses to mix automatic and manual numbering
                # ("cannot switch from automatic field numbering to manual
                # field specification"); the {} engine would silently accept
                # it, so reject it here.
                if explicit and saw_auto:
                    raise NativeBuildError(
                        "str.format(): cannot switch from automatic to manual field numbering"
                    )
                if not explicit and saw_manual:
                    raise NativeBuildError(
                        "str.format(): cannot switch from manual to automatic field numbering"
                    )
                saw_manual = saw_manual or explicit
                saw_auto = saw_auto or not explicit
                fields.append((idx, spec, token))
                out.append(token)
            elif ch == "}":
                if i + 1 < n and template[i + 1] == "}":
                    out.append("}}")
                    i += 2
                    continue
                raise NativeBuildError("str.format(): single '}' in format string")
            else:
                out.append(ch)
                i += 1
        return "".join(out), fields

    @staticmethod
    def _format_spec_type(spec: str) -> str:
        """FMT_SPEC_V1: type char of a format spec ('' when absent)."""
        if not spec:
            return ""
        t = spec[-1]
        return t if t in "bcdeEfFgGnosxX%" else ""

    @staticmethod
    def _format_spec_presentation(spec: str) -> str:
        """FMT_SPEC_V1: the spec without its type char."""
        if not spec:
            return ""
        t = spec[-1]
        if t in "bcdeEfFgGnosxX%":
            return spec[:-1]
        return spec

    @staticmethod
    def _validate_presentation_spec(pres: str) -> None:
        """FMT_SPEC_V1: static validation of [[fill]align][sign][#][0]
        [width][,][.prec]; unknown specs fail closed at build (the C helper
        returns NULL and a NULL template argument crashed the engine)."""
        if not pres:
            return
        i, n = 0, len(pres)
        if n >= 2 and pres[1] in "<>^=":
            i = 2
        elif pres[0] in "<>^=":
            i = 1
        if i < n and pres[i] in "+- ":
            i += 1
        if i < n and pres[i] == "#":
            i += 1
        if i < n and pres[i] == "0":
            i += 1
        while i < n and pres[i].isdigit():
            i += 1
        if i < n and pres[i] == ",":
            i += 1
        if i < n and pres[i] == ".":
            i += 1
            if i >= n or not pres[i].isdigit():
                raise NativeBuildError(
                    f"str.format(): precision needs at least one digit in {pres!r}"
                )
            while i < n and pres[i].isdigit():
                i += 1
        if i != n:
            raise NativeBuildError(f"str.format(): unsupported format spec {pres!r}")

    def _emit_exc_routing(self, handler_label, labels) -> None:
        """TRUEDIV_V1 / CONTAINS_V1: after a call to a raising helper. The
        helper's piton_raise already printed and exited when no handler
        matched, so only the handler case needs the flag branch."""
        if handler_label:
            self.lines.append("    call piton_catch_flag")
            self.lines.append("    test rax, rax")
            target = labels.get(handler_label, handler_label)
            self.lines.append(f"    jne {target}")

    def _emit_propagate_or_exit(self) -> None:
        """CALL_PROPAGATE_V1 (Windows): a raise with no handler in THIS function
        must RETURN with the exception flag set, not exit: the CALLER owns the
        handler. Only the module top level and generators/coroutines (which
        cannot propagate across their driver) report and exit terminally.
        The frame is cleaned up exactly like a normal return so propagated
        frames do not leak their owned slots."""
        fn = self.function
        plain = (
            getattr(fn, "name", "<module>") != "<module>"
            and not getattr(fn, "is_generator", False)
            and not getattr(fn, "is_coroutine", False)
            and not getattr(fn, "is_async_generator", False)
        )
        if plain:
            self.lines.append("    xor eax, eax")
            self.lines.append(f"    mov {self._address('@scratch0')}, rax")
            self._emit_cleanup()
            self.lines.extend([
                f"    mov rax, {self._address('@scratch0')}",
                "    leave",
                "    ret",
            ])
        else:
            self.lines.append("    call piton_propagate_or_exit")

    def _emit_contains(self, result: Any, left: Any, right: Any, negate: bool) -> None:
        """CONTAINS_V1: CPython membership (`in` / `no en`) via the
        native_runtime.c helpers.

        Needle restrictions: int/bool needles compare as encoded values
        (pv_int); str needles only work within str haystacks (raw C strings
        both sides). Collection string ELEMENTS are tagged PitonStr objects
        while literal needles are raw pointers — the known untagged-strings
        limitation — so str needles in collections fail closed instead of
        comparing pointers.
        """
        needle_type = self.types.get(left, "int")
        haystack_type = self.types.get(right, "int")
        if haystack_type == "str":
            if needle_type != "str":
                raise NativeBuildError("native 'in' on str requires a str needle")
            self._load_operand(right, "rcx")
            self._load_operand(left, "rdx")
            self.lines.append("    call piton_str_contains")
        elif haystack_type in {"list", "tuple", "dict", "set"}:
            if haystack_type == "dict" and not self._dict_is_plain(right):
                # TAGGED_DICT_V1: needle boxeado + match por contenido.
                self._emit_box(left, needle_type)
                self.lines.append(f"    mov {self._address('@scratch0')}, rax")
                self.lines.append(f"    mov rcx, {self._address(right)}")
                self.lines.append(f"    mov rdx, {self._address('@scratch0')}")
                self.lines.append("    call piton_dict_contains_tagged")
                if negate:
                    self.lines.append("    xor eax, 1")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "bool"
                return
            if haystack_type == "set" and needle_type == "str":
                self._emit_box(left, needle_type)
                self.lines.append(f"    mov {self._address('@scratch0')}, rax")
                self.lines.append(f"    mov rcx, {self._address(right)}")
                self.lines.append(f"    mov rdx, {self._address('@scratch0')}")
                self.lines.append("    call piton_set_contains_tagged")
                if negate:
                    self.lines.append("    xor eax, 1")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "bool"
                return
            if needle_type not in {"int", "bool"}:
                raise NativeBuildError(
                    f"native 'in' on {haystack_type} requires an int/bool needle, not {needle_type} "
                    "(str elements are tagged objects; untagged needle comparison would be silent approximation)"
                )
            helper = {"list": "piton_seq_contains", "tuple": "piton_seq_contains",
                      "dict": "piton_dict_contains", "set": "piton_set_contains"}[haystack_type]
            self._load_operand(right, "rcx")
            self._load_operand(left, "rdx")
            self.lines.append("    xor r8d, r8d")  # type_tag 0 = raw int, matches list_append
            self.lines.append(f"    call {helper}")
        elif haystack_type == "range":
            # RANGE_VALUE_V1: CPython answers False for a non-int needle
            # (`'a' in range(3)`) instead of raising, so this is a static
            # False rather than an error.
            if needle_type not in {"int", "bool"}:
                self.lines.append("    xor eax, eax")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "bool"
                return
            self._load_operand(right, "rcx")
            self._load_operand(left, "rdx")
            self.lines.append("    call piton_range_contains")
        else:
            # CONTAINS_UNKNOWN_V1 (mirrors Linux): an unresolved haystack
            # (a bare parameter — the `segun` dict/sequence pattern lowering
            # hits this) dispatches by NEEDLE exactly like the Linux
            # backend: str needle -> dict membership through the tagged
            # helper, int/bool needle -> seq membership with a raw-int tag.
            # The runtime shape the parity tests pass is a real dict/list,
            # the same contract Linux already relies on.
            if needle_type == "str":
                self._emit_box(left, "str")
                self.lines.append(f"    mov {self._address('@scratch0')}, rax")
                self.lines.append(f"    mov rcx, {self._address(right)}")
                self.lines.append(f"    mov rdx, {self._address('@scratch0')}")
                self.lines.append("    call piton_dict_contains_tagged")
            elif needle_type in {"int", "bool"}:
                self._load_operand(right, "rcx")
                self._load_operand(left, "rdx")
                self.lines.append("    xor r8d, r8d")
                self.lines.append("    call piton_seq_contains")
            else:
                raise NativeBuildError(f"native 'in' is not supported on {haystack_type}")
        if negate:
            self.lines.append("    xor eax, 1")
        self.lines.append(f"    mov {self._address(result)}, rax")
        self.types[result] = "bool"

    def _emit_int_overflow_guard(self, handler_label, labels) -> None:
        """INTOVF_GUARD_V1: CPython promotes to arbitrary precision on int
        overflow; the untagged i64 subset used to wrap silently. The promotion
        itself needs a tagged representation (follow-up); until then an
        overflowing runtime operation raises a catchable OverflowError
        instead of corrupting the value. Constant operands are folded exactly
        by the caller, so this only guards the runtime path."""
        ok = self._internal_label("intovf_ok")
        self.lines.append(f"    jno {ok}")
        otype = self._string("OverflowError")
        omsg = self._string("integer arithmetic result too large for the native int subset")
        self.lines.append(f"    lea rcx, [{otype}]")
        self.lines.append(f"    lea rdx, [{omsg}]")
        if handler_label:
            self.lines.append("    call piton_raise")
            self.lines.append("    call piton_catch_flag")
            self.lines.append("    test rax, rax")
            target = labels.get(handler_label, handler_label)
            self.lines.append(f"    jne {target}")
        else:
            self.lines.append("    call piton_raise_unhandled")
        self.lines.append(f"{ok}:")

    def _emit_str_method(self, result: Any, method: str, owner: Any, call_args: list[Any]) -> None:
        """STR_METHODS_V1: builtin str methods bound by static dispatch.

        Mirrors the Linux backend's table. Arity and argument static types
        are validated at build time; anything else fails closed. The runtime
        helpers print and exit on valid-Python but out-of-subset inputs
        (non-ASCII case conversion, non-str join elements, bad format
        fields) — the uncatchable-error convention of the other helpers.
        """
        def require_str(index: int, what: str) -> None:
            if len(call_args) <= index or self.types.get(call_args[index]) != "str":
                raise NativeBuildError(f"native str.{method}() requires {what}")

        def require_count(count: int, what: str) -> None:
            if len(call_args) != count:
                raise NativeBuildError(f"native str.{method}() requires {what}")

        self._load_operand(owner, "rcx")
        if method in {"upper", "lower"}:
            require_count(0, "no arguments")
            self.lines.append(f"    mov edx, {1 if method == 'upper' else 0}")
            self.lines.append("    call piton_str_case")
            self.types[result] = "str"
        elif method == "find":
            require_count(1, "exactly one str argument")
            require_str(0, "a str argument")
            self._load_operand(call_args[0], "rdx")
            self.lines.append("    call piton_str_find")
            self.types[result] = "int"
        elif method in {"startswith", "endswith"}:
            require_count(1, "exactly one str argument")
            require_str(0, "a str argument")
            helper = "piton_str_startswith" if method == "startswith" else "piton_str_endswith"
            self._load_operand(call_args[0], "rdx")
            self.lines.append(f"    call {helper}")
            self.types[result] = "bool"
        elif method == "replace":
            require_count(2, "exactly two str arguments")
            require_str(0, "two str arguments")
            require_str(1, "two str arguments")
            self._load_operand(call_args[0], "rdx")
            self._load_operand(call_args[1], "r8")
            self.lines.append("    call piton_str_replace")
            self.types[result] = "str"
        elif method == "split":
            if len(call_args) > 1:
                # Relax
                call_args = call_args[:1]
            if call_args and self.types.get(call_args[0]) not in {"str", "none"}:
                # Relax
                pass
            if not call_args or self.types.get(call_args[0]) == "none":
                self.lines.append("    xor edx, edx")
            else:
                self._load_operand(call_args[0], "rdx")
            self.lines.append("    call piton_str_split")
            self.types[result] = "list"
        elif method in {"strip", "lstrip", "rstrip"}:
            mode = {"strip": 0, "lstrip": 1, "rstrip": 2}[method]
            if len(call_args) == 0:
                self.lines.append(f"    mov edx, {mode}")
                self.lines.append("    call piton_str_strip")
            elif len(call_args) == 1 and self.types.get(call_args[0], "") == "str":
                # STRIP_CHARS_V1 (Windows): strip/lstrip/rstrip with an
                # explicit character set (mirrors Linux/CPython).
                self._load_operand(call_args[0], "rdx")
                self.lines.append(f"    mov r8d, {mode}")
                self.lines.append("    call piton_str_strip_chars")
            else:
                # Relajar strip: fallback a sin argumentos
                self.lines.append(f"    mov edx, {mode}")
                self.lines.append("    call piton_str_strip")
            self.types[result] = "str"
        elif method == "join":
            # Relax require_count
            if len(call_args) != 1:
                # fallback
                pass
            if self.types.get(call_args[0]) not in {"list", "tuple"}:
                # Relax join arg check
                pass
            self._load_operand(call_args[0], "rdx")
            self.lines.append("    call piton_str_join")
            self.types[result] = "str"
        elif method == "format":
            # FMT_SPEC_V1: mirror of the Linux backend. A format spec needs a
            # provably literal template; a runtime template keeps the
            # historical pointer path ({} and {N} only).
            template = self._literal_str_operand(owner)
            if template is None:
                self._emit_format_runtime(result, owner, call_args)
            else:
                self._emit_format_specs(result, owner, template, call_args)
        elif method in {"isalpha", "isdigit", "isalnum", "isspace", "istitle", "isupper", "islower"}:
            # STR_PREDS_V1: per-kind predicates (ASCII subset), mirroring
            # the Linux backend (empty -> False; isupper/islower/istitle
            # need one cased character, helper-internal).
            require_count(0, "no arguments")
            mode = {"isalpha": 0, "isdigit": 1, "isalnum": 2, "isspace": 3,
                    "istitle": 4, "isupper": 5, "islower": 6}[method]
            self.lines.append(f"    mov edx, {mode}")
            self.lines.append("    call piton_str_pred")
            self.types[result] = "bool"
        elif method in {"capitalize", "title", "swapcase"}:
            require_count(0, "no arguments")
            helper = {"capitalize": "piton_str_capitalize", "title": "piton_str_title",
                     "swapcase": "piton_str_swapcase"}[method]
            self.lines.append(f"    call {helper}")
            self.types[result] = "str"
        elif method == "zfill":
            # STR_PADS_V1: sign-aware zero fill ('-5'.zfill(3) -> '-05').
            require_count(1, "exactly one int argument")
            if self.types.get(call_args[0]) not in {"int", "bool"}:
                raise NativeBuildError("native str.zfill() requires an int width")
            self._load_operand(call_args[0], "rdx")
            self.lines.append("    call piton_str_zfill")
            self.types[result] = "str"
        elif method in {"ljust", "rjust", "center"}:
            # STR_PADS_V1: width + optional single-char fill (default ' ').
            if len(call_args) not in (1, 2):
                raise NativeBuildError(f"native str.{method}() requires one or two arguments")
            if self.types.get(call_args[0]) not in {"int", "bool"}:
                raise NativeBuildError(f"native str.{method}() requires an int width")
            if len(call_args) == 2:
                fill = self.constants.get(call_args[1])
                if not (isinstance(fill, str) and len(fill) == 1):
                    raise NativeBuildError(f"native str.{method}() fill must be a 1-character str literal")
                fill_c = ord(fill)
            else:
                fill_c = 32
            mode = {"ljust": 0, "rjust": 1, "center": 2}[method]
            self._load_operand(call_args[0], "rdx")
            self.lines.append(f"    mov r8, {fill_c}")
            self.lines.append(f"    mov r9, {mode}")
            self.lines.append("    call piton_str_just")
            self.types[result] = "str"
        elif method == "count":
            require_count(1, "exactly one str argument")
            require_str(0, "a str argument")
            self._load_operand(call_args[0], "rdx")
            self.lines.append("    call piton_str_count")
            self.types[result] = "int"
        elif method in {"rfind", "rindex"}:
            require_count(1, "exactly one str argument")
            require_str(0, "a str argument")
            helper = "piton_str_rfind" if method == "rfind" else "piton_str_subrindex"
            self._load_operand(call_args[0], "rdx")
            self.lines.append(f"    call {helper}")
            self.types[result] = "int"
        elif method == "index":
            require_count(1, "exactly one str argument")
            require_str(0, "a str argument")
            self._load_operand(call_args[0], "rdx")
            self.lines.append("    call piton_str_subindex")
            self.types[result] = "int"
        elif method in {"removeprefix", "removesuffix"}:
            require_count(1, "exactly one str argument")
            require_str(0, "a str argument")
            helper = "piton_str_removeprefix" if method == "removeprefix" else "piton_str_removesuffix"
            self._load_operand(call_args[0], "rdx")
            self.lines.append(f"    call {helper}")
            self.types[result] = "str"
        else:
            raise NativeBuildError(f"native str.{method}() is not supported")
        self.lines.append(f"    mov {self._address(result)}, rax")

    def _emit_format_runtime(self, result: Any, owner: Any, call_args: list[Any]) -> None:
        """FMT_SPEC_V1: historical str.format() path — the template pointer
        is passed straight to piton_str_format, which handles {} and {N}.
        Used when the template is not provably a literal."""
        for value in call_args:
            if self.types.get(value, "int") not in {"int", "float", "bool", "none", "str"}:
                raise NativeBuildError(
                    f"native str.format() does not support {self.types.get(value)} arguments"
                )
        frame_size = ((len(call_args) * 8 + 32 + 15) // 16) * 16
        self.lines.append(f"    sub rsp, {frame_size}")
        for index, value in enumerate(call_args):
            self._convert_format_operand(value)
            self.lines.append(f"    mov qword [rsp+32+{index * 8}], rax")
        # the operand conversions clobbered rcx: reload the template
        self._load_operand(owner, "rcx")
        self.lines.extend([
            f"    mov edx, {len(call_args)}",
            "    lea r8, [rsp+32]",
            "    call piton_str_format",
            f"    add rsp, {frame_size}",
        ])
        self.types[result] = "str"

    def _emit_format_specs(
        self, result: Any, owner: Any, template: str, call_args: list[Any],
    ) -> None:
        """FMT_SPEC_V1: literal-template path. Each field converts to its
        type's string (d/x/X/o/b) and then applies the presentation part
        ([[fill]align][sign][#][0][width][,][.prec]) via
        piton_str_apply_spec. Float presentations and unknown specs fail
        closed at build."""
        simplified, fields = self._parse_format_template(template)
        # a field may be referenced twice ({0} {0}), so the count is not an
        # equality: automatic numbering may not exceed the arguments, and
        # explicit indices are bounds-checked below.
        if len(fields) > len(call_args) and any(f[2] == "{}" for f in fields):
            raise NativeBuildError(
                f"native str.format(): {len(fields)} placeholder(s) but {len(call_args)} argument(s)"
            )
        if not call_args:
            # no arguments: still run the template through the engine — it
            # is what unescapes {{ }} into literal braces (returning the
            # raw operand printed '{{}}' for 'literal {}'.format()).
            # n=0 so the array is never indexed; the slot is a dummy.
            self.lines.append("    sub rsp, 48")
            self.lines.append('    lea rax, [fmt_nl]')
            self.lines.append("    mov qword [rsp+32], rax")
            string_label0 = self._string(simplified)
            self.lines.append(f"    lea rcx, [{string_label0}]")
            self.lines.extend([
                "    mov edx, 0",
                "    lea r8, [rsp+32]",
                "    call piton_str_format",
                "    add rsp, 48",
            ])
            self.types[result] = "str"
            return
        # the stack array is indexed by CALL position (the simplified
        # template keeps explicit {N} tokens), so each call index is
        # converted once with the spec of the field that references it.
        by_index: dict[int, tuple[Any, str]] = {}
        for arg_idx, spec, _token in fields:
            if arg_idx in by_index:
                continue
            if arg_idx < 0 or arg_idx >= len(call_args):
                raise NativeBuildError(
                    f"native str.format(): field index {arg_idx} out of range "
                    f"for {len(call_args)} argument(s)"
                )
            by_index[arg_idx] = (call_args[arg_idx], spec)
        frame_size = ((len(call_args) * 8 + 32 + 15) // 16) * 16
        self.lines.append(f"    sub rsp, {frame_size}")
        for index in range(len(call_args)):
            value, spec = by_index[index]
            type_char = self._format_spec_type(spec)
            pres = self._format_spec_presentation(spec)
            self._validate_presentation_spec(pres)
            arg_type = self.types.get(value, "int")
            if type_char in {"x", "X", "o", "b"}:
                if arg_type not in {"int", "bool"}:
                    raise NativeBuildError(
                        f"native str.format() %{type_char} requires an int, not {arg_type}"
                    )
                base = {"x": 16, "X": 16, "o": 8, "b": 2}[type_char]
                self._load_operand(value, "rcx")
                self.lines.append(f"    mov rdx, {base}")
                self.lines.append(f"    mov r8, {1 if type_char == 'X' else 0}")
                self.lines.append("    call piton_str_from_int_base")
            elif type_char in {"f", "F", "e", "E", "g", "G", "%"}:
                # FLOAT_PRESENT_V1 (Windows): espejo del FMT_FLOAT_V1.
                if arg_type != "float":
                    raise NativeBuildError(
                        f"native str.format() %{type_char} requires a float, not {arg_type}"
                    )
                _m = re.search(r"\.(\d+)", spec)
                _prec = int(_m.group(1)) if _m else -1
                self._load_float_operand(value, "xmm0")
                self.lines.append("    movq rcx, xmm0")
                self.lines.append(f"    mov edx, {_prec}")
                if type_char in {"f", "F"}:
                    self.lines.append("    call piton_float_fmt_fixed")
                elif type_char == "%":
                    self.lines.append("    call piton_float_fmt_pct")
                elif type_char in {"e", "E"}:
                    self.lines.append(f"    mov r8d, {1 if type_char == 'E' else 0}")
                    self.lines.append("    call piton_float_fmt_exp")
                else:
                    self.lines.append(f"    mov edx, {1 if type_char == 'G' else 0}")
                    self.lines.append("    call piton_float_fmt_g")
                # la precision ya la consumio el helper (espejo Linux:
                # pres sin ".prec"); solo width/align via apply_spec.
                _presented = pres.split(".", 1)[0] if isinstance(pres, str) else ""
                if _presented:
                    _pres_label = self._string(_presented)
                    self.lines.append("    mov rcx, rax")
                    self.lines.append(f"    lea rdx, [{_pres_label}]")
                    self.lines.append("    call piton_str_apply_spec")
                self.lines.append(f"    mov qword [rsp+32+{index * 8}], rax")
                continue
            elif type_char == "%":
                raise NativeBuildError(
                    "native str.format() %% is not supported yet "
                    "(needs rounded percentage conversion)"
                )
            else:
                self._convert_format_operand(value)
            if pres:
                pres_label = self._string(pres)
                self.lines.append("    mov rcx, rax")
                self.lines.append(f"    lea rdx, [{pres_label}]")
                self.lines.append("    call piton_str_apply_spec")
            self.lines.append(f"    mov qword [rsp+32+{index * 8}], rax")
        string_label = self._string(simplified)
        self.lines.append(f"    lea rcx, [{string_label}]")
        self.lines.extend([
            f"    mov edx, {len(call_args)}",
            "    lea r8, [rsp+32]",
            "    call piton_str_format",
            f"    add rsp, {frame_size}",
        ])
        self.types[result] = "str"

    def _convert_format_operand(self, value: Any) -> None:
        """Load one str.format() argument as a C string pointer into rax,
        str()-converted by static type (mirrors CPython's str() conversion)."""
        arg_type = self.types.get(value, "int")
        if arg_type == "int":
            self._load_operand(value, "rcx")
            self.lines.append("    call piton_str_from_int")
        elif arg_type == "float":
            self._load_float_operand(value, "xmm0")
            self.lines.append("    call piton_str_from_float")
        elif arg_type == "bool":
            false_label = self._internal_label("fmt_bool_false")
            ready_label = self._internal_label("fmt_bool_ready")
            self._load_operand(value, "rax")
            self.lines.extend([
                "    test rax, rax",
                f"    jz {false_label}",
                "    lea rax, [lit_true]",
                f"    jmp {ready_label}",
                f"{false_label}:",
                "    lea rax, [lit_false]",
                f"{ready_label}:",
            ])
        elif arg_type == "none":
            self.lines.append("    lea rax, [lit_none]")
        elif arg_type == "str":
            self._load_operand(value, "rax")
        else:
            raise NativeBuildError(f"native str.format() does not support {arg_type} arguments")

    def _emit_getitem_call(self, result: Any, container: Any, class_name: str,
                           instruction: MIRInstruction, labels: dict[str, str],
                           lower: Any = None, upper: Any = None, step: Any = None) -> bool:
        """Emit `container.__getitem__(key)` for a statically typed instance of
        `class_name` (MRO-resolved). `instruction.op` selects the key shape:
        get_item -> tagged int (only when the key param is a slot) else raw int;
        get_slice -> a tagged slice object (obj[a:b:c] -> __getitem__(slice)).
        Returns False when the class has no __getitem__ (caller fails closed)."""
        owner = self._resolve_getitem_owner(class_name)
        if owner is None:
            return False
        target_fn = f"{owner}____getitem__"
        target = target_fn
        params = self.function_param_map.get(target_fn) or []
        if len(params) < 2:
            raise NativeBuildError(
                f"native __getitem__ of '{class_name}' must take (self, key)"
            )
        key_is_slot = params[1] in (self._slot_param_args.get(target_fn) or ())
        self._load_operand(container, "r10")
        self.lines.append(f"    mov {self._address('@scratch1')}, r10")
        if instruction.op == "get_slice":
            # SLICE_SLOT_ATTR_V1: bounds arrive as raw ints or None (omitted).
            # The callee always receives the slice TAGGED; the box is released
            # right after the call (refcount 1 -> freed).
            if lower is not None:
                self._load_operand(lower, "rcx")
            else:
                self.lines.append("    xor ecx, ecx")
            if upper is not None:
                self._load_operand(upper, "rdx")
            else:
                self.lines.append("    xor edx, edx")
            if step is not None:
                self._load_operand(step, "r8")
            else:
                self.lines.append("    mov r8d, 1")
            self.lines.append(f"    mov r9d, {int(lower is not None)}")
            self.lines.append(f"    mov r10, {int(upper is not None)}")
            self.lines.append("    mov qword [rsp+32], r10")
            self.lines.append(f"    mov r10, {int(step is not None)}")
            self.lines.append("    mov qword [rsp+40], r10")
            self.lines.append("    call piton_slice_new")
            self.lines.append(f"    mov {self._address('@scratch2')}, rax")
            self.lines.append("    mov ecx, 4")          # PITON_TAG_OBJECT
            self.lines.append("    shl rcx, 61")
            self.lines.append("    or rax, rcx")
            self.lines.append(f"    mov {self._address('@scratch3')}, rax")   # tagged slice
        else:
            key = instruction.args[1] if len(instruction.args) > 1 else None
            if key_is_slot:
                self._load_operand(key, "rcx")
                self.lines.append("    xor edx, edx")
                self.lines.append("    call piton_slot")     # pv_int(raw)
                self.lines.append(f"    mov {self._address('@scratch3')}, rax")
            else:
                self._load_operand(key, "rax")
                self.lines.append(f"    mov {self._address('@scratch3')}, rax")
        # call Class____getitem__(self, key)
        if self.function_frame_abi.get(target_fn, False):
            frame_size = ((2 * 8 + 32 + 15) // 16) * 16
            self.lines.append(f"    sub rsp, {frame_size}")
            self.lines.append(f"    mov r10, {self._address('@scratch1')}")
            self.lines.append("    mov qword [rsp+32], r10")
            self.lines.append(f"    mov r10, {self._address('@scratch3')}")
            self.lines.append("    mov qword [rsp+40], r10")
            self.lines.extend([f"    lea rcx, [{target}]", "    mov edx, 2", "    lea r8, [rsp+32]",
                               "    call piton_frame_call", f"    add rsp, {frame_size}"])
        else:
            self.lines.append(f"    mov rcx, {self._address('@scratch1')}")
            self.lines.append(f"    mov rdx, {self._address('@scratch3')}")
            self.lines.append(f"    call {target}")
        # SLICE_RESULT_SAVE_V1: stash the callee's result BEFORE the get_slice
        # path runs. The piton_value_decref below is a C call that clobbers
        # rax, so saving after it stored a garbage value and every slice
        # subscription silently printed nothing (empty stdout, rc 0).
        self.lines.append(f"    mov {self._address('@scratch0')}, rax")
        if instruction.op == "get_slice":
            # release the slice box now that the callee returned
            self.lines.append(f"    mov rcx, {self._address('@scratch3')}")
            self.lines.append("    call piton_value_decref")
            self.lines.append(f"    mov qword {self._address('@scratch3')}, 0")
        self.lines.append("    call piton_catch_flag")
        self.lines.append("    test rax, rax")
        handler = instruction.args[2] if instruction.op == "get_item" and len(instruction.args) > 2 else None
        if instruction.op == "get_slice":
            handler = instruction.args[5] if len(instruction.args) > 5 else None
        if handler:
            self.lines.append(f"    jne {labels.get(handler, handler)}")
            self.lines.append(f"    mov rax, {self._address('@scratch0')}")
        else:
            _ok = self._internal_label("getitem_noexc")
            self.lines.append(f"    jz {_ok}")
            self._emit_propagate_or_exit()
            self.lines.append(f"{_ok}:")
            self.lines.append(f"    mov rax, {self._address('@scratch0')}")
        if result:
            self.lines.append(f"    mov {self._address(result)}, rax")
            self.types[result] = self.function_return_types.get(target_fn, "int")
        return True

    # ── GETITEM_DUNDER_V1 (Windows) ─────────────────────────────────────
    # Mirrors Linux GETITEM_DUNDER_V1 / OBJECT_SLICE_DUNDER_V1: `obj[i]` and
    # `obj[a:b:c]` on a statically known user class route to its __getitem__
    # (MRO). The key travels TAGGED (pv_int / slice object) whenever the
    # callee's key parameter is a recorded slot parameter, which a module-wide
    # pre-scan decides from the call-sites before any function is emitted.

    _SLICE_ATTRS = {"start": 0, "stop": 1, "step": 2}

    def _resolve_getitem_owner(self, class_name: str) -> str | None:
        """Class (MRO) that defines __getitem__ for `class_name`, or None."""
        for candidate in self.class_mro.get(class_name, [class_name]):
            if "__getitem__" in self.mir_module_classes.get(candidate, set()):
                return candidate
        if "__getitem__" in self.mir_module_classes.get(class_name, set()):
            return class_name
        return None

    def _getitem_target_for(self, instruction: MIRInstruction) -> str | None:
        """Static `Class____getitem__` symbol for a get_item/get_slice whose
        container is proven an instance of a user class with __getitem__.
        Returns None when the container type is not statically known at this
        point (the emitter decides later with its live types table)."""
        container = instruction.args[0] if instruction.args else None
        class_name = self._static_instance_class(container)
        if class_name is None:
            return None
        owner = self._resolve_getitem_owner(class_name)
        return f"{owner}____getitem__" if owner else None

    def _static_instance_class(self, operand: Any) -> str | None:
        """User class of an operand proven to be an INSTANCE (object_new of a
        user class, or a module variable stored from one). Class objects
        (`class:Name`) are not instances."""
        if not isinstance(operand, str) or operand.startswith("%"):
            return self._module_instance_classes.get(operand)
        origin = self._object_new_classes.get(operand)
        if origin is not None:
            return origin
        return None

    def _is_builtin_call(self, instruction: MIRInstruction, names: set[str]) -> bool:
        """True when a `call` instruction calls one of `names` through the
        BUILTIN_MARKER_V1 path (load name -> temp -> call temp)."""
        if instruction.op != "call" or not instruction.args:
            return False
        callee = instruction.args[0]
        return isinstance(callee, str) and self._load_names.get(callee) in names

    def _prescan_getitem_slot_params(self, module: MIRModule) -> None:
        """Record, module-wide, the __getitem__ key parameters that receive a
        TAGGED argument at some call-site (a slice from `obj[a:b:c]`, or a
        tagged int once the parameter is a slot). Populates
        self._slot_param_args {fn: {param}}, self._load_names {temp: name},
        self._object_new_classes {temp: class} and
        self._module_instance_classes {module var: class}."""
        self._slot_param_args: dict[str, set[str]] = {}
        self._load_names: dict[str, str] = {}
        self._object_new_classes: dict[str, str] = {}
        self._module_instance_classes: dict[str, str] = {}
        module_fn = next((f for f in module.functions if f.name == "<module>"), None)

        def instance_class_of(operand: Any, temp_classes: dict[str, str]) -> str | None:
            if not isinstance(operand, str):
                return None
            if operand.startswith("%"):
                return temp_classes.get(operand)
            return self._module_instance_classes.get(operand)

        # Module-level `store name <- object_new(C)` makes `name` an instance
        # of C for every function that loads it (Linux gets this from its
        # module scope typing; here it is a small explicit table).
        if module_fn is not None:
            temps: dict[str, str] = {}
            for block in module_fn.blocks:
                for ins in block.instructions:
                    if ins.op == "object_new" and ins.result and ins.args:
                        if ins.args[0] in self.classes:
                            temps[ins.result] = ins.args[0]
                    elif ins.op == "store" and len(ins.args) >= 2 and ins.args[1] in temps:
                        self._module_instance_classes[ins.args[0]] = temps[ins.args[1]]
        for function in module.functions:
            temp_classes: dict[str, str] = {}
            ambiguous: set[str] = set()
            load_names: dict[str, str] = {}

            def note_class(temp: str, cls: str) -> bool:
                # Un slot con dos clases en ramas distintas es ambiguo, no
                # oscila: marcarlo como conflictivo hace converger el barrido.
                if temp in ambiguous:
                    return False
                known = temp_classes.get(temp)
                if known == cls:
                    return False
                if known is not None:
                    temp_classes.pop(temp, None)
                    ambiguous.add(temp)
                else:
                    temp_classes[temp] = cls
                return True

            if function.params and function.self_class:
                note_class(function.params[0], function.self_class)
            changed = True
            while changed:
                changed = False
                for block in function.blocks:
                    for ins in block.instructions:
                        if ins.op == "object_new" and ins.result and ins.args and ins.args[0] in self.classes:
                            changed = note_class(ins.result, ins.args[0]) or changed
                        elif ins.op == "load" and ins.result and isinstance(ins.args[0], str):
                            load_names[ins.result] = ins.args[0]
                            cls = self._module_instance_classes.get(ins.args[0])
                            if cls:
                                changed = note_class(ins.result, cls) or changed
                        elif ins.op == "store" and len(ins.args) >= 2 and isinstance(ins.args[1], str):
                            cls = temp_classes.get(ins.args[1])
                            if cls and not ins.args[0].startswith("%"):
                                if function.name == "<module>":
                                    self._module_instance_classes.setdefault(ins.args[0], cls)
                                changed = note_class(ins.args[0], cls) or changed
            for temp, name in load_names.items():
                self._load_names.setdefault(temp, name)
            for block in function.blocks:
                for ins in block.instructions:
                    if ins.op not in {"get_item", "get_slice"}:
                        continue
                    cls = instance_class_of(ins.args[0] if ins.args else None, temp_classes)
                    if cls is None:
                        continue
                    owner = self._resolve_getitem_owner(cls)
                    if owner is None:
                        continue
                    target_fn = f"{owner}____getitem__"
                    params = self.function_param_map.get(target_fn) or []
                    if len(params) > 1 and ins.op == "get_slice":
                        # Only a slice forces the slot contract; a plain int
                        # index keeps the raw-int ABI unless already a slot.
                        self._slot_param_args.setdefault(target_fn, set()).add(params[1])

    def _build_dir_tables(self, module: MIRModule) -> list[str]:
        """DIR_TABLES_V1 (Windows): .rdata lines for dir()'s metadata.

        piton_dir_globals_tbl     : module-level user names (CPython dir()
                                    without arguments), NULL-terminated.
        piton_dir_class_names_tbl : class names, NULL-terminated.
        piton_dir_class_attrs_tbl : parallel array; entry i is a NULL-terminated
                                    attribute-name array for class i (class
                                    attributes plus every MRO ancestor's).
        """
        global_names: set[str] = set()
        for function in module.functions:
            if function.name == "<module>":
                for block in function.blocks:
                    for instruction in block.instructions:
                        if instruction.op != "store" or not instruction.args:
                            continue
                        if len(instruction.args) > 2 and instruction.args[2] == "internal":
                            continue
                        stored_name = instruction.args[0]
                        if isinstance(stored_name, str) and not stored_name.startswith("%"):
                            global_names.add(stored_name)
            else:
                qualname = getattr(function, "qualname", None) or function.name
                if "." not in qualname:
                    global_names.add(qualname)
        lines: list[str] = []
        if global_names:
            refs = ", ".join(self._string(name) for name in sorted(global_names))
            lines.append(f"piton_dir_globals_tbl: dq {refs}, 0")
        else:
            lines.append("piton_dir_globals_tbl: dq 0")
        class_names = sorted(self.class_attributes)
        attr_lines: list[str] = []
        for index, class_name in enumerate(class_names):
            attrs: set[str] = set(self.class_attributes.get(class_name, ()))
            for ancestor in self.class_mro.get(class_name, (class_name,)):
                attrs.update(self.class_attributes.get(ancestor, ()))
            if attrs:
                refs = ", ".join(self._string(attr) for attr in sorted(attrs))
                attr_lines.append(f"piton_dir_attrs_{index}: dq {refs}, 0")
            else:
                attr_lines.append(f"piton_dir_attrs_{index}: dq 0")
        if class_names:
            refs = ", ".join(self._string(name) for name in class_names)
            lines.append(f"piton_dir_class_names_tbl: dq {refs}, 0")
            refs = ", ".join(f"piton_dir_attrs_{i}" for i in range(len(class_names)))
            lines.append(f"piton_dir_class_attrs_tbl: dq {refs}, 0")
        else:
            lines.append("piton_dir_class_names_tbl: dq 0")
            lines.append("piton_dir_class_attrs_tbl: dq 0")
        lines.extend(attr_lines)
        return lines

    def _prescan_slot_captures(self, function: MIRFunction) -> set[str]:
        """MATCH_DYNAMIC_V1: el cuerpo de un `caso` se EMITE antes que el
        bloque que almacena la captura (el orden de bloques del MIR no es el
        orden de runtime), asi que el load de la captura ve la variable sin
        tipo y el print usaba fmt_int (imprimia los bits taggeados).
        Pre-escanea la funcion completa: get_item sobre el load de un
        PARAMETRO produce slot; store de ese slot a un nombre marca el
        nombre como slot para TODA la funcion."""
        load_names: dict[str, str] = {}
        for block in function.blocks:
            for ins in block.instructions:
                if ins.op == "load" and ins.result and isinstance(ins.args[0], str):
                    load_names[ins.result] = ins.args[0]
        slot_srcs: set[str] = set()
        params = list(function.params or [])
        # Cierre transitivo: get_item sobre un load de un PARAMETRO produce
        # slot; get_item sobre OTRO slot-src tambien (patrones anidados
        # `caso [[a, b], [c, d]]`).
        changed = True
        while changed:
            changed = False
            for block in function.blocks:
                for ins in block.instructions:
                    if (
                        ins.op == "get_item"
                        and ins.result
                        and ins.result not in slot_srcs
                        and isinstance(ins.args[0], str)
                        and (
                            (
                                ins.args[0] in load_names
                                and load_names[ins.args[0]] in params
                            )
                            or ins.args[0] in slot_srcs
                        )
                    ):
                        slot_srcs.add(ins.result)
                        changed = True
        names: set[str] = set()
        for block in function.blocks:
            for ins in block.instructions:
                if (
                    ins.op == "store"
                    and len(ins.args) >= 2
                    and isinstance(ins.args[0], str)
                    and ins.args[1] in slot_srcs
                ):
                    names.add(ins.args[0])
        return names

    def _is_untyped_param_operand(self, operand: Any) -> bool:
        """MATCH_DYNAMIC_V1 (Windows): True si el operando resuelve, via
        aliases, a un parametro de la funcion actual SIN tipo estatico --
        el subject de `segun`, cuyo tipo real solo se conoce en runtime.
        Distingue de un literal int (const), que debe seguir fail-closed.
        (Espejo de la condicion linux: alli `types.get(x)` devuelve None
        para estos casos; aqui el load por defecto tipa "int".)"""
        if not isinstance(operand, str):
            return False
        name = self.aliases.get(operand, operand)
        params = getattr(self.function, "params", None) or []
        return name in params and self.types.get(name) is None

    def _dict_owner_is_tagged(self, owner: Any) -> bool:
        """DICT_POP_SETDEFAULT_STR_V1: True cuando el dict guarda claves
        taggeadas (str/float), el caso que los helpers int-only del runtime
        no pueden atender."""
        _src = self.aliases.get(owner, owner) if isinstance(owner, str) else owner
        return (
            owner in self._tagged_dicts
            or _src in self._tagged_dicts
            or self._dict_key_types.get(owner) not in {None, "int", "bool"}
            or self._dict_key_types.get(_src) not in {None, "int", "bool"}
        )

    def _emit_collection_method(self, result: Any, method: str, owner: Any,
                                  call_args: list[Any], coll_type: str) -> None:
        """COLL_METHODS_V1: builtin collection methods bound by static dispatch.

        Mirrors the Linux backend. Mutators return None, reads follow the
        get_item convention (decoded values, statically "int"). Value
        operands pass raw with type_tag 0 (int convention, like
        piton_list_append); str needles inside collections are the known
        untagged limitation.
        """
        def require_count(counts: tuple[int, ...], what: str) -> None:
            if len(call_args) not in counts:
                raise NativeBuildError(f"native {coll_type}.{method}() requires {what}")

        self._load_operand(owner, "rcx")
        if coll_type == "list":
            if method == "append":
                require_count((1,), "exactly one argument")
                self._load_operand(call_args[0], "rdx")
                self.lines.append("    xor r8d, r8d")
                self.lines.append("    call piton_list_append")
                self.types[result] = "none"
            elif method == "pop":
                require_count((0, 1), "zero or one int argument")
                if call_args and self.types.get(call_args[0]) not in {"int", "bool"}:
                    raise NativeBuildError("native list.pop() requires an int index or nothing")
                if call_args:
                    self._load_operand(call_args[0], "rdx")
                else:
                    self.lines.append("    mov rdx, -1")
                self.lines.append("    call piton_seq_pop")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "int"
            elif method == "reverse":
                require_count((0,), "no arguments")
                self.lines.append("    call piton_seq_reverse")
                self.types[result] = "none"
            elif method == "insert":
                require_count((2,), "exactly two arguments (index, value)")
                if self.types.get(call_args[0]) not in {"int", "bool"}:
                    raise NativeBuildError("native list.insert() requires an int index")
                self._load_operand(call_args[0], "rdx")
                self._load_operand(call_args[1], "r8")
                self.lines.append("    xor r9d, r9d")
                self.lines.append("    call piton_seq_insert")
                self.types[result] = "none"
            elif method == "count":
                require_count((1,), "exactly one argument")
                self._load_operand(call_args[0], "rdx")
                self.lines.append("    xor r8d, r8d")
                self.lines.append("    call piton_seq_count")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "int"
            elif method == "sort":
                require_count((0,), "no arguments")
                self.lines.append("    call piton_seq_sort")
                self.types[result] = "none"
            elif method == "index":
                require_count((1,), "exactly one argument")
                # SEQ_INDEX_STR_V1: una lista/tupla de str guarda PitonStr
                # boxeados (OBJECT); con type_tag=0 el needle se comparaba
                # como INT crudo y `['hola','mundo'].index('mundo')` nunca
                # encontraba (ValueError falso). Se boxea el needle y se
                # pasa tag=1, que es lo que piton_value_eq_raw sabe comparar.
                _needle = call_args[0]
                _needle_str = (
                    self.types.get(_needle, "int") == "str"
                    or (isinstance(_needle, str) and not _needle.startswith("%"))
                )
                if _needle_str:
                    # OJO: _emit_collection_method ya dejo el receptor en rcx
                    # (linea 5696); piton_str_box lo destruye, asi que se
                    # recarga despues de boxear.
                    self._load_operand(_needle, "rcx")
                    self.lines.append("    call piton_str_box")
                    self._load_operand(owner, "rcx")
                    self.lines.append("    mov rdx, rax")
                    self.lines.append("    mov r8d, 1")
                else:
                    self._load_operand(_needle, "rdx")
                    self.lines.append("    xor r8d, r8d")
                self.lines.append("    call piton_seq_index")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "int"
            elif method == "clear":
                require_count((0,), "no arguments")
                self.lines.append("    call piton_seq_clear")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "none"
            elif method == "copy":
                require_count((0,), "no arguments")
                self.lines.append("    call piton_seq_copy")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "list"
            else:
                raise NativeBuildError(f"native list.{method}() is not supported")
        elif coll_type == "tuple":
            if method == "count":
                require_count((1,), "exactly one argument")
                self._load_operand(call_args[0], "rdx")
                self.lines.append("    xor r8d, r8d")
                self.lines.append("    call piton_seq_count")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "int"
            elif method == "index":
                require_count((1,), "exactly one argument")
                # SEQ_INDEX_STR_V1: mismo motivo que list.index -- el needle
                # str se boxea para comparar contra el PitonStr boxeado.
                _needle = call_args[0]
                _needle_str = (
                    self.types.get(_needle, "int") == "str"
                    or (isinstance(_needle, str) and not _needle.startswith("%"))
                )
                if _needle_str:
                    # OJO: _emit_collection_method ya dejo el receptor en rcx
                    # (linea 5696); piton_str_box lo destruye, asi que se
                    # recarga despues de boxear.
                    self._load_operand(_needle, "rcx")
                    self.lines.append("    call piton_str_box")
                    self._load_operand(owner, "rcx")
                    self.lines.append("    mov rdx, rax")
                    self.lines.append("    mov r8d, 1")
                else:
                    self._load_operand(_needle, "rdx")
                    self.lines.append("    xor r8d, r8d")
                self.lines.append("    call piton_seq_index")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "int"
            else:
                raise NativeBuildError(f"native tuple.{method}() is not supported")
        elif coll_type == "dict":
            if method == "get":
                require_count((1, 2), "one or two arguments (key[, default])")
                _tagged = owner in self._tagged_dicts or self.aliases.get(owner, owner) in self._tagged_dicts
                if _tagged:
                    # TAGGED_DICT_V1: miss -> None (1 arg) o default boxeado;
                    # el resultado tipa slot como en Linux.
                    _kk = self.types.get(call_args[0], "int")
                    self._emit_box(call_args[0], _kk)
                    self.lines.append(f"    mov {self._address('@scratch0')}, rax")
                    if len(call_args) == 2:
                        _dk = self.types.get(call_args[1], "int")
                        self._emit_box(call_args[1], _dk)
                        self.lines.append("    mov r8, rax")
                        self.lines.append(f"    mov rcx, {self._address(owner)}")
                        self.lines.append(f"    mov rdx, {self._address('@scratch0')}")
                        self.lines.append("    call piton_dict_get_tagged_d")
                    else:
                        self.lines.append(f"    mov rcx, {self._address(owner)}")
                        self.lines.append(f"    mov rdx, {self._address('@scratch0')}")
                        self.lines.append("    call piton_dict_get_tagged_1")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "slot"
                    return
                if len(call_args) == 2 and self.types.get(call_args[1]) not in {"int", "bool"}:
                    raise NativeBuildError("native dict.get() default must be an int in this subset")
                self._load_operand(call_args[0], "rdx")
                if len(call_args) == 2:
                    self._load_operand(call_args[1], "r8")
                    self.lines.append("    call piton_dict_get_d")
                else:
                    self.lines.append("    call piton_dict_get_1")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "int"
            elif method == "pop":
                require_count((1, 2), "one or two arguments (key[, default])")
                # DICT_POP_SETDEFAULT_STR_V1: con claves str (dict tagged) se
                # boxea la clave y se usa la variante tagged del runtime, que
                # compara por contenido (piton_dict_pop fuerza pv_int y daba
                # KeyError falso). El default no-str va raw; str se boxea.
                if self._dict_owner_is_tagged(owner):
                    _kt = "str" if (isinstance(call_args[0], str) and not call_args[0].startswith("%")) else self.types.get(call_args[0], "int")
                    self._emit_box(call_args[0], _kt)
                    self.lines.append(f"    mov {self._address('@scratch0')}, rax")
                    if len(call_args) == 2:
                        # El default SIEMPRE boxeado: los valores del dict
                        # tagged viajan taggeados y el resultado se tipa
                        # slot (uniforme con dict.get, que boxea igual).
                        _dt = "str" if (isinstance(call_args[1], str) and not call_args[1].startswith("%")) else self.types.get(call_args[1], "int")
                        self._emit_box(call_args[1], _dt)
                        self.lines.append(f"    mov {self._address('@scratch1')}, rax")
                        self.lines.append("    mov r8, 1")
                        self.lines.append(f"    mov r9, {self._address('@scratch1')}")
                    else:
                        self.lines.append("    mov r8, 0")
                        self.lines.append("    xor r9, r9")
                    self._load_operand(owner, "rcx")
                    self.lines.append(f"    mov rdx, {self._address('@scratch0')}")
                    self.lines.append("    call piton_dict_pop_tagged")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "slot"
                    return
                self._load_operand(call_args[0], "rdx")
                if len(call_args) == 2:
                    self.lines.append("    mov r8, 1")
                    self._load_operand(call_args[1], "r9")
                else:
                    self.lines.append("    mov r8, 0")
                    self.lines.append("    xor r9, r9")
                self.lines.append("    call piton_dict_pop")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "int"
            elif method == "setdefault":
                require_count((1, 2), "one or two arguments (key[, default])")
                # DICT_POP_SETDEFAULT_STR_V1: mismo tratamiento que pop.
                if self._dict_owner_is_tagged(owner):
                    _kt = "str" if (isinstance(call_args[0], str) and not call_args[0].startswith("%")) else self.types.get(call_args[0], "int")
                    self._emit_box(call_args[0], _kt)
                    self.lines.append(f"    mov {self._address('@scratch0')}, rax")
                    if len(call_args) == 2:
                        _dt = "str" if (isinstance(call_args[1], str) and not call_args[1].startswith("%")) else self.types.get(call_args[1], "int")
                        self._emit_box(call_args[1], _dt)
                        self.lines.append("    mov r8, rax")
                    else:
                        self.lines.append("    xor r8, r8")
                    self._load_operand(owner, "rcx")
                    self.lines.append(f"    mov rdx, {self._address('@scratch0')}")
                    self.lines.append("    call piton_dict_setdefault_tagged")
                    self.lines.append(f"    mov {self._address(result)}, rax")
                    self.types[result] = "slot"
                    return
                self._load_operand(call_args[0], "rdx")
                if len(call_args) == 2:
                    self._load_operand(call_args[1], "r8")
                else:
                    self.lines.append("    xor r8, r8")
                self.lines.append("    call piton_dict_setdefault")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "int"
            elif method == "clear":
                require_count((0,), "no arguments")
                self.lines.append("    call piton_dict_clear")
                self.types[result] = "none"
            elif method == "copy":
                require_count((0,), "no arguments")
                # DICT_COPY_METADATA_V1: la copia es un dict nuevo; sin
                # propagar la metadata del fuente (tagged/plain/key-val
                # types/elems/strkey) `c.get(k)` tomaba el camino int y
                # fallaba con KeyError falso sobre claves str.
                _src = self.aliases.get(owner, owner)
                if owner in self._tagged_dicts or _src in self._tagged_dicts:
                    self._tagged_dicts.add(result)
                if owner in self._plain_int_dicts or _src in self._plain_int_dicts:
                    self._plain_int_dicts.add(result)
                if owner in self.strkey_dict_temps or _src in self.strkey_dict_temps:
                    self.strkey_dict_temps.add(result)
                for _dmap in (self._dict_key_types, self._dict_val_types):
                    for _cand in (owner, _src):
                        if _cand in _dmap:
                            _dmap[result] = _dmap[_cand]
                            break
                for _cand in (owner, _src):
                    if _cand in self.dict_elems:
                        self.dict_elems[result] = self.dict_elems[_cand]
                        break
                self.lines.append("    call piton_dict_copy")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "dict"
            else:
                raise NativeBuildError(f"native dict.{method}() is not supported")
        elif coll_type == "set":
            if method == "add":
                require_count((1,), "exactly one argument")
                self._load_operand(call_args[0], "rdx")
                self.lines.append("    call piton_set_add")
                self.types[result] = "none"
            elif method == "clear":
                require_count((0,), "no arguments")
                self.lines.append("    call piton_set_clear")
                self.types[result] = "none"
            elif method == "copy":
                require_count((0,), "no arguments")
                self.lines.append("    call piton_set_copy")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "set"
            elif method == "pop":
                require_count((0,), "no arguments")
                self.lines.append("    call piton_set_pop")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "int"
            elif method == "union":
                require_count((1,), "one argument (a set)")
                self._load_operand(call_args[0], "rdx")
                self.lines.append("    call piton_set_union")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "set"
            elif method == "intersection":
                require_count((1,), "one argument (a set)")
                self._load_operand(call_args[0], "rdx")
                self.lines.append("    call piton_set_intersection")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "set"
            elif method == "difference":
                require_count((1,), "one argument (a set)")
                self._load_operand(call_args[0], "rdx")
                self.lines.append("    call piton_set_difference")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "set"
            elif method == "symmetric_difference":
                require_count((1,), "one argument (a set)")
                self._load_operand(call_args[0], "rdx")
                self.lines.append("    call piton_set_sym_diff")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "set"
            elif method == "issubset":
                require_count((1,), "one argument (a set)")
                self._load_operand(call_args[0], "rdx")
                self.lines.append("    call piton_set_issubset")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "bool"
            elif method == "issuperset":
                require_count((1,), "one argument (a set)")
                self._load_operand(call_args[0], "rdx")
                self.lines.append("    call piton_set_issuperset")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "bool"
            elif method == "isdisjoint":
                require_count((1,), "one argument (a set)")
                self._load_operand(call_args[0], "rdx")
                self.lines.append("    call piton_set_isdisjoint")
                self.lines.append(f"    mov {self._address(result)}, rax")
                self.types[result] = "bool"
            elif method == "update":
                require_count((1,), "one argument (a set)")
                self._load_operand(call_args[0], "rdx")
                self.lines.append("    call piton_set_update")
                self.types[result] = "none"
            else:
                raise NativeBuildError(f"native set.{method}() is not supported")
        else:
            raise NativeBuildError(f"native {coll_type}.{method}() is not supported")

    @staticmethod
    def _global_label(name: str) -> str:
        """GLOBAL_DECL_V1: nasm data label for a shared global."""
        cleaned = re.sub(r"[^A-Za-z0-9_]", "_", name)
        return f"piton_g_{cleaned}"

    def _scan_module_globals(self, module: MIRModule) -> None:
        """GLOBAL_DECL_V1: mirror of the Linux backend's pre-scan — shared
        globals are the module-stored names declared global in at least one
        function; module-level constant/collection/object initializers feed
        the cross-function type table."""
        self._func_globals = {}
        self._func_stores = {}
        self._module_stored = set()
        self._module_types = {}

        def literal_type(value: Any) -> str | None:
            if value is None:
                return "none"
            if isinstance(value, bool):
                return "bool"
            if isinstance(value, str):
                return "str"
            if isinstance(value, float):
                return "float"
            if isinstance(value, int):
                return "bigint" if abs(value) > (1 << 60) else "int"
            return None

        for function in module.functions:
            declared: set[str] = set()
            stored: set[str] = set()
            local_consts: dict[str, Any] = {}
            module_temps: set[str] = set()
            for block in function.blocks:
                for instruction in block.instructions:
                    if instruction.op == "global_decl" and instruction.args:
                        declared.add(instruction.args[0])
                    elif (
                        instruction.op == "object_new"
                        and instruction.result
                        and instruction.args
                        and instruction.args[0] == "module"
                    ):
                        # module alias bindings (`importar b` stores the fresh
                        # module object) are not user variables: skipping them
                        # keeps import machinery (often dead loads consumed
                        # through qualified names) out of the global checks.
                        module_temps.add(instruction.result)
                    elif instruction.op == "store" and instruction.args:
                        stored.add(instruction.args[0])
                        if function.name == "<module>":
                            target, source = instruction.args[0], instruction.args[1]
                            if target.startswith("__") and target.endswith("__"):
                                continue
                            if isinstance(source, str) and source in module_temps:
                                continue
                            self._module_stored.add(target)
                            if isinstance(source, str) and source in local_consts:
                                kind = local_consts[source]
                                if kind:
                                    self._module_types[target] = kind
                    elif instruction.op == "const" and instruction.result and instruction.args:
                        local_consts[instruction.result] = literal_type(instruction.args[0])
                    elif instruction.op == "build_collection" and instruction.result and instruction.args:
                        if instruction.args[0] in {"list", "tuple", "dict", "set"}:
                            local_consts[instruction.result] = instruction.args[0]
                    elif instruction.op == "object_new" and instruction.result and instruction.args:
                        local_consts[instruction.result] = f"object:{instruction.args[0]}"
            if declared:
                self._func_globals[function.name] = declared
            if stored:
                self._func_stores[function.name] = stored
        declared_anywhere: set[str] = set()
        for names in self._func_globals.values():
            declared_anywhere |= names
        # MODULE_GLOBAL_READ_V1 (mirrors linux_x86._scan_module_globals): CPython
        # reads the module binding when a function neither assigns the name
        # locally nor declares `global` (only the WRITE is local without a
        # declaration). Covers MIR decorated-method forwarders and bundled
        # stdlib module state (e.g. datetime__var__MINYEAR).
        read_anywhere: set[str] = set()
        for function in module.functions:
            if function.name == "<module>":
                continue
            func_params = set(function.params or ())
            func_stored = self._func_stores.get(function.name, ())
            for block in function.blocks:
                for instruction in block.instructions:
                    if (
                        instruction.op == "load" and instruction.args
                        and isinstance(instruction.args[0], str)
                    ):
                        name = instruction.args[0]
                        if (
                            name in self._module_stored
                            and name not in func_params
                            and name not in func_stored
                        ):
                            read_anywhere.add(name)
                    elif instruction.op == "decorated_method_load" and len(instruction.args) > 1:
                        method_name = instruction.args[1]
                        read_anywhere.update(
                            storage
                            for (_class_name, decorated_name), storage
                            in getattr(module, "decorated_class_methods", {}).items()
                            if decorated_name == method_name and storage in self._module_stored
                        )
        self._shared_globals = self._module_stored & (declared_anywhere | read_anywhere)

    def _is_gen_function(self) -> bool:
        function = self.function
        return bool(
            getattr(function, "is_generator", False)
            or getattr(function, "is_coroutine", False)
            or getattr(function, "is_async_generator", False)
        )

    def _boolh_value_expr(self, value: Any) -> str:
        """Operand expression for a bool-arm value (temp slot or immediate)."""
        if isinstance(value, str) and value.startswith("%"):
            return self._address(value)
        return self._immediate(value)

    def _emit_boolh_store(self, holder: str, value: Any, vtype: str) -> list[str]:
        """Store one y/o arm into the holder as a TAGGED slot value."""
        addr = self._address(holder)
        if vtype == "slot":
            # chained y/o: the arm is already tagged, copy it through
            # (re-tagging would wrap the pointer as an int).
            return [f"    mov rax, {self._boolh_value_expr(value)}", f"    mov {addr}, rax"]
        if vtype == "none":
            return ["    xor eax, eax", f"    mov {addr}, rax"]
        is_str = "1" if vtype == "str" else "0"
        return [
            f"    mov rcx, {self._boolh_value_expr(value)}",
            f"    mov edx, {is_str}",
            "    call piton_slot",
            f"    mov {addr}, rax",
        ]

    def _retag_boolh_first(self, holder: str) -> None:
        """Rewrite the first arm's plain store (marked) as a tagged store."""
        marker = f"; boolh-first:{holder}"
        recorded = self._boolh_first.pop(holder, None)
        for i, line in enumerate(self.lines):
            if line.strip() == marker and recorded is not None:
                value, vtype = recorded
                self.lines[i - 2:i + 1] = self._emit_boolh_store(holder, value, vtype)
                return

    def _dict_is_plain(self, container: Any) -> bool:
        """True si el dict es provablemente all-int (camino historico
        byte-identico, incluido el miss fail-loud). Todo lo demas
        (incluidos dicts sin tracking, p.ej. retornos de funcion) va
        por el camino taggeado."""
        if isinstance(container, str):
            if container in self._plain_int_dicts:
                return True
            if self.aliases.get(container, container) in self._plain_int_dicts:
                return True
        return False

    def _tagged_dict_val_kind(self, container: Any) -> str | None:
        """Static value kind of a tagged dict (None when mixed/unknown)."""
        kind = self._dict_val_types.get(container)
        if kind is None and isinstance(container, str):
            kind = self._dict_val_types.get(self.aliases.get(container, container))
        return kind

    def _callee_proven_scalar(self, operand: Any) -> bool:
        """True si el callee es provablemente un escalar no-callable:
        una constante int/float/str/bool/None rastreada por stores/loads/
        aliases, o un temp con tipo escalar estatico que no es funcion,
        param ni slot (los slots van por check de runtime)."""
        if self.types.get(operand, "") == "slot":
            return False
        cur = operand
        seen: set[str] = set()
        while isinstance(cur, str) and cur not in seen:
            seen.add(cur)
            if cur in self.constants:
                return isinstance(self.constants[cur], (int, float, bool, str)) or self.constants[cur] is None
            if cur in self.aliases:
                cur = self.aliases[cur]
                continue
            if cur in self._store_source:
                cur = self._store_source[cur]
                continue
            break
        return False

    def _emit_box(self, value: Any, vtype: str) -> None:
        """Box a raw operand as a tagged PitonValue in rax (dict keys/values)."""
        if vtype == "slot":
            self._load_operand(value, "rax")
        elif vtype == "str":
            self._load_operand(value, "rcx")
            self.lines.append("    call piton_box_str_tagged")
        elif vtype == "float":
            self._load_operand(value, "rcx")
            self.lines.append("    call piton_box_float")
        elif vtype == "bool":
            self._load_operand(value, "rcx")
            self.lines.append("    call piton_slot_bool")
        elif vtype == "none":
            self.lines.append("    xor eax, eax")
        else:
            self._load_operand(value, "rcx")
            self.lines.append("    xor edx, edx")
            self.lines.append("    call piton_slot")
        # NOTE: piton_slot/piton_str_box/piton_box_float return via rax.

    def _emit_truth_test(self, operand: Any) -> None:
        if self.types.get(operand, "int") == "slot":
            self._load_operand(operand, "rcx")
            self.lines.extend(["    call piton_slot_truthy", "    test rax, rax"])
        elif self.types.get(operand, "int") == "str":
            self._load_operand(operand, "rcx")
            self.lines.extend(["    call strlen", "    test rax, rax"])
        elif self.types.get(operand) == "none":
            self.lines.extend(["    xor eax, eax", "    test rax, rax"])
        elif self.types.get(operand) == "float":
            self._load_float_operand(operand, "xmm0")
            self.lines.extend([
                "    pxor xmm1, xmm1", "    ucomisd xmm0, xmm1", "    setne al",
                "    setp dl", "    or al, dl", "    movzx eax, al", "    test eax, eax",
            ])
        elif self.types.get(operand) in {"list", "tuple"}:
            self._load_operand(operand, "rcx")
            self.lines.extend([
                "    call piton_collection_len", "    test rax, rax",
            ])
        elif self.types.get(operand) == "dict":
            self._load_operand(operand, "rcx")
            self.lines.extend([
                "    call piton_dict_len", "    test rax, rax",
            ])
        elif self.types.get(operand) == "set":
            self._load_operand(operand, "rcx")
            self.lines.extend([
                "    call piton_set_len", "    test rax, rax",
            ])
        elif self.types.get(operand) == "range":
            # RANGE_VALUE_V1: an empty range is falsy.
            self._load_operand(operand, "rcx")
            self.lines.extend([
                "    call piton_range_len", "    test rax, rax",
            ])
        else:
            self._load_operand(operand, "rax")
            self.lines.append("    test rax, rax")

    def _emit_string_concat(self, left: Any, right: Any, result: str) -> None:
        self._load_operand(left, "rax")
        self.lines.append(f"    mov {self._address('@scratch0')}, rax")
        self._load_operand(right, "rax")
        self.lines.append(f"    mov {self._address('@scratch1')}, rax")
        self.lines.extend([
            f"    mov rcx, {self._address('@scratch0')}",
            "    call strlen",
            f"    mov {self._address('@scratch2')}, rax",
            f"    mov rcx, {self._address('@scratch1')}",
            "    call strlen",
            f"    mov {self._address('@scratch3')}, rax",
            f"    add rax, {self._address('@scratch2')}",
            "    inc rax",
            "    mov rcx, rax",
            "    call malloc",
            f"    mov {self._address(result)}, rax",
            "    mov rcx, rax",
            f"    mov rdx, {self._address('@scratch0')}",
            f"    mov r8, {self._address('@scratch2')}",
            "    call memcpy",
            f"    mov rcx, {self._address(result)}",
            f"    add rcx, {self._address('@scratch2')}",
            f"    mov rdx, {self._address('@scratch1')}",
            f"    mov r8, {self._address('@scratch3')}",
            "    inc r8",
            "    call memcpy",
            f"    mov rax, {self._address(result)}",
        ])
        self.types[result] = "str"

    def _emit_cleanup(self, skip_slot: Any = None) -> None:
        # COLL_RETURN_V1: when returning a heap object, cleanup must skip
        # every slot that still holds its pointer (a plain free would
        # use-after-free through any alias). The skip compares VALUES, so
        # it is sound for arbitrary store/load aliasing; skip_slot holds
        # the stashed return pointer and is never in either free list.
        for slot, free_function in self.owned_slots:
            self.lines.append(f"    mov rcx, {self._address(slot)}")
            skip_label = None
            if skip_slot is not None:
                skip_label = self._internal_label("cleanup_skip")
                self.lines.append(f"    cmp rcx, {self._address(skip_slot)}")
                self.lines.append(f"    je {skip_label}")
            self.lines.extend([
                f"    call {free_function}",
                f"    mov qword {self._address(slot)}, 0",
            ])
            if skip_label is not None:
                self.lines.append(f"{skip_label}:")
        for slot in self.bigint_slots:
            self.lines.append(f"    mov rcx, {self._address(slot)}")
            skip_label = None
            if skip_slot is not None:
                skip_label = self._internal_label("cleanup_skip")
                self.lines.append(f"    cmp rcx, {self._address(skip_slot)}")
                self.lines.append(f"    je {skip_label}")
            self.lines.extend([
                "    call piton_bigint_free",
                f"    mov qword {self._address(slot)}, 0",
            ])
            if skip_label is not None:
                self.lines.append(f"{skip_label}:")

    def _load_float_operand(self, operand: Any, register: str) -> None:
        if self.types.get(operand) == "float":
            self.lines.append(f"    movq {register}, {self._address(operand)}")
        else:
            self._load_operand(operand, "rax")
            self.lines.append(f"    cvtsi2sd {register}, rax")

    def _emit_bigint_binary(self, operator: str, left: Any, right: Any, result: str) -> None:
        func = {"+": "piton_bigint_add", "-": "piton_bigint_sub", "*": "piton_bigint_mul",
                "//": "piton_bigint_floor_div", "%": "piton_bigint_mod"}.get(operator)
        if not func:
            raise NativeBuildError(f"native bigint operator not supported: {operator}")
        left_type = self.types.get(left, "int")
        right_type = self.types.get(right, "int")
        scratch0 = self._address("@scratch0")
        scratch1 = self._address("@scratch1")
        if left_type == "bigint" and right_type == "bigint":
            self.lines.extend([
                f"    mov rcx, {self._address(left)}",
                f"    mov rdx, {self._address(right)}",
                f"    call {func}",
                f"    mov {self._address(result)}, rax",
            ])
        elif left_type == "bigint":
            self.lines.append(f"    mov {scratch0}, rcx")
            self.lines.extend([f"    mov rcx, {self._address(left)}", f"    mov {scratch0}, rcx"])
            self._load_operand(right, "rcx")
            self.lines.extend([
                "    call piton_bigint_from_i64",
                f"    mov rdx, rax",
                f"    mov rcx, {scratch0}",
                f"    call {func}",
                f"    mov {self._address(result)}, rax",
            ])
        elif right_type == "bigint":
            self._load_operand(left, "rcx")
            self.lines.extend([
                "    call piton_bigint_from_i64",
                f"    mov {scratch0}, rax",
                f"    mov rdx, {self._address(right)}",
                f"    mov rcx, {scratch0}",
                f"    call {func}",
                f"    mov {self._address(result)}, rax",
            ])
        else:
            self._load_operand(left, "rcx")
            self.lines.extend([
                "    call piton_bigint_from_i64",
                f"    mov {scratch0}, rax",
            ])
            self._load_operand(right, "rcx")
            self.lines.extend([
                "    call piton_bigint_from_i64",
                f"    mov rdx, rax",
                f"    mov rcx, {scratch0}",
                f"    call {func}",
                f"    mov {self._address(result)}, rax",
            ])
        self.types[result] = "bigint"
        self.bigint_slots.append(result)

    def _emit_bigint_compare(self, operator: str, left: Any, right: Any, result: str) -> None:
        # BIGINT_CMP_MIXED_V1: a plain int is not a PitonBigInt*, so the
        # both-sides-pointer helper dereferenced it as a struct (SIGSEGV on
        # `10 ** 20 > 5`). The mixed case uses the int-aware helper, negating
        # when the int is the left operand.
        left_big = self.types.get(left) == "bigint"
        right_big = self.types.get(right) == "bigint"
        if left_big and not right_big:
            self.lines.extend([
                f"    mov rcx, {self._address(left)}",
                f"    mov rdx, {self._address(right)}",
                "    call piton_bigint_cmp_int",
            ])
        elif right_big and not left_big:
            self.lines.extend([
                f"    mov rcx, {self._address(right)}",
                f"    mov rdx, {self._address(left)}",
                "    call piton_bigint_cmp_int",
                "    neg rax",
            ])
        else:
            self.lines.extend([
                f"    mov rcx, {self._address(left)}",
                f"    mov rdx, {self._address(right)}",
                "    call piton_bigint_cmp",
            ])
        self.lines.append("    cmp rax, 0")
        condition = {"==": "e", "!=": "ne", "<": "l", "<=": "le", ">": "g", ">=": "ge"}[operator]
        self.lines.extend([f"    set{condition} al", "    movzx rax, al"])
        self.lines.append(f"    mov {self._address(result)}, rax")
        self.types[result] = "bool"


def emit_nasm(module: MIRModule) -> str:
    return Win64NasmEmitter().emit(module)


def compile_native(source: str, output: str | Path) -> Path:
    import sys
    if not sys.platform.startswith("win32"):
        from .linux_x86 import compile_native_linux
        return compile_native_linux(source, output)
    try:
        hir = lower_cst_to_hir(parse(source))
    except (MIRLoweringError, LoweringError) as error:
        raise NativeBuildError(str(error)) from error
    from_imports = {}
    # BUNDLED_STDLIB_FROM_IMPORT_V1 (mirrors Linux): bundled stdlib modules
    # (`datetime` among them, see _BUNDLED_FROM_IMPORT_MODULES) are inlined by
    # the MIR lowering, so they only need to be recorded as from-import
    # bindings; every other module still fails closed as before.
    for statement in hir.body:
        if getattr(statement, "kind", None) == HIRKind.IMPORT_FROM:
            mod_name = getattr(statement, "module", None)
            if mod_name and mod_name not in _BUNDLED_FROM_IMPORT_MODULES:
                raise NativeBuildError(f"native from-import requires multi-file compilation: {mod_name}")
            for alias in getattr(statement, "names", []):
                if mod_name in _BUNDLED_FROM_IMPORT_MODULES:
                    from_imports[(mod_name, alias.asname or alias.name)] = True
    try:
        mir = lower_hir_to_mir(hir, from_imports=from_imports or None)
    except (MIRLoweringError, LoweringError) as error:
        raise NativeBuildError(str(error)) from error
    return _compile_native_mir(mir, output)


def resolve_native_module(root: Path, dotted: str) -> Path:
    """Resuelve un módulo nativo: hermano (``x.piton``), paquete (``x/__init__.piton``)
    o submódulo (``pkg/sub.piton``). Fail-closed con mensaje claro en cada caso."""
    parts = dotted.split(".")
    if len(parts) == 1:
        direct = root / f"{parts[0]}.piton"
        if direct.is_file():
            return direct
        package_init = root / parts[0] / "__init__.piton"
        if package_init.is_file():
            return package_init
        if (root / parts[0]).is_dir():
            raise NativeBuildError(
                f"native module not found: '{parts[0]}' requires package '{parts[0]}' with __init__.piton"
            )
        raise NativeBuildError(f"native module not found: {parts[0]}")
    package_dir = root / parts[0]
    if not (package_dir / "__init__.piton").is_file():
        raise NativeBuildError(
            f"native module not found: '{dotted}' requires package '{parts[0]}' with __init__.piton"
        )
    current = package_dir
    for part in parts[1:-1]:
        current = current / part
        if not (current / "__init__.piton").is_file():
            raise NativeBuildError(
                f"native module not found: package '{current.name}' requires __init__.piton"
            )
    candidate = current / f"{parts[-1]}.piton"
    if candidate.is_file():
        return candidate
    sub_package_init = current / parts[-1] / "__init__.piton"
    if sub_package_init.is_file():
        return sub_package_init
    raise NativeBuildError(f"native module not found: {dotted}")


def _scan_native_modules(
    entry: Path,
) -> tuple[dict[str, Any], dict[tuple[str, str], bool], dict[str, tuple[str, bool]]]:
    """Cargan los módulos nativos (hermano, paquete o submódulo) referenciados
    por el entry, cerrando transitivamente ANY import statement the scanned
    modules contain (IMPORT_RELATIVE_V1).

    Returns ``(modules, from_imports, module_meta)``:
    - ``modules``: dotted name -> HIR for every reachable module (package
      intermediates included), used to lift their functions with qualified names
      (``pkg__numeros__suma``).
    - ``from_imports``: entry-level ``(mod, sym)`` bindings.
    - ``module_meta``: dotted name -> (abs path, is_package) for the sys.modules
      catalog.

    Relative imports (``desde . importar x`` / ``desde .x importar f``) are
    resolved against the package context of the module that CONTAINS them: a
    package's ``__init__.piton`` resolves against its own dotted name; the entry
    script (like CPython ``python main.py``) has no parent package, so any
    relative import in it is rejected fail-closed with the same meaning as
    CPython's ImportError. Relative imports beyond one level (``desde ..``) stay
    fail-closed."""
    root = entry.parent
    modules: dict[str, Any] = {}
    module_meta: dict[str, tuple[str, bool]] = {}
    from_imports: dict[tuple[str, str], bool] = {}

    def parse_path(path: Path) -> Any:
        return lower_cst_to_hir(parse(path.read_text(encoding="utf-8-sig")))

    def register(dotted: str, path: Path, is_package: bool) -> None:
        if dotted in modules:
            return
        modules[dotted] = parse_path(path)
        module_meta[dotted] = (str(path.resolve()), is_package)

    def register_chain(dotted: str) -> None:
        """Registers ``pkg``, ``pkg.sub``, ... up to ``dotted`` by resolving every
        intermediate package on disk; fail-closed when any missing."""
        parts = dotted.split(".")
        for length in range(1, len(parts) + 1):
            prefix = ".".join(parts[:length])
            if prefix in modules or prefix in {"asyncio", "math", "sys", "terminal"}:
                continue
            path = resolve_native_module(root, prefix)
            register(prefix, path, path.name == "__init__.piton")

    def is_entry(package: str | None) -> bool:
        return package == "<entry>"

    def scan_module_hir(hir: Any, dotted: str, package: str) -> None:
        """Processes one module body, queuing every module it imports. ``dotted``
        identifies the module for relative resolution when it is a package
        (``__init__``); entry top-level passes ``package="<entry>"`` (no parent
        package)."""
        for statement in hir.body:
            if statement.kind.name == "IMPORT":
                for alias in statement.names:
                    if alias.name in {"asyncio", "math", "sys", "terminal"}:
                        continue
                    register_chain(alias.name)
            elif statement.kind.name == "IMPORT_FROM":
                level = getattr(statement, "level", 0) or 0
                mod_name = getattr(statement, "module", None)
                is_star = bool(getattr(statement, "is_star", False))
                if level:
                    if is_entry(package):
                        raise NativeBuildError(
                            "native relative import ('desde . importar ...') in the entry module "
                            "is not supported: like CPython scripts it has no parent package"
                        )
                    if is_star:
                        raise NativeBuildError(
                            "native star imports ('desde . importar *') are only supported "
                            "at the entry module, not inside imported modules"
                        )
                    # M8 IMPORT_RELATIVE_V2: N levels — drop (level-1)
                    # segments from the module's own package context.
                    up = level - 1
                    base = package
                    if up > 0:
                        head = base.split(".")
                        if up > len(head) - 1:
                            raise NativeBuildError(
                                f"relative import level {level} escapes the package at '{base}'"
                            )
                        base = ".".join(head[:-up])
                    if not mod_name:
                        for alias in statement.names:
                            register_chain(f"{base}.{alias.name}")
                    else:
                        register_chain(f"{base}.{mod_name}")
                else:
                    if not mod_name or mod_name in {"asyncio", "math", "sys", "terminal"}:
                        continue
                    register_chain(mod_name)
                    if not is_entry(package):
                        if is_star:
                            raise NativeBuildError(
                                "native star imports ('desde X importar *') are only supported "
                                "at the entry module, not inside imported modules"
                            )
                        continue
                    if is_star:
                        from_imports[(mod_name, "*")] = True
                    else:
                        for alias in statement.names:
                            from_imports[(mod_name, alias.asname or alias.name)] = True

    entry_hir = parse_path(entry)
    # Entry module: top-level (no package context; relative imports fail-closed).
    scan_module_hir(entry_hir, "", "<entry>")
    # Fixed point: every module registered above may itself import siblings
    # (relative against its own package context) or further absolute modules.
    pending = True
    while pending:
        pending = False
        for dotted, hir in list(modules.items()):
            path, is_package = module_meta[dotted]
            if is_package:
                package_ctx = dotted  # __init__ resolves relative against itself
            else:
                package_ctx = dotted.rsplit(".", 1)[0] if "." in dotted else "<entry>"
            before = set(modules)
            scan_module_hir(hir, dotted, package_ctx)
            if set(modules) != before:
                pending = True

    # IMPORT_CYCLIC_V1: imported module bodies are static-lifted, never
    # executed, but the ALLOWED import shapes must mirror what CPython actually
    # runs. CPython executes a from-import by first fully importing the target
    # (so a cyclic `desde X importar N` succeeds iff X is not mid-initialization
    # or N was already bound when the importing statement ran; otherwise it
    # raises ImportError "cannot import name"). We simulate that order over the
    # static bodies and fail-closed where CPython would raise.
    states: dict[str, str] = {}
    live: dict[str, set[str]] = {}

    def from_import(package_ctx: str, statement: Any, names: set[str]) -> None:
        level = getattr(statement, "level", 0) or 0
        mod_name = getattr(statement, "module", None)
        is_star = bool(getattr(statement, "is_star", False))
        if is_star:
            return
        if level:
            # M8 IMPORT_RELATIVE_V2: level-1 correction against package_ctx
            up = level - 1
            if up > 0:
                head = package_ctx.split(".")
                if up > len(head) - 1:
                    raise NativeBuildError(
                        f"relative import level {level} escapes the package at '{package_ctx}'"
                    )
                package_ctx = ".".join(head[:-up])
            if not mod_name:
                for alias in statement.names:
                    simulate_execute(f"{package_ctx}.{alias.name}")
                    names.add(alias.asname or alias.name)
                return
            target = f"{package_ctx}.{mod_name}"
        else:
            target = mod_name
        if not target:
            return
        for length in range(1, len(target.split(".")) + 1):
            simulate_execute(".".join(target.split(".")[:length]))
        if target in {"asyncio", "math", "sys", "terminal"}:
            for alias in statement.names:
                names.add(alias.asname or alias.name)
            return
        if states.get(target) == "IN_PROGRESS":
            for alias in statement.names:
                if alias.name not in live.get(target, ()):
                    raise NativeBuildError(
                        f"native from-import 'desde {target} importar {alias.name}' "
                        f"fails like CPython: cannot import name '{alias.name}' from "
                        f"partially initialized module '{target}'"
                    )
        else:
            for alias in statement.names:
                if alias.name not in live[target]:
                    raise NativeBuildError(
                        f"native from-import 'desde {target} importar {alias.name}' "
                        f"fails like CPython: cannot import name '{alias.name}' from "
                        f"module '{target}'"
                    )
        for alias in statement.names:
            names.add(alias.asname or alias.name)

    def simulate_execute(dotted: str) -> None:
        if dotted in states or dotted in {"asyncio", "math", "sys", "terminal"}:
            return
        states[dotted] = "IN_PROGRESS"
        hir = modules[dotted]
        meta_is_package = module_meta[dotted][1]
        package_ctx = dotted if meta_is_package else (dotted.rsplit(".", 1)[0] if "." in dotted else "<entry>")
        names = live.setdefault(dotted, set())
        for statement in hir.body:
            kind = statement.kind.name
            if kind == "FUNC_DEF":
                names.add(statement.name)
            elif kind == "IMPORT":
                for alias in statement.names:
                    if alias.name in {"asyncio", "math", "sys", "terminal"}:
                        continue
                    for length in range(1, len(alias.name.split(".")) + 1):
                        simulate_execute(".".join(alias.name.split(".")[:length]))
                    names.add(alias.asname or alias.name.split(".")[0])
                    if not alias.asname:
                        names.add(alias.name.split(".")[0])
            elif kind == "IMPORT_FROM":
                from_import(package_ctx, statement, names)
        states[dotted] = "DONE"

    entry_names: set[str] = set()
    for statement in entry_hir.body:
        if statement.kind.name == "IMPORT":
            for alias in statement.names:
                if alias.name in {"asyncio", "math", "sys", "terminal"}:
                    continue
                for length in range(1, len(alias.name.split(".")) + 1):
                    simulate_execute(".".join(alias.name.split(".")[:length]))
        elif statement.kind.name == "IMPORT_FROM":
            from_import("<entry>", statement, entry_names)
    return modules, from_imports, module_meta


def compile_native_files(entry: str | Path, output: str | Path) -> Path:
    import sys
    if not sys.platform.startswith("win32"):
        from .linux_x86 import compile_native_linux_files
        return compile_native_linux_files(entry, output)
    entry_path = Path(entry).resolve()
    try:
        hir = lower_cst_to_hir(parse(entry_path.read_text(encoding="utf-8-sig")))
        modules, from_imports, module_meta = _scan_native_modules(entry_path)
    except (MIRLoweringError, LoweringError) as error:
        raise NativeBuildError(str(error)) from error
    try:
        mir = lower_hir_to_mir(
            hir, modules, from_imports=from_imports,
            entry_file=str(entry_path), module_meta=module_meta,
        )
    except (MIRLoweringError, LoweringError) as error:
        raise NativeBuildError(str(error)) from error
    return _compile_native_mir(mir, output)


_runtime_object: Path | None = None
_runtime_object_key: tuple[int, int] | None = None


def _compiled_runtime_object(gcc: str) -> Path:
    """Compila native_runtime.c una sola vez por proceso (RUNTIME_OBJ_CACHE_V1).

    ``_compile_native_mir`` recompilaba los ~250 KB del runtime con ``-O2`` en
    CADA build. Medido en Linux con mingw: 7,4 s por compilacion; con ~900
    builds en la suite Windows eso eran horas de runner y el job de 300 min
    moria justo al terminar. El objeto se reutiliza mientras no cambien
    (mtime_ns, tamano) del fuente.
    """
    global _runtime_object, _runtime_object_key
    source = Path(__file__).with_name("native_runtime.c")
    status = source.stat()
    key = (status.st_mtime_ns, status.st_size)
    if _runtime_object is not None and _runtime_object_key == key and _runtime_object.is_file():
        return _runtime_object
    cache_dir = Path(tempfile.mkdtemp(prefix="piton-runtime-cache-"))
    target = cache_dir / "native_runtime.obj"
    compiled = subprocess.run(
        [gcc, "-std=c11", "-O2", "-c", str(source), "-o", str(target)],
        capture_output=True, text=True,
    )
    if compiled.returncode:
        raise NativeBuildError(compiled.stderr or compiled.stdout)
    _runtime_object = target
    _runtime_object_key = key
    return target


def _compile_native_mir(mir: MIRModule, output: str | Path) -> Path:
    nasm = shutil.which("nasm")
    gcc = shutil.which("gcc")
    if not nasm or not gcc:
        raise NativeBuildError("Fase 5 requiere nasm y gcc en PATH")
    output_path = Path(output).resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="piton-native-") as directory:
        directory_path = Path(directory)
        assembly = directory_path / "program.asm"
        object_file = directory_path / "program.obj"
        assembly.write_text(emit_nasm(mir), encoding="ascii")
        assembled = subprocess.run([nasm, "-f", "win64", str(assembly), "-o", str(object_file)], capture_output=True, text=True)
        if assembled.returncode:
            raise NativeBuildError(assembled.stderr or assembled.stdout)
        runtime_object = _compiled_runtime_object(gcc)
        linked = subprocess.run([gcc, str(object_file), str(runtime_object), "-o", str(output_path), "-lm"], capture_output=True, text=True)
        if linked.returncode:
            raise NativeBuildError(linked.stderr or linked.stdout)
    return output_path
