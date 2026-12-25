from __future__ import annotations

import hashlib
import json
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest
from unittest import mock

from piton.final_dashboard import build_dashboard
from piton.native_evidence import (
    EVIDENCE_GATES,
    ORACLE_FLAGS,
    inspect_windows_pe,
    load_windows_evidence,
)
from piton.x86 import NativeBuildError, Win64NasmEmitter, compile_native


ROOT = Path(__file__).resolve().parents[1]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_recorded_receipt(root: Path) -> tuple[Path, Path]:
    source = root / "untrusted.piton"
    source.write_text('importar os\nos.system("attacker-controlled")\n', encoding="utf-8")

    artifact = root / "untrusted.exe"
    image = bytearray(128)
    image[:2] = b"MZ"
    struct.pack_into("<I", image, 0x3C, 0x40)
    image[0x40:0x44] = b"PE\0\0"
    struct.pack_into("<H", image, 0x44, 0x8664)
    artifact.write_bytes(image)

    corpus = root / "corpus.py"
    corpus.write_text("# recorded corpus\n", encoding="utf-8")
    output = b"recorded output\n"
    receipt = {
        "schema": "piton-native-subset-evidence-v1",
        "source": {
            "path": source.name,
            "name": source.name,
            "sha256": _sha256(source),
        },
        "artifact": {
            "path": artifact.name,
            "format": "PE",
            "machine": "0x8664",
            "x86_64": True,
            "size": len(image),
            "sha256": _sha256(artifact),
            "imports": ["KERNEL32.dll"],
            "python_imports": [],
            "python_marker_in_image": False,
        },
        "native_observation": {
            "exit_code": 0,
            "stdout_hex": output.hex(),
            "stderr_hex": "",
            "environment": "empty",
        },
        "oracle_observation": {
            "implementation": "CPython",
            "version": "3.12.4",
            "flags": list(ORACLE_FLAGS),
            "exit_code": 0,
            "stdout_hex": output.hex(),
            "stderr_hex": "",
        },
        "native_corpus": {
            "path": corpus.name,
            "sha256": _sha256(corpus),
            "exit_code": 0,
            "test_count": 1,
            "stdout_hex": b"Ran 1 test in 0.001s\n\nOK\n".hex(),
            "stderr_hex": "",
        },
        "toolchain": {
            "nasm": "recorded nasm",
            "gcc": "recorded gcc",
            "objdump": "recorded objdump",
        },
        "gates": {gate: "PASS" for gate in EVIDENCE_GATES},
        "native_subset_1_0": "PASS",
        "windows_clean_machine_execution": "NOT_DEMONSTRATED",
    }
    report = root / "receipt.json"
    report.write_text(json.dumps(receipt), encoding="utf-8")
    return report, artifact


class NativeSubsetEvidenceTests(unittest.TestCase):
    def test_receipt_loading_is_passive_and_preserves_dashboard_evidence(self) -> None:
        with tempfile.TemporaryDirectory(prefix="piton-evidence-") as directory:
            report, _ = _write_recorded_receipt(Path(directory))
            with (
                mock.patch("piton.native_evidence.inspect_windows_pe") as inspect_pe,
                mock.patch("piton.native_evidence._observe") as observe,
                mock.patch("piton.native_evidence._run_native_corpus") as run_corpus,
                mock.patch("piton.native_evidence._tool_version") as tool_version,
                mock.patch("piton.native_evidence.subprocess.run") as run_process,
                mock.patch("piton.native_evidence.traducir_fuente") as translate,
            ):
                verified = load_windows_evidence(report)

            inspect_pe.assert_not_called()
            observe.assert_not_called()
            run_corpus.assert_not_called()
            tool_version.assert_not_called()
            run_process.assert_not_called()
            translate.assert_not_called()
            self.assertTrue(build_dashboard(verified)["native_subset_ready"])

    def test_passive_loading_still_rejects_tampered_artifacts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="piton-evidence-") as directory:
            report, artifact = _write_recorded_receipt(Path(directory))
            artifact.write_bytes(artifact.read_bytes() + b"tampered")
            with (
                mock.patch("piton.native_evidence.subprocess.run") as run_process,
                self.assertRaisesRegex(NativeBuildError, "SHA-256 mismatch"),
            ):
                load_windows_evidence(report)
            run_process.assert_not_called()

    @unittest.skipIf(not sys.platform.startswith("win32"), "PE inspection requires Windows (NASM + MinGW)")
    def test_pe_inspection_proves_x86_64_without_python_import(self) -> None:
        with tempfile.TemporaryDirectory(prefix="piton-evidence-") as directory:
            executable = compile_native('imprimir("evidence")\n', Path(directory) / "program.exe")
            inspection = inspect_windows_pe(executable)
            self.assertTrue(inspection["x86_64"])
            self.assertEqual(inspection["machine"], "0x8664")
            self.assertEqual(inspection["python_imports"], [])
            self.assertFalse(inspection["python_marker_in_image"])
            self.assertTrue(inspection["imports"])

    @unittest.skipIf(not sys.platform.startswith("win32"), "PE backend requires Windows (NASM + MinGW)")
    def test_cli_writes_passing_native_subset_receipt(self) -> None:
        with tempfile.TemporaryDirectory(prefix="piton-evidence-") as directory:
            root = Path(directory)
            executable = root / "hola.exe"
            report = root / "receipt.json"
            completed = subprocess.run(
                [
                    sys.executable, "-m", "piton", "compilar",
                    str(ROOT / "examples" / "01_hola.piton"),
                    "--backend=x86", "--output", str(executable),
                    "--evidencia", str(report),
                ],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn("PITON_NATIVE_SUBSET_1_0 = PASS", completed.stdout)
            receipt = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(receipt["native_subset_1_0"], "PASS")
            self.assertEqual(receipt["windows_clean_machine_execution"], "NOT_DEMONSTRATED")
            self.assertTrue(all(state == "PASS" for state in receipt["gates"].values()))
            verified = load_windows_evidence(report)
            self.assertEqual(verified.receipt, receipt)
            self.assertTrue(build_dashboard(verified)["native_subset_ready"])

            executable.write_bytes(executable.read_bytes() + b"tampered")
            with self.assertRaisesRegex(NativeBuildError, "SHA-256 mismatch"):
                load_windows_evidence(report)

    def test_inspection_rejects_non_pe_file(self) -> None:
        with tempfile.TemporaryDirectory(prefix="piton-evidence-") as directory:
            path = Path(directory) / "not-pe"
            path.write_bytes(b"not a PE")
            with self.assertRaisesRegex(NativeBuildError, "not a PE"):
                inspect_windows_pe(path)

    def test_receipt_paths_are_confined_to_the_receipt_directory(self) -> None:
        # Receipts are untrusted: absolute paths and ``..`` traversal must be
        # rejected instead of turning the loader into an existence/SHA-256
        # oracle over attacker-selected files.
        with tempfile.TemporaryDirectory(prefix="piton-evidence-") as directory:
            root = Path(directory)
            report, _ = _write_recorded_receipt(root)
            outside = root.parent / "outside-secret"
            outside.write_text("secret\n", encoding="utf-8")
            outside_sha = _sha256(outside)
            for section, key in (("artifact", "path"), ("source", "path"), ("native_corpus", "path")):
                for hostile in ("/etc/hostname", "../outside-secret", str(outside)):
                    with self.subTest(section=section, hostile=hostile):
                        receipt = json.loads(report.read_text(encoding="utf-8"))
                        receipt[section][key] = hostile
                        report.write_text(json.dumps(receipt), encoding="utf-8")
                        with self.assertRaisesRegex(NativeBuildError, "escapes the receipt directory"):
                            load_windows_evidence(report)
            self.assertEqual(outside.read_text(encoding="utf-8"), "secret\n")
            self.assertEqual(_sha256(outside), outside_sha)


class NasmEmitterFloatEmissionTests(unittest.TestCase):
    """Runs on every host: this is assembler text, not a linked binary.

    NASM has no literal for inf/nan, so emitting __float64__(inf) aborts the
    whole build with `error: expecting floating-point number` before anything
    can be linked -- a fail-closed, but a fail that blocks legitimate programs
    such as `imprimir(1e309)`.
    """

    def test_finite_float_keeps_the_roundtrip_literal(self) -> None:
        # repr() is shortest round-trip and NASM parses it back bit-identical
        # (verified 19/19, subnormals included), so finite floats stay as-is.
        emitter = Win64NasmEmitter()
        emitter._load_operand(1e308, "rax")
        self.assertEqual(emitter.lines, ["    mov rax, __float64__(1e+308)"])

    def test_non_finite_float_is_emitted_as_ieee754_bits(self) -> None:
        for value, bits in (
            (float("inf"), 0x7FF0000000000000),
            (float("-inf"), 0xFFF0000000000000),
        ):
            with self.subTest(value=value):
                emitter = Win64NasmEmitter()
                emitter._load_operand(value, "rax")
                self.assertEqual(emitter.lines, [f"    mov rax, 0x{bits:016X}"])

        emitter = Win64NasmEmitter()
        emitter._load_operand(float("nan"), "rax")
        self.assertNotIn("__float64__", emitter.lines[0])
        self.assertRegex(emitter.lines[0], r"^    mov rax, 0x[0-9A-F]{16}$")


if __name__ == "__main__":
    unittest.main()
