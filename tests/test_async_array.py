"""NA-03：异步定长值类型数组按值参数（复制进堆帧，覆盖 NUM / BOOL / HANDLE）。"""
from pathlib import Path
import subprocess
import sys

import pytest

from sonalgebraic.driver.compiler import build_exe, check_source
from tests.conftest import (
    HAS_C_COMPILER,
    HAS_NATIVE_COMPILER,
    build_temp,
    expect_error,
    requires_native_compiler,
)


def numbered(*lines: str) -> str:
    return "\n".join(f"{i * 10} {line}" for i, line in enumerate(lines, 1)) + "\n"


def test_async_array_parameter_check(tmp_path: Path) -> None:
    path = tmp_path / "main.sa"
    path.write_text(
        numbered(
            "ASYNC SUB worker(arr[2] AS NUM AS LONG) AS NUM AS LONG",
            "DIM val AS NUM AS LONG AS VAR",
            "val = arr[0] + arr[1]",
            "RETURN val",
            ".ENDSUB",
            "SUB main AS PUBLIC AS VOID",
            "DIM my_arr[2] AS NUM AS LONG AS VAR",
            "DIM res AS NUM AS LONG AS VAR",
            "my_arr[0] = 10",
            "my_arr[1] = 20",
            "res = SYNC worker(my_arr)",
            "PRINT res",
            ".ENDSUB",
            "CALL main",
            "END",
        ),
        encoding="utf-8",
    )
    check_source(path)


@pytest.mark.parametrize("backend", ["c", "native"])
def test_async_value_array_snapshot_across_await_and_cancel(backend: str) -> None:
    if backend == "c" and not HAS_C_COMPILER:
        pytest.skip("未找到可用的 C 编译器")
    if backend == "native" and not HAS_NATIVE_COMPILER:
        pytest.skip("未找到 clang 或 zig")

    source = numbered(
        "USE SYS.BINARY AS B",
        "ASYNC SUB tick() AS VOID",
        "RETURN",
        ".ENDSUB",
        "ASYNC SUB inspect(nums[3] AS NUM AS LONG, flags[2] AS BOOL, bufs[2] AS HANDLE AS BUFFER) AS NUM AS LONG",
        "AWAIT tick()",
        "nums[0] = nums[0] + 5",
        "IF flags[0] AND NOT flags[1] THEN",
        "RETURN nums[0] + nums[1] + nums[2] + B.LENGTH(bufs[0]) + B.LENGTH(bufs[1])",
        ".ENDIF",
        "RETURN -1",
        ".ENDSUB",
        "SUB main AS PUBLIC AS VOID",
        "DIM nums[3] AS NUM AS LONG AS VAR",
        "DIM flags[2] AS BOOL AS VAR",
        "DIM bufs[2] AS HANDLE AS BUFFER AS VAR",
        "DIM b0 AS HANDLE AS BUFFER AS VAR",
        "DIM b1 AS HANDLE AS BUFFER AS VAR",
        "DIM p AS PROMISE OF NUM AS LONG AS VAR",
        "DIM dropped AS PROMISE OF NUM AS LONG AS VAR",
        "DIM res AS NUM AS LONG AS VAR",
        "DIM ok AS BOOL AS VAR",
        "nums[0] = 10",
        "nums[1] = 20",
        "nums[2] = 30",
        "flags[0] = TRUE",
        "flags[1] = FALSE",
        "b0 = B.NEW(4)",
        "b1 = B.NEW(6)",
        "bufs[0] = b0",
        "bufs[1] = b1",
        "REM 未启动即丢弃取消，不应泄漏或影响句柄显式关闭",
        "SCOPE",
        "DIM inner_drop AS PROMISE OF NUM AS LONG AS VAR",
        "inner_drop = CALL inspect(nums, flags, bufs)",
        ".ENDSCOPE",
        "p = CALL inspect(nums, flags, bufs)",
        "REM 启动后立即改写调用方数组，协程跨 AWAIT 仍应读到启动时快照，且协程内写回不影响调用方",
        "nums[0] = 999",
        "nums[1] = 888",
        "flags[0] = FALSE",
        "flags[1] = TRUE",
        "res = SYNC p",
        "ok = B.CLOSE(b0)",
        "ok = B.CLOSE(b1)",
        "PRINT F\"{res} caller={nums[0]}\"",
        ".ENDSUB",
        "CALL main",
        "END",
    )
    with build_temp(f"async-arr-{backend}-", subdir="coroutine-tests") as temp:
        src = Path(temp) / "case.sa"
        exe = Path(temp) / ("case.exe" if sys.platform == "win32" else "case")
        src.write_text(source, encoding="utf-8")
        build_exe(src, exe, keep_c=False, backend=backend)
        proc = subprocess.run([str(exe)], capture_output=True, text=True, check=True, timeout=30)
        assert proc.stdout.strip() == "75 caller=999"


@requires_native_compiler
def test_native_calls_imported_c_module_async_array_params() -> None:
    with build_temp("async-arr-cross-", subdir="coroutine-tests") as temp:
        root = Path(temp)
        (root / "worker.sa").write_text(
            numbered(
                "ASYNC SUB tally(nums[2] AS NUM AS LONG, flags[2] AS BOOL) AS PUBLIC AS NUM AS LONG",
                "IF flags[0] AND NOT flags[1] THEN",
                "RETURN nums[0] * 10 + nums[1]",
                ".ENDIF",
                "RETURN 0",
                ".ENDSUB",
            ),
            encoding="utf-8",
        )
        main = root / "main.sa"
        main.write_text(
            numbered(
                "USE worker AS W",
                "SUB main AS PUBLIC AS VOID",
                "DIM xs[2] AS NUM AS LONG AS VAR",
                "DIM fs[2] AS BOOL AS VAR",
                "DIM p AS PROMISE OF NUM AS LONG AS VAR",
                "DIM out AS NUM AS LONG AS VAR",
                "xs[0] = 4",
                "xs[1] = 2",
                "fs[0] = TRUE",
                "fs[1] = FALSE",
                "p = CALL W.tally(xs, fs)",
                "xs[0] = 99",
                "fs[0] = FALSE",
                "out = SYNC p",
                "PRINT out",
                ".ENDSUB",
                "CALL main",
                "END",
            ),
            encoding="utf-8",
        )
        exe = root / ("app.exe" if sys.platform == "win32" else "app")
        build_exe(main, exe, keep_c=False, backend="native")
        proc = subprocess.run([str(exe)], capture_output=True, text=True, check=True, timeout=30)
        assert proc.stdout.strip() == "42"


def test_rejects_unsupported_array_parameter_boundaries() -> None:
    # 托管数组参数留给 NA-04
    expect_error(
        numbered("ASYNC SUB w(xs[2] AS STRING) AS VOID", ".ENDSUB", "SUB main AS PUBLIC AS VOID", ".ENDSUB"),
        "ASYNC SUB 暂不支持托管数组按值参数",
    )
    # PROMISE 数组参数留给 NA-05
    expect_error(
        numbered("ASYNC SUB w(ps[2] AS PROMISE OF NUM AS LONG) AS VOID", ".ENDSUB", "SUB main AS PUBLIC AS VOID", ".ENDSUB"),
        "ASYNC SUB 暂不支持 PROMISE 数组参数",
    )
    # 普通同步 SUB 暂不支持定长数组参数
    expect_error(
        numbered("SUB w(xs[2] AS NUM AS LONG) AS VOID", ".ENDSUB", "SUB main AS PUBLIC AS VOID", ".ENDSUB"),
        "普通同步 SUB 暂不支持定长数组参数",
    )
    # 维度不匹配报错
    expect_error(
        numbered(
            "ASYNC SUB w(xs[2] AS NUM AS LONG) AS VOID",
            ".ENDSUB",
            "SUB main AS PUBLIC AS VOID",
            "DIM ys[3] AS NUM AS LONG AS VAR",
            "SYNC w(ys)",
            ".ENDSUB",
        ),
        "数组参数 xs 需要 NUM AS LONG[2] 数组变量，实际传入 NUM AS LONG[3]",
    )
