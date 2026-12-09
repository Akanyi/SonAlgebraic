from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from conftest import REPO_ROOT, requires_c_compiler
from sonalgebraic import __main__ as cli
from sonalgebraic.core.errors import SonCompileError
from sonalgebraic.packaging import toolchain


@pytest.mark.parametrize("mingw_available", [False, True])
def test_windows_binary_packaging_requires_the_gnu_target(monkeypatch: pytest.MonkeyPatch, mingw_available: bool) -> None:
    target = "x86_64-windows-gnu"
    tools = {
        "gcc": "cygwin-gcc.exe",
        "clang": "msvc-clang.exe",
        "zig": "zig.exe",
        "ar": "ar.exe",
    }
    if mingw_available:
        tools["x86_64-w64-mingw32-gcc"] = "mingw-gcc.exe"
        tools["x86_64-w64-mingw32-ar"] = "mingw-ar.exe"
    machines = {
        "cygwin-gcc.exe": "x86_64-pc-cygwin",
        "msvc-clang.exe": "x86_64-pc-windows-msvc",
        "mingw-gcc.exe": "x86_64-w64-mingw32",
    }

    def probe(command, **kwargs):
        compiler, flag = command
        assert flag == "-dumpmachine"
        return subprocess.CompletedProcess(command, 0, machines[compiler] + "\n")

    monkeypatch.setattr(toolchain, "host_target", lambda: target)
    monkeypatch.setattr(toolchain.shutil, "which", tools.get)
    monkeypatch.setattr(toolchain.subprocess, "run", probe)

    if mingw_available:
        compiler, archiver = ["mingw-gcc.exe"], ["mingw-ar.exe"]
    else:
        compiler, archiver = ["zig.exe", "cc", "-target", target], ["zig.exe", "ar"]
    assert toolchain.static_toolchain(target) == (compiler, archiver)
    assert toolchain.dynamic_compiler_cmd(target) == compiler


@pytest.mark.e2e
@requires_c_compiler
@pytest.mark.skipif(sys.platform not in {"linux", "darwin"}, reason="需要 Linux/macOS 运行动态库")
def test_slib_dynamic_executable_runs_after_relocation(tmp_path: Path) -> None:
    try:
        toolchain.dynamic_compiler_cmd(toolchain.host_target())
    except SonCompileError as exc:
        pytest.skip(str(exc))

    example = REPO_ROOT / "examples" / "modules" / "basic"
    package = tmp_path / "mathlib.slib"
    source = tmp_path / "main.sa"
    shutil.copy2(example / "main.sa", source)
    assert cli.main(["slib", str(example / "mathlib.sa"), "--dynamic", "-o", str(package)]) == 0

    output = tmp_path / "build" / "app"
    assert cli.main(["build", str(source), "-o", str(output), "--discard-c"]) == 0
    release = output.parent.rename(tmp_path / "release")
    dll_name = toolchain.dynamic_lib_name("MATHLIB")
    assert {path.name for path in release.iterdir()} == {"app", dll_name}
    result = subprocess.run([str(release / "app")], cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "12.5"
