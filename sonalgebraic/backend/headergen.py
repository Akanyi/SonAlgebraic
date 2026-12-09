from __future__ import annotations

from ..core import ast
from .c_templates import render_header
from ..core.module_model import ModuleExports
from ..core.names import entity_c_name, header_guard, module_header_name, module_symbol_prefix
from ..analysis.typesys import c_type


def generate_header(exports: ModuleExports, dynamic: bool = False) -> str:
    entity = entity_lines(exports, dynamic)
    consts = const_lines(exports, dynamic)
    subs = sub_lines(exports, dynamic)
    lines = []
    if dynamic:
        lines.append(dynamic_api_macro(exports.module))
    return render_header(
        guard=header_guard(exports.header_name),
        entity_lines=lines + entity,
        const_lines=consts,
        sub_lines=subs,
    )


def dynamic_api_macro(module: str) -> str:
    build_macro = f"SA_BUILD_{module_symbol_prefix(module).upper().replace('-', '_')}"
    return (
        "#ifdef _WIN32\n"
        f"#ifdef {build_macro}\n"
        "#define SA_API __declspec(dllexport)\n"
        "#else\n"
        "#define SA_API __declspec(dllimport)\n"
        "#endif\n"
        "#elif defined(__GNUC__) && __GNUC__ >= 4\n"
        "#define SA_API __attribute__((visibility(\"default\")))\n"
        "#else\n"
        "#define SA_API\n"
        "#endif\n"
    )


def entity_lines(exports: ModuleExports, dynamic: bool = False) -> list[str]:
    lines: list[str] = []
    prefix = module_symbol_prefix(exports.module)
    for entity in exports.entities.values():
        if entity.visibility != "PUBLIC":
            continue
        lines.append(f"typedef struct {{")
        for field in entity.fields:
            # 与主 codegen 一致：导出实体的定长数组字段必须保留 [N] 维度
            suffix = f"[{field.type_spec.array_size}]" if field.type_spec.array_size is not None else ""
            lines.append(f"    {external_c_type(field.type_spec, prefix)} {field.name}{suffix};")
        lines.append(f"}} {prefix}_entity_{entity_c_name(entity.name)};")
        lines.append("")
    return lines


def const_lines(exports: ModuleExports, dynamic: bool = False) -> list[str]:
    prefix = module_symbol_prefix(exports.module)
    api = "SA_API " if dynamic else ""
    return [
        f"extern {api}{external_c_type(decl.type_spec, prefix)} {prefix}_const_{decl.name.lower()};"
        for decl in exports.consts.values()
        if decl.visibility == "PUBLIC"
    ]


def sub_lines(exports: ModuleExports, dynamic: bool = False) -> list[str]:
    prefix = module_symbol_prefix(exports.module)
    api = "SA_API " if dynamic else ""
    lines = [f"{api}void {prefix}_init(void);", f"{api}void {prefix}_free(void);"]
    for sub in exports.subs.values():
        if sub.visibility != "PUBLIC":
            continue
        if sub.is_async:
            # async sub 的公共入口是 start（返回 PROMISE 句柄、非阻塞投入就绪队列），不是
            # 普通调用符号——codegen 只导出 sa_mod_<模块>_sub_<名>_start，这里跟着声明它。
            lines.append(f"{api}SaHandle {prefix}_sub_{sub.name.lower()}_start({params_signature(sub, prefix)});")
        else:
            lines.append(f"{api}{external_c_type(sub.return_type, prefix)} {prefix}_sub_{sub.name.lower()}({params_signature(sub, prefix)});")
    return lines


def params_signature(sub: ast.Subroutine, prefix: str = "") -> str:
    if not sub.params:
        return "void"
    parts: list[str] = []
    for param in sub.params:
        ctype = external_c_type(param.type_spec, prefix)
        if param.by_ref:
            parts.append(f"{ctype}* sa_{param.name.lower()}")
        elif param.type_spec.array_size is not None:
            parts.append(f"const {ctype} sa_{param.name.lower()}[{param.type_spec.array_size}]")
        else:
            parts.append(f"{ctype} sa_{param.name.lower()}")
    return ", ".join(parts)


def external_c_type(type_spec: ast.TypeSpec, prefix: str = "") -> str:
    if type_spec.name == "ENTITY" and type_spec.subtype:
        if "." in type_spec.subtype:
            alias, entity = type_spec.subtype.split(".", 1)
            return f"sa_mod_{alias.lower()}_entity_{entity_c_name(entity)}"
        if prefix:
            return f"{prefix}_entity_{entity_c_name(type_spec.subtype)}"
    if type_spec.name == "PTR" and type_spec.inner is not None and type_spec.inner.name != "SUB":
        return external_c_type(type_spec.inner, prefix) + "*"
    return c_type(type_spec)


def header_name_for_module(module: str) -> str:
    return module_header_name(module)
