"""为使用绘制运行时的可执行文件查找 SDL3。"""
from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from ..core.errors import SonCompileError
from ..packaging.toolchain import host_target, normalize_target
from .pkg_config import pkg_config_flags


def draw_build_args(features: set[str] | None, target: str | None) -> tuple[list[str], Path | None]:
    if not features or "draw" not in features:
        return [], None
    target_name = normalize_target(target)
    if "windows" in target_name:
        root = os.environ.get("SADK_SDL3_ROOT")
        arch = {"x86_64": "x64", "x86": "x86", "i686": "x86", "aarch64": "arm64"}.get(target_name.split("-", 1)[0])
        if arch is None:
            raise SonCompileError(f"SYS.DRAW 没有适用于 {target_name} 的 Windows SDL3 SDK 目录")
        if not root:
            raise SonCompileError("SYS.DRAW 需要 SDL 3.4 或更新的 Windows VC 开发包；请把 SADK_SDL3_ROOT 指向解压目录")
        sdk = Path(root).resolve()
        include = sdk / "include"
        lib = sdk / "lib" / arch / "SDL3.lib"
        dll = lib.with_suffix(".dll")
        missing = [str(path.relative_to(sdk)) for path in (include / "SDL3" / "SDL.h", lib, dll) if not path.is_file()]
        if missing:
            raise SonCompileError(
                f"SYS.DRAW 的 SADK_SDL3_ROOT={sdk} 缺少 {target_name} 所需文件：{', '.join(missing)}。"
                "请指向 SDL3 VC 开发包解压后包含 include/ 和 lib/ 的目录。"
            )
        return [f"-I{include}", str(lib)], dll

    if target_name != host_target() and not os.environ.get("PKG_CONFIG_LIBDIR"):
        raise SonCompileError(f"交叉编译 SYS.DRAW 到 {target_name} 需要用 PKG_CONFIG_LIBDIR 指定目标 SDL3 的 pkg-config 目录")
    try:
        return pkg_config_flags("sdl3 >= 3.4.0"), None
    except SonCompileError as exc:
        raise SonCompileError(f"SYS.DRAW 需要 SDL 3.4+ 开发包；检查 PKG_CONFIG_PATH 或 PKG_CONFIG_LIBDIR。{exc}") from exc


def draw_module_dlls(dlls: Sequence[Path], sdk_dll: Path | None) -> list[Path]:
    if sdk_dll is None:
        return list(dlls)
    remaining = []
    for dll in dlls:
        if dll.name.casefold() != sdk_dll.name.casefold():
            remaining.append(dll)
        elif not dll.samefile(sdk_dll) and dll.read_bytes() != sdk_dll.read_bytes():
            raise SonCompileError(f"模块自带的 {dll} 与 SYS.DRAW 选用的 SDL3.dll 不同")
    return remaining


@contextmanager
def draw_build_output(output: Path, dll: Path | None) -> Iterator[Path]:
    if dll is None:
        yield output
        return
    destination = output.parent / dll.name
    if output.name.casefold() == dll.name.casefold():
        raise SonCompileError(f"SYS.DRAW 的可执行文件不能命名为 {dll.name}")
    with TemporaryDirectory(prefix=".sdl3-", dir=output.parent) as directory:
        root = Path(directory)
        executable = root / output.name
        yield executable
        if not destination.exists():
            # 发布完整 DLL；多个构建共用输出目录时，不覆盖先落位的版本。
            staged = root / dll.name
            shutil.copyfile(dll, staged)
            try:
                if os.name == "nt":
                    staged.rename(destination)
                else:
                    os.link(staged, destination)
            except FileExistsError:
                pass
        if not destination.samefile(dll) and destination.read_bytes() != dll.read_bytes():
            raise SonCompileError(f"输出目录已有不同的 SDL3.dll：{destination}；请使用匹配的 SDK 或另选输出目录")
        executable.replace(output)
