"""表达式发射。带 prelude / cleanup 的临时量协议在这里进出。"""
from __future__ import annotations

from ...analysis.resource_traits import container_new_function
from ...analysis.typesys import is_bool, is_cptr, is_error, is_handle, is_managed_container, is_numeric, is_promise, is_ptr, is_string, is_sub_ptr, is_symbol, resolve_builtin_const
from ...core import ast
from ...core.errors import SonCompileError
from .base import c_number, c_string, CGenBase


class ExprsMixin(CGenBase):
    """表达式发射：字面量、变量、运算、调用分发、f-string、SYMBOL 树构建。"""

    def expr_with_prelude(self, expr: ast.Expr, target_type: ast.TypeSpec | None = None) -> tuple[list[str], str, list[str]]:
        self.prelude_stack.append([])
        self.cleanup_stack.append([])
        value = self.expr(expr)
        if target_type is not None and is_bool(target_type):
            value = self.bool_value(expr, value)
        prelude = self.prelude_stack.pop()
        cleanup = self.cleanup_stack.pop()
        return prelude, value, cleanup

    def bool_value(self, expr: ast.Expr, value: str) -> str:
        # 数值先判零，再写入 BOOL 的 int 槽位，避免小数或宽整数先被截断。
        source_type = self.type_of(expr)
        if is_numeric(source_type) and source_type.array_size is None:
            return f"(({value}) != 0)"
        return value

    def expr(self, expr: ast.Expr | None) -> str:
        if expr is None:
            return ""
        if isinstance(expr, ast.NumberLiteral):
            return c_number(expr.value)
        if isinstance(expr, ast.NullLiteral):
            return "NULL"
        if isinstance(expr, ast.BoolLiteral):
            return "1" if expr.value else "0"
        if isinstance(expr, ast.StringLiteral):
            return c_string(expr.value)
        if isinstance(expr, ast.FString):
            return self.fstring(expr)
        if isinstance(expr, ast.VarRef):
            builtin = resolve_builtin_const(expr.name, self.checked.uses)
            if builtin is not None:
                return builtin[1]
            enum_value = self.checked.enum_members.get(expr.name.lower())
            if enum_value is not None:
                return f"{enum_value}LL"
            external_const = self.external_const_c_name(expr.name)
            if external_const is not None:
                return external_const
            return self.c_value(expr.name)
        if isinstance(expr, ast.Unary):
            if expr.op == "-" and isinstance(expr.expr, ast.NumberLiteral) and self.type_of(expr.expr).subtype == "LONG":
                raw = expr.expr.value.replace("_", "").lower()
                if raw.lstrip("0") == "9223372036854775808" or raw == "0x8000000000000000":
                    return "(-9223372036854775807LL - 1)"
            value = self.expr(expr.expr)
            if expr.op == "BNOT" and self.type_of(expr.expr).name == "BOOL":
                value = f"(long long)({value})"
            return f"({self.c_unary_op(expr.op)}{value})"
        if isinstance(expr, ast.Deref):
            return f"(*{self.expr(expr.expr)})"
        if isinstance(expr, ast.AddressOf):
            return f"(&{self.c_value(expr.expr.name)})"
        if isinstance(expr, ast.Cast):
            value = self.expr(expr.expr)
            if is_bool(expr.type_spec):
                value = self.bool_value(expr.expr, value)
            return f"({self.c_type(expr.type_spec)})({value})"
        if isinstance(expr, ast.NewContainer):
            return self.new_container(expr)
        if isinstance(expr, ast.Binary):
            return self.binary(expr)
        if isinstance(expr, ast.Index):
            return f"{self.expr(expr.base)}[{self.expr(expr.index)}]"
        if isinstance(expr, ast.AwaitExpr):
            return self.await_expr(expr)
        if isinstance(expr, ast.SyncExpr):
            return self.sync_expr(expr)
        if isinstance(expr, ast.CallExpr):
            return self.call_expr(expr)
        if isinstance(expr, ast.SubRef):
            return self.sub_ref_value(expr)
        raise SonCompileError("未知表达式类型", expr.line_no)

    def new_container(self, expr: ast.NewContainer) -> str:
        """托管容器构造返回拥有值，例如 `NEW LIST OF T` → `sa_vec_new(&ops)`。

        ops 表随构造存进容器自己身上，之后每次搬运元素都查它——所以元素类型必须在这里
        就定下来，这也是 NewContainer 把类型写死在节点里的原因。
        """
        element = expr.type_spec.inner
        if element is None:
            raise SonCompileError(f"{expr.type_spec.name} 缺少元素类型", expr.line_no)
        call = f"{container_new_function(expr.type_spec)}({self.value_ops_ref(element)})"
        return self.owned_call_result(call, expr.type_spec)

    def sub_ref_value(self, expr: ast.SubRef) -> str:
        """@name() 的 C 值：被引用函数的地址擦成 SaSubFn。解析顺序与语义层 sub_ref_type 一致；
        C 函数直接取裸地址、不生成转接函数，这样它原样交回给 C 时仍是那个函数。"""
        if self.checked.subs.get(expr.name.lower()) is not None:
            return f"((SaSubFn){self.sub_c_name(expr.name)})"
        if self.resolve_external_sub(expr.name) is not None:
            return f"((SaSubFn){self.call_c_name(expr.name)})"
        c_func = self.resolve_c_func(expr.name)
        if c_func is not None:
            return f"((SaSubFn){c_func.name})"
        raise SonCompileError(f"@{expr.name}() 找不到可取引用的 SUB 或 C 函数", expr.line_no)

    def binary(self, expr: ast.Binary) -> str:
        if expr.op in {'AND', 'OR'}:
            left_pre, left, left_cleanup = self.expr_with_prelude(expr.left)
            right_pre, right, right_cleanup = self.expr_with_prelude(expr.right)
            if left_pre or right_pre or left_cleanup or right_cleanup:
                result = self.next_temp()
                for line in [*left_pre, f"int {result} = !!({left});", *left_cleanup]:
                    self.add_prelude(line)
                test = result if expr.op == 'AND' else f'!{result}'
                self.add_prelude(f"if ({test}) {{")
                for line in [*right_pre, f"{result} = !!({right});", *right_cleanup]:
                    self.add_prelude(f"    {line}")
                self.add_prelude("}")
                return result
            return f"({left} {'&&' if expr.op == 'AND' else '||'} {right})"
        if expr.op == "**":
            return f"pow({self.expr(expr.left)}, {self.expr(expr.right)})"
        op = {
            "=": "==", "<>": "!=", "AND": "&&", "OR": "||",
            "BAND": "&", "BOR": "|", "BXOR": "^", "SHL": "<<", "SHR": ">>",
        }.get(expr.op, expr.op)
        left_type = self.type_of(expr.left)
        right_type = self.type_of(expr.right)
        if expr.op in {"SHL", "SHR"} and left_type.name == "BOOL":
            return f"((long long)({self.expr(expr.left)}) {op} {self.expr(expr.right)})"
        if expr.op in {"=", "==", "!=", "<>"} and is_string(left_type) and is_string(right_type):
            cmp = f"(strcmp({self.expr(expr.left)}, {self.expr(expr.right)}) == 0)"
            return cmp if op == "==" else f"(!{cmp})"
        if expr.op in {"=", "==", "!=", "<>"} and any(
            is_handle(kind) or is_managed_container(kind) for kind in (left_type, right_type)
        ):
            left = "0" if isinstance(expr.left, ast.NullLiteral) else self.expr(expr.left)
            right = "0" if isinstance(expr.right, ast.NullLiteral) else self.expr(expr.right)
            return f"({left} {op} {right})"
        return f"({self.expr(expr.left)} {op} {self.expr(expr.right)})"

    def call_expr(self, expr: ast.CallExpr) -> str:
        name = expr.name.upper()
        if name == "NUMBER":
            self.require_arg_count(expr, 1)
            return f"sa_number({self.expr(expr.args[0])})"
        if name == "STRING":
            self.require_arg_count(expr, 1)
            arg_type = self.type_of(expr.args[0])
            if is_string(arg_type):
                return self.expr(expr.args[0])
            if is_error(arg_type):
                return f"{self.expr(expr.args[0])}.message"
            if is_symbol(arg_type):
                temp = self.next_temp()
                self.add_prelude(f"char* {temp} = sa_symbol_to_string({self.expr(expr.args[0])});")
                self.add_cleanup(f"free({temp});")
                return temp
            if arg_type.subtype == "LONG" or is_handle(arg_type):
                temp = self.next_temp()
                self.add_prelude(f"char* {temp} = sa_to_string_long((long long){self.expr(expr.args[0])});")
                self.add_cleanup(f"free({temp});")
                return temp
            temp = self.next_temp()
            self.add_prelude(f"char* {temp} = sa_to_string_double({self.expr(expr.args[0])});")
            self.add_cleanup(f"free({temp});")
            return temp
        if self.is_math_function(expr.name, "SQRT"):
            return f"sqrt({self.expr(expr.args[0])})"
        if self.is_math_function(expr.name, "POW"):
            self.require_arg_count(expr, 2)
            if is_symbol(self.type_of(expr)):
                temp = self.next_temp()
                self.add_prelude(f"SaSymbol {temp} = {self.symbol_expr(expr)};")
                self.add_cleanup(f"sa_symbol_free({temp});")
                return temp
            return f"pow({self.expr(expr.args[0])}, {self.expr(expr.args[1])})"
        algebra = self.symbol_algebra_call(expr)
        if algebra is not None:
            return algebra
        string_call = self.string_function_call(expr)
        if string_call is not None:
            return string_call
        net_call = self.net_function_call(expr)
        if net_call is not None:
            return net_call
        file_call = self.file_function_call(expr)
        if file_call is not None:
            return file_call
        desktop_call = self.desktop_function_call(expr)
        if desktop_call is not None:
            return desktop_call
        binary_call = self.binary_function_call(expr)
        if binary_call is not None:
            return binary_call
        container_call = self.managed_container_call(expr)
        if container_call is not None:
            return container_call
        list_call = self.list_function_call(expr)
        if list_call is not None:
            return list_call
        map_call = self.map_function_call(expr)
        if map_call is not None:
            return map_call
        gui_call = self.gui_function_call(expr)
        if gui_call is not None:
            return gui_call
        draw_call = self.draw_function_call(expr)
        if draw_call is not None:
            return draw_call
        c_func = self.resolve_c_func(expr.name)
        if c_func is not None:
            prelude, args, cleanup = self.c_call_args_with_prelude(c_func, expr.args)
            for line in prelude:
                self.add_prelude(line)
            for line in cleanup:
                self.add_cleanup(line)
            if is_sub_ptr(c_func.return_type):
                # C 返回的是具体类型的函数指针，统一擦成 SaSubFn 才能和 SA 侧的函数引用互相赋值、比较
                return f"((SaSubFn){c_func.name}({', '.join(args)}))"
            return f"{c_func.name}({', '.join(args)})"
        sub = self.checked.subs.get(expr.name.lower()) or self.resolve_external_sub(expr.name)
        if sub is not None:
            prelude, args, cleanup = self.call_args_with_prelude(expr.name, expr.args)
            self.adopt_promise_call_args(sub.params, args, cleanup)
            for line in prelude:
                self.add_prelude(line)
            for line in cleanup:
                self.add_cleanup(line)
            if sub.is_async:
                return self.owned_call_result(
                    f"{self.call_c_name(expr.name)}_start({', '.join(args)})",
                    ast.TypeSpec("PROMISE", inner=sub.return_type),
                )
            return self.owned_call_result(f"{self.call_c_name(expr.name)}({', '.join(args)})", sub.return_type)
        indirect = self.callable_call(expr.name, expr.args, expr.line_no)
        if indirect is not None:
            prelude, call, cleanup, return_type = indirect
            for line in prelude:
                self.add_prelude(line)
            for line in cleanup:
                self.add_cleanup(line)
            return self.owned_call_result(call, return_type)
        raise SonCompileError(f"未知内置函数: {expr.name}", expr.line_no)

    def owned_call_result(self, call: str, return_type: ast.TypeSpec) -> str:
        """SUB 返回的 STRING / SYMBOL / PROMISE / 含托管字段的 ENTITY 是调用方独占的资源（被调方 RETURN 时已
        移出或拷了一份）：落到临时量并登记释放，语句结束时 free/release。要接管的消费者（赋值、AWAIT/SYNC、
        RETURN、SYMBOL 建树）用 adopt_temp_cleanup 把释放行摘走就行，不必再拷。裸着返回调用文本的话，
        丢弃返回值的调用会把返回值直接漏掉，entity_copy_lines 逐字段展开还会把调用重复执行好几遍。"""
        managed = self.type_has_managed_resources(return_type) or is_promise(return_type)
        pending = [line for group in reversed(self.cleanup_stack) for line in reversed(group)]
        if pending and not self.async_frame_stack:
            # 语句外层的落地垫负责局部变量；这里只清当前表达式已经生成的临时资源。
            # 参数求值尚未结束时，后一个调用失败也不能丢掉前一个调用交回的拥有值。
            if return_type.name == 'VOID':
                for line in self._wrap_throw_lines([f"{call};"], 0, [f"    {line}" for line in pending]):
                    self.add_prelude(line)
                return ''
            temp = self.next_temp()
            self.add_prelude(f"{self.c_type(return_type)} {temp};")
            for line in self._wrap_throw_lines([f"{temp} = {call};"], 0, [f"    {line}" for line in pending]):
                self.add_prelude(line)
        elif managed:
            temp = self.next_temp()
            self.add_prelude(f"{self.c_type(return_type)} {temp} = {call};")
        else:
            return call
        if managed:
            for line in self.local_resource_cleanup_lines([(temp, return_type)], 0):
                self.add_cleanup(line)
        return temp

    def fstring(self, expr: ast.FString) -> str:
        temp = self.next_temp()
        self.add_prelude(f"SaStringBuilder {temp};")
        self.add_prelude(f"sa_sb_init(&{temp});")
        self.add_cleanup(f"free({temp}.data);")
        for part in expr.parts:
            if isinstance(part, str):
                self.add_prelude(f"sa_sb_append(&{temp}, {c_string(part)});")
            else:
                for line in self.append_expr_to_builder(temp, part):
                    self.add_prelude(line)
        self.add_prelude(f"char* {temp}_result = sa_sb_take(&{temp});")
        self.add_cleanup(f"free({temp}_result);")
        return f"{temp}_result"

    def append_expr_to_builder(self, builder: str, expr: ast.Expr) -> list[str]:
        value = self.expr(expr)
        value_type = self.type_of(expr)
        if is_string(value_type):
            return [f"sa_sb_append(&{builder}, {value});"]
        if is_cptr(value_type) or is_ptr(value_type):
            temp = self.next_temp()
            return [f"char* {temp} = sa_to_string_pointer({value});", f"sa_sb_append(&{builder}, {temp});", f"free({temp});"]
        if is_error(value_type):
            return [f"sa_sb_append(&{builder}, {value}.message);"]
        if is_symbol(value_type):
            temp = self.next_temp()
            return [f"char* {temp} = sa_symbol_to_string({value});", f"sa_sb_append(&{builder}, {temp});", f"free({temp});"]
        if value_type.subtype == "LONG" or is_handle(value_type):
            temp = self.next_temp()
            return [f"char* {temp} = sa_to_string_long((long long){value});", f"sa_sb_append(&{builder}, {temp});", f"free({temp});"]
        temp = self.next_temp()
        return [f"char* {temp} = sa_to_string_double({value});", f"sa_sb_append(&{builder}, {temp});", f"free({temp});"]

    def symbol_expr_with_prelude(self, expr: ast.Expr) -> tuple[list[str], str, list[str]]:
        self.prelude_stack.append([])
        self.cleanup_stack.append([])
        value = self.symbol_expr(expr)
        prelude = self.prelude_stack.pop()
        cleanup = self.cleanup_stack.pop()
        return prelude, value, cleanup

    def symbol_expr(self, expr: ast.Expr) -> str:
        if isinstance(expr, ast.NumberLiteral):
            return f"sa_symbol_const({c_string(expr.value.replace('_', ''))})"
        if isinstance(expr, ast.StringLiteral):
            return f"sa_symbol_const({c_string(expr.value)})"
        if isinstance(expr, ast.VarRef):
            if is_symbol(self.type_of(expr)):
                return f"sa_symbol_clone({self.c_value(expr.name)})"
            return f"sa_symbol_var({c_string(expr.name)})"
        if isinstance(expr, ast.Binary) and expr.op in {"+", "-", "*", "/", "**"}:
            op = "^" if expr.op == "**" else expr.op
            return f"sa_symbol_op('{op}', {self.symbol_expr(expr.left)}, {self.symbol_expr(expr.right)})"
        if isinstance(expr, ast.CallExpr) and self.is_math_function(expr.name, "POW"):
            return f"sa_symbol_op('^', {self.symbol_expr(expr.args[0])}, {self.symbol_expr(expr.args[1])})"
        if isinstance(expr, ast.CallExpr) and is_symbol(self.type_of(expr)):
            value = self.expr(expr)
            # DERIV 等内置和用户 SUB 的返回值都是登记了释放的临时树：直接接管，
            # 不必「克隆一份、原树等语句尾 free」
            if self.cleanup_stack and self.adopt_temp_cleanup(value, ast.TypeSpec("SYMBOL"), self.cleanup_stack[-1]):
                return value
            return f"sa_symbol_clone({value})"
        raise SonCompileError("SYMBOL 只支持变量/数字/+ - * / ** 表达式和 DERIV/SIMPLIFY/SUBST", expr.line_no)
