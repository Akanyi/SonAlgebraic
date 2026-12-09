from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from conftest import build_temp, compile_c, expect_error, requires_c_compiler, requires_native_compiler
from sonalgebraic.__main__ import main as cli_main
from sonalgebraic.analysis.typesys import runtime_features_for_program
from sonalgebraic.backend.native import generate_native_llvm_ir
from sonalgebraic.driver.compiler import build_exe
from sonalgebraic.frontend.parser import parse_program
from sonalgebraic.analysis.semantics import check_program
from sonalgebraic.packaging.module_compiler import compile_project
from sonalgebraic.packaging.slib import build_slib


_FILE_SOURCE = '''10 USE SYS.FILE AS F
20 DIM handle AS HANDLE AS FILE AS VAR
30 DIM text AS STRING AS VAR
40 DIM cwd AS STRING AS VAR
50 DIM absolute AS STRING AS VAR
60 DIM written AS NUM AS LONG AS VAR
70 DIM size AS NUM AS LONG AS VAR
80 DIM ok AS BOOL AS VAR
90 SUB main AS PUBLIC AS VOID
100 handle = F.OPEN("roundtrip.txt", "WRITE")
110 written = F.WRITE(handle, "hello file")
120 ok = F.CLOSE(handle)
130 handle = NULL
140 ok = F.APPEND_TEXT("roundtrip.txt", "!")
150 text = F.READ_TEXT("roundtrip.txt")
160 handle = F.OPEN("roundtrip.txt", "READ")
170 size = F.SIZE(handle)
180 ok = F.CLOSE(handle)
185 handle = NULL
190 cwd = F.CWD()
200 absolute = F.ABSOLUTE("roundtrip.txt")
210 PRINT F"text={text}"
220 PRINT F"written={written} size={size}"
230 PRINT F"exists={F.EXISTS(absolute)} file={F.IS_FILE(absolute)} dir={F.IS_DIR(cwd)}"
240 PRINT F"closed_null={handle = NULL}"
250 .ENDSUB
260 CALL main
270 END
'''


def test_handle_kind_is_nominal() -> None:
    expect_error(
        '''10 DIM file AS HANDLE AS FILE AS VAR
20 DIM socket AS HANDLE AS SOCKET AS VAR
30 SUB main AS PUBLIC AS VOID
40 file = socket
50 .ENDSUB
60 CALL main
70 END
''',
        "类型不兼容",
    )


def test_handle_parameter_accepts_null_without_pointer_c_literal() -> None:
    source = '''10 SUB isNull(file AS HANDLE AS FILE) AS BOOL
20 RETURN file = NULL
30 .ENDSUB
40 DIM result AS BOOL AS VAR
50 SUB main AS PUBLIC AS VOID
60 result = CALL isNull(NULL)
70 .ENDSUB
80 CALL main
90 END
'''
    c = compile_c(source)
    assert "sa_isnull(0)" in c


def test_handle_array_requires_indexed_assignment() -> None:
    expect_error(
        '''10 DIM files[2] AS HANDLE AS FILE AS VAR
20 DIM file AS HANDLE AS FILE AS VAR
30 SUB main AS PUBLIC AS VOID
40 file = files
50 .ENDSUB
60 CALL main
70 END
''',
        "数组不能整体赋值",
    )


def test_file_module_generates_c_and_native_ir() -> None:
    checked = check_program(parse_program(_FILE_SOURCE))
    c = compile_c(_FILE_SOURCE)
    ir = generate_native_llvm_ir(checked)
    assert "#define SA_ENABLE_FILE" in c
    assert "#define SA_ENABLE_BINARY" not in c
    assert "SaHandle sa_handle = 0;" in c
    assert "sa_file_open" in c
    assert "declare i64 @sa_file_open(ptr, ptr)" in ir
    assert "call i32 @sa_file_close" in ir


def _run_file_program(temp: str, backend: str) -> list[str]:
    root = Path(temp)
    source = root / "file.sa"
    source.write_text(_FILE_SOURCE, encoding="utf-8")
    exe = root / f"file_{backend}.exe"
    build_exe(source, exe, keep_c=False, backend=backend)
    proc = subprocess.run([str(exe)], cwd=root, text=True, capture_output=True)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.splitlines()


_FILE_EXPECTED = [
    "text=hello file!",
    "written=10 size=11",
    "exists=1 file=1 dir=1",
    "closed_null=1",
]


@requires_c_compiler
def test_c_backend_file_module_roundtrip() -> None:
    with build_temp("sonalgebraic-file-c-") as temp:
        assert _run_file_program(temp, "c") == _FILE_EXPECTED


@requires_native_compiler
def test_native_backend_file_module_roundtrip() -> None:
    with build_temp("sonalgebraic-file-native-") as temp:
        assert _run_file_program(temp, "native") == _FILE_EXPECTED


@pytest.mark.parametrize(("statement", "kind"), [
    ('40 PRINT F.TELL(F.OPEN("data", "READ"))', "FILE"),
    ('40 IF F.OPEN("data", "READ") <> NULL THEN\n50 .ENDIF', "FILE"),
    ("40 WHILE B.NEW(2) <> NULL\n50 .ENDWHILE", "BUFFER"),
])
def test_handle_factory_requires_an_owner_even_in_conditions(statement: str, kind: str) -> None:
    expect_error(
        "10 USE SYS.FILE AS F\n20 USE SYS.BINARY AS B\n30 SUB main AS PUBLIC AS VOID\n"
        f"{statement}\n60 .ENDSUB\n70 CALL main\n80 END\n",
        f"必须先赋给 HANDLE AS {kind}",
    )


_FILE_BUFFER_SOURCE = '''10 USE SYS.FILE AS F
20 USE SYS.BINARY AS B
21 SUB report(result AS NUM AS LONG, errorText AS STRING) AS VOID
22 PRINT result
23 PRINT errorText <> ""
24 .ENDSUB
30 SUB main AS PUBLIC AS VOID
40 DIM file AS HANDLE AS FILE = F.OPEN("binary.dat", "UPDATE")
50 DIM source AS HANDLE AS BUFFER = B.HEX_DECODE("1100FF22")
60 DIM target AS HANDLE AS BUFFER = B.HEX_DECODE("AAAAAAAAAA")
70 DIM empty AS HANDLE AS BUFFER = B.NEW(0)
80 PRINT F.READ(file, 1)
90 PRINT F.WRITE_BUFFER(file, source, 1, 2)
100 PRINT F.READ(file, 1)
110 PRINT F.SEEK(file, 1, "START")
120 PRINT F.READ_BUFFER(file, target, 1, 4)
130 PRINT B.HEX_ENCODE(target)
140 PRINT F.READ_BUFFER(file, target, 0, 1)
150 PRINT F.LAST_ERROR() = ""
160 CALL report(F.READ_BUFFER(file, target, 3, 3), F.LAST_ERROR())
180 PRINT F.READ_BUFFER(file, empty, 0, 0)
190 PRINT F.LAST_ERROR() = ""
200 PRINT F.WRITE_BUFFER(file, source, 4, 0)
210 PRINT F.WRITE_BUFFER(file, empty, 0, 0)
220 PRINT F.WRITE_BUFFER(file, source, 4294967296, 1)
230 PRINT F.LAST_ERROR() <> ""
240 PRINT F.WRITE_BUFFER(file, source, -1, 0)
250 PRINT F.READ_BUFFER(file, target, 0, -1)
260 PRINT F.READ_BUFFER(file, target, 0, 4294967296)
270 PRINT F.READ_BUFFER(file, NULL, 0, 0)
280 PRINT F.LAST_ERROR() <> ""
290 PRINT F.TELL(file)
300 PRINT F.WRITE(file, "!")
301 PRINT F.SEEK(file, 1, "START")
302 PRINT F.READ(file, 1) = ""
303 PRINT F.LAST_ERROR() <> ""
304 PRINT F.WRITE_BUFFER(file, source, 2, 1)
310 PRINT F.CLOSE(file)
320 PRINT F.READ_BUFFER(file, target, 0, 1)
330 PRINT F.LAST_ERROR() <> ""
340 file = F.OPEN("binary.dat", "READ")
350 PRINT F.WRITE_BUFFER(file, source, 0, 1)
360 PRINT F.LAST_ERROR() <> ""
370 PRINT F.READ_BUFFER(file, target, 0, 1)
380 PRINT F.LAST_ERROR() = ""
390 PRINT F.CLOSE(file)
400 PRINT B.CLOSE(source)
410 PRINT B.CLOSE(target)
420 PRINT B.CLOSE(empty)
430 .ENDSUB
440 CALL main
450 END
'''


_FILE_BUFFER_MODULE = '''10 USE SYS.FILE AS F
20 SUB transfer(file AS HANDLE AS FILE, buffer AS HANDLE AS BUFFER) AS PUBLIC AS BOOL
30 RETURN F.READ_BUFFER(file, buffer, 0, 0) = -1 AND F.WRITE_BUFFER(file, buffer, 0, 0) = -1
40 .ENDSUB
'''


@pytest.mark.parametrize("member", ["READ_BUFFER", "WRITE_BUFFER"])
def test_file_buffer_call_enables_binary_without_binary_use(member: str) -> None:
    source = f'''10 USE SYS.FILE AS Storage
20 SUB transfer(file AS HANDLE AS FILE, buffer AS HANDLE AS BUFFER) AS PUBLIC AS NUM AS LONG
30 RETURN Storage.{member}(file, buffer, 0, 0)
40 .ENDSUB
'''
    checked = check_program(parse_program(source), require_main=False)
    assert runtime_features_for_program(checked.program, checked.uses) == {"file", "binary"}


@pytest.mark.parametrize("backend", [
    pytest.param("c", marks=requires_c_compiler),
    pytest.param("native", marks=requires_native_compiler),
])
@pytest.mark.parametrize("split_module", [False, True])
def test_file_buffer_cli_discard_c(backend: str, split_module: bool) -> None:
    with build_temp("sonalgebraic-file-buffer-") as temp:
        root = Path(temp)
        data = root / "binary.dat"
        data.write_bytes(b"AxxZ")
        source = root / "main.sa"
        exe = root / "main.exe"
        if split_module:
            (root / "filelib.sa").write_text(_FILE_BUFFER_MODULE, encoding="utf-8")
            source_text = '''10 USE FILELIB AS L
20 SUB main AS PUBLIC AS VOID
30 PRINT L.transfer(NULL, NULL)
40 .ENDSUB
50 CALL main
60 END
'''
            expected = ["1"]
        else:
            source_text = _FILE_BUFFER_SOURCE
            expected = [
                "A", "2", "Z", "1", "3", "AA00FF5AAA", "0", "1",
                "-1", "1", "0", "1", "0", "0", "-1", "1", "-1", "-1", "-1", "-1", "1",
                "4", "1", "1", "1", "1", "1", "1", "-1", "1", "-1", "1", "1", "1", "1", "1", "1", "1",
            ]
        source.write_text(source_text, encoding="utf-8")
        assert cli_main(["build", str(source), "-o", str(exe), "--backend", backend, "--discard-c"]) == 0
        proc = subprocess.run([str(exe)], cwd=root, text=True, capture_output=True, check=True)
        assert proc.stdout.splitlines() == expected
        assert {path.name for path in root.iterdir()} == (
            {"binary.dat", "main.sa", "main.exe", "filelib.sa"} if split_module
            else {"binary.dat", "main.sa", "main.exe"}
        )
        if not split_module:
            assert data.read_bytes() == b"A\x00\xffZ!"


def test_desktop_module_generates_native_calls() -> None:
    source = '''10 USE SYS.DESKTOP AS D
20 DIM ok AS BOOL AS VAR
30 DIM text AS STRING AS VAR
40 SUB main AS PUBLIC AS VOID
50 ok = D.CLIPBOARD_SET("hello")
60 text = D.CLIPBOARD_GET()
70 ok = D.OPEN("https://example.com")
80 ok = D.MESSAGE("SonAlgebraic", text)
90 PRINT D.LAST_ERROR()
100 .ENDSUB
110 CALL main
120 END
'''
    checked = check_program(parse_program(source))
    c = compile_c(source)
    ir = generate_native_llvm_ir(checked)
    assert "#define SA_ENABLE_DESKTOP" in c
    assert "sa_desktop_clipboard_set" in c
    assert "declare i32 @sa_desktop_open(ptr)" in ir
    assert "declare ptr @sa_desktop_clipboard_get()" in ir


@requires_c_compiler
def test_desktop_module_links_without_running() -> None:
    source = '''10 USE SYS.DESKTOP AS D
20 DIM ok AS BOOL AS VAR
30 SUB main AS PUBLIC AS VOID
40 ok = D.OPEN("https://example.com")
50 .ENDSUB
60 CALL main
70 END
'''
    with build_temp("sonalgebraic-desktop-link-") as temp:
        root = Path(temp)
        source_path = root / "desktop.sa"
        source_path.write_text(source, encoding="utf-8")
        build_exe(source_path, root / "desktop.exe", keep_c=False, backend="c")


@requires_native_compiler
def test_native_desktop_module_links_without_running() -> None:
    source = '''10 USE SYS.DESKTOP AS D
20 DIM ok AS BOOL AS VAR
30 SUB main AS PUBLIC AS VOID
40 ok = D.OPEN("https://example.com")
50 .ENDSUB
60 CALL main
70 END
'''
    with build_temp("sonalgebraic-desktop-native-link-") as temp:
        root = Path(temp)
        source_path = root / "desktop.sa"
        source_path.write_text(source, encoding="utf-8")
        build_exe(source_path, root / "desktop.exe", keep_c=False, backend="native")


def test_user_module_propagates_file_runtime_feature() -> None:
    module_source = '''10 USE SYS.FILE AS F
20 SUB exists(path AS STRING) AS PUBLIC AS BOOL
30 RETURN F.EXISTS(path)
40 .ENDSUB
'''
    main_source = '''10 USE FILELIB AS L
20 DIM result AS BOOL AS VAR
30 SUB main AS PUBLIC AS VOID
40 result = CALL L.exists("missing.txt")
50 .ENDSUB
60 CALL main
70 END
'''
    with build_temp("sonalgebraic-file-module-") as temp:
        root = Path(temp)
        (root / "filelib.sa").write_text(module_source, encoding="utf-8")
        main = root / "main.sa"
        main.write_text(main_source, encoding="utf-8")
        plan = compile_project(main, root / "out")
        assert "#define SA_ENABLE_FILE" in plan.runtime_c.read_text(encoding="utf-8")
        assert plan.modules["filelib"].runtime_features == ["file"]


def test_source_slib_preserves_file_runtime_feature() -> None:
    module_source = '''10 USE SYS.FILE AS F
20 SUB exists(path AS STRING) AS PUBLIC AS BOOL
30 RETURN F.EXISTS(path)
40 .ENDSUB
'''
    main_source = '''10 USE FILELIB AS L
20 DIM result AS BOOL AS VAR
30 SUB main AS PUBLIC AS VOID
40 result = CALL L.exists("missing.txt")
50 .ENDSUB
60 CALL main
70 END
'''
    with build_temp("sonalgebraic-file-slib-") as temp:
        root = Path(temp)
        module = root / "filelib.sa"
        module.write_text(module_source, encoding="utf-8")
        build_slib(module, root / "filelib.slib")
        module.unlink()
        main = root / "main.sa"
        main.write_text(main_source, encoding="utf-8")
        plan = compile_project(main, root / "out")
        assert "#define SA_ENABLE_FILE" in plan.runtime_c.read_text(encoding="utf-8")
        assert plan.modules["filelib"].runtime_features == ["file"]
