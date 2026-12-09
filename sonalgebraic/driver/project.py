from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from zipfile import BadZipFile, ZipFile

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib  # type: ignore[no-redef]

from ..core.errors import SonCompileError


PROJECT_CONFIG_FILENAME = "sonalgebraic.toml"

DEFAULT_MAIN_SOURCE = """10 DIM message AS STRING AS VAR
20 SUB main AS PUBLIC AS VOID
30 message = "Hello from SonAlgebraic!"
40 PRINT message
50 .ENDSUB
60 CALL main
70 END
"""

DEFAULT_GITIGNORE = """# SonAlgebraic 构建产物
build/
*-c/
*.c
*.h
*.ll
*.exe
*.o
*.a
*.dll
*.so
*.dylib
"""

_SEMVER_RE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-+].*)?$")
_REQ_CLAUSE_RE = re.compile(r"^(>=|<=|==|!=|>|<|\^|~|=)?\s*(.+)$")


@dataclass(frozen=True)
class DependencySpec:
    name: str
    version: str | None = None
    path: Path | None = None


@dataclass(frozen=True)
class ProjectConfig:
    config_path: Path
    root_dir: Path
    name: str
    version: str = "0.1.0"
    description: str = ""
    author: str = ""
    license: str = ""
    entry: str = "main.sa"
    target: str | None = None
    backend: str = "c"
    dependencies: dict[str, DependencySpec] = field(default_factory=dict)

    @property
    def entry_path(self) -> Path:
        return self.root_dir / self.entry


def default_project_toml(name: str) -> str:
    escaped = name.replace("\\", "\\\\").replace('"', '\\"')
    return (
        "[project]\n"
        f'name = "{escaped}"\n'
        'version = "0.1.0"\n'
        'entry = "main.sa"\n'
        '# target = "x86_64-windows-gnu"\n'
        '# backend = "c"\n'
        "\n"
        "[dependencies]\n"
    )


def init_project(directory: Path | None = None, name: str | None = None, force: bool = False) -> Path:
    root = (directory or Path.cwd()).resolve()
    root.mkdir(parents=True, exist_ok=True)
    project_name = (name or root.name or "app").strip()
    if not project_name:
        raise SonCompileError("项目名称不能为空")

    files = {
        root / PROJECT_CONFIG_FILENAME: default_project_toml(project_name),
        root / "main.sa": DEFAULT_MAIN_SOURCE,
        root / ".gitignore": DEFAULT_GITIGNORE,
    }

    if not force:
        existing = [path.name for path in (root / PROJECT_CONFIG_FILENAME, root / "main.sa") if path.exists()]
        if existing:
            joined = ", ".join(existing)
            raise SonCompileError(f"目标目录已存在项目文件（{joined}）；如需覆盖请加 --force")

    for path, content in files.items():
        if path.name == ".gitignore" and path.exists() and not force:
            continue
        path.write_text(content, encoding="utf-8")

    return root


def find_project_config(start_path: Path | None = None) -> Path | None:
    anchor = (start_path or Path.cwd()).resolve()
    current = anchor if anchor.is_dir() else anchor.parent
    for directory in (current, *current.parents):
        candidate = directory / PROJECT_CONFIG_FILENAME
        if candidate.is_file():
            return candidate
    return None


def load_project_config(config_path: Path) -> ProjectConfig:
    resolved = config_path.resolve()
    try:
        raw_text = resolved.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise SonCompileError(f"无法读取项目配置 {resolved}: {exc}") from exc

    try:
        data = tomllib.loads(raw_text)
    except Exception as exc:
        raise SonCompileError(f"{PROJECT_CONFIG_FILENAME} 解析失败 ({resolved}): {exc}") from exc

    if not isinstance(data, dict):
        raise SonCompileError(f"{PROJECT_CONFIG_FILENAME} 顶层必须是表结构")

    root_dir = resolved.parent
    project_table = data.get("project")
    if project_table is None:
        project_table = {}
    if not isinstance(project_table, dict):
        raise SonCompileError(f"{PROJECT_CONFIG_FILENAME} 的 [project] 必须是表")

    build_table = data.get("build")
    if build_table is None:
        build_table = {}
    if not isinstance(build_table, dict):
        raise SonCompileError(f"{PROJECT_CONFIG_FILENAME} 的 [build] 必须是表")

    name = _expect_str(project_table, "name", default=root_dir.name or "app")
    if not name.strip():
        raise SonCompileError(f"{PROJECT_CONFIG_FILENAME} 的 project.name 不能为空")

    version = _expect_str(project_table, "version", default="0.1.0")
    description = _expect_str(project_table, "description", default="")
    author = _expect_str(project_table, "author", default="")
    license_name = _expect_str(project_table, "license", default="")
    entry = _expect_str(project_table, "entry", default=_expect_str(build_table, "entry", default="main.sa"))

    target_val = project_table.get("target", build_table.get("target"))
    if target_val is not None and not isinstance(target_val, str):
        raise SonCompileError(f"{PROJECT_CONFIG_FILENAME} 的 target 必须是字符串")
    target = target_val.strip() if isinstance(target_val, str) and target_val.strip() else None

    backend_val = project_table.get("backend", build_table.get("backend", "c"))
    if not isinstance(backend_val, str) or backend_val not in {"c", "native"}:
        raise SonCompileError(f"{PROJECT_CONFIG_FILENAME} 的 backend 必须是 'c' 或 'native'")

    deps_table = data.get("dependencies")
    if deps_table is None:
        deps_table = {}
    if not isinstance(deps_table, dict):
        raise SonCompileError(f"{PROJECT_CONFIG_FILENAME} 的 [dependencies] 必须是表")

    dependencies: dict[str, DependencySpec] = {}
    for dep_name, raw_spec in deps_table.items():
        if not isinstance(dep_name, str) or not dep_name.strip():
            raise SonCompileError(f"{PROJECT_CONFIG_FILENAME} 包含空的依赖名称")
        dependencies[dep_name] = _parse_dependency_spec(dep_name, raw_spec, root_dir)

    return ProjectConfig(
        config_path=resolved,
        root_dir=root_dir,
        name=name,
        version=version,
        description=description,
        author=author,
        license=license_name,
        entry=entry,
        target=target,
        backend=backend_val,
        dependencies=dependencies,
    )


def discover_project_config(start_path: Path | None = None) -> ProjectConfig | None:
    config_path = find_project_config(start_path)
    if config_path is None:
        return None
    return load_project_config(config_path)


def _expect_str(table: dict, key: str, default: str) -> str:
    value = table.get(key, default)
    if not isinstance(value, str):
        raise SonCompileError(f"{PROJECT_CONFIG_FILENAME} 的 {key} 必须是字符串")
    return value


def _parse_dependency_spec(name: str, raw_spec: object, root_dir: Path) -> DependencySpec:
    if isinstance(raw_spec, str):
        req = raw_spec.strip()
        if not req:
            raise SonCompileError(f"依赖 `{name}` 的版本需求不能为空")
        _validate_version_requirement(name, req)
        return DependencySpec(name=name, version=req)

    if isinstance(raw_spec, dict):
        version_raw = raw_spec.get("version")
        path_raw = raw_spec.get("path")
        version: str | None = None
        dep_path: Path | None = None
        if version_raw is not None:
            if not isinstance(version_raw, str) or not version_raw.strip():
                raise SonCompileError(f"依赖 `{name}` 的 version 必须是非空字符串")
            version = version_raw.strip()
            _validate_version_requirement(name, version)
        if path_raw is not None:
            if not isinstance(path_raw, str) or not path_raw.strip():
                raise SonCompileError(f"依赖 `{name}` 的 path 必须是非空字符串")
            candidate = Path(path_raw)
            dep_path = candidate if candidate.is_absolute() else (root_dir / candidate)
        if version is None and dep_path is None:
            raise SonCompileError(f"依赖 `{name}` 必须至少指定 version 或 path")
        return DependencySpec(name=name, version=version, path=dep_path)

    raise SonCompileError(f"依赖 `{name}` 的配置必须是版本字符串或包含 version/path 的表")


def resolve_project_spkgs(config: ProjectConfig | None, cli_spkgs: list[Path] | None = None) -> list[Path]:
    explicit = [Path(p) for p in (cli_spkgs or [])]
    if config is None:
        return explicit

    merged: list[Path] = []
    seen: set[Path] = set()

    def _add(path: Path) -> None:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            merged.append(path)

    for path in explicit:
        _add(path)

    for dep in config.dependencies.values():
        dep_spkg = _locate_dependency_spkg(config, dep, explicit)
        if dep_spkg is not None:
            _add(dep_spkg)

    if config.dependencies:
        validate_spkg_dependencies(config, merged)

    return merged


def _locate_dependency_spkg(config: ProjectConfig, dep: DependencySpec, explicit_spkgs: list[Path]) -> Path | None:
    if dep.path is not None:
        if not dep.path.exists():
            raise SonCompileError(f"依赖 `{dep.name}` 指定的路径不存在: {dep.path}")
        return dep.path

    # 如果 CLI 已经通过 --pkg 显式提供了同名包，则直接复用它并交给后续版本校验
    for spkg_path in explicit_spkgs:
        meta = _read_spkg_package_meta(spkg_path)
        if meta is not None and meta[0].lower() == dep.name.lower():
            return spkg_path

    candidates = [
        config.root_dir / f"{dep.name}.spkg",
        config.root_dir / "deps" / f"{dep.name}.spkg",
        config.root_dir / "packages" / f"{dep.name}.spkg",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _read_spkg_manifest(spkg_path: Path) -> dict | None:
    if not spkg_path.is_file():
        return None
    try:
        with ZipFile(spkg_path, "r") as archive:
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
    except (BadZipFile, KeyError, OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return manifest if isinstance(manifest, dict) else None


def _read_spkg_package_meta(spkg_path: Path) -> tuple[str, str] | None:
    manifest = _read_spkg_manifest(spkg_path)
    if manifest is None:
        return None
    pkg = manifest.get("package")
    if not isinstance(pkg, dict):
        return None
    name = pkg.get("name")
    version = pkg.get("version", "0.0.0")
    if not isinstance(name, str) or not name:
        return None
    return name, str(version)


def validate_spkg_dependencies(config: ProjectConfig, spkgs: list[Path]) -> None:
    from ..packaging.spkg import validate_spkg_graph

    available: dict[str, tuple[str, Path]] = {}
    loaded_manifests: list[tuple[str, dict]] = []
    for spkg_path in spkgs:
        manifest = _read_spkg_manifest(spkg_path)
        if manifest is None:
            continue
        loaded_manifests.append((spkg_path.name, manifest))
        meta = _read_spkg_package_meta(spkg_path)
        if meta is not None:
            pkg_name, pkg_version = meta
            available[pkg_name.lower()] = (pkg_version, spkg_path)
        for bp in manifest.get("bundled_packages") or []:
            if isinstance(bp, dict) and isinstance(bp.get("name"), str) and bp["name"]:
                bp_key = bp["name"].lower()
                if bp_key not in available:
                    available[bp_key] = (str(bp.get("version", "0.0.0")), spkg_path)

    for dep in config.dependencies.values():
        key = dep.name.lower()
        found = available.get(key)
        if found is None:
            # 允许本地源码模块或 .slib 满足无 path 的依赖；若既无本地模块也无 .spkg 则报错
            if _has_local_module_or_slib(config.root_dir, dep.name):
                continue
            raise SonCompileError(
                f"未找到依赖 `{dep.name}`（可在 {PROJECT_CONFIG_FILENAME} 中配置 path，放入 deps/{dep.name}.spkg，或通过 --pkg 传入）"
            )
        actual_version, spkg_path = found
        if dep.version is not None and not version_satisfies(actual_version, dep.version):
            raise SonCompileError(
                f"依赖 `{dep.name}` 版本不满足要求：需要 `{dep.version}`，但 {spkg_path.name} 提供的是 `{actual_version}`"
            )

    if loaded_manifests:
        validate_spkg_graph(loaded_manifests)


def _has_local_module_or_slib(root_dir: Path, dep_name: str) -> bool:
    lower = dep_name.lower()
    for base in (root_dir, root_dir / "src"):
        if (base / f"{lower}.sa").is_file() or (base / f"{lower}.slib").is_file():
            return True
    return False


def _parse_version_tuple(version: str) -> tuple[int, int, int]:
    match = _SEMVER_RE.match(version.strip())
    if match is None:
        raise SonCompileError(f"无效的版本号格式: `{version}`")
    major = int(match.group(1))
    minor = int(match.group(2) or 0)
    patch = int(match.group(3) or 0)
    return major, minor, patch


def _validate_version_requirement(dep_name: str, requirement: str) -> None:
    if requirement.strip() == "*":
        return
    for raw_clause in requirement.split(","):
        clause = raw_clause.strip()
        if not clause:
            raise SonCompileError(f"依赖 `{dep_name}` 的版本约束包含空子句: `{requirement}`")
        match = _REQ_CLAUSE_RE.match(clause)
        if match is None:
            raise SonCompileError(f"依赖 `{dep_name}` 的版本约束无效: `{requirement}`")
        _, ver_str = match.groups()
        if ver_str.strip() == "*":
            continue
        try:
            _parse_version_tuple(ver_str)
        except SonCompileError as exc:
            raise SonCompileError(f"依赖 `{dep_name}` 的版本约束无效 (`{requirement}`): {exc.message}") from exc


def version_satisfies(actual: str, requirement: str) -> bool:
    req = requirement.strip()
    if not req or req == "*":
        return True
    actual_tuple = _parse_version_tuple(actual)
    for raw_clause in req.split(","):
        clause = raw_clause.strip()
        if not clause or clause == "*":
            continue
        match = _REQ_CLAUSE_RE.match(clause)
        if match is None:
            raise SonCompileError(f"无效的版本约束: `{requirement}`")
        op, ver_str = match.groups()
        target = _parse_version_tuple(ver_str)
        op = op or "=="
        if op in {"==", "="}:
            ok = actual_tuple == target
        elif op == "!=":
            ok = actual_tuple != target
        elif op == ">=":
            ok = actual_tuple >= target
        elif op == "<=":
            ok = actual_tuple <= target
        elif op == ">":
            ok = actual_tuple > target
        elif op == "<":
            ok = actual_tuple < target
        elif op == "^":
            upper = _caret_upper_bound(target)
            ok = target <= actual_tuple < upper
        elif op == "~":
            upper = (target[0], target[1] + 1, 0)
            ok = target <= actual_tuple < upper
        else:  # pragma: no cover
            raise SonCompileError(f"不支持的版本比较符: `{op}`")
        if not ok:
            return False
    return True


def _caret_upper_bound(target: tuple[int, int, int]) -> tuple[int, int, int]:
    major, minor, patch = target
    if major > 0:
        return (major + 1, 0, 0)
    if minor > 0:
        return (0, minor + 1, 0)
    return (0, 0, patch + 1)
