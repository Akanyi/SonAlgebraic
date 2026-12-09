"""The CLI reports broken dependency configuration without hiding other checks."""
from pathlib import Path
import subprocess

import pytest

from sonalgebraic.__main__ import main
from sonalgebraic.driver import doctor
from sonalgebraic.driver.pkg_config import pkg_config_flags


def test_doctor_reports_project_and_windows_sdk_defects(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SADK_HOME", str(tmp_path / "missing-sdk"))
    monkeypatch.setenv("SADK_SDL3_ROOT", str(tmp_path / "wrong-sdl-root"))
    monkeypatch.setattr(doctor, "find_native_compiler", lambda target: None)
    (tmp_path / "sonalgebraic.toml").write_text('''\
[project]
entry = "missing.sa"
target = "aarch64-windows-gnu"
backend = "native"
[dependencies]
mathlib = { path = "deps/missing.spkg" }
''', encoding="utf-8")

    assert main(["doctor"]) == 0
    output = capsys.readouterr().out
    assert "构建目标: aarch64-windows-gnu；后端: native" in output
    assert "SADK_HOME 配置错误" in output
    assert "入口文件不可用" in output and "missing.sa" in output
    assert "项目依赖配置异常" in output and "missing.spkg" in output
    assert "SYS.NET: Winsock / WinHTTP — 未验证链接" in output
    assert "SYS.DRAW: SDL 3.4+ 未配置" in output
    assert "SADK_SDL3_ROOT" in output and "lib/arm64/SDL3.dll" in output.replace("\\", "/")


def test_doctor_keeps_checking_after_invalid_project_and_missing_tls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(doctor, "find_c_compiler", lambda target: "zig")
    monkeypatch.delenv("PKG_CONFIG_LIBDIR", raising=False)
    host = "x86_64-linux-gnu"
    target = "aarch64-linux-gnu"
    monkeypatch.setattr("sonalgebraic.driver.compiler.host_target", lambda: host)
    monkeypatch.setattr("sonalgebraic.driver.draw.host_target", lambda: host)
    (tmp_path / "sonalgebraic.toml").write_text('[project]\nbackend = "invalid"\n', encoding="utf-8")

    def compile_probe(command, **kwargs):
        assert command[:4] == ["zig", "cc", "-target", target]
        if "-lssl" in command:
            return subprocess.CompletedProcess(command, 1, "", "fatal error: openssl/ssl.h: No such file or directory")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess, "run", compile_probe)
    assert main(["doctor", "--target", target, "--backend", "c"]) == 0
    output = capsys.readouterr().out
    assert "项目配置: 异常" in output
    assert "状态: 就绪" in output
    assert "SYS.NET (TLS): OpenSSL" in output and "openssl/ssl.h" in output
    assert "必须提供目标平台的 OpenSSL SDK" in output
    assert "SYS.GUI: 交叉编译不启用 GTK3 后端" in output
    assert "SYS.DRAW: SDL 3.4+ 未配置" in output and "PKG_CONFIG_LIBDIR" in output


def test_pkg_config_preserves_paths_with_spaces(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(command, **kwargs):
        assert command == ["pkg-config", "--cflags", "--libs", "gtk+-3.0"]
        return subprocess.CompletedProcess(command, 0, r"-I/opt/GTK\ SDK/include -L/opt/GTK\ SDK/lib -lgtk-3", "")

    monkeypatch.setattr(subprocess, "run", run)
    assert pkg_config_flags("gtk+-3.0") == ["-I/opt/GTK SDK/include", "-L/opt/GTK SDK/lib", "-lgtk-3"]
