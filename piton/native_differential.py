"""Oracle diferencial para el subconjunto x86 nativo.

CPython se usa únicamente durante las pruebas como oracle. El ejecutable
nativo producido no carga ni ejecuta Python.
"""
from __future__ import annotations

import os
import platform
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .translator import traducir_fuente


@dataclass(frozen=True)
class Observation:
    returncode: int
    stdout: bytes
    stderr: bytes


@dataclass(frozen=True)
class DifferentialResult:
    native: Observation
    oracle: Observation

    @property
    def equivalent(self) -> bool:
        return self.native == self.oracle


NATIVE_RUN_TIMEOUT_S = 120


def _run_bounded(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """subprocess.run con limite duro (NATIVE_RUN_TIMEOUT_V1).

    Antes, un programa nativo que entraba en bucle infinito colgaba el test, el
    runner seguia vivo y el job de CI moria a las 5 h sin decir cual era. Un
    timeout convierte el cuelgue en un fallo del test con el nombre a la vista.
    """
    try:
        return subprocess.run(
            command, capture_output=True, check=False,
            timeout=NATIVE_RUN_TIMEOUT_S, **kwargs,
        )
    except subprocess.TimeoutExpired as expired:
        note = f"\n[PITON] native program exceeded {NATIVE_RUN_TIMEOUT_S}s and was killed".encode()
        return subprocess.CompletedProcess(
            command, -1, expired.stdout or b"", (expired.stderr or b"") + note,
        )


def _compile_native(source: str, output: Path) -> Path:
    if platform.system() == "Linux":
        from .linux_x86 import compile_native_linux
        return compile_native_linux(source, output)
    else:
        from .x86 import compile_native
        return compile_native(source, output)


def compare_native_to_cpython(source: str) -> DifferentialResult:
    translated = traducir_fuente(source, "<native-differential>")
    with tempfile.TemporaryDirectory(prefix="piton-native-diff-") as directory:
        executable = _compile_native(source, Path(directory) / "program.exe")
        native_run = _run_bounded([str(executable)])
        oracle_env = dict(os.environ)
        # ORACLE_UTF8_V1: el oracle debe emitir UTF-8 determinista en todas
        # las plataformas; en Windows heredaria el codepage de consola y los
        # bytes no-ASCII divergirian del nativo (que siempre es UTF-8).
        oracle_env["PYTHONIOENCODING"] = "utf-8"
        oracle_env["PYTHONUTF8"] = "1"
        oracle_run = _run_bounded(
            [sys.executable, "-c", translated], env=oracle_env,
        )
    oracle_stdout, oracle_stderr = oracle_run.stdout, oracle_run.stderr
    if sys.platform == "win32":
        # ORACLE_LF_V1: en Windows el stdout de CPython en modo texto emite CRLF;
        # el oraculo de referencia (Linux) emite LF. Se normaliza el oraculo.
        oracle_stdout = oracle_stdout.replace(b"\r\n", b"\n")
        oracle_stderr = oracle_stderr.replace(b"\r\n", b"\n")
    return DifferentialResult(
        native=Observation(native_run.returncode, native_run.stdout, native_run.stderr),
        oracle=Observation(oracle_run.returncode, oracle_stdout, oracle_stderr),
    )
