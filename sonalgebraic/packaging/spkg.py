from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED

from ..analysis.exports import collect_exports
from ..backend.c_runtime import RUNTIME_HEADER
from ..core import ast
from ..core.errors import SonCompileError
from ..core.module_model import ModuleExports, ModuleUnit
from ..core.names import module_header_name
from ..frontend.parser import parse_program
from .toolchain import (
    compile_dynamic_library,
    compile_static_library,
    normalize_target,
    static_lib_name,
)


SPKG_FORMAT = "sonalgebraic-spkg"
SPKG_VERSION = 1
SUPPORTED_SPKG_VERSIONS = {SPKG_VERSION}

_WINDOWS_DEVICE_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


@dataclass(frozen=True)
class SpkgModuleResolution:
    module_name: str
    package_name: str
    package_info: dict
    module_info: dict
    extract_dir: Path
    source_path: Path | None
    header_path: Path | None
    manifest: dict

    @property
    def source_allowed(self) -> bool:
        artifacts = self.package_info.get("artifacts")
        if isinstance(artifacts, dict) and "source" in artifacts:
            return bool(artifacts["source"]) and self.source_path is not None and self.source_path.is_file()
        return self.source_path is not None and self.source_path.is_file()


@dataclass(frozen=True)
class SpkgBinaryArtifact:
    kind: str  # "static" | "dynamic"
    target: str
    lib_path: Path
    dll_path: Path | None = None


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return f"sha256:{h.hexdigest()}"


def _is_windows_device_name(part: str) -> bool:
    """CON / NUL / COM1 这类保留名在 Windows 上不是文件：写进去会打到设备而不是磁盘。

    判定要去掉扩展名，因为 `NUL.sa` 同样命中设备。
    """
    stem = part.split(".")[0].upper().rstrip(" ")
    return stem in _WINDOWS_DEVICE_NAMES


def _safe_member_path(out_dir: Path, member: str) -> Path:
    normalized = member.replace("\\", "/")
    parts = PurePosixPath(normalized).parts
    if (
        not normalized
        or "\x00" in normalized
        or PurePosixPath(normalized).is_absolute()
        or any(part in {"", ".", ".."} or ":" in part for part in parts)
        or any(_is_windows_device_name(part) for part in parts)
    ):
        raise SonCompileError(f".spkg 包含不安全路径: {member}")

    target = out_dir.joinpath(*parts)
    root = out_dir.resolve()
    try:
        target.resolve().relative_to(root)
    except ValueError as exc:
        raise SonCompileError(f".spkg 包含不安全路径: {member}") from exc
    return target


def _module_name_from_path(path: Path, package_name: str, src_dir: Path) -> str:
    relative = path.with_suffix("").relative_to(src_dir)
    if relative.name == "__init__":
        relative = relative.parent
    parts = [package_name.upper()] + [p.upper() for p in relative.parts]
    return ".".join(parts)


def serialize_type_spec(type_spec: ast.TypeSpec) -> dict[str, object]:
    return {
        "name": type_spec.name,
        "subtype": type_spec.subtype,
        "inner": serialize_type_spec(type_spec.inner) if type_spec.inner is not None else None,
        "array_size": type_spec.array_size,
        "params": (
            [
                {
                    "name": p.name,
                    "by_ref": p.by_ref,
                    "line_no": p.line_no,
                    "type_spec": serialize_type_spec(p.type_spec),
                }
                for p in type_spec.params
            ]
            if type_spec.params is not None
            else None
        ),
        "managed": type_spec.managed,
    }


def deserialize_type_spec(data: dict) -> ast.TypeSpec:
    inner_raw = data.get("inner")
    params_raw = data.get("params")
    return ast.TypeSpec(
        name=str(data["name"]),
        subtype=data.get("subtype"),
        inner=deserialize_type_spec(inner_raw) if isinstance(inner_raw, dict) else None,
        array_size=data.get("array_size"),
        params=(
            tuple(
                ast.Param(
                    name=str(p["name"]),
                    type_spec=deserialize_type_spec(p["type_spec"]),
                    by_ref=bool(p.get("by_ref", False)),
                    line_no=int(p.get("line_no", 0)),
                )
                for p in params_raw
            )
            if isinstance(params_raw, list)
            else None
        ),
        managed=bool(data.get("managed", False)),
    )


def serialize_module_exports(exports: ModuleExports) -> dict[str, object]:
    return {
        "module": exports.module,
        "header_name": exports.header_name,
        "entities": [
            {
                "name": entity.name,
                "line_no": entity.line_no,
                "visibility": entity.visibility,
                "fields": [
                    {
                        "name": f.name,
                        "mutable": f.mutable,
                        "line_no": f.line_no,
                        "visibility": f.visibility,
                        "type_spec": serialize_type_spec(f.type_spec),
                    }
                    for f in entity.fields
                ],
            }
            for entity in exports.entities.values()
        ],
        "consts": [
            {
                "name": decl.name,
                "mutable": decl.mutable,
                "line_no": decl.line_no,
                "visibility": decl.visibility,
                "type_spec": serialize_type_spec(decl.type_spec),
            }
            for decl in exports.consts.values()
        ],
        "subs": [
            {
                "name": sub.name,
                "visibility": sub.visibility,
                "is_async": sub.is_async,
                "line_no": sub.line_no,
                "return_type": serialize_type_spec(sub.return_type),
                "params": [
                    {
                        "name": p.name,
                        "by_ref": p.by_ref,
                        "line_no": p.line_no,
                        "type_spec": serialize_type_spec(p.type_spec),
                    }
                    for p in sub.params
                ],
            }
            for sub in exports.subs.values()
        ],
    }


def deserialize_module_exports(data: dict) -> ModuleExports:
    module_name = str(data["module"])
    header_name = str(data.get("header_name") or module_header_name(module_name))
    exports = ModuleExports(module=module_name, header_name=header_name)
    for item in data.get("entities", []):
        fields = [
            ast.Declaration(
                name=str(f["name"]),
                type_spec=deserialize_type_spec(f["type_spec"]),
                mutable=bool(f.get("mutable", True)),
                expr=None,
                line_no=int(f.get("line_no", 0)),
                visibility=str(f.get("visibility", "PUBLIC")),
            )
            for f in item.get("fields", [])
        ]
        entity = ast.EntityDef(
            name=str(item["name"]),
            fields=fields,
            line_no=int(item.get("line_no", 0)),
            visibility=str(item.get("visibility", "PUBLIC")),
        )
        exports.entities[entity.name.lower()] = entity
    for item in data.get("consts", []):
        decl = ast.Declaration(
            name=str(item["name"]),
            type_spec=deserialize_type_spec(item["type_spec"]),
            mutable=bool(item.get("mutable", False)),
            expr=None,
            line_no=int(item.get("line_no", 0)),
            visibility=str(item.get("visibility", "PUBLIC")),
        )
        exports.consts[decl.name.lower()] = decl
    for item in data.get("subs", []):
        params = [
            ast.Param(
                name=str(p["name"]),
                type_spec=deserialize_type_spec(p["type_spec"]),
                by_ref=bool(p.get("by_ref", False)),
                line_no=int(p.get("line_no", 0)),
            )
            for p in item.get("params", [])
        ]
        sub = ast.Subroutine(
            name=str(item["name"]),
            params=params,
            visibility=str(item.get("visibility", "PUBLIC")),
            return_type=deserialize_type_spec(item["return_type"]),
            body=[],
            line_no=int(item.get("line_no", 0)),
            is_async=bool(item.get("is_async", False)),
        )
        exports.subs[sub.name.lower()] = sub
    return exports


def pack_spkg(
    source: Path,
    output_path: Path,
    package_name: str | None = None,
    version: str = "0.1.0",
    description: str = "",
    author: str = "",
    license: str = "",
    *,
    binary: bool = False,
    dynamic: bool = False,
    target: str | None = None,
    include_source: bool = True,
    spkgs: list[Path] | None = None,
    dependency_constraints: dict[str, str] | None = None,
) -> Path:
    if binary and dynamic:
        raise SonCompileError("--binary 和 --dynamic 不能同时使用")
    if not include_source and not (binary or dynamic):
        raise SonCompileError("不附带源码的 .spkg 必须指定 --binary 或 --dynamic")

    if source.is_file():
        if package_name is None:
            package_name = source.stem.lower()
    else:
        if package_name is None:
            package_name = source.name.lower()

    output_path.parent.mkdir(parents=True, exist_ok=True)

    with TemporaryDirectory(prefix="sonalgebraic-spkg-") as temp:
        temp_dir = Path(temp)
        pkg_dir = temp_dir / "packages" / package_name
        src_dir = pkg_dir / "src"
        src_dir.mkdir(parents=True, exist_ok=True)

        # 若打包目录自身带有 sonalgebraic.toml，自动发现其声明的 .spkg 依赖与版本约束
        effective_spkgs = list(spkgs or [])
        root_constraints: dict[str, str] = dict(dependency_constraints or {})
        if source.is_dir() and (source / "sonalgebraic.toml").is_file():
            from ..driver.project import load_project_config, resolve_project_spkgs

            proj_cfg = load_project_config(source / "sonalgebraic.toml")
            for dep_key, spec in proj_cfg.dependencies.items():
                if spec.version and dep_key.lower() not in {k.lower() for k in root_constraints}:
                    root_constraints[spec.name] = spec.version
            effective_spkgs = resolve_project_spkgs(proj_cfg, effective_spkgs)

        extracted_deps: list[tuple[str, Path, dict]] = []
        if effective_spkgs:
            deps_extract_root = temp_dir / "_bundle_deps"
            seen_spkg_paths: set[str] = set()
            for dep_spkg in effective_spkgs:
                resolved_key = str(dep_spkg.resolve()).lower()
                if resolved_key in seen_spkg_paths:
                    continue
                seen_spkg_paths.add(resolved_key)
                ext_dir = spkg_extract_dir(deps_extract_root, dep_spkg)
                dep_manifest = extract_spkg(dep_spkg, ext_dir)
                extracted_deps.append((dep_spkg.name, ext_dir, dep_manifest))
            validate_spkg_graph(
                [(label, manifest) for label, _, manifest in extracted_deps],
                extra_constraints={package_name: root_constraints} if root_constraints else None,
                root_package=(package_name, version),
            )

        if source.is_file():
            target_file = src_dir / "__init__.sa"
            target_file.write_bytes(source.read_bytes())
            sa_files = [target_file]
        else:
            source_dir = source
            found = sorted(source_dir.rglob("*.sa"))
            if not found:
                raise SonCompileError(f"在 {source_dir} 中找不到任何 .sa 源文件")
            # 后续的 relative_to(pkg_dir) 和模块命名都以包内路径为准，
            # 所以这里必须记录拷贝后的目标路径，而不是用户源目录里的原始路径。
            sa_files = []
            for path in found:
                rel = path.relative_to(source_dir)
                target_file = src_dir / rel
                target_file.parent.mkdir(parents=True, exist_ok=True)
                target_file.write_bytes(path.read_bytes())
                sa_files.append(target_file)

        modules: list[dict] = []
        for path in sa_files:
            rel_in_pkg = path.relative_to(pkg_dir)
            module_name = _module_name_from_path(path, package_name, src_dir)
            modules.append(
                {
                    "name": module_name,
                    "package": package_name,
                    "source": str(rel_in_pkg).replace("\\", "/"),
                    "binaries": {},
                }
            )

        module_to_package = {module["name"]: package_name for module in modules}
        files_to_pack: list[tuple[str, Path]] = []

        if binary or dynamic:
            from .module_compiler import _extract_spkgs, _qualify_in_package, compile_module
            from .slib import _exports_signature_hash

            target_name = normalize_target(target)
            # 先写一份临时 manifest 供包内模块互相 USE 时解析包命名空间
            bootstrap_manifest = {
                "format": SPKG_FORMAT,
                "version": SPKG_VERSION,
                "package": {"name": package_name, "version": version},
                "modules": modules,
                "module_to_package": module_to_package,
            }
            (temp_dir / "manifest.json").write_text(json.dumps(bootstrap_manifest), encoding="utf-8")

            build_dir = temp_dir / "_build"
            build_dir.mkdir(parents=True, exist_ok=True)
            (build_dir / "sa_runtime.h").write_text(RUNTIME_HEADER.strip() + "\n", encoding="utf-8")
            dep_spkg_dirs = [ext_dir for _, ext_dir, _ in extracted_deps]
            all_spkg_dirs = [temp_dir, *dep_spkg_dirs]

            units: dict[str, ModuleUnit] = {}
            for item in modules:
                compile_module(
                    item["name"],
                    item["name"],
                    src_dir,
                    build_dir,
                    units,
                    target_name,
                    dynamic=dynamic,
                    spkg_dirs=all_spkg_dirs,
                )

            if dynamic:
                features = sorted({feat for name in module_to_package for feat in units[name.lower()].runtime_features})
                if features:
                    joined = ", ".join(features)
                    raise SonCompileError(f"动态 .spkg 暂不支持进程内 runtime 状态功能: {joined}；请改用源码或静态 .spkg")

            gen_dir = pkg_dir / "generated"
            bin_dir = pkg_dir / "binaries" / target_name
            gen_dir.mkdir(parents=True, exist_ok=True)
            bin_dir.mkdir(parents=True, exist_ok=True)

            built_link_inputs: dict[str, str] = {}
            for unit_key, unit in units.items():
                if unit.module.upper() not in module_to_package:
                    if unit.lib_path:
                        built_link_inputs[unit_key] = unit.lib_path
                    continue
                if dynamic:
                    prog = parse_program(Path(unit.source_path).read_text(encoding="utf-8-sig"))
                    dep_inputs: list[str] = []
                    for use in prog.uses:
                        dep_mod = _qualify_in_package(use.module, package_name, all_spkg_dirs).lower()
                        if dep_mod in built_link_inputs:
                            dep_inputs.append(built_link_inputs[dep_mod])
                    dyn_res = compile_dynamic_library(
                        [Path(unit.c_path)],
                        build_dir,
                        bin_dir,
                        unit.module,
                        target_name,
                        link_libs=[*dep_inputs, *unit.link_libs],
                    )
                    built_link_inputs[unit_key] = str(dyn_res.import_lib or dyn_res.dll_path)

            for item in modules:
                unit = units[item["name"].lower()]
                h_src = Path(unit.h_path)
                h_dst = gen_dir / h_src.name
                h_dst.write_bytes(h_src.read_bytes())
                rel_h = h_dst.relative_to(pkg_dir).as_posix()
                item["header"] = rel_h
                files_to_pack.append((rel_h, h_dst))

                prog = parse_program(Path(unit.source_path).read_text(encoding="utf-8-sig"))
                deps = [
                    _qualify_in_package(use.module, package_name, all_spkg_dirs)
                    for use in prog.uses
                    if not use.module.upper().startswith("SYS.")
                ]
                item["dependencies"] = deps
                item["link_libs"] = list(unit.link_libs)
                item["runtime_features"] = list(unit.runtime_features)
                item["export_hash"] = _exports_signature_hash(unit.exports)
                item["exports"] = serialize_module_exports(unit.exports)

                if binary:
                    lib_out = bin_dir / static_lib_name(unit.module, target_name)
                    static_res = compile_static_library([Path(unit.c_path)], build_dir, lib_out, target_name)
                    rel_lib = static_res.lib_path.relative_to(pkg_dir).as_posix()
                    item["binaries"][target_name] = {"kind": "static", "lib": rel_lib}
                    files_to_pack.append((rel_lib, static_res.lib_path))
                else:
                    # dynamic 已在拓扑顺序循环里产出到 bin_dir
                    from .toolchain import dynamic_import_lib_name, dynamic_lib_name

                    dll_file = bin_dir / dynamic_lib_name(unit.module, target_name)
                    rel_dll = dll_file.relative_to(pkg_dir).as_posix()
                    shared_key = "dll" if "windows" in target_name else ("dylib" if ("darwin" in target_name or "macos" in target_name) else "so")
                    bin_entry: dict[str, str] = {"kind": "dynamic", shared_key: rel_dll}
                    files_to_pack.append((rel_dll, dll_file))
                    if "windows" in target_name:
                        imp_file = bin_dir / dynamic_import_lib_name(unit.module, target_name)
                        if imp_file.is_file():
                            rel_imp = imp_file.relative_to(pkg_dir).as_posix()
                            bin_entry["import_lib"] = rel_imp
                            files_to_pack.append((rel_imp, imp_file))
                    item["binaries"][target_name] = bin_entry

                if not include_source:
                    item.pop("source", None)

            artifacts_meta = {
                "source": include_source,
                "binary": True,
                "headers": True,
                "targets": [target_name],
            }
        else:
            artifacts_meta = {
                "source": True,
                "binary": False,
                "headers": False,
                "targets": [],
            }

        if include_source:
            for path in sa_files:
                rel_in_pkg = path.relative_to(pkg_dir).as_posix()
                files_to_pack.append((rel_in_pkg, path))

        bundled_packages = [
            {
                "name": package_name,
                "version": version,
                "is_root": True,
                "path": f"packages/{package_name}",
                "artifacts": artifacts_meta,
                "native_libs": [],
            }
        ]
        dependency_graph: dict[str, list[str]] = {}
        all_constraints: dict[str, dict[str, str]] = {}
        if root_constraints:
            all_constraints[package_name] = dict(root_constraints)
        external_archive_files: dict[str, Path] = {}

        if extracted_deps:
            direct_dep_names: list[str] = []
            bundled_seen: set[str] = {package_name.lower()}
            for _, ext_dir, dep_manifest in extracted_deps:
                dep_root_name = str((dep_manifest.get("package") or {}).get("name") or "")
                if dep_root_name and dep_root_name.lower() not in [d.lower() for d in direct_dep_names]:
                    direct_dep_names.append(dep_root_name)

                for src_pkg, dst_list in (dep_manifest.get("dependency_graph") or {}).items():
                    if isinstance(src_pkg, str) and isinstance(dst_list, list):
                        existing = dependency_graph.setdefault(src_pkg, [])
                        for d in dst_list:
                            if isinstance(d, str) and d not in existing:
                                existing.append(d)

                for src_pkg, c_map in (dep_manifest.get("dependency_constraints") or {}).items():
                    if isinstance(src_pkg, str) and isinstance(c_map, dict):
                        merged_c = all_constraints.setdefault(src_pkg, {})
                        for k, v in c_map.items():
                            if isinstance(k, str) and isinstance(v, str):
                                merged_c[k] = v

                dep_pkgs = dep_manifest.get("bundled_packages") or []
                for bp in dep_pkgs:
                    if not isinstance(bp, dict):
                        continue
                    bp_name = str(bp.get("name") or "")
                    if not bp_name or bp_name.lower() in bundled_seen:
                        continue
                    bundled_seen.add(bp_name.lower())
                    bp_copy = json.loads(json.dumps(bp))
                    bp_copy["is_root"] = False
                    bp_copy["path"] = f"packages/{bp_name}"
                    for nlib in bp_copy.get("native_libs") or []:
                        for t_key, t_info in (nlib.get("targets") or {}).items():
                            if isinstance(t_info, dict):
                                for f_key, f_val in list(t_info.items()):
                                    if isinstance(f_val, str) and f_val:
                                        disk = _entry_path_for_package(dep_manifest, ext_dir, f_val, bp_name)
                                        arc = _bundled_archive_key(bp_name, f_val)
                                        t_info[f_key] = arc
                                        external_archive_files[arc] = disk
                    bundled_packages.append(bp_copy)
                    dependency_graph.setdefault(bp_name, [])

                for mod_item in dep_manifest.get("modules") or []:
                    if not isinstance(mod_item, dict):
                        continue
                    mod_pkg = str(mod_item.get("package") or "")
                    mod_name = str(mod_item.get("name") or "")
                    if not mod_pkg or not mod_name:
                        continue
                    existing_owner = next((p for m, p in module_to_package.items() if m.upper() == mod_name.upper()), None)
                    if existing_owner is not None:
                        if existing_owner.lower() != mod_pkg.lower():
                            raise SonCompileError(
                                f".spkg 模块名冲突: 模块 {mod_name} 同时由包 `{existing_owner}` 和 `{mod_pkg}` 提供"
                            )
                        continue
                    mod_copy = json.loads(json.dumps(mod_item))
                    for field_key in ("source", "header"):
                        val = mod_copy.get(field_key)
                        if isinstance(val, str) and val:
                            disk = _entry_path_for_package(dep_manifest, ext_dir, val, mod_pkg)
                            arc = _bundled_archive_key(mod_pkg, val)
                            mod_copy[field_key] = arc
                            external_archive_files[arc] = disk
                    for t_key, b_info in (mod_copy.get("binaries") or {}).items():
                        if isinstance(b_info, dict):
                            for f_key in ("lib", "entry", "dll", "so", "dylib", "import_lib"):
                                val = b_info.get(f_key)
                                if isinstance(val, str) and val:
                                    disk = _entry_path_for_package(dep_manifest, ext_dir, val, mod_pkg)
                                    arc = _bundled_archive_key(mod_pkg, val)
                                    b_info[f_key] = arc
                                    external_archive_files[arc] = disk
                    modules.append(mod_copy)
                    module_to_package[mod_name] = mod_pkg

            dependency_graph[package_name] = direct_dep_names

        manifest: dict[str, object] = {
            "format": SPKG_FORMAT,
            "version": SPKG_VERSION,
            "package": {
                "name": package_name,
                "version": version,
                "description": description,
                "author": author,
                "license": license,
            },
            "bundled_packages": bundled_packages,
            "modules": modules,
            "module_to_package": module_to_package,
            "dependency_graph": dependency_graph,
            "hashes": {},
        }
        if all_constraints:
            manifest["dependency_constraints"] = all_constraints

        hashes_dict: dict[str, str] = {}
        dedup_pack: dict[str, Path] = {}
        for rel_key, disk_path in files_to_pack:
            dedup_pack[rel_key] = disk_path
            hashes_dict[rel_key] = _sha256(disk_path)
        for arc_key, disk_path in external_archive_files.items():
            hashes_dict[arc_key] = _sha256(disk_path)
        manifest["hashes"] = hashes_dict

        with ZipFile(output_path, "w", ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", json.dumps(manifest, indent=2))
            for rel_key, disk_path in dedup_pack.items():
                archive.write(disk_path, f"packages/{package_name}/{rel_key}")
            for arc_key, disk_path in external_archive_files.items():
                archive.write(disk_path, arc_key)

    return output_path


def spkg_extract_dir(out_dir: Path, spkg_path: Path) -> Path:
    """一个 .spkg 的专属解包目录。

    只用 stem 命名会让 a/lib.spkg 和 b/lib.spkg 解到同一个坑里互相覆盖，
    所以拼上完整路径的摘要。
    """
    digest = hashlib.sha256(str(spkg_path.resolve()).lower().encode("utf-8")).hexdigest()[:12]
    return out_dir / f"{spkg_path.stem}-{digest}"


def extract_spkg(spkg_path: Path, out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        with ZipFile(spkg_path, "r") as archive:
            # 先读 manifest 校验格式再落盘：格式对不上的东西没必要往用户磁盘上铺。
            manifest = _read_manifest(archive, spkg_path)
            for info in archive.infolist():
                target = _safe_member_path(out_dir, info.filename)
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(archive.read(info))
    except BadZipFile as exc:
        raise SonCompileError(f".spkg 不是合法的 zip 包: {spkg_path}（{exc}）") from exc

    _verify_hashes(manifest, out_dir)
    return manifest


def _read_manifest(archive: ZipFile, spkg_path: Path) -> dict:
    try:
        raw = archive.read("manifest.json")
    except KeyError as exc:
        raise SonCompileError(f".spkg 缺少 manifest.json: {spkg_path}") from exc
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SonCompileError(f".spkg manifest.json 不是合法 JSON: {spkg_path}") from exc
    if not isinstance(manifest, dict):
        raise SonCompileError(f".spkg manifest.json 必须是对象: {spkg_path}")
    if manifest.get("format") != SPKG_FORMAT:
        raise SonCompileError(f"不支持的 .spkg 格式: {spkg_path}（format={manifest.get('format')!r}）")
    if manifest.get("version") not in SUPPORTED_SPKG_VERSIONS:
        raise SonCompileError(f"不支持的 .spkg 版本: {spkg_path}（version={manifest.get('version')!r}）")
    return manifest


def _package_dir_prefix(manifest: dict, package_name: str | None) -> str | None:
    if not package_name:
        return None
    for pkg in manifest.get("bundled_packages", []):
        if isinstance(pkg, dict) and str(pkg.get("name", "")).lower() == package_name.lower():
            pkg_path = pkg.get("path")
            if isinstance(pkg_path, str) and pkg_path.strip():
                return pkg_path.replace("\\", "/").strip("/")
    return f"packages/{package_name}"


def _entry_path_for_package(manifest: dict, out_dir: Path, entry: str, package_name: str | None = None) -> Path:
    normalized = entry.replace("\\", "/")
    if normalized.startswith("packages/"):
        return _safe_member_path(out_dir, normalized)
    prefix = _package_dir_prefix(manifest, package_name)
    if prefix:
        return _safe_member_path(out_dir, f"{prefix}/{normalized}")
    return _hash_entry_path(manifest, out_dir, normalized)


def _verify_hashes(manifest: dict, out_dir: Path) -> None:
    hashes = manifest.get("hashes") or {}
    if not isinstance(hashes, dict):
        raise SonCompileError(".spkg manifest.hashes 必须是对象")
    verified: set[Path] = set()
    for entry, expected in hashes.items():
        if not isinstance(entry, str) or not isinstance(expected, str):
            raise SonCompileError(".spkg manifest.hashes 包含非法项")
        if not expected.lower().startswith("sha256:"):
            raise SonCompileError(f".spkg 不支持的 hash 格式: {entry}")
        path = _hash_entry_path(manifest, out_dir, entry)
        if not path.exists() or not path.is_file():
            raise SonCompileError(f".spkg hash 文件不存在: {entry}")
        actual = _sha256(path)
        if actual.lower() != expected.lower():
            raise SonCompileError(f".spkg hash 校验失败: {entry}")
        verified.add(path.resolve())

    # 反查每个模块会参与编译或链接的源码、头文件与二进制产物，防止省略 hashes 条目绕过校验
    for item in manifest.get("modules", []):
        if not isinstance(item, dict):
            continue
        pkg_name = item.get("package") if isinstance(item.get("package"), str) else None
        mod_label = item.get("name", "<unknown>")
        source_entry = item.get("source")
        if isinstance(source_entry, str) and source_entry:
            source_path = _entry_path_for_package(manifest, out_dir, source_entry, pkg_name)
            if source_path.resolve() not in verified:
                raise SonCompileError(f".spkg 模块源码缺少 hash 声明: {mod_label}")
        header_entry = item.get("header")
        if isinstance(header_entry, str) and header_entry:
            header_path = _entry_path_for_package(manifest, out_dir, header_entry, pkg_name)
            if header_path.resolve() not in verified:
                raise SonCompileError(f".spkg 模块头文件缺少 hash 声明: {mod_label}")
        binaries = item.get("binaries") or {}
        if isinstance(binaries, dict):
            for target_key, bin_info in binaries.items():
                if not isinstance(bin_info, dict):
                    continue
                for field_name in ("lib", "entry", "dll", "so", "dylib", "import_lib"):
                    art_entry = bin_info.get(field_name)
                    if isinstance(art_entry, str) and art_entry:
                        art_path = _entry_path_for_package(manifest, out_dir, art_entry, pkg_name)
                        if art_path.resolve() not in verified:
                            raise SonCompileError(f".spkg 模块二进制产物缺少 hash 声明: {mod_label} ({target_key}:{field_name})")

    for pkg in manifest.get("bundled_packages", []):
        if not isinstance(pkg, dict):
            continue
        pkg_name = pkg.get("name") if isinstance(pkg.get("name"), str) else None
        for native_lib in pkg.get("native_libs") or []:
            if not isinstance(native_lib, dict):
                continue
            targets = native_lib.get("targets") or {}
            if not isinstance(targets, dict):
                continue
            for target_key, lib_info in targets.items():
                if not isinstance(lib_info, dict):
                    continue
                for field_name, lib_entry in lib_info.items():
                    if isinstance(lib_entry, str) and lib_entry:
                        lib_path = _entry_path_for_package(manifest, out_dir, lib_entry, pkg_name)
                        if lib_path.resolve() not in verified:
                            raise SonCompileError(f".spkg 原生库缺少 hash 声明: {native_lib.get('name', field_name)} ({target_key})")


def _hash_entry_path(manifest: dict, out_dir: Path, entry: str) -> Path:
    """条目名 -> 解包目录里的路径，纯字符串规则，不看磁盘。

    以前会先试 packages/<pkg>/<entry> 再试 <entry>，哪个文件存在就算哪个：
    同一个条目名在「有没有那个文件」两种情况下指向不同对象，反查覆盖率时会漏。
    """
    normalized = entry.replace("\\", "/")
    if normalized.startswith("packages/"):
        return _safe_member_path(out_dir, normalized)
    package_name = (manifest.get("package") or {}).get("name")
    if isinstance(package_name, str) and package_name:
        return _safe_member_path(out_dir, f"packages/{package_name}/{normalized}")
    return _safe_member_path(out_dir, normalized)


def resolve_spkg_module(manifest: dict, module: str, extract_dir: Path) -> SpkgModuleResolution | None:
    module_to_package = manifest.get("module_to_package") or {}
    canonical_mod: str | None = None
    package_name: str | None = None
    target_upper = module.upper()
    for mod_key, pkg_val in module_to_package.items():
        if isinstance(mod_key, str) and mod_key.upper() == target_upper and isinstance(pkg_val, str):
            canonical_mod = mod_key
            package_name = pkg_val
            break
    if canonical_mod is None or package_name is None:
        return None

    package_info: dict = {}
    for pkg in manifest.get("bundled_packages", []):
        if isinstance(pkg, dict) and str(pkg.get("name", "")).lower() == package_name.lower():
            package_info = pkg
            break

    for item in manifest.get("modules", []):
        if not isinstance(item, dict):
            continue
        if str(item.get("name", "")).upper() == canonical_mod.upper() and str(item.get("package", "")).lower() == package_name.lower():
            source_entry = item.get("source")
            header_entry = item.get("header")
            source_path = _entry_path_for_package(manifest, extract_dir, source_entry, package_name) if isinstance(source_entry, str) and source_entry else None
            header_path = _entry_path_for_package(manifest, extract_dir, header_entry, package_name) if isinstance(header_entry, str) and header_entry else None
            return SpkgModuleResolution(
                module_name=canonical_mod,
                package_name=package_name,
                package_info=package_info,
                module_info=item,
                extract_dir=extract_dir,
                source_path=source_path,
                header_path=header_path,
                manifest=manifest,
            )
    return None


def select_spkg_binary_artifact(resolution: SpkgModuleResolution, target: str | None) -> SpkgBinaryArtifact | None:
    """target 命中 module.binaries 时返回对应的预编译二进制产物，否则返回 None（由调用方决定是否回退源码）。"""
    requested = normalize_target(target)
    binaries = resolution.module_info.get("binaries") or {}
    if not isinstance(binaries, dict):
        return None
    bin_info = binaries.get(requested)
    if not isinstance(bin_info, dict):
        return None

    kind = str(bin_info.get("kind", "static")).lower()
    if kind == "dynamic":
        shared_entry = bin_info.get("dll") or bin_info.get("so") or bin_info.get("dylib")
        if not isinstance(shared_entry, str) or not shared_entry:
            raise SonCompileError(f".spkg 动态模块 {resolution.module_name} 在 target `{requested}` 下缺少共享库字段 (dll/so/dylib)")
        dll_path = _entry_path_for_package(resolution.manifest, resolution.extract_dir, shared_entry, resolution.package_name)
        if not dll_path.is_file():
            raise SonCompileError(f".spkg 动态库文件不存在: {shared_entry}")
        imp_entry = bin_info.get("import_lib")
        if isinstance(imp_entry, str) and imp_entry:
            lib_path = _entry_path_for_package(resolution.manifest, resolution.extract_dir, imp_entry, resolution.package_name)
            if not lib_path.is_file():
                raise SonCompileError(f".spkg 导入库文件不存在: {imp_entry}")
        else:
            lib_path = dll_path
        return SpkgBinaryArtifact(kind="dynamic", target=requested, lib_path=lib_path, dll_path=dll_path)

    if kind == "static":
        lib_entry = bin_info.get("lib") or bin_info.get("entry")
        if not isinstance(lib_entry, str) or not lib_entry:
            raise SonCompileError(f".spkg 静态模块 {resolution.module_name} 在 target `{requested}` 下缺少 `lib` 字段")
        lib_path = _entry_path_for_package(resolution.manifest, resolution.extract_dir, lib_entry, resolution.package_name)
        if not lib_path.is_file():
            raise SonCompileError(f".spkg 静态库文件不存在: {lib_entry}")
        return SpkgBinaryArtifact(kind="static", target=requested, lib_path=lib_path, dll_path=None)

    raise SonCompileError(f".spkg 模块 {resolution.module_name} 包含未知二进制类型 kind={kind!r}")


def resolve_spkg_native_lib(
    resolution: SpkgModuleResolution,
    lib_name: str,
    target: str | None,
) -> tuple[Path | None, Path | None]:
    """在当前包的 native_libs 中按 target 查找原生库，返回 (link_input_path, runtime_dll_path)。未命中返回 (None, None)。"""
    requested = normalize_target(target)
    candidates = {lib_name.lower(), f"lib{lib_name.lower()}"}
    if lib_name.lower().startswith("lib") and len(lib_name) > 3:
        candidates.add(lib_name[3:].lower())
    for item in resolution.package_info.get("native_libs") or []:
        if not isinstance(item, dict):
            continue
        raw_name = str(item.get("name", "")).lower()
        if raw_name not in candidates:
            continue
        target_map = (item.get("targets") or {}).get(requested)
        if not isinstance(target_map, dict):
            continue
        dll_entry = target_map.get("dll") or target_map.get("so") or target_map.get("dylib")
        link_entry = target_map.get("import_lib") or target_map.get("lib") or target_map.get("a") or dll_entry
        if not isinstance(link_entry, str) or not link_entry:
            continue
        link_path = _entry_path_for_package(resolution.manifest, resolution.extract_dir, link_entry, resolution.package_name)
        dll_path = (
            _entry_path_for_package(resolution.manifest, resolution.extract_dir, dll_entry, resolution.package_name)
            if isinstance(dll_entry, str) and dll_entry and "windows" in requested
            else None
        )
        return link_path, dll_path
    return None, None


def resolve_spkg_module_exports(resolution: SpkgModuleResolution) -> ModuleExports:
    """提取 .spkg 模块导出签名，并在存在 export_hash 时校验源码导出与预编译二进制一致。"""
    from .slib import _exports_signature_hash

    exports: ModuleExports | None = None
    if resolution.source_path is not None and resolution.source_path.is_file():
        program = parse_program(resolution.source_path.read_text(encoding="utf-8-sig"))
        exports = collect_exports(resolution.module_name, program)
    elif isinstance(resolution.module_info.get("exports"), dict):
        exports = deserialize_module_exports(resolution.module_info["exports"])
    else:
        raise SonCompileError(f".spkg 模块 {resolution.module_name} 既无源码也无导出元数据，无法解析接口签名")

    expected_hash = resolution.module_info.get("export_hash")
    if isinstance(expected_hash, str) and expected_hash:
        actual_hash = _exports_signature_hash(exports)
        if actual_hash.lower() != expected_hash.lower():
            raise SonCompileError(
                f".spkg 模块 {resolution.module_name} 导出签名与预编译二进制不一致（export_hash 校验失败）"
            )
    return exports


def _bundled_archive_key(package_name: str, entry: str) -> str:
    normalized = entry.replace("\\", "/").lstrip("/")
    if normalized.startswith("packages/"):
        return normalized
    return f"packages/{package_name}/{normalized}"


def validate_spkg_graph(
    manifests: list[tuple[str, dict]],
    *,
    extra_constraints: dict[str, dict[str, str]] | None = None,
    root_package: tuple[str, str] | None = None,
) -> None:
    """校验一组 .spkg（含其递归 bundled_packages）是否存在同名包多版本冲突、模块名抢占或版本约束不满足。"""
    from ..driver.project import version_satisfies

    resolved_versions: dict[str, tuple[str, str, str]] = {}  # pkg_lower -> (canonical_name, version, provider_label)
    module_owners: dict[str, tuple[str, str]] = {}  # mod_upper -> (pkg_name, provider_label)
    constraints: list[tuple[str, str, str]] = []  # (requester, dep_name, version_req)

    if root_package is not None:
        r_name, r_ver = root_package
        resolved_versions[r_name.lower()] = (r_name, r_ver, f"{r_name}@{r_ver}")

    for label, manifest in manifests:
        root_meta = manifest.get("package") or {}
        root_label = f"{root_meta.get('name', label)}@{root_meta.get('version', '?')} ({label})"
        bundled = manifest.get("bundled_packages") or []
        if not bundled and isinstance(root_meta.get("name"), str):
            bundled = [{"name": root_meta["name"], "version": root_meta.get("version", "0.0.0")}]

        for bp in bundled:
            if not isinstance(bp, dict):
                continue
            pkg_name = str(bp.get("name") or "")
            pkg_ver = str(bp.get("version") or "0.0.0")
            if not pkg_name:
                continue
            key = pkg_name.lower()
            if key in resolved_versions:
                _, prev_ver, prev_from = resolved_versions[key]
                if prev_ver != pkg_ver:
                    raise SonCompileError(
                        f".spkg 依赖版本冲突: 包 `{pkg_name}` 同时存在不兼容版本 `{prev_ver}`（来自 {prev_from}）"
                        f"与 `{pkg_ver}`（来自 {root_label}）"
                    )
            else:
                resolved_versions[key] = (pkg_name, pkg_ver, root_label)

        for mod_name, owner_pkg in (manifest.get("module_to_package") or {}).items():
            if not isinstance(mod_name, str) or not isinstance(owner_pkg, str):
                continue
            mod_key = mod_name.upper()
            if mod_key in module_owners:
                prev_pkg, prev_from = module_owners[mod_key]
                if prev_pkg.lower() != owner_pkg.lower():
                    raise SonCompileError(
                        f".spkg 模块名冲突: 模块 `{mod_name}` 同时由 `{prev_pkg}`（{prev_from}）和 `{owner_pkg}`（{root_label}）提供"
                    )
            else:
                module_owners[mod_key] = (owner_pkg, root_label)

        for requester, c_map in (manifest.get("dependency_constraints") or {}).items():
            if isinstance(requester, str) and isinstance(c_map, dict):
                for dep_name, req in c_map.items():
                    if isinstance(dep_name, str) and isinstance(req, str):
                        constraints.append((f"{requester} ({label})", dep_name, req))

    if extra_constraints:
        for requester, c_map in extra_constraints.items():
            for dep_name, req in c_map.items():
                constraints.append((requester, dep_name, req))

    for requester, dep_name, req in constraints:
        found = resolved_versions.get(dep_name.lower())
        if found is None:
            continue
        _, actual_ver, provider = found
        if not version_satisfies(actual_ver, req):
            raise SonCompileError(
                f".spkg 依赖版本冲突: {requester} 要求 `{dep_name}` 满足 `{req}`，"
                f"但实际解析到 `{actual_ver}`（来自 {provider}）"
            )


def spkg_module_source(manifest: dict, module: str, extract_dir: Path) -> Path | None:
    resolution = resolve_spkg_module(manifest, module, extract_dir)
    if resolution is None or not resolution.source_allowed:
        return None
    return resolution.source_path
