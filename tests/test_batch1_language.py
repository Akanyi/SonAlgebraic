"""第一批语言特性测试：ELSE/ELSE IF、BOOL/TRUE/FALSE、NULL、数值字面量。"""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys

import pytest

from conftest import build_temp, compile_c, compile_user_c, expect_error, requires_c_compiler, requires_native_compiler
from sonalgebraic.frontend.parser import parse_program
from sonalgebraic.analysis.semantics import check_program
from sonalgebraic.analysis.typesys import classify_number_literal, is_bool, is_null
from sonalgebraic.driver.compiler import build_exe


def _wrap(body: str) -> str:
    """把一段语句包进合法的 main 程序里。"""
    return f"10 SUB main AS PUBLIC AS VOID\n{body}\n900 .ENDSUB\n910 CALL main\n920 END\n"


# --- 数值字面量 ---

def test_hex_literal_is_long() -> None:
    assert classify_number_literal("0xFF").subtype == "LONG"


def test_scientific_literal_is_double() -> None:
    assert classify_number_literal("1.5e3").subtype == "DOUBLE"
    assert classify_number_literal("2E-5").subtype == "DOUBLE"


def test_underscore_literal_is_long() -> None:
    assert classify_number_literal("1_000_000").subtype == "LONG"


def test_hex_literal_generates_c() -> None:
    c = compile_c(_wrap("20 DIM x AS NUM AS LONG AS VAR\n30 x = 0xFF"))
    assert "0xFF" in c


def test_underscore_stripped_in_c() -> None:
    c = compile_c(_wrap("20 DIM x AS NUM AS LONG AS VAR\n30 x = 1_000_000"))
    # 生成的赋值语句里下划线被去掉（源码注释里仍保留原文，不检查注释）
    assert "sa_x = 1000000LL;" in c


def test_scientific_literal_generates_c() -> None:
    c = compile_c(_wrap("20 DIM x AS NUM AS DOUBLE AS VAR\n30 x = 1.5e3"))
    assert "1.5e3" in c


# --- BOOL / TRUE / FALSE ---

def test_bool_type_maps_to_int() -> None:
    c = compile_c(_wrap("20 DIM flag AS BOOL AS VAR\n30 flag = TRUE"))
    assert "int sa_flag" in c
    assert "sa_flag = 1;" in c


def test_false_generates_zero() -> None:
    c = compile_c(_wrap("20 DIM flag AS BOOL AS VAR\n30 flag = FALSE"))
    assert "sa_flag = 0;" in c


def test_bool_assignable_from_comparison() -> None:
    # 比较结果是 BOOL，可赋给 BOOL 变量
    check_program(parse_program(_wrap("20 DIM flag AS BOOL AS VAR\n30 flag = 5 > 3")))


def test_comparison_assignable_to_long() -> None:
    # BOOL 与数值互转：比较结果也能赋给 LONG
    check_program(parse_program(_wrap("20 DIM n AS NUM AS LONG AS VAR\n30 n = 5 > 3")))


@pytest.mark.e2e
@pytest.mark.parametrize("backend", [
    pytest.param("c", marks=requires_c_compiler),
    pytest.param("native", marks=requires_native_compiler),
])
def test_numeric_to_bool_uses_nonzero_before_narrowing(backend: str) -> None:
    source = '''10 DIM global_flag AS BOOL AS VAR = 4294967296
20 FOR ENTITY AS Flags
30 DIM flag AS BOOL AS VAR
40 .ENDENTITY
50 SUB pass_flag(flag AS BOOL) AS BOOL
60 RETURN flag
70 .ENDSUB
80 SUB write_flag(flag AS BOOL AS REF) AS VOID
90 flag = -0.5
100 .ENDSUB
110 SUB to_bool(value AS NUM AS DOUBLE) AS BOOL
120 RETURN value
130 .ENDSUB
140 ASYNC SUB async_to_bool(flag AS BOOL) AS BOOL
150 IF flag THEN
160 RETURN 0.5
170 .ENDIF
180 RETURN 0
190 .ENDSUB
200 SUB main AS PUBLIC AS VOID
210 DIM b AS BOOL AS VAR
220 DIM local_flag AS BOOL AS VAR = -0.5
230 DIM fraction AS NUM AS FLOAT AS VAR = 0.25
240 DIM flags[1] AS BOOL AS VAR
250 DIM state AS ENTITY AS Flags AS VAR
260 DIM ptr AS PTR TO BOOL AS VAR
270 PRINT F"init={global_flag},{local_flag}"
280 b = 256
290 PRINT b
300 b = 0.5
310 PRINT b
320 b = -0.0
330 PRINT b
340 PRINT F"call={pass_flag(256)},{pass_flag(0.0)},{to_bool(0.5)}"
350 ptr = @b
360 ^ptr = -0.5
370 PRINT F"deref={b}"
375 b = FALSE
380 CALL write_flag(b)
390 flags[0] = 4294967296
400 state.flag = -0.5
410 PRINT F"stores={b},{flags[0]},{state.flag}"
420 PRINT F"cast={CAST BOOL(fraction)},{CAST BOOL(-0.0)}"
430 b = SYNC async_to_bool(4294967296)
440 PRINT F"async={b}"
450 .ENDSUB
460 CALL main
470 END
'''
    with build_temp(f"numeric-bool-{backend}-") as temp:
        src = Path(temp) / "bools.sa"
        exe = Path(temp) / ("bools.exe" if sys.platform == "win32" else "bools")
        src.write_text(source, encoding="utf-8")
        build_exe(src, exe, backend=backend)
        result = subprocess.run([str(exe)], text=True, capture_output=True, timeout=30)
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == [
            "init=1,1", "1", "1", "0", "call=1,0,1", "deref=1", "stores=1,1,1",
            "cast=1,0", "async=1",
        ]


# --- NULL ---

def test_null_is_null_type() -> None:
    from sonalgebraic.core import ast
    expr = ast.NullLiteral(0)
    from sonalgebraic.analysis.typesys import type_of
    assert is_null(type_of(expr, {}))


def test_null_assignable_to_pointer() -> None:
    source = _wrap("20 DIM p AS PTR TO NUM AS LONG AS VAR\n30 p = NULL")
    c = compile_c(source)
    assert "sa_p = NULL;" in c


def test_null_compared_with_pointer() -> None:
    check_program(parse_program(_wrap(
        "20 DIM p AS PTR TO NUM AS LONG AS VAR\n30 p = NULL\n40 IF p = NULL THEN\n50 PRINT \"null\"\n60 END IF"
    )))


# --- ELSE / ELSE IF ---

def test_else_generates_c() -> None:
    source = _wrap(
        "20 DIM x AS NUM AS LONG AS VAR\n30 x = 5\n40 IF x > 0 THEN\n50 PRINT \"pos\"\n60 ELSE\n70 PRINT \"neg\"\n80 END IF"
    )
    c = compile_c(source)
    assert "else {" in c


def test_else_if_chain_generates_nested_c() -> None:
    source = _wrap(
        "20 DIM x AS NUM AS LONG AS VAR\n30 x = 5\n"
        "40 IF x > 10 THEN\n50 PRINT \"big\"\n"
        "60 ELSE IF x > 0 THEN\n70 PRINT \"small\"\n"
        "80 ELSE\n90 PRINT \"neg\"\n100 END IF"
    )
    # 展开成嵌套 if-else。只数用户代码段——runtime 自身也含 else 块，
    # 而它现在是按需注入的切片，扣一个固定计数已经不成立了。
    assert compile_user_c(source).count("else {") == 2


def test_dot_endif_is_accepted() -> None:
    source = _wrap(
        '20 DIM value AS NUM AS LONG AS VAR\n30 IF TRUE THEN\n40 value = 1\n50 ELSE\n60 value = 2\n70 .ENDIF'
    )
    c = compile_c(source)
    assert "if (1)" in c
    assert "sa_value = 2LL;" in c


def test_non_void_sub_returns_via_complete_if_else() -> None:
    # 关键改进：没有末尾裸 RETURN，全靠 if/elif/else 各分支返回，应当通过
    source = """10 SUB grade(score AS NUM AS LONG) AS NUM AS LONG
20 IF score >= 90 THEN
30 RETURN 4
40 ELSE IF score >= 60 THEN
50 RETURN 2
60 ELSE
70 RETURN 0
80 END IF
90 .ENDSUB
100 DIM g AS NUM AS LONG AS VAR
110 SUB main AS PUBLIC AS VOID
120 g = CALL grade(85)
130 .ENDSUB
140 CALL main
150 END
"""
    check_program(parse_program(source))


def test_non_void_sub_without_else_still_requires_return() -> None:
    # IF 没有 ELSE 分支，无法保证返回，仍应报错
    source = """10 SUB grade(score AS NUM AS LONG) AS NUM AS LONG
20 IF score >= 90 THEN
30 RETURN 4
40 END IF
50 .ENDSUB
60 DIM g AS NUM AS LONG AS VAR
70 SUB main AS PUBLIC AS VOID
80 g = CALL grade(85)
90 .ENDSUB
100 CALL main
110 END
"""
    expect_error(source, "非 VOID SUB 必须保证")


def test_else_if_missing_then_is_rejected() -> None:
    source = _wrap(
        "20 DIM x AS NUM AS LONG AS VAR\n30 x = 5\n40 IF x > 0 THEN\n50 PRINT \"a\"\n60 ELSE IF x\n70 PRINT \"b\"\n80 END IF"
    )
    with pytest.raises(Exception):
        check_program(parse_program(source))
