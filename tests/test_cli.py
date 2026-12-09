"""CLI 命令测试：check / run / fmt 的退出码、诊断输出、行号重排。"""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
import io

from sonalgebraic.__main__ import main as cli_main
from sonalgebraic.driver.formatter import renumber_source


def test_cli_check_command_returns_zero() -> None:
    assert cli_main(["check", "examples/basics/hello.sa"]) == 0


def test_cli_native_ir_command_writes_llvm_ir() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        output = Path(temp) / "hello.ll"
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            exit_code = cli_main(["native-ir", "examples/basics/hello.sa", "-o", str(output)])

        assert exit_code == 0
        assert stderr.getvalue() == ""
        assert stdout.getvalue().strip() == str(output)
        text = output.read_text(encoding="utf-8")
        assert "define void @sa_main()" in text
        assert "@printf" in text


def test_cli_check_reports_multiple_errors_with_caret() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        source = Path(temp) / "broken.sa"
        source.write_text(
            "10 SUB main AS PUBLIC AS VOID\n"
            "20 PRINT missing\n"
            "30 PRINT also_missing\n"
            "40 .ENDSUB\n"
            "50 CALL main\n"
            "60 END\n",
            encoding="utf-8",
        )
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            exit_code = cli_main(["check", str(source)])

        output = stderr.getvalue()
        assert exit_code == 1
        assert output.count("error:") >= 2
        assert "变量未声明: missing" in output
        assert "变量未声明: also_missing" in output
        assert "^" in output


def test_cli_run_reports_diagnostics_before_building() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        source = Path(temp) / "broken.sa"
        source.write_text(
            "10 SUB main AS PUBLIC AS VOID\n"
            "20 PRINT F\"broken {x\"\n"
            "30 PRINT missing\n"
            "40 .ENDSUB\n"
            "50 CALL main\n"
            "60 END\n",
            encoding="utf-8",
        )
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            exit_code = cli_main(["run", str(source)])

        output = stderr.getvalue()
        assert exit_code == 1
        assert "F-string 缺少右花括号" in output
        assert "变量未声明: missing" in output
        assert "^" in output


def test_renumber_source_preserves_blank_lines() -> None:
    source = '100 PRINT "a"\n\n250 PRINT "b"\n'
    assert renumber_source(source, step=5) == '5 PRINT "a"\n\n10 PRINT "b"\n'


def test_cli_fmt_can_write_to_output() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-test-") as temp:
        temp_dir = Path(temp)
        source = temp_dir / "messy.sa"
        output = temp_dir / "formatted.sa"
        source.write_text('100 PRINT "a"\n250 PRINT "b"\n', encoding="utf-8")

        assert cli_main(["fmt", str(source), "-o", str(output), "--renumber", "20"]) == 0
        assert output.read_text(encoding="utf-8") == '20 PRINT "a"\n40 PRINT "b"\n'


def test_cli_init_scaffolds_minimal_project_and_checks_clean(tmp_path: Path) -> None:
    project_dir = tmp_path / "demo_app"
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        exit_code = cli_main(["init", str(project_dir)])

    assert exit_code == 0
    assert stderr.getvalue() == ""
    assert Path(stdout.getvalue().strip()) == project_dir.resolve()
    assert (project_dir / "main.sa").is_file()
    assert (project_dir / ".gitignore").is_file()
    assert (project_dir / "sonalgebraic.toml").is_file()

    toml_text = (project_dir / "sonalgebraic.toml").read_text(encoding="utf-8")
    assert 'name = "demo_app"' in toml_text
    assert 'version = "0.1.0"' in toml_text
    assert "[dependencies]" in toml_text

    gitignore_text = (project_dir / ".gitignore").read_text(encoding="utf-8")
    assert "build/" in gitignore_text

    # 初始化出的项目可以直接通过目录或无参在项目内 check
    assert cli_main(["check", str(project_dir / "main.sa")]) == 0


def test_cli_init_refuses_overwrite_without_force(tmp_path: Path) -> None:
    project_dir = tmp_path / "existing_app"
    assert cli_main(["init", str(project_dir)]) == 0
    (project_dir / "main.sa").write_text("10 SUB main AS PUBLIC AS VOID\n20 .ENDSUB\n30 CALL main\n40 END\n", encoding="utf-8")

    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        exit_code = cli_main(["init", str(project_dir)])

    assert exit_code == 1
    assert "--force" in stderr.getvalue()
    assert "PRINT" not in (project_dir / "main.sa").read_text(encoding="utf-8")

    assert cli_main(["init", str(project_dir), "--force", "--name", "forced_name"]) == 0
    assert 'name = "forced_name"' in (project_dir / "sonalgebraic.toml").read_text(encoding="utf-8")


def test_project_toml_injects_name_target_backend_and_dependencies(monkeypatch, tmp_path: Path) -> None:
    from sonalgebraic.packaging.spkg import pack_spkg

    # 先准备一个 1.2.0 版本的依赖 .spkg
    lib_src = tmp_path / "pkg_src" / "mathlib.sa"
    lib_src.parent.mkdir()
    lib_src.write_text(
        "10 SUB twice(x AS NUM AS LONG) AS PUBLIC AS NUM AS LONG\n20 RETURN x * 2\n30 .ENDSUB\n",
        encoding="utf-8",
    )
    deps_dir = tmp_path / "proj" / "deps"
    deps_dir.mkdir(parents=True)
    spkg_path = deps_dir / "mathlib.spkg"
    pack_spkg(lib_src, spkg_path, package_name="mathlib", version="1.2.0")

    proj_dir = tmp_path / "proj"
    (proj_dir / "sonalgebraic.toml").write_text(
        '[project]\n'
        'name = "calc-tool"\n'
        'version = "0.3.0"\n'
        'entry = "src/entry.sa"\n'
        'target = "x86_64-linux-gnu"\n'
        'backend = "native"\n'
        '\n'
        '[dependencies]\n'
        'mathlib = "^1.1.0"\n',
        encoding="utf-8",
    )
    entry_sa = proj_dir / "src" / "entry.sa"
    entry_sa.parent.mkdir()
    entry_sa.write_text(
        "10 USE MATHLIB AS M\n"
        "20 DIM v AS NUM AS LONG AS VAR\n"
        "30 SUB main AS PUBLIC AS VOID\n"
        "40 v = M.twice(21)\n"
        "50 PRINT v\n"
        "60 .ENDSUB\n"
        "70 CALL main\n"
        "80 END\n",
        encoding="utf-8",
    )

    # 在子目录无参执行 check：自动向上发现 sonalgebraic.toml 并注入依赖 mathlib.spkg
    monkeypatch.chdir(entry_sa.parent)
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        assert cli_main(["check"]) == 0

    # 拦截 build_exe 验证注入的工程名（默认输出名）、target、backend 与 spkgs
    captured: dict[str, object] = {}

    def fake_build_exe(src: Path, output: Path, **kwargs):
        from sonalgebraic.driver.compiler import BuildResult

        captured["src"] = src
        captured["output"] = output
        captured.update(kwargs)
        return BuildResult(c_path=output.with_suffix(".c"), exe_path=output, compiler="zig")

    monkeypatch.setattr("sonalgebraic.__main__.build_exe", fake_build_exe)
    monkeypatch.chdir(proj_dir)
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        assert cli_main(["build"]) == 0

    assert captured["src"] == entry_sa.resolve()
    # x86_64-linux-gnu 目标无 .exe 后缀，且无参构建使用 project.name 作为输出名
    assert captured["output"] == (proj_dir / "calc-tool").resolve()
    assert captured["target"] == "x86_64-linux-gnu"
    assert captured["backend"] == "native"
    assert [p.resolve() for p in captured["spkgs"]] == [spkg_path.resolve()]

    # CLI 显式传参优先覆盖配置文件
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        assert cli_main(["build", "--target", "x86_64-windows-gnu", "--backend", "c"]) == 0
    assert captured["output"] == (proj_dir / "calc-tool.exe").resolve()
    assert captured["target"] == "x86_64-windows-gnu"
    assert captured["backend"] == "c"


def test_project_toml_dependency_version_mismatch_reports_error(tmp_path: Path) -> None:
    from sonalgebraic.packaging.spkg import pack_spkg

    lib_src = tmp_path / "mathlib.sa"
    lib_src.write_text(
        "10 SUB twice(x AS NUM AS LONG) AS PUBLIC AS NUM AS LONG\n20 RETURN x * 2\n30 .ENDSUB\n",
        encoding="utf-8",
    )
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    spkg_path = proj_dir / "mathlib.spkg"
    pack_spkg(lib_src, spkg_path, package_name="mathlib", version="0.2.0")

    (proj_dir / "sonalgebraic.toml").write_text(
        '[project]\n'
        'name = "demo"\n'
        '\n'
        '[dependencies]\n'
        'mathlib = { path = "mathlib.spkg", version = ">=1.0.0" }\n',
        encoding="utf-8",
    )
    main_sa = proj_dir / "main.sa"
    main_sa.write_text(
        "10 USE MATHLIB AS M\n20 SUB main AS PUBLIC AS VOID\n30 PRINT M.twice(2)\n40 .ENDSUB\n50 CALL main\n60 END\n",
        encoding="utf-8",
    )

    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = cli_main(["check", str(main_sa)])

    assert code == 1
    assert "版本不满足要求" in stderr.getvalue()
    assert ">=1.0.0" in stderr.getvalue()
    assert "0.2.0" in stderr.getvalue()


def test_driver_main_module_entry_works(tmp_path: Path) -> None:
    import subprocess
    import sys

    project_dir = tmp_path / "via_driver_main"
    proc = subprocess.run(
        [sys.executable, "-m", "sonalgebraic.driver", "init", str(project_dir)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0
    assert (project_dir / "sonalgebraic.toml").is_file()
    assert (project_dir / "main.sa").is_file()


def test_pack_uses_project_toml_metadata(monkeypatch, tmp_path: Path) -> None:
    import json
    from zipfile import ZipFile

    proj_dir = tmp_path / "mylib_proj"
    proj_dir.mkdir()
    (proj_dir / "sonalgebraic.toml").write_text(
        '[project]\n'
        'name = "mylib"\n'
        'version = "2.4.1"\n'
        'description = "Math helpers"\n'
        'author = "LANS"\n'
        'license = "MIT"\n',
        encoding="utf-8",
    )
    (proj_dir / "math.sa").write_text(
        "10 SUB id(x AS NUM AS LONG) AS PUBLIC AS NUM AS LONG\n20 RETURN x\n30 .ENDSUB\n",
        encoding="utf-8",
    )

    out_spkg = tmp_path / "mylib.spkg"
    monkeypatch.chdir(proj_dir)
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        assert cli_main(["pack", "-o", str(out_spkg)]) == 0

    with ZipFile(out_spkg) as archive:
        manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
    assert manifest["package"] == {
        "name": "mylib",
        "version": "2.4.1",
        "description": "Math helpers",
        "author": "LANS",
        "license": "MIT",
    }


def test_invalid_project_toml_reports_clean_cli_error(tmp_path: Path) -> None:
    proj_dir = tmp_path / "bad_toml"
    proj_dir.mkdir()
    (proj_dir / "sonalgebraic.toml").write_text("[project\nname = 123\n", encoding="utf-8")
    main_sa = proj_dir / "main.sa"
    main_sa.write_text("10 SUB main AS PUBLIC AS VOID\n20 .ENDSUB\n30 CALL main\n40 END\n", encoding="utf-8")

    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = cli_main(["check", str(main_sa)])

    assert code == 1
    assert "sonalgebraic.toml 解析失败" in stderr.getvalue()
    assert "Traceback" not in stderr.getvalue()


def test_version_satisfies_operators() -> None:
    from sonalgebraic.driver.project import version_satisfies

    assert version_satisfies("1.2.3", "*")
    assert version_satisfies("1.2.3", ">=1.0.0, <2.0.0")
    assert not version_satisfies("2.0.0", ">=1.0.0, <2.0.0")
    assert version_satisfies("1.5.0", "^1.2.0")
    assert not version_satisfies("2.0.0", "^1.2.0")
    assert version_satisfies("0.2.5", "^0.2.1")
    assert not version_satisfies("0.3.0", "^0.2.1")
    assert version_satisfies("1.2.9", "~1.2.3")
    assert not version_satisfies("1.3.0", "~1.2.3")
    assert version_satisfies("1.0.0", "==1.0.0")
    assert version_satisfies("1.0.1", "!=1.0.0")
