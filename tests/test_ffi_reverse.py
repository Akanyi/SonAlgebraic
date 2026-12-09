"""反向 FFI 测试：C 程序作为消费方，调用 SonAlgebraic 编译出的动态库。

验证链路：mathffi.sa -> C11 -> DLL(+import lib) -> 外部 C 程序 #include 头 + 链接调用。
使用与包目标相同的 MinGW 或 Zig C 工具链。
"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile
import json
import shutil
import subprocess

import pytest

from conftest import requires_windows
from sonalgebraic.backend.c_runtime import RUNTIME_HEADER
from sonalgebraic.core.errors import SonCompileError
from sonalgebraic.packaging.slib import build_slib
from sonalgebraic.packaging.toolchain import dynamic_compiler_cmd, host_target

# 整个文件断言的是 Windows 的反向 FFI 产物：manifest 里的 import_lib、随 exe
# 落地的 .dll。POSIX 的动态库没有 import lib 这个概念，测不了同一件事。
pytestmark = [pytest.mark.ffi, requires_windows]

FFI_DIR = Path(__file__).resolve().parent / "ffi_c"


def test_c_consumer_calls_sa_dynamic_library() -> None:
    try:
        compiler = dynamic_compiler_cmd(host_target())
    except SonCompileError as exc:
        pytest.skip(str(exc))

    with TemporaryDirectory(prefix="sonalgebraic-ffi-") as temp:
        work = Path(temp)

        # 1. SA -> dynamic .slib
        slib_path = work / "mathffi.slib"
        build_slib(FFI_DIR / "mathffi.sa", slib_path, dynamic=True)

        # 2. 解包
        with ZipFile(slib_path) as archive:
            archive.extractall(work)
        manifest = json.loads((work / "manifest.json").read_text(encoding="utf-8"))

        # 3. 写出 sa_runtime.h（头文件 #include 了它，但不打进包内）
        (work / "include" / "sa_runtime.h").write_text(RUNTIME_HEADER.strip() + "\n", encoding="utf-8")

        # 4. 从 manifest 取当前 target 的 DLL / import lib 真实路径，不硬编码文件名
        target = manifest["target"]
        archive_info = manifest["archives"][target]
        dll = work / archive_info["dll"]
        import_lib = work / archive_info["import_lib"]
        assert dll.exists() and import_lib.exists()

        # 5. 用打包时的工具链编译 C 测试，链接 import lib
        assert target == host_target()
        exe = work / "test_ffi.exe"
        result = subprocess.run(
            [
                *compiler, "-std=c11", "-O2",
                f"-I{work / 'include'}",
                str(FFI_DIR / "test_ffi.c"),
                str(import_lib),
                "-o", str(exe),
            ],
            text=True, capture_output=True, timeout=120,
        )
        assert result.returncode == 0, f"C FFI 探针编译失败:\n{result.stdout}\n{result.stderr}"

        # 6. DLL 必须与 exe 同目录才能在运行时加载
        shutil.copy(dll, exe.parent / dll.name)

        # 7. 运行，C 端所有断言通过则退出码为 0
        run = subprocess.run([str(exe)], text=True, capture_output=True, timeout=30)
        assert run.returncode == 0, f"C 测试失败:\n{run.stdout}\n{run.stderr}"
        assert "ALL FFI CHECKS PASSED" in run.stdout
