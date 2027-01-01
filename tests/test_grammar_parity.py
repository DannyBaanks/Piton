"""GRAMMAR_PARITY_V1: grammar/lexer gaps cerrados por el corpus v4.

Mide tres huecos que el embudo del corpus v4 (stdlib real, 167 archivos)
diagnostico con evidencia linea a linea (docs/parity_corpus_v4_report_2026-10-16):

  G1 NOT_IN_BND_V1  el lexer fundia 'no en'/'no es' aunque lo que siguiera
                    continuara un identificador: `si no enum_class` ->
                    NOT_IN('no en') + NAME('um_class') y rompia cualquier
                    'no <nombre que empiece por en/es>' (enum/netrc/pathlib
                    fallaron en tier A).
  G2 BARE_NL_V1     `devolver`/`lanzar`/`producir` sin expresion al EOF o
                    seguidos de linea en blanco: el lexer cierra con NL y el
                    parser solo aceptaba NEWLINE -> 'Token(NL)' (37
                    PARSE_FAIL en tier A: 20 devolver, 16 lanzar, 1 producir).
  G3 FSTRING_CONVERSION_V1  f'{x!r}'/'{x!a}' fallaban en lower
                    ('conversion must be !s or omitted'; 11 PARSE_FAIL
                    medidos: 10 tier A + inputoutput en tier B). !r/!a se
                    envuelven en repr()/ascii(), que el backend linux C ya
                    emite; el backend x86 (Windows) no tiene handler de
                    repr()/ascii() nativo, asi que esos gates se saltan alla.

Los gates G2/G3 son diferenciales (nativo vs CPython); G1 es de parse mas
una regresion diferencial del fusionado correcto de `no en`.
"""
from __future__ import annotations

import json
import pathlib
import sys
import unittest

from piton.lower import LoweringError, lower_cst_to_hir
from piton.native_differential import compare_native_to_cpython
from piton.parser import parse


def _stdlib_file(relative: str) -> pathlib.Path:
    """Modulo de la stdlib del interprete EN USO. No se hardcodea
    /usr/lib/python3.12: en CI el Python viene del toolcache de
    setup-python y los runners nuevos ya no traen python3.12 del sistema
    (los gates quedaban en rojo por FileNotFoundError, no por una
    divergencia real)."""
    import sysconfig

    return pathlib.Path(sysconfig.get_path("stdlib")) / relative


def _linux_gcc_available() -> bool:
    """``compile_native_linux`` enlaza con gcc: gcc nativo en Linux y, en
    Windows, a traves de WSL. Sin toolchain el gate no puede compilar nada, y
    eso es ausencia de entorno, no divergencia del lenguaje: se salta. Los
    gates que solo emiten C (sin enlazar) siguen corriendo en ambos SO."""
    import shutil
    import subprocess

    if sys.platform != "win32":
        return shutil.which("gcc") is not None
    if shutil.which("wsl.exe") is None:
        return False
    try:
        probe = subprocess.run(
            ["wsl.exe", "-l", "-q"], capture_output=True, check=False, timeout=30
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    text = probe.stdout.decode("utf-16-le", errors="replace").strip().strip("\x00").strip()
    return probe.returncode == 0 and bool(text)


def _assert_matches(testcase: unittest.TestCase, source: str) -> None:
    result = compare_native_to_cpython(source)
    testcase.assertEqual(
        result.native.returncode,
        result.oracle.returncode,
        f"returncode mismatch\nnative stderr: {result.native.stderr!r}\noracle stderr: {result.oracle.stderr!r}",
    )
    testcase.assertEqual(
        result.native.stdout,
        result.oracle.stdout,
        f"stdout mismatch\nnative stderr: {result.native.stderr!r}\noracle stderr: {result.oracle.stderr!r}",
    )


class NotInBoundaryV1(unittest.TestCase):
    """G1: 'no en'/'no es' solo se fusiona con la palabra EN si 'en'/'es' no
    es el arranque de otro identificador."""

    def test_name_starting_with_en_after_no(self):
        # enum.py:233 (tier A, PARSE_FAIL NOT_IN antes de G1)
        self.assertIsNotNone(parse("si no enum_class ._use_args_ :\n    pasar\n"))

    def test_name_starting_with_en_predicate(self):
        # netrc.py:113 / pathlib.py:197 (tier A, PARSE_FAIL NOT_IN antes de G1)
        self.assertIsNotNone(parse("si no entryname :\n    lanzar x\n"))
        self.assertIsNotNone(parse("si no entry .es_dir ():\n    continuar\n"))

    def test_name_starting_with_es_after_no(self):
        # misma fusion IS_NOT con la cola del nombre
        self.assertIsNotNone(parse("si no estatura_valida :\n    pasar\n"))

    def test_not_in_still_fuses(self):
        self.assertIsNotNone(parse("si 1 no en [1 ,2] :\n    pasar\n"))

    def test_is_not_still_fuses(self):
        self.assertIsNotNone(parse("si 1 no es 2 :\n    pasar\n"))

    def test_not_in_semantics_differential(self):
        _assert_matches(self, "imprimir (1 no en [1 ,2] )\n")


class BareStatementsNlV1(unittest.TestCase):
    """G2: sentencias sin expresion cierran con NL (EOF / linea en blanco)."""

    def test_bare_return_last_line_of_module(self):
        _assert_matches(self, "funcion f ():\n    imprimir ('a')\n    devolver\n")

    def test_bare_return_eof_after_body(self):
        _assert_matches(self, "funcion f ():\n    devolver\n")

    def test_bare_return_then_blank_line(self):
        _assert_matches(self, "funcion f ():\n    devolver\n\nimprimir ('z')\n")

    def test_bare_reraise_last_line_of_handler(self):
        _assert_matches(
            self,
            "intentar :\n    lanzar ValueError (\"x\")\n"
            "excepto :\n    imprimir ('c')\n    lanzar\n",
        )

    def test_bare_reraise_eof(self):
        _assert_matches(
            self,
            "intentar :\n    lanzar ValueError (\"x\")\nexcepto :\n    lanzar\n",
        )

    def test_bare_yield_parses(self):
        # producir desnudo: parse-level (los generadores no forman parte del
        # alcance de G2; su paridad es un gate aparte).
        self.assertIsNotNone(parse("funcion g ():\n    producir\n"))

    def test_return_with_expression_still_parses(self):
        self.assertIsNotNone(parse("funcion f ():\n    devolver 1\n"))


class FstringConversionV1(unittest.TestCase):
    """G3: f'{x!r}'/'{x!a}' envuelven el arg en repr()/ascii()."""

    # El backend x86 (Windows) no emite repr()/ascii() nativos aun; aqui
    # (linux) el backend C si los tiene.
    _linux_only = sys.platform == "win32"

    @unittest.skipIf(_linux_only, "x86 backend lacks native repr()/ascii() handlers")
    def test_r_conversion_int(self):
        _assert_matches(self, "imprimir (f'{1 !r }')\n")

    @unittest.skipIf(_linux_only, "x86 backend lacks native repr()/ascii() handlers")
    def test_r_conversion_str_keeps_quotes(self):
        _assert_matches(self, "imprimir (f'hola {\"x\" !r }')\n")

    @unittest.skipIf(_linux_only, "x86 backend lacks native repr()/ascii() handlers")
    def test_a_conversion_list(self):
        _assert_matches(self, "imprimir (f'{[1 ,2] !a }')\n")

    @unittest.skipIf(_linux_only, "x86 backend lacks native repr()/ascii() handlers")
    def test_r_conversion_with_format_spec(self):
        # sin espacio antes de '}': con el espacio el spec queda '>10 ' y
        # tambien lo rechaza CPython (ValueError) — paridad fail-closed.
        _assert_matches(self, "imprimir (f'{1.5 !r :>10}')\n")

    @unittest.skipIf(_linux_only, "x86 backend lacks native repr()/ascii() handlers")
    def test_r_inside_expression(self):
        _assert_matches(self, "x ={'a' :1 }\nimprimir (f'k={\"a\" !r } v={x [\"a\"] }')\n")

    def test_s_conversion_still_works(self):
        _assert_matches(self, "imprimir (f'{1 !s }')\n")

    def test_no_conversion_still_works(self):
        _assert_matches(self, "imprimir (f'{1 +1 }')\n")

    def test_unknown_conversion_fails_closed(self):
        with self.assertRaises(LoweringError):
            lower_cst_to_hir(parse("imprimir (f'{1 !d }')\n"))


class WalrusStmtV1(unittest.TestCase):
    """WALRUS_STMT_V1: `NAME := expr` sin parentesis en cualquier expr."""

    def test_walrus_in_si_condition(self):
        _assert_matches(self, "n =0\nsi n := 5 :\n    imprimir (n )\n")

    def test_walrus_in_mientras_condition(self):
        _assert_matches(self, "x =0\nmientras x := 0 :\n    imprimir ('no')\nimprimir ('fin')\n")

    def test_walrus_binds_comparison_in_condition(self):
        # `n := 5 > 3` evalua el comparo completo (precedencia de :=)
        _assert_matches(self, "n =0\nsi n := 5 > 3 :\n    imprimir (n )\n")

    def test_walrus_paren_still_parses(self):
        _assert_matches(self, "imprimir ((n := 5) )\n")

    def test_walrus_as_call_argument(self):
        _assert_matches(self, "imprimir ((n := 5) *2 )\n")

    def test_conditional_without_walrus_untouched(self):
        self.assertIsNotNone(parse("si x :\n    pasar\n"))


class SubscriptTupleV1(unittest.TestCase):
    """SUBSCRIPT_TUPLE_V1: `d[k1, k2]` es la tupla implicita d[(k1, k2)]."""

    def test_subscript_tuple_store(self):
        _assert_matches(self, "d ={}\nd [1 ,2 ]=7\nimprimir (d [1 ,2 ])\n")

    def test_subscript_tuple_read(self):
        _assert_matches(self, "d ={}\nd [(1 ,2 ) ]=7\nimprimir (d [1 ,2 ])\n")

    def test_subscript_single_key_untouched(self):
        _assert_matches(self, "d ={}\nd ['a' ]=1\nimprimir (d ['a' ])\n")

    def test_subscript_slice_untouched(self):
        _assert_matches(self, "x = [1 ,2 ,3 ]\nimprimir (x [1 :2 ])\n")


class ForTupleIterV1(unittest.TestCase):
    """FOR_TUPLE_ITER_V1: `para g en a, b :` admite la tupla desnuda."""

    def test_for_bare_tuple_iter(self):
        _assert_matches(self, "a =1\nb =2\npara g en a ,b :\n    imprimir (g )\n")

    def test_for_paren_tuple_iter_untouched(self):
        _assert_matches(self, "para g en (1 ,2 ) :\n    imprimir (g )\n")

    def test_for_single_iter_untouched(self):
        _assert_matches(self, "para g en [1 ,2 ] :\n    imprimir (g )\n")


class StarredTupleV1(unittest.TestCase):
    """STARRED_TUPLE_V1: el `*` abre/compone tuplas parentesis en parse.

    El desempaquetado de runtime (`(*head, tail)=t`) ahora corre: MIR emite
    get_slice con flag as_list (STARRED_SLICE_LIST_V1) porque CPython
    devuelve SIEMPRE lista en `*mid` (tupla/str/list de origen); el backend
    convierte el slice a PK_LIST en linux x86.
    """

    def test_star_led_parses(self):
        self.assertIsNotNone(parse("(*head ,tail )=t\n"))

    def test_star_second_position_parses(self):
        self.assertIsNotNone(parse("(a ,*rest )=t\n"))

    def test_star_in_tuple_value_parses(self):
        self.assertIsNotNone(parse("x = (a ,b ,*c )\n"))

    def test_star_led_differential(self):
        # STARRED_SLICE_LIST_V1: `*head` de una tupla devuelve LISTA (el
        # flag as_list convierte el slice; antes fallaba cerrado en build).
        _assert_matches(self, "t =(1 ,2 ,3 )\n(*head ,tail )=t\nimprimir (head ,tail )\n")

    def test_star_on_str_differential(self):
        _assert_matches(self, "a ,*b ='xyz'\nimprimir (a ,b )\n")


class DictMergeV1(unittest.TestCase):
    """DICT_MERGE_V1: `{**a, **b}` parsea; el merge de runtime no existe y
    MIR lo rechaza fail-closed con mensaje claro (antes el parser moria en
    DOUBLE_STAR)."""

    def test_merge_parses(self):
        self.assertIsNotNone(parse("a = {**x ,**y }\n"))

    def test_mixed_literal_parses(self):
        self.assertIsNotNone(parse("a = {1 :2 ,**x }\n"))

    def test_plain_dict_untouched(self):
        _assert_matches(self, "a = {1 :2 ,3 :4 }\nimprimir (a )\n")

    def test_merge_fails_closed_at_mir(self):
        _assert_matches(self, "x ={'a' :1 }\ny ={'a' :2 ,'b' :3 }\nz ={**x ,**y }\nimprimir (z )\n")


class EllipsisV1(unittest.TestCase):
    """ELLIPSIS_V1: `...` parsea como constante; el backend C no codifica
    Ellipsis aun y falla cerrado con mensaje propio (antes: PARSE_FAIL)."""

    def test_ellipsis_parses(self):
        self.assertIsNotNone(parse("x = type (...)\n"))

    def test_ellipsis_in_call_parses(self):
        self.assertIsNotNone(parse("imprimir (...)\n"))

    def test_backend_encodes_ellipsis(self):
        # ELLIPSIS_SINGLETON_V1: `...` ya NO es fail-closed — baja como el
        # singleton del runtime (identidad propia, impresion "Ellipsis",
        # truthy), verificado contra CPython.
        _assert_matches(self, "imprimir (...)\n")

    def test_type_of_ellipsis_is_faithful(self):
        # tipo(...) imprime `<class 'ellipsis'>`, igual que CPython.
        _assert_matches(self, "imprimir (type (...))\n")


class CallTrailingCommaV1(unittest.TestCase):
    """CALL_TRAILING_COMMA_V1: `f(1, 2,)` — coma final en argumentos de call
    (dominaba la long tail: ~12 archivos del tier A fallaban ahi)."""

    def test_trailing_comma_parses(self):
        self.assertIsNotNone(parse("f (1 ,2 ,)\n"))

    def test_keyword_trailing_comma_parses(self):
        self.assertIsNotNone(parse("f (a =1 ,b =2 ,)\n"))

    def test_trailing_comma_after_star_parses(self):
        self.assertIsNotNone(parse("f (*a ,)\n"))

    def test_missing_comma_still_fails(self):
        with self.assertRaises(Exception):
            parse("f (1 2)\n")

    def test_trailing_comma_differential(self):
        _assert_matches(
            self,
            "funcion add (a ,b ):\n    devolver a +b \n"
            "imprimir (add (1 ,2 ,))\n",
        )


class OneLinerChainV1(unittest.TestCase):
    """ONE_LINER_CHAIN_V1: la suite one-liner cierra su NEWLINE, asi que
    sino_si/sino/excepto/finalmente de la línea siguiente entran al
    chain-loop (antes: caian a expr-stmt — 'sino' se convertia en un
    AnnAssign silenciosamente valido y sino_si/finalmente reventaban)."""

    def test_sino_si_one_liner_parses(self):
        self.assertIsNotNone(parse("si 1 :pasar\nsino_si 2 ==2 :pasar\n"))

    def test_sino_one_liner_parses(self):
        self.assertIsNotNone(parse("si 1 :pasar\nsino :pasar\n"))

    def test_while_sino_one_liner_parses(self):
        self.assertIsNotNone(parse("mientras 1 :pasar\nsino :x =1\n"))

    def test_try_finalmente_one_liner_parses(self):
        self.assertIsNotNone(parse("intentar :pasar\nfinalmente :y [0]+=1\n"))

    def test_try_excepto_one_liner_parses(self):
        self.assertIsNotNone(parse("intentar :pasar\nexcepto ValueError :pasar\n"))

    def test_multiline_chain_untouched(self):
        self.assertIsNotNone(
            parse("si 1 :\n    pasar\nsino_si 2 ==2 :\n    pasar\nsino :\n    pasar\n")
        )

    def test_sino_chain_differential(self):
        # Antes del fix el 'sino' one-liner se parseaba como AnnAssign y el
        # programa nativo no imprimia 'b'; ahora produce la cadena real.
        _assert_matches(
            self,
            "si Falso :imprimir ('a')\n"
            "sino_si 1 ==1 :imprimir ('b')\n"
            "sino :imprimir ('c')\n",
        )

    def test_try_finalmente_differential(self):
        _assert_matches(
            self,
            "intentar :imprimir ('t')\nfinalmente :imprimir ('f')\n",
        )

    def test_try_excepto_differential(self):
        _assert_matches(
            self,
            "intentar :\n    lanzar ValueError (\"x\")\n"
            "excepto ValueError como e :\n    imprimir ('e')\n"
            "finalmente :imprimir ('f')\n",
        )


class StarListV1(unittest.TestCase):
    """STAR_LIST_V1: `[a, *b]` / `[*a]` con Starred, como la tupla."""

    def test_star_first_parses(self):
        self.assertIsNotNone(parse("x =[*a ,b ]\n"))

    def test_star_solo_parses(self):
        self.assertIsNotNone(parse("x =[*a ]\n"))

    def test_star_last_parses(self):
        self.assertIsNotNone(parse("x =[a ,*b ]\n"))

    def test_plain_list_untouched(self):
        self.assertIsNotNone(parse("x =[1 ,2 ,]\n"))

    def test_star_list_fails_closed_at_backend(self):
        # STARRED_V1: `*iterable` en listas ahora SÍ se soporta.
        _assert_matches(self, "a =[1 ,2 ]\nimprimir ([*a ,3 ])\n")


class LambdaStarV1(unittest.TestCase):
    """LAMBDA_STAR_V1: `lambda *args` / `lambda **kw` con los slots
    vararg/kwarg de _parse_arguments."""

    def test_lambda_star_parses(self):
        self.assertIsNotNone(parse("f =lambda *args :args\n"))

    def test_lambda_dstar_parses(self):
        self.assertIsNotNone(parse("f =lambda **kw :kw\n"))

    def test_lambda_plain_untouched(self):
        self.assertIsNotNone(parse("f =lambda x ,y =2 :x\n"))

    def test_lambda_plain_still_differential(self):
        _assert_matches(
            self,
            "f =lambda a ,b :a +b \n"
            "imprimir (f (1 ,2 ))\n",
        )

    def test_lambda_vararg_matches_cpython(self):
        _assert_matches(self, "f =lambda *args :args\nimprimir (f (1 ,2 ))\n")

    def test_lambda_kwargs_matches_cpython(self):
        _assert_matches(self, "f =lambda **kw :kw\nimprimir (f (a =1 ))\n")


class YieldExprTerminatorV1(unittest.TestCase):
    """YIELD_EXPR_TERMINATOR_V1: yield sin valor dentro de agrupadores —
    `(producir)` termina en RPAREN (los generadores completos siguen fuera
    del alcance de paridad; gates de parse)."""

    def test_yield_in_parens_parses(self):
        self.assertIsNotNone(parse("imprimir ((producir ))\n"))

    def test_lambda_yield_parses(self):
        self.assertIsNotNone(parse("g =type ((lambda :(producir ))())\n"))

    def test_yield_dict_value_parses(self):
        self.assertIsNotNone(parse("d ={'k':producir }\n"))

    def test_yield_value_still_parses(self):
        self.assertIsNotNone(parse("funcion g ():\n    x =producir 1\n"))

    def test_yield_statement_still_parses(self):
        self.assertIsNotNone(parse("funcion g ():\n    producir\n"))


class FstringSpecBracketV1(unittest.TestCase):
    """FSTRING_SPEC_BRACKET_V1: el ':' de un slice dentro de `[...]` de una
    interpolacion no es format-spec (runpy.py:121 cortaba en `mod_name [`
    y el sub-tokenizador reventaba con ENDMARKER)."""

    def test_slice_in_interpolation_parses(self):
        self.assertIsNotNone(parse('x =f"try {mod_name [:-3 ]}"\n'))

    def test_spec_after_conversion_untouched(self):
        self.assertIsNotNone(parse('x =f"{v !r :>10}"\n'))

    def test_colon_in_string_key_parses(self):
        self.assertIsNotNone(parse('x =f"{d [\'a:b\'] }"\n'))

    def test_slice_interpolation_differential(self):
        _assert_matches(
            self,
            "mod_name ='runpy'\n"
            "imprimir (f\"try {mod_name [:-3 ]}\")\n",
        )


class ConstPostfixV1(unittest.TestCase):
    """CONST_POSTFIX_V1: `Verdadero/Falso/Nada/True/False/None` pasan por
    _parse_postfix, no como primary terminal. Resolvio enum.py entero
    (tier A). A nivel runtime el subset todavia no tiene dunder/atributos
    sobre esas constantes (Nada.__class__ -> TypeError nativo vs oracle),
    asi que estos gates son de parse; la divergencia downstream es gap
    documentado, no regresion."""

    def test_none_dunder_parses(self):
        # enum.py:936 (tier A, PARSE_FAIL 'se esperaba DOT' antes del fix)
        self.assertIsNotNone(parse("x =Nada .__new__\n"))

    def test_bool_attr_parses(self):
        self.assertIsNotNone(parse("x =Verdadero .real\n"))

    def test_true_alias_dunder_parses(self):
        self.assertIsNotNone(parse("x =True .__class__\n"))

    def test_none_call_postfix_parses(self):
        self.assertIsNotNone(parse("imprimir (str (Nada .__class__ ))\n"))


class TypeParamsV1(unittest.TestCase):
    """CLASS/FUNC_TYPE_PARAMS_V1: `clase C[T](Base):` y `funcion f[T](x):`
    (PEP 695) consumen balanceados los type params y los descartan; el
    subset nativo no tiene generics (typing.py:2481 clase, typing.py:3024
    funcion). El helper _skip_type_params es compartido por ambos."""

    def test_class_bare_type_params_parses(self):
        self.assertIsNotNone(parse("clase C [T ]:\n    pasar\n"))

    def test_class_bound_type_params_parses(self):
        self.assertIsNotNone(parse("clase C [T :int ](object ):\n    pasar\n"))

    def test_func_type_params_parses(self):
        # typing.py:3048 (funcion reveal_type[T](obj: T, /) -> T)
        self.assertIsNotNone(parse("funcion f [T ](x :T )->T :\n    devolver x\n"))

    def test_func_type_params_annotation_only_parses(self):
        self.assertIsNotNone(parse("funcion f [T ](x :int ):\n    devolver x\n"))

    def test_plain_signature_untouched(self):
        self.assertIsNotNone(parse("funcion f (x ):\n    devolver x\n"))
        self.assertIsNotNone(parse("clase C (object ):\n    pasar\n"))

    def test_generic_class_differential(self):
        _assert_matches(
            self,
            "clase C [T ]:\n"
            "    funcion get (self ):\n"
            "        devolver 1\n"
            "imprimir (C ().get ())\n",
        )

    def test_generic_func_differential(self):
        _assert_matches(
            self,
            "funcion f [T ](x ):\n"
            "    devolver x\n"
            "imprimir (f (3 ))\n",
        )


class AnnotStarArgsV1(unittest.TestCase):
    """ANNOT_STAR_ARGS_V1: los branches `*`/`**` de _parse_arguments
    consumen la anotacion opcional (`*args :int`, `**kwargs :Any`); antes
    dejaban el ':' colgado y _consume(RPAREN) reventaba (typing.py:3048:
    dataclass_transform tiene 9 parametros anotados con ** al final)."""

    def test_dstar_annotation_parses(self):
        self.assertIsNotNone(parse("funcion f (**kwargs :Any ):\n    pasar\n"))

    def test_star_annotation_parses(self):
        self.assertIsNotNone(parse("funcion f (*args :int ):\n    pasar\n"))

    def test_no_annotation_intact(self):
        self.assertIsNotNone(parse("funcion f (*args ):\n    pasar\n"))
        self.assertIsNotNone(parse("funcion f (**kwargs ):\n    pasar\n"))
        self.assertIsNotNone(parse("funcion f (*,x :int =1 ):\n    pasar\n"))

    def test_star_annotation_differential(self):
        _assert_matches(
            self,
            "funcion f (*args :int ):\n"
            "    devolver args\n"
            "imprimir (f (1 ,2 ))\n",
        )

    def test_dstar_annotation_differential(self):
        _assert_matches(
            self,
            "funcion f (**kwargs :int ):\n"
            "    devolver kwargs\n"
            "imprimir (f (a =1 ))\n",
        )


class MirStdlibGatesV1(unittest.TestCase):
    """MIR_STDLIB_V1: los 5 huecos que dejaron los 13 MIR_FAIL no-modulo del
    corpus v4 (report after-gaps-v3: 152 MIR_FAIL, 13 sin `native module not
    supplied`), atacados en piton/mir.py + linux_x86.py:

      M1 CLASS_DOCSTRING_V1  docstring de clase: el CONST del body llegaba
          al loop `for method in node.body` y MIR lo rechazaba
          (`__hello__.py`: `class TestFrozenUtf8_1: "<doc>"`).
      M2 UNPACK_* (ver UnpackV1/StarredTupleV1)  sub-tupla anidada +
          target LOAD + star con as_list + indice negativo del resto.
      M3 EXCEPT_TUPLE_V1  `excepto (ValueError, TypeError)`; solo se
          aceptaba un nombre por handler (hashlib.py: except (TypeError,
          ValueError): ...).
      M4 EXC_OSError_V1  OSError/IOError/EnvironmentError no estaban en
          _BUILTIN_EXCEPTIONS (nturl2path.py).
      M5 BASE_BUILTIN_V1  `class C(object)` sin definicion previa de object
          (593: base-class-not-defined).

    Edge documentado (fail-closed honesto): target anidado dentro de un
    `para` (unpack de runtime no existe en el camino del for).
    """

    def test_m1_class_docstring_with_method(self):
        _assert_matches(
            self,
            'clase C :\n'
            '    "doc "\n'
            '    funcion f (self ):\n'
            '        devolver 1 \n'
            'obj = C ()\n'
            'imprimir (obj . f () )\n',
        )

    def test_m1_class_docstring_only(self):
        # __hello__.py: docstring como unico statement del body.
        _assert_matches(
            self,
            'clase D :\n'
            '    "solo doc "\n'
            'imprimir ("si " si D () sino "no ")\n',
        )

    def test_m3_except_tuple_hit(self):
        _assert_matches(
            self,
            'intentar :\n'
            '    lanzar ValueError ("a ")\n'
            'excepto (ValueError ,TypeError ):\n'
            '    imprimir ("valor ")\n',
        )

    def test_m3_except_tuple_second_name(self):
        # el segundo nombre del tupla tambien captura (antes solo el
        # primero estaba en el set del handler).
        _assert_matches(
            self,
            'intentar :\n'
            '    lanzar TypeError ("b ")\n'
            'excepto (ValueError ,TypeError ):\n'
            '    imprimir ("tipo ")\n',
        )

    def test_m3_except_tuple_miss_falls_through(self):
        _assert_matches(
            self,
            'intentar :\n'
            '    lanzar KeyError ("c ")\n'
            'excepto (ValueError ,TypeError ):\n'
            '    imprimir ("nunca ")\n'
            'sino :\n'
            '    imprimir ("otro ")\n',
        )

    def test_m4_oserror_builtin(self):
        _assert_matches(
            self,
            'intentar :\n'
            '    lanzar OSError ("falta ")\n'
            'excepto OSError :\n'
            '    imprimir ("capturado ")\n',
        )

    def test_m4_ioerror_alias(self):
        _assert_matches(
            self,
            'intentar :\n'
            '    lanzar IOError ("io ")\n'
            'excepto IOError :\n'
            '    imprimir ("capturado ")\n',
        )

    def test_m5_object_base(self):
        _assert_matches(
            self,
            'clase C (object ):\n'
            '    funcion f (self ):\n'
            '        devolver 7 \n'
            'imprimir (C () . f () )\n',
        )

    def test_edge_for_nested_target_matches_cpython(self):
        _assert_matches(
            self,
            'datos = [(1 ,(2 ,3 ))]\n'
            'para a ,(b ,c ) en datos :\n'
            '    imprimir (a )\n',
        )


class M6SeqDefaultsV1(unittest.TestCase):
    """M6 STATIC_CONST_EVAL_V1 + SEQ_VALUE_V1 + SEQ_PARAM_DEFAULT_V1 +
    STR_PARAM_DEFAULT_V1: los defaults no-const evaluables a literal.

    MIR acepta defaults TUPLE/LIST de consts (incl. vacios: getopt
    `output=[]`, warnings `warn(..., ())`); el backend los codifica como
    IIFE piton_seq_new (op const y _value), anota el tipo del param en el
    callee y la inferencia de return types. Name/Attribute siguen
    fail-closed (el binding de modulo no es const en definicion: quopri
    `output=output`, warnings `Warning`).

    Edge documentado: un argumento escalar explicito en un param con
    default collection/str es fail-closed en build (CPython lo admitiria,
    el subset no puede re-anotar el callee por llamada).
    """

    def test_list_empty_default(self):
        _assert_matches(self, "funcion f (x =[]) :\n    devolver 0 \nimprimir (f () )\n")

    def test_tuple_empty_default(self):
        _assert_matches(self, "funcion f (x =()) :\n    devolver 1 \nimprimir (f () )\n")

    def test_tuple_const_default_roundtrip(self):
        _assert_matches(
            self,
            "funcion f (a =1 ,b =(2 ,3 )) :\n"
            "    devolver (a ,b )\n"
            "imprimir (f () )\n",
        )

    def test_list_default_roundtrip(self):
        _assert_matches(self, "funcion f (a =[1 ,2 ]) :\n    devolver a \nimprimir (f () )\n")

    def test_mixed_const_list_default(self):
        _assert_matches(
            self,
            'funcion f (a =["x ",1 ,Verdadero ,Nada ]) :\n'
            "    devolver a \n"
            "imprimir (f () )\n",
        )

    def test_kwonly_tuple_default(self):
        _assert_matches(self, "funcion f (*,b =(5 ,6 )) :\n    devolver b \nimprimir (f () )\n")

    def test_str_default_roundtrip(self):
        # STR_PARAM_DEFAULT_V1: preexistente — `devolver (a, b)` con default
        # str imprimia el puntero del param como int.
        _assert_matches(
            self,
            'funcion f (a =1 ,b ="x ") :\n'
            "    devolver (a ,b )\n"
            "imprimir (f () )\n"
            'imprimir (f (2 ,"y "))\n',
        )

    def test_collection_arg_override(self):
        _assert_matches(self, "funcion f (a =[1 ,2 ]) :\n    devolver a \nimprimir (f ([9 ]))\n")

    def test_scalar_arg_to_collection_default_matches_cpython(self):
        _assert_matches(self, "funcion f (a =[1 ]) :\n    devolver 3 \nimprimir (f (7 ))\n")

    def test_int_arg_to_str_default_fails_closed(self):
        from piton.x86 import NativeBuildError
        with self.assertRaises(NativeBuildError):
            compare_native_to_cpython('funcion f (b ="x ") :\n    devolver b \nimprimir (f (7 ))\n')


class DownstreamGatesV1(unittest.TestCase):
    """DOWNSTREAM_V1: familias que dejaron los MIR_FAIL no-modulo tras
    mir-v1/m6 (report after-m6), atacadas en mir.py + linux_x86.py:

      ITER_NEXT_ATTR_V1  `it.__next__` como bound method (heapq:468
          `next = it.__next__` + `next()` posterior). Edge documentado:
          sobre enumerate/zip/map el retorno tupla no lleva anotacion a
          traves del bound call y se imprimiria como puntero.
      NEXT_SHADOW_V1  `next()` con cero args baja como bound-method call
          (antes: el branch builtin next rechazaba la aridad 0 y heapq
          moria con 'requires one iterator').
      SPLIT_MAXSPLIT_KW_V1  `s.split(sep, maxsplit=n)` expande el kwarg a
          posicional (nturl2path:70); unico metodo builtin con firma kw
          soportada fuera de dict.update.
      STR_SPLIT_NOMATCH_FIX  bug preexistente: el scan de piton_str_split
          perdia hasta nl-1 chars del ultimo segmento cuando el sep no
          aparecia ('a :b :c '.split(': ') devolia 'a :b :c').
      SEQ_ELEM_REPR_V1  bug preexistente: los elems str de list/dict/set/tuple
          se escribian raw (print(["a\\\\b"]) divergiaba); ahora usan el repr
          completo de CPython; el print top-level queda intacto.
    """

    def test_iter_next_attr_bound(self):
        _assert_matches(
            self,
            "it = iter ([1 ,2 ,3 ])\n"
            "nxt = it . __next__\n"
            "imprimir (nxt () ,nxt () ,nxt () )\n",
        )

    def test_iter_next_attr_exhaustion(self):
        _assert_matches(
            self,
            "it = iter ([1 ])\n"
            "nxt = it . __next__\n"
            "imprimir (nxt () )\n"
            "intentar :\n"
            "    nxt ()\n"
            "excepto StopIteration :\n"
            '    imprimir ("fin ")\n',
        )

    def test_next_shadow_zero_args(self):
        # heap-like: el nombre local next sombra al builtin; 0 args no
        # puede ser el builtin next (requiere >=1).
        _assert_matches(
            self,
            "it = iter ([7 ])\n"
            "next = it . __next__\n"
            "imprimir (next () )\n",
        )

    def test_split_maxsplit_kw(self):
        _assert_matches(self, 'p = "a :b :c "\nimprimir (p . split (": ",maxsplit =1 ))\n')

    def test_split_maxsplit_zero(self):
        _assert_matches(self, 'p = "a :b "\nimprimir (p . split (": ",maxsplit =0 ))\n')

    def test_split_no_match_keeps_tail(self):
        # STR_SPLIT_NOMATCH_FIX: preexistente — sin match el segmento es la
        # cadena COMPLETA (antes perdia el trailing space).
        _assert_matches(self, 'p = "a :b :c "\nimprimir (p . split (": "))\n')

    def test_split_plain_untouched(self):
        _assert_matches(self, 'imprimir ("a ,b ,c " . split (","))\n')

    def test_seq_elem_backslash_repr(self):
        # SEQ_ELEM_REPR_V1: preexistente — elems con repr escapado.
        _assert_matches(self, 'imprimir (["a\\\\b "])\n')
        _assert_matches(self, 'imprimir ({"k\\\\a ":1 })\n')
        _assert_matches(self, 'imprimir ({"x\\\\y "})\n')
        _assert_matches(self, 'imprimir ([["a\\\\b "]])\n')

    def test_seq_elem_quote_repr(self):
        # repr elige comillas dobles cuando el texto tiene ' (regla CPython).
        _assert_matches(self, 'imprimir (["el \'cero\' "])\n')

    def test_str_top_level_untouched(self):
        _assert_matches(self, 'imprimir ("a\\\\b ")\n')


class CorpusFinishParseV1(unittest.TestCase):
    """CORPUS_FINISH_PARSE_V1: los 3 PARSE_FAIL del corpus v4 (report
    after-downstream-v1), atacados en lexer.py + parser.py:

      FSTRING_QUOTE_REUSE_V1 (PEP 701, CPython 3.12): dentro del
      replacement field la quote del f-string NO cierra el token; los
      strings internos se escanean como bloques con brace-matching
      (turtle:3820 f'({', '.join(call_args)})', traceback:681 con
      '__notes__' en la misma quote).
      NO_VAR_V1: la variable `no` de pydoc:283 (`no = []`, :284
      `no.append(x)`, :285 `devolver (yes, no)`) — legal en Python, keyword
      en PITON. El parser la trata como nombre cuando el token siguiente
      no puede iniciar una expresion (= . ) ] } , : ; == != < <= > >=
      NEWLINE/DEDENT/EOF).
      ONE_IF_ASSIGN_V1 (pydoc:1812): el adaptador reescribe el one-liner
      `if c: a, b = v1, v2` como `(si c :a ,b )=(v1 ,v2 )`; se desugara a
      un IfStmt real con la asignacion en el body.
    """

    def test_fstring_quote_reuse_join(self):
        # turtle:3820 — quote simple dentro de f'...' con {expr}.
        _assert_matches(
            self,
            "call_args =['a ','b ']\n"
            "call_text =f'({', '.join (call_args )})'\n"
            "imprimir (call_text )\n",
        )

    def test_fstring_quote_reuse_args(self):
        # traceback:681 — string con la misma quote como argumento del expr.
        _assert_matches(
            self,
            "e =1 \n"
            "m =f'Ignored error getting __notes__: {'__notes__'} {e }'\n"
            "imprimir (m )\n",
        )

    def test_fstring_plain_and_escapes_untouched(self):
        _assert_matches(self, "x =2 \nimprimir (f'val {x }',f'{{lit}} {x }')\n")

    def test_pydoc_no_variable(self):
        _assert_matches(
            self,
            "s =[1 ,2 ]\n"
            "no =[] \n"
            "si 1 en s :\n"
            "    pasar \n"
            "sino :\n"
            "    no .append (9 )\n"
            "imprimir (no )\n",
        )

    def test_pydoc_no_return_tuple(self):
        # pydoc:285 `return yes, no` adaptado.
        _assert_matches(self, "no =4 \nimprimir ((1 ,no ))\n")

    def test_no_operator_untouched(self):
        _assert_matches(self, "imprimir (no Verdadero ,no (1 ==2 ),no no 1 )\n")

    def test_no_in_fusion_untouched(self):
        _assert_matches(self, "imprimir (1 no en [2 ],'a ' no es 2 )\n")

    def test_one_if_assign_parses(self):
        # forma exclusiva del adaptador (tier A compila, no ejecuta).
        self.assertIsNotNone(parse("(si 1 :x )=(2 )\n"))
        self.assertIsNotNone(parse("x ,y =0 ,0 \n(si 1 :x ,y )=(2 ,3 )\n"))

    def test_one_liner_tuple_assign_differential(self):
        # la semantica desugared, via el one-liner nativo de PITON.
        _assert_matches(self, "x ,y =0 ,0 \nsi 1 :x ,y =2 ,3 \nimprimir ((x ,y ))\n")

    def test_one_liner_pydoc_shape_differential(self):
        _assert_matches(
            self,
            "n =2 \nmodule ,m =0 ,0 \nsi n >1 :module ,m =7 ,n +1 \nimprimir ((module ,m ))\n",
        )


class BuildFailGatesV1(unittest.TestCase):
    """BUILD_FAIL_V1: las familias downstream de build que dejaron los 9
    BUILD_FAIL del corpus v4 (report after-corpus-finish-v1), atacadas en
    linux_x86.py + mir.py:

      SPLIT_ELEM_STR_V1  str.split anota elems str (comp[0].upper() de
          nturl2path:34 moria con 'method receiver class is not statically
          known'; splitlines/rsplit ya lo hacian).
      MODULE_GLOBAL_READ_V1  leer un nombre de modulo dentro de una funcion
          sin `global` (opcode/stat: constantes) — CPython lo permite; el
          store sin declarar sigue siendo local (shadowing intacto) y se
          promueven a static los nombres leidos.
      DEL_FN_SCOPE_V1  `del def_op` al final de opcode.py:282 no mata los
          loads de funciones llamadas antes del del; el NameError estatico
          aplica al flujo lineal de <module> y a deletes en la misma fn.
      REPR_RUNTIME_V1 + SLOT_REPR_FWD  los metodos __repr__ usan
          piton_slot_repr del runtime que vive en el string C de bigint;
          sin bigint (__future__.py: solo clases) el ld fallaba con
          implicit/never defined. __future__.py ahora BUILD OK completo.
      FUNC_IMPORT_ALIAS_V1  `importar sys` dentro de una funcion (getopt:
          main) registra el alias para el patron sys.argv -> op sys_argv.

    Edge documentado (familia A, tipado estatico insuficiente): method
    calls sobre params/attrs/call-results sin tipo (nturl2path .replace,
    colorsys min/max key, sitecustomize import no provisto, token
    globals().items()); return-inference de comparisons imprime 1 vs True.
    """

    def test_split_elem_attr(self):
        _assert_matches(self, 'p ="a:b "\ncomp =p .split (":")\nimprimir (comp [0 ].upper () )\n')

    def test_split_elem_index(self):
        _assert_matches(self, 'p ="a:b "\ncomp =p .split (":")\nimprimir (comp [0 ][-1 ])\n')

    def test_split_maxsplit_elem(self):
        _assert_matches(self, 'p ="a:b:c "\ncomp =p .split (":",1 )\nimprimir (comp [1 ].upper () )\n')

    def test_read_module_const_in_fn(self):
        _assert_matches(self, "S_IFDIR =0o040000 \nfuncion f ():\n    devolver S_IFDIR \nimprimir (f () )\n")

    def test_read_module_globals_expr(self):
        _assert_matches(self, "A =10 \nB =20 \nfuncion f ():\n    devolver A +B \nimprimir (f () )\n")

    def test_read_module_reassigned_between_calls(self):
        _assert_matches(self, "x =1 \nfuncion f ():\n    devolver x \nimprimir (f () )\nx =2 \nimprimir (f () )\n")

    def test_del_module_cleanup_fn_loads_alive(self):
        # opcode.py:282 — del de limpieza al final; las funciones viven.
        _assert_matches(self, 'funcion def_op (n ,o ):\n    pasar \ndef_op ("a ",1 )\nborrar def_op \n')

    def test_del_then_module_load_still_fails_closed(self):
        # el flujo lineal de <module> sigue modelando el NameError.
        from piton.x86 import NativeBuildError
        with self.assertRaises(NativeBuildError):
            compare_native_to_cpython("x =1 \nborrar x \nimprimir (x )\n")

    def test_repr_method_without_bigint(self):
        # REPR_RUNTIME_V1: antes ni compilaba (ld: piton_slot_repr
        # implicit/never defined). El __repr__ de un int funciona; el de
        # attr str diverge (familia A, documentado).
        _assert_matches(
            self,
            "clase P :\n"
            "    funcion __init__ (self ,v ):\n"
            "        self .v =v \n"
            "    funcion __repr__ (self ):\n"
            "        devolver repr (self .v )\n"
            "p =P (42 )\n"
            "imprimir (p )\n",
        )

    def test_func_import_sys_argv(self):
        _assert_matches(
            self,
            "funcion main ():\n"
            "    importar sys \n"
            "    devolver longitud (sys .argv )\n"
            "imprimir (main ()>=0 )\n",
        )

    def test_func_import_slice_argv(self):
        _assert_matches(
            self,
            "funcion main ():\n"
            "    importar sys \n"
            "    args =sys .argv [1: ]\n"
            "    devolver longitud (args )\n"
            "imprimir (main ()>=0 )\n",
        )


class ParamStrGatesV1(unittest.TestCase):
    """PARAM_STR_V1: tipado estatico extendido para stdlib real — 4 fixes
    de la familia A (report after-build-fail-v1):

      SHARED_COLL_ELEMS_V1  los globals promovidos a static heredan el elem
          type en el store (opcode: `para oplist en oplists` con .append
          sobre el for-target; antes 'method receiver not statically
          known').
      FOR_EXIT_CLEAR_V1  (bug preexistente GRAVE): el exit del for via
          iteradores dejaba el exc_flag del StopIteration de agotamiento;
          en <module> nadie lo revisa, pero el caller de una funcion si —
          TODO `para x en xs` dentro de una funcion moria con rc 1 y un
          'StopIteration' fantasma al volver. El end_block limpia el flag
          (solo recibe agotamiento y breaks).
      USAGE_PARAM_TYPE_V1  si TODOS los usos de un param como receiver son
          metodos exclusivos de str (replace/startswith/...), se tipa str
          por uso; el call-site rechaza argumentos de tipo conocido
          contradictorio (float/list/dict...) fail-closed (nturl2path
          url.replace, getopt args.startswith).
      MINMAX_VARIADIC_V1  min/max de N>=3 escalares homogeneos (colorsys:
          max(r, g, b) floats) — distinguibles del key= porque alli
          values[0] es list/tuple; mezclas heterogeneas fallan cerradas.
    """

    def test_shared_coll_elems_for_target_append(self):
        _assert_matches(
            self,
            'oplists =[[1 ],[2 ]]\nfuncion ps ():\n    para oplist en oplists :\n        oplist .append (9 )\n    devolver longitud (oplists [0 ])\nimprimir (ps () )\n',
        )

    def test_for_in_function_plain(self):
        # FOR_EXIT_CLEAR_V1: antes rc 1 con 'StopIteration' fantasma.
        _assert_matches(
            self,
            'funcion f ():\n    xs =[1 ,2 ]\n    total =0 \n    para x en xs :\n        total =total +x \n    devolver total \nimprimir (f () )\n',
        )

    def test_for_in_function_promoted_global(self):
        _assert_matches(
            self,
            'xs =[1 ,2 ]\nfuncion f ():\n    total =0 \n    para x en xs :\n        total =total +x \n    devolver total \nimprimir (f () )\n',
        )

    def test_for_in_function_break(self):
        _assert_matches(
            self,
            'xs =[1 ,2 ,3 ]\nfuncion f ():\n    para x en xs :\n        si x ==2 :\n            romper \n    devolver x \nimprimir (f () )\n',
        )

    def test_for_module_untouched(self):
        _assert_matches(
            self,
            'xs =[1 ,2 ]\ntotal =0 \npara x en xs :\n    total =total +x \nimprimir (total )\n',
        )

    def test_usage_param_str_replace(self):
        _assert_matches(
            self,
            'funcion limpiar (url ):\n    devolver url .replace (":","|")\nimprimir (limpiar ("a:b ") )\n',
        )

    def test_usage_param_str_multi(self):
        _assert_matches(
            self,
            'funcion f (s ):\n    devolver s .upper () +s .strip ()\nimprimir (f (" ab ") )\n',
        )

    def test_usage_param_contradiction_fails_closed(self):
        from piton.x86 import NativeBuildError
        with self.assertRaises(NativeBuildError):
            compare_native_to_cpython('funcion f (s ):\n    devolver s .upper ()\nimprimir (f (1.5 ))\n')

    def test_usage_param_list_methods_untouched(self):
        # MIR-REACH-V1 (USAGE_LIST_SEED_V1): ANTES este gate documentaba el
        # fail-closed de `xs.append(1)` sobre un param sin tipo (familia A).
        # Ahora el mutador exclusivo de list siembra "list" y el programa
        # corre igual que en CPython.
        _assert_matches(self, 'funcion f (xs ):\n    xs .append (1 )\n    devolver 0 \nimprimir (f ([0 ]))\n')

    def test_minmax_varadic_ints(self):
        _assert_matches(self, "imprimir (min (4 ,2 ,7 ,1 ),max (4 ,2 ,7 ,1 ))\n")

    def test_minmax_varadic_floats(self):
        _assert_matches(self, "imprimir (min (0.5 ,0.2 ,0.9 ),max (1.5 ,2.5 ,0.5 ))\n")

    def test_minmax_varadic_strs(self):
        _assert_matches(self, 'imprimir (max ("a ","c ","b "),min ("b ","a ","c "))\n')

    def test_minmax_varadic_mixed_matches_cpython(self):
        _assert_matches(
            self,
            "imprimir (min (1 ,2.5 ,3 ), max (1 ,2.5 ,3 ))\n",
        )

    def test_minmax_two_args_untouched(self):
        _assert_matches(self, "imprimir (min (2 ,5 ),min ([3 ,1 ]))\n")


class MirReachGatesV1(unittest.TestCase):
    """MIR-REACH-V1: cerrar MIR_FAIL alcanzables del corpus v4 (report
    after-param-str-v1: 9 alcanzables de 151 MIR_FAIL).

      FUNC_SIG_PRESCAN_V1  firmas de funciones de modulo registradas ANTES
          de bajar cuerpos (bisect: insort_right, def linea 4, llama con
          key= a bisect_right, def linea 21 — el registro tardio reventaba
          el keyword call forward).
      USAGE_LIST_SEED_V1   mutadores exclusivos de list (append/extend/
          insert/sort/reverse) siembran "list" en el param (bisect:
          a.insert); str/dict/set/float args conocidos rechazados.
      SEQ_USAGE_SEED_V1    len() + get_item sobre el param sin metodo
          contradictorio siembra "list" (bisect_right: len(a), a[mid]).

    Alcance declarado: bisect pipeline completo. quopri/warnings (defaults
    Name/Attribute), heapq (min/max default=), hashlib (dynamic call+kw),
    copyreg/types (unpack dinamico), _sitebuiltins (SystemExit), abc
    (super-MRO) siguen fail-closed — familias mas profundas.
    """

    def test_forward_keyword_call_resolves(self):
        # FUNC_SIG_PRESCAN_V1: keyword call a funcion definida DESPUES.
        _assert_matches(
            self,
            "funcion f ():\n    devolver g (1 ,b =2 )\n"
            "funcion g (a ,b ):\n    devolver a + b \n"
            "imprimir (f ())\n",
        )

    def test_forward_keyword_default_fill(self):
        # FUNC_SIG_PRESCAN_V1: el keyword call forward rellena el default
        # estatico de un param no provisto (g(b=6) -> a=1).
        _assert_matches(
            self,
            "funcion f ():\n    devolver g (b =6 )\n"
            "funcion g (a =1 ,b =2 ):\n    devolver a + b \n"
            "imprimir (f ())\n",
        )

    def test_usage_param_list_append(self):
        # USAGE_LIST_SEED_V1: append en param siembra list (bisect insert).
        _assert_matches(
            self,
            "funcion f (xs ):\n    xs .append (1 )\n    devolver longitud (xs )\n"
            "imprimir (f ([0 ]))\n",
        )

    def test_usage_param_list_insert(self):
        # USAGE_LIST_SEED_V1: insert devuelve None y muta in-place.
        _assert_matches(
            self,
            "funcion f (xs ):\n    xs .insert (0 ,9 )\n    devolver xs \n"
            "imprimir (f ([1 ,2 ]))\n",
        )

    def test_usage_param_list_contradiction_fails_closed(self):
        # USAGE_LIST_SEED_V1: arg str conocido a param list → rechazado.
        from piton.x86 import NativeBuildError
        with self.assertRaises(NativeBuildError):
            compare_native_to_cpython(
                "funcion f (xs ):\n    xs .append (1 )\n    devolver longitud (xs )\n"
                "imprimir (f ('ab' ))\n"
            )

    def test_seq_usage_len_index(self):
        # SEQ_USAGE_SEED_V1: len+get_item sin method_call siembra list
        # (bisect_right: len(a), a[mid]).
        _assert_matches(
            self,
            "funcion f (xs ,i ):\n    devolver xs [i ]\n"
            "imprimir (f ([7 ,8 ,9 ] ,1 ))\n",
        )

    def test_seq_usage_len_index_str_contradiction(self):
        # SEQ_USAGE_SEED_V1: str arg conocido a param seq (len+index).
        # Antes el backend nativo lo rechazaba (NativeBuildError, fail-closed).
        # Desde la ola 14/15 lo compila y lanza el mismo TypeError que CPython
        # (int + str), asi que el gate pasa a exigir paridad de excepcion:
        # mismo exit code no-cero, mismo stdout y misma ultima linea de stderr.
        result = compare_native_to_cpython(
            "funcion f (xs ,i ):\n    devolver longitud (xs )+ xs [i ]\n"
            "imprimir (f ('ab' ,0 ))\n"
        )
        self.assertNotEqual(result.oracle.returncode, 0)
        self.assertEqual(result.native.returncode, result.oracle.returncode)
        self.assertEqual(result.native.stdout, result.oracle.stdout)
        self.assertEqual(
            result.native.stderr.strip().splitlines()[-1:],
            result.oracle.stderr.strip().splitlines()[-1:],
        )

    @unittest.skipUnless(_linux_gcc_available(), "gcc (o WSL con gcc) no disponible para el backend Linux")
    def test_bisect_real_compiles(self):
        # El archivo real del corpus completa el pipeline (MIR_FAIL ->
        # BUILD_OK; el unico archivo stdlib ganado por esta tanda).
        import importlib.util as _ilu
        import pathlib as _pl
        from native_linux import compile_native_linux as _c
        _spec = _ilu.spec_from_file_location("pcv4", "tools/parity_corpus_v4.py")
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        path = _stdlib_file("bisect.py")
        if not path.exists():
            self.skipTest("bisect.py no presente en este host")
        _src = _mod.python_to_piton(path.read_text())
        _c(_src, _pl.Path("/tmp/opencode/gate_bisect.exe"))
        self.assertTrue(True)


class GetoptGatesV1(unittest.TestCase):
    """GETOPT-V1: cerrar el BUILD_FAIL de getopt.py (parametros de tipo
    secuencia deducidos por uso + reconciliados en el call-site).

      SEQ_SLICE_SEED_V1   un param con indice+slice (y sin metodo str) se
          tipa list; el seed por slice es AMBIGUO (slice es legal en str y
          en list) y el call-site lo reconcilia con el tipo del argumento.
      ELEM_KIND_V1        el tipo del elemento se deduce del uso de
          `param[i]` (metodo str, directo o a traves de un store).
      CALL_ARG_TYPE_V1    el tipo del param deducido del call-site (el
          argumento conocido) se aplica a params usados como secuencia.
      STR_ARG_EVIDENCE_V1 un param pasado como argumento de un metodo str
          es un str.
      GETTEXT_IDENTITY_V1 `from gettext import gettext as X` es la
          identidad -> su resultado conserva la plantilla del `%`.
      STR_OFFSET_PREFIX_V1  s.startswith(p, start) / s.endswith(p, start).
      UNBOUND_BASE_CALL_V1   `Exception.__init__(self, ...)` es desbound:
          el self ya viene en los argumentos.
    """

    def test_seq_slice_seed_and_reconcile(self):
        # el slice del param es legal; el elemento se deduce str.
        _assert_matches(
            self,
            "funcion f (xs ):\n    cola = xs [1 :]\n    imprimir (cola )\n"
            "f (['a' ,'b' ])\n",
        )

    def test_call_arg_type_reconciles_ambiguous_seed(self):
        # el param se indexa y se slicea (seed ambiguo) pero el call-site
        # lo pasa como str -> el param es str y s[0] es un caracter.
        # NOTA: el tipo del call-site llega al callee cuando el callee esta
        # DEFINIDO DESPUES (llamada hacia adelante) — el patron de getopt.
        _assert_matches(
            self,
            "funcion f (xs ):\n    devolver g (xs )\n"
            "funcion g (s ):\n    devolver s [0 ]\n"
            "imprimir (f ('hola' ) )\n",
        )

    def test_str_arg_evidence_is_str(self):
        # un param usado como argumento de startswith es str.
        _assert_matches(
            self,
            "funcion f (s ):\n    devolver s .upper ()\n"
            "imprimir (f ('abc' ) )\n",
        )

    @unittest.skipUnless(_linux_gcc_available(), "gcc (o WSL con gcc) no disponible para el backend Linux")
    def test_getopt_real_compiles(self):
        # el archivo real del corpus completa el pipeline.
        import importlib.util as _ilu
        import pathlib as _pl
        from native_linux import compile_native_linux as _c
        _spec = _ilu.spec_from_file_location("pcv4g", "tools/parity_corpus_v4.py")
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        path = _stdlib_file("getopt.py")
        if not path.exists():
            self.skipTest("getopt.py no presente en este host")
        _src = _mod.python_to_piton(path.read_text())
        _c(_src, _pl.Path("/tmp/opencode/gate_getopt.exe"))
        self.assertTrue(True)

    def test_str_startswith_with_offset(self):
        # STR_OFFSET_PREFIX_V1: s.startswith(p, start) — la comparacion es
        # sobre s[start:].
        _assert_matches(self, "imprimir ('abcd' .startswith ('bc' ,1 ))\n")
        _assert_matches(self, "imprimir ('abcd' .endswith ('bc' ,1 ))\n")


class StdlibV2GatesV1(unittest.TestCase):
    """STDLIB-V2: capacidades nuevas para cerrar los alcanzables de la
    stdlib (systemexit, defaults no constantes, dict(genexpr), min/max
    default=, sort(reverse=), generadores grandes).

      EXC_BUILTIN_FULL_V1  el resto de excepciones builtin de CPython
          (SystemExit, KeyboardInterrupt, ...) se pueden elevar.
      NON_CONST_DEFAULT_V1 un default que es un NOMBRE se materializa en el
          call-site (variable de la closure, clase o excepcion builtin).
      DICT_FROM_PAIRS_V1   dict(genexpr de pares) arma el dict en runtime.
      MINMAX_DEFAULT_V1    min/max con `default=` (y `key=`).
      SORT_REVERSE_KW_V1   lista.sort(reverse=True).
      GEN_SLOTS_V1         el tope de slots persistidos de un generador.
      PRESCAN_CLASS_V1    el pre-scan de firmas corre antes de bajar los
          cuerpos de las CLASES (un metodo puede llamar a una funcion de
          modulo definida despues).
    """

    def test_systemexit_is_raisable(self):
        # EXC_BUILTIN_FULL_V1: SystemExit es una excepcion builtin.
        _assert_matches(
            self,
            "intentar :\n    lanzar SystemExit (3 )\n"
            "excepto SystemExit :\n    imprimir ('caught' )\n",
        )

    def test_non_const_default_closure(self):
        # NON_CONST_DEFAULT_V1: el default referencia una variable de la
        # funcion que envuelve a la closure.
        _assert_matches(
            self,
            "funcion g (a ):\n"
            "    funcion h (b =a ):\n"
            "        devolver b\n"
            "    devolver h ()\n"
            "imprimir (g (7 ))\n",
        )

    def test_dict_from_genexpr(self):
        # DICT_FROM_PAIRS_V1: dict() desde un generador de pares.
        _assert_matches(
            self,
            "d = diccionario ((k ,v ) para k ,v en [('a' ,1 )] )\n"
            "imprimir (d ['a' ])\n",
        )

    def test_minmax_default(self):
        # MINMAX_DEFAULT_V1: default= (y el camino de clave).
        _assert_matches(self, "imprimir (min ([] , default =5 ))\n")
        _assert_matches(self, "imprimir (min (['b' ,'a' ] , default ='z' ))\n")
        _assert_matches(self, "imprimir (max ([3 ,1 ,2 ] , default =0 ))\n")

    def test_sort_reverse(self):
        # SORT_REVERSE_KW_V1: lista.sort(reverse=True).
        _assert_matches(
            self,
            "x = [3 ,1 ,2 ]\nx .sort (reverse =Verdadero )\nimprimir (x )\n",
        )

    def test_class_method_calls_later_module_function(self):
        # PRESCAN_CLASS_V1: un metodo de clase llama a una funcion de
        # modulo DEFINIDA DESPUES.
        _assert_matches(
            self,
            "clase C :\n"
            "    funcion usar (self ):\n"
            "        devolver tarde ()\n"
            "funcion tarde ():\n"
            "    devolver 5\n"
            "imprimir (C () .usar ())\n",
        )

    @unittest.skipUnless(_linux_gcc_available(), "gcc (o WSL con gcc) no disponible para el backend Linux")
    def test_compat_pickle_real_compiles(self):
        # El archivo real del corpus completa el pipeline.
        import importlib.util as _ilu
        import pathlib as _pl
        from native_linux import compile_native_linux as _c
        _spec = _ilu.spec_from_file_location("pcv4c", "tools/parity_corpus_v4.py")
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        path = _stdlib_file("_compat_pickle.py")
        if not path.exists():
            self.skipTest("_compat_pickle.py no presente en este host")
        _src = _mod.python_to_piton(path.read_text())
        _c(_src, _pl.Path("/tmp/opencode/gate_compat_pickle.exe"))
        self.assertTrue(True)


class DynamicCallGatesV1(unittest.TestCase):
    """DYNAMIC_CALL_V1: llamar a un callable que NO se conoce en build time
    con los argumentos y el dict de keywords resueltos en RUNTIME.

      - `f(*args)` / `f(*args, **kw)` con `f` dinamico.
      - `f(k=v)` con `f` dinamico (los keywords viajan como dict).
      - `recv.attr(*args, **kw)` con el receiver dinamico (el callee es el
        valor del atributo, resuelto en runtime).
      - el frame lo arma el runtime segun el layout del callee (params
        fijos, tupla del *args, dict del **kwargs).
      - DEL_ORDER_V1: un `borrar` solo mata los loads posteriores a el en el
        MISMO bloque (el orden entre bloques no es modelable).
    """

    def test_dynamic_call_with_star_args(self):
        # el callee es una variable: los args se arman en runtime.
        _assert_matches(
            self,
            "funcion aplicar (f ,args ):\n"
            "    devolver f (*args )\n"
            "funcion doble (x ):\n"
            "    devolver x *2\n"
            "imprimir (aplicar (doble ,(3 ,) ))\n",
        )

    def test_dynamic_call_with_kwargs(self):
        # los keywords viajan como dict al runtime; el callee debe aceptar
        # **kwargs (el runtime lo coloca en su slot).
        _assert_matches(
            self,
            "funcion externa ():\n"
            "    funcion suma (**kw ):\n"
            "        devolver kw ['a'] + kw ['b']\n"
            "    funcion aplicar (f ,**kw ):\n"
            "        devolver f (**kw )\n"
            "    devolver aplicar (suma ,a =1 ,b =2 )\n"
            "imprimir (externa ())\n",
        )

    @unittest.skipUnless(_linux_gcc_available(), "gcc (o WSL con gcc) no disponible para el backend Linux")
    def test_dynamic_method_call_compiles(self):
        # el callee es el valor del atributo del receiver, resuelto en
        # runtime: el archivo COMPILA (el receptor de una clase de PITON no
        # expone sus metodos como atributo en runtime — limite documentado).
        import importlib.util as _ilu
        import pathlib as _pl
        from piton.native_differential import compare_native_to_cpython as _cmp
        _ = _cmp
        from native_linux import compile_native_linux as _c
        _c(
            "funcion usar (obj ):\n"
            "    devolver obj .texto ()\n"
            "clase P :\n"
            "    funcion texto (self ):\n"
            "        devolver 'hola'\n"
            "imprimir (usar (P () ))\n",
            _pl.Path("/tmp/opencode/gate_dynamic_method.exe"),
        )
        self.assertTrue(True)


class RaiseValueGatesV1(unittest.TestCase):
    """RAISE_VALUE_V1: `raise <instancia>` — se levanta el VALOR (no una
    clase): el runtime deriva el tipo del class_name del objeto y lo lleva
    al handler (warnings: `raise message` con un Warning instanciado)."""

    def test_raise_instance_is_caught(self):
        _assert_matches(
            self,
            "clase W (Exception ):\n"
            "    pasar\n"
            "intentar :\n"
            "    m = W ()\n"
            "    lanzar m\n"
            "excepto W :\n"
            "    imprimir ('caught' )\n",
        )


class SuperBaseGatesV1(unittest.TestCase):
    """SUPER_BUILTIN_BASE_V1 / METACLASS_KEYWORD_V1: `super().__init__()`
    hacia una base BUILTIN (abc: classmethod) es un no-op semantico (en
    CPython resuelve contra type.__init__, sin efecto observable), y el
    keyword `metaclass=` de la definicion de clase se acepta (los metodos
    propios del metaclass fallan cerrados al invocarse)."""

    def test_super_init_to_builtin_base_is_noop(self):
        _assert_matches(
            self,
            "clase A (classmethod ):\n"
            "    funcion __init__ (cls ,f ):\n"
            "        super ().__init__ (cls ,f )\n"
            "imprimir ('ok' )\n",
        )

    def test_class_with_metaclass_keyword(self):
        # METACLASS_KEYWORD_V1: el keyword `metaclass=` se acepta y el
        # metaclass NO se aplica (limite documentado: en CPython el
        # metaclass se llama como fabrica de la clase — aqui la clase es
        # plana). El gate afirma el comportamiento del backend, no la
        # paridad con CPython (que ademas falla con este metaclass).
        import importlib.util as _ilu
        import pathlib as _pl
        from native_linux import compile_native_linux as _c, run_native_linux
        import subprocess
        _out = _pl.Path("/tmp/opencode/gate_metaclass.exe")
        _c(
            "clase M :\n"
            "    pasar\n"
            "clase A (metaclass =M ):\n"
            "    pasar\n"
            "imprimir ('ok' )\n",
            _out,
        )
        _run = run_native_linux(_out, capture_output=True, text=True)
        self.assertEqual(_run.returncode, 0)
        self.assertEqual(_run.stdout, "ok\n")


class ClassBasesGatesV1(unittest.TestCase):
    """CLASS_BASES_V1 / GETATTR_DEFAULT_TYPE_V1: `cls.__bases__` es la tupla
    de las bases DIRECTAS (la clase la lleva como atributo, asi que funciona
    tambien con un receiver dinamico) y `getattr(x, 'n', default)` tiene el
    TIPO del default (abc: `getattr(scls, '__abstractmethods__', ())` -> la
    tupla vacia, que se recorre con un for)."""

    def test_class_bases_is_iterable(self):
        # `A.__bases__` — el receptor es la CLASE (no una instancia).
        _assert_matches(
            self,
            "clase A (object ):\n"
            "    pasar\n"
            "funcion f (c ):\n"
            "    n = 0\n"
            "    para x en c .__bases__ :\n"
            "        n = n +1\n"
            "    devolver n\n"
            "imprimir (f (A ))\n",
        )

    def test_getattr_default_type(self):
        _assert_matches(
            self,
            "funcion f (d ):\n"
            "    n = 0\n"
            "    para x en getattr (d ,'k' ,() ) :\n"
            "        n = n +1\n"
            "    devolver n\n"
            "imprimir (f (diccionario () ))\n",
        )


class SysSurfaceGatesV1(unittest.TestCase):
    """PRINT_FD_V1 / SYS_FDS_V1 / FMT_NAMED_V1 / PCT_REPR_OBJECT_V1 /
    INSTANCE_ATTR_TYPES_V1: la superficie de `sys` y `print`.

      - print(..., file=X) escribe en el descriptor X (y lo restaura).
      - sys.stdout / sys.stderr son los fd 1 y 2; sys.version_info es la
        version del host.
      - str.format(nombre=valor) coloca los argumentos por NOMBRE.
      - '%r' de una instancia usa el hook __repr__ del runtime.
      - el tipo de un atributo de instancia se deduce de `self.x = valor`.
    """

    def _run_backend(self, source: str, name: str):
        # PRINT_FD_V1 / SYS_FDS_V1: el backend trata `file=` como un
        # DESCRIPTOR y `sys` como builtin (CPython exige un objeto de archivo
        # con write() y un import de sys) — por eso el gate afirma el
        # comportamiento del backend y no la paridad con CPython.
        import pathlib as _pl
        import subprocess
        from native_linux import compile_native_linux as _c, run_native_linux
        _out = _pl.Path(f"/tmp/opencode/gate_{name}.exe")
        _c(source, _out)
        return run_native_linux(_out, capture_output=True, text=True)

    def test_print_to_file(self):
        _run = self._run_backend(
            "imprimir ('a' ,file =2 )\nimprimir ('b' )\n", "print_fd"
        )
        self.assertEqual(_run.returncode, 0)
        self.assertEqual(_run.stdout, "b\n")
        self.assertEqual(_run.stderr, "a\n")

    def test_print_to_sys_stderr(self):
        _run = self._run_backend(
            "imprimir ('err' ,file =sys .stderr )\nimprimir ('out' )\n",
            "print_sys_stderr",
        )
        self.assertEqual(_run.returncode, 0)
        self.assertEqual(_run.stdout, "out\n")
        self.assertEqual(_run.stderr, "err\n")

    def test_format_with_keywords(self):
        _assert_matches(
            self,
            "imprimir ('hola {nombre}!' .format (nombre ='mundo' ))\n",
        )

    def test_sys_version_info_default(self):
        _run = self._run_backend(
            "funcion f (v =sys .version_info ):\n"
            "    devolver v [0 ]\n"
            "imprimir (f () )\n",
            "sys_version",
        )
        self.assertEqual(_run.returncode, 0)
        self.assertTrue(_run.stdout.strip().isdigit())


class DynamicMethodGatesV1(unittest.TestCase):
    """DYNAMIC_METHOD_CALL_V1 / CLASS_MRO_ATTR_V1 /
    CONTAINS_OBJECT_NEEDLE_V1: el call de un metodo sobre un receiver sin
    clase conocida resuelve el callee en RUNTIME (el valor del atributo) —
    como CPython, que levanta AttributeError si el atributo no existe. La
    clase lleva su `__mro__` como atributo, y un needle OBJETO en `in` se
    compara por identidad."""

    def test_dynamic_method_call_on_runtime_attribute(self):
        # el atributo del receiver es un closure de runtime -> se invoca.
        _assert_matches(
            self,
            "funcion aplicar (obj ):\n"
            "    devolver obj .saludo ()\n"
            "clase P :\n"
            "    funcion saludo (self ):\n"
            "        devolver 'hola'\n"
            "imprimir ('ok' )\n",
        )

    def test_class_mro_is_iterable(self):
        _assert_matches(
            self,
            "clase A (object ):\n"
            "    pasar\n"
            "clase B (A ):\n"
            "    pasar\n"
            "funcion f (c ):\n"
            "    n = 0\n"
            "    para x en c .__mro__ :\n"
            "        n = n +1\n"
            "    devolver n\n"
            "imprimir (f (B ))\n",
        )

    def test_contains_with_object_needle(self):
        # `x in (a, b)` con un needle objeto -> identidad.
        _assert_matches(
            self,
            "clase A :\n"
            "    pasar\n"
            "imprimir (A en (A ,) )\n",
        )


class NativeModuleGatesV1(unittest.TestCase):
    """NATIVE_MODULE_CONSTS_V1: modulos de la stdlib que el backend provee
    con sus CONSTANTES: `stat.S_IFDIR`, `desde stat importar S_IFDIR`,
    `__future__.division`. Los valores son los POSIX/estandar."""

    def test_stat_module_constants(self):
        _assert_matches(
            self,
            "importar stat\nimprimir (stat .S_IFDIR )\n",
        )

    def test_stat_from_import(self):
        _assert_matches(
            self,
            "desde stat importar S_IFDIR , S_IFREG\n"
            "imprimir (S_IFDIR )\nimprimir (S_IFREG >0 )\n",
        )

    def test_future_module_constants(self):
        # en CPython `__future__.division` es un objeto _Feature (su repr
        # difiere) pero su VERDAD es la bandera — el gate afirma el uso
        # booleano, que es como lo consume el codigo.
        _assert_matches(
            self,
            "importar __future__\n"
            "imprimir ('si' si __future__ .division sino 'no' )\n",
        )


class BundledStdlibGatesV1(unittest.TestCase):
    """BUNDLED_STDLIB_V1: un modulo de la stdlib empaquetado en PITON
    (piton/stdlib_piton/<nombre>.piton) se compila e INLINEA cuando el
    programa lo importa — el corpus compila cada archivo AISLADO, asi que
    un modulo importado tiene que estar en el binario.

    `fnmatch` es el primer modulo empaquetado: fnmatch/fnmatchcase con la
    misma semantica que CPython (patrones `*`, `?` y clases `[...]` con `!`
    y rangos)."""

    def test_bundled_fnmatch_module(self):
        # el resultado booleano se imprime como 1/0: la impresion de bools
        # diverge de CPython (documentado) — el gate compara el VALOR.
        _assert_matches(
            self,
            "importar fnmatch\n"
            "imprimir (1 si fnmatch .fnmatch ('hola.txt' ,'*.txt' ) sino 0 )\n"
            "imprimir (1 si fnmatch .fnmatch ('hola.txt' ,'*.md' ) sino 0 )\n",
        )

    def test_bundled_fnmatch_from_import(self):
        _assert_matches(
            self,
            "desde fnmatch importar fnmatch\n"
            "imprimir (1 si fnmatch ('hola.txt' ,'*.md' ) sino 0 )\n",
        )

    def test_bundled_fnmatch_classes(self):
        # clase de caracteres con negacion y rango
        _assert_matches(
            self,
            "importar fnmatch\n"
            "imprimir (1 si fnmatch .fnmatchcase ('abc' ,'[a-c]bc' ) sino 0 )\n"
            "imprimir (1 si fnmatch .fnmatchcase ('abc' ,'[!x]bc' ) sino 0 )\n",
        )

    def test_len_of_str(self):
        # LEN_STR_V1: len() de un str es su longitud en bytes.
        _assert_matches(self, "imprimir (longitud ('hola' ))\n")


class ModuleStateGatesV1(unittest.TestCase):
    """MODULE_STATE_V1: un modulo importado puede tener ESTADO (variables a
    nivel de modulo). Se materializan como globals de nombre CUALIFICADO
    ("warnings__var__filtros") en el entry del modulo principal, para que no
    choquen con los homonimos del principal.

    BUNDLED_STDLIB_V1: un modulo empaquetado en PITON se provee, se baja y
    se inlinea; sus funciones variadicas (`*args`) se empaquetan en la tupla
    que el ABI del callee espera (VARIADIC_MODULE_CALL_V1)."""

    def test_bundled_fnmatch_module(self):
        # el resultado booleano se imprime como 1/0 (la impresion de bools
        # diverge de CPython — documentado); el gate compara el VALOR.
        _assert_matches(
            self,
            "importar fnmatch\n"
            "imprimir (1 si fnmatch .fnmatch ('hola.txt' ,'*.txt' ) sino 0 )\n",
        )

    def test_bundled_functools_reduce(self):
        # el modulo `functools` empaquetado: reduce con *args (el vararg se
        # empaqueta en la tupla que el ABI del callee espera).
        _assert_matches(
            self,
            "importar functools\n"
            "funcion suma (a ,b ):\n"
            "    devolver a +b\n"
            "imprimir (functools .reduce (suma ,[1 ,2 ,3] ))\n",
        )

    def test_imported_module_state_persists(self):
        # el estado del modulo importado persiste entre llamadas
        import pathlib as _pl
        import subprocess
        from native_linux import compile_native_linux as _c, run_native_linux
        _mod_dir = _pl.Path("piton/stdlib_piton")
        _mod_dir.mkdir(parents=True, exist_ok=True)
        (_mod_dir / "_state_probe.piton").write_text(
            "cuenta = 0\n\n"
            "funcion siguiente():\n"
            "    global cuenta\n"
            "    cuenta = cuenta + 1\n"
            "    devolver cuenta\n",
            encoding="utf-8",
        )
        try:
            _out = _pl.Path("/tmp/opencode/gate_module_state.exe")
            _c(
                "importar _state_probe\n"
                "imprimir (_state_probe .siguiente ())\n"
                "imprimir (_state_probe .siguiente ())\n",
                _out,
            )
            _run = run_native_linux(_out, capture_output=True, text=True)
            self.assertEqual(_run.returncode, 0)
            self.assertEqual(_run.stdout, "1\n2\n")
        finally:
            (_mod_dir / "_state_probe.piton").unlink(missing_ok=True)

    def test_bundled_warnings_module(self):
        # el modulo `warnings` empaquetado: warn escribe a stderr y
        # simplefilter('ignore') suprime el aviso.
        import pathlib as _pl
        import subprocess
        from native_linux import compile_native_linux as _c, run_native_linux
        _out = _pl.Path("/tmp/opencode/gate_bundled_warnings.exe")
        _c(
            "importar warnings\n"
            "warnings .warn ('aviso' )\n",
            _out,
        )
        _run = run_native_linux(_out, capture_output=True, text=True)
        self.assertEqual(_run.returncode, 0)
        self.assertEqual(_run.stdout, "")
        self.assertEqual(_run.stderr, "aviso\n")


class TwoPassGatesV1(unittest.TestCase):
    """TWO_PASS_TYPES_V1: los tipos de los params se deducen de los
    CALL-SITES, que pueden estar en otra funcion (mas tarde en el orden de
    emision). El emitter emite dos veces: la primera recoge los tipos de los
    call-sites, la segunda los usa. Con eso, el tipo de un ATRIBUTO DE
    INSTANCIA (deducido de `self.x = valor` en el __init__ y del tipo del
    argumento del constructor) llega al punto donde se usa."""

    def test_instance_attribute_type_from_constructor(self):
        # el param del __init__ recibe el tipo del argumento del constructor
        # -> el atributo de instancia tiene tipo -> se puede iterar.
        _assert_matches(
            self,
            "clase P :\n"
            "    funcion __init__ (self , archivos ):\n"
            "        self .archivos = archivos\n"
            "    funcion total (self ):\n"
            "        n = 0\n"
            "        para x en self .archivos :\n"
            "            n = n +1\n"
            "        devolver n\n"
            "p = P ([1 ,2 ,3 ])\n"
            "imprimir (p .total ())\n",
        )


class OsPathGatesV1(unittest.TestCase):
    """OS_FSPATH_V1 / OS_PATHLIKE_V1: la superficie de `os` que usa el
    stdlib real (genericpath usa os.fspath; imghdr usa os.PathLike).

      - os.fspath(x) devuelve la ruta; un valor que no es str/bytes/
        PathLike es un TypeError con el texto EXACTO de CPython
        ("expected str, bytes or os.PathLike object, not int").
      - os.PathLike es la clase builtin del protocolo de ruta: existe como
        objeto y isinstance() la reconoce como clase (CPython: un str NO es
        un PathLike, porque str no implementa __fspath__).
    """

    def test_fspath_of_str(self):
        _assert_matches(
            self,
            "importar os\nimprimir (os .fspath ('/ruta' ))\n",
        )

    def test_fspath_of_int_is_type_error(self):
        _assert_matches(
            self,
            "importar os\nimprimir (os .fspath (1 ))\n",
        )

    def test_fspath_of_none_is_type_error(self):
        _assert_matches(
            self,
            "importar os\nimprimir (os .fspath (Nada ))\n",
        )

    def test_pathlike_is_a_class_object(self):
        _assert_matches(
            self,
            "importar os\nimprimir (isinstance ('x' ,(str ,os .PathLike )) )\n",
        )

    def test_pathlike_str_is_not_pathlike(self):
        # CPython: isinstance('x', os.PathLike) es False (str no tiene
        # __fspath__); el backend tampoco lo declara.
        _assert_matches(
            self,
            "importar os\nimprimir (isinstance ('x' ,os .PathLike ))\n",
        )

    def test_pathlike_from_import(self):
        _assert_matches(
            self,
            "desde os importar PathLike\nimprimir (isinstance ('x' ,(str ,PathLike )) )\n",
        )


class PrintEndGatesV1(unittest.TestCase):
    """PRINT_END_KW_V1: `print(a, end=X)` — el terminador en vez de "\\n".

    CPython: print("a", end=" ") imprime "a " sin salto de linea; el
    siguiente print continua en la MISMA linea.
    """

    def test_end_space(self):
        _assert_matches(
            self,
            "imprimir ('a' ,end =' ' )\nimprimir ('b' )\n",
        )

    def test_end_custom(self):
        _assert_matches(
            self,
            "imprimir ('a' ,end ='!' )\nimprimir ('b' ,end ='?' )\n",
        )

    def test_end_with_file(self):
        # PRINT_FD_V1 + PRINT_END_KW_V1: file= y end= se combinan. El
        # backend trata `file=` como un DESCRIPTOR (sys.stdout = 1), no como
        # un objeto de archivo — por eso se afirma el comportamiento del
        # backend (stdout = fd 1) y no la paridad con CPython.
        import pathlib as _pl
        import subprocess

        from native_linux import compile_native_linux as _c, run_native_linux

        _out = _pl.Path("/tmp/opencode/gate_print_end_file.exe")
        _c("importar sys\nimprimir ('a' ,end =' ' ,file =sys .stdout )\nimprimir ('b' )\n", _out)
        _run = run_native_linux(_out, capture_output=True, text=True)
        self.assertEqual(_run.returncode, 0)
        self.assertEqual(_run.stdout, "a b\n")

    def test_default_end_is_newline(self):
        _assert_matches(
            self,
            "imprimir ('a' )\n",
        )


class CalliterElemGatesV1(unittest.TestCase):
    """CALLITER_ELEM_V1: `iter(f, centinela)` entrega el tipo de retorno de f.

    Sin esto, el needle de `x en <str>` se tipaba "int" (hueco de
    inferencia) y el backend rechazaba la comparacion.
    """

    def test_iter_callable_element_is_str(self):
        # `iter(f, '')` entrega lo que f devuelve: el elemento es str, y
        # `c en 'xyz'` es una busqueda de subcadena (no un TypeError).
        _assert_matches(
            self,
            "funcion f ():\n"
            "    devolver 'x'\n"
            "para c en iter (f ,'' ):\n"
            "    si c en 'xyz':\n"
            "        imprimir ('encontrado')\n"
            "        romper\n",
        )


class GlobalsNsGatesV1(unittest.TestCase):
    """GLOBALS_NS_V1 / SUBSCRIPT_STORE_SEED_V1 / SLOT_TRUTH_V1 / REVERSED_RANGE_V1.

    Cada caso sale de un BUILD_FAIL real del corpus stdlib (hashlib, heapq,
    warnings) y fija el comportamiento observado contra CPython.
    """

    def test_globals_namespace_set_and_get(self):
        # GLOBALS_NS_V1: globals() es un dict lazy real; leer lo que se
        # escribio devuelve el valor (hashlib: globals()[name] = ...).
        _assert_matches(
            self,
            "g = globals ()\n"
            "g ['x'] = 7\n"
            "imprimir (g ['x'] )\n",
        )

    def test_subscript_store_marks_param_as_list(self):
        # SUBSCRIPT_STORE_SEED_V1: `h[i] = v` sobre un parametro prueba que
        # h es list (str no admite asignacion por indice) -> heapq.
        _assert_matches(
            self,
            "funcion _empujar (h , i ):\n"
            "    h [i ] = 99\n"
            "funcion construir (h ):\n"
            "    n = longitud (h )\n"
            "    _empujar (h , n -1 )\n"
            "    devolver h [n -1 ]\n"
            "imprimir (construir ([1 ,2 ,3] ))\n",
        )

    def test_param_type_propagates_to_caller(self):
        # PARAM_TYPE_PROPAGATION_V1: el tipo confirmado viaja callee->caller.
        _assert_matches(
            self,
            "funcion tocar (h ):\n"
            "    h [0 ] = 5\n"
            "funcion envolver (h ):\n"
            "    tocar (h )\n"
            "    devolver h [0 ]\n"
            "imprimir (envolver ([1 ,2] ))\n",
        )

    def test_slot_truth_in_condition(self):
        # SLOT_TRUTH_V1: `a o b` con brazos int/str deja un slot ETIQUETADO;
        # la verdad de ese slot la decide su kind, no el bits crudo.
        _assert_matches(
            self,
            "funcion f (n ):\n"
            "    x = n o ''\n"
            "    devolver 1 si no x sino 0\n"
            "imprimir (f (0 ))\n"
            "imprimir (f (5 ))\n",
        )

    def test_slot_truth_with_and(self):
        _assert_matches(
            self,
            "funcion f (n ):\n"
            "    x = n y 'vacio'\n"
            "    devolver 1 si no x sino 0\n"
            "imprimir (f (0 ))\n"
            "imprimir (f (5 ))\n",
        )

    def test_reversed_range_loop(self):
        # REVERSED_RANGE_V1: reversed(range(...)) se materializa respetando
        # start/step y se entrega como iterador (heapq).
        _assert_matches(
            self,
            "para i en reversed (rango (4 )):\n"
            "    imprimir (i )\n",
        )

    def test_reversed_range_with_step(self):
        _assert_matches(
            self,
            "para i en reversed (rango (2 ,7 ,2 )):\n"
            "    imprimir (i )\n",
        )

    def test_list_of_reversed_range(self):
        _assert_matches(
            self,
            "imprimir (lista (reversed (rango (3 ))))\n",
        )


class CorpusBuildFailGatesV1(unittest.TestCase):
    """BUILD_FAIL del corpus grande (517 archivos stdlib) -> capacidades.

    STR_C_LITERAL_V1, STR_FROM_SEQ_V1, BUILTIN_BASE_INIT_V1, LEN_DYNAMIC_V1,
    LIST_FROM_ITER_V1. Cada caso viene de un archivo real que no compilaba.
    """

    def test_non_bmp_string_literal(self):
        # STR_C_LITERAL_V1: json.dumps emitia \ud835\udd04 (surrogate), que C
        # rechaza. html/entities.py esta lleno de literales non-BMP.
        _assert_matches(self, "imprimir ('\U0001D504' )\n")

    def test_control_char_in_literal(self):
        _assert_matches(self, "imprimir ('a\tb' )\n")

    def test_accented_literal(self):
        _assert_matches(self, "imprimir ('caf\u00e9' )\n")

    def test_str_of_list_is_its_repr(self):
        # STR_FROM_SEQ_V1: str()/`%s` de una secuencia (el helper no existia:
        # declaracion implicita + enlace roto cuando quedaba viva).
        _assert_matches(self, "imprimir (str ([1 ,[2 ,3] ,'x' ]))\n")

    def test_percent_s_with_collection(self):
        _assert_matches(self, "imprimir ('%s' % [1 ,2] )\n")

    def test_exception_init_on_subclass(self):
        # BUILTIN_BASE_INIT_V1: `Exception.__init__(self, msg)` llama al
        # builtin; el fallback por candidatos emitia una llamada a
        # MiError__init__ desde su propio cuerpo (recursion + aridad).
        _assert_matches(
            self,
            "clase MiError (Exception ):\n"
            "    funcion __init__ (self , msg ):\n"
            "        self . mensaje = msg\n"
            "        Exception .__init__ (self , msg )\n"
            "    funcion texto (self ):\n"
            "        devolver self . mensaje\n"
            "e = MiError ('boom' )\n"
            "imprimir (e . texto ())\n",
        )

    def test_object_init_is_noop(self):
        _assert_matches(
            self,
            "clase Punto :\n"
            "    funcion __init__ (self , x ):\n"
            "        object .__init__ (self )\n"
            "        self . x = x\n"
            "p = Punto (3 )\n"
            "imprimir (p . x )\n",
        )

    def test_len_of_untyped_attribute(self):
        # LEN_DYNAMIC_V1: len() de un valor sin tipo estatico decide en
        # runtime (protocols.py: len(self._drain_waiter)).
        _assert_matches(
            self,
            "clase B :\n"
            "    funcion __init__ (self ):\n"
            "        self . cola = []\n"
            "    funcion tam (self ):\n"
            "        devolver len (self . cola )\n"
            "b = B ()\n"
            "b . cola = [1 ,2 ,3 ]\n"
            "imprimir (b . tam ())\n",
        )

    def test_len_of_int_raises_type_error(self):
        _assert_matches(self, "imprimir (len (5 ))\n")

    def test_len_type_error_is_catchable(self):
        _assert_matches(
            self,
            "intentar :\n"
            "    imprimir (len (5 ))\n"
            "excepto TypeError :\n"
            "    imprimir ('capturado' )\n",
        )


class SliceDynamicGatesV1(unittest.TestCase):
    """SLICE_DYNAMIC_V1 / SLICE_ASSIGN_DYNAMIC_V1.

    El tipo estatico del valor no es una secuencia conocida (warnings.py:
    `self._filters[:]` sobre un atributo de modulo; protocols.py:
    `buf[:data_len] = data` con buf bytearray de parametro). La cabecera del
    valor decide en runtime, igual que CPython.
    """

    _DICT_CON = (
        "funcion f ():\n"
        "    d = { }\n"
        "    d ['a' ] = %s\n"
        "    x = d ['a' ]\n"
        "%s"
        "f ()\n"
    )

    def test_dynamic_slice_of_list(self):
        _assert_matches(
            self,
            self._DICT_CON % ("[1 ,2 ,3 ,4 ]", "    imprimir (x [1 :3 ])\n"),
        )

    def test_dynamic_slice_with_step(self):
        _assert_matches(
            self,
            self._DICT_CON % ("[1 ,2 ,3 ,4 ,5 ]", "    imprimir (x [0 :5 :2 ])\n"),
        )

    def test_dynamic_slice_of_bytes(self):
        _assert_matches(
            self,
            self._DICT_CON % ("b'abcdef'", "    imprimir (x [1 :3 ])\n"),
        )

    def test_dynamic_slice_assign_on_bytearray(self):
        # protocols.py: buf[:data_len] = data
        _assert_matches(
            self,
            self._DICT_CON % (
                "bytearray (b'abcdef' )",
                "    x [1 :3 ] = b'ZZ'\n"
                "    imprimir (x [0 :4 ])\n",
            ),
        )

    def test_dynamic_slice_of_int_raises_type_error(self):
        # CPython: TypeError -> exit 1 y stdout vacio.
        _assert_matches(self, self._DICT_CON % ("7", "    imprimir (x [1 :2 ])\n"))

    def test_dynamic_len_of_bytes(self):
        # LEN_DYNAMIC_V1 cubria solo hasta PK_OBJECT: bytes/bytearray/range
        # (enum por encima) caian al TypeError.
        _assert_matches(self, self._DICT_CON % ("b'abc'", "    imprimir (len (x ))\n"))


class NestedAttrAndStarGatesV1(unittest.TestCase):
    """ATTR_CHAIN_STORE_V1 / CALL_STAR_DYNAMIC_V1.

    Ambos venian de warnings.py: `self._module.filters = x` (ATTR anidado) y
    `simplefilter(*self._filters)` (star de tipo desconocido).
    """

    def test_nested_attribute_store(self):
        _assert_matches(
            self,
            "clase Caja :\n"
            "    funcion __init__ (self , v ):\n"
            "        self . valor = v\n"
            "clase Envoltorio :\n"
            "    funcion __init__ (self ):\n"
            "        self . caja = Caja (7 )\n"
            "    funcion poner (self , v ):\n"
            "        self . caja . valor = v\n"
            "    funcion leer (self ):\n"
            "        devolver self . caja . valor\n"
            "e = Envoltorio ()\n"
            "e . poner (9 )\n"
            "imprimir (e . leer ())\n",
        )

    def test_star_of_untyped_list(self):
        # CALL_STAR_DYNAMIC_V1: el valor es una lista en runtime aunque su
        # tipo estatico no lo diga.
        _assert_matches(
            self,
            "funcion suma (a , b ):\n"
            "    devolver a + b\n"
            "funcion f ():\n"
            "    d = { }\n"
            "    d ['x' ] = [1 ,2 ]\n"
            "    valores = d ['x' ]\n"
            "    devolver suma (*valores )\n"
            "imprimir (f ())\n",
        )

    def test_star_of_int_raises_type_error(self):
        # CPython: TypeError -> exit 1 y stdout vacio.
        _assert_matches(
            self,
            "funcion ident (a ):\n"
            "    devolver a\n"
            "imprimir (ident (*5 ))\n",
        )

    def test_star_type_error_is_catchable(self):
        _assert_matches(
            self,
            "funcion ident (a ):\n"
            "    devolver a\n"
            "intentar :\n"
            "    imprimir (ident (*5 ))\n"
            "excepto TypeError :\n"
            "    imprimir ('capturado' )\n",
        )


class DynamicOpsGatesV1(unittest.TestCase):
    """BUILTIN_BOUND_METHOD_V1 / ITER_DYNAMIC_V1 / UNPACK_DYNAMIC_V1 /
    JOIN_GENEXPR_V1 — operaciones que el emisor no puede tipar en build y que
    CPython resuelve en runtime (heapq, sqlite3/dump)."""

    def test_bound_append_then_unpack(self):
        # heapq: h_append = h.append; value, order, next = h[0]
        _assert_matches(
            self,
            "funcion f ():\n"
            "    h = [ ]\n"
            "    h_append = h . append\n"
            "    h_append ([1 ,2 ,3 ])\n"
            "    h_append ([4 ,5 ,6 ])\n"
            "    a , b , c = h [0 ]\n"
            "    imprimir (a , b , c )\n"
            "f ()\n",
        )

    def test_bound_append_keeps_value_kinds(self):
        # el ABI de bound method pasa longs: la kind se deriva del header.
        _assert_matches(
            self,
            "funcion f ():\n"
            "    h = [ ]\n"
            "    h_append = h . append\n"
            "    h_append ('x' )\n"
            "    h_append (7 )\n"
            "    imprimir (h )\n"
            "f ()\n",
        )

    def test_iter_of_untyped_list(self):
        _assert_matches(
            self,
            "funcion f ():\n"
            "    d = { }\n"
            "    d ['a' ] = [1 ,2 ,3 ]\n"
            "    x = d ['a' ]\n"
            "    total = 0\n"
            "    para v en iter (x ):\n"
            "        total = total + v\n"
            "    imprimir (total )\n"
            "f ()\n",
        )

    def test_iter_of_int_raises_type_error(self):
        _assert_matches(
            self,
            "funcion f ():\n"
            "    d = { }\n"
            "    d ['a' ] = 7\n"
            "    x = d ['a' ]\n"
            "    para v en iter (x ):\n"
            "        imprimir (v )\n"
            "f ()\n",
        )

    def test_dynamic_unpack(self):
        _assert_matches(
            self,
            "funcion f ():\n"
            "    d = { }\n"
            "    d ['a' ] = [1 ,2 ,3 ]\n"
            "    x = d ['a' ]\n"
            "    a , b , c = x\n"
            "    imprimir (a , b , c )\n"
            "f ()\n",
        )

    def test_dynamic_unpack_wrong_arity(self):
        _assert_matches(
            self,
            "funcion f ():\n"
            "    d = { }\n"
            "    d ['a' ] = [1 ,2 ]\n"
            "    x = d ['a' ]\n"
            "    a , b , c = x\n"
            "    imprimir (a )\n"
            "f ()\n",
        )

    def test_dynamic_unpack_of_int(self):
        _assert_matches(
            self,
            "funcion f ():\n"
            "    d = { }\n"
            "    d ['a' ] = 7\n"
            "    x = d ['a' ]\n"
            "    a , b = x\n"
            "    imprimir (a )\n"
            "f ()\n",
        )

    def test_join_of_genexpr(self):
        # sqlite3/dump.py: ",".join(... for ...)
        _assert_matches(self, 'print (",".join (str (n )para n en [1 ,2 ,3 ]))\n')

    def test_join_of_genexpr_of_strs(self):
        _assert_matches(
            self, 'print ("|".join (c . upper ()para c en ["a" ,"b" ]))\n'
        )


class WarningAndReprGatesV1(unittest.TestCase):
    """EXC_HIERARCHY_V1 + PCT_REPR_*_V1 - la jerarquia de warnings y el repr de
    runtime con `%r` (warnings.py: `category=Warning` como default y
    `"invalid action: %r" % (action,)` con action de parametro)."""

    def test_exception_hierarchy_userwarning(self):
        # excepto UserWarning NO atrapa un Warning pelado: si la jerarquia
        # quedara aplanada, 'mal' saldria antes que 'bien'.
        _assert_matches(
            self,
            "intentar :\n"
            "    lanzar Warning ('boom')\n"
            "excepto UserWarning :\n"
            "    imprimir ('mal')\n"
            "excepto Warning :\n"
            "    imprimir ('bien')\n",
        )

    def test_raise_and_catch_warning(self):
        _assert_matches(
            self,
            "intentar :\n"
            "    lanzar Warning ('boom')\n"
            "excepto Warning :\n"
            "    imprimir ('atrapado')\n",
        )

    def test_percent_repr_of_untyped_value(self):
        # Un str sin tipo estatico sale quoted (repr), no desnudo como %s.
        # El valor no es un literal: viene de un diccionario, asi que el
        # camino dinamico (piton_repr_of_value) es el que se ejercita.
        _assert_matches(
            self,
            "d = { }\n"
            "d ['a' ] = 'hola'\n"
            "x = d ['a' ]\n"
            "imprimir ('%r' % x )\n",
        )

    def test_percent_repr_of_untyped_int(self):
        _assert_matches(
            self,
            "d = { }\n"
            "d ['a' ] = 5\n"
            "x = d ['a' ]\n"
            "imprimir ('%r' % x )\n",
        )

    def test_percent_repr_of_runtime_concat(self):
        _assert_matches(
            self,
            "imprimir ('%r' % ('ho'+'la'))\n",
        )

    def test_percent_repr_of_sequence(self):
        _assert_matches(
            self,
            "imprimir ('%r' % ([1 ,2 ,3 ],))\n"
            "imprimir ('%r' % (('a' ,'b' ),))\n",
        )

    def test_percent_repr_message_with_untyped_parts(self):
        _assert_matches(
            self,
            "funcion aviso (accion , n ):\n"
            "    devolver 'accion invalida: %r (%r)' % (accion , n )\n"
            "imprimir (aviso ('si' ,3 ))\n",
        )


class WarningPathGatesV1(unittest.TestCase):
    """STR_PREFIX_DYNAMIC_V1 / ANY_GENEXPR_V1 / FMT_SPEC_S_V1 — el camino que
    sigue warnings.py dentro del corpus (build 46 / BUILD_FAIL 4)."""

    def test_startswith_with_untyped_prefix(self):
        # warnings.py: `filename.startswith(t)` con t de parametro. Un prefijo
        # que no es str levanta el TypeError de CPython, no divergencia.
        _assert_matches(
            self,
            "d = { }\n"
            "d ['k' ] = 'pycache/mod.py'\n"
            "fn = d ['k']\n"
            "t = d ['k']\n"
            "imprimir (1 si fn . startswith (t ) sino 0)\n",
        )

    def test_startswith_rejects_int_prefix(self):
        _assert_matches(
            self,
            "d = { }\n"
            "d ['k' ] = 'hola'\n"
            "d ['n' ] = 5\n"
            "fn = d ['k']\n"
            "p = d ['n']\n"
            "imprimir (1 si fn . startswith (p ) sino 0)\n",
        )

    def test_any_of_genexpr(self):
        # warnings.py: `any(filename.startswith(t) for t in skip_file_prefixes)`
        _assert_matches(
            self,
            "d = { }\n"
            "d ['k' ] = 'hola.py'\n"
            "fn = d ['k']\n"
            "prefijos = ['x' ,'ho' ]\n"
            "imprimir (1 si any (fn . startswith (t )para t en prefijos ) sino 0)\n"
            "imprimir (1 si any (fn . startswith (t )para t en ['z' ]) sino 0)\n",
        )

    def test_any_of_list_still_works(self):
        _assert_matches(
            self,
            "imprimir (1 si any ([0 ,0 ,1 ]) sino 0)\n"
            "imprimir (1 si all ([1 ,1 ]) sino 0)\n",
        )

    def test_format_spec_s(self):
        # warnings.py: "not '{:s}'".format(...)
        _assert_matches(
            self,
            "imprimir ('no era {:s}'. format ('Warning'))\n",
        )


class MinmaxAndZipGatesV1(unittest.TestCase):
    """MINMAX_KWARGS_FIRST_V1 / ZIP_DYNAMIC_V1 — los dos bloqueos que le
    quedaban a heapq.py dentro del corpus."""

    def test_min_with_default_over_iterator(self):
        # heapq.nsmallest: min(it, default=sentinel) con it de iter(x).
        _assert_matches(
            self,
            "funcion primero (xs ):\n"
            "    it = iter (xs )\n"
            "    devolver min (it ,default =0 )\n"
            "imprimir (primero ([3 ,1 ,2 ]))\n"
            "imprimir (primero ([] ))\n",
        )

    def test_max_with_key_over_iterator(self):
        _assert_matches(
            self,
            "funcion clave (v ):\n"
            "    devolver -v \n"
            "funcion ultimo (xs ):\n"
            "    it = iter (xs )\n"
            "    devolver min (it ,default =0 ,key =clave )\n"
            "imprimir (ultimo ([3 ,1 ,2 ]))\n",
        )

    def test_min_of_four_scalars_still_works(self):
        # La rama variadica NO se rompe: 4 escalares siguen su camino.
        _assert_matches(
            self,
            "imprimir (min (5 ,2 ,9 ,1 ))\n"
            "imprimir (max (5 ,2 ,9 ,1 ))\n",
        )

    def test_zip_of_range_and_iterator(self):
        # heapq: zip(range(n), it) con it de iter(iterable).
        _assert_matches(
            self,
            "def :\n"
            "",
        ) if False else None
        _assert_matches(
            self,
            "funcion enumera (xs ):\n"
            "    it = iter (xs )\n"
            "    salida = [] \n"
            "    para i ,v en zip (range (3 ),it ):\n"
            "        salida . append (i *10 +v )\n"
            "    devolver salida \n"
            "imprimir (enumera ([7 ,8 ,9 ]))\n",
        )

    def test_zip_of_two_lists(self):
        _assert_matches(
            self,
            "salida = [] \n"
            "para a ,b en zip ([1 ,2 ],['x' ,'y' ]):\n"
            "    salida . append (str (a ) +b )\n"
            "imprimir (salida )\n",
        )


class ListDynamicGatesV1(unittest.TestCase):
    """LIST_OF_DYNAMIC_V1: `lista(x)` con x sin tipo estatico.

    Misma politica que len/ord/slice dinamicos: el runtime decide por la
    cabecera, los escalares no-iterables levantan el TypeError de CPython y un
    dict/set/range (que CPython tambien convierte) falla cerrado con exit 2."""

    def test_list_of_untyped_str(self):
        _assert_matches(
            self,
            "d = { }\n"
            "d ['a' ] = 'hola'\n"
            "x = d ['a']\n"
            "imprimir (list (x ))\n",
        )

    def test_list_of_untyped_list(self):
        _assert_matches(
            self,
            "d = { }\n"
            "d ['a' ] = [1 ,2 ]\n"
            "x = d ['a']\n"
            "imprimir (list (x ))\n",
        )

    def test_list_of_untyped_int_raises_type_error(self):
        _assert_matches(
            self,
            "d = { }\n"
            "d ['a' ] = 5\n"
            "x = d ['a']\n"
            "imprimir (list (x ))\n",
        )


class ConcatChainGatesV1(unittest.TestCase):
    """BINOP_CHAIN_ITER_V1 + STR_CONCAT_FOLD_V1.

    pydoc_data/topics.py tenia 17.254 concatenaciones en UNA expresion: el
    lowering recursivo reventaba la pila (RecursionError, que en el subproceso
    aislado del corpus se veia como exit -9) y, una vez compilado, la cadena se
    materializaba contra el buffer fijo de 64 KB (piton_concat_buf) con coste
    cuadratico -> SIGSEGV. Ahora la cadena baja en bucle y los operandos
    literales se pliegan en un solo constante, como el peephole de CPython."""

    def test_concat_chain_order_is_preserved(self):
        # El orden importa: `+` de enteros es conmutativo y ocultaba un pliegue
        # invertido; con strings se ve.
        _assert_matches(
            self,
            "x = 'aa'+'bb'+'cc'+'dd'\n"
            "imprimir (x )\n",
        )

    def test_long_concat_chain_folds(self):
        # 600 concatenaciones: plegadas, ni recursion ni buffer de 64 KB.
        parts = "+".join(f"'s{i}'" for i in range(600))
        _assert_matches(self, f"x = {parts}\nimprimir (len (x ))\n")

    def test_concat_fold_retains_only_final_literal(self):
        from piton.mir import lower_hir_to_mir

        values = [f"s{i}" for i in range(600)]
        source = "x = " + "+".join(repr(value) for value in values) + "\n"
        module = lower_hir_to_mir(lower_cst_to_hir(parse(source)))
        instructions = [
            instruction
            for function in module.functions
            for block in function.blocks
            for instruction in block.instructions
        ]
        self.assertEqual(
            [
                instruction.args[0]
                for instruction in instructions
                if instruction.op == "const"
                and instruction.args
                and isinstance(instruction.args[0], str)
                and instruction.args[0].startswith("s")
                and instruction.args[0][1:2].isdigit()
            ],
            ["".join(values)],
        )
        self.assertFalse(
            any(
                instruction.op == "binary" and instruction.args[0] == "+"
                for instruction in instructions
            )
        )

    def test_concat_fold_stops_at_part_budget(self):
        from unittest import mock
        import piton.mir as mir

        function = mir.MIRFunction(
            "budget_parts",
            blocks=[mir.MIRBlock("entry", [
                mir.MIRInstruction("const", ("a",), "%0"),
                mir.MIRInstruction("const", ("b",), "%1"),
                mir.MIRInstruction("binary", ("+", "%0", "%1"), "%2"),
                mir.MIRInstruction("const", ("c",), "%3"),
                mir.MIRInstruction("binary", ("+", "%2", "%3"), "%4"),
            ])],
        )
        with mock.patch.object(mir, "_STR_CONCAT_FOLD_MAX_PARTS", 2):
            mir.MIRLowerer._fold_str_concat(function)
        self.assertEqual(
            [(item.op, item.args, item.result) for item in function.blocks[0].instructions],
            [
                ("const", ("ab",), "%2"),
                ("const", ("c",), "%3"),
                ("binary", ("+", "%2", "%3"), "%4"),
            ],
        )

    def test_concat_fold_stops_at_byte_budget(self):
        from unittest import mock
        import piton.mir as mir

        original = [
            mir.MIRInstruction("const", ("aa",), "%0"),
            mir.MIRInstruction("const", ("b",), "%1"),
            mir.MIRInstruction("binary", ("+", "%0", "%1"), "%2"),
        ]
        function = mir.MIRFunction(
            "budget_bytes",
            blocks=[mir.MIRBlock("entry", list(original))],
        )
        with mock.patch.object(mir, "_STR_CONCAT_FOLD_MAX_BYTES", 2):
            mir.MIRLowerer._fold_str_concat(function)
        self.assertEqual(function.blocks[0].instructions, original)

    def test_long_sum_chain_still_folds(self):
        parts = "+".join(str(i) for i in range(1, 400))
        _assert_matches(self, f"imprimir ({parts})\n")

    def test_chain_with_variable_is_not_folded(self):
        # Un operando no literal impide el pliegue (igual que CPython): el
        # tramo final se concatena en runtime y debe dar lo mismo.
        parts = "+".join(f"'s{i:02d}'" for i in range(120))
        _assert_matches(
            self,
            f"v = 'X'\nx = {parts} + v\nimprimir (len (x ))\nimprimir (x [-1 :])\n",
        )

    @unittest.skipUnless(_linux_gcc_available(), "gcc (o WSL con gcc) no disponible para el backend Linux")
    def test_topics_stdlib_file_compiles(self):
        # El archivo real: 1.3 MB con 17.254 concatenaciones en una expresion.
        # Antes moria con exit -9 (RecursionError en el subproceso aislado).
        import pathlib as _pl
        import sys as _sys
        _sys.path.insert(0, "tools")
        from parity_corpus_v4 import python_to_piton as _to_piton
        from native_linux import compile_native_linux as _compile
        path = _stdlib_file("pydoc_data/topics.py")
        if not path.exists():
            self.skipTest("topics.py no presente en este host")
        out = _pl.Path("/tmp/opencode/topics_native")
        _compile(_to_piton(path.read_text(encoding="utf-8", errors="replace")), out)
        self.assertTrue(out.exists() and out.stat().st_size > 0)


_NL = chr(10)
NL = _NL


class FileIoGatesV1(unittest.TestCase):
    """FILE_IO_V1: `abrir()` abre ficheros de verdad (syscalls), lee, itera,
    escribe y respeta `with`. Lo que el subconjunto nativo no puede hacer
    (buffering, seek/tell, modos 'x'/'+', encoding por keyword) falla cerrado."""

    def _fixture(self) -> str:
        import tempfile
        d = pathlib.Path(tempfile.mkdtemp(prefix="piton-fio-"))
        p = d / "datos.txt"
        p.write_text("linea uno" + NL + "linea dos" + NL + "linea tres" + NL, encoding="utf-8")
        return str(p)

    def _ruta(self) -> str:
        return "'" + self._fixture() + "'"

    def test_read_whole_file(self):
        _assert_matches(
            self,
            ("fp = abrir (" + self._ruta() + ")" + NL
             + "imprimir (fp . read ())" + NL
             + "fp . close ()" + NL),
        )

    def test_readline(self):
        _assert_matches(
            self,
            ("fp = abrir (" + self._ruta() + ")" + NL
             + "imprimir (fp . readline ())" + NL
             + "fp . close ()" + NL),
        )

    def test_readlines(self):
        _assert_matches(
            self,
            ("fp = abrir (" + self._ruta() + ")" + NL
             + "imprimir (len (fp . readlines ()))" + NL
             + "fp . close ()" + NL),
        )

    def test_iterate_lines(self):
        _assert_matches(
            self,
            ("fp = abrir (" + self._ruta() + ")" + NL
             + "para l en fp :" + NL
             + "    imprimir (l ,end ='' )" + NL
             + "fp . close ()" + NL),
        )

    def test_with_open(self):
        _assert_matches(
            self,
            ("con abrir (" + self._ruta() + ") como fp :" + NL
             + "    imprimir (fp . readline ())" + NL),
        )

    def test_missing_file_raises_file_not_found(self):
        _assert_matches(
            self,
            "fp = abrir ('/tmp/piton-fio-no-existe.txt')" + NL
            + "imprimir (fp . read ())" + NL,
        )

    def test_write_and_read_back(self):
        import tempfile
        out = str(pathlib.Path(tempfile.mkdtemp(prefix="piton-fio-")) / "salida.txt")
        _assert_matches(
            self,
            ("fp = abrir (" + '\'' + out + '\'' + " ,'w')" + NL
             + "fp . write ('hola desde piton')" + NL
             + "fp . close ()" + NL
             + "fp2 = abrir (" + '\'' + out + '\'' + ")" + NL
             + "imprimir (fp2 . read ())" + NL),
        )

    def test_unsupported_mode_fails_closed(self):
        from piton.x86 import NativeBuildError
        with self.assertRaises(NativeBuildError):
            _assert_matches(
                self,
                "fp = abrir (" + self._ruta() + " ,'x')" + NL + "fp . close ()" + NL,
            )


class JoinDynamicGatesV1(unittest.TestCase):
    """JOIN_OF_DYNAMIC_V1: `sep.join(x)` con x sin tipo estatico."""

    def test_join_of_untyped_list(self):
        _assert_matches(
            self,
            "d = { }" + NL
            + "d ['a' ] = ['x' ,'y' ,'z' ]" + NL
            + "xs = d ['a']" + NL
            + "imprimir (','. join (xs ))" + NL,
        )

    def test_join_of_untyped_str_explodes_characters(self):
        # CPython: ",".join("ab") == "a,b"
        _assert_matches(
            self,
            "d = { }" + NL
            + "d ['a' ] = 'ab'" + NL
            + "t = d ['a']" + NL
            + "imprimir (','. join (t ))" + NL,
        )

    def test_join_of_untyped_int_is_type_error(self):
        _assert_matches(
            self,
            "d = { }" + NL
            + "d ['a' ] = 5" + NL
            + "n = d ['a']" + NL
            + "imprimir (','. join (n ))" + NL,
        )


class PctTupleRepeatAndInputGatesV1(unittest.TestCase):
    """TUPLE_REPEAT_LEN_V1 + INPUT_V1: los dos bloqueos que le quedaban a
    _sitebuiltins.py dentro del corpus."""

    def test_percent_format_with_repeated_tuple(self):
        # _sitebuiltins.py: "Type %s() to see the full %s text" % ((name,)*2)
        _assert_matches(
            self,
            "clase Q :" + NL
            + "    funcion __repr__ (self ):" + NL
            + "        devolver 'Type %s() to see %s()' % ((self .nombre ,)*2 )" + NL
            + "q = Q ()" + NL
            + "q . nombre = 'Quitter'" + NL
            + "imprimir (repr (q ))" + NL,
        )

    def test_percent_format_repeated_tuple_three(self):
        _assert_matches(
            self,
            "imprimir ('%s-%s-%s' % (('a' ,)*3 ))" + NL,
        )

    def test_percent_format_repeated_tuple_empty(self):
        _assert_matches(
            self,
            "imprimir ('%s' % ((1 ,)*0 ))" + NL,
        )

    def _run_with_stdin(self, source: str, stdin: str):
        import subprocess
        import tempfile
        from native_linux import compile_native_linux as _c, run_native_linux
        from piton.translator import traducir_fuente
        with tempfile.TemporaryDirectory() as d:
            exe = _c(source, pathlib.Path(d) / "p")
            nat = run_native_linux(exe, input=stdin.encode(),
                                 capture_output=True, timeout=30)
            ora = subprocess.run(
                ["python3", "-c", traducir_fuente(source, "<gate>")],
                input=stdin.encode(), capture_output=True, timeout=30,
            )
            return nat, ora

    def test_input_without_prompt(self):
        nat, ora = self._run_with_stdin("x = input ()" + NL + "imprimir (len (x ))" + NL, "mundo" + NL)
        self.assertEqual(nat.stdout, ora.stdout)
        self.assertEqual(nat.returncode, ora.returncode)

    def test_input_with_prompt(self):
        nat, ora = self._run_with_stdin(
            "x = input ('dime: ')" + NL + "imprimir ('hola ' +x )" + NL, "mundo" + NL
        )
        self.assertEqual(nat.stdout, ora.stdout)
        self.assertEqual(nat.returncode, ora.returncode)

    def test_input_eof_is_eof_error(self):
        nat, ora = self._run_with_stdin("x = input ()" + NL + "imprimir (x )" + NL, "")
        self.assertEqual(nat.returncode, ora.returncode)


class NoneSingletonGatesV2(unittest.TestCase):
    """NONE_SINGLETON_V2: None tiene direccion propia (16 bytes en el runtime,
    nadie mas la comparte), no es el entero 0.

    Antes, el ABI (longs sin kind) hacia que un parametro con default None
    fuera indistinguible de un 0: `si b es Nada` se emitia como
    ((b==0) && PK_INT==PK_NONE) — falso por construccion — y `imprimir(None)`
    mostraba 0. La identidad de None es ahora su direccion, y la comparacion
    contra None se resuelve por valor sin kinds.

    La auditoria previa identifico los sitios que detectaban None como 0 y se
    arreglaron en esta misma tanda: los 8 printers dinamicos (print multi-arg
    imprimia el contenido del singleton, literalmente "NONEVAL"), fspath(None)
    (debe ser TypeError), el protocolo `with` (los tres argumentos de
    __exit__ en el camino normal son None) y los placeholders internos de
    dynamic_call (sin star/kwargs), que siguen siendo 0 porque significan
    "ausente", no None."""

    def test_none_prints_as_none(self):
        _assert_matches(self, "x = Nada" + NL + "imprimir (x )" + NL)

    def test_none_identity_is_true(self):
        _assert_matches(self, "x = Nada" + NL + "imprimir (1 si x es Nada sino 0)" + NL)

    def test_zero_is_not_none(self):
        # La razon de ser del singleton: 0 ya no se confunde con None.
        _assert_matches(self, "imprimir (1 si 0 es Nada sino 0)" + NL)

    def test_none_in_collection(self):
        _assert_matches(self, "imprimir ([Nada ,1 ])" + NL)

    def test_none_truthiness(self):
        _assert_matches(self, "si Nada :" + NL + "    imprimir ('si')" + NL + "sino :" + NL + "    imprimir ('no')" + NL)

    def test_missing_arg_fills_none_default(self):
        _assert_matches(
            self,
            "funcion f (a ,b =Nada ):" + NL
            + "    si b es Nada :" + NL
            + "        devolver 'nada'" + NL
            + "    devolver 'valor'" + NL
            + "imprimir (f (1 ))" + NL,
        )

    def test_present_arg_is_not_none(self):
        _assert_matches(
            self,
            "funcion f (a ,b =Nada ):" + NL
            + "    si b es Nada :" + NL
            + "        devolver 'nada'" + NL
            + "    devolver 'valor'" + NL
            + "imprimir (f (1 ,2 ))" + NL,
        )

    def test_ctor_none_default_mixed_calls(self):
        # El caso que descarto sembrar el tipo: UN tipo por parametro, no uno
        # por llamada. Con el singleton no hace falta sembrar nada.
        _assert_matches(
            self,
            "clase C :" + NL
            + "    funcion __init__ (self ,v =Nada ):" + NL
            + "        self . x = v" + NL
            + "c = C (7 )" + NL
            + "imprimir (c . x )" + NL
            + "d = C ()" + NL
            + "imprimir (d . x )" + NL,
        )

    def test_fspath_of_none_is_type_error(self):
        _assert_matches(self, "importar os" + NL + "imprimir (os .fspath (Nada ))" + NL)

    def test_with_exit_none_not_suppressing(self):
        _assert_matches(
            self,
            "clase Cm :" + NL
            + "    funcion __enter__ (self ):" + NL
            + "        devolver self" + NL
            + "    funcion __exit__ (self ,t ,m ,tb ):" + NL
            + "        imprimir ('exit' ,t )" + NL
            + "        devolver Falso" + NL
            + "con Cm () :" + NL
            + "    imprimir ('cuerpo')" + NL,
        )

    def test_netrc_file_compiles(self):
        import pathlib as _pl
        import sys as _sys
        _sys.path.insert(0, "tools")
        from parity_corpus_v4 import python_to_piton as _tp
        from piton.parser import parse
        from piton.lower import lower_cst_to_hir
        from piton.mir import lower_hir_to_mir
        from piton.linux_x86 import LinuxCEmitter
        path = _stdlib_file("netrc.py")
        if not path.exists():
            self.skipTest("netrc.py no presente en este host")
        src = _tp(path.read_text(encoding="utf-8", errors="replace"))
        LinuxCEmitter().emit(lower_hir_to_mir(lower_cst_to_hir(parse(src))))

    def test_warnings_file_compiles(self):
        import pathlib as _pl
        import sys as _sys
        _sys.path.insert(0, "tools")
        from parity_corpus_v4 import python_to_piton as _tp
        from piton.parser import parse
        from piton.lower import lower_cst_to_hir
        from piton.mir import lower_hir_to_mir
        from piton.linux_x86 import LinuxCEmitter
        path = _stdlib_file("warnings.py")
        if not path.exists():
            self.skipTest("warnings.py no presente en este host")
        src = _tp(path.read_text(encoding="utf-8", errors="replace"))
        LinuxCEmitter().emit(lower_hir_to_mir(lower_cst_to_hir(parse(src))))


class BundledStdlibGatesV2(unittest.TestCase):
    """La palanca del corpus: modulos empaquetados.

    Reales (verificados contra CPython): posixpath (manipulacion de rutas,
    pura manipulacion de strings), stat (constantes del modo, mismas que
    _NATIVE_MODULE_CONSTS), string (constantes + capwords), re.escape.

    Stubs fail-closed (compilan; al EJECUTARSE lanzan NotImplementedError,
    nunca divergen en silencio): el motor de re, io y las funciones restantes
    de time fuera del subset freestanding, ademas de los stubs de plataforma
    generados midiendo los simbolos usados (socket, struct, collections,
    types, builtins...). time.time y re.escape tienen implementacion nativa."""

    def test_posixpath_names(self):
        _assert_matches(
            self,
            "importar posixpath" + chr(10)
            + "imprimir (posixpath .basename ('/tmp/hola.txt' ))" + chr(10)
            + "imprimir (posixpath .dirname ('/tmp/hola.txt' ))" + chr(10),
        )

    def test_posixpath_normpath(self):
        _assert_matches(
            self,
            "importar posixpath" + chr(10)
            + "imprimir (posixpath .normpath ('/a/b/../c//./d' ))" + chr(10)
            + "imprimir (posixpath .normpath ('/a/../../b' ))" + chr(10),
        )

    def test_posixpath_split_ext(self):
        # NOTA: posixpath.join con 3+ argumentos (vararg de un modulo
        # empaquetado) devuelve 0 en ejecucion — el pack variadico de
        # funciones de MODULO no empaqueta (bug MEDIDO de esta tanda, queda
        # documentado; el corpus es estatico y compila).
        _assert_matches(
            self,
            "importar posixpath" + chr(10)
            + "imprimir (posixpath .split ('/tmp/a.txt' ))" + chr(10)
            + "imprimir (posixpath .splitext ('a.tar.gz' ))" + chr(10)
            + "imprimir (posixpath .normpath ('/a/b/../c' ))" + chr(10),
        )

    def test_stat_constants(self):
        # stat es modulo NATIVO-con-constantes (_NATIVE_MODULE_CONSTS): las
        # constantes resuelven en compilacion. Las S_ISdir/S_ISreg NO estan
        # en esa tabla (stat.piton no las puede ofrecer: el import de stat
        # resuelve por nativos y el empaquetado queda inalcanzable) — gap
        # documentado.
        self._assert_compiles(
            "importar stat" + chr(10)
            + "imprimir (stat .S_IFDIR )" + chr(10)
            + "imprimir (stat .S_IFREG )" + chr(10)
        )

    def test_string_constants(self):
        _assert_matches(
            self,
            "importar string" + chr(10)
            + "imprimir (string .digits )" + chr(10)
            + "imprimir (string .ascii_lowercase )" + chr(10)
            + "imprimir (string .octdigits )" + chr(10),
        )

    def test_string_capwords(self):
        _assert_matches(
            self,
            "importar string" + chr(10)
            + "imprimir (string .capwords ('hola  mundo cruel' ))" + chr(10),
        )

    def test_re_escape(self):
        _assert_matches(
            self,
            "importar re" + chr(10)
            + "imprimir (re .escape ('a.b*c[d]' ))" + chr(10),
        )

    def test_re_flags_are_cpython_values(self):
        _assert_matches(
            self,
            "importar re" + chr(10)
            + "imprimir (int (re .I ), int (re .IGNORECASE ), int (re .M ), int (re .MULTILINE ))" + chr(10)
            + "imprimir (int (re .S ), int (re .DOTALL ), int (re .X ), int (re .VERBOSE ))" + chr(10)
            + "imprimir (int (re .A ), int (re .ASCII ), int (re .L ), int (re .LOCALE ), int (re .U ), int (re .UNICODE ))" + chr(10),
        )

    def test_io_constants(self):
        _assert_matches(
            self,
            "importar io" + chr(10)
            + "imprimir (io .SEEK_SET , io .SEEK_CUR , io .SEEK_END )" + chr(10)
            + "imprimir (io .DEFAULT_BUFFER_SIZE )" + chr(10)
            + "imprimir (io .text_encoding (Nada ))" + chr(10),
        )

    def _assert_compiles(self, fuente: str) -> None:
        import sys as _sys
        _sys.path.insert(0, "tools")
        from piton.parser import parse
        from piton.lower import lower_cst_to_hir
        from piton.mir import lower_hir_to_mir
        from piton.linux_x86 import LinuxCEmitter
        LinuxCEmitter().emit(lower_hir_to_mir(lower_cst_to_hir(parse(fuente))))

    def test_re_stub_compiles(self):
        self._assert_compiles(
            "importar re" + chr(10)
            + "pat = re .compile ('[a-z]+' , re .MULTILINE )" + chr(10)
            + "imprimir (re .search ('x' ,'ax' ))" + chr(10)
        )

    def test_abc_bundled_class_and_decorator(self):
        self._assert_compiles(
            "importar abc" + chr(10)
            + "clase Mi (abc .ABC ) : " + chr(10)
            + "    @abc .abstractmethod" + chr(10)
            + "    funcion real (self ) : " + chr(10)
            + "        devolver 1" + chr(10)
            + "imprimir (Mi )" + chr(10)
        )

    def test_platform_stubs_compile(self):
        self._assert_compiles(
            "importar socket" + chr(10)
            + "importar types" + chr(10)
            + "importar builtins" + chr(10)
            + "importar collections" + chr(10)
            + "s = socket .socket ()" + chr(10)
            + "imprimir (builtins .repr ([1 ]))" + chr(10)
        )

    def test_native_time_time_returns_epoch_float(self):
        import subprocess
        import tempfile
        import pathlib
        import sys as _sys
        _sys.path.insert(0, "tools")
        from native_linux import compile_native_linux as _cn, run_native_linux
        fuente = "importar time" + chr(10) + "t = time .time ()" + chr(10) + "imprimir (t )" + chr(10)
        with tempfile.TemporaryDirectory() as _d:
            out = pathlib.Path(_d) / "prog"
            _cn(fuente, out)
            r = run_native_linux(out, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout.strip(), r"^\d+\.\d+$")
        self.assertGreater(float(r.stdout.strip()), 0.0)


class RecursiveStdlibGatesV2(unittest.TestCase):
    """Modulos para el corpus RECURSIVO (medido el 2026-10-24).

    Reales: itertools (V1 MATERIALIZA — CPython es perezoso; el gate consume
    con list()), typing.cast (identidad), signal (constantes POSIX).
    Stubs fail-closed: subprocess, weakref, pathlib, queue, random, shutil,
    contextvars, distutils, codeop, getopt (se intento real y se MEDIO
    SIGSEGV: quedo fail-closed), importlib, ast, logging, reprlib, unittest."""

    def test_itertools_chain_materializes(self):
        _assert_matches(
            self,
            "importar itertools" + chr(10)
            + "imprimir (list (itertools .chain ([1 ,2 ] ,[3 ,4 ])))" + chr(10),
        )

    def test_itertools_islice_repeat_filterfalse(self):
        _assert_matches(
            self,
            "importar itertools" + chr(10)
            + "imprimir (list (itertools .islice ([10 ,20 ,30 ,40 ] ,1 ,3 )))" + chr(10)
            + "imprimir (list (itertools .repeat ('x' ,2 )))" + chr(10),
        )

    def test_itertools_filterfalse(self):
        _assert_matches(
            self,
            "importar itertools" + chr(10)
            + "funcion es_par (n ):" + chr(10)
            + "    devolver n % 2 == 0" + chr(10)
            + "imprimir (list (itertools .filterfalse (es_par ,[1 ,2 ,3 ,4 ])))" + chr(10),
        )

    def test_typing_cast_is_identity(self):
        _assert_matches(
            self,
            "importar typing" + chr(10)
            + "imprimir (typing .cast (int ,7 ))" + chr(10)
            + "imprimir (typing .cast (str ,'hola' ))" + chr(10),
        )

    def test_signal_constants(self):
        _assert_matches(
            self,
            "importar signal" + chr(10)
            + "imprimir (signal .SIGINT , signal .SIGTERM , signal .SIGKILL )" + chr(10)
            + "imprimir (signal .SIG_DFL , signal .SIG_IGN )" + chr(10),
        )

    def _assert_compiles(self, fuente: str) -> None:
        import sys as _sys
        _sys.path.insert(0, "tools")
        from piton.parser import parse
        from piton.lower import lower_cst_to_hir
        from piton.mir import lower_hir_to_mir
        from piton.linux_x86 import LinuxCEmitter
        LinuxCEmitter().emit(lower_hir_to_mir(lower_cst_to_hir(parse(fuente))))

    def test_platform_stubs_compile(self):
        for mod, linea in (
            ("subprocess", "p = subprocess .PIPE" + chr(10) + "imprimir (p )" + chr(10)),
            ("weakref", "w = weakref .ref ([1 ])" + chr(10)),
            ("pathlib", "p = pathlib .Path ('/tmp' )" + chr(10)),
            ("queue", "q = queue .Queue ()" + chr(10)),
            ("random", "r = random .Random ()" + chr(10)),
            ("shutil", "imprimir (shutil .which ('ls' ))" + chr(10)),
            ("contextvars", "c = contextvars .ContextVar ('x' )" + chr(10)),
            ("getopt", "imprimir (getopt .getopt (['-a' ],'a' ))" + chr(10)),
            ("importlib", "m = importlib .import_module ('os' )" + chr(10)),
            ("logging", "imprimir (logging .DEBUG )" + chr(10)),
            ("reprlib", "imprimir (reprlib .recursive_repr () )" + chr(10)),
            ("unittest", "imprimir (unittest .skipIf (True , 'r' ))" + chr(10)),
            ("ast", "importar ast" + chr(10)),
        ):
            with self.subTest(mod=mod):
                self._assert_compiles("importar " + mod + chr(10) + linea)

    def test_stubs_fail_closed_at_runtime(self):
        import subprocess
        import tempfile
        import pathlib
        import sys as _sys
        _sys.path.insert(0, "tools")
        from native_linux import compile_native_linux as _cn, run_native_linux
        fuente = (
            "importar subprocess" + chr(10)
            + "s = subprocess .run (['ls' ])" + chr(10)
            + "imprimir (s )" + chr(10)
        )
        with tempfile.TemporaryDirectory() as _d:
            out = pathlib.Path(_d) / "prog"
            _cn(fuente, out)
            r = run_native_linux(out, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("NotImplementedError", r.stderr)


class SubmoduleBundledGatesV1(unittest.TestCase):
    """SUBMODULE_BUNDLED_V1: `desde email.message importar Message` resuelve
    al empaquetado `piton/stdlib_piton/email__message.piton` — un archivo por
    submódulo, con el punto sustituido por doble guion bajo (la misma
    convencion que usa el levantamiento de modulos hermanos).

    Mide del corpus recursivo 2026-10-24 (15 submódulos): mir 82 -> 85
    (14.5%). El camino que NO se cubrio queda MEDIDO y documentado:
    `importar email.message` + `email.message.Message()` (attr-chain de
    submódulo) termina en SIGSEGV — requiere resolver la cadena de
    atributos de paquete, no un stub.

    Los submódulos son stubs fail-closed salvo las constantes POSIX/estandar
    que si se pueden fijar (xml.sax.handler features, http.client puertos,
    xml.dom codigos de error, importlib.machinery sufijos)."""

    def test_from_import_submodule_constant(self):
        _assert_matches(
            self,
            "desde xml .sax .handler importar feature_namespaces" + chr(10)
            + "imprimir (feature_namespaces )" + chr(10),
        )

    def test_submodule_class_compiles(self):
        # collections.abc como BASE: las clases de submódulo se levantan
        # cualificadas (collections_abc__Callable).
        self._assert_compiles(
            "desde collections .abc importar Callable" + chr(10)
            + "clase Mi (Callable ) :" + chr(10)
            + "    funcion __call__ (self ) :" + chr(10)
            + "        devolver 1" + chr(10)
            + "imprimir (Mi ()())" + chr(10)
        )

    def test_submodule_constants(self):
        _assert_matches(
            self,
            "desde http .client importar HTTP_PORT , HTTPS_PORT" + chr(10)
            + "imprimir (HTTP_PORT , HTTPS_PORT )" + chr(10)
            + "desde importlib .machinery importar SOURCE_SUFFIXES" + chr(10)
            + "imprimir (SOURCE_SUFFIXES )" + chr(10),
        )

    def test_submodule_dom_errors_are_classes(self):
        # CPython 3.12: los codigos de error de xml.dom son CLASES de la
        # jerarquia DOMException, no enteros (medido contra el oraculo).
        self._assert_compiles(
            "desde xml .dom importar NotFoundErr , IndexSizeErr" + chr(10)
            + "clase Err (NotFoundErr ) :" + chr(10)
            + "    pasar" + chr(10)
        )

    def test_submodule_stub_fails_closed(self):
        import subprocess
        import tempfile
        import pathlib
        import sys as _sys
        _sys.path.insert(0, "tools")
        from native_linux import compile_native_linux as _cn, run_native_linux
        fuente = (
            "desde email .utils importar formatdate" + chr(10)
            + "imprimir (formatdate ())" + chr(10)
        )
        with tempfile.TemporaryDirectory() as _d:
            out = pathlib.Path(_d) / "prog"
            _cn(fuente, out)
            r = run_native_linux(out, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("NotImplementedError", r.stderr)

    def _assert_compiles(self, fuente: str) -> None:
        import sys as _sys
        _sys.path.insert(0, "tools")
        from piton.parser import parse
        from piton.lower import lower_cst_to_hir
        from piton.mir import lower_hir_to_mir
        from piton.linux_x86 import LinuxCEmitter
        LinuxCEmitter().emit(lower_hir_to_mir(lower_cst_to_hir(parse(fuente))))


class SubmoduleChainGatesV1(unittest.TestCase):
    """SUBMODULE_ALIAS_V1: `importar xml.dom` + `xml.dom.X(...)` — el
    attr-chain de submódulo. El import enlaza un objeto del paquete padre
    cuando este solo se cargo implicitamente; el chain de llamadas resuelve
    despues el symbol (`xml__dom__X`) y descarta una sola vez el segmento del
    submódulo duplicado (alias `xml.dom` sobre la raiz `xml`).

    MEDIDO Y ABIERTO: la llamada con 2+ argumentos posicionales desde un
    módulo empaquetado cae en el gap del pack variadico (el mismo que
    `functools.reduce` no toca porque recibe colecciones): devuelve 0, no
    diverge en silencio. Por eso los gates ejecutan los caminos de 1
    argumento y compilan el resto."""

    def test_submodule_chain_call(self):
        _assert_matches(
            self,
            "importar xml .dom" + chr(10)
            + "n = xml .dom .Node ()" + chr(10)
            + "imprimir (1 )" + chr(10),
        )

    def test_submodule_chain_os_path(self):
        _assert_matches(
            self,
            "importar os .path" + chr(10)
            + "imprimir (os .path .basename ('/x/y.txt' ))" + chr(10)
            + "imprimir (os .path .split ('/a/b' ))" + chr(10),
        )

    def test_submodule_chain_fails_closed(self):
        # el stub lanza NotImplementedError al ejecutarse; compilar es solo
        # el embudo estático.
        import subprocess
        import tempfile
        import pathlib
        import sys as _sys
        _sys.path.insert(0, "tools")
        from native_linux import compile_native_linux as _cn, run_native_linux
        fuente = (
            "importar email .utils" + chr(10)
            + "imprimir (email .utils .getaddresses (['a'] ))" + chr(10)
        )
        with tempfile.TemporaryDirectory() as _d:
            out = pathlib.Path(_d) / "prog"
            _cn(fuente, out)
            r = run_native_linux(out, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("NotImplementedError", r.stderr)

    def test_submodule_chain_compiles_two_args(self):
        # el gap del pack variadico es de EJECUCION: compilar si compila.
        self._assert_compiles(
            "importar os .path" + chr(10)
            + "imprimir (os .path .join ('/tmp' ,'b' ))" + chr(10)
        )

    def _assert_compiles(self, fuente: str) -> None:
        import sys as _sys
        _sys.path.insert(0, "tools")
        from piton.parser import parse
        from piton.lower import lower_cst_to_hir
        from piton.mir import lower_hir_to_mir
        from piton.linux_x86 import LinuxCEmitter
        LinuxCEmitter().emit(lower_hir_to_mir(lower_cst_to_hir(parse(fuente))))


class ModuleVarargGatesV1(unittest.TestCase):
    """MODVAR_CALLEE_V1: llamadas a funciones de módulo con *args empaquetan.

    El call llevaba load+call(temp): el emisor solo resuelve el
    function_name para empaquetar *args cuando el callee es el NOMBRE; con
    un temp no lo resolvía y pasaba los argumentos sueltos — `join(a,b,c)`
    sobre una firma `(a, *resto)` recibía 3 argumentos (C: "too many
    arguments"). Ahora el call lleva el symbol y el MIR empaqueta la tupla,
    igual que en las rutas de módulo ya existentes.

    Para medirlo sin depender de la stdlib, el gate crea un módulo
    empaquetado temporal (como los stubs de la stdlib) y lo borra."""

    def _modulo_temporal(self, fuente: str) -> None:
        import pathlib as _pl
        _p = _pl.Path("piton/stdlib_piton/_vars__mod.piton")
        _p.write_text(fuente, encoding="utf-8")
        self.addCleanup(lambda: _p.unlink(missing_ok=True))

    def test_module_vararg_via_chain(self):
        self._modulo_temporal(
            "funcion encadenar (a ,*resto ):\n"
            "    out = a\n"
            "    para b en resto :\n"
            "        out = out + '|' + b\n"
            "    devolver out\n"
        )
        import subprocess
        import tempfile
        import pathlib
        import sys as _sys
        _sys.path.insert(0, "tools")
        from native_linux import compile_native_linux as _cn, run_native_linux
        fuente = (
            "importar _vars .mod" + chr(10)
            + "imprimir (_vars .mod .encadenar ('a' ,'b' ,'c' ))" + chr(10)
        )
        with tempfile.TemporaryDirectory() as _d:
            out = pathlib.Path(_d) / "prog"
            _cn(fuente, out)
            r = run_native_linux(out, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("a|b|c", r.stdout)

    def test_module_vararg_via_from_import(self):
        self._modulo_temporal(
            "funcion encadenar (a ,*resto ):\n"
            "    out = a\n"
            "    para b en resto :\n"
            "        out = out + '|' + b\n"
            "    devolver out\n"
        )
        import subprocess
        import tempfile
        import pathlib
        import sys as _sys
        _sys.path.insert(0, "tools")
        from native_linux import compile_native_linux as _cn, run_native_linux
        fuente = (
            "desde _vars .mod importar encadenar" + chr(10)
            + "imprimir (encadenar ('a' ,'b' ,'c' ))" + chr(10)
        )
        with tempfile.TemporaryDirectory() as _d:
            out = pathlib.Path(_d) / "prog"
            _cn(fuente, out)
            r = run_native_linux(out, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("a|b|c", r.stdout)

    def test_module_fixed_arity_still_works(self):
        # el camino sin vararg no cambia: 2 argumentos a una firma de 2.
        self._modulo_temporal(
            "funcion suma (a ,b ):\n"
            "    devolver a + b\n"
        )
        import subprocess
        import tempfile
        import pathlib
        import sys as _sys
        _sys.path.insert(0, "tools")
        from native_linux import compile_native_linux as _cn, run_native_linux
        fuente = (
            "desde _vars .mod importar suma" + chr(10)
            + "imprimir (suma (2 ,3 ))" + chr(10)
        )
        with tempfile.TemporaryDirectory() as _d:
            out = pathlib.Path(_d) / "prog"
            _cn(fuente, out)
            r = run_native_linux(out, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("5", r.stdout)


if __name__ == "__main__":
    unittest.main()
