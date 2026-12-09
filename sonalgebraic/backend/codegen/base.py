"""C 后端生成器的共享状态与底层设施。

CGen 的全部 dataclass 字段都只在这里声明：各 Mixin 是纯方法类、不带字段，字段散落到
多个 dataclass 基类里会让 __init__ 的参数顺序取决于 MRO，读代码的人猜不出来。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ...analysis.semantics import CheckedProgram, Symbol
from ...analysis.resource_traits import handle_drop_function
from ...analysis.typesys import c_type, callable_symbol_type, classify_number_literal, is_cptr, is_error, is_handle, is_managed_resource, is_numeric, is_promise, is_ptr, is_string, is_sub_ptr, is_sub_type, is_symbol, runtime_features_for_program, sub_signature, type_of
from ...core import ast
from ...core.errors import SonCompileError
from ...core.names import entity_c_name, c_ident as make_c_ident, module_symbol_prefix, split_module_member
from ...core.walk import walk_statements


@dataclass
class AsyncFrameCtx:
    """一个 ASYNC SUB 的协程帧生成上下文。

    frame_vars 按名字和声明身份映射到独立帧字段，兄弟块同名不能复用拥有槽。
    resume_points 记录挂起后的恢复入口。
    """
    sub: ast.Subroutine
    frame_type: str
    frame_vars: dict[tuple[str, int | None], str]
    resume_points: list[int] = field(default_factory=list)
    # FOR 循环的上界/步长也要提升进帧（按 line_no 记）：循环体含 AWAIT 时，resume 用 goto
    # 跳进体中间，会跳过栈上的上界/步长初始化，留下垃圾值让循环失控。提升进帧才能在挂起—
    # 恢复之间保持有效，和循环变量本身一个道理。
    for_frame_lines: set[int] = field(default_factory=set)
    # 临时量是否拥有资源由表达式清理登记决定，不能从 C 指针类型推断（中间别名不拥有）。
    temp_resources: dict[str, ast.TypeSpec] = field(default_factory=dict)

    def next_resume_point(self) -> int:
        point = len(self.resume_points) + 1
        self.resume_points.append(point)
        return point


@dataclass
class CGenBase:
    """生成器状态 + 所有 Mixin 都要用的小工具：临时量、prelude/cleanup 栈、作用域、命名、类型名。"""

    checked: CheckedProgram
    module_name: str | None = None
    include_runtime: bool = True
    include_main: bool = True
    include_headers: list[str] = field(default_factory=list)
    main_init_calls: list[str] = field(default_factory=list)
    main_free_calls: list[str] = field(default_factory=list)
    dynamic: bool = False
    temp_index: int = 0
    prelude_stack: list[list[str]] = field(default_factory=list)
    cleanup_stack: list[list[str]] = field(default_factory=list)
    local_resource_stack: list[list[tuple[str, ast.TypeSpec]]] = field(default_factory=list)
    scope_stack: list[dict[str, Symbol]] = field(default_factory=list)
    sub_name_stack: list[str] = field(default_factory=list)
    sub_return_type_stack: list[ast.TypeSpec] = field(default_factory=list)
    sub_gosub_stack: list[bool] = field(default_factory=list)
    sub_gosub_lines_stack: list[list[int]] = field(default_factory=list)
    sub_has_goto_stack: list[bool] = field(default_factory=list)
    referenced_value_ops: dict[str, ast.TypeSpec] = field(default_factory=dict, init=False)
    # 当 SUB 含 GOSUB 或 GOTO 时，CATCH 的 SaError 变量必须提升到函数作用域：
    # GOSUB 的 RETURN 会 goto 回到 CATCH 块内的返回标签；GOTO 则可能从 CATCH 块内部直接
    # 跳出，跳过块尾的 sa_error_clear。两种情况下若 SaError 是块内自动变量，跳转后对其
    # message 调 free 会读到野指针或干脆漏掉清理。提升后配合 SUB 末尾兜底清理（clear 幂等，
    # 不会双重 free）。键为 C 变量名，去重（不同 CATCH 不会同时存活）。
    hoisted_catch_vars: dict[str, str] = field(default_factory=dict)
    # 当前正在生成的 ASYNC SUB 协程帧上下文（嵌套 async 不会发生——async sub 体里调另一个
    # async sub 是 start，不是内联展开），命中帧变量集合的标识符会被重写成 f-> 帧字段访问。
    async_frame_stack: list[AsyncFrameCtx] = field(default_factory=list)


    @property
    def symbols(self) -> dict[str, Symbol]:
        if self.scope_stack:
            return self.scope_stack[-1]
        return self.checked.symbols

    @property
    def source_lines(self) -> dict[int, str]:
        return self.checked.program.source_lines

    @property
    def c_headers(self) -> dict[str, ast.UseCHeader]:
        return self.checked.c_headers

    @property
    def c_funcs(self) -> dict[str, ast.CFunctionDecl]:
        return self.checked.c_funcs

    def add_prelude(self, line: str) -> None:
        if not self.prelude_stack:
            raise SonCompileError("内部错误: 表达式临时代码没有归属语句")
        self.prelude_stack[-1].append(line)

    def add_cleanup(self, line: str) -> None:
        if not self.cleanup_stack:
            raise SonCompileError("内部错误: 表达式清理代码没有归属语句")
        self.cleanup_stack[-1].append(line)

    def register_local_resource(self, name: str, type_spec: ast.TypeSpec) -> None:
        if not self.local_resource_stack:
            return
        # STRING 数组按托管资源登记（清理时逐元素 free）
        if type_spec.array_size is not None:
            if is_string(type_spec):
                self.local_resource_stack[-1].append((name, type_spec))
            return
        if is_managed_resource(type_spec) or is_string(type_spec) or is_symbol(type_spec) or is_error(type_spec) or is_promise(type_spec) or is_sub_type(type_spec) or (type_spec.name == "ENTITY" and self.type_has_managed_resources(type_spec)):
            self.local_resource_stack[-1].append((name, type_spec))

    def unregister_local_resource(self, name: str) -> None:
        """f= 借用的目标从清理登记里摘掉：它现在指向别人的资源，块尾不能再 free。
        语义层保证目标与借用语句同块 DIM，所以它一定在栈顶那份登记里。"""
        if not self.local_resource_stack:
            return
        self.local_resource_stack[-1] = [item for item in self.local_resource_stack[-1] if item[0] != name]

    def is_frame_owned(self, c_name: str) -> bool:
        """c_name 是否登记在当前帧任意一层块的清理表里。登记了就是本帧持有它的堆资源，RETURN 可以
        整个移出去；借来的（f= 已摘登记）、全局、AS REF 参数、按值传入的 SYMBOL / ERROR 参数都不在
        表里，只能拷贝。"""
        return any(name == c_name for resources in self.local_resource_stack for name, _ in resources)

    def adopt_temp_cleanup(self, value: str, type_spec: ast.TypeSpec, cleanup: list[str]) -> bool:
        """value 若是本语句刚生成、登记了释放行的堆临时量（F-string、CONCAT、DERIV、SUB 返回值……），
        把释放行从 cleanup 里摘掉，所有权归调用者。判定就是重新生成一遍它应有的释放行去比对：内置函数
        和 call_expr 登记清理都以 local_resource_cleanup_lines 的文本为准，所以能对得上。"""
        if not value or type_spec.array_size is not None:
            return False
        expected = self.local_resource_cleanup_lines([(value, type_spec)], 0)
        if not expected or any(line not in cleanup for line in expected):
            return False
        for line in expected:
            cleanup.remove(line)
        return True

    def moved_source_reset_lines(self, source: str, type_spec: ast.TypeSpec, indent: int) -> list[str]:
        """移走之后把源置「空」：源保持登记，块尾对它的 free(NULL) / 清零 ERROR / 逐字段 free(NULL) /
        release(0) 全是空操作，所以移动对控制流路径不敏感。"""
        pad = "    " * indent
        if is_error(type_spec):
            return [f"{pad}{source} = (SaError){{0, \"ERR_NONE\", NULL, 0, NULL}};"]
        if type_spec.name == "ENTITY":
            return [f"{pad}memset(&{source}, 0, sizeof({source}));"]
        if is_promise(type_spec) or is_managed_resource(type_spec):
            return [f"{pad}{source} = 0;"]
        return [f"{pad}{source} = NULL;"]

    def active_local_resource_cleanup_lines(self, indent: int) -> list[str]:
        lines: list[str] = []
        for resources in reversed(self.local_resource_stack):
            lines.extend(self.local_resource_cleanup_lines(resources, indent))
        return lines

    def local_resource_cleanup_lines(self, resources: list[tuple[str, ast.TypeSpec]], indent: int) -> list[str]:
        pad = "    " * indent
        lines: list[str] = []
        for name, type_spec in reversed(resources):
            if type_spec.array_size is not None:
                # STRING 数组：逐元素释放
                if is_string(type_spec):
                    idx = self.next_temp()
                    lines.append(f"{pad}for (long long {idx} = 0; {idx} < {type_spec.array_size}; {idx}++) {{")
                    lines.append(f"{pad}    free({name}[{idx}]);")
                    lines.append(f"{pad}}}")
                continue
            if is_managed_resource(type_spec):
                lines.append(f"{pad}{handle_drop_function(type_spec)}({name});")
            elif is_string(type_spec):
                lines.append(f"{pad}free({name});")
            elif is_symbol(type_spec):
                lines.append(f"{pad}sa_symbol_free({name});")
            elif is_promise(type_spec):
                lines.append(f"{pad}sa_promise_release({name});")
            elif is_sub_type(type_spec):
                lines.append(f"{pad}sa_callable_release({name});")
            elif is_error(type_spec):
                lines.append(f"{pad}sa_error_clear(&{name});")
            elif type_spec.name == "ENTITY":
                lines.extend(self.entity_free_lines(name, type_spec, indent))
        return lines

    def prepare_value_param_resources(self, sub: ast.Subroutine, indent: int) -> list[str]:
        lines: list[str] = []
        for param in sub.params:
            if param.by_ref:
                continue
            name = self.c_ident(param.name)
            if is_string(param.type_spec):
                lines.append(f"{'    ' * indent}{name} = sa_strdup({name});")
                self.register_local_resource(name, param.type_spec)
            elif param.type_spec.name == "ENTITY" and self.type_has_managed_resources(param.type_spec):
                temp = self.next_temp()
                lines.append(f"{'    ' * indent}{self.c_type(param.type_spec)} {temp} = {name};")
                lines.extend(self.entity_init_lines(name, param.type_spec, indent))
                lines.extend(self.entity_copy_lines(name, temp, param.type_spec, indent))
                self.register_local_resource(name, param.type_spec)
            elif is_sub_type(param.type_spec):
                # callable 是引用计数对象，按值传入只需多持一份计数，不必像 STRING 那样深拷贝
                lines.append(f"{'    ' * indent}{name} = sa_callable_retain({name});")
                self.register_local_resource(name, param.type_spec)
            elif is_promise(param.type_spec):
                # PROMISE 按值传参即移交所有权给被调方；登记到本帧局部资源，未消费或未 RETURN 时释放
                self.register_local_resource(name, param.type_spec)
        return lines

    def next_temp(self) -> str:
        self.temp_index += 1
        return f"sa_tmp_{self.temp_index}"

    def sub_signature(self, sub: ast.Subroutine) -> str:
        params = ", ".join(self.param_decl(param) for param in sub.params) or "void"
        storage = "" if self.is_exported_sub(sub) else "static "
        return f"{storage}{self.c_type(sub.return_type)} {self.sub_c_name(sub.name)}({params})"

    def param_decl(self, param: ast.Param) -> str:
        ctype = self.c_type(param.type_spec)
        if param.by_ref:
            return f"{ctype}* {self.c_ident(param.name)}"
        if param.type_spec.array_size is not None:
            return f"const {ctype} {self.c_ident(param.name)}[{param.type_spec.array_size}]"
        return f"{ctype} {self.c_ident(param.name)}"

    def call_args_with_prelude(self, name: str, args: list[ast.Expr], params: list[ast.Param] | None = None) -> tuple[list[str], list[str], list[str]]:
        if params is None:
            params = self.resolve_called_sub(name).params
        prelude_all: list[str] = []
        cleanup_all: list[str] = []
        values: list[str] = []
        self.cleanup_stack.append(cleanup_all)
        for arg, param in zip(args, params):
            if param.by_ref:
                if not isinstance(arg, ast.VarRef):
                    raise SonCompileError(f"REF 参数 {param.name} 必须传入变量", arg.line_no)
                values.append(f"&({self.c_value(arg.name)})")
                continue
            prelude, value, cleanup = self.expr_with_prelude(arg, param.type_spec)
            prelude_all.extend(prelude)
            if is_promise(param.type_spec):
                self.adopt_temp_cleanup(value, param.type_spec, cleanup)
                if isinstance(arg, ast.VarRef) and self.is_owned_var(arg.name):
                    temp = self.next_temp()
                    prelude_all.append(f"SaHandle {temp} = {value};")
                    prelude_all.extend(self.moved_source_reset_lines(self.c_value(arg.name), param.type_spec, 0))
                    value = temp
                else:
                    temp = self.next_temp()
                    prelude_all.append(f"SaHandle {temp} = {'0' if isinstance(arg, ast.NullLiteral) else value};")
                    value = temp
                for line in self.local_resource_cleanup_lines([(value, param.type_spec)], 0):
                    cleanup_all.append(line)
            cleanup_all.extend(cleanup)
            if is_handle(param.type_spec) and isinstance(arg, ast.NullLiteral):
                value = "0"
            values.append(value)
        self.cleanup_stack.pop()
        return prelude_all, values, cleanup_all

    def adopt_promise_call_args(self, params: list[ast.Param], values: list[str], cleanup: list[str]) -> None:
        for param, value in zip(params, values):
            if not param.by_ref and is_promise(param.type_spec):
                self.adopt_temp_cleanup(value, param.type_spec, cleanup)

    def callable_var_type(self, name: str) -> ast.TypeSpec | None:
        """name 是 callable / 函数引用变量时返回其类型。具名 SUB 和 C 函数优先，与语义层的解析顺序一致。"""
        if self.checked.subs.get(name.lower()) is not None or self.resolve_external_sub(name) is not None or self.resolve_c_func(name) is not None:
            return None
        return callable_symbol_type(name, self.symbols, self.checked.entities, 0)

    def sub_fn_cast(self, signature: ast.TypeSpec) -> str:
        """SaSubFn 是擦掉签名的函数指针，调用前按 SA 签名强转回真实类型；按 C 标准，函数指针之间
        互转再转回原类型调用是合法的，擦除只为让所有函数引用共用一个 C 类型。"""
        ret = self.c_type(signature.inner) if signature.inner is not None else "void"
        params = ", ".join(self.c_type(p.type_spec) + ("*" if p.by_ref else "") for p in signature.params or ()) or "void"
        return f"{ret} (*)({params})"

    def callable_call(self, name: str, args: list[ast.Expr], line_no: int) -> tuple[list[str], str, list[str], ast.TypeSpec] | None:
        """经 callable / 函数引用变量调用：返回 (prelude, 调用文本, cleanup, 返回类型)；不是 callable 返回 None。
        取函数指针走运行时检查，空引用给出带行号的错误而不是直接段错误。"""
        callee_type = self.callable_var_type(name)
        if callee_type is None:
            return None
        signature = sub_signature(callee_type)
        call_params = list(signature.params or ())
        prelude, values, cleanup = self.call_args_with_prelude(name, args, call_params)
        getter = "sa_callable_fn" if is_sub_type(callee_type) else "sa_sub_check"
        fn_ptr = self.next_temp()
        prelude.append(f"SaSubFn {fn_ptr} = {getter}({self.c_value(name)}, {line_no}, \"{self.current_sub_name()}\");")
        self.adopt_promise_call_args(call_params, values, cleanup)
        call = f"(({self.sub_fn_cast(signature)}){fn_ptr})({', '.join(values)})"
        return prelude, call, cleanup, signature.inner or ast.TypeSpec("VOID")

    def resolve_called_sub(self, name: str) -> ast.Subroutine:
        local = self.checked.subs.get(name.lower())
        if local is not None:
            return local
        split = split_module_member(name)
        if split is not None:
            alias, member = split
            module = self.checked.external_modules.get(alias)
            if module and member.lower() in module.subs:
                return module.subs[member.lower()]
        raise SonCompileError(f"未知 SUB: {name}")

    def resolve_external_sub(self, name: str) -> ast.Subroutine | None:
        split = split_module_member(name)
        if split is None:
            return None
        alias, member = split
        module = self.checked.external_modules.get(alias)
        if module and member.lower() in module.subs:
            return module.subs[member.lower()]
        return None

    def resolve_c_func(self, name: str) -> ast.CFunctionDecl | None:
        split = split_module_member(name)
        if split is None:
            return None
        alias, member = split
        return self.c_funcs.get(f"{alias.lower()}.{member.lower()}")

    def c_call_args_with_prelude(self, c_func: ast.CFunctionDecl, args: list[ast.Expr]) -> tuple[list[str], list[str], list[str]]:
        prelude_all: list[str] = []
        cleanup_all: list[str] = []
        values: list[str] = []
        self.cleanup_stack.append(cleanup_all)
        for arg, param in zip(args, c_func.params):
            if param.by_ref:
                if not isinstance(arg, ast.VarRef):
                    raise SonCompileError(f"REF 参数 {param.name} 必须传入变量", arg.line_no)
                # SaSubFn* 与 C 头文件里具体的函数指针的指针类型不兼容，新版 gcc 会直接报错，所以统一经 void* 转换
                address = f"&({self.c_value(arg.name)})"
                values.append(f"(void*){address}" if is_sub_ptr(param.type_spec) else address)
                continue
            prelude, value, cleanup = self.expr_with_prelude(arg)
            prelude_all.extend(prelude)
            cleanup_all.extend(cleanup)
            values.append(self.c_cast_arg(value, param.type_spec, self.type_of(arg)))
        self.cleanup_stack.pop()
        return prelude_all, values, cleanup_all

    def c_cast_arg(self, value: str, param_type: ast.TypeSpec, arg_type: ast.TypeSpec) -> str:
        if is_handle(param_type) and arg_type.name == "NULLT":
            return "0"
        if param_type.name == "CPTR" and is_numeric(arg_type):
            return f"(void*)({value})"
        if is_numeric(param_type) and arg_type.name == "CPTR":
            return f"(long long)({value})"
        # FFI 边界上 PTR TO SUB 就是 C 函数指针。SaSubFn 与头文件里具体的回调类型不兼容，
        # 经 void* 中转后 gcc / clang / zig cc 都会隐式转换；函数引用过边界只有这一个转换点，
        # 将来内部表示加胖（带环境）也只需改这里。
        if is_sub_ptr(param_type):
            return f"(void*)({value})"
        return value

    def call_c_name(self, name: str) -> str:
        split = split_module_member(name)
        if split is not None:
            alias, member = split
            module = self.checked.external_modules.get(alias)
            if module and member.lower() in module.subs:
                return f"{module_symbol_prefix(module.module)}_sub_{member.lower()}"
        return self.sub_c_name(name)

    def external_const_c_name(self, name: str) -> str | None:
        split = split_module_member(name)
        if split is None:
            return None
        alias, member = split
        module = self.checked.external_modules.get(alias)
        const = module.consts.get(member.lower()) if module else None
        if module and const is not None and const.visibility == "PUBLIC":
            return f"{module_symbol_prefix(module.module)}_const_{member.lower()}"
        return None

    def push_sub_scope(self, sub: ast.Subroutine) -> None:
        scope = self.checked.symbols.copy()
        for param in sub.params:
            scope[param.name.lower()] = Symbol(param.name, param.type_spec, True, param.by_ref)
        self.scope_stack.append(scope)

    def c_value(self, name: str) -> str:
        parts = name.split(".")
        root = parts[0]
        symbol = self.symbols[root.lower()]
        if symbol.by_ref:
            base = f"(*{self.c_ident(root)})"
            return base + ("." + ".".join(parts[1:]) if len(parts) > 1 else "")
        return self.c_ident_path(name)

    def c_ident_path(self, name: str) -> str:
        parts = name.split(".")
        field = self.async_frame_field(parts[0])
        base = field if field is not None else self.local_global_name(parts[0])
        return base + ("." + ".".join(parts[1:]) if len(parts) > 1 else "")

    def local_global_name(self, name: str) -> str:
        symbol = self.checked.symbols.get(name.lower())
        if symbol is not None and self.module_name and not symbol.mutable:
            return f"{module_symbol_prefix(self.module_name)}_const_{name.lower()}"
        return self.c_ident(name)

    def type_of(self, expr: ast.Expr) -> ast.TypeSpec:
        return type_of(expr, self.symbols, self.checked.subs, self.checked.entities, self.checked.uses, self.checked.external_modules, self.checked.c_funcs)

    def default_value(self, type_spec: ast.TypeSpec) -> str:
        if is_string(type_spec):
            return '""'
        return "0"

    def zero_init_value(self, type_spec: ast.TypeSpec) -> str:
        """声明这个类型的变量时那个「还没持有任何东西」的初值。

        和 default_value 不是一回事：那个给的是能当返回值用的现成值（STRING 给静态空串），
        这个给的是等着被写入的空槽。两者对 STRING 恰好相反——`""` 不能 free，NULL 不能 PRINT。
        所以零初始化之后必须有人负责填上有效值：声明处紧跟一行 sa_strdup("")，容器取值靠
        runtime 写入、只在失败路径上补。顺序反过来就会漏掉先填进去那一份。
        """
        if is_error(type_spec):
            return '{0, "ERR_NONE", NULL, 0, NULL}'
        if type_spec.name == "ENTITY":
            return "{0}"
        if (is_string(type_spec) or is_cptr(type_spec) or is_ptr(type_spec)
                or is_symbol(type_spec) or is_sub_type(type_spec)):
            return "NULL"
        return "0"

    def c_unary_op(self, op: str) -> str:
        return {"NOT": "!", "BNOT": "~"}.get(op, op)

    def current_sub_name(self) -> str:
        return self.sub_name_stack[-1] if self.sub_name_stack else "<top>"

    def current_sub_has_gosub(self) -> bool:
        return self.sub_gosub_stack[-1] if self.sub_gosub_stack else False

    def current_sub_has_goto(self) -> bool:
        return self.sub_has_goto_stack[-1] if self.sub_has_goto_stack else False

    def current_sub_gosub_lines(self) -> list[int]:
        return self.sub_gosub_lines_stack[-1] if self.sub_gosub_lines_stack else []

    def current_sub_return_type(self) -> ast.TypeSpec:
        return self.sub_return_type_stack[-1] if self.sub_return_type_stack else ast.TypeSpec("VOID")

    def require_arg_count(self, expr: ast.CallExpr, count: int) -> None:
        if len(expr.args) != count:
            raise SonCompileError(f"{expr.name}() 需要 {count} 个参数", expr.line_no)

    def c_ident(self, name: str) -> str:
        return make_c_ident(name)

    def global_c_name(self, decl: ast.Declaration) -> str:
        if self.is_exported_const(decl):
            return f"{module_symbol_prefix(self.module_name or '')}_const_{decl.name.lower()}"
        return self.c_ident(decl.name)

    def is_exported_const(self, decl: ast.Declaration) -> bool:
        return bool(self.module_name and not decl.mutable and decl.visibility == "PUBLIC")

    def sub_c_name(self, name: str) -> str:
        if self.module_name and self.is_public_sub_name(name):
            return f"{module_symbol_prefix(self.module_name)}_sub_{name.lower()}"
        return self.c_ident(name)

    def is_public_sub_name(self, name: str) -> bool:
        sub = self.checked.subs.get(name.lower())
        return bool(sub and sub.visibility == "PUBLIC")

    def is_exported_sub(self, sub: ast.Subroutine) -> bool:
        return bool(self.module_name and sub.visibility == "PUBLIC")

    def c_type(self, type_spec: ast.TypeSpec) -> str:
        if type_spec.name == "ENTITY":
            return self.entity_type_from_spec(type_spec)
        return c_type(type_spec)

    def entity_type_name(self, name: str) -> str:
        if self.module_name:
            return f"{module_symbol_prefix(self.module_name)}_entity_{entity_c_name(name)}"
        return f"SaEntity_{entity_c_name(name)}"

    def entity_type_from_spec(self, type_spec: ast.TypeSpec) -> str:
        subtype = type_spec.subtype or ""
        split = split_module_member(subtype)
        if split:
            alias, member = split
            module = self.checked.external_modules.get(alias)
            if module:
                return f"{module_symbol_prefix(module.module)}_entity_{entity_c_name(member)}"
        return self.entity_type_name(subtype)

    def label_ident(self, name: str) -> str:
        return "sa_label_" + name.lower()

    def gosub_return_label(self, line_no: int) -> str:
        return f"sa_gosub_return_{line_no}"

    def sub_has_gosub(self, sub: ast.Subroutine) -> bool:
        return any(stmt_has_gosub(stmt) for stmt in sub.body)

    def sub_gosub_lines(self, sub: ast.Subroutine) -> list[int]:
        lines: list[int] = []
        for stmt in sub.body:
            lines.extend(stmt_gosub_lines(stmt))
        return list(dict.fromkeys(lines))

    def gosub_return_dispatch_lines(self, indent: int) -> list[str]:
        pad = "    " * indent
        lines = [
            f"{pad}if (sa_gosub_top > 0) {{",
            f"{pad}    switch (sa_gosub_stack[--sa_gosub_top]) {{",
        ]
        for line_no in self.current_sub_gosub_lines():
            lines.append(f"{pad}        case {line_no}: goto {self.gosub_return_label(line_no)};")
        lines.extend([
            f"{pad}        default: fputs(\"SonAlgebraic runtime: invalid GOSUB return address\\n\", stderr); exit(1);",
            f"{pad}    }}",
            f"{pad}}}",
        ])
        return lines

    def uses_net(self) -> bool:
        return "SYS.NET" in self.checked.uses.values()

    def runtime_features(self) -> set[str]:
        return runtime_features_for_program(self.checked.program, self.checked.uses)

    def runtime_feature_defines(self, features: set[str]) -> list[str]:
        macros = {
            "net": "#define SA_ENABLE_NET",
            "tls": "#define SA_ENABLE_TLS",
            "file": "#define SA_ENABLE_FILE",
            "desktop": "#define SA_ENABLE_DESKTOP",
            "binary": "#define SA_ENABLE_BINARY",
            "list": "#define SA_ENABLE_LIST",
            "map": "#define SA_ENABLE_MAP",
            "container": "#define SA_ENABLE_CONTAINER",
            "gui": "#define SA_ENABLE_GUI",
            "draw": "#define SA_ENABLE_DRAW",
            "async": "#define SA_ENABLE_ASYNC",
        }
        return [macros[feature] for feature in sorted(features) if feature in macros]

    def source_comment(self, line_no: int, indent: int) -> str:
        source = self.source_lines.get(line_no)
        if source is None:
            return ""
        pad = "    " * indent
        return f"{pad}/* SA {line_no}: {c_comment_text(source)} */"

    def is_math_const(self, name: str) -> bool:
        split = split_module_member(name)
        return bool(split and self.checked.uses.get(split[0]) == "SYS.MATH" and split[1].upper() == "PI")

    def is_math_function(self, name: str, function_name: str) -> bool:
        split = split_module_member(name)
        return bool(split and self.checked.uses.get(split[0]) == "SYS.MATH" and split[1].upper() == function_name.upper())


def c_string(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    return f'"{escaped}"'


def c_number(value: str) -> str:
    raw = value.replace("_", "")
    if classify_number_literal(raw).subtype != "LONG":
        return raw
    if raw.lower().startswith("0x"):
        return f"((long long){raw}ULL)"
    # SA 的十进制前导零不表示八进制，LONG 运算也不能先用 C 的 int 算完再转换。
    raw = raw.lstrip("0") or "0"
    if len(raw) > 19 or (len(raw) == 19 and raw > "9223372036854775807"):
        return f"((long long){raw}ULL)"
    return f"{raw}LL"


def c_comment_text(value: str) -> str:
    return value.replace("*/", "* /")


def stmt_has_gosub(stmt: ast.Stmt) -> bool:
    return any(isinstance(inner, ast.Gosub) for inner in walk_statements([stmt]))


def stmt_has_goto(stmt: ast.Stmt) -> bool:
    return any(isinstance(inner, ast.Goto) for inner in walk_statements([stmt]))


def stmt_gosub_lines(stmt: ast.Stmt) -> list[int]:
    return [inner.line_no for inner in walk_statements([stmt]) if isinstance(inner, ast.Gosub)]
