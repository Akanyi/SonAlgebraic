# SonAlgebraic Library Format (.slib)

格式版本：3（同时接受版本 1、2；旧版 v3 包的重新打包说明见[版本与兼容性](#版本与兼容性)）

`.slib` 是 SonAlgebraic 的单模块库包格式。一个 `.slib` 文件是一个 zip 压缩包，内含一个根模块（及其递归依赖的用户模块）的 SA 源码副本、生成的 C 源码与头文件、可选的目标平台静态库或动态库，以及描述这些内容的 `manifest.json`。

与多模块、面向分发的 [`.spkg`](./11-spkg-format.md) 相比，`.slib` 更轻量，定位是「单个模块编译产物的打包单元」。`.spkg` 在概念上可以视为多个 `.slib` 的聚合。

## 目录

- [设计目标](#设计目标)
- [三种打包形态](#三种打包形态)
- [文件布局](#文件布局)
- [manifest.json](#manifestjson)
  - [顶层字段](#顶层字段)
  - [units](#units)
  - [archives](#archives)
  - [hashes](#hashes)
  - [export_hashes](#export_hashes)
- [文件命名规则](#文件命名规则)
- [加载与链接逻辑](#加载与链接逻辑)
- [打包命令](#打包命令)
- [版本与兼容性](#版本与兼容性)

## 设计目标

- **单模块聚焦**：一个 `.slib` 对应一个根模块；根模块通过 `USE` 引用的其他用户模块会一并打进同一个包。
- **预编译库可选**：包保留源码，可以附带目标平台的静态库或动态库。
- **自带 C 产物**：源码形态也预先生成好 C 源码和头文件，引用方无需重新跑代码生成即可参与本机 C 编译链接。
- **跨平台二进制**：静态/动态形态按 `--target` 归一化命名，可交叉编译后打入对应 target 目录。

## 三种打包形态

`manifest.json` 的 `kind` 字段标识打包形态，三者互斥：

| kind | 触发方式 | 包内额外产物 | 引用方行为 |
|---|---|---|---|
| `source` | 默认 | 无新生成的库 | 编译包内 `c/*.c`，并链接依赖单元自带的匹配库（如有） |
| `static` | `--binary` | `lib/<target>/*.a` | 命中 target 时链接 `.a` |
| `dynamic` | `--dynamic` | `lib/<target>/` 下 DLL/SO/dylib（Windows 另含 import lib） | 命中 target 时链接动态库；构建会把动态库放到可执行文件旁 |

`--binary` 和 `--dynamic` 不能同时使用。

## 文件布局

```text
statslib.slib (zip)
├── manifest.json
├── sources/
│   ├── statslib.sa                    # 根模块 STATSLIB 源码副本
│   └── statslib_util.sa               # 依赖子模块 STATSLIB.UTIL（如有）
├── c/
│   ├── sa_user_statslib.c             # 生成的模块 C 源码
│   └── sa_user_statslib_util.c
├── include/
│   ├── sa_user_statslib.h             # 生成的模块头文件
│   └── sa_user_statslib_util.h
└── lib/                               # 有预编译库时存在
    └── x86_64-windows-gnu/
        ├── libsa_user_statslib_x86_64_windows_gnu.a        # static
        │                                                   # 或 dynamic:
        ├── sa_user_statslib.dll
        └── libsa_user_statslib_x86_64_windows_gnu.dll.a    # Windows import lib
```

`--binary` 和 `--dynamic` 以根模块命名新建库，构建时会纳入从源码编译的模块单元。依赖若来自预编译 `.slib`，源码包或静态包可在 `lib/<target>/` 保留该依赖库，由单元级 `archives` 记录。动态包不接受这类依赖。

## manifest.json

### 顶层字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `format` | string | 固定值 `"sonalgebraic-slib"` |
| `version` | integer | 格式版本，当前为 `3`；加载时兼容 `1` / `2` |
| `root_module` | string | 根模块名（大写），如 `"STATSLIB"` |
| `kind` | string | `"source"` / `"static"` / `"dynamic"` |
| `target` | string \| null | 二进制形态的归一化 target；`source` 形态为 `null` |
| `units` | array | 包内所有模块单元的清单 |
| `archives` | object | target → 二进制条目映射；`source` 形态为空对象 |
| `hashes` | object | 包内成员路径 → `sha256:<hex>` 文件摘要。v3 **必填** |
| `export_hashes` | object | 模块名 → `sha256:<hex>` 导出接口摘要。v3 **必填** |

### units

`units` 数组每个元素描述一个模块单元，路径均为 zip 内相对路径：

```json
{
  "module": "STATSLIB",
  "source_entry": "sources/statslib.sa",
  "h_entry": "include/sa_user_statslib.h",
  "runtime_features": [],
  "c_entry": "c/sa_user_statslib.c"
}
```

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `module` | string | 是 | 模块名（大写） |
| `source_entry` | string | 是 | SA 源码在包内的路径 |
| `h_entry` | string | 是 | 生成的头文件路径 |
| `runtime_features` | array | 是 | 该单元需要的 runtime 特性切片，如 `["net", "tls"]` |
| `c_entry` | string | 否 | 生成的 C 源码路径。**来自二进制 `.slib` 的依赖单元没有 C 源码，此字段缺失** |
| `archives` | object | 否 | 单元级预编译产物。依赖单元本身来自二进制包时，把它的产物挂在单元上带走 |

### archives

顶层 `archives` 按 target 记录根模块的预编译库；源码包中为空。二进制条目的 `kind` 与顶层 `kind` 一致。

静态库（`kind=static`）：

```json
{
  "x86_64-windows-gnu": {
    "kind": "static",
    "entry": "lib/x86_64-windows-gnu/libsa_user_statslib_x86_64_windows_gnu.a"
  }
}
```

动态库（`kind=dynamic`）：

```json
{
  "x86_64-windows-gnu": {
    "kind": "dynamic",
    "dll": "lib/x86_64-windows-gnu/sa_user_statslib.dll",
    "import_lib": "lib/x86_64-windows-gnu/libsa_user_statslib_x86_64_windows_gnu.dll.a"
  }
}
```

- `dynamic` 在 Linux/macOS 下用 `dll` 字段承载 `.so` / `.dylib`（字段名固定为 `dll`），且无 `import_lib`。
- Windows 动态库必须同时含 `dll` 与 `import_lib`：链接传 import lib，运行时加载 `.dll`。

### hashes

`sonc slib` 为 `manifest.json` 以外的每个文件记录 SHA-256 摘要。键是 zip 内路径，值是 `sha256:` 前缀的十六进制串：

```json
{
  "hashes": {
    "sources/statslib.sa": "sha256:9f86d0…",
    "c/sa_user_statslib.c": "sha256:2c26b4…",
    "include/sa_user_statslib.h": "sha256:fcde2b…"
  }
}
```

加载时的校验规则：

- **v3 的 `hashes` 必须是非空对象**，整个清单缺失或为空会报 `.slib v3 必须带 hashes 清单`。
- v1 / v2 包没有文件摘要清单时，加载器会警告并跳过文件摘要校验。
- 只接受 `sha256:` 前缀，其他算法报 `不支持的 hash 格式`。
- 摘要不匹配报 `.slib hash 校验失败`；条目指向的文件不在包里报错。
- **反查**：`units` 里所有 `source_entry` / `c_entry` / `h_entry`，以及单元级和顶层 `archives` 引用的静态库、动态库和导入库，都必须出现在 `hashes` 里。少一条就报 `.slib 缺少 hash 声明`，即使该二进制不匹配当前目标。

### export_hashes

`export_hashes` 以 `units[*].module` 为键，记录每个模块公开接口的 SHA-256 摘要。接口摘要包含公开 `SUB` 的参数、返回类型、异步标记，公开 `CONST` 的类型，以及公开 `ENTITY` 的字段等；函数体不属于导出接口。加载器从包内 `.sa` 源码重新提取导出接口，与清单比对。v3 的 `export_hashes` 必须为非空对象，缺少清单或模块条目、接口摘要不匹配都会拒绝加载。

`sonc check` 和构建都执行文件摘要与接口摘要校验。两种摘要用于发现内容损坏或接口不一致；`.slib` 没有发布者签名。

## 文件命名规则

命名由模块名经 `module_c_name`（小写、`.` 换 `_`）和归一化 target（小写、`-` 换 `_`）推导：

| 产物 | 规则 | 示例（模块 `STATSLIB`，target `x86_64-windows-gnu`） |
|---|---|---|
| 源码副本 | `<module_c_name>.sa` | `statslib.sa` |
| C 源码 | `sa_user_<module_c_name>.c` | `sa_user_statslib.c` |
| 头文件 | `sa_user_<module_c_name>.h` | `sa_user_statslib.h` |
| 静态库 | `libsa_user_<module_c_name>_<target_>.a` | `libsa_user_statslib_x86_64_windows_gnu.a` |
| 动态库(Win) | `sa_user_<module_c_name>.dll` | `sa_user_statslib.dll` |
| 动态库(Linux) | `libsa_user_<module_c_name>.so` | `libsa_user_statslib.so` |
| 动态库(macOS) | `libsa_user_<module_c_name>.dylib` | `libsa_user_statslib.dylib` |
| import lib(Win) | `libsa_user_<module_c_name>_<target_>.dll.a` | `libsa_user_statslib_x86_64_windows_gnu.dll.a` |

target 归一化：未指定时取本机平台与架构，如 `x86_64-windows-gnu`、`x86_64-linux-gnu`、`aarch64-macos`。

## 加载与链接逻辑

引用方在 `USE` 解析时找到 `.slib`，按以下顺序处理：

1. 读取 `manifest.json`，校验 `format` 与 `version`（仅接受 `1` / `2` / `3`）。
2. 校验 `hashes`（含反查）、`export_hashes` 的模块覆盖和根模块名。`USE` 的模块名必须与包中 `root_module` 一致。
3. 从 `units` 的源码重新提取导出接口并核对 `export_hashes`；构建时写出源码副本和头文件。
4. 对**根模块**，若 `archives` 命中当前 `--target`：
   - 跳过根模块 `c_entry` 的解包与编译，改为解包对应静态/动态库。
   - `static`：链接 `.a`。
   - `dynamic`：解包 DLL/SO/dylib（Windows 链接 import lib），构建时把动态库复制到可执行文件目录。工具链为生成的 Linux/macOS 库设置可重定位的装载路径，发布时可把库和可执行文件一起移动。
5. 对**非根的依赖单元**，优先选用匹配目标的单元级 `archives`；否则有 `c_entry` 就编译 C 源码。
6. 模块内部声明的 `USELIB` 会被记录到 `link_libs`，递归汇总进最终链接命令。

没有匹配的预编译库时，从该单元的 `c_entry` 重新编译；单元若只带其他目标的二进制，会报出需要的目标和包内可用目标。

## 打包命令

```powershell
# 源码包
python -m sonalgebraic slib examples/modules/statistics/statslib.sa -o build/statslib.slib

# 静态库
python -m sonalgebraic slib examples/modules/statistics/statslib.sa -o build/static/statslib.slib --binary

# 动态库（Windows DLL + import lib / Linux .so / macOS .dylib）
python -m sonalgebraic slib examples/modules/statistics/statslib.sa -o build/dynamic/statslib.slib --dynamic

# 交叉编译（需 zig）
python -m sonalgebraic slib examples/modules/statistics/statslib.sa -o build/linux/statslib.slib --binary --target x86_64-linux-gnu
```

引用方无需特殊参数，把 `.slib` 与引用它的 `.sa` 放在 `USE` 能解析到的目录即可（参见[模块系统](./07-modules.md#模块解析顺序)）。

`--module` 可以改写包内的根模块名；引用时的 `USE` 和可查到的 `.slib` 文件路径应与该名称相符。显式 `--target` 优先于项目配置的目标。生成 `*-windows-gnu` 库需要 Zig，或在同目标 Windows 主机上使用架构匹配的 MinGW GCC/Clang（生成静态库还需归档器）。

## 版本与兼容性

- 当前格式版本为 `3`，加载器同时接受版本 `1` / `2`。
- 早期生成的 v3 包若缺少 `export_hashes`（包括 SonAlgebraic v0.2.1 生成的包），或使用了不同版本的接口摘要，请用当前 `sonc slib` 从原来的 `.sa` 源码重新打包。
- `.slib` 不是 ABI 固定的预编译静态库分发格式：`source` 形态最终仍由消费者本机 C 编译器链接。
- 二进制库必须与消费者使用的 `--target` 匹配；否则回退到包内生成的 C 源码，或在该单元没有 C 源码时报错。
- 非本机 `--target` 的二进制打包依赖 `zig`。
- 依赖进程内运行时功能（例如 `SYS.NET`、`SYS.DRAW`）的模块，以及依赖其他预编译 `.slib` 的模块，不能打成动态 `.slib`。请用源码或静态形态；使用 `SYS.DRAW` 时由最终可执行文件[链接 SDL3](./01-getting-started.md#可选的-sdl3-开发包)。
