# SonAlgebraic Package Format (.spkg)

版本：1

`.spkg` 是 SonAlgebraic 的多模块、自包含包格式。一个 `.spkg` 文件是一个 zip 压缩包，内含一个或多个 SonAlgebraic 模块、可选的预编译二进制、可选的原生 C 库依赖，以及描述这些内容的 `manifest.json`。

## 目录

- [设计目标](#设计目标)
- [文件布局](#文件布局)
- [manifest.json](#manifestjson)
  - [顶层字段](#顶层字段)
  - [package](#package)
  - [bundled_packages](#bundled_packages)
  - [modules](#modules)
  - [module_to_package](#module_to_package)
  - [dependency_graph](#dependency_graph)
  - [dependency_constraints](#dependency_constraints)
  - [hashes](#hashes)
- [模块命名](#模块命名)
- [解包安全](#解包安全)
- [构建时选择逻辑](#构建时选择逻辑)
- [FFI 与原生库](#ffi-与原生库)
- [打包与消费](#打包与消费)
- [最小示例](#最小示例)
- [版本与兼容性](#版本与兼容性)

## 设计目标

- **自包含**：发布者可把 `.spkg` 依赖递归打入一个文件，消费者不需要联网解析这些包。
- **源码与二进制共存**：可以只发源码、只发二进制，或两者都发。
- **按 target 选择**：格式可以描述多个平台和架构；`sonc pack` 每次为根包生成一个 target 的预编译产物，递归收入的依赖保留各自已有的 target。
- **多模块分发**：与单根模块的 [`.slib`](./10-slib-format.md) 相比，`.spkg` 使用包命名空间和包级依赖信息。

## 文件布局

以下是包含多个目标二进制和一个依赖包的布局示意。每次 `sonc pack` 为根包生成一个目标的预编译库。

```text
mylib.spkg (zip)
├── manifest.json
└── packages/
    ├── mylib/                         # 根包（is_root=true）
    │   ├── src/
    │   │   ├── __init__.sa            # 模块 MYLIB
    │   │   └── math.sa                # 模块 MYLIB.MATH
    │   ├── generated/
    │   │   ├── sa_user_mylib.h
    │   │   └── sa_user_mylib_math.h
    │   ├── binaries/
    │   │   ├── x86_64-windows-gnu/
    │   │   │   ├── sa_user_mylib.dll
    │   │   │   ├── libsa_user_mylib_x86_64_windows_gnu.dll.a
    │   │   │   ├── sa_user_mylib_math.dll
    │   │   │   └── libsa_user_mylib_math_x86_64_windows_gnu.dll.a
    │   │   └── x86_64-linux-gnu/
    │   │       ├── libsa_user_mylib.so
    │   │       └── libsa_user_mylib_math.so
    │   └── native/                    # 可选：包依赖的 C 原生库
    │       └── x86_64-linux-gnu/
    │           └── libcurl.so
    └── base/                          # 被 bundle 进来的依赖
        ├── src/
        │   ├── __init__.sa            # 模块 BASE
        │   └── io.sa                  # 模块 BASE.IO
        ├── generated/
        │   └── ...
        └── binaries/
            └── ...
```

## manifest.json

### 顶层字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `format` | string | 固定值 `"sonalgebraic-spkg"` |
| `version` | integer | 格式版本，当前为 `1` |
| `package` | object | 根包元数据 |
| `bundled_packages` | array | 所有被 bundle 的包，包含根包和依赖 |
| `modules` | array | 包内所有模块的详细信息 |
| `module_to_package` | object | 模块名到包名的映射 |
| `dependency_graph` | object | 包名 → 直接依赖的包名列表 |
| `dependency_constraints` | object | 可选；包名 → 依赖名及其版本约束 |
| `hashes` | object | 包内文件的 SHA-256 摘要，覆盖清单引用的所有源码、头文件和库 |

### package

```json
{
  "name": "mylib",
  "version": "1.2.3",
  "description": "Standard utilities",
  "author": "LANS",
  "license": "MIT"
}
```

`sonc pack` 可从 `sonalgebraic.toml` 读取包版本、描述、作者和许可证；显式 `--version`、`--description`、`--author`、`--license` 优先。未设置时，包版本默认 `"0.1.0"`，描述、作者和许可证为空串。

### bundled_packages

每个元素描述一个包：

```json
{
  "name": "mylib",
  "version": "1.2.3",
  "is_root": true,
  "path": "packages/mylib",
  "artifacts": {
    "source": true,
    "binary": true,
    "headers": true,
    "targets": ["x86_64-windows-gnu", "x86_64-linux-gnu"]
  },
  "native_libs": [
    {
      "name": "libcurl",
      "targets": {
        "x86_64-linux-gnu": {
          "so": "packages/mylib/native/x86_64-linux-gnu/libcurl.so"
        }
      }
    }
  ]
}
```

`artifacts` 字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `source` | bool | 是否包含 `.sa` 源码 |
| `binary` | bool | 是否包含至少一个 target 的预编译产物 |
| `headers` | bool | 是否包含生成的头文件（`sonc pack` 生成二进制时会一起写入） |
| `targets` | array | 已提供二进制的 target 列表 |

### modules

每个元素描述一个模块：

```json
{
  "name": "MYLIB.MATH",
  "package": "mylib",
  "source": "packages/mylib/src/math.sa",
  "header": "packages/mylib/generated/sa_user_mylib_math.h",
  "binaries": {
    "x86_64-windows-gnu": {
      "kind": "dynamic",
      "dll": "packages/mylib/binaries/x86_64-windows-gnu/sa_user_mylib_math.dll",
      "import_lib": "packages/mylib/binaries/x86_64-windows-gnu/libsa_user_mylib_math_x86_64_windows_gnu.dll.a"
    },
    "x86_64-linux-gnu": {
      "kind": "dynamic",
      "so": "packages/mylib/binaries/x86_64-linux-gnu/libsa_user_mylib_math.so"
    }
  }
}
```

`binaries` 按 target 组织。`kind` 可选 `static` 或 `dynamic`：

- `dynamic` 下使用 `dll`（Windows）、`so`（Linux）、`dylib`（macOS），Windows 还需 `import_lib`。
- `static` 下使用 `lib`，值为 `.a` 或 `.lib` 的路径。

`sonc pack` 为预编译模块记录以下元数据；纯源码包没有这些字段，`binaries` 为空对象：

| 字段 | 说明 |
|---|---|
| `dependencies` | 模块的用户模块依赖（模块名列表）。无 `.sa` 源码时从这里递归加载依赖模块 |
| `link_libs` | 模块声明的链接库 |
| `runtime_features` | 最终可执行文件还需链接的 SonAlgebraic 运行时功能 |
| `exports` | 公开 `SUB`、`CONST`、`ENTITY` 的接口描述。纯二进制模块靠它做类型检查 |
| `export_hash` | 导出接口的 `sha256:<hex>` 摘要。存在时，从 `.sa` 源码或 `exports` 重建接口对照 |

`source`、`header` 和二进制条目的路径可写为 `packages/<包名>/...`，也可相对于所属包的目录。`sonc pack` 对根包使用短路径（如 `src/math.sa`），对收入的依赖统一使用 `packages/<包名>/...`。使用 `--no-source` 时，不记录根包模块的 `source`。

### module_to_package

```json
{
  "MYLIB": "mylib",
  "MYLIB.MATH": "mylib",
  "BASE": "base",
  "BASE.IO": "base"
}
```

### dependency_graph

```json
{
  "mylib": ["base"],
  "base": []
}
```

传入的 `.spkg` 以及它们内含的依赖一起收入新包；依赖图会合并，根包记录直接收入的包名。

### dependency_constraints

项目目录打包时，会将 `sonalgebraic.toml` 中对依赖包声明的版本约束写入清单，并保留已收入的包的传递约束。例如：

```json
{
  "mylib": { "base": "^1.2.0" }
}
```

打包和使用多个包时会一起检查已解析包的版本约束；同名包的不同版本不能共存，多个包提供同名模块也会报错。

### hashes

包内文件的 sha256 摘要，值固定是 `sha256:` 前缀的十六进制串。键有两种形式：

```json
{
  "src/math.sa": "sha256:85416de4d2...",
  "packages/base/src/io.sa": "sha256:2c26b46b68..."
}
```

- **不以 `packages/` 开头**：相对**根包目录**解析，即拼成 `packages/<根包名>/<键>`。`sonc pack` 为根包文件生成这种短路径。
- **以 `packages/` 开头**：直接作为解包目录下的路径。bundle 进来的依赖包必须用这种形式，否则会被错误地拼上根包名。

解析规则是纯字符串的，不看磁盘上哪个文件存在——同一个键在任何情况下都指向同一个对象，否则反查覆盖率时会出漏洞。

校验在解包时进行：

- 只接受 `sha256:` 前缀，其他算法报 `不支持的 hash 格式`。
- 键指向的文件不存在报 `.spkg hash 文件不存在`；摘要不匹配报 `.spkg hash 校验失败`。
- **反查**：`modules[*].source`、`header`、`binaries` 和 `bundled_packages[*].native_libs` 引用的每个文件都必须已通过摘要校验；这也包括纯二进制包的头文件和各个 target 的二进制。

## 模块命名

模块名使用大写，按包路径组织：

- 包根模块：`__init__.sa` → 模块名 = 包名大写，例如 `packages/mylib/src/__init__.sa` → `MYLIB`。
- 包子模块：`src/` 下的子目录或文件，例如 `packages/mylib/src/math.sa` → `MYLIB.MATH`。
- 跨包使用子模块时写全名，例如 `USE MYLIB.MATH AS M`。在 `MYLIB` 包内，`USE MATH AS M` 优先解析为 `MYLIB.MATH`。

## 解包安全

加载器先读 `manifest.json` 检查格式和版本，再逐项检查路径并解包，随后校验文件摘要。校验失败会报编译错误，包内容不会用于构建。

**zip 路径检查**。处理路径分隔符后，拒绝绝对路径、`..` 段、冒号以及解析到解包目录之外的路径。

**Windows 保留设备名**。拒绝 `CON` / `NUL` / `PRN` / `AUX` / `COM1`–`COM9` / `LPT1`–`LPT9`，**含带扩展名的形式**（`NUL.sa` 在 Windows 上仍然解析成设备）。否则写入会打到设备而不是磁盘。

**摘要校验**。见[上文的 hashes 规则](#hashes)，含反查。

**`USELIB` 值的白名单**。`USELIB` 的值会进入 C 编译器命令行，而它可以来自第三方包的源码，所以只接受纯库名（字母数字和 `_ . + -`）以及不以 `-` 开头的库文件路径。像 `USELIB "-fplugin=./evil.so"` 这种会被当成编译器选项、在构建期加载任意插件的写法直接报错。

**解包目录隔离**。每个 `.spkg` 解到自己的目录，名字是 `<stem>-<路径摘要前12位>`。只用文件名命名的话，`a/lib.spkg` 和 `b/lib.spkg` 会解到同一个坑里互相覆盖。

摘要可用于发现内容损坏或不一致；`.spkg` 没有发布者签名。

## 构建时选择逻辑

对于每个被引用的模块，编译器按以下顺序决策：

1. 如果当前 `--target` 在 `module.binaries` 中存在对应条目，优先使用二进制：
   - `kind=dynamic`：链接 import lib / `.so` / `.dylib`；构建时把模块动态库复制到可执行文件目录。
   - `kind=static`：链接静态库。
2. 如果没有匹配的库，但包允许使用源码且该模块有源文件，则回退到源码编译。
3. 都不满足时，诊断会列出请求的目标和可用的 target。

## FFI 与原生库

`.spkg` 内的 `native_libs` 与 SA 语法 `USELIB` 配合使用：

<!-- doctest: skip 只是 FFI 声明片段，不含 SUB main -->
```basic
10 USEC "curl/curl.h" AS CURL_H
20 USELIB "curl" AS CURL_LIB
30 DECLARE C SUB CURL_H.curl_easy_init() AS CPTR
```

- `USEC` 生成 `#include`。
- `USELIB "curl"` 先在当前 `.spkg` 的 `native_libs` 中查找名为 `curl` 的库，按当前 target 链接实际路径；如果找不到，按系统库处理（例如 `-lcurl`）。
- `sonc pack` 可以保留依赖包中已经声明的 `native_libs`，不会根据 `USELIB` 自动把系统库收入根包。应用仍需满足系统库等包外依赖。

## 打包与消费

```powershell
# 默认：源码包
python -m sonalgebraic pack examples/modules/basic/mathlib.sa -o build/mathlib.spkg

# 源码加 Linux x64 静态库（交叉构建需要 Zig）
python -m sonalgebraic pack examples/modules/basic/mathlib.sa --binary --target x86_64-linux-gnu -o build/mathlib-linux.spkg

# 只发布当前目标的动态库、头文件和接口元数据
python -m sonalgebraic pack examples/modules/basic/mathlib.sa --dynamic --no-source -o build/mathlib-dynamic.spkg
```

`--binary` 与 `--dynamic` 互斥；`--no-source` 必须和其中一个一起使用，它只省略根包的源码，收入的依赖包保留自己的文件。动态包不支持使用进程内运行时功能的模块（例如 `SYS.NET`、`SYS.DRAW`）；这类模块请选择源码包或静态包。绘制模块仍由可执行文件构建阶段[链接 SDL3](./01-getting-started.md#可选的-sdl3-开发包)。

`pack` 接受单个 `.sa` 或库源码目录；在库项目内也可省略路径来打包项目目录。`--module` 可指定包名。重复 `--pkg` 或在项目的 [`[dependencies]`](./07-modules.md#声明项目依赖) 声明本地 `.spkg`，可以将依赖打入新包。

应用用 `USE MATHLIB AS LIB` 引用上面的包，并通过 `sonc check app.sa --pkg build/mathlib.spkg` 检查，或用 `sonc build app.sa --pkg build/mathlib.spkg` 构建。示例应用目录中若有同名的 `mathlib.sa` 或 `mathlib.slib`，它们会优先于 `.spkg` 被找到。

## 最小示例

用上面的默认命令打包时，单个文件成为包的根模块，得到的 zip 只有两个条目：

```text
mathlib.spkg
├── manifest.json
└── packages/
    └── mathlib/
        └── src/
            └── __init__.sa
```

完整的 `manifest.json`（这是 `sonc pack` 的真实输出）：

```json
{
  "format": "sonalgebraic-spkg",
  "version": 1,
  "package": {
    "name": "mathlib",
    "version": "0.1.0",
    "description": "",
    "author": "",
    "license": ""
  },
  "bundled_packages": [
    {
      "name": "mathlib",
      "version": "0.1.0",
      "is_root": true,
      "path": "packages/mathlib",
      "artifacts": { "source": true, "binary": false, "headers": false, "targets": [] },
      "native_libs": []
    }
  ],
  "modules": [
    {
      "name": "MATHLIB",
      "package": "mathlib",
      "source": "src/__init__.sa",
      "binaries": {}
    }
  ],
  "module_to_package": { "MATHLIB": "mathlib" },
  "dependency_graph": {},
  "hashes": {
    "src/__init__.sa": "sha256:85416de4d26c08c3b447f295fb69a9957cc2c47bafd4080da7f5386178792f3f"
  }
}
```

单包独立打包时 `dependency_graph` 为空对象。`hashes` 包含唯一的源码文件；附带头文件、预编译二进制或原生库时，也会检查这些文件的摘要，见[反查规则](#hashes)。

## 版本与兼容性

- 格式版本 `1` 为当前版本，加载器只接受 `1`。
- 预编译库需要匹配消费者的目标和 ABI。保留 `.sa` 源码可让其他目标回退到源码编译。
