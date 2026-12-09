"""托管容器使用共享 C runtime 的 native 编译与运行回归。"""
from pathlib import Path
import subprocess
import sys

import pytest

from conftest import build_temp, requires_native_compiler
from sonalgebraic.analysis.semantics import check_program
from sonalgebraic.analysis.typesys import runtime_features_for_program
from sonalgebraic.driver.compiler import _native_runtime_source, build_exe, compile_to_native_ir
from sonalgebraic.frontend.parser import parse_program
from test_native_coroutines import _WRAP, _numbered, requires_wrap


def _run_native(root: Path, source: str) -> list[str]:
    app = root / "app.sa"
    app.write_text(_numbered(source), encoding="utf-8")
    exe = root / "app.exe"
    build_exe(app, exe, keep_c=False, backend="native")
    result = subprocess.run([exe], cwd=root, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


@pytest.mark.e2e
@requires_native_compiler
def test_native_managed_map_keys_and_error_buffers() -> None:
    source = '''
    USE SYS.MAP AS M
    USE SYS.LIST AS L
    SUB keys_of(flags AS MAP OF BOOL AS REF) AS LIST OF STRING
        RETURN M.KEYS(flags)
    .ENDSUB
    SUB main AS PUBLIC AS VOID
        DIM flags AS MAP OF BOOL AS VAR = NEW MAP OF BOOL
        DIM key AS STRING AS VAR = "original"
        PRINT M.SET(flags, key, 0.5)
        key = "replaced"
        PRINT M.HAS(flags, "original")
        PRINT M.GET(flags, "original")
        PRINT M.SET_MOVE(flags, "empty", FALSE)
        PRINT M.TAKE(flags, "empty")
        PRINT M.LENGTH(flags)
        DIM keys AS LIST OF STRING AS VAR = keys_of(flags)
        PRINT keys = NULL
        DIM pointer AS CPTR AS VAR = NULL
        PRINT NULL = pointer
        PRINT M.REMOVE(flags, "original")
        PRINT M.CLEAR(flags)
        PRINT M.GET(flags, "missing")
        DIM message AS STRING AS VAR = M.LAST_ERROR_MANAGED()
        PRINT M.LAST_ERROR()
        PRINT L.LAST_ERROR_MANAGED()
        PRINT M.CLOSE(flags)
        PRINT L.GET(keys, 0)
        PRINT L.GET(keys, 1)
        PRINT M.LAST_ERROR_MANAGED()
        PRINT message
        PRINT L.CLOSE(keys)
        PRINT L.LAST_ERROR_MANAGED()
        DIM absent AS MAP OF BOOL AS VAR
        PRINT NULL <> M.KEYS(absent)
    .ENDSUB
    CALL main
    END
    '''
    with build_temp("native-managed-map-") as temp:
        assert _run_native(Path(temp), source) == [
            "1", "1", "1", "1", "0", "1", "0", "1", "1", "1", "0", "", "dict key not found", "1",
            "original", "", "container index out of range", "dict key not found", "1", "", "0",
        ]


@pytest.mark.e2e
@requires_native_compiler
def test_native_container_moves_and_drops_release_their_slots() -> None:
    source = '''
    USE SYS.MAP AS M
    USE SYS.LIST AS L
    SUB snapshot(flags AS MAP OF LIST OF STRING AS REF) AS LIST OF STRING
        RETURN M.KEYS(flags)
    .ENDSUB
    SUB main AS PUBLIC AS VOID
        DIM data AS MAP OF LIST OF STRING AS VAR = NEW MAP OF LIST OF STRING
        SCOPE
            DIM source AS LIST OF STRING AS VAR = NEW LIST OF STRING
            DIM text AS STRING AS VAR = "transferred"
            PRINT L.PUSH_MOVE(source, text)
            PRINT M.SET_MOVE(data, "inner", source)
        .ENDSCOPE
        SCOPE
            DIM view AS LIST OF STRING AS VAR = NEW LIST OF STRING
            view f= M.BORROW(data, "inner")
            PRINT L.GET(view, 0)
        .ENDSCOPE
        DIM item AS LIST OF STRING AS VAR = M.TAKE(data, "inner")
        PRINT M.LENGTH(data)
        DIM value AS STRING AS VAR = L.TAKE(item, 0)
        PRINT L.CLOSE(item)
        PRINT value
        DIM trace AS ERROR AS VAR
        DIM i AS NUM AS LONG AS VAR
        DIM list_holder AS LIST OF MAP OF BOOL AS VAR = NEW LIST OF MAP OF BOOL
        DIM ok AS BOOL AS VAR
        FOR i = 1 TO 130
            IF FALSE OR NULL <> M.KEYS(data) THEN
                ok = TRUE
            ELSE
                PRINT "snapshot allocation failed"
            .ENDIF
            TRY CALL snapshot(data) TRACEBACK ERROR AS trace
            CATCH ANY AS caught
                PRINT caught
            .ENDTRY
            DIM rejected AS MAP OF BOOL AS VAR = NEW MAP OF BOOL
            ok = L.INSERT_MOVE(list_holder, 1, rejected)
        .ENDFOR
        PRINT L.LAST_ERROR_MANAGED()
        DIM available AS MAP OF BOOL AS VAR = NEW MAP OF BOOL
        PRINT M.LENGTH(available)
        DIM keys AS LIST OF STRING AS VAR = snapshot(data)
        PRINT L.LENGTH(keys)
    .ENDSUB
    CALL main
    END
    '''
    # The runtime only has 128 live slots. A discarded snapshot or rejected move
    # that loses ownership would exhaust its table before the final allocations.
    with build_temp("native-container-move-") as temp:
        assert _run_native(Path(temp), source) == [
            "1", "1", "transferred", "0", "1", "transferred", "container index out of range", "0", "0",
        ]


@pytest.mark.e2e
@requires_native_compiler
def test_native_containers_cross_source_module_c_abi() -> None:
    module = '''
    USE SYS.MAP AS M
    USE SYS.LIST AS L
    SUB make_flags() AS PUBLIC AS MAP OF BOOL
        DIM flags AS MAP OF BOOL AS VAR = NEW MAP OF BOOL
        DIM ok AS BOOL AS VAR = M.SET(flags, "c", TRUE)
        RETURN flags
    .ENDSUB
    SUB write_flag(flags AS MAP OF BOOL AS REF, flag AS BOOL) AS PUBLIC AS BOOL
        DIM ok AS BOOL AS VAR = M.SET(flags, "native", flag)
        RETURN M.GET(flags, "c")
    .ENDSUB
    SUB keys_of(flags AS MAP OF BOOL AS REF) AS PUBLIC AS LIST OF STRING
        RETURN M.KEYS(flags)
    .ENDSUB
    SUB get_first(keys AS LIST OF STRING AS REF) AS PUBLIC AS STRING
        RETURN L.GET(keys, 0)
    .ENDSUB
    '''
    source = '''
    USE worker AS W
    USE SYS.MAP AS M
    USE SYS.LIST AS L
    SUB main AS PUBLIC AS VOID
        DIM flags AS MAP OF BOOL AS VAR = W.make_flags()
        PRINT W.write_flag(flags, FALSE)
        PRINT M.GET(flags, "native")
        PRINT M.SET(flags, "c", FALSE)
        PRINT W.write_flag(flags, TRUE)
        PRINT M.GET(flags, "native")
        DIM ok AS BOOL AS VAR = M.REMOVE(flags, "c")
        DIM keys AS LIST OF STRING AS VAR = W.keys_of(flags)
        PRINT M.CLOSE(flags)
        PRINT L.GET(keys, 0)
        PRINT W.get_first(keys)
        PRINT L.CLOSE(keys)
    .ENDSUB
    CALL main
    END
    '''
    with build_temp("native-container-module-") as temp:
        root = Path(temp)
        (root / "worker.sa").write_text(_numbered(module), encoding="utf-8")
        assert _run_native(root, source) == ["1", "0", "1", "0", "1", "1", "native", "native", "1"]


@pytest.mark.e2e
@requires_wrap
def test_native_container_value_copies_and_expression_temporaries() -> None:
    source = _numbered('''
    USE SYS.MAP AS M
    SUB fail() AS VOID
        THROW NEW ERR_PROBE, "message"
    .ENDSUB
    SUB main AS PUBLIC AS VOID
        DIM errors AS MAP OF ERROR AS VAR = NEW MAP OF ERROR
        DIM trace AS ERROR AS VAR
        PRINT M.SET(errors, "zero", trace)
        PRINT M.GET(errors, "zero")
        TRY CALL fail() TRACEBACK ERROR AS trace
        CATCH ERR_PROBE AS caught
            PRINT M.SET(errors, "copy", caught)
        .ENDTRY
        PRINT M.SET_MOVE(errors, "moved", trace)
        PRINT M.GET(errors, "copy")
        PRINT STRING(M.TAKE(errors, "moved"))
        PRINT STRING(M.GET(errors, "missing"))
        PRINT M.CLOSE(errors)
        DIM forms AS MAP OF SYMBOL AS VAR = NEW MAP OF SYMBOL
        DIM shape AS SYMBOL AS VAR = 4
        PRINT M.SET(forms, "expression", shape + 3)
        PRINT M.SET_MOVE(forms, "moved", shape)
        PRINT EVAL(M.GET(forms, "expression"))
        PRINT EVAL(M.TAKE(forms, "moved"))
        PRINT M.CLEAR(forms)
    .ENDSUB
    CALL main
    END
    ''')
    with build_temp("native-container-value-ops-") as temp:
        root = Path(temp)
        app = root / "app.sa"
        app.write_text(source, encoding="utf-8")
        checked = check_program(parse_program(source))
        ir = compile_to_native_ir(app, root / "app.ll", checked=checked)
        features = runtime_features_for_program(checked.program, checked.uses)
        runtime = root / "rt.c"
        runtime.write_text(_native_runtime_source(features, ir.read_text(encoding="utf-8")), encoding="utf-8")
        wrap = root / "wrap.c"
        wrap.write_text(_WRAP + '''
            #include <stdio.h>
            static void report(void) { fprintf(stderr, "SA_LIVE=%ld\\n", sa_test_live); }
            __attribute__((constructor)) static void register_report(void) { atexit(report); }
        ''', encoding="utf-8")
        exe = root / "app.exe"
        flag = "-Wl,-wrap:" if sys.platform == "win32" else "-Wl,--wrap="
        command = [
            "clang", "-fuse-ld=lld", str(ir), str(runtime), str(wrap), "-O2", "-fno-builtin",
            *(f"{flag}{name}" for name in ("malloc", "calloc", "realloc", "free")), "-o", str(exe),
        ]
        if sys.platform != "win32":
            command.append("-lm")
        compiled = subprocess.run(command, capture_output=True, text=True, timeout=180)
        assert compiled.returncode == 0, compiled.stderr
        result = subprocess.run([exe], cwd=root, capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == ["1", "", "1", "1", "message", "message", "", "1", "1", "1", "7", "4", "1"]
        assert "SA_LIVE=0" in result.stderr
