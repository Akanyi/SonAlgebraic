# 模块系统

`USE` 是 SonAlgebraic 唯一的模块加载方式。本章覆盖内置模块与用户模块的区别、解析顺序、导出规则和分离编译。C 头文件的引入（`USEC` / `USELIB`）属于 FFI，见[第 6 章](./06-pointers-and-ffi.md#c-ffi-声明)。

## 目录

- [USE 语法](#use-语法)
- [两类模块](#两类模块)
- [模块解析顺序](#模块解析顺序)
- [命名空间是强制的](#命名空间是强制的)
- [编写可被引用的模块](#编写可被引用的模块)
- [导出规则](#导出规则)
- [循环依赖](#循环依赖)
- [链接依赖的递归汇总](#链接依赖的递归汇总)
- [声明项目依赖](#声明项目依赖)
- [打包分发](#打包分发)

## USE 语法

```
USE <模块路径> AS <别名>
```

模块路径用点号分层。`USE` 必须写在顶层声明区，和其他语句一样带行号。

```basic
10 USE SYS.MATH AS M
20 USE SYS.STRING AS S
30 DIM area AS NUM AS DOUBLE AS VAR
40 SUB main AS PUBLIC AS VOID
50 area = M.PI * M.POW(2.0, 2.0)
60 PRINT F"area={area} tag_len={S.LENGTH("circle")}"
70 .ENDSUB
80 CALL main
90 END
```

别名可以任取。`USE SYS.MATH AS WHATEVER` 之后就用 `WHATEVER.PI`。

`USE` 本身不产生任何运行时开销——SA 禁止模块级裸代码，所以加载模块不会隐式执行任何初始化。一切逻辑只由显式的 `CALL` 触发。

## 两类模块

这是理解模块系统的关键分界，两类的编译方式**完全不同**：

| | 内置 `SYS.*` | 用户模块 |
|---|---|---|
| 来源 | 编译器内建 | 你写的 `.sa` 文件 / `.slib` / `.spkg` |
| 编译方式 | 编译期直接 lowering | 源码分离编译，匹配的预编译库可直接链接 |
| 产物 | 无独立符号，无头文件 | `sa_user_<模块>.h` 配合生成的 C 文件或预编译库 |
| 符号命名 | 直接落到 runtime 函数或 C 标准库 | `sa_mod_<模块>_*` 前缀 |

内置模块共 12 个：`SYS.MATH`、`SYS.IO`、`SYS.STRING`、`SYS.NET`、`SYS.FILE`、`SYS.DESKTOP`、`SYS.BINARY`、`SYS.LIST`、`SYS.MAP`、`SYS.GUI`、`SYS.DRAW`、`SYS.LINT`。它们的 API 见[第 8 章](./08-stdlib.md)。

内置模块的调用被编译期直接翻译掉。`M.PI` 变成字面量，`M.POW(x, y)` 变成 C 的 `pow(x, y)`，`S.LENGTH(s)` 变成 runtime 的 `sa_str_length(s)`。**不会**生成 `sa_sys_math.h` 这类头文件，别名只活在编译期的符号表里。

用户模块才走真正的分离编译，生成的头文件和 `sa_mod_*` 符号是稳定接口——反向 FFI（C 程序调用 SA 编译出的动态库）依赖它。细节见[第 9 章](./09-implementation-notes.md#模块的两条不同路径)。

## 模块解析顺序

`USE STATSLIB AS ST` 按以下顺序查找：

1. **当前源码目录下的 `.sa` 文件**
   - `USE MATHLIB AS LIB` → 找 `mathlib.sa`
   - `USE DATA.MODELS AS DATA` → 优先 `data/models.sa`，回退 `data_models.sa`
2. **同名 `.slib` 包**——如 `mathlib.slib`，分层模块同样优先 `data/models.slib`，回退 `data_models.slib`
3. **`--pkg` 或项目配置提供的 `.spkg` 包内模块**——按包的 `module_to_package` 映射查找

模块名大小写不敏感，文件名按小写查找。包外引用子模块时使用全名，例如 `USE MYLIB.MATH AS M`；包内的 `USE MATH AS M` 优先解析为同包的 `MYLIB.MATH`（若包中有该模块）。

## 命名空间是强制的

`USE SYS.MATH AS M` 之后，该文件内**绝对不能**直接写 `POW(...)`，必须写 `M.POW(...)`。

这条规则没有例外，好处是多个模块有同名函数时永远不会冲突，读代码时也一眼能看出某个调用来自哪里。唯一不需要前缀的是语言内置的 `NUMBER()` / `STRING()` 和 `SYMBOL` 的四个代数函数。

## 编写可被引用的模块

被引用的模块和普通程序结构一样，只是**不定义 `SUB main`**，也没有顶层的 `CALL main` / `END`：

<!-- doctest: skip 模块文件不含 SUB main，单独检查会报缺少入口 -->
```basic
10 CONST SCALE AS NUM AS DOUBLE = 2.5
20 SUB twice(value AS NUM AS DOUBLE) AS PUBLIC AS NUM AS DOUBLE
30 RETURN value * SCALE
40 .ENDSUB
```

存成 `mathlib.sa`，旁边的程序就能用：

<!-- doctest: skip 依赖同目录的 mathlib.sa，单文件检查解析不到该模块 -->
```basic
10 USE MATHLIB AS LIB
20 DIM answer AS NUM AS DOUBLE AS VAR
30 SUB main AS PUBLIC AS VOID
40 answer = LIB.SCALE + LIB.twice(4.0)
50 PRINT answer
60 .ENDSUB
70 CALL main
80 END
```

这一对就是仓库里的 `examples/modules/basic/mathlib.sa` 和同目录 `main.sa`，可以直接跑：

```powershell
python -m sonalgebraic run examples/modules/basic/main.sa
```

注意 `SUB twice(...) AS PUBLIC AS NUM AS DOUBLE` 的修饰符顺序：参数列表在前，然后是可见性，最后是返回类型。

## 导出规则

模块支持在 `SUB`、顶层 `CONST` 和 `FOR ENTITY` 上使用 `AS PUBLIC` / `AS PRIVATE` 控制可见性：

| 声明 | 导出结果 |
|---|---|
| `SUB ... AS PUBLIC` | 进模块头文件，外部可调用 |
| `SUB ... AS PRIVATE` 或不写 | 模块私有 |
| `CONST ... AS PUBLIC` 或不写 | 导出为 `extern` 常量 |
| `CONST ... AS PRIVATE` | 模块私有，生成为 `static` 存储 |
| `FOR ENTITY AS Name [AS PUBLIC]` | 导出为 C `typedef struct` |
| `FOR ENTITY AS Name AS PRIVATE` | 模块私有，不进入模块头文件 |
| `DIM` 全局变量 | 模块私有，**不导出**（不支持 `PUBLIC`/`PRIVATE` 修饰符） |

`PUBLIC` 导出的子程序、常量和实体字段不能公开引用当前模块的 `PRIVATE ENTITY`。跨模块 `ENTITY` 目前主要面向 C 后端，native 后端的跨 C ABI 聚合布局仍在推进中。

## 循环依赖

递归加载时检测，`A -> B -> A` 会直接报出完整链路而不是栈溢出：

```text
模块循环依赖: A -> B -> A
```

## 链接依赖的递归汇总

模块内部写的 `USELIB` 会被递归汇总到最终链接命令里。这样 FFI 依赖只声明在模块中时不会被漏掉——引用方不需要知道被引用模块链接了什么库。

出于安全考虑，`USELIB` 的值会进入 C 编译器命令行，而它可能来自第三方包的源码，所以只接受纯库名（字母数字和 `_ . + -`）以及不以 `-` 开头的库文件路径。`USELIB "-fplugin=./evil.so"` 这种会被当成编译器选项、在构建期加载任意插件的写法直接报错。

依赖模块使用 `SYS.DRAW` 绘制时，最终可执行文件也需要[按目标配置 SDL3](./01-getting-started.md#可选的-sdl3-开发包)。这类模块可以作为源码包或静态包分发。

## 声明项目依赖

单文件构建可以重复传 `--pkg`，例如 `sonc check app.sa --pkg deps/mathlib.spkg`。项目可把依赖放进 `sonalgebraic.toml`：

```toml
[dependencies]
mathlib = { path = "deps/mathlib.spkg", version = "^1.2.0" }
```

`path` 相对于配置文件所在目录，`version` 用于检查包的版本，可以单独写成 `mathlib = "^1.2.0"`，也可以用 `{ path = "deps/mathlib.spkg" }` 只指定路径。未指定路径时，先在 `--pkg` 提供的包里查找同名包，再依次查项目根目录、`deps/`、`packages/` 下的 `mathlib.spkg`。未指定路径且没有对应的 `.spkg` 时，项目根目录或 `src/` 下的同名 `.sa` / `.slib` 也能满足依赖。版本检查针对 `.spkg`，所有依赖都从本地解析。

版本约束支持精确版本、`^`、`~` 和比较式，例如 `">=1.2.0, <2.0.0"`。同名包版本冲突或多个包提供同名模块时，检查、构建和打包会报错。

## 打包分发

模块可以打包成两种格式分发：

| 格式 | 定位 | 规范 |
|---|---|---|
| `.slib` | `sonc slib` 打包一个根模块及其递归依赖，保留 SA 源码与生成的 C 接口，可附带静态库或动态库 | [第 10 章](./10-slib-format.md) |
| `.spkg` | `sonc pack` 打包一个或多个模块，可递归收入依赖包，可附带目标平台二进制或用 `--no-source` 省略根包源码 | [第 11 章](./11-spkg-format.md) |

两种格式都是带 `manifest.json` 的 zip 包。构建时优先选用与 `--target` 匹配的预编译库；没有匹配的二进制时，使用包内可编译的源码，或在缺少源码时报出可用目标。

两种包都会核对 `hashes` 中声明的 SHA-256 摘要，并检查参与编译、链接的文件是否有对应条目。`.slib` 格式 v3 还要求所有模块的 `export_hashes`，从包内源码重新提取导出接口核对；`sonc check` 也会报告校验失败。没有文件摘要的 v1 / v2 `.slib` 仍可加载，但会给出警告；缺少接口摘要的旧 v3 包须[重新打包](./10-slib-format.md#版本与兼容性)。

`.spkg` 另有一组解包安全检查：拒绝绝对路径 / `..` / 冒号 / 反斜杠绕过（zip 路径穿越），拒绝 Windows 保留设备名（`CON` / `NUL` / `COM1`，含带扩展名的 `NUL.sa`）。

> 摘要可用于发现包内容损坏或不一致；两种格式都没有发布者签名。
