#include "luthon_stdlib.h"
#include "yyjson.h"
#include <ctype.h>
#include <errno.h>
#include <math.h>

#if defined(__AVX2__)
#include <immintrin.h>
#endif

typedef struct LuthonJsonArenaChunk {
    struct LuthonJsonArenaChunk *next;
    size_t cap;
    size_t used;
    char data[];
} LuthonJsonArenaChunk;

typedef struct LuthonJsonContext {
    LuthonJsonArenaChunk *chunk;
} LuthonJsonContext;

static void *arena_alloc(LuthonJsonContext *ctx, size_t size) {
    size = (size + 7) & ~((size_t)7);
    LuthonJsonArenaChunk *c = ctx->chunk;
    if (!c || c->used + size > c->cap) {
        size_t next_cap = c ? (c->cap * 2) : 4096;
        if (next_cap < size + 1024) next_cap = size + 1024;
        LuthonJsonArenaChunk *nc = (LuthonJsonArenaChunk *)malloc(sizeof(LuthonJsonArenaChunk) + next_cap);
        if (!nc) return NULL;
        nc->cap = next_cap;
        nc->used = 0;
        nc->next = c;
        ctx->chunk = nc;
        c = nc;
    }
    void *ptr = c->data + c->used;
    c->used += size;
    return ptr;
}

#define LUTHON_JSON_MAX_DEPTH 512

static inline const char *skip_ws(const char *p, const char *end) {
    while (p < end) {
        unsigned char c = (unsigned char)*p;
        if (c > ' ') return p;
        if (c == ' ' || c == '\t' || c == '\n' || c == '\r') {
            p++;
        } else {
            return p;
        }
    }
    return p;
}

static const char *parse_string(LuthonJsonContext *ctx, const char *p, const char *end, const char **out_str, size_t *out_len) {
    if (p >= end || *p != '"') return NULL;
    p++;
    const char *start = p;
    bool has_escape = false;
    while (p < end && *p != '"') {
        if (*p == '\\') {
            has_escape = true;
            p++;
            if (p >= end) return NULL;
        }
        p++;
    }
    if (p >= end || *p != '"') return NULL;

    if (!has_escape) {
        *out_str = start;
        *out_len = (size_t)(p - start);
        return p + 1;
    }

    size_t max_len = (size_t)(p - start);
    char *buf = (char *)arena_alloc(ctx, max_len + 1);
    if (!buf) return NULL;

    const char *src = start;
    size_t dst_idx = 0;
    while (src < p) {
        if (*src == '\\') {
            src++;
            switch (*src) {
                case '"':  buf[dst_idx++] = '"'; break;
                case '\\': buf[dst_idx++] = '\\'; break;
                case '/':  buf[dst_idx++] = '/'; break;
                case 'b':  buf[dst_idx++] = '\b'; break;
                case 'f':  buf[dst_idx++] = '\f'; break;
                case 'n':  buf[dst_idx++] = '\n'; break;
                case 'r':  buf[dst_idx++] = '\r'; break;
                case 't':  buf[dst_idx++] = '\t'; break;
                case 'u': {
                    if (src + 4 >= p) return NULL;
                    unsigned int codepoint = 0;
                    for (int i = 1; i <= 4; i++) {
                        char h = src[i];
                        codepoint <<= 4;
                        if (h >= '0' && h <= '9') codepoint |= (h - '0');
                        else if (h >= 'a' && h <= 'f') codepoint |= (h - 'a' + 10);
                        else if (h >= 'A' && h <= 'F') codepoint |= (h - 'A' + 10);
                        else return NULL;
                    }
                    src += 4;
                    /* Check UTF-16 surrogate pairs */
                    if (codepoint >= 0xD800 && codepoint <= 0xDBFF) {
                        if (src + 6 < p && src[1] == '\\' && src[2] == 'u') {
                            unsigned int low = 0;
                            bool low_ok = true;
                            for (int i = 3; i <= 6; i++) {
                                char h = src[i];
                                low <<= 4;
                                if (h >= '0' && h <= '9') low |= (h - '0');
                                else if (h >= 'a' && h <= 'f') low |= (h - 'a' + 10);
                                else if (h >= 'A' && h <= 'F') low |= (h - 'A' + 10);
                                else { low_ok = false; break; }
                            }
                            if (low_ok && low >= 0xDC00 && low <= 0xDFFF) {
                                codepoint = 0x10000 + (((codepoint - 0xD800) << 10) | (low - 0xDC00));
                                src += 6;
                            }
                        }
                    }
                    if (codepoint <= 0x7F) {
                        buf[dst_idx++] = (char)codepoint;
                    } else if (codepoint <= 0x7FF) {
                        buf[dst_idx++] = (char)(0xC0 | ((codepoint >> 6) & 0x1F));
                        buf[dst_idx++] = (char)(0x80 | (codepoint & 0x3F));
                    } else if (codepoint <= 0xFFFF) {
                        buf[dst_idx++] = (char)(0xE0 | ((codepoint >> 12) & 0x0F));
                        buf[dst_idx++] = (char)(0x80 | ((codepoint >> 6) & 0x3F));
                        buf[dst_idx++] = (char)(0x80 | (codepoint & 0x3F));
                    } else if (codepoint <= 0x10FFFF) {
                        buf[dst_idx++] = (char)(0xF0 | ((codepoint >> 18) & 0x07));
                        buf[dst_idx++] = (char)(0x80 | ((codepoint >> 12) & 0x3F));
                        buf[dst_idx++] = (char)(0x80 | ((codepoint >> 6) & 0x3F));
                        buf[dst_idx++] = (char)(0x80 | (codepoint & 0x3F));
                    } else {
                        return NULL;
                    }
                    break;
                }
                default:
                    buf[dst_idx++] = *src;
                    break;
            }
            src++;
        } else {
            buf[dst_idx++] = *src++;
        }
    }
    buf[dst_idx] = '\0';
    *out_str = buf;
    *out_len = dst_idx;
    return p + 1;
}

static const char *parse_number(const char *p, const char *end, double *out_num, int64_t *out_int, bool *out_is_int) {
    if (p >= end) return NULL;
    const char *start = p;
    bool neg = false;
    if (*p == '-') {
        neg = true;
        p++;
        if (p >= end) return NULL;
    }
    /* Reject leading zeros like 0123, -0123 */
    if (*p == '0') {
        p++;
        if (p < end && *p >= '0' && *p <= '9') return NULL;
        if (p < end && (*p == '.' || *p == 'e' || *p == 'E')) {
            char *endptr = NULL;
            double num = strtod(start, &endptr);
            if (endptr == start || endptr > end) return NULL;
            *out_num = num;
            *out_is_int = false;
            return endptr;
        }
        *out_int = 0;
        *out_num = 0.0;
        *out_is_int = true;
        return p;
    }
    if (*p < '1' || *p > '9') return NULL;

    int64_t val = 0;
    int digits = 0;
    while (p < end && *p >= '0' && *p <= '9') {
        if (digits < 18) {
            val = val * 10 + (*p - '0');
        }
        digits++;
        p++;
    }

    if (p < end && (*p == '.' || *p == 'e' || *p == 'E')) {
        char *endptr = NULL;
        double num = strtod(start, &endptr);
        if (endptr == start || endptr > end) return NULL;
        *out_num = num;
        *out_is_int = false;
        return endptr;
    }

    if (digits >= 19) {
        char *endptr = NULL;
        double num = strtod(start, &endptr);
        if (endptr == start || endptr > end) return NULL;
        *out_num = num;
        *out_is_int = false;
        return endptr;
    }

    *out_int = neg ? -val : val;
    *out_num = (double)(*out_int);
    *out_is_int = true;
    return p;
}

static const char *parse_value(LuthonJsonContext *ctx, const char *p, const char *end, int depth, LuthonJsonVal **out_val);

static const char *parse_array(LuthonJsonContext *ctx, const char *p, const char *end, int depth, LuthonJsonVal **out_val) {
    if (p >= end || *p != '[' || depth > LUTHON_JSON_MAX_DEPTH) return NULL;
    p++;
    p = skip_ws(p, end);

    LuthonJsonVal *arr_val = (LuthonJsonVal *)arena_alloc(ctx, sizeof(LuthonJsonVal));
    if (!arr_val) return NULL;
    memset(arr_val, 0, sizeof(LuthonJsonVal));
    arr_val->type = LUTHON_JSON_ARRAY;

    if (p < end && *p == ']') {
        *out_val = arr_val;
        return p + 1;
    }

    LuthonJsonVal *head = NULL;
    LuthonJsonVal *tail = NULL;

    while (p < end) {
        LuthonJsonVal *elem = NULL;
        p = parse_value(ctx, p, end, depth + 1, &elem);
        if (!p || !elem) return NULL;

        if (!head) {
            head = elem;
            tail = elem;
        } else {
            tail->next = elem;
            tail = elem;
        }

        p = skip_ws(p, end);
        if (p < end && *p == ',') {
            p++;
            p = skip_ws(p, end);
        } else if (p < end && *p == ']') {
            p++;
            break;
        } else {
            return NULL;
        }
    }

    arr_val->child = head;
    *out_val = arr_val;
    return p;
}

static const char *parse_object(LuthonJsonContext *ctx, const char *p, const char *end, int depth, LuthonJsonVal **out_val) {
    if (p >= end || *p != '{' || depth > LUTHON_JSON_MAX_DEPTH) return NULL;
    p++;
    p = skip_ws(p, end);

    LuthonJsonVal *obj_val = (LuthonJsonVal *)arena_alloc(ctx, sizeof(LuthonJsonVal));
    if (!obj_val) return NULL;
    memset(obj_val, 0, sizeof(LuthonJsonVal));
    obj_val->type = LUTHON_JSON_OBJECT;

    if (p < end && *p == '}') {
        *out_val = obj_val;
        return p + 1;
    }

    LuthonJsonVal *head = NULL;
    LuthonJsonVal *tail = NULL;

    while (p < end) {
        const char *k_str = NULL;
        size_t k_len = 0;
        p = parse_string(ctx, p, end, &k_str, &k_len);
        if (!p) return NULL;

        p = skip_ws(p, end);
        if (p >= end || *p != ':') return NULL;
        p++;
        p = skip_ws(p, end);

        LuthonJsonVal *v_val = NULL;
        p = parse_value(ctx, p, end, depth + 1, &v_val);
        if (!p || !v_val) return NULL;

        v_val->key = k_str;
        v_val->key_len = k_len;

        if (!head) {
            head = v_val;
            tail = v_val;
        } else {
            tail->next = v_val;
            tail = v_val;
        }

        p = skip_ws(p, end);
        if (p < end && *p == ',') {
            p++;
            p = skip_ws(p, end);
        } else if (p < end && *p == '}') {
            p++;
            break;
        } else {
            return NULL;
        }
    }

    obj_val->child = head;
    *out_val = obj_val;
    return p;
}

static const char *parse_value(LuthonJsonContext *ctx, const char *p, const char *end, int depth, LuthonJsonVal **out_val) {
    p = skip_ws(p, end);
    if (p >= end || depth > LUTHON_JSON_MAX_DEPTH) return NULL;

    char c = *p;
    if (c == '{') {
        return parse_object(ctx, p, end, depth, out_val);
    } else if (c == '[') {
        return parse_array(ctx, p, end, depth, out_val);
    } else if (c == '"') {
        const char *s = NULL;
        size_t slen = 0;
        const char *next_p = parse_string(ctx, p, end, &s, &slen);
        if (!next_p) return NULL;
        LuthonJsonVal *v = (LuthonJsonVal *)arena_alloc(ctx, sizeof(LuthonJsonVal));
        if (!v) return NULL;
        memset(v, 0, sizeof(LuthonJsonVal));
        v->type = LUTHON_JSON_STRING;
        v->str_val = s;
        v->str_len = slen;
        *out_val = v;
        return next_p;
    } else if (c == 't') {
        if (end - p >= 4 && memcmp(p, "true", 4) == 0) {
            LuthonJsonVal *v = (LuthonJsonVal *)arena_alloc(ctx, sizeof(LuthonJsonVal));
            if (!v) return NULL;
            memset(v, 0, sizeof(LuthonJsonVal));
            v->type = LUTHON_JSON_BOOL;
            v->bool_val = true;
            *out_val = v;
            return p + 4;
        }
        return NULL;
    } else if (c == 'f') {
        if (end - p >= 5 && memcmp(p, "false", 5) == 0) {
            LuthonJsonVal *v = (LuthonJsonVal *)arena_alloc(ctx, sizeof(LuthonJsonVal));
            if (!v) return NULL;
            memset(v, 0, sizeof(LuthonJsonVal));
            v->type = LUTHON_JSON_BOOL;
            v->bool_val = false;
            *out_val = v;
            return p + 5;
        }
        return NULL;
    } else if (c == 'n') {
        if (end - p >= 4 && memcmp(p, "null", 4) == 0) {
            LuthonJsonVal *v = (LuthonJsonVal *)arena_alloc(ctx, sizeof(LuthonJsonVal));
            if (!v) return NULL;
            memset(v, 0, sizeof(LuthonJsonVal));
            v->type = LUTHON_JSON_NULL;
            *out_val = v;
            return p + 4;
        }
        return NULL;
    } else if (c == '-' || (c >= '0' && c <= '9')) {
        double num = 0;
        int64_t int_val = 0;
        bool is_int = false;
        const char *next_p = parse_number(p, end, &num, &int_val, &is_int);
        if (!next_p) return NULL;
        LuthonJsonVal *v = (LuthonJsonVal *)arena_alloc(ctx, sizeof(LuthonJsonVal));
        if (!v) return NULL;
        memset(v, 0, sizeof(LuthonJsonVal));
        v->type = LUTHON_JSON_NUMBER;
        v->num_val = num;
        *out_val = v;
        return next_p;
    }
    return NULL;
}

LuthonJsonVal *luthon_json_parse(const char *dat, size_t len, size_t *out_consumed, void **out_ctx) {
    if (!dat || len == 0) return NULL;
    LuthonJsonContext *ctx = (LuthonJsonContext *)calloc(1, sizeof(LuthonJsonContext));
    if (!ctx) return NULL;

    const char *end = dat + len;
    LuthonJsonVal *root = NULL;
    const char *p = parse_value(ctx, dat, end, 0, &root);
    if (!p || !root) {
        luthon_json_free(ctx);
        return NULL;
    }

    if (out_consumed) {
        *out_consumed = (size_t)(p - dat);
    }
    if (out_ctx) {
        *out_ctx = ctx;
    }
    return root;
}

void luthon_json_free(void *ctx) {
    if (!ctx) return;
    LuthonJsonContext *c = (LuthonJsonContext *)ctx;
    LuthonJsonArenaChunk *chunk = c->chunk;
    while (chunk) {
        LuthonJsonArenaChunk *next = chunk->next;
        free(chunk);
        chunk = next;
    }
    free(c);
}

const char *luthon_json_read(const char *dat, size_t len, size_t *out_val_count) {
    void *ctx = NULL;
    size_t consumed = 0;
    LuthonJsonVal *root = luthon_json_parse(dat, len, &consumed, &ctx);
    if (!root) return NULL;
    if (out_val_count) *out_val_count = consumed;
    luthon_json_free(ctx);
    return dat;
}

typedef struct LuthonJsonWriteBuffer {
    char *data;
    size_t len;
    size_t cap;
    char stack_buf[4096];
} LuthonJsonWriteBuffer;

static inline void json_write_free_buffer(LuthonJsonWriteBuffer *buf) {
    if (buf && buf->data && buf->data != buf->stack_buf) {
        free(buf->data);
    }
    if (buf) {
        buf->data = NULL;
        buf->len = 0;
        buf->cap = 0;
    }
}

static bool json_write_reserve(LuthonJsonWriteBuffer *buf, size_t extra) {
    if (extra > SIZE_MAX - buf->len - 1) return false;
    size_t needed = buf->len + extra + 1;
    if (buf->data == NULL) {
        buf->data = buf->stack_buf;
        buf->cap = sizeof(buf->stack_buf);
    }
    if (needed <= buf->cap) return true;
    size_t cap = buf->cap ? buf->cap : 256;
    while (cap < needed) {
        if (cap > SIZE_MAX / 2) { cap = needed; break; }
        cap *= 2;
    }
    char *grown;
    if (buf->data == buf->stack_buf) {
        grown = (char *)malloc(cap);
        if (!grown) return false;
        if (buf->len > 0) memcpy(grown, buf->stack_buf, buf->len);
    } else {
        grown = (char *)realloc(buf->data, cap);
        if (!grown) return false;
    }
    buf->data = grown;
    buf->cap = cap;
    return true;
}

static bool json_write_bytes(LuthonJsonWriteBuffer *buf, const char *data, size_t len) {
    if (!json_write_reserve(buf, len)) return false;
    if (len) memcpy(buf->data + buf->len, data, len);
    buf->len += len;
    buf->data[buf->len] = '\0';
    return true;
}

static bool json_write_char(LuthonJsonWriteBuffer *buf, char c) {
    return json_write_bytes(buf, &c, 1);
}

static const char g_digits_lut[200] = {
    '0','0','0','1','0','2','0','3','0','4','0','5','0','6','0','7','0','8','0','9',
    '1','0','1','1','1','2','1','3','1','4','1','5','1','6','1','7','1','8','1','9',
    '2','0','2','1','2','2','2','3','2','4','2','5','2','6','2','7','2','8','2','9',
    '3','0','3','1','3','2','3','3','3','4','3','5','3','6','3','7','3','8','3','9',
    '4','0','4','1','4','2','4','3','4','4','4','5','4','6','4','7','4','8','4','9',
    '5','0','5','1','5','2','5','3','5','4','5','5','5','6','5','7','5','8','5','9',
    '6','0','6','1','6','2','6','3','6','4','6','5','6','6','6','7','6','8','6','9',
    '7','0','7','1','7','2','7','3','7','4','7','5','7','6','7','7','7','8','7','9',
    '8','0','8','1','8','2','8','3','8','4','8','5','8','6','8','7','8','8','8','9',
    '9','0','9','1','9','2','9','3','9','4','9','5','9','6','9','7','9','8','9','9'
};

static inline int int64_to_str(char *buf, int64_t val) {
    char temp[24];
    int p = 0;
    bool neg = false;
    uint64_t uval;
    if (val < 0) {
        neg = true;
        uval = (uint64_t)(-(val + 1)) + 1;
    } else {
        uval = (uint64_t)val;
    }
    if (uval == 0) {
        buf[0] = '0';
        return 1;
    }
    while (uval >= 100) {
        uint64_t div = uval / 100;
        unsigned int rem = (unsigned int)(uval - div * 100);
        uval = div;
        unsigned int idx = rem * 2;
        temp[p++] = g_digits_lut[idx + 1];
        temp[p++] = g_digits_lut[idx];
    }
    if (uval >= 10) {
        unsigned int idx = (unsigned int)uval * 2;
        temp[p++] = g_digits_lut[idx + 1];
        temp[p++] = g_digits_lut[idx];
    } else if (uval > 0) {
        temp[p++] = (char)('0' + uval);
    }
    int len = 0;
    if (neg) buf[len++] = '-';
    while (p > 0) {
        buf[len++] = temp[--p];
    }
    return len;
}

static bool json_write_string(LuthonJsonWriteBuffer *buf, const char *data, size_t len) {
    if (!json_write_reserve(buf, len + 2)) return false;
    size_t i = 0;
#if defined(__AVX2__)
    while (i + 32 <= len) {
        __m256i chunk = _mm256_loadu_si256((const __m256i *)(data + i));
        __m256i quote = _mm256_cmpeq_epi8(chunk, _mm256_set1_epi8('"'));
        __m256i slash = _mm256_cmpeq_epi8(chunk, _mm256_set1_epi8('\\'));
        __m256i ctrl = _mm256_cmpeq_epi8(_mm256_min_epu8(chunk, _mm256_set1_epi8(0x1F)), chunk);
        __m256i mask_vec = _mm256_or_si256(_mm256_or_si256(quote, slash), ctrl);
        int mask = _mm256_movemask_epi8(mask_vec);
        if (mask != 0) break;
        i += 32;
    }
#endif
    while (i + 8 <= len) {
        uint64_t v;
        memcpy(&v, data + i, 8);
        uint64_t has_ctrl = (v - 0x2020202020202020ULL) & ~v & 0x8080808080808080ULL;
        uint64_t has_quote = ((v ^ 0x2222222222222222ULL) - 0x0101010101010101ULL) & ~(v ^ 0x2222222222222222ULL) & 0x8080808080808080ULL;
        uint64_t has_slash = ((v ^ 0x5C5C5C5C5C5C5C5CULL) - 0x0101010101010101ULL) & ~(v ^ 0x5C5C5C5C5C5C5C5CULL) & 0x8080808080808080ULL;
        if (has_ctrl || has_quote || has_slash) break;
        i += 8;
    }
    while (i < len) {
        unsigned char c = (unsigned char)data[i];
        if (c == '"' || c == '\\' || c < 0x20) break;
        i++;
    }
    if (i == len) {
        buf->data[buf->len++] = '"';
        if (len) memcpy(buf->data + buf->len, data, len);
        buf->len += len;
        buf->data[buf->len++] = '"';
        buf->data[buf->len] = '\0';
        return true;
    }

    static const char hex[] = "0123456789abcdef";
    if (!json_write_char(buf, '"')) return false;
    size_t span_start = 0;
    for (i = 0; i < len; i++) {
        unsigned char c = (unsigned char)data[i];
        const char *escape = NULL;
        switch (c) {
            case '"': escape = "\\\""; break;
            case '\\': escape = "\\\\"; break;
            case '\b': escape = "\\b"; break;
            case '\f': escape = "\\f"; break;
            case '\n': escape = "\\n"; break;
            case '\r': escape = "\\r"; break;
            case '\t': escape = "\\t"; break;
            default: break;
        }
        if (escape || c < 0x20) {
            if (i > span_start) {
                if (!json_write_bytes(buf, data + span_start, i - span_start)) return false;
            }
            if (escape) {
                if (!json_write_bytes(buf, escape, 2)) return false;
            } else {
                char encoded[6] = {'\\', 'u', '0', '0', hex[c >> 4], hex[c & 0x0f]};
                if (!json_write_bytes(buf, encoded, sizeof(encoded))) return false;
            }
            span_start = i + 1;
        }
    }
    if (len > span_start) {
        if (!json_write_bytes(buf, data + span_start, len - span_start)) return false;
    }
    return json_write_char(buf, '"');
}

static bool json_write_number(LuthonJsonWriteBuffer *buf, double value) {
    if (isnan(value)) return json_write_bytes(buf, "NaN", 3);
    if (isinf(value)) return value < 0 ? json_write_bytes(buf, "-Infinity", 9) : json_write_bytes(buf, "Infinity", 8);

    if (value == (int64_t)value && value >= -9007199254740992.0 && value <= 9007199254740992.0) {
        char num_buf[32];
        int n = int64_to_str(num_buf, (int64_t)value);
        if (n <= 0) return false;
        return json_write_bytes(buf, num_buf, (size_t)n);
    }

    char num_buf[64];
    int n = snprintf(num_buf, sizeof(num_buf), "%.16g", value);
    if (n <= 0) return false;
    return json_write_bytes(buf, num_buf, (size_t)n);
}

static bool json_write_value(LuthonJsonWriteBuffer *buf, const LuthonJsonVal *value, size_t depth) {
    if (!value || depth > LUTHON_JSON_MAX_DEPTH) return false;
    switch (value->type) {
        case LUTHON_JSON_NULL:
            return json_write_bytes(buf, "null", 4);
        case LUTHON_JSON_BOOL:
            return value->bool_val ? json_write_bytes(buf, "true", 4) : json_write_bytes(buf, "false", 5);
        case LUTHON_JSON_NUMBER:
            return json_write_number(buf, value->num_val);
        case LUTHON_JSON_STRING:
            return json_write_string(buf, value->str_val ? value->str_val : "", value->str_val ? value->str_len : 0);
        case LUTHON_JSON_ARRAY: {
            if (!json_write_char(buf, '[')) return false;
            const LuthonJsonVal *child = value->child;
            bool first = true;
            while (child) {
                if (!first && !json_write_char(buf, ',')) return false;
                first = false;
                if (!json_write_value(buf, child, depth + 1)) return false;
                child = child->next;
            }
            return json_write_char(buf, ']');
        }
        case LUTHON_JSON_OBJECT: {
            if (!json_write_char(buf, '{')) return false;
            const LuthonJsonVal *child = value->child;
            bool first = true;
            while (child) {
                if (!first && !json_write_char(buf, ',')) return false;
                first = false;
                if (!json_write_string(buf, child->key ? child->key : "", child->key ? child->key_len : 0) ||
                    !json_write_char(buf, ':') || !json_write_value(buf, child, depth + 1)) return false;
                child = child->next;
            }
            return json_write_char(buf, '}');
        }
        default:
            return false;
    }
}

char *luthon_json_write(const void *val, size_t *out_len) {
    if (out_len) *out_len = 0;
    if (!val) return NULL;
    LuthonJsonWriteBuffer buf = {0};
    json_write_reserve(&buf, 4096);
    if (!json_write_value(&buf, (const LuthonJsonVal *)val, 0) || !json_write_reserve(&buf, 0)) {
        json_write_free_buffer(&buf);
        return NULL;
    }
    if (out_len) *out_len = buf.len;
    if (buf.data == buf.stack_buf) {
        char *heap = (char *)malloc(buf.len + 1);
        if (heap) memcpy(heap, buf.stack_buf, buf.len + 1);
        return heap;
    }
    return buf.data;
}

void luthon_json_write_free(char *data) {
    free(data);
}

/* =========================================================================
 * Direct Lua 5.1 C API JSON Engine
 * ========================================================================= */

typedef struct lua_State lua_State;

#define LUA_TNIL           0
#define LUA_TBOOLEAN       1
#define LUA_TLIGHTUSERDATA 2
#define LUA_TNUMBER        3
#define LUA_TSTRING        4
#define LUA_TTABLE         5
#define LUA_TFUNCTION      6
#define LUA_TUSERDATA      7
#define LUA_TTHREAD        8

extern int         lua_gettop(lua_State *L);
extern void        lua_settop(lua_State *L, int idx);
extern void        lua_pushvalue(lua_State *L, int idx);
extern int         lua_type(lua_State *L, int idx);
extern int         lua_rawequal(lua_State *L, int idx1, int idx2);
extern double      lua_tonumber(lua_State *L, int idx);
extern ptrdiff_t   lua_tointeger(lua_State *L, int idx);
extern int         lua_toboolean(lua_State *L, int idx);
extern const char *lua_tolstring(lua_State *L, int idx, size_t *len);
extern size_t      lua_objlen(lua_State *L, int idx);
extern void        lua_pushnil(lua_State *L);
extern void        lua_pushnumber(lua_State *L, double n);
extern void        lua_pushinteger(lua_State *L, ptrdiff_t n);
extern void        lua_pushlstring(lua_State *L, const char *s, size_t len);
extern void        lua_pushboolean(lua_State *L, int b);
extern void        lua_createtable(lua_State *L, int narr, int nrec);
extern void        lua_rawgeti(lua_State *L, int idx, int n);
extern void        lua_rawset(lua_State *L, int idx);
extern void        lua_rawseti(lua_State *L, int idx, int n);
extern void        lua_getfield(lua_State *L, int idx, const char *k);
extern void        lua_setfield(lua_State *L, int idx, const char *k);
extern int         lua_getmetatable(lua_State *L, int objindex);
extern int         lua_setmetatable(lua_State *L, int objindex);
extern int         lua_next(lua_State *L, int idx);
extern int         lua_checkstack(lua_State *L, int sz);

#define lua_pop_val(L,n)     lua_settop(L, -(n)-1)
#define lua_istable_val(L,n) (lua_type(L, (n)) == LUA_TTABLE)
#define lua_isnil_val(L,n)   (lua_type(L, (n)) == LUA_TNIL)

static const char *parse_lua_value(lua_State *L, const char *p, const char *end, int depth, int dict_mt_idx, int list_mt_idx, int none_idx);

static const char *parse_string_to_lua(lua_State *L, const char *p, const char *end) {
    if (p >= end || *p != '"') return NULL;
    p++;
    const char *start = p;
    bool has_escape = false;
    while (p < end && *p != '"') {
        if (*p == '\\') {
            has_escape = true;
            p++;
            if (p >= end) return NULL;
        }
        p++;
    }
    if (p >= end || *p != '"') return NULL;

    if (!has_escape) {
        lua_pushlstring(L, start, (size_t)(p - start));
        return p + 1;
    }

    size_t max_len = (size_t)(p - start);
    char stack_buf[1024];
    char *heap_buf = NULL;
    char *buf = stack_buf;
    if (max_len >= sizeof(stack_buf)) {
        heap_buf = (char *)malloc(max_len + 1);
        if (!heap_buf) return NULL;
        buf = heap_buf;
    }

    const char *src = start;
    size_t dst_idx = 0;
    bool ok = true;
    while (src < p) {
        if (*src == '\\') {
            src++;
            switch (*src) {
                case '"':  buf[dst_idx++] = '"'; break;
                case '\\': buf[dst_idx++] = '\\'; break;
                case '/':  buf[dst_idx++] = '/'; break;
                case 'b':  buf[dst_idx++] = '\b'; break;
                case 'f':  buf[dst_idx++] = '\f'; break;
                case 'n':  buf[dst_idx++] = '\n'; break;
                case 'r':  buf[dst_idx++] = '\r'; break;
                case 't':  buf[dst_idx++] = '\t'; break;
                case 'u': {
                    if (src + 4 >= p) { ok = false; break; }
                    unsigned int codepoint = 0;
                    for (int i = 1; i <= 4; i++) {
                        char h = src[i];
                        codepoint <<= 4;
                        if (h >= '0' && h <= '9') codepoint |= (h - '0');
                        else if (h >= 'a' && h <= 'f') codepoint |= (h - 'a' + 10);
                        else if (h >= 'A' && h <= 'F') codepoint |= (h - 'A' + 10);
                        else { ok = false; break; }
                    }
                    if (!ok) break;
                    src += 4;
                    /* Check UTF-16 surrogate pairs */
                    if (codepoint >= 0xD800 && codepoint <= 0xDBFF) {
                        if (src + 6 < p && src[1] == '\\' && src[2] == 'u') {
                            unsigned int low = 0;
                            bool low_ok = true;
                            for (int i = 3; i <= 6; i++) {
                                char h = src[i];
                                low <<= 4;
                                if (h >= '0' && h <= '9') low |= (h - '0');
                                else if (h >= 'a' && h <= 'f') low |= (h - 'a' + 10);
                                else if (h >= 'A' && h <= 'F') low |= (h - 'A' + 10);
                                else { low_ok = false; break; }
                            }
                            if (low_ok && low >= 0xDC00 && low <= 0xDFFF) {
                                codepoint = 0x10000 + (((codepoint - 0xD800) << 10) | (low - 0xDC00));
                                src += 6;
                            }
                        }
                    }
                    if (codepoint <= 0x7F) {
                        buf[dst_idx++] = (char)codepoint;
                    } else if (codepoint <= 0x7FF) {
                        buf[dst_idx++] = (char)(0xC0 | ((codepoint >> 6) & 0x1F));
                        buf[dst_idx++] = (char)(0x80 | (codepoint & 0x3F));
                    } else if (codepoint <= 0xFFFF) {
                        buf[dst_idx++] = (char)(0xE0 | ((codepoint >> 12) & 0x0F));
                        buf[dst_idx++] = (char)(0x80 | ((codepoint >> 6) & 0x3F));
                        buf[dst_idx++] = (char)(0x80 | (codepoint & 0x3F));
                    } else if (codepoint <= 0x10FFFF) {
                        buf[dst_idx++] = (char)(0xF0 | ((codepoint >> 18) & 0x07));
                        buf[dst_idx++] = (char)(0x80 | ((codepoint >> 12) & 0x3F));
                        buf[dst_idx++] = (char)(0x80 | ((codepoint >> 6) & 0x3F));
                        buf[dst_idx++] = (char)(0x80 | (codepoint & 0x3F));
                    } else {
                        ok = false;
                    }
                    break;
                }
                default:
                    buf[dst_idx++] = *src;
                    break;
            }
            src++;
        } else {
            buf[dst_idx++] = *src++;
        }
        if (!ok) break;
    }

    if (ok) {
        lua_pushlstring(L, buf, dst_idx);
    }
    if (heap_buf) free(heap_buf);
    return ok ? p + 1 : NULL;
}

static inline int count_json_elements(const char *p, const char *end, char close_char) {
    int depth = 1;
    int count = 0;
    bool in_str = false;
    const char *prev = p - 1;
    while (p < end && depth > 0) {
        char c = *p;
        if (in_str) {
            if (c == '"') {
                int bs = 0;
                const char *b = p - 1;
                while (b >= prev && *b == '\\') { bs++; b--; }
                if ((bs & 1) == 0) in_str = false;
            }
        } else {
            if (c == '"') {
                in_str = true;
            } else if (c == '[' || c == '{') {
                depth++;
            } else if (c == close_char && depth == 1) {
                return count + 1;
            } else if (c == ']' || c == '}') {
                depth--;
            } else if (c == ',' && depth == 1) {
                count++;
            }
        }
        p++;
    }
    return count > 0 ? count + 1 : 8;
}

static const char *parse_lua_object(lua_State *L, const char *p, const char *end, int depth, int dict_mt_idx, int list_mt_idx, int none_idx) {
    p++;
    p = skip_ws(p, end);
    if (p < end && *p == '}') {
        lua_createtable(L, 0, 0);
        int obj_idx = lua_gettop(L);
        if (dict_mt_idx > 0) {
            lua_pushvalue(L, dict_mt_idx);
            lua_setmetatable(L, obj_idx);
        }
        return p + 1;
    }
    int initial_nrec = 8;
    if (depth == 0) {
        initial_nrec = count_json_elements(p, end, '}');
        if (initial_nrec < 8) initial_nrec = 8;
    }
    lua_createtable(L, 0, initial_nrec);
    int obj_idx = lua_gettop(L);

    while (p < end) {
        if (*p != '"') return NULL;
        p = parse_string_to_lua(L, p, end);
        if (!p) return NULL;

        p = skip_ws(p, end);
        if (p >= end || *p != ':') {
            lua_pop_val(L, 1);
            return NULL;
        }
        p++;
        p = skip_ws(p, end);

        const char *next_v = parse_lua_value(L, p, end, depth + 1, dict_mt_idx, list_mt_idx, none_idx);
        if (!next_v) {
            lua_pop_val(L, 1);
            return NULL;
        }

        lua_rawset(L, obj_idx);

        p = skip_ws(next_v, end);
        if (p < end && *p == ',') {
            p++;
            p = skip_ws(p, end);
            if (p < end && *p == '}') return NULL;
        } else if (p < end && *p == '}') {
            p++;
            break;
        } else {
            return NULL;
        }
    }

    if (dict_mt_idx > 0) {
        lua_pushvalue(L, dict_mt_idx);
        lua_setmetatable(L, obj_idx);
    }
    return p;
}

static const char *parse_lua_array(lua_State *L, const char *p, const char *end, int depth, int dict_mt_idx, int list_mt_idx, int none_idx) {
    p++;
    p = skip_ws(p, end);
    if (p < end && *p == ']') {
        lua_createtable(L, 0, 1);
        int arr_idx = lua_gettop(L);
        lua_pushinteger(L, 0);
        lua_setfield(L, arr_idx, "_len");
        if (list_mt_idx > 0) {
            lua_pushvalue(L, list_mt_idx);
            lua_setmetatable(L, arr_idx);
        }
        return p + 1;
    }
    int initial_narr = 8;
    if (depth == 0) {
        initial_narr = count_json_elements(p, end, ']');
        if (initial_narr < 8) initial_narr = 8;
    }
    lua_createtable(L, initial_narr, 1);
    int arr_idx = lua_gettop(L);

    int idx = 1;
    while (p < end) {
        const char *next_elem = parse_lua_value(L, p, end, depth + 1, dict_mt_idx, list_mt_idx, none_idx);
        if (!next_elem) return NULL;

        lua_rawseti(L, arr_idx, idx++);

        p = skip_ws(next_elem, end);
        if (p < end && *p == ',') {
            p++;
            p = skip_ws(p, end);
            if (p < end && *p == ']') return NULL;
        } else if (p < end && *p == ']') {
            p++;
            break;
        } else {
            return NULL;
        }
    }

    lua_pushinteger(L, idx - 1);
    lua_setfield(L, arr_idx, "_len");
    if (list_mt_idx > 0) {
        lua_pushvalue(L, list_mt_idx);
        lua_setmetatable(L, arr_idx);
    }
    return p;
}

static const char *parse_lua_value(lua_State *L, const char *p, const char *end, int depth, int dict_mt_idx, int list_mt_idx, int none_idx) {
    if (p >= end || depth > LUTHON_JSON_MAX_DEPTH) return NULL;
    lua_checkstack(L, 8);
    p = skip_ws(p, end);
    if (p >= end) return NULL;

    switch (*p) {
        case '{':
            return parse_lua_object(L, p, end, depth, dict_mt_idx, list_mt_idx, none_idx);
        case '[':
            return parse_lua_array(L, p, end, depth, dict_mt_idx, list_mt_idx, none_idx);
        case '"':
            return parse_string_to_lua(L, p, end);
        case 't':
            if (end - p >= 4 && memcmp(p, "true", 4) == 0) {
                lua_pushboolean(L, 1);
                return p + 4;
            }
            return NULL;
        case 'f':
            if (end - p >= 5 && memcmp(p, "false", 5) == 0) {
                lua_pushboolean(L, 0);
                return p + 5;
            }
            return NULL;
        case 'n':
            if (end - p >= 4 && memcmp(p, "null", 4) == 0) {
                if (none_idx > 0) {
                    lua_pushvalue(L, none_idx);
                } else {
                    lua_pushnil(L);
                }
                return p + 4;
            }
            return NULL;
        default: {
            double num = 0;
            int64_t int_val = 0;
            bool is_int = false;
            const char *next_p = parse_number(p, end, &num, &int_val, &is_int);
            if (!next_p) return NULL;
            if (is_int) {
                lua_pushinteger(L, (ptrdiff_t)int_val);
            } else {
                lua_pushnumber(L, num);
            }
            return next_p;
        }
    }
}

int luthon_lua_json_decode(void *L_ptr) {
    lua_State *L = (lua_State *)L_ptr;
    if (lua_gettop(L) < 1) return 0;
    size_t len = 0;
    const char *str = lua_tolstring(L, 1, &len);
    if (!str || len == 0) return 0;

    int dict_mt_idx = (lua_gettop(L) >= 2 && lua_istable_val(L, 2)) ? 2 : 0;
    int list_mt_idx = (lua_gettop(L) >= 3 && lua_istable_val(L, 3)) ? 3 : 0;
    int none_idx    = (lua_gettop(L) >= 4 && !lua_isnil_val(L, 4)) ? 4 : 0;

    const char *end = str + len;
    const char *p = skip_ws(str, end);
    if (p >= end) return 0;

    const char *next_p = parse_lua_value(L, p, end, 0, dict_mt_idx, list_mt_idx, none_idx);
    if (!next_p) return 0;

    next_p = skip_ws(next_p, end);
    if (next_p != end) {
        lua_pop_val(L, 1);
        return 0;
    }
    return 1;
}

static bool lua_json_write_value(lua_State *L, int idx, LuthonJsonWriteBuffer *buf, int depth, int dict_mt_idx, int list_mt_idx, int none_idx) {
    if (depth > LUTHON_JSON_MAX_DEPTH) return false;
    if (idx < 0) idx = lua_gettop(L) + idx + 1;

    if (none_idx > 0 && lua_rawequal(L, idx, none_idx)) {
        return json_write_bytes(buf, "null", 4);
    }

    int t = lua_type(L, idx);
    switch (t) {
        case LUA_TNIL:
            return json_write_bytes(buf, "null", 4);
        case LUA_TBOOLEAN:
            return lua_toboolean(L, idx) ? json_write_bytes(buf, "true", 4) : json_write_bytes(buf, "false", 5);
        case LUA_TNUMBER:
            return json_write_number(buf, lua_tonumber(L, idx));
        case LUA_TSTRING: {
            size_t s_len = 0;
            const char *s = lua_tolstring(L, idx, &s_len);
            return json_write_string(buf, s ? s : "", s_len);
        }
        case LUA_TTABLE: {
            bool is_dict = false;
            bool is_list = false;

            if (lua_getmetatable(L, idx)) {
                if (dict_mt_idx > 0 && lua_rawequal(L, -1, dict_mt_idx)) {
                    is_dict = true;
                } else if (list_mt_idx > 0 && lua_rawequal(L, -1, list_mt_idx)) {
                    is_list = true;
                } else {
                    lua_getfield(L, -1, "__dict__");
                    if (!lua_isnil_val(L, -1)) is_dict = true;
                    lua_pop_val(L, 1);
                    if (!is_dict) {
                        lua_getfield(L, -1, "__list__");
                        if (!lua_isnil_val(L, -1)) is_list = true;
                        lua_pop_val(L, 1);
                    }
                }
                lua_pop_val(L, 1);
            } else {
                lua_getfield(L, idx, "__is_none__");
                if (lua_toboolean(L, -1)) {
                    lua_pop_val(L, 1);
                    return json_write_bytes(buf, "null", 4);
                }
                lua_pop_val(L, 1);
            }

            if (!is_dict && !is_list) {
                lua_getfield(L, idx, "_dict");
                if (!lua_isnil_val(L, -1)) is_dict = true;
                lua_pop_val(L, 1);
            }
            if (!is_dict && !is_list) {
                lua_getfield(L, idx, "__dict__");
                if (!lua_isnil_val(L, -1)) is_dict = true;
                lua_pop_val(L, 1);
            }
            if (!is_dict && !is_list) {
                lua_getfield(L, idx, "_list");
                if (!lua_isnil_val(L, -1)) is_list = true;
                lua_pop_val(L, 1);
            }
            if (!is_dict && !is_list) {
                lua_getfield(L, idx, "_len");
                if (!lua_isnil_val(L, -1)) is_list = true;
                lua_pop_val(L, 1);
            }
            if (!is_dict && !is_list) {
                if (lua_objlen(L, idx) > 0) is_list = true;
                else is_dict = true;
            }

            if (is_list) {
                if (!json_write_char(buf, '[')) return false;
                size_t n = lua_objlen(L, idx);
                if (n == 0) {
                    lua_getfield(L, idx, "_len");
                    if (lua_type(L, -1) == LUA_TNUMBER) {
                        n = (size_t)lua_tointeger(L, -1);
                    }
                    lua_pop_val(L, 1);
                }

                for (size_t i = 1; i <= n; i++) {
                    if (i > 1 && !json_write_char(buf, ',')) return false;
                    lua_rawgeti(L, idx, (int)i);
                    if (!lua_json_write_value(L, -1, buf, depth + 1, dict_mt_idx, list_mt_idx, none_idx)) {
                        lua_pop_val(L, 1);
                        return false;
                    }
                    lua_pop_val(L, 1);
                }
                return json_write_char(buf, ']');
            } else {
                if (!json_write_char(buf, '{')) return false;
                bool first = true;
                lua_pushnil(L);
                char k_buf[64];
                while (lua_next(L, idx) != 0) {
                    const char *k_str = NULL;
                    size_t k_len = 0;
                    bool skip_key = false;

                    int kt = lua_type(L, -2);
                    if (kt == LUA_TSTRING) {
                        k_str = lua_tolstring(L, -2, &k_len);
                        if (k_str && k_str[0] == '_') {
                            if (strcmp(k_str, "_dict") == 0 || strcmp(k_str, "_list") == 0 ||
                                strcmp(k_str, "_len") == 0 || strcmp(k_str, "__class__") == 0 ||
                                strcmp(k_str, "__type") == 0 || strcmp(k_str, "__dict__") == 0) {
                                skip_key = true;
                            }
                        }
                    } else if (none_idx > 0 && lua_rawequal(L, -2, none_idx)) {
                        k_str = "null";
                        k_len = 4;
                    } else if (kt == LUA_TNIL) {
                        k_str = "null";
                        k_len = 4;
                    } else if (kt == LUA_TBOOLEAN) {
                        k_str = lua_toboolean(L, -2) ? "true" : "false";
                        k_len = strlen(k_str);
                    } else if (kt == LUA_TNUMBER) {
                        double num = lua_tonumber(L, -2);
                        if (num == (int64_t)num && num >= -9007199254740992.0 && num <= 9007199254740992.0) {
                            int n = int64_to_str(k_buf, (int64_t)num);
                            k_str = k_buf;
                            k_len = (size_t)n;
                        } else {
                            int n = snprintf(k_buf, sizeof(k_buf), "%.17g", num);
                            k_str = k_buf;
                            k_len = (size_t)n;
                        }
                    } else if (kt == LUA_TTABLE) {
                        lua_getfield(L, -2, "__is_none__");
                        if (lua_toboolean(L, -1)) {
                            k_str = "null";
                            k_len = 4;
                        } else {
                            skip_key = true;
                        }
                        lua_pop_val(L, 1);
                    } else {
                        skip_key = true;
                    }

                    if (!skip_key && k_str) {
                        if (!first && !json_write_char(buf, ',')) {
                            lua_pop_val(L, 2);
                            return false;
                        }
                        first = false;
                        if (!json_write_string(buf, k_str, k_len) || !json_write_char(buf, ':')) {
                            lua_pop_val(L, 2);
                            return false;
                        }
                        if (!lua_json_write_value(L, -1, buf, depth + 1, dict_mt_idx, list_mt_idx, none_idx)) {
                            lua_pop_val(L, 2);
                            return false;
                        }
                    }
                    lua_pop_val(L, 1);
                }
                return json_write_char(buf, '}');
            }
        }
        default:
            return false;
    }
}

int luthon_lua_json_encode(void *L_ptr) {
    lua_State *L = (lua_State *)L_ptr;
    if (lua_gettop(L) < 1) return 0;
    int dict_mt_idx = (lua_gettop(L) >= 2 && lua_istable_val(L, 2)) ? 2 : 0;
    int list_mt_idx = (lua_gettop(L) >= 3 && lua_istable_val(L, 3)) ? 3 : 0;
    int none_idx    = (lua_gettop(L) >= 4 && !lua_isnil_val(L, 4)) ? 4 : 0;

    LuthonJsonWriteBuffer buf = {0};
    json_write_reserve(&buf, 4096);
    if (!lua_json_write_value(L, 1, &buf, 0, dict_mt_idx, list_mt_idx, none_idx)) {
        json_write_free_buffer(&buf);
        return 0;
    }
    if (!json_write_reserve(&buf, 0)) {
        json_write_free_buffer(&buf);
        return 0;
    }

    lua_pushlstring(L, buf.data ? buf.data : "", buf.len);
    json_write_free_buffer(&buf);
    return 1;
}
