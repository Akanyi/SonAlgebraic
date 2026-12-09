# 入门

SonAlgebraic 是一门带行号的 BASIC 方言，编译到 C11 再交给本机 C 编译器（或走 native 后端出 LLVM IR）。它要求显式声明类型，可执行代码必须装在子程序里。`DIM` 声明的变量默认可变，`AS VAR` 可以省略。

本章带你跑通第一个程序，再把单文件程序放进项目构建。

## 目录

- [入门](#入门)
  - [目录](#目录)
  - [安装与工具链](#安装与工具链)
  - [第一个程序](#第一个程序)
  - [三条硬规则](#三条硬规则)
    - [一、每一非空行以唯一递增的正整数行号开头](#一每一非空行以唯一递增的正整数行号开头)
    - [二、变量先声明后使用，类型必须写全](#二变量先声明后使用类型必须写全)
    - [三、可执行代码必须包在 SUB 里](#三可执行代码必须包在-sub-里)
  - [逐行剖析](#逐行剖析)
  - [编译与运行](#编译与运行)
  - [创建项目](#创建项目)
  - [交叉编译](#交叉编译)
  - [可选的 SDL3 开发包](#可选的-sdl3-开发包)
  - [下一步](#下一步)

## 安装与工具链

- **Windows**：可以使用 [SADK 安装包](../README.md#安装-sadk)，安装后直接使用 `sonc`。
- **Windows / Linux / macOS 从源码安装**：准备 Python 3.10 或更新版本，在仓库根目录运行 `python -m pip install .`。运行编译器可用 `sonc` 或 `python -m sonalgebraic`；如果系统的 Python 3 命令是 `python3`，将示例里的 `python` 换成 `python3`。

`build` 和 `run` 需要本机工具链：默认 C 后端可以使用 Zig 或平台上的 C 编译器，实验性的 native 后端需要 Clang 或 Zig。`sonc doctor` 检查实际编译、链接以及各标准库的开发依赖，`sonc --version` 显示编译器版本。

## 第一个程序

存成 `hello.sa`：

```basic
10 REM 变量声明区
20 DIM counter AS NUM AS LONG AS VAR
30 DIM message AS STRING AS VAR
40 REM 主程序
50 SUB main AS PUBLIC AS VOID
60 counter = 1
70 message = "Hello from SonAlgebraic!"
80 PRINT message
90 WHILE counter <= 5
100 PRINT F"counter is now: {counter}"
110 counter = counter + 1
120 .ENDWHILE
130 PRINT "loop finished."
140 .ENDSUB
150 REM 入口调用
160 CALL main
170 END
```

跑起来：

```powershell
python -m sonalgebraic run hello.sa
```

输出：

```text
Hello from SonAlgebraic!
counter is now: 1
counter is now: 2
counter is now: 3
counter is now: 4
counter is now: 5
loop finished.
```

## 三条硬规则

这三条不是风格建议，违反会直接编译失败。

### 一、每一非空行以唯一递增的正整数行号开头

行号后跟一个空格，然后是语句。行号定义程序的物理结构，也是诊断信息的定位依据——编译器报错时给的就是这个号。

行号必须递增但不必连续，留间隔方便后续插入。`sonc fmt --renumber` 可以整体重排。

不想手写行号的话，在文件开头写 `USE SYS.LINT AS NONE_NUMBER`，编译器会自动补。

### 二、变量先声明后使用，类型必须写全

`DIM` 必须写出主类型及其所需的子类型。变量默认可变，可以加上 `AS VAR` 显式标明；`DIM message AS STRING` 和 `DIM message AS STRING AS VAR` 等价。

```basic
10 REM counter 是 NUM（数值），子类型是 LONG（长整型）
20 DIM counter AS NUM AS LONG
30 SUB main AS PUBLIC AS VOID
40 counter = 1
50 PRINT counter
60 .ENDSUB
70 CALL main
80 END
```

`DIM counter AS NUM` 会编译失败，因为 `NUM` 必须选定 `LONG`、`DOUBLE` 或 `FLOAT` 子类型。

常量用 `CONST`，必须带初始值，不能加 `AS VAR`：`CONST MAX AS NUM AS LONG = 100`。

### 三、可执行代码必须包在 SUB 里

顶层只允许声明（`USE` / `DIM` / `CONST` / `ENUM` / `FOR ENTITY` / `DECLARE C`）和最后的入口调用。散落在顶层的 `PRINT "Hello"` 会被拒绝。

程序入口固定是 `SUB main AS PUBLIC AS VOID`，由顶层的 `CALL main` 启动。

`END` 标志程序执行终点，**只能写在顶层**。`SUB` 内部想提前退出用 `RETURN`。

## 逐行剖析

回到第一个程序：

| 行 | 作用 |
|---|---|
| `10` `40` `150` | `REM` 注释。可独占一行，也可跟在语句后面 |
| `20` `30` | 全局声明。`AS NUM AS LONG` 指定数值类型及其子类型，`AS VAR` 显式标明可变 |
| `50` | 入口子程序。`AS PUBLIC` 是可见性，`AS VOID` 是返回类型 |
| `60` `70` | 赋值。不需要 `LET`，直接写 |
| `80` | `PRINT` 输出并换行 |
| `90`–`120` | `WHILE` 循环，`.ENDWHILE` 收尾。条件每轮重新求值 |
| `100` | F-string。`F"..."` 前缀，`{}` 里可以放任意表达式 |
| `140` | `.ENDSUB` 结束子程序。注意带点号——块结束符统一是 `.ENDXXX` 形式 |
| `160` | 启动入口 |
| `170` | 程序终点 |

块结束符有两套写法的只有 `IF`：`END IF` 和 `.ENDIF` 完全同义。其余（`.ENDSUB` / `.ENDFOR` / `.ENDWHILE` / `.ENDTRY` / `.ENDENTITY` / `.ENDENUM`）只有点号形式。

## 编译与运行

四个最常用的命令：

```powershell
# 只做语法和语义检查，不生成任何产物
python -m sonalgebraic check hello.sa

# 编译并立即运行
python -m sonalgebraic run hello.sa

# 编译成可执行文件：Windows 下默认是 hello.exe，Linux / macOS 下是 hello
python -m sonalgebraic build hello.sa

# 看看生成的 C 长什么样
python -m sonalgebraic c hello.sa
```

诊断信息会一次报出多个错误，并在源码行下面画出问题位置；编辑器或 CI 可以用 `check --json` 读取结构化诊断。

`build -o <路径>` 可指定输出位置。若程序引用用户模块，生成的中间文件默认放在可执行文件旁的 `<名字>-c/` 目录；加 `--discard-c` 则不保留中间文件。`run` 把可执行文件编译到临时目录后启动，`--` 后的参数原样转发给它。完整 CLI 参考见根 [README](../README.md#cli-命令)。

## 创建项目

```powershell
sonc init hello-project
cd hello-project
sonc check
sonc run
sonc build
```

`init` 生成 `sonalgebraic.toml`、`main.sa` 和 `.gitignore`，默认用目录名作为项目名，可用 `--name` 指定。已有配置或入口文件时，只有显式加 `--force` 才会覆盖。项目配置示例：

```toml
[project]
name = "hello-project"
version = "0.1.0"
entry = "main.sa"
backend = "c"
# target = "x86_64-linux-gnu"

[dependencies]
```

`check`、`c`、`native-ir`、`build`、`run`、`fmt` 都可以省略源文件参数，从当前目录向上找最近的 `sonalgebraic.toml`，使用其中的 `entry`。也可以传入项目根目录或配置文件路径；传入具体 `.sa` 时，以该文件为入口，并从它所在目录向上查找配置。`entry` 的相对路径以项目根目录为基准。

`entry`、`target`、`backend` 也可以放在 `[build]` 下，以 `[project]` 中的值优先。`build` 和 `run` 的 `--target`、`--backend` 可以覆盖项目设置。省略入口参数执行 `build` 时，默认在项目根目录按项目名输出；Windows 目标追加 `.exe`。声明本地包依赖和版本约束的方式见[模块系统](./07-modules.md#声明项目依赖)。

## 交叉编译

编译非本机目标的可执行文件或预编译包需要 Zig。用 `--target` 指定目标平台与架构。以[第一个程序](#第一个程序)的 `hello.sa` 为例，在该文件所在目录构建 Linux 和 Apple Silicon macOS 可执行文件：

```powershell
sonc build hello.sa --target x86_64-linux-gnu -o build/hello-linux
sonc build hello.sa --target aarch64-macos -o build/hello-macos
```

也可以用 `--target x86_64-windows-gnu` 构建 Windows x64 产物。`--target` 同时用于选择 `.slib` 和 `.spkg` 的预编译库。`run` 会在当前系统上启动程序；交叉编译请用 `build`，再把可执行文件和所需的运行库带到匹配的目标系统验证运行。

## 可选的 SDL3 开发包

SDL3 开发包需单独安装。构建实际使用 `SYS.DRAW` 绘制运行时的可执行文件时，C 和 native 后端均需要 **SDL 3.4 或更新版本**的开发文件。只导入 `SYS.DRAW` 或引用其事件常量，以及使用 `check`、`c`、`native-ir` 检查或生成代码，都不需要安装 SDL3。

- **Windows 目标**：解压 [SDL 官方发行包](https://github.com/libsdl-org/SDL/releases)中的 `SDL3-devel-*-VC.zip`，将 `SADK_SDL3_ROOT` 指向包含 `include/SDL3` 和 `lib` 的目录。编译器按目标架构从 `lib/x64`、`lib/x86` 或 `lib/arm64` 读取 `SDL3.lib` 和 `SDL3.dll`。构建会把 DLL 放在可执行文件旁，分发程序时需一同带上。若输出目录已有另一版本的 `SDL3.dll`，请选择匹配的开发包或其他输出目录。
- **Linux / macOS 目标**：安装 SDL3 开发文件和 `pkg-config`，用 `pkg-config --modversion sdl3` 确认版本。交叉编译时将 `PKG_CONFIG_LIBDIR` 指向目标平台的 `sdl3.pc` 所在目录；使用目标 sysroot 时同时配置 `PKG_CONFIG_SYSROOT_DIR`，并避免 `PKG_CONFIG_PATH` 混入宿主机的库。运行时，目标系统必须能加载对应的 SDL3 动态库。

配置之后，可以在仓库根目录运行绘制示例：

```powershell
# Windows：改成你的开发包解压目录
$env:SADK_SDL3_ROOT = 'C:\SDKs\SDL3-3.4.0'
python -m sonalgebraic run examples/platform/draw_canvas.sa
```

Linux / macOS 上配置好开发包后直接运行最后一条命令。若构建失败，运行 `sonc doctor` 查看 `SYS.DRAW` 一项；交叉编译时加上与构建相同的 `--target` 和 `--backend`。更多说明见 [SYS.DRAW](./08-stdlib.md#sysdraw-桌面-2d-绘制)。

## 下一步

按需要挑：

| 想做的事 | 去哪 |
|---|---|
| 查语法、类型、运算符、控制流 | [第 2 章 语言基础](./02-language-basics.md) |
| 写函数、传参、返回值 | [第 3 章 子程序](./03-subroutines.md) |
| 定义结构体、枚举、数组 | [第 4 章 复合类型](./04-composite-types.md) |
| 处理错误、玩符号求导 | [第 5 章 错误处理与符号代数](./05-errors-and-symbols.md) |
| 调 C 函数、用指针 | [第 6 章 指针与 C FFI](./06-pointers-and-ffi.md) |
| 拆分模块、打包发布 | [第 7 章 模块系统](./07-modules.md) |
| 查标准库 API | [第 8 章 标准库](./08-stdlib.md) |
| 看生成的 C 是什么样 | [第 9 章 实现说明](./09-implementation-notes.md) |

仓库的 [examples/](../examples/README.md) 按主题组织示例，模块库与程序入口、自动与交互运行方式都有说明。想一次性确认工具链正常，跑这个：

```powershell
python -m sonalgebraic run examples/showcase/language_tour.sa
```
