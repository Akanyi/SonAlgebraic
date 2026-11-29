# SonAlgebraic TODO

这份清单按“先让真实项目不炸，再让生态好用”的顺序排。2026-11 全库扫描后重整：
代码内 TODO/FIXME 标记为零，待办集中在本文件与 `docs/design-next-stage.md`。

## P0: 语义与运行时硬坑

全部完成。见 git 历史与 `tests/test_regressions.py`。

- [x] **NA-01 · Promise 单消费者所有权**（语义层已落地：`AWAIT`/`SYNC` 消费 PROMISE 变量后标记 moved，重复等待报错；补齐禁止 `q = p` 别名赋值、覆盖未消费任务的行为验证、及 `docs/12-async.md` 文档更新）。

## P1: 包系统与模块生态

- [x] 给 `.slib` 加完整性校验：导出签名来自包内源码重新解析，链接的却是包里的二进制，两者不一致时无人发现。
- [ ] 实现 `.spkg` 二进制 artifact 选择逻辑：target 命中优先二进制，否则 fallback 源码。
- [ ] 支持 `.spkg` 依赖递归 bundle 和版本冲突诊断。
- [x] 完整实现模块级 `PUBLIC` / `PRIVATE` 可见性，覆盖 `SUB`、`CONST`、`ENTITY`。

## P1: 语言能力（native 异步剩余边界）

详见 `docs/12-async.md` 12.6 与下方拆解；完成时同步更新该文档的限制及对应拒绝测试。

### 所有权与前端前置项

- [x] **NA-02**：打通 ERROR 按值实参的前端与资源语义——替换 `test_native_coroutines.py` 里的 IR 桥接，用真实 SA 调用验证消息独立、元数据保留。
- [ ] **NA-01 收尾**：别名消费、覆盖未完成任务、跨块持有的受检行为；作为集合内 Promise（NA-05）与实体字段（NA-06）的所有权基础。

### 数组与 ENTITY 帧资源

- [ ] **NA-03**：异步定长值类型数组按值参数（复制进堆帧，先覆盖 NUM/BOOL/HANDLE）。
- [ ] **NA-04**：托管数组参数及 ENTITY 内托管数组字段（依赖 NA-03）。
- [ ] **NA-05**：PROMISE 数组的逐元素所有权（依赖 NA-01）。
- [ ] **NA-06**：ENTITY 内 PROMISE 字段（依赖 NA-01/NA-05）。

### 跨 C ABI 聚合参数

- [ ] **NA-07**：统一外部 ENTITY 的声明与布局（C ABI 的 BOOL/FLOAT/数组/对齐）。
- [ ] **NA-08**：异步 `_start` 的 ENTITY/ERROR 按值参数 ABI 转换（依赖 NA-07、NA-02）。

### 跨结构化作用域跳转

- [ ] **NA-09**：定义协程跨作用域 GOTO/GOSUB 跳转规则与分析（P2）。
- [ ] **NA-10**：实现跨作用域 GOTO 的资源清理与恢复（P2，依赖 NA-09）。
- [ ] **NA-11**：实现跨作用域 GOSUB 与返回恢复（P2，依赖 NA-09/NA-10）。

### 目标平台异常 ABI

- [ ] **NA-12**：抽象 native 的目标布局与异常跳转 ABI（P1）。
- [ ] **NA-13**：逐目标适配并验收异常 ABI：Windows GNU/MinGW、Linux、macOS（P2，依赖 NA-12）。
- [ ] **NA-14**：异步验收接入平台 CI 矩阵（P2，依赖 NA-13）。

### 函数模型后续

- [ ] Lambda 与闭包捕获（值/引用捕获语义待定，见 `design-next-stage.md`）。
- [ ] `ENTITY` 方法（边界待定，不暗示 OOP 继承）。
- [ ] `ASYNC SUB` 里的 `NEW SUB` / `CALLRET`、`TRY CALL` 经 callable 调用、`SUB` 元素数组。

## P1: 本机测试失败清障（2026-11 全量 pytest 基线）

1102 通过 / 31 失败，失败全部源于本机环境而非代码：

- [ ] TLS 编不过：本机无 OpenSSL 开发头（`openssl/ssl.h`），涉及 5 个用例——装 OpenSSL 后复验或标记 skip。
- [ ] GUI/FFI 探针编不过：`tests/test_fix_cli.py` 自建头（`signal_aliases.h`、`cb.h`）丢失或路径漂移。
- [ ] GUI 事件用例失败：`sa_gui_widgets` / `sa_gui_push_event` 未导出进探针 TU（疑似 runtime 切片回归）。
- [ ] 网络 e2e 失败：本机 `gcc` 解析到 cygwin gcc，socket 行为与 Win32 预期不符（connect 失败/超时）；换成 zig/clang 工具链复验。
- [ ] `test_names.py` 信号宏用例：`signal_aliases.h` 缺失同上。

## P2: CLI 与开发体验

- [x] 增加 `sonc init`，生成最小项目结构。
- [x] 增加正式项目配置文件，例如 `sonalgebraic.toml`。
- [ ] 给安装包做代码签名（无证书时 SmartScreen 报“未知发布者”）。
- [ ] 运行期 traceback：目前只有编译期行号映射，运行时错误尚无调用栈。

## P2: 测试与兼容性

- [ ] 增加负例测试集：重复符号、循环依赖、REF 非左值、ENTITY 字段错用（部分已在 `test_regressions.py`）。
- [ ] 建立 Windows / Linux / macOS / Zig 的 CI 矩阵（与 NA-14 合流）。
- [ ] 明确 MSVC 支持状态；`GOSUB` 已移除非标准扩展，但整体工具链仍需验证。
- [ ] native 后端补齐 `NUM AS FLOAT`：需要真 `float` 类型（含 ENTITY 字段布局和 FFI 调用约定），当前明确报错。

## P2: 设计决策待定（来自 design-next-stage.md）

- [ ] `::` 记法冲突：`GOSUB` 块内标签与 TAG 转发的 `::foo` 计划撞车，需定夺。
- [ ] 记法统一：设计文档写 `USE C`/`USE LIB`，实现是 `USEC`/`USELIB`。
- [ ] Lambda 捕获语义：值捕获 vs 引用捕获、被捕获变量的生命周期。
- [ ] ENTITY 方法边界：避免暗示 OOP 继承。
- [ ] `FORK` 后 HANDLE 迁移、作用域映射与 Promise 状态克隆规则。
- [ ] `SYS.MULTIPROCESS[WORKER]`：进程执行上下文扩展（复用 PROMISE/AWAIT 体系）。
