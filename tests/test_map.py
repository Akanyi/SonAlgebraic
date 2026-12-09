"""SYS.MAP 关联容器测试：codegen 映射、语义约束、端到端运行和泄漏验证。"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import shutil
import subprocess
import sys

import pytest

from conftest import compile_c, expect_error, requires_c_compiler


def _wrap(decls: str, body: str, uses: str = "5 USE SYS.MAP AS M") -> str:
    return f"{uses}\n{decls}\n100 SUB main AS PUBLIC AS VOID\n{body}\n800 .ENDSUB\n810 CALL main\n820 END\n"


# --- codegen 映射 ---

def test_map_new_set_get_map_to_runtime() -> None:
    c = compile_c(_wrap(
        "10 DIM m AS HANDLE AS MAP AS VAR\n20 DIM ok AS BOOL AS VAR\n30 DIM v AS NUM AS DOUBLE AS VAR",
        "110 m = M.NEW()\n120 ok = M.SET(m, \"k\", 1.5)\n130 v = M.GET(m, \"k\")\n140 ok = M.CLOSE(m)",
    ))
    assert "sa_map_new()" in c
    assert 'sa_map_set(sa_m, "k", 1.5)' in c
    assert 'sa_map_get(sa_m, "k")' in c
    assert "sa_map_close(sa_m)" in c


def test_map_feature_enables_list_runtime() -> None:
    # KEYS 产出 STR_LIST 句柄，map runtime 调 list runtime，两个宏必须同时开
    c = compile_c(_wrap(
        "10 DIM m AS HANDLE AS MAP AS VAR\n20 DIM ok AS BOOL AS VAR",
        "110 m = M.NEW()\n120 ok = M.CLOSE(m)",
    ))
    assert "#define SA_ENABLE_MAP" in c
    assert "#define SA_ENABLE_LIST" in c
    assert "#define SA_ENABLE_CONTAINER" not in c


def test_strmap_get_is_freed() -> None:
    c = compile_c(_wrap(
        "10 DIM m AS HANDLE AS STR_MAP AS VAR\n20 DIM ok AS BOOL AS VAR\n30 DIM s AS STRING AS VAR",
        "110 m = M.NEW_STR()\n120 ok = M.SET_STR(m, \"k\", \"v\")\n130 s = M.GET_STR(m, \"k\")\n140 ok = M.CLOSE_STR(m)",
    ))
    assert 'sa_strmap_get(sa_m, "k")' in c
    assert "free(" in c


@pytest.mark.parametrize("module", ["SYS.MAP", "SYS.LIST"])
def test_managed_error_enables_container_runtime_without_container_types(module: str) -> None:
    c = compile_c(_wrap("", "110 PRINT M.LAST_ERROR_MANAGED()", uses=f"5 USE {module} AS M"))
    assert "#define SA_ENABLE_CONTAINER" in c
    assert "= sa_container_last_error_copy();" in c


# --- 语义约束 ---

def test_map_kind_mismatch_rejected() -> None:
    expect_error(
        _wrap(
            "10 DIM m AS HANDLE AS STR_MAP AS VAR\n20 DIM v AS NUM AS DOUBLE AS VAR",
            "110 m = M.NEW_STR()\n120 v = M.GET(m, \"k\")",
        ),
        "类型不兼容",
    )


def test_map_key_must_be_string() -> None:
    expect_error(
        _wrap(
            "10 DIM m AS HANDLE AS MAP AS VAR\n20 DIM v AS NUM AS DOUBLE AS VAR",
            "110 m = M.NEW()\n120 v = M.GET(m, 42)",
        ),
        "类型不兼容",
    )


def test_unowned_map_handle_rejected() -> None:
    expect_error(
        _wrap(
            "10 DIM n AS NUM AS LONG AS VAR",
            "110 n = M.LENGTH(M.NEW())",
        ),
        "必须先赋给",
    )


def test_unowned_keys_result_rejected() -> None:
    # KEYS 返回的 STR_LIST 也是显式资源，不能匿名嵌套
    expect_error(
        _wrap(
            "10 DIM m AS HANDLE AS MAP AS VAR\n20 DIM n AS NUM AS LONG AS VAR",
            "110 m = M.NEW()\n120 n = L.LENGTH_STR(M.KEYS(m))",
            uses="5 USE SYS.MAP AS M\n6 USE SYS.LIST AS L",
        ),
        "必须先赋给",
    )


@pytest.mark.parametrize(
    ("body", "diagnostic"),
    [
        ('120 PRINT M.SET_MOVE(dict, "key", "literal")', "同类型的资源变量或字段"),
        ('120 PRINT M.SET_MOVE(dict, "key", NULL)', "同类型的资源变量或字段"),
        ('120 CONST frozen AS STRING = "const"\n130 PRINT M.SET_MOVE(dict, "key", frozen)', "源不能是 CONST"),
        ('120 view f= value\n130 PRINT M.SET_MOVE(dict, "key", value)', "已被 f= 借出"),
        ('120 view f= value\n130 PRINT M.SET_MOVE(dict, "key", view)', "借用来的变量不持有所有权"),
        ('120 PRINT M.SET_MOVE(dict, "key", value)\n130 PRINT M.SET_MOVE(dict, "key", value)', "已被 m= 移走"),
        ('120 PRINT M.SET_MOVE(dict, "key", value)\n130 PRINT value', "已被 m= 移走"),
    ],
)
def test_managed_map_requires_an_owned_move_source(body: str, diagnostic: str) -> None:
    # dict 未构造，即使操作返回失败，也要先重新初始化源才能再次使用。
    expect_error(_wrap("", f"""105 DIM value AS STRING AS VAR
106 DIM view AS STRING AS VAR
110 DIM dict AS MAP OF STRING AS VAR
{body}"""), diagnostic)


def test_managed_map_cannot_move_globals_during_global_initialization() -> None:
    expect_error(_wrap(
        '10 DIM dict AS MAP OF STRING AS VAR\n20 DIM value AS STRING AS VAR = "global"\n'
        '30 DIM ok AS BOOL AS VAR = M.SET_MOVE(dict, "key", value)',
        "110 PRINT ok",
    ), "不能从全局变量移走资源")


# --- 端到端 ---

_E2E_SOURCE = """10 USE SYS.MAP AS M
20 USE SYS.LIST AS L
30 DIM scores AS HANDLE AS MAP AS VAR
40 DIM labels AS HANDLE AS STR_MAP AS VAR
50 DIM keys AS HANDLE AS STR_LIST AS VAR
60 DIM ok AS BOOL AS VAR
70 SUB main AS PUBLIC AS VOID
80 scores = M.NEW()
90 ok = M.SET(scores, "alice", 95)
100 ok = M.SET(scores, "bob", 87)
110 ok = M.SET(scores, "alice", 99)
120 PRINT M.LENGTH(scores)
130 PRINT M.GET(scores, "alice")
140 PRINT M.HAS(scores, "bob")
150 ok = M.REMOVE(scores, "bob")
160 PRINT M.HAS(scores, "bob")
170 keys = M.KEYS(scores)
180 PRINT L.JOIN_STR(keys, ",")
190 ok = L.CLOSE_STR(keys)
200 ok = M.CLEAR(scores)
210 PRINT M.LENGTH(scores)
220 ok = M.CLOSE(scores)
230 labels = M.NEW_STR()
240 ok = M.SET_STR(labels, "en", "hello")
250 ok = M.SET_STR(labels, "en", "hi")
260 PRINT M.GET_STR(labels, "en")
270 ok = M.CLOSE_STR(labels)
280 PRINT M.GET(scores, "alice")
290 PRINT M.LAST_ERROR()
300 .ENDSUB
310 CALL main
320 END
"""

_E2E_EXPECTED = [
    "2",
    "99",
    "1",
    "0",
    "alice",
    "0",
    "hi",
    "0",
    "invalid or closed MAP handle",
]


@pytest.mark.e2e
@requires_c_compiler
def test_e2e_map_operations_run() -> None:
    from sonalgebraic.driver.compiler import build_exe

    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        src = Path(temp) / "maps.sa"
        src.write_text(_E2E_SOURCE, encoding="utf-8")
        exe = Path(temp) / ("maps.exe" if sys.platform == "win32" else "maps")
        build_exe(src, exe, keep_c=False)
        proc = subprocess.run([str(exe)], text=True, capture_output=True)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.splitlines() == _E2E_EXPECTED


def _run_managed_map_source(source: str) -> list[str]:
    from sonalgebraic.driver.compiler import build_exe

    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        src = Path(temp) / "managed_map.sa"
        src.write_text(source, encoding="utf-8")
        exe = Path(temp) / ("managed_map.exe" if sys.platform == "win32" else "managed_map")
        build_exe(src, exe, keep_c=False, backend="c")
        proc = subprocess.run([str(exe)], cwd=temp, text=True, capture_output=True)
        assert proc.returncode == 0, proc.stderr
        return proc.stdout.splitlines()


@pytest.mark.e2e
@requires_c_compiler
def test_e2e_managed_map_keys_return_an_independent_snapshot() -> None:
    source = """10 USE SYS.MAP AS M
20 USE SYS.LIST AS L
30 SUB snapshot(dict AS MAP OF BOOL AS REF) AS LIST OF STRING
40 RETURN M.KEYS(dict)
50 .ENDSUB
60 SUB main AS PUBLIC AS VOID
70 DIM dict AS MAP OF BOOL AS VAR = NEW MAP OF BOOL
80 PRINT M.SET(dict, "before", 0.5)
90 PRINT M.GET(dict, "before")
100 DIM keys AS LIST OF STRING AS VAR = snapshot(dict)
110 PRINT L.SET(keys, 0, "only in snapshot")
120 PRINT M.HAS(dict, "before")
130 PRINT M.HAS(dict, "only in snapshot")
140 keys = M.KEYS(dict)
150 PRINT M.REMOVE(dict, "before")
160 PRINT M.SET(dict, "after", 0)
170 PRINT M.CLOSE(dict)
180 PRINT L.LENGTH(keys)
190 PRINT L.GET(keys, 0)
200 .ENDSUB
210 CALL main
220 END
"""
    assert _run_managed_map_source(source) == ["1", "1", "1", "1", "0", "1", "1", "1", "1", "before"]


@pytest.mark.e2e
@requires_c_compiler
def test_e2e_managed_map_temporary_keys_do_not_exhaust_slots() -> None:
    source = _wrap("", """110 DIM dict AS MAP OF NUM AS LONG AS VAR = NEW MAP OF NUM AS LONG
120 DIM ok AS BOOL AS VAR = M.SET(dict, "key", 1)
130 DIM i AS NUM AS LONG AS VAR
140 FOR i = 1 TO 150
150 ok = ok AND M.KEYS(dict) <> NULL
160 ok = ok AND NULL <> (NEW MAP OF NUM AS LONG)
170 .ENDFOR
180 PRINT ok""")
    # `LIST OF STRING` 没出现在源码里，KEYS 仍须产生自己的 ops 表，并在比较后回收快照。
    assert _run_managed_map_source(source) == ["1"]


@pytest.mark.e2e
@requires_c_compiler
def test_e2e_managed_container_error_survives_cleanup_and_queries() -> None:
    # 第 129 个活 MAP 的构造失败；退出 SCOPE 的隐式析构不能清掉该错误。
    maps = "\n".join(f"{130 + i} DIM dict{i} AS MAP OF BOOL AS VAR = NEW MAP OF BOOL" for i in range(129))
    source = _wrap("", f"""110 DIM bare AS HANDLE AS MAP AS VAR
120 SCOPE
{maps}
260 PRINT dict128 = NULL
270 .ENDSCOPE
280 PRINT M.GET(bare, "missing")
290 PRINT M.LAST_ERROR()
300 PRINT M.LAST_ERROR_MANAGED()
310 PRINT L.LAST_ERROR_MANAGED()
320 DIM dict AS MAP OF BOOL AS VAR
330 PRINT M.CLOSE(dict)
340 DIM detail AS STRING AS VAR = L.LAST_ERROR_MANAGED()
350 PRINT M.LAST_ERROR_MANAGED()
360 DIM items AS LIST OF BOOL AS VAR = NEW LIST OF BOOL
370 PRINT L.LAST_ERROR_MANAGED() = ""
380 PRINT L.GET(items, 0)
390 PRINT M.LAST_ERROR_MANAGED()
400 PRINT detail""", uses="5 USE SYS.MAP AS M\n6 USE SYS.LIST AS L")
    assert _run_managed_map_source(source) == [
        "1", "0", "invalid or closed MAP handle", "too many live dicts", "too many live dicts",
        "0", "invalid or closed dict handle", "1", "0", "container index out of range", "invalid or closed dict handle",
    ]


@pytest.mark.e2e
@requires_c_compiler
def test_e2e_managed_map_moves_file_fields_and_nested_maps() -> None:
    source = """10 USE SYS.MAP AS M
20 USE SYS.FILE AS F
30 FOR ENTITY AS file_owner
40 DIM stream AS FILE AS VAR
50 .ENDENTITY
60 SUB main AS PUBLIC AS VOID
70 DIM outer AS MAP OF MAP OF FILE AS VAR = NEW MAP OF MAP OF FILE
80 SCOPE
90 DIM inner AS MAP OF FILE AS VAR = NEW MAP OF FILE
100 DIM box AS ENTITY AS file_owner AS VAR
110 box.stream = F.OPEN("managed_map.sa", "READ")
120 PRINT M.SET_MOVE(inner, "file", box.stream)
130 PRINT M.SET_MOVE(outer, "map", inner)
140 .ENDSCOPE
150 DIM recovered AS MAP OF FILE AS VAR = M.TAKE(outer, "map")
160 DIM stream AS FILE AS VAR = M.TAKE(recovered, "file")
170 PRINT M.CLOSE(outer)
180 PRINT M.CLOSE(recovered)
190 PRINT F.READ(stream, 2)
200 PRINT F.CLOSE(stream)
210 .ENDSUB
220 CALL main
230 END
"""
    assert _run_managed_map_source(source) == ["1", "1", "1", "1", "10", "1"]


@pytest.mark.e2e
@requires_c_compiler
def test_e2e_map_rehash_survives_many_keys() -> None:
    # 40 个 key 触发 16 桶两次 rehash，验证 rehash 后取值仍正确
    source = """10 USE SYS.MAP AS M
20 DIM m AS HANDLE AS MAP AS VAR
30 DIM ok AS BOOL AS VAR
40 DIM i AS NUM AS LONG AS VAR
50 DIM total AS NUM AS DOUBLE AS VAR
60 SUB main AS PUBLIC AS VOID
70 m = M.NEW()
80 FOR i = 1 TO 40
90 ok = M.SET(m, F"key{i}", i)
100 .ENDFOR
110 total = 0
120 FOR i = 1 TO 40
130 total = total + M.GET(m, F"key{i}")
140 .ENDFOR
150 PRINT M.LENGTH(m)
160 PRINT total
170 ok = M.CLOSE(m)
180 .ENDSUB
190 CALL main
200 END
"""
    from sonalgebraic.driver.compiler import build_exe

    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        src = Path(temp) / "maprehash.sa"
        src.write_text(source, encoding="utf-8")
        exe = Path(temp) / ("maprehash.exe" if sys.platform == "win32" else "maprehash")
        build_exe(src, exe, keep_c=False)
        proc = subprocess.run([str(exe)], text=True, capture_output=True)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.splitlines() == ["40", "820"]


@pytest.mark.e2e
@requires_c_compiler
@pytest.mark.parametrize(
    ("source", "output"),
    [
        (_E2E_SOURCE, _E2E_EXPECTED),
        (_wrap("", """110 DIM dict AS MAP OF STRING AS VAR = NEW MAP OF STRING
120 SCOPE
121 DIM value AS STRING AS VAR = "value"
130 PRINT M.SET_MOVE(dict, "key1", value)
135 .ENDSCOPE
140 DIM view AS STRING AS VAR
150 view f= M.BORROW(dict, F"key{1}")
160 PRINT view
170 PRINT M.KEYS(dict) <> NULL
180 DIM unavailable AS MAP OF STRING AS VAR
190 DIM value AS STRING AS VAR = "retained on failure"
200 PRINT M.SET_MOVE(unavailable, "key", value)
210 PRINT M.LAST_ERROR_MANAGED()
"""), ["1", "value", "1", "0", "invalid or closed dict handle"]),
    ],
    ids=["bare", "managed-string"],
)
def test_e2e_map_is_leak_free(source: str, output: list[str]) -> None:
    gcc = shutil.which("gcc")
    if gcc is None:
        pytest.skip("需要 gcc 做 malloc 计数插桩")
    from sonalgebraic.driver.compiler import compile_to_c

    shim = (
        "#include <stdio.h>\n#include <stdlib.h>\n"
        "static long sa__live=0;\n"
        "static void* sa__m(size_t n){void* p=malloc(n); if(p)sa__live++; return p;}\n"
        "static void* sa__c(size_t n,size_t s){void* p=calloc(n,s); if(p)sa__live++; return p;}\n"
        "static void* sa__r(void* q,size_t n){ if(!q) return sa__m(n); return realloc(q,n);}\n"
        "static void sa__f(void* p){ if(p){sa__live--; free(p);}}\n"
        "static void sa__rep(void){ fprintf(stderr,\"SA_LIVE=%ld\\n\", sa__live);}\n"
        "#define malloc sa__m\n#define calloc sa__c\n#define realloc sa__r\n#define free sa__f\n"
    )
    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        src = Path(temp) / "maps.sa"
        src.write_text(source, encoding="utf-8")
        c_path = Path(temp) / "maps.c"
        compile_to_c(src, c_path)
        patched = shim + "\n" + c_path.read_text(encoding="utf-8")
        patched = patched.replace("sa_program_end:", "sa_program_end: atexit(sa__rep);", 1)
        c_path.write_text(patched, encoding="utf-8")
        exe = Path(temp) / ("maps_counted.exe" if sys.platform == "win32" else "maps_counted")
        compile_proc = subprocess.run([gcc, str(c_path), "-O2", "-std=c11", "-o", str(exe), "-lm"], text=True, capture_output=True)
        assert compile_proc.returncode == 0, compile_proc.stderr
        proc = subprocess.run([str(exe)], text=True, capture_output=True)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.splitlines() == output
        assert "SA_LIVE=0" in proc.stderr, f"检测到内存泄漏: {proc.stderr}"


@pytest.mark.e2e
@requires_c_compiler
def test_e2e_managed_map_copies_symbol_inputs_and_owns_get_results() -> None:
    source = _wrap("", """110 DIM dict AS MAP OF SYMBOL AS VAR = NEW MAP OF SYMBOL
120 DIM wave AS SYMBOL AS VAR = 3
130 PRINT M.SET(dict, "literal", 1)
140 PRINT M.SET(dict, "expression", wave + 2)
150 PRINT M.SET(dict, "variable", wave)
160 PRINT M.SET(dict, "copied", M.GET(dict, "expression"))
170 DIM saved AS SYMBOL AS VAR = M.GET(dict, "expression")
180 wave = 9
190 PRINT EVAL(M.GET(dict, "literal"))
200 PRINT EVAL(M.GET(dict, "variable"))
210 PRINT EVAL(M.GET(dict, "copied"))
220 PRINT M.CLOSE(dict)
230 PRINT EVAL(saved)""")
    assert _run_managed_map_source(source) == ["1", "1", "1", "1", "1", "3", "5", "1", "5"]
