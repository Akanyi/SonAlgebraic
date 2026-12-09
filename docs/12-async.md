# 12. 异步子程序与 Promise

SonAlgebraic 用 `ASYNC SUB`、`PROMISE OF T`、`AWAIT` 和 `SYNC` 表达异步任务。**C 和 native 后端**均支持核心异步模型：native 直接生成 LLVM IR 的堆帧和恢复状态机，两端共用 Promise 与事件循环运行时。它使用单线程、协作式调度，不会为每个任务创建线程，也不会把纯计算自动变成多核并行。

本章每个 `basic` 代码块都是独立完整程序，包含入口调用和 `END`，由 `tests/test_docs_examples.py` 自动执行解析和语义检查。该测试不执行网络请求，也不验证运行时输出。

仓库可运行示例：[纯计算 Promise 入门](../examples/async/basics.sa)、[异步回显服务端](../examples/async/echo_server.sa)；运行条件见[示例导航](../examples/README.md)。

## 12.1 三种获取结果的方式

| 写法 | 含义 |
|---|---|
| `p = CALL work()` | 创建任务并取得 `PROMISE OF T`，暂不取结果 |
| `value = AWAIT work()` 或 `value = AWAIT p` | 挂起当前异步子程序，让事件循环推进其他任务；完成后消费结果 |
| `value = SYNC work()` 或 `value = SYNC p` | 在当前调用点驱动事件循环直到目标完成，再消费结果 |

`CALL` 得到的是任务凭据，不是最终的 `T`。用户协程创建后进入就绪队列，函数体由事件循环推进；仅创建 Promise 不保证函数体已经执行。

```basic
10 ASYNC SUB double(n AS NUM AS LONG) AS NUM AS LONG
20 RETURN n * 2
30 .ENDSUB
40 ASYNC SUB via_await() AS NUM AS LONG
50 DIM value AS NUM AS LONG AS VAR
60 value = AWAIT double(10)
70 RETURN value
80 .ENDSUB
90 SUB main AS PUBLIC AS VOID
100 DIM pending AS PROMISE OF NUM AS LONG AS VAR
110 DIM first AS NUM AS LONG AS VAR
120 DIM second AS NUM AS LONG AS VAR
130 DIM third AS NUM AS LONG AS VAR
140 pending = CALL double(20)
150 first = SYNC pending
160 second = SYNC double(30)
170 third = SYNC via_await()
180 PRINT F"{first} {second} {third}"
190 .ENDSUB
200 CALL main
210 END
```

三个结果依次为 `40`、`60`、`20`。`SYNC` 等待目标时仍会推进其他就绪任务，并非只执行这个目标。

### 类型与位置限制

- `ASYNC SUB` 的返回类型和 `PROMISE OF T` 的 `T` 只支持非数组 `NUM`、`BOOL`、`STRING`、裸 `HANDLE AS Kind`、`MANAGED HANDLE AS Kind` 和 `VOID`。`NUM` 仍须指定子类型，例如 `NUM AS LONG`。
- `SYMBOL`、`ERROR`、`ENTITY`、指针、callable、`LIST OF T` / `MAP OF T` 和嵌套 `PROMISE` 不能作为异步结果。
- 参数可以按值快照 `SYMBOL`、`ERROR`、可复制的 `ENTITY` 或定长值类型数组。异步参数不能用 `AS REF`，也不能按值传入托管句柄、托管容器或含此类独占字段的实体。传入 `PROMISE OF T`（`T` 为托管句柄时不能按值传参）或由同步 `SUB` 返回 Promise，须遵守下文的单消费者规则。
- `AWAIT` 只能出现在 `ASYNC SUB` 中，当前不能放进 `TRY/CATCH` 结构。`SYNC` 可用于普通子程序，异步子程序内部优先使用 `AWAIT`。
- `AWAIT` / `SYNC` 是语句级取值形式，不能藏在 `1 + AWAIT work()` 这样的表达式中；先把结果赋给变量，再参与运算。
- 独立 `CALL work()` 不能启动用户异步子程序，`TRY CALL work()` 也不能直接指向异步子程序。必须取得 Promise，或使用 `AWAIT` / `SYNC`。
- 异步子程序不能取普通函数引用，内部暂不支持 `NEW SUB` 或 `CALLRET`。

无结果任务仍产生 `PROMISE OF VOID`，用独立的 `AWAIT` / `SYNC` 等待：

```basic
10 ASYNC SUB tick() AS VOID
20 PRINT "完成一次任务"
30 RETURN
40 .ENDSUB
50 ASYNC SUB run() AS VOID
60 AWAIT tick()
70 RETURN
80 .ENDSUB
90 SUB main AS PUBLIC AS VOID
100 SYNC run()
110 .ENDSUB
120 CALL main
130 END
```

独立取值语句也可等待有结果的任务并丢弃结果。字符串和托管句柄结果会自动释放；裸句柄结果要接住并调用对应的关闭函数。

## 12.2 先并发启动，再按顺序等待

两个任务都先创建，再逐个 `AWAIT`。等待第一个时，第二个也有机会推进；等待顺序不等于完成顺序。

```basic
10 ASYNC SUB work(n AS NUM AS LONG) AS NUM AS LONG
20 RETURN n * 2
30 .ENDSUB
40 ASYNC SUB join() AS NUM AS LONG
50 DIM left AS PROMISE OF NUM AS LONG AS VAR
60 DIM right AS PROMISE OF NUM AS LONG AS VAR
70 DIM a AS NUM AS LONG AS VAR
80 DIM b AS NUM AS LONG AS VAR
90 left = CALL work(10)
100 right = CALL work(20)
110 a = AWAIT left
120 b = AWAIT right
130 RETURN a + b
140 .ENDSUB
150 SUB main AS PUBLIC AS VOID
160 DIM total AS NUM AS LONG AS VAR
170 total = SYNC join()
180 PRINT total
190 .ENDSUB
200 CALL main
210 END
```

结果为 `60`。这个小例子展示启动和等待的结构；真正的收益主要来自 I/O 等待重叠。连续执行 `a = AWAIT work(10)`、`b = AWAIT work(20)` 则要等第一个完成才创建第二个。长时间计算或同步阻塞调用不会自动让出执行权，会阻塞同一事件循环中的其他任务。

## 12.3 网络 I/O

`USE SYS.NET AS N` 提供以下异步操作，返回值可直接交给 `AWAIT` / `SYNC`，也可先存入对应 Promise 变量。内置调用使用 `N.xxx(...)`，不需要用户子程序的 `CALL` 前缀。

| 调用 | Promise 结果 |
|---|---|
| `N.CONNECT_ASYNC(host, port)` | `HANDLE AS NET_STREAM` |
| `N.ACCEPT_ASYNC(listener)` | `HANDLE AS NET_STREAM` |
| `N.RECV_ASYNC(stream, max_bytes)` | `STRING` |
| `N.SEND_ASYNC(stream, text)` | `NUM AS LONG`，发送字节数 |

下面的客户端连接本机 `9000` 端口的 TCP 回显服务。主程序持有 stream；收发由异步子程序完成，主程序在同步边界处理失败后关闭 stream。

```basic
10 USE SYS.NET AS N
20 ASYNC SUB exchange(stream AS HANDLE AS NET_STREAM) AS STRING
30 DIM sent AS NUM AS LONG AS VAR
40 DIM reply AS STRING AS VAR
50 sent = AWAIT N.SEND_ASYNC(stream, "ping")
60 reply = AWAIT N.RECV_ASYNC(stream, 1024)
70 RETURN reply
80 .ENDSUB
90 SUB print_reply(stream AS HANDLE AS NET_STREAM) AS VOID
100 DIM reply AS STRING AS VAR
110 reply = SYNC exchange(stream)
120 PRINT reply
130 .ENDSUB
140 SUB main AS PUBLIC AS VOID
150 DIM stream AS HANDLE AS NET_STREAM AS VAR
160 stream = SYNC N.CONNECT_ASYNC("127.0.0.1", 9000)
170 IF stream = NULL THEN
180 PRINT N.LAST_ERROR()
190 RETURN
200 .ENDIF
210 DIM trap AS ERROR AS VAR
220 TRY CALL print_reply(stream) TRACEBACK ERROR AS trap
230 CATCH ERR_ASYNC AS caught
240 PRINT caught
250 .ENDTRY
260 IF NOT N.STREAM_CLOSE(stream) THEN
270 PRINT N.LAST_ERROR()
280 .ENDIF
290 .ENDSUB
300 CALL main
310 END
```

网络边界需要明确：

- TCP 是字节流。一次 `RECV_ASYNC` 最多接收指定字节数，不保证收到完整应用消息；空串可表示对端正常关闭。正式协议需要自己处理消息边界和多次读取。
- `SEND_ASYNC` 会推进发送直到本次字符串发完或出错，返回发送字节数；它不保证对端应用已经处理数据。
- `CONNECT_ASYNC` 会在创建时发起连接，主机名解析仍可能同步阻塞。连接失败会由 `SYNC` 抛出；连接成功但无法分配 stream 时，取值返回 `NULL`。上例的 `TRY CALL` 捕获的是已取得 stream 后的收发错误。
- 服务端先用 `TCP_LISTEN` 取得 listener，再 `AWAIT N.ACCEPT_ASYNC(listener)`。`ACCEPT_ASYNC`、`RECV_ASYNC`、`SEND_ASYNC` 只接收裸句柄，操作完成或取消前须保持它们有效。待收发的 stream 应来自普通 TCP 连接；TLS 使用同步 `STREAM_SEND` / `STREAM_RECV`。stream 和 listener 分别用 `STREAM_CLOSE` 和 `TCP_LISTENER_CLOSE` 关闭。

## 12.4 错误处理：在同步边界捕获

异步子程序抛出的错误会使 Promise 失败。`AWAIT` 会把失败继续传播给当前异步任务；`SYNC` 会在同步边界重新抛出。要捕获它，用普通 `SUB` 包住 `SYNC`，再 `TRY CALL` 这个普通子程序。

```basic
10 ASYNC SUB fail() AS VOID
20 THROW NEW ERR_SAMPLE, "异步任务失败"
30 .ENDSUB
40 SUB wait_for_task() AS VOID
50 SYNC fail()
60 .ENDSUB
70 SUB main AS PUBLIC AS VOID
80 DIM trap AS ERROR AS VAR
90 TRY CALL wait_for_task() TRACEBACK ERROR AS trap
100 CATCH ERR_SAMPLE AS caught
110 PRINT caught
120 .ENDTRY
130 .ENDSUB
140 CALL main
150 END
```

错误跨 Promise 传播应保留原错误类型、错误码、消息以及已有的来源行号和子程序名，而不是一律改成 `ERR_ASYNC`。这里按原始 `ERR_SAMPLE` 匹配。已有来源信息不等于完整异步调用栈；不要据此假设已经提供完整堆栈追踪。网络运行时自身产生的异步错误可以是 `ERR_ASYNC`。

失败取值先复制原错误、释放失败 Promise，再重抛。协程正常完成、失败和取消均回收帧拥有的资源；已释放或已移交的字段清零，避免重复释放。跨挂起的托管临时值也进入帧清理登记，包括含 SYMBOL 的 ENTITY 临时值。`tests/test_async_errors.py` 和 `tests/test_native_coroutines.py` 验证多层传播、重复失败后继续调度、原错误位置及净分配归零。

## 12.5 单次消费、丢弃和取消

Promise 遵守**单消费者所有权**：一个任务同一时刻只有一个拥有者，结果只交给一个接收者。

- 普通赋值只能接管新建任务（如 `p = CALL work()`）或消费结果，不能写 `q = p` 复制已有 Promise 变量；编译期会直接拒绝别名复制。
- 显式移动 `q m= p` 会将任务所有权交给 `q` 并使 `p` 进入已移动状态；只读借用 `q f= p` 在块内存活期间冻结 `p`，且借用变量本身不能被 `AWAIT` / `SYNC`、按值传参或 `RETURN`。
- `AWAIT p`、`SYNC p`、把 `p` 按值传给子程序或 `RETURN p`，都会消费或移交 `p` 的所有权；重新初始化前不能再次使用它。不能直接消费全局或 `AS REF` 的 Promise，也不能在循环体内消费循环外声明的 Promise。若只有部分分支消费了 `p`，汇合后同样视为已移走。
- 消费后可以重新写 `p = CALL work()` 复用变量；覆盖尚未消费的 `p` 会先释放并取消旧任务，再接管新任务。

局部 Promise 随声明所在作用域清理而释放：C 和 native 后端都会在块正常退出、子程序返回或协程终结时释放仍持有的任务；按值接收 Promise 参数的子程序若未消费也未转出该参数，返回时同样会释放它。应在拥有者离开作用域前显式等待需要完成的任务。释放未完成的任务会取消它并清理帧；若它正在等待子任务，会解除等待关系并级联释放子 Promise。

```basic
10 ASYNC SUB work() AS VOID
20 PRINT "任务体"
30 RETURN
40 .ENDSUB
50 SUB start_then_drop() AS VOID
60 DIM pending AS PROMISE OF VOID AS VAR
70 pending = CALL work()
80 RETURN
90 .ENDSUB
100 SUB main AS PUBLIC AS VOID
110 CALL start_then_drop()
120 PRINT "已丢弃未执行的任务"
130 .ENDSUB
140 CALL main
150 END
```

这里没有进入事件循环，局部 Promise 在普通子程序返回时已被释放，因此不会打印“任务体”。这不是后台持续运行的任务，也不是“忘了等，程序退出前会自动替你等完”。当前没有用户级 `CANCEL` 语句。

取消不会撤销已发生的副作用，也不会执行尚未到达的用户语句。尚未完成的 `CONNECT_ASYNC` 被取消时会关闭内部 socket；取消 accept/recv/send 时，调用方仍须关闭自己持有的 listener/stream。

### 托管句柄结果

任务完成后，Promise 持有字符串或托管句柄结果，直到取值转移所有权，或丢弃任务时自动释放。返回裸句柄的任务（如 `CONNECT_ASYNC` 和 `ACCEPT_ASYNC`）只保存 token；完成后丢弃这类 Promise 不会关闭底层资源。

下面让 Promise 持有缓冲区，`SYNC` 将所有权转给局部变量 `packet`，用完后随作用域自动释放：

```basic
10 USE SYS.BINARY AS B
20 ASYNC SUB make_packet() AS MANAGED HANDLE AS BUFFER
30 DIM bytes AS MANAGED HANDLE AS BUFFER = B.HEX_DECODE("00FF")
40 RETURN bytes
50 .ENDSUB
60 SUB main AS PUBLIC AS VOID
70 DIM pending AS PROMISE OF MANAGED HANDLE AS BUFFER AS VAR
80 pending = CALL make_packet()
90 DIM packet AS MANAGED HANDLE AS BUFFER AS VAR
100 packet = SYNC pending
110 IF packet <> NULL THEN
120 PRINT B.HEX_ENCODE(packet)
130 .ENDIF
140 .ENDSUB
150 CALL main
160 END
```

## 12.6 native 后端的实现与边界

通过 `build` / `run` 的 `--backend native` 选择 native 后端。生成的每个异步子程序包含三部分：

- `_start`：分配零初始化堆帧、快照参数，创建并调度 Promise。
- `_resume`：通过状态 `switch` 进入起点或上次 `AWAIT` 的恢复点；挂起前弹出异常垫并返回调度器。
- `_cleanup`：释放帧拥有的局部值、参数和临时资源；完成、失败、取消共用这条回收路径。

`IF` / `FOR` / `WHILE` 可跨 `AWAIT`，循环上界、步长、赋值目标地址及 GOSUB 返回栈保存在堆帧中。参数快照包含定长值类型数组（`NUM`、`BOOL`、裸 `HANDLE` 等）、`STRING`、`SYMBOL`、`ERROR` 和可复制的 `ENTITY`。Windows x64 clang 已通过真实可执行文件和 `-O0` / `-O2` 清理探针验证。

当前 native 特有边界：

- 普通 `GOTO` / `GOSUB` 使用同一结构化作用域内的标签。显式 `SCOPE` 或独占资源（含 Promise）启用受检跳转规则，最终也不能跳入其它作用域或越过仍存活的局部声明和借用绑定。含托管句柄、托管容器或相应独占字段的子程序禁用 `GOSUB`。
- native 协程帧暂不支持 `PROMISE` 数组，或含 `PROMISE` 字段或托管数组字段的 `ENTITY`。`STRING` 等托管数组按值参数在前端即被拒绝。
- 跨 C 模块调用异步子程序已接入 `_start` ABI；跨该边界的 ENTITY / ERROR 按值参数暂不支持。用户模块仍沿用现有 C／库产物链接路径，主程序协程由手写 IR 生成。
- native 异常跳转目前按 Windows x64 clang 的 ABI 生成并验证；Linux / macOS 的 native 异步异常处理尚未验证。

`tests/test_native_async_integration.py` 验证跨模块 SYNC/AWAIT、BOOL/STRING 参数、模块错误传播，以及同一事件循环下的本机 TCP connect/accept/recv/send。
