from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, replace
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from ..backend.codegen import generate_c
from ..backend.native import generate_native_llvm_ir
from ..analysis.diagnostics import Diagnostic
from ..core import ast
from ..core.errors import SonCompileError, module_cycle_error
from ..core.lines import PHYSICAL_LINE_ATTR, read_numbered_lines
from ..core.sdk_env import toolchain_install_hint
from ..analysis.exports import collect_exports
from ..core.module_model import ModuleExports
from ..packaging.module_compiler import ModuleBuildPlan, compile_project, rewrite_runtime_for_native
from ..core.names import module_path_to_slib, module_path_to_source, module_symbol_prefix
from ..frontend.parser import Parser, parse_program
from ..analysis.semantics import CheckedProgram, analyze_program, check_program
from ..analysis.typesys import BUILTIN_MODULES, runtime_features_for_program
from ..packaging.slib import build_slib, read_slib_exports
from ..packaging.toolchain import LIBRARY_FILE_SUFFIXES, validate_link_library
from ..packaging.spkg import (
    extract_spkg,
    resolve_spkg_module,
    resolve_spkg_module_exports,
    spkg_extract_dir,
    validate_spkg_graph,
)
from ..packaging.toolchain import host_target, normalize_target
from .draw import draw_build_args, draw_build_output, draw_module_dlls
from .pkg_config import pkg_config_flags
from .project import ProjectConfig, discover_project_config, resolve_project_spkgs


@dataclass(frozen=True)
class CompilerContext:
    project: ProjectConfig | None
    project_name: str
    target: str | None
    backend: str
    spkgs: list[Path]


@dataclass(frozen=True)
class BuildResult:
    c_path: Path
    exe_path: Path | None
    compiler: str | None


def resolve_compiler_context(
    source_path: Path | None = None,
    *,
    target: str | None = None,
    backend: str | None = None,
    spkgs: list[Path] | None = None,
    project: ProjectConfig | None = None,
) -> CompilerContext:
    cfg = project if project is not None else discover_project_config(source_path)
    effective_target = target if target is not None else (cfg.target if cfg is not None else None)
    effective_backend = backend if backend is not None else (cfg.backend if cfg is not None else "c")
    effective_spkgs = resolve_project_spkgs(cfg, spkgs)
    project_name = cfg.name if cfg is not None else (source_path.stem if source_path is not None else "app")
    return CompilerContext(
        project=cfg,
        project_name=project_name,
        target=effective_target,
        backend=effective_backend,
        spkgs=effective_spkgs,
    )


def compile_to_native_ir(
    source_path: Path,
    ir_path: Path,
    spkgs: list[Path] | None = None,
    *,
    checked: CheckedProgram | None = None,
) -> Path:
    if spkgs:
        raise SonCompileError("native 后端暂不支持 .spkg")
    program = checked.program if checked is not None else parse_program(source_path.read_text(encoding="utf-8-sig"))
    if _has_user_modules(program):
        raise SonCompileError("native 后端暂不支持用户模块")
    checked = checked or check_program(program)
    ir_path.parent.mkdir(parents=True, exist_ok=True)
    ir_path.write_text(generate_native_llvm_ir(checked), encoding="utf-8")
    return ir_path


def compile_to_c(
    source_path: Path,
    c_path: Path,
    target: str | None = None,
    spkgs: list[Path] | None = None,
    *,
    checked: CheckedProgram | None = None,
) -> Path:
    program = checked.program if checked is not None else parse_program(source_path.read_text(encoding="utf-8-sig"))
    if _has_user_modules(program):
        out_dir = c_path if c_path.suffix == "" else c_path.with_suffix("")
        plan = compile_project(source_path, out_dir, target, spkgs=spkgs, main_program=program)
        return plan.main_c

    checked = checked or check_program(program)
    c_path.parent.mkdir(parents=True, exist_ok=True)
    c_path.write_text(generate_c(checked), encoding="utf-8")
    return c_path


def check_source(source_path: Path, spkgs: list[Path] | None = None) -> None:
    diagnostics = collect_source_diagnostics(source_path, spkgs)
    if not diagnostics:
        return
    if len(diagnostics) == 1:
        raise diagnostics[0]
    raise SonCompileError(f"{len(diagnostics)} 个编译错误:\n" + "\n".join(str(item) for item in diagnostics))


def collect_source_diagnostics(source_path: Path, spkgs: list[Path] | None = None, max_errors: int = 50) -> list[SonCompileError]:
    source = source_path.read_text(encoding="utf-8-sig")
    _, errors = _analyze_source_text(source_path, source, spkgs, max_errors)
    return errors


def check_source_diagnostics(source_path: Path, spkgs: list[Path] | None = None, max_errors: int = 50) -> list[Diagnostic]:
    _, _, diagnostics = analyze_source(source_path, spkgs, max_errors)
    return diagnostics


def analyze_source(
    source_path: Path,
    spkgs: list[Path] | None = None,
    max_errors: int = 50,
) -> tuple[CheckedProgram | None, str, list[Diagnostic]]:
    source = source_path.read_text(encoding="utf-8-sig")
    checked, errors = _analyze_source_text(source_path, source, spkgs, max_errors)
    return checked, source, [Diagnostic.from_compile_error(error, source) for error in errors]


def _analyze_source_text(
    source_path: Path,
    source: str,
    spkgs: list[Path] | None,
    max_errors: int,
) -> tuple[CheckedProgram | None, list[SonCompileError]]:
    max_errors = max(1, max_errors)
    diagnostics: list[SonCompileError] = []
    parse_source = source
    while len(diagnostics) < max_errors:
        try:
            lines = read_numbered_lines(parse_source)
            break
        except SonCompileError as exc:
            diagnostics.append(exc)
            physical_no = getattr(exc, PHYSICAL_LINE_ATTR, None)
            if physical_no is None:
                return None, diagnostics
            parse_source = blank_out_physical_line(parse_source, physical_no)
    else:
        return None, diagnostics

    line_indexes: dict[int, int] | None = None
    while len(diagnostics) < max_errors:
        try:
            program = Parser(lines).parse_program()
            break
        except SonCompileError as exc:
            diagnostics.append(exc)
            if line_indexes is None:
                line_indexes = {line.no: index for index, line in enumerate(lines)}
            index = line_indexes.get(exc.line_no) if exc.line_no is not None else None
            if index is None or not lines[index].text:
                return None, diagnostics
            # 替换正文而不重新补号：无行号和混合编号的文件也能按原位置继续恢复。
            lines[index] = replace(lines[index], text="")
    else:
        return None, diagnostics

    with ExitStack() as stack:
        spkg_dirs = []
        try:
            if spkgs:
                temp = stack.enter_context(TemporaryDirectory(prefix="sonalgebraic-check-"))
                spkg_dirs = extract_spkgs_for_check(spkgs, Path(temp))
        except SonCompileError as exc:
            diagnostics.append(exc)
            return None, diagnostics
        external_modules: dict[str, ModuleExports] = {}
        checked_modules: dict[str, ModuleExports] = {}
        for use in program.uses:
            if use.module in BUILTIN_MODULES:
                continue
            try:
                exports = check_module_for_source(use.module, source_path.parent, checked_modules, [], spkg_dirs)
            except SonCompileError as exc:
                diagnostics.append(exc)
                return None, diagnostics
            external_modules[use.alias.lower()] = exports
        checked, semantic_errors = analyze_program(
            program, external_modules=external_modules, max_errors=max_errors - len(diagnostics),
        )
        diagnostics.extend(semantic_errors)
        return (None if diagnostics else checked), diagnostics


def blank_out_physical_line(source: str, physical_no: int) -> str:
    """把指定物理行清空。缺行号的行没法改成 `nnn REM ...`（没有可用且递增的号），
    只能整行留白——read_numbered_lines 跳过空行，行数不变，后续物理行号也不会错位。"""
    lines = source.splitlines(keepends=True)
    if not 1 <= physical_no <= len(lines):
        return source
    raw = lines[physical_no - 1]
    if not raw.strip():
        return source
    lines[physical_no - 1] = "\n" if raw.endswith("\n") else ""
    return "".join(lines)


def extract_spkgs_for_check(spkgs: list[Path], temp_dir: Path) -> list[Path]:
    dirs: list[Path] = []
    loaded: list[tuple[str, dict]] = []
    seen: set[str] = set()
    for path in spkgs:
        resolved = str(path.resolve()).lower()
        if resolved in seen:
            continue
        seen.add(resolved)
        extract_dir = spkg_extract_dir(temp_dir, path)
        manifest = extract_spkg(path, extract_dir)
        dirs.append(extract_dir)
        loaded.append((path.name, manifest))
    if loaded:
        validate_spkg_graph(loaded)
    return dirs


def check_module_for_source(
    module: str,
    source_root: Path,
    checked_modules: dict[str, ModuleExports],
    visiting: list[str],
    spkg_dirs: list[Path],
) -> ModuleExports:
    from ..packaging.module_compiler import _qualify_in_package

    key = module.lower()
    if key in checked_modules:
        return checked_modules[key]
    if any(item.lower() == key for item in visiting):
        raise module_cycle_error(visiting, module)
    visiting.append(module)

    module_text: str | None = None
    module_path: Path | None = None
    try:
        module_path = module_path_to_source(source_root, module)
        if module_path.exists():
            source_text = module_path.read_text(encoding="utf-8-sig")
            pkg_scope = None
        else:
            slib_path = module_path_to_slib(source_root, module)
            if slib_path.exists():
                try:
                    packaged_exports = read_slib_exports(slib_path, module)
                except SonCompileError as exc:
                    if exc.origin_path is None:
                        exc.origin_path = str(slib_path)
                    raise
                for name, exports in packaged_exports.items():
                    checked_modules.setdefault(name, exports)
                return checked_modules[key]

            source_text, module_path, pkg_scope, prebuilt_exports = _read_spkg_source_for_check(module, spkg_dirs)
            if prebuilt_exports is not None:
                checked_modules[key] = prebuilt_exports
                return prebuilt_exports
        assert source_text is not None
        module_text = source_text
        program = parse_program(source_text)
        external_modules: dict[str, ModuleExports] = {}
        for use in program.uses:
            if use.module in BUILTIN_MODULES:
                continue
            dep_mod = _qualify_in_package(use.module, pkg_scope, spkg_dirs)
            exports = check_module_for_source(dep_mod, module_path.parent, checked_modules, visiting, spkg_dirs)
            external_modules[use.alias.lower()] = exports
        check_program(program, external_modules=external_modules, require_main=False)
        exports = collect_exports(module, program)
        checked_modules[key] = exports
        return exports
    except SonCompileError as exc:
        # 已经带来源的（来自更深一层依赖）保持原样，只给本层的错误补上出处
        if exc.origin_path is None and module_text is not None:
            exc.origin_path = str(module_path) if module_path is not None else module
            exc.origin_text = module_text
        raise
    finally:
        visiting.pop()


def _read_spkg_source_for_check(
    module: str,
    spkg_dirs: list[Path],
) -> tuple[str | None, Path, str, ModuleExports | None]:
    for spkg_dir in spkg_dirs:
        manifest_path = spkg_dir / "manifest.json"
        if not manifest_path.exists():
            continue
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        resolution = resolve_spkg_module(manifest, module, spkg_dir)
        if resolution is None:
            continue
        exports = resolve_spkg_module_exports(resolution)
        if resolution.source_allowed and resolution.source_path is not None:
            return resolution.source_path.read_text(encoding="utf-8-sig"), resolution.source_path, resolution.package_name, None
        anchor = resolution.header_path or spkg_dir
        return None, anchor, resolution.package_name, exports

    raise SonCompileError(f"找不到模块源文件、.slib 或 .spkg: {module}")


def module_project_dir(output_path: Path, intermediate_path: Path | None) -> Path:
    """带用户模块时，生成的 C / IR 项目落在哪个目录。

    目录名带 `-c` 后缀而不是直接用 `output_path.stem`：Windows 上 `-o out/app.exe`
    的 stem 是 `app`，和可执行文件不冲突；但在可执行文件不带扩展名的平台上
    `-o out/app` 的 stem 也是 `app`，项目目录就和 exe 抢同一个路径——目录先建好，
    链接器再去写同名文件，报的是 `cannot open output file ...: Is a directory`。
    等于 Linux/macOS 上任何带用户模块的构建都不能用。
    """
    parent = intermediate_path.parent if intermediate_path is not None else output_path.parent
    return parent / f"{output_path.stem}-c"


def _intermediate_path(path: Path, keep: bool, stack: ExitStack) -> Path:
    if keep:
        return path
    # 只清理由本次构建创建的目录，并在编译错误时一并收尾。
    directory = stack.enter_context(TemporaryDirectory(prefix="sonalgebraic-build-"))
    return Path(directory) / path.name


def build_exe(
    source_path: Path,
    output_path: Path,
    c_path: Path | None = None,
    keep_c: bool = True,
    target: str | None = None,
    spkgs: list[Path] | None = None,
    backend: str = "c",
    *,
    checked: CheckedProgram | None = None,
) -> BuildResult:
    if backend == "native":
        return build_native_exe(source_path, output_path, ir_path=c_path, keep_ir=keep_c, target=target, spkgs=spkgs, checked=checked)
    if backend != "c":
        raise SonCompileError(f"未知后端: {backend}")
    program = checked.program if checked is not None else parse_program(source_path.read_text(encoding="utf-8-sig"))
    if _has_user_modules(program):
        with ExitStack() as stack:
            out_dir = _intermediate_path(module_project_dir(output_path, c_path), keep_c or c_path is not None, stack)
            plan = compile_project(source_path, out_dir, target, spkgs=spkgs, main_program=program)
            compiler = find_c_compiler(target)
            if compiler is None:
                raise missing_compiler_error(target)
            run_c_compiler(
                compiler, plan.c_files, output_path, include_dir=out_dir,
                source_dirs=[source_path.parent, *(Path(unit.source_path).parent for unit in plan.modules.values())],
                libs=plan.libs, link_libs=plan.link_libs, target=target,
                extra_args=gui_backend_args(plan.runtime_features, target),
                runtime_features=plan.runtime_features,
                runtime_dlls=plan.dlls,
            )
            return BuildResult(plan.main_c, output_path, compiler)

    checked = checked or check_program(program)
    with ExitStack() as stack:
        c_file = _intermediate_path(c_path or output_path.with_suffix(".c"), keep_c or c_path is not None, stack)
        c_file.parent.mkdir(parents=True, exist_ok=True)
        c_file.write_text(generate_c(checked), encoding="utf-8")
        compiler = find_c_compiler(target)
        if compiler is None:
            raise missing_compiler_error(target)

        features = runtime_features_for_program(checked.program, checked.uses)
        link_libs = [lib.library for lib in checked.c_libs.values()] + builtin_link_libs(checked.uses, target, features)
        run_c_compiler(compiler, [c_file], output_path, source_dirs=[source_path.parent], link_libs=link_libs, target=target,
                       extra_args=gui_backend_args(features, target), runtime_features=features)
        return BuildResult(c_file, output_path, compiler)


def build_native_exe(
    source_path: Path,
    output_path: Path,
    ir_path: Path | None = None,
    keep_ir: bool = True,
    target: str | None = None,
    spkgs: list[Path] | None = None,
    *,
    checked: CheckedProgram | None = None,
) -> BuildResult:
    program = checked.program if checked is not None else parse_program(source_path.read_text(encoding="utf-8-sig"))
    if _has_user_modules(program):
        return _build_native_project(source_path, output_path, ir_path, keep_ir, target, spkgs, program)

    if spkgs:
        raise SonCompileError("native 后端暂不支持 .spkg")
    checked = checked or check_program(program)
    with ExitStack() as stack:
        ir_file = _intermediate_path(ir_path or output_path.with_suffix(".ll"), keep_ir or ir_path is not None, stack)
        ir_text = generate_native_llvm_ir(checked)
        ir_file.parent.mkdir(parents=True, exist_ok=True)
        ir_file.write_text(ir_text, encoding="utf-8")
        compiler = find_native_compiler(target)
        if compiler is None:
            raise missing_compiler_error(target, native=True)
        # 与 IR 一起链接 C 运行时；每个 IR 对应自己的运行时切片。
        runtime_c = ir_file.with_suffix(".runtime.c")
        features = runtime_features_for_program(checked.program, checked.uses)
        runtime_c.write_text(_native_runtime_source(features, ir_text), encoding="utf-8")
        link_libs = [lib.library for lib in checked.c_libs.values()] + builtin_link_libs(checked.uses, target, features)
        run_native_compiler(compiler, ir_file, output_path, target=target, extra_sources=[runtime_c], link_libs=link_libs,
                            extra_args=gui_backend_args(features, target), runtime_features=features)
        return BuildResult(ir_file, output_path, compiler)


def _build_native_project(
    source_path: Path, output_path: Path, ir_path: Path | None, keep_ir: bool,
    target: str | None, spkgs: list[Path] | None, program: ast.Program,
) -> BuildResult:
    with ExitStack() as stack:
        out_dir = _intermediate_path(module_project_dir(output_path, ir_path), keep_ir or ir_path is not None, stack)
        plan = compile_project(source_path, out_dir, target, spkgs=spkgs, main_program=program)
        ir_file = ir_path or out_dir / source_path.with_suffix(".ll").name
        ir_text = _module_entry_ir(plan.main_checked, plan)
        ir_file.parent.mkdir(parents=True, exist_ok=True)
        ir_file.write_text(ir_text, encoding="utf-8")
        compiler = find_native_compiler(target)
        if compiler is None:
            raise missing_compiler_error(target, native=True)
        rewrite_runtime_for_native(plan, ir_text)
        module_sources = [Path(unit.c_path) for unit in plan.modules.values() if unit.c_path]
        assert plan.runtime_c is not None
        include_args = [f"-I{directory}" for directory in dict.fromkeys(Path(unit.source_path).parent for unit in plan.modules.values())]
        run_native_compiler(compiler, ir_file, output_path, target=target, extra_sources=[plan.runtime_c, *module_sources],
                            libs=plan.libs, link_libs=plan.link_libs,
                            extra_args=[*include_args, *gui_backend_args(plan.runtime_features, target)],
                            runtime_features=plan.runtime_features, runtime_dlls=plan.dlls)
        return BuildResult(ir_file, output_path, compiler)


def compile_main_to_native_ir_with_modules(source_path: Path, ir_path: Path, plan: ModuleBuildPlan) -> Path:
    program = parse_program(source_path.read_text(encoding="utf-8-sig"))
    external_modules = {}
    for use in program.uses:
        if use.module in BUILTIN_MODULES:
            continue
        unit = plan.modules.get(use.module.lower())
        if unit is None:
            raise SonCompileError(f"找不到已编译模块: {use.module}", use.line_no)
        external_modules[use.alias.lower()] = unit.exports
    checked = check_program(program, external_modules=external_modules, require_main=True)
    ir_path.parent.mkdir(parents=True, exist_ok=True)
    ir_path.write_text(_module_entry_ir(checked, plan), encoding="utf-8")
    return ir_path


def _module_entry_ir(checked: CheckedProgram, plan: ModuleBuildPlan) -> str:
    init_calls = [module_symbol_prefix(unit.exports.module) + "_init" for unit in plan.modules.values()]
    free_calls = [module_symbol_prefix(unit.exports.module) + "_free" for unit in plan.modules.values()]
    return generate_native_llvm_ir(checked, main_init_calls=init_calls, main_free_calls=free_calls)


def gui_backend_args(features: set[str] | None, target: str | None = None) -> list[str]:
    """SYS.GUI 的 POSIX 后端探测：宿主机装有 GTK3 开发文件（pkg-config 可查到
    gtk+-3.0）时注入 -DSA_ENABLE_GUI_GTK 和编译/链接 flags，让 runtime 编出真窗口；
    否则静默跳过，落回"返回失败 + LAST_ERROR"分支。交叉编译时宿主 pkg-config
    的 flags 对目标平台无意义，同样跳过。"""
    if not features or "gui" not in features or not gui_backend_supports_target(target):
        return []
    try:
        return gtk_build_args()
    except SonCompileError:
        return []


def gtk_build_args() -> list[str]:
    return ["-DSA_ENABLE_GUI_GTK", *pkg_config_flags("gtk+-3.0")]


def gui_backend_supports_target(target: str | None) -> bool:
    return sys.platform != "win32" and normalize_target(target) == host_target()


def builtin_link_libs(uses: dict[str, str], target: str | None = None, features: set[str] | None = None) -> list[str]:
    target_name = normalize_target(target)
    modules = set(uses.values())
    runtime_features = features or set()
    libs: list[str] = []
    if "windows" in target_name and "SYS.NET" in modules:
        libs.extend(["winhttp", "ws2_32"])
    if "windows" in target_name and "tls" in runtime_features:
        libs.append("secur32")
    if "windows" not in target_name and "tls" in runtime_features:
        libs.extend(["ssl", "crypto"])
    if "windows" in target_name and "SYS.DESKTOP" in modules:
        libs.extend(["user32", "shell32"])
    if "windows" in target_name and "SYS.GUI" in modules:
        libs.extend(["user32", "gdi32"])
    return libs


def _native_runtime_source(runtime_features: set[str] | None = None, ir_text: str | None = None) -> str:
    # RUNTIME_HEADER 含类型定义与声明，实现是去掉 static 的 RUNTIME_IMPL 切片，
    # 拼成一个自包含的 .c。native IR 只 declare 用到的符号，链接时解析到这里。
    # 根符号直接扫 IR 文本：里面每个 @sa_xxx 引用都是实打实的调用点，
    # 比从生成器内部传 used_runtime 出来更直接，也不会漏掉运行时自己的间接依赖。
    from ..backend.c_runtime import RUNTIME_HEADER, RUNTIME_SOURCE
    from ..backend.runtime_slicer import runtime_impl_for, runtime_symbols_in_ir

    macros = {"net": "SA_ENABLE_NET", "tls": "SA_ENABLE_TLS", "file": "SA_ENABLE_FILE", "desktop": "SA_ENABLE_DESKTOP", "binary": "SA_ENABLE_BINARY", "list": "SA_ENABLE_LIST", "map": "SA_ENABLE_MAP", "container": "SA_ENABLE_CONTAINER", "gui": "SA_ENABLE_GUI", "draw": "SA_ENABLE_DRAW", "async": "SA_ENABLE_ASYNC"}
    features = runtime_features or set()
    lines = [f"#define {macros[feature]}" for feature in sorted(features) if feature in macros]
    prefix = "" if not lines else "\n".join(lines) + "\n"
    if ir_text is None:
        impl = RUNTIME_SOURCE
    else:
        impl = runtime_impl_for(runtime_symbols_in_ir(ir_text), features).replace("static ", "")
    return prefix + RUNTIME_HEADER + "\n" + impl


def missing_compiler_error(target: str | None, native: bool = False) -> SonCompileError:
    """find_c_compiler/find_native_compiler 在非本机目标上只接受 zig，本机的
    gcc/clang 会被直接忽略。这时候再报通用的「请安装 gcc、clang……」等于把用户
    指回他已经装好的东西——装完再跑还是同一个错，得说出真正的原因。"""
    target_name = normalize_target(target)
    if target_name != host_target():
        return SonCompileError(
            f"交叉编译到 {target_name} 需要 zig（zig cc）：本机的 gcc/clang/cl 只能生成 {host_target()} 的代码。"
            f"{toolchain_install_hint()}或去掉 --target 编译本机目标。"
        )
    if native:
        return SonCompileError(f"native 后端需要 clang 或 zig cc 来编译 LLVM IR。{toolchain_install_hint()}")
    return SonCompileError(f"未找到 C 编译器，请安装 gcc、clang、tcc、zig 或 Visual Studio cl。{toolchain_install_hint()}")


def find_c_compiler(target: str | None = None) -> str | None:
    if normalize_target(target) != host_target():
        return "zig" if shutil.which("zig") else None

    if sys.platform == "win32":
        for name in ("gcc", "clang", "zig", "cl"):
            path = shutil.which(name)
            if not path:
                continue
            if name == "gcc":
                try:
                    res = subprocess.run([path, "-dumpmachine"], capture_output=True, text=True, timeout=5)
                    if "cygwin" in res.stdout.lower():
                        continue
                except (OSError, subprocess.SubprocessError):
                    continue
            return name
    else:
        for name in ("gcc", "clang", "tcc", "zig", "cl"):
            if shutil.which(name):
                return name
    return None


def find_native_compiler(target: str | None = None) -> str | None:
    if normalize_target(target) != host_target():
        return "zig" if shutil.which("zig") else None
    if shutil.which("clang"):
        return "clang"
    if shutil.which("zig"):
        return "zig"
    return None


def run_native_compiler(
    compiler: str,
    ir_path: Path,
    exe_path: Path,
    target: str | None = None,
    extra_sources: list[Path] | None = None,
    libs: list[Path] | None = None,
    link_libs: list[str] | None = None,
    extra_args: list[str] | None = None,
    *,
    runtime_features: set[str] | None = None,
    runtime_dlls: list[Path] | None = None,
    timeout: float | None = None,
    cwd: Path | None = None,
) -> None:
    exe_path.parent.mkdir(parents=True, exist_ok=True)
    sources = [str(ir_path), *(str(p) for p in extra_sources or [])]
    lib_args = [str(path) for path in libs or []]
    # Windows CRT 提供数学函数；源码模块显式 USELIB "m" 也不能变成不存在的 m.lib。
    selected_link_libs = [lib for lib in link_libs or [] if lib != "m" or "windows" not in normalize_target(target)]
    link_lib_args = _link_lib_args(selected_link_libs, compiler)
    rpath_args = rpath_flags(libs or [], normalize_target(target))
    draw_args, draw_dll = draw_build_args(runtime_features, target)
    module_dlls = draw_module_dlls(runtime_dlls or [], draw_dll)
    passthrough = [*(extra_args or []), *draw_args]
    gc_compile, gc_link = gc_section_flags(compiler, normalize_target(target))
    # runtime 的 SYMBOL 求值和化简会调 pow/log/exp/sin/cos/tan/sqrt。glibc 把它们放在
    # 单独的 libm 里，不显式链接就是一串 undefined reference——C 后端一直带着 -lm，
    # native 这条漏了，于是任何用到 SYMBOL 的程序在 Linux 上都链接不过。
    # 只对非 Windows 目标加：MSVC ABI 的 CRT 自带数学函数，压根没有 m.lib，
    # 给 clang 传 -lm 会让 lld-link 直接报 "could not open 'm.lib'"。
    math_lib = [] if "windows" in normalize_target(target) else ["-lm"]
    if compiler == "zig":
        target_args = ["-target", normalize_target(target)] if target else []
        driver = ["zig", "cc", *target_args]
    else:
        target_args = ["--target", normalize_target(target)] if target else []
        driver = [compiler, *target_args]
    with draw_build_output(exe_path, draw_dll) as link_path:
        command = [*driver, *sources, *lib_args, "-O2", "-D_CRT_SECURE_NO_WARNINGS", *gc_compile,
                   *rpath_args, *link_lib_args, *gc_link, *passthrough, "-o", str(link_path), *math_lib]
        proc = subprocess.run(command, text=True, capture_output=True, errors="replace", timeout=timeout, cwd=cwd)
        if proc.returncode != 0:
            output = (proc.stdout + proc.stderr).strip()
            output = _with_tls_dependency_hint(output, link_libs or [], target)
            raise SonCompileError(f"native 后端编译失败:\n{output}")
    for dll in module_dlls:
        shutil.copy2(dll, exe_path.parent / dll.name)


def run_c_compiler(
    compiler: str,
    c_paths: list[Path],
    exe_path: Path,
    include_dir: Path | None = None,
    libs: list[Path] | None = None,
    link_libs: list[str] | None = None,
    target: str | None = None,
    extra_args: list[str] | None = None,
    *,
    source_dirs: list[Path] | None = None,
    runtime_features: set[str] | None = None,
    runtime_dlls: list[Path] | None = None,
    timeout: float | None = None,
    cwd: Path | None = None,
) -> None:
    exe_path.parent.mkdir(parents=True, exist_ok=True)
    c_args = [str(path) for path in c_paths]
    lib_args = [str(path) for path in libs or []]
    # 和 native 那条同一条理由：Windows 的 CRT 提供数学函数，源码里的 USELIB "m" 不能
    # 变成一个不存在的 m.lib —— MSVC ABI 压根没有它，lld-link 会直接报 could not open。
    selected_link_libs = [lib for lib in link_libs or [] if lib != "m" or "windows" not in normalize_target(target)]
    link_lib_args = _link_lib_args(selected_link_libs, compiler)
    include_dirs = dict.fromkeys([include_dir, *(source_dirs or [])])
    include_dirs.pop(None, None)
    include_args = [f"-I{directory}" for directory in include_dirs]
    rpath_args = rpath_flags(libs or [], normalize_target(target))
    draw_args, draw_dll = draw_build_args(runtime_features, target)
    module_dlls = draw_module_dlls(runtime_dlls or [], draw_dll)
    passthrough = [*(extra_args or []), *draw_args]
    gc_compile, gc_link = gc_section_flags(compiler, normalize_target(target))
    with draw_build_output(exe_path, draw_dll) as link_path:
        if compiler == "zig":
            target_args = ["-target", normalize_target(target)] if target else []
            command = [compiler, "cc", *target_args, *c_args, *lib_args, "-O2", "-std=c11", *gc_compile,
                       *include_args, *rpath_args, *link_lib_args, *gc_link, *passthrough, "-o", str(link_path)]
        elif compiler == "cl":
            cl_include = [f"/I{directory}" for directory in include_dirs]
            # /OPT:REF 是链接器选项，必须排在 /link 之后并收尾
            command = [compiler, "/nologo", *gc_compile, *cl_include, *c_args, *lib_args, *link_lib_args,
                       *passthrough, f"/Fe:{link_path}", *gc_link]
        else:
            # Windows 的 CRT 已有数学函数，MSVC ABI 没有 m.lib。
            math_lib = [] if "windows" in normalize_target(target) else ["-lm"]
            command = [compiler, *c_args, *lib_args, "-O2", "-std=c11", *gc_compile, *include_args,
                       *rpath_args, *link_lib_args, *gc_link, *passthrough, "-o", str(link_path), *math_lib]

        proc = subprocess.run(command, text=True, capture_output=True, errors="replace", timeout=timeout, cwd=cwd)
        if proc.returncode != 0:
            output = (proc.stdout + proc.stderr).strip()
            output = _with_tls_dependency_hint(output, link_libs or [], target)
            output = _with_sa_line_hints(output, c_paths)
            raise SonCompileError(f"C 编译失败:\n{output}")
    for dll in module_dlls:
        shutil.copy2(dll, exe_path.parent / dll.name)


# gcc/clang: `path.c:123:5: error ...`；MSVC cl: `path.c(123): error C2065 ...`
# 文件部分允许 Windows 盘符前缀（C:\...），否则盘符冒号会截断匹配
_C_ERROR_LOCATION_RE = re.compile(r"^\s*(?P<file>(?:[A-Za-z]:)?[^:(\n]+\.c)(?::(?P<line>\d+)|\((?P<cl_line>\d+)\))")
_SA_COMMENT_RE = re.compile(r"/\* SA (?P<sa_line>\d+): (?P<source>.*?) \*/")


def _sa_line_index(c_text: str) -> list[tuple[int, str] | None]:
    """每个 C 行号（1-based 下标）到「向上最近的 SA 源码注释」的映射。"""
    index: list[tuple[int, str] | None] = [None]
    current: tuple[int, str] | None = None
    for line in c_text.splitlines():
        match = _SA_COMMENT_RE.search(line)
        if match is not None:
            current = (int(match.group("sa_line")), match.group("source"))
        index.append(current)
    return index


def map_c_errors_to_sa_lines(output: str, c_paths: list[Path]) -> list[str]:
    """从 C 编译器输出提取错误位置，映射回 SA 源码行。生成的 C 在每条语句处
    内联了 `/* SA nnn: ... */` 注释，向上找最近一条就是错误对应的 SA 语句。"""
    indexes: dict[str, list[tuple[int, str] | None]] = {}
    for path in c_paths:
        try:
            indexes[path.name.lower()] = _sa_line_index(path.read_text(encoding="utf-8"))
        except OSError:
            continue
    hints: list[str] = []
    seen: set[tuple[str, int]] = set()
    for line in output.splitlines():
        match = _C_ERROR_LOCATION_RE.match(line)
        if match is None:
            continue
        file_name = Path(match.group("file")).name.lower()
        index = indexes.get(file_name)
        if index is None:
            continue
        c_line = int(match.group("line") or match.group("cl_line"))
        if c_line >= len(index) or index[c_line] is None:
            continue
        sa_line, sa_source = index[c_line]
        key = (file_name, sa_line)
        if key in seen:
            continue
        seen.add(key)
        hints.append(f"  {match.group('file')}:{c_line} -> SA {sa_line}: {sa_source}")
    return hints


def _with_sa_line_hints(output: str, c_paths: list[Path]) -> str:
    hints = map_c_errors_to_sa_lines(output, c_paths)
    if not hints:
        return output
    return output + "\n\n可能对应的 SA 源码位置:\n" + "\n".join(hints)


def _with_tls_dependency_hint(output: str, link_libs: list[str], target: str | None) -> str:
    target_name = normalize_target(target)
    if "windows" in target_name or not {"ssl", "crypto"}.intersection(link_libs):
        return output
    hint = (
        "SYS.NET TLS 在 POSIX 目标需要 OpenSSL 开发文件（openssl/ssl.h、libssl、libcrypto）。\n"
        "Debian/Ubuntu: apt install libssl-dev；Fedora/RHEL: dnf install openssl-devel；"
        "macOS: brew install openssl；确保编译器的头文件和库搜索路径包含安装目录。"
    )
    if target_name != host_target():
        hint += " 交叉编译时必须提供目标平台的 OpenSSL SDK，不能复用宿主机库。"
    return f"{output}\n\n{hint}"


def _link_lib_args(link_libs: list[str], compiler: str | None = None) -> list[str]:
    args: list[str] = []
    for lib in link_libs:
        validate_link_library(lib)
        if Path(lib).exists() or Path(lib).suffix in LIBRARY_FILE_SUFFIXES:
            args.append(str(Path(lib)))
        elif compiler == "cl":
            args.append(f"{lib}.lib")
        else:
            args.append(f"-l{lib}")
    return args


def gc_section_flags(compiler: str, target: str) -> tuple[list[str], list[str]]:
    """让链接器丢掉没用到的函数，返回 (编译 flags, 链接 flags)。

    单文件模式的 runtime 全是 static 且和用户代码同一个 TU，-O2 自己就能丢掉
    没用的；模块模式则不然——sa_runtime.c 是独立 TU 且符号去掉了 static，
    编译器无法证明它们没被引用，整个 .o 会被拉进 exe。这里补上的正是那一刀，
    对退回全量注入的场景（模块来自预编译 .slib）尤其重要。

    Windows 上的 MinGW 例外。实测 use_user_module 这个模块工程：全量 runtime
    不开 gc 是 113 KB，开了反而 115 KB——ld 确实丢了 95 个节区（--print-gc-sections
    可见），但 PE 的节区对齐开销比裁掉的还多。既然实测是负收益就不给。
    MSVC 那边 /OPT:REF 是 release 的常规做法，且这个分支没有优化标志、
    /Gy 不会被隐含，所以照给。

    平台判断一律走 normalize_target 而不是 sys.platform：交叉编译时宿主和目标
    不是一回事，zig cc 打 macOS 目标要 -dead_strip，用宿主平台判会给错 flag。
    """
    if compiler == "tcc":
        # tcc 两个 flag 都不认，给了直接报错
        return [], []
    if compiler == "cl":
        return ["/Gy", "/Gw"], ["/link", "/OPT:REF,ICF"]
    if "windows" in target:
        return [], []
    if "darwin" in target or "macos" in target:
        # Apple 的 ld64 不认 --gc-sections
        return ["-ffunction-sections", "-fdata-sections"], ["-Wl,-dead_strip"]
    return ["-ffunction-sections", "-fdata-sections"], ["-Wl,--gc-sections"]


def rpath_flags(libs: list[Path], target: str) -> list[str]:
    has_dynamic = any(lib.suffix in {".so", ".dylib"} for lib in libs)
    if not has_dynamic:
        return []
    if "windows" in target:
        return []
    if "darwin" in target or "macos" in target:
        return ["-Wl,-rpath,@loader_path"]
    return ["-Wl,-rpath,$ORIGIN"]


def _has_user_modules(program: ast.Program) -> bool:
    return any(use.module not in BUILTIN_MODULES for use in program.uses)
