"""NA-01：Promise 单消费者所有权的静态诊断与双后端运行行为。

- 普通赋值不能复制已有 Promise 变量（别名会绕过单消费者契约）；
- `AWAIT` / `SYNC`、按值传参、`RETURN` 消费或移交后 Promise 变量进入 moved 状态，重复消费报错；
- `m=` 是显式移交，`f=` 是只读借用（借用期间冻结源，且借用者不能消费）；
- 跨块部分消费在控制流汇合后保持 moved，块退出与覆盖未消费任务在 C / native 均立即取消释放旧任务。
"""
from pathlib import Path
import subprocess
import sys

import pytest

from sonalgebraic.driver.compiler import build_exe
from sonalgebraic.frontend.parser import parse_program
from tests.conftest import (
    HAS_C_COMPILER,
    HAS_NATIVE_COMPILER,
    build_temp,
    check_program,
    expect_error,
)


def _async_work() -> str:
    return (
        "5 ASYNC SUB work() AS NUM AS LONG\n"
        "6 RETURN 1\n"
        "7 .ENDSUB\n"
    )


def _main(body: str) -> str:
    return _async_work() + (
        "10 SUB main AS PUBLIC AS VOID\n"
        + body +
        "\n90 .ENDSUB\n"
        "100 CALL main\n"
        "110 END\n"
    )


def _consume(body: str) -> str:
    return _async_work() + (
        "10 ASYNC SUB consume() AS NUM AS LONG\n"
        "15 DIM x AS NUM AS LONG AS VAR\n"
        + body +
        "\n60 RETURN x\n"
        "70 .ENDSUB\n"
        "80 SUB main AS PUBLIC AS VOID\n"
        "90 .ENDSUB\n"
    )


def test_rejects_promise_copy_assignment() -> None:
    # q = p 制造两个持有同一任务的别名，必须拒绝
    expect_error(_main(
        "20 DIM p AS PROMISE OF NUM AS LONG AS VAR\n"
        "30 DIM q AS PROMISE OF NUM AS LONG AS VAR\n"
        "40 p = CALL work()\n"
        "50 q = p"
    ), "独占资源不能用 = 复制")


def test_accepts_promise_move_and_rejects_source_after_move() -> None:
    # m= 是显式移交，合法
    check_program(parse_program(_main(
        "15 DIM x AS NUM AS LONG AS VAR\n"
        "20 DIM p AS PROMISE OF NUM AS LONG AS VAR\n"
        "30 DIM q AS PROMISE OF NUM AS LONG AS VAR\n"
        "40 p = CALL work()\n"
        "50 q m= p\n"
        "60 x = SYNC q"
    )))
    # 移走之后源不能再消费
    expect_error(_main(
        "15 DIM x AS NUM AS LONG AS VAR\n"
        "20 DIM p AS PROMISE OF NUM AS LONG AS VAR\n"
        "30 DIM q AS PROMISE OF NUM AS LONG AS VAR\n"
        "40 p = CALL work()\n"
        "50 q m= p\n"
        "60 x = SYNC p"
    ), "已被 m= 移走: p")


def test_rejects_double_sync_of_same_promise() -> None:
    expect_error(_main(
        "20 DIM p AS PROMISE OF NUM AS LONG AS VAR\n"
        "30 DIM x AS NUM AS LONG AS VAR\n"
        "40 p = CALL work()\n"
        "50 x = SYNC p\n"
        "60 x = SYNC p"
    ), "已被 m= 移走: p")


def test_rejects_double_await_of_same_promise() -> None:
    # AWAIT 只允许出现在 ASYNC SUB 里，所以这条路径要在协程体内验证
    expect_error(_consume(
        "20 DIM p AS PROMISE OF NUM AS LONG AS VAR\n"
        "30 p = CALL work()\n"
        "40 x = AWAIT p\n"
        "50 x = AWAIT p"
    ), "已被 m= 移走: p")


def test_accepts_await_then_reuse_after_fresh_call() -> None:
    # 消费后重新用 CALL 注入新 Promise 是合法的重新初始化
    check_program(parse_program(_consume(
        "20 DIM p AS PROMISE OF NUM AS LONG AS VAR\n"
        "30 p = CALL work()\n"
        "40 x = AWAIT p\n"
        "50 p = CALL work()\n"
        "55 x = AWAIT p"
    )))


def test_accepts_overwriting_unconsumed_promise() -> None:
    # 覆盖未消费的 Promise 由 release 语义接管（旧任务取消并清理），合法
    check_program(parse_program(_main(
        "20 DIM p AS PROMISE OF NUM AS LONG AS VAR\n"
        "30 DIM x AS NUM AS LONG AS VAR\n"
        "40 p = CALL work()\n"
        "50 p = CALL work()\n"
        "60 x = SYNC p"
    )))


def test_borrow_freezes_source_and_forbids_consumer_actions() -> None:
    expect_error(_main(
        "20 DIM p AS PROMISE OF NUM AS LONG AS VAR\n"
        "30 DIM q AS PROMISE OF NUM AS LONG AS VAR\n"
        "40 DIM x AS NUM AS LONG AS VAR\n"
        "50 p = CALL work()\n"
        "60 q f= p\n"
        "70 x = SYNC q"
    ), "借用来的 PROMISE 不持有消费权: q")

    expect_error(_main(
        "20 DIM p AS PROMISE OF NUM AS LONG AS VAR\n"
        "30 DIM q AS PROMISE OF NUM AS LONG AS VAR\n"
        "40 DIM x AS NUM AS LONG AS VAR\n"
        "50 p = CALL work()\n"
        "60 q f= p\n"
        "70 x = SYNC p"
    ), "已被 f= 借出")

    # 内部块借用结束后源解冻，仍可正常消费
    check_program(parse_program(_main(
        "20 DIM p AS PROMISE OF NUM AS LONG AS VAR\n"
        "30 DIM x AS NUM AS LONG AS VAR\n"
        "40 p = CALL work()\n"
        "50 SCOPE\n"
        "60 DIM q AS PROMISE OF NUM AS LONG AS VAR\n"
        "70 q f= p\n"
        "80 .ENDSCOPE\n"
        "85 x = SYNC p"
    )))


def test_cross_branch_partial_consume_marks_promise_moved() -> None:
    expect_error(_main(
        "20 DIM p AS PROMISE OF NUM AS LONG AS VAR\n"
        "25 DIM flag AS BOOL AS VAR\n"
        "30 DIM x AS NUM AS LONG AS VAR\n"
        "35 flag = TRUE\n"
        "40 p = CALL work()\n"
        "50 IF flag THEN\n"
        "60 x = SYNC p\n"
        "70 .ENDIF\n"
        "80 x = SYNC p"
    ), "已被 m= 移走: p")

    expect_error(_consume(
        "20 DIM p AS PROMISE OF NUM AS LONG AS VAR\n"
        "25 DIM flag AS BOOL AS VAR\n"
        "30 flag = FALSE\n"
        "35 p = CALL work()\n"
        "40 IF flag THEN\n"
        "45 x = AWAIT p\n"
        "50 .ENDIF\n"
        "55 x = AWAIT p"
    ), "已被 m= 移走: p")


def test_call_argument_and_return_transfer_ownership() -> None:
    source_bad = (
        _async_work()
        + "10 SUB take(p AS PROMISE OF NUM AS LONG) AS VOID\n"
        "12 .ENDSUB\n"
        "20 SUB main AS PUBLIC AS VOID\n"
        "30 DIM p AS PROMISE OF NUM AS LONG AS VAR\n"
        "35 DIM x AS NUM AS LONG AS VAR\n"
        "40 p = CALL work()\n"
        "50 CALL take(p)\n"
        "60 x = SYNC p\n"
        "70 .ENDSUB\n"
        "80 CALL main\n"
        "90 END\n"
    )
    expect_error(source_bad, "已被 m= 移走: p")


@pytest.mark.parametrize("backend", ["c", "native"])
def test_runtime_overwrite_and_block_drop_cancel_before_event_loop(backend: str) -> None:
    if backend == "c" and not HAS_C_COMPILER:
        pytest.skip("未找到可用的 C 编译器")
    if backend == "native" and not HAS_NATIVE_COMPILER:
        pytest.skip("未找到 clang 或 zig")

    source = (
        "10 ASYNC SUB noisy(tag AS STRING) AS NUM AS LONG\n"
        "20 PRINT tag\n"
        "30 RETURN 1\n"
        "40 .ENDSUB\n"
        "50 SUB forward() AS PROMISE OF NUM AS LONG\n"
        "60 RETURN noisy(\"forwarded\")\n"
        "70 .ENDSUB\n"
        "80 SUB drop_param(p AS PROMISE OF NUM AS LONG) AS VOID\n"
        "90 RETURN\n"
        "100 .ENDSUB\n"
        "110 SUB main AS PUBLIC AS VOID\n"
        "120 DIM p AS PROMISE OF NUM AS LONG AS VAR\n"
        "130 DIM out AS NUM AS LONG AS VAR\n"
        "135 DIM step AS NUM AS LONG AS VAR\n"
        "140 REM 1. 覆盖未消费任务：overwritten 必须在接管 kept 前被取消\n"
        "150 p = CALL noisy(\"overwritten\")\n"
        "160 p = CALL noisy(\"kept\")\n"
        "170 out = SYNC p\n"
        "180 REM 2. 跨块 m= 移入内部块后在块出口取消：scoped_drop 不得在后续 SYNC 中运行\n"
        "190 p = CALL noisy(\"scoped_drop\")\n"
        "200 SCOPE\n"
        "210 DIM inner AS PROMISE OF NUM AS LONG AS VAR\n"
        "220 inner m= p\n"
        "230 .ENDSCOPE\n"
        "240 REM 3. 按值传参给不消费的同步 SUB：param_drop 在返回时即被取消\n"
        "250 p = CALL noisy(\"param_drop\")\n"
        "260 CALL drop_param(p)\n"
        "270 REM 4. 同步 SUB 直接 RETURN 新建 Promise，驱动事件循环只应跑出 forwarded\n"
        "280 p = CALL forward()\n"
        "290 step = SYNC p\n"
        "295 out = out + step\n"
        "300 PRINT out\n"
        "310 .ENDSUB\n"
        "320 CALL main\n"
        "330 END\n"
    )
    with build_temp(f"promise-own-{backend}-", subdir="coroutine-tests") as temp:
        src = Path(temp) / "case.sa"
        exe = Path(temp) / ("case.exe" if sys.platform == "win32" else "case")
        src.write_text(source, encoding="utf-8")
        build_exe(src, exe, keep_c=False, backend=backend)
        proc = subprocess.run([str(exe)], capture_output=True, text=True, check=True, timeout=30)
        assert proc.stdout.splitlines() == ["kept", "forwarded", "2"]
