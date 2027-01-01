"""Security regressions for bounded native tokenization."""
import unittest

from piton.lexer import Lexer, Token, TokenType, tokenize
from piton.parser import ParseError, parse


class LexerSecurityTests(unittest.TestCase):
    def test_non_ascii_identifier_characters_are_consumed_as_errors(self) -> None:
        cases = {
            "ñ = 1\n": [(TokenType.ERROR, "ñ")],
            "变量 = 1\n": [(TokenType.ERROR, "变"), (TokenType.ERROR, "量")],
            "nombreñ = 1\n": [(TokenType.NAME, "nombre"), (TokenType.ERROR, "ñ")],
        }
        for source, expected_prefix in cases.items():
            with self.subTest(source=source):
                tokens = tokenize(source)
                self.assertEqual(
                    [(token.type, token.value) for token in tokens[:len(expected_prefix)]],
                    expected_prefix,
                )
                self.assertEqual(tokens[-1].type, TokenType.ENDMARKER)
                with self.assertRaises(ParseError):
                    parse(source)

    def test_ascii_identifier_behavior_is_preserved(self) -> None:
        tokens = tokenize("nombre_2 = 1\n")
        self.assertEqual((tokens[0].type, tokens[0].value), (TokenType.NAME, "nombre_2"))

    def test_stalled_reader_raises_instead_of_looping(self) -> None:
        class StalledLexer(Lexer):
            def _next_token(self) -> Token:
                return Token(TokenType.NAME, "", self.line, self.col, self.pos, self.pos)

        with self.assertRaisesRegex(RuntimeError, "no avanzó"):
            StalledLexer("x").tokenize()

    def test_token_budget_stops_state_cycles(self) -> None:
        class CyclingLexer(Lexer):
            def _next_token(self) -> Token:
                self.pending_dedents = 1 - self.pending_dedents
                return Token(TokenType.NAME, "", self.line, self.col, self.pos, self.pos)

        with self.assertRaisesRegex(RuntimeError, "presupuesto de tokens"):
            CyclingLexer("x").tokenize()


if __name__ == "__main__":
    unittest.main()
