"""Resolve development flags through the build environment's pkg-config."""
from __future__ import annotations

import shlex
import subprocess

from ..core.errors import SonCompileError


def pkg_config_flags(requirement: str) -> list[str]:
    try:
        result = subprocess.run(
            ["pkg-config", "--cflags", "--libs", requirement],
            capture_output=True, text=True, errors="replace", timeout=15,
        )
    except FileNotFoundError as exc:
        raise SonCompileError("未找到 pkg-config；请安装 pkg-config 或 pkgconf 并加入 PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise SonCompileError(f"pkg-config 查询 {requirement} 超时") from exc
    except OSError as exc:
        raise SonCompileError(f"无法运行 pkg-config: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.strip()
        raise SonCompileError(f"pkg-config 无法解析 {requirement}" + (f": {detail}" if detail else ""))
    try:
        return shlex.split(result.stdout)
    except ValueError as exc:
        raise SonCompileError(f"pkg-config 返回的 {requirement} 编译/链接参数无效: {exc}") from exc
