"""Reproducible evidence for the Windows x86-64 native subset."""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .translator import traducir_fuente
from .x86 import NativeBuildError


def _relative_or_absolute(target: Path, start: Path) -> str:
    """Return a POSIX-style path relative to ``start``, or the absolute path.

    ``os.path.relpath`` raises ``ValueError`` on Windows when the two paths
    live on different drives (e.g. source on ``D:`` and the receipt on
    ``C:``). Absence of a relative route is not an error: fall back to the
    absolute path.
    """
    try:
        return os.path.relpath(target, start).replace("\\", "/")
    except ValueError:
        return os.path.abspath(target).replace("\\", "/")


ORACLE_FLAGS = ("-X", "utf8", "-B", "-I", "-S")
ORACLE_ENV = {
    "PYTHONIOENCODING": "utf-8",
    "PYTHONUTF8": "1",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONHASHSEED": "0",
}
EVIDENCE_GATES = frozenset({
    "X86_CODE_EMITTED",
    "EXECUTABLE_LINKED",
    "PE_IMPORT_TABLE_READ",
    "PE_IMPORTS_PYTHON",
    "PYTHON_MARKER_ABSENT",
    "WINDOWS_EMPTY_ENV_EXECUTION",
    "NATIVE_DIFFERENTIAL_SUBSET",
    "NATIVE_CORPUS",
    "ORACLE_PINNED",
})
_VERIFIED_EVIDENCE = object()


@dataclass(frozen=True, init=False)
class VerifiedWindowsEvidence:
    """A self-consistent receipt checked without replaying referenced code.

    This type does not authenticate the receipt's provenance.
    """

    receipt: dict[str, Any]

    def __init__(self, receipt: dict[str, Any], verification: object) -> None:
        if verification is not _VERIFIED_EVIDENCE:
            raise TypeError("use load_windows_evidence() to obtain verified evidence")
        object.__setattr__(self, "receipt", receipt)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tool_version(command: str, *arguments: str) -> str:
    executable = shutil.which(command)
    if not executable:
        return "ABSENT"
    completed = subprocess.run(
        [executable, *arguments], capture_output=True, text=True, check=False,
        encoding="utf-8", errors="replace",
    )
    output = completed.stdout or completed.stderr
    return output.splitlines()[0] if output else f"exit={completed.returncode}"


def _read_pe_image(executable: str | Path) -> tuple[Path, bytes, int]:
    path = Path(executable).resolve()
    image = path.read_bytes()
    if image[:2] != b"MZ" or len(image) < 0x40:
        raise NativeBuildError(f"not a PE executable: {path}")
    pe_offset = struct.unpack_from("<I", image, 0x3C)[0]
    if pe_offset > len(image) - 6 or image[pe_offset:pe_offset + 4] != b"PE\0\0":
        raise NativeBuildError(f"invalid PE signature: {path}")
    machine = struct.unpack_from("<H", image, pe_offset + 4)[0]
    return path, image, machine


def inspect_windows_pe(executable: str | Path) -> dict[str, Any]:
    path, image, machine = _read_pe_image(executable)

    objdump = shutil.which("objdump")
    if not objdump:
        raise NativeBuildError("native evidence requires objdump in PATH")
    inspected = subprocess.run(
        [objdump, "-p", str(path)], capture_output=True, text=True, check=False,
        encoding="utf-8", errors="replace",
    )
    if inspected.returncode:
        raise NativeBuildError(inspected.stderr or inspected.stdout)
    imports = sorted(set(re.findall(r"DLL Name:\s*(\S+)", inspected.stdout, re.IGNORECASE)))
    python_imports = [name for name in imports if "python" in name.lower()]

    return {
        "format": "PE",
        "machine": f"0x{machine:04x}",
        "x86_64": machine == 0x8664,
        "size": len(image),
        "sha256": _sha256(path),
        "imports": imports,
        "python_imports": python_imports,
        "python_marker_in_image": b"python" in image.lower(),
    }


def _observe(source_path: Path, executable_path: Path) -> tuple[subprocess.CompletedProcess[bytes], subprocess.CompletedProcess[bytes]]:
    source_text = source_path.read_text(encoding="utf-8-sig")
    native = subprocess.run(
        [str(executable_path)], cwd=executable_path.parent, env={},
        capture_output=True, check=False,
    )
    oracle = subprocess.run(
        [sys.executable, *ORACLE_FLAGS, "-c", traducir_fuente(source_text, str(source_path))],
        cwd=source_path.parent, env=ORACLE_ENV, capture_output=True, check=False,
    )
    return native, oracle


def _run_native_corpus() -> dict[str, Any]:
    root = Path(__file__).resolve().parents[1]
    test_path = root / "tests" / "test_phase5.py"
    environment = os.environ.copy()
    environment.update(ORACLE_ENV)
    completed = subprocess.run(
        [sys.executable, "-m", "unittest", "tests.test_phase5", "-q"],
        cwd=root, env=environment, capture_output=True, check=False,
    )
    output = completed.stdout + completed.stderr
    match = re.search(rb"Ran (\d+) tests?", output)
    return {
        "path": test_path,
        "sha256": _sha256(test_path),
        "exit_code": completed.returncode,
        "test_count": int(match.group(1)) if match else 0,
        "stdout_hex": completed.stdout.hex(),
        "stderr_hex": completed.stderr.hex(),
    }


def _gate_results(
    inspection: dict[str, Any],
    native: subprocess.CompletedProcess[bytes],
    oracle: subprocess.CompletedProcess[bytes],
    corpus: dict[str, Any],
    *,
    oracle_implementation: str | None = None,
    oracle_version: str | None = None,
) -> dict[str, str]:
    if oracle_implementation is None:
        oracle_implementation = platform.python_implementation()
    if oracle_version is None:
        oracle_version = platform.python_version()
    equivalent = (native.returncode, native.stdout, native.stderr) == (
        oracle.returncode, oracle.stdout, oracle.stderr,
    )
    gates = {
        "X86_CODE_EMITTED": inspection["x86_64"],
        "EXECUTABLE_LINKED": True,
        "PE_IMPORT_TABLE_READ": bool(inspection["imports"]),
        "PE_IMPORTS_PYTHON": not inspection["python_imports"],
        "PYTHON_MARKER_ABSENT": not inspection["python_marker_in_image"],
        "WINDOWS_EMPTY_ENV_EXECUTION": native.returncode == 0,
        "NATIVE_DIFFERENTIAL_SUBSET": equivalent,
        "NATIVE_CORPUS": corpus["exit_code"] == 0 and corpus["test_count"] > 0,
        "ORACLE_PINNED": oracle_implementation == "CPython" and oracle_version == "3.12.4",
    }
    return {name: "PASS" if passed else "FAIL" for name, passed in gates.items()}


def build_windows_evidence(
    source: str | Path,
    executable: str | Path,
    report: str | Path,
) -> dict[str, Any]:
    source_path = Path(source).resolve()
    executable_path = Path(executable).resolve()
    report_path = Path(report).resolve()
    # Receipt-referenced paths are confined to the receipt directory at load
    # time; stage external files there so the receipt stays loadable.
    report_path.parent.mkdir(parents=True, exist_ok=True)
    source_path = _stage_receipt_file(source_path, report_path.parent)
    executable_path = _stage_receipt_file(executable_path, report_path.parent)
    inspection = inspect_windows_pe(executable_path)
    native, oracle = _observe(source_path, executable_path)
    corpus = _run_native_corpus()
    gates = _gate_results(inspection, native, oracle, corpus)
    receipt = {
        "schema": "piton-native-subset-evidence-v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": {
            "path": _relative_or_absolute(source_path, report_path.parent),
            "name": source_path.name,
            "sha256": _sha256(source_path),
        },
        "artifact": {
            "path": _relative_or_absolute(executable_path, report_path.parent),
            **inspection,
        },
        "native_observation": {
            "exit_code": native.returncode,
            "stdout_hex": native.stdout.hex(),
            "stderr_hex": native.stderr.hex(),
            "environment": "empty",
        },
        "oracle_observation": {
            "implementation": platform.python_implementation(),
            "version": platform.python_version(),
            "flags": list(ORACLE_FLAGS),
            "exit_code": oracle.returncode,
            "stdout_hex": oracle.stdout.hex(),
            "stderr_hex": oracle.stderr.hex(),
        },
        "native_corpus": {
            "path": _relative_or_absolute(
                _stage_receipt_file(Path(corpus["path"]), report_path.parent),
                report_path.parent,
            ),
            "sha256": corpus["sha256"],
            "exit_code": corpus["exit_code"],
            "test_count": corpus["test_count"],
            "stdout_hex": corpus["stdout_hex"],
            "stderr_hex": corpus["stderr_hex"],
        },
        "toolchain": {
            "nasm": _tool_version("nasm", "-v"),
            "gcc": _tool_version("gcc", "--version"),
            "objdump": _tool_version("objdump", "--version"),
        },
        "gates": gates,
        "native_subset_1_0": "PASS" if all(state == "PASS" for state in gates.values()) else "FAIL",
        "windows_clean_machine_execution": "NOT_DEMONSTRATED",
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return receipt


def _recorded_process(record: Any, label: str) -> subprocess.CompletedProcess[bytes]:
    if not isinstance(record, dict) or type(record.get("exit_code")) is not int:
        raise NativeBuildError(f"native evidence {label} observation is invalid")
    try:
        stdout = bytes.fromhex(record["stdout_hex"])
        stderr = bytes.fromhex(record["stderr_hex"])
    except (KeyError, TypeError, ValueError) as error:
        raise NativeBuildError(f"native evidence {label} output is invalid") from error
    return subprocess.CompletedProcess((), record["exit_code"], stdout, stderr)


_MAX_ARTIFACT_BYTES = 256 * 1024 * 1024  # cap for passive inspection of untrusted receipts


def _resolve_receipt_path(relative: str, start: Path, label: str) -> Path:
    """Resolve a receipt-referenced path, confined to the receipt's directory.

    Receipts are untrusted: a referenced path must stay inside the directory
    holding the receipt (no absolute paths, no ``..`` traversal), otherwise the
    loader would hash and read arbitrary attacker-selected files.
    """
    if not isinstance(relative, str) or not relative:
        raise NativeBuildError(f"native evidence does not identify its {label}")
    candidate = Path(relative)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise NativeBuildError(f"native evidence {label} path escapes the receipt directory")
    resolved = (start / candidate).resolve()
    try:
        resolved.relative_to(start)
    except ValueError as error:
        raise NativeBuildError(f"native evidence {label} path escapes the receipt directory") from error
    return resolved


def _stage_receipt_file(path: Path, receipt_dir: Path) -> Path:
    """Copy ``path`` into the receipt directory when it lives outside it.

    ``load_windows_evidence`` confines receipt-referenced paths to the
    receipt's directory, so generation must stage external files there to
    keep the receipt passively loadable. Files already inside are used
    as-is; a name collision with different content gets a numeric suffix.
    """
    resolved = path.resolve()
    try:
        resolved.relative_to(receipt_dir)
        return resolved
    except ValueError:
        pass
    receipt_dir.mkdir(parents=True, exist_ok=True)
    candidate = receipt_dir / resolved.name
    counter = 1
    while candidate.exists() and _sha256(candidate) != _sha256(resolved):
        candidate = receipt_dir / f"{resolved.stem}.{counter}{resolved.suffix}"
        counter += 1
    if not candidate.exists():
        shutil.copy2(resolved, candidate)
    return candidate


def load_windows_evidence(report: str | Path) -> VerifiedWindowsEvidence:
    """Validate recorded consistency without replay or provenance claims."""

    report_path = Path(report).resolve()
    try:
        receipt = json.loads(report_path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise NativeBuildError(f"native evidence receipt is not valid JSON: {error}") from error
    if not isinstance(receipt, dict):
        raise NativeBuildError("invalid native evidence receipt")
    if receipt.get("schema") != "piton-native-subset-evidence-v1":
        raise NativeBuildError("invalid native evidence schema")

    artifact = receipt.get("artifact")
    if not isinstance(artifact, dict):
        raise NativeBuildError("native evidence artifact record is invalid")
    artifact_path = _resolve_receipt_path(artifact.get("path"), report_path.parent, "artifact")
    if not artifact_path.is_file():
        raise NativeBuildError(f"native evidence artifact is missing: {artifact_path}")
    if artifact_path.stat().st_size > _MAX_ARTIFACT_BYTES:
        raise NativeBuildError("native evidence artifact exceeds the passive inspection size cap")
    if _sha256(artifact_path) != artifact.get("sha256"):
        raise NativeBuildError("native evidence artifact SHA-256 mismatch")

    _, image, machine = _read_pe_image(artifact_path)
    imports = artifact.get("imports")
    if (
        artifact.get("format") != "PE"
        or artifact.get("machine") != f"0x{machine:04x}"
        or artifact.get("x86_64") is not (machine == 0x8664)
        or artifact.get("size") != len(image)
        or artifact.get("python_marker_in_image") is not (b"python" in image.lower())
        or not isinstance(imports, list)
        or any(not isinstance(name, str) for name in imports)
        or imports != sorted(set(imports))
        or artifact.get("python_imports")
        != [name for name in imports if "python" in name.lower()]
    ):
        raise NativeBuildError("native evidence PE inspection mismatch")

    source = receipt.get("source")
    if not isinstance(source, dict):
        raise NativeBuildError("native evidence source record is invalid")
    source_path = _resolve_receipt_path(source.get("path"), report_path.parent, "source")
    if not source_path.is_file():
        raise NativeBuildError(f"native evidence source is missing: {source_path}")
    if _sha256(source_path) != source.get("sha256"):
        raise NativeBuildError("native evidence source SHA-256 mismatch")

    corpus_record = receipt.get("native_corpus")
    if not isinstance(corpus_record, dict):
        raise NativeBuildError("native evidence corpus record is invalid")
    corpus_path = _resolve_receipt_path(corpus_record.get("path"), report_path.parent, "corpus")
    if not corpus_path.is_file() or _sha256(corpus_path) != corpus_record.get("sha256"):
        raise NativeBuildError("native evidence corpus SHA-256 mismatch")

    native_record = receipt.get("native_observation")
    if not isinstance(native_record, dict) or native_record.get("environment") != "empty":
        raise NativeBuildError("native evidence observation is invalid")
    native = _recorded_process(native_record, "native")

    oracle_record = receipt.get("oracle_observation")
    if (
        not isinstance(oracle_record, dict)
        or not isinstance(oracle_record.get("implementation"), str)
        or not isinstance(oracle_record.get("version"), str)
        or oracle_record.get("flags") != list(ORACLE_FLAGS)
    ):
        raise NativeBuildError("native evidence oracle observation is invalid")
    oracle = _recorded_process(oracle_record, "oracle")

    if (
        type(corpus_record.get("exit_code")) is not int
        or type(corpus_record.get("test_count")) is not int
    ):
        raise NativeBuildError("native evidence corpus result is invalid")
    for key in ("stdout_hex", "stderr_hex"):
        try:
            bytes.fromhex(corpus_record[key])
        except (KeyError, TypeError, ValueError) as error:
            raise NativeBuildError("native evidence corpus output is invalid") from error
    corpus = {
        "exit_code": corpus_record["exit_code"],
        "test_count": corpus_record["test_count"],
    }

    recorded_inspection = {key: value for key, value in artifact.items() if key != "path"}
    expected_gates = _gate_results(
        recorded_inspection,
        native,
        oracle,
        corpus,
        oracle_implementation=oracle_record["implementation"],
        oracle_version=oracle_record["version"],
    )
    gates = receipt.get("gates")
    if not isinstance(gates, dict) or set(gates) != EVIDENCE_GATES:
        raise NativeBuildError("native evidence gate set is incomplete")
    if (
        gates != expected_gates
        or any(state != "PASS" for state in gates.values())
        or receipt.get("native_subset_1_0") != "PASS"
    ):
        raise NativeBuildError("native evidence gate result mismatch")

    toolchain = receipt.get("toolchain")
    if (
        not isinstance(toolchain, dict)
        or set(toolchain) != {"nasm", "gcc", "objdump"}
        or any(not isinstance(version, str) for version in toolchain.values())
    ):
        raise NativeBuildError("native evidence toolchain record is invalid")
    if receipt.get("windows_clean_machine_execution") != "NOT_DEMONSTRATED":
        raise NativeBuildError("native evidence contains an unsupported clean-machine claim")
    return VerifiedWindowsEvidence(receipt, _VERIFIED_EVIDENCE)
