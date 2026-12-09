from __future__ import annotations

from dataclasses import dataclass, field, replace

from ..core import ast
from ..core.errors import SonCompileError
from ..core.module_model import ModuleExports
from ..core.names import split_module_member
from ..core.lines import LINT_OPTIONS
from ..core.scopes import FunctionTable, InstanceScope, RuntimeScope, ScopeGraph, build_instance_scope, resolve_function_binding
from ..core.walk import child_bodies as _child_bodies, walk_statements
from .builtin_effects import ArgumentEffect, builtin_effect
from .resource_traits import element_copyable, handle_drop_function, has_explicit_resources, preset_value_ops, resource_traits
from .ownership import check_ownership, is_managed_type, sub_has_explicit_resources
from .typesys import BOOL, BUILTIN_MODULES, LONG, VOID, callable_binding, callable_symbol_type, describe_type, is_callable_value, is_sub_ptr, is_sub_type, sub_signature, is_bool, is_cptr, is_error, is_handle, is_managed_container, is_managed_handle, is_managed_resource, is_null, is_numeric, is_promise, is_ptr, is_string, is_symbol, resolve_binary_function, resolve_builtin_const, resolve_desktop_function, resolve_draw_function, resolve_file_function, resolve_gui_function, resolve_list_function, resolve_managed_container_function, resolve_map_function, resolve_net_function, resolve_string_function, same_handle_kind, same_type_spec, type_of


@dataclass(frozen=True)
class Symbol:
    name: str
    type_spec: ast.TypeSpec
    mutable: bool
    by_ref: bool = False
    declaration_id: int | None = None
    is_global: bool = False


@dataclass(frozen=True)
class CheckedProgram:
    program: ast.Program
    symbols: dict[str, Symbol]
    subs: dict[str, ast.Subroutine]
    entities: dict[str, ast.EntityDef]
    uses: dict[str, str]
    external_modules: dict[str, ModuleExports]
    c_headers: dict[str, ast.UseCHeader]
    c_libs: dict[str, ast.UseLibrary]
    c_funcs: dict[str, ast.CFunctionDecl]
    # 枚举成员值：键为 "enumname.member"（小写），值为自增整数
    enum_members: dict[str, int] = field(default_factory=dict)
    scope_graphs: dict[str, ScopeGraph] = field(default_factory=dict)
    runtime_scope: RuntimeScope | None = None
    instance_scope: InstanceScope | None = None


def check_program(
    program: ast.Program,
    external_modules: dict[str, ModuleExports] | None = None,
    require_main: bool = True,
    instance_name: str = "<main>",
) -> CheckedProgram:
    checked, diagnostics = analyze_program(program, external_modules, require_main, max_errors=1, instance_name=instance_name)
    if diagnostics:
        raise diagnostics[0]
    assert checked is not None
    return checked


def _prepare_program(program: ast.Program, external_modules: dict[str, ModuleExports], instance_name: str) -> CheckedProgram:
    external_modules = bind_external_modules(external_modules)
    uses = validate_uses(program, external_modules)
    c_headers = validate_c_headers(program)
    c_libs = validate_c_libs(program)
    c_funcs = collect_c_funcs(program, c_headers)
    entities = collect_entities(program, uses, external_modules)
    validate_managed_ffi(c_funcs, entities, external_modules)
    enum_members = collect_enums(program)
    symbols = collect_symbols(program, entities, uses, external_modules, c_funcs)
    inject_enum_symbols(symbols, enum_members)
    subs = collect_subs(program, entities, uses, external_modules)
    validate_public_api_types(program, entities)
    runtime_scope, instance_scope = build_instance_scope(program, external_modules, c_funcs, instance_name)
    subs = FunctionTable(subs, instance_scope)

    return CheckedProgram(program, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs,
                          enum_members, runtime_scope=runtime_scope, instance_scope=instance_scope)


def collect_program_diagnostics(
    program: ast.Program,
    external_modules: dict[str, ModuleExports] | None = None,
    require_main: bool = True,
    max_errors: int = 50,
) -> list[SonCompileError]:
    _, diagnostics = analyze_program(program, external_modules, require_main, max_errors)
    return diagnostics


def analyze_program(
    program: ast.Program,
    external_modules: dict[str, ModuleExports] | None = None,
    require_main: bool = True,
    max_errors: int = 50,
    *,
    instance_name: str = "<main>",
) -> tuple[CheckedProgram | None, list[SonCompileError]]:
    diagnostics: list[SonCompileError] = []
    max_errors = max(1, max_errors)
    try:
        checked = _prepare_program(program, external_modules or {}, instance_name)
    except SonCompileError as exc:
        return None, [exc]
    uses, subs, symbols, entities = checked.uses, checked.subs, checked.symbols, checked.entities
    c_headers, c_libs, c_funcs = checked.c_headers, checked.c_libs, checked.c_funcs
    external_modules = checked.external_modules

    if require_main and "main" not in subs:
        if _add_diagnostic(diagnostics, SonCompileError("程序必须定义 `SUB main AS PUBLIC AS VOID`"), max_errors):
            return None, diagnostics

    for sub in program.subs:
        graph = _analyze_sub(sub, checked, diagnostics, max_errors)
        if graph is not None:
            checked.scope_graphs[sub.name.lower()] = graph
        if len(diagnostics) >= max_errors:
            return None, diagnostics

    for stmt in program.top_level:
        if not isinstance(stmt, ast.Call | ast.End | ast.NoOp):
            if _add_diagnostic(diagnostics, SonCompileError("顶层只能放声明、SUB、CALL 和 END；可执行逻辑必须放进 SUB", stmt.line_no), max_errors):
                return None, diagnostics
            continue
        try:
            check_stmt(stmt, symbols, subs, entities, uses, external_modules, set(), c_headers, c_libs, c_funcs)
        except SonCompileError as exc:
            if _add_diagnostic(diagnostics, exc, max_errors):
                return None, diagnostics

    return (None if diagnostics else checked), diagnostics


def _analyze_sub(
    sub: ast.Subroutine,
    checked: CheckedProgram,
    diagnostics: list[SonCompileError],
    max_errors: int,
) -> ScopeGraph | None:
    uses, subs, symbols, entities = checked.uses, checked.subs, checked.symbols, checked.entities
    c_headers, c_libs, c_funcs = checked.c_headers, checked.c_libs, checked.c_funcs
    external_modules = checked.external_modules
    scope = symbols.copy()
    for param in sub.params:
        scope[param.name.lower()] = Symbol(param.name, param.type_spec, True, param.by_ref)

    graph = None
    try:
        graph = ScopeGraph.for_body(sub.body, protected=sub_has_explicit_resources(sub, symbols, entities, external_modules))
    except SonCompileError as exc:
        if _add_diagnostic(diagnostics, exc, max_errors):
            return

    labels: set[str] = set()
    try:
        labels = collect_labels(sub.body)
    except SonCompileError as exc:
        if _add_diagnostic(diagnostics, exc, max_errors):
            return

    try:
        reject_end_in_sub(sub.body)
    except SonCompileError as exc:
        if _add_diagnostic(diagnostics, exc, max_errors):
            return

    try:
        check_await_placement(sub.body, sub.is_async)
    except SonCompileError as exc:
        if _add_diagnostic(diagnostics, exc, max_errors):
            return

    try:
        check_callable_flow(sub)
    except SonCompileError as exc:
        if _add_diagnostic(diagnostics, exc, max_errors):
            return

    for stmt in sub.body:
        try:
            check_stmt(stmt, scope, subs, entities, uses, external_modules, labels, c_headers, c_libs, c_funcs)
            check_return(stmt, sub.return_type, scope, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
        except SonCompileError as exc:
            if _add_diagnostic(diagnostics, exc, max_errors):
                return

    # 所有权预检是顺序敏感的状态机，一处出错后面的状态就不可信，所以整个 SUB 只收一条
    try:
        check_ownership(sub, symbols, subs, entities, external_modules, c_funcs, uses)
    except SonCompileError as exc:
        if _add_diagnostic(diagnostics, exc, max_errors):
            return

    if sub.return_type.name != "VOID" and not has_required_return_path(sub.body):
        if _add_diagnostic(diagnostics, SonCompileError("非 VOID SUB 必须保证所有明显路径 RETURN 一个值", sub.line_no), max_errors):
            return

    if sub.name.lower() == "main":
        if sub.visibility != "PUBLIC" or sub.return_type.name != "VOID":
            _add_diagnostic(diagnostics, SonCompileError("主入口必须写成 `SUB main AS PUBLIC AS VOID`", sub.line_no), max_errors)
    return graph


def _add_diagnostic(diagnostics: list[SonCompileError], error: SonCompileError, max_errors: int) -> bool:
    if len(diagnostics) < max_errors:
        diagnostics.append(error)
    return len(diagnostics) >= max_errors


def validate_uses(program: ast.Program, external_modules: dict[str, ModuleExports]) -> dict[str, str]:
    uses: dict[str, str] = {}
    for use in program.uses:
        key = use.alias.lower()
        if key in uses:
            raise SonCompileError(f"重复 USE 别名: {use.alias}", use.line_no)
        if use.module == "SYS.LINT":
            option = use.alias.upper()
            if option not in LINT_OPTIONS:
                known = ", ".join(sorted(LINT_OPTIONS))
                raise SonCompileError(f"未知 SYS.LINT 选项: {use.alias}；当前支持: {known}", use.line_no)
            uses[key] = use.module
            continue
        if use.module not in BUILTIN_MODULES and key not in external_modules:
            raise SonCompileError(f"找不到用户模块或模块未加载: {use.module}", use.line_no)
        uses[key] = use.module
    return uses


def validate_c_headers(program: ast.Program) -> dict[str, ast.UseCHeader]:
    headers: dict[str, ast.UseCHeader] = {}
    for header in program.usec_headers:
        key = header.alias.lower()
        if key in headers:
            raise SonCompileError(f"重复 USEC 别名: {header.alias}", header.line_no)
        headers[key] = header
    return headers


def validate_c_libs(program: ast.Program) -> dict[str, ast.UseLibrary]:
    libs: dict[str, ast.UseLibrary] = {}
    for lib in program.uselibs:
        key = lib.alias.lower()
        if key in libs:
            raise SonCompileError(f"重复 USELIB 别名: {lib.alias}", lib.line_no)
        libs[key] = lib
    return libs


def collect_c_funcs(program: ast.Program, c_headers: dict[str, ast.UseCHeader]) -> dict[str, ast.CFunctionDecl]:
    funcs: dict[str, ast.CFunctionDecl] = {}
    for decl in program.c_decls:
        if decl.alias.lower() not in c_headers:
            raise SonCompileError(f"DECLARE C 引用了未定义的 USEC 别名: {decl.alias}", decl.line_no)
        key = f"{decl.alias.lower()}.{decl.name.lower()}"
        if key in funcs:
            raise SonCompileError(f"重复 DECLARE C: {decl.alias}.{decl.name}", decl.line_no)
        # FFI 边界上 PTR TO SUB 就是 C 函数指针；callable 实体是 SA 运行时托管的对象，
        # C 那边既不会 retain / release 它，也不认识它的布局，所以不能过边界。
        for type_spec in [decl.return_type, *(param.type_spec for param in decl.params)]:
            if type_spec.array_size is not None:
                raise SonCompileError("DECLARE C 暂不支持定长数组参数或返回值；FFI 请使用指针", decl.line_no)
            if _ffi_rejects_callable(type_spec):
                raise SonCompileError(
                    "DECLARE C 的参数和返回值不能是 callable 实体（SUB 类型）；C 回调请用函数引用 PTR TO SUB",
                    decl.line_no,
                )
        funcs[key] = decl
    return funcs


def validate_managed_ffi(c_funcs: dict[str, ast.CFunctionDecl], entities: dict[str, ast.EntityDef],
                         external_modules: dict[str, ModuleExports]) -> None:
    def contains(kind: ast.TypeSpec) -> bool:
        return has_explicit_resources(kind, entities, external_modules) or (
            kind.inner is not None and contains(kind.inner)
        ) or any(contains(param.type_spec) for param in kind.params or ())

    for decl in c_funcs.values():
        if any(contains(kind) for kind in [decl.return_type, *(param.type_spec for param in decl.params)]):
            raise SonCompileError("DECLARE C 不能声明托管资源或其指针；FFI 请使用裸 HANDLE", decl.line_no)


def collect_enums(program: ast.Program) -> dict[str, int]:
    """收集枚举成员值：键 `"enumname.member"`（小写），值从 0 自增。"""
    members: dict[str, int] = {}
    seen_enums: set[str] = set()
    for enum in program.enums:
        key = enum.name.lower()
        if key in seen_enums:
            raise SonCompileError(f"重复定义 ENUM: {enum.name}", enum.line_no)
        seen_enums.add(key)
        for index, member in enumerate(enum.members):
            members[f"{key}.{member.lower()}"] = index
    return members


def inject_enum_symbols(symbols: dict[str, Symbol], enum_members: dict[str, int]) -> None:
    """把枚举成员作为 LONG 常量注入符号表，键为完整点名（小写）。"""
    for dotted in enum_members:
        symbols[dotted] = Symbol(dotted, ast.TypeSpec("NUM", "LONG"), False)


def _qualify_module_type(type_spec: ast.TypeSpec, alias: str, public_entities: set[str]) -> ast.TypeSpec:
    inner = _qualify_module_type(type_spec.inner, alias, public_entities) if type_spec.inner is not None else None
    params = (
        tuple(replace(p, type_spec=_qualify_module_type(p.type_spec, alias, public_entities)) for p in type_spec.params)
        if type_spec.params is not None
        else None
    )
    subtype = type_spec.subtype
    if type_spec.name == "ENTITY" and subtype and "." not in subtype and subtype.lower() in public_entities:
        subtype = f"{alias}.{subtype}"
    return replace(type_spec, subtype=subtype, inner=inner, params=params)


def bind_external_modules(external_modules: dict[str, ModuleExports]) -> dict[str, ModuleExports]:
    """在实例导入边界统一过滤 PRIVATE 成员，并把模块自身的无前缀 ENTITY 引用限定到当前别名下。"""
    bound: dict[str, ModuleExports] = {}
    for alias, module in external_modules.items():
        alias_key = alias.lower()
        public_entities = {key: entity for key, entity in module.entities.items() if entity.visibility == "PUBLIC"}
        public_entity_keys = set(public_entities)
        entities = {
            key: replace(
                entity,
                fields=[replace(f, type_spec=_qualify_module_type(f.type_spec, alias, public_entity_keys)) for f in entity.fields],
            )
            for key, entity in public_entities.items()
        }
        consts = {
            key: replace(decl, type_spec=_qualify_module_type(decl.type_spec, alias, public_entity_keys))
            for key, decl in module.consts.items()
            if decl.visibility == "PUBLIC"
        }
        subs = {
            key: replace(
                sub,
                params=[replace(p, type_spec=_qualify_module_type(p.type_spec, alias, public_entity_keys)) for p in sub.params],
                return_type=_qualify_module_type(sub.return_type, alias, public_entity_keys),
            )
            for key, sub in module.subs.items()
            if sub.visibility == "PUBLIC"
        }
        bound[alias_key] = ModuleExports(
            module=module.module,
            header_name=module.header_name,
            entities=entities,
            consts=consts,
            subs=subs,
        )
    return bound


def collect_entities(
    program: ast.Program,
    uses: dict[str, str] | None = None,
    external_modules: dict[str, ModuleExports] | None = None,
) -> dict[str, ast.EntityDef]:
    uses = uses or {}
    external_modules = external_modules or {}
    entities: dict[str, ast.EntityDef] = {}
    for entity in program.entities:
        key = entity.name.lower()
        if key in entities:
            raise SonCompileError(f"重复定义 ENTITY: {entity.name}", entity.line_no)
        field_names: set[str] = set()
        for field in entity.fields:
            field_key = field.name.lower()
            if field_key in field_names:
                raise SonCompileError(f"ENTITY 字段重复: {field.name}", field.line_no)
            field_names.add(field_key)
        entities[key] = entity
    for alias, module in external_modules.items():
        for key, entity in module.entities.items():
            if entity.visibility == "PUBLIC":
                entities[f"{alias.lower()}.{key}"] = entity
    for entity in program.entities:
        for field in entity.fields:
            reject_unsupported_type(
                field.type_spec, field.line_no, allow_entity=True, entities=entities, uses=uses, external_modules=external_modules
            )
    return entities


def _find_private_entity_ref(type_spec: ast.TypeSpec, entities: dict[str, ast.EntityDef]) -> str | None:
    if type_spec.name == "ENTITY" and type_spec.subtype and "." not in type_spec.subtype:
        entity = entities.get(type_spec.subtype.lower())
        if entity is not None and entity.visibility != "PUBLIC":
            return entity.name
    if type_spec.inner is not None:
        found = _find_private_entity_ref(type_spec.inner, entities)
        if found is not None:
            return found
    for param in type_spec.params or ():
        found = _find_private_entity_ref(param.type_spec, entities)
        if found is not None:
            return found
    return None


def validate_public_api_types(program: ast.Program, entities: dict[str, ast.EntityDef]) -> None:
    for entity in program.entities:
        if entity.visibility != "PUBLIC":
            continue
        for field in entity.fields:
            priv = _find_private_entity_ref(field.type_spec, entities)
            if priv is not None:
                raise SonCompileError(f"PUBLIC ENTITY {entity.name} 的字段 `{field.name}` 不能公开引用 PRIVATE ENTITY {priv}", field.line_no)
    for decl in program.declarations:
        if decl.mutable or decl.visibility != "PUBLIC":
            continue
        priv = _find_private_entity_ref(decl.type_spec, entities)
        if priv is not None:
            raise SonCompileError(f"PUBLIC CONST {decl.name} 不能公开引用 PRIVATE ENTITY {priv}", decl.line_no)
    for sub in program.subs:
        if sub.visibility != "PUBLIC":
            continue
        priv_ret = _find_private_entity_ref(sub.return_type, entities)
        if priv_ret is not None:
            raise SonCompileError(f"PUBLIC SUB {sub.name} 的返回类型不能公开引用 PRIVATE ENTITY {priv_ret}", sub.line_no)
        for param in sub.params:
            priv_param = _find_private_entity_ref(param.type_spec, entities)
            if priv_param is not None:
                raise SonCompileError(f"PUBLIC SUB {sub.name} 的参数 `{param.name}` 不能公开引用 PRIVATE ENTITY {priv_param}", param.line_no)


def collect_symbols(
    program: ast.Program,
    entities: dict[str, ast.EntityDef],
    uses: dict[str, str],
    external_modules: dict[str, ModuleExports],
    c_funcs: dict[str, ast.CFunctionDecl] | None = None,
) -> dict[str, Symbol]:
    symbols: dict[str, Symbol] = {}
    for decl in program.declarations:
        key = decl.name.lower()
        if key in symbols:
            raise SonCompileError(f"重复声明变量: {decl.name}", decl.line_no)
        reject_use_alias_conflict(decl.name, uses, decl.line_no, decl.type_spec)
        reject_unsupported_type(decl.type_spec, decl.line_no, entities=entities, uses=uses, external_modules=external_modules, allow_entity=True)
        reject_callable_name_conflict(decl.name, decl.type_spec, {sub.name.lower() for sub in program.subs}, decl.line_no)
        symbols[key] = Symbol(decl.name, decl.type_spec, decl.mutable, is_global=True)
        if decl.expr is not None and _contains_sub_ref(decl.expr):
            # 全局初值在 SUB 表建立之前检查，这时 @foo() 还解析不到；与其为它单独排一遍顺序，
            # 不如让用户在 main 里赋值——函数引用本来就是零成本的值。
            raise SonCompileError("全局变量的初值不能是函数引用 @name()；请声明后在 SUB 里赋值", decl.line_no)
        if decl.expr is not None:
            check_expr(decl.expr, symbols, {}, entities, uses, external_modules, {}, {}, c_funcs or {},
                       handle_target=decl.type_spec)
            expr_type = type_of(decl.expr, symbols, {}, entities, uses, external_modules, c_funcs)
            require_store_assignable(decl.type_spec, expr_type, decl.expr, uses)
            traits = resource_traits(decl.type_spec, entities, external_modules)
            if traits.explicit and traits.move_only and not isinstance(decl.expr, ast.CallExpr | ast.NullLiteral):
                raise SonCompileError("独占全局资源不能复制已有拥有者；请在 SUB 内 m= 移动或接管新资源", decl.line_no)
    return symbols


def collect_subs(
    program: ast.Program,
    entities: dict[str, ast.EntityDef],
    uses: dict[str, str],
    external_modules: dict[str, ModuleExports],
) -> dict[str, ast.Subroutine]:
    subs: dict[str, ast.Subroutine] = {}
    for sub in program.subs:
        key = sub.name.lower()
        if key in subs:
            raise SonCompileError(f"重复定义 SUB: {sub.name}", sub.line_no)
        if sub.is_async:
            reject_unsupported_async_result(sub.return_type, sub.line_no, "ASYNC SUB 返回类型")
        reject_unsupported_type(sub.return_type, sub.line_no, allow_void=True, allow_entity=True, entities=entities, uses=uses, external_modules=external_modules)
        seen_params: set[str] = set()
        for param in sub.params:
            key_param = param.name.lower()
            if key_param in seen_params:
                raise SonCompileError(f"重复参数: {param.name}", param.line_no)
            seen_params.add(key_param)
            if sub.is_async and param.by_ref:
                raise SonCompileError("ASYNC SUB 不支持 AS REF 参数（协程帧需独占参数所有权）", param.line_no)
            if param.type_spec.array_size is not None:
                if not sub.is_async:
                    raise SonCompileError("普通同步 SUB 暂不支持定长数组参数；异步按值快照请使用 ASYNC SUB", param.line_no)
                element = replace(param.type_spec, array_size=None)
                if element.name == "PROMISE":
                    raise SonCompileError("ASYNC SUB 暂不支持 PROMISE 数组参数", param.line_no)
                if is_string(element):
                    raise SonCompileError("ASYNC SUB 暂不支持托管数组按值参数（STRING 数组待后续支持）", param.line_no)
            reject_use_alias_conflict(param.name, uses, param.line_no)
            reject_unsupported_type(param.type_spec, param.line_no, allow_entity=True, entities=entities, uses=uses, external_modules=external_modules)
            reject_callable_name_conflict(param.name, param.type_spec, {other.name.lower() for other in program.subs}, param.line_no)
        subs[key] = sub
    return subs


def collect_labels(body: list[ast.Stmt]) -> set[str]:
    labels: set[str] = set()
    for stmt in walk_statements(body):
        if isinstance(stmt, ast.Label):
            key = stmt.name.lower()
            if key in labels:
                raise SonCompileError(f"重复标签: {stmt.name}", stmt.line_no)
            labels.add(key)
    return labels


def reject_end_in_sub(body: list[ast.Stmt]) -> None:
    for stmt in walk_statements(body):
        if isinstance(stmt, ast.End):
            raise SonCompileError("END 只能放在顶层；SUB 内请使用 RETURN", stmt.line_no)


def collect_jump_targets(body: list[ast.Stmt]) -> set[str]:
    """收集 SUB 内被 GOTO / GOSUB 引用到的标签名（小写）。"""
    return {stmt.label.lower() for stmt in walk_statements(body) if isinstance(stmt, ast.Goto | ast.Gosub)}


def has_required_return_path(body: list[ast.Stmt], jump_targets: set[str] | None = None) -> bool:
    if jump_targets is None:
        jump_targets = collect_jump_targets(body)
    for stmt in reversed(body):
        if isinstance(stmt, ast.NoOp):
            continue
        # 被跳转引用的标签是控制流汇合点：GOTO 到这里就会从函数尾部落空，
        # 所以不能像注释/空行那样当作透明跳过，否则 `GOTO ::done / RETURN 1 / ::done`
        # 会被误判成「已返回」，生成没有 return 语句的非 void C 函数。
        if isinstance(stmt, ast.Label):
            if stmt.name.lower() in jump_targets:
                return False
            continue
        # CALLRET 把 callable 的结果当作本 SUB 的返回值交出去，和 RETURN 一样终结路径
        if isinstance(stmt, ast.Return | ast.CallRet):
            return True
        if isinstance(stmt, ast.Scope):
            return has_required_return_path(stmt.body, jump_targets)
        # 带 ELSE 的 IF：当 then、所有 ELSE IF、ELSE 分支都保证返回时，整条 IF 必定返回
        if isinstance(stmt, ast.If) and stmt.else_body:
            if (
                has_required_return_path(stmt.body, jump_targets)
                and all(has_required_return_path(branch.body, jump_targets) for branch in stmt.elifs)
                and has_required_return_path(stmt.else_body, jump_targets)
            ):
                return True
            return False
        return False
    return False


def _reject_await_here(is_async: bool, in_try: bool, line_no: int) -> None:
    if not is_async:
        raise SonCompileError("AWAIT 只能在 ASYNC SUB 内使用；同步取值请用 SYNC", line_no)
    if in_try:
        raise SonCompileError("AWAIT 暂不支持出现在 TRY 块内（协程挂起会破坏异常栈）", line_no)


def check_await_placement(body: list[ast.Stmt], is_async: bool, in_try: bool = False) -> None:
    """AWAIT 的位置约束：只能在 ASYNC SUB 内、且不能落在 TRY 块体内。

    AWAIT / SYNC 经解析后只可能出现在 Assign 右侧或独立 AwaitStmt（表达式中间已被
    expr_parser 拦死），所以这里只需扫这两处 + 递归复合语句，不必深挖任意表达式树。
    SYNC 是同步阻塞驱动、不挂起当前帧，因此不受这两条约束。
    """
    for stmt in body:
        if isinstance(stmt, ast.Assign) and isinstance(stmt.expr, ast.AwaitExpr):
            _reject_await_here(is_async, in_try, stmt.line_no)
        elif isinstance(stmt, ast.AwaitStmt) and isinstance(stmt.expr, ast.AwaitExpr):
            _reject_await_here(is_async, in_try, stmt.line_no)
        for nested in _child_bodies(stmt):
            check_await_placement(nested, is_async, in_try or isinstance(stmt, ast.TryCatch))


def check_return(
    stmt: ast.Stmt,
    return_type: ast.TypeSpec,
    symbols: dict[str, Symbol],
    subs: dict[str, ast.Subroutine],
    entities: dict[str, ast.EntityDef],
    uses: dict[str, str],
    external_modules: dict[str, ModuleExports],
    c_headers: dict[str, ast.UseCHeader],
    c_libs: dict[str, ast.UseLibrary],
    c_funcs: dict[str, ast.CFunctionDecl],
) -> None:
    # 块体按 check_stmt 的口径开子作用域并沿途登记 DIM：否则 IF / FOR 里 `DIM t … RETURN t` 会在这儿
    # 撞上「变量未声明」——恰恰是最常见的「算完就返回」写法。
    def check_body(body: list[ast.Stmt], scope: dict[str, Symbol]) -> None:
        scope = scope.copy()
        for inner in body:
            if isinstance(inner, ast.LocalDeclaration):
                scope[inner.name.lower()] = Symbol(inner.name, inner.type_spec, inner.mutable)
                continue
            if isinstance(inner, ast.NewSub):
                source_type = type_of(inner.source, scope, subs, entities, uses, external_modules, c_funcs)
                scope[inner.name.lower()] = Symbol(inner.name, sub_signature(source_type), True)
                continue
            check_return(inner, return_type, scope, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)

    if isinstance(stmt, ast.If):
        check_body(stmt.body, symbols)
        for branch in stmt.elifs:
            check_body(branch.body, symbols)
        check_body(stmt.else_body, symbols)
        return
    if isinstance(stmt, ast.Scope | ast.ForLoop | ast.WhileLoop):
        check_body(stmt.body, symbols)
        return
    if isinstance(stmt, ast.TryCatch):
        # CATCH 体里的 RETURN 同样要按 SUB 的返回类型校验，
        # 别名符号按 check_stmt 的口径注入，保证 `RETURN e` 能解析到 ERROR 类型。
        for branch in stmt.catches:
            branch_symbols = symbols.copy()
            branch_symbols[branch.alias.lower()] = Symbol(branch.alias, ast.TypeSpec("ERROR"), False)
            check_body(branch.body, branch_symbols)
        return
    if isinstance(stmt, ast.CallRet):
        callee = callable_symbol_type(stmt.name, symbols, entities, stmt.line_no)
        # VOID SUB 的 CALLRET 只是「调用后结束」，callee 有返回值也照样丢弃
        if callee is None or return_type.name == "VOID":
            return
        callee_ret = sub_signature(callee).inner or VOID
        if callee_ret.name == "VOID":
            raise SonCompileError(
                f"非 VOID SUB 里 CALLRET 的结果就是本 SUB 的返回值，{stmt.name} 却不返回值（{describe_type(callee)}）",
                stmt.line_no,
            )
        require_assignable(return_type, callee_ret, stmt.line_no)
        return
    if not isinstance(stmt, ast.Return):
        return
    if return_type.name == "VOID" and stmt.expr is not None:
        raise SonCompileError("VOID SUB 不能 RETURN 值", stmt.line_no)
    if return_type.name != "VOID" and stmt.expr is None:
        raise SonCompileError("非 VOID SUB 必须 RETURN 一个值", stmt.line_no)
    if stmt.expr is not None:
        check_expr(stmt.expr, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs,
                   handle_target=return_type)
        expr_type = type_of(stmt.expr, symbols, subs, entities, uses, external_modules, c_funcs)
        require_store_assignable(return_type, expr_type, stmt.expr, uses)


def check_stmt(
    stmt: ast.Stmt,
    symbols: dict[str, Symbol],
    subs: dict[str, ast.Subroutine],
    entities: dict[str, ast.EntityDef],
    uses: dict[str, str],
    external_modules: dict[str, ModuleExports],
    labels: set[str],
    c_headers: dict[str, ast.UseCHeader],
    c_libs: dict[str, ast.UseLibrary],
    c_funcs: dict[str, ast.CFunctionDecl],
) -> None:
    if isinstance(stmt, ast.LocalDeclaration):
        key = stmt.name.lower()
        if key in symbols:
            raise SonCompileError(f"重复声明变量: {stmt.name}", stmt.line_no)
        reject_use_alias_conflict(stmt.name, uses, stmt.line_no)
        reject_unsupported_type(stmt.type_spec, stmt.line_no, entities=entities, uses=uses, external_modules=external_modules, allow_entity=True)
        reject_callable_name_conflict(stmt.name, stmt.type_spec, set(subs), stmt.line_no)
        symbols[key] = Symbol(stmt.name, stmt.type_spec, stmt.mutable)
        if stmt.expr is not None:
            check_expr(stmt.expr, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs,
                       handle_target=stmt.type_spec)
            expr_type = type_of(stmt.expr, symbols, subs, entities, uses, external_modules, c_funcs)
            require_store_assignable(stmt.type_spec, expr_type, stmt.expr, uses)
    elif isinstance(stmt, ast.Assign):
        if isinstance(stmt.target, ast.VarRef):
            symbol = resolve_symbol_path(stmt.target.name, symbols, entities, stmt.line_no)
            if not symbol.mutable:
                raise SonCompileError(f"不能给 CONST 赋值: {stmt.target.name}", stmt.line_no)
            target_type = symbol.type_spec
        elif isinstance(stmt.target, ast.Deref):
            check_expr(stmt.target.expr, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
            ptr_type = type_of(stmt.target.expr, symbols, subs, entities, uses, external_modules, c_funcs)
            if not is_ptr(ptr_type):
                raise SonCompileError("^ 只能用于指针类型", stmt.line_no)
            target_type = ptr_type.inner if ptr_type.inner is not None else ast.TypeSpec("NUM", "LONG")
        elif isinstance(stmt.target, ast.Index):
            check_expr(stmt.target, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
            target_type = type_of(stmt.target, symbols, subs, entities, uses, external_modules, c_funcs)
        else:
            raise SonCompileError("赋值目标必须是变量、数组元素或 ^指针", stmt.line_no)
        borrow_signature = container_borrow_signature(stmt.expr, symbols, entities, uses) if stmt.mode == "borrow" else None
        if borrow_signature is not None and isinstance(stmt.expr, ast.CallExpr):
            check_managed_container_call(
                stmt.expr, borrow_signature, symbols, subs, entities, uses,
                external_modules, c_headers, c_libs, c_funcs, borrow_target=target_type,
            )
            return
        check_expr(stmt.expr, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs,
                   handle_target=target_type if stmt.mode == "copy" else None)
        if stmt.mode != "copy" and (is_sub_ptr(target_type) or isinstance(stmt.expr, ast.SubRef)):
            # 函数引用是只读的值：借用和复制没有区别，所以 f= 退化成普通赋值检查；
            # 它不拥有函数代码，没有可以转交的东西，m= 无从谈起。
            if stmt.mode == "move":
                raise SonCompileError("函数引用不持有函数代码的所有权，没有可转移的东西，不能 m= 移动；复制或借用请用 = / f=", stmt.line_no)
        elif stmt.mode != "copy":
            # f=/m= 要求两侧严格同型且是托管类型，这些连同所有权状态一起由 ownership 预检负责；
            # 这里只保留上面那几条对所有赋值都成立的检查（CONST、变量存在性）。
            return
        expr_type = type_of(stmt.expr, symbols, subs, entities, uses, external_modules, c_funcs)
        require_store_assignable(target_type, expr_type, stmt.expr, uses)
    elif isinstance(stmt, ast.Print):
        if stmt.expr is not None:
            check_expr(stmt.expr, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
            reject_printing_callable(type_of(stmt.expr, symbols, subs, entities, uses, external_modules, c_funcs), stmt.line_no)
    elif isinstance(stmt, ast.Input):
        symbol = require_symbol(stmt.target, symbols, stmt.line_no)
        if not symbol.mutable:
            raise SonCompileError(f"IO.INPUT 目标必须是 VAR: {stmt.target}", stmt.line_no)
        if not is_io_input_allowed(stmt, uses):
            raise SonCompileError("IO.INPUT 必须通过 `USE SYS.IO AS <别名>` 注册的别名调用", stmt.line_no)
        if symbol.type_spec.array_size is not None or not (is_string(symbol.type_spec) or is_numeric(symbol.type_spec)):
            raise SonCompileError("IO.INPUT 的目标必须是 STRING 或 NUM 标量", stmt.line_no)
        check_expr(stmt.prompt, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
        if not is_string(type_of(stmt.prompt, symbols, subs, entities, uses, external_modules, c_funcs)):
            raise SonCompileError("IO.INPUT 的提示文本必须是 STRING", stmt.line_no)
    elif isinstance(stmt, ast.Call):
        sub = subs.get(stmt.name.lower()) or resolve_external_sub(stmt.name, uses, external_modules)
        c_func = resolve_c_func(stmt.name, c_funcs)
        if sub is None and c_func is None:
            instance_name = subs.instance.name if isinstance(subs, FunctionTable) else "<main>"
            callee = callable_binding(stmt.name, symbols, entities, stmt.line_no, instance_name)
            if callee is None:
                raise SonCompileError(f"未知 SUB 或 C 函数: {stmt.name}", stmt.line_no)
            signature = callee.signature
            if (signature.inner or VOID).name != "VOID":
                raise SonCompileError("带返回值的 callable 必须通过 `x = CALL name(...)` 使用", stmt.line_no)
            check_call_args(stmt.name, stmt.args, signature, symbols, subs, entities, uses, external_modules, stmt.line_no, c_headers, c_libs, c_funcs)
            return
        target = sub if sub is not None else c_func
        if sub is not None and sub.is_async:
            raise SonCompileError("ASYNC SUB 不能用独立 CALL 调用；请用 `AWAIT`、`SYNC` 或 `p = CALL ...`", stmt.line_no)
        if sub is not None and target.return_type.name != "VOID":
            raise SonCompileError("带返回值的 SUB 必须通过 `x = CALL name(...)` 使用", stmt.line_no)
        check_call_args(stmt.name, stmt.args, target, symbols, subs, entities, uses, external_modules, stmt.line_no, c_headers, c_libs, c_funcs)
    elif isinstance(stmt, ast.TryCatch):
        trap = require_symbol(stmt.traceback_var, symbols, stmt.line_no)
        if not is_error(trap.type_spec):
            raise SonCompileError("TRACEBACK 目标必须是 ERROR 变量", stmt.line_no)
        sub = subs.get(stmt.call_name.lower()) or resolve_external_sub(stmt.call_name, uses, external_modules)
        if sub is None and callable_symbol_type(stmt.call_name, symbols, entities, stmt.line_no) is not None:
            raise SonCompileError(f"TRY CALL 暂不支持经 callable / 函数引用调用: {stmt.call_name}；请包一层具名 SUB", stmt.line_no)
        if sub is None:
            raise SonCompileError(f"未知 SUB: {stmt.call_name}", stmt.line_no)
        if sub.is_async:
            raise SonCompileError("TRY CALL 不能作用于 ASYNC SUB", stmt.line_no)
        check_call_args(stmt.call_name, stmt.args, sub,
                        symbols, subs, entities, uses, external_modules, stmt.line_no, c_headers, c_libs, c_funcs)
        for branch in stmt.catches:
            branch_symbols = symbols.copy()
            branch_symbols[branch.alias.lower()] = Symbol(branch.alias, ast.TypeSpec("ERROR"), False)
            for inner in branch.body:
                check_stmt(inner, branch_symbols, subs, entities, uses, external_modules, labels, c_headers, c_libs, c_funcs)
    elif isinstance(stmt, ast.ThrowNew):
        check_expr(stmt.message, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
        if not is_string(type_of(stmt.message, symbols, subs, entities, uses, external_modules, c_funcs)):
            raise SonCompileError("THROW NEW 的错误消息必须是 STRING", stmt.line_no)
    elif isinstance(stmt, ast.ThrowVar):
        symbol = require_symbol(stmt.name, symbols, stmt.line_no)
        if not is_error(symbol.type_spec):
            raise SonCompileError("THROW 只能抛出 ERROR 变量", stmt.line_no)
    elif isinstance(stmt, ast.Scope):
        block_scope = symbols.copy()
        for inner in stmt.body:
            check_stmt(inner, block_scope,
                       subs, entities, uses, external_modules, labels, c_headers, c_libs, c_funcs)
    elif isinstance(stmt, ast.If):
        check_expr(stmt.condition, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
        # 每个分支一份子作用域：codegen 把块内 DIM 发射在 C 的 `{ }` 里，
        # 语义侧必须同样隔离，否则块内声明块外可见（生成的 C 编译不过），
        # 而 THEN/ELSE 各自声明同名变量又会被误判成重复声明。
        then_scope = symbols.copy()
        for inner in stmt.body:
            check_stmt(inner, then_scope, subs, entities, uses, external_modules, labels, c_headers, c_libs, c_funcs)
        for branch in stmt.elifs:
            check_expr(branch.condition, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
            branch_scope = symbols.copy()
            for inner in branch.body:
                check_stmt(inner, branch_scope, subs, entities, uses, external_modules, labels, c_headers, c_libs, c_funcs)
        else_scope = symbols.copy()
        for inner in stmt.else_body:
            check_stmt(inner, else_scope, subs, entities, uses, external_modules, labels, c_headers, c_libs, c_funcs)
    elif isinstance(stmt, ast.ForLoop):
        loop_var = require_symbol(stmt.var, symbols, stmt.line_no)
        if not loop_var.mutable:
            raise SonCompileError(f"FOR 循环变量必须是 VAR: {stmt.var}", stmt.line_no)
        if not is_numeric(loop_var.type_spec):
            raise SonCompileError(f"FOR 循环变量必须是数值类型: {stmt.var}", stmt.line_no)
        for bound, label in ((stmt.start, "起始"), (stmt.end, "结束")):
            check_expr(bound, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
            if not is_numeric(type_of(bound, symbols, subs, entities, uses, external_modules, c_funcs)):
                raise SonCompileError(f"FOR 的{label}值必须是数值", stmt.line_no)
        if stmt.step is not None:
            check_expr(stmt.step, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
            if not is_numeric(type_of(stmt.step, symbols, subs, entities, uses, external_modules, c_funcs)):
                raise SonCompileError("FOR 的步长必须是数值", stmt.line_no)
        loop_scope = symbols.copy()
        for inner in stmt.body:
            check_stmt(inner, loop_scope, subs, entities, uses, external_modules, labels, c_headers, c_libs, c_funcs)
    elif isinstance(stmt, ast.WhileLoop):
        check_expr(stmt.condition, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
        while_scope = symbols.copy()
        for inner in stmt.body:
            check_stmt(inner, while_scope, subs, entities, uses, external_modules, labels, c_headers, c_libs, c_funcs)
    elif isinstance(stmt, ast.Goto):
        if labels and stmt.label.lower() not in labels:
            raise SonCompileError(f"未知标签: {stmt.label}", stmt.line_no)
    elif isinstance(stmt, ast.Gosub):
        if labels and stmt.label.lower() not in labels:
            raise SonCompileError(f"未知标签: {stmt.label}", stmt.line_no)
    elif isinstance(stmt, ast.AwaitStmt):
        check_expr(stmt.expr, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
    elif isinstance(stmt, ast.NewSub):
        key = stmt.name.lower()
        if key in symbols:
            raise SonCompileError(f"重复声明变量: {stmt.name}", stmt.line_no)
        reject_use_alias_conflict(stmt.name, uses, stmt.line_no)
        check_expr(stmt.source, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
        source_type = type_of(stmt.source, symbols, subs, entities, uses, external_modules, c_funcs)
        if not is_sub_ptr(source_type):
            raise SonCompileError(
                f"NEW SUB 的来源必须是函数引用（PTR TO SUB，比如 @foo()），实际是 {describe_type(source_type)}",
                stmt.line_no,
            )
        signature = sub_signature(source_type)
        reject_callable_name_conflict(stmt.name, signature, set(subs), stmt.line_no)
        symbols[key] = Symbol(stmt.name, signature, True)
    elif isinstance(stmt, ast.CallRet):
        callee = callable_symbol_type(stmt.name, symbols, entities, stmt.line_no)
        if callee is None:
            if subs.get(stmt.name.lower()) or resolve_external_sub(stmt.name, uses, external_modules) or resolve_c_func(stmt.name, c_funcs):
                raise SonCompileError(
                    f"CALLRET 的目标必须是 callable 实体或函数引用变量；具名 SUB {stmt.name} 请直接 CALL 后 RETURN",
                    stmt.line_no,
                )
            raise SonCompileError(f"CALLRET 的目标必须是 callable 实体或函数引用变量: {stmt.name}", stmt.line_no)
        check_call_args(stmt.name, stmt.args, sub_signature(callee), symbols, subs, entities, uses, external_modules, stmt.line_no, c_headers, c_libs, c_funcs)


def _contains_sub_ref(value: object) -> bool:
    if isinstance(value, ast.SubRef):
        return True
    if isinstance(value, ast.Expr):
        return any(_contains_sub_ref(getattr(value, name)) for name in vars(value) if name != "line_no")
    if isinstance(value, list):
        return any(_contains_sub_ref(item) for item in value)
    return False


def _ffi_rejects_callable(type_spec: ast.TypeSpec) -> bool:
    if is_sub_type(type_spec):
        return True
    if is_sub_ptr(type_spec):
        signature = sub_signature(type_spec)
        return any(_ffi_rejects_callable(param.type_spec) for param in signature.params or ()) or _ffi_rejects_callable(signature.inner or VOID)
    return type_spec.inner is not None and _ffi_rejects_callable(type_spec.inner)


# 表达式里 `name(args)` 先按内置函数、C 函数、SUB 查，最后才轮到 callable 变量。和它们重名的
# callable 永远调不到，与其默默遮蔽，不如声明时就拦下。
_CALL_BUILTINS = {"number", "string", "deriv", "simplify", "subst", "eval"}


def reject_callable_name_conflict(name: str, type_spec: ast.TypeSpec, sub_names: set[str], line_no: int) -> None:
    if not is_callable_value(type_spec):
        return
    key = name.lower()
    if key in sub_names:
        raise SonCompileError(f"callable / 函数引用变量不能与 SUB 同名: {name}（调用时 SUB 优先，这个变量永远调不到）", line_no)
    if key in _CALL_BUILTINS:
        raise SonCompileError(f"callable / 函数引用变量不能与内置函数同名: {name}", line_no)


def reject_printing_callable(type_spec: ast.TypeSpec, line_no: int) -> None:
    if is_callable_value(type_spec):
        raise SonCompileError("函数引用 / callable 不能打印或转成 STRING；要判断是否为空请用 `= NULL`", line_no)


def _gosub_in(body: list[ast.Stmt]) -> bool:
    for stmt in body:
        if isinstance(stmt, ast.Gosub):
            return True
        if any(_gosub_in(inner) for inner in _child_bodies(stmt)):
            return True
    return False


def check_callable_flow(sub: ast.Subroutine) -> None:
    """NEW SUB / CALLRET 的结构约束，和 check_await_placement 一样是纯语法层的扫描。

    - CALLRET 终结控制流，同块里它后面的语句不可达（遇到标签为止：标签可能被 GOTO 跳进来）；
    - ASYNC SUB 的局部变量要搬进协程帧，NEW SUB 的块尾释放、CALLRET 的提前返回都还没接进状态机；
    - 含 GOSUB 的 SUB 里 RETURN 还兼任「回到 GOSUB 调用点」，CALLRET 算哪种说不清，先不让用。
    """
    has_gosub = _gosub_in(sub.body)

    def walk(body: list[ast.Stmt]) -> None:
        terminated_at: int | None = None
        for stmt in body:
            if isinstance(stmt, ast.Label):
                terminated_at = None
            elif terminated_at is not None and not isinstance(stmt, ast.NoOp):
                raise SonCompileError(f"CALLRET 之后的代码不可达（CALLRET 在第 {terminated_at} 行）", stmt.line_no)
            if isinstance(stmt, ast.NewSub) and sub.is_async:
                raise SonCompileError("ASYNC SUB 里暂不支持 NEW SUB（callable 的块尾释放还没接进协程状态机）", stmt.line_no)
            if isinstance(stmt, ast.CallRet):
                if sub.is_async:
                    raise SonCompileError("ASYNC SUB 里暂不支持 CALLRET", stmt.line_no)
                if has_gosub:
                    raise SonCompileError("含 GOSUB 的 SUB 里不能使用 CALLRET（RETURN 在这里还兼任 GOSUB 返回，CALLRET 的出口含义不明确）", stmt.line_no)
                terminated_at = stmt.line_no
            for inner in _child_bodies(stmt):
                walk(inner)

    walk(sub.body)


def check_expr(
    expr: ast.Expr,
    symbols: dict[str, Symbol],
    subs: dict[str, ast.Subroutine],
    entities: dict[str, ast.EntityDef],
    uses: dict[str, str],
    external_modules: dict[str, ModuleExports],
    c_headers: dict[str, ast.UseCHeader],
    c_libs: dict[str, ast.UseLibrary],
    c_funcs: dict[str, ast.CFunctionDecl],
    *,
    handle_target: ast.TypeSpec | None = None,
) -> None:
    if isinstance(expr, ast.VarRef):
        if resolve_builtin_const(expr.name, uses) is not None:
            return
        if resolve_external_const(expr.name, uses, external_modules) is not None:
            return
        resolve_symbol_path(expr.name, symbols, entities, expr.line_no)
    elif isinstance(expr, ast.Unary):
        check_expr(expr.expr, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
        operand = type_of(expr.expr, symbols, subs, entities, uses, external_modules, c_funcs)
        if expr.op == "BNOT":
            if operand not in (LONG, BOOL):
                raise SonCompileError("BNOT 只能用于整数", expr.line_no)
        elif expr.op in {"-", "+"}:
            # 以前这里对 - / + 完全不看类型，`-"abc"` 会原样译成 C 的 -(char*)，
            # 用户拿到的是 C 编译器的报错而不是 SA 诊断。
            if not (is_numeric(operand) or is_bool(operand) or is_symbol(operand)):
                raise SonCompileError(f"一元 {expr.op} 只能用于数值、BOOL 或 SYMBOL，实际是 {describe_type(operand)}", expr.line_no)
        elif expr.op == "NOT":
            # NOT 直译成 C 的 `!`，对 STRING 只判指针非空，跟 `IF s` 走的
            # 「非空串」口径对不上（`IF NOT s` 恒为假）。静默给错答案不如直接拒绝。
            if not (is_numeric(operand) or is_bool(operand) or is_ptr(operand) or is_cptr(operand) or is_handle(operand)):
                raise SonCompileError(f"NOT 只能用于 BOOL、数值或指针/句柄，实际是 {describe_type(operand)}", expr.line_no)
    elif isinstance(expr, ast.Deref):
        check_expr(expr.expr, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
        ptr_type = type_of(expr.expr, symbols, subs, entities, uses, external_modules, c_funcs)
        if not is_ptr(ptr_type):
            raise SonCompileError("^ 只能用于指针类型", expr.line_no)
    elif isinstance(expr, ast.AddressOf):
        if isinstance(expr.expr, ast.VarRef) and expr.expr.name.split(".")[0].lower() not in symbols and (
            expr.expr.name.lower() in subs or resolve_external_sub(expr.expr.name, uses, external_modules) is not None
        ):
            raise SonCompileError(f"`@{expr.expr.name}` 是取变量地址；要取函数引用请写 `@{expr.expr.name}()`", expr.line_no)
        check_expr(expr.expr, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
        if not isinstance(expr.expr, ast.VarRef):
            raise SonCompileError("@ 只能用于变量", expr.line_no)
        reject_address_of_constant(expr.expr.name, symbols, uses, external_modules, expr.line_no)
        if has_explicit_resources(type_of(expr.expr, symbols, subs, entities, uses, external_modules, c_funcs), entities, external_modules):
            raise SonCompileError("不能对托管资源取裸地址；受检操作请使用 AS REF 参数", expr.line_no)
        type_of(expr, symbols, subs, entities, uses, external_modules, c_funcs)
    elif isinstance(expr, ast.SubRef):
        ref_type = type_of(expr, symbols, subs, entities, uses, external_modules, c_funcs)
        c_func = resolve_c_func(expr.name, c_funcs)
        ret = sub_signature(ref_type).inner or VOID
        # @cfunc() 就是 C 函数的裸地址。经函数引用调用时按 SA 的约定，托管类型的返回值归调用方
        # 并在语句尾释放；C 函数返回的串是谁的没人说得清，按 SA 约定去 free 就可能释放静态内存。
        if c_func is not None and (subs.get(expr.name.lower()) is None) and is_managed_type(ret, entities, external_modules):
            raise SonCompileError(
                f"不能对返回 {describe_type(ret)} 的 C 函数取函数引用: {expr.name}（C 返回值的所有权不归 SA 管）",
                expr.line_no,
            )
    elif isinstance(expr, ast.Cast):
        check_expr(expr.expr, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
        source_type = type_of(expr.expr, symbols, subs, entities, uses, external_modules, c_funcs)
        if any(has_explicit_resources(kind, entities, external_modules) for kind in (source_type, expr.type_spec)):
            raise SonCompileError("CAST 不能创建或剥离托管资源的所有权", expr.line_no)
        reject_unsupported_type(expr.type_spec, expr.line_no, allow_entity=True, entities=entities, uses=uses, external_modules=external_modules)
    elif isinstance(expr, ast.NewContainer):
        reject_unsupported_type(expr.type_spec, expr.line_no, allow_entity=True, entities=entities, uses=uses, external_modules=external_modules)
    elif isinstance(expr, ast.Index):
        check_expr(expr.base, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
        base_type = type_of(expr.base, symbols, subs, entities, uses, external_modules, c_funcs)
        if base_type.array_size is None:
            raise SonCompileError("下标访问只能用于数组", expr.line_no)
        check_expr(expr.index, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
        index_type = type_of(expr.index, symbols, subs, entities, uses, external_modules, c_funcs)
        if not is_numeric(index_type) and not is_bool(index_type):
            raise SonCompileError("数组下标必须是整数", expr.line_no)
        # 常量下标在编译期就能判定越界，否则生成的是裸 sa_xs[5]，运行期静默踩内存
        const_index = const_int_value(expr.index)
        if const_index is not None and not (0 <= const_index < base_type.array_size):
            raise SonCompileError(
                f"数组下标越界: {const_index} 超出长度 {base_type.array_size} 的合法范围 0..{base_type.array_size - 1}",
                expr.line_no,
            )
    elif isinstance(expr, ast.Binary):
        check_expr(expr.left, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
        check_expr(expr.right, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
        validate_binary(expr, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
    elif isinstance(expr, ast.FString):
        for part in expr.parts:
            if isinstance(part, ast.Expr):
                check_expr(part, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
                reject_printing_callable(type_of(part, symbols, subs, entities, uses, external_modules, c_funcs), part.line_no)
    elif isinstance(expr, ast.AwaitExpr | ast.SyncExpr):
        check_expr(expr.operand, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
        keyword = "AWAIT" if isinstance(expr, ast.AwaitExpr) else "SYNC"
        # 合法 operand 有三类：用户 ASYNC SUB 调用、返回 PROMISE 的内置调用（SYS.NET 的
        # *_ASYNC）、以及已持有 PROMISE 的变量。前者靠 subs 直接认，后两者统一落到「type_of
        # 是不是 PROMISE」——net async 调用的返回类型正是 PROMISE OF X，天然被接住。
        callee = None
        if isinstance(expr.operand, ast.CallExpr):
            callee = subs.get(expr.operand.name.lower())
        if callee is not None and callee.is_async:
            pass
        else:
            operand_type = type_of(expr.operand, symbols, subs, entities, uses, external_modules, c_funcs)
            if not is_promise(operand_type):
                raise SonCompileError(f"{keyword} 只能作用于 ASYNC SUB 的调用或 PROMISE 值", expr.line_no)
    elif isinstance(expr, ast.CallExpr):
        sub = subs.get(expr.name.lower()) or resolve_external_sub(expr.name, uses, external_modules)
        c_func = resolve_c_func(expr.name, c_funcs)
        string_fn = resolve_string_function(expr.name, uses)
        net_fn = resolve_net_function(expr.name, uses)
        file_fn = resolve_file_function(expr.name, uses)
        desktop_fn = resolve_desktop_function(expr.name, uses)
        binary_fn = resolve_binary_function(expr.name, uses)
        list_fn = resolve_list_function(expr.name, uses)
        map_fn = resolve_map_function(expr.name, uses)
        container_fn = resolve_managed_container_function(expr, uses, symbols, entities)
        gui_fn = resolve_gui_function(expr.name, uses)
        draw_fn = resolve_draw_function(expr.name, uses)
        if is_math_function(expr.name, "SQRT", uses):
            if len(expr.args) != 1:
                raise SonCompileError("SQRT() 需要 1 个参数", expr.line_no)
            arg = expr.args[0]
            check_expr(arg, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
            arg_type = type_of(arg, symbols, subs, entities, uses, external_modules, c_funcs)
            if not is_numeric(arg_type) or arg_type.array_size is not None:
                raise SonCompileError("SQRT() 参数必须是 NUM 标量", arg.line_no)
            return
        if is_math_function(expr.name, "POW", uses):
            if len(expr.args) != 2:
                raise SonCompileError("POW() 需要 2 个参数", expr.line_no)
            for arg in expr.args:
                check_expr(arg, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
                arg_type = type_of(arg, symbols, subs, entities, uses, external_modules, c_funcs)
                if arg_type.array_size is not None or not (is_numeric(arg_type) or is_symbol(arg_type)):
                    raise SonCompileError("POW() 参数必须是数值或 SYMBOL 标量", arg.line_no)
            return
        elif expr.name.upper() in {"DERIV", "SIMPLIFY", "SUBST", "EVAL"}:
            check_symbol_algebra_call(expr, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
            return
        elif string_fn is not None:
            params, _ret = string_fn
            if len(expr.args) != len(params):
                raise SonCompileError(f"{expr.name} 需要 {len(params)} 个参数，实际给了 {len(expr.args)} 个", expr.line_no)
            for arg, param_type in zip(expr.args, params):
                check_expr(arg, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
                arg_type = type_of(arg, symbols, subs, entities, uses, external_modules, c_funcs)
                require_assignable(param_type, arg_type, arg.line_no)
            return
        elif container_fn is not None:
            check_managed_container_call(expr, container_fn,
                                         symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
            return
        elif builtin := net_fn or file_fn or desktop_fn or binary_fn or list_fn or map_fn or gui_fn or draw_fn:
            params, ret = builtin
            if len(expr.args) != len(params):
                raise SonCompileError(f"{expr.name} 需要 {len(params)} 个参数，实际给了 {len(expr.args)} 个", expr.line_no)
            effect = builtin_effect(expr.name, uses)
            if is_handle(ret) and (
                (effect is not None and effect.fresh_handle is not None) or list_fn is not None or map_fn is not None
            ):
                if handle_target is None or not same_handle_kind(replace(handle_target, managed=False), ret):
                    raise SonCompileError(
                        f"{expr.name} 返回的新句柄必须先赋给 {describe_type(ret)} 变量，或从对应类型的 SUB 直接 RETURN",
                        expr.line_no,
                    )
            for index, (arg, param_type) in enumerate(zip(expr.args, params)):
                check_expr(arg, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
                arg_type = type_of(arg, symbols, subs, entities, uses, external_modules, c_funcs)
                if is_managed_resource(arg_type) and effect is not None and index < len(effect.arguments) and same_handle_kind(param_type, replace(arg_type, managed=False)):
                    if not isinstance(arg, ast.VarRef):
                        raise SonCompileError("托管资源操作需要变量或字段；请先接管返回值", arg.line_no)
                    continue
                require_assignable(param_type, arg_type, arg.line_no)
            return
        elif expr.name.upper() in {"NUMBER", "STRING"}:
            # 这两个内置转换以前完全不校验：codegen 会无条件发 sa_number(arg)，
            # 而 runtime 签名是 sa_number(const char*)，传数值等于把整数当地址解引用。
            builtin = expr.name.upper()
            if len(expr.args) != 1:
                raise SonCompileError(f"{builtin}() 需要 1 个参数，实际给了 {len(expr.args)} 个", expr.line_no)
            arg = expr.args[0]
            check_expr(arg, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
            arg_type = type_of(arg, symbols, subs, entities, uses, external_modules, c_funcs)
            if builtin == "NUMBER":
                if not is_string(arg_type):
                    raise SonCompileError("NUMBER() 的参数必须是 STRING", arg.line_no)
            elif is_callable_value(arg_type):
                reject_printing_callable(arg_type, arg.line_no)
            elif not (
                is_string(arg_type)
                or is_numeric(arg_type)
                or is_bool(arg_type)
                or is_error(arg_type)
                or is_symbol(arg_type)
                or is_handle(arg_type)
                or is_ptr(arg_type)
                or is_cptr(arg_type)
            ):
                raise SonCompileError(f"STRING() 不支持这个类型的参数: {arg_type.name}", arg.line_no)
            return
        elif sub is None and c_func is None:
            callee = callable_symbol_type(expr.name, symbols, entities, expr.line_no)
            if callee is None:
                raise SonCompileError(f"未知内置函数或 SUB: {expr.name}", expr.line_no)
            signature = sub_signature(callee)
            if (signature.inner or VOID).name == "VOID":
                raise SonCompileError(f"不返回值的 callable 不能作为表达式使用: {expr.name}", expr.line_no)
            check_call_args(expr.name, expr.args, signature, symbols, subs, entities, uses, external_modules, expr.line_no, c_headers, c_libs, c_funcs)
            return
        target = sub if sub is not None else c_func
        if target is not None:
            # ASYNC SUB 即使返回 VOID，其调用也产出 PROMISE（非 void 值），可作表达式
            if target.return_type.name == "VOID" and not (sub is not None and sub.is_async):
                raise SonCompileError("VOID SUB 或 C 函数不能作为表达式使用", expr.line_no)
            check_call_args(expr.name, expr.args, target, symbols, subs, entities, uses, external_modules, expr.line_no, c_headers, c_libs, c_funcs)
        for arg in expr.args:
            check_expr(arg, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)


def reject_address_of_constant(
    name: str,
    symbols: dict[str, Symbol],
    uses: dict[str, str],
    external_modules: dict[str, ModuleExports],
    line_no: int,
) -> None:
    """枚举成员和模块常量没有存储位置，不能取址。

    codegen 把它们发射成整数/浮点字面量（`&0` 不是合法 C），而 AddressOf 分支
    是拿点名的根名直接查符号表取址，根名压根不存在，用户看到的是 Python KeyError。
    """
    if resolve_builtin_const(name, uses) is not None or resolve_external_const(name, uses, external_modules) is not None:
        raise SonCompileError(f"不能对模块常量取地址: {name}；请先赋给变量再取址", line_no)
    # 枚举成员是唯一以完整点名注入符号表的东西（见 inject_enum_symbols），
    # 实体字段路径只有根名在表里，所以这条判定不会误伤 `@obj.field`。
    if "." in name and name.lower() in symbols:
        raise SonCompileError(f"不能对枚举成员取地址: {name}；请先赋给变量再取址", line_no)


def reject_use_alias_conflict(name: str, uses: dict[str, str], line_no: int, type_spec: ast.TypeSpec | None = None) -> None:
    """变量/参数名撞上 USE 别名，且该变量能写成 `名字.成员` 时报错。

    VarRef 的解析顺序是「先模块常量、后符号表」，重名时 `m.e` 会被静默解析成
    SYS.MATH 的 E 而不是实体字段，程序照常编译却算错结果。调整解析优先级会牵动
    codegen 和外部模块，在声明处把重名封死是代价最小的封口方式。

    只有 ENTITY 才有字段访问语法，也只有它会和 `别名.成员` 撞车；STRING、NUM 这些
    标量重名不产生歧义（`DIM s AS STRING` + `USE SYS.STRING AS S` 是合法且常见的写法）。
    """
    module = uses.get(name.lower())
    # SYS.LINT 的「别名」其实是 lint 选项名，不参与 alias.member 解析，不算冲突
    if module is None or module == "SYS.LINT":
        return
    if type_spec is not None and type_spec.name != "ENTITY":
        return
    raise SonCompileError(f"变量名与 USE 别名冲突: {name}（该别名已绑定 {module}）", line_no)


def const_int_value(expr: ast.Expr) -> int | None:
    """能在编译期定值的整数字面量（含十六进制、下划线分隔和一元正负号），否则返回 None。"""
    if isinstance(expr, ast.Unary) and expr.op in {"-", "+"}:
        inner = const_int_value(expr.expr)
        if inner is None:
            return None
        return -inner if expr.op == "-" else inner
    if not isinstance(expr, ast.NumberLiteral):
        return None
    text = expr.value.replace("_", "")
    try:
        if text.lower().startswith(("0x", "-0x")):
            return int(text, 16)
        return int(text)
    except ValueError:
        return None


def require_symbol(name: str, symbols: dict[str, Symbol], line_no: int) -> Symbol:
    key = name.lower()
    if key not in symbols:
        raise SonCompileError(f"变量未声明: {name}", line_no)
    return symbols[key]


def resolve_symbol_path(
    name: str,
    symbols: dict[str, Symbol],
    entities: dict[str, ast.EntityDef],
    line_no: int,
) -> Symbol:
    # 完整点名优先命中（枚举成员如 Color.RED 注入时就是完整点名）
    if name.lower() in symbols:
        return symbols[name.lower()]
    parts = name.split(".")
    symbol = require_symbol(parts[0], symbols, line_no)
    current_type = symbol.type_spec

    for field_name in parts[1:]:
        if current_type.name != "ENTITY":
            raise SonCompileError(f"{'.'.join(parts)} 的 `{field_name}` 不是 ENTITY 字段", line_no)
        entity = entities.get((current_type.subtype or "").lower())
        if entity is None:
            raise SonCompileError(f"未知 ENTITY: {current_type.subtype}", line_no)
        field = next((item for item in entity.fields if item.name.lower() == field_name.lower()), None)
        if field is None:
            raise SonCompileError(f"ENTITY {entity.name} 没有字段: {field_name}", line_no)
        current_type = field.type_spec

    return Symbol(name, current_type, symbol.mutable, symbol.by_ref)


def require_store_assignable(target: ast.TypeSpec, source: ast.TypeSpec, expr: ast.Expr, uses: dict[str, str]) -> None:
    if isinstance(expr, ast.NewContainer) and not same_type_spec(target, source):
        raise SonCompileError(
            f"容器类型不符：声明是 {describe_type(target)}，构造的是 {describe_type(source)}", expr.line_no,
        )
    if is_managed_resource(target) and isinstance(expr, ast.CallExpr):
        effect = builtin_effect(expr.name, uses)
        if effect is not None and effect.fresh_handle == (target.subtype or "").upper():
            if same_handle_kind(replace(target, managed=False), source):
                return
    require_assignable(target, source, expr.line_no)


def require_assignable(target: ast.TypeSpec, source: ast.TypeSpec, line_no: int) -> None:
    if is_managed_resource(target) or is_managed_resource(source):
        if same_type_spec(target, source) or (is_managed_resource(target) and is_null(source)):
            return
        raise SonCompileError(f"{describe_type(target)} 与 {describe_type(source)} 不能隐式互转；托管值只能接管新资源", line_no)
    if target.array_size is not None or source.array_size is not None:
        raise SonCompileError("数组不能整体赋值或作为标量传递，请通过下标访问元素", line_no)
    # 函数引用 / callable 放在最前：后面那条「SYMBOL 什么都收」以及 PTR 与数值互通的宽松
    # 规则都不能漏到它们身上——签名差一点，经函数引用调用时就是按错的 ABI 传参。
    if is_callable_value(target) or is_callable_value(source):
        if is_callable_value(target) and is_null(source):
            return
        if (is_sub_type(target) and is_sub_type(source)) or (is_sub_ptr(target) and is_sub_ptr(source)):
            if same_type_spec(target, source):
                return
            raise SonCompileError(f"函数签名不一致：需要 {describe_type(target)}，实际是 {describe_type(source)}", line_no)
        if is_sub_type(target) and is_sub_ptr(source):
            raise SonCompileError("callable 实体要用 `NEW SUB 名称 FROM 函数引用` 生成，不能直接拿函数引用赋值", line_no)
        raise SonCompileError(f"赋值两侧类型不兼容：需要 {describe_type(target)}，实际是 {describe_type(source)}", line_no)
    if is_string(target) and is_string(source):
        return
    if is_numeric(target) and is_numeric(source):
        return
    # BOOL 与数值可互相转换（比较结果赋给 LONG、整数当条件都常见）
    if is_bool(target) and (is_bool(source) or is_numeric(source)):
        return
    if is_numeric(target) and is_bool(source):
        return
    if is_error(target) and is_error(source):
        return
    if target.name == "ENTITY" and source.name == "ENTITY" and (target.subtype or "").lower() == (source.subtype or "").lower():
        return
    if same_handle_kind(target, source):
        return
    # PROMISE 赋值（p = CALL asyncfoo()）：single-consumer + move，结果类型须逐层一致
    if is_promise(target) and is_promise(source) and target.inner is not None and source.inner is not None and same_type_spec(target.inner, source.inner):
        return
    if is_symbol(target):
        return
    # NULL 可赋给任意指针/CPTR/HANDLE
    if (is_cptr(target) or is_ptr(target) or is_handle(target)) and is_null(source):
        return
    if is_cptr(target) and (is_cptr(source) or is_numeric(source)):
        return
    if is_ptr(target) and (is_ptr(source) or is_numeric(source)):
        return
    raise SonCompileError("赋值两侧类型不兼容，请用 NUMBER() 或 STRING() 显式转换", line_no)


def check_managed_container_call(
    expr: ast.CallExpr,
    signature: tuple[list[ast.TypeSpec], ast.TypeSpec],
    symbols: dict[str, Symbol],
    subs: dict[str, ast.Subroutine],
    entities: dict[str, ast.EntityDef],
    uses: dict[str, str],
    external_modules: dict[str, ModuleExports],
    c_headers: dict[str, ast.UseCHeader],
    c_libs: dict[str, ast.UseLibrary],
    c_funcs: dict[str, ast.CFunctionDecl],
    *,
    borrow_target: ast.TypeSpec | None = None,
) -> None:
    """托管容器成员调用的类型检查。

签名已经按实参容器算好，元素位填的是真实元素类型，所以这里只剩逐位比对；第一位的
容器身份由重载解析本身保证——它只认托管容器变量。

`borrow_target` 只在 `目标 f= 容器.BORROW(...)` 这一条路上有值，见 check_container_borrow。
"""
    params, ret = signature
    if len(expr.args) != len(params):
        raise SonCompileError(f"{expr.name} 需要 {len(params)} 个参数，实际给了 {len(expr.args)} 个", expr.line_no)
    if container_member(expr) == "BORROW":
        check_container_borrow(expr, ret, borrow_target, entities, external_modules)
    reject_copying_an_exclusive_element(expr, params[0], expr.line_no)
    effect = builtin_effect(expr.name, uses)
    for index, (arg, param_type) in enumerate(zip(expr.args, params)):
        check_expr(arg, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
        arg_type = type_of(arg, symbols, subs, entities, uses, external_modules, c_funcs)
        if effect is not None and effect.argument(index) is ArgumentEffect.MOVE and is_managed_type(param_type, entities, external_modules):
            if not isinstance(arg, ast.VarRef) or not same_type_spec(param_type, arg_type):
                raise SonCompileError(f"{expr.name} 需要同类型的资源变量或字段作为移动源", arg.line_no)
            source = symbols[arg.name.split(".", 1)[0].lower()]
            if source.is_global:
                raise SonCompileError(f"{expr.name} 不能从全局变量移走资源: {arg.name}", arg.line_no)
        require_assignable(param_type, arg_type, arg.line_no)


def container_member(expr: ast.CallExpr) -> str:
    return (split_module_member(expr.name) or ("", ""))[1].upper()


def container_borrow_signature(
    expr: ast.Expr,
    symbols: dict[str, Symbol],
    entities: dict[str, ast.EntityDef],
    uses: dict[str, str],
) -> tuple[list[ast.TypeSpec], ast.TypeSpec] | None:
    """这个表达式是不是一个托管容器的 BORROW 调用，是就给出它的签名。"""
    if not isinstance(expr, ast.CallExpr) or container_member(expr) != "BORROW":
        return None
    return resolve_managed_container_function(expr, uses, symbols, entities)


def check_container_borrow(
    expr: ast.CallExpr,
    element: ast.TypeSpec,
    target_type: ast.TypeSpec | None,
    entities: dict[str, ast.EntityDef],
    external_modules: dict[str, ModuleExports],
) -> None:
    """BORROW 交出的是容器里那一格存储的视图，不是副本。

所以它只认 `目标 f= 容器.BORROW(...)`：落到普通 `=` 或者嵌在别的表达式里，同一份
STRING／句柄就会多出第二个拥有者，块尾和容器析构各释放一次。目标得是哪种变量、
借用期间容器冻结多久，由 ownership 预检接着管——那是顺序敏感的状态，这里判不了。
"""
    if target_type is None:
        raise SonCompileError(
            f"{expr.name} 交出的是容器里那一格的借用视图，只能用 `目标 f= {expr.name}(...)` 接住；要一份自己的副本用 GET，要把元素搬出来用 TAKE",
            expr.line_no)
    if not resource_traits(element, entities, external_modules).has_resources:
        raise SonCompileError(
            f"{describe_type(element)} 没有资源可借，直接用 GET 取值", expr.line_no)
    if not same_type_spec(target_type, element):
        raise SonCompileError(
            f"f= 两侧类型必须完全一致（借用共享同一块存储，不做隐式转换）：目标是 "
            f"{describe_type(target_type)}，BORROW 给出的是 {describe_type(element)}", expr.line_no)


_COPYING_IN_MEMBERS = {"PUSH": "PUSH_MOVE", "INSERT": "INSERT_MOVE", "SET": "SET_MOVE"}


def reject_copying_an_exclusive_element(expr: ast.CallExpr, container: ast.TypeSpec, line_no: int) -> None:
    element = container.inner
    member = (split_module_member(expr.name) or ("", ""))[1].upper()
    if element is None or element_copyable(element):
        return
    if member in _COPYING_IN_MEMBERS:
        raise SonCompileError(
            f"{describe_type(element)} 是独占的，{member} 会复制它；请用 "
            f"{_COPYING_IN_MEMBERS[member]} 把所有权转进容器", line_no)
    if member == "GET":
        raise SonCompileError(
            f"{describe_type(element)} 是独占的，GET 会复制它；要取出请用 TAKE（转出所有权），只读访问请用 BORROW",
            line_no)


def check_symbol_algebra_call(
    expr: ast.CallExpr,
    symbols: dict[str, Symbol],
    subs: dict[str, ast.Subroutine],
    entities: dict[str, ast.EntityDef],
    uses: dict[str, str],
    external_modules: dict[str, ModuleExports],
    c_headers: dict[str, ast.UseCHeader],
    c_libs: dict[str, ast.UseLibrary],
    c_funcs: dict[str, ast.CFunctionDecl],
) -> None:
    name = expr.name.upper()
    expected = {"DERIV": 2, "SIMPLIFY": 1, "SUBST": 3, "EVAL": 1}[name]
    if len(expr.args) != expected:
        raise SonCompileError(f"{name} 需要 {expected} 个参数", expr.line_no)
    check_expr(expr.args[0], symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
    if not is_symbol(type_of(expr.args[0], symbols, subs, entities, uses, external_modules, c_funcs)):
        raise SonCompileError(f"{name} 的第一个参数必须是 SYMBOL", expr.line_no)
    if name in {"DERIV", "SUBST"}:
        if not isinstance(expr.args[1], ast.StringLiteral):
            raise SonCompileError(f"{name} 的变量名必须是字符串字面量，例如 \"x\"", expr.line_no)
    if name == "SUBST":
        check_expr(expr.args[2], symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
        if not is_numeric(type_of(expr.args[2], symbols, subs, entities, uses, external_modules, c_funcs)):
            raise SonCompileError("SUBST 的代入值必须是数值", expr.line_no)


def check_call_args(
    name: str,
    args: list[ast.Expr],
    sub: ast.Subroutine | ast.CFunctionDecl | ast.TypeSpec,
    symbols: dict[str, Symbol],
    subs: dict[str, ast.Subroutine],
    entities: dict[str, ast.EntityDef],
    uses: dict[str, str],
    external_modules: dict[str, ModuleExports],
    line_no: int,
    c_headers: dict[str, ast.UseCHeader],
    c_libs: dict[str, ast.UseLibrary],
    c_funcs: dict[str, ast.CFunctionDecl],
) -> None:
    if len(args) != len(sub.params):
        raise SonCompileError(f"SUB 或 C 函数 {name} 需要 {len(sub.params)} 个参数，实际给了 {len(args)} 个", line_no)
    for arg, param in zip(args, sub.params):
        check_expr(arg, symbols, subs, entities, uses, external_modules, c_headers, c_libs, c_funcs)
        arg_type = type_of(arg, symbols, subs, entities, uses, external_modules, c_funcs)
        traits = resource_traits(arg_type, entities, external_modules)
        if traits.explicit and isinstance(sub, ast.CFunctionDecl):
            raise SonCompileError("托管资源不能传入 C FFI；请保持裸 HANDLE 边界", arg.line_no)
        if traits.explicit and traits.move_only and not param.by_ref:
            raise SonCompileError("独占资源不能按值传参；请使用 AS REF", arg.line_no)
        if param.by_ref:
            if not isinstance(arg, ast.VarRef):
                raise SonCompileError(f"REF 参数 {param.name} 必须传入变量", arg.line_no)
            if not resolve_symbol_path(arg.name, symbols, entities, arg.line_no).mutable:
                raise SonCompileError(f"REF 参数 {param.name} 不能传入 CONST", arg.line_no)
            # REF 实参是直接 &(var) 取址，形参和实参共用同一块内存，没有值传递那层
            # C 隐式转换兜底：放行 LONG->DOUBLE 会让被调方按 double 读写一块本是
            # long long 的位模式，BOOL(int) 传给 LONG REF 更是越界写。必须完全同型。
            if not same_type_spec(param.type_spec, arg_type):
                raise SonCompileError(
                    f"REF 参数 {param.name} 需要 {describe_type(param.type_spec)} 变量，"
                    f"实际传入 {describe_type(arg_type)}；REF 不做隐式转换，请先赋给同类型的中间变量",
                    arg.line_no,
                )
            continue
        if param.type_spec.array_size is not None:
            if not isinstance(arg, ast.VarRef) or not same_type_spec(param.type_spec, arg_type):
                raise SonCompileError(
                    f"数组参数 {param.name} 需要 {describe_type(param.type_spec)} 数组变量，实际传入 {describe_type(arg_type)}",
                    arg.line_no,
                )
            continue
        require_assignable(param.type_spec, arg_type, arg.line_no)


def reject_unsupported_async_result(type_spec: ast.TypeSpec, line_no: int, context: str) -> None:
    # Promise 槽位只承载标量结果；参数仍按普通类型规则检查，不能把结果限制套到参数上。
    if type_spec.array_size is not None or type_spec.name not in {"NUM", "BOOL", "STRING", "HANDLE", "VOID"}:
        raise SonCompileError(
            f"{context}不支持 {describe_type(type_spec)}；当前支持非数组 NUM / BOOL / STRING / HANDLE / VOID",
            line_no,
        )


def reject_unsupported_type(
    type_spec: ast.TypeSpec,
    line_no: int,
    allow_void: bool = False,
    allow_entity: bool = False,
    entities: dict[str, ast.EntityDef] | None = None,
    uses: dict[str, str] | None = None,
    external_modules: dict[str, ModuleExports] | None = None,
) -> None:
    # 数组：校验元素类型即可（元素类型 = 去掉 array_size）
    if type_spec.array_size is not None:
        element = replace(type_spec, array_size=None)
        if is_callable_value(element):
            raise SonCompileError("数组暂不支持 SUB / PTR TO SUB 元素类型", line_no)
        if element.managed:
            raise SonCompileError("定长数组暂不支持托管 HANDLE 元素，请使用独立拥有变量", line_no)
        # 支持值类型和 STRING 元素；SYMBOL/ERROR/ENTITY 数组需逐元素深拷贝，留待后续
        if element.name in {"SYMBOL", "ERROR", "ENTITY"}:
            raise SonCompileError(f"数组暂不支持 {element.name} 元素类型，当前支持 NUM/BOOL/HANDLE/CPTR/PTR/STRING", line_no)
        reject_unsupported_type(element, line_no, allow_void=False, allow_entity=allow_entity, entities=entities, uses=uses, external_modules=external_modules)
        return
    if allow_void and type_spec.name == "VOID":
        return
    if type_spec.name in {"NUM", "STRING", "ERROR", "SYMBOL", "CPTR", "BOOL"}:
        return
    if type_spec.name == "HANDLE":
        if type_spec.managed:
            try:
                handle_drop_function(type_spec)
            except SonCompileError as exc:
                raise SonCompileError(str(exc), line_no) from exc
        if not type_spec.subtype:
            raise SonCompileError("HANDLE 必须指定 kind，例如 HANDLE AS FILE", line_no)
        return
    if type_spec.name == "PTR":
        if type_spec.inner is not None:
            inner = type_spec.inner
            if inner.managed or (inner.name == "ENTITY" and entities is not None and has_explicit_resources(inner, entities, external_modules or {})):
                raise SonCompileError("PTR 不能绕过托管资源的借用检查；请使用 AS REF 参数", line_no)
            reject_unsupported_type(inner, line_no, allow_entity=allow_entity, entities=entities, uses=uses, external_modules=external_modules)
        return
    if type_spec.name == "SUB":
        for param in type_spec.params or ():
            if param.type_spec.array_size is not None:
                raise SonCompileError("SUB 签名暂不支持定长数组参数", line_no)
            reject_unsupported_type(param.type_spec, line_no, allow_entity=allow_entity, entities=entities, uses=uses, external_modules=external_modules)
        if type_spec.inner is not None and is_promise(type_spec.inner):
            raise SonCompileError("SUB 签名的返回类型不能是 PROMISE（ASYNC SUB 不能取函数引用）", line_no)
        reject_unsupported_type(type_spec.inner or VOID, line_no, allow_void=True, allow_entity=allow_entity, entities=entities, uses=uses, external_modules=external_modules)
        return
    if type_spec.name == "PROMISE":
        if type_spec.inner is None:
            raise SonCompileError("PROMISE 必须写成 `PROMISE OF <类型>`", line_no)
        reject_unsupported_async_result(type_spec.inner, line_no, "PROMISE 结果类型")
        reject_unsupported_type(type_spec.inner, line_no, allow_void=True, allow_entity=allow_entity, entities=entities, uses=uses, external_modules=external_modules)
        return
    if type_spec.name in {"LIST", "MAP"}:
        if type_spec.inner is None:
            raise SonCompileError(f"{type_spec.name} 必须写成 `{type_spec.name} OF <元素类型>`", line_no)
        reject_unsupported_type(type_spec.inner, line_no, allow_entity=True, entities=entities, uses=uses, external_modules=external_modules)
        element = type_spec.inner
        if preset_value_ops(element) is None and not is_managed_handle(element) and element.name not in {"STRING", "SYMBOL", "ERROR", "SUB"}:
            raise SonCompileError(f"托管容器暂不支持 {describe_type(element)} 元素：它的复制／析构胶水还没接入", line_no)
        return
    if allow_entity and type_spec.name == "ENTITY":
        if entities is not None and (type_spec.subtype or "").lower() not in entities and not external_entity_exists(type_spec.subtype or "", uses or {}, external_modules or {}):
            raise SonCompileError(f"未知 ENTITY: {type_spec.subtype}", line_no)
        return
    raise SonCompileError(f"类型 {type_spec.name} 当前阶段还没接入 C 后端", line_no)


def validate_binary(
    expr: ast.Binary,
    symbols: dict[str, Symbol],
    subs: dict[str, ast.Subroutine],
    entities: dict[str, ast.EntityDef],
    uses: dict[str, str],
    external_modules: dict[str, ModuleExports],
    c_headers: dict[str, ast.UseCHeader],
    c_libs: dict[str, ast.UseLibrary],
    c_funcs: dict[str, ast.CFunctionDecl],
) -> None:
    left = type_of(expr.left, symbols, subs, entities, uses, external_modules, c_funcs)
    right = type_of(expr.right, symbols, subs, entities, uses, external_modules, c_funcs)
    if expr.op in {"BAND", "BOR", "BXOR", "SHL", "SHR"}:
        if left in (LONG, BOOL) and right in (LONG, BOOL):
            return
        raise SonCompileError("位运算只能用于整数", expr.line_no)
    if expr.op == "%":
        if left == LONG and right == LONG:
            return
        raise SonCompileError("取模只能用于整数", expr.line_no)
    if is_callable_value(left) or is_callable_value(right):
        # 函数引用只能判等（包括和 NULL 比）；callable 实体是托管对象，比地址没有意义
        if expr.op in {"=", "==", "!=", "<>"} and (is_sub_ptr(left) or is_null(left)) and (is_sub_ptr(right) or is_null(right)):
            return
        raise SonCompileError("函数引用只能做等值比较（=、<>，含与 NULL 比较），callable 实体不能参与运算", expr.line_no)
    if expr.op in {"+", "-", "*", "/", "**"}:
        if (is_numeric(left) and is_numeric(right)) or is_symbol(left) or is_symbol(right):
            return
        if expr.op in {"+", "-"} and ((is_ptr(left) and is_numeric(right)) or (is_numeric(left) and is_ptr(right))):
            return
        raise SonCompileError("当前版本只支持数值/指针之间做算术运算", expr.line_no)
    if expr.op in {"<", "<=", ">", ">=", "AND", "OR"}:
        if is_numeric(left) and is_numeric(right):
            return
        # 逻辑运算允许 BOOL 操作数（含 BOOL 与数值混用）
        if expr.op in {"AND", "OR"} and (is_bool(left) or is_numeric(left)) and (is_bool(right) or is_numeric(right)):
            return
        # 比较运算允许 BOOL 参与
        if expr.op in {"<", "<=", ">", ">="} and (is_bool(left) or is_numeric(left)) and (is_bool(right) or is_numeric(right)):
            return
        raise SonCompileError("当前版本只支持数值/指针之间做算术、大小比较和逻辑运算", expr.line_no)
    if expr.op in {"=", "==", "!=", "<>"}:
        if (is_numeric(left) and is_numeric(right)) or (is_string(left) and is_string(right)) or (is_cptr(left) and is_cptr(right)) or (is_ptr(left) and is_ptr(right)) or same_handle_kind(left, right):
            return
        # BOOL 之间、BOOL 与数值之间可比较
        if (is_bool(left) or is_numeric(left)) and (is_bool(right) or is_numeric(right)):
            return
        # 指针、句柄和托管容器都可与 NULL 比较。
        if is_null(right) and (is_ptr(left) or is_cptr(left) or is_handle(left) or is_managed_container(left)):
            return
        if is_null(left) and (is_ptr(right) or is_cptr(right) or is_handle(right) or is_managed_container(right)):
            return
        raise SonCompileError("等值比较两侧类型不兼容", expr.line_no)


def is_math_const(name: str, uses: dict[str, str]) -> bool:
    split = split_module_member(name)
    return bool(split and uses.get(split[0]) == "SYS.MATH" and split[1].upper() == "PI")


def is_math_function(name: str, function_name: str, uses: dict[str, str]) -> bool:
    split = split_module_member(name)
    return bool(split and uses.get(split[0]) == "SYS.MATH" and split[1].upper() == function_name.upper())


def is_io_input_allowed(stmt: ast.Input, uses: dict[str, str]) -> bool:
    return uses.get(stmt.alias.lower()) == "SYS.IO"


def resolve_external_sub(
    name: str,
    uses: dict[str, str],
    external_modules: dict[str, ModuleExports],
) -> ast.Subroutine | None:
    binding = resolve_function_binding(name, {}, external_modules, {})
    return binding.declaration if binding is not None and isinstance(binding.declaration, ast.Subroutine) else None


def resolve_external_const(
    name: str,
    uses: dict[str, str],
    external_modules: dict[str, ModuleExports],
) -> ast.Declaration | None:
    split = split_module_member(name)
    if split is None:
        return None
    alias, member = split
    module = external_modules.get(alias)
    if module is None:
        return None
    const = module.consts.get(member.lower())
    return const if const is not None and const.visibility == "PUBLIC" else None


def resolve_c_func(name: str, c_funcs: dict[str, ast.CFunctionDecl]) -> ast.CFunctionDecl | None:
    split = split_module_member(name)
    if split is None:
        return None
    alias, member = split
    return c_funcs.get(f"{alias.lower()}.{member.lower()}")


def external_entity_exists(
    name: str,
    uses: dict[str, str],
    external_modules: dict[str, ModuleExports],
) -> bool:
    split = split_module_member(name)
    if split is None:
        return False
    alias, member = split
    module = external_modules.get(alias)
    entity = module.entities.get(member.lower()) if module is not None else None
    return bool(entity is not None and entity.visibility == "PUBLIC")
