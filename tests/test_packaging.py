"""模块系统与包格式测试：分离编译、.slib 三态、.spkg、循环依赖。"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile
import hashlib
import json

import pytest

from conftest import build_temp, requires_c_compiler, requires_gcc, requires_windows
from sonalgebraic.core.errors import SonCompileError
from sonalgebraic.driver.compiler import build_exe, check_source, compile_to_c
from sonalgebraic.frontend.parser import parse_program
from sonalgebraic.analysis.semantics import check_program
from sonalgebraic.packaging.module_compiler import compile_project
from sonalgebraic.packaging.slib import build_slib
from sonalgebraic.packaging.spkg import extract_spkg, pack_spkg


def _seed_mathlib(temp_dir: Path) -> tuple[Path, Path]:
    """在临时目录放置 mathlib 库和引用它的主程序，返回 (lib, main)。"""
    source_lib = temp_dir / "mathlib.sa"
    source_main = temp_dir / "use_mathlib.sa"
    source_lib.write_text(Path("examples/modules/basic/mathlib.sa").read_text(encoding="utf-8"), encoding="utf-8")
    source_main.write_text(Path("examples/modules/basic/main.sa").read_text(encoding="utf-8"), encoding="utf-8")
    return source_lib, source_main


def test_user_module_project_generates_headers_and_split_c() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        out_dir = Path(temp) / "out"
        plan = compile_project(Path("examples/modules/basic/main.sa"), out_dir)
        generated = "\n".join(path.read_text(encoding="utf-8") for path in plan.c_files + plan.headers if path.exists())
        assert (out_dir / "sa_runtime.h").exists()
        assert (out_dir / "sa_user_mathlib.h").exists()
        assert "extern double sa_mod_mathlib_const_scale;" in generated
        assert "double sa_mod_mathlib_sub_twice(double sa_value);" in generated
        assert "sa_mod_mathlib_init();" in generated
        assert "sa_mod_mathlib_sub_twice(4.0)" in generated


def test_slib_can_be_used_without_module_source() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        temp_dir = Path(temp)
        source_lib, source_main = _seed_mathlib(temp_dir)
        build_slib(source_lib, temp_dir / "mathlib.slib")
        source_lib.unlink()

        plan = compile_project(source_main, temp_dir / "out")
        generated = "\n".join(path.read_text(encoding="utf-8") for path in plan.c_files + plan.headers if path.exists())
        assert "sa_mod_mathlib_sub_twice(4.0)" in generated
        assert "extern double sa_mod_mathlib_const_scale;" in generated


@requires_gcc
def test_binary_slib_loads_static_library_for_target() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        temp_dir = Path(temp)
        source_lib, source_main = _seed_mathlib(temp_dir)
        build_slib(source_lib, temp_dir / "mathlib.slib", binary=True)
        source_lib.unlink()

        plan = compile_project(source_main, temp_dir / "out")
        assert plan.libs
        assert any(path.suffix == ".a" for path in plan.libs)
        assert not any(path.name == "sa_user_mathlib.c" for path in plan.c_files)


@requires_gcc
@requires_windows  # 断言产物里有 .dll 和 import lib，POSIX 上是 .so 且没有后者
def test_dynamic_slib_loads_dll_and_import_lib() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        temp_dir = Path(temp)
        source_lib, source_main = _seed_mathlib(temp_dir)
        build_slib(source_lib, temp_dir / "mathlib.slib", dynamic=True)
        source_lib.unlink()

        plan = compile_project(source_main, temp_dir / "out")
        assert plan.dlls
        assert any(path.suffix == ".dll" for path in plan.dlls)
        assert plan.libs
        assert any(path.name.endswith(".dll.a") for path in plan.libs)
        assert not any(path.name == "sa_user_mathlib.c" for path in plan.c_files)


def test_dynamic_slib_rejects_process_local_runtime_state() -> None:
    source = '''10 USE SYS.BINARY AS B
20 SUB make() AS PUBLIC AS HANDLE AS BUFFER
30 RETURN B.NEW(1)
40 .ENDSUB
'''
    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        root = Path(temp)
        module = root / "bufferlib.sa"
        module.write_text(source, encoding="utf-8")
        with pytest.raises(SonCompileError, match="动态 \\.slib 暂不支持"):
            build_slib(module, root / "bufferlib.slib", dynamic=True)


def test_spkg_can_be_packed_and_used() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        temp_dir = Path(temp)
        source_lib, source_main = _seed_mathlib(temp_dir)
        spkg_path = temp_dir / "mathlib.spkg"
        pack_spkg(source_lib, spkg_path)
        source_lib.unlink()

        plan = compile_project(source_main, temp_dir / "out", spkgs=[spkg_path])
        generated = "\n".join(path.read_text(encoding="utf-8") for path in plan.c_files + plan.headers if path.exists())
        assert "sa_mod_mathlib_sub_twice(4.0)" in generated


def test_compile_to_c_accepts_spkg() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        temp_dir = Path(temp)
        source_lib, source_main = _seed_mathlib(temp_dir)
        spkg_path = temp_dir / "mathlib.spkg"
        pack_spkg(source_lib, spkg_path)
        source_lib.unlink()

        main_c = compile_to_c(source_main, temp_dir / "out", spkgs=[spkg_path])
        assert main_c.exists()
        assert "sa_mod_mathlib_sub_twice(4.0)" in main_c.read_text(encoding="utf-8")


def test_check_source_accepts_user_module() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        temp_dir = Path(temp)
        (temp_dir / "main.sa").write_text(
            '10 USE MATHLIB AS LIB\n20 DIM result AS NUM AS DOUBLE AS VAR\n30 SUB main AS PUBLIC AS VOID\n40 result = CALL LIB.twice(2.0)\n50 .ENDSUB\n60 CALL main\n70 END\n',
            encoding="utf-8",
        )
        (temp_dir / "mathlib.sa").write_text(Path("examples/modules/basic/mathlib.sa").read_text(encoding="utf-8"), encoding="utf-8")

        check_source(temp_dir / "main.sa")


def test_samath_module_exports_native_math_wrappers() -> None:
    check_program(parse_program(Path("examples/modules/native_math/samath.sa").read_text(encoding="utf-8")), require_main=False)
    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        plan = compile_project(Path("examples/modules/native_math/main.sa"), Path(temp) / "out")
        generated = "\n".join(path.read_text(encoding="utf-8") for path in plan.c_files + plan.headers if path.exists())
        assert "sa_mod_samath_sub_pow" in generated
        assert "sa_mod_samath_sub_gaussian_pdf" in generated
        assert "m" in plan.link_libs


def test_samath_source_slib_can_be_used_without_source() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        temp_dir = Path(temp)
        source_lib = temp_dir / "samath.sa"
        source_main = temp_dir / "use_samath.sa"
        source_lib.write_text(Path("examples/modules/native_math/samath.sa").read_text(encoding="utf-8"), encoding="utf-8")
        source_main.write_text(Path("examples/modules/native_math/main.sa").read_text(encoding="utf-8"), encoding="utf-8")
        build_slib(source_lib, temp_dir / "samath.slib")
        source_lib.unlink()

        plan = compile_project(source_main, temp_dir / "out")
        generated = "\n".join(path.read_text(encoding="utf-8") for path in plan.c_files + plan.headers if path.exists())
        assert "sa_mod_samath_sub_pow" in generated
        assert "m" in plan.link_libs


def test_compile_project_reports_module_cycle_chain() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        temp_dir = Path(temp)
        (temp_dir / "main.sa").write_text(
            '10 USE A AS A\n20 SUB main AS PUBLIC AS VOID\n30 PRINT "ok"\n40 .ENDSUB\n50 CALL main\n60 END\n',
            encoding="utf-8",
        )
        (temp_dir / "a.sa").write_text("10 USE B AS B\n", encoding="utf-8")
        (temp_dir / "b.sa").write_text("10 USE A AS A\n", encoding="utf-8")

        with pytest.raises(SonCompileError) as excinfo:
            compile_project(temp_dir / "main.sa", temp_dir / "out")
        assert "模块循环依赖" in str(excinfo.value)
        assert "A -> B -> A" in str(excinfo.value)


def test_check_source_reports_module_cycle_chain() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        temp_dir = Path(temp)
        (temp_dir / "main.sa").write_text(
            '10 USE A AS A\n20 SUB main AS PUBLIC AS VOID\n30 PRINT "ok"\n40 .ENDSUB\n50 CALL main\n60 END\n',
            encoding="utf-8",
        )
        (temp_dir / "a.sa").write_text("10 USE B AS B\n", encoding="utf-8")
        (temp_dir / "b.sa").write_text("10 USE A AS A\n", encoding="utf-8")

        with pytest.raises(SonCompileError) as excinfo:
            check_source(temp_dir / "main.sa")
        assert "模块循环依赖" in str(excinfo.value)
        assert "A -> B -> A" in str(excinfo.value)


def test_recursive_module_uselib_adds_link_libs() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        temp_dir = Path(temp)
        (temp_dir / "main.sa").write_text(
            '10 USE ROOT AS R\n20 SUB main AS PUBLIC AS VOID\n30 PRINT "ok"\n40 .ENDSUB\n50 CALL main\n60 END\n',
            encoding="utf-8",
        )
        (temp_dir / "root.sa").write_text(
            '10 USE CHILD AS C\n20 USELIB "rootffi" AS ROOT_LIB\n30 SUB noop AS PUBLIC AS VOID\n40 .ENDSUB\n',
            encoding="utf-8",
        )
        (temp_dir / "child.sa").write_text(
            '10 USELIB "childffi" AS CHILD_LIB\n20 SUB ping AS PUBLIC AS VOID\n30 .ENDSUB\n',
            encoding="utf-8",
        )

        plan = compile_project(temp_dir / "main.sa", temp_dir / "out")
        assert set(plan.link_libs) == {"rootffi", "childffi"}


def test_spkg_rejects_zip_path_traversal() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        temp_dir = Path(temp)
        spkg_path = temp_dir / "evil.spkg"
        manifest = {
            "format": "sonalgebraic-spkg",
            "version": 1,
            "package": {"name": "evil"},
            "modules": [],
            "module_to_package": {},
            "hashes": {},
        }
        with ZipFile(spkg_path, "w", ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", json.dumps(manifest))
            archive.writestr("../owned.txt", "owned")

        with pytest.raises(SonCompileError) as excinfo:
            extract_spkg(spkg_path, temp_dir / "out")
        assert "不安全路径" in str(excinfo.value)
        assert not (temp_dir / "owned.txt").exists()


def test_spkg_verifies_declared_hashes() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        temp_dir = Path(temp)
        spkg_path = temp_dir / "bad_hash.spkg"
        good = b'10 SUB noop AS PUBLIC AS VOID\n20 .ENDSUB\n'
        bad = b'10 SUB noop AS PUBLIC AS VOID\n20 PRINT "tampered"\n30 .ENDSUB\n'
        entry = "packages/mathlib/src/__init__.sa"
        digest = hashlib.sha256(good).hexdigest()
        manifest = {
            "format": "sonalgebraic-spkg",
            "version": 1,
            "package": {"name": "mathlib"},
            "modules": [{"name": "MATHLIB", "package": "mathlib", "source": "src/__init__.sa", "binaries": {}}],
            "module_to_package": {"MATHLIB": "mathlib"},
            "hashes": {entry: f"sha256:{digest}"},
        }
        with ZipFile(spkg_path, "w", ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", json.dumps(manifest))
            archive.writestr(entry, bad)

        with pytest.raises(SonCompileError) as excinfo:
            extract_spkg(spkg_path, temp_dir / "out")
        assert "hash 校验失败" in str(excinfo.value)


@requires_gcc
@requires_c_compiler
def test_spkg_binary_artifact_selection_and_source_fallback() -> None:
    import subprocess
    import sys

    with build_temp("spkg-bin-select-", subdir="module-tests") as temp:
        temp_dir = Path(temp)
        source_lib, source_main = _seed_mathlib(temp_dir)
        spkg_path = temp_dir / "mathlib.spkg"
        pack_spkg(source_lib, spkg_path, binary=True)
        source_lib.unlink()

        # 1. 本机 target 命中：优先使用预编译静态库，不再编译模块的 .c
        plan_hit = compile_project(source_main, temp_dir / "out_hit", spkgs=[spkg_path])
        assert any(path.suffix == ".a" for path in plan_hit.libs)
        assert not any(path.name == "sa_user_mathlib.c" for path in plan_hit.c_files)

        exe = temp_dir / ("app.exe" if sys.platform == "win32" else "app")
        build_exe(source_main, exe, keep_c=False, spkgs=[spkg_path])
        proc = subprocess.run([str(exe)], capture_output=True, text=True, check=True, timeout=30)
        assert proc.stdout.strip() == "12.5"

        # 2. target 未命中二进制：自动 fallback 到包内源码生成 sa_user_mathlib.c
        plan_fallback = compile_project(source_main, temp_dir / "out_fallback", target="aarch64-linux-gnu", spkgs=[spkg_path])
        assert plan_fallback.libs == []
        assert any(path.name == "sa_user_mathlib.c" for path in plan_fallback.c_files)


@requires_gcc
@requires_windows
def test_spkg_dynamic_artifact_and_binary_only_target_mismatch() -> None:
    with build_temp("spkg-dyn-only-", subdir="module-tests") as temp:
        temp_dir = Path(temp)
        source_lib, source_main = _seed_mathlib(temp_dir)

        dyn_spkg = temp_dir / "mathlib_dyn.spkg"
        pack_spkg(source_lib, dyn_spkg, dynamic=True)

        bin_only_spkg = temp_dir / "mathlib_binonly.spkg"
        pack_spkg(source_lib, bin_only_spkg, binary=True, include_source=False)
        source_lib.unlink()

        plan_dyn = compile_project(source_main, temp_dir / "out_dyn", spkgs=[dyn_spkg])
        assert any(path.suffix == ".dll" for path in plan_dyn.dlls)
        assert any(path.name.endswith(".dll.a") for path in plan_dyn.libs)
        assert not any(path.name == "sa_user_mathlib.c" for path in plan_dyn.c_files)

        # 纯二进制包在本机 target 下仍能 check 与构建计划，换到未知 target 则明确报错
        check_source(source_main, spkgs=[bin_only_spkg])
        plan_bin = compile_project(source_main, temp_dir / "out_bin", spkgs=[bin_only_spkg])
        assert any(path.suffix == ".a" for path in plan_bin.libs)

        with pytest.raises(SonCompileError, match="没有匹配 target `aarch64-linux-gnu` 的二进制产物，且包内不含源码"):
            compile_project(source_main, temp_dir / "out_miss", target="aarch64-linux-gnu", spkgs=[bin_only_spkg])


@requires_c_compiler
def test_spkg_recursive_dependency_bundle_is_self_contained() -> None:
    import subprocess
    import sys

    with build_temp("spkg-bundle-", subdir="module-tests") as temp:
        root = Path(temp)
        leaf_sa = root / "leaf.sa"
        leaf_sa.write_text(
            "10 CONST BASE_K AS NUM AS LONG = 7\n"
            "20 SUB scale(x AS NUM AS LONG) AS PUBLIC AS NUM AS LONG\n"
            "30 RETURN x * BASE_K\n"
            "40 .ENDSUB\n",
            encoding="utf-8",
        )
        mid_sa = root / "mid.sa"
        mid_sa.write_text(
            "10 USE LEAF AS L\n"
            "20 SUB compute(x AS NUM AS LONG) AS PUBLIC AS NUM AS LONG\n"
            "30 RETURN L.scale(x) + 1\n"
            "40 .ENDSUB\n",
            encoding="utf-8",
        )
        leaf_spkg = root / "leaf.spkg"
        mid_spkg = root / "mid.spkg"
        pack_spkg(leaf_sa, leaf_spkg, package_name="leaf", version="1.2.0")
        pack_spkg(mid_sa, mid_spkg, package_name="mid", version="1.0.0", spkgs=[leaf_spkg], dependency_constraints={"leaf": "^1.0.0"})

        # 删除原始源码与 leaf.spkg，消费者仅凭自包含的 mid.spkg 即可完成检查与编译运行
        leaf_sa.unlink()
        mid_sa.unlink()
        leaf_spkg.unlink()

        manifest = extract_spkg(mid_spkg, root / "inspect")
        assert {bp["name"] for bp in manifest["bundled_packages"]} == {"mid", "leaf"}
        assert manifest["dependency_graph"] == {"mid": ["leaf"], "leaf": []}

        app_sa = root / "main.sa"
        app_sa.write_text(
            "10 USE MID AS M\n"
            "20 SUB main AS PUBLIC AS VOID\n"
            "30 DIM ans AS NUM AS LONG AS VAR\n"
            "40 ans = CALL M.compute(6)\n"
            "50 PRINT ans\n"
            "60 .ENDSUB\n"
            "70 CALL main\n"
            "80 END\n",
            encoding="utf-8",
        )
        check_source(app_sa, spkgs=[mid_spkg])
        exe = root / ("app.exe" if sys.platform == "win32" else "app")
        build_exe(app_sa, exe, keep_c=False, spkgs=[mid_spkg])
        proc = subprocess.run([str(exe)], capture_output=True, text=True, check=True, timeout=30)
        assert proc.stdout.strip() == "43"


def test_spkg_version_conflict_diagnostics() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-spkg-conflict-") as temp:
        root = Path(temp)
        leaf_v1_sa = root / "leaf_v1.sa"
        leaf_v2_sa = root / "leaf_v2.sa"
        leaf_v1_sa.write_text("10 SUB val() AS PUBLIC AS NUM AS LONG\n20 RETURN 1\n30 .ENDSUB\n", encoding="utf-8")
        leaf_v2_sa.write_text("10 SUB val() AS PUBLIC AS NUM AS LONG\n20 RETURN 2\n30 .ENDSUB\n", encoding="utf-8")

        leaf_v1 = root / "leaf_1.spkg"
        leaf_v2 = root / "leaf_2.spkg"
        pack_spkg(leaf_v1_sa, leaf_v1, package_name="leaf", version="1.0.0")
        pack_spkg(leaf_v2_sa, leaf_v2, package_name="leaf", version="2.0.0")

        pkg_a_sa = root / "pkga.sa"
        pkg_b_sa = root / "pkgb.sa"
        pkg_a_sa.write_text("10 USE LEAF AS L\n20 SUB a() AS PUBLIC AS NUM AS LONG\n30 RETURN L.val()\n40 .ENDSUB\n", encoding="utf-8")
        pkg_b_sa.write_text("10 USE LEAF AS L\n20 SUB b() AS PUBLIC AS NUM AS LONG\n30 RETURN L.val()\n40 .ENDSUB\n", encoding="utf-8")

        pkg_a = root / "pkga.spkg"
        pkg_b = root / "pkgb.spkg"
        pack_spkg(pkg_a_sa, pkg_a, package_name="pkga", version="1.0.0", spkgs=[leaf_v1], dependency_constraints={"leaf": "^1.0.0"})
        pack_spkg(pkg_b_sa, pkg_b, package_name="pkgb", version="1.0.0", spkgs=[leaf_v2], dependency_constraints={"leaf": "^2.0.0"})

        # 1. 上层包同时 bundle 携带不同版本 leaf 的 pkga 与 pkgb，必须在打包期报错
        top_sa = root / "top.sa"
        top_sa.write_text("10 USE PKGA AS A\n20 USE PKGB AS B\n30 SUB t() AS PUBLIC AS VOID\n40 .ENDSUB\n", encoding="utf-8")
        with pytest.raises(SonCompileError, match="依赖版本冲突.*leaf.*1\\.0\\.0.*2\\.0\\.0"):
            pack_spkg(top_sa, root / "top.spkg", package_name="top", spkgs=[pkg_a, pkg_b])

        # 2. 消费者编译/检查时同时传入冲突包，同样给出明确版本冲突诊断
        main_sa = root / "main.sa"
        main_sa.write_text(
            "10 USE PKGA AS A\n20 USE PKGB AS B\n30 SUB main AS PUBLIC AS VOID\n40 .ENDSUB\n50 CALL main\n60 END\n",
            encoding="utf-8",
        )
        with pytest.raises(SonCompileError, match="依赖版本冲突.*leaf"):
            check_source(main_sa, spkgs=[pkg_a, pkg_b])
        with pytest.raises(SonCompileError, match="依赖版本冲突.*leaf"):
            compile_project(main_sa, root / "out", spkgs=[pkg_a, pkg_b])

        # 3. 声明的版本约束与传入依赖不匹配时拒绝打包
        with pytest.raises(SonCompileError, match="要求 `leaf` 满足 `\\^2\\.0\\.0`，但实际解析到 `1\\.0\\.0`"):
            pack_spkg(pkg_a_sa, root / "bad.spkg", package_name="pkga", spkgs=[leaf_v1], dependency_constraints={"leaf": "^2.0.0"})
