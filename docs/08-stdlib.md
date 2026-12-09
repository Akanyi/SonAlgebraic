# 标准库

标准库提供 12 个内置模块。除编译期开关 `SYS.LINT` 外，`USE` 之后通过别名访问。别名可以任取，但**必须**带前缀——`USE SYS.STRING AS S` 之后只能写 `S.LENGTH(...)`，不能写 `LENGTH(...)`。

内置模块在编译期翻译为运行时或系统库调用，不产出独立的模块文件或模块头文件。详见[第 7 章](./07-modules.md#两类模块)。

## 目录

- [SYS.IO 控制台输入](#sysio-控制台输入)
- [SYS.MATH 数学](#sysmath-数学)
- [SYS.STRING 字符串](#sysstring-字符串)
- [SYS.BINARY 二进制缓冲区](#sysbinary-二进制缓冲区)
- [SYS.LIST 动态列表](#syslist-动态列表)
- [SYS.MAP 关联容器](#sysmap-关联容器)
- [SYS.FILE 文件](#sysfile-文件)
- [SYS.NET 网络](#sysnet-网络)
- [SYS.DESKTOP 桌面集成](#sysdesktop-桌面集成)
- [SYS.GUI 窗口界面](#sysgui-窗口界面)
- [SYS.DRAW 桌面 2D 绘制](#sysdraw-桌面-2d-绘制)
- [SYS.LINT 编译期语法糖](#syslint-编译期语法糖)
- [资源管理约定](#资源管理约定)
- [平台差异汇总](#平台差异汇总)

## SYS.IO 控制台输入

这个模块只提供一件事：读一行输入。它是**语句**而不是函数：

```
<别名>.INPUT "<提示文本>", <变量>
```

```basic
10 USE SYS.IO AS CONSOLE
20 DIM name AS STRING AS VAR
30 SUB main AS PUBLIC AS VOID
40 CONSOLE.INPUT "Name: ", name
50 PRINT F"hello {name}"
60 .ENDSUB
70 CALL main
80 END
```

提示文本原样输出并立即刷新（不自动换行），然后读取一整行赋给变量。目标必须是 `STRING` 或 `NUM` 标量。行尾换行不计入结果；文件结束或读取失败时，结果为空串或 `0`。

`LONG` 输入的十进制整数按 64 位整数精确读取；其它数值写法（如 `1.5e2`）按 `NUMBER` 转换，再向零截断。超出 `LONG` 范围或非有限的结果转为 `0`。

输出用语言内置的 `PRINT`，不需要 `SYS.IO`。

## SYS.MATH 数学

常量：

| 常量 | 类型 | 值 |
|---|---|---|
| `PI` | `DOUBLE` | 3.14159265358979323846 |
| `E` | `DOUBLE` | 2.71828182845904523536 |
| `TAU` | `DOUBLE` | 6.28318530717958647692 |
| `EPSILON` | `DOUBLE` | 2.2204460492503131e-16 |
| `MAX_LONG` | `LONG` | 9223372036854775807 |
| `MIN_LONG` | `LONG` | -9223372036854775808 |

函数：

| 函数 | 签名 | 说明 |
|---|---|---|
| `POW(base, exp)` | `NUM, NUM -> DOUBLE` | 幂。任一参数是 `SYMBOL` 时返回 `SYMBOL` |
| `SQRT(x)` | `NUM -> DOUBLE` | 数值标量的平方根，负数返回 NaN |

```basic
10 USE SYS.MATH AS M
20 DIM r AS NUM AS DOUBLE AS VAR
30 DIM area AS NUM AS DOUBLE AS VAR
40 SUB main AS PUBLIC AS VOID
50 r = 2.0
60 area = M.PI * M.POW(r, 2.0)
70 PRINT F"area={area} diameter={M.SQRT(16)} max={M.MAX_LONG}"
80 .ENDSUB
90 CALL main
100 END
```

日常幂运算直接用语言级的 `**` 运算符更方便，`M.POW` 主要用于需要显式 `DOUBLE` 语义的场合。

## SYS.STRING 字符串

常量：`NEWLINE`(`\n`)、`TAB`(`\t`)、`CR`(`\r`)、`EMPTY`(`""`)。

| 函数 | 签名 | 说明 |
|---|---|---|
| `LENGTH(s)` | `STRING -> LONG` | 字节长度 |
| `CONCAT(a, b)` | `STRING, STRING -> STRING` | 拼接 |
| `SLICE(s, start, count)` | `STRING, LONG, LONG -> STRING` | 按字节截取子串，越界安全裁剪 |
| `FIND(s, sub)` | `STRING, STRING -> LONG` | 首次出现的字节位置，找不到返回 -1 |
| `UPPER(s)` | `STRING -> STRING` | ASCII 字母转大写 |
| `LOWER(s)` | `STRING -> STRING` | ASCII 字母转小写 |
| `REPLACE(s, old, new)` | `STRING, STRING, STRING -> STRING` | 替换所有不重叠的匹配；`old` 为空时内容不变 |
| `TRIM(s)` | `STRING -> STRING` | 去掉两端的 ASCII 空格、`\t`、`\n`、`\r`、`\v`、`\f`，保留中间及非 ASCII 字节 |

```basic
10 USE SYS.STRING AS S
20 DIM name AS STRING AS VAR
30 SUB main AS PUBLIC AS VOID
40 name = S.TRIM(" sonalgebraic ")
50 PRINT F"len={S.LENGTH(name)} upper={S.UPPER(name)}"
60 PRINT F"pos={S.FIND(name, "algebra")} slice={S.SLICE(name, 0, 3)}"
70 PRINT S.CONCAT("Hello, ", name)
80 PRINT F"a{S.NEWLINE}b"
90 .ENDSUB
100 CALL main
110 END
```

返回新字符串的函数（`CONCAT` / `SLICE` / `UPPER` / `LOWER` / `REPLACE` / `TRIM`）由编译器自动管理，不需要手工释放。

## SYS.BINARY 二进制缓冲区

网络数据包不能用 `STRING` 承载——内嵌 NUL 会截断 C 字符串。`SYS.BINARY` 提供真实字节缓冲区，句柄 kind 是 `BUFFER`。

| 函数 | 签名 | 说明 |
|---|---|---|
| `NEW(length)` | `LONG -> BUFFER` | 创建零填充缓冲区 |
| `LENGTH(buffer)` | `BUFFER -> LONG` | 字节长度，失败 -1 |
| `SLICE(buffer, offset, count)` | `BUFFER, LONG, LONG -> BUFFER` | 复制切片 |
| `COPY(dst, dstOff, src, srcOff, count)` | `... -> BOOL` | 支持重叠复制 |
| `HEX_DECODE(text)` | `STRING -> BUFFER` | HEX 解码 |
| `HEX_ENCODE(buffer)` | `BUFFER -> STRING` | HEX 编码 |
| `PACK_U16_LE/BE`、`PACK_U32_LE/BE`、`PACK_U64_LE/BE` | `BUFFER, LONG, LONG -> BOOL` | 按大小端写无符号字段 |
| `UNPACK_U16_LE/BE`、`UNPACK_U32_LE/BE`、`UNPACK_U64_LE/BE` | `BUFFER, LONG -> LONG` | 按大小端读字段 |
| `CHECKSUM8(buffer, offset, count)` | `BUFFER, LONG, LONG -> LONG` | 字节和模 256 |
| `CLOSE(buffer)` | `BUFFER -> BOOL` | 显式释放 |
| `LAST_ERROR()` | `-> STRING` | 最近一次错误 |

```basic
10 USE SYS.BINARY AS B
20 DIM packet AS HANDLE AS BUFFER AS VAR
30 DIM ok AS BOOL AS VAR
40 SUB main AS PUBLIC AS VOID
50 packet = B.NEW(8)
60 ok = B.PACK_U16_BE(packet, 0, 4660)
70 ok = B.PACK_U32_LE(packet, 2, 2309737967)
80 PRINT B.HEX_ENCODE(packet)
90 PRINT F"len={B.LENGTH(packet)} sum={B.CHECKSUM8(packet, 0, 8)}"
100 ok = B.CLOSE(packet)
110 .ENDSUB
120 CALL main
130 END
```

## SYS.LIST 动态列表

定长数组覆盖不了「边跑边收集」。`SYS.LIST` 提供可变长列表，数值和字符串分成两个句柄 kind——把「字符串列表传给数值函数」这类错误留在编译期。

数值列表（`HANDLE AS LIST`，元素按 `DOUBLE` 存储）：

| 函数 | 签名 | 说明 |
|---|---|---|
| `NEW()` | `-> LIST` | 创建空列表 |
| `PUSH(list, value)` | `LIST, DOUBLE -> BOOL` | 尾部追加 |
| `POP(list)` | `LIST -> DOUBLE` | 弹出尾元素，空表返回 0 并记录错误 |
| `GET(list, index)` | `LIST, LONG -> DOUBLE` | 按下标读 |
| `SET(list, index, value)` | `LIST, LONG, DOUBLE -> BOOL` | 按下标写 |
| `INSERT(list, index, value)` | `LIST, LONG, DOUBLE -> BOOL` | 在 index 处插入（0..LENGTH） |
| `REMOVE(list, index)` | `LIST, LONG -> BOOL` | 删除指定下标 |
| `LENGTH(list)` | `LIST -> LONG` | 元素个数，失败 -1 |
| `CLEAR(list)` | `LIST -> BOOL` | 清空但保留列表 |
| `CLOSE(list)` | `LIST -> BOOL` | 显式释放 |

字符串列表（`HANDLE AS STR_LIST`）是同名函数加 `_STR` 后缀：`NEW_STR` / `PUSH_STR` / `POP_STR` / `GET_STR` / `SET_STR` / `INSERT_STR` / `REMOVE_STR` / `LENGTH_STR` / `CLEAR_STR` / `CLOSE_STR`，另有 `JOIN_STR(list, separator) -> STRING`。

`LAST_ERROR()` 返回最近一次列表操作错误。

```basic
10 USE SYS.LIST AS L
20 DIM xs AS HANDLE AS LIST AS VAR
30 DIM names AS HANDLE AS STR_LIST AS VAR
40 DIM ok AS BOOL AS VAR
50 SUB main AS PUBLIC AS VOID
60 xs = L.NEW()
70 ok = L.PUSH(xs, 10)
80 ok = L.PUSH(xs, 20)
90 PRINT F"len={L.LENGTH(xs)} first={L.GET(xs, 0)}"
100 ok = L.CLOSE(xs)
110 names = L.NEW_STR()
120 ok = L.PUSH_STR(names, "alpha")
130 ok = L.PUSH_STR(names, "beta")
140 PRINT L.JOIN_STR(names, ",")
150 ok = L.CLOSE_STR(names)
160 .ENDSUB
170 CALL main
180 END
```

### 托管列表 `LIST OF T`

`NEW LIST OF T` 创建按 `T` 存储的空列表，C 和 native 后端均支持，离开作用域时自动释放。需要精确存储 64 位整数时，用 `LIST OF NUM AS LONG`；裸数值列表按 `DOUBLE` 存储。

| 函数 | 说明 |
|---|---|
| `PUSH(list, value)` / `PUSH_MOVE(list, value)` | 尾部追加副本 / 转入元素 |
| `INSERT(list, index, value)` / `INSERT_MOVE(list, index, value)` | 在 `0..LENGTH(list)` 的位置插入副本 / 转入元素 |
| `SET(list, index, value)` / `SET_MOVE(list, index, value)` | 用副本 / 转入元素替换该项，并释放旧元素 |
| `GET(list, index)` / `TAKE(list, index)` | 取副本 / 移出元素并删除该项 |
| `BORROW(list, index)` | 用 `f=` 接为只读借用 |
| `LENGTH(list)` / `REMOVE(list, index)` / `CLEAR(list)` / `CLOSE(list)` | 查询长度 / 删除一项 / 清空 / 关闭；删除和清空会释放相应元素 |

托管列表使用从 `0` 开始的下标，越界会记录错误。要移出尾元素，用 `TAKE(list, LENGTH(list) - 1)`（先确认列表非空）。移动、借用和错误查询规则见下文的[托管容器通用规则](#托管容器通用规则)。

## SYS.MAP 关联容器

STRING key 的哈希映射（链地址法，负载超 1 自动翻倍 rehash）。值同样分两个 kind：`HANDLE AS MAP`（值按 `DOUBLE` 存储）和 `HANDLE AS STR_MAP`。

| 函数 | 签名 | 说明 |
|---|---|---|
| `NEW()` | `-> MAP` | 创建空映射 |
| `SET(map, key, value)` | `MAP, STRING, DOUBLE -> BOOL` | 插入或覆盖 |
| `GET(map, key)` | `MAP, STRING -> DOUBLE` | 取值，缺 key 返回 0 并记录错误 |
| `HAS(map, key)` | `MAP, STRING -> BOOL` | key 是否存在 |
| `REMOVE(map, key)` | `MAP, STRING -> BOOL` | 删除 key |
| `LENGTH(map)` | `MAP -> LONG` | 键值对个数，失败 -1 |
| `KEYS(map)` | `MAP -> STR_LIST` | 所有 key 的快照列表（无序） |
| `CLEAR(map)` | `MAP -> BOOL` | 清空但保留映射 |
| `CLOSE(map)` | `MAP -> BOOL` | 显式释放 |
| `LAST_ERROR()` | `-> STRING` | 最近一次裸映射操作的错误 |

字符串映射是同名加 `_STR`：`NEW_STR` / `SET_STR` / `GET_STR` / `HAS_STR` / `REMOVE_STR` / `LENGTH_STR` / `KEYS_STR` / `CLEAR_STR` / `CLOSE_STR`。

```basic
10 USE SYS.MAP AS M
20 USE SYS.LIST AS L
30 DIM scores AS HANDLE AS MAP AS VAR
40 DIM keys AS HANDLE AS STR_LIST AS VAR
50 DIM ok AS BOOL AS VAR
60 SUB main AS PUBLIC AS VOID
70 scores = M.NEW()
80 ok = M.SET(scores, "alice", 99)
90 ok = M.SET(scores, "bob", 87)
100 PRINT F"alice={M.GET(scores, "alice")} has_bob={M.HAS(scores, "bob")}"
110 keys = M.KEYS(scores)
120 PRINT L.JOIN_STR(keys, ",")
130 ok = L.CLOSE_STR(keys)
140 ok = M.CLOSE(scores)
150 .ENDSUB
160 CALL main
170 END
```

裸映射的 `KEYS` 返回 `STR_LIST` 句柄，要用 `SYS.LIST` 的函数遍历，**并且用完要 `CLOSE_STR`**。也因为这层依赖，`USE SYS.MAP` 会自动连带启用 list runtime。

### 托管映射 `MAP OF T`

用 `NEW MAP OF T` 创建按 `T` 存储值的映射，键始终是 `STRING`。映射和键快照离开作用域时自动释放，也可以显式 `CLOSE`。C 和 native 后端均支持。

| 函数 | 说明 |
|---|---|
| `SET(map, key, value)` / `GET(map, key)` | 存入或取出可复制值的副本 |
| `SET_MOVE(map, key, value)` | 转入拥有的值；托管句柄、嵌套容器等独占元素用此入口 |
| `TAKE(map, key)` | 删除该项并转出值的所有权 |
| `BORROW(map, key)` | 用 `view f= M.BORROW(map, key)` 接住只读借用；借用期间不能修改映射 |
| `HAS` / `LENGTH` / `REMOVE` / `CLEAR` / `CLOSE` | 查询、删除、清空或关闭；删除和清空会释放被移除的值 |
| `KEYS(map)` | 返回新的 `LIST OF STRING`，是无序的独立快照；失败返回 `NULL` |

```basic
10 USE SYS.MAP AS M
20 USE SYS.LIST AS L
30 SUB main AS PUBLIC AS VOID
40 DIM scores AS MAP OF NUM AS LONG = NEW MAP OF NUM AS LONG
50 IF NOT M.SET(scores, "alice", 9007199254740993) THEN
60 PRINT M.LAST_ERROR_MANAGED()
70 RETURN
80 .ENDIF
90 PRINT M.GET(scores, "alice")
100 DIM keys AS LIST OF STRING = M.KEYS(scores)
110 IF keys = NULL THEN
120 PRINT M.LAST_ERROR_MANAGED()
130 RETURN
140 .ENDIF
150 IF M.CLOSE(scores) THEN
160 PRINT L.GET(keys, 0)
170 .ENDIF
180 .ENDSUB
190 CALL main
200 END
```

### 托管容器通用规则

- 支持 `NUM`、`BOOL`、`CPTR`、`PTR`、裸句柄、`STRING`、`SYMBOL`、`ERROR`、callable、托管句柄和嵌套托管容器作为元素。`ENTITY` 和 `PROMISE` 不能作为元素。
- 容器本身是独占资源。托管句柄和嵌套容器作为元素时也只能移动：用 `*_MOVE` 存入，用 `TAKE` 取出，用 `BORROW` 只读访问。移动资源时，源须是当前子程序拥有的可变变量或字段。成功后源被清空；失败时原作用域仍负责释放原值。无论返回成功还是失败，都须重新初始化源变量后才能继续使用它。
- `BORROW` 只用于有托管资源的元素，须用 `f=` 接到同一块内声明的同类型局部变量。借用存在期间，不能修改、移动或关闭容器。
- `GET`、`TAKE`、`BORROW` 找不到项时记录错误并返回对应类型的空值（如 `0`、`""`、`NULL`）。`M.LAST_ERROR_MANAGED()` 和 `L.LAST_ERROR_MANAGED()` 读取同一份错误记录，成功时为空串。查询不清除记录，但下一次托管容器操作会更新它。裸容器仍用 `LAST_ERROR()`。

下面把二进制缓冲区移入列表，再由 `TAKE` 把所有权交给 `head`；示例输出 `00FF`。

```basic
10 USE SYS.LIST AS L
20 USE SYS.BINARY AS B
30 SUB main AS PUBLIC AS VOID
40 DIM packets AS LIST OF MANAGED HANDLE AS BUFFER = NEW LIST OF MANAGED HANDLE AS BUFFER
50 DIM packet AS MANAGED HANDLE AS BUFFER = B.HEX_DECODE("00FF")
60 IF NOT L.PUSH_MOVE(packets, packet) THEN
70 PRINT L.LAST_ERROR_MANAGED()
80 RETURN
90 .ENDIF
100 DIM head AS MANAGED HANDLE AS BUFFER = L.TAKE(packets, 0)
110 IF head <> NULL THEN
120 PRINT B.HEX_ENCODE(head)
130 .ENDIF
140 .ENDSUB
150 CALL main
160 END
```

## SYS.FILE 文件

句柄 API（kind 是 `FILE`）：

| 函数 | 签名 | 说明 |
|---|---|---|
| `OPEN(path, mode)` | `STRING, STRING -> FILE` | mode: `READ` / `WRITE` / `APPEND` / `UPDATE` / `CREATE`，失败返回 `NULL` |
| `READ(file, count)` | `FILE, LONG -> STRING` | 从当前位置最多读 count 字节，不接受内嵌 NUL |
| `WRITE(file, text)` | `FILE, STRING -> LONG` | 写入字节数，失败 -1 |
| `READ_BUFFER(file, buffer, offset, count)` | `FILE, BUFFER, LONG, LONG -> LONG` | 从当前文件位置读入缓冲区，返回实际字节数；EOF 返回 0，失败 -1 |
| `WRITE_BUFFER(file, buffer, offset, count)` | `FILE, BUFFER, LONG, LONG -> LONG` | 将缓冲区指定范围写入文件，返回写入字节数；失败 -1 |
| `SEEK(file, offset, origin)` | `FILE, LONG, STRING -> BOOL` | origin: `START` / `CURRENT` / `END` |
| `TELL(file)` | `FILE -> LONG` | 当前偏移，失败 -1 |
| `SIZE(file)` | `FILE -> LONG` | 文件大小，并恢复原偏移 |
| `CLOSE(file)` | `FILE -> BOOL` | 显式关闭 |

`READ_BUFFER` / `WRITE_BUFFER` 可以传输包括 `00` 在内的任意字节。`offset` 是缓冲区下标，`count` 必须落在其剩余长度内；短读只覆盖实际读到的部分。调用使用现有缓冲区，所有权仍归调用方。有效的零长度操作返回 `0`，范围无效时文件位置不变；I/O 失败可能已经读写部分字节，原因见 `SYS.FILE.LAST_ERROR()`。

传入托管句柄时，两者都需要可写的文件拥有者；`READ_BUFFER` 还需要可写的缓冲区，`WRITE_BUFFER` 可以读取借用的缓冲区。比如把 `00 FF` 写入文件：

```basic
10 USE SYS.FILE AS F
20 USE SYS.BINARY AS B
30 SUB main AS PUBLIC AS VOID
40 DIM outputFile AS FILE = F.OPEN("demo.bin", "WRITE")
50 DIM bytes AS MANAGED HANDLE AS BUFFER = B.HEX_DECODE("00FF")
60 DIM count AS NUM AS LONG = F.WRITE_BUFFER(outputFile, bytes, 0, 2)
70 IF count < 0 THEN
80 PRINT F.LAST_ERROR()
90 .ENDIF
100 .ENDSUB
110 CALL main
120 END
```

路径便捷 API（都接受路径字符串，不用开句柄）：

| 函数 | 签名 |
|---|---|
| `READ_TEXT(path)` | `STRING -> STRING` |
| `WRITE_TEXT(path, text)` | `STRING, STRING -> BOOL` |
| `APPEND_TEXT(path, text)` | `STRING, STRING -> BOOL` |
| `EXISTS(path)` / `IS_FILE(path)` / `IS_DIR(path)` | `STRING -> BOOL` |
| `DELETE(path)` / `MKDIR(path)` | `STRING -> BOOL` |
| `CWD()` | `-> STRING` |
| `ABSOLUTE(path)` | `STRING -> STRING` |
| `LAST_ERROR()` | `-> STRING` |

```basic
10 USE SYS.FILE AS F
20 DIM file AS HANDLE AS FILE AS VAR
30 DIM ok AS BOOL AS VAR
40 SUB main AS PUBLIC AS VOID
50 file = F.OPEN("build/demo.txt", "WRITE")
60 IF file = NULL THEN
70 PRINT F"open failed: {F.LAST_ERROR()}"
80 RETURN
90 .ENDIF
100 PRINT F.WRITE(file, "hello")
110 ok = F.CLOSE(file)
120 file = NULL
130 PRINT F.READ_TEXT("build/demo.txt")
140 ok = F.DELETE("build/demo.txt")
150 .ENDSUB
160 CALL main
170 END
```

`DELETE` 只删除普通文件或空目录，**不做递归删除**。

## SYS.NET 网络

### HTTP / HTTPS

| 函数 | 签名 | 说明 |
|---|---|---|
| `GET(url)` | `STRING -> STRING` | 阻塞 GET，默认 30 秒超时 |
| `STATUS(url)` | `STRING -> LONG` | GET 状态码，传输失败为 0 |
| `POST(url, body, contentType)` | `STRING, STRING, STRING -> STRING` | 阻塞 POST |
| `REQUEST(method, url, body, headers)` | `4×STRING -> STRING` | 通用请求 |
| `REQUEST_STATUS(method, url, body, headers)` | `4×STRING -> LONG` | 通用请求状态码 |
| `REQUEST_TIMEOUT(method, url, body, headers, timeoutMs)` | `4×STRING, LONG -> STRING` | 带毫秒超时 |
| `REQUEST_STATUS_TIMEOUT(method, url, body, headers, timeoutMs)` | `4×STRING, LONG -> LONG` | 带超时的状态码 |
| `LAST_HEADERS()` | `-> STRING` | 最近一次成功响应的原始 header 文本 |
| `LAST_ERROR()` | `-> STRING` | 最近一次传输错误，成功时为空串 |
| `LAST_CODE()` | `-> LONG` | 最近一次平台错误码 |
| `URLENCODE(value)` | `STRING -> STRING` | UTF-8 字节百分号编码 |
| `DNS(host)` | `STRING -> STRING` | 逗号分隔的数字地址 |

### TCP / TLS

| 函数 | 签名 | 说明 |
|---|---|---|
| `TCP_CONNECT(host, port, timeoutMs)` | `STRING, LONG, LONG -> NET_STREAM` | TCP 客户端 |
| `TLS_CONNECT(host, port, timeoutMs)` | `STRING, LONG, LONG -> NET_STREAM` | 校验证书和主机名的 TLS 客户端 |
| `TCP_LISTEN(host, port, backlog)` | `STRING, LONG, LONG -> TCP_LISTENER` | 监听，port 传 0 表示由系统分配 |
| `LOCAL_PORT(listener)` | `TCP_LISTENER -> LONG` | listener 实际本地端口 |
| `TCP_ACCEPT(listener, timeoutMs)` | `TCP_LISTENER, LONG -> NET_STREAM` | 接受连接，超时返回 `NULL` |
| `TCP_LISTENER_CLOSE(listener)` | `TCP_LISTENER -> BOOL` | 关闭 listener |
| `STREAM_SEND(stream, text)` | `NET_STREAM, STRING -> LONG` | 发送字符串字节 |
| `STREAM_RECV(stream, maxBytes)` | `NET_STREAM, LONG -> STRING` | 接收文本，不适合内嵌 NUL |
| `STREAM_SEND_BUFFER(stream, buffer, offset, count)` | `NET_STREAM, BUFFER, LONG, LONG -> LONG` | 二进制发送 |
| `STREAM_RECV_BUFFER(stream, maxBytes)` | `NET_STREAM, LONG -> BUFFER` | 二进制接收 |
| `STREAM_LOCAL_PORT(stream)` | `NET_STREAM -> LONG` | TCP/TLS 流的本地端口，可查询只读借用；失败 -1 |
| `STREAM_CLOSE(stream)` | `NET_STREAM -> BOOL` | 关闭；TLS 会发 close_notify |

客户端示例见 `examples/network/tls_client.sa`。服务端示例见 `examples/network/http_server.sa`——一个完整的迷你 HTTP server，`TCP_LISTEN` + `TCP_ACCEPT` 循环 + 按路径路由。

### UDP

| 函数 | 签名 | 说明 |
|---|---|---|
| `UDP_OPEN()` | `-> UDP_SOCKET` | 创建未绑定 socket |
| `UDP_BIND(socket, host, port)` | `UDP_SOCKET, STRING, LONG -> BOOL` | 绑定本地地址，port 可为 0 |
| `UDP_CONNECT(socket, host, port)` | `UDP_SOCKET, STRING, LONG -> BOOL` | 设置默认远端 |
| `UDP_LOCAL_PORT(socket)` | `UDP_SOCKET -> LONG` | 实际本地端口 |
| `UDP_SEND(socket, text)` | `UDP_SOCKET, STRING -> LONG` | 发到默认远端 |
| `UDP_SEND_TO(socket, host, port, text)` | `UDP_SOCKET, STRING, LONG, STRING -> LONG` | 发到指定地址 |
| `UDP_SEND_BUFFER(socket, buffer, offset, count)` | `UDP_SOCKET, BUFFER, LONG, LONG -> LONG` | 二进制发到默认远端 |
| `UDP_SEND_BUFFER_TO(socket, host, port, buffer, offset, count)` | `UDP_SOCKET, STRING, LONG, BUFFER, LONG, LONG -> LONG` | 二进制发到指定地址 |
| `UDP_RECV(socket, maxBytes)` | `UDP_SOCKET, LONG -> STRING` | 接收一个 datagram |
| `UDP_RECV_BUFFER(socket, maxBytes)` | `UDP_SOCKET, LONG -> BUFFER` | 二进制接收 |
| `UDP_CLOSE(socket)` | `UDP_SOCKET -> BOOL` | 关闭 |

`LAST_PEER_HOST()` / `LAST_PEER_PORT()` 返回最近记录的远端地址和端口。同步连接、同步或异步接受连接、UDP 接收都会更新共享状态；成功接收后及时读取。

接收 IPv4 广播时，用 `UDP_BIND` 绑定 `"0.0.0.0"` 和发送方使用的目的端口，再用 `UDP_RECV`（文本）或 `UDP_RECV_BUFFER`（二进制）接收。`host` 为空串时，运行时会尝试将 IPv6 通配地址绑定为双栈，失败则尝试后续候选地址；显式绑定 `"::"` 保留系统的 IPv6 行为。双栈接收时，`LAST_PEER_HOST()` 可能把 IPv4 地址显示为 `::ffff:a.b.c.d`。

广播与单播用相同的接收接口。`SO_BROADCAST` 由发送端设置，SA 当前没有开启该选项的接口。`UDP_RECV` 的空串也可能表示收到了空数据报，用 `LAST_ERROR()` 区分接收失败；`UDP_RECV_BUFFER` 失败时返回 `NULL`。

下面在本机 UDP `37020` 端口等待一条文本数据报，收到后打印发送方地址和内容。

```basic
10 USE SYS.NET AS N
20 SUB main AS PUBLIC AS VOID
30 DIM listener AS MANAGED HANDLE AS UDP_SOCKET = N.UDP_OPEN()
40 IF NOT N.UDP_BIND(listener, "0.0.0.0", 37020) THEN
50 PRINT N.LAST_ERROR()
60 RETURN
70 .ENDIF
80 DIM message AS STRING = N.UDP_RECV(listener, 1024)
90 DIM failure AS STRING = N.LAST_ERROR()
100 IF failure <> "" THEN
110 PRINT failure
120 ELSE
130 PRINT F"{N.LAST_PEER_HOST()}:{N.LAST_PEER_PORT()} {message}"
140 .ENDIF
150 .ENDSUB
160 CALL main
170 END
```

### 异步 TCP

| 函数 | 签名 |
|---|---|
| `CONNECT_ASYNC(host, port)` | `STRING, LONG -> PROMISE OF HANDLE AS NET_STREAM` |
| `ACCEPT_ASYNC(listener)` | `TCP_LISTENER -> PROMISE OF HANDLE AS NET_STREAM` |
| `RECV_ASYNC(stream, maxBytes)` | `NET_STREAM, LONG -> PROMISE OF STRING` |
| `SEND_ASYNC(stream, text)` | `NET_STREAM, STRING -> PROMISE OF NUM AS LONG` |

用 `AWAIT` 或 `SYNC` 取得结果。`ACCEPT_ASYNC`、`RECV_ASYNC`、`SEND_ASYNC` 只接收裸句柄，操作完成或取消前须保持句柄有效。`RECV_ASYNC` / `SEND_ASYNC` 用于普通 TCP 流。连接或接受连接得到的 `NET_STREAM` 用 `STREAM_CLOSE` 关闭。使用示例见[第 12 章 · 网络 I/O](./12-async.md#123-网络-io)。

## SYS.DESKTOP 桌面集成

| 函数 | 签名 | 说明 |
|---|---|---|
| `MESSAGE(title, text)` | `STRING, STRING -> BOOL` | 原生 Unicode 信息框 |
| `OPEN(target)` | `STRING -> BOOL` | 让系统打开路径或 URL |
| `CLIPBOARD_SET(text)` | `STRING -> BOOL` | 写入 Unicode 文本剪贴板 |
| `CLIPBOARD_GET()` | `-> STRING` | 读取 Unicode 文本剪贴板 |
| `LAST_ERROR()` | `-> STRING` | 最近一次错误 |

```basic
10 USE SYS.DESKTOP AS D
20 DIM text AS STRING AS VAR
30 DIM ok AS BOOL AS VAR
40 SUB main AS PUBLIC AS VOID
50 ok = D.CLIPBOARD_SET("hello")
60 text = D.CLIPBOARD_GET()
70 PRINT text
80 .ENDSUB
90 CALL main
100 END
```

非 Windows 平台当前明确返回失败。runtime **不会**通过 `system()` 拼接用户输入执行 shell 命令。

## SYS.GUI 窗口界面

控件创建时带一个数字 control id，按钮被点击时这个 id 进入事件队列。取事件有两种方式，共用同一个队列：

- **轮询**：`WAIT_EVENT()` 阻塞取事件，返回被点击的 id，SA 侧用 `WHILE` 或 `GOTO` 加 `IF` 分发。这也是 Win32 `WM_COMMAND` 的原生模式。
- **回调**：`ON_CLICK(button, handler)` 给按钮挂一个 callable，`RUN()` 替你循环取事件、调用对应的回调，所有窗口关闭后返回。

| 函数 | 签名 | 说明 |
|---|---|---|
| `WINDOW(title, width, height)` | `STRING, LONG, LONG -> WINDOW` | 创建并显示窗口（固定大小，客户区尺寸） |
| `BUTTON(win, id, text, x, y, w, h)` | `WINDOW, LONG, STRING, 4×LONG -> WIDGET` | 按钮，id 取 1..65535 |
| `LABEL(win, text, x, y, w, h)` | `WINDOW, STRING, 4×LONG -> WIDGET` | 静态文本 |
| `TEXTBOX(win, x, y, w, h)` | `WINDOW, 4×LONG -> WIDGET` | 单行输入框 |
| `SET_TEXT(widget, text)` | `WIDGET, STRING -> BOOL` | 写控件文本 |
| `GET_TEXT(widget)` | `WIDGET -> STRING` | 读控件文本（UTF-8） |
| `WAIT_EVENT()` | `-> LONG` | 阻塞直到事件：>0 为被点击按钮的 id，0 表示所有窗口已关闭 |
| `CLOSE(win)` | `WINDOW -> BOOL` | 关闭窗口（等价于点 X） |
| `ON_CLICK(button, handler)` | `WIDGET, SUB(id AS NUM AS LONG) AS VOID -> BOOL` | 给按钮挂点击回调；传 `NULL` 摘掉。只对 `BUTTON` 有效 |
| `RUN()` | `-> BOOL` | 事件循环：取事件、派发回调，所有窗口关闭后返回 |
| `LAST_ERROR()` | `-> STRING` | 最近一次错误 |

```basic
10 USE SYS.GUI AS G
20 DIM win AS HANDLE AS WINDOW AS VAR
30 DIM box AS HANDLE AS WIDGET AS VAR
40 DIM btn AS HANDLE AS WIDGET AS VAR
50 DIM ev AS NUM AS LONG AS VAR
60 DIM ok AS BOOL AS VAR
70 SUB main AS PUBLIC AS VOID
80 win = G.WINDOW("Demo", 300, 120)
90 box = G.TEXTBOX(win, 10, 10, 200, 24)
100 btn = G.BUTTON(win, 1, "OK", 10, 44, 60, 26)
110 ::loop
120 ev = G.WAIT_EVENT()
130 IF ev = 1 THEN
140 PRINT G.GET_TEXT(box)
150 ok = G.CLOSE(win)
160 END IF
170 IF ev > 0 THEN
180 GOTO ::loop
190 END IF
200 .ENDSUB
210 CALL main
220 END
```

- `WINDOW` 和 `WIDGET` 是两个不同的句柄 kind，把「窗口句柄传给 `SET_TEXT`」这类错误留在编译期。
- WIDGET 随窗口销毁，无需显式关闭；窗口点 X 或 `CLOSE` 之后句柄自动失效。
- 事件循环建议以 `WAIT_EVENT() = 0`（全部窗口已关闭）作为退出条件。
- 这个示例会开真窗口并进事件循环，没人点就不退出——不要在无人值守的环境里跑。

回调版本：

```basic
10 USE SYS.GUI AS G
20 DIM win AS HANDLE AS WINDOW AS VAR
30 DIM box AS HANDLE AS WIDGET AS VAR
40 DIM btn AS HANDLE AS WIDGET AS VAR
50 DIM ok AS BOOL AS VAR
60 SUB onOk(id AS NUM AS LONG) AS VOID
70 PRINT G.GET_TEXT(box)
80 ok = G.CLOSE(win)
90 .ENDSUB
100 SUB main AS PUBLIC AS VOID
110 win = G.WINDOW("Demo", 300, 120)
120 box = G.TEXTBOX(win, 10, 10, 200, 24)
130 btn = G.BUTTON(win, 1, "OK", 10, 44, 60, 26)
140 NEW SUB handler FROM @onOk()
150 ok = G.ON_CLICK(btn, handler)
160 ok = G.RUN()
170 .ENDSUB
180 CALL main
190 END
```

- 回调签名固定为 `SUB(id AS NUM AS LONG) AS VOID`，`id` 是被点击按钮的 control id，几个按钮可以共用一个回调。
- 按钮持有回调的一份引用计数：`handler` 在 `main` 结束时释放自己那份，按钮那份随控件销毁释放，不用手工摘。
- 回调不是在系统消息处理函数里直接调的，而是 `RUN` 从队列取出事件后在自己的栈帧里调用。所以回调里 `THROW` 是安全的，异常从 `RUN` 抛出，`TRY CALL` 包住调用 `RUN` 的那个 `SUB` 就能接住。
- 派发器临时持有回调的一份引用，正常返回和异常退出都会归还；回调中关窗也不会提前销毁正在执行的 callable。异常清理后原样重抛，保留错误类型、消息和源码位置。
- `ON_CLICK` / `RUN` 在 C 和 native 后端都可使用。

## SYS.DRAW 桌面 2D 绘制

`USE SYS.DRAW AS D` 提供可缩放的高 DPI 窗口、即时 2D 绘制和输入事件。Windows、Linux 和 macOS 共用 SDL3 后端，C / native 均可使用。请在程序主线程创建窗口、渲染、取事件和释放资源。`SYS.GUI` 提供按钮、标签、输入框等系统控件，两模块的句柄类型各自独立。

### 构建和运行

调用 `SYS.DRAW` 函数或声明需要自动析构的绘制句柄时，构建可执行文件需要 **SDL 3.4 或更新的开发包**。只导入 `SYS.DRAW` 或引用事件常量时不需要 SDL3。

- **Windows**：下载 [SDL 官方发行包](https://github.com/libsdl-org/SDL/releases)中的 `SDL3-devel-*-VC.zip`，把 `SADK_SDL3_ROOT` 指向包含 `include/SDL3` 和 `lib` 的目录。编译器按目标架构选取 `lib/x64`、`lib/x86` 或 `lib/arm64`。构建会把 `SDL3.dll` 放到可执行文件旁；发布时一起分发。同一输出目录下的程序须使用同一份 DLL。
- **Linux / macOS**：安装可由 `pkg-config` 找到的 SDL3 开发文件。用 `pkg-config --modversion sdl3` 检查版本；macOS 用 Homebrew 时可安装 `sdl3` 和 `pkgconf`。如果链接的是 SDL3 动态库，运行时也须能找到它。
- **交叉编译**：Windows 目标使用 SDK 中对应架构的库。Linux / macOS 目标的 `PKG_CONFIG_LIBDIR` 必须指向目标 SDL3 的 `.pc` 文件目录；如有目标 sysroot，同时配置 `PKG_CONFIG_SYSROOT_DIR`，并确保 `PKG_CONFIG_PATH` 指向目标库或留空。

```powershell
$env:SADK_SDL3_ROOT = 'C:\SDKs\SDL3-3.4.0'  # Windows
python -m sonalgebraic run examples/platform/draw_canvas.sa
python -m sonalgebraic run examples/platform/draw_canvas.sa --backend native
```

[`draw_canvas.sa`](../examples/platform/draw_canvas.sa) 用托管句柄打开窗口。圆形随鼠标移动，拖动窗口边缘可观察画布缩放，按 Esc 或关闭窗口退出。Windows 已验证 C / native 的构建和运行；Linux x64、macOS x64 / arm64 已验证交叉链接，尚未在这些目标上实机运行。

使用绘制运行时的模块可随源码或静态 `.slib` 一起构建，由最终可执行文件链接 SDL3。动态 `.slib` 暂不支持这类模块。

### 窗口与画布

| 函数 | 签名 | 说明 |
|---|---|---|
| `WINDOW(title, w, h)` | `STRING, 2×LONG -> DRAW_WINDOW` | 创建并显示可缩放窗口；`w/h` 是初始窗口尺寸，实际输出像素尺寸用 `OUTPUT_WIDTH` / `OUTPUT_HEIGHT` 查询 |
| `CLOSE(win)` | `DRAW_WINDOW -> BOOL` | 关闭窗口，同时释放其所有纹理 |
| `WINDOW_ID(win)` | `DRAW_WINDOW -> LONG` | 取得窗口的事件 ID |
| `SET_TITLE(win, title)` | `DRAW_WINDOW, STRING -> BOOL` | 更改标题 |
| `SET_FULLSCREEN(win, enabled)` | `DRAW_WINDOW, BOOL -> BOOL` | 开关全屏 |
| `SET_VSYNC(win, enabled)` | `DRAW_WINDOW, BOOL -> BOOL` | 开关垂直同步 |
| `SET_LOGICAL_SIZE(win, w, h)` | `DRAW_WINDOW, 2×LONG -> BOOL` | 等比缩放逻辑画布并保留边带；传 `(0, 0)` 恢复像素坐标 |
| `OUTPUT_WIDTH(win)` / `OUTPUT_HEIGHT(win)` | `DRAW_WINDOW -> LONG` | 取得绘制输出的实际像素尺寸 |

### 绘制和纹理

每帧先 `CLEAR`，再绘制，最后 `PRESENT`。坐标原点在左上，x 向右、y 向下；开启逻辑画布后，图元、剪裁和纹理目标矩形都用逻辑坐标。

| 函数 | 签名 | 说明 |
|---|---|---|
| `RGBA(r, g, b, a)` | `4×LONG -> LONG` | 打包颜色；通道值低于 0 按 0、高于 255 按 255 处理。alpha 0 为全透明、255 为不透明 |
| `CLEAR(win, color)` / `PRESENT(win)` | `DRAW_WINDOW, LONG -> BOOL` / `DRAW_WINDOW -> BOOL` | 清除整个画布（忽略剪裁）/ 显示当前帧 |
| `LINE(win, x1, y1, x2, y2, color)` | `DRAW_WINDOW, 4×DOUBLE, LONG -> BOOL` | 绘制线段 |
| `RECT(win, x, y, w, h, color)` / `FILL_RECT(...)` | `DRAW_WINDOW, 4×DOUBLE, LONG -> BOOL` | 描边 / 填充矩形 |
| `FILL_TRIANGLE(win, x1, y1, x2, y2, x3, y3, color)` | `DRAW_WINDOW, 6×DOUBLE, LONG -> BOOL` | 填充三角形 |
| `FILL_CIRCLE(win, x, y, radius, color)` | `DRAW_WINDOW, 3×DOUBLE, LONG -> BOOL` | 填充以 `(x, y)` 为圆心的圆 |
| `SET_CLIP(win, x, y, w, h)` / `RESET_CLIP(win)` | `DRAW_WINDOW, 4×LONG -> BOOL` / `DRAW_WINDOW -> BOOL` | 设置矩形剪裁 / 取消剪裁 |
| `LOAD_TEXTURE(win, path)` | `DRAW_WINDOW, STRING -> DRAW_TEXTURE` | 从 BMP 或 PNG 文件加载；相对路径按程序工作目录解析 |
| `TEXTURE_WIDTH(tex)` / `TEXTURE_HEIGHT(tex)` | `DRAW_TEXTURE -> LONG` | 查询原图像素尺寸 |
| `BLIT(win, tex, x, y, w, h, angle)` | `DRAW_WINDOW, DRAW_TEXTURE, 5×DOUBLE -> BOOL` | 绘制整张纹理，缩放到目标矩形，绕中心顺时针旋转（度） |
| `BLIT_REGION(win, tex, sx, sy, sw, sh, x, y, w, h, angle)` | `DRAW_WINDOW, DRAW_TEXTURE, 9×DOUBLE -> BOOL` | 只绘制源图像素矩形，源矩形须完全在图像内，其余参数同 `BLIT` |
| `CLOSE_TEXTURE(tex)` | `DRAW_TEXTURE -> BOOL` | 提前释放纹理 |

纹理只可画到创建它的窗口；关窗后旧纹理句柄失效。窗口和纹理都可用 `MANAGED HANDLE AS Kind` 接管；绘制时使用可写的窗口拥有者，纹理可以只读借用。创建失败返回 `NULL`，状态操作失败返回 `FALSE`，窗口 ID 或尺寸查询失败返回 `-1`。用 `LAST_ERROR() -> STRING` 读取错误；下一次窗口、绘图、纹理操作或取事件会更新错误状态。`RGBA` 和事件字段查询不更改错误状态。

### 事件与输入

`POLL_EVENT() -> LONG` 不主动等待新事件；`WAIT_EVENT(timeout_ms) -> LONG` 可等待指定毫秒数（最多 `2147483647`），`0` 等同于轮询，`-1` 为无限等待。两个函数从所有绘制窗口的同一个队列取下一条事件：正值是事件类型，`0` 表示本轮无事件、超时或没有打开的绘制窗口，`-1` 表示失败。

| 事件常量 | 可读字段 |
|---|---|
| `EVENT_QUIT` | 程序退出请求，窗口 ID 为 `0` |
| `EVENT_CLOSE` | 窗口关闭请求；匹配窗口 ID 后调用 `CLOSE`，或让托管窗口离开作用域 |
| `EVENT_RESIZE` | `EVENT_X()` / `EVENT_Y()` 是新的输出像素宽高 |
| `EVENT_REDRAW` | 窗口需要重绘 |
| `EVENT_KEY_DOWN` / `EVENT_KEY_UP` | `EVENT_KEY()` 为键名（例如 `Escape`），`EVENT_REPEAT()` 为连发标志 |
| `EVENT_MOUSE_MOVE` | `EVENT_X()` / `EVENT_Y()` 为绘制坐标，边带内可超出逻辑画布范围 |
| `EVENT_MOUSE_DOWN` / `EVENT_MOUSE_UP` | 绘制坐标和 `EVENT_BUTTON()`（左 `1`、中 `2`、右 `3`） |
| `EVENT_MOUSE_WHEEL` | `EVENT_X()` / `EVENT_Y()` 为横向和纵向滚动增量 |
| `EVENT_TEXT_INPUT` | `EVENT_TEXT()` 为已输入的 UTF-8 文本 |

用 `EVENT_WINDOW_ID() -> LONG` 和 `WINDOW_ID(win)` 匹配目标窗口。`EVENT_X/Y` 返回 `DOUBLE`，`EVENT_BUTTON` 返回 `LONG`，`EVENT_KEY/TEXT` 返回 `STRING`，`EVENT_REPEAT` 返回 `BOOL`。字段读取不会消费事件；快照在下一次取事件时清空并更新，未填字段返回零、`FALSE` 或空串。需要文字输入时，显式调用 `TEXT_INPUT(win, TRUE) -> BOOL` 启用，调用 `TEXT_INPUT(win, FALSE)` 停用。

## SYS.LINT 编译期语法糖

编译期开关，不产生任何 runtime 依赖。当前只支持一个：

```basic
USE SYS.LINT AS NONE_NUMBER
SUB main AS PUBLIC AS VOID
PRINT "no line numbers required"
.ENDSUB
CALL main
END
```

- `NONE_NUMBER` 允许源码不写行号，编译器在解析前按出现顺序补上 `10, 20, 30...`。
- 源码里已有的行号会被**整体重写**，不予保留。
- 不开这个开关时，仍强制要求每一非空行以递增正整数行号开头。

## 资源管理约定

`HANDLE AS Kind` 是可复制的资源 token，**不会随变量离开作用域而关闭**。用完必须调用对应的关闭函数：

| kind | 关闭函数 |
|---|---|
| `FILE` | `CLOSE` |
| `BUFFER` | `CLOSE` |
| `LIST` / `STR_LIST` | `CLOSE` / `CLOSE_STR` |
| `MAP` / `STR_MAP` | `CLOSE` / `CLOSE_STR` |
| `NET_STREAM` | `STREAM_CLOSE` |
| `TCP_LISTENER` | `TCP_LISTENER_CLOSE` |
| `UDP_SOCKET` | `UDP_CLOSE` |
| `WINDOW` | `CLOSE` |
| `WIDGET` | 随窗口销毁 |
| `DRAW_WINDOW` | `SYS.DRAW.CLOSE` |
| `DRAW_TEXTURE` | `SYS.DRAW.CLOSE_TEXTURE`，或随绘制窗口销毁 |

runtime 会让已关闭句柄的旧副本失效，并在进程退出时兜底清理——但那只是安全网，不是可依赖的策略。

标准库创建、且需要独立关闭的句柄必须由对应类型的变量接管，或从同类型 `SUB` 直接 `RETURN` 给调用方。编译器会拒绝没有接收者的调用，例如 `B.LENGTH(B.SLICE(...))`。

局部变量可用 `MANAGED HANDLE AS Kind` 接管新建资源，离开作用域时自动关闭。支持 `FILE`、`BUFFER`、`NET_STREAM`、`TCP_LISTENER`、`UDP_SOCKET`、`WINDOW`、`DRAW_WINDOW`、`DRAW_TEXTURE`；`FILE` 可以简写为 `AS FILE`：

```basic
10 USE SYS.FILE AS F
20 SUB main AS PUBLIC AS VOID
30 DIM inputFile AS FILE = F.OPEN("input.txt", "READ")
40 IF inputFile <> NULL THEN
50 PRINT F.READ(inputFile, 80)
60 .ENDIF
70 .ENDSUB
80 CALL main
90 END
```

托管句柄不能用 `=` 复制，也不能从已有裸句柄隐式转换。用 `m=` 移交所有权，用 `f=` 在作用域内只读借用。例如借用的文件可以用 `TELL` 查位置，`READ` 会移动游标，须使用拥有者。可以显式关闭托管句柄；关闭后须重新初始化才能使用该变量。托管句柄也可由 [实体字段](./04-composite-types.md#持有独占资源的实体) 或 [托管容器](#托管容器通用规则) 持有。

## 平台差异汇总

| 能力 | Windows | POSIX（Linux / macOS） |
|---|---|---|
| HTTP / HTTPS | WinHTTP | socket；HTTPS 需要 OpenSSL |
| 原始 TLS stream | 系统 Schannel | OpenSSL |
| 文件路径 | runtime 内转 UTF-16 | 直接用 UTF-8 字节路径 |
| `SYS.DESKTOP` | user32 原生实现 | 明确返回失败 + `LAST_ERROR()` |
| `SYS.GUI` | Win32（user32/gdi32） | GTK3，需要开发文件 |
| `SYS.DRAW` | SDL3 3.4+（VC 开发包） | SDL3 3.4+（经 `pkg-config` 查找） |

POSIX 上编译 TLS 需要 OpenSSL 开发文件和 `libssl` / `libcrypto`；Windows 用系统 Schannel，不需要外部 TLS SDK。

`SYS.GUI` 在 Linux/macOS 上依赖 GTK3 开发文件（`pkg-config` 能查到 `gtk+-3.0`，如 Debian/Ubuntu 的 `libgtk-3-dev`）。本机构建会自动探测并启用 GTK3；找不到 GTK3 或交叉编译时，构建仍能完成，但 GUI 操作会返回失败并提供 `LAST_ERROR()`。

运行 `sonc doctor` 可分别查看网络、TLS、桌面控件和绘制依赖的编译、链接结果。缺少 OpenSSL 开发文件只影响使用 POSIX TLS 运行时的程序；缺少 SDL3 只影响使用绘制运行时的程序。
