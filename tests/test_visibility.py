"""模块级 PUBLIC / PRIVATE 可见性：覆盖 SUB、CONST、ENTITY，以及实例边界与导出一致性检查。"""
from pathlib import Path
import subprocess
import sys

import pytest

from sonalgebraic.analysis.exports import collect_exports
from sonalgebraic.analysis.semantics import check_program
from sonalgebraic.core import ast
from sonalgebraic.core.errors import SonCompileError
from sonalgebraic.core.module_model import ModuleExports
from sonalgebraic.driver.compiler import build_exe, check_source, compile_to_c
from sonalgebraic.frontend.parser import parse_program
from tests.conftest import build_temp, expect_error, requires_c_compiler


def numbered(*lines: str) -> str:
    return "\n".join(f"{i * 10} {line}" for i, line in enumerate(lines, 1)) + "\n"


def test_reject_private_sub_call_and_allow_public(tmp_path: Path) -> None:
    (tmp_path / "mod.sa").write_text(
        numbered(
            "SUB priv() AS PRIVATE AS VOID",
            ".ENDSUB",
            "SUB implicit_priv() AS VOID",
            ".ENDSUB",
            "SUB pub() AS PUBLIC AS NUM AS LONG",
            "RETURN 7",
            ".ENDSUB",
        ),
        encoding="utf-8",
    )
    main = tmp_path / "main.sa"
    main.write_text(
        numbered("USE mod AS M", "SUB main AS PUBLIC AS VOID", "CALL M.priv()", ".ENDSUB", "CALL main", "END"),
        encoding="utf-8",
    )
    with pytest.raises(SonCompileError, match="未知 SUB"):
        check_source(main)

    main.write_text(
        numbered("USE mod AS M", "SUB main AS PUBLIC AS VOID", "CALL M.implicit_priv()", ".ENDSUB", "CALL main", "END"),
        encoding="utf-8",
    )
    with pytest.raises(SonCompileError, match="未知 SUB"):
        check_source(main)

    main.write_text(
        numbered(
            "USE mod AS M",
            "SUB main AS PUBLIC AS VOID",
            "DIM x AS NUM AS LONG AS VAR",
            "x = CALL M.pub()",
            "PRINT x",
            ".ENDSUB",
            "CALL main",
            "END",
        ),
        encoding="utf-8",
    )
    check_source(main)


def test_const_visibility_syntax_exports_and_static_storage(tmp_path: Path) -> None:
    mod_src = numbered(
        "CONST DEFAULT_PUB AS NUM AS LONG = 10",
        "CONST EXPLICIT_PUB AS PUBLIC AS NUM AS LONG = 20",
        "CONST POSTFIX_PUB AS NUM AS LONG AS PUBLIC = 30",
        "CONST SECRET_A AS PRIVATE AS NUM AS LONG = 40",
        "CONST SECRET_B AS NUM AS LONG AS PRIVATE = 50",
        "SUB total() AS PUBLIC AS NUM AS LONG",
        "RETURN DEFAULT_PUB + EXPLICIT_PUB + POSTFIX_PUB + SECRET_A + SECRET_B",
        ".ENDSUB",
    )
    (tmp_path / "mod.sa").write_text(mod_src, encoding="utf-8")
    exports = collect_exports("MOD", parse_program(mod_src))
    assert set(exports.consts) == {"default_pub", "explicit_pub", "postfix_pub"}

    for hidden in ("SECRET_A", "SECRET_B"):
        bad = tmp_path / "bad.sa"
        bad.write_text(
            numbered("USE mod AS M", "SUB main AS PUBLIC AS VOID", f"PRINT M.{hidden}", ".ENDSUB", "CALL main", "END"),
            encoding="utf-8",
        )
        with pytest.raises(SonCompileError, match="变量未声明"):
            check_source(bad)

    ok = tmp_path / "main.sa"
    ok.write_text(
        numbered(
            "USE mod AS M",
            "SUB main AS PUBLIC AS VOID",
            "PRINT M.DEFAULT_PUB + M.EXPLICIT_PUB + M.POSTFIX_PUB + M.total()",
            ".ENDSUB",
            "CALL main",
            "END",
        ),
        encoding="utf-8",
    )
    check_source(ok)
    out_dir = tmp_path / "out"
    compile_to_c(ok, out_dir)
    mod_h = (out_dir / "sa_user_mod.h").read_text(encoding="utf-8")
    mod_c = (out_dir / "sa_user_mod.c").read_text(encoding="utf-8")
    assert "secret_a" not in mod_h.lower()
    assert "secret_b" not in mod_h.lower()
    assert "static long long sa_secret_a" in mod_c
    assert "static long long sa_secret_b" in mod_c


@requires_c_compiler
def test_entity_visibility_and_cross_module_public_entity_roundtrip() -> None:
    with build_temp("visibility-entity-", subdir="module-tests") as temp:
        root = Path(temp)
        mod_src = numbered(
            "FOR ENTITY AS InternalPair AS PRIVATE",
            "DIM a AS NUM AS LONG",
            "DIM b AS NUM AS LONG",
            ".ENDENTITY",
            "FOR ENTITY AS PUBLIC AS PrePublic",
            "DIM tag AS NUM AS LONG",
            ".ENDENTITY",
            "FOR ENTITY AS Vec2 AS PUBLIC",
            "DIM x AS NUM AS LONG",
            "DIM y AS NUM AS LONG",
            ".ENDENTITY",
            "SUB make_vec(x AS NUM AS LONG, y AS NUM AS LONG) AS PUBLIC AS ENTITY AS Vec2",
            "DIM tmp AS ENTITY AS InternalPair AS VAR",
            "DIM out AS ENTITY AS Vec2 AS VAR",
            "tmp.a = x",
            "tmp.b = y",
            "out.x = tmp.a",
            "out.y = tmp.b",
            "RETURN out",
            ".ENDSUB",
        )
        (root / "geom.sa").write_text(mod_src, encoding="utf-8")
        exports = collect_exports("GEOM", parse_program(mod_src))
        assert set(exports.entities) == {"prepublic", "vec2"}

        bad = root / "bad.sa"
        bad.write_text(
            numbered(
                "USE geom AS G",
                "SUB main AS PUBLIC AS VOID",
                "DIM p AS ENTITY AS G.InternalPair AS VAR",
                ".ENDSUB",
                "CALL main",
                "END",
            ),
            encoding="utf-8",
        )
        with pytest.raises(SonCompileError, match="未知 ENTITY"):
            check_source(bad)

        main = root / "main.sa"
        main.write_text(
            numbered(
                "USE geom AS G",
                "SUB main AS PUBLIC AS VOID",
                "DIM v AS ENTITY AS G.Vec2 AS VAR",
                "DIM pre AS ENTITY AS G.PrePublic AS VAR",
                "v = CALL G.make_vec(12, 30)",
                "pre.tag = v.x + v.y",
                "PRINT pre.tag",
                ".ENDSUB",
                "CALL main",
                "END",
            ),
            encoding="utf-8",
        )
        exe = root / ("app.exe" if sys.platform == "win32" else "app")
        build_exe(main, exe, keep_c=False, backend="c")
        proc = subprocess.run([str(exe)], capture_output=True, text=True, check=True, timeout=30)
        assert proc.stdout.strip() == "42"


def test_reject_public_api_exposing_private_entity() -> None:
    expect_error(
        numbered(
            "FOR ENTITY AS Hidden AS PRIVATE",
            "DIM x AS NUM AS LONG",
            ".ENDENTITY",
            "SUB leak(h AS ENTITY AS Hidden) AS PUBLIC AS VOID",
            ".ENDSUB",
            "SUB main AS PUBLIC AS VOID",
            ".ENDSUB",
        ),
        "PUBLIC SUB leak 的参数 `h` 不能公开引用 PRIVATE ENTITY Hidden",
    )
    expect_error(
        numbered(
            "FOR ENTITY AS Hidden AS PRIVATE",
            "DIM x AS NUM AS LONG",
            ".ENDENTITY",
            "SUB leak() AS PUBLIC AS ENTITY AS Hidden",
            "DIM h AS ENTITY AS Hidden AS VAR",
            "RETURN h",
            ".ENDSUB",
            "SUB main AS PUBLIC AS VOID",
            ".ENDSUB",
        ),
        "PUBLIC SUB leak 的返回类型不能公开引用 PRIVATE ENTITY Hidden",
    )
    expect_error(
        numbered(
            "FOR ENTITY AS Hidden AS PRIVATE",
            "DIM x AS NUM AS LONG",
            ".ENDENTITY",
            "FOR ENTITY AS Wrapper AS PUBLIC",
            "DIM inner AS ENTITY AS Hidden",
            ".ENDENTITY",
            "SUB main AS PUBLIC AS VOID",
            ".ENDSUB",
        ),
        "PUBLIC ENTITY Wrapper 的字段 `inner` 不能公开引用 PRIVATE ENTITY Hidden",
    )


def test_reject_invalid_visibility_modifiers() -> None:
    expect_error(numbered("DIM g AS PUBLIC AS NUM AS LONG", "SUB main AS PUBLIC AS VOID", ".ENDSUB"), "DIM 变量不能使用 PUBLIC/PRIVATE")
    expect_error(
        numbered("SUB main AS PUBLIC AS VOID", "CONST local_c AS PRIVATE AS NUM AS LONG = 1", ".ENDSUB"),
        "局部 CONST 不能使用 PUBLIC/PRIVATE",
    )
    expect_error(
        numbered("CONST dup AS PUBLIC AS NUM AS LONG AS PRIVATE = 1", "SUB main AS PUBLIC AS VOID", ".ENDSUB"),
        "CONST 可见性修饰符重复",
    )


def test_instance_boundary_filters_injected_private_const_and_entity() -> None:
    priv_const = ast.Declaration("SECRET", ast.TypeSpec("NUM", "LONG"), False, ast.NumberLiteral(10, "9"), 10, visibility="PRIVATE")
    priv_entity = ast.EntityDef("Hidden", [ast.Declaration("x", ast.TypeSpec("NUM", "LONG"), True, None, 20)], 15, visibility="PRIVATE")
    injected = ModuleExports(
        module="MOD",
        header_name="sa_user_mod.h",
        consts={"secret": priv_const},
        entities={"hidden": priv_entity},
    )
    with pytest.raises(SonCompileError, match="变量未声明"):
        check_program(
            parse_program(numbered("USE mod AS M", "SUB main AS PUBLIC AS VOID", "PRINT M.SECRET", ".ENDSUB", "CALL main", "END")),
            external_modules={"m": injected},
        )
    with pytest.raises(SonCompileError, match="未知 ENTITY"):
        check_program(
            parse_program(
                numbered(
                    "USE mod AS M",
                    "SUB main AS PUBLIC AS VOID",
                    "DIM h AS ENTITY AS M.Hidden AS VAR",
                    ".ENDSUB",
                    "CALL main",
                    "END",
                )
            ),
            external_modules={"m": injected},
        )
