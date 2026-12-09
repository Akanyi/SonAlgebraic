# SonAlgebraic

SonAlgebraic 是一个小语言编译器。完整文档见 [docs/](./docs/)：[入门](./docs/01-getting-started.md)、[语言基础](./docs/02-language-basics.md)、[标准库](./docs/08-stdlib.md)。

默认链路：`.sa` 源码 → C11 → 原生可执行文件。也可选择实验性 native 后端，直接生成 LLVM IR。

生成的 C 会在对应位置内联 SA 源码注释，例如：

```c
/* SA 40: PRINT message */
sa_print_string(sa_message);
```

## 目录

- [快速开始](#快速开始)
- [安装 SADK](#安装-sadk)
- [项目配置](#项目配置)
- [特性概览](#特性概览)
- [CLI 命令](#cli-命令)
  - [检查源码](#检查源码)
  - [编译并运行](#编译并运行)
  - [重排行号](#重排行号)
  - [编译可执行文件](#编译可执行文件)
  - [只生成 C 代码](#只生成-c-代码)
  - [只生成 LLVM IR](#只生成-llvm-ir)
  - [打包 .slib](#打包-slib)
  - [打包 .spkg](#打包-spkg)
  - [交叉编译](#交叉编译)
  - [检查工具链](#检查工具链)
- [诊断系统](#诊断系统)
- [示例程序](#示例程序)
- [语言文档](#语言文档)
- [测试](#测试)
- [当前支持](#当前支持)
- [当前限制](#当前限制)

## 快速开始

```powershell
python -m sonalgebraic build examples/basics/hello.sa -o build/hello.exe
build/hello.exe
```

只生成 C：

```powershell
python -m sonalgebraic c examples/basics/hello.sa -o build/hello.c
```

完整特性演示：

```powershell
python -m sonalgebraic run examples/showcase/language_tour.sa
```

## 安装 SADK

Windows 用户可从 [GitHub Releases](https://github.com/Akanyi/SonAlgebraic/releases/latest) 下载 SADK 安装包，无需安装 Python。需要从源码构建安装包时：

```powershell
python installer/build_installer.py               # 在线版，约 17 MB
python installer/build_installer.py --bundle-zig  # 离线版，约 72 MB，自带 x64 Zig
```

产物在 `build/installer/`，包含冻结后的 `sonc.exe`、文档、示例和 VSCode 语法高亮扩展。向导里可以选：加入 PATH、关联 `.sa` 文件和右键菜单、把扩展装进 VSCode 用户扩展目录。

`sonc build` / `run` 需要一个 C 编译器。**在线版**在向导里提供「下载并安装 Zig C 工具链」（约 92 MB，官方源 + SHA-256 校验），进入任务页时会先扫一遍 PATH：本机已经有 gcc / clang / zig 就默认不勾，没有才自动勾上。**离线版**把 x64 的 Zig 直接打进了安装包，装的时候不联网，任务默认勾选（ARM64 机器上仍回退到在线下载）。两种包装进 `SADK\toolchain\` 的 zig 不写系统环境变量也能被 `sonc` 找到。

装完确认一下：

```powershell
sonc doctor
```

Linux、macOS 或从源码使用时，可在仓库根目录执行 `python -m pip install .`，或直接运行 `python -m sonalgebraic`。带 `SYS.DRAW` 绘制调用的程序要另外安装 [SDL3 开发包](./docs/08-stdlib.md#sysdraw-桌面-2d-绘制)；SADK 安装包不内置 SDL3。

构建和发布流程见 [installer/README.md](./installer/README.md)。

## 项目配置

```sh
sonc init demo
cd demo
sonc check
sonc run
```

`init` 创建 `main.sa`、`sonalgebraic.toml` 和 `.gitignore`。项目配置可设定入口、后端、目标平台和本地 `.spkg` 依赖；`check` / `build` / `run` 可省略源码路径，显式 CLI 参数优先。配置字段及依赖示例见[入门](./docs/01-getting-started.md)。

## 特性概览

- 复古但严格的强制行号语法；可用 `USE SYS.LINT AS NONE_NUMBER` 省略手写行号，编译时自动补齐。
- 稳定 C 后端：`.sa -> C11 -> 原生可执行文件`，生成 C 中保留 SA 源码注释方便定位。
- 实验 native 后端：`.sa -> LLVM IR -> 原生可执行文件`，与 C 后端平行开发。
- `SUB` / `CALL` / `RETURN` / `IF` / `ELSE IF` / `ELSE` / `END IF` / `.ENDIF` / `GOTO` / `GOSUB` 等控制流。
- `FOR ... TO ... STEP` / `WHILE` 结构化循环。
- `NUM`、`STRING`、`BOOL`、`ERROR`、`SYMBOL`、`ENTITY`、`HANDLE AS Kind`、`CPTR`、`PTR TO T` 类型，以及方括号定长数组 `DIM xs[N]`（值类型和 STRING 元素）。
- `TRUE` / `FALSE` / `NULL` 字面量；十六进制、科学计数法、下划线分隔的数值字面量。
- 位运算 `BAND` / `BOR` / `BXOR` / `BNOT` / `SHL` / `SHR`。
- 非 `VOID` 返回值函数、参数、`AS REF` 引用传参（含基于完整 IF/ELSE 的返回路径分析）。
- `ENTITY` 支持嵌套结构、字段访问和托管字段生命周期，包括 `STRING` 和 `SYMBOL` 的深拷贝。
- `SCOPE` / `.ENDSCOPE` 提供显式的局部作用域。托管资源用 `f=` 只读借用、`m=` 移交所有权；可复制的托管值用 `=` 深拷贝。移走后再用、借用期间改源都是编译错误。
- `LIST OF T` / `MAP OF T` 是自动析构的有类型容器，可保存精确 `LONG`、字符串或托管资源。
- `ERROR` / `TRY` / `CATCH` / `THROW` 结构化异常处理。
- `ASYNC SUB` / `PROMISE OF T` / `AWAIT` / `SYNC` 无栈协程：C/native 双后端，共用事件循环、异步网络与错误传播，详见[异步章节](./docs/12-async.md)。
- `ENUM` 枚举；[标准库](./docs/08-stdlib.md)提供数学、字符串、网络、文件、桌面控件和 2D 绘制模块。
- `SYMBOL` 完整代数：表达式树捕获、求导 `DERIV`、化简 `SIMPLIFY`、代入 `SUBST`、数值求值 `EVAL`。
- 字符串操作 `SYS.STRING`：LENGTH / CONCAT / SLICE / FIND / UPPER / LOWER / REPLACE / TRIM。
- 用户模块分离编译、头文件导出、模块循环依赖诊断。
- `.slib` 单模块包，支持源码包、静态库、动态库。
- `.spkg` 多模块包，支持源码、按目标选择的二进制产物、递归打包依赖与 hash 校验。
- C FFI：`USEC`、`USELIB`、`DECLARE C`、不透明指针和 typed pointer。
- 多错误诊断：`check/c/build/run` 都会先预检，输出源码下划线。
- VSCode 语法高亮扩展：见 [editors/vscode/](./editors/vscode/)。
- 原生网络栈：HTTP/HTTPS、DNS、TCP client/server、TLS client stream、UDP（含 IPv4 广播接收）和二进制 `BUFFER` 数据包；C/native 后端共用同一运行时。
- Windows 原生系统交互：WinHTTP、Schannel、UTF-8 文件路径、消息框、系统打开和 Unicode 文本剪贴板。

> 语言特性的完整参考在 [docs/](./docs/)，本 README 只列工具链相关内容。

## CLI 命令

### 检查源码

```powershell
python -m sonalgebraic check app.sa
```

`check` 只解析和做语义检查，不生成 C，也不调用 C 编译器。需要包时同样可以传 `--pkg`：

```powershell
python -m sonalgebraic check app.sa --pkg build/mathlib.spkg
```

`check` 会尽量一次输出多个错误，并标出对应源码位置：

```text
examples/broken.sa:4:10 error: [SA 40] 变量未声明: missing
40 PRINT missing
         ^^^^^^^
```

`c`、`build`、`run` 也会先执行同一套诊断预检，失败时不会继续生成 C 或调用 C 编译器。

### 编译并运行

```powershell
python -m sonalgebraic run examples/basics/hello.sa
```

`run` 会编译到临时目录后执行生成的程序，并返回程序退出码。`--` 之后的参数会原样转发给被编译的程序：

```powershell
python -m sonalgebraic run app.sa --backend c -- --verbose input.txt
```

### 重排行号

```powershell
python -m sonalgebraic fmt app.sa --renumber 10
```

`fmt` 会重排非空行的行号，空行原样保留。默认原地写回，也可以用 `-o` 输出到另一个文件：

```powershell
python -m sonalgebraic fmt app.sa -o build/app.formatted.sa --renumber 20
```

`USE SYS.LINT AS NONE_NUMBER` 的无行号源码也可以直接 `fmt`，会按 `--renumber` 的步长补齐行号，把草稿固化成带行号的正式源码。

### 编译可执行文件

```powershell
python -m sonalgebraic build app.sa -o build/app.exe
```

默认使用稳定 C 后端。实验性 native 后端可以通过 `--backend native` 启用：

```powershell
python -m sonalgebraic build app.sa -o build/app.exe --backend native
```

native 后端已覆盖数值（含 `FLOAT`）、字符串、数组/指针、SYMBOL、ERROR/TRY、GOSUB、ENTITY、C FFI、用户模块、托管容器和 `SYS.DRAW`，并通过手写 LLVM IR 实现异步状态机；构建需要 `clang` 或 `zig`。外部模块的 ENTITY ABI 仍需按目标平台验证；异步按值参数等边界见[第 12 章](./docs/12-async.md#126-native-后端的实现与边界)。

带用户模块时会生成一个 C 项目目录，里面包含主程序 C、模块 C、模块头文件和 `sa_runtime.h/.c`：

```powershell
python -m sonalgebraic build examples/modules/basic/main.sa -o build/use_user_module.exe
build/use_user_module.exe
```

### 只生成 C 代码

```powershell
python -m sonalgebraic c examples/modules/basic/main.sa -o build/use_user_module_project
```

只生成 C 时也可以引用 `.spkg`：

```powershell
python -m sonalgebraic c app.sa -o build/app_project --pkg build/mathlib.spkg
```

生成的 C 按需带入运行时。网络、文件、容器、GUI 和绘制等功能整块取舍；字符串、异常、SYMBOL 代数、控制台 IO 等公共实现按符号依赖引入。只引用 `SYS.DRAW` 的事件常量时不会引入 SDL3。

### 只生成 LLVM IR

```powershell
python -m sonalgebraic native-ir examples/basics/hello.sa -o build/hello.ll
```

`native-ir` 不要求本机已有 LLVM 工具链，只为单文件程序生成 LLVM IR 文本。含用户模块时，用 `build --backend native` 构建并保留中间文件。

### 打包 .slib

```powershell
# 源码包
python -m sonalgebraic slib examples/modules/statistics/statslib.sa -o build/statslib.slib

# 带静态二进制库
python -m sonalgebraic slib examples/modules/statistics/statslib.sa -o build/statslib_binary.slib --binary

# 带动态库（Windows DLL + import lib / Linux .so / macOS .dylib）
python -m sonalgebraic slib examples/modules/statistics/statslib.sa -o build/statslib_dynamic.slib --dynamic
```

### 打包 .spkg

`.spkg` 是自包含的多模块包格式，详细规范见 [docs/11-spkg-format.md](./docs/11-spkg-format.md)。

```powershell
# 单文件包（会作为包的根模块）
python -m sonalgebraic pack examples/modules/basic/mathlib.sa -o build/mathlib.spkg

# 目录包（将自己的库源码目录打包为多个子模块）
python -m sonalgebraic pack path/to/mypkg -o build/mypkg.spkg
```

编译时引用：

```powershell
python -m sonalgebraic build app.sa -o build/app.exe --pkg build/mathlib.spkg
```

### 交叉编译

需要安装 `zig`：

```powershell
python -m sonalgebraic slib examples/modules/statistics/statslib.sa -o build/statslib_linux.slib --binary --target x86_64-linux-gnu
python -m sonalgebraic build app.sa -o build/app_linux --target x86_64-linux-gnu
```

### 检查工具链

```powershell
python -m sonalgebraic doctor
sonc doctor --backend native
```

`doctor` 显示 SADK 安装和编译器路径，并用当前目标和后端编译、链接小型探针。它分别检查 `SYS.NET` 和 TLS、`SYS.DESKTOP`、`SYS.GUI`、`SYS.DRAW`，报告缺少的开发文件、库或配置项。检查不启动 GUI、不联网，也不运行生成的程序。缺少 SDL3 或 GTK3 时，基础工具链仍可报告就绪。

可用 `--target` 和 `--backend` 覆盖项目设置。若找到 `sonalgebraic.toml`，也会报告无效的配置、找不到的入口和本地包依赖问题。`doctor` 是诊断命令，成功生成报告时返回 `0`，各项是否就绪请看报告正文。

## 诊断系统

SonAlgebraic 的 CLI 会在 `check`、`c`、`build`、`run` 前先执行诊断预检。发现错误时会停止后续编译动作，并尽量一次输出多条错误。

示例：

```text
examples/broken.sa:2:4 error: [SA 20] F-string 缺少右花括号
20 PRINT F"broken {x"
   ^^^^^^^^^^^^^^^^^^

examples/broken.sa:3:4 error: [SA 30] 无法解析的语句: ELSE
30 ELSE
   ^^^^

examples/broken.sa:4:10 error: [SA 40] 变量未声明: missing
40 PRINT missing
         ^^^^^^^
```

当前诊断策略：

- 语法错误会做轻量恢复：将出错行临时视为 `REM`，继续解析后续行。
- 语义检查会 best-effort 逐语句收集错误，例如多个未声明变量、多个赋值类型不兼容。
- 下划线列号是启发式推断，常见变量名和无法解析语句能较准确定位。
- 遇到结构性大错误时仍可能只能输出部分错误，比如缺失 `.ENDSUB` 或模块本身无法解析。
- 依赖模块内的错误会指向那个模块自己的文件和行，不会被安到主文件的同号行上。
- 诊断文案统一按 UTF-8 输出，管道、重定向和 CI 日志里都不会变成本地代码页乱码。
- `file:行:列` 里的行是**物理行号**，编辑器 ctrl+click、problem matcher 直接可用；SA 逻辑行号（10/20/30…）放在消息开头的 `[SA n]` 里，两者都在，不用二选一。
- 如果 C 编译阶段仍然报错（通常意味着 codegen bug 或 FFI 声明与实际不符），报错末尾会利用生成 C 里的 `/* SA nnn: ... */` 注释，把 C 错误位置映射回可能对应的 SA 源码行。

## 示例程序

完整入口、运行条件和学习顺序见 [examples/README.md](./examples/README.md)。目录按主题组织：

| 目录 | 内容 |
|---|---|
| `basics/` | 输出、子程序、分支、数组循环、字符串、错误和控制台输入 |
| `data/` | 实体、深拷贝、列表和字典 |
| `pointers/`、`ffi/` | 指针、堆内存与 C 函数调用 |
| `symbolic/` | 表达式树、符号代数、流体表达式及 PDE 残差 |
| `modules/` | 四个自包含项目，每个目录含 `main.sa` 与配套库 |
| `platform/` | 文件、剪贴板、消息框、原生控件和 2D 绘制 |
| `network/`、`async/` | TLS/HTTP、Promise 基础与异步回显 |
| `showcase/` | 综合语言演示 |

`examples/catalog.json` 统一登记自动程序、交互/联网程序、构建依赖和库模块，测试与安装包据此检查。桌面绘制从[交互画布示例](./examples/platform/draw_canvas.sa)开始。构建产物放在 `build/`。

快速确认当前工具链：

```powershell
python -m sonalgebraic check examples/showcase/language_tour.sa
python -m sonalgebraic run examples/showcase/language_tour.sa
```

## 语言文档

语言本身的语法、语义和标准库都在 [docs/](./docs/)。这里只放工具链相关的内容，避免同一件事两边各写一份。

| 想查的东西 | 去哪 |
|---|---|
| 语法、类型、运算符、控制流 | [语言基础](./docs/02-language-basics.md) |
| `SUB`、传参、`AS REF`、`GOSUB` | [子程序](./docs/03-subroutines.md) |
| `ENTITY`、`ENUM`、数组、`HANDLE` | [复合类型](./docs/04-composite-types.md) |
| `TRY` / `CATCH` / `THROW`、`SYMBOL` 代数 | [错误处理与符号代数](./docs/05-errors-and-symbols.md) |
| 指针、`CAST`、`USEC` / `USELIB` / `DECLARE C` | [指针与 C FFI](./docs/06-pointers-and-ffi.md) |
| `USE` 解析顺序、模块导出规则 | [模块系统](./docs/07-modules.md) |
| `SYS.*` 标准库 API | [标准库](./docs/08-stdlib.md) |
| 生成的 C 是什么样、资源清理、异常实现 | [实现说明](./docs/09-implementation-notes.md) |
| `.slib` / `.spkg` 包格式规范 | [.slib](./docs/10-slib-format.md) / [.spkg](./docs/11-spkg-format.md) |

## 测试

测试基于 pytest，按主题拆分在 `tests/` 下。先装开发依赖：

```powershell
pip install -e .[dev]
```

运行全量回归：

```powershell
python -m pytest
```

需要 C 工具链的测试用标记隔离，CI 上没有编译器时可以跳过：

```powershell
# 纯单元测试，不需要任何 C 编译器
python -m pytest -m "not e2e and not ffi"

# 只跑反向 FFI（C 调 SA 编译出的动态库），需要 gcc
python -m pytest -m ffi
```

测试模块按主题组织：

- `test_codegen.py`：解析 + 语义检查后断言生成的 C 源码。
- `test_semantics.py`：行号、声明、返回路径、alias 等语义约束的负例。
- `test_diagnostics.py`：多错误收集、源码下划线、语法恢复。
- `test_packaging.py`：模块分离编译、`.slib` 三态、`.spkg` 打包/hash/路径安全、循环依赖。
- `test_cli.py`：`check` / `run` / `fmt` 退出码与诊断输出。
- `test_e2e.py`（`e2e` 标记）：`hello.sa`、`entity_strings.sa` 真正编译运行。
- `test_examples.py`：示例清单全覆盖、导航链接、模块依赖、C/native 双后端构建，以及隔离目录内自动示例输出。
- `test_draw.py`：绘制句柄语义、C/native 单文件与模块构建、像素与事件回归。真实 SDL3 测试需要先配置开发包，使用软件渲染即可，无需桌面交互。
- `test_ffi_reverse.py`（`ffi` 标记）：C 程序 `#include` 头并链接调用 SA 编译出的 DLL，验证反向 FFI。
- `test_regressions.py`：审计发现的缺陷回归，含两条结构性防护——
  - runtime 头文件与实现的一致性：codegen 会发射的每个 `sa_*` 都必须在 `RUNTIME_HEADER` 里有声明，防止模块模式下退化成隐式声明；
  - C / native 双后端差分：同一份 `.sa` 用两个后端各跑一遍比对 stdout，专门抓「两边都能跑但结果不同」的偏差（`e2e` 标记）。
- `test_ondemand_runtime.py`：运行时按需注入。守两头——**别多塞**（`PRINT "hi"` 不能带上 SYMBOL 求导代码）和**别少塞**（每个示例都真过一遍 C 编译器）。注入不足会直接编译失败而不是静默出错，所以后者是这里最硬的防线。另有两条不依赖编译器的自检：片段拼回去必须逐行等于原 `RUNTIME_IMPL`，以及没有任何片段引用无处定义的符号。

缺少对应 C 工具链时，`e2e` / `ffi` 测试会自动 skip 而不是失败。

安装包另有一套 super smoke，从 exe 装起，把整套 SDK 过一遍再卸干净：

```powershell
python installer/smoke.py --with-zig --integration
```

它测的是「用户双击安装包之后拿到的东西」——冻结产物有没有漏模块、安装布局对不对、只靠自带 zig 能不能编译、卸载后 PATH 有没有精确还原。这几类问题从源码测试里看不出来，所以它没有接进 pytest。详见 [installer/README.md](./installer/README.md)。

## 当前支持

- 强制递增行号；`USE SYS.LINT AS NONE_NUMBER` 可省略手写行号
- `DIM` / `CONST`
- `SUB ... .ENDSUB`
- `CALL` / `END`
- `PRINT` / `F"...{expr}..."`
- `IF ... THEN` / `END IF`
- `GOTO ::label` / `::label`
- `RETURN`
- `USE SYS.IO AS IO` / `IO.INPUT`
- `CLS`
- `NUMBER()` / `STRING()`
- 非 `VOID` 返回值 `SUB`
- 子程序参数与 `AS REF`
- 局部 `DIM` / `CONST`
- `FOR ENTITY AS ...` / `.ENDENTITY` 基础结构体和值字段访问
- `ENTITY` 字符串字段初始化、整体赋值深拷贝、局部/全局释放
- 局部 `STRING` / `SYMBOL` / `ERROR` 常规路径清理
- `ERROR` / `TRY CALL ... TRACEBACK ERROR AS ...` / `CATCH` / `THROW`
- `GOSUB ::label` / 无参 `RETURN`（C 后端使用纯 C 的整数返回栈 + `switch` 分发）
- `SYMBOL` 基础符号树捕获、打印、求导、化简、代入和求值，支持 `**` 幂运算
- `PTR TO <类型>`、`^` 解引用、`@` 取址、`CAST`
- 名义化原生句柄 `HANDLE AS <Kind>`；文件、缓冲区、流、UDP、窗口与纹理等资源可绑定到作用域
- `USE SYS.MATH AS <任意别名>` 的数学常量、`POW` 和数值 `SQRT`；`**` 作为语言级幂运算符
- `USE SYS.IO AS <任意别名>` 的 `<别名>.INPUT`
- `SYS.BINARY`：BUFFER 创建/切片/复制、HEX、大小端 U16/U32/U64、校验和
- `SYS.LIST`：动态列表，支持 `LIST OF T` 和显式关闭的 `LIST` / `STR_LIST` 句柄
- `SYS.MAP`：字符串键字典，支持 `MAP OF T` 和显式关闭的 `MAP` / `STR_MAP` 句柄；`KEYS` 获取独立键快照
- `SYS.GUI`：原生窗口 GUI（WINDOW/BUTTON/LABEL/TEXTBOX），轮询式 `WAIT_EVENT` 事件循环，control id 分发，无需回调；Windows 用 Win32，Linux/macOS 有 GTK3 开发文件时自动启用 GTK 后端
- [`SYS.DRAW`](docs/08-stdlib.md#sysdraw-桌面-2d-绘制)：Windows、Linux、macOS 的高 DPI 绘制窗口、透明 2D 图元、纹理和键鼠输入；C / native 均支持，构建绘制程序需要 SDL3
- `SYS.NET`：HTTP/HTTPS、DNS、TCP client/server、TLS client stream、UDP（含 IPv4 广播接收）、字符串与 `BUFFER` 收发
- `SYS.FILE`：文件句柄文本与 `BUFFER` 读写、定位/关闭、文本便捷读写、存在性、目录、删除、当前目录和绝对路径
- `SYS.DESKTOP`：Windows 消息框、系统打开路径/URL、Unicode 文本剪贴板
- 用户模块 `USE MATHLIB AS LIB` 分离编译和头文件导出
- 用户模块循环依赖诊断
- 模块内 `USELIB` 递归汇总参与最终链接
- `.sa` 模块可编译为 `.slib` 包，被另一个 `.sa` 通过 `USE` 引用
- `.slib --binary` 打包目标平台静态库
- `.slib --dynamic` 打包目标平台动态库
- `.spkg` 多模块自包含包，支持 `sonc pack` 和 `sonc build --pkg`，并校验 hash / 安全解包
- FFI：`USEC`、`USELIB`、`DECLARE C`、`CPTR`
- CLI 多错误诊断和源码下划线
- `sonc fmt --renumber` 行号重排

## 当前限制

- 用户模块支持 `PUBLIC` / `PRIVATE` 的 `SUB`、`CONST` 和 `ENTITY`；跨模块传递复杂 ENTITY 时仍需核对目标平台的 ABI。
- 动态库 `.slib` 当前要求运行时可执行文件与 DLL/SO/dylib 同目录（或对应 `rpath` 目录）。
- 动态 `.slib` 暂不支持依赖进程内运行时状态的模块（如 `SYS.DRAW`、网络和文件）；这类模块可用源码或静态 `.slib`。
- FFI 当前支持 C 函数调用、`CPTR` 不透明指针和 `PTR TO <类型>` 类型指针；C struct 字段访问、回调、字符串所有权转换等需要后续扩展。
- 非本机 `--target` 需要 `zig`。
- `SYMBOL` 超越函数直接建树的表层语法还没接入；幂求导内部会生成 `LOG(...)` 节点。`DERIV` 已覆盖 `EVAL` / `SIMPLIFY` 支持的全部六个函数（LOG/EXP/SIN/COS/TAN/SQRT）。
- 局部声明是块作用域：`IF` / `FOR` / `WHILE` / `CATCH` 块内的 `DIM` 在块外不可见（与生成 C 的 `{ }` 一致），兄弟分支可以声明同名变量，但不允许遮蔽外层已有的同名局部。
- 数组常量下标越界在编译期报错；变量下标越界仍是运行期未定义行为，不做边界检查。
- MSVC 支持仍需要完整验证；`GOSUB` 本身已不再依赖 GCC/Clang 的 label-address 扩展。
- 裸 `HANDLE` 是可复制的资源 token，需调用对应的关闭函数；支持托管的 kind 可以绑定到作用域。详见[标准库资源管理约定](./docs/08-stdlib.md#资源管理约定)。
- 裸 `HANDLE AS LIST` / `HANDLE AS MAP` 的数值元素按 `DOUBLE` 存储；需要精确 64 位整数时，用 `LIST OF LONG` / `MAP OF LONG`。
- BUFFER 返回值必须直接赋给 `HANDLE AS BUFFER` 变量（或从同类型 SUB 直接 RETURN），不能匿名嵌套进参数/F-string；否则无法显式 CLOSE。
- POSIX TLS/HTTPS 需要 OpenSSL 开发文件和 `libssl` / `libcrypto`；Windows 使用系统 Schannel，不要求外部 TLS SDK。
- `SYS.DESKTOP` 的非 Windows 实现当前返回失败并提供 `LAST_ERROR()`，不会拼 shell 命令执行用户输入。
- `SYS.GUI` 在 Linux/macOS 依赖 GTK3 开发文件（`pkg-config` + `gtk+-3.0`，如 `libgtk-3-dev`）；未安装时编译仍成功，但 GUI 函数运行时返回失败并提供 `LAST_ERROR()`。交叉编译目标不启用 GTK 后端。
