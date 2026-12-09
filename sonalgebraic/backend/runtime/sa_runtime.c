#include "sa_runtime.h"

SaTryFrame sa_try_stack[64];
int sa_try_top = 0;
SaError sa_current_error = {0, "ERR_NONE", NULL, 0, NULL};

enum {
    SA_HANDLE_FILE = 1,
    SA_HANDLE_BUFFER = 2,
    SA_HANDLE_TCP_LISTENER = 3,
    SA_HANDLE_NET_STREAM = 4,
    SA_HANDLE_UDP_SOCKET = 5,
    SA_HANDLE_LIST = 6,
    SA_HANDLE_STR_LIST = 7,
    SA_HANDLE_MAP = 8,
    SA_HANDLE_STR_MAP = 9,
    SA_HANDLE_GUI_WINDOW = 10,
    SA_HANDLE_GUI_WIDGET = 11,
    SA_HANDLE_PROMISE = 12,
    /* 托管容器另起 kind：旧 LIST/MAP 的槽位里只有 double 和 char*，没有「元素析构」这回事。
       共用 kind 就意味着同一张表上两套所有权模型，漏释放时分不清该追谁。 */
    SA_HANDLE_VEC = 13,
    SA_HANDLE_DICT = 14,
    SA_HANDLE_DRAW_WINDOW = 15,
    SA_HANDLE_DRAW_TEXTURE = 16
};

SaHandle sa_handle_make(unsigned int kind, uint32_t generation, size_t index) {
    return ((SaHandle)(kind & 0xffu) << 56) | ((SaHandle)generation << 16) | (SaHandle)(index + 1);
}

int sa_handle_parse(SaHandle handle, unsigned int kind, size_t count, size_t* index, uint32_t* generation) {
    unsigned int actual_kind = (unsigned int)(handle >> 56);
    uint32_t raw_index = (uint32_t)(handle & 0xffffu);
    if (!handle || actual_kind != kind || raw_index == 0 || raw_index > count) return 0;
    if (index) *index = (size_t)(raw_index - 1);
    if (generation) *generation = (uint32_t)((handle >> 16) & 0xffffffffu);
    return 1;
}

char* sa_strdup(const char* value);

/* 托管句柄的三件套：作用域析构、通用指针 ABI 析构、显式 CLOSE 后清空槽位。
 * 析构不是用户发起的操作，所以要还原 LAST_ERROR 和 errno——不能让自动清理踩掉正在诊断的现场。
 * 各 kind 的关闭函数签名一致，用宏展开省掉六份只差名字的拷贝；函数名整个传进来，
 * 这样 grep 和头文件一致性检查仍然能看见它们。 */
#define SA_DEFINE_HANDLE_DROP(drop_fn, drop_value_fn, close_owned_fn, closer, last_error) \
    void drop_fn(SaHandle handle) {                                       \
        if (!handle) return;                                              \
        char saved_error[sizeof(last_error)];                             \
        int saved_errno = errno;                                          \
        memcpy(saved_error, last_error, sizeof(saved_error));             \
        closer(handle);                                                   \
        memcpy(last_error, saved_error, sizeof(saved_error));             \
        errno = saved_errno;                                              \
    }                                                                     \
    void drop_value_fn(void* value) {                                     \
        SaHandle* slot = (SaHandle*)value;                                \
        SaHandle owned = *slot;                                           \
        *slot = 0;                                                        \
        drop_fn(owned);                                                   \
    }                                                                     \
    int close_owned_fn(SaHandle* slot) {                                  \
        SaHandle owned = *slot;                                           \
        *slot = 0;                                                        \
        return closer(owned);                                             \
    }

void* sa_try_push_env(void) {
    if (sa_try_top >= 64) {
        fputs("SonAlgebraic runtime: TRY stack overflow\n", stderr);
        exit(1);
    }
    return (void*)sa_try_stack[sa_try_top++].env;
}

void sa_try_pop(void) {
    if (sa_try_top > 0) {
        sa_try_top--;
    }
}

int sa_error_code(const char* type) {
    unsigned int hash = 2166136261u;
    const unsigned char* p = (const unsigned char*)type;
    while (*p) {
        hash ^= (unsigned int)(*p++);
        hash *= 16777619u;
    }
    return (int)(hash & 0x7fffffff);
}

char* sa_strdup(const char* value) {
    const char* safe = value ? value : "";
    size_t len = strlen(safe);
    char* copy = (char*)malloc(len + 1);
    if (!copy) {
        fputs("SonAlgebraic runtime: out of memory\n", stderr);
        exit(1);
    }
    memcpy(copy, safe, len + 1);
    return copy;
}

#if defined(SA_ENABLE_BINARY) || defined(SA_ENABLE_NET)
#define SA_BUFFER_SLOT_COUNT 128
typedef struct {
    unsigned char* data;
    size_t len;
    uint32_t generation;
} SaBufferSlot;

SaBufferSlot sa_buffer_slots[SA_BUFFER_SLOT_COUNT];
char sa_binary_last_error[512] = "";
int sa_binary_cleanup_registered = 0;

void sa_binary_clear_error(void) { sa_binary_last_error[0] = '\0'; }
void sa_binary_set_error(const char* message) { snprintf(sa_binary_last_error, sizeof(sa_binary_last_error), "%s", message ? message : "binary error"); }
char* sa_binary_last_error_copy(void) { return sa_strdup(sa_binary_last_error); }

SaBufferSlot* sa_binary_slot(SaHandle handle) {
    size_t index = 0;
    uint32_t generation = 0;
    if (!sa_handle_parse(handle, SA_HANDLE_BUFFER, SA_BUFFER_SLOT_COUNT, &index, &generation)) return NULL;
    SaBufferSlot* slot = &sa_buffer_slots[index];
    return slot->data && slot->generation == generation ? slot : NULL;
}

void sa_binary_close_all(void) {
    for (size_t i = 0; i < SA_BUFFER_SLOT_COUNT; i++) {
        free(sa_buffer_slots[i].data);
        sa_buffer_slots[i].data = NULL;
        sa_buffer_slots[i].len = 0;
        sa_buffer_slots[i].generation++;
    }
}

SaHandle sa_binary_take(unsigned char* data, size_t len) {
    for (size_t i = 0; i < SA_BUFFER_SLOT_COUNT; i++) {
        if (!sa_buffer_slots[i].data) {
            if (++sa_buffer_slots[i].generation == 0) sa_buffer_slots[i].generation = 1;
            sa_buffer_slots[i].data = data;
            sa_buffer_slots[i].len = len;
            if (!sa_binary_cleanup_registered) {
                atexit(sa_binary_close_all);
                sa_binary_cleanup_registered = 1;
            }
            return sa_handle_make(SA_HANDLE_BUFFER, sa_buffer_slots[i].generation, i);
        }
    }
    free(data);
    sa_binary_set_error("too many live binary buffers");
    return 0;
}

SaHandle sa_binary_from_bytes(const unsigned char* data, size_t len) {
    unsigned char* copy = (unsigned char*)malloc(len ? len : 1);
    if (!copy) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    if (len) memcpy(copy, data, len);
    return sa_binary_take(copy, len);
}

SaHandle sa_binary_new(long long length) {
    sa_binary_clear_error();
    if (length < 0 || (unsigned long long)length > (unsigned long long)SIZE_MAX) {
        sa_binary_set_error("buffer length is out of range");
        return 0;
    }
    size_t len = (size_t)length;
    unsigned char* data = (unsigned char*)calloc(len ? len : 1, 1);
    if (!data) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    return sa_binary_take(data, len);
}

int sa_binary_close(SaHandle handle) {
    sa_binary_clear_error();
    SaBufferSlot* slot = sa_binary_slot(handle);
    if (!slot) { sa_binary_set_error("invalid or closed BUFFER handle"); return 0; }
    free(slot->data);
    slot->data = NULL;
    slot->len = 0;
    slot->generation++;
    return 1;
}

SA_DEFINE_HANDLE_DROP(sa_binary_drop, sa_binary_drop_value, sa_binary_close_owned, sa_binary_close, sa_binary_last_error)

long long sa_binary_length(SaHandle handle) {
    sa_binary_clear_error();
    SaBufferSlot* slot = sa_binary_slot(handle);
    if (!slot) { sa_binary_set_error("invalid or closed BUFFER handle"); return -1; }
    if (slot->len > 0x7fffffffffffffffULL) { sa_binary_set_error("buffer length exceeds LONG"); return -1; }
    return (long long)slot->len;
}

int sa_binary_range(SaBufferSlot* slot, long long offset, long long count, size_t* start, size_t* length) {
    if (!slot || offset < 0 || count < 0) return 0;
    if ((unsigned long long)offset > slot->len || (unsigned long long)count > slot->len - (size_t)offset) return 0;
    if (start) *start = (size_t)offset;
    if (length) *length = (size_t)count;
    return 1;
}

SaHandle sa_binary_slice(SaHandle handle, long long offset, long long count) {
    sa_binary_clear_error();
    SaBufferSlot* slot = sa_binary_slot(handle);
    size_t start = 0, len = 0;
    if (!sa_binary_range(slot, offset, count, &start, &len)) { sa_binary_set_error("buffer slice is out of range"); return 0; }
    return sa_binary_from_bytes(slot->data + start, len);
}

int sa_binary_copy(SaHandle target_handle, long long target_offset, SaHandle source_handle, long long source_offset, long long count) {
    sa_binary_clear_error();
    SaBufferSlot* target = sa_binary_slot(target_handle);
    SaBufferSlot* source = sa_binary_slot(source_handle);
    size_t dst = 0, src = 0, len = 0;
    if (!sa_binary_range(target, target_offset, count, &dst, &len) || !sa_binary_range(source, source_offset, count, &src, NULL)) {
        sa_binary_set_error("buffer copy is out of range");
        return 0;
    }
    memmove(target->data + dst, source->data + src, len);
    return 1;
}

int sa_binary_hex_nibble(char ch) {
    if (ch >= '0' && ch <= '9') return ch - '0';
    if (ch >= 'a' && ch <= 'f') return ch - 'a' + 10;
    if (ch >= 'A' && ch <= 'F') return ch - 'A' + 10;
    return -1;
}

SaHandle sa_binary_hex_decode(const char* value) {
    sa_binary_clear_error();
    const char* safe = value ? value : "";
    size_t text_len = strlen(safe);
    if (text_len % 2) { sa_binary_set_error("HEX text must have an even number of characters"); return 0; }
    size_t len = text_len / 2;
    unsigned char* data = (unsigned char*)malloc(len ? len : 1);
    if (!data) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    for (size_t i = 0; i < len; i++) {
        int high = sa_binary_hex_nibble(safe[i * 2]);
        int low = sa_binary_hex_nibble(safe[i * 2 + 1]);
        if (high < 0 || low < 0) { free(data); sa_binary_set_error("HEX text contains a non-hex character"); return 0; }
        data[i] = (unsigned char)((high << 4) | low);
    }
    return sa_binary_take(data, len);
}

char* sa_binary_hex_encode(SaHandle handle) {
    sa_binary_clear_error();
    SaBufferSlot* slot = sa_binary_slot(handle);
    if (!slot) { sa_binary_set_error("invalid or closed BUFFER handle"); return sa_strdup(""); }
    if (slot->len > (SIZE_MAX - 1) / 2) { sa_binary_set_error("buffer is too large to encode"); return sa_strdup(""); }
    const char hex[] = "0123456789ABCDEF";
    char* out = (char*)malloc(slot->len * 2 + 1);
    if (!out) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    for (size_t i = 0; i < slot->len; i++) {
        out[i * 2] = hex[slot->data[i] >> 4];
        out[i * 2 + 1] = hex[slot->data[i] & 15];
    }
    out[slot->len * 2] = '\0';
    return out;
}

int sa_binary_pack(SaHandle handle, long long offset, long long value, int width, int big_endian) {
    sa_binary_clear_error();
    SaBufferSlot* slot = sa_binary_slot(handle);
    size_t start = 0;
    if (!sa_binary_range(slot, offset, width, &start, NULL)) { sa_binary_set_error("packet field is out of range"); return 0; }
    if (width == 2 && (value < 0 || value > 65535)) { sa_binary_set_error("U16 value is out of range"); return 0; }
    if (width == 4 && (value < 0 || (unsigned long long)value > 4294967295ULL)) { sa_binary_set_error("U32 value is out of range"); return 0; }
    uint64_t bits = (uint64_t)value;
    for (int i = 0; i < width; i++) {
        int shift_index = big_endian ? (width - 1 - i) : i;
        slot->data[start + (size_t)i] = (unsigned char)(bits >> (shift_index * 8));
    }
    return 1;
}

long long sa_binary_unpack(SaHandle handle, long long offset, int width, int big_endian) {
    sa_binary_clear_error();
    SaBufferSlot* slot = sa_binary_slot(handle);
    size_t start = 0;
    if (!sa_binary_range(slot, offset, width, &start, NULL)) { sa_binary_set_error("packet field is out of range"); return 0; }
    uint64_t bits = 0;
    for (int i = 0; i < width; i++) {
        int shift_index = big_endian ? (width - 1 - i) : i;
        bits |= (uint64_t)slot->data[start + (size_t)i] << (shift_index * 8);
    }
    int64_t signed_bits = 0;
    memcpy(&signed_bits, &bits, sizeof(signed_bits));
    return (long long)signed_bits;
}

#define SA_BIN_PACK_FN(name, width, be) int name(SaHandle h, long long o, long long v) { return sa_binary_pack(h, o, v, width, be); }
#define SA_BIN_UNPACK_FN(name, width, be) long long name(SaHandle h, long long o) { return sa_binary_unpack(h, o, width, be); }
SA_BIN_PACK_FN(sa_binary_pack_u16_le, 2, 0)
SA_BIN_PACK_FN(sa_binary_pack_u16_be, 2, 1)
SA_BIN_PACK_FN(sa_binary_pack_u32_le, 4, 0)
SA_BIN_PACK_FN(sa_binary_pack_u32_be, 4, 1)
SA_BIN_PACK_FN(sa_binary_pack_u64_le, 8, 0)
SA_BIN_PACK_FN(sa_binary_pack_u64_be, 8, 1)
SA_BIN_UNPACK_FN(sa_binary_unpack_u16_le, 2, 0)
SA_BIN_UNPACK_FN(sa_binary_unpack_u16_be, 2, 1)
SA_BIN_UNPACK_FN(sa_binary_unpack_u32_le, 4, 0)
SA_BIN_UNPACK_FN(sa_binary_unpack_u32_be, 4, 1)
SA_BIN_UNPACK_FN(sa_binary_unpack_u64_le, 8, 0)
SA_BIN_UNPACK_FN(sa_binary_unpack_u64_be, 8, 1)

long long sa_binary_checksum8(SaHandle handle, long long offset, long long count) {
    sa_binary_clear_error();
    SaBufferSlot* slot = sa_binary_slot(handle);
    size_t start = 0, len = 0;
    if (!sa_binary_range(slot, offset, count, &start, &len)) { sa_binary_set_error("checksum range is out of bounds"); return -1; }
    unsigned int sum = 0;
    for (size_t i = 0; i < len; i++) sum = (sum + slot->data[start + i]) & 0xffu;
    return (long long)sum;
}
#endif

#ifdef SA_ENABLE_LIST
/* 动态列表沿用 BUFFER 的槽位 + generation 句柄机制：kind 分 LIST(double 元素) 和
   STR_LIST(char* 元素)，静态类型层面就区分开，把元素类型错误留在编译期而不是运行期。 */
#define SA_LIST_SLOT_COUNT 128
typedef struct {
    double* nums;
    char** strs;
    size_t len;
    size_t cap;
    uint32_t generation;
} SaListSlot;

SaListSlot sa_list_slots[SA_LIST_SLOT_COUNT];
char sa_list_last_error[512] = "";
int sa_list_cleanup_registered = 0;

void sa_list_clear_error(void) { sa_list_last_error[0] = '\0'; }
void sa_list_set_error(const char* message) { snprintf(sa_list_last_error, sizeof(sa_list_last_error), "%s", message ? message : "list error"); }
char* sa_list_last_error_copy(void) { return sa_strdup(sa_list_last_error); }

int sa_list_slot_live(const SaListSlot* slot) { return slot->nums != NULL || slot->strs != NULL; }

void sa_list_slot_free(SaListSlot* slot) {
    if (slot->strs) {
        for (size_t i = 0; i < slot->len; i++) free(slot->strs[i]);
    }
    free(slot->nums);
    free(slot->strs);
    slot->nums = NULL;
    slot->strs = NULL;
    slot->len = 0;
    slot->cap = 0;
}

void sa_list_close_all(void) {
    for (size_t i = 0; i < SA_LIST_SLOT_COUNT; i++) {
        sa_list_slot_free(&sa_list_slots[i]);
        sa_list_slots[i].generation++;
    }
}

SaListSlot* sa_list_slot(SaHandle handle, unsigned int kind) {
    size_t index = 0;
    uint32_t generation = 0;
    if (!sa_handle_parse(handle, kind, SA_LIST_SLOT_COUNT, &index, &generation)) return NULL;
    SaListSlot* slot = &sa_list_slots[index];
    return sa_list_slot_live(slot) && slot->generation == generation ? slot : NULL;
}

SaHandle sa_list_alloc(unsigned int kind) {
    sa_list_clear_error();
    for (size_t i = 0; i < SA_LIST_SLOT_COUNT; i++) {
        SaListSlot* slot = &sa_list_slots[i];
        if (sa_list_slot_live(slot)) continue;
        if (++slot->generation == 0) slot->generation = 1;
        slot->len = 0;
        slot->cap = 8;
        /* cap 常驻非空指针，这样 live 判定可以复用 BUFFER 的“data 非 NULL”惯用法 */
        if (kind == SA_HANDLE_LIST) {
            slot->nums = (double*)malloc(slot->cap * sizeof(double));
            if (!slot->nums) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
        } else {
            slot->strs = (char**)malloc(slot->cap * sizeof(char*));
            if (!slot->strs) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
        }
        if (!sa_list_cleanup_registered) {
            atexit(sa_list_close_all);
            sa_list_cleanup_registered = 1;
        }
        return sa_handle_make(kind, slot->generation, i);
    }
    sa_list_set_error("too many live lists");
    return 0;
}

SaHandle sa_list_new(void) { return sa_list_alloc(SA_HANDLE_LIST); }
SaHandle sa_strlist_new(void) { return sa_list_alloc(SA_HANDLE_STR_LIST); }

int sa_list_grow(SaListSlot* slot) {
    if (slot->len < slot->cap) return 1;
    size_t new_cap = slot->cap * 2;
    if (slot->nums) {
        double* grown = (double*)realloc(slot->nums, new_cap * sizeof(double));
        if (!grown) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
        slot->nums = grown;
    } else {
        char** grown = (char**)realloc(slot->strs, new_cap * sizeof(char*));
        if (!grown) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
        slot->strs = grown;
    }
    slot->cap = new_cap;
    return 1;
}

int sa_list_index_ok(SaListSlot* slot, long long index) {
    return index >= 0 && (unsigned long long)index < (unsigned long long)slot->len;
}

int sa_list_push(SaHandle handle, double value) {
    sa_list_clear_error();
    SaListSlot* slot = sa_list_slot(handle, SA_HANDLE_LIST);
    if (!slot) { sa_list_set_error("invalid or closed LIST handle"); return 0; }
    sa_list_grow(slot);
    slot->nums[slot->len++] = value;
    return 1;
}

double sa_list_pop(SaHandle handle) {
    sa_list_clear_error();
    SaListSlot* slot = sa_list_slot(handle, SA_HANDLE_LIST);
    if (!slot) { sa_list_set_error("invalid or closed LIST handle"); return 0.0; }
    if (slot->len == 0) { sa_list_set_error("pop from empty LIST"); return 0.0; }
    return slot->nums[--slot->len];
}

double sa_list_get(SaHandle handle, long long index) {
    sa_list_clear_error();
    SaListSlot* slot = sa_list_slot(handle, SA_HANDLE_LIST);
    if (!slot) { sa_list_set_error("invalid or closed LIST handle"); return 0.0; }
    if (!sa_list_index_ok(slot, index)) { sa_list_set_error("LIST index is out of range"); return 0.0; }
    return slot->nums[index];
}

int sa_list_set(SaHandle handle, long long index, double value) {
    sa_list_clear_error();
    SaListSlot* slot = sa_list_slot(handle, SA_HANDLE_LIST);
    if (!slot) { sa_list_set_error("invalid or closed LIST handle"); return 0; }
    if (!sa_list_index_ok(slot, index)) { sa_list_set_error("LIST index is out of range"); return 0; }
    slot->nums[index] = value;
    return 1;
}

int sa_list_insert(SaHandle handle, long long index, double value) {
    sa_list_clear_error();
    SaListSlot* slot = sa_list_slot(handle, SA_HANDLE_LIST);
    if (!slot) { sa_list_set_error("invalid or closed LIST handle"); return 0; }
    if (index < 0 || (unsigned long long)index > (unsigned long long)slot->len) { sa_list_set_error("LIST insert index is out of range"); return 0; }
    sa_list_grow(slot);
    memmove(slot->nums + index + 1, slot->nums + index, (slot->len - (size_t)index) * sizeof(double));
    slot->nums[index] = value;
    slot->len++;
    return 1;
}

int sa_list_remove(SaHandle handle, long long index) {
    sa_list_clear_error();
    SaListSlot* slot = sa_list_slot(handle, SA_HANDLE_LIST);
    if (!slot) { sa_list_set_error("invalid or closed LIST handle"); return 0; }
    if (!sa_list_index_ok(slot, index)) { sa_list_set_error("LIST index is out of range"); return 0; }
    memmove(slot->nums + index, slot->nums + index + 1, (slot->len - (size_t)index - 1) * sizeof(double));
    slot->len--;
    return 1;
}

long long sa_list_length(SaHandle handle) {
    sa_list_clear_error();
    SaListSlot* slot = sa_list_slot(handle, SA_HANDLE_LIST);
    if (!slot) { sa_list_set_error("invalid or closed LIST handle"); return -1; }
    return (long long)slot->len;
}

int sa_list_clear(SaHandle handle) {
    sa_list_clear_error();
    SaListSlot* slot = sa_list_slot(handle, SA_HANDLE_LIST);
    if (!slot) { sa_list_set_error("invalid or closed LIST handle"); return 0; }
    slot->len = 0;
    return 1;
}

int sa_list_close(SaHandle handle) {
    sa_list_clear_error();
    SaListSlot* slot = sa_list_slot(handle, SA_HANDLE_LIST);
    if (!slot) { sa_list_set_error("invalid or closed LIST handle"); return 0; }
    sa_list_slot_free(slot);
    slot->generation++;
    return 1;
}

int sa_strlist_push(SaHandle handle, const char* value) {
    sa_list_clear_error();
    SaListSlot* slot = sa_list_slot(handle, SA_HANDLE_STR_LIST);
    if (!slot) { sa_list_set_error("invalid or closed STR_LIST handle"); return 0; }
    sa_list_grow(slot);
    slot->strs[slot->len++] = sa_strdup(value);
    return 1;
}

char* sa_strlist_pop(SaHandle handle) {
    sa_list_clear_error();
    SaListSlot* slot = sa_list_slot(handle, SA_HANDLE_STR_LIST);
    if (!slot) { sa_list_set_error("invalid or closed STR_LIST handle"); return sa_strdup(""); }
    if (slot->len == 0) { sa_list_set_error("pop from empty STR_LIST"); return sa_strdup(""); }
    return slot->strs[--slot->len];
}

char* sa_strlist_get(SaHandle handle, long long index) {
    sa_list_clear_error();
    SaListSlot* slot = sa_list_slot(handle, SA_HANDLE_STR_LIST);
    if (!slot) { sa_list_set_error("invalid or closed STR_LIST handle"); return sa_strdup(""); }
    if (!sa_list_index_ok(slot, index)) { sa_list_set_error("STR_LIST index is out of range"); return sa_strdup(""); }
    return sa_strdup(slot->strs[index]);
}

int sa_strlist_set(SaHandle handle, long long index, const char* value) {
    sa_list_clear_error();
    SaListSlot* slot = sa_list_slot(handle, SA_HANDLE_STR_LIST);
    if (!slot) { sa_list_set_error("invalid or closed STR_LIST handle"); return 0; }
    if (!sa_list_index_ok(slot, index)) { sa_list_set_error("STR_LIST index is out of range"); return 0; }
    free(slot->strs[index]);
    slot->strs[index] = sa_strdup(value);
    return 1;
}

int sa_strlist_insert(SaHandle handle, long long index, const char* value) {
    sa_list_clear_error();
    SaListSlot* slot = sa_list_slot(handle, SA_HANDLE_STR_LIST);
    if (!slot) { sa_list_set_error("invalid or closed STR_LIST handle"); return 0; }
    if (index < 0 || (unsigned long long)index > (unsigned long long)slot->len) { sa_list_set_error("STR_LIST insert index is out of range"); return 0; }
    sa_list_grow(slot);
    memmove(slot->strs + index + 1, slot->strs + index, (slot->len - (size_t)index) * sizeof(char*));
    slot->strs[index] = sa_strdup(value);
    slot->len++;
    return 1;
}

int sa_strlist_remove(SaHandle handle, long long index) {
    sa_list_clear_error();
    SaListSlot* slot = sa_list_slot(handle, SA_HANDLE_STR_LIST);
    if (!slot) { sa_list_set_error("invalid or closed STR_LIST handle"); return 0; }
    if (!sa_list_index_ok(slot, index)) { sa_list_set_error("STR_LIST index is out of range"); return 0; }
    free(slot->strs[index]);
    memmove(slot->strs + index, slot->strs + index + 1, (slot->len - (size_t)index - 1) * sizeof(char*));
    slot->len--;
    return 1;
}

long long sa_strlist_length(SaHandle handle) {
    sa_list_clear_error();
    SaListSlot* slot = sa_list_slot(handle, SA_HANDLE_STR_LIST);
    if (!slot) { sa_list_set_error("invalid or closed STR_LIST handle"); return -1; }
    return (long long)slot->len;
}

int sa_strlist_clear(SaHandle handle) {
    sa_list_clear_error();
    SaListSlot* slot = sa_list_slot(handle, SA_HANDLE_STR_LIST);
    if (!slot) { sa_list_set_error("invalid or closed STR_LIST handle"); return 0; }
    for (size_t i = 0; i < slot->len; i++) free(slot->strs[i]);
    slot->len = 0;
    return 1;
}

int sa_strlist_close(SaHandle handle) {
    sa_list_clear_error();
    SaListSlot* slot = sa_list_slot(handle, SA_HANDLE_STR_LIST);
    if (!slot) { sa_list_set_error("invalid or closed STR_LIST handle"); return 0; }
    sa_list_slot_free(slot);
    slot->generation++;
    return 1;
}

char* sa_strlist_join(SaHandle handle, const char* separator) {
    sa_list_clear_error();
    SaListSlot* slot = sa_list_slot(handle, SA_HANDLE_STR_LIST);
    if (!slot) { sa_list_set_error("invalid or closed STR_LIST handle"); return sa_strdup(""); }
    const char* sep = separator ? separator : "";
    size_t sep_len = strlen(sep);
    size_t total = 1;
    for (size_t i = 0; i < slot->len; i++) {
        total += strlen(slot->strs[i]);
        if (i + 1 < slot->len) total += sep_len;
    }
    char* out = (char*)malloc(total);
    if (!out) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    char* cursor = out;
    for (size_t i = 0; i < slot->len; i++) {
        size_t item_len = strlen(slot->strs[i]);
        memcpy(cursor, slot->strs[i], item_len);
        cursor += item_len;
        if (i + 1 < slot->len) {
            memcpy(cursor, sep, sep_len);
            cursor += sep_len;
        }
    }
    *cursor = '\0';
    return out;
}
#endif

#ifdef SA_ENABLE_MAP
/* STRING key 的关联容器，链地址哈希 + 负载超 1 翻倍 rehash。kind 分 MAP(double 值)
   和 STR_MAP(char* 值)。KEYS 直接产出 STR_LIST 句柄，所以 map feature 总是连带启用 list。 */
#define SA_MAP_SLOT_COUNT 128
typedef struct SaMapEntry {
    char* key;
    double num;
    char* str;
    struct SaMapEntry* next;
} SaMapEntry;

typedef struct {
    SaMapEntry** buckets;
    size_t bucket_count;
    size_t len;
    int is_str;
    uint32_t generation;
} SaMapSlot;

SaMapSlot sa_map_slots[SA_MAP_SLOT_COUNT];
char sa_map_last_error[512] = "";
int sa_map_cleanup_registered = 0;

void sa_map_clear_error(void) { sa_map_last_error[0] = '\0'; }
void sa_map_set_error(const char* message) { snprintf(sa_map_last_error, sizeof(sa_map_last_error), "%s", message ? message : "map error"); }
char* sa_map_last_error_copy(void) { return sa_strdup(sa_map_last_error); }

size_t sa_map_hash(const char* key) {
    unsigned int hash = 2166136261u;
    const unsigned char* p = (const unsigned char*)(key ? key : "");
    while (*p) {
        hash ^= (unsigned int)(*p++);
        hash *= 16777619u;
    }
    return (size_t)hash;
}

void sa_map_slot_free(SaMapSlot* slot) {
    for (size_t i = 0; i < slot->bucket_count; i++) {
        SaMapEntry* entry = slot->buckets[i];
        while (entry) {
            SaMapEntry* next = entry->next;
            free(entry->key);
            free(entry->str);
            free(entry);
            entry = next;
        }
    }
    free(slot->buckets);
    slot->buckets = NULL;
    slot->bucket_count = 0;
    slot->len = 0;
}

void sa_map_close_all(void) {
    for (size_t i = 0; i < SA_MAP_SLOT_COUNT; i++) {
        sa_map_slot_free(&sa_map_slots[i]);
        sa_map_slots[i].generation++;
    }
}

SaMapSlot* sa_map_slot(SaHandle handle, unsigned int kind) {
    size_t index = 0;
    uint32_t generation = 0;
    if (!sa_handle_parse(handle, kind, SA_MAP_SLOT_COUNT, &index, &generation)) return NULL;
    SaMapSlot* slot = &sa_map_slots[index];
    return slot->buckets && slot->generation == generation ? slot : NULL;
}

SaHandle sa_map_alloc(unsigned int kind) {
    sa_map_clear_error();
    for (size_t i = 0; i < SA_MAP_SLOT_COUNT; i++) {
        SaMapSlot* slot = &sa_map_slots[i];
        if (slot->buckets) continue;
        if (++slot->generation == 0) slot->generation = 1;
        slot->bucket_count = 16;
        slot->len = 0;
        slot->is_str = kind == SA_HANDLE_STR_MAP;
        slot->buckets = (SaMapEntry**)calloc(slot->bucket_count, sizeof(SaMapEntry*));
        if (!slot->buckets) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
        if (!sa_map_cleanup_registered) {
            atexit(sa_map_close_all);
            sa_map_cleanup_registered = 1;
        }
        return sa_handle_make(kind, slot->generation, i);
    }
    sa_map_set_error("too many live maps");
    return 0;
}

SaHandle sa_map_new(void) { return sa_map_alloc(SA_HANDLE_MAP); }
SaHandle sa_strmap_new(void) { return sa_map_alloc(SA_HANDLE_STR_MAP); }

SaMapEntry* sa_map_find(SaMapSlot* slot, const char* key) {
    SaMapEntry* entry = slot->buckets[sa_map_hash(key) % slot->bucket_count];
    while (entry) {
        if (strcmp(entry->key, key ? key : "") == 0) return entry;
        entry = entry->next;
    }
    return NULL;
}

void sa_map_rehash(SaMapSlot* slot) {
    if (slot->len <= slot->bucket_count) return;
    size_t new_count = slot->bucket_count * 2;
    SaMapEntry** grown = (SaMapEntry**)calloc(new_count, sizeof(SaMapEntry*));
    if (!grown) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    for (size_t i = 0; i < slot->bucket_count; i++) {
        SaMapEntry* entry = slot->buckets[i];
        while (entry) {
            SaMapEntry* next = entry->next;
            size_t target = sa_map_hash(entry->key) % new_count;
            entry->next = grown[target];
            grown[target] = entry;
            entry = next;
        }
    }
    free(slot->buckets);
    slot->buckets = grown;
    slot->bucket_count = new_count;
}

int sa_map_put(SaHandle handle, unsigned int kind, const char* key, double num, const char* str) {
    sa_map_clear_error();
    SaMapSlot* slot = sa_map_slot(handle, kind);
    if (!slot) { sa_map_set_error(kind == SA_HANDLE_MAP ? "invalid or closed MAP handle" : "invalid or closed STR_MAP handle"); return 0; }
    SaMapEntry* entry = sa_map_find(slot, key);
    if (entry) {
        entry->num = num;
        if (slot->is_str) {
            free(entry->str);
            entry->str = sa_strdup(str);
        }
        return 1;
    }
    entry = (SaMapEntry*)malloc(sizeof(SaMapEntry));
    if (!entry) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    entry->key = sa_strdup(key);
    entry->num = num;
    entry->str = slot->is_str ? sa_strdup(str) : NULL;
    size_t target = sa_map_hash(entry->key) % slot->bucket_count;
    entry->next = slot->buckets[target];
    slot->buckets[target] = entry;
    slot->len++;
    sa_map_rehash(slot);
    return 1;
}

int sa_map_set(SaHandle handle, const char* key, double value) { return sa_map_put(handle, SA_HANDLE_MAP, key, value, NULL); }
int sa_strmap_set(SaHandle handle, const char* key, const char* value) { return sa_map_put(handle, SA_HANDLE_STR_MAP, key, 0.0, value); }

double sa_map_get(SaHandle handle, const char* key) {
    sa_map_clear_error();
    SaMapSlot* slot = sa_map_slot(handle, SA_HANDLE_MAP);
    if (!slot) { sa_map_set_error("invalid or closed MAP handle"); return 0.0; }
    SaMapEntry* entry = sa_map_find(slot, key);
    if (!entry) { sa_map_set_error("MAP key not found"); return 0.0; }
    return entry->num;
}

char* sa_strmap_get(SaHandle handle, const char* key) {
    sa_map_clear_error();
    SaMapSlot* slot = sa_map_slot(handle, SA_HANDLE_STR_MAP);
    if (!slot) { sa_map_set_error("invalid or closed STR_MAP handle"); return sa_strdup(""); }
    SaMapEntry* entry = sa_map_find(slot, key);
    if (!entry) { sa_map_set_error("STR_MAP key not found"); return sa_strdup(""); }
    return sa_strdup(entry->str);
}

int sa_map_has_impl(SaHandle handle, unsigned int kind, const char* key) {
    sa_map_clear_error();
    SaMapSlot* slot = sa_map_slot(handle, kind);
    if (!slot) { sa_map_set_error(kind == SA_HANDLE_MAP ? "invalid or closed MAP handle" : "invalid or closed STR_MAP handle"); return 0; }
    return sa_map_find(slot, key) != NULL;
}

int sa_map_has(SaHandle handle, const char* key) { return sa_map_has_impl(handle, SA_HANDLE_MAP, key); }
int sa_strmap_has(SaHandle handle, const char* key) { return sa_map_has_impl(handle, SA_HANDLE_STR_MAP, key); }

int sa_map_remove_impl(SaHandle handle, unsigned int kind, const char* key) {
    sa_map_clear_error();
    SaMapSlot* slot = sa_map_slot(handle, kind);
    if (!slot) { sa_map_set_error(kind == SA_HANDLE_MAP ? "invalid or closed MAP handle" : "invalid or closed STR_MAP handle"); return 0; }
    SaMapEntry** cursor = &slot->buckets[sa_map_hash(key) % slot->bucket_count];
    while (*cursor) {
        SaMapEntry* entry = *cursor;
        if (strcmp(entry->key, key ? key : "") == 0) {
            *cursor = entry->next;
            free(entry->key);
            free(entry->str);
            free(entry);
            slot->len--;
            return 1;
        }
        cursor = &entry->next;
    }
    sa_map_set_error(kind == SA_HANDLE_MAP ? "MAP key not found" : "STR_MAP key not found");
    return 0;
}

int sa_map_remove(SaHandle handle, const char* key) { return sa_map_remove_impl(handle, SA_HANDLE_MAP, key); }
int sa_strmap_remove(SaHandle handle, const char* key) { return sa_map_remove_impl(handle, SA_HANDLE_STR_MAP, key); }

long long sa_map_length_impl(SaHandle handle, unsigned int kind) {
    sa_map_clear_error();
    SaMapSlot* slot = sa_map_slot(handle, kind);
    if (!slot) { sa_map_set_error(kind == SA_HANDLE_MAP ? "invalid or closed MAP handle" : "invalid or closed STR_MAP handle"); return -1; }
    return (long long)slot->len;
}

long long sa_map_length(SaHandle handle) { return sa_map_length_impl(handle, SA_HANDLE_MAP); }
long long sa_strmap_length(SaHandle handle) { return sa_map_length_impl(handle, SA_HANDLE_STR_MAP); }

SaHandle sa_map_keys_impl(SaHandle handle, unsigned int kind) {
    sa_map_clear_error();
    SaMapSlot* slot = sa_map_slot(handle, kind);
    if (!slot) { sa_map_set_error(kind == SA_HANDLE_MAP ? "invalid or closed MAP handle" : "invalid or closed STR_MAP handle"); return 0; }
    SaHandle keys = sa_strlist_new();
    if (!keys) { sa_map_set_error("cannot allocate STR_LIST for keys"); return 0; }
    for (size_t i = 0; i < slot->bucket_count; i++) {
        for (SaMapEntry* entry = slot->buckets[i]; entry; entry = entry->next) {
            sa_strlist_push(keys, entry->key);
        }
    }
    return keys;
}

SaHandle sa_map_keys(SaHandle handle) { return sa_map_keys_impl(handle, SA_HANDLE_MAP); }
SaHandle sa_strmap_keys(SaHandle handle) { return sa_map_keys_impl(handle, SA_HANDLE_STR_MAP); }

int sa_map_clear_impl(SaHandle handle, unsigned int kind) {
    sa_map_clear_error();
    SaMapSlot* slot = sa_map_slot(handle, kind);
    if (!slot) { sa_map_set_error(kind == SA_HANDLE_MAP ? "invalid or closed MAP handle" : "invalid or closed STR_MAP handle"); return 0; }
    size_t bucket_count = slot->bucket_count;
    for (size_t i = 0; i < bucket_count; i++) {
        SaMapEntry* entry = slot->buckets[i];
        while (entry) {
            SaMapEntry* next = entry->next;
            free(entry->key);
            free(entry->str);
            free(entry);
            entry = next;
        }
        slot->buckets[i] = NULL;
    }
    slot->len = 0;
    return 1;
}

int sa_map_clear(SaHandle handle) { return sa_map_clear_impl(handle, SA_HANDLE_MAP); }
int sa_strmap_clear(SaHandle handle) { return sa_map_clear_impl(handle, SA_HANDLE_STR_MAP); }

int sa_map_close_impl(SaHandle handle, unsigned int kind) {
    sa_map_clear_error();
    SaMapSlot* slot = sa_map_slot(handle, kind);
    if (!slot) { sa_map_set_error(kind == SA_HANDLE_MAP ? "invalid or closed MAP handle" : "invalid or closed STR_MAP handle"); return 0; }
    sa_map_slot_free(slot);
    slot->generation++;
    return 1;
}

int sa_map_close(SaHandle handle) { return sa_map_close_impl(handle, SA_HANDLE_MAP); }
int sa_strmap_close(SaHandle handle) { return sa_map_close_impl(handle, SA_HANDLE_STR_MAP); }
#endif

#ifdef SA_ENABLE_CONTAINER
/* 托管容器只负责搬字节，元素的值语义由编译器填进 SaValueOps（定义在前导区）。
   元素连续存放，所以 BORROW 返回的是槽位内部地址，扩容会让它失效——借用期间冻结容器
   是静态检查的事，运行时这层只保证不越界、不重复释放。 */
#define SA_VEC_SLOT_COUNT 128
typedef struct {
    unsigned char* data;
    size_t length;
    size_t capacity;
    /* ops 非空即活槽位。再单独留一个 live 标志只会多出一处可能和 ops 不一致的状态。 */
    const SaValueOps* ops;
    uint32_t generation;
} SaVecSlot;

SaVecSlot sa_vec_slots[SA_VEC_SLOT_COUNT];
char sa_container_last_error[512] = "";
int sa_container_cleanup_registered = 0;

void sa_container_clear_error(void) { sa_container_last_error[0] = '\0'; }
void sa_container_set_error(const char* message) {
    snprintf(sa_container_last_error, sizeof(sa_container_last_error), "%s", message ? message : "container error");
}
char* sa_container_last_error_copy(void) { return sa_strdup(sa_container_last_error); }

unsigned char* sa_vec_at(SaVecSlot* slot, size_t index) {
    return slot->data + index * slot->ops->size;
}

void sa_vec_drop_range(SaVecSlot* slot, size_t from, size_t count) {
    if (!slot->ops->drop) return;
    for (size_t i = 0; i < count; i++) slot->ops->drop(sa_vec_at(slot, from + i));
}

void sa_vec_slot_free(SaVecSlot* slot) {
    if (!slot->ops) return;
    sa_vec_drop_range(slot, 0, slot->length);
    free(slot->data);
    slot->data = NULL;
    slot->length = 0;
    slot->capacity = 0;
    slot->ops = NULL;
}

void sa_vec_close_all(void) {
    for (size_t i = 0; i < SA_VEC_SLOT_COUNT; i++) {
        sa_vec_slot_free(&sa_vec_slots[i]);
        sa_vec_slots[i].generation++;
    }
}

SaVecSlot* sa_vec_slot(SaHandle handle) {
    size_t index = 0;
    uint32_t generation = 0;
    if (!sa_handle_parse(handle, SA_HANDLE_VEC, SA_VEC_SLOT_COUNT, &index, &generation)) return NULL;
    SaVecSlot* slot = &sa_vec_slots[index];
    return slot->ops && slot->generation == generation ? slot : NULL;
}

SaVecSlot* sa_vec_checked(SaHandle handle) {
    SaVecSlot* slot = sa_vec_slot(handle);
    if (!slot) sa_container_set_error("invalid or closed container handle");
    return slot;
}

SaHandle sa_vec_new(const SaValueOps* ops) {
    sa_container_clear_error();
    if (!ops || ops->size == 0) { sa_container_set_error("container element ops missing"); return 0; }
    for (size_t i = 0; i < SA_VEC_SLOT_COUNT; i++) {
        SaVecSlot* slot = &sa_vec_slots[i];
        if (slot->ops) continue;
        if (++slot->generation == 0) slot->generation = 1;
        /* 空容器不预分配：元素大小是运行期才知道的，推迟到第一次插入省掉一次猜测性 malloc。 */
        slot->data = NULL;
        slot->length = 0;
        slot->capacity = 0;
        slot->ops = ops;
        if (!sa_container_cleanup_registered) {
            atexit(sa_vec_close_all);
            sa_container_cleanup_registered = 1;
        }
        return sa_handle_make(SA_HANDLE_VEC, slot->generation, i);
    }
    sa_container_set_error("too many live containers");
    return 0;
}

/* 容量先备好再提交所有权转移：移动插入要是卡在这一步，源还没被清空，调用方不会丢值。 */
void sa_vec_reserve(SaVecSlot* slot, size_t needed) {
    if (needed <= slot->capacity) return;
    size_t capacity = slot->capacity ? slot->capacity * 2 : 8;
    while (capacity < needed) capacity *= 2;
    /* 字节数乘法要先查溢出：越界乘法是 UB，realloc 看到的会是个被截断的小尺寸。 */
    if (capacity > (size_t)-1 / slot->ops->size) { fputs("SonAlgebraic runtime: container too large\n", stderr); exit(1); }
    unsigned char* grown = (unsigned char*)realloc(slot->data, capacity * slot->ops->size);
    if (!grown) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    slot->data = grown;
    slot->capacity = capacity;
}

int sa_vec_index_ok(SaVecSlot* slot, long long index, int allow_end) {
    long long limit = (long long)slot->length + (allow_end ? 1 : 0);
    if (index >= 0 && index < limit) return 1;
    sa_container_set_error("container index out of range");
    return 0;
}

/* 复制进出容器前确认元素真的可复制。静态检查是主防线，这里兜住 FFI 和生成器的漏网之鱼。 */
int sa_value_copy_allowed(const SaValueOps* ops) {
    if (ops->copyable) return 1;
    sa_container_set_error("container element is move-only; use the MOVE form");
    return 0;
}

void sa_value_copy(const SaValueOps* ops, void* target, const void* source) {
    if (ops->copy) ops->copy(target, source);
    else memcpy(target, source, ops->size);
}

long long sa_vec_length(SaHandle handle) {
    sa_container_clear_error();
    SaVecSlot* slot = sa_vec_checked(handle);
    return slot ? (long long)slot->length : -1;
}

/* value 指向容器自己的元素时 memmove 会让它失效（例如把某个元素再插回同一个容器）。
   借用存续期间容器被冻结，这条路径到不了生成代码里，所以运行时不另做别名检测。 */
int sa_vec_insert(SaHandle handle, long long index, const void* value) {
    sa_container_clear_error();
    SaVecSlot* slot = sa_vec_checked(handle);
    if (!slot || !sa_value_copy_allowed(slot->ops) || !sa_vec_index_ok(slot, index, 1)) return 0;
    sa_vec_reserve(slot, slot->length + 1);
    unsigned char* at = sa_vec_at(slot, (size_t)index);
    memmove(at + slot->ops->size, at, (slot->length - (size_t)index) * slot->ops->size);
    sa_value_copy(slot->ops, at, value);
    slot->length++;
    return 1;
}

int sa_vec_insert_move(SaHandle handle, long long index, void* value) {
    sa_container_clear_error();
    SaVecSlot* slot = sa_vec_checked(handle);
    if (!slot || !sa_vec_index_ok(slot, index, 1)) return 0;
    sa_vec_reserve(slot, slot->length + 1);
    unsigned char* at = sa_vec_at(slot, (size_t)index);
    memmove(at + slot->ops->size, at, (slot->length - (size_t)index) * slot->ops->size);
    memcpy(at, value, slot->ops->size);
    /* 搬完才清源。全 0 是所有元素类型的安全空值（指针 NULL、句柄 0），
       调用方万一漏了重置，析构也不会第二次释放同一份资源。 */
    memset(value, 0, slot->ops->size);
    slot->length++;
    return 1;
}

int sa_vec_push(SaHandle handle, const void* value) {
    SaVecSlot* slot = sa_vec_slot(handle);
    return sa_vec_insert(handle, slot ? (long long)slot->length : 0, value);
}

int sa_vec_push_move(SaHandle handle, void* value) {
    SaVecSlot* slot = sa_vec_slot(handle);
    return sa_vec_insert_move(handle, slot ? (long long)slot->length : 0, value);
}

int sa_vec_get(SaHandle handle, long long index, void* out) {
    sa_container_clear_error();
    SaVecSlot* slot = sa_vec_checked(handle);
    if (!slot || !sa_value_copy_allowed(slot->ops) || !sa_vec_index_ok(slot, index, 0)) return 0;
    /* out 只写不读：调用方给的是一个还没持有资源的槽位，容器不负责释放它的旧值。 */
    sa_value_copy(slot->ops, out, sa_vec_at(slot, (size_t)index));
    return 1;
}

void* sa_vec_borrow(SaHandle handle, long long index) {
    sa_container_clear_error();
    SaVecSlot* slot = sa_vec_checked(handle);
    if (!slot || !sa_vec_index_ok(slot, index, 0)) return NULL;
    return sa_vec_at(slot, (size_t)index);
}

int sa_vec_take(SaHandle handle, long long index, void* out) {
    sa_container_clear_error();
    SaVecSlot* slot = sa_vec_checked(handle);
    if (!slot || !sa_vec_index_ok(slot, index, 0)) return 0;
    unsigned char* at = sa_vec_at(slot, (size_t)index);
    memcpy(out, at, slot->ops->size);
    memmove(at, at + slot->ops->size, (slot->length - (size_t)index - 1) * slot->ops->size);
    slot->length--;
    /* 腾出来的尾槽清零：这份值的所有权已经交出去了，残留字节会让下一次 drop 重复释放。 */
    memset(sa_vec_at(slot, slot->length), 0, slot->ops->size);
    return 1;
}

int sa_vec_set(SaHandle handle, long long index, const void* value) {
    sa_container_clear_error();
    SaVecSlot* slot = sa_vec_checked(handle);
    if (!slot || !sa_value_copy_allowed(slot->ops) || !sa_vec_index_ok(slot, index, 0)) return 0;
    unsigned char* at = sa_vec_at(slot, (size_t)index);
    if ((const void*)at == value) return 1;
    /* 先把新值备在暂存区再释放旧值：源可能是同一个容器里的另一个元素，
       反过来做会在复制之前就把它释放掉。 */
    unsigned char* staging = (unsigned char*)malloc(slot->ops->size);
    if (!staging) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    sa_value_copy(slot->ops, staging, value);
    sa_vec_drop_range(slot, (size_t)index, 1);
    memcpy(at, staging, slot->ops->size);
    free(staging);
    return 1;
}

int sa_vec_set_move(SaHandle handle, long long index, void* value) {
    sa_container_clear_error();
    SaVecSlot* slot = sa_vec_checked(handle);
    if (!slot || !sa_vec_index_ok(slot, index, 0)) return 0;
    unsigned char* at = sa_vec_at(slot, (size_t)index);
    if ((void*)at == value) return 1;
    sa_vec_drop_range(slot, (size_t)index, 1);
    memcpy(at, value, slot->ops->size);
    memset(value, 0, slot->ops->size);
    return 1;
}

int sa_vec_remove(SaHandle handle, long long index) {
    sa_container_clear_error();
    SaVecSlot* slot = sa_vec_checked(handle);
    if (!slot || !sa_vec_index_ok(slot, index, 0)) return 0;
    sa_vec_drop_range(slot, (size_t)index, 1);
    unsigned char* at = sa_vec_at(slot, (size_t)index);
    memmove(at, at + slot->ops->size, (slot->length - (size_t)index - 1) * slot->ops->size);
    slot->length--;
    memset(sa_vec_at(slot, slot->length), 0, slot->ops->size);
    return 1;
}

int sa_vec_clear(SaHandle handle) {
    sa_container_clear_error();
    SaVecSlot* slot = sa_vec_checked(handle);
    if (!slot) return 0;
    sa_vec_drop_range(slot, 0, slot->length);
    if (slot->length) memset(slot->data, 0, slot->length * slot->ops->size);
    slot->length = 0;
    return 1;
}

int sa_vec_close(SaHandle handle) {
    sa_container_clear_error();
    SaVecSlot* slot = sa_vec_checked(handle);
    if (!slot) return 0;
    sa_vec_slot_free(slot);
    slot->generation++;
    return 1;
}

SA_DEFINE_HANDLE_DROP(sa_vec_drop, sa_vec_drop_value, sa_vec_close_owned, sa_vec_close, sa_container_last_error)

/* STRING key 的托管关联容器：链地址哈希，负载超过桶数就翻倍。结构照旧 MAP，
   区别是值走 SaValueOps，key 的副本始终由容器自己持有。 */
#define SA_DICT_SLOT_COUNT 128
typedef struct SaDictEntry {
    char* key;
    struct SaDictEntry* next;
    /* 末尾的 uint64_t 让紧随其后的值区满足 SaHandle 等元素的对齐要求，包括 32 位目标。 */
    uint64_t hash;
    unsigned char value[];
} SaDictEntry;

typedef struct {
    SaDictEntry** buckets;
    size_t bucket_count;
    size_t length;
    const SaValueOps* ops;
    uint32_t generation;
} SaDictSlot;

SaDictSlot sa_dict_slots[SA_DICT_SLOT_COUNT];
int sa_dict_cleanup_registered = 0;

size_t sa_dict_hash(const char* key) {
    /* FNV-1a。旧 MAP 里有一份一模一样的，但它在 SA_ENABLE_MAP 区内，
       引用它就等于把整个旧 map 实现拖进来。 */
    unsigned int hash = 2166136261u;
    const unsigned char* p = (const unsigned char*)(key ? key : "");
    while (*p) {
        hash ^= (unsigned int)(*p++);
        hash *= 16777619u;
    }
    return (size_t)hash;
}

void sa_dict_entry_free(SaDictSlot* slot, SaDictEntry* entry) {
    if (slot->ops->drop) slot->ops->drop(entry->value);
    free(entry->key);
    free(entry);
}

void sa_dict_slot_free(SaDictSlot* slot) {
    if (!slot->ops) return;
    for (size_t i = 0; i < slot->bucket_count; i++) {
        SaDictEntry* entry = slot->buckets[i];
        while (entry) {
            SaDictEntry* next = entry->next;
            sa_dict_entry_free(slot, entry);
            entry = next;
        }
    }
    free(slot->buckets);
    slot->buckets = NULL;
    slot->bucket_count = 0;
    slot->length = 0;
    slot->ops = NULL;
}

void sa_dict_close_all(void) {
    for (size_t i = 0; i < SA_DICT_SLOT_COUNT; i++) {
        sa_dict_slot_free(&sa_dict_slots[i]);
        sa_dict_slots[i].generation++;
    }
}

SaDictSlot* sa_dict_slot(SaHandle handle) {
    size_t index = 0;
    uint32_t generation = 0;
    if (!sa_handle_parse(handle, SA_HANDLE_DICT, SA_DICT_SLOT_COUNT, &index, &generation)) return NULL;
    SaDictSlot* slot = &sa_dict_slots[index];
    return slot->ops && slot->generation == generation ? slot : NULL;
}

SaDictSlot* sa_dict_checked(SaHandle handle) {
    SaDictSlot* slot = sa_dict_slot(handle);
    if (!slot) sa_container_set_error("invalid or closed dict handle");
    return slot;
}

SaHandle sa_dict_new(const SaValueOps* ops) {
    sa_container_clear_error();
    if (!ops || ops->size == 0) { sa_container_set_error("container element ops missing"); return 0; }
    for (size_t i = 0; i < SA_DICT_SLOT_COUNT; i++) {
        SaDictSlot* slot = &sa_dict_slots[i];
        if (slot->ops) continue;
        if (++slot->generation == 0) slot->generation = 1;
        slot->bucket_count = 16;
        slot->length = 0;
        slot->buckets = (SaDictEntry**)calloc(slot->bucket_count, sizeof(SaDictEntry*));
        if (!slot->buckets) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
        slot->ops = ops;
        if (!sa_dict_cleanup_registered) {
            atexit(sa_dict_close_all);
            sa_dict_cleanup_registered = 1;
        }
        return sa_handle_make(SA_HANDLE_DICT, slot->generation, i);
    }
    sa_container_set_error("too many live dicts");
    return 0;
}

SaDictEntry* sa_dict_find(SaDictSlot* slot, const char* key) {
    const char* safe = key ? key : "";
    size_t hash = sa_dict_hash(safe);
    SaDictEntry* entry = slot->buckets[hash % slot->bucket_count];
    while (entry) {
        if (entry->hash == hash && strcmp(entry->key, safe) == 0) return entry;
        entry = entry->next;
    }
    return NULL;
}

void sa_dict_rehash(SaDictSlot* slot) {
    if (slot->length <= slot->bucket_count) return;
    size_t count = slot->bucket_count * 2;
    SaDictEntry** grown = (SaDictEntry**)calloc(count, sizeof(SaDictEntry*));
    if (!grown) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    for (size_t i = 0; i < slot->bucket_count; i++) {
        SaDictEntry* entry = slot->buckets[i];
        while (entry) {
            SaDictEntry* next = entry->next;
            size_t target = entry->hash % count;
            entry->next = grown[target];
            grown[target] = entry;
            entry = next;
        }
    }
    free(slot->buckets);
    slot->buckets = grown;
    slot->bucket_count = count;
}

/* 挂一个值位全零的新条目，由调用方决定是复制还是移动进去。链接和 rehash 都在这里做完：
   rehash 只重排桶数组、不搬动条目本身，所以返回的指针在调用方写值之前不会失效。 */
SaDictEntry* sa_dict_insert_slot(SaDictSlot* slot, const char* key) {
    const char* safe = key ? key : "";
    SaDictEntry* entry = (SaDictEntry*)malloc(sizeof(SaDictEntry) + slot->ops->size);
    if (!entry) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    entry->key = sa_strdup(safe);
    entry->hash = sa_dict_hash(safe);
    memset(entry->value, 0, slot->ops->size);
    size_t target = entry->hash % slot->bucket_count;
    entry->next = slot->buckets[target];
    slot->buckets[target] = entry;
    slot->length++;
    sa_dict_rehash(slot);
    return entry;
}

/* 按 key 摘链但不释放：调用方决定这份值是释放掉还是交出去。 */
SaDictEntry* sa_dict_unlink(SaDictSlot* slot, const char* key) {
    const char* safe = key ? key : "";
    size_t hash = sa_dict_hash(safe);
    SaDictEntry** link = &slot->buckets[hash % slot->bucket_count];
    while (*link) {
        SaDictEntry* entry = *link;
        if (entry->hash == hash && strcmp(entry->key, safe) == 0) {
            *link = entry->next;
            slot->length--;
            return entry;
        }
        link = &entry->next;
    }
    return NULL;
}

long long sa_dict_length(SaHandle handle) {
    sa_container_clear_error();
    SaDictSlot* slot = sa_dict_checked(handle);
    return slot ? (long long)slot->length : -1;
}

int sa_dict_has(SaHandle handle, const char* key) {
    sa_container_clear_error();
    SaDictSlot* slot = sa_dict_checked(handle);
    return slot && sa_dict_find(slot, key) != NULL;
}

int sa_dict_set(SaHandle handle, const char* key, const void* value) {
    sa_container_clear_error();
    SaDictSlot* slot = sa_dict_checked(handle);
    if (!slot || !sa_value_copy_allowed(slot->ops)) return 0;
    SaDictEntry* entry = sa_dict_find(slot, key);
    if (!entry) {
        sa_value_copy(slot->ops, sa_dict_insert_slot(slot, key)->value, value);
        return 1;
    }
    if ((const void*)entry->value == value) return 1;
    /* 和 vec 一样先把新值备在暂存区：源可能是同一容器里的另一个值，
       反过来做会在复制之前就把它释放掉。 */
    unsigned char* staging = (unsigned char*)malloc(slot->ops->size);
    if (!staging) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    sa_value_copy(slot->ops, staging, value);
    if (slot->ops->drop) slot->ops->drop(entry->value);
    memcpy(entry->value, staging, slot->ops->size);
    free(staging);
    return 1;
}

int sa_dict_set_move(SaHandle handle, const char* key, void* value) {
    sa_container_clear_error();
    SaDictSlot* slot = sa_dict_checked(handle);
    if (!slot) return 0;
    SaDictEntry* entry = sa_dict_find(slot, key);
    if (!entry) {
        entry = sa_dict_insert_slot(slot, key);
    } else if ((void*)entry->value == value) {
        return 1;
    } else if (slot->ops->drop) {
        slot->ops->drop(entry->value);
    }
    memcpy(entry->value, value, slot->ops->size);
    /* 搬完才清源，理由同 sa_vec_insert_move。 */
    memset(value, 0, slot->ops->size);
    return 1;
}

int sa_dict_get(SaHandle handle, const char* key, void* out) {
    sa_container_clear_error();
    SaDictSlot* slot = sa_dict_checked(handle);
    if (!slot || !sa_value_copy_allowed(slot->ops)) return 0;
    SaDictEntry* entry = sa_dict_find(slot, key);
    if (!entry) { sa_container_set_error("dict key not found"); return 0; }
    sa_value_copy(slot->ops, out, entry->value);
    return 1;
}

void* sa_dict_borrow(SaHandle handle, const char* key) {
    sa_container_clear_error();
    SaDictSlot* slot = sa_dict_checked(handle);
    if (!slot) return NULL;
    SaDictEntry* entry = sa_dict_find(slot, key);
    if (!entry) { sa_container_set_error("dict key not found"); return NULL; }
    return entry->value;
}

int sa_dict_take(SaHandle handle, const char* key, void* out) {
    sa_container_clear_error();
    SaDictSlot* slot = sa_dict_checked(handle);
    if (!slot) return 0;
    SaDictEntry* entry = sa_dict_unlink(slot, key);
    if (!entry) { sa_container_set_error("dict key not found"); return 0; }
    memcpy(out, entry->value, slot->ops->size);
    /* 值的所有权转给了调用方，所以这里只回收条目本身，不走 drop。 */
    free(entry->key);
    free(entry);
    return 1;
}

int sa_dict_remove(SaHandle handle, const char* key) {
    sa_container_clear_error();
    SaDictSlot* slot = sa_dict_checked(handle);
    if (!slot) return 0;
    SaDictEntry* entry = sa_dict_unlink(slot, key);
    if (!entry) { sa_container_set_error("dict key not found"); return 0; }
    sa_dict_entry_free(slot, entry);
    return 1;
}

/* key 的副本交给调用方给的 STRING ops：STRING 胶水由后端按实际类型生成，
   不预置在这块里，免得容器一启用就连带拖上别的运行时。 */
SaHandle sa_dict_keys(SaHandle handle, const SaValueOps* string_ops) {
    sa_container_clear_error();
    SaDictSlot* slot = sa_dict_checked(handle);
    if (!slot) return 0;
    SaHandle keys = sa_vec_new(string_ops);
    if (!keys) return 0;
    for (size_t i = 0; i < slot->bucket_count; i++) {
        for (SaDictEntry* entry = slot->buckets[i]; entry; entry = entry->next) {
            if (!sa_vec_push(keys, &entry->key)) {
                sa_vec_close(keys);
                sa_container_set_error("dict keys need a copyable STRING ops table");
                return 0;
            }
        }
    }
    return keys;
}

int sa_dict_clear(SaHandle handle) {
    sa_container_clear_error();
    SaDictSlot* slot = sa_dict_checked(handle);
    if (!slot) return 0;
    for (size_t i = 0; i < slot->bucket_count; i++) {
        SaDictEntry* entry = slot->buckets[i];
        while (entry) {
            SaDictEntry* next = entry->next;
            sa_dict_entry_free(slot, entry);
            entry = next;
        }
        slot->buckets[i] = NULL;
    }
    slot->length = 0;
    return 1;
}

int sa_dict_close(SaHandle handle) {
    sa_container_clear_error();
    SaDictSlot* slot = sa_dict_checked(handle);
    if (!slot) return 0;
    sa_dict_slot_free(slot);
    slot->generation++;
    return 1;
}

SA_DEFINE_HANDLE_DROP(sa_dict_drop, sa_dict_drop_value, sa_dict_close_owned, sa_dict_close, sa_container_last_error)

/* 零依赖的元素操作：标量按字节复制、不需要析构。STRING、SYMBOL、ENTITY 和托管句柄元素的
   胶水由后端按实际类型生成——预置在这里会让任何用到容器的程序都拖上整段 SYMBOL 或
   callable 运行时，因为 feature 区是整块取舍的。 */
const SaValueOps sa_ops_long = { sizeof(long long), 1, NULL, NULL };
const SaValueOps sa_ops_double = { sizeof(double), 1, NULL, NULL };
const SaValueOps sa_ops_float = { sizeof(float), 1, NULL, NULL };
const SaValueOps sa_ops_bool = { sizeof(int), 1, NULL, NULL };
const SaValueOps sa_ops_handle = { sizeof(SaHandle), 1, NULL, NULL };
const SaValueOps sa_ops_pointer = { sizeof(void*), 1, NULL, NULL };
/* 容器套容器：元素就是子容器句柄，只能移动，析构转交给子容器自己的 drop。 */
const SaValueOps sa_ops_vec = { sizeof(SaHandle), 0, NULL, sa_vec_drop_value };
const SaValueOps sa_ops_dict = { sizeof(SaHandle), 0, NULL, sa_dict_drop_value };
#endif

#ifdef _WIN32
wchar_t* sa_win_widen(const char* value) {
    const char* safe = value ? value : "";
    int count = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, safe, -1, NULL, 0);
    if (count <= 0) return NULL;
    wchar_t* out = (wchar_t*)malloc((size_t)count * sizeof(wchar_t));
    if (!out) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    if (!MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, safe, -1, out, count)) {
        free(out);
        return NULL;
    }
    return out;
}

char* sa_win_narrow(const wchar_t* value) {
    const wchar_t* safe = value ? value : L"";
    int count = WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, safe, -1, NULL, 0, NULL, NULL);
    if (count <= 0) return NULL;
    char* out = (char*)malloc((size_t)count);
    if (!out) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    if (!WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, safe, -1, out, count, NULL, NULL)) {
        free(out);
        return NULL;
    }
    return out;
}
#endif

long long sa_str_length(const char* value) {
    return (long long)strlen(value ? value : "");
}

char* sa_str_concat(const char* a, const char* b) {
    const char* sa = a ? a : "";
    const char* sb = b ? b : "";
    size_t la = strlen(sa);
    size_t lb = strlen(sb);
    char* out = (char*)malloc(la + lb + 1);
    if (!out) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    memcpy(out, sa, la);
    memcpy(out + la, sb, lb + 1);
    return out;
}

char* sa_str_slice(const char* value, long long start, long long count) {
    const char* safe = value ? value : "";
    long long len = (long long)strlen(safe);
    if (start < 0) start = 0;
    if (start > len) start = len;
    if (count < 0) count = 0;
    /* 写成减法而不是 start + count > len：start 已裁到 <= len，len - start 必然非负，
       这样 count 取到 LLONG_MAX 也不会有有符号溢出 UB（sa_binary_range 同样写法）。 */
    if (count > len - start) count = len - start;
    char* out = (char*)malloc((size_t)count + 1);
    if (!out) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    memcpy(out, safe + start, (size_t)count);
    out[count] = '\0';
    return out;
}

long long sa_str_find(const char* value, const char* needle) {
    const char* safe = value ? value : "";
    const char* sub = needle ? needle : "";
    const char* hit = strstr(safe, sub);
    return hit ? (long long)(hit - safe) : -1;
}

char* sa_str_upper(const char* value) {
    char* out = sa_strdup(value);
    for (char* p = out; *p; ++p) {
        if (*p >= 'a' && *p <= 'z') *p = (char)(*p - 'a' + 'A');
    }
    return out;
}

char* sa_str_lower(const char* value) {
    char* out = sa_strdup(value);
    for (char* p = out; *p; ++p) {
        if (*p >= 'A' && *p <= 'Z') *p = (char)(*p - 'A' + 'a');
    }
    return out;
}

char* sa_str_trim(const char* value) {
    const char* whitespace = " \t\n\r\v\f";
    const char* start = value ? value : "";
    start += strspn(start, whitespace);
    size_t length = strlen(start);
    while (length > 0 && strchr(whitespace, start[length - 1])) --length;
    char* out = (char*)malloc(length + 1);
    if (!out) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    memcpy(out, start, length);
    out[length] = '\0';
    return out;
}

char* sa_str_replace(const char* value, const char* old_sub, const char* new_sub) {
    const char* safe = value ? value : "";
    const char* from = old_sub ? old_sub : "";
    const char* to = new_sub ? new_sub : "";
    size_t from_len = strlen(from);
    if (from_len == 0) return sa_strdup(safe);  /* 空匹配串：原样返回 */
    size_t to_len = strlen(to);
    /* 先统计出现次数，算出精确缓冲大小 */
    size_t count = 0;
    for (const char* p = safe; (p = strstr(p, from)) != NULL; p += from_len) count++;
    size_t out_len = strlen(safe) + count * (to_len > from_len ? to_len - from_len : 0)
                     - count * (from_len > to_len ? from_len - to_len : 0);
    char* out = (char*)malloc(out_len + 1);
    if (!out) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    char* dst = out;
    const char* src = safe;
    const char* hit;
    while ((hit = strstr(src, from)) != NULL) {
        size_t prefix = (size_t)(hit - src);
        memcpy(dst, src, prefix);
        dst += prefix;
        memcpy(dst, to, to_len);
        dst += to_len;
        src = hit + from_len;
    }
    strcpy(dst, src);
    return out;
}

void sa_set_string(char** target, const char* value) {
    char* next = sa_strdup(value);
    free(*target);
    *target = next;
}

void sa_set_error(SaError* target, const SaError* value) {
    free(target->message);
    *target = *value;
    target->message = sa_strdup(value->message ? value->message : "");
}

void sa_error_clear(SaError* target) {
    free(target->message);
    target->message = NULL;
    target->err_code = 0;
    target->type = "ERR_NONE";
    target->line_number = 0;
    target->sub_name = NULL;
}

void sa_raise_new(const char* type, const char* message, int line_number, const char* sub_name) {
    sa_error_clear(&sa_current_error);
    sa_current_error.err_code = sa_error_code(type);
    sa_current_error.type = type;
    sa_current_error.message = sa_strdup(message ? message : "");
    sa_current_error.line_number = line_number;
    sa_current_error.sub_name = sub_name;
}

/* 把待抛错误装入 sa_current_error，但不跳转。THROW 由 codegen 拆成
 * raise -> 清理当前 SUB 局部资源 -> dispatch 三步，保证 longjmp 前不泄漏局部。
 * error == &sa_current_error 时是重抛，跳过自拷贝避免 use-after-free。 */
void sa_raise_error(const SaError* error) {
    if (error != &sa_current_error) {
        sa_set_error(&sa_current_error, error);
    }
}

void sa_throw_dispatch(void) {
    if (sa_try_top <= 0) {
        fprintf(stderr, "Uncaught SonAlgebraic error %s at line %d: %s\n", sa_current_error.type, sa_current_error.line_number, sa_current_error.message);
        /* 与正常退出路径保持一致：退出前释放错误自身的 message，避免泄漏检测工具误报。 */
        sa_error_clear(&sa_current_error);
        exit(1);
    }
    SA_LONGJMP(sa_try_stack[sa_try_top - 1].env);
}

void sa_throw_new(const char* type, const char* message, int line_number, const char* sub_name) {
    sa_raise_new(type, message, line_number, sub_name);
    sa_throw_dispatch();
}

void sa_throw_error(const SaError* error) {
    sa_raise_error(error);
    sa_throw_dispatch();
}

/* 空函数引用被调用时抛 SA 异常而不是在野指针上段错误：TRY 接得住，接不住也有行号。 */
SaSubFn sa_sub_check(SaSubFn fn, int line_number, const char* sub_name) {
    if (!fn) {
        sa_throw_new("ERR_NULL_CALL", "call through a NULL function reference", line_number, sub_name);
    }
    return fn;
}

/* 从空引用生成 callable 不在这里报错，推迟到调用时由 sa_callable_fn 报：NEW SUB 是普通
 * 语句，没有异常落地垫，在这里抛会漏掉当前帧的局部资源。 */
SaCallable* sa_callable_new(SaSubFn fn) {
    SaCallable* callable = (SaCallable*)malloc(sizeof(SaCallable));
    if (!callable) {
        fputs("SonAlgebraic runtime: out of memory\n", stderr);
        exit(1);
    }
    callable->fn = fn;
    callable->refs = 1;
    return callable;
}

SaCallable* sa_callable_retain(SaCallable* callable) {
    if (callable) callable->refs++;
    return callable;
}

void sa_callable_release(SaCallable* callable) {
    if (callable && --callable->refs == 0) free(callable);
}

void sa_callable_set(SaCallable** target, SaCallable* value) {
    /* 先 retain 再 release：自赋值 h = h 时计数不会先掉到 0 */
    sa_callable_retain(value);
    sa_callable_release(*target);
    *target = value;
}

SaSubFn sa_callable_fn(SaCallable* callable, int line_number, const char* sub_name) {
    if (!callable) {
        sa_throw_new("ERR_NULL_CALL", "call through a NULL callable", line_number, sub_name);
    }
    return sa_sub_check(callable->fn, line_number, sub_name);
}

double sa_number(const char* value) {
    return strtod(value ? value : "0", NULL);
}

char* sa_to_string_long(long long value) {
    char buffer[64];
    snprintf(buffer, sizeof(buffer), "%lld", value);
    return sa_strdup(buffer);
}

char* sa_to_string_double(double value) {
    char buffer[128];
    snprintf(buffer, sizeof(buffer), "%.15g", value);
    return sa_strdup(buffer);
}

char* sa_to_string_pointer(void* value) {
    char buffer[64];
    snprintf(buffer, sizeof(buffer), "%p", value);
    return sa_strdup(buffer);
}

void sa_sb_init(SaStringBuilder* builder) {
    builder->cap = 64;
    builder->len = 0;
    builder->data = (char*)malloc(builder->cap);
    if (!builder->data) {
        fputs("SonAlgebraic runtime: out of memory\n", stderr);
        exit(1);
    }
    builder->data[0] = '\0';
}

void sa_sb_append(SaStringBuilder* builder, const char* value) {
    const char* safe = value ? value : "";
    size_t add = strlen(safe);
    while (builder->len + add + 1 > builder->cap) {
        builder->cap *= 2;
        builder->data = (char*)realloc(builder->data, builder->cap);
        if (!builder->data) {
            fputs("SonAlgebraic runtime: out of memory\n", stderr);
            exit(1);
        }
    }
    memcpy(builder->data + builder->len, safe, add + 1);
    builder->len += add;
}

char* sa_sb_take(SaStringBuilder* builder) {
    char* data = builder->data;
    builder->data = NULL;
    builder->len = 0;
    builder->cap = 0;
    return data;
}

SaSymbol sa_symbol_new(SaSymbolKind kind, const char* text, char op, SaSymbol left, SaSymbol right) {
    SaSymbol node = (SaSymbol)malloc(sizeof(SaSymbolNode));
    if (!node) {
        fputs("SonAlgebraic runtime: out of memory\n", stderr);
        exit(1);
    }
    node->kind = kind;
    node->text = text ? sa_strdup(text) : NULL;
    node->op = op;
    node->left = left;
    node->right = right;
    return node;
}

SaSymbol sa_symbol_const(const char* text) {
    return sa_symbol_new(SA_SYM_CONST, text, 0, NULL, NULL);
}

SaSymbol sa_symbol_var(const char* name) {
    return sa_symbol_new(SA_SYM_VAR, name, 0, NULL, NULL);
}

SaSymbol sa_symbol_func(const char* name, SaSymbol arg) {
    return sa_symbol_new(SA_SYM_FUNC, name, 0, arg, NULL);
}

SaSymbol sa_symbol_op(char op, SaSymbol left, SaSymbol right) {
    return sa_symbol_new(SA_SYM_OP, NULL, op, left, right);
}

SaSymbol sa_symbol_clone(SaSymbol s) {
    if (!s) return NULL;
    return sa_symbol_new(s->kind, s->text, s->op, sa_symbol_clone(s->left), sa_symbol_clone(s->right));
}

void sa_symbol_free(SaSymbol symbol);
int sa_symbol_is_const_value(SaSymbol s, double* out);

/* 数值求值：CONST 解析为数字，VAR 视为 0（应先 SUBST 消除自由变量） */
double sa_symbol_eval(SaSymbol s) {
    if (!s) return 0.0;
    if (s->kind == SA_SYM_CONST) return strtod(s->text ? s->text : "0", NULL);
    if (s->kind == SA_SYM_VAR) return 0.0;
    if (s->kind == SA_SYM_FUNC) {
        double value = sa_symbol_eval(s->left);
        if (s->text && strcmp(s->text, "LOG") == 0) return log(value);
        if (s->text && strcmp(s->text, "EXP") == 0) return exp(value);
        if (s->text && strcmp(s->text, "SIN") == 0) return sin(value);
        if (s->text && strcmp(s->text, "COS") == 0) return cos(value);
        if (s->text && strcmp(s->text, "TAN") == 0) return tan(value);
        if (s->text && strcmp(s->text, "SQRT") == 0) return sqrt(value);
        return 0.0;
    }
    double l = sa_symbol_eval(s->left);
    double r = sa_symbol_eval(s->right);
    switch (s->op) {
        case '+': return l + r;
        case '-': return l - r;
        case '*': return l * r;
        case '/': return r != 0.0 ? l / r : 0.0;
        case '^': return pow(l, r);
        default: return 0.0;
    }
}

/* 把名为 var 的自由变量替换为常数 value */
SaSymbol sa_symbol_subst(SaSymbol s, const char* var, double value) {
    if (!s) return NULL;
    if (s->kind == SA_SYM_VAR && s->text && strcmp(s->text, var) == 0) {
        char buf[64];
        snprintf(buf, sizeof(buf), "%g", value);
        return sa_symbol_const(buf);
    }
    if (s->kind == SA_SYM_OP) {
        return sa_symbol_op(s->op, sa_symbol_subst(s->left, var, value), sa_symbol_subst(s->right, var, value));
    }
    if (s->kind == SA_SYM_FUNC) {
        return sa_symbol_func(s->text, sa_symbol_subst(s->left, var, value));
    }
    return sa_symbol_clone(s);
}

/* 对 var 求符号导数，支持 + - * / 和常数指数幂。 */
SaSymbol sa_symbol_deriv(SaSymbol s, const char* var) {
    if (!s) return sa_symbol_const("0");
    if (s->kind == SA_SYM_CONST) return sa_symbol_const("0");
    if (s->kind == SA_SYM_VAR) {
        return sa_symbol_const((s->text && strcmp(s->text, var) == 0) ? "1" : "0");
    }
    if (s->kind == SA_SYM_FUNC) {
        SaSymbol inner_deriv = sa_symbol_deriv(s->left, var);
        if (s->text && strcmp(s->text, "LOG") == 0) {
            return sa_symbol_op('/', inner_deriv, sa_symbol_clone(s->left));
        }
        if (s->text && strcmp(s->text, "EXP") == 0) {
            return sa_symbol_op('*', sa_symbol_func("EXP", sa_symbol_clone(s->left)), inner_deriv);
        }
        if (s->text && strcmp(s->text, "SIN") == 0) {
            return sa_symbol_op('*', sa_symbol_func("COS", sa_symbol_clone(s->left)), inner_deriv);
        }
        if (s->text && strcmp(s->text, "COS") == 0) {
            return sa_symbol_op('*', sa_symbol_const("-1"), sa_symbol_op('*', sa_symbol_func("SIN", sa_symbol_clone(s->left)), inner_deriv));
        }
        /* TAN 和 SQRT 以前落到下面的兜底分支，静默返回 0——eval/simplify 支持这两个
           函数，求导却不支持，用户拿到的是看着合法但数学上错误的表达式。 */
        if (s->text && strcmp(s->text, "TAN") == 0) {
            /* u' / COS(u)^2 */
            return sa_symbol_op('/', inner_deriv,
                sa_symbol_op('^', sa_symbol_func("COS", sa_symbol_clone(s->left)), sa_symbol_const("2")));
        }
        if (s->text && strcmp(s->text, "SQRT") == 0) {
            /* u' / (2 * SQRT(u)) */
            return sa_symbol_op('/', inner_deriv,
                sa_symbol_op('*', sa_symbol_const("2"), sa_symbol_func("SQRT", sa_symbol_clone(s->left))));
        }
        sa_symbol_free(inner_deriv);
        return sa_symbol_const("0");
    }
    /* OP 节点 */
    SaSymbol dl = sa_symbol_deriv(s->left, var);
    SaSymbol dr = sa_symbol_deriv(s->right, var);
    if (s->op == '+' || s->op == '-') {
        return sa_symbol_op(s->op, dl, dr);
    }
    if (s->op == '*') {
        /* (l*r)' = l'*r + l*r' */
        SaSymbol left_term = sa_symbol_op('*', dl, sa_symbol_clone(s->right));
        SaSymbol right_term = sa_symbol_op('*', sa_symbol_clone(s->left), dr);
        return sa_symbol_op('+', left_term, right_term);
    }
    if (s->op == '/') {
        /* (l/r)' = (l'*r - l*r') / (r*r) */
        SaSymbol num_left = sa_symbol_op('*', dl, sa_symbol_clone(s->right));
        SaSymbol num_right = sa_symbol_op('*', sa_symbol_clone(s->left), dr);
        SaSymbol numerator = sa_symbol_op('-', num_left, num_right);
        SaSymbol denom = sa_symbol_op('*', sa_symbol_clone(s->right), sa_symbol_clone(s->right));
        return sa_symbol_op('/', numerator, denom);
    }
    if (s->op == '^') {
        double exponent = 0.0;
        if (sa_symbol_is_const_value(s->right, &exponent)) {
            sa_symbol_free(dr);
            if (exponent == 0.0) {
                sa_symbol_free(dl);
                return sa_symbol_const("0");
            }
            if (exponent == 1.0) {
                return dl;
            }
            char coeff_buf[64];
            char exp_buf[64];
            snprintf(coeff_buf, sizeof(coeff_buf), "%g", exponent);
            snprintf(exp_buf, sizeof(exp_buf), "%g", exponent - 1.0);
            SaSymbol coeff = sa_symbol_const(coeff_buf);
            SaSymbol reduced_power = sa_symbol_op('^', sa_symbol_clone(s->left), sa_symbol_const(exp_buf));
            return sa_symbol_op('*', sa_symbol_op('*', coeff, reduced_power), dl);
        }
        SaSymbol term_left = sa_symbol_op('*', dr, sa_symbol_func("LOG", sa_symbol_clone(s->left)));
        SaSymbol quotient = sa_symbol_op('/', dl, sa_symbol_clone(s->left));
        SaSymbol term_right = sa_symbol_op('*', sa_symbol_clone(s->right), quotient);
        SaSymbol inner = sa_symbol_op('+', term_left, term_right);
        return sa_symbol_op('*', sa_symbol_clone(s), inner);
    }
    sa_symbol_free(dl);
    sa_symbol_free(dr);
    return sa_symbol_const("0");
}

int sa_symbol_is_const_value(SaSymbol s, double* out) {
    if (s && s->kind == SA_SYM_CONST) {
        char* end = NULL;
        double v = strtod(s->text ? s->text : "0", &end);
        if (end && *end == '\0') { *out = v; return 1; }
    }
    return 0;
}

/* 代数化简：常量折叠 + 单位元/零元规则（x+0, x*1, x*0 等） */
SaSymbol sa_symbol_simplify(SaSymbol s) {
    if (!s) return NULL;
    if (s->kind == SA_SYM_FUNC) {
        SaSymbol arg = sa_symbol_simplify(s->left);
        double value;
        if (sa_symbol_is_const_value(arg, &value)) {
            double res = 0.0;
            int fold = 1;
            if (s->text && strcmp(s->text, "LOG") == 0) res = log(value);
            else if (s->text && strcmp(s->text, "EXP") == 0) res = exp(value);
            else if (s->text && strcmp(s->text, "SIN") == 0) res = sin(value);
            else if (s->text && strcmp(s->text, "COS") == 0) res = cos(value);
            else if (s->text && strcmp(s->text, "TAN") == 0) res = tan(value);
            else if (s->text && strcmp(s->text, "SQRT") == 0) res = sqrt(value);
            else fold = 0;
            if (fold) {
                sa_symbol_free(arg);
                char buf[64];
                snprintf(buf, sizeof(buf), "%g", res);
                return sa_symbol_const(buf);
            }
        }
        return sa_symbol_func(s->text, arg);
    }
    if (s->kind != SA_SYM_OP) return sa_symbol_clone(s);
    SaSymbol l = sa_symbol_simplify(s->left);
    SaSymbol r = sa_symbol_simplify(s->right);
    double lv, rv;
    int lc = sa_symbol_is_const_value(l, &lv);
    int rc = sa_symbol_is_const_value(r, &rv);
    /* 两侧都是常量：直接折叠 */
    if (lc && rc) {
        double res = 0.0;
        switch (s->op) {
            case '+': res = lv + rv; break;
            case '-': res = lv - rv; break;
            case '*': res = lv * rv; break;
            case '/': res = rv != 0.0 ? lv / rv : 0.0; break;
            case '^': res = pow(lv, rv); break;
        }
        sa_symbol_free(l);
        sa_symbol_free(r);
        char buf[64];
        snprintf(buf, sizeof(buf), "%g", res);
        return sa_symbol_const(buf);
    }
    /* 单位元/零元 */
    if (s->op == '+') {
        if (lc && lv == 0.0) { sa_symbol_free(l); return r; }
        if (rc && rv == 0.0) { sa_symbol_free(r); return l; }
    }
    if (s->op == '-') {
        if (rc && rv == 0.0) { sa_symbol_free(r); return l; }
    }
    if (s->op == '*') {
        if ((lc && lv == 0.0) || (rc && rv == 0.0)) {
            sa_symbol_free(l); sa_symbol_free(r);
            return sa_symbol_const("0");
        }
        if (lc && lv == 1.0) { sa_symbol_free(l); return r; }
        if (rc && rv == 1.0) { sa_symbol_free(r); return l; }
    }
    if (s->op == '/') {
        if (rc && rv == 1.0) { sa_symbol_free(r); return l; }
    }
    if (s->op == '^') {
        if (rc && rv == 0.0) {
            sa_symbol_free(l); sa_symbol_free(r);
            return sa_symbol_const("1");
        }
        if (rc && rv == 1.0) { sa_symbol_free(r); return l; }
        if (lc && lv == 0.0) {
            sa_symbol_free(l); sa_symbol_free(r);
            return sa_symbol_const("0");
        }
        if (lc && lv == 1.0) {
            sa_symbol_free(l); sa_symbol_free(r);
            return sa_symbol_const("1");
        }
    }
    return sa_symbol_op(s->op, l, r);
}

void sa_symbol_free(SaSymbol symbol) {
    if (!symbol) return;
    sa_symbol_free(symbol->left);
    sa_symbol_free(symbol->right);
    free(symbol->text);
    free(symbol);
}

void sa_symbol_to_builder(SaStringBuilder* builder, SaSymbol symbol) {
    if (!symbol) {
        sa_sb_append(builder, "<null-symbol>");
        return;
    }
    if (symbol->kind == SA_SYM_CONST || symbol->kind == SA_SYM_VAR) {
        sa_sb_append(builder, symbol->text);
        return;
    }
    if (symbol->kind == SA_SYM_FUNC) {
        sa_sb_append(builder, symbol->text ? symbol->text : "<func>");
        sa_sb_append(builder, "(");
        sa_symbol_to_builder(builder, symbol->left);
        sa_sb_append(builder, ")");
        return;
    }
    const char* op = symbol->op == '^' ? " ** " : NULL;
    char op_buf[4] = {' ', symbol->op, ' ', '\0'};
    if (!op) op = op_buf;
    sa_sb_append(builder, "(");
    sa_symbol_to_builder(builder, symbol->left);
    sa_sb_append(builder, op);
    sa_symbol_to_builder(builder, symbol->right);
    sa_sb_append(builder, ")");
}

char* sa_symbol_to_string(SaSymbol symbol) {
    SaStringBuilder builder;
    sa_sb_init(&builder);
    sa_symbol_to_builder(&builder, symbol);
    return sa_sb_take(&builder);
}

#ifdef SA_ENABLE_NET
#ifdef _WIN32
typedef SOCKET SaSocket;
typedef int SaSockLen;
#define SA_NET_INVALID_SOCKET INVALID_SOCKET
#define sa_net_close_socket closesocket
#else
typedef int SaSocket;
typedef socklen_t SaSockLen;
#define SA_NET_INVALID_SOCKET (-1)
#define sa_net_close_socket close
#endif

#define SA_NET_SLOT_COUNT 64
typedef struct {
    SaSocket socket;
    uint32_t generation;
    int active;
    void* tls_state;
} SaNetSocketSlot;

typedef struct {
    SaSocket socket;
    int family;
    uint32_t generation;
    int active;
} SaUdpSocketSlot;

SaNetSocketSlot sa_net_stream_slots[SA_NET_SLOT_COUNT];
SaNetSocketSlot sa_tcp_listener_slots[SA_NET_SLOT_COUNT];
SaUdpSocketSlot sa_udp_socket_slots[SA_NET_SLOT_COUNT];
char sa_net_last_error[512] = "";
char* sa_net_last_headers = NULL;
long long sa_net_last_code = 0;
char sa_net_last_peer_host[256] = "";
long long sa_net_last_peer_port = 0;
int sa_net_runtime_initialized = 0;

#ifdef SA_ENABLE_TLS
#ifdef _WIN32
typedef struct {
    CredHandle credentials;
    CtxtHandle context;
    SecPkgContext_StreamSizes sizes;
    int credentials_valid;
    int context_valid;
    unsigned char* encrypted;
    size_t encrypted_len;
    size_t encrypted_cap;
    unsigned char* pending_plain;
    size_t pending_plain_len;
    size_t pending_plain_offset;
} SaTlsState;
#else
typedef struct {
    SSL_CTX* context;
    SSL* session;
} SaTlsState;
#endif
#endif

void sa_net_tls_free_state(void* raw_state) {
#ifdef SA_ENABLE_TLS
    SaTlsState* state = (SaTlsState*)raw_state;
    if (!state) return;
#ifdef _WIN32
    if (state->context_valid) DeleteSecurityContext(&state->context);
    if (state->credentials_valid) FreeCredentialsHandle(&state->credentials);
    free(state->encrypted);
    free(state->pending_plain);
#else
    if (state->session) SSL_free(state->session);
    if (state->context) SSL_CTX_free(state->context);
#endif
    free(state);
#else
    (void)raw_state;
#endif
}

void sa_net_close_all(void) {
    for (size_t i = 0; i < SA_NET_SLOT_COUNT; i++) {
        if (sa_net_stream_slots[i].active) {
            sa_net_tls_free_state(sa_net_stream_slots[i].tls_state);
            sa_net_close_socket(sa_net_stream_slots[i].socket);
        }
        if (sa_tcp_listener_slots[i].active) sa_net_close_socket(sa_tcp_listener_slots[i].socket);
        if (sa_udp_socket_slots[i].active && sa_udp_socket_slots[i].socket != SA_NET_INVALID_SOCKET) sa_net_close_socket(sa_udp_socket_slots[i].socket);
        sa_net_stream_slots[i].active = 0;
        sa_tcp_listener_slots[i].active = 0;
        sa_udp_socket_slots[i].active = 0;
    }
#ifdef _WIN32
    if (sa_net_runtime_initialized) WSACleanup();
#endif
    sa_net_runtime_initialized = 0;
}

int sa_net_initialize(void) {
    if (sa_net_runtime_initialized) return 1;
#ifdef _WIN32
    WSADATA data;
    int result = WSAStartup(MAKEWORD(2, 2), &data);
    if (result != 0) {
        snprintf(sa_net_last_error, sizeof(sa_net_last_error), "WSAStartup failed (%d)", result);
        sa_net_last_code = result;
        return 0;
    }
#endif
#ifndef _WIN32
    signal(SIGPIPE, SIG_IGN);
#endif
    sa_net_runtime_initialized = 1;
    atexit(sa_net_close_all);
    return 1;
}

void sa_net_clear_error(void) {
    sa_net_last_error[0] = '\0';
    sa_net_last_code = 0;
}

void sa_net_clear_state(void) {
    sa_net_clear_error();
    free(sa_net_last_headers);
    sa_net_last_headers = NULL;
}

void sa_net_set_error(const char* message) {
    snprintf(sa_net_last_error, sizeof(sa_net_last_error), "%s", message ? message : "network error");
}

void sa_net_set_error_code(const char* operation, unsigned long code) {
    sa_net_last_code = (long long)code;
    snprintf(sa_net_last_error, sizeof(sa_net_last_error), "%s failed (%lu)", operation ? operation : "network", code);
}

void sa_net_set_socket_error(const char* operation) {
#ifdef _WIN32
    sa_net_set_error_code(operation, (unsigned long)WSAGetLastError());
#else
    sa_net_last_code = (long long)errno;
    snprintf(sa_net_last_error, sizeof(sa_net_last_error), "%s: %s", operation ? operation : "network", strerror(errno));
#endif
}

char* sa_net_last_error_copy(void) {
    return sa_strdup(sa_net_last_error);
}

char* sa_net_last_headers_copy(void) {
    return sa_strdup(sa_net_last_headers ? sa_net_last_headers : "");
}

long long sa_net_last_code_value(void) { return sa_net_last_code; }
char* sa_net_last_peer_host_copy(void) { return sa_strdup(sa_net_last_peer_host); }
long long sa_net_last_peer_port_value(void) { return sa_net_last_peer_port; }

int sa_net_timeout_value(long long timeout_ms) {
    if (timeout_ms <= 0) return 30000;
    return timeout_ms > INT_MAX ? INT_MAX : (int)timeout_ms;
}

int sa_net_set_timeouts(SaSocket socket_value, long long timeout_ms) {
    int timeout = sa_net_timeout_value(timeout_ms);
#ifdef _WIN32
    DWORD value = (DWORD)timeout;
    return setsockopt(socket_value, SOL_SOCKET, SO_RCVTIMEO, (const char*)&value, sizeof(value)) == 0
        && setsockopt(socket_value, SOL_SOCKET, SO_SNDTIMEO, (const char*)&value, sizeof(value)) == 0;
#else
    struct timeval value;
    value.tv_sec = timeout / 1000;
    value.tv_usec = (timeout % 1000) * 1000;
    return setsockopt(socket_value, SOL_SOCKET, SO_RCVTIMEO, &value, sizeof(value)) == 0
        && setsockopt(socket_value, SOL_SOCKET, SO_SNDTIMEO, &value, sizeof(value)) == 0;
#endif
}

int sa_net_set_nonblocking(SaSocket socket_value, int enabled) {
#ifdef _WIN32
    u_long mode = enabled ? 1UL : 0UL;
    return ioctlsocket(socket_value, FIONBIO, &mode) == 0;
#else
    int flags = fcntl(socket_value, F_GETFL, 0);
    if (flags < 0) return 0;
    return fcntl(socket_value, F_SETFL, enabled ? (flags | O_NONBLOCK) : (flags & ~O_NONBLOCK)) == 0;
#endif
}

int sa_net_connect_pending(void) {
#ifdef _WIN32
    int code = WSAGetLastError();
    return code == WSAEWOULDBLOCK || code == WSAEINPROGRESS || code == WSAEINVAL;
#else
    return errno == EINPROGRESS || errno == EWOULDBLOCK;
#endif
}

int sa_net_wait_socket(SaSocket socket_value, int writable, long long timeout_ms) {
    int timeout = sa_net_timeout_value(timeout_ms);
#ifdef _WIN32
    fd_set set;
    fd_set except_set;
    FD_ZERO(&set);
    FD_SET(socket_value, &set);
    FD_ZERO(&except_set);
    FD_SET(socket_value, &except_set);
    struct timeval value;
    value.tv_sec = timeout / 1000;
    value.tv_usec = (timeout % 1000) * 1000;
    /* Winsock 的非阻塞 connect 失败只会打到 exceptfds，永远不会进 writefds。
       只等 writefds 的话，「连接被拒」这种秒回的失败也要干等满整个超时。 */
    int result = select(0, writable ? NULL : &set, writable ? &set : NULL, writable ? &except_set : NULL, &value);
    if (result > 0 && writable && FD_ISSET(socket_value, &except_set)) {
        int socket_error = 0;
        int socket_error_size = (int)sizeof(socket_error);
        if (getsockopt(socket_value, SOL_SOCKET, SO_ERROR, (char*)&socket_error, &socket_error_size) == 0 && socket_error != 0) {
            sa_net_last_code = socket_error;
            snprintf(sa_net_last_error, sizeof(sa_net_last_error), "connect failed (%d)", socket_error);
        } else {
            sa_net_set_error("connect failed");
        }
        return 0;
    }
#else
    /* 用 poll 而不是 select：fd_set 是定长位图，fd >= FD_SETSIZE(通常 1024) 时
       FD_SET 直接写越界，长跑的服务端很容易踩到。poll 没有这个上限。 */
    struct pollfd pfd;
    pfd.fd = socket_value;
    pfd.events = (short)(writable ? POLLOUT : POLLIN);
    pfd.revents = 0;
    int result;
    do {
        result = poll(&pfd, 1, timeout);
    } while (result < 0 && errno == EINTR);
#endif
    if (result == 0) {
        sa_net_last_code = 0;
        sa_net_set_error("network operation timed out");
        return 0;
    }
    if (result < 0) {
        sa_net_set_socket_error("socket wait");
        return 0;
    }
    return 1;
}

int sa_net_port_text(long long port, char* output, size_t output_size) {
    if (port < 0 || port > 65535) {
        sa_net_set_error("port must be between 0 and 65535");
        return 0;
    }
    snprintf(output, output_size, "%lld", port);
    return 1;
}

void sa_net_store_peer(const struct sockaddr* address, SaSockLen address_len) {
    char host[NI_MAXHOST];
    char service[NI_MAXSERV];
    int result = getnameinfo(address, address_len, host, sizeof(host), service, sizeof(service), NI_NUMERICHOST | NI_NUMERICSERV);
    if (result == 0) {
        snprintf(sa_net_last_peer_host, sizeof(sa_net_last_peer_host), "%s", host);
        sa_net_last_peer_port = atoll(service);
    } else
    {
        sa_net_last_peer_host[0] = '\0';
        sa_net_last_peer_port = 0;
    }
}

SaNetSocketSlot* sa_net_stream_slot(SaHandle handle) {
    size_t index = 0;
    uint32_t generation = 0;
    if (!sa_handle_parse(handle, SA_HANDLE_NET_STREAM, SA_NET_SLOT_COUNT, &index, &generation)) return NULL;
    SaNetSocketSlot* slot = &sa_net_stream_slots[index];
    return slot->active && slot->generation == generation ? slot : NULL;
}

SaNetSocketSlot* sa_tcp_listener_slot(SaHandle handle) {
    size_t index = 0;
    uint32_t generation = 0;
    if (!sa_handle_parse(handle, SA_HANDLE_TCP_LISTENER, SA_NET_SLOT_COUNT, &index, &generation)) return NULL;
    SaNetSocketSlot* slot = &sa_tcp_listener_slots[index];
    return slot->active && slot->generation == generation ? slot : NULL;
}

SaUdpSocketSlot* sa_udp_socket_slot(SaHandle handle) {
    size_t index = 0;
    uint32_t generation = 0;
    if (!sa_handle_parse(handle, SA_HANDLE_UDP_SOCKET, SA_NET_SLOT_COUNT, &index, &generation)) return NULL;
    SaUdpSocketSlot* slot = &sa_udp_socket_slots[index];
    return slot->active && slot->generation == generation ? slot : NULL;
}

SaHandle sa_net_take_stream(SaSocket socket_value) {
    for (size_t i = 0; i < SA_NET_SLOT_COUNT; i++) {
        if (!sa_net_stream_slots[i].active) {
            if (++sa_net_stream_slots[i].generation == 0) sa_net_stream_slots[i].generation = 1;
            sa_net_stream_slots[i].socket = socket_value;
            sa_net_stream_slots[i].active = 1;
            sa_net_stream_slots[i].tls_state = NULL;
            return sa_handle_make(SA_HANDLE_NET_STREAM, sa_net_stream_slots[i].generation, i);
        }
    }
    sa_net_close_socket(socket_value);
    sa_net_set_error("too many open network streams");
    return 0;
}

SaHandle sa_net_take_listener(SaSocket socket_value) {
    for (size_t i = 0; i < SA_NET_SLOT_COUNT; i++) {
        if (!sa_tcp_listener_slots[i].active) {
            if (++sa_tcp_listener_slots[i].generation == 0) sa_tcp_listener_slots[i].generation = 1;
            sa_tcp_listener_slots[i].socket = socket_value;
            sa_tcp_listener_slots[i].active = 1;
            return sa_handle_make(SA_HANDLE_TCP_LISTENER, sa_tcp_listener_slots[i].generation, i);
        }
    }
    sa_net_close_socket(socket_value);
    sa_net_set_error("too many open TCP listeners");
    return 0;
}

long long sa_net_send_bytes(SaSocket socket_value, const unsigned char* data, size_t length);

void sa_net_set_gai_error(const char* operation, int code) {
    sa_net_last_code = (long long)code;
#ifdef _WIN32
    snprintf(sa_net_last_error, sizeof(sa_net_last_error), "%s: %s", operation ? operation : "getaddrinfo", gai_strerrorA(code));
#else
    snprintf(sa_net_last_error, sizeof(sa_net_last_error), "%s: %s", operation ? operation : "getaddrinfo", gai_strerror(code));
#endif
}

char* sa_net_dns(const char* host) {
    sa_net_clear_error();
    if (!sa_net_initialize()) return sa_strdup("");
    if (!host || !host[0]) { sa_net_set_error("DNS host must not be empty"); return sa_strdup(""); }
    struct addrinfo hints;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    struct addrinfo* result = NULL;
    int error = getaddrinfo(host, NULL, &hints, &result);
    if (error != 0) { sa_net_set_gai_error("DNS lookup", error); return sa_strdup(""); }
    SaStringBuilder builder;
    sa_sb_init(&builder);
    for (struct addrinfo* item = result; item; item = item->ai_next) {
        char numeric[NI_MAXHOST];
        if (getnameinfo(item->ai_addr, (SaSockLen)item->ai_addrlen, numeric, sizeof(numeric), NULL, 0, NI_NUMERICHOST) != 0) continue;
        if (builder.len) sa_sb_append(&builder, ",");
        sa_sb_append(&builder, numeric);
    }
    freeaddrinfo(result);
    return sa_sb_take(&builder);
}

SaSocket sa_net_connect_socket(const char* host, long long port, long long timeout_ms, int socktype, int protocol, int* family_out) {
    char port_text[16];
    if (!host || !host[0]) { sa_net_set_error("host must not be empty"); return SA_NET_INVALID_SOCKET; }
    if (!sa_net_port_text(port, port_text, sizeof(port_text))) return SA_NET_INVALID_SOCKET;
    struct addrinfo hints;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = socktype;
    hints.ai_protocol = protocol;
    struct addrinfo* result = NULL;
    int error = getaddrinfo(host, port_text, &hints, &result);
    if (error != 0) { sa_net_set_gai_error("address lookup", error); return SA_NET_INVALID_SOCKET; }
    SaSocket connected = SA_NET_INVALID_SOCKET;
    for (struct addrinfo* item = result; item; item = item->ai_next) {
        SaSocket socket_value = (SaSocket)socket(item->ai_family, item->ai_socktype, item->ai_protocol);
        if (socket_value == SA_NET_INVALID_SOCKET) continue;
        if (!sa_net_set_nonblocking(socket_value, 1)) {
            sa_net_close_socket(socket_value);
            continue;
        }
        int result_code = connect(socket_value, item->ai_addr, (SaSockLen)item->ai_addrlen);
        if (result_code != 0 && (!sa_net_connect_pending() || !sa_net_wait_socket(socket_value, 1, timeout_ms))) {
            sa_net_close_socket(socket_value);
            continue;
        }
        if (result_code != 0) {
            int socket_error = 0;
            SaSockLen socket_error_size = (SaSockLen)sizeof(socket_error);
#ifdef _WIN32
            if (getsockopt(socket_value, SOL_SOCKET, SO_ERROR, (char*)&socket_error, &socket_error_size) != 0 || socket_error != 0) {
#else
            if (getsockopt(socket_value, SOL_SOCKET, SO_ERROR, &socket_error, &socket_error_size) != 0 || socket_error != 0) {
#endif
                if (socket_error) {
                    sa_net_last_code = socket_error;
                    snprintf(sa_net_last_error, sizeof(sa_net_last_error), "connect failed (%d)", socket_error);
                }
                sa_net_close_socket(socket_value);
                continue;
            }
        }
        if (!sa_net_set_nonblocking(socket_value, 0) || !sa_net_set_timeouts(socket_value, timeout_ms)) {
            sa_net_close_socket(socket_value);
            continue;
        }
        connected = socket_value;
        if (family_out) *family_out = item->ai_family;
        sa_net_store_peer(item->ai_addr, (SaSockLen)item->ai_addrlen);
        break;
    }
    freeaddrinfo(result);
    if (connected == SA_NET_INVALID_SOCKET && !sa_net_last_error[0]) sa_net_set_socket_error("connect");
    return connected;
}

#ifdef SA_ENABLE_TLS
#ifdef _WIN32
int sa_net_tls_append_encrypted(SaTlsState* state, const unsigned char* data, size_t length) {
    if (length > SIZE_MAX - state->encrypted_len) return 0;
    size_t needed = state->encrypted_len + length;
    if (needed > state->encrypted_cap) {
        size_t next = state->encrypted_cap ? state->encrypted_cap : 32768;
        while (next < needed) {
            if (next > SIZE_MAX / 2) return 0;
            next *= 2;
        }
        unsigned char* grown = (unsigned char*)realloc(state->encrypted, next);
        if (!grown) return 0;
        state->encrypted = grown;
        state->encrypted_cap = next;
    }
    if (length) memcpy(state->encrypted + state->encrypted_len, data, length);
    state->encrypted_len += length;
    return 1;
}

int sa_net_tls_recv_encrypted(SaSocket socket_value, SaTlsState* state) {
    unsigned char chunk[16384];
    int count = recv(socket_value, (char*)chunk, (int)sizeof(chunk), 0);
    if (count == 0) { sa_net_set_error("TLS peer closed during handshake or record receive"); return 0; }
    if (count < 0) { sa_net_set_socket_error("TLS recv"); return 0; }
    if (!sa_net_tls_append_encrypted(state, chunk, (size_t)count)) {
        sa_net_set_error("TLS encrypted buffer is too large");
        return 0;
    }
    return 1;
}

int sa_net_tls_send_token(SaSocket socket_value, SecBuffer* output) {
    if (output->cbBuffer && output->pvBuffer) {
        long long sent = sa_net_send_bytes(socket_value, (const unsigned char*)output->pvBuffer, output->cbBuffer);
        FreeContextBuffer(output->pvBuffer);
        output->pvBuffer = NULL;
        output->cbBuffer = 0;
        return sent >= 0;
    }
    return 1;
}

SaTlsState* sa_net_tls_handshake(SaSocket socket_value, const char* host) {
    SaTlsState* state = (SaTlsState*)calloc(1, sizeof(SaTlsState));
    if (!state) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    SCHANNEL_CRED credential;
    memset(&credential, 0, sizeof(credential));
    credential.dwVersion = SCHANNEL_CRED_VERSION;
    /* 默认不查吊销：被吊销的证书照样能握手成功。打开链式吊销检查（根证书除外，
       根本来就是信任锚，查它没意义），同时把「拿不到吊销信息」和「吊销服务离线」
       两种情况放行——否则内网/离线环境下所有 HTTPS 会直接全挂，那比不查还糟。 */
    credential.dwFlags = SCH_CRED_AUTO_CRED_VALIDATION | SCH_CRED_NO_DEFAULT_CREDS | SCH_USE_STRONG_CRYPTO
        | SCH_CRED_REVOCATION_CHECK_CHAIN_EXCLUDE_ROOT | SCH_CRED_IGNORE_NO_REVOCATION_CHECK | SCH_CRED_IGNORE_REVOCATION_OFFLINE;
    TimeStamp expiry;
    SECURITY_STATUS status = AcquireCredentialsHandleW(NULL, UNISP_NAME_W, SECPKG_CRED_OUTBOUND, NULL, &credential, NULL, NULL, &state->credentials, &expiry);
    if (status != SEC_E_OK) {
        sa_net_set_error_code("Schannel AcquireCredentialsHandle", (unsigned long)status);
        sa_net_tls_free_state(state);
        return NULL;
    }
    state->credentials_valid = 1;
    wchar_t* host_w = sa_win_widen(host);
    if (!host_w) {
        sa_net_set_error("TLS host is not valid UTF-8");
        sa_net_tls_free_state(state);
        return NULL;
    }
    DWORD request_flags = ISC_REQ_SEQUENCE_DETECT | ISC_REQ_REPLAY_DETECT | ISC_REQ_CONFIDENTIALITY | ISC_REQ_ALLOCATE_MEMORY | ISC_REQ_STREAM;
    DWORD attributes = 0;
    SecBuffer output;
    SecBufferDesc output_desc;
    memset(&output, 0, sizeof(output));
    output.BufferType = SECBUFFER_TOKEN;
    output_desc.ulVersion = SECBUFFER_VERSION;
    output_desc.cBuffers = 1;
    output_desc.pBuffers = &output;
    status = InitializeSecurityContextW(&state->credentials, NULL, host_w, request_flags, 0, SECURITY_NATIVE_DREP, NULL, 0, &state->context, &output_desc, &attributes, &expiry);
    if (status != SEC_I_CONTINUE_NEEDED && status != SEC_E_OK) {
        free(host_w);
        sa_net_set_error_code("Schannel InitializeSecurityContext", (unsigned long)status);
        sa_net_tls_free_state(state);
        return NULL;
    }
    state->context_valid = 1;
    if (!sa_net_tls_send_token(socket_value, &output)) {
        free(host_w);
        sa_net_tls_free_state(state);
        return NULL;
    }
    while (status == SEC_I_CONTINUE_NEEDED || status == SEC_E_INCOMPLETE_MESSAGE) {
        if (status == SEC_E_INCOMPLETE_MESSAGE || state->encrypted_len == 0) {
            if (!sa_net_tls_recv_encrypted(socket_value, state)) {
                free(host_w);
                sa_net_tls_free_state(state);
                return NULL;
            }
        }
        SecBuffer input[2];
        SecBufferDesc input_desc;
        memset(input, 0, sizeof(input));
        input[0].BufferType = SECBUFFER_TOKEN;
        input[0].pvBuffer = state->encrypted;
        input[0].cbBuffer = (unsigned long)state->encrypted_len;
        input[1].BufferType = SECBUFFER_EMPTY;
        input_desc.ulVersion = SECBUFFER_VERSION;
        input_desc.cBuffers = 2;
        input_desc.pBuffers = input;
        memset(&output, 0, sizeof(output));
        output.BufferType = SECBUFFER_TOKEN;
        status = InitializeSecurityContextW(&state->credentials, &state->context, host_w, request_flags, 0, SECURITY_NATIVE_DREP, &input_desc, 0, &state->context, &output_desc, &attributes, &expiry);
        if (!sa_net_tls_send_token(socket_value, &output)) {
            free(host_w);
            sa_net_tls_free_state(state);
            return NULL;
        }
        if (status == SEC_E_INCOMPLETE_MESSAGE) continue;
        if (status != SEC_E_OK && status != SEC_I_CONTINUE_NEEDED) {
            free(host_w);
            sa_net_set_error_code("Schannel handshake", (unsigned long)status);
            sa_net_tls_free_state(state);
            return NULL;
        }
        if (input[1].BufferType == SECBUFFER_EXTRA && input[1].cbBuffer) {
            size_t extra = (size_t)input[1].cbBuffer;
            memmove(state->encrypted, state->encrypted + state->encrypted_len - extra, extra);
            state->encrypted_len = extra;
        } else
        {
            state->encrypted_len = 0;
        }
    }
    free(host_w);
    status = QueryContextAttributesW(&state->context, SECPKG_ATTR_STREAM_SIZES, &state->sizes);
    if (status != SEC_E_OK) {
        sa_net_set_error_code("Schannel QueryContextAttributes", (unsigned long)status);
        sa_net_tls_free_state(state);
        return NULL;
    }
    return state;
}

long long sa_net_tls_send_bytes(SaNetSocketSlot* slot, const unsigned char* data, size_t length) {
    SaTlsState* state = (SaTlsState*)slot->tls_state;
    size_t sent = 0;
    while (sent < length) {
        size_t chunk = length - sent;
        if (chunk > state->sizes.cbMaximumMessage) chunk = state->sizes.cbMaximumMessage;
        size_t record_size = (size_t)state->sizes.cbHeader + chunk + (size_t)state->sizes.cbTrailer;
        unsigned char* record = (unsigned char*)malloc(record_size);
        if (!record) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
        memcpy(record + state->sizes.cbHeader, data + sent, chunk);
        SecBuffer buffers[4];
        SecBufferDesc desc;
        memset(buffers, 0, sizeof(buffers));
        buffers[0].BufferType = SECBUFFER_STREAM_HEADER;
        buffers[0].pvBuffer = record;
        buffers[0].cbBuffer = state->sizes.cbHeader;
        buffers[1].BufferType = SECBUFFER_DATA;
        buffers[1].pvBuffer = record + state->sizes.cbHeader;
        buffers[1].cbBuffer = (unsigned long)chunk;
        buffers[2].BufferType = SECBUFFER_STREAM_TRAILER;
        buffers[2].pvBuffer = record + state->sizes.cbHeader + chunk;
        buffers[2].cbBuffer = state->sizes.cbTrailer;
        buffers[3].BufferType = SECBUFFER_EMPTY;
        desc.ulVersion = SECBUFFER_VERSION;
        desc.cBuffers = 4;
        desc.pBuffers = buffers;
        SECURITY_STATUS status = EncryptMessage(&state->context, 0, &desc, 0);
        if (status != SEC_E_OK) {
            free(record);
            sa_net_set_error_code("Schannel EncryptMessage", (unsigned long)status);
            return -1;
        }
        size_t encrypted_size = (size_t)buffers[0].cbBuffer + buffers[1].cbBuffer + buffers[2].cbBuffer;
        if (sa_net_send_bytes(slot->socket, record, encrypted_size) < 0) { free(record); return -1; }
        free(record);
        sent += chunk;
    }
    return (long long)sent;
}

int sa_net_tls_recv_bytes(SaNetSocketSlot* slot, unsigned char* output, size_t limit) {
    SaTlsState* state = (SaTlsState*)slot->tls_state;
    if (state->pending_plain_len > state->pending_plain_offset) {
        size_t available = state->pending_plain_len - state->pending_plain_offset;
        size_t count = available < limit ? available : limit;
        memcpy(output, state->pending_plain + state->pending_plain_offset, count);
        state->pending_plain_offset += count;
        if (state->pending_plain_offset == state->pending_plain_len) {
            free(state->pending_plain);
            state->pending_plain = NULL;
            state->pending_plain_len = state->pending_plain_offset = 0;
        }
        return (int)count;
    }
    for (;;) {
        if (state->encrypted_len == 0 && !sa_net_tls_recv_encrypted(slot->socket, state)) return -1;
        SecBuffer buffers[4];
        SecBufferDesc desc;
        memset(buffers, 0, sizeof(buffers));
        buffers[0].BufferType = SECBUFFER_DATA;
        buffers[0].pvBuffer = state->encrypted;
        buffers[0].cbBuffer = (unsigned long)state->encrypted_len;
        for (int i = 1; i < 4; i++) buffers[i].BufferType = SECBUFFER_EMPTY;
        desc.ulVersion = SECBUFFER_VERSION;
        desc.cBuffers = 4;
        desc.pBuffers = buffers;
        SECURITY_STATUS status = DecryptMessage(&state->context, &desc, 0, NULL);
        if (status == SEC_E_INCOMPLETE_MESSAGE) {
            if (!sa_net_tls_recv_encrypted(slot->socket, state)) return -1;
            continue;
        }
        if (status == SEC_I_CONTEXT_EXPIRED) { state->encrypted_len = 0; return 0; }
        if (status == SEC_I_RENEGOTIATE) { sa_net_set_error("TLS renegotiation is not supported"); return -1; }
        if (status != SEC_E_OK) { sa_net_set_error_code("Schannel DecryptMessage", (unsigned long)status); return -1; }
        unsigned char* plain = NULL;
        size_t plain_len = 0;
        unsigned char* extra_ptr = NULL;
        size_t extra_len = 0;
        for (int i = 0; i < 4; i++) {
            if (buffers[i].BufferType == SECBUFFER_DATA) { plain = (unsigned char*)buffers[i].pvBuffer; plain_len = buffers[i].cbBuffer; }
            if (buffers[i].BufferType == SECBUFFER_EXTRA) { extra_ptr = (unsigned char*)buffers[i].pvBuffer; extra_len = buffers[i].cbBuffer; }
        }
        size_t count = plain_len < limit ? plain_len : limit;
        if (count) memcpy(output, plain, count);
        if (plain_len > count) {
            state->pending_plain = (unsigned char*)malloc(plain_len - count);
            if (!state->pending_plain) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
            memcpy(state->pending_plain, plain + count, plain_len - count);
            state->pending_plain_len = plain_len - count;
            state->pending_plain_offset = 0;
        }
        if (extra_len) memmove(state->encrypted, extra_ptr, extra_len);
        state->encrypted_len = extra_len;
        if (count) return (int)count;
    }
}
#else
void sa_net_tls_set_openssl_error(const char* operation) {
    unsigned long code = ERR_get_error();
    sa_net_last_code = (long long)code;
    if (code) {
        char detail[256];
        ERR_error_string_n(code, detail, sizeof(detail));
        snprintf(sa_net_last_error, sizeof(sa_net_last_error), "%s: %s", operation ? operation : "OpenSSL", detail);
    } else
    {
        snprintf(sa_net_last_error, sizeof(sa_net_last_error), "%s failed", operation ? operation : "OpenSSL");
    }
}

SaTlsState* sa_net_tls_handshake(SaSocket socket_value, const char* host) {
    OPENSSL_init_ssl(0, NULL);
    SaTlsState* state = (SaTlsState*)calloc(1, sizeof(SaTlsState));
    if (!state) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    state->context = SSL_CTX_new(TLS_client_method());
    if (!state->context) { sa_net_tls_set_openssl_error("SSL_CTX_new"); sa_net_tls_free_state(state); return NULL; }
    SSL_CTX_set_verify(state->context, SSL_VERIFY_PEER, NULL);
    if (SSL_CTX_set_default_verify_paths(state->context) != 1) { sa_net_tls_set_openssl_error("SSL_CTX_set_default_verify_paths"); sa_net_tls_free_state(state); return NULL; }
    state->session = SSL_new(state->context);
    if (!state->session) { sa_net_tls_set_openssl_error("SSL_new"); sa_net_tls_free_state(state); return NULL; }
    if (SSL_set_tlsext_host_name(state->session, host) != 1) { sa_net_tls_set_openssl_error("TLS SNI"); sa_net_tls_free_state(state); return NULL; }
    unsigned char ip[16];
    X509_VERIFY_PARAM* verify = SSL_get0_param(state->session);
    if (inet_pton(AF_INET, host, ip) == 1 || inet_pton(AF_INET6, host, ip) == 1) {
        if (X509_VERIFY_PARAM_set1_ip_asc(verify, host) != 1) { sa_net_tls_set_openssl_error("TLS IP verification"); sa_net_tls_free_state(state); return NULL; }
    } else if (SSL_set1_host(state->session, host) != 1) {
        sa_net_tls_set_openssl_error("TLS hostname verification"); sa_net_tls_free_state(state); return NULL;
    }
    if (SSL_set_fd(state->session, socket_value) != 1 || SSL_connect(state->session) != 1) {
        sa_net_tls_set_openssl_error("TLS handshake");
        sa_net_tls_free_state(state);
        return NULL;
    }
    return state;
}

long long sa_net_tls_send_bytes(SaNetSocketSlot* slot, const unsigned char* data, size_t length) {
    SaTlsState* state = (SaTlsState*)slot->tls_state;
    size_t sent = 0;
    while (sent < length) {
        size_t remaining = length - sent;
        int chunk = remaining > INT_MAX ? INT_MAX : (int)remaining;
        int count = SSL_write(state->session, data + sent, chunk);
        if (count <= 0) { sa_net_tls_set_openssl_error("TLS write"); return -1; }
        sent += (size_t)count;
    }
    return (long long)sent;
}

int sa_net_tls_recv_bytes(SaNetSocketSlot* slot, unsigned char* output, size_t limit) {
    SaTlsState* state = (SaTlsState*)slot->tls_state;
    int count = SSL_read(state->session, output, limit > INT_MAX ? INT_MAX : (int)limit);
    if (count > 0) return count;
    int error = SSL_get_error(state->session, count);
    if (error == SSL_ERROR_ZERO_RETURN) return 0;
    sa_net_tls_set_openssl_error("TLS read");
    return -1;
}
#endif

void sa_net_tls_shutdown(SaNetSocketSlot* slot) {
    SaTlsState* state = (SaTlsState*)slot->tls_state;
    if (!state) return;
#ifdef _WIN32
    DWORD shutdown = SCHANNEL_SHUTDOWN;
    SecBuffer input;
    SecBufferDesc input_desc;
    memset(&input, 0, sizeof(input));
    input.BufferType = SECBUFFER_TOKEN;
    input.pvBuffer = &shutdown;
    input.cbBuffer = sizeof(shutdown);
    input_desc.ulVersion = SECBUFFER_VERSION;
    input_desc.cBuffers = 1;
    input_desc.pBuffers = &input;
    if (ApplyControlToken(&state->context, &input_desc) == SEC_E_OK) {
        SecBuffer output;
        SecBufferDesc output_desc;
        DWORD attributes = 0;
        TimeStamp expiry;
        memset(&output, 0, sizeof(output));
        output.BufferType = SECBUFFER_TOKEN;
        output_desc.ulVersion = SECBUFFER_VERSION;
        output_desc.cBuffers = 1;
        output_desc.pBuffers = &output;
        SECURITY_STATUS status = InitializeSecurityContextW(
            &state->credentials, &state->context, NULL,
            ISC_REQ_SEQUENCE_DETECT | ISC_REQ_REPLAY_DETECT | ISC_REQ_CONFIDENTIALITY | ISC_REQ_ALLOCATE_MEMORY | ISC_REQ_STREAM,
            0, SECURITY_NATIVE_DREP, NULL, 0, &state->context, &output_desc, &attributes, &expiry
        );
        if (status == SEC_E_OK || status == SEC_I_CONTEXT_EXPIRED) sa_net_tls_send_token(slot->socket, &output);
        else if (output.pvBuffer) FreeContextBuffer(output.pvBuffer);
    }
#else
    SSL_shutdown(state->session);
#endif
}

SaHandle sa_net_tls_connect(const char* host, long long port, long long timeout_ms) {
    sa_net_clear_error();
    if (!sa_net_initialize()) return 0;
    SaSocket socket_value = sa_net_connect_socket(host, port, timeout_ms, SOCK_STREAM, IPPROTO_TCP, NULL);
    if (socket_value == SA_NET_INVALID_SOCKET) return 0;
    SaTlsState* state = sa_net_tls_handshake(socket_value, host);
    if (!state) { sa_net_close_socket(socket_value); return 0; }
    SaHandle handle = sa_net_take_stream(socket_value);
    SaNetSocketSlot* slot = sa_net_stream_slot(handle);
    if (!slot) { sa_net_tls_free_state(state); return 0; }
    slot->tls_state = state;
    return handle;
}
#endif

SaHandle sa_net_tcp_connect(const char* host, long long port, long long timeout_ms) {
    sa_net_clear_error();
    if (!sa_net_initialize()) return 0;
    SaSocket socket_value = sa_net_connect_socket(host, port, timeout_ms, SOCK_STREAM, IPPROTO_TCP, NULL);
    return socket_value == SA_NET_INVALID_SOCKET ? 0 : sa_net_take_stream(socket_value);
}

SaHandle sa_net_tcp_listen(const char* bind_host, long long port, long long backlog) {
    sa_net_clear_error();
    if (!sa_net_initialize()) return 0;
    char port_text[16];
    if (!sa_net_port_text(port, port_text, sizeof(port_text))) return 0;
    struct addrinfo hints;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    hints.ai_protocol = IPPROTO_TCP;
    hints.ai_flags = AI_PASSIVE;
    struct addrinfo* result = NULL;
    const char* node = bind_host && bind_host[0] ? bind_host : NULL;
    int error = getaddrinfo(node, port_text, &hints, &result);
    if (error != 0) { sa_net_set_gai_error("listen address lookup", error); return 0; }
    SaSocket listener = SA_NET_INVALID_SOCKET;
    for (struct addrinfo* item = result; item; item = item->ai_next) {
        SaSocket socket_value = (SaSocket)socket(item->ai_family, item->ai_socktype, item->ai_protocol);
        if (socket_value == SA_NET_INVALID_SOCKET) continue;
        int reuse = 1;
#ifdef _WIN32
        setsockopt(socket_value, SOL_SOCKET, SO_REUSEADDR, (const char*)&reuse, sizeof(reuse));
#else
        setsockopt(socket_value, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse));
#endif
        int queue = backlog <= 0 ? 16 : (backlog > INT_MAX ? INT_MAX : (int)backlog);
        if (bind(socket_value, item->ai_addr, (SaSockLen)item->ai_addrlen) == 0 && listen(socket_value, queue) == 0) {
            listener = socket_value;
            break;
        }
        sa_net_close_socket(socket_value);
    }
    freeaddrinfo(result);
    if (listener == SA_NET_INVALID_SOCKET) { sa_net_set_socket_error("listen"); return 0; }
    return sa_net_take_listener(listener);
}

SaHandle sa_net_tcp_accept(SaHandle listener_handle, long long timeout_ms) {
    sa_net_clear_error();
    SaNetSocketSlot* listener = sa_tcp_listener_slot(listener_handle);
    if (!listener) { sa_net_set_error("invalid or closed TCP_LISTENER handle"); return 0; }
    if (!sa_net_wait_socket(listener->socket, 0, timeout_ms)) return 0;
    struct sockaddr_storage peer;
    SaSockLen peer_len = (SaSockLen)sizeof(peer);
    SaSocket socket_value = accept(listener->socket, (struct sockaddr*)&peer, &peer_len);
    if (socket_value == SA_NET_INVALID_SOCKET) { sa_net_set_socket_error("accept"); return 0; }
    if (!sa_net_set_timeouts(socket_value, timeout_ms)) {
        sa_net_close_socket(socket_value);
        sa_net_set_socket_error("set stream timeout");
        return 0;
    }
    sa_net_store_peer((struct sockaddr*)&peer, peer_len);
    return sa_net_take_stream(socket_value);
}

int sa_net_tcp_listener_close(SaHandle handle) {
    sa_net_clear_error();
    SaNetSocketSlot* slot = sa_tcp_listener_slot(handle);
    if (!slot) { sa_net_set_error("invalid or closed TCP_LISTENER handle"); return 0; }
    sa_net_close_socket(slot->socket);
    slot->active = 0;
    slot->generation++;
    return 1;
}

SA_DEFINE_HANDLE_DROP(sa_net_tcp_listener_drop, sa_net_tcp_listener_drop_value, sa_net_tcp_listener_close_owned, sa_net_tcp_listener_close, sa_net_last_error)

long long sa_net_send_bytes(SaSocket socket_value, const unsigned char* data, size_t length) {
    size_t sent = 0;
    while (sent < length) {
        size_t remaining = length - sent;
        int chunk = remaining > INT_MAX ? INT_MAX : (int)remaining;
#ifdef _WIN32
        int count = send(socket_value, (const char*)data + sent, chunk, 0);
#else
        int flags = 0;
#ifdef MSG_NOSIGNAL
        flags = MSG_NOSIGNAL;
#endif
        int count = (int)send(socket_value, data + sent, (size_t)chunk, flags);
#endif
        if (count <= 0) { sa_net_set_socket_error("send"); return -1; }
        sent += (size_t)count;
    }
    return (long long)sent;
}

long long sa_net_stream_send(SaHandle handle, const char* text) {
    sa_net_clear_error();
    SaNetSocketSlot* slot = sa_net_stream_slot(handle);
    if (!slot) { sa_net_set_error("invalid or closed NET_STREAM handle"); return -1; }
    const char* safe = text ? text : "";
#ifdef SA_ENABLE_TLS
    if (slot->tls_state) return sa_net_tls_send_bytes(slot, (const unsigned char*)safe, strlen(safe));
#endif
    return sa_net_send_bytes(slot->socket, (const unsigned char*)safe, strlen(safe));
}

long long sa_net_stream_send_buffer(SaHandle handle, SaHandle buffer_handle, long long offset, long long count) {
    sa_net_clear_error();
    SaNetSocketSlot* slot = sa_net_stream_slot(handle);
    SaBufferSlot* buffer = sa_binary_slot(buffer_handle);
    size_t start = 0, length = 0;
    if (!slot) { sa_net_set_error("invalid or closed NET_STREAM handle"); return -1; }
    if (!sa_binary_range(buffer, offset, count, &start, &length)) { sa_net_set_error("buffer send range is out of bounds"); return -1; }
#ifdef SA_ENABLE_TLS
    if (slot->tls_state) return sa_net_tls_send_bytes(slot, buffer->data + start, length);
#endif
    return sa_net_send_bytes(slot->socket, buffer->data + start, length);
}

int sa_net_recv_limit(long long max_bytes, size_t* length) {
    if (max_bytes <= 0 || (unsigned long long)max_bytes > (unsigned long long)INT_MAX) {
        sa_net_set_error("receive size must be between 1 and INT_MAX");
        return 0;
    }
    *length = (size_t)max_bytes;
    return 1;
}

char* sa_net_stream_recv(SaHandle handle, long long max_bytes) {
    sa_net_clear_error();
    SaNetSocketSlot* slot = sa_net_stream_slot(handle);
    size_t limit = 0;
    if (!slot) { sa_net_set_error("invalid or closed NET_STREAM handle"); return sa_strdup(""); }
    if (!sa_net_recv_limit(max_bytes, &limit)) return sa_strdup("");
    char* output = (char*)malloc(limit + 1);
    if (!output) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    int count;
#ifdef SA_ENABLE_TLS
    if (slot->tls_state) count = sa_net_tls_recv_bytes(slot, (unsigned char*)output, limit);
    else
#endif
    count = recv(slot->socket, output, (int)limit, 0);
    if (count < 0) { free(output); sa_net_set_socket_error("recv"); return sa_strdup(""); }
    output[count] = '\0';
    return output;
}

SaHandle sa_net_stream_recv_buffer(SaHandle handle, long long max_bytes) {
    sa_net_clear_error();
    SaNetSocketSlot* slot = sa_net_stream_slot(handle);
    size_t limit = 0;
    if (!slot) { sa_net_set_error("invalid or closed NET_STREAM handle"); return 0; }
    if (!sa_net_recv_limit(max_bytes, &limit)) return 0;
    unsigned char* output = (unsigned char*)malloc(limit);
    if (!output) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    int count;
#ifdef SA_ENABLE_TLS
    if (slot->tls_state) count = sa_net_tls_recv_bytes(slot, output, limit);
    else
#endif
    count = recv(slot->socket, (char*)output, (int)limit, 0);
    if (count < 0) { free(output); sa_net_set_socket_error("recv"); return 0; }
    if (count == 0) { free(output); output = (unsigned char*)malloc(1); if (!output) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); } }
    return sa_binary_take(output, (size_t)count);
}

int sa_net_stream_close(SaHandle handle) {
    sa_net_clear_error();
    SaNetSocketSlot* slot = sa_net_stream_slot(handle);
    if (!slot) { sa_net_set_error("invalid or closed NET_STREAM handle"); return 0; }
#ifdef SA_ENABLE_TLS
    if (slot->tls_state) sa_net_tls_shutdown(slot);
#endif
    sa_net_tls_free_state(slot->tls_state);
    slot->tls_state = NULL;
    sa_net_close_socket(slot->socket);
    slot->active = 0;
    slot->generation++;
    return 1;
}

SA_DEFINE_HANDLE_DROP(sa_net_stream_drop, sa_net_stream_drop_value, sa_net_stream_close_owned, sa_net_stream_close, sa_net_last_error)

long long sa_net_socket_local_port(SaSocket socket_value) {
    struct sockaddr_storage address;
    SaSockLen address_len = (SaSockLen)sizeof(address);
    if (getsockname(socket_value, (struct sockaddr*)&address, &address_len) != 0) { sa_net_set_socket_error("getsockname"); return -1; }
    char service[NI_MAXSERV];
    int result = getnameinfo((struct sockaddr*)&address, address_len, NULL, 0, service, sizeof(service), NI_NUMERICSERV);
    if (result != 0) { sa_net_set_gai_error("local port", result); return -1; }
    return atoll(service);
}

long long sa_net_tcp_listener_local_port(SaHandle handle) {
    sa_net_clear_error();
    SaNetSocketSlot* slot = sa_tcp_listener_slot(handle);
    if (!slot) { sa_net_set_error("invalid or closed TCP_LISTENER handle"); return -1; }
    return sa_net_socket_local_port(slot->socket);
}

long long sa_net_stream_local_port(SaHandle handle) {
    sa_net_clear_error();
    SaNetSocketSlot* slot = sa_net_stream_slot(handle);
    if (!slot) { sa_net_set_error("invalid or closed NET_STREAM handle"); return -1; }
    return sa_net_socket_local_port(slot->socket);
}

SaHandle sa_net_udp_open(void) {
    sa_net_clear_error();
    if (!sa_net_initialize()) return 0;
    for (size_t i = 0; i < SA_NET_SLOT_COUNT; i++) {
        if (!sa_udp_socket_slots[i].active) {
            if (++sa_udp_socket_slots[i].generation == 0) sa_udp_socket_slots[i].generation = 1;
            sa_udp_socket_slots[i].socket = SA_NET_INVALID_SOCKET;
            sa_udp_socket_slots[i].family = AF_UNSPEC;
            sa_udp_socket_slots[i].active = 1;
            return sa_handle_make(SA_HANDLE_UDP_SOCKET, sa_udp_socket_slots[i].generation, i);
        }
    }
    sa_net_set_error("too many open UDP sockets");
    return 0;
}

int sa_net_udp_prepare(SaUdpSocketSlot* slot, int family) {
    if (slot->socket != SA_NET_INVALID_SOCKET) return slot->family == family;
    SaSocket socket_value = (SaSocket)socket(family, SOCK_DGRAM, IPPROTO_UDP);
    if (socket_value == SA_NET_INVALID_SOCKET) { sa_net_set_socket_error("UDP socket"); return 0; }
    if (!sa_net_set_timeouts(socket_value, 30000)) {
        sa_net_set_socket_error("set UDP timeout");
        sa_net_close_socket(socket_value);
        return 0;
    }
    slot->socket = socket_value;
    slot->family = family;
    return 1;
}

int sa_net_udp_bind(SaHandle handle, const char* bind_host, long long port) {
    sa_net_clear_error();
    SaUdpSocketSlot* slot = sa_udp_socket_slot(handle);
    if (!slot) { sa_net_set_error("invalid or closed UDP_SOCKET handle"); return 0; }
    if (slot->socket != SA_NET_INVALID_SOCKET) { sa_net_set_error("UDP socket is already initialized"); return 0; }
    char port_text[16];
    if (!sa_net_port_text(port, port_text, sizeof(port_text))) return 0;
    struct addrinfo hints;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_DGRAM;
    hints.ai_protocol = IPPROTO_UDP;
    hints.ai_flags = AI_PASSIVE;
    struct addrinfo* result = NULL;
    const char* node = bind_host && bind_host[0] ? bind_host : NULL;
    int error = getaddrinfo(node, port_text, &hints, &result);
    if (error != 0) { sa_net_set_gai_error("UDP bind address lookup", error); return 0; }
    int bound = 0;
    for (struct addrinfo* item = result; item; item = item->ai_next) {
        if (!sa_net_udp_prepare(slot, item->ai_family)) continue;
        /* 空地址监听也要收 IPv4（含广播）。如果不能启用双栈，就试下一个地址。 */
        int v6_only = 0;
        if (!node && item->ai_family == AF_INET6
                && setsockopt(slot->socket, IPPROTO_IPV6, IPV6_V6ONLY, (const char*)&v6_only, sizeof(v6_only)) != 0) {
            sa_net_set_socket_error("set UDP dual stack");
        } else if (bind(slot->socket, item->ai_addr, (SaSockLen)item->ai_addrlen) == 0) {
            sa_net_clear_error();
            bound = 1;
            break;
        } else {
            sa_net_set_socket_error("UDP bind");
        }
        sa_net_close_socket(slot->socket);
        slot->socket = SA_NET_INVALID_SOCKET;
        slot->family = AF_UNSPEC;
    }
    freeaddrinfo(result);
    return bound;
}

int sa_net_udp_connect(SaHandle handle, const char* host, long long port) {
    sa_net_clear_error();
    SaUdpSocketSlot* slot = sa_udp_socket_slot(handle);
    if (!slot) { sa_net_set_error("invalid or closed UDP_SOCKET handle"); return 0; }
    if (slot->socket != SA_NET_INVALID_SOCKET) { sa_net_set_error("UDP socket is already initialized"); return 0; }
    int family = AF_UNSPEC;
    SaSocket socket_value = sa_net_connect_socket(host, port, 30000, SOCK_DGRAM, IPPROTO_UDP, &family);
    if (socket_value == SA_NET_INVALID_SOCKET) return 0;
    slot->socket = socket_value;
    slot->family = family;
    return 1;
}

long long sa_net_udp_send_bytes_to(SaUdpSocketSlot* slot, const char* host, long long port, const unsigned char* data, size_t length) {
    if (length > INT_MAX) { sa_net_set_error("UDP datagram exceeds INT_MAX bytes"); return -1; }
    char port_text[16];
    if (!host || !host[0]) { sa_net_set_error("UDP destination host must not be empty"); return -1; }
    if (!sa_net_port_text(port, port_text, sizeof(port_text))) return -1;
    struct addrinfo hints;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = slot->socket == SA_NET_INVALID_SOCKET ? AF_UNSPEC : slot->family;
    hints.ai_socktype = SOCK_DGRAM;
    hints.ai_protocol = IPPROTO_UDP;
    struct addrinfo* result = NULL;
    int error = getaddrinfo(host, port_text, &hints, &result);
    if (error != 0) { sa_net_set_gai_error("UDP destination lookup", error); return -1; }
    long long sent = -1;
    for (struct addrinfo* item = result; item; item = item->ai_next) {
        if (!sa_net_udp_prepare(slot, item->ai_family)) continue;
#ifdef _WIN32
        int count = sendto(slot->socket, (const char*)data, (int)length, 0, item->ai_addr, (SaSockLen)item->ai_addrlen);
#else
        int count = (int)sendto(slot->socket, data, length, 0, item->ai_addr, (SaSockLen)item->ai_addrlen);
#endif
        if (count >= 0) { sent = count; break; }
    }
    freeaddrinfo(result);
    if (sent < 0) sa_net_set_socket_error("UDP sendto");
    return sent;
}

long long sa_net_udp_send(SaHandle handle, const char* text) {
    sa_net_clear_error();
    SaUdpSocketSlot* slot = sa_udp_socket_slot(handle);
    if (!slot || slot->socket == SA_NET_INVALID_SOCKET) { sa_net_set_error("UDP socket is not connected"); return -1; }
    const char* safe = text ? text : "";
    size_t length = strlen(safe);
    if (length > INT_MAX) { sa_net_set_error("UDP datagram exceeds INT_MAX bytes"); return -1; }
    int count = send(slot->socket, safe, (int)length, 0);
    if (count < 0) { sa_net_set_socket_error("UDP send"); return -1; }
    return count;
}

long long sa_net_udp_send_to(SaHandle handle, const char* host, long long port, const char* text) {
    sa_net_clear_error();
    SaUdpSocketSlot* slot = sa_udp_socket_slot(handle);
    if (!slot) { sa_net_set_error("invalid or closed UDP_SOCKET handle"); return -1; }
    const char* safe = text ? text : "";
    return sa_net_udp_send_bytes_to(slot, host, port, (const unsigned char*)safe, strlen(safe));
}

long long sa_net_udp_send_buffer(SaHandle handle, SaHandle buffer_handle, long long offset, long long count) {
    sa_net_clear_error();
    SaUdpSocketSlot* slot = sa_udp_socket_slot(handle);
    SaBufferSlot* buffer = sa_binary_slot(buffer_handle);
    size_t start = 0, length = 0;
    if (!slot || slot->socket == SA_NET_INVALID_SOCKET) { sa_net_set_error("UDP socket is not connected"); return -1; }
    if (!sa_binary_range(buffer, offset, count, &start, &length)) { sa_net_set_error("buffer send range is out of bounds"); return -1; }
    if (length > INT_MAX) { sa_net_set_error("UDP datagram exceeds INT_MAX bytes"); return -1; }
    int sent = send(slot->socket, (const char*)buffer->data + start, (int)length, 0);
    if (sent < 0) { sa_net_set_socket_error("UDP send"); return -1; }
    return sent;
}

long long sa_net_udp_send_buffer_to(SaHandle handle, const char* host, long long port, SaHandle buffer_handle, long long offset, long long count) {
    sa_net_clear_error();
    SaUdpSocketSlot* slot = sa_udp_socket_slot(handle);
    SaBufferSlot* buffer = sa_binary_slot(buffer_handle);
    size_t start = 0, length = 0;
    if (!slot) { sa_net_set_error("invalid or closed UDP_SOCKET handle"); return -1; }
    if (!sa_binary_range(buffer, offset, count, &start, &length)) { sa_net_set_error("buffer send range is out of bounds"); return -1; }
    return sa_net_udp_send_bytes_to(slot, host, port, buffer->data + start, length);
}

int sa_net_udp_recv_bytes(SaUdpSocketSlot* slot, unsigned char* output, size_t limit) {
    struct sockaddr_storage peer;
    SaSockLen peer_len = (SaSockLen)sizeof(peer);
    int count = recvfrom(slot->socket, (char*)output, (int)limit, 0, (struct sockaddr*)&peer, &peer_len);
    if (count < 0) { sa_net_set_socket_error("UDP recvfrom"); return -1; }
    sa_net_store_peer((struct sockaddr*)&peer, peer_len);
    return count;
}

char* sa_net_udp_recv(SaHandle handle, long long max_bytes) {
    sa_net_clear_error();
    SaUdpSocketSlot* slot = sa_udp_socket_slot(handle);
    size_t limit = 0;
    if (!slot || slot->socket == SA_NET_INVALID_SOCKET) { sa_net_set_error("UDP socket is not bound or connected"); return sa_strdup(""); }
    if (!sa_net_recv_limit(max_bytes, &limit)) return sa_strdup("");
    char* output = (char*)malloc(limit + 1);
    if (!output) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    int count = sa_net_udp_recv_bytes(slot, (unsigned char*)output, limit);
    if (count < 0) { free(output); return sa_strdup(""); }
    output[count] = '\0';
    return output;
}

SaHandle sa_net_udp_recv_buffer(SaHandle handle, long long max_bytes) {
    sa_net_clear_error();
    SaUdpSocketSlot* slot = sa_udp_socket_slot(handle);
    size_t limit = 0;
    if (!slot || slot->socket == SA_NET_INVALID_SOCKET) { sa_net_set_error("UDP socket is not bound or connected"); return 0; }
    if (!sa_net_recv_limit(max_bytes, &limit)) return 0;
    unsigned char* output = (unsigned char*)malloc(limit);
    if (!output) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    int count = sa_net_udp_recv_bytes(slot, output, limit);
    if (count < 0) { free(output); return 0; }
    if (count == 0) { free(output); output = (unsigned char*)malloc(1); if (!output) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); } }
    return sa_binary_take(output, (size_t)count);
}

int sa_net_udp_close(SaHandle handle) {
    sa_net_clear_error();
    SaUdpSocketSlot* slot = sa_udp_socket_slot(handle);
    if (!slot) { sa_net_set_error("invalid or closed UDP_SOCKET handle"); return 0; }
    if (slot->socket != SA_NET_INVALID_SOCKET) sa_net_close_socket(slot->socket);
    slot->socket = SA_NET_INVALID_SOCKET;
    slot->family = AF_UNSPEC;
    slot->active = 0;
    slot->generation++;
    return 1;
}

SA_DEFINE_HANDLE_DROP(sa_net_udp_drop, sa_net_udp_drop_value, sa_net_udp_close_owned, sa_net_udp_close, sa_net_last_error)

long long sa_net_udp_local_port(SaHandle handle) {
    sa_net_clear_error();
    SaUdpSocketSlot* slot = sa_udp_socket_slot(handle);
    if (!slot || slot->socket == SA_NET_INVALID_SOCKET) { sa_net_set_error("UDP socket is not bound or connected"); return -1; }
    return sa_net_socket_local_port(slot->socket);
}

int sa_net_parse_http_url(const char* url, int* secure, char* host, size_t host_size, char* port, size_t port_size, char* path, size_t path_size) {
    const char* rest = NULL;
    if (url && strncmp(url, "http://", 7) == 0) {
        *secure = 0;
        rest = url + 7;
    } else if (url && strncmp(url, "https://", 8) == 0) {
        *secure = 1;
        rest = url + 8;
    } else
    {
        return 0;
    }
    const char* suffix = strpbrk(rest, "/?#");
    const char* authority_end = suffix ? suffix : rest + strlen(rest);
    if (authority_end == rest) return 0;
    const char* port_value = NULL;
    if (*rest == '[') {
        const char* closing = strchr(rest, ']');
        if (!closing || closing >= authority_end) return 0;
        size_t address_len = (size_t)(closing - rest - 1);
        if (address_len == 0 || address_len >= host_size) return 0;
        memcpy(host, rest + 1, address_len);
        host[address_len] = '\0';
        if (closing + 1 < authority_end) {
            if (closing[1] != ':') return 0;
            port_value = closing + 2;
        }
    } else
    {
        const char* colon = NULL;
        for (const char* p = rest; p < authority_end; p++) if (*p == ':') colon = p;
        const char* host_end = colon ? colon : authority_end;
        size_t address_len = (size_t)(host_end - rest);
        if (address_len == 0 || address_len >= host_size) return 0;
        memcpy(host, rest, address_len);
        host[address_len] = '\0';
        if (colon) port_value = colon + 1;
    }
    if (port_value) {
        size_t port_len = (size_t)(authority_end - port_value);
        if (port_len == 0 || port_len >= port_size) return 0;
        memcpy(port, port_value, port_len);
        port[port_len] = '\0';
    } else
    {
        const char* default_port = *secure ? "443" : "80";
        if (strlen(default_port) >= port_size) return 0;
        strcpy(port, default_port);
    }
    const char* fragment = suffix ? strchr(suffix, '#') : NULL;
    size_t suffix_len = suffix ? (size_t)((fragment ? fragment : rest + strlen(rest)) - suffix) : 0;
    size_t prefix_len = suffix && *suffix == '?' ? 1 : 0;
    if (prefix_len + suffix_len + 1 >= path_size) return 0;
    if (!suffix || *suffix == '#') {
        strcpy(path, "/");
    } else
    {
        if (prefix_len) path[0] = '/';
        memcpy(path + prefix_len, suffix, suffix_len);
        path[prefix_len + suffix_len] = '\0';
    }
    return host[0] != '\0';
}

char* sa_net_urlencode(const char* value) {
    const unsigned char* input = (const unsigned char*)(value ? value : "");
    size_t len = strlen((const char*)input);
    char* out = (char*)malloc(len * 3 + 1);
    if (!out) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    const char hex[] = "0123456789ABCDEF";
    char* p = out;
    for (size_t i = 0; i < len; i++) {
        unsigned char ch = input[i];
        if ((ch >= 'A' && ch <= 'Z') || (ch >= 'a' && ch <= 'z') || (ch >= '0' && ch <= '9') || ch == '-' || ch == '_' || ch == '.' || ch == '~') {
            *p++ = (char)ch;
        } else
        {
            *p++ = '%';
            *p++ = hex[ch >> 4];
            *p++ = hex[ch & 15];
        }
    }
    *p = '\0';
    return out;
}

/* HTTP 响应体硬上限。没有上限的话，一个失控或者恶意的服务端能一路把内存吃穿；
   而且 Linux 有 overcommit，等不到 malloc 干净地返回 NULL 就已经被 OOM killer 杀了。
   64MB 对「用 SA 拉个 API / 下个配置」的定位足够，超了明确报错远好过悄悄膨胀。 */
#define SA_HTTP_MAX_RESPONSE ((size_t)64 * 1024 * 1024)

/* 总超时预算 = 单次操作超时的倍数。单次 recv 有 SO_RCVTIMEO 兜着，但「慢滴」服务端
   每次都赶在超时前吐一个字节，就能把整个请求无限期拖住。取 10 倍是折中：既不误伤
   真的慢但在推进的大响应，又保证有个上界（默认 30s 超时对应 5 分钟总预算）。 */
#define SA_HTTP_TOTAL_TIMEOUT_FACTOR 10

int sa_net_append(char** data, size_t* len, size_t* cap, const char* chunk, size_t chunk_len) {
    if (chunk_len > SIZE_MAX - *len - 1) return 0;
    if (*len + chunk_len + 1 > *cap) {
        size_t next = *cap ? *cap : 8192;
        while (*len + chunk_len + 1 > next) {
            if (next > SIZE_MAX / 2) return 0;
            next *= 2;
        }
        char* grown = (char*)realloc(*data, next);
        if (!grown) {
            free(*data);
            *data = NULL;
            *len = *cap = 0;
            return 0;
        }
        *data = grown;
        *cap = next;
    }
    memcpy(*data + *len, chunk, chunk_len);
    *len += chunk_len;
    (*data)[*len] = '\0';
    return 1;
}

/* 大小写不敏感的前缀比较；needle 必须已经是小写。HTTP 头的大小写不作数，
   而 strcasecmp/_strnicmp 两个平台名字不一样，自己写一份省掉平台分支。 */
int sa_net_ci_prefix(const char* text, const char* lower_needle) {
    size_t i = 0;
    while (lower_needle[i] && text[i]) {
        char a = text[i];
        if (a >= 'A' && a <= 'Z') a = (char)(a - 'A' + 'a');
        if (a != lower_needle[i]) return 0;
        i++;
    }
    return lower_needle[i] == '\0';
}

const char* sa_net_headers_find(const char* headers, const char* lower_name) {
    if (!headers) return NULL;
    for (const char* p = headers; *p; p++) {
        if (sa_net_ci_prefix(p, lower_name)) return p + strlen(lower_name);
    }
    return NULL;
}

int sa_net_headers_have_content_type(const char* headers) {
    return sa_net_headers_find(headers, "content-type:") != NULL;
}

int sa_net_headers_have_chunked(const char* headers) {
    const char* value = sa_net_headers_find(headers, "transfer-encoding:");
    if (!value) return 0;
    /* 只扫这一行的取值，别把后面别的头算进来 */
    for (const char* p = value; *p && *p != '\r' && *p != '\n'; p++) {
        if (sa_net_ci_prefix(p, "chunked")) return 1;
    }
    return 0;
}

#ifdef _WIN32
char* sa_net_http_fetch(const char* method, const char* url, const char* body, const char* headers, long long* status_out, long long timeout_ms) {
    sa_net_clear_state();
    if (status_out) *status_out = 0;
    if (!sa_net_initialize()) return sa_strdup("");
    wchar_t* url_w = sa_win_widen(url);
    wchar_t* method_w = sa_win_widen(method && method[0] ? method : "GET");
    wchar_t* headers_w = sa_win_widen(headers ? headers : "");
    if (!url_w || !method_w || !headers_w) {
        free(url_w); free(method_w); free(headers_w);
        sa_net_set_error("invalid UTF-8 in request");
        return sa_strdup("");
    }

    URL_COMPONENTS parts;
    memset(&parts, 0, sizeof(parts));
    parts.dwStructSize = sizeof(parts);
    parts.dwSchemeLength = (DWORD)-1;
    parts.dwHostNameLength = (DWORD)-1;
    parts.dwUrlPathLength = (DWORD)-1;
    parts.dwExtraInfoLength = (DWORD)-1;
    if (!WinHttpCrackUrl(url_w, 0, 0, &parts) || (parts.nScheme != INTERNET_SCHEME_HTTP && parts.nScheme != INTERNET_SCHEME_HTTPS)) {
        free(url_w); free(method_w); free(headers_w);
        sa_net_set_error_code("WinHttpCrackUrl", GetLastError());
        return sa_strdup("");
    }
    wchar_t* host = (wchar_t*)malloc((parts.dwHostNameLength + 1) * sizeof(wchar_t));
    wchar_t* path = (wchar_t*)malloc((parts.dwUrlPathLength + parts.dwExtraInfoLength + 1) * sizeof(wchar_t));
    if (!host || !path) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    memcpy(host, parts.lpszHostName, parts.dwHostNameLength * sizeof(wchar_t));
    host[parts.dwHostNameLength] = L'\0';
    memcpy(path, parts.lpszUrlPath, parts.dwUrlPathLength * sizeof(wchar_t));
    if (parts.dwExtraInfoLength) memcpy(path + parts.dwUrlPathLength, parts.lpszExtraInfo, parts.dwExtraInfoLength * sizeof(wchar_t));
    path[parts.dwUrlPathLength + parts.dwExtraInfoLength] = L'\0';

    HINTERNET session = WinHttpOpen(L"SonAlgebraic/0.1", WINHTTP_ACCESS_TYPE_DEFAULT_PROXY, WINHTTP_NO_PROXY_NAME, WINHTTP_NO_PROXY_BYPASS, 0);
    if (session) {
        int timeout = timeout_ms <= 0 ? 30000 : (timeout_ms > 2147483647LL ? 2147483647 : (int)timeout_ms);
        WinHttpSetTimeouts(session, timeout, timeout, timeout, timeout);
    }
    HINTERNET connect = session ? WinHttpConnect(session, host, parts.nPort, 0) : NULL;
    DWORD flags = parts.nScheme == INTERNET_SCHEME_HTTPS ? WINHTTP_FLAG_SECURE : 0;
    HINTERNET request = connect ? WinHttpOpenRequest(connect, method_w, path[0] ? path : L"/", NULL, WINHTTP_NO_REFERER, WINHTTP_DEFAULT_ACCEPT_TYPES, flags) : NULL;
    free(url_w); free(method_w); free(host); free(path);
    if (!request) {
        sa_net_set_error_code("WinHTTP request setup", GetLastError());
        if (connect) WinHttpCloseHandle(connect);
        if (session) WinHttpCloseHandle(session);
        free(headers_w);
        return sa_strdup("");
    }

    if (headers_w[0]) {
        WinHttpAddRequestHeaders(request, headers_w, (DWORD)-1, WINHTTP_ADDREQ_FLAG_ADD);
    }
    free(headers_w);
    const char* body_safe = body ? body : "";
    size_t body_size = strlen(body_safe);
    if (body_size > 0xffffffffu) {
        WinHttpCloseHandle(request); WinHttpCloseHandle(connect); WinHttpCloseHandle(session);
        sa_net_set_error("request body is too large for WinHTTP");
        return sa_strdup("");
    }
    DWORD body_len = (DWORD)body_size;
    BOOL ok = WinHttpSendRequest(request, WINHTTP_NO_ADDITIONAL_HEADERS, 0, body_len ? (LPVOID)body_safe : WINHTTP_NO_REQUEST_DATA, body_len, body_len, 0)
        && WinHttpReceiveResponse(request, NULL);
    if (!ok) {
        sa_net_set_error_code("WinHTTP request", GetLastError());
        WinHttpCloseHandle(request); WinHttpCloseHandle(connect); WinHttpCloseHandle(session);
        return sa_strdup("");
    }

    DWORD status = 0;
    DWORD status_size = sizeof(status);
    WinHttpQueryHeaders(request, WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER, WINHTTP_HEADER_NAME_BY_INDEX, &status, &status_size, WINHTTP_NO_HEADER_INDEX);
    if (status_out) *status_out = (long long)status;

    DWORD header_bytes = 0;
    WinHttpQueryHeaders(request, WINHTTP_QUERY_RAW_HEADERS_CRLF, WINHTTP_HEADER_NAME_BY_INDEX, NULL, &header_bytes, WINHTTP_NO_HEADER_INDEX);
    if (GetLastError() == ERROR_INSUFFICIENT_BUFFER && header_bytes > sizeof(wchar_t)) {
        wchar_t* raw_headers = (wchar_t*)malloc((size_t)header_bytes);
        if (!raw_headers) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
        if (WinHttpQueryHeaders(request, WINHTTP_QUERY_RAW_HEADERS_CRLF, WINHTTP_HEADER_NAME_BY_INDEX, raw_headers, &header_bytes, WINHTTP_NO_HEADER_INDEX)) {
            sa_net_last_headers = sa_win_narrow(raw_headers);
        }
        free(raw_headers);
    }

    char* response = NULL;
    size_t response_len = 0;
    size_t response_cap = 0;
    for (;;) {
        DWORD available = 0;
        if (!WinHttpQueryDataAvailable(request, &available)) {
            free(response);
            sa_net_set_error_code("WinHttpQueryDataAvailable", GetLastError());
            WinHttpCloseHandle(request); WinHttpCloseHandle(connect); WinHttpCloseHandle(session);
            return sa_strdup("");
        }
        if (available == 0) break;
        char* buffer = (char*)malloc((size_t)available);
        if (!buffer) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
        DWORD read = 0;
        if (!WinHttpReadData(request, buffer, available, &read)) {
            free(buffer);
            free(response);
            WinHttpCloseHandle(request); WinHttpCloseHandle(connect); WinHttpCloseHandle(session);
            sa_net_set_error_code("WinHttpReadData", GetLastError());
            return sa_strdup("");
        }
        if (read && (size_t)read > SA_HTTP_MAX_RESPONSE - response_len) {
            free(buffer);
            free(response);
            WinHttpCloseHandle(request); WinHttpCloseHandle(connect); WinHttpCloseHandle(session);
            sa_net_set_error("HTTP response exceeds the 64 MB limit");
            return sa_strdup("");
        }
        if (read && !sa_net_append(&response, &response_len, &response_cap, buffer, (size_t)read)) {
            free(buffer);
            WinHttpCloseHandle(request); WinHttpCloseHandle(connect); WinHttpCloseHandle(session);
            if (!sa_net_last_error[0]) sa_net_set_error("HTTP response buffer allocation failed");
            return sa_strdup("");
        }
        free(buffer);
    }
    WinHttpCloseHandle(request); WinHttpCloseHandle(connect); WinHttpCloseHandle(session);
    if (!response) {
        return sa_strdup("");
    }
    return response;
}
#else
char* sa_net_http_fetch(const char* method, const char* url, const char* body, const char* headers, long long* status_out, long long timeout_ms) {
    sa_net_clear_state();
    if (status_out) *status_out = 0;
    if (!sa_net_initialize()) return sa_strdup("");
    int secure = 0;
    char host[256];
    char port[16];
    char path[1024];
    if (!sa_net_parse_http_url(url, &secure, host, sizeof(host), port, sizeof(port), path, sizeof(path))) {
        sa_net_set_error("invalid HTTP URL");
        return sa_strdup("");
    }
#ifndef SA_ENABLE_TLS
    if (secure) {
        sa_net_set_error("HTTPS requires the OpenSSL TLS backend");
        return sa_strdup("");
    }
#endif

    long long parsed_port = atoll(port);
    SaSocket sock = sa_net_connect_socket(host, parsed_port, timeout_ms, SOCK_STREAM, IPPROTO_TCP, NULL);
    if (sock == SA_NET_INVALID_SOCKET) return sa_strdup("");

#ifdef SA_ENABLE_TLS
    SaTlsState* tls_state = secure ? sa_net_tls_handshake(sock, host) : NULL;
    if (secure && !tls_state) {
        sa_net_close_socket(sock);
        return sa_strdup("");
    }
    SaNetSocketSlot transport;
    memset(&transport, 0, sizeof(transport));
    transport.socket = sock;
    transport.tls_state = tls_state;
#endif

    const char* method_safe = method && method[0] ? method : "GET";
    const char* body_safe = body ? body : "";
    const char* headers_safe = headers ? headers : "";
    size_t body_len = strlen(body_safe);
    size_t headers_len = strlen(headers_safe);
    const char* header_end = "";
    if (headers_len && !(headers_len >= 2 && headers_safe[headers_len - 2] == '\r' && headers_safe[headers_len - 1] == '\n')) {
        header_end = "\r\n";
    }
    char host_header[320];
    int default_port = (secure && strcmp(port, "443") == 0) || (!secure && strcmp(port, "80") == 0);
    if (strchr(host, ':')) snprintf(host_header, sizeof(host_header), default_port ? "[%s]" : "[%s]:%s", host, port);
    else snprintf(host_header, sizeof(host_header), default_port ? "%s" : "%s:%s", host, port);
    size_t request_len = strlen(method_safe) + strlen(path) + strlen(host_header) + strlen(headers_safe) + body_len + 256;
    char* request = (char*)malloc(request_len);
    if (!request) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    snprintf(request, request_len,
        "%s %s HTTP/1.0\r\nHost: %s\r\nUser-Agent: SonAlgebraic/0.1\r\nConnection: close\r\n%s%s%sContent-Length: %zu\r\n\r\n%s",
        method_safe, path, host_header, headers_safe,
        header_end,
        (body_len && !sa_net_headers_have_content_type(headers_safe)) ? "Content-Type: text/plain\r\n" : "",
        body_len, body_safe);
    size_t total = strlen(request);
#ifdef SA_ENABLE_TLS
    long long sent = secure
        ? sa_net_tls_send_bytes(&transport, (const unsigned char*)request, total)
        : sa_net_send_bytes(sock, (const unsigned char*)request, total);
#else
    long long sent = sa_net_send_bytes(sock, (const unsigned char*)request, total);
#endif
    free(request);
    if (sent < 0) {
#ifdef SA_ENABLE_TLS
        sa_net_tls_free_state(tls_state);
#endif
        sa_net_close_socket(sock);
        return sa_strdup("");
    }

    char* response = NULL;
    size_t response_len = 0;
    size_t response_cap = 0;
    char buffer[4096];
    /* 单调时钟本来更合适，但 clock_gettime 在老 glibc 上要额外链 -lrt，
       而 gettimeofday 在 <sys/time.h> 里、任何 libc 都直接可用；这里只是算个
       超时上界，墙钟被调整最多让超时变宽松，方向上是安全的。 */
    struct timeval http_start;
    gettimeofday(&http_start, NULL);
    long long http_budget_ms = (long long)sa_net_timeout_value(timeout_ms) * SA_HTTP_TOTAL_TIMEOUT_FACTOR;
    for (;;) {
        struct timeval http_now;
        gettimeofday(&http_now, NULL);
        long long elapsed_ms = (long long)(http_now.tv_sec - http_start.tv_sec) * 1000
            + (long long)(http_now.tv_usec - http_start.tv_usec) / 1000;
        if (elapsed_ms > http_budget_ms) {
            free(response);
#ifdef SA_ENABLE_TLS
            sa_net_tls_free_state(tls_state);
#endif
            sa_net_close_socket(sock);
            sa_net_set_error("HTTP total timeout exceeded");
            return sa_strdup("");
        }
        int got;
#ifdef SA_ENABLE_TLS
        if (secure) got = sa_net_tls_recv_bytes(&transport, (unsigned char*)buffer, sizeof(buffer));
        else
#endif
        got = recv(sock, buffer, (int)sizeof(buffer), 0);
        if (got == 0) break;
        if (got < 0) {
            free(response);
#ifdef SA_ENABLE_TLS
            sa_net_tls_free_state(tls_state);
#endif
            sa_net_close_socket(sock);
            if (!sa_net_last_error[0]) sa_net_set_socket_error("HTTP receive");
            return sa_strdup("");
        }
        if ((size_t)got > SA_HTTP_MAX_RESPONSE - response_len) {
            free(response);
#ifdef SA_ENABLE_TLS
            sa_net_tls_free_state(tls_state);
#endif
            sa_net_close_socket(sock);
            sa_net_set_error("HTTP response exceeds the 64 MB limit");
            return sa_strdup("");
        }
        if (!sa_net_append(&response, &response_len, &response_cap, buffer, (size_t)got)) {
            free(response);
#ifdef SA_ENABLE_TLS
            sa_net_tls_free_state(tls_state);
#endif
            sa_net_close_socket(sock);
            sa_net_set_error("HTTP response is too large");
            return sa_strdup("");
        }
    }
#ifdef SA_ENABLE_TLS
    sa_net_tls_free_state(tls_state);
#endif
    sa_net_close_socket(sock);
    if (!response) return sa_strdup("");

    long long status = 0;
    if (strncmp(response, "HTTP/", 5) == 0) {
        char* first_space = strchr(response, ' ');
        if (first_space) status = atoll(first_space + 1);
    }
    if (status_out) *status_out = status;

    char* body_start = strstr(response, "\r\n\r\n");
    size_t header_len = 0;
    if (body_start) {
        header_len = (size_t)(body_start - response) + 4;
    } else
    {
        body_start = strstr(response, "\n\n");
        header_len = body_start ? (size_t)(body_start - response) + 2 : response_len;
    }
    sa_net_last_headers = (char*)malloc(header_len + 1);
    if (!sa_net_last_headers) { free(response); fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    memcpy(sa_net_last_headers, response, header_len);
    sa_net_last_headers[header_len] = '\0';
    /* 这个后端发的是 HTTP/1.0，合规服务端不该回 chunked；但真遇上不合规的，
       原样返回的正文里会夹着长度前缀和 CRLF，是一份看着像数据的脏数据。
       解不了就明说，别让调用方拿着脏正文继续算。 */
    if (sa_net_headers_have_chunked(sa_net_last_headers)) {
        free(response);
        sa_net_set_error("chunked transfer encoding is not supported by this HTTP backend");
        if (status_out) *status_out = 0;
        return sa_strdup("");
    }
    size_t response_body_len = response_len >= header_len ? response_len - header_len : 0;
    char* response_body = (char*)malloc(response_body_len + 1);
    if (!response_body) {
        free(response);
        fputs("SonAlgebraic runtime: out of memory\n", stderr);
        exit(1);
    }
    memcpy(response_body, response + header_len, response_body_len);
    response_body[response_body_len] = '\0';
    free(response);
    return response_body;
}
#endif

char* sa_net_http_get(const char* url) {
    return sa_net_http_fetch("GET", url, "", "", NULL, 30000);
}

long long sa_net_http_status(const char* url) {
    long long status = 0;
    char* body = sa_net_http_fetch("GET", url, "", "", &status, 30000);
    free(body);
    return status;
}

char* sa_net_http_post(const char* url, const char* body, const char* content_type) {
    size_t headers_len = strlen(content_type ? content_type : "") + 32;
    char* headers = (char*)malloc(headers_len);
    if (!headers) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    snprintf(headers, headers_len, "Content-Type: %s\r\n", content_type && content_type[0] ? content_type : "text/plain");
    char* result = sa_net_http_fetch("POST", url, body ? body : "", headers, NULL, 30000);
    free(headers);
    return result;
}

char* sa_net_http_request(const char* method, const char* url, const char* body, const char* headers) {
    return sa_net_http_fetch(method, url, body, headers, NULL, 30000);
}

long long sa_net_http_request_status(const char* method, const char* url, const char* body, const char* headers) {
    long long status = 0;
    char* result = sa_net_http_fetch(method, url, body, headers, &status, 30000);
    free(result);
    return status;
}

char* sa_net_http_request_timeout(const char* method, const char* url, const char* body, const char* headers, long long timeout_ms) {
    return sa_net_http_fetch(method, url, body, headers, NULL, timeout_ms);
}

long long sa_net_http_request_status_timeout(const char* method, const char* url, const char* body, const char* headers, long long timeout_ms) {
    long long status = 0;
    char* result = sa_net_http_fetch(method, url, body, headers, &status, timeout_ms);
    free(result);
    return status;
}
#endif

#ifdef SA_ENABLE_FILE
#define SA_FILE_SLOT_COUNT 64
typedef struct {
    FILE* stream;
    uint32_t generation;
    /* C 标准对同一个流的读写切换有硬要求：写转读之间要有 flush 或定位，读转写之间
       要有定位。以前是靠每次写都 fflush 混过去（行级写慢一个数量级），而且读转写那
       个方向压根没处理——读完再写会直接失败。用这两个标记按需补上，写路径就不用每次
       都落盘了。 */
    int pending_write;
    int pending_read;
} SaFileSlot;

SaFileSlot sa_file_slots[SA_FILE_SLOT_COUNT];
char sa_file_last_error[512] = "";
int sa_file_cleanup_registered = 0;

void sa_file_set_error(const char* message) {
    snprintf(sa_file_last_error, sizeof(sa_file_last_error), "%s", message ? message : "file error");
}

void sa_file_set_errno(const char* operation) {
    snprintf(sa_file_last_error, sizeof(sa_file_last_error), "%s: %s", operation ? operation : "file", strerror(errno));
}

void sa_file_clear_error(void) {
    sa_file_last_error[0] = '\0';
}

char* sa_file_last_error_copy(void) {
    return sa_strdup(sa_file_last_error);
}

FILE* sa_file_fopen(const char* path, const char* mode) {
#ifdef _WIN32
    wchar_t* path_w = sa_win_widen(path);
    wchar_t* mode_w = sa_win_widen(mode);
    if (!path_w || !mode_w) {
        free(path_w); free(mode_w);
        sa_file_set_error("invalid UTF-8 path or mode");
        return NULL;
    }
    FILE* stream = NULL;
    errno_t result = _wfopen_s(&stream, path_w, mode_w);
    free(path_w); free(mode_w);
    if (result != 0) errno = (int)result;
    return stream;
#else
    return fopen(path ? path : "", mode);
#endif
}

/* 预处理是顺序展开的，这个垫片必须排在第一个 _stricmp 使用点之前，
   否则 POSIX 上 sa_file_mode 里的调用会变成未声明符号。 */
#ifndef _WIN32
int sa_stricmp_ascii(const char* left, const char* right) {
    while (*left && *right) {
        char a = *left++;
        char b = *right++;
        if (a >= 'a' && a <= 'z') a = (char)(a - 'a' + 'A');
        if (b >= 'a' && b <= 'z') b = (char)(b - 'a' + 'A');
        if (a != b) return (unsigned char)a - (unsigned char)b;
    }
    return (unsigned char)*left - (unsigned char)*right;
}
#define _stricmp sa_stricmp_ascii
#endif

const char* sa_file_mode(const char* mode) {
    const char* value = mode ? mode : "";
    if (_stricmp(value, "READ") == 0) return "rb";
    if (_stricmp(value, "WRITE") == 0) return "wb";
    if (_stricmp(value, "APPEND") == 0) return "ab";
    if (_stricmp(value, "UPDATE") == 0) return "r+b";
    if (_stricmp(value, "CREATE") == 0) return "w+b";
    return NULL;
}

SaFileSlot* sa_file_slot(SaHandle handle) {
    size_t index = 0;
    uint32_t generation = 0;
    if (!sa_handle_parse(handle, SA_HANDLE_FILE, SA_FILE_SLOT_COUNT, &index, &generation)) return NULL;
    SaFileSlot* slot = &sa_file_slots[index];
    return slot->stream && slot->generation == generation ? slot : NULL;
}

void sa_file_close_all(void) {
    for (size_t i = 0; i < SA_FILE_SLOT_COUNT; i++) {
        if (sa_file_slots[i].stream) {
            fclose(sa_file_slots[i].stream);
            sa_file_slots[i].stream = NULL;
            sa_file_slots[i].generation++;
        }
    }
}

SaHandle sa_file_open(const char* path, const char* mode) {
    sa_file_clear_error();
    const char* c_mode = sa_file_mode(mode);
    if (!c_mode) { sa_file_set_error("mode must be READ, WRITE, APPEND, UPDATE, or CREATE"); return 0; }
    FILE* stream = sa_file_fopen(path, c_mode);
    if (!stream) { sa_file_set_errno("open"); return 0; }
    for (size_t i = 0; i < SA_FILE_SLOT_COUNT; i++) {
        if (!sa_file_slots[i].stream) {
            if (++sa_file_slots[i].generation == 0) sa_file_slots[i].generation = 1;
            sa_file_slots[i].stream = stream;
            sa_file_slots[i].pending_write = 0;
            sa_file_slots[i].pending_read = 0;
            if (!sa_file_cleanup_registered) {
                atexit(sa_file_close_all);
                sa_file_cleanup_registered = 1;
            }
            return sa_handle_make(SA_HANDLE_FILE, sa_file_slots[i].generation, i);
        }
    }
    fclose(stream);
    sa_file_set_error("too many open files in SonAlgebraic runtime");
    return 0;
}

int sa_file_before_read(SaFileSlot* slot) {
    if (slot->pending_write) {
        if (fflush(slot->stream) != 0) { sa_file_set_errno("flush"); return 0; }
        slot->pending_write = 0;
    }
    return 1;
}

int sa_file_before_write(SaFileSlot* slot) {
    if (slot->pending_read) {
        /* 读转写需要定位；原地 seek 不改变文件位置。 */
#ifdef _WIN32
        if (_fseeki64(slot->stream, 0, SEEK_CUR) != 0) { sa_file_set_errno("write"); return 0; }
#else
        if (fseeko(slot->stream, 0, SEEK_CUR) != 0) { sa_file_set_errno("write"); return 0; }
#endif
        slot->pending_read = 0;
    }
    return 1;
}

char* sa_file_read(SaHandle handle, long long count) {
    sa_file_clear_error();
    SaFileSlot* slot = sa_file_slot(handle);
    if (!slot) { sa_file_set_error("invalid or closed FILE handle"); return sa_strdup(""); }
    if (count < 0 || (unsigned long long)count > (unsigned long long)(SIZE_MAX - 1)) {
        sa_file_set_error("invalid read size");
        return sa_strdup("");
    }
    if (!sa_file_before_read(slot)) return sa_strdup("");
    char* data = (char*)malloc((size_t)count + 1);
    if (!data) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    size_t got = fread(data, 1, (size_t)count, slot->stream);
    slot->pending_read = 1;  /* 即使结果不能转成 STRING，读写切换仍然需要定位。 */
    if (ferror(slot->stream)) {
        free(data);
        clearerr(slot->stream);
        sa_file_set_errno("read");
        return sa_strdup("");
    }
    if (memchr(data, '\0', got)) {
        free(data);
        sa_file_set_error("binary NUL data cannot be represented as STRING");
        return sa_strdup("");
    }
    data[got] = '\0';
    return data;
}

long long sa_file_write(SaHandle handle, const char* text) {
    sa_file_clear_error();
    SaFileSlot* slot = sa_file_slot(handle);
    if (!slot) { sa_file_set_error("invalid or closed FILE handle"); return -1; }
    if (!sa_file_before_write(slot)) return -1;
    const char* safe = text ? text : "";
    size_t len = strlen(safe);
    size_t written = fwrite(safe, 1, len, slot->stream);
    if (written != len) { sa_file_set_errno("write"); return -1; }
    slot->pending_write = 1;
    return (long long)written;
}

#ifdef SA_ENABLE_BINARY
unsigned char* sa_file_buffer_range(SaHandle handle, long long offset, long long count) {
    SaBufferSlot* slot = sa_binary_slot(handle);
    size_t start = 0;
    if (!slot) { sa_file_set_error("invalid or closed BUFFER handle"); return NULL; }
    if (!sa_binary_range(slot, offset, count, &start, NULL)) {
        sa_file_set_error("file buffer range is out of bounds");
        return NULL;
    }
    return slot->data + start;
}

long long sa_file_read_buffer(SaHandle handle, SaHandle buffer, long long offset, long long count) {
    sa_file_clear_error();
    SaFileSlot* slot = sa_file_slot(handle);
    if (!slot) { sa_file_set_error("invalid or closed FILE handle"); return -1; }
    unsigned char* data = sa_file_buffer_range(buffer, offset, count);
    if (!data) return -1;
    if (!count) return 0;
    if (!sa_file_before_read(slot)) return -1;
    size_t got = fread(data, 1, (size_t)count, slot->stream);
    slot->pending_read = 1;
    if (ferror(slot->stream)) {
        sa_file_set_errno("read");
        clearerr(slot->stream);
        return -1;
    }
    return (long long)got;
}

long long sa_file_write_buffer(SaHandle handle, SaHandle buffer, long long offset, long long count) {
    sa_file_clear_error();
    SaFileSlot* slot = sa_file_slot(handle);
    if (!slot) { sa_file_set_error("invalid or closed FILE handle"); return -1; }
    const unsigned char* data = sa_file_buffer_range(buffer, offset, count);
    if (!data) return -1;
    if (!count) return 0;
    if (!sa_file_before_write(slot)) return -1;
    size_t written = fwrite(data, 1, (size_t)count, slot->stream);
    if (written) slot->pending_write = 1;
    if (written != (size_t)count) {
        sa_file_set_errno("write");
        clearerr(slot->stream);
        return -1;
    }
    return (long long)written;
}
#endif

int sa_file_seek(SaHandle handle, long long offset, const char* origin) {
    sa_file_clear_error();
    SaFileSlot* slot = sa_file_slot(handle);
    if (!slot) { sa_file_set_error("invalid or closed FILE handle"); return 0; }
    int whence;
    if (_stricmp(origin ? origin : "", "START") == 0) whence = SEEK_SET;
    else if (_stricmp(origin ? origin : "", "CURRENT") == 0) whence = SEEK_CUR;
    else if (_stricmp(origin ? origin : "", "END") == 0) whence = SEEK_END;
    else
    { sa_file_set_error("origin must be START, CURRENT, or END"); return 0; }
#ifdef _WIN32
    if (_fseeki64(slot->stream, offset, whence) != 0) { sa_file_set_errno("seek"); return 0; }
#else
    /* fseek 只吃 long，32 位目标上 2GB 以外的偏移会被截断成别的位置；
       fseeko 用 off_t，配合前导里的 _FILE_OFFSET_BITS=64 才是真 64 位。 */
    if (fseeko(slot->stream, (off_t)offset, whence) != 0) { sa_file_set_errno("seek"); return 0; }
#endif
    /* 定位本身就把读写方向切换的标准要求满足了，两个待处理标记一起清掉 */
    slot->pending_write = 0;
    slot->pending_read = 0;
    return 1;
}

long long sa_file_tell(SaHandle handle) {
    sa_file_clear_error();
    SaFileSlot* slot = sa_file_slot(handle);
    if (!slot) { sa_file_set_error("invalid or closed FILE handle"); return -1; }
#ifdef _WIN32
    __int64 position = _ftelli64(slot->stream);
#else
    off_t position = ftello(slot->stream);
#endif
    if (position < 0) { sa_file_set_errno("tell"); return -1; }
    return (long long)position;
}

long long sa_file_size(SaHandle handle) {
    long long current = sa_file_tell(handle);
    if (current < 0) return -1;
    if (!sa_file_seek(handle, 0, "END")) return -1;
    long long size = sa_file_tell(handle);
    if (!sa_file_seek(handle, current, "START")) return -1;
    return size;
}

int sa_file_close(SaHandle handle) {
    sa_file_clear_error();
    SaFileSlot* slot = sa_file_slot(handle);
    if (!slot) { sa_file_set_error("invalid or already closed FILE handle"); return 0; }
    int result = fclose(slot->stream);
    slot->stream = NULL;
    slot->generation++;
    if (result != 0) { sa_file_set_errno("close"); return 0; }
    return 1;
}

SA_DEFINE_HANDLE_DROP(sa_file_drop, sa_file_drop_value, sa_file_close_owned, sa_file_close, sa_file_last_error)

char* sa_file_read_text(const char* path) {
    SaHandle handle = sa_file_open(path, "READ");
    if (!handle) return sa_strdup("");
    long long size = sa_file_size(handle);
    if (size < 0) {
        char saved_error[sizeof(sa_file_last_error)];
        snprintf(saved_error, sizeof(saved_error), "%s", sa_file_last_error);
        sa_file_close(handle);
        snprintf(sa_file_last_error, sizeof(sa_file_last_error), "%s", saved_error);
        return sa_strdup("");
    }
    char* result = sa_file_read(handle, size);
    char saved_error[sizeof(sa_file_last_error)];
    snprintf(saved_error, sizeof(saved_error), "%s", sa_file_last_error);
    sa_file_close(handle);
    snprintf(sa_file_last_error, sizeof(sa_file_last_error), "%s", saved_error);
    return result;
}

int sa_file_write_text_mode(const char* path, const char* text, const char* mode) {
    SaHandle handle = sa_file_open(path, mode);
    if (!handle) return 0;
    long long written = sa_file_write(handle, text);
    char saved_error[sizeof(sa_file_last_error)];
    snprintf(saved_error, sizeof(saved_error), "%s", sa_file_last_error);
    int closed = sa_file_close(handle);
    if (written < 0) snprintf(sa_file_last_error, sizeof(sa_file_last_error), "%s", saved_error);
    return written >= 0 && closed;
}

int sa_file_write_text(const char* path, const char* text) { return sa_file_write_text_mode(path, text, "WRITE"); }
int sa_file_append_text(const char* path, const char* text) { return sa_file_write_text_mode(path, text, "APPEND"); }

int sa_file_stat(const char* path, int expected) {
#ifdef _WIN32
    wchar_t* path_w = sa_win_widen(path);
    if (!path_w) { sa_file_set_error("invalid UTF-8 path"); return 0; }
    struct _stat64 info;
    int result = _wstat64(path_w, &info);
    free(path_w);
    if (result != 0) return 0;
    int is_dir = (info.st_mode & _S_IFDIR) != 0;
#else
    struct stat info;
    if (stat(path ? path : "", &info) != 0) return 0;
    int is_dir = S_ISDIR(info.st_mode);
#endif
    if (expected == 0) return 1;
    return expected == 1 ? !is_dir : is_dir;
}

int sa_file_exists(const char* path) { sa_file_clear_error(); return sa_file_stat(path, 0); }
int sa_file_is_file(const char* path) { sa_file_clear_error(); return sa_file_stat(path, 1); }
int sa_file_is_dir(const char* path) { sa_file_clear_error(); return sa_file_stat(path, 2); }

int sa_file_delete(const char* path) {
    sa_file_clear_error();
#ifdef _WIN32
    wchar_t* path_w = sa_win_widen(path);
    if (!path_w) { sa_file_set_error("invalid UTF-8 path"); return 0; }
    DWORD attributes = GetFileAttributesW(path_w);
    BOOL ok = attributes != INVALID_FILE_ATTRIBUTES && ((attributes & FILE_ATTRIBUTE_DIRECTORY) ? RemoveDirectoryW(path_w) : DeleteFileW(path_w));
    free(path_w);
    if (!ok) { sa_file_set_error("delete failed"); return 0; }
#else
    if (remove(path ? path : "") != 0) { sa_file_set_errno("delete"); return 0; }
#endif
    return 1;
}

int sa_file_mkdir(const char* path) {
    sa_file_clear_error();
#ifdef _WIN32
    wchar_t* path_w = sa_win_widen(path);
    if (!path_w) { sa_file_set_error("invalid UTF-8 path"); return 0; }
    BOOL ok = CreateDirectoryW(path_w, NULL);
    DWORD error = ok ? ERROR_SUCCESS : GetLastError();
    free(path_w);
    if (!ok && error != ERROR_ALREADY_EXISTS) { sa_file_set_error("mkdir failed"); return 0; }
#else
    if (mkdir(path ? path : "", 0777) != 0 && errno != EEXIST) { sa_file_set_errno("mkdir"); return 0; }
#endif
    if (!sa_file_is_dir(path)) {
        sa_file_set_error("path exists but is not a directory");
        return 0;
    }
    return 1;
}

char* sa_file_cwd(void) {
    sa_file_clear_error();
#ifdef _WIN32
    DWORD count = GetCurrentDirectoryW(0, NULL);
    if (!count) { sa_file_set_error("GetCurrentDirectoryW failed"); return sa_strdup(""); }
    wchar_t* buffer = (wchar_t*)malloc((size_t)count * sizeof(wchar_t));
    if (!buffer) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    if (!GetCurrentDirectoryW(count, buffer)) { free(buffer); sa_file_set_error("GetCurrentDirectoryW failed"); return sa_strdup(""); }
    char* result = sa_win_narrow(buffer);
    free(buffer);
    if (!result) { sa_file_set_error("current directory is not valid UTF-8"); return sa_strdup(""); }
    return result;
#else
    size_t size = 256;
    for (;;) {
        char* buffer = (char*)malloc(size);
        if (!buffer) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
        if (getcwd(buffer, size)) return buffer;
        free(buffer);
        if (errno != ERANGE || size > SIZE_MAX / 2) { sa_file_set_errno("getcwd"); return sa_strdup(""); }
        size *= 2;
    }
#endif
}

char* sa_file_absolute(const char* path) {
    sa_file_clear_error();
#ifdef _WIN32
    wchar_t* path_w = sa_win_widen(path);
    if (!path_w) { sa_file_set_error("invalid UTF-8 path"); return sa_strdup(""); }
    DWORD count = GetFullPathNameW(path_w, 0, NULL, NULL);
    if (!count) { free(path_w); sa_file_set_error("GetFullPathNameW failed"); return sa_strdup(""); }
    wchar_t* buffer = (wchar_t*)malloc((size_t)count * sizeof(wchar_t));
    if (!buffer) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    if (!GetFullPathNameW(path_w, count, buffer, NULL)) { free(path_w); free(buffer); sa_file_set_error("GetFullPathNameW failed"); return sa_strdup(""); }
    free(path_w);
    char* result = sa_win_narrow(buffer);
    free(buffer);
    if (!result) { sa_file_set_error("absolute path conversion failed"); return sa_strdup(""); }
    return result;
#else
    if (path && path[0] == '/') return sa_strdup(path);
    char* cwd = sa_file_cwd();
    if (!cwd[0]) return cwd;
    const char* relative = path ? path : "";
    size_t len = strlen(cwd) + strlen(relative) + 2;
    char* result = (char*)malloc(len);
    if (!result) { free(cwd); fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    snprintf(result, len, "%s/%s", cwd, relative);
    free(cwd);
    return result;
#endif
}
#endif

#ifdef SA_ENABLE_DESKTOP
char sa_desktop_last_error[512] = "";
void sa_desktop_set_error(const char* message) { snprintf(sa_desktop_last_error, sizeof(sa_desktop_last_error), "%s", message ? message : "desktop error"); }
void sa_desktop_clear_error(void) { sa_desktop_last_error[0] = '\0'; }
char* sa_desktop_last_error_copy(void) { return sa_strdup(sa_desktop_last_error); }

int sa_desktop_message(const char* title, const char* text) {
    sa_desktop_clear_error();
#ifdef _WIN32
    wchar_t* title_w = sa_win_widen(title);
    wchar_t* text_w = sa_win_widen(text);
    if (!title_w || !text_w) { free(title_w); free(text_w); sa_desktop_set_error("invalid UTF-8 text"); return 0; }
    int result = MessageBoxW(NULL, text_w, title_w, MB_OK | MB_ICONINFORMATION | MB_SETFOREGROUND);
    free(title_w); free(text_w);
    if (!result) { sa_desktop_set_error("MessageBoxW failed"); return 0; }
    return 1;
#else
    fprintf(stderr, "%s: %s\n", title ? title : "SonAlgebraic", text ? text : "");
    sa_desktop_set_error("native message boxes are not available on this platform");
    return 0;
#endif
}

int sa_desktop_open(const char* target) {
    sa_desktop_clear_error();
#ifdef _WIN32
    wchar_t* target_w = sa_win_widen(target);
    if (!target_w) { sa_desktop_set_error("invalid UTF-8 target"); return 0; }
    HINSTANCE result = ShellExecuteW(NULL, L"open", target_w, NULL, NULL, SW_SHOWNORMAL);
    free(target_w);
    if ((INT_PTR)result <= 32) { sa_desktop_set_error("ShellExecuteW rejected the target"); return 0; }
    return 1;
#else
    (void)target;
    sa_desktop_set_error("desktop OPEN is not available on this platform");
    return 0;
#endif
}

int sa_desktop_clipboard_set(const char* text) {
    sa_desktop_clear_error();
#ifdef _WIN32
    wchar_t* text_w = sa_win_widen(text);
    if (!text_w) { sa_desktop_set_error("invalid UTF-8 clipboard text"); return 0; }
    if (!OpenClipboard(NULL)) { free(text_w); sa_desktop_set_error("OpenClipboard failed"); return 0; }
    size_t bytes = (wcslen(text_w) + 1) * sizeof(wchar_t);
    HGLOBAL memory = GlobalAlloc(GMEM_MOVEABLE, bytes);
    if (!memory) { CloseClipboard(); free(text_w); sa_desktop_set_error("GlobalAlloc failed"); return 0; }
    void* target = GlobalLock(memory);
    if (!target) { GlobalFree(memory); CloseClipboard(); free(text_w); sa_desktop_set_error("GlobalLock failed"); return 0; }
    memcpy(target, text_w, bytes);
    GlobalUnlock(memory);
    free(text_w);
    EmptyClipboard();
    if (!SetClipboardData(CF_UNICODETEXT, memory)) { GlobalFree(memory); CloseClipboard(); sa_desktop_set_error("SetClipboardData failed"); return 0; }
    CloseClipboard();
    return 1;
#else
    (void)text;
    sa_desktop_set_error("clipboard is not available on this platform");
    return 0;
#endif
}

char* sa_desktop_clipboard_get(void) {
    sa_desktop_clear_error();
#ifdef _WIN32
    if (!OpenClipboard(NULL)) { sa_desktop_set_error("OpenClipboard failed"); return sa_strdup(""); }
    HANDLE memory = GetClipboardData(CF_UNICODETEXT);
    if (!memory) { CloseClipboard(); sa_desktop_set_error("clipboard does not contain Unicode text"); return sa_strdup(""); }
    const wchar_t* text_w = (const wchar_t*)GlobalLock(memory);
    if (!text_w) { CloseClipboard(); sa_desktop_set_error("GlobalLock failed"); return sa_strdup(""); }
    char* result = sa_win_narrow(text_w);
    GlobalUnlock(memory);
    CloseClipboard();
    if (!result) { sa_desktop_set_error("clipboard text conversion failed"); return sa_strdup(""); }
    return result;
#else
    sa_desktop_set_error("clipboard is not available on this platform");
    return sa_strdup("");
#endif
}
#endif

#ifdef SA_ENABLE_GUI
/* 窗口 GUI 走 Win32 原生的 control id 路线：按钮点击进事件队列。两种事件模型共用这个
   队列——WAIT_EVENT 阻塞取 id、SA 侧用 WHILE + IF 分发；或者 ON_CLICK 给按钮挂 callable，
   RUN 取 id 后替你派发。窗口/控件句柄沿用槽位 + generation 机制。 */
char sa_gui_last_error[512] = "";
void sa_gui_clear_error(void) { sa_gui_last_error[0] = '\0'; }
void sa_gui_set_error(const char* message) { snprintf(sa_gui_last_error, sizeof(sa_gui_last_error), "%s", message ? message : "gui error"); }
char* sa_gui_last_error_copy(void) { return sa_strdup(sa_gui_last_error); }

#if defined(_WIN32) || defined(SA_ENABLE_GUI_GTK)
#define SA_GUI_WINDOW_COUNT 16
#define SA_GUI_WIDGET_COUNT 128
#define SA_GUI_EVENT_QUEUE 64

long long sa_gui_events[SA_GUI_EVENT_QUEUE];
int sa_gui_event_head = 0;
int sa_gui_event_count = 0;
int sa_gui_live_windows = 0;

void sa_gui_push_event(long long id) {
    if (sa_gui_event_count >= SA_GUI_EVENT_QUEUE) {
        /* 队列满了丢最旧的那条：GUI 交互里「最近点了什么」远比「很久以前点了什么」
           重要，而且窗口关闭事件（id 0）永远是最后压进来的，丢旧才不会把退出信号丢掉。
           同时记一条 LAST_ERROR，让丢弃至少可被程序发现，而不是彻底静默。 */
        sa_gui_event_head = (sa_gui_event_head + 1) % SA_GUI_EVENT_QUEUE;
        sa_gui_event_count--;
        sa_gui_set_error("gui event queue overflow, oldest event dropped");
    }
    sa_gui_events[(sa_gui_event_head + sa_gui_event_count) % SA_GUI_EVENT_QUEUE] = id;
    sa_gui_event_count++;
}

long long sa_gui_pop_event(void) {
    long long id = sa_gui_events[sa_gui_event_head];
    sa_gui_event_head = (sa_gui_event_head + 1) % SA_GUI_EVENT_QUEUE;
    sa_gui_event_count--;
    return id;
}
#endif

#ifdef _WIN32
typedef struct {
    HWND hwnd;
    uint32_t generation;
} SaGuiWindowSlot;

typedef struct {
    HWND hwnd;
    uint32_t generation;
    long long control_id;
    SaCallable* on_click;
} SaGuiWidgetSlot;

SaGuiWindowSlot sa_gui_windows[SA_GUI_WINDOW_COUNT];
SaGuiWidgetSlot sa_gui_widgets[SA_GUI_WIDGET_COUNT];
int sa_gui_class_registered = 0;

LRESULT CALLBACK sa_gui_wndproc(HWND hwnd, UINT msg, WPARAM wparam, LPARAM lparam) {
    switch (msg) {
    case WM_COMMAND:
        /* 只把按钮点击当事件；EDIT 的 EN_* 通知忽略，文本用 GET_TEXT 拉取 */
        if (HIWORD(wparam) == BN_CLICKED && LOWORD(wparam) != 0) {
            sa_gui_push_event((long long)LOWORD(wparam));
        }
        return 0;
    case WM_CLOSE:
        DestroyWindow(hwnd);
        return 0;
    case WM_DESTROY:
        /* 点 X 关闭也走这里：清掉窗口槽位和随之销毁的子控件槽位，
           否则句柄仍判定为 live，后续 SET_TEXT 会打到已销毁的 HWND 上 */
        for (size_t i = 0; i < SA_GUI_WINDOW_COUNT; i++) {
            if (sa_gui_windows[i].hwnd == hwnd) {
                sa_gui_windows[i].hwnd = NULL;
                sa_gui_windows[i].generation++;
            }
        }
        for (size_t i = 0; i < SA_GUI_WIDGET_COUNT; i++) {
            /* 判归属而不是判存活：父窗口收到 WM_DESTROY 时子窗口还没被销毁，
               IsWindow 一律为真，槽位根本清不掉，句柄会一直悬挂。IsChild 在这个
               时点才是可靠的。顺带保留 !IsWindow 兜住已经单独销毁掉的控件。 */
            if (sa_gui_widgets[i].hwnd && (IsChild(hwnd, sa_gui_widgets[i].hwnd) || !IsWindow(sa_gui_widgets[i].hwnd))) {
                sa_gui_widgets[i].hwnd = NULL;
                sa_gui_widgets[i].generation++;
                sa_callable_set(&sa_gui_widgets[i].on_click, NULL);
            }
        }
        if (sa_gui_live_windows > 0 && --sa_gui_live_windows == 0) {
            sa_gui_push_event(0);
        }
        return 0;
    default:
        return DefWindowProcW(hwnd, msg, wparam, lparam);
    }
}

void sa_gui_apply_font(HWND hwnd) {
    /* 不发 WM_SETFONT 的话控件用远古 System 粗体字，观感直接回到 Win3.1 */
    SendMessageW(hwnd, WM_SETFONT, (WPARAM)GetStockObject(DEFAULT_GUI_FONT), TRUE);
}

int sa_gui_ensure_class(void) {
    if (sa_gui_class_registered) return 1;
    WNDCLASSW wc;
    memset(&wc, 0, sizeof(wc));
    wc.lpfnWndProc = sa_gui_wndproc;
    wc.hInstance = GetModuleHandleW(NULL);
    wc.hCursor = LoadCursorW(NULL, (LPCWSTR)IDC_ARROW);
    wc.hbrBackground = (HBRUSH)(COLOR_BTNFACE + 1);
    wc.lpszClassName = L"SonAlgebraicWindow";
    if (!RegisterClassW(&wc)) { sa_gui_set_error("RegisterClassW failed"); return 0; }
    sa_gui_class_registered = 1;
    return 1;
}

HWND sa_gui_window_hwnd(SaHandle handle) {
    size_t index = 0;
    uint32_t generation = 0;
    if (!sa_handle_parse(handle, SA_HANDLE_GUI_WINDOW, SA_GUI_WINDOW_COUNT, &index, &generation)) return NULL;
    SaGuiWindowSlot* slot = &sa_gui_windows[index];
    return slot->hwnd && slot->generation == generation ? slot->hwnd : NULL;
}

HWND sa_gui_widget_hwnd(SaHandle handle) {
    size_t index = 0;
    uint32_t generation = 0;
    if (!sa_handle_parse(handle, SA_HANDLE_GUI_WIDGET, SA_GUI_WIDGET_COUNT, &index, &generation)) return NULL;
    SaGuiWidgetSlot* slot = &sa_gui_widgets[index];
    return slot->hwnd && slot->generation == generation ? slot->hwnd : NULL;
}
#endif

#ifdef SA_ENABLE_GUI_GTK
/* GTK3 后端：与 Win32 版共用事件队列和轮询语义。绝对坐标布局用 GtkFixed，
   clicked 信号在 C 层把 control id 塞进队列，SA 层 API 完全一致。 */
typedef struct {
    GtkWidget* window;
    GtkWidget* fixed;
    uint32_t generation;
} SaGuiWindowSlot;

typedef struct {
    GtkWidget* widget;
    uint32_t generation;
    long long control_id;
    SaCallable* on_click;
} SaGuiWidgetSlot;

SaGuiWindowSlot sa_gui_windows[SA_GUI_WINDOW_COUNT];
SaGuiWidgetSlot sa_gui_widgets[SA_GUI_WIDGET_COUNT];
int sa_gui_gtk_ready = 0;

int sa_gui_ensure_gtk(void) {
    if (sa_gui_gtk_ready) return 1;
    if (!gtk_init_check(NULL, NULL)) { sa_gui_set_error("gtk_init failed (is a display available?)"); return 0; }
    sa_gui_gtk_ready = 1;
    return 1;
}

void sa_gui_on_button_clicked(GtkWidget* source, gpointer user_data) {
    (void)source;
    sa_gui_push_event((long long)(intptr_t)user_data);
}

void sa_gui_on_widget_destroy(GtkWidget* source, gpointer user_data) {
    (void)source;
    SaGuiWidgetSlot* slot = (SaGuiWidgetSlot*)user_data;
    slot->widget = NULL;
    slot->generation++;
    sa_callable_set(&slot->on_click, NULL);
}

void sa_gui_on_window_destroy(GtkWidget* source, gpointer user_data) {
    (void)source;
    SaGuiWindowSlot* slot = (SaGuiWindowSlot*)user_data;
    slot->window = NULL;
    slot->fixed = NULL;
    slot->generation++;
    if (sa_gui_live_windows > 0 && --sa_gui_live_windows == 0) {
        sa_gui_push_event(0);
    }
}

SaGuiWindowSlot* sa_gui_window_slot(SaHandle handle) {
    size_t index = 0;
    uint32_t generation = 0;
    if (!sa_handle_parse(handle, SA_HANDLE_GUI_WINDOW, SA_GUI_WINDOW_COUNT, &index, &generation)) return NULL;
    SaGuiWindowSlot* slot = &sa_gui_windows[index];
    return slot->window && slot->generation == generation ? slot : NULL;
}

GtkWidget* sa_gui_widget_ptr(SaHandle handle) {
    size_t index = 0;
    uint32_t generation = 0;
    if (!sa_handle_parse(handle, SA_HANDLE_GUI_WIDGET, SA_GUI_WIDGET_COUNT, &index, &generation)) return NULL;
    SaGuiWidgetSlot* slot = &sa_gui_widgets[index];
    return slot->widget && slot->generation == generation ? slot->widget : NULL;
}

SaHandle sa_gui_register_widget(SaGuiWindowSlot* owner, GtkWidget* widget, long long control_id, long long x, long long y, long long width, long long height) {
    for (size_t i = 0; i < SA_GUI_WIDGET_COUNT; i++) {
        SaGuiWidgetSlot* slot = &sa_gui_widgets[i];
        if (slot->widget) continue;
        gtk_fixed_put(GTK_FIXED(owner->fixed), widget, (gint)x, (gint)y);
        gtk_widget_set_size_request(widget, (gint)width, (gint)height);
        gtk_widget_show(widget);
        if (++slot->generation == 0) slot->generation = 1;
        slot->widget = widget;
        slot->control_id = control_id;
        g_signal_connect(widget, "destroy", G_CALLBACK(sa_gui_on_widget_destroy), slot);
        return sa_handle_make(SA_HANDLE_GUI_WIDGET, slot->generation, i);
    }
    gtk_widget_destroy(widget);
    sa_gui_set_error("too many live widgets");
    return 0;
}
#endif

SaHandle sa_gui_window(const char* title, long long width, long long height) {
    sa_gui_clear_error();
#ifdef _WIN32
    if (!sa_gui_ensure_class()) return 0;
    wchar_t* title_w = sa_win_widen(title);
    if (!title_w) { sa_gui_set_error("invalid UTF-8 window title"); return 0; }
    for (size_t i = 0; i < SA_GUI_WINDOW_COUNT; i++) {
        SaGuiWindowSlot* slot = &sa_gui_windows[i];
        if (slot->hwnd) continue;
        RECT frame = {0, 0, (LONG)width, (LONG)height};
        AdjustWindowRect(&frame, WS_OVERLAPPEDWINDOW & ~(WS_THICKFRAME | WS_MAXIMIZEBOX), FALSE);
        HWND hwnd = CreateWindowW(L"SonAlgebraicWindow", title_w,
            WS_OVERLAPPEDWINDOW & ~(WS_THICKFRAME | WS_MAXIMIZEBOX),
            CW_USEDEFAULT, CW_USEDEFAULT, frame.right - frame.left, frame.bottom - frame.top,
            NULL, NULL, GetModuleHandleW(NULL), NULL);
        free(title_w);
        if (!hwnd) { sa_gui_set_error("CreateWindowW failed"); return 0; }
        if (++slot->generation == 0) slot->generation = 1;
        slot->hwnd = hwnd;
        sa_gui_live_windows++;
        ShowWindow(hwnd, SW_SHOW);
        UpdateWindow(hwnd);
        return sa_handle_make(SA_HANDLE_GUI_WINDOW, slot->generation, i);
    }
    free(title_w);
    sa_gui_set_error("too many live windows");
    return 0;
#elif defined(SA_ENABLE_GUI_GTK)
    if (!sa_gui_ensure_gtk()) return 0;
    for (size_t i = 0; i < SA_GUI_WINDOW_COUNT; i++) {
        SaGuiWindowSlot* slot = &sa_gui_windows[i];
        if (slot->window) continue;
        GtkWidget* created = gtk_window_new(GTK_WINDOW_TOPLEVEL);
        gtk_window_set_title(GTK_WINDOW(created), title ? title : "");
        gtk_window_set_default_size(GTK_WINDOW(created), (gint)width, (gint)height);
        gtk_window_set_resizable(GTK_WINDOW(created), FALSE);
        GtkWidget* fixed = gtk_fixed_new();
        gtk_container_add(GTK_CONTAINER(created), fixed);
        if (++slot->generation == 0) slot->generation = 1;
        slot->window = created;
        slot->fixed = fixed;
        g_signal_connect(created, "destroy", G_CALLBACK(sa_gui_on_window_destroy), slot);
        sa_gui_live_windows++;
        gtk_widget_show_all(created);
        return sa_handle_make(SA_HANDLE_GUI_WINDOW, slot->generation, i);
    }
    sa_gui_set_error("too many live windows");
    return 0;
#else
    (void)title; (void)width; (void)height;
    sa_gui_set_error("SYS.GUI is only available on Windows");
    return 0;
#endif
}

#ifdef _WIN32
SaHandle sa_gui_create_widget(SaHandle window, const wchar_t* wclass, DWORD style, long long control_id, const char* text, long long x, long long y, long long width, long long height) {
    HWND parent = sa_gui_window_hwnd(window);
    if (!parent) { sa_gui_set_error("invalid or closed WINDOW handle"); return 0; }
    wchar_t* text_w = sa_win_widen(text);
    if (!text_w) { sa_gui_set_error("invalid UTF-8 widget text"); return 0; }
    for (size_t i = 0; i < SA_GUI_WIDGET_COUNT; i++) {
        SaGuiWidgetSlot* slot = &sa_gui_widgets[i];
        if (slot->hwnd) continue;
        HWND hwnd = CreateWindowW(wclass, text_w, WS_CHILD | WS_VISIBLE | style,
            (int)x, (int)y, (int)width, (int)height,
            parent, (HMENU)(INT_PTR)control_id, GetModuleHandleW(NULL), NULL);
        free(text_w);
        if (!hwnd) { sa_gui_set_error("CreateWindowW failed for widget"); return 0; }
        sa_gui_apply_font(hwnd);
        if (++slot->generation == 0) slot->generation = 1;
        slot->hwnd = hwnd;
        slot->control_id = control_id;
        return sa_handle_make(SA_HANDLE_GUI_WIDGET, slot->generation, i);
    }
    sa_gui_set_error("too many live widgets");
    free(text_w);
    return 0;
}
#endif

SaHandle sa_gui_button(SaHandle window, long long control_id, const char* text, long long x, long long y, long long width, long long height) {
    sa_gui_clear_error();
#ifdef _WIN32
    if (control_id <= 0 || control_id > 65535) { sa_gui_set_error("BUTTON control id must be in 1..65535"); return 0; }
    return sa_gui_create_widget(window, L"BUTTON", BS_PUSHBUTTON, control_id, text, x, y, width, height);
#elif defined(SA_ENABLE_GUI_GTK)
    if (control_id <= 0 || control_id > 65535) { sa_gui_set_error("BUTTON control id must be in 1..65535"); return 0; }
    SaGuiWindowSlot* owner = sa_gui_window_slot(window);
    if (!owner) { sa_gui_set_error("invalid or closed WINDOW handle"); return 0; }
    GtkWidget* created = gtk_button_new_with_label(text ? text : "");
    g_signal_connect(created, "clicked", G_CALLBACK(sa_gui_on_button_clicked), (gpointer)(intptr_t)control_id);
    return sa_gui_register_widget(owner, created, control_id, x, y, width, height);
#else
    (void)window; (void)control_id; (void)text; (void)x; (void)y; (void)width; (void)height;
    sa_gui_set_error("SYS.GUI is only available on Windows");
    return 0;
#endif
}

SaHandle sa_gui_label(SaHandle window, const char* text, long long x, long long y, long long width, long long height) {
    sa_gui_clear_error();
#ifdef _WIN32
    return sa_gui_create_widget(window, L"STATIC", 0, 0, text, x, y, width, height);
#elif defined(SA_ENABLE_GUI_GTK)
    SaGuiWindowSlot* owner = sa_gui_window_slot(window);
    if (!owner) { sa_gui_set_error("invalid or closed WINDOW handle"); return 0; }
    GtkWidget* created = gtk_label_new(text ? text : "");
    /* GtkLabel 默认居中，Win32 STATIC 是左上对齐，行为对齐后 SA 程序跨平台观感一致 */
    gtk_widget_set_halign(created, GTK_ALIGN_START);
    gtk_widget_set_valign(created, GTK_ALIGN_START);
    return sa_gui_register_widget(owner, created, 0, x, y, width, height);
#else
    (void)window; (void)text; (void)x; (void)y; (void)width; (void)height;
    sa_gui_set_error("SYS.GUI is only available on Windows");
    return 0;
#endif
}

SaHandle sa_gui_textbox(SaHandle window, long long x, long long y, long long width, long long height) {
    sa_gui_clear_error();
#ifdef _WIN32
    return sa_gui_create_widget(window, L"EDIT", WS_BORDER | ES_AUTOHSCROLL, 0, "", x, y, width, height);
#elif defined(SA_ENABLE_GUI_GTK)
    SaGuiWindowSlot* owner = sa_gui_window_slot(window);
    if (!owner) { sa_gui_set_error("invalid or closed WINDOW handle"); return 0; }
    GtkWidget* created = gtk_entry_new();
    return sa_gui_register_widget(owner, created, 0, x, y, width, height);
#else
    (void)window; (void)x; (void)y; (void)width; (void)height;
    sa_gui_set_error("SYS.GUI is only available on Windows");
    return 0;
#endif
}

int sa_gui_set_text(SaHandle widget, const char* text) {
    sa_gui_clear_error();
#ifdef _WIN32
    HWND hwnd = sa_gui_widget_hwnd(widget);
    if (!hwnd) { sa_gui_set_error("invalid or closed WIDGET handle"); return 0; }
    wchar_t* text_w = sa_win_widen(text);
    if (!text_w) { sa_gui_set_error("invalid UTF-8 text"); return 0; }
    int ok = SetWindowTextW(hwnd, text_w);
    free(text_w);
    if (!ok) { sa_gui_set_error("SetWindowTextW failed"); return 0; }
    return 1;
#elif defined(SA_ENABLE_GUI_GTK)
    GtkWidget* target = sa_gui_widget_ptr(widget);
    if (!target) { sa_gui_set_error("invalid or closed WIDGET handle"); return 0; }
    if (GTK_IS_ENTRY(target)) gtk_entry_set_text(GTK_ENTRY(target), text ? text : "");
    else if (GTK_IS_LABEL(target)) gtk_label_set_text(GTK_LABEL(target), text ? text : "");
    else if (GTK_IS_BUTTON(target)) gtk_button_set_label(GTK_BUTTON(target), text ? text : "");
    else { sa_gui_set_error("unsupported widget type"); return 0; }
    return 1;
#else
    (void)widget; (void)text;
    sa_gui_set_error("SYS.GUI is only available on Windows");
    return 0;
#endif
}

char* sa_gui_get_text(SaHandle widget) {
    sa_gui_clear_error();
#ifdef _WIN32
    HWND hwnd = sa_gui_widget_hwnd(widget);
    if (!hwnd) { sa_gui_set_error("invalid or closed WIDGET handle"); return sa_strdup(""); }
    int length = GetWindowTextLengthW(hwnd);
    if (length <= 0) return sa_strdup("");
    wchar_t* text_w = (wchar_t*)malloc(((size_t)length + 1) * sizeof(wchar_t));
    if (!text_w) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
    GetWindowTextW(hwnd, text_w, length + 1);
    char* result = sa_win_narrow(text_w);
    free(text_w);
    if (!result) { sa_gui_set_error("widget text conversion failed"); return sa_strdup(""); }
    return result;
#elif defined(SA_ENABLE_GUI_GTK)
    GtkWidget* target = sa_gui_widget_ptr(widget);
    if (!target) { sa_gui_set_error("invalid or closed WIDGET handle"); return sa_strdup(""); }
    const char* text = NULL;
    if (GTK_IS_ENTRY(target)) text = gtk_entry_get_text(GTK_ENTRY(target));
    else if (GTK_IS_LABEL(target)) text = gtk_label_get_text(GTK_LABEL(target));
    else if (GTK_IS_BUTTON(target)) text = gtk_button_get_label(GTK_BUTTON(target));
    else { sa_gui_set_error("unsupported widget type"); return sa_strdup(""); }
    return sa_strdup(text);
#else
    (void)widget;
    sa_gui_set_error("SYS.GUI is only available on Windows");
    return sa_strdup("");
#endif
}

long long sa_gui_wait_event(void) {
    sa_gui_clear_error();
#ifdef _WIN32
    MSG msg;
    for (;;) {
        if (sa_gui_event_count > 0) return sa_gui_pop_event();
        if (sa_gui_live_windows == 0) return 0;
        BOOL result = GetMessageW(&msg, NULL, 0, 0);
        if (result <= 0) return 0;
        /* 让 TEXTBOX 里 Tab 键在控件间移动焦点 */
        HWND active = GetActiveWindow();
        if (active && IsDialogMessageW(active, &msg)) continue;
        TranslateMessage(&msg);
        DispatchMessageW(&msg);
    }
#elif defined(SA_ENABLE_GUI_GTK)
    if (!sa_gui_gtk_ready) return 0;
    for (;;) {
        if (sa_gui_event_count > 0) return sa_gui_pop_event();
        if (sa_gui_live_windows == 0) return 0;
        gtk_main_iteration();
    }
#else
    sa_gui_set_error("SYS.GUI is only available on Windows");
    return 0;
#endif
}

int sa_gui_close(SaHandle window) {
    sa_gui_clear_error();
#ifdef _WIN32
    size_t index = 0;
    uint32_t generation = 0;
    if (!sa_handle_parse(window, SA_HANDLE_GUI_WINDOW, SA_GUI_WINDOW_COUNT, &index, &generation)) { sa_gui_set_error("invalid or closed WINDOW handle"); return 0; }
    SaGuiWindowSlot* slot = &sa_gui_windows[index];
    if (!slot->hwnd || slot->generation != generation) { sa_gui_set_error("invalid or closed WINDOW handle"); return 0; }
    DestroyWindow(slot->hwnd);
    slot->hwnd = NULL;
    slot->generation++;
    return 1;
#elif defined(SA_ENABLE_GUI_GTK)
    SaGuiWindowSlot* slot = sa_gui_window_slot(window);
    if (!slot) { sa_gui_set_error("invalid or closed WINDOW handle"); return 0; }
    /* destroy 信号回调负责清槽位、减窗口计数 */
    gtk_widget_destroy(slot->window);
    return 1;
#else
    (void)window;
    sa_gui_set_error("SYS.GUI is only available on Windows");
    return 0;
#endif
}

SA_DEFINE_HANDLE_DROP(sa_gui_window_drop, sa_gui_window_drop_value, sa_gui_window_close_owned, sa_gui_close, sa_gui_last_error)

#if defined(_WIN32) || defined(SA_ENABLE_GUI_GTK)
SaGuiWidgetSlot* sa_gui_live_widget_slot(SaHandle handle) {
    size_t index = 0;
    uint32_t generation = 0;
    if (!sa_handle_parse(handle, SA_HANDLE_GUI_WIDGET, SA_GUI_WIDGET_COUNT, &index, &generation)) return NULL;
    SaGuiWidgetSlot* slot = &sa_gui_widgets[index];
#ifdef _WIN32
    return slot->hwnd && slot->generation == generation ? slot : NULL;
#else
    return slot->widget && slot->generation == generation ? slot : NULL;
#endif
}
#endif

/* 回调挂在控件槽位上，控件销毁时随槽位一起 release；传 NULL 就是摘掉回调。 */
int sa_gui_on_click(SaHandle widget, SaCallable* handler) {
    sa_gui_clear_error();
#if defined(_WIN32) || defined(SA_ENABLE_GUI_GTK)
    SaGuiWidgetSlot* slot = sa_gui_live_widget_slot(widget);
    if (!slot) { sa_gui_set_error("invalid or closed WIDGET handle"); return 0; }
    if (slot->control_id <= 0) { sa_gui_set_error("ON_CLICK only applies to BUTTON widgets"); return 0; }
    sa_callable_set(&slot->on_click, handler);
    return 1;
#else
    (void)widget; (void)handler;
    sa_gui_set_error("SYS.GUI is only available on Windows");
    return 0;
#endif
}

/* 回调不在 WndProc / GTK 信号处理函数里直接调，而是等事件进队列、从这里的栈帧派发：
   SA 的异常靠 longjmp 往外跳，跳过 DispatchMessage 或 GTK 主循环的帧是未定义行为，
   从 RUN 自己的帧跳出去就只是跳过一个普通 C 函数。 */
int sa_gui_run(void) {
#if defined(_WIN32) || defined(SA_ENABLE_GUI_GTK)
    long long id;
    while ((id = sa_gui_wait_event()) != 0) {
        for (size_t i = 0; i < SA_GUI_WIDGET_COUNT; i++) {
            SaGuiWidgetSlot* slot = &sa_gui_widgets[i];
            if (!slot->on_click || slot->control_id != id) continue;
            /* 回调可能关窗并释放槽位，派发期间必须独立保活。handler 在 setjmp 前保存且
               此后不改写，longjmp 后仍有效；清理时不能再从可能已被复用的槽位取引用。 */
            SaCallable* handler = sa_callable_retain(slot->on_click);
            sa_try_push_env();
            if (SA_SETJMP(sa_try_stack[sa_try_top - 1].env) != 0) {
                sa_try_pop();
                sa_callable_release(handler);
                /* 先退清理帧再原样重抛，保留错误信息且避免跳回自己的落地垫。 */
                sa_throw_dispatch();
            }
            ((void (*)(long long))sa_callable_fn(handler, 0, "SYS.GUI.RUN"))(id);
            sa_try_pop();
            sa_callable_release(handler);
        }
    }
    return 1;
#else
    sa_gui_set_error("SYS.GUI is only available on Windows");
    return 0;
#endif
}
#endif

#ifdef SA_ENABLE_DRAW
#include <float.h>
#define SDL_MAIN_HANDLED
#include <SDL3/SDL.h>
#include <SDL3/SDL_main.h>
#if !SDL_VERSION_ATLEAST(3, 4, 0)
#error SYS.DRAW requires SDL 3.4 or later
#endif

#define SA_DRAW_WINDOW_COUNT 32
#define SA_DRAW_TEXTURE_COUNT 256

typedef struct {
    SDL_Window* window;
    SDL_Renderer* renderer;
    SDL_WindowID id;
    uint32_t generation;
} SaDrawWindow;

typedef struct {
    SDL_Texture* texture;
    SaDrawWindow* owner;
    int width;
    int height;
    uint32_t generation;
} SaDrawTexture;

typedef struct {
    SDL_WindowID window_id;
    double x;
    double y;
    long long button;
    SDL_Keycode key;
    int repeat;
    char* text;
} SaDrawEvent;

static SaDrawWindow sa_draw_windows[SA_DRAW_WINDOW_COUNT];
static SaDrawTexture sa_draw_textures[SA_DRAW_TEXTURE_COUNT];
static SaDrawEvent sa_draw_event;
static int sa_draw_initialized;
static char sa_draw_error[512];

static int sa_draw_fail(const char* message) {
    snprintf(sa_draw_error, sizeof(sa_draw_error), "%s", message);
    return 0;
}

static int sa_draw_status(int success) {
    return success ? 1 : sa_draw_fail(SDL_GetError());
}

char* sa_draw_last_error(void) {
    return sa_strdup(sa_draw_error);
}

static SaDrawWindow* sa_draw_get_window(SaHandle handle) {
    sa_draw_error[0] = '\0';
    size_t index;
    uint32_t generation;
    if (sa_handle_parse(handle, SA_HANDLE_DRAW_WINDOW, SA_DRAW_WINDOW_COUNT, &index, &generation)) {
        SaDrawWindow* slot = &sa_draw_windows[index];
        if (slot->window && slot->generation == generation) return slot;
    }
    sa_draw_fail("invalid or closed DRAW_WINDOW handle");
    return NULL;
}

static SaDrawTexture* sa_draw_get_texture(SaHandle handle) {
    sa_draw_error[0] = '\0';
    size_t index;
    uint32_t generation;
    if (sa_handle_parse(handle, SA_HANDLE_DRAW_TEXTURE, SA_DRAW_TEXTURE_COUNT, &index, &generation)) {
        SaDrawTexture* slot = &sa_draw_textures[index];
        if (slot->texture && slot->generation == generation) return slot;
    }
    sa_draw_fail("invalid or closed DRAW_TEXTURE handle");
    return NULL;
}

static void sa_draw_destroy_texture(SaDrawTexture* slot) {
    SDL_DestroyTexture(slot->texture);
    slot->texture = NULL;
    slot->owner = NULL;
}

static void sa_draw_destroy_window(SaDrawWindow* slot) {
    for (size_t i = 0; i < SA_DRAW_TEXTURE_COUNT; ++i) {
        if (sa_draw_textures[i].owner == slot) sa_draw_destroy_texture(&sa_draw_textures[i]);
    }
    SDL_DestroyRenderer(slot->renderer);
    SDL_DestroyWindow(slot->window);
    slot->renderer = NULL;
    slot->window = NULL;
}

static void sa_draw_shutdown(void) {
    for (size_t i = 0; i < SA_DRAW_WINDOW_COUNT; ++i) {
        if (sa_draw_windows[i].window) sa_draw_destroy_window(&sa_draw_windows[i]);
    }
    free(sa_draw_event.text);
    SDL_QuitSubSystem(SDL_INIT_VIDEO);
}

static int sa_draw_positive_size(long long width, long long height) {
    return width > 0 && width <= INT_MAX && height > 0 && height <= INT_MAX;
}

SaHandle sa_draw_window(const char* title, long long width, long long height) {
    sa_draw_error[0] = '\0';
    if (!sa_draw_positive_size(width, height)) return sa_draw_fail("invalid window dimensions");
    for (size_t i = 0; i < SA_DRAW_WINDOW_COUNT; ++i) {
        SaDrawWindow* slot = &sa_draw_windows[i];
        if (slot->window) continue;
        if (!sa_draw_initialized) {
            SDL_SetMainReady();
            if (!SDL_InitSubSystem(SDL_INIT_VIDEO)) return sa_draw_status(0);
            atexit(sa_draw_shutdown);
            sa_draw_initialized = 1;
        }
        SDL_Window* window;
        SDL_Renderer* renderer;
        if (!SDL_CreateWindowAndRenderer(title ? title : "", (int)width, (int)height,
                SDL_WINDOW_RESIZABLE | SDL_WINDOW_HIGH_PIXEL_DENSITY, &window, &renderer)) {
            return sa_draw_status(0);
        }
        if (!SDL_SetRenderDrawBlendMode(renderer, SDL_BLENDMODE_BLEND)) {
            sa_draw_status(0);
            SDL_DestroyRenderer(renderer);
            SDL_DestroyWindow(window);
            return 0;
        }
        slot->window = window;
        slot->renderer = renderer;
        slot->id = SDL_GetWindowID(window);
        if (++slot->generation == 0) slot->generation = 1;
        return sa_handle_make(SA_HANDLE_DRAW_WINDOW, slot->generation, i);
    }
    return sa_draw_fail("too many open drawing windows");
}

int sa_draw_close(SaHandle window) {
    SaDrawWindow* slot = sa_draw_get_window(window);
    if (!slot) return 0;
    sa_draw_destroy_window(slot);
    return 1;
}

int sa_draw_close_texture(SaHandle texture) {
    SaDrawTexture* slot = sa_draw_get_texture(texture);
    if (!slot) return 0;
    sa_draw_destroy_texture(slot);
    return 1;
}

SA_DEFINE_HANDLE_DROP(sa_draw_window_drop, sa_draw_window_drop_value, sa_draw_window_close_owned, sa_draw_close, sa_draw_error)
SA_DEFINE_HANDLE_DROP(sa_draw_texture_drop, sa_draw_texture_drop_value, sa_draw_texture_close_owned, sa_draw_close_texture, sa_draw_error)

long long sa_draw_window_id(SaHandle window) {
    SaDrawWindow* slot = sa_draw_get_window(window);
    return slot ? (long long)slot->id : -1;
}

int sa_draw_set_title(SaHandle window, const char* title) {
    SaDrawWindow* slot = sa_draw_get_window(window);
    return slot && sa_draw_status(SDL_SetWindowTitle(slot->window, title ? title : ""));
}

int sa_draw_set_fullscreen(SaHandle window, int enabled) {
    SaDrawWindow* slot = sa_draw_get_window(window);
    return slot && sa_draw_status(SDL_SetWindowFullscreen(slot->window, enabled != 0));
}

int sa_draw_set_logical_size(SaHandle window, long long width, long long height) {
    SaDrawWindow* slot = sa_draw_get_window(window);
    if (!slot) return 0;
    if (width == 0 && height == 0) {
        return sa_draw_status(SDL_SetRenderLogicalPresentation(slot->renderer, 0, 0, SDL_LOGICAL_PRESENTATION_DISABLED));
    }
    if (!sa_draw_positive_size(width, height)) return sa_draw_fail("invalid logical drawing dimensions");
    return sa_draw_status(SDL_SetRenderLogicalPresentation(slot->renderer, (int)width, (int)height, SDL_LOGICAL_PRESENTATION_LETTERBOX));
}

int sa_draw_set_vsync(SaHandle window, int enabled) {
    SaDrawWindow* slot = sa_draw_get_window(window);
    return slot && sa_draw_status(SDL_SetRenderVSync(slot->renderer, enabled != 0));
}

static long long sa_draw_output_dimension(SaHandle window, int horizontal) {
    SaDrawWindow* slot = sa_draw_get_window(window);
    if (!slot) return -1;
    int width, height;
    if (!sa_draw_status(SDL_GetRenderOutputSize(slot->renderer, &width, &height))) return -1;
    return horizontal ? width : height;
}

long long sa_draw_output_width(SaHandle window) { return sa_draw_output_dimension(window, 1); }
long long sa_draw_output_height(SaHandle window) { return sa_draw_output_dimension(window, 0); }

static uint32_t sa_draw_channel(long long value) {
    return value < 0 ? 0 : value > 255 ? 255 : (uint32_t)value;
}

long long sa_draw_rgba(long long red, long long green, long long blue, long long alpha) {
    return (sa_draw_channel(red) << 24) | (sa_draw_channel(green) << 16)
         | (sa_draw_channel(blue) << 8) | sa_draw_channel(alpha);
}

static int sa_draw_color(SDL_Renderer* renderer, long long color) {
    uint32_t rgba = (uint32_t)color;
    return sa_draw_status(SDL_SetRenderDrawColor(renderer, (Uint8)(rgba >> 24), (Uint8)(rgba >> 16),
                                                (Uint8)(rgba >> 8), (Uint8)rgba));
}

static SDL_FColor sa_draw_vertex_color(long long color) {
    uint32_t rgba = (uint32_t)color;
    return (SDL_FColor){(Uint8)(rgba >> 24) / 255.0f, (Uint8)(rgba >> 16) / 255.0f,
                        (Uint8)(rgba >> 8) / 255.0f, (Uint8)rgba / 255.0f};
}

static int sa_draw_point_valid(double x, double y) {
    /* Leave room for integer raster arithmetic and for rounding to float. */
    const double limit = INT_MAX / 2;
    return x >= -limit && x <= limit && y >= -limit && y <= limit;
}

static int sa_draw_rectangle(SDL_FRect* rect, double x, double y, double width, double height) {
    if (!(width >= FLT_MIN && height >= FLT_MIN)
            || !sa_draw_point_valid(x, y) || !sa_draw_point_valid(x + width, y + height)) {
        return sa_draw_fail("invalid drawing rectangle");
    }
    *rect = (SDL_FRect){(float)x, (float)y, (float)width, (float)height};
    return 1;
}

int sa_draw_clear(SaHandle window, long long color) {
    SaDrawWindow* slot = sa_draw_get_window(window);
    return slot && sa_draw_color(slot->renderer, color) && sa_draw_status(SDL_RenderClear(slot->renderer));
}

int sa_draw_present(SaHandle window) {
    SaDrawWindow* slot = sa_draw_get_window(window);
    return slot && sa_draw_status(SDL_RenderPresent(slot->renderer));
}

int sa_draw_line(SaHandle window, double x1, double y1, double x2, double y2, long long color) {
    SaDrawWindow* slot = sa_draw_get_window(window);
    if (!slot) return 0;
    if (!sa_draw_point_valid(x1, y1) || !sa_draw_point_valid(x2, y2)) return sa_draw_fail("invalid line coordinates");
    return sa_draw_color(slot->renderer, color)
        && sa_draw_status(SDL_RenderLine(slot->renderer, (float)x1, (float)y1, (float)x2, (float)y2));
}

static int sa_draw_rectangle_shape(SaHandle window, double x, double y, double width, double height, long long color, int fill) {
    SaDrawWindow* slot = sa_draw_get_window(window);
    SDL_FRect rect;
    if (!slot || !sa_draw_rectangle(&rect, x, y, width, height) || !sa_draw_color(slot->renderer, color)) return 0;
    return sa_draw_status(fill ? SDL_RenderFillRect(slot->renderer, &rect) : SDL_RenderRect(slot->renderer, &rect));
}

int sa_draw_rect(SaHandle window, double x, double y, double width, double height, long long color) {
    return sa_draw_rectangle_shape(window, x, y, width, height, color, 0);
}

int sa_draw_fill_rect(SaHandle window, double x, double y, double width, double height, long long color) {
    return sa_draw_rectangle_shape(window, x, y, width, height, color, 1);
}

int sa_draw_fill_triangle(SaHandle window, double x1, double y1, double x2, double y2, double x3, double y3, long long color) {
    SaDrawWindow* slot = sa_draw_get_window(window);
    if (!slot) return 0;
    if (!sa_draw_point_valid(x1, y1) || !sa_draw_point_valid(x2, y2) || !sa_draw_point_valid(x3, y3)) {
        return sa_draw_fail("invalid triangle coordinates");
    }
    SDL_FColor fill = sa_draw_vertex_color(color);
    SDL_Vertex vertices[] = {
        {{(float)x1, (float)y1}, fill, {0, 0}},
        {{(float)x2, (float)y2}, fill, {0, 0}},
        {{(float)x3, (float)y3}, fill, {0, 0}},
    };
    return sa_draw_status(SDL_RenderGeometry(slot->renderer, NULL, vertices, 3, NULL, 0));
}

int sa_draw_fill_circle(SaHandle window, double x, double y, double radius, long long color) {
    SaDrawWindow* slot = sa_draw_get_window(window);
    if (!slot) return 0;
    if (!(radius >= FLT_MIN) || !sa_draw_point_valid(x - radius, y - radius) || !sa_draw_point_valid(x + radius, y + radius)) {
        return sa_draw_fail("invalid circle coordinates or radius");
    }
    enum { SEGMENTS = 64 };
    SDL_Vertex vertices[SEGMENTS + 1];
    int indices[SEGMENTS * 3];
    SDL_FColor fill = sa_draw_vertex_color(color);
    vertices[0] = (SDL_Vertex){{(float)x, (float)y}, fill, {0, 0}};
    for (int i = 0; i < SEGMENTS; ++i) {
        double angle = i * (6.283185307179586 / SEGMENTS);
        vertices[i + 1] = (SDL_Vertex){{(float)(x + radius * cos(angle)), (float)(y + radius * sin(angle))}, fill, {0, 0}};
        indices[3 * i] = 0;
        indices[3 * i + 1] = i + 1;
        indices[3 * i + 2] = ((i + 1) % SEGMENTS) + 1;
    }
    return sa_draw_status(SDL_RenderGeometry(slot->renderer, NULL, vertices, SEGMENTS + 1, indices, SEGMENTS * 3));
}

int sa_draw_set_clip(SaHandle window, long long x, long long y, long long width, long long height) {
    SaDrawWindow* slot = sa_draw_get_window(window);
    if (!slot) return 0;
    if (!sa_draw_positive_size(width, height) || x < INT_MIN || x > INT_MAX - width || y < INT_MIN || y > INT_MAX - height) {
        return sa_draw_fail("invalid clipping rectangle");
    }
    SDL_Rect rect = {(int)x, (int)y, (int)width, (int)height};
    return sa_draw_status(SDL_SetRenderClipRect(slot->renderer, &rect));
}

int sa_draw_reset_clip(SaHandle window) {
    SaDrawWindow* slot = sa_draw_get_window(window);
    return slot && sa_draw_status(SDL_SetRenderClipRect(slot->renderer, NULL));
}

SaHandle sa_draw_load_texture(SaHandle window, const char* path) {
    SaDrawWindow* owner = sa_draw_get_window(window);
    if (!owner) return 0;
    for (size_t i = 0; i < SA_DRAW_TEXTURE_COUNT; ++i) {
        SaDrawTexture* slot = &sa_draw_textures[i];
        if (slot->texture) continue;
        SDL_Surface* pixels = SDL_LoadSurface(path);
        if (!pixels) return sa_draw_status(0);
        int width = pixels->w;
        int height = pixels->h;
        SDL_Texture* texture = SDL_CreateTextureFromSurface(owner->renderer, pixels);
        if (!texture) sa_draw_status(0);
        SDL_DestroySurface(pixels);
        if (!texture) return 0;
        slot->texture = texture;
        slot->owner = owner;
        slot->width = width;
        slot->height = height;
        if (++slot->generation == 0) slot->generation = 1;
        return sa_handle_make(SA_HANDLE_DRAW_TEXTURE, slot->generation, i);
    }
    return sa_draw_fail("too many open drawing textures");
}

long long sa_draw_texture_width(SaHandle texture) {
    SaDrawTexture* slot = sa_draw_get_texture(texture);
    return slot ? slot->width : -1;
}

long long sa_draw_texture_height(SaHandle texture) {
    SaDrawTexture* slot = sa_draw_get_texture(texture);
    return slot ? slot->height : -1;
}

static int sa_draw_blit_texture(SaHandle window, SaHandle texture, const double* source,
                               double x, double y, double width, double height, double angle) {
    SaDrawWindow* target = sa_draw_get_window(window);
    if (!target) return 0;
    SaDrawTexture* image = sa_draw_get_texture(texture);
    if (!image) return 0;
    if (image->owner != target) return sa_draw_fail("texture belongs to a different drawing window");
    if (!isfinite(angle)) return sa_draw_fail("invalid texture rotation");
    SDL_FRect output;
    if (!sa_draw_rectangle(&output, x, y, width, height)) return 0;
    SDL_FRect crop;
    if (source && (!sa_draw_rectangle(&crop, source[0], source[1], source[2], source[3])
            || source[0] < 0 || source[1] < 0 || source[0] + source[2] > image->width || source[1] + source[3] > image->height)) {
        return sa_draw_fail("texture source rectangle is outside the image");
    }
    return sa_draw_status(SDL_RenderTextureRotated(target->renderer, image->texture, source ? &crop : NULL,
                                                  &output, fmod(angle, 360.0), NULL, SDL_FLIP_NONE));
}

int sa_draw_blit(SaHandle window, SaHandle texture, double x, double y, double width, double height, double angle) {
    return sa_draw_blit_texture(window, texture, NULL, x, y, width, height, angle);
}

int sa_draw_blit_region(SaHandle window, SaHandle texture, double sx, double sy, double sw, double sh,
                        double x, double y, double width, double height, double angle) {
    double source[] = {sx, sy, sw, sh};
    return sa_draw_blit_texture(window, texture, source, x, y, width, height, angle);
}

enum {
    SA_DRAW_EVENT_QUIT = 1,
    SA_DRAW_EVENT_CLOSE = 2,
    SA_DRAW_EVENT_RESIZE = 3,
    SA_DRAW_EVENT_REDRAW = 4,
    SA_DRAW_EVENT_KEY_DOWN = 5,
    SA_DRAW_EVENT_KEY_UP = 6,
    SA_DRAW_EVENT_MOUSE_MOVE = 7,
    SA_DRAW_EVENT_MOUSE_DOWN = 8,
    SA_DRAW_EVENT_MOUSE_UP = 9,
    SA_DRAW_EVENT_MOUSE_WHEEL = 10,
    SA_DRAW_EVENT_TEXT_INPUT = 11,
};

static SaDrawWindow* sa_draw_find_window(SDL_WindowID id) {
    for (size_t i = 0; i < SA_DRAW_WINDOW_COUNT; ++i) {
        SaDrawWindow* slot = &sa_draw_windows[i];
        if (slot->window && slot->id == id) return slot;
    }
    return NULL;
}

static int sa_draw_translate_event(const SDL_Event* event) {
    SaDrawEvent data = {0};
    int type;
    switch (event->type) {
        case SDL_EVENT_QUIT:
            return SA_DRAW_EVENT_QUIT;
        case SDL_EVENT_WINDOW_CLOSE_REQUESTED:
            type = SA_DRAW_EVENT_CLOSE;
            data.window_id = event->window.windowID;
            break;
        case SDL_EVENT_WINDOW_PIXEL_SIZE_CHANGED:
            type = SA_DRAW_EVENT_RESIZE;
            data.window_id = event->window.windowID;
            data.x = event->window.data1;
            data.y = event->window.data2;
            break;
        case SDL_EVENT_WINDOW_EXPOSED:
            type = SA_DRAW_EVENT_REDRAW;
            data.window_id = event->window.windowID;
            break;
        case SDL_EVENT_KEY_DOWN:
        case SDL_EVENT_KEY_UP:
            type = event->type == SDL_EVENT_KEY_DOWN ? SA_DRAW_EVENT_KEY_DOWN : SA_DRAW_EVENT_KEY_UP;
            data.window_id = event->key.windowID;
            data.key = event->key.key;
            data.repeat = event->key.repeat;
            break;
        case SDL_EVENT_MOUSE_MOTION:
            type = SA_DRAW_EVENT_MOUSE_MOVE;
            data.window_id = event->motion.windowID;
            data.x = event->motion.x;
            data.y = event->motion.y;
            break;
        case SDL_EVENT_MOUSE_BUTTON_DOWN:
        case SDL_EVENT_MOUSE_BUTTON_UP:
            type = event->type == SDL_EVENT_MOUSE_BUTTON_DOWN ? SA_DRAW_EVENT_MOUSE_DOWN : SA_DRAW_EVENT_MOUSE_UP;
            data.window_id = event->button.windowID;
            data.button = event->button.button;
            data.x = event->button.x;
            data.y = event->button.y;
            break;
        case SDL_EVENT_MOUSE_WHEEL: {
            type = SA_DRAW_EVENT_MOUSE_WHEEL;
            data.window_id = event->wheel.windowID;
            int direction = event->wheel.direction == SDL_MOUSEWHEEL_FLIPPED ? -1 : 1;
            data.x = event->wheel.x * direction;
            data.y = event->wheel.y * direction;
            break;
        }
        case SDL_EVENT_TEXT_INPUT:
            type = SA_DRAW_EVENT_TEXT_INPUT;
            data.window_id = event->text.windowID;
            break;
        default:
            return 0;
    }
    SaDrawWindow* slot = sa_draw_find_window(data.window_id);
    if (!slot) return 0;
    if (type >= SA_DRAW_EVENT_MOUSE_MOVE && type <= SA_DRAW_EVENT_MOUSE_UP) {
        float x, y;
        if (!SDL_RenderCoordinatesFromWindow(slot->renderer, (float)data.x, (float)data.y, &x, &y)) {
            sa_draw_status(0);
            return -1;
        }
        data.x = x;
        data.y = y;
    }
    if (type == SA_DRAW_EVENT_TEXT_INPUT) data.text = sa_strdup(event->text.text);
    sa_draw_event = data;
    return type;
}

long long sa_draw_wait_event(long long timeout_ms) {
    sa_draw_error[0] = '\0';
    free(sa_draw_event.text);
    sa_draw_event = (SaDrawEvent){0};
    if (timeout_ms < -1 || timeout_ms > INT_MAX) {
        sa_draw_fail("invalid drawing event timeout");
        return -1;
    }
    size_t n = 0;
    while (n < SA_DRAW_WINDOW_COUNT && !sa_draw_windows[n].window) ++n;
    if (n == SA_DRAW_WINDOW_COUNT) return 0;

    Uint64 start = SDL_GetTicks();
    int remaining = (int)timeout_ms;
    for (;;) {
        SDL_Event event;
        if (timeout_ms < 0) {
            if (!SDL_WaitEvent(&event)) {
                sa_draw_status(0);
                return -1;
            }
        } else if (!SDL_WaitEventTimeout(&event, remaining)) {
            return 0;
        }
        int type = sa_draw_translate_event(&event);
        if (type != 0) return type;
        if (timeout_ms > 0) {
            Uint64 elapsed = SDL_GetTicks() - start;
            if (elapsed >= (Uint64)timeout_ms) return 0;
            remaining = (int)(timeout_ms - (long long)elapsed);
        }
    }
}

long long sa_draw_poll_event(void) { return sa_draw_wait_event(0); }
long long sa_draw_event_window_id(void) { return sa_draw_event.window_id; }
double sa_draw_event_x(void) { return sa_draw_event.x; }
double sa_draw_event_y(void) { return sa_draw_event.y; }
long long sa_draw_event_button(void) { return sa_draw_event.button; }
int sa_draw_event_repeat(void) { return sa_draw_event.repeat; }
char* sa_draw_event_key(void) { return sa_strdup(sa_draw_event.key ? SDL_GetKeyName(sa_draw_event.key) : ""); }
char* sa_draw_event_text(void) { return sa_strdup(sa_draw_event.text); }

int sa_draw_text_input(SaHandle window, int enabled) {
    SaDrawWindow* slot = sa_draw_get_window(window);
    return slot && sa_draw_status(enabled ? SDL_StartTextInput(slot->window) : SDL_StopTextInput(slot->window));
}

#endif /* SA_ENABLE_DRAW */

void sa_print_string(const char* value) {
    printf("%s\n", value ? value : "");
}

void sa_print_long(long long value) {
    printf("%lld\n", value);
}

void sa_print_double(double value) {
    printf("%.15g\n", value);
}

/* 旧静态库中的 INPUT 会链接这个定长缓冲区入口。 */
void sa_read_line(char* buffer, size_t size) {
    if (!fgets(buffer, (int)size, stdin)) {
        buffer[0] = '\0';
        return;
    }
    size_t len = strlen(buffer);
    while (len > 0 && (buffer[len - 1] == '\n' || buffer[len - 1] == '\r')) {
        buffer[--len] = '\0';
    }
}

char* sa_input_line(const char* prompt) {
    fputs(prompt ? prompt : "", stdout);
    fflush(stdout);

    size_t capacity = 128;
    size_t length = 0;
    char* line = (char*)malloc(capacity);
    if (!line) goto out_of_memory;

    int byte;
    while ((byte = fgetc(stdin)) != EOF && byte != '\n') {
        if (length + 1 == capacity) {
            if (capacity > SIZE_MAX / 2) goto out_of_memory;
            capacity *= 2;
            char* grown = (char*)realloc(line, capacity);
            if (!grown) goto out_of_memory;
            line = grown;
        }
        line[length++] = (char)byte;
    }
    if (ferror(stdin)) length = 0;
    while (length > 0 && line[length - 1] == '\r') length--;
    line[length] = '\0';
    return line;

out_of_memory:
    free(line);
    fputs("SonAlgebraic runtime: out of memory\n", stderr);
    exit(1);
}

long long sa_input_long(const char* text) {
    char* end;
    errno = 0;
    long long integer = strtoll(text, &end, 10);
    if (end != text && end[strspn(end, " \t\n\r\v\f")] == '\0') {
        return errno == ERANGE ? 0 : integer;
    }
    /* 其它数值写法沿用 NUMBER；先检查范围，再向零截断。 */
    double number = sa_number(text);
    return number >= (double)LLONG_MIN && number < -(double)LLONG_MIN ? (long long)number : 0;
}

void sa_cls(void) {
#ifdef _WIN32
    system("cls");
#else
    system("clear");
#endif
}

void sa_setup_console(void) {
#ifdef _WIN32
    SetConsoleOutputCP(CP_UTF8);
    SetConsoleCP(CP_UTF8);
#endif
}

/* ============================ 协程 / 异步运行时 ============================
 * ASYNC SUB 编译成「无栈状态机」：一个协程帧（存状态号 + 跨 AWAIT 存活的局部）加一个
 * resume 函数（顶部 switch 跳回上次挂起点，照抄 GOSUB 的返回地址派发）。单线程事件
 * 循环轮转就绪队列——没有线程、没有栈切换，纯可移植 C。整块只在源码出现 ASYNC SUB
 * 时注入（SA_ENABLE_ASYNC 由编译器按 AST 事实自动开，用户不写 USE）。 */
#ifdef SA_ENABLE_ASYNC

/* 异步 I/O 依赖 SYS.NET 的 socket 层。纯计算协程（源码有 ASYNC SUB 但没 USE SYS.NET）
 * 也要能编过这套结构体，所以 socket fd 类型走一个别名：NET 在场时就是真 SaSocket，
 * 不在场时退化成 int 占位——占位从不被赋值（没有 net async 调用），只为让结构体成立。 */
#ifdef SA_ENABLE_NET
typedef SaSocket SaNetSocket;
#else
typedef int SaNetSocket;
#endif

/* 所有协程帧的公共头，放在具体帧结构体的第一个成员——C 保证首成员地址等于结构体
 * 地址，于是 SaCoroBase* 与帧指针可安全互转。调度器只认 SaCoroBase*，靠 resume 函数
 * 指针回调具体协程体，运行时因此不必前向声明每个用户协程，解开了「运行时定义在前、
 * 用户协程在后」的顺序死结。 */
#ifndef SA_COROBASE_DEFINED
#define SA_COROBASE_DEFINED
typedef struct SaCoroBase {
    int state;                            /* 0=未启动，-1=已终结，k>0=第 k 个挂起点 */
    void (*resume)(struct SaCoroBase*);   /* 指向 codegen 生成的 sa_coro_<sub>_resume */
    void (*cleanup)(struct SaCoroBase*);  /* 挂起中被回收时释放帧内 strdup 的参数/局部 */
    SaHandle self;                        /* 自己的 promise 句柄 */
    SaHandle awaited;                     /* 当前 AWAIT 的子 promise */
} SaCoroBase;
#endif

enum {
    SA_PROMISE_PENDING = 0,
    SA_PROMISE_FULFILLED = 1,
    SA_PROMISE_REJECTED = 2,
    SA_PROMISE_CONSUMED = 3    /* 结果已被取走。single-consumer：再取即 runtime error */
};

#define SA_ASYNC_SLOT_COUNT 256

typedef struct {
    int live;
    uint32_t generation;
    int status;
    /* 析构器使用指针 ABI；取走结果时摘除，未取走就释放时按实际拥有类型销毁。 */
    void (*result_drop)(void*);
    union {
        double d;
        long long i;
        char* s;
        SaHandle h;
    } result;
    SaError error;            /* 保留原错误；消息由槽位独占 */
    SaCoroBase* coro;         /* 关联协程帧；纯值 promise 为 NULL */
    SaHandle waiter;          /* 等它完成的协程（single-waiter，是 single-consumer 的推论）*/
    /* I/O promise 专用：这类 promise 的 coro 为 NULL，不靠 resume 推进，而是登记一个
     * fd 交给事件循环 poll，就绪后由循环执行真正的非阻塞 syscall 再 fulfill。字段仅在
     * io_op != 0 时有效。io_fd 用 SaNetSocket——它在 NET 未启用时退化成 int 占位，
     * 保证纯计算协程（无 SYS.NET）也能编译这个结构体。 */
    int io_op;                /* 0=非 I/O，1=accept，2=recv，3=send */
    SaNetSocket io_fd;        /* 要 poll 的 socket；accept 是监听 fd，recv/send 是流 fd */
    SaHandle io_stream;       /* recv/send 的 NET_STREAM 句柄（syscall 时用它取最新 slot）*/
    long long io_arg;         /* recv 的 max_bytes */
    char* io_data;            /* send 待发数据（move 进来，slot 负责 free）*/
    size_t io_sent;           /* send 已发字节，支持 poll 多轮续传 */
    size_t io_len;            /* send 数据总长 */
} SaAsyncSlot;

SaAsyncSlot sa_async_slots[SA_ASYNC_SLOT_COUNT];
int sa_async_cleanup_registered = 0;

/* 回收一个未完成 I/O promise 时的游离 fd 处理钩子。真身在 NET 块里（只有 CONNECT 的 fd
 * 尚未归属任何 stream 句柄，取消/丢弃时必须关掉），NET 未启用时是空操作。dispose 在无
 * 条件区、abandon 定义在 NET 块之后，故这里前向声明。 */
void sa_net_io_abandon(SaAsyncSlot* slot);
void sa_promise_release(SaHandle promise);

/* 就绪队列：可立即 resume 的协程句柄。环形缓冲，容量与槽位数相同——每个协程同一时刻
 * 至多入队一次（挂起时不在队列里），故绝不溢出。 */
SaHandle sa_ready_queue[SA_ASYNC_SLOT_COUNT];
int sa_ready_head = 0;
int sa_ready_tail = 0;

SaAsyncSlot* sa_async_slot(SaHandle handle) {
    size_t index = 0;
    uint32_t generation = 0;
    if (!sa_handle_parse(handle, SA_HANDLE_PROMISE, SA_ASYNC_SLOT_COUNT, &index, &generation)) return NULL;
    SaAsyncSlot* slot = &sa_async_slots[index];
    return slot->live && slot->generation == generation ? slot : NULL;
}

/* 释放槽位持有的资源。已 CONSUMED 的字符串结果所有权已交出，这里不能再碰。 */
void sa_async_slot_dispose(SaAsyncSlot* slot) {
    if (slot->result_drop && slot->status == SA_PROMISE_FULFILLED) slot->result_drop(&slot->result);
    sa_error_clear(&slot->error);
    free(slot->io_data);
    sa_net_io_abandon(slot);   /* CONNECT 的游离 fd 在这里关掉；其他 op 的 fd 归句柄所有，不碰 */
    if (slot->coro) {
        /* 终结路径已摘下帧；这里只处理取消或退出时仍存活的帧。 */
        if (slot->coro->cleanup) slot->coro->cleanup(slot->coro);
        free(slot->coro);
        slot->coro = NULL;
    }
    slot->live = 0;
    slot->status = SA_PROMISE_PENDING;
    slot->result_drop = NULL;
    slot->result.s = NULL;
    slot->error = (SaError){0};
    slot->waiter = 0;
    slot->io_op = 0;
    slot->io_data = NULL;
}

void sa_async_close_all(void) {
    for (size_t i = 0; i < SA_ASYNC_SLOT_COUNT; i++) {
        if (sa_async_slots[i].live) sa_async_slot_dispose(&sa_async_slots[i]);
        sa_async_slots[i].generation++;
    }
}

/* 分配 promise 槽位。coro 为关联协程帧（codegen 已 malloc）；纯值 promise 传 NULL。 */
SaHandle sa_promise_alloc(SaCoroBase* coro) {
    for (size_t i = 0; i < SA_ASYNC_SLOT_COUNT; i++) {
        SaAsyncSlot* slot = &sa_async_slots[i];
        if (slot->live) continue;
        if (++slot->generation == 0) slot->generation = 1;
        slot->live = 1;
        slot->status = SA_PROMISE_PENDING;
        slot->result_drop = NULL;
        slot->result.i = 0;
        slot->error = (SaError){0};
        slot->coro = coro;
        slot->waiter = 0;
        slot->io_op = 0;
        slot->io_data = NULL;
        slot->io_sent = 0;
        slot->io_len = 0;
        if (!sa_async_cleanup_registered) { atexit(sa_async_close_all); sa_async_cleanup_registered = 1; }
        SaHandle handle = sa_handle_make(SA_HANDLE_PROMISE, slot->generation, i);
        if (coro) coro->self = handle;
        return handle;
    }
    fputs("SonAlgebraic runtime: too many live promises\n", stderr);
    exit(1);
}

void sa_coro_schedule(SaHandle promise) {
    sa_ready_queue[sa_ready_tail] = promise;
    sa_ready_tail = (sa_ready_tail + 1) % SA_ASYNC_SLOT_COUNT;
}

/* 协程终结（fulfill/reject 共用）：翻状态、回收帧、把等待者投入就绪队列。fulfill 内
 * free 帧，故 RETURN 发射的 C 必须保证 fulfill 之后立即 return、不再触碰帧字段。 */
void sa_promise_settle(SaAsyncSlot* slot, int status) {
    slot->status = status;
    if (slot->coro) {
        SaCoroBase* coro = slot->coro;
        slot->coro = NULL;
        if (coro->awaited) sa_promise_release(coro->awaited);
        if (coro->cleanup) coro->cleanup(coro);
        free(coro);
    }
    if (slot->waiter) {
        SaHandle waiter = slot->waiter;
        slot->waiter = 0;
        sa_coro_schedule(waiter);
    }
}

void sa_promise_fulfill_long(SaHandle promise, long long value) {
    SaAsyncSlot* slot = sa_async_slot(promise);
    if (!slot || slot->status != SA_PROMISE_PENDING) return;
    slot->result.i = value;
    sa_promise_settle(slot, SA_PROMISE_FULFILLED);
}

void sa_promise_fulfill_double(SaHandle promise, double value) {
    SaAsyncSlot* slot = sa_async_slot(promise);
    if (!slot || slot->status != SA_PROMISE_PENDING) return;
    slot->result.d = value;
    sa_promise_settle(slot, SA_PROMISE_FULFILLED);
}

void sa_promise_fulfill_handle(SaHandle promise, SaHandle value) {
    SaAsyncSlot* slot = sa_async_slot(promise);
    if (!slot || slot->status != SA_PROMISE_PENDING) return;
    slot->result.h = value;
    sa_promise_settle(slot, SA_PROMISE_FULFILLED);
}

void sa_promise_fulfill_owned_handle(SaHandle promise, SaHandle value, void (*drop)(void*)) {
    SaAsyncSlot* slot = sa_async_slot(promise);
    if (!slot || slot->status != SA_PROMISE_PENDING) {
        if (drop) drop(&value);
        return;
    }
    slot->result.h = value;
    slot->result_drop = drop;
    sa_promise_settle(slot, SA_PROMISE_FULFILLED);
}

void sa_promise_drop_string(void* value) {
    char** text = (char**)value;
    free(*text);
    *text = NULL;
}

/* STRING 结果：接管 value 的所有权（move）。协程帧清理时已把这个指针排除在外，故不会
 * double-free；slot 持有它直到被 take 走或 promise 销毁。 */
void sa_promise_fulfill_str(SaHandle promise, char* value) {
    SaAsyncSlot* slot = sa_async_slot(promise);
    if (!slot || slot->status != SA_PROMISE_PENDING) { free(value); return; }
    slot->result.s = value;
    slot->result_drop = sa_promise_drop_string;
    sa_promise_settle(slot, SA_PROMISE_FULFILLED);
}

void sa_promise_fulfill_void(SaHandle promise) {
    SaAsyncSlot* slot = sa_async_slot(promise);
    if (!slot || slot->status != SA_PROMISE_PENDING) return;
    sa_promise_settle(slot, SA_PROMISE_FULFILLED);
}

void sa_promise_reject_error(SaHandle promise, const SaError* error) {
    SaAsyncSlot* slot = sa_async_slot(promise);
    if (!slot || slot->status != SA_PROMISE_PENDING) return;
    sa_set_error(&slot->error, error);
    sa_promise_settle(slot, SA_PROMISE_REJECTED);
}

/* 网络原语只有消息，保留原接口；用户协程使用完整错误接口。 */
void sa_promise_reject(SaHandle promise, const char* message) {
    SaError error = {sa_error_code("ERR_ASYNC"), "ERR_ASYNC", (char*)(message ? message : "async error"), 0, "<coroutine>"};
    sa_promise_reject_error(promise, &error);
}

/* take 前的公共校验。single-consumer 违规、取到未完成或已失效句柄都在这里拦死；取到被
 * 拒的 promise 则把协程内未捕获的错误重抛给当前上下文。 */
SaAsyncSlot* sa_promise_require(SaHandle promise) {
    SaAsyncSlot* slot = sa_async_slot(promise);
    if (!slot) {
        fputs("SonAlgebraic runtime: invalid or dead promise\n", stderr);
        exit(1);
    }
    if (slot->status == SA_PROMISE_CONSUMED) {
        fputs("SonAlgebraic runtime: promise already consumed (a PROMISE can be taken only once)\n", stderr);
        exit(1);
    }
    if (slot->status == SA_PROMISE_REJECTED) {
        sa_raise_error(&slot->error);
        /* take 失败也消费句柄：longjmp 会跳过调用方语句尾的 release。 */
        sa_promise_release(promise);
        sa_throw_dispatch();   /* 不返回 */
    }
    if (slot->status != SA_PROMISE_FULFILLED) {
        fputs("SonAlgebraic runtime: took a pending promise\n", stderr);
        exit(1);
    }
    return slot;
}

long long sa_promise_take_long(SaHandle promise) {
    SaAsyncSlot* slot = sa_promise_require(promise);
    long long value = slot->result.i;
    slot->status = SA_PROMISE_CONSUMED;
    return value;
}

double sa_promise_take_double(SaHandle promise) {
    SaAsyncSlot* slot = sa_promise_require(promise);
    double value = slot->result.d;
    slot->status = SA_PROMISE_CONSUMED;
    return value;
}

SaHandle sa_promise_take_handle(SaHandle promise) {
    SaAsyncSlot* slot = sa_promise_require(promise);
    SaHandle value = slot->result.h;
    slot->result.h = 0;
    slot->result_drop = NULL;
    slot->status = SA_PROMISE_CONSUMED;
    return value;
}

/* move 出字符串结果：调用方接管指针，slot 交出所有权（销毁时不再 free）。 */
char* sa_promise_take_str(SaHandle promise) {
    SaAsyncSlot* slot = sa_promise_require(promise);
    char* value = slot->result.s;
    slot->result.s = NULL;
    slot->result_drop = NULL;
    slot->status = SA_PROMISE_CONSUMED;
    return value;
}

void sa_promise_take_void(SaHandle promise) {
    SaAsyncSlot* slot = sa_promise_require(promise);
    if (slot->result_drop) slot->result_drop(&slot->result);
    slot->result_drop = NULL;
    slot->status = SA_PROMISE_CONSUMED;
}

/* 协程 base 在 AWAIT awaited：子 promise 已完成就直接把自己排回就绪队列，否则登记为
 * 子 promise 的等待者，等它 fulfill 时被唤醒。 */
void sa_coro_await(SaCoroBase* base, SaHandle awaited) {
    base->awaited = awaited;
    SaAsyncSlot* slot = sa_async_slot(awaited);
    if (!slot) {
        fputs("SonAlgebraic runtime: AWAIT on invalid promise\n", stderr);
        exit(1);
    }
    if (slot->status == SA_PROMISE_PENDING) {
        slot->waiter = base->self;
    } else {
        sa_coro_schedule(base->self);
    }
}

/* ---- 异步网络 I/O ------------------------------------------------------- */
/* 整段只在 NET 与 ASYNC 同时启用时编译：它引用 SaSocket、sa_net_stream_slot、accept/
 * recv/send 这些 NET 层符号。纯计算协程（无 SYS.NET）跳过整段，事件循环里对应的 poll
 * 分支也随之关掉——那种程序本就没有 I/O promise，只靠 resume 推进。
 *
 * accept/recv/send 的异步版分两半：登记阶段只记下 fd 和操作类型、绝不 syscall；就绪
 * 阶段由事件循环 poll 醒来后执行真正的非阻塞 syscall 再 fulfill。connect 不在其列——
 * 它的 fd 是白纸，poll 不知道要连谁，必须先 syscall 才能等，留到阶段 3。 */
#ifdef SA_ENABLE_NET

/* I/O 操作码。0 保留给「非 I/O promise」。每个常量单独一行——切分器靠行首模式认
 * enum 常量当作本片段的 provides，挤在一行会漏掉后两个，闭包就会报悬空依赖。 */
enum {
    SA_IO_ACCEPT = 1,
    SA_IO_RECV = 2,
    SA_IO_SEND = 3,
    SA_IO_CONNECT = 4
};

/* 单个 fd 的 poll 抽象：Win 用 WSAPoll（无 FD_SETSIZE 上限，胜过 select），POSIX 用
 * poll。want_write 选等可写（send）还是可读（accept/recv）。返回 >0 就绪、0 超时、
 * <0 出错。timeout_ms<0 表示无限等。 */
int sa_async_poll_one(SaSocket fd, int want_write, int timeout_ms) {
#ifdef _WIN32
    WSAPOLLFD pfd;
    pfd.fd = fd;
    pfd.events = (short)(want_write ? POLLWRNORM : POLLRDNORM);
    pfd.revents = 0;
    return WSAPoll(&pfd, 1, timeout_ms);
#else
    struct pollfd pfd;
    pfd.fd = fd;
    pfd.events = (short)(want_write ? POLLOUT : POLLIN);
    pfd.revents = 0;
    int result;
    do {
        result = poll(&pfd, 1, timeout_ms);
    } while (result < 0 && errno == EINTR);
    return result;
#endif
}

/* 登记一个 I/O promise：设 fd 非阻塞、记下操作，投入就绪队列让事件循环第一轮就检查它。
 * 不做任何 syscall。coro=NULL——它不靠 resume 推进。 */
SaHandle sa_net_io_promise_new(int op, SaSocket fd, SaHandle stream, long long arg, char* data) {
    SaHandle promise = sa_promise_alloc(NULL);
    SaAsyncSlot* slot = sa_async_slot(promise);
    sa_net_set_nonblocking(fd, 1);
    slot->io_op = op;
    slot->io_fd = fd;
    slot->io_stream = stream;
    slot->io_arg = arg;
    slot->io_data = data;
    slot->io_sent = 0;
    slot->io_len = data ? strlen(data) : 0;
    sa_coro_schedule(promise);   /* 让 run_until 的就绪轮先扫到它，判定需 poll */
    return promise;
}

SaHandle sa_net_accept_promise(SaHandle listener_handle) {
    SaNetSocketSlot* listener = sa_tcp_listener_slot(listener_handle);
    if (!listener) {
        SaHandle promise = sa_promise_alloc(NULL);
        sa_promise_reject(promise, "invalid or closed TCP_LISTENER handle");
        return promise;
    }
    return sa_net_io_promise_new(SA_IO_ACCEPT, listener->socket, listener_handle, 0, NULL);
}

SaHandle sa_net_recv_promise(SaHandle stream_handle, long long max_bytes) {
    SaNetSocketSlot* slot = sa_net_stream_slot(stream_handle);
    if (!slot) {
        SaHandle promise = sa_promise_alloc(NULL);
        sa_promise_reject(promise, "invalid or closed NET_STREAM handle");
        return promise;
    }
    return sa_net_io_promise_new(SA_IO_RECV, slot->socket, stream_handle, max_bytes, NULL);
}

SaHandle sa_net_send_promise(SaHandle stream_handle, const char* text) {
    SaNetSocketSlot* slot = sa_net_stream_slot(stream_handle);
    if (!slot) {
        SaHandle promise = sa_promise_alloc(NULL);
        sa_promise_reject(promise, "invalid or closed NET_STREAM handle");
        return promise;
    }
    /* 拷一份待发数据进 slot：调用点的字符串是临时量，poll 可能要多轮才发完。 */
    return sa_net_io_promise_new(SA_IO_SEND, slot->socket, stream_handle, 0, sa_strdup(text ? text : ""));
}

/* 异步 connect：与 accept/recv/send 不同——它的 fd 是新建的白纸，poll 无从等起，必须先
 * 真的发起非阻塞 connect()。立即连上（本地常见）就直接 fulfill；EINPROGRESS/WSAEWOULDBLOCK
 * 则登记 writable，poll 醒来后由 try_complete 用 getsockopt(SO_ERROR) 验成败。这个 fd 在
 * fulfill 前不属于任何 stream 句柄，是游离的——被取消时 sa_net_io_abandon 负责关掉。 */
SaHandle sa_net_connect_promise(const char* host, long long port) {
    SaHandle promise = sa_promise_alloc(NULL);
    char port_text[16];
    if (!host || !host[0]) { sa_promise_reject(promise, "host must not be empty"); return promise; }
    if (!sa_net_port_text(port, port_text, sizeof(port_text))) { sa_promise_reject(promise, "invalid port"); return promise; }
    /* connect 会新建 socket，可能是整个程序的第一个 net 操作（纯客户端里没先 TCP_LISTEN/
     * TCP_CONNECT 触发过 WSAStartup）。accept/recv/send 拿的是现成句柄，winsock 早就起了，
     * 唯独这里必须自己确保初始化，否则 Windows 上 getaddrinfo 直接失败。 */
    if (!sa_net_initialize()) { sa_promise_reject(promise, "network init failed"); return promise; }
    struct addrinfo hints;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    hints.ai_protocol = IPPROTO_TCP;
    struct addrinfo* result = NULL;
    if (getaddrinfo(host, port_text, &hints, &result) != 0) {
        sa_promise_reject(promise, "address lookup failed");
        return promise;
    }
    SaSocket pending_fd = SA_NET_INVALID_SOCKET;
    for (struct addrinfo* item = result; item; item = item->ai_next) {
        SaSocket fd = (SaSocket)socket(item->ai_family, item->ai_socktype, item->ai_protocol);
        if (fd == SA_NET_INVALID_SOCKET) continue;
        if (!sa_net_set_nonblocking(fd, 1)) { sa_net_close_socket(fd); continue; }
        if (connect(fd, item->ai_addr, (SaSockLen)item->ai_addrlen) == 0) {
            /* 立即连上：转回阻塞（与同步/accept 出来的 stream 一致），异步 recv/send 会各自再设非阻塞 */
            sa_net_set_nonblocking(fd, 0);
            SaHandle stream = sa_net_take_stream(fd);
            freeaddrinfo(result);
            sa_promise_fulfill_handle(promise, stream);
            return promise;
        }
        if (sa_net_connect_pending()) { pending_fd = fd; break; }  /* 进行中，交给 poll writable */
        sa_net_close_socket(fd);                                    /* 立即失败，试下一个地址 */
    }
    freeaddrinfo(result);
    if (pending_fd == SA_NET_INVALID_SOCKET) { sa_promise_reject(promise, "connect failed"); return promise; }
    SaAsyncSlot* slot = sa_async_slot(promise);
    slot->io_op = SA_IO_CONNECT;
    slot->io_fd = pending_fd;
    slot->io_stream = 0;
    slot->io_arg = 0;
    slot->io_data = NULL;
    slot->io_sent = 0;
    slot->io_len = 0;
    sa_coro_schedule(promise);   /* 让 run_until 的就绪轮先扫到它，判定需 poll */
    return promise;
}

/* 一个 I/O promise 就绪后执行非阻塞 syscall。would-block（伪就绪或 send 未发完）返回 0
 * 表示「留在 pending 下轮重试」；完成返回 1（已 fulfill/reject）。 */
int sa_net_io_try_complete(SaHandle promise) {
    SaAsyncSlot* slot = sa_async_slot(promise);
    if (!slot || slot->io_op == 0) return 1;

    if (slot->io_op == SA_IO_ACCEPT) {
        struct sockaddr_storage peer;
        SaSockLen peer_len = (SaSockLen)sizeof(peer);
        SaSocket fd = accept(slot->io_fd, (struct sockaddr*)&peer, &peer_len);
        if (fd == SA_NET_INVALID_SOCKET) {
            if (sa_net_connect_pending()) return 0;   /* 伪就绪，下轮再来 */
            sa_promise_reject(promise, "accept failed");
            return 1;
        }
        SaHandle stream = sa_net_take_stream(fd);
        slot->io_op = 0;
        sa_promise_fulfill_handle(promise, stream);
        if (stream) sa_net_store_peer((struct sockaddr*)&peer, peer_len);
        return 1;
    }

    if (slot->io_op == SA_IO_RECV) {
        long long max_bytes = slot->io_arg;
        if (max_bytes <= 0 || (unsigned long long)max_bytes > (unsigned long long)INT_MAX) max_bytes = 65536;
        char* buffer = (char*)malloc((size_t)max_bytes + 1);
        if (!buffer) { fputs("SonAlgebraic runtime: out of memory\n", stderr); exit(1); }
        int count = recv(slot->io_fd, buffer, (int)max_bytes, 0);
        if (count < 0) {
            free(buffer);
            if (sa_net_connect_pending()) return 0;
            sa_promise_reject(promise, "recv failed");
            return 1;
        }
        buffer[count] = '\0';
        slot->io_op = 0;
        sa_promise_fulfill_str(promise, buffer);   /* move：slot 接管 buffer */
        return 1;
    }

    if (slot->io_op == SA_IO_SEND) {
        while (slot->io_sent < slot->io_len) {
            size_t remaining = slot->io_len - slot->io_sent;
            int chunk = remaining > INT_MAX ? INT_MAX : (int)remaining;
#ifdef _WIN32
            int count = send(slot->io_fd, slot->io_data + slot->io_sent, chunk, 0);
#else
            int flags = 0;
#ifdef MSG_NOSIGNAL
            flags = MSG_NOSIGNAL;
#endif
            int count = (int)send(slot->io_fd, slot->io_data + slot->io_sent, (size_t)chunk, flags);
#endif
            if (count <= 0) {
                if (sa_net_connect_pending()) return 0;   /* 发送缓冲满，下轮续发 */
                sa_promise_reject(promise, "send failed");
                return 1;
            }
            slot->io_sent += (size_t)count;
        }
        long long total = (long long)slot->io_sent;
        slot->io_op = 0;
        free(slot->io_data);
        slot->io_data = NULL;
        sa_promise_fulfill_long(promise, total);
        return 1;
    }

    if (slot->io_op == SA_IO_CONNECT) {
        /* poll 报 writable 后用 SO_ERROR 判定连接成败——非阻塞 connect 的结果不看 connect()
         * 返回值，而看这里。rc!=0（连状态都取不到）当作还没定、下轮重试。 */
        int so_error = 0;
        SaSockLen err_len = (SaSockLen)sizeof(so_error);
#ifdef _WIN32
        int rc = getsockopt(slot->io_fd, SOL_SOCKET, SO_ERROR, (char*)&so_error, &err_len);
#else
        int rc = getsockopt(slot->io_fd, SOL_SOCKET, SO_ERROR, &so_error, &err_len);
#endif
        if (rc != 0) return 0;
        if (so_error == 0) {
            SaSocket fd = slot->io_fd;
            slot->io_op = 0;
            sa_net_set_nonblocking(fd, 0);   /* 转回阻塞，与 accept/同步 connect 出来的 stream 一致 */
            sa_promise_fulfill_handle(promise, sa_net_take_stream(fd));
        } else {
            sa_net_close_socket(slot->io_fd);
            slot->io_op = 0;
            sa_promise_reject(promise, "connect failed");
        }
        return 1;
    }

    return 1;
}

/* 扫描所有 live 的 pending I/O promise，poll 它们的 fd 一次，就绪者 try_complete。
 * timeout_ms 传给 poll。返回本轮是否推进了任何 promise。 */
int sa_async_pump_io(int timeout_ms) {
    /* 逐个 poll：I/O promise 通常很少（首期是单连接服务端节奏），逐个 poll 比维护一张
     * 动态 pollfd 数组简单得多，也不影响正确性。第一个就绪就用它的超时预算。 */
    int progressed = 0;
    int any_pending = 0;
    for (size_t i = 0; i < SA_ASYNC_SLOT_COUNT; i++) {
        SaAsyncSlot* slot = &sa_async_slots[i];
        if (!slot->live || slot->io_op == 0 || slot->status != SA_PROMISE_PENDING) continue;
        any_pending = 1;
        int want_write = (slot->io_op == SA_IO_SEND || slot->io_op == SA_IO_CONNECT);
        int ready = sa_async_poll_one(slot->io_fd, want_write, timeout_ms);
        if (ready > 0) {
            SaHandle handle = sa_handle_make(SA_HANDLE_PROMISE, slot->generation, i);
            if (sa_net_io_try_complete(handle)) progressed = 1;
        }
        timeout_ms = 0;   /* 后续 promise 只做非阻塞探测，别在一个 fd 上耗光超时 */
    }
    return progressed || !any_pending;
}

/* 有没有 live 的 pending I/O promise——事件循环用它决定「就绪队列空」时该 poll 还是判死锁。 */
int sa_async_has_pending_io(void) {
    for (size_t i = 0; i < SA_ASYNC_SLOT_COUNT; i++) {
        SaAsyncSlot* slot = &sa_async_slots[i];
        if (slot->live && slot->io_op != 0 && slot->status == SA_PROMISE_PENDING) return 1;
    }
    return 0;
}

/* 丢弃一个 I/O promise 时的游离 fd 回收。只有 CONNECT 的 fd 还没交给任何 stream 句柄
 * （accept/recv/send 的 fd 都归 listener/stream 句柄所有，句柄自己会关），取消一个仍在
 * PENDING 的 CONNECT 时必须在这里把它关掉，否则连 fd 都泄漏。守 PENDING 是必须的而非优化：
 * 已 reject 的 CONNECT 其 io_fd 早在 try_complete 里 close 过了，再关就是 double-close；
 * 已 fulfill 的 CONNECT fd 已归句柄，更不能动。 */
void sa_net_io_abandon(SaAsyncSlot* slot) {
    if (slot->io_op == SA_IO_CONNECT && slot->status == SA_PROMISE_PENDING) {
        sa_net_close_socket(slot->io_fd);
    }
}

#else  /* SA_ENABLE_NET 未启用：纯计算协程没有 I/O promise，这些是空操作占位 */
int sa_net_io_try_complete(SaHandle promise) { (void)promise; return 1; }
int sa_async_pump_io(int timeout_ms) { (void)timeout_ms; return 1; }
int sa_async_has_pending_io(void) { return 0; }
void sa_net_io_abandon(SaAsyncSlot* slot) { (void)slot; }
#endif /* SA_ENABLE_NET */

/* 驱动事件循环直到 target 完成。SYNC 从非协程上下文进入协程世界的唯一入口。
 * 每轮先清空就绪队列（resume 协程 / 探测 I/O），队列空但仍有 I/O 挂起就阻塞 poll；
 * 既无就绪协程又无 I/O 等待而 target 未完成 = 死锁，显式报错退出，绝不静默 hang。 */
void sa_event_loop_run_until(SaHandle target) {
    for (;;) {
        SaAsyncSlot* goal = sa_async_slot(target);
        if (!goal) {
            fputs("SonAlgebraic runtime: event loop on invalid promise\n", stderr);
            exit(1);
        }
        if (goal->status != SA_PROMISE_PENDING) return;

        if (sa_ready_head != sa_ready_tail) {
            SaHandle next = sa_ready_queue[sa_ready_head];
            sa_ready_head = (sa_ready_head + 1) % SA_ASYNC_SLOT_COUNT;
            SaAsyncSlot* slot = sa_async_slot(next);
            if (!slot || slot->status != SA_PROMISE_PENDING) continue;
            if (slot->coro) {
                slot->coro->resume(slot->coro);   /* 普通协程：推进状态机 */
            } else if (slot->io_op != 0) {
                /* I/O promise 第一次从就绪队列出来：先非阻塞探一次，没就绪就交给下面的
                 * 阻塞 poll 轮。不重新入队——poll 轮会扫描所有 live 的 pending I/O。 */
                sa_net_io_try_complete(next);
            }
            continue;
        }

        /* 就绪队列空：靠 I/O 推进。有 pending I/O 就阻塞等（100ms 一轮，够响应 target
         * 完成又不会真卡死）；一个都没有则是死锁。纯计算协程（无 NET）永远走死锁分支，
         * 因为它根本不会有 I/O promise——那正是「就绪队列空 = 没戏了」的正确判定。 */
        if (!sa_async_has_pending_io()) {
            fputs("SonAlgebraic runtime: async deadlock (no runnable coroutines)\n", stderr);
            exit(1);
        }
        sa_async_pump_io(100);
    }
}

/* PROMISE 作为局部托管资源离开作用域时释放，或显式丢弃一个 future。挂起中的协程被
 * release = 取消：先斩断它与所等子 promise 的等待关系，否则子 promise 日后 settle 会去
 * 唤醒一个已被 free 的帧（UAF）；同时级联取消那个子 promise（它可能又挂着自己的协程或
 * I/O，一并回收）。已 settle 的协程 coro 已置 NULL、awaited 已无意义，直接 dispose。 */
void sa_promise_release(SaHandle promise) {
    SaAsyncSlot* slot = sa_async_slot(promise);
    if (!slot) return;
    if (slot->status == SA_PROMISE_PENDING && slot->coro && slot->coro->awaited) {
        SaHandle child = slot->coro->awaited;
        slot->coro->awaited = 0;
        SaAsyncSlot* cslot = sa_async_slot(child);
        if (cslot && cslot->waiter == promise) cslot->waiter = 0;   /* 摘除等待链 */
        sa_promise_release(child);                                   /* 级联取消 */
    }
    sa_async_slot_dispose(slot);
}

#endif /* SA_ENABLE_ASYNC */
