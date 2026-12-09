from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from . import __version__
from .driver.compiler import (
    CheckedProgram,
    CompilerContext,
    analyze_source,
    build_exe,
    build_slib,
    compile_to_c,
    compile_to_native_ir,
    resolve_compiler_context,
)
from .driver.project import (
    PROJECT_CONFIG_FILENAME,
    ProjectConfig,
    discover_project_config,
    init_project,
    load_project_config,
)
from .analysis.diagnostics import diagnostics_to_json, render_diagnostics
from .core.errors import SonCompileError
from .core.sdk_env import activate_bundled_toolchain
from .driver.doctor import doctor_report
from .driver.formatter import renumber_file
from .packaging.spkg import pack_spkg
from .packaging.toolchain import normalize_target


def _force_utf8_streams() -> None:
    """诊断文案是中文，而 Windows 在管道/重定向下会退回本地代码页。

    cp936 环境里输出乱码，西文 locale（cp1252）更是直接 UnicodeEncodeError，
    CI 日志和 `2> err.txt` 全中招，所以这里统一钉成 UTF-8。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass


def exe_suffix(target: str | None = None) -> str:
    """可执行文件后缀。看的是目标平台而不是宿主：在 Linux 上 `--target
    x86_64-windows-gnu` 产出的就该叫 .exe，反过来在 Windows 上交叉编译 Linux 目标不该带。"""
    if target is not None:
        return ".exe" if "windows" in normalize_target(target) else ""
    return ".exe" if sys.platform == "win32" else ""


def _check_for_codegen(source: Path, spkgs: list[Path]) -> CheckedProgram | None:
    checked, source_text, diagnostics = analyze_source(source, spkgs=spkgs)
    if diagnostics:
        print(render_diagnostics(source, source_text, diagnostics), file=sys.stderr)
    return checked


def _resolve_source_and_project(source_arg: Path | None) -> tuple[Path, ProjectConfig | None]:
    """解析入口源文件并自动发现所属工程的 sonalgebraic.toml。

    允许三种调用方式：
    1. 省略 source（如在项目目录下直接跑 `sonc build` / `sonc run`）：自动从当前目录向上找 sonalgebraic.toml 并取 entry；
    2. 传入项目目录或 sonalgebraic.toml 本身：读取该配置并定位 entry；
    3. 传入具体 .sa 文件：从该文件所在目录向上发现最近的 sonalgebraic.toml（若有则注入配置）。
    """
    if source_arg is None:
        project = discover_project_config(Path.cwd())
        if project is None:
            raise SonCompileError(f"未指定源文件，且当前目录未找到 {PROJECT_CONFIG_FILENAME}")
        return project.entry_path, project

    if source_arg.name.lower() == PROJECT_CONFIG_FILENAME:
        project = load_project_config(source_arg)
        return project.entry_path, project

    if source_arg.is_dir():
        toml_in_dir = source_arg / PROJECT_CONFIG_FILENAME
        if toml_in_dir.is_file():
            project = load_project_config(toml_in_dir)
            return project.entry_path, project
        # 无配置文件时保留原有目录报错路径（交给下游触发 IsADirectoryError）
        return source_arg, discover_project_config(source_arg)

    project = discover_project_config(source_arg)
    return source_arg, project


def _prepare_compile(
    source_arg: Path | None,
    *,
    target: str | None = None,
    backend: str | None = None,
    pkgs: list[str] | None = None,
) -> tuple[Path, CompilerContext]:
    source, project = _resolve_source_and_project(source_arg)
    cli_spkgs = [Path(p) for p in pkgs] if pkgs else []
    ctx = resolve_compiler_context(
        source,
        target=target,
        backend=backend,
        spkgs=cli_spkgs,
        project=project,
    )
    return source, ctx


def main(argv: list[str] | None = None) -> int:
    _force_utf8_streams()
    activate_bundled_toolchain()

    # `sonc run app.sa -- a b` 里 `--` 之后的东西转发给被编译的程序。
    # 这里手工切分而不是用 argparse.REMAINDER：后者会从第一个位置参数起吞掉一切，
    # 连 --backend 都会被当成程序参数。
    raw_args = list(sys.argv[1:] if argv is None else argv)
    program_args: list[str] = []
    if "--" in raw_args:
        cut = raw_args.index("--")
        raw_args, program_args = raw_args[:cut], raw_args[cut + 1 :]

    target_help = "目标三元组（交叉编译需要 zig；也用于选择二进制 .slib）"
    pkg_help = "解析模块时额外使用的 .spkg 包路径，可重复"
    backend_help = "代码生成后端；native 仍是实验特性"

    parser = argparse.ArgumentParser(
        prog="sonc",
        description="SonAlgebraic 编译器",
        epilog="常用：sonc run app.sa —— 编译并直接运行；`--` 之后的参数原样转发给程序。",
    )
    parser.add_argument("--version", action="version", version=f"sonc {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    init_cmd = sub.add_parser("init", help="初始化最小 SonAlgebraic 项目结构")
    init_cmd.add_argument("directory", nargs="?", type=Path, default=Path("."), help="目标项目目录，默认为当前目录")
    init_cmd.add_argument("--name", help="项目名称（默认取目录名）")
    init_cmd.add_argument("--force", action="store_true", help="覆盖已存在的项目文件")

    c_cmd = sub.add_parser("c", help="编译成 C 源码")
    c_cmd.add_argument("source", nargs="?", type=Path)
    c_cmd.add_argument("-o", "--output", type=Path)
    c_cmd.add_argument("--target", help=target_help)
    c_cmd.add_argument("--pkg", action="append", help=pkg_help)

    native_ir_cmd = sub.add_parser("native-ir", help="编译成实验性的 LLVM IR")
    native_ir_cmd.add_argument("source", nargs="?", type=Path)
    native_ir_cmd.add_argument("-o", "--output", type=Path)
    native_ir_cmd.add_argument("--pkg", action="append", help=pkg_help)

    check_cmd = sub.add_parser("check", help="解析并做类型检查，不产出文件")
    check_cmd.add_argument("source", nargs="?", type=Path)
    check_cmd.add_argument("--pkg", action="append", help=pkg_help)
    check_cmd.add_argument("--json", action="store_true", help="以 JSON 输出诊断供编辑器/CI 消费，取代人类可读格式")

    build_cmd = sub.add_parser("build", help="编译成本机可执行文件")
    build_cmd.add_argument("source", nargs="?", type=Path)
    build_cmd.add_argument("-o", "--output", type=Path)
    build_cmd.add_argument("--discard-c", action="store_true", help="构建成功后删除生成的 C 文件（模块项目则删除整个生成目录）")
    build_cmd.add_argument("--backend", choices=("c", "native"), default=None, help=backend_help)
    build_cmd.add_argument("--target", help=target_help)
    build_cmd.add_argument("--pkg", action="append", help=pkg_help)

    run_cmd = sub.add_parser("run", help="编译并立即运行")
    run_cmd.add_argument("source", nargs="?", type=Path)
    run_cmd.add_argument("--backend", choices=("c", "native"), default=None, help=backend_help)
    run_cmd.add_argument("--target", help=target_help)
    run_cmd.add_argument("--pkg", action="append", help=pkg_help)

    fmt_cmd = sub.add_parser("fmt", help="重排行号（默认原地写回）")
    fmt_cmd.add_argument("source", nargs="?", type=Path)
    fmt_cmd.add_argument("-o", "--output", type=Path)
    fmt_cmd.add_argument("--renumber", type=int, default=10, metavar="STEP", help="行号步长")
    fmt_cmd.add_argument("--start", type=int, help="起始行号，默认等于 STEP")

    pack_cmd = sub.add_parser("pack", help="把模块打包成 .spkg 包（支持源码和预编译二进制）")
    pack_cmd.add_argument("source", nargs="?", type=Path)
    pack_cmd.add_argument("-o", "--output", type=Path)
    pack_cmd.add_argument("--module", help="覆盖包名/模块名")
    pack_cmd.add_argument("--version", default=None, help="包版本号")
    pack_cmd.add_argument("--description", default=None, help="包描述")
    pack_cmd.add_argument("--author", default=None, help="包作者")
    pack_cmd.add_argument("--license", default=None, help="包许可协议")
    pack_cmd.add_argument("--binary", action="store_true", help="附带目标平台的静态库产物")
    pack_cmd.add_argument("--dynamic", action="store_true", help="附带目标平台的动态库产物（DLL/SO/dylib）")
    pack_cmd.add_argument("--no-source", action="store_true", help="仅分发预编译二进制与头文件，不附带 .sa 源码")
    pack_cmd.add_argument("--target", help=target_help)
    pack_cmd.add_argument("--pkg", action="append", help=pkg_help)

    slib_cmd = sub.add_parser("slib", help="把模块编译成 .slib 库")
    slib_cmd.add_argument("source", type=Path)
    slib_cmd.add_argument("-o", "--output", type=Path)
    slib_cmd.add_argument("--module", help="覆盖 .slib 里记录的模块名")
    slib_cmd.add_argument("--binary", action="store_true", help="附带目标平台的静态库")
    slib_cmd.add_argument("--dynamic", action="store_true", help="附带目标平台的动态库（DLL/SO/dylib）")
    slib_cmd.add_argument("--target", help=target_help)

    doctor_cmd = sub.add_parser("doctor", help="检查工具链、标准库开发依赖和项目配置")
    doctor_cmd.add_argument("--target", help=target_help)
    doctor_cmd.add_argument("--backend", choices=("c", "native"), help=backend_help)

    args = parser.parse_args(raw_args)

    try:
        if args.command == "init":
            project_dir = init_project(args.directory, name=args.name, force=args.force)
            print(project_dir)
            return 0
        if args.command == "doctor":
            print(doctor_report(target=args.target, backend=args.backend))
            return 0
        if args.command == "c":
            source, ctx = _prepare_compile(args.source, target=args.target, pkgs=args.pkg)
            output = args.output or source.with_suffix(".c")
            checked = _check_for_codegen(source, ctx.spkgs)
            if checked is None:
                return 1
            # 含用户模块时 compile_to_c 会把 -o 当成项目目录，真正的主 C 文件是返回值；
            # 直接 print(output) 打的是一个不存在的路径，下游脚本拿去喂 gcc 必挂。
            print(compile_to_c(source, output, ctx.target, spkgs=ctx.spkgs, checked=checked))
            return 0
        if args.command == "check":
            source, ctx = _prepare_compile(args.source, pkgs=args.pkg)
            _, source_text, diagnostics = analyze_source(source, spkgs=ctx.spkgs)
            # --json 独占输出：走这条路的是编辑器/CI，混进 "OK" 或带下划线的文本会破坏解析
            if args.json:
                print(diagnostics_to_json(source, diagnostics))
                return 1 if diagnostics else 0
            if diagnostics:
                print(render_diagnostics(source, source_text, diagnostics), file=sys.stderr)
                return 1
            print("OK")
            return 0
        if args.command == "native-ir":
            source, ctx = _prepare_compile(args.source, pkgs=args.pkg)
            output = args.output or source.with_suffix(".ll")
            checked = _check_for_codegen(source, ctx.spkgs)
            if checked is None:
                return 1
            compile_to_native_ir(source, output, spkgs=ctx.spkgs, checked=checked)
            print(output)
            return 0
        if args.command == "build":
            source, ctx = _prepare_compile(args.source, target=args.target, backend=args.backend, pkgs=args.pkg)
            if args.output is not None:
                output = args.output
            elif args.source is None and ctx.project is not None:
                output = ctx.project.root_dir / f"{ctx.project_name}{exe_suffix(ctx.target)}"
            else:
                output = source.with_suffix(exe_suffix(ctx.target))
            checked = _check_for_codegen(source, ctx.spkgs)
            if checked is None:
                return 1
            result = build_exe(source, output, keep_c=not args.discard_c, target=ctx.target, spkgs=ctx.spkgs, backend=ctx.backend, checked=checked)
            print(result.exe_path)
            return 0
        if args.command == "run":
            source, ctx = _prepare_compile(args.source, target=args.target, backend=args.backend, pkgs=args.pkg)
            checked = _check_for_codegen(source, ctx.spkgs)
            if checked is None:
                return 1
            with TemporaryDirectory(prefix="sonalgebraic-run-") as temp:
                exe_stem = ctx.project_name if (args.source is None and ctx.project is not None) else source.stem
                output = Path(temp) / f"{exe_stem}{exe_suffix(ctx.target)}"
                result = build_exe(source, output, keep_c=False, target=ctx.target, spkgs=ctx.spkgs, backend=ctx.backend, checked=checked)
                proc = subprocess.run([str(result.exe_path), *program_args])
                return proc.returncode
        if args.command == "fmt":
            source, _ = _resolve_source_and_project(args.source)
            output = renumber_file(source, args.output, step=args.renumber, start=args.start)
            print(output)
            return 0
        if args.command == "pack":
            project = discover_project_config(args.source or Path.cwd())
            if args.source is not None:
                pack_source = args.source
            elif project is not None:
                pack_source = project.root_dir
            else:
                raise SonCompileError(f"未指定打包源路径，且当前目录未找到 {PROJECT_CONFIG_FILENAME}")
            package_name = args.module or (
                project.name if (project is not None and (args.source is None or pack_source.is_dir())) else None
            )
            version = args.version if args.version is not None else (project.version if project is not None else "0.1.0")
            description = args.description if args.description is not None else (project.description if project is not None else "")
            author = args.author if args.author is not None else (project.author if project is not None else "")
            license_name = args.license if args.license is not None else (project.license if project is not None else "")
            default_stem = package_name or (pack_source.stem if pack_source.is_file() else pack_source.name)
            output = args.output or Path(f"{default_stem}.spkg")
            cli_spkgs = [Path(p) for p in args.pkg] if args.pkg else []
            ctx = resolve_compiler_context(pack_source, target=args.target, spkgs=cli_spkgs, project=project)
            pack_spkg(
                pack_source,
                output,
                package_name=package_name,
                version=version,
                description=description,
                author=author,
                license=license_name,
                binary=args.binary,
                dynamic=args.dynamic,
                target=ctx.target,
                include_source=not args.no_source,
                spkgs=ctx.spkgs,
            )
            print(output)
            return 0
        if args.command == "slib":
            project = discover_project_config(args.source)
            target = args.target if args.target is not None else (project.target if project is not None else None)
            output = args.output or args.source.with_suffix(".slib")
            build_slib(args.source, output, args.module, args.binary, args.dynamic, target)
            print(output)
            return 0
    except SonCompileError as exc:
        print(f"sonc: error: {exc}", file=sys.stderr)
        return 1
    except FileNotFoundError as exc:
        print(f"sonc: error: 找不到文件: {exc.filename}", file=sys.stderr)
        return 1
    except IsADirectoryError as exc:
        print(f"sonc: error: 需要文件但给的是目录: {exc.filename}", file=sys.stderr)
        return 1
    except UnicodeDecodeError:
        print("sonc: error: 源文件不是合法的 UTF-8 文本", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"sonc: error: 读写失败: {exc}", file=sys.stderr)
        return 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
