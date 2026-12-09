"""Check the compiler and the standard library's platform dependencies."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from ..analysis.typesys import BUILTIN_MODULES
from ..core.errors import SonCompileError
from ..core.sdk_env import toolchain_report
from ..packaging.toolchain import host_target, normalize_target
from .compiler import (
    builtin_link_libs,
    find_c_compiler,
    find_native_compiler,
    gui_backend_supports_target,
    gtk_build_args,
    missing_compiler_error,
    run_c_compiler,
    run_native_compiler,
)
from .draw import draw_build_args
from .project import discover_project_config, resolve_project_spkgs


_NATIVE_PROBE = """\
declare i32 @sa_doctor_probe()

define i32 @main() {
  %status = call i32 @sa_doctor_probe()
  ret i32 %status
}
"""
_DRAW_PROBE = """\
#include <SDL3/SDL.h>
#if !SDL_VERSION_ATLEAST(3, 4, 0)
#error SYS.DRAW requires SDL 3.4 or later
#endif
int main(void) { return SDL_LoadSurface("probe.png") == 0; }
"""
# The first Zig link may also build the target's C runtime and import libraries.
_PROBE_TIMEOUT = 120


def doctor_report(target: str | None = None, backend: str | None = None) -> str:
    lines = [toolchain_report(), ""]
    try:
        project = discover_project_config()
    except (SonCompileError, OSError, UnicodeError) as exc:
        lines.append(f"项目配置: 异常 — {exc}")
        project = None
    if project is not None:
        lines.append(f"项目配置: {project.config_path}")
        if not project.entry_path.is_file():
            lines.append(f"  入口文件不可用: {project.entry_path}")
        try:
            resolve_project_spkgs(project)
        except (SonCompileError, OSError) as exc:
            lines.append(f"  项目依赖配置异常: {exc}")

    effective_target = target if target is not None else (project.target if project else None)
    backend = backend or (project.backend if project else "c")
    target_name = normalize_target(effective_target)
    find_compiler = find_native_compiler if backend == "native" else find_c_compiler
    compiler = find_compiler(effective_target)
    lines.append(f"构建目标: {target_name}；后端: {backend}；编译器: {compiler or '未找到'}")

    with TemporaryDirectory(prefix="sonalgebraic-doctor-") as directory:
        root = Path(directory)
        if compiler is not None:
            error = _probe_link(root, compiler, effective_target, backend, "int main(void) { return 0; }\n")
            if error is None:
                lines.append("状态: 就绪（基础编译、链接通过）")
            else:
                lines.append(f"状态: 工具链异常 — {error}")
                if "windows" in target_name and compiler != "zig":
                    lines.append("  请确认目标 Windows SDK 和编译环境已启用，或使用 Zig 工具链。")
                compiler = None
        else:
            lines.append(f"状态: 工具链缺失 — {missing_compiler_error(effective_target, native=backend == 'native')}")

        lines.extend(("", "功能模块依赖:"))
        lines.extend(_module_report(root, compiler, effective_target, backend))
        builtin = sorted(BUILTIN_MODULES - {"SYS.NET", "SYS.DESKTOP", "SYS.GUI", "SYS.DRAW"})
        lines.append(f"  {', '.join(builtin)}: 无需额外开发库")

    return "\n".join(lines)


def _module_report(root: Path, compiler: str | None, target: str | None, backend: str) -> list[str]:
    target_name = normalize_target(target)
    lines: list[str] = []

    def check(module: str, dependency: str, source: str, *,
              tls: bool = False, args: list[str] | None = None, hint: str = "") -> None:
        label = f"  {module}{' (TLS)' if tls else ''}: {dependency}"
        if compiler is None:
            lines.append(f"{label} — 未验证链接（工具链未就绪）")
            return
        libs = builtin_link_libs({"probe": module}, target, {"tls"} if tls else None)
        error = _probe_link(root, compiler, target, backend, source, libs, args)
        lines.append(f"{label} — {'就绪' if error is None else '编译或链接失败'}")
        if error is not None:
            lines.extend(f"    {line}" if line else "" for line in error.splitlines())
            if hint:
                lines.append(f"    {hint}")

    if "windows" in target_name:
        check("SYS.NET", "Winsock / WinHTTP", """\
#include <winsock2.h>
#include <windows.h>
#include <winhttp.h>
int main(void) { return socket(AF_INET, SOCK_STREAM, 0) == INVALID_SOCKET || !WinHttpCheckPlatform(); }
""")
        check("SYS.NET", "Schannel", """\
#define SECURITY_WIN32
#include <windows.h>
#include <security.h>
#include <schannel.h>
int main(void) { return QuerySecurityPackageInfoW(UNISP_NAME_W, 0) != SEC_E_OK; }
""", tls=True)
        check("SYS.DESKTOP", "Win32 user32 / shell32", """\
#include <windows.h>
#include <shellapi.h>
int main(void) { return !OpenClipboard(0) || (INT_PTR)ShellExecuteW(0, 0, L"", 0, 0, 0) <= 32; }
""")
        check("SYS.GUI", "Win32 user32 / gdi32", """\
#include <windows.h>
int main(void) { return !GetDC(0) || !CreateSolidBrush(0); }
""")
    else:
        check("SYS.NET", "系统 socket（HTTP / TCP / UDP）", """\
#include <sys/socket.h>
int main(void) { return socket(AF_INET, SOCK_STREAM, 0) == -1; }
""")
        check("SYS.NET", "OpenSSL（HTTPS 和原始 TLS）", """\
#include <openssl/ssl.h>
#include <openssl/err.h>
#include <openssl/x509v3.h>
int main(void) { return !SSL_CTX_new(TLS_client_method()) || ERR_get_error() != 0; }
""", tls=True)
        lines.append("  SYS.DESKTOP: 此目标不支持原生桌面接口")
        if not gui_backend_supports_target(target):
            lines.append("  SYS.GUI: 交叉编译不启用 GTK3 后端")
        else:
            try:
                gtk_args = gtk_build_args()
            except SonCompileError as exc:
                lines.append(f"  SYS.GUI: GTK3 未配置 — {exc}")
                lines.append("    安装 GTK3 开发包（如 libgtk-3-dev），并确认 pkg-config 能通过 PKG_CONFIG_PATH 找到 gtk+-3.0.pc。")
            else:
                check("SYS.GUI", "GTK3", """\
#include <gtk/gtk.h>
int main(void) { return !gtk_init_check(0, 0); }
""", args=gtk_args, hint="检查 GTK3 头文件和库是否匹配当前目标，以及 PKG_CONFIG_PATH 的搜索目录。")

    try:
        draw_args, sdk_dll = draw_build_args({"draw"}, target)
    except (SonCompileError, OSError) as exc:
        lines.append(f"  SYS.DRAW: SDL 3.4+ 未配置 — {exc}")
    else:
        hint = (
            f"检查 SADK_SDL3_ROOT 下该架构的开发包：{sdk_dll.parent}。"
            if sdk_dll else "检查 pkg-config 选中的 SDL3 头文件和库；交叉编译时确认 PKG_CONFIG_LIBDIR 指向目标库。"
        )
        check("SYS.DRAW", "SDL 3.4+", _DRAW_PROBE, args=draw_args, hint=hint)

    if "windows" not in target_name:
        for name in ("PKG_CONFIG_PATH", "PKG_CONFIG_LIBDIR", "PKG_CONFIG_SYSROOT_DIR"):
            if name in os.environ:
                lines.append(f"  {name}={os.environ[name]}")
    return lines


def _probe_link(root: Path, compiler: str, target: str | None, backend: str, source: str,
                libs: list[str] | None = None, args: list[str] | None = None) -> str | None:
    c_file = root / "probe.c"
    output = root / "probe.exe"
    try:
        if backend == "native":
            # Keep the C probe reachable from IR so dead stripping cannot hide missing symbols.
            ir_file = root / "probe.ll"
            ir_file.write_text(_NATIVE_PROBE, encoding="utf-8")
            c_file.write_text("#define main sa_doctor_probe\n" + source, encoding="utf-8")
            run_native_compiler(compiler, ir_file, output, target=target, extra_sources=[c_file],
                                link_libs=libs, extra_args=args, timeout=_PROBE_TIMEOUT, cwd=root)
        else:
            c_file.write_text(source, encoding="utf-8")
            run_c_compiler(compiler, [c_file], output, target=target, link_libs=libs,
                           extra_args=args, timeout=_PROBE_TIMEOUT, cwd=root)
    except subprocess.TimeoutExpired:
        return f"编译器 {compiler} 在 {_PROBE_TIMEOUT} 秒内未完成探测；首次构建可能仍在初始化目标工具链。"
    except (SonCompileError, OSError) as exc:
        return str(exc)
    return None
