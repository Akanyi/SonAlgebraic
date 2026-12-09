"""第三批语言特性测试：位运算 + SYS.STRING 字符串操作。"""
from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from conftest import build_temp, compile_c, expect_error, requires_c_compiler, requires_native_compiler
from sonalgebraic.frontend.parser import parse_program
from sonalgebraic.analysis.semantics import check_program
from sonalgebraic.driver.compiler import build_exe


def _wrap(decls: str, body: str, uses: str = "") -> str:
    head = f"{uses}\n" if uses else ""
    return f"{head}{decls}\n100 SUB main AS PUBLIC AS VOID\n{body}\n800 .ENDSUB\n810 CALL main\n820 END\n"


# --- 位运算 ---

def test_bitwise_and_maps_to_c() -> None:
    c = compile_c(_wrap("10 DIM a AS NUM AS LONG AS VAR", "110 a = 12 BAND 10"))
    assert "(12LL & 10LL)" in c


def test_bitwise_or_xor_map_to_c() -> None:
    c = compile_c(_wrap("10 DIM a AS NUM AS LONG AS VAR", "110 a = 12 BOR 10\n120 a = 12 BXOR 10"))
    assert "(12LL | 10LL)" in c
    assert "(12LL ^ 10LL)" in c


def test_shift_operators_map_to_c() -> None:
    c = compile_c(_wrap("10 DIM a AS NUM AS LONG AS VAR", "110 a = 1 SHL 4\n120 a = 256 SHR 2"))
    assert "(1LL << 4LL)" in c
    assert "(256LL >> 2LL)" in c


def test_bnot_maps_to_c_tilde() -> None:
    c = compile_c(_wrap("10 DIM a AS NUM AS LONG AS VAR", "110 a = BNOT 0"))
    assert "(~0LL)" in c


def test_bitwise_precedence_shift_over_band() -> None:
    # SHL 优先级高于 BAND：a BAND b SHL c 应解析为 a BAND (b SHL c)
    c = compile_c(_wrap("10 DIM a AS NUM AS LONG AS VAR", "110 a = 1 BAND 2 SHL 3"))
    assert "(1LL & (2LL << 3LL))" in c


def test_bitwise_on_string_rejected() -> None:
    expect_error(
        _wrap("10 DIM s AS STRING AS VAR\n20 DIM a AS NUM AS LONG AS VAR", "110 s = \"x\"\n120 a = s BAND 1"),
        "位运算只能用于整数",
    )


# --- SYS.STRING ---

def test_string_length_returns_long() -> None:
    c = compile_c(_wrap(
        "10 DIM s AS STRING AS VAR\n20 DIM n AS NUM AS LONG AS VAR",
        "110 s = \"hi\"\n120 n = STR.LENGTH(s)",
        uses="5 USE SYS.STRING AS STR",
    ))
    assert "sa_str_length(sa_s)" in c


def test_string_concat_allocates_and_frees() -> None:
    c = compile_c(_wrap(
        "10 DIM a AS STRING AS VAR\n20 DIM b AS STRING AS VAR\n30 DIM r AS STRING AS VAR",
        "110 a = \"x\"\n120 b = \"y\"\n130 r = STR.CONCAT(a, b)",
        uses="5 USE SYS.STRING AS STR",
    ))
    assert "sa_str_concat(sa_a, sa_b)" in c
    assert "free(" in c


def test_string_slice_and_find() -> None:
    c = compile_c(_wrap(
        "10 DIM s AS STRING AS VAR\n20 DIM part AS STRING AS VAR\n30 DIM p AS NUM AS LONG AS VAR",
        "110 s = \"hello\"\n120 part = STR.SLICE(s, 0, 3)\n130 p = STR.FIND(s, \"ll\")",
        uses="5 USE SYS.STRING AS STR",
    ))
    assert "sa_str_slice(sa_s, 0LL, 3LL)" in c
    assert "sa_str_find(sa_s," in c


def test_string_upper_lower() -> None:
    c = compile_c(_wrap(
        "10 DIM s AS STRING AS VAR\n20 DIM u AS STRING AS VAR",
        "110 s = \"hi\"\n120 u = STR.UPPER(s)\n130 u = STR.LOWER(s)",
        uses="5 USE SYS.STRING AS STR",
    ))
    assert "sa_str_upper(sa_s)" in c
    assert "sa_str_lower(sa_s)" in c


def test_string_replace() -> None:
    c = compile_c(_wrap(
        "10 DIM s AS STRING AS VAR\n20 DIM r AS STRING AS VAR",
        "110 s = \"a-b-c\"\n120 r = STR.REPLACE(s, \"-\", \"+\")",
        uses="5 USE SYS.STRING AS STR",
    ))
    assert "sa_str_replace(sa_s," in c


@pytest.mark.parametrize("backend", [
    pytest.param("c", marks=requires_c_compiler),
    pytest.param("native", marks=requires_native_compiler),
])
def test_string_trim_runs(backend: str) -> None:
    source = _wrap(
        "8 SUB cleaned(s AS STRING) AS STRING\n9 RETURN Text.trim(s)\n10 .ENDSUB",
        r'''110 DIM result AS STRING AS VAR
120 result = cleaned(Files.READ_TEXT("padded.txt"))
130 PRINT Text.CONCAT("<", Text.CONCAT(result, ">"))
140 PRINT Text.LENGTH(Text.TRIM(Files.READ_TEXT("blank.txt")))
150 PRINT Text.LENGTH(Text.TRIM(Text.EMPTY))
160 result = Text.TRIM(result)
170 PRINT result
180 PRINT Text.TRIM(" \tplain\n\r ")''',
        uses="5 USE SYS.STRING AS Text\n6 USE SYS.FILE AS Files",
    )
    whitespace = b" \t\n\r\v\f"
    content = "\u00a0中 \t 文\u00a0"
    with build_temp("sonalgebraic-trim-") as temp:
        root = Path(temp)
        # SA 字符串字面量没有 \v / \f 转义，从文件原样读取这两个字节。
        (root / "padded.txt").write_bytes(whitespace + content.encode("utf-8") + whitespace)
        (root / "blank.txt").write_bytes(whitespace)
        src = root / "trim.sa"
        src.write_text(source, encoding="utf-8")
        exe = root / "trim.exe"
        build_exe(src, exe, keep_c=False, backend=backend)
        result = subprocess.run([str(exe)], cwd=root, encoding="utf-8", capture_output=True, check=True)
    assert result.stdout == f"<{content}>\n0\n0\n{content}\nplain\n"


@pytest.mark.parametrize(("argument", "message"), [
    ("", "需要 1 个参数"),
    ('"x", "y"', "需要 1 个参数"),
    ("42", "类型不兼容"),
    ("xs", "数组不能整体赋值或作为标量传递"),
])
def test_string_trim_rejects_invalid_arguments(argument: str, message: str) -> None:
    expect_error(_wrap(
        "10 DIM xs[2] AS STRING AS VAR",
        f"110 PRINT S.TRIM({argument})",
        uses="5 USE SYS.STRING AS S",
    ), message)


def test_string_function_arg_count_checked() -> None:
    expect_error(
        _wrap(
            "10 DIM s AS STRING AS VAR\n20 DIM n AS NUM AS LONG AS VAR",
            "110 s = \"x\"\n120 n = STR.LENGTH(s, s)",
            uses="5 USE SYS.STRING AS STR",
        ),
        "需要 1 个参数",
    )


def test_string_function_arg_type_checked() -> None:
    expect_error(
        _wrap(
            "10 DIM n AS NUM AS LONG AS VAR",
            "110 n = STR.LENGTH(42)",
            uses="5 USE SYS.STRING AS STR",
        ),
        "类型不兼容",
    )


def test_string_module_without_use_rejected() -> None:
    # 没有 USE SYS.STRING，STR.LENGTH 解析不到
    expect_error(
        _wrap("10 DIM n AS NUM AS LONG AS VAR", "110 n = STR.LENGTH(\"x\")"),
        "未知内置函数或 SUB",
    )
