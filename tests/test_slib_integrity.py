"""专项测试：.slib manifest 完整性校验（构件 sha256 与导出签名摘要）。"""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile
import json
import shutil

import pytest

from conftest import requires_gcc
from sonalgebraic.core.errors import SonCompileError
from sonalgebraic.driver.compiler import check_source
from sonalgebraic.packaging.module_compiler import compile_project
from sonalgebraic.packaging.slib import build_slib


def _rewrite_slib(src: Path, dst: Path, mutate) -> None:
    with ZipFile(src) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    manifest = json.loads(members["manifest.json"])
    mutate(manifest, members)
    members["manifest.json"] = json.dumps(manifest, indent=2).encode("utf-8")
    with ZipFile(dst, "w", ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)


def _seed_source_slib(temp_dir: Path) -> Path:
    (temp_dir / "mathlib.sa").write_text(
        Path("examples/modules/basic/mathlib.sa").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (temp_dir / "main.sa").write_text(
        Path("examples/modules/basic/main.sa").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    build_slib(temp_dir / "mathlib.sa", temp_dir / "mathlib.slib")
    (temp_dir / "mathlib.sa").unlink()
    return temp_dir / "main.sa"


@requires_gcc
def test_binary_slib_integrity_normal_build_and_load() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-slib-integrity-") as temp:
        temp_dir = Path(temp)
        (temp_dir / "mathlib.sa").write_text(
            Path("examples/modules/basic/mathlib.sa").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (temp_dir / "main.sa").write_text(
            Path("examples/modules/basic/main.sa").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        slib_path = temp_dir / "mathlib.slib"
        build_slib(temp_dir / "mathlib.sa", slib_path, binary=True)
        (temp_dir / "mathlib.sa").unlink()

        with ZipFile(slib_path) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            members = set(archive.namelist()) - {"manifest.json"}
        assert manifest["version"] == 3
        assert set(manifest["hashes"]) == members
        assert any(name.startswith("lib/") for name in manifest["hashes"])
        assert set(manifest["export_hashes"]) == {"MATHLIB"}
        assert manifest["export_hashes"]["MATHLIB"].startswith("sha256:")

        plan = compile_project(temp_dir / "main.sa", temp_dir / "out")
        assert any(path.suffix == ".a" for path in plan.libs)
        check_source(temp_dir / "main.sa")


@requires_gcc
def test_binary_slib_rejects_tampered_static_library() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-slib-integrity-") as temp:
        temp_dir = Path(temp)
        (temp_dir / "mathlib.sa").write_text(
            Path("examples/modules/basic/mathlib.sa").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (temp_dir / "main.sa").write_text(
            Path("examples/modules/basic/main.sa").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        slib_path = temp_dir / "mathlib.slib"
        build_slib(temp_dir / "mathlib.sa", slib_path, binary=True)
        (temp_dir / "mathlib.sa").unlink()

        original = temp_dir / "mathlib.orig"
        shutil.move(slib_path, original)

        def tamper_lib(manifest, members):
            lib_entry = next(iter(manifest["archives"].values()))["entry"]
            members[lib_entry] = b"!<arch>\ntampered-binary-payload\n"

        _rewrite_slib(original, slib_path, tamper_lib)
        with pytest.raises(SonCompileError) as excinfo:
            compile_project(temp_dir / "main.sa", temp_dir / "out")
        assert "hash 校验失败" in str(excinfo.value)


@requires_gcc
def test_binary_slib_rejects_dropped_binary_hash_entry() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-slib-integrity-") as temp:
        temp_dir = Path(temp)
        (temp_dir / "mathlib.sa").write_text(
            Path("examples/modules/basic/mathlib.sa").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (temp_dir / "main.sa").write_text(
            Path("examples/modules/basic/main.sa").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        slib_path = temp_dir / "mathlib.slib"
        build_slib(temp_dir / "mathlib.sa", slib_path, binary=True)
        (temp_dir / "mathlib.sa").unlink()

        original = temp_dir / "mathlib.orig"
        shutil.move(slib_path, original)

        def drop_lib_hash(manifest, members):
            lib_entry = next(iter(manifest["archives"].values()))["entry"]
            manifest["hashes"].pop(lib_entry)

        _rewrite_slib(original, slib_path, drop_lib_hash)
        with pytest.raises(SonCompileError) as excinfo:
            compile_project(temp_dir / "main.sa", temp_dir / "out")
        assert "缺少 hash 声明" in str(excinfo.value)


def test_slib_rejects_tampered_source_even_if_member_hash_recomputed() -> None:
    """即使篡改者同时更新了成员文件 hash，只要未同步伪造导出签名摘要也会被拦截。"""
    import hashlib

    with TemporaryDirectory(prefix="sonalgebraic-slib-integrity-") as temp:
        temp_dir = Path(temp)
        main = _seed_source_slib(temp_dir)
        original = temp_dir / "mathlib.orig"
        shutil.move(temp_dir / "mathlib.slib", original)

        def tamper_source_signature(manifest, members):
            new_src = (
                "10 CONST SCALE AS NUM AS DOUBLE = 2.5\n"
                "20 SUB twice(value AS NUM AS DOUBLE, extra AS NUM AS DOUBLE) AS PUBLIC AS NUM AS DOUBLE\n"
                "30 RETURN value * 2.0 + extra\n"
                "40 .ENDSUB\n"
            ).encode("utf-8")
            members["sources/mathlib.sa"] = new_src
            manifest["hashes"]["sources/mathlib.sa"] = f"sha256:{hashlib.sha256(new_src).hexdigest()}"

        _rewrite_slib(original, temp_dir / "mathlib.slib", tamper_source_signature)
        with pytest.raises(SonCompileError) as excinfo:
            compile_project(main, temp_dir / "out")
        assert "导出签名 hash 校验失败" in str(excinfo.value)


def test_slib_rejects_tampered_export_hash() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-slib-integrity-") as temp:
        temp_dir = Path(temp)
        main = _seed_source_slib(temp_dir)
        original = temp_dir / "mathlib.orig"
        shutil.move(temp_dir / "mathlib.slib", original)

        def tamper_export_hash(manifest, members):
            manifest["export_hashes"]["MATHLIB"] = "sha256:" + ("0" * 64)

        _rewrite_slib(original, temp_dir / "mathlib.slib", tamper_export_hash)
        with pytest.raises(SonCompileError) as excinfo:
            compile_project(main, temp_dir / "out")
        assert "导出签名 hash 校验失败" in str(excinfo.value)


def test_slib_rejects_missing_export_hashes_in_v3() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-slib-integrity-") as temp:
        temp_dir = Path(temp)
        main = _seed_source_slib(temp_dir)
        original = temp_dir / "mathlib.orig"
        shutil.move(temp_dir / "mathlib.slib", original)

        def drop_export_hashes(manifest, members):
            manifest.pop("export_hashes")

        _rewrite_slib(original, temp_dir / "mathlib.slib", drop_export_hashes)
        with pytest.raises(SonCompileError) as excinfo:
            compile_project(main, temp_dir / "out")
        assert "必须带 export_hashes 清单" in str(excinfo.value)


def test_slib_rejects_missing_unit_export_hash_entry() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-slib-integrity-") as temp:
        temp_dir = Path(temp)
        main = _seed_source_slib(temp_dir)
        original = temp_dir / "mathlib.orig"
        shutil.move(temp_dir / "mathlib.slib", original)

        def drop_unit_export_hash(manifest, members):
            manifest["export_hashes"] = {"OTHER": "sha256:" + ("1" * 64)}

        _rewrite_slib(original, temp_dir / "mathlib.slib", drop_unit_export_hash)
        with pytest.raises(SonCompileError) as excinfo:
            compile_project(main, temp_dir / "out")
        assert "缺少导出签名 hash 声明" in str(excinfo.value)


def test_check_source_also_verifies_slib_integrity() -> None:
    with TemporaryDirectory(prefix="sonalgebraic-slib-integrity-") as temp:
        temp_dir = Path(temp)
        main = _seed_source_slib(temp_dir)
        original = temp_dir / "mathlib.orig"
        shutil.move(temp_dir / "mathlib.slib", original)

        def tamper_source(manifest, members):
            members["sources/mathlib.sa"] = members["sources/mathlib.sa"].replace(b"2.5", b"3.0")

        _rewrite_slib(original, temp_dir / "mathlib.slib", tamper_source)
        with pytest.raises(SonCompileError) as excinfo:
            check_source(main)
        assert "hash 校验失败" in str(excinfo.value)


def test_check_source_reports_an_invalid_slib_as_a_compile_error(tmp_path: Path) -> None:
    main = _seed_source_slib(tmp_path)
    (tmp_path / "mathlib.slib").write_bytes(b"incomplete archive")

    with pytest.raises(SonCompileError, match=r"\.slib 内容损坏或格式不正确") as error:
        check_source(main)
    assert error.value.origin_path == str(tmp_path / "mathlib.slib")
