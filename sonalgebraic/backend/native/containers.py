from __future__ import annotations

from ...analysis.builtin_effects import ArgumentEffect, builtin_effect
from ...analysis.resource_traits import (
    container_new_function,
    handle_close_owned_function,
    handle_drop_prefix,
    handle_drop_value_function,
    preset_value_ops,
)
from ...analysis.typesys import STRING, describe_type, is_managed_handle, is_string, resolve_managed_container_function
from ...core import ast
from ...core.errors import SonCompileError
from ...core.names import split_module_member
from .base import LLVMValue, NativeGenBase


_ELEMENT_IN_MEMBERS = {"PUSH", "INSERT", "SET", "PUSH_MOVE", "INSERT_MOVE", "SET_MOVE"}
_POINTER_VALUE_OPS = {
    "STRING": ("sa_strdup", "free"),
    "SYMBOL": ("sa_symbol_clone", "sa_symbol_free"),
    "SUB": ("sa_callable_retain", "sa_callable_release"),
}


class ContainersMixin(NativeGenBase):
    """Lower typed, owned containers to the shared vec/dict runtime."""

    def container_value_ops_ref(self, element: ast.TypeSpec) -> str:
        preset = preset_value_ops(element)
        if preset is not None:
            self.use_runtime(preset)
            return f"@{preset}"

        # The callable element's signature does not affect its retain/release ABI.
        key = (element.name, element.subtype)
        name = f"@.sa_ops_{(element.subtype or element.name).lower()}"
        if key not in self.container_value_ops:
            self.container_value_ops[key] = self.container_value_ops_definition(name, element)
        return name

    def container_value_ops_definition(self, name: str, element: ast.TypeSpec) -> list[str]:
        value_type = self.c_abi_type(element)
        # The offset from null is sizeof(value_type), emitted in pointer-width bytes.
        size = f"ptr getelementptr ({value_type}, ptr null, i32 1)"
        copy_fn, drop_fn = f"{name}_copy", f"{name}_drop"
        callbacks: list[str] = []
        copyable = 1
        pointer_ops = _POINTER_VALUE_OPS.get(element.name)
        if pointer_ops is not None:
            clone, release = pointer_ops
            self.use_runtime(clone)
            self.use_runtime(release)
            callbacks.extend([
                f"define internal void {copy_fn}(ptr %target, ptr %source) {{",
                "  %value = load ptr, ptr %source",
                f"  %copy = call ptr @{clone}(ptr %value)",
                "  store ptr %copy, ptr %target",
                "  ret void",
                "}",
                f"define internal void {drop_fn}(ptr %slot) {{",
                "  %value = load ptr, ptr %slot",
                f"  call void @{release}(ptr %value)",
                "  store ptr null, ptr %slot",
                "  ret void",
                "}",
            ])
        elif element.name == "ERROR":
            self.use_runtime("sa_set_error")
            self.use_runtime("sa_error_clear")
            # The runtime passes uninitialized destination storage to copy callbacks.
            callbacks.extend([
                f"define internal void {copy_fn}(ptr %target, ptr %source) {{",
                "  store %SaError zeroinitializer, ptr %target",
                "  call void @sa_set_error(ptr %target, ptr %source)",
                "  ret void",
                "}",
            ])
            drop_fn = "@sa_error_clear"
        elif is_managed_handle(element):
            drop = handle_drop_value_function(element)
            self.use_runtime(drop)
            copyable, copy_fn, drop_fn = 0, "null", f"@{drop}"
        else:
            raise SonCompileError(f"native 后端暂不支持托管容器元素 {describe_type(element)}")
        return [
            f"{name} = private constant %SaValueOps {{ {size}, i32 {copyable}, ptr {copy_fn}, ptr {drop_fn} }}",
            *callbacks,
        ]

    def new_container(self, expr: ast.NewContainer) -> LLVMValue:
        kind = expr.type_spec
        assert kind.inner is not None
        function = container_new_function(kind)
        self.use_runtime(function)
        ops = self.container_value_ops_ref(kind.inner)
        result = self.next_temp()
        self.emit(f"  {result} = call i64 @{function}(ptr {ops})")
        self.register_temp_cleanup(result, kind)
        return LLVMValue("i64", result, kind)

    def managed_container_call(self, expr: ast.CallExpr) -> LLVMValue | None:
        signature = resolve_managed_container_function(
            expr, self.checked.uses, self.current_symbols(), self.checked.entities,
        )
        if signature is None:
            return None
        params, result_type = signature
        split = split_module_member(expr.name)
        assert split is not None
        member = split[1].upper()
        function = f"{handle_drop_prefix(params[0])}_{member.lower()}"

        if member == "CLOSE":
            function = handle_close_owned_function(params[0])
            args = [f"ptr {self.lvalue_ptr(expr.args[0])}"]
        else:
            inputs = len(params) - 1 if member in _ELEMENT_IN_MEMBERS else len(params)
            args = []
            for arg, param in zip(expr.args[:inputs], params):
                value = self.cast_value(self.expr(arg), param)
                args.append(f"{value.type_name} {value.value}")
            if member in _ELEMENT_IN_MEMBERS:
                effect = builtin_effect(expr.name, self.checked.uses)
                assert effect is not None
                move = effect.argument(len(params) - 1) is ArgumentEffect.MOVE
                source = self.container_element_input(expr.args[-1], params[-1], move)
                args.append(f"ptr {source}")
            elif member in {"GET", "TAKE", "BORROW"}:
                return self.container_element_output(function, args, result_type, borrow=member == "BORROW")
            elif member == "KEYS":
                args.append(f"ptr {self.container_value_ops_ref(STRING)}")

        self.use_runtime(function)
        abi_type = self.c_abi_type(result_type)
        result = self.next_temp()
        self.emit(f"  {result} = call {abi_type} @{function}({', '.join(args)})")
        if abi_type == "i32":
            return self.i32_status(result)
        if member == "KEYS":
            self.register_temp_cleanup(result, result_type)
        return LLVMValue(abi_type, result, result_type)

    def container_element_input(self, expr: ast.Expr, kind: ast.TypeSpec, move: bool) -> str:
        # Only the runtime can tell if the move succeeded. A resource moves from its
        # original slot, which the runtime clears on success and leaves alone on failure.
        if move and self.type_has_managed_resources(kind):
            return self.lvalue_ptr(expr)
        if kind.name == "SYMBOL" and self.type_of_expr(expr).name != "SYMBOL":
            value = self.symbol_expr(expr)
            self.register_temp_cleanup(value.value, kind)
        else:
            value = self.cast_value(self.expr(expr), kind)
        abi_type = self.c_abi_type(kind)
        raw = value.value
        if abi_type == "i32":
            raw = self.next_temp()
            self.emit(f"  {raw} = zext i1 {value.value} to i32")
        source = self.alloca(abi_type)
        self.emit(f"  store {abi_type} {raw}, ptr {source}")
        return source

    def container_element_output(
        self, function: str, args: list[str], kind: ast.TypeSpec, *, borrow: bool,
    ) -> LLVMValue:
        abi_type = self.c_abi_type(kind)
        slot = self.alloca(abi_type)
        self.use_runtime(function)
        call = self.next_temp()
        empty = "zeroinitializer"
        if kind.name == "ERROR":
            empty = f"{{ i32 0, ptr {self.string_ptr('ERR_NONE')}, ptr null, i32 0, ptr null }}"
        if borrow:
            if is_string(kind):
                empty = "@.sa_empty"
            self.emit(f"  store {abi_type} {empty}, ptr {slot}")
            self.emit(f"  {call} = call ptr @{function}({', '.join(args)})")
            found, selected = self.next_temp(), self.next_temp()
            self.emit(f"  {found} = icmp ne ptr {call}, null")
            self.emit(f"  {selected} = select i1 {found}, ptr {call}, ptr {slot}")
            slot = selected
        else:
            self.emit(f"  store {abi_type} {empty}, ptr {slot}")
            self.emit(f"  {call} = call i32 @{function}({', '.join([*args, f'ptr {slot}'])})")
            if is_string(kind):
                # GET/TAKE give the caller an owning string even when lookup fails.
                found = self.i32_status(call)
                missing = self.unique_label("container_missing")
                done = self.unique_label("container_out")
                self.emit(f"  br i1 {found.value}, label %{done}, label %{missing}")
                self.emit(f"{missing}:")
                self.use_runtime("sa_strdup")
                empty = self.next_temp()
                self.emit(f"  {empty} = call ptr @sa_strdup(ptr @.sa_empty)")
                self.emit(f"  store ptr {empty}, ptr {slot}")
                self.emit(f"  br label %{done}")
                self.emit(f"{done}:")

        result = self.next_temp()
        self.emit(f"  {result} = load {abi_type}, ptr {slot}")
        if abi_type == "i32":
            return self.i32_status(result)
        if not borrow:
            self.register_temp_cleanup(result, kind)
        return LLVMValue(abi_type, result, kind)
