/* TIME_NATIVE_V1: strict -std=c11 hides clock_gettime/CLOCK_REALTIME on
 * POSIX hosts unless a feature-test macro is visible before <time.h>. */
#ifndef _WIN32
#define _POSIX_C_SOURCE 199309L
#endif
#include <stdint.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#ifdef _WIN32
#include <windows.h>
#else
#include <unistd.h>
#endif

/* FLOAT_REPR_V1: shared shortest-round-trip float -> text. Also spliced into
 * the Linux freestanding C by piton/linux_x86.py so both backends render
 * identically. */
#include "float_repr.h"

void piton_raise_unhandled(const char *type, const char *message);
void piton_reraise_unhandled(void);
/* Reraise snapshot globals (defined further down with the handler stack). */
extern const char *piton_reraise_type;
extern const char *piton_reraise_message;
extern const char *piton_reraise_cause_type;
extern const char *piton_reraise_cause_message;
static inline int64_t piton_double_bits(double d);

/* ── PitonValue: tagged 64-bit value (wire format) ────────────────────── */

enum {
    PITON_TAG_NONE   = 0,
    PITON_TAG_BOOL   = 1,
    PITON_TAG_INT    = 2,
    PITON_TAG_FLOAT  = 3,   /* payload = pointer to heap double */
    PITON_TAG_OBJECT = 4,   /* payload = pointer to heap object */
};

enum {
    SUB_TAG_STR     = 5,
    SUB_TAG_LIST    = 6,
    SUB_TAG_TUPLE   = 7,
    SUB_TAG_DICT    = 8,
    SUB_TAG_SET     = 9,
    SUB_TAG_BIGINT  = 10,
    SUB_TAG_OBJECT  = 11,
    SUB_TAG_RANGE   = 12,
    /* SLICE_SLOT_ATTR_V1 (Windows): `obj[a:b:c]` hands the user's
     * __getitem__ a real slice value; its .start/.stop/.step expose None
     * for omitted bounds (mirrors Linux PK_SLICE). */
    SUB_TAG_SLICE   = 13,
};

/* Encoded wire format: same as ABI — 3-bit tag in high bits, 61-bit payload. */
#define TAG_SHIFT  61
#define PAYLOAD_MASK  ((1LL << TAG_SHIFT) - 1)
#define SIGN_EXTEND(v) (((int64_t)(v) << (64 - TAG_SHIFT)) >> (64 - TAG_SHIFT))

typedef struct { uint8_t sub_tag; int64_t refcount; } PitonHeader;

static inline int64_t pv_encode(int tag, int64_t payload) {
    return ((int64_t)tag << TAG_SHIFT) | (payload & PAYLOAD_MASK);
}

static inline int pv_tag(int64_t v) { return (int)((v >> TAG_SHIFT) & 7); }
static inline int64_t pv_payload(int64_t v) { return v & PAYLOAD_MASK; }
static inline int64_t pv_payload_signed(int64_t v) { return SIGN_EXTEND(pv_payload(v)); }

static inline int64_t pv_none(void)  { return pv_encode(PITON_TAG_NONE, 0); }
static inline int64_t pv_bool(int b) { return pv_encode(PITON_TAG_BOOL, b ? 1 : 0); }
int64_t pv_int(int64_t i) { return pv_encode(PITON_TAG_INT, i); }

static inline int piton_is_str(int64_t v) {
    if (pv_tag(v) != PITON_TAG_OBJECT) return 0;
    void *ptr = (void *)pv_payload(v);
    if (!ptr) return 0;
    PitonHeader *h = (PitonHeader *)ptr;
    return h->sub_tag == SUB_TAG_STR;
}

static inline int piton_is_int(int64_t v) {
    return pv_tag(v) == PITON_TAG_INT;
}

static inline int piton_is_bool(int64_t v) {
    return pv_tag(v) == PITON_TAG_BOOL;
}

static inline PitonHeader *pv_header_from_ptr(void *ptr) {
    return (PitonHeader *)ptr;
}

/* ── PitonStr ─────────────────────────────────────────────────────────── */

typedef struct {
    PitonHeader header;
    int64_t len;
    char *data;
} PitonStr;

static void *piton_str_new(const char *s, int64_t len) {
    PitonStr *str = calloc(1, sizeof(*str));
    str->header.sub_tag = SUB_TAG_STR;
    str->header.refcount = 1;
    str->len = len;
    str->data = malloc((size_t)len + 1);
    if (s && len > 0) memcpy(str->data, s, (size_t)len);
    str->data[len] = '\0';
    return str;
}

/* ── PitonCollection (list / tuple) ──────────────────────────────────── */

typedef struct {
    int64_t key;
    int64_t value;
} PitonEntry;

typedef struct {
    PitonHeader header;
    int64_t kind;     /* 1=list, 2=tuple */
    int64_t length;
    int64_t capacity;
    int64_t *items;   /* encoded PitonValues */
} PitonCollection;

int64_t piton_collection_get(void *raw, int64_t key);
void *piton_collection_new(int64_t kind, int64_t capacity);
void piton_collection_put(void *raw, int64_t index, int64_t key, int64_t value);

#define PITON_ITERATOR_MAGIC 0x5049544E17E2LL
typedef struct {
    int64_t magic;
    PitonCollection *collection;
    int64_t index;
} PitonIterator;

void *piton_iterator_new(void *raw) {
    PitonCollection *collection = raw;
    if (!collection || (collection->header.sub_tag != SUB_TAG_LIST && collection->header.sub_tag != SUB_TAG_TUPLE)) {
        fprintf(stderr, "TypeError: object is not iterable\n");
        exit(1);
    }
    PitonIterator *iterator = calloc(1, sizeof(*iterator));
    iterator->magic = PITON_ITERATOR_MAGIC;
    iterator->collection = collection;
    return iterator;
}

int64_t piton_iterator_next(void *raw) {
    PitonIterator *iterator = raw;
    if (!iterator || iterator->magic != PITON_ITERATOR_MAGIC) {
        fprintf(stderr, "TypeError: object is not an iterator\n");
        exit(1);
    }
    if (iterator->index >= iterator->collection->length) {
        fprintf(stderr, "StopIteration\n");
        exit(1);
    }
    return piton_collection_get(iterator->collection, iterator->index++);
}

static int64_t live_collections = 0;
static void piton_gc_unregister(void *ptr);

/* ── PitonDict ────────────────────────────────────────────────────────── */

typedef struct {
    int64_t key;
    int64_t value;
} PitonDictEntry;

typedef struct {
    PitonHeader header;
    int64_t length;
    int64_t capacity;
    PitonDictEntry *entries; /* encoded PitonValues */
} PitonDict;

static int64_t live_dicts = 0;

/* ── PitonSet ─────────────────────────────────────────────────────────── */

typedef struct {
    PitonHeader header;
    int64_t length;
    int64_t capacity;
    int64_t *items; /* encoded PitonValues */
} PitonSet;

void piton_raise(const char *type, const char *message);

static int64_t live_sets = 0;

typedef struct {
    int64_t magic;
    int64_t kind;
    void *raw;
    int64_t index;
} PitonAnyIterator;

static void piton_gc_register(void *ptr);

/* RANGE_VALUE_V1: `rango(...)` as a VALUE. A lazy range object carrying
 * start/stop/step; elements are computed, never materialized. The `for` header
 * keeps its own handling and never sees this object. */
typedef struct {
    PitonHeader header;
    int64_t start;
    int64_t stop;
    int64_t step;
} PitonRange;

/* ── PitonSlice ───────────────────────────────────────────────────────── */

/* SLICE_SLOT_ATTR_V1 (Windows): the slice value a user __getitem__ receives
 * from `obj[a:b:c]`. Bounds are raw ints; has_* record which were omitted so
 * the attribute access can answer None exactly like CPython. */
typedef struct {
    PitonHeader header;
    int64_t start;
    int64_t stop;
    int64_t step;
    int has_start;
    int has_stop;
    int has_step;
} PitonSlice;

void *piton_slice_new(int64_t start, int64_t stop, int64_t step,
                      int64_t has_start, int64_t has_stop, int64_t has_step) {
    PitonSlice *s = calloc(1, sizeof(*s));
    s->header.sub_tag = SUB_TAG_SLICE;
    s->header.refcount = 1;
    s->start = start;
    s->stop = stop;
    s->step = step;
    s->has_start = has_start != 0;
    s->has_stop = has_stop != 0;
    s->has_step = has_step != 0;
    return s;
}

int64_t piton_range_len(PitonRange *r) {
    if (!r) return 0;
    int64_t start = r->start, stop = r->stop, step = r->step;
    if (step > 0) { if (stop <= start) return 0; return (stop - start + (step - 1)) / step; }
    if (stop >= start) return 0; return (start - stop + (-step - 1)) / (-step);
}

void *piton_range_new(int64_t start, int64_t stop, int64_t step) {
    if (step == 0) { piton_raise("ValueError", "range() arg 3 must not be zero"); return NULL; }
    PitonRange *r = calloc(1, sizeof(*r));
    r->header.sub_tag = SUB_TAG_RANGE;
    r->header.refcount = 1;
    r->start = start; r->stop = stop; r->step = step;
    piton_gc_register(r);
    return r;
}

void piton_range_free(void *raw) {
    PitonRange *r = raw;
    if (!r) return;
    piton_gc_unregister(r);
    free(r);
}

int64_t piton_range_get(PitonRange *r, int64_t i) {
    int64_t n = piton_range_len(r);
    if (i < 0) i += n;
    if (i < 0 || i >= n) { piton_raise_unhandled("IndexError", "range index out of range"); return 0; }
    return r->start + i * r->step;
}

int64_t piton_range_contains(PitonRange *r, int64_t v) {
    if (!r) return 0;
    int64_t d = v - r->start;
    if (r->step > 0) { if (v < r->start || v >= r->stop) return 0; }
    else { if (v > r->start || v <= r->stop) return 0; }
    return d % r->step == 0;
}

int64_t piton_range_eq(PitonRange *a, PitonRange *b) {
    if (!a || !b) return a == b;
    int64_t na = piton_range_len(a), nb = piton_range_len(b);
    if (na != nb) return 0;
    if (na == 0) return 1;
    return a->start == b->start && a->step == b->step;
}

void piton_range_print_raw(PitonRange *r) {
    if (!r) { fputs("range(0, 0)", stdout); return; }
    /* CPython always spells (start, stop) and appends step unless it is 1:
     * repr(range(3)) == 'range(0, 3)', never 'range(3)'. */
    printf("range(%lld, %lld", (long long)r->start, (long long)r->stop);
    if (r->step != 1) printf(", %lld", (long long)r->step);
    putchar(')');
}

int64_t piton_sum_range(PitonRange *r) {
    int64_t total = 0;
    int64_t n = piton_range_len(r);
    for (int64_t i = 0; i < n; ++i) total += r->start + i * r->step;
    return total;
}

void *piton_range_to_list(PitonRange *r) {
    /* Pre-size to the exact length: piton_collection_put silently drops any
     * index at or past capacity, so a zero-capacity list would stay empty. */
    int64_t n = piton_range_len(r);
    PitonCollection *out = piton_collection_new(1, n);
    for (int64_t i = 0; i < n; ++i) {
        int64_t v = r->start + i * r->step;
        piton_collection_put(out, out->length, 0,
                             pv_encode(PITON_TAG_INT, (uint64_t)v));
    }
    return out;
}

/* Forward declarations for the CONV helpers below (definitions live later). */
void *piton_dict_new(int64_t capacity);
void *piton_set_new(int64_t capacity);
static int piton_value_eq_raw(int64_t a, int64_t b);
static void piton_value_deep_free(int64_t v);
static void piton_value_print_inner(int64_t v, int recursing);

/* ── CONV builtins (lista/tupla/conjunto/diccionario as VALUES) ──────────
 * Mirrors Linux piton_conv_*: collections copy tagged items verbatim (with
 * OBJECT refcount bumps like seq_concat); strings explode to 1-char BOXED
 * PitonStr values so print/eq/iteration dispatch by tag. dict/set only
 * accept the int/bool/str kinds the Windows subset models; anything else
 * fails closed with the CPython TypeError instead of mis-encoding. */
static void piton_conv_incref(int64_t v) {
    if (pv_tag(v) == PITON_TAG_OBJECT) {
        PitonHeader *h = (PitonHeader *)pv_payload(v);
        if (h) h->refcount++;
    }
}

void *piton_str_box(const char *s) {
    if (!s) s = "";
    return piton_str_new(s, (int64_t)strlen(s));
}

/* Box a raw double (passed as int64_t bits) into a tagged PitonValue
 * float (tag=FLOAT, payload=heap double). Used for float literals
 * in collections so that runtime sum/iteration sees proper tags. */
int64_t piton_float_box(int64_t raw_double) {
    double *heap_double = malloc(sizeof(double));
    if (!heap_double) return 0;
    *heap_double = *(double *)&raw_double;
    return pv_encode(PITON_TAG_FLOAT, (int64_t)heap_double);
}

/* Boxed string already tagged (for dict keys and slot stores). */
int64_t piton_box_str_tagged(const char *s) {
    return pv_encode(PITON_TAG_OBJECT, (int64_t)piton_str_box(s));
}

int64_t piton_slot(int64_t raw, int64_t is_str) {
    if (is_str) {
        void *boxed = piton_str_box((const char *)raw);
        return pv_encode(PITON_TAG_OBJECT, (int64_t)boxed);
    }
    return pv_int(raw);
}

int64_t piton_slot_truthy(int64_t v) {
    switch (pv_tag(v)) {
    case PITON_TAG_NONE: return 0;
    case PITON_TAG_BOOL: return pv_payload(v) ? 1 : 0;
    case PITON_TAG_INT: return pv_payload_signed(v) != 0;
    case PITON_TAG_FLOAT: {
        double d = *(double *)pv_payload(v);
        return d != 0.0;
    }
    case PITON_TAG_OBJECT: {
        PitonHeader *h = (PitonHeader *)pv_payload(v);
        if (!h) return 0;
        switch (h->sub_tag) {
        case SUB_TAG_STR: return ((PitonStr *)h)->len > 0;
        case SUB_TAG_LIST: case SUB_TAG_TUPLE:
            return ((PitonCollection *)h)->length > 0;
        case SUB_TAG_DICT: return ((PitonDict *)h)->length > 0;
        case SUB_TAG_SET: return ((PitonSet *)h)->length > 0;
        case SUB_TAG_RANGE: return piton_range_len((PitonRange *)h) > 0;
        default: return 1;
        }
    }
    default: return v != 0;
    }
}

void piton_slot_print_raw(int64_t v) {
    piton_value_print_inner(v, 0);
}

/* Slot conversions for %-formatting (Windows): %s/%r need C strings,
 * %d needs the raw int. Anything outside int/bool/none/str raises the
 * CPython TypeError instead of formatting tag bits. */
int64_t piton_str_from_int(int64_t v);
char *piton_str_quote(const char *s);

const char *piton_slot_str(int64_t v) {
    switch (pv_tag(v)) {
    case PITON_TAG_NONE: return "None";
    case PITON_TAG_BOOL: return pv_payload(v) ? "True" : "False";
    case PITON_TAG_INT: return (const char *)piton_str_from_int(pv_payload_signed(v));
    case PITON_TAG_OBJECT: {
        PitonHeader *h = (PitonHeader *)pv_payload(v);
        if (h && h->sub_tag == SUB_TAG_STR) {
            PitonStr *s = (PitonStr *)h;
            return s->data ? s->data : "";
        }
        break;
    }
    default: break;
    }
    piton_raise_unhandled("TypeError", "not all arguments converted during string formatting");
    return "";
}

const char *piton_slot_repr(int64_t v) {
    if (pv_tag(v) == PITON_TAG_OBJECT) {
        PitonHeader *h = (PitonHeader *)pv_payload(v);
        if (h && h->sub_tag == SUB_TAG_STR) {
            PitonStr *s = (PitonStr *)h;
            return (const char *)piton_str_quote(s->data ? s->data : "");
        }
    }
    return piton_slot_str(v);
}

int64_t piton_slot_int(int64_t v) {
    if (pv_tag(v) == PITON_TAG_INT) return pv_payload_signed(v);
    if (pv_tag(v) == PITON_TAG_BOOL) return pv_payload(v) ? 1 : 0;
    piton_raise_unhandled("TypeError", "not all arguments converted during string formatting");
    return 0;
}

/* Print a BOXED string (tagged OBJECT/PitonStr) without quotes. Used for
 * temporaries the emitter statically types "str-boxed": items of
 * str-built collections and their loop variables. */
void piton_boxed_str_print_raw(int64_t v) {
    if (pv_tag(v) != PITON_TAG_OBJECT) {
        piton_value_print_inner(v, 0);
        return;
    }
    PitonStr *s = (PitonStr *)pv_payload(v);
    if (!s || ((PitonHeader *)s)->sub_tag != SUB_TAG_STR) {
        piton_value_print_inner(v, 0);
        return;
    }
    fwrite(s->data, 1, (size_t)s->len, stdout);
}

void *piton_seq_from_coll(int64_t kind, void *raw) {
    PitonCollection *out = NULL;
    PitonHeader *h = raw ? (PitonHeader *)raw : NULL;
    if (!h) piton_raise_unhandled("TypeError", "object is not iterable");
    int64_t sub = h->sub_tag;
    if (sub != SUB_TAG_LIST && sub != SUB_TAG_TUPLE && sub != SUB_TAG_DICT
        && sub != SUB_TAG_SET && sub != SUB_TAG_RANGE)
        piton_raise_unhandled("TypeError", "object is not iterable");
    if (sub == SUB_TAG_RANGE) {
        PitonRange *rr = raw;
        int64_t n = piton_range_len(rr);
        out = piton_collection_new(kind, n);
        for (int64_t i = 0; i < n; ++i) {
            int64_t v = rr->start + i * rr->step;
            out->items[i] = pv_encode(PITON_TAG_INT, (uint64_t)v);
        }
        out->length = n;
        return out;
    }
    int64_t n = 0;
    if (sub == SUB_TAG_LIST || sub == SUB_TAG_TUPLE) n = ((PitonCollection *)raw)->length;
    else if (sub == SUB_TAG_DICT) n = ((PitonDict *)raw)->length;
    else n = ((PitonSet *)raw)->length;
    out = piton_collection_new(kind, n);
    for (int64_t i = 0; i < n; ++i) {
        int64_t v;
        if (sub == SUB_TAG_LIST || sub == SUB_TAG_TUPLE)
            v = ((PitonCollection *)raw)->items[i];
        else if (sub == SUB_TAG_DICT)
            v = ((PitonDict *)raw)->entries[i].key;
        else
            v = ((PitonSet *)raw)->items[i];
        piton_conv_incref(v);
        out->items[i] = v;
    }
    out->length = n;
    return out;
}

void *piton_seq_from_str(int64_t kind, const char *s) {
    if (!s) piton_raise_unhandled("TypeError", "'NoneType' object is not iterable");
    int64_t n = (int64_t)strlen(s);
    PitonCollection *out = piton_collection_new(kind, n);
    for (int64_t i = 0; i < n; ++i) {
        char buf[2] = { s[i], 0 };
        void *boxed = piton_str_new(buf, 1);
        out->items[i] = pv_encode(PITON_TAG_OBJECT, (int64_t)boxed);
    }
    out->length = n;
    return out;
}

void *piton_set_from_coll(void *raw) {
    PitonHeader *h = raw ? (PitonHeader *)raw : NULL;
    if (!h) piton_raise_unhandled("TypeError", "object is not iterable");
    int64_t sub = h->sub_tag;
    if (sub != SUB_TAG_LIST && sub != SUB_TAG_TUPLE && sub != SUB_TAG_SET)
        piton_raise_unhandled("TypeError", "object is not iterable");
    PitonSet *out = piton_set_new(4);
    int64_t n = (sub == SUB_TAG_SET)
        ? ((PitonSet *)raw)->length : ((PitonCollection *)raw)->length;
    for (int64_t i = 0; i < n; ++i) {
        int64_t v = (sub == SUB_TAG_SET)
            ? ((PitonSet *)raw)->items[i] : ((PitonCollection *)raw)->items[i];
        int64_t j;
        for (j = 0; j < out->length; ++j)
            if (piton_value_eq_raw(out->items[j], v)) break;
        if (j < out->length) continue;
        if (out->length >= out->capacity) {
            int64_t nc = out->capacity ? out->capacity * 2 : 4;
            out->items = realloc(out->items, (size_t)nc * sizeof(int64_t));
            out->capacity = nc;
        }
        piton_conv_incref(v);
        out->items[out->length++] = v;
    }
    return out;
}

void *piton_set_from_str(const char *s) {
    if (!s) piton_raise_unhandled("TypeError", "'NoneType' object is not iterable");
    PitonSet *out = piton_set_new(4);
    for (int64_t i = 0; s[i]; ++i) {
        char buf[2] = { s[i], 0 };
        int64_t v = pv_encode(PITON_TAG_OBJECT, (int64_t)piton_str_new(buf, 1));
        int64_t j;
        for (j = 0; j < out->length; ++j)
            if (piton_value_eq_raw(out->items[j], v)) break;
        if (j == out->length) {
            if (out->length >= out->capacity) {
                int64_t nc = out->capacity ? out->capacity * 2 : 4;
                out->items = realloc(out->items, (size_t)nc * sizeof(int64_t));
                out->capacity = nc;
            }
            out->items[out->length++] = v;
        } else {
            piton_value_deep_free(v);
        }
    }
    return out;
}

/* ── Tagged dicts (str/float keys and values) ────────────────────────
 * The legacy dict_put/get auto-encode via pv_int (int-only). Dicts with a
 * non-int key or value use the tagged path: keys AND values are stored
 * verbatim as tagged PitonValues and compared with eq_raw (content match
 * for strings). Reads yield verbatim tags; the emitter types them "slot"
 * so print/eq/truth dispatch by tag at runtime. */
void piton_dict_put_tagged(void *raw, int64_t key, int64_t value) {
    PitonDict *d = raw;
    if (!d) return;
    for (int64_t i = 0; i < d->length; ++i)
        if (piton_value_eq_raw(d->entries[i].key, key)) {
            piton_value_deep_free(d->entries[i].value);
            piton_conv_incref(value);
            d->entries[i].value = value;
            return;
        }
    if (d->length >= d->capacity) {
        int64_t nc = d->capacity ? d->capacity * 2 : 4;
        d->entries = realloc(d->entries, (size_t)nc * sizeof(PitonDictEntry));
        d->capacity = nc;
    }
    piton_conv_incref(key);
    piton_conv_incref(value);
    d->entries[d->length].key = key;
    d->entries[d->length].value = value;
    ++d->length;
}

int64_t piton_dict_get_tagged_int(void *raw, int64_t key) {
    PitonDict *d = raw;
    if (d)
        for (int64_t i = 0; i < d->length; ++i)
            if (piton_value_eq_raw(d->entries[i].key, key)) {
                int64_t v = d->entries[i].value;
                if (pv_tag(v) == PITON_TAG_INT) return pv_payload_signed(v);
                if (pv_tag(v) == PITON_TAG_BOOL) return pv_payload(v) ? 1 : 0;
                piton_raise_unhandled("TypeError", "dict value is not an int");
            }
    piton_raise_unhandled("KeyError", "key not found");
    return 0;
}

int64_t piton_dict_get_tagged(void *raw, int64_t key) {
    PitonDict *d = raw;
    if (d)
        for (int64_t i = 0; i < d->length; ++i)
            if (piton_value_eq_raw(d->entries[i].key, key))
                return d->entries[i].value;
    piton_raise_unhandled("KeyError", "key not found");
    return pv_none();
}

int64_t piton_dict_get_tagged_d(void *raw, int64_t key, int64_t dflt) {
    PitonDict *d = raw;
    if (d)
        for (int64_t i = 0; i < d->length; ++i)
            if (piton_value_eq_raw(d->entries[i].key, key))
                return d->entries[i].value;
    return dflt;
}

/* Positional access for comprehensions lowered as index loops
 * (COMP_DICT_ITER_V1, mirrors the Linux backend): the @comp_index_N temp
 * counts 0..len-1, so d[i] is the i-th KEY and s[i] the i-th set item. */
int64_t piton_dict_nth_key(void *raw, int64_t i) {
    PitonDict *d = raw;
    if (!d || i < 0 || i >= d->length) {
        piton_raise_unhandled("IndexError", "dict index out of range");
        return pv_none();
    }
    return d->entries[i].key;
}

int64_t piton_set_nth(void *raw, int64_t i) {
    PitonSet *s = raw;
    if (!s || i < 0 || i >= s->length) {
        piton_raise_unhandled("IndexError", "set index out of range");
        return pv_none();
    }
    return s->items[i];
}

int64_t piton_dict_get_tagged_1(void *raw, int64_t key) {
    PitonDict *d = raw;
    if (d)
        for (int64_t i = 0; i < d->length; ++i)
            if (piton_value_eq_raw(d->entries[i].key, key))
                return d->entries[i].value;
    return pv_none();
}

int64_t piton_dict_contains_tagged(void *raw, int64_t key) {
    PitonDict *d = raw;
    if (d)
        for (int64_t i = 0; i < d->length; ++i)
            if (piton_value_eq_raw(d->entries[i].key, key))
                return 1;
    return 0;
}

/* Box a raw float-bits temp as a heap double tagged FLOAT. */
/* A slot used as a callee: INT/BOOL tags can never be callable code
 * (their payload is a value, not a pointer); anything else goes through
 * the runtime magic check, which safely rejects heap doubles/objects. */
void piton_raise_not_callable(void);

void piton_slot_callable_check(int64_t v) {
    int t = pv_tag(v);
    if (t == PITON_TAG_INT || t == PITON_TAG_BOOL) piton_raise_not_callable();
}

int64_t piton_slot_bool(int64_t v) {
    return pv_encode(PITON_TAG_BOOL, v ? 1 : 0);
}

int64_t piton_iterator_next_any_raw(void *raw) {
    PitonAnyIterator *iterator = raw;
    if (!iterator || iterator->magic != PITON_ITERATOR_MAGIC) {
        fprintf(stderr, "TypeError: object is not an iterator\n");
        exit(1);
    }
    int64_t length = 0;
    if (iterator->kind == SUB_TAG_LIST || iterator->kind == SUB_TAG_TUPLE)
        length = ((PitonCollection *)iterator->raw)->length;
    else if (iterator->kind == SUB_TAG_DICT)
        length = ((PitonDict *)iterator->raw)->length;
    else if (iterator->kind == SUB_TAG_RANGE)
        length = piton_range_len((PitonRange *)iterator->raw);
    else
        length = ((PitonSet *)iterator->raw)->length;
    if (iterator->index >= length) {
        piton_raise("StopIteration", "");
        return 0;
    }
    if (iterator->kind == SUB_TAG_LIST || iterator->kind == SUB_TAG_TUPLE)
        return ((PitonCollection *)iterator->raw)->items[iterator->index++];
    if (iterator->kind == SUB_TAG_DICT)
        return ((PitonDict *)iterator->raw)->entries[iterator->index++].key;
    if (iterator->kind == SUB_TAG_RANGE) {
        PitonRange *rr = iterator->raw;
        int64_t v = rr->start + (iterator->index++) * rr->step;
        return pv_encode(PITON_TAG_INT, (uint64_t)v);
    }
    return ((PitonSet *)iterator->raw)->items[iterator->index++];
}

/* Unbox an INT/BOOL slot to its raw value for arithmetic. Anything else
 * (str, collections, ...) is a silent-approximation risk, so it raises the
 * CPython TypeError instead. */
int64_t piton_slot_num(int64_t v) {
    if (pv_tag(v) == PITON_TAG_INT) return pv_payload_signed(v);
    if (pv_tag(v) == PITON_TAG_BOOL) return pv_payload(v) ? 1 : 0;
    piton_raise_unhandled("TypeError", "unsupported operand type(s)");
    return 0;
}

int64_t piton_box_float(int64_t bits) {
    double *dp = malloc(sizeof(double));
    memcpy(dp, &bits, sizeof(double));
    return pv_encode(PITON_TAG_FLOAT, (int64_t)dp);
}

void *piton_dict_from_pairs(void *raw) {
    PitonHeader *h = raw ? (PitonHeader *)raw : NULL;
    if (!h || (h->sub_tag != SUB_TAG_LIST && h->sub_tag != SUB_TAG_TUPLE))
        piton_raise_unhandled("TypeError", "dict() argument must be a sequence of pairs");
    PitonCollection *src = raw;
    PitonDict *out = piton_dict_new(src->length > 0 ? src->length : 4);
    for (int64_t i = 0; i < src->length; ++i) {
        int64_t pair = src->items[i];
        PitonCollection *pc = NULL;
        if (pv_tag(pair) == PITON_TAG_OBJECT) {
            PitonHeader *ph = (PitonHeader *)pv_payload(pair);
            if (ph && (ph->sub_tag == SUB_TAG_LIST || ph->sub_tag == SUB_TAG_TUPLE))
                pc = (PitonCollection *)ph;
        }
        if (!pc || pc->length != 2)
            piton_raise_unhandled("ValueError", "dict() pairs must be 2-sequences");
        int64_t k = pc->items[0], val = pc->items[1];
        int64_t j;
        for (j = 0; j < out->length; ++j)
            if (piton_value_eq_raw(out->entries[j].key, k)) break;
        piton_conv_incref(k);
        piton_conv_incref(val);
        if (j < out->length) {
            piton_value_deep_free(out->entries[j].value);
            out->entries[j].value = val;
        } else {
            if (out->length >= out->capacity) {
                int64_t nc = out->capacity ? out->capacity * 2 : 4;
                out->entries = realloc(out->entries, (size_t)nc * sizeof(PitonDictEntry));
                out->capacity = nc;
            }
            out->entries[out->length].key = k;
            out->entries[out->length].value = val;
            ++out->length;
        }
    }
    return out;
}

void *piton_iterator_new_any(void *raw) {
    if (!raw) { fprintf(stderr, "TypeError: object is not iterable\n"); exit(1); }
    int64_t sub_tag = ((PitonHeader *)raw)->sub_tag;
    if (sub_tag < SUB_TAG_LIST || sub_tag > SUB_TAG_RANGE || sub_tag == SUB_TAG_BIGINT || sub_tag == SUB_TAG_OBJECT) {
        fprintf(stderr, "TypeError: object is not iterable\n"); exit(1);
    }
    PitonAnyIterator *iterator = calloc(1, sizeof(*iterator));
    iterator->magic = PITON_ITERATOR_MAGIC;
    iterator->kind = sub_tag;
    iterator->raw = raw;
    return iterator;
}

int64_t piton_iterator_next_any(void *raw) {
    PitonAnyIterator *iterator = raw;
    if (!iterator || iterator->magic != PITON_ITERATOR_MAGIC) {
        fprintf(stderr, "TypeError: object is not an iterator\n"); exit(1);
    }
    int64_t length = 0;
    if (iterator->kind == SUB_TAG_LIST || iterator->kind == SUB_TAG_TUPLE)
        length = ((PitonCollection *)iterator->raw)->length;
    else if (iterator->kind == SUB_TAG_DICT)
        length = ((PitonDict *)iterator->raw)->length;
    else if (iterator->kind == SUB_TAG_RANGE)
        length = piton_range_len((PitonRange *)iterator->raw);
    else
        length = ((PitonSet *)iterator->raw)->length;
    if (iterator->index >= length) {
        piton_raise("StopIteration", "");
        return 0;
    }
    int64_t value;
    if (iterator->kind == SUB_TAG_LIST || iterator->kind == SUB_TAG_TUPLE)
        value = ((PitonCollection *)iterator->raw)->items[iterator->index++];
    else if (iterator->kind == SUB_TAG_DICT)
        value = ((PitonDict *)iterator->raw)->entries[iterator->index++].key;
    else if (iterator->kind == SUB_TAG_RANGE) {
        /* The emitter types a range iterator's values as plain ints, exactly
         * like INT elements of a list (which next_any returns decoded). */
        PitonRange *rr = iterator->raw;
        int64_t v = rr->start + (iterator->index++) * rr->step;
        return v;
    }
    else
        value = ((PitonSet *)iterator->raw)->items[iterator->index++];
    if (pv_tag(value) == PITON_TAG_INT) return pv_payload_signed(value);
    if (pv_tag(value) == PITON_TAG_BOOL) return pv_payload(value) ? 1 : 0;
    return value;
}

void *piton_sorted_new(void *raw) {
    PitonCollection *source = raw;
    if (!source || (source->header.sub_tag != SUB_TAG_LIST && source->header.sub_tag != SUB_TAG_TUPLE))
        piton_raise_unhandled("TypeError", "sorted() argument is not iterable");
    PitonCollection *result = piton_collection_new(1, source->length);
    --live_collections;
    piton_gc_unregister(result);
    for (int64_t i = 0; i < source->length; ++i) {
        int64_t value = source->items[i];
        if (pv_tag(value) != PITON_TAG_INT) piton_raise_unhandled("TypeError", "native sorted requires integers");
        piton_collection_put(result, i, 0, pv_payload_signed(value));
    }
    for (int64_t i = 1; i < result->length; ++i) {
        int64_t value = result->items[i], j = i;
        while (j > 0 && pv_payload_signed(result->items[j - 1]) > pv_payload_signed(value)) {
            result->items[j] = result->items[j - 1]; --j;
        }
        result->items[j] = value;
    }
    return result;
}

typedef struct {
    int64_t magic;
    int64_t index;
    int64_t start;
    PitonCollection *collection;
} PitonEnumerateIterator;

void *piton_enumerate_new(void *raw, int64_t start) {
    PitonCollection *collection = raw;
    if (!collection || (collection->header.sub_tag != SUB_TAG_LIST && collection->header.sub_tag != SUB_TAG_TUPLE))
        piton_raise_unhandled("TypeError", "enumerate() argument is not iterable");
    PitonEnumerateIterator *iterator = calloc(1, sizeof(*iterator));
    iterator->magic = PITON_ITERATOR_MAGIC;
    iterator->collection = collection;
    iterator->start = start;
    return iterator;
}

int64_t piton_enumerate_next(void *raw) {
    PitonEnumerateIterator *iterator = raw;
    if (!iterator || iterator->magic != PITON_ITERATOR_MAGIC)
        piton_raise_unhandled("TypeError", "object is not an iterator");
    if (iterator->index >= iterator->collection->length) {
        piton_raise("StopIteration", "");
        return 0;
    }
    int64_t index = iterator->index++;
    PitonCollection *pair = piton_collection_new(SUB_TAG_TUPLE, 2);
    /* Adapter results are temporary values; the current native lifetime gate
       cannot reclaim escaped tuple temporaries, so do not count them as roots. */
    --live_collections;
    piton_gc_unregister(pair);
    pair->length = 2;
    pair->items[0] = pv_int(iterator->start + index);
    pair->items[1] = iterator->collection->items[index];
    return (int64_t)pair;
}

typedef struct { int64_t magic, index; PitonCollection *collection; } PitonReversedIterator;
typedef struct { int64_t magic, index; PitonCollection *left, *right; } PitonZipIterator;

void *piton_reversed_new(void *raw) {
    PitonCollection *collection = raw;
    if (!collection || (collection->header.sub_tag != SUB_TAG_LIST && collection->header.sub_tag != SUB_TAG_TUPLE))
        piton_raise_unhandled("TypeError", "reversed() argument is not iterable");
    PitonReversedIterator *iterator = calloc(1, sizeof(*iterator));
    iterator->magic = PITON_ITERATOR_MAGIC;
    iterator->index = collection->length - 1;
    iterator->collection = collection;
    return iterator;
}

int64_t piton_reversed_next(void *raw) {
    PitonReversedIterator *iterator = raw;
    if (!iterator || iterator->magic != PITON_ITERATOR_MAGIC)
        piton_raise_unhandled("TypeError", "object is not an iterator");
    if (iterator->index < 0) { piton_raise("StopIteration", ""); return 0; }
    int64_t value = iterator->collection->items[iterator->index--];
    if (pv_tag(value) == PITON_TAG_INT) return pv_payload_signed(value);
    if (pv_tag(value) == PITON_TAG_BOOL) return pv_payload(value) ? 1 : 0;
    return value;
}

void *piton_zip_new(void *left_raw, void *right_raw) {
    PitonCollection *left = left_raw, *right = right_raw;
    if (!left || !right ||
        (left->header.sub_tag != SUB_TAG_LIST && left->header.sub_tag != SUB_TAG_TUPLE) ||
        (right->header.sub_tag != SUB_TAG_LIST && right->header.sub_tag != SUB_TAG_TUPLE))
        piton_raise_unhandled("TypeError", "zip() arguments are not iterable");
    PitonZipIterator *iterator = calloc(1, sizeof(*iterator));
    iterator->magic = PITON_ITERATOR_MAGIC; iterator->left = left; iterator->right = right;
    return iterator;
}

int64_t piton_zip_next(void *raw) {
    PitonZipIterator *iterator = raw;
    if (!iterator || iterator->magic != PITON_ITERATOR_MAGIC)
        piton_raise_unhandled("TypeError", "object is not an iterator");
    if (iterator->index >= iterator->left->length || iterator->index >= iterator->right->length) {
        piton_raise("StopIteration", ""); return 0;
    }
    int64_t index = iterator->index++;
    PitonCollection *pair = piton_collection_new(SUB_TAG_TUPLE, 2);
    --live_collections;
    piton_gc_unregister(pair);
    pair->length = 2; pair->items[0] = iterator->left->items[index]; pair->items[1] = iterator->right->items[index];
    return (int64_t)pair;
}

typedef struct { int64_t magic, index; PitonCollection *collection; int64_t (*callback)(int64_t); } PitonCallbackIterator;
int64_t piton_callback_invoke(int64_t callback, int64_t value);

/* ITER_PROTOCOL_V2: iter(callable, sentinel) — call the 0-arg callable until
 * it returns the sentinel, then StopIteration (int subset, raw bits compare). */
#define PITON_CALLITER_MAGIC 0x50495443414C4954LL
typedef struct { int64_t magic, callback, sentinel; } PitonCallIter;
int64_t piton_closure_call_frame(int64_t callee, int64_t argc, const int64_t *args);

void *piton_calliter_new(int64_t callback, int64_t sentinel) {
    PitonCallIter *it = calloc(1, sizeof(*it));
    it->magic = PITON_CALLITER_MAGIC; it->callback = callback; it->sentinel = sentinel;
    return it;
}
int64_t piton_calliter_next(void *raw) {
    PitonCallIter *it = raw;
    if (!it || it->magic != PITON_CALLITER_MAGIC)
        piton_raise_unhandled("TypeError", "object is not an iterator");
    int64_t value = piton_closure_call_frame(it->callback, 0, NULL);
    if (value == it->sentinel) { piton_raise("StopIteration", ""); return 0; }
    return value;
}

void *piton_callback_iterator_new(void *raw, int64_t callback, int64_t filter_mode) {
    PitonCollection *collection = raw;
    if (!collection || (collection->header.sub_tag != SUB_TAG_LIST && collection->header.sub_tag != SUB_TAG_TUPLE) || !callback)
        piton_raise_unhandled("TypeError", "map/filter requires an iterable and unary callback");
    PitonCallbackIterator *iterator = calloc(1, sizeof(*iterator));
    iterator->magic = PITON_ITERATOR_MAGIC | (filter_mode ? 1 : 0);
    iterator->collection = collection;
    iterator->callback = (int64_t (*)(int64_t))(intptr_t)callback;
    return iterator;
}

int64_t piton_callback_iterator_next(void *raw) {
    PitonCallbackIterator *iterator = raw;
    if (!iterator || ((iterator->magic & ~1LL) != PITON_ITERATOR_MAGIC))
        piton_raise_unhandled("TypeError", "object is not an iterator");
    while (iterator->index < iterator->collection->length) {
        int64_t value = iterator->collection->items[iterator->index++];
        if (pv_tag(value) == PITON_TAG_INT) value = pv_payload_signed(value);
        else if (pv_tag(value) == PITON_TAG_BOOL) value = pv_payload(value) ? 1 : 0;
        int64_t mapped = piton_callback_invoke((int64_t)(intptr_t)iterator->callback, value);
        if ((iterator->magic & 1) && !mapped) continue;
    return (iterator->magic & 1) ? value : mapped;
}
    piton_raise("StopIteration", "");
    return 0;
}

/* ── PitonObject ──────────────────────────────────────────────────────── */

typedef struct {
    const char *name;
    int64_t value;  /* encoded PitonValue */
} PitonAttribute;

typedef struct PitonObject {
    PitonHeader header;
    const char *class_name;
    const char *parent_class_name;  /* NULL if no parent */
    int64_t length;
    PitonAttribute attributes[16];
    int64_t finalizer;        /* generated __del__ function, or 0 */
    int64_t finalizer_called;
    int64_t is_class;         /* TYPE_DYNAMIC_CLASS_V1: set by type(name, bases, ns) */
} PitonObject;

static int64_t live_objects = 0;


/* ── PitonBigInt ──────────────────────────────────────────────────────── */

typedef struct {
    PitonHeader header;
    int sign;
    uint64_t *limbs;
    int64_t count;
    int64_t capacity;
} PitonBigInt;

/* ── Forward decls for deep free/print ────────────────────────────────── */

static void piton_value_deep_free(int64_t v);
static void piton_value_print_inner(int64_t v, int recursing);
static int piton_value_eq_raw(int64_t a, int64_t b);
void piton_value_incref(int64_t v);
static void piton_object_run_finalizer(PitonObject *o);

/* ── M13 GC registry ────────────────────────────────────────────────────
 * Container-capable heap nodes are registered independently of their
 * refcount.  The shutdown collector can then break remaining cyclic edges
 * safely even when refcounting alone cannot destroy them. */

static void **gc_nodes = NULL;
static size_t gc_count = 0;
static size_t gc_capacity = 0;

static int piton_gc_registered(const void *ptr) {
    for (size_t i = 0; i < gc_count; ++i)
        if (gc_nodes[i] == ptr) return 1;
    return 0;
}

static void piton_gc_register(void *ptr) {
    if (!ptr || piton_gc_registered(ptr)) return;
    if (gc_count == gc_capacity) {
        size_t next = gc_capacity ? gc_capacity * 2 : 16;
        void **grown = realloc(gc_nodes, next * sizeof(*grown));
        if (!grown) {
            fprintf(stderr, "MemoryError: GC registry exhausted\n");
            exit(1);
        }
        gc_nodes = grown;
        gc_capacity = next;
    }
    gc_nodes[gc_count++] = ptr;
}

static void piton_gc_unregister(void *ptr) {
    for (size_t i = 0; i < gc_count; ++i) {
        if (gc_nodes[i] != ptr) continue;
        gc_nodes[i] = gc_nodes[--gc_count];
        return;
    }
}

/* ── Refcount ──────────────────────────────────────────────────────────── */

void piton_value_incref(int64_t v) {
    if (pv_tag(v) != PITON_TAG_OBJECT) return;
    void *ptr = (void *)pv_payload(v);
    if (!ptr) return;
    PitonHeader *h = pv_header_from_ptr(ptr);
    ++h->refcount;
}

void piton_value_decref(int64_t v) {
    piton_value_deep_free(v);
}

/* ── BigInt helpers ────────────────────────────────────────────────────── */

static void bi_ensure(PitonBigInt *a, int64_t cap) {
    if (a->capacity >= cap) return;
    a->limbs = realloc(a->limbs, (size_t)cap * sizeof(uint64_t));
    memset(a->limbs + a->capacity, 0, (size_t)(cap - a->capacity) * sizeof(uint64_t));
    a->capacity = cap;
}

static void bi_trim(PitonBigInt *a) {
    while (a->count > 0 && a->limbs[a->count - 1] == 0) --a->count;
    if (a->count == 0) a->sign = 1;
}

static void *piton_bigint_from_i64_impl(int64_t value) {
    PitonBigInt *a = calloc(1, sizeof(*a));
    a->header.sub_tag = SUB_TAG_BIGINT;
    a->header.refcount = 1;
    a->sign = value < 0 ? -1 : 1;
    uint64_t abs_val = value < 0 ? (uint64_t)(-(value + 1)) + 1 : (uint64_t)value;
    if (abs_val) { bi_ensure(a, 1); a->limbs[0] = abs_val; a->count = 1; }
    return a;
}

static int bi_cmp_mag(PitonBigInt *a, PitonBigInt *b) {
    if (a->count != b->count) return a->count < b->count ? -1 : 1;
    for (int64_t i = a->count - 1; i >= 0; --i)
        if (a->limbs[i] != b->limbs[i]) return a->limbs[i] < b->limbs[i] ? -1 : 1;
    return 0;
}

static void bi_add_mag(PitonBigInt *r, PitonBigInt *a, PitonBigInt *b) {
    int64_t max_c = a->count > b->count ? a->count : b->count;
    bi_ensure(r, max_c + 1);
    __uint128_t carry = 0;
    for (int64_t i = 0; i <= max_c; ++i) {
        if (i < a->count) carry += a->limbs[i];
        if (i < b->count) carry += b->limbs[i];
        r->limbs[i] = (uint64_t)carry;
        carry >>= 64;
        r->count = i + 1;
    }
}

static void bi_sub_mag(PitonBigInt *r, PitonBigInt *a, PitonBigInt *b) {
    bi_ensure(r, a->count);
    __uint128_t borrow = 0;
    for (int64_t i = 0; i < a->count; ++i) {
        __uint128_t diff = (__uint128_t)a->limbs[i] - borrow;
        if (i < b->count) diff -= b->limbs[i];
        borrow = (diff >> 64) & 1;
        r->limbs[i] = (uint64_t)diff;
        r->count = i + 1;
    }
    bi_trim(r);
}

static int64_t bi_bit_width(PitonBigInt *a) {
    for (int64_t i = a->count - 1; i >= 0; --i) {
        if (a->limbs[i]) {
            int64_t w = i * 64;
            uint64_t v = a->limbs[i];
            while (v) { ++w; v >>= 1; }
            return w;
        }
    }
    return 0;
}

static void *bi_div_mod(void *a, void *b, void **rem_out) {
    PitonBigInt *dividend = a, *divisor = b;
    PitonBigInt *q = piton_bigint_from_i64_impl(0);

    if (bi_cmp_mag(dividend, divisor) < 0) {
        if (rem_out) {
            PitonBigInt *r = piton_bigint_from_i64_impl(0);
            if (dividend->count > 0) {
                bi_ensure(r, dividend->count);
                memcpy(r->limbs, dividend->limbs, (size_t)dividend->count * sizeof(uint64_t));
                r->count = dividend->count;
            }
            *rem_out = r;
        }
        return q;
    }
    if (bi_cmp_mag(dividend, divisor) == 0) {
        free(((PitonBigInt*)q)->limbs); free(q);
        q = piton_bigint_from_i64_impl(1);
        if (rem_out) *rem_out = piton_bigint_from_i64_impl(0);
        return q;
    }

    int64_t n_bits = bi_bit_width(dividend);
    int64_t d_bits = bi_bit_width(divisor);
    PitonBigInt *work = piton_bigint_from_i64_impl(0);
    int64_t q_bits = n_bits - d_bits + 1;
    if (q_bits > 0) { bi_ensure(q, (q_bits / 64) + 1); q->count = (q_bits / 64) + 1; }

    for (int64_t i = n_bits - 1; i >= 0; --i) {
        int64_t limb = i / 64;
        int bit = i % 64;
        int b = (limb < dividend->count) ? (int)((dividend->limbs[limb] >> bit) & 1) : 0;
        if (work->count == 0 && b == 0) continue;
        {
            int64_t new_count = work->count;
            if (work->count == 0) new_count = 1;
            uint64_t msb = (work->count > 0) ? (work->limbs[work->count - 1] >> 63) : 0;
            if (msb || b) ++new_count;
            bi_ensure(work, new_count);
            for (int64_t j = work->count - 1; j > 0; --j)
                work->limbs[j] = (work->limbs[j] << 1) | (work->limbs[j-1] >> 63);
            work->limbs[0] = (work->limbs[0] << 1) | (uint64_t)b;
            work->count = new_count;
            bi_trim(work);
        }
        if (bi_cmp_mag(work, divisor) >= 0) {
            bi_sub_mag(work, work, divisor);
            int64_t ql = i / 64, qb = i % 64;
            bi_ensure(q, ql + 1);
            if (q->count <= ql) q->count = ql + 1;
            q->limbs[ql] |= (1ULL << qb);
        }
    }
    bi_trim(q); bi_trim(work);
    if (rem_out) {
        if (work->count == 0) { free(work->limbs); free(work); *rem_out = piton_bigint_from_i64_impl(0); }
        else *rem_out = work;
    } else { free(work->limbs); free(work); }
    return q;
}

/* ── Deep equality ─────────────────────────────────────────────────────── */

static int piton_value_eq_raw(int64_t a, int64_t b) {
    if (a == b) return 1;  /* same encoding = same value (covers NONE, BOOL, INT) */
    int ta = pv_tag(a), tb = pv_tag(b);
    if (ta != tb) return 0;
    int64_t pa = pv_payload(a), pb = pv_payload(b);
    switch (ta) {
    case PITON_TAG_INT: return pv_payload_signed(a) == pv_payload_signed(b);
    case PITON_TAG_FLOAT: return *(double*)pa == *(double*)pb;
    case PITON_TAG_OBJECT: {
        PitonHeader *ha = (PitonHeader *)pa, *hb = (PitonHeader *)pb;
        if (ha->sub_tag != hb->sub_tag) return 0;
        switch (ha->sub_tag) {
        case SUB_TAG_STR: {
            PitonStr *sa = (PitonStr *)pa, *sb = (PitonStr *)pb;
            return sa->len == sb->len && memcmp(sa->data, sb->data, (size_t)sa->len) == 0;
        }
        case SUB_TAG_LIST: case SUB_TAG_TUPLE: {
            PitonCollection *ca = (PitonCollection *)pa, *cb = (PitonCollection *)pb;
            if (ca->length != cb->length) return 0;
            for (int64_t i = 0; i < ca->length; ++i)
                if (!piton_value_eq_raw(ca->items[i], cb->items[i])) return 0;
            return 1;
        }
        default: return pa == pb;
        }
    }
    default: return 0;
    }
}

/* ORDER_SEQ_V1: three-way compare for list/tuple ordering (CPython compares
 * element-wise, then by length). INT/BOOL compare as signed payloads, FLOAT
 * as doubles, STR by content; anything else fails closed with the CPython
 * TypeError instead of silently comparing pointers. */
static int64_t piton_value_cmp_raw(int64_t a, int64_t b) {
    if (a == b) return 0;
    int ta = pv_tag(a), tb = pv_tag(b);
    if (ta != tb) {
        piton_raise_unhandled("TypeError",
            "'<' not supported between instances of these types");
        return 2;
    }
    int64_t pa = pv_payload(a), pb = pv_payload(b);
    switch (ta) {
    case PITON_TAG_INT:
    case PITON_TAG_BOOL: {
        int64_t va = pv_payload_signed(a), vb = pv_payload_signed(b);
        return va < vb ? -1 : va > vb ? 1 : 0;
    }
    case PITON_TAG_FLOAT: {
        double da = *(double *)pa, db = *(double *)pb;
        return da < db ? -1 : da > db ? 1 : 0;
    }
    case PITON_TAG_OBJECT: {
        PitonHeader *ha = (PitonHeader *)pa, *hb = (PitonHeader *)pb;
        if (ha->sub_tag != hb->sub_tag) {
            piton_raise_unhandled("TypeError",
                "'<' not supported between instances of these types");
            return 2;
        }
        if (ha->sub_tag == SUB_TAG_STR) {
            PitonStr *sa = (PitonStr *)pa, *sb = (PitonStr *)pb;
            int64_t n = sa->len < sb->len ? sa->len : sb->len;
            int c = n ? memcmp(sa->data, sb->data, (size_t)n) : 0;
            if (c) return c < 0 ? -1 : 1;
            return sa->len < sb->len ? -1 : sa->len > sb->len ? 1 : 0;
        }
        piton_raise_unhandled("TypeError",
            "'<' not supported between instances of these types");
        return 2;
    }
    default:
        piton_raise_unhandled("TypeError",
            "'<' not supported between instances of these types");
        return 2;
    }
}

int64_t piton_seq_cmp_tagged(void *raw_a, void *raw_b) {
    PitonCollection *a = raw_a, *b = raw_b;
    if (!a || !b ||
        (a->header.sub_tag != SUB_TAG_LIST && a->header.sub_tag != SUB_TAG_TUPLE) ||
        (b->header.sub_tag != SUB_TAG_LIST && b->header.sub_tag != SUB_TAG_TUPLE)) {
        piton_raise_unhandled("TypeError",
            "'<' not supported between instances of these types");
        return 2;
    }
    int64_t n = a->length < b->length ? a->length : b->length;
    for (int64_t i = 0; i < n; ++i) {
        int c = piton_value_cmp_raw(a->items[i], b->items[i]);
        if (c) return c;
    }
    return a->length < b->length ? -1 : a->length > b->length ? 1 : 0;
}

int piton_value_eq(int64_t a, int64_t b) { return piton_value_eq_raw(a, b); }

/* ── Deep free ─────────────────────────────────────────────────────────── */

static void piton_value_deep_free(int64_t v) {
    if (pv_tag(v) != PITON_TAG_OBJECT) return;
    void *ptr = (void *)pv_payload(v);
    if (!ptr) return;
    PitonHeader *h = pv_header_from_ptr(ptr);
    if (--h->refcount > 0) return;
    switch (h->sub_tag) {
    case SUB_TAG_STR: {
        PitonStr *s = ptr;
        free(s->data); free(s);
        break;
    }
    case SUB_TAG_LIST: case SUB_TAG_TUPLE: {
        PitonCollection *c = ptr;
        for (int64_t i = 0; i < c->length; ++i) piton_value_deep_free(c->items[i]);
        piton_gc_unregister(c);
        free(c->items); free(c);
        --live_collections;
        break;
    }
    case SUB_TAG_DICT: {
        PitonDict *d = ptr;
        for (int64_t i = 0; i < d->length; ++i) {
            piton_value_deep_free(d->entries[i].key);
            piton_value_deep_free(d->entries[i].value);
        }
        piton_gc_unregister(d);
        free(d->entries); free(d);
        --live_dicts;
        break;
    }
    case SUB_TAG_SET: {
        PitonSet *s = ptr;
        for (int64_t i = 0; i < s->length; ++i) piton_value_deep_free(s->items[i]);
        piton_gc_unregister(s);
        free(s->items); free(s);
        --live_sets;
        break;
    }
    case SUB_TAG_BIGINT: {
        PitonBigInt *bi = ptr;
        free(bi->limbs); free(bi);
        break;
    }
    case SUB_TAG_SLICE: {
        free(ptr);
        break;
    }
    case SUB_TAG_OBJECT: {
        PitonObject *o = ptr;
        piton_gc_unregister(o);
        piton_object_run_finalizer(o);
        for (int64_t i = 0; i < o->length; ++i)
            piton_value_deep_free(o->attributes[i].value);
        free(o);
        --live_objects;
        break;
    }

    default: free(ptr); break;
    }
}

/* ── Print (recursive) ─────────────────────────────────────────────────── */

static void piton_value_print_inner(int64_t v, int recursing) {
    switch (pv_tag(v)) {
    case PITON_TAG_NONE:
        fputs("None", stdout);
        break;
    case PITON_TAG_BOOL:
        fputs(pv_payload(v) ? "True" : "False", stdout);
        break;
    case PITON_TAG_INT:
        printf("%lld", (long long)pv_payload_signed(v));
        break;
    case PITON_TAG_FLOAT: {
        double d = *(double *)pv_payload(v);
        char repr[PITON_REPR_MAX];
        int n = piton_repr_double(repr, (unsigned long long)piton_double_bits(d));
        fwrite(repr, 1, (size_t)n, stdout);
        break;
    }
    case PITON_TAG_OBJECT: {
        void *ptr = (void *)pv_payload(v);
        PitonHeader *h = ptr ? (PitonHeader *)ptr : NULL;
        if (!h) { printf("<null>"); break; }
        switch (h->sub_tag) {
        case SUB_TAG_STR: {
            PitonStr *s = ptr;
            /* SEQ_REPR_QUOTES_V1: CPython prints container elements with
               repr(), so nested strings carry quotes; top-level str() does
               not. `recursing` marks exactly the nested case. */
            if (recursing) putchar('\'');
            fwrite(s->data, 1, (size_t)s->len, stdout);
            if (recursing) putchar('\'');
            break;
        }
        case SUB_TAG_LIST: case SUB_TAG_TUPLE: {
            PitonCollection *c = ptr;
            char o = c->kind == 1 ? '[' : '(';
            char cl = c->kind == 1 ? ']' : ')';
            putchar(o);
            for (int64_t i = 0; i < c->length; ++i) {
                if (i) fputs(", ", stdout);
                piton_value_print_inner(c->items[i], 1);
            }
            if (c->kind == 2 && c->length == 1) putchar(',');
            putchar(cl);
            break;
        }
        case SUB_TAG_DICT: {
            PitonDict *d = ptr;
            putchar('{');
            for (int64_t i = 0; i < d->length; ++i) {
                if (i) fputs(", ", stdout);
                piton_value_print_inner(d->entries[i].key, 1);
                fputs(": ", stdout);
                piton_value_print_inner(d->entries[i].value, 1);
            }
            putchar('}');
            break;
        }
        case SUB_TAG_SET: {
            PitonSet *s = ptr;
            putchar('{');
            for (int64_t i = 0; i < s->length; ++i) {
                if (i) fputs(", ", stdout);
                piton_value_print_inner(s->items[i], 1);
            }
            putchar('}');
            break;
        }
        case SUB_TAG_RANGE: {
            piton_range_print_raw(ptr);
            break;
        }
        case SUB_TAG_SLICE: {
            PitonSlice *s = ptr;
            fputs("slice(", stdout);
            if (s->has_start) printf("%lld", (long long)s->start); else fputs("None", stdout);
            fputs(", ", stdout);
            if (s->has_stop) printf("%lld", (long long)s->stop); else fputs("None", stdout);
            fputs(", ", stdout);
            if (s->has_step) printf("%lld", (long long)s->step); else fputs("None", stdout);
            putchar(')');
            break;
        }
        case SUB_TAG_BIGINT: {
            PitonBigInt *bi = ptr;
            if (!bi || bi->count == 0) { printf("0"); break; }
            char buf[128]; int pos = 128; buf[--pos] = '\0';
            PitonBigInt *ten = piton_bigint_from_i64_impl(10);
            PitonBigInt *work = piton_bigint_from_i64_impl(0);
            free(work->limbs); free(work);
            work = calloc(1, sizeof(*work));
            work->header = (PitonHeader){SUB_TAG_BIGINT, 1};
            bi_ensure(work, bi->count);
            memcpy(work->limbs, bi->limbs, (size_t)bi->count * sizeof(uint64_t));
            work->count = bi->count; work->sign = 1;
            while (work->count > 0) {
                void *rem = NULL;
                void *q = bi_div_mod(work, ten, &rem);
                PitonBigInt *rr = rem;
                int digit = (rr && rr->count > 0) ? (int)rr->limbs[0] : 0;
                if (rr) { free(rr->limbs); free(rr); }
                free(work->limbs); free(work);
                work = q;
                buf[--pos] = '0' + digit;
            }
            free(work->limbs); free(work);
            free(ten->limbs); free(ten);
            if (bi->sign < 0) buf[--pos] = '-';
            printf("%s", buf + pos);
            break;
        }
        default:
            printf("<object@%p>", ptr);
            break;
        }
        break;
    }
    default:
        printf("<unknown>");
        break;
    }
}

/* ── Collection API ────────────────────────────────────────────────────── */

void *piton_collection_new(int64_t kind, int64_t capacity) {
    if (capacity < 0) capacity = 0;
    PitonCollection *c = calloc(1, sizeof(*c));
    c->header.sub_tag = (kind == 1) ? SUB_TAG_LIST : SUB_TAG_TUPLE;
    c->header.refcount = 1;
    c->kind = kind;
    c->capacity = capacity;
    if (capacity > 0) c->items = calloc((size_t)capacity, sizeof(int64_t));
    piton_gc_register(c);
    ++live_collections;
    return c;
}

void piton_collection_put(void *raw, int64_t index, int64_t key, int64_t value) {
    PitonCollection *c = raw;
    if (!c) return;
    if (index < 0 || index >= c->capacity) return;
    c->items[index] = pv_int(value);  /* auto-encode raw int as PitonValue */
    if (index >= c->length) c->length = index + 1;
}

void piton_collection_put_tagged(void *raw, int64_t index, int64_t value) {
    PitonCollection *c = raw;
    if (!c) return;
    if (index < 0 || index >= c->capacity) return;
    PitonHeader *h = (PitonHeader *)value;
    if (h) h->refcount++;
    c->items[index] = pv_encode(PITON_TAG_OBJECT, value);
    if (index >= c->length) c->length = index + 1;
}

/* Verbatim stores for ALREADY-TAGGED values (slot model): no re-tag,
 * no reinterpretation. OBJECT payloads get their refcount bumped. */
void piton_collection_put_verbatim(void *raw, int64_t index, int64_t value) {
    PitonCollection *c = raw;
    if (!c) return;
    if (index < 0 || index >= c->capacity) return;
    piton_conv_incref(value);
    c->items[index] = value;
    if (index >= c->length) c->length = index + 1;
}

void piton_list_append_tagged(void *raw, int64_t value) {
    PitonCollection *c = raw;
    if (!c) return;
    if (c->header.sub_tag != SUB_TAG_LIST) return;
    if (c->length >= c->capacity) {
        int64_t new_cap = c->capacity ? c->capacity * 2 : 4;
        c->items = realloc(c->items, (size_t)new_cap * sizeof(int64_t));
        c->capacity = new_cap;
    }
    piton_conv_incref(value);
    c->items[c->length++] = value;
}

void piton_list_append(void *raw, int64_t value, int64_t type_tag) {
    PitonCollection *c = raw;
    if (!c) return;
    if (c->header.sub_tag != SUB_TAG_LIST) return;
    if (c->length >= c->capacity) {
        int64_t new_cap = c->capacity ? c->capacity * 2 : 4;
        c->items = realloc(c->items, (size_t)new_cap * sizeof(int64_t));
        c->capacity = new_cap;
    }
    /* type_tag: 0=raw_int, 1=object_ptr */
    if (type_tag == 0)
        c->items[c->length++] = pv_int(value);
    else {
        PitonHeader *h = (PitonHeader *)value;
        if (h) h->refcount++;
        c->items[c->length++] = pv_encode(PITON_TAG_OBJECT, value);
    }
}

int64_t piton_collection_len(void *raw) {
    PitonCollection *c = raw;
    return c ? c->length : 0;
}

int64_t piton_collection_get(void *raw, int64_t key) {
    PitonCollection *c = raw;
    if (!c) return pv_none();
    int64_t idx = pv_payload_signed(key);
    if (idx < 0) idx += c->length;
    if (idx < 0 || idx >= c->length) return pv_none();
    int64_t v = c->items[idx];
    /* decode: return raw int for INT/BOOL, return pointer for OBJECT */
    if (pv_tag(v) == PITON_TAG_INT) return pv_payload_signed(v);
    if (pv_tag(v) == PITON_TAG_BOOL) return pv_payload(v) ? 1 : 0;
    return v;  /* OBJECT/FLOAT: return as-is (pointer) */
}

/* Verbatim item access for mixed-kind containers: the caller keeps the
 * tag (slot model) instead of decoding INT/BOOL to raw values. */
int64_t piton_collection_get_raw(void *raw, int64_t key) {
    PitonCollection *c = raw;
    if (!c) return pv_none();
    int64_t idx = pv_payload_signed(key);
    if (idx < 0) idx += c->length;
    if (idx < 0 || idx >= c->length) return pv_none();
    return c->items[idx];
}

typedef struct {
    PitonCollection *source;
    int64_t index;
} PitonGenExpr;

void *piton_genexpr_new(void *raw) {
    PitonCollection *source = raw;
    if (!source) return NULL;
    PitonGenExpr *gen = calloc(1, sizeof(*gen));
    gen->source = source;
    source->header.refcount++;
    return gen;
}

void *piton_genexpr_iter(void *raw) { return raw; }

int64_t piton_genexpr_next(void *raw) {
    PitonGenExpr *gen = raw;
    if (!gen || !gen->source || gen->index >= gen->source->length) {
        piton_raise("StopIteration", "");
        return 0;
    }
    int64_t value = gen->source->items[gen->index++];
    if (pv_tag(value) == PITON_TAG_INT) return pv_payload_signed(value);
    if (pv_tag(value) == PITON_TAG_BOOL) return pv_payload(value) ? 1 : 0;
    return value;
}

void piton_genexpr_free(void *raw) {
    PitonGenExpr *gen = raw;
    if (!gen) return;
    if (gen->source)
        piton_value_deep_free(pv_encode(PITON_TAG_OBJECT, (int64_t)gen->source));
    free(gen);
}

/* ── PitonGenerator: lazy generator with yield ─────────────────────────── */

#define PITON_GEN_MAGIC 0x5049544E47454ELL  /* "PITONGE" */
#define PITON_GEN_MAX_LOCALS 64

typedef int64_t (*piton_gen_func_t)(void *gen_ptr);

typedef struct {
    int64_t magic;
    int64_t state;                         /* current instruction pointer */
    int64_t finished;                      /* 1 = exhausted */
    int64_t started;                       /* 1 = has yielded at least once (offset 24) */
    int64_t sent_value;                    /* value sent via send() (offset 32) */
    piton_gen_func_t func;                 /* pointer to generator body */
    int64_t locals[PITON_GEN_MAX_LOCALS];  /* saved local variables (encoded PitonValues) */
    int64_t n_locals;                      /* number of locals used */
    int64_t return_value;                  /* M5: generator return value (int subset, 0 = None) */
} PitonGenerator;

void *piton_gen_new(void *func, int64_t n_locals) {
    PitonGenerator *gen = calloc(1, sizeof(*gen));
    gen->magic = PITON_GEN_MAGIC;
    gen->state = 0;
    gen->finished = 0;
    gen->func = (piton_gen_func_t)func;
    gen->n_locals = n_locals > 0 ? n_locals : 0;
    if (gen->n_locals > PITON_GEN_MAX_LOCALS - 1)
        gen->n_locals = PITON_GEN_MAX_LOCALS - 1;  /* slot 63 reserved (async await marker) */
    return gen;
}

int64_t piton_gen_next(void *raw) {
    PitonGenerator *gen = raw;
    if (!gen || gen->magic != PITON_GEN_MAGIC) {
        piton_raise_unhandled("TypeError", "object is not a generator");
        return 0;
    }
    if (gen->finished) {
        piton_raise("StopIteration", "");
        return 0;
    }
    gen->sent_value = 0;  /* next() is equivalent to send(None) */
    if (gen->state == 0) {
        gen->started = 1;  /* mark as started on first next() */
    }
    int64_t result = gen->func(raw);
    if (gen->finished) {
        piton_raise("StopIteration", "");
        return 0;
    }
    return result;
}

int64_t piton_gen_send(void *raw, int64_t value) {
    PitonGenerator *gen = raw;
    if (!gen || gen->magic != PITON_GEN_MAGIC) {
        piton_raise_unhandled("TypeError", "object is not a generator");
        return 0;
    }
    if (gen->finished) {
        piton_raise("StopIteration", "");
        return 0;
    }
    if (!gen->started && value != 0) {
        piton_raise("TypeError", "can't send non-None value to a just-started generator");
        return 0;
    }
    gen->sent_value = value;
    int64_t result = gen->func(raw);
    if (gen->finished) {
        piton_raise("StopIteration", "");
        return 0;
    }
    return result;
}

/* M5: generator return value (int subset; 0 = None for void returns) */
int64_t piton_gen_return_set(void *raw, int64_t value) {
    /* ONLY called when the backend compiles a `devolver v` inside a generator. */
    PitonGenerator *g = raw;
    if (g && g->magic == PITON_GEN_MAGIC) g->return_value = value;
    return 0;
}
int64_t piton_gen_return_value(void *raw) {
    PitonGenerator *g = raw;
    if (!g || g->magic != PITON_GEN_MAGIC)
        piton_raise_unhandled("TypeError", "object is not a generator");
    return g->return_value;
}

void piton_gen_free(void *raw) {


    PitonGenerator *gen = raw;
    if (!gen) return;
    gen->magic = 0;
    free(gen);
}

/* GENERATOR_THROW_V1: generators cannot catch yet (yield-in-try is rejecte
 * at lowering), so throw() marks the generator finished and the exception is
 * raised at the caller's handler — matching CPython when the generator does
 * not catch. */
int64_t piton_gen_throw(void *raw, const char *exc_type) {
    PitonGenerator *gen = raw;
    if (!gen || gen->magic != PITON_GEN_MAGIC) {
        piton_raise_unhandled("TypeError", "object is not a generator");
        return 0;
    }
    if (gen->finished) {
        piton_raise(exc_type, "");
        return 0;
    }
    gen->finished = 1;
    piton_raise(exc_type, "");
    return 0;
}

/* GENERATOR_CLOSE_V1: close() marks the generator finished; since generators
 * cannot yield inside try/finally yet, there is no cleanup to run and the
 * CPython-visible behavior is "exhausted". */
int64_t piton_gen_close(void *raw) {
    PitonGenerator *gen = raw;
    if (!gen || gen->magic != PITON_GEN_MAGIC) {
        piton_raise_unhandled("TypeError", "object is not a generator");
        return 0;
    }
    gen->finished = 1;
    return 0;
}

/* AWAIT_PROTOCOL_V1: depth-first coroutine scheduler. A coroutine body is the
 * same suspendible state machine as a generator: it "yields" the coroutine it
 * awaits, and piton_coro_run drives that inner coroutine to completion then
 * feeds its result back through sent_value and resumes the outer one. When a
 * coroutine finishes (return v), the run loop returns v. */
int64_t piton_coro_run(void *raw) {
    PitonGenerator *coro = raw;
    /* Pointer-floor guard: values below 1 MiB cannot be heap pointers, so
     * awaiting a plain integer (esperar 42) fails closed with TypeError
     * instead of dereferencing garbage. The async-gen path reaches this via
     * piton_agen_next for awaited coroutines. */
    if ((uintptr_t)raw < (uintptr_t)0x100000 || !coro || coro->magic != PITON_GEN_MAGIC) {
        piton_raise_unhandled("TypeError", "object is not a coroutine");
        return 0;
    }
    while (!coro->finished) {
        coro->started = 1;
        int64_t yielded = coro->func(raw);
        if (coro->finished) return yielded;   /* return value surfaced */
        int64_t inner = piton_coro_run((void *)yielded);
        coro->sent_value = inner;             /* feed back to the await resume point */
    }
    return 0;
}

/* ASYNC_FOR_V1: drive one async generator until it yields data, completes an
 * awaited coroutine, or finishes. The generator body writes its await marker
 * into reserved slot 63 at every suspension point: 1 = "the returned value is a
 * coroutine to run" (esperar), 0 = "plain data to hand to the async-for loop"
 * (producir). This avoids dereferencing arbitrary data values as objects.
 * finished == 1 means StopAsyncIteration (async for ends). */
#define PITON_GEN_AWAIT_FLAG_SLOT 63
int64_t piton_agen_next(void *raw) {
    PitonGenerator *gen = raw;
    if (!gen || gen->magic != PITON_GEN_MAGIC) {
        piton_raise_unhandled("TypeError", "object is not an async generator");
        return 0;
    }
    while (!gen->finished) {
        gen->started = 1;
        int64_t yielded = gen->func(raw);
        if (gen->finished) return 0;                       /* StopAsyncIteration */
        if (gen->locals[PITON_GEN_AWAIT_FLAG_SLOT]) {
            gen->locals[PITON_GEN_AWAIT_FLAG_SLOT] = 0;    /* consume the marker */
            gen->sent_value = piton_coro_run((void *)yielded);
            continue;
        }
        return yielded;                                    /* data yield */
    }
    return 0;
}

/* ── TASK_SCHEDULER_V1: cooperative single-threaded event loop ────────────
 *
 * Awaitable values are tagged by their first int64 (magic). A coroutine that
 * awaits something yields that value via gen_yield; the loop dispatches on the
 * magic:
 *   PITON_GEN_MAGIC    direct coroutine object  -> run depth-first inline
 *   PITON_TASK_MAGIC   a Task                   -> suspend until the task is done,
 *                                                  then feed its result back
 *   PITON_GATHER_MAGIC a gather record          -> suspend until all sub-tasks
 *                                                  are done (results accumulated
 *                                                  in order), then feed a list
 *   PITON_SLEEP0_MAGIC asyncio.sleep(0)         -> cooperative yield: re-queue
 *                                                  this task behind others
 * A task is the scheduling unit: a coroutine wrapped by piton_task_new, owned
 * by the loop. Round-robin FIFO ready queue; new tasks are appended by
 * create_task/gather and by waiters that became resumable. Byte-identical vs
 * CPython for the tested subset (create_task + await task + gather + sleep(0)).
 * Cancellation: task.cancel() requests the task be dropped; waiters of a
 * cancelled task are cancelled too; a cancelled root surfaces as an unhandled
 * CancelledError, mirroring asyncio.run semantics when nobody catches. */
#define PITON_TASK_MAGIC    0x5049544E54414B4BLL           /* PITN TASK */
#define PITON_GATHER_MAGIC  0x5049544E47415448LL           /* PITN GATH */
#define PITON_SLEEP0_MAGIC  0x5049544E53503030LL           /* PITN SL00 */

typedef struct PitonWaiter {
    struct PitonWaiter *next;
    void *task;                        /* PitonTask* whose coroutine is waiting */
} PitonWaiter;

typedef struct PitonGather PitonGather;

typedef struct PitonTask {
    int64_t magic;                     /* PITON_TASK_MAGIC */
    int64_t state;                     /* 0 new, 1 ready, 2 running, 3 done, 4 cancelled */
    int64_t result;
    int64_t cancel_requested;
    PitonWaiter *waiters;
    PitonGather *gather_owner;         /* gather record this task feeds, if any */
    int64_t gather_slot;
    /* Inline await chain: chain[0] is the task's own coroutine; deeper
     * entries are coroutines awaited depth-first (await coro()). When the
     * chain suspends (sleep0/task/gather) the WHOLE chain stays recorded so
     * resumption drives the innermost generator first and unwinds through
     * sent_value — an inline-awaited coroutine that touches the loop would
     * otherwise lose its parents. */
    PitonGenerator *chain[64];
    int64_t chain_depth;
} PitonTask;

struct PitonGather {
    int64_t magic;                     /* PITON_GATHER_MAGIC */
    int64_t n;
    int64_t remaining;
    int64_t aborted;                   /* a member was cancelled: propagate */
    int64_t *results;
    PitonTask **tasks;
    PitonWaiter *waiters;
};

static PitonTask **piton_ready_queue = NULL;
static int64_t piton_ready_cap = 0;
static int64_t piton_ready_head = 0;
static int64_t piton_ready_tail = 0;

static void piton_ready_push(PitonTask *task) {
    if (piton_ready_tail >= piton_ready_cap) {
        int64_t new_cap = piton_ready_cap ? piton_ready_cap * 2 : 64;
        piton_ready_queue = realloc(piton_ready_queue, (size_t)new_cap * sizeof(PitonTask *));
        piton_ready_cap = new_cap;
    }
    piton_ready_queue[piton_ready_tail++] = task;
}

static PitonTask *piton_ready_pop(void) {
    if (piton_ready_head >= piton_ready_tail) return NULL;
    return piton_ready_queue[piton_ready_head++];
}

void *piton_task_new(void *coro) {
    PitonTask *task = calloc(1, sizeof(PitonTask));
    task->magic = PITON_TASK_MAGIC;
    task->state = 0;
    task->result = 0;
    task->chain[0] = (PitonGenerator *)coro;
    task->chain_depth = 1;
    return task;
}

int64_t piton_task_cancel(void *raw) {
    PitonTask *task = (PitonTask *)raw;
    if (!task || (uintptr_t)raw < 0x100000 || (uintptr_t)raw >= 0x800000000000
        || task->magic != PITON_TASK_MAGIC) {
        piton_raise_unhandled("TypeError", "object has no attribute 'cancel'");
        return 0;
    }
    task->cancel_requested = 1;
    return 0;
}

/* TASK_SCHEDULER_V2: integer-second timers.  The current native loop remains
 * single-threaded; sleeping occurs before the task is re-queued, preserving
 * deterministic FIFO ordering while making elapsed time observable. */
int64_t piton_sleep0(int64_t delay) {
    if (delay < 0) {
        piton_raise_unhandled("ValueError", "sleep length must be non-negative");
        return 0;
    }
    if (delay > 0) {
#ifdef _WIN32
        Sleep((DWORD)delay * 1000U);
#else
        sleep((unsigned int)delay);
#endif
    }
    return PITON_SLEEP0_MAGIC;
}

void *piton_gather_new(int64_t n) {
    if (n < 0) n = 0;
    PitonGather *gather = calloc(1, sizeof(PitonGather));
    gather->magic = PITON_GATHER_MAGIC;
    gather->n = n;
    gather->remaining = n;
    gather->results = calloc((size_t)n, sizeof(int64_t));
    gather->tasks = calloc((size_t)n, sizeof(PitonTask *));
    return gather;
}

int64_t piton_gather_add(void *raw, int64_t index, void *task_raw) {
    PitonGather *gather = (PitonGather *)raw;
    PitonTask *task = (PitonTask *)task_raw;
    if (!gather || (uintptr_t)raw < 0x100000 || (uintptr_t)raw >= 0x800000000000
        || gather->magic != PITON_GATHER_MAGIC) {
        piton_raise_unhandled("TypeError", "object is not a gather");
        return 0;
    }
    if (!task || (uintptr_t)task_raw < 0x100000 || (uintptr_t)task_raw >= 0x800000000000
        || task->magic != PITON_TASK_MAGIC) {
        piton_raise_unhandled("TypeError", "gather requires tasks");
        return 0;
    }
    if (index < 0 || index >= gather->n) {
        piton_raise_unhandled("TypeError", "gather index out of range");
        return 0;
    }
    gather->tasks[index] = task;
    task->gather_owner = gather;
    task->gather_slot = index;
    if (task->state == 4) {
        /* a member was already cancelled: the await must propagate
         * CancelledError instead of returning a list */
        gather->aborted = 1;
    } else if (task->state == 3) {
        /* CPython: gathering already-finished tasks returns their values
         * immediately; record the result now, the await path builds the list */
        gather->results[index] = task->result;
        --gather->remaining;
    }
    return 0;
}

static void *piton_build_result_list(int64_t *results, int64_t n) {
    PitonCollection *list = piton_collection_new(1, n);   /* kind 1 = LIST */
    for (int64_t i = 0; i < n; ++i)
        piton_collection_put(list, i, i, results[i]);
    return list;
}

static void piton_gather_complete(PitonGather *gather) {
    void *list = piton_build_result_list(gather->results, gather->n);
    PitonWaiter *waiter = gather->waiters;
    gather->waiters = NULL;
    while (waiter) {
        PitonWaiter *next = waiter->next;
        PitonTask *awaiting = (PitonTask *)waiter->task;
        awaiting->chain[awaiting->chain_depth - 1]->sent_value = (int64_t)list;
        piton_ready_push(awaiting);
        waiter = next;
    }
}

static void piton_notify_done(PitonTask *task) {
    if (task->gather_owner) {
        PitonGather *gather = task->gather_owner;
        if (!gather->aborted) {
            gather->results[task->gather_slot] = task->result;
            if (--gather->remaining == 0) piton_gather_complete(gather);
        }
    }
    PitonWaiter *waiter = task->waiters;
    task->waiters = NULL;
    while (waiter) {
        PitonWaiter *next = waiter->next;
        PitonTask *awaiting = (PitonTask *)waiter->task;
        awaiting->chain[awaiting->chain_depth - 1]->sent_value = task->result;
        piton_ready_push(awaiting);
        waiter = next;
    }
}

/* Drive one task until it completes, finishes its inline (depth-first) awaited
 * coroutines, or yields a value only the loop can handle. Returns 1 when the
 * task finished, 0 when control goes back to the loop. */
static int piton_step_task(PitonTask *task) {
    while (1) {
        if (task->chain_depth == 0) {         /* chain fully unwound already */
            task->state = 3;
            task->result = 0;
            return 1;
        }
        PitonGenerator *coro = task->chain[task->chain_depth - 1];
        coro->started = 1;
        int64_t yielded = coro->func(coro);
        if (coro->finished) {                 /* this generator returned */
            int64_t result = yielded;
            task->chain_depth--;
            if (task->chain_depth == 0) {     /* whole task done */
                task->state = 3;
                task->result = result;
                return 1;
            }
            /* feed the value to the parent in the chain and keep driving it */
            PitonGenerator *parent = task->chain[task->chain_depth - 1];
            parent->sent_value = result;
            continue;
        }
        if (yielded == PITON_SLEEP0_MAGIC) {  /* asyncio.sleep(0): cooperative */
            piton_ready_push(task);
            return 0;
        }
        /* Pointer-floor guard before any deref: only plausible heap pointers
         * are inspected for magic. Awaiting an int fails closed. */
        if (yielded < 0x100000 || yielded >= 0x800000000000) {
            piton_raise_unhandled("TypeError", "object is not awaitable");
            return 0;
        }
        if (*(int64_t *)yielded == PITON_GEN_MAGIC) {
            if (task->chain_depth >= 64) {
                piton_raise_unhandled("RuntimeError", "await chain too deep");
                return 0;
            }
            task->chain[task->chain_depth++] = (PitonGenerator *)yielded;
            continue;                         /* drive the awaited coroutine next */
        }
        if (*(int64_t *)yielded == PITON_TASK_MAGIC) {
            PitonTask *other = (PitonTask *)yielded;
            if (other->cancel_requested || other->state == 4) {
                /* awaiting a cancelled task cancels the awaiter (CancelledError
                 * propagates in CPython) — dropped on the next pop */
                task->cancel_requested = 1;
                piton_ready_push(task);
                return 0;
            }
            PitonWaiter *waiter = calloc(1, sizeof(PitonWaiter));
            waiter->task = task;
            waiter->next = other->waiters;
            other->waiters = waiter;
            if (other->state == 0) piton_ready_push(other);
            return 0;                         /* suspend the whole chain */
        }
        if (*(int64_t *)yielded == PITON_GATHER_MAGIC) {
            PitonGather *gather = (PitonGather *)yielded;
            if (gather->aborted) {
                /* CPython: a cancelled member raises CancelledError the moment
                 * the gather completes — here the awaiter is cancelled and the
                 * pop drops it (CancelledError surfaces at the root). */
                task->cancel_requested = 1;
                piton_ready_push(task);
                return 0;
            }
            if (gather->remaining == 0) {
                /* all members finished before we awaited: CPython returns the
                 * result list immediately */
                coro->sent_value = (int64_t)piton_build_result_list(gather->results, gather->n);
                continue;
            }
            PitonWaiter *waiter = calloc(1, sizeof(PitonWaiter));
            waiter->task = task;
            waiter->next = gather->waiters;
            gather->waiters = waiter;
            for (int64_t i = 0; i < gather->n; ++i)
                if (gather->tasks[i] && gather->tasks[i]->state == 0) piton_ready_push(gather->tasks[i]);
            return 0;                         /* suspend the whole chain */
        }
        piton_raise_unhandled("TypeError", "object is not awaitable");
        return 0;
    }
}

/* TASK_SCHEDULER_V1 entry: asyncio.run(coro()). Runs the root coroutine inside
 * a root task until completion; returns the root result (CPython: asyncio.run
 * returns the coroutine's value). */
int64_t piton_event_run(void *root_raw) {
    PitonGenerator *root_coro = (PitonGenerator *)root_raw;
    if (!root_coro || root_coro->magic != PITON_GEN_MAGIC) {
        piton_raise_unhandled("TypeError", "object is not a coroutine");
        return 0;
    }
    piton_ready_head = piton_ready_tail = 0;
    PitonTask *root_task = piton_task_new(root_coro);
    piton_ready_push(root_task);
    while (1) {
        PitonTask *task = piton_ready_pop();
        if (!task) break;
        if (task->cancel_requested && task->state != 3) {
            task->state = 4;
            /* a cancelled gather member aborts its gather: the gather's waiters
             * get CancelledError (CPython propagates the member's exception) */
            if (task->gather_owner) {
                PitonGather *gather = task->gather_owner;
                if (!gather->aborted) {
                    gather->aborted = 1;
                    PitonWaiter *gw = gather->waiters;
                    gather->waiters = NULL;
                    while (gw) {
                        PitonWaiter *gnext = gw->next;
                        ((PitonTask *)gw->task)->cancel_requested = 1;
                        piton_ready_push((PitonTask *)gw->task);
                        gw = gnext;
                    }
                }
            }
            PitonWaiter *waiter = task->waiters;
            task->waiters = NULL;
            while (waiter) {
                PitonWaiter *next = waiter->next;
                ((PitonTask *)waiter->task)->cancel_requested = 1;
                piton_ready_push((PitonTask *)waiter->task);
                waiter = next;
            }
            continue;
        }
        if (piton_step_task(task)) piton_notify_done(task);
    }
    if (root_task->cancel_requested || root_task->state == 4) {
        piton_raise_unhandled("CancelledError", "");
        return 0;
    }
    return root_task->result;
}

void *piton_gen_collect(void *raw) {
    PitonGenerator *gen = raw;
    if (!gen || gen->magic != PITON_GEN_MAGIC) {
        piton_raise_unhandled("TypeError", "object is not a generator");
        return NULL;
    }
    /* Run the generator body and collect yields into a list */
    /* GEN_COLLECT_KIND_V1: kind 1 = LIST (0 births a TUPLE: piton_collection_new
       maps kind==1 to SUB_TAG_LIST, anything else to SUB_TAG_TUPLE). */
    PitonCollection *list = piton_collection_new(1, 16);  /* 1 = LIST */
    while (!gen->finished) {
        int64_t val = gen->func(raw);
        if (gen->finished) break;
        piton_collection_put(list, list->length, piton_collection_len(list), val);
    }
    return list;
}

/* ── Raw (no newline) print variants ─────────────────────────────────────
   PRINT_ARGS_V1: multi-argument imprimir prints each operand via the _raw
   variant and writes a single newline after the last one. The historical
   wrappers keep their exact old behavior (raw + newline). */

void piton_collection_print_raw(void *raw) {
    piton_value_print_inner(pv_encode(PITON_TAG_OBJECT, (int64_t)raw), 0);
}

void piton_collection_print(void *raw) {
    piton_collection_print_raw(raw);
    putchar('\n');
}

/* COLL_REPEAT_V1: list * n / tuple * n - a new collection with n shallow
   copies (tagged items refcounted like seq_concat). Non-positive n -> []. */
void *piton_seq_repeat_n(void *raw, int64_t n) {
    PitonCollection *s = raw;
    if (!s) return NULL;
    if (n < 0) n = 0;
    int64_t total = s->length * n;
    PitonCollection *r = piton_collection_new(s->kind, total);
    for (int64_t i = 0; i < n; ++i) {
        for (int64_t j = 0; j < s->length; ++j) {
            int64_t v = s->items[j];
            if (pv_tag(v) == PITON_TAG_OBJECT) {
                PitonHeader *h = (PitonHeader *)pv_payload(v);
                if (h) h->refcount++;
            }
            r->items[i * s->length + j] = v;
        }
    }
    r->length = total;
    return r;
}

void *piton_seq_concat(void *a_raw, void *b_raw) {
    PitonCollection *a = a_raw, *b = b_raw;
    if (!a || !b || a->kind != b->kind) {
        piton_raise_unhandled("TypeError", "cannot concatenate");
    }
    int64_t n = a->length + b->length;
    PitonCollection *c = piton_collection_new(a->kind, n);
    for (int64_t i = 0; i < a->length; ++i) {
        int64_t v = a->items[i];
        if (pv_tag(v) == PITON_TAG_OBJECT) {
            PitonHeader *h = (PitonHeader *)pv_payload(v);
            if (h) h->refcount++;
        }
        c->items[i] = v;
    }
    for (int64_t i = 0; i < b->length; ++i) {
        int64_t v = b->items[i];
        if (pv_tag(v) == PITON_TAG_OBJECT) {
            PitonHeader *h = (PitonHeader *)pv_payload(v);
            if (h) h->refcount++;
        }
        c->items[a->length + i] = v;
    }
    c->length = n;
    return c;
}

/* ── TRUEDIV_V1 / CONTAINS_V1 ───────────────────────────────────────────── */

double piton_int_truediv(int64_t a, int64_t b) {
    if (b == 0) { piton_raise("ZeroDivisionError", "division by zero"); return 0.0; }
    return (double)a / (double)b;
}

double piton_float_div(double x, double y) {
    if (y == 0.0) { piton_raise("ZeroDivisionError", "float division by zero"); return 0.0; }
    return x / y;
}

double piton_float_mod(double x, double y) {
    if (y == 0.0) { piton_raise("ZeroDivisionError", "float modulo"); return 0.0; }
    double r = fmod(x, y);
    if (r == 0.0) return y < 0.0 ? -0.0 : 0.0;
    if ((y < 0.0) != (r < 0.0)) r += y;
    return r;
}

double piton_float_pow_v1(double x, double y) {
    if (y == 0.0) return 1.0;
    int neg = (x < 0.0) && (y == -1.0 || y == 1.0);
    double ax = neg ? -x : x;
    if (y == 1.0) return x;
    if (y == 2.0 || y == -2.0) {
        double sq = x * x;
        if (isinf(sq) && isfinite(x)) { piton_raise("OverflowError", "numerical result out of range"); return 0.0; }
        if (y == 2.0) return sq;
        if (x == 0.0) { piton_raise("ZeroDivisionError", "0.0 cannot be raised to a negative power"); return 0.0; }
        double r = 1.0 / sq;
        if (isinf(r) && isfinite(x)) { piton_raise("OverflowError", "numerical result out of range"); return 0.0; }
        return r;
    }
    if (y == -1.0) {
        if (ax == 0.0) { piton_raise("ZeroDivisionError", "0.0 cannot be raised to a negative power"); return 0.0; }
        double r = 1.0 / ax;
        if (neg) r = -r;
        if (isinf(r) && isfinite(x)) { piton_raise("OverflowError", "numerical result out of range"); return 0.0; }
        return r;
    }
    if (y == 0.5 || y == -0.5) {
        if (x < 0.0) { piton_raise("ValueError", "negative number cannot be raised to a fractional power"); return 0.0; }
        if (x == 0.0) {
            if (y < 0.0) { piton_raise("ZeroDivisionError", "0.0 cannot be raised to a negative power"); return 0.0; }
            return 0.0;
        }
        double s = sqrt(x);
        if (y == 0.5) return s;
        return 1.0 / s;
    }
    piton_raise("ValueError", "float ** with non-trivial exponent is not supported in the native subset");
    return 0.0;
}

double piton_float_floor_div(double x, double y) {
    if (y == 0.0) { piton_raise("ZeroDivisionError", "float floor division by zero"); return 0.0; }
    return floor(x / y);
}

int piton_str_contains(const char *h, const char *n) {
    size_t hl = strlen(h), nl = strlen(n);
    if (nl == 0) return 1;
    if (nl > hl) return 0;
    for (size_t i = 0; i + nl <= hl; ++i) {
        size_t j = 0;
        while (j < nl && h[i + j] == n[j]) ++j;
        if (j == nl) return 1;
    }
    return 0;
}

/* type_tag: 0 = raw int (pv_int encoding), 1 = object pointer — mirrors
   piton_list_append's convention so needles compare against stored items. */
static int64_t piton_encode_needle(int64_t value, int64_t type_tag) {
    return (type_tag == 0) ? pv_int(value) : pv_encode(PITON_TAG_OBJECT, value);
}

int piton_seq_contains(void *raw, int64_t value, int64_t type_tag) {
    PitonCollection *c = raw;
    if (!c) return 0;
    int64_t needle = piton_encode_needle(value, type_tag);
    for (int64_t i = 0; i < c->length; ++i)
        if (c->items[i] == needle) return 1;
    return 0;
}

int piton_dict_contains(void *raw, int64_t value, int64_t type_tag) {
    PitonDict *d = raw;
    if (!d) return 0;
    int64_t needle = piton_encode_needle(value, type_tag);
    for (int64_t i = 0; i < d->length; ++i)
        if (d->entries[i].key == needle) return 1;
    return 0;
}

const char *piton_str_index(const char *s, int64_t i) {
    int64_t n = (int64_t)strlen(s);
    if (i < 0) i += n;
    if (i < 0 || i >= n) { piton_raise_unhandled("IndexError", "string index out of range"); return NULL; }
    char *p = malloc(2);
    p[0] = s[i];
    p[1] = 0;
    return p;
}

/* PARITY_P2_V1: [a:b] slices. The emitter passes 0 for a missing lower bound
   and INT64_MAX for a missing upper; negative indices normalize and bounds
   clamp, matching CPython semantics. */
/* SLICE_STEP_V1: sentinels INT64_MIN/INT64_MAX select direction-aware
   defaults (slice.indices semantics); step 0 is a ValueError. */
void *piton_seq_slice_step(void *raw, int64_t lo, int64_t hi, int64_t st) {
    PitonCollection *c = raw;
    if (!c) return NULL;
    if (st == 0) piton_raise_unhandled("ValueError", "slice step cannot be zero");
    int64_t n = c->length, len = 0;
    if (st > 0) {
        if (lo == INT64_MIN) lo = 0;
        if (hi == INT64_MAX) hi = n;
        if (lo < 0) lo += n; if (hi < 0) hi += n;
        if (lo < 0) lo = 0; if (hi > n) hi = n; if (hi < lo) hi = lo;
        len = (hi - lo + st - 1) / st;
    } else {
        if (lo == INT64_MIN) lo = n - 1;
        if (hi == INT64_MAX) hi = -n - 1;
        if (lo < 0) lo += n; if (hi < 0) hi += n;
        if (lo >= n) lo = n - 1; if (hi < -1) hi = -1;
        if (lo <= hi) len = 0; else len = (lo - hi - st - 1) / (-st);
    }
    PitonCollection *r = piton_collection_new(c->kind, len);
    r->length = len;
    for (int64_t i = 0; i < len; ++i) {
        int64_t v = c->items[lo + i * st];
        if (pv_tag(v) == PITON_TAG_OBJECT) {
            PitonHeader *h = (PitonHeader *)pv_payload(v);
            if (h) h->refcount++;
        }
        r->items[i] = v;
    }
    return r;
}

const char *piton_str_slice_step(const char *s, int64_t lo, int64_t hi, int64_t st) {
    if (st == 0) piton_raise_unhandled("ValueError", "slice step cannot be zero");
    int64_t n = (int64_t)strlen(s), len = 0, a = 0;
    if (st > 0) {
        if (lo == INT64_MIN) lo = 0;
        if (hi == INT64_MAX) hi = n;
        if (lo < 0) lo += n; if (hi < 0) hi += n;
        if (lo < 0) lo = 0; if (hi > n) hi = n; if (hi < lo) hi = lo;
        len = (hi - lo + st - 1) / st; a = lo;
    } else {
        if (lo == INT64_MIN) lo = n - 1;
        if (hi == INT64_MAX) hi = -n - 1;
        if (lo < 0) lo += n; if (hi < 0) hi += n;
        if (lo >= n) lo = n - 1; if (hi < -1) hi = -1;
        if (lo <= hi) len = 0; else len = (lo - hi - st - 1) / (-st);
        a = lo;
    }
    char *p = malloc((size_t)len + 1);
    for (int64_t i = 0; i < len; ++i) p[i] = s[a + i * st];
    p[len] = 0;
    return p;
}

const char *piton_str_slice(const char *s, int64_t lo, int64_t hi) {
    int64_t n = (int64_t)strlen(s);
    if (lo < 0) lo += n;
    if (hi < 0) hi += n;
    if (lo < 0) lo = 0;
    if (hi > n) hi = n;
    if (hi < lo) hi = lo;
    int64_t len = hi - lo;
    char *p = malloc((size_t)len + 1);
    memcpy(p, s + lo, (size_t)len);
    p[len] = 0;
    return p;
}

/* String character iteration (mirrors the Linux freestanding prelude):
   yields heap 1-char C strings typed str; exhaustion raises StopIteration
   through piton_raise so the for-loop guard routes it. */
typedef struct {
    int64_t magic;
    const char *str;
    int64_t index;
    int64_t length;
} PitonStrIterator;

#define PITON_STR_ITERATOR_MAGIC 0x5049544E53545249LL

void *piton_str_iterator_new(const char *s) {
    if (!s) piton_raise_unhandled("TypeError", "'NoneType' object is not iterable");
    PitonStrIterator *it = calloc(1, sizeof(*it));
    it->magic = PITON_STR_ITERATOR_MAGIC;
    it->str = s;
    it->index = 0;
    it->length = (int64_t)strlen(s);
    return it;
}

int64_t piton_str_iterator_next(void *raw) {
    PitonStrIterator *it = raw;
    if (!it || it->magic != PITON_STR_ITERATOR_MAGIC)
        piton_raise_unhandled("TypeError", "object is not an iterator");
    if (it->index >= it->length) { piton_raise("StopIteration", ""); return 0; }
    unsigned char c = (unsigned char)it->str[it->index++];
    char *p = malloc(2);
    p[0] = (char)c; p[1] = 0;
    return (int64_t)p;
}

void *piton_seq_slice(void *raw, int64_t lo, int64_t hi) {
    PitonCollection *c = raw;
    if (!c) return NULL;
    int64_t n = c->length;
    if (lo < 0) lo += n;
    if (hi < 0) hi += n;
    if (lo < 0) lo = 0;
    if (hi > n) hi = n;
    if (hi < lo) hi = lo;
    PitonCollection *r = piton_collection_new(c->kind, hi - lo);
    r->length = hi - lo;
    for (int64_t i = 0; i < hi - lo; ++i) {
        int64_t v = c->items[lo + i];
        if (pv_tag(v) == PITON_TAG_OBJECT) {
            PitonHeader *h = (PitonHeader *)pv_payload(v);
            if (h) h->refcount++;
        }
        r->items[i] = v;
    }
    return r;
}

/* ── STR_METHODS_V1 (ASCII + fail-closed non-ASCII) ───────────────────────── */

int64_t piton_str_len(const char *s) { return (int64_t)strlen(s); }
int64_t piton_str_cmp(const char *a, const char *b) { return (int64_t)strcmp(a, b); }
/* FMT_SPEC_V1: apply a Python str.format() spec to a string value.
   Grammar: [[fill]align][sign][#][0][width][,][.precision][type]
   The value arrives already converted to the target type's string
   (backend converts ints to hex/octal/binary before calling). Handles
   fill/align/width/sign/zero-pad/thousands/precision; unknown specs
   fail closed (return NULL) so the caller can reject at build. */
char *piton_str_apply_spec(const char *s, const char *spec) {
    if (!s || !spec || !*spec) return NULL;
    const char *p = spec;
    char fill = ' ';
    int left = 0, center = 0;
    /* [[fill]align] */
    if (p[1] && (p[1] == '<' || p[1] == '>' || p[1] == '^' || p[1] == '=')) {
        fill = p[0];
        p += 2;
    } else if (*p == '<' || *p == '>' || *p == '^' || *p == '=') {
        p += 1;
    }
    if (p[-1] == '<') left = 1;
    else if (p[-1] == '^') center = 1;
    else if (p[-1] == '=') { /* sign-aware: treat as right */ }
    /* [sign] */
    int sign = 0; /* 0=neg-only, 1=always, 2=space */
    if (*p == '+') { sign = 1; p += 1; }
    else if (*p == '-') { p += 1; }
    else if (*p == ' ') { sign = 2; p += 1; }
    /* [#] */
    if (*p == '#') p += 1;
    /* [0] */
    int zero = 0;
    if (*p == '0') { zero = 1; p += 1; }
    /* [width] */
    long width = 0;
    while (*p >= '0' && *p <= '9') { width = width * 10 + (*p - '0'); p += 1; }
    /* [,] */
    int comma = 0;
    if (*p == ',') { comma = 1; p += 1; }
    /* [.precision] */
    long prec = -1;
    if (*p == '.') {
        p += 1;
        prec = 0;
        while (*p >= '0' && *p <= '9') { prec = prec * 10 + (*p - '0'); p += 1; }
    }
    /* [type] — must be empty here (backend converts before calling) */
    if (*p) return NULL;
    /* Build the core string (sign + thousands + precision for strings). */
    int neg = 0;
    const char *digits = s;
    if (s[0] == '-') { neg = 1; digits = s + 1; }
    size_t dl = strlen(digits);
    /* thousands separator on the integer part */
    char *core = NULL;
    size_t core_len = 0;
    if (comma) {
        /* count digits before any '.' */
        size_t int_len = 0;
        while (int_len < dl && digits[int_len] != '.') int_len++;
        size_t groups = (int_len + 2) / 3;
        core_len = int_len + (groups - 1) + (dl - int_len);
        core = (char *)malloc(core_len + 1);
        size_t o = 0, gi = 0;
        for (size_t i = 0; i < int_len; ++i) {
            if (gi && (int_len - gi) % 3 == 0) core[o++] = ',';
            core[o++] = digits[gi++];
        }
        for (size_t i = int_len; i < dl; ++i) core[o++] = digits[i];
        core[o] = 0;
    } else {
        core_len = dl;
        core = (char *)malloc(dl + 1);
        memcpy(core, digits, dl);
        core[dl] = 0;
    }
    /* precision: truncate strings by bytes */
    if (prec >= 0 && core_len > (size_t)prec) {
        core[prec] = 0;
        core_len = (size_t)prec;
    }
    /* sign prefix */
    const char *sign_str = "";
    if (neg) sign_str = "-";
    else if (sign == 1) sign_str = "+";
    else if (sign == 2) sign_str = " ";
    size_t sign_len = strlen(sign_str);
    size_t total = sign_len + core_len;
    long pad = (width > 0 && total < (size_t)width) ? (width - (long)total) : 0;
    char *out = (char *)malloc(total + (size_t)pad + 1);
    size_t o = 0;
    if (left) {
        memcpy(out + o, sign_str, sign_len); o += sign_len;
        memcpy(out + o, core, core_len); o += core_len;
        for (long i = 0; i < pad; ++i) out[o++] = fill;
    } else if (center) {
        long left_pad = pad / 2, right_pad = pad - left_pad;
        for (long i = 0; i < left_pad; ++i) out[o++] = fill;
        memcpy(out + o, sign_str, sign_len); o += sign_len;
        memcpy(out + o, core, core_len); o += core_len;
        for (long i = 0; i < right_pad; ++i) out[o++] = fill;
    } else {
        if (zero && !center) {
            memcpy(out + o, sign_str, sign_len); o += sign_len;
            for (long i = 0; i < pad; ++i) out[o++] = '0';
        } else {
            for (long i = 0; i < pad; ++i) out[o++] = fill;
            memcpy(out + o, sign_str, sign_len); o += sign_len;
        }
        memcpy(out + o, core, core_len); o += core_len;
    }
    out[o] = 0;
    free(core);
    return out;
}


char *piton_str_repeat(const char *s, int64_t n) {
    if (n <= 0) { char *p = malloc(1); p[0] = 0; return p; }
    size_t sl = strlen(s);
    char *p = malloc(sl * (size_t)n + 1);
    for (int64_t i = 0; i < n; ++i) memcpy(p + i * sl, s, sl);
    p[sl * (size_t)n] = 0;
    return p;
}

char *piton_str_case(const char *s, int upper) {
    size_t n = strlen(s);
    char *p = malloc(n + 1);
    for (size_t i = 0; i < n; ++i) {
        unsigned char c = (unsigned char)s[i];
        if (c >= 0x80) piton_raise_unhandled("ValueError", "str case conversion on non-ASCII text is not supported in the native subset");
        p[i] = (char)(upper ? ((c >= 'a' && c <= 'z') ? c - 32 : c) : ((c >= 'A' && c <= 'Z') ? c + 32 : c));
    }
    p[n] = 0;
    return p;
}

int64_t piton_str_find(const char *s, const char *n) {
    size_t hl = strlen(s), nl = strlen(n);
    if (nl == 0) return 0;
    if (nl > hl) return -1;
    for (size_t i = 0; i + nl <= hl; ++i) {
        size_t j = 0;
        while (j < nl && s[i + j] == n[j]) ++j;
        if (j == nl) return (int64_t)i;
    }
    return -1;
}

/* STR_PREDS_V1 + STR_TRANSFORMS_V1 + STR_PADS_V1: mirror of the Linux
   inline helpers (isalpha/isdigit/isalnum/isspace/istitle/isupper/islower,
   capitalize/title/swapcase, zfill/ljust/rjust/center, count/rfind and the
   raising subindex/subrindex). ASCII subset; isupper/islower/istitle need
   at least one cased character; center follows CPython
   left = marg//2 + (marg & width & 1). */
int64_t piton_str_pred(const char *s, int64_t mode) {
    if (!s || !s[0]) return 0;
    size_t i = 0;
    if (mode == 0 || mode == 1 || mode == 2 || mode == 3) {
        while (s[i]) {
            unsigned char c = (unsigned char)s[i];
            int alpha = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z');
            int dig = c >= '0' && c <= '9';
            if (mode == 0 && !alpha) return 0;
            if (mode == 1 && !dig) return 0;
            if (mode == 2 && !alpha && !dig) return 0;
            if (mode == 3 && !(c == ' ' || c == '\t' || c == '\n' || c == '\r' || c == '\v' || c == '\f')) return 0;
            i++;
        }
        return 1;
    }
    /* cased modes: need at least one cased character */
    int saw_cased = 0;
    for (size_t j = 0; s[j]; ++j) {
        unsigned char c = (unsigned char)s[j];
        if ((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z')) { saw_cased = 1; break; }
    }
    if (!saw_cased) return 0;
    if (mode == 4) { /* istitle: each alpha run starts upper, rest lower */
        int prev_alpha = 0;
        for (size_t j = 0; s[j]; ++j) {
            unsigned char c = (unsigned char)s[j];
            int alpha = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z');
            if (alpha) {
                if (!prev_alpha && !(c >= 'A' && c <= 'Z')) return 0;
                if (prev_alpha && !(c >= 'a' && c <= 'z')) return 0;
            }
            prev_alpha = alpha;
        }
        return 1;
    }
    for (size_t j = 0; s[j]; ++j) {
        unsigned char c = (unsigned char)s[j];
        int alpha = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z');
        if (!alpha) continue;
        if (mode == 5 && !(c >= 'A' && c <= 'Z')) return 0;
        if (mode == 6 && !(c >= 'a' && c <= 'z')) return 0;
    }
    return 1;
}

char *piton_str_capitalize(const char *s) {
    if (!s) return NULL;
    size_t n = strlen(s);
    char *p = (char *)malloc(n + 1);
    for (size_t i = 0; i < n; ++i) {
        char c = s[i];
        if (i == 0 && c >= 'a' && c <= 'z') p[i] = c - 32;
        else if (i > 0 && c >= 'A' && c <= 'Z') p[i] = c + 32;
        else p[i] = c;
    }
    p[n] = 0;
    return p;
}

char *piton_str_title(const char *s) {
    if (!s) return NULL;
    size_t n = strlen(s);
    char *p = (char *)malloc(n + 1);
    int prev_alpha = 0;
    for (size_t i = 0; i < n; ++i) {
        char c = s[i];
        int alpha = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z');
        if (alpha) {
            if (!prev_alpha && c >= 'a' && c <= 'z') p[i] = c - 32;
            else if (prev_alpha && c >= 'A' && c <= 'Z') p[i] = c + 32;
            else p[i] = c;
        } else p[i] = c;
        prev_alpha = alpha;
    }
    p[n] = 0;
    return p;
}

char *piton_str_swapcase(const char *s) {
    if (!s) return NULL;
    size_t n = strlen(s);
    char *p = (char *)malloc(n + 1);
    for (size_t i = 0; i < n; ++i) {
        char c = s[i];
        if (c >= 'a' && c <= 'z') p[i] = c - 32;
        else if (c >= 'A' && c <= 'Z') p[i] = c + 32;
        else p[i] = c;
    }
    p[n] = 0;
    return p;
}

char *piton_str_zfill(const char *s, int64_t width) {
    if (!s) return NULL;
    size_t n = strlen(s);
    int64_t pad = (width > (int64_t)n) ? (width - (int64_t)n) : 0;
    int has_sign = (s[0] == '-' || s[0] == '+');
    char *p = (char *)malloc(n + (size_t)pad + 1);
    size_t o = 0;
    if (pad > 0) {
        if (has_sign) {
            p[o++] = s[0];
            for (int64_t i = 0; i < pad; ++i) p[o++] = '0';
            for (size_t i = 1; i < n; ++i) p[o++] = s[i];
        } else {
            for (int64_t i = 0; i < pad; ++i) p[o++] = '0';
            for (size_t i = 0; i < n; ++i) p[o++] = s[i];
        }
    } else {
        for (size_t i = 0; i < n; ++i) p[o++] = s[i];
    }
    p[o] = 0;
    return p;
}

char *piton_str_just(const char *s, int64_t width, int64_t fill, int64_t mode) {
    if (!s) return NULL;
    size_t n = strlen(s);
    int64_t pad = (width > (int64_t)n) ? (width - (int64_t)n) : 0;
    char f = (char)fill;
    char *p = (char *)malloc(n + (size_t)pad + 1);
    size_t o = 0;
    if (mode == 0) { /* ljust */
        for (size_t i = 0; i < n; ++i) p[o++] = s[i];
        for (int64_t i = 0; i < pad; ++i) p[o++] = f;
    } else if (mode == 1) { /* rjust */
        for (int64_t i = 0; i < pad; ++i) p[o++] = f;
        for (size_t i = 0; i < n; ++i) p[o++] = s[i];
    } else { /* center: left = marg//2 + (marg & width & 1), CPython */
        int64_t lp = pad / 2 + ((pad & width) & 1), rp = pad - lp;
        for (int64_t i = 0; i < lp; ++i) p[o++] = f;
        for (size_t i = 0; i < n; ++i) p[o++] = s[i];
        for (int64_t i = 0; i < rp; ++i) p[o++] = f;
    }
    p[o] = 0;
    return p;
}

int64_t piton_str_count(const char *s, const char *sub) {
    if (!s || !sub) return 0;
    size_t sl = strlen(s), tl = strlen(sub);
    if (tl == 0) return (int64_t)(sl + 1);
    if (tl > sl) return 0;
    int64_t cnt = 0;
    for (size_t i = 0; i + tl <= sl;) {
        size_t j = 0;
        while (j < tl && s[i + j] == sub[j]) ++j;
        if (j == tl) { ++cnt; i += tl; }
        else ++i;
    }
    return cnt;
}

int64_t piton_str_rfind(const char *s, const char *sub) {
    if (!s || !sub) return -1;
    size_t sl = strlen(s), tl = strlen(sub);
    if (tl == 0) return (int64_t)sl;
    if (tl > sl) return -1;
    for (size_t i = sl - tl + 1; i-- > 0;) {
        const char *p = s + i;
        size_t k = 0;
        while (k < tl && p[k] == sub[k]) ++k;
        if (k == tl) return (int64_t)i;
    }
    return -1;
}

int64_t piton_str_subindex(const char *s, const char *n) {
    int64_t i = piton_str_find(s, n);
    if (i < 0) { piton_raise_unhandled("ValueError", "substring not found"); return 0; }
    return i;
}

int64_t piton_str_subrindex(const char *s, const char *n) {
    int64_t i = piton_str_rfind(s, n);
    if (i < 0) { piton_raise_unhandled("ValueError", "substring not found"); return 0; }
    return i;
}


int piton_str_startswith(const char *s, const char *p) {
    size_t hl = strlen(s), nl = strlen(p);
    if (nl > hl) return 0;
    for (size_t i = 0; i < nl; ++i) if (s[i] != p[i]) return 0;
    return 1;
}

int piton_str_endswith(const char *s, const char *p) {
    size_t hl = strlen(s), nl = strlen(p);
    if (nl > hl) return 0;
    for (size_t i = 0; i < nl; ++i) if (s[hl - nl + i] != p[i]) return 0;
    return 1;
}

char *piton_str_replace(const char *s, const char *a, const char *b) {
    size_t sl = strlen(s), al = strlen(a), bl = strlen(b);
    size_t count = 0;
    if (al == 0) { count = sl + 1; }
    else { for (size_t i = 0; i + al <= sl;) { size_t k = 0; while (k < al && s[i + k] == a[k]) ++k; if (k == al) { ++count; i += al; } else ++i; } }
    size_t total = sl + count * bl - (al == 0 ? 0 : count * al);
    char *p = malloc(total + 1);
    size_t o = 0;
    if (al == 0) {
        for (size_t i = 0; i < sl; ++i) { memcpy(p + o, b, bl); o += bl; p[o++] = s[i]; }
        memcpy(p + o, b, bl); o += bl;
    } else {
        for (size_t i = 0; i < sl;) {
            size_t k = 0;
            while (k < al && i + k < sl && s[i + k] == a[k]) ++k;
            if (k == al) { memcpy(p + o, b, bl); o += bl; i += al; }
            else p[o++] = s[i++];
        }
    }
    p[o] = 0;
    return p;
}

static int piton_ws_local(unsigned char c) {
    return c == ' ' || c == '\t' || c == '\n' || c == '\r' || c == '\v' || c == '\f';
}

void *piton_str_split(const char *s, const char *sep) {
    PitonCollection *r = piton_collection_new(1, 0);
    size_t sl = strlen(s);
    if (!sep) {
        size_t i = 0;
        while (i < sl) {
            while (i < sl && piton_ws_local((unsigned char)s[i])) ++i;
            if (i >= sl) break;
            size_t j = i;
            while (j < sl && !piton_ws_local((unsigned char)s[j])) ++j;
            size_t len = j - i;
            char *q = malloc(len + 1);
            memcpy(q, s + i, len); q[len] = 0;
            if (r->length >= r->capacity) { r->capacity = r->capacity ? r->capacity * 2 : 4; r->items = realloc(r->items, (size_t)r->capacity * sizeof(int64_t)); }
            r->items[r->length++] = (int64_t)q;
            i = j;
        }
        return r;
    }
    size_t nl = strlen(sep);
    if (nl == 0) {
        for (size_t k = 0; k <= sl; ++k) {
            char *q = malloc(2);
            q[0] = k < sl ? s[k] : 0; q[1] = 0;
            if (r->length >= r->capacity) { r->capacity = r->capacity ? r->capacity * 2 : 4; r->items = realloc(r->items, (size_t)r->capacity * sizeof(int64_t)); }
            r->items[r->length++] = (int64_t)q;
        }
        return r;
    }
    size_t i = 0;
    while (1) {
        size_t j = i;
        while (j + nl <= sl) { size_t k = 0; while (k < nl && s[j + k] == sep[k]) ++k; if (k == nl) break; ++j; }
        size_t len = j - i;
        char *q = malloc(len + 1);
        memcpy(q, s + i, len); q[len] = 0;
        if (r->length >= r->capacity) { r->capacity = r->capacity ? r->capacity * 2 : 4; r->items = realloc(r->items, (size_t)r->capacity * sizeof(int64_t)); }
        r->items[r->length++] = (int64_t)q;
        if (j + nl > sl) break;
        i = j + nl;
    }
    return r;
}

static int piton_in_chars(unsigned char c, const char *chars) {
    if (!chars) return 0;
    for (; *chars; ++chars) if ((unsigned char)*chars == c) return 1;
    return 0;
}

char *piton_str_strip_chars(const char *s, const char *chars, int mode) {
    if (!s) return (char *)"";
    size_t n = strlen(s), a = 0, b = n;
    if (mode != 2) while (a < n && piton_in_chars((unsigned char)s[a], chars)) ++a;
    if (mode != 1) while (b > a && piton_in_chars((unsigned char)s[b - 1], chars)) --b;
    char *p = malloc(b - a + 1);
    memcpy(p, s + a, b - a); p[b - a] = 0;
    return p;
}

char *piton_str_strip(const char *s, int mode) {
    size_t n = strlen(s), a = 0, b = n;
    if (mode != 2) while (a < n && piton_ws_local((unsigned char)s[a])) ++a;
    if (mode != 1) while (b > a && piton_ws_local((unsigned char)s[b - 1])) --b;
    char *p = malloc(b - a + 1);
    memcpy(p, s + a, b - a); p[b - a] = 0;
    return p;
}

/* Boxed string item access: the OBJECT payload is a PitonStr*, NOT
 * plain C text — read data/len through the struct. Returns NULL when the
 * item is not a boxed string. */
static const char *piton_boxed_str_data(int64_t item, size_t *out_len) {
    if (pv_tag(item) != PITON_TAG_OBJECT) return NULL;
    PitonHeader *h = (PitonHeader *)pv_payload(item);
    if (!h || h->sub_tag != SUB_TAG_STR) return NULL;
    PitonStr *s = (PitonStr *)h;
    if (out_len) *out_len = (size_t)s->len;
    return s->data ? s->data : "";
}

char *piton_str_join(const char *sep, void *raw) {
    PitonCollection *items = raw;
    size_t sl = strlen(sep);
    size_t total = 0;
    int64_t cnt = items ? items->length : 0;
    for (int64_t i = 0; i < cnt; ++i) {
        size_t el = 0;
        if (!piton_boxed_str_data(items->items[i], &el))
            piton_raise_unhandled("TypeError", "sequence item is not a string");
        total += el;
    }
    total += sl * (size_t)(cnt > 0 ? cnt - 1 : 0);
    char *p = malloc(total + 1);
    size_t o = 0;
    for (int64_t i = 0; i < cnt; ++i) {
        if (i) { memcpy(p + o, sep, sl); o += sl; }
        size_t el = 0;
        const char *data = piton_boxed_str_data(items->items[i], &el);
        memcpy(p + o, data, el); o += el;
    }
    p[o] = 0;
    return p;
}

/* ── COLL_METHODS_V1 ──────────────────────────────────────────────────── */

int64_t piton_seq_pop(void *raw, int64_t i) {
    PitonCollection *c = raw;
    if (!c || c->length <= 0) piton_raise_unhandled("IndexError", "pop from empty list");
    if (i < 0) i += c->length;
    if (i < 0 || i >= c->length) piton_raise_unhandled("IndexError", "pop index out of range");
    int64_t v = c->items[i];
    for (int64_t j = i; j + 1 < c->length; ++j) c->items[j] = c->items[j + 1];
    --c->length;
    if (pv_tag(v) == PITON_TAG_INT) return pv_payload_signed(v);
    if (pv_tag(v) == PITON_TAG_BOOL) return pv_payload(v) ? 1 : 0;
    return v;
}

void piton_seq_reverse(void *raw) {
    PitonCollection *c = raw;
    if (!c) return;
    for (int64_t i = 0, j = c->length - 1; i < j; ++i, --j) {
        int64_t t = c->items[i]; c->items[i] = c->items[j]; c->items[j] = t;
    }
}

void piton_seq_insert(void *raw, int64_t i, int64_t value, int64_t type_tag) {
    PitonCollection *c = raw;
    if (!c) return;
    if (i < 0) i += c->length;
    if (i < 0) i = 0;
    if (i > c->length) i = c->length;
    if (c->length >= c->capacity) {
        int64_t nc = c->capacity ? c->capacity * 2 : 4;
        c->items = realloc(c->items, (size_t)nc * sizeof(int64_t));
        c->capacity = nc;
    }
    for (int64_t j = c->length; j > i; --j) c->items[j] = c->items[j - 1];
    c->items[i] = (type_tag == 0) ? pv_int(value) : pv_encode(PITON_TAG_OBJECT, value);
    ++c->length;
}

int64_t piton_seq_count(void *raw, int64_t value, int64_t type_tag) {
    PitonCollection *c = raw;
    if (!c) return 0;
    int64_t needle = (type_tag == 0) ? pv_int(value) : pv_encode(PITON_TAG_OBJECT, value);
    int64_t n = 0;
    for (int64_t i = 0; i < c->length; ++i)
        if (c->items[i] == needle) ++n;
    return n;
}

void piton_seq_sort(void *raw) {
    PitonCollection *c = raw;
    if (!c || c->length < 2) return;
    for (int64_t i = 0; i < c->length; ++i)
        if (pv_tag(c->items[i]) != PITON_TAG_INT)
            piton_raise_unhandled("TypeError", "'<' not supported between incompatible types");
    for (int64_t i = 1; i < c->length; ++i) {
        int64_t value = c->items[i], j = i;
        while (j > 0 && pv_payload_signed(c->items[j - 1]) > pv_payload_signed(value)) {
            c->items[j] = c->items[j - 1]; --j;
        }
        c->items[j] = value;
    }
}

int64_t piton_dict_get_d(void *raw, int64_t key, int64_t dflt) {
    PitonDict *d = raw;
    if (!d) return dflt;
    int64_t ek = pv_int(key);
    for (int64_t i = 0; i < d->length; ++i)
        if (piton_value_eq_raw(d->entries[i].key, ek)) {
            int64_t v = d->entries[i].value;
            if (pv_tag(v) == PITON_TAG_INT) return pv_payload_signed(v);
            if (pv_tag(v) == PITON_TAG_BOOL) return pv_payload(v) ? 1 : 0;
            return v;
        }
    return dflt;
}

int64_t piton_dict_get_1(void *raw, int64_t key) {
    PitonDict *d = raw;
    if (d) {
        int64_t ek = pv_int(key);
        for (int64_t i = 0; i < d->length; ++i)
            if (piton_value_eq_raw(d->entries[i].key, ek)) {
                int64_t v = d->entries[i].value;
                if (pv_tag(v) == PITON_TAG_INT) return pv_payload_signed(v);
                if (pv_tag(v) == PITON_TAG_BOOL) return pv_payload(v) ? 1 : 0;
                return v;
            }
    }
    /* single-arg get on a missing key: the untagged model cannot print an
       int-or-None union, so it fails loud (consistent with d[k] here and
       with the Linux backend) instead of a silent wrong value. */
    piton_raise_unhandled("KeyError", "key not found");
    return 0;
}

int64_t piton_seq_index(void *raw, int64_t value, int64_t type_tag) {
    PitonCollection *c = raw;
    if (!c) { piton_raise_unhandled("ValueError", "sequence.index(x): x not in sequence"); return 0; }
    int64_t needle = (type_tag == 0) ? pv_int(value) : pv_encode(PITON_TAG_OBJECT, value);
    for (int64_t i = 0; i < c->length; ++i) {
        if (piton_value_eq_raw(c->items[i], needle)) return i;
    }
    piton_raise_unhandled("ValueError", "sequence.index(x): x not in sequence");
    return 0;
}

void piton_dict_clear(void *raw) {
    PitonDict *d = raw;
    if (d) d->length = 0;
}

void *piton_dict_copy(void *raw) {
    PitonDict *d = raw;
    if (!d) return NULL;
    PitonDict *r = piton_dict_new((int)d->length);
    r->length = d->length;
    for (int64_t i = 0; i < d->length; ++i) r->entries[i] = d->entries[i];
    return r;
}

int64_t piton_dict_pop(void *raw, int64_t key, int64_t has_def, int64_t def_val) {
    PitonDict *d = raw;
    if (d) {
        int64_t ek = pv_int(key);
        for (int64_t i = 0; i < d->length; ++i) {
            if (piton_value_eq_raw(d->entries[i].key, ek)) {
                int64_t v = d->entries[i].value;
                for (int64_t j = i; j + 1 < d->length; ++j) d->entries[j] = d->entries[j + 1];
                --d->length;
                if (pv_tag(v) == PITON_TAG_INT) return pv_payload_signed(v);
                if (pv_tag(v) == PITON_TAG_BOOL) return pv_payload(v) ? 1 : 0;
                return v;
            }
        }
    }
    if (has_def) return def_val;
    piton_raise_unhandled("KeyError", "key not found");
    return 0;
}

void piton_dict_put(void *raw, int64_t key, int64_t value);
int64_t piton_dict_setdefault(void *raw, int64_t key, int64_t def_val) {
    PitonDict *d = raw;
    if (d) {
        int64_t ek = pv_int(key);
        for (int64_t i = 0; i < d->length; ++i) {
            if (piton_value_eq_raw(d->entries[i].key, ek)) {
                int64_t v = d->entries[i].value;
                if (pv_tag(v) == PITON_TAG_INT) return pv_payload_signed(v);
                if (pv_tag(v) == PITON_TAG_BOOL) return pv_payload(v) ? 1 : 0;
                return v;
            }
        }
        piton_dict_put(d, key, def_val);
    }
    return def_val;
}

int64_t piton_dict_pop_tagged(void *raw, int64_t key, int64_t has_def, int64_t def_val) {
    /* DICT_POP_TAGGED_V1: clave TAGGEADA (str boxeado), espejo de
     * piton_dict_get_tagged_1. piton_dict_pop fuerza pv_int(key) y con
     * claves str nunca encontraba la entrada (KeyError falso). */
    PitonDict *d = raw;
    if (d) {
        for (int64_t i = 0; i < d->length; ++i) {
            if (piton_value_eq_raw(d->entries[i].key, key)) {
                int64_t v = d->entries[i].value;
                for (int64_t j = i; j + 1 < d->length; ++j) d->entries[j] = d->entries[j + 1];
                --d->length;
                /* VERBATIM como piton_dict_get_tagged_1: el valor sale
                 * taggeado y el consumidor (slot) decodifica; mezclar
                 * raw/tagged rompia el print. */
                return v;
            }
        }
    }
    if (has_def) return def_val;
    piton_raise_unhandled("KeyError", "key not found");
    return 0;
}

int64_t piton_dict_setdefault_tagged(void *raw, int64_t key, int64_t def_val) {
    /* DICT_SETDEFAULT_TAGGED_V1: mismo motivo que pop; el insert usa
     * piton_dict_put_tagged, que guarda la clave tal cual (taggeada) y
     * compara por contenido. */
    PitonDict *d = raw;
    if (d) {
        for (int64_t i = 0; i < d->length; ++i) {
            if (piton_value_eq_raw(d->entries[i].key, key)) {
                /* VERBATIM (ver pop_tagged). */
                return d->entries[i].value;
            }
        }
        piton_dict_put_tagged(d, key, def_val);
    }
    return def_val;
}

char *piton_str_removeprefix(const char *s, const char *prefix) {
    if (!s || !prefix) return (char *)s;
    size_t pl = strlen(prefix), sl = strlen(s);
    if (sl >= pl && memcmp(s, prefix, pl) == 0) {
        size_t rem = sl - pl;
        char *r = malloc(rem + 1);
        memcpy(r, s + pl, rem);
        r[rem] = 0;
        return r;
    }
    char *r = malloc(sl + 1);
    memcpy(r, s, sl + 1);
    return r;
}

char *piton_str_removesuffix(const char *s, const char *suffix) {
    if (!s || !suffix) return (char *)s;
    size_t sufl = strlen(suffix), sl = strlen(s);
    if (sl >= sufl && memcmp(s + (sl - sufl), suffix, sufl) == 0) {
        size_t rem = sl - sufl;
        char *r = malloc(rem + 1);
        memcpy(r, s, rem);
        r[rem] = 0;
        return r;
    }
    char *r = malloc(sl + 1);
    memcpy(r, s, sl + 1);
    return r;
}

/* CPython {} / {N} positional substitution with {{ }} escapes; {name},
   format specs and keywords are out of subset (runtime error, same
   convention as the other helpers). Extra args are ignored. */
/* %r quoting (CPython repr preference: single unless the text holds a
   lone single-quote; backslash/newline/tab/CR escaped) and %c validation. */
char *piton_str_quote(const char *s) {
    size_t n = strlen(s);
    int q = 0;
    for (size_t i = 0; i < n; ++i) if (s[i] == '\'') q = 1;
    char qc = q ? '"' : '\'';
    size_t extra = 0;
    for (size_t i = 0; i < n; ++i) {
        unsigned char c = (unsigned char)s[i];
        if (c == '\\' || c == '\n' || c == '\t' || c == '\r' || (unsigned char)c == qc) extra += 1;
    }
    char *p = malloc(n + extra + 3);
    size_t o = 0;
    p[o++] = qc;
    for (size_t i = 0; i < n; ++i) {
        unsigned char c = (unsigned char)s[i];
        if (c == '\\') { p[o++] = '\\'; p[o++] = '\\'; }
        else if (c == '\n') { p[o++] = '\\'; p[o++] = 'n'; }
        else if (c == '\t') { p[o++] = '\\'; p[o++] = 't'; }
        else if (c == '\r') { p[o++] = '\\'; p[o++] = 'r'; }
        else if (c == qc) { p[o++] = '\\'; p[o++] = c; }
        else p[o++] = c;
    }
    p[o++] = qc; p[o] = 0;
    return p;
}

const char *piton_str_single_char(const char *s) {
    if (strlen(s) != 1) { piton_raise("TypeError", "%c requires int or char"); return 0; }
    return s;
}

int64_t piton_chr(int64_t cp);
char *piton_str_from_int_base(int64_t v, int64_t base, int64_t upper) {
    char *p = (char *)malloc(70);
    size_t o = 0;
    unsigned long long u;
    if (v < 0) { p[o++] = '-'; u = (unsigned long long)(-(v + 1)) + 1; }
    else u = (unsigned long long)v;
    const char *digits = upper ? "0123456789ABCDEF" : "0123456789abcdef";
    char tmp[64];
    int n = 0;
    do { tmp[n++] = digits[u % (unsigned)base]; u /= (unsigned)base; } while (u);
    while (n) p[o++] = tmp[--n];
    p[o] = 0;
    return p;
}

static size_t piton_utf8_chars(const char *s, size_t maxbytes) {
    size_t i = 0;
    long cc = 0;
    while (s[i] && (size_t)cc < maxbytes) {
        unsigned char c = (unsigned char)s[i];
        size_t adv = 1;
        if (c >= 0x80) {
            if ((c & 0xE0) == 0xC0) adv = 2;
            else if ((c & 0xF0) == 0xE0) adv = 3;
            else if ((c & 0xF8) == 0xF0) adv = 4;
        }
        i += adv;
        ++cc;
    }
    return i;
}

/* P14: width/precision/flags padding. flags bit0 = '-', bit1 = '0',
   bit2 = numeric (d/x/X/o: sign-aware zero padding, precision pads the
   digits with zeros; text: precision truncates by characters). */
char *piton_str_pad(const char *s, int64_t width, int64_t prec, int64_t flags) {
    int isnum = (flags & 4) != 0;
    int neg = 0;
    const char *digits = s;
    if (isnum && s[0] == '-') { neg = 1; digits = s + 1; }
    size_t dl = strlen(digits);
    const char *core = digits;
    size_t cl = dl;
    if (prec >= 0) {
        if (isnum) {
            size_t need = (size_t)prec;
            if (dl == 1 && digits[0] == '0' && prec == 0) need = 0;
            if (dl < need) {
                char *pad = (char *)malloc(need + 1);
                for (size_t i = 0; i < need - dl; ++i) pad[i] = '0';
                memcpy(pad + need - dl, digits, dl);
                pad[need] = 0;
                core = pad;
                cl = need;
            }
        } else {
            size_t cut = piton_utf8_chars(s, (size_t)prec);
            char *tr = (char *)malloc(cut + 1);
            memcpy(tr, s, cut);
            tr[cut] = 0;
            core = tr;
            cl = cut;
            neg = 0;
        }
    }
    size_t totallen = cl + (neg ? 1 : 0);
    int64_t pad = (width > 0 && totallen < (size_t)width) ? (width - (int64_t)totallen) : 0;
    int left = (flags & 1) != 0;
    int zero = (flags & 2) && !left && isnum && prec < 0;
    char *out = (char *)malloc(totallen + (size_t)pad + 1);
    size_t o = 0;
    if (!left) {
        if (zero) {
            if (neg) out[o++] = '-';
            for (int64_t i = 0; i < pad; ++i) out[o++] = '0';
        } else {
            for (int64_t i = 0; i < pad; ++i) out[o++] = ' ';
            if (neg) out[o++] = '-';
        }
    } else if (neg) {
        out[o++] = '-';
    }
    memcpy(out + o, core, cl);
    o += cl;
    if (left) {
        for (int64_t i = 0; i < pad; ++i) out[o++] = ' ';
    }
    out[o] = 0;
    return out;
}

int64_t piton_percent_chr(int64_t cp) {
    if (cp < 0 || cp > 0x10FFFF) {
        piton_raise("OverflowError", "%c arg not in range(0x110000)");
        return 0;
    }
    return piton_chr(cp);
}

char *piton_str_format(const char *t, int64_t n, const char **av) {
    size_t total = 0;
    int auto_idx = 0;
    for (size_t i = 0; t[i];) {
        if (t[i] == '{') {
            if (t[i + 1] == '{') { total += 1; i += 2; continue; }
            size_t j = i + 1;
            int idx = -2, has = 0;
            if (t[j] == '}') { idx = auto_idx++; j += 1; has = 1; }
            else {
                idx = 0;
                while (t[j] >= '0' && t[j] <= '9') { idx = idx * 10 + (t[j] - '0'); j += 1; has = 1; }
                if (has && t[j] == '}') { j += 1; } else { has = 0; }
            }
            if (!has) piton_raise_unhandled("ValueError", "single '{' in format string");
            if (idx < 0 || idx >= n) piton_raise_unhandled("IndexError", "replacement index out of range");
            total += strlen(av[idx]); i = j;
        } else if (t[i] == '}') {
            if (t[i + 1] == '}') { total += 1; i += 2; }
            else piton_raise_unhandled("ValueError", "single '}' in format string");
        } else { total += 1; i += 1; }
    }
    char *p = malloc(total + 1);
    size_t o = 0;
    auto_idx = 0;
    for (size_t i = 0; t[i];) {
        if (t[i] == '{') {
            if (t[i + 1] == '{') { p[o++] = '{'; i += 2; continue; }
            size_t j = i + 1;
            int idx;
            if (t[j] == '}') { idx = auto_idx++; j += 1; }
            else { idx = 0; while (t[j] >= '0' && t[j] <= '9') { idx = idx * 10 + (t[j] - '0'); j += 1; } j += 1; }
            size_t el = strlen(av[idx]);
            memcpy(p + o, av[idx], el); o += el; i = j;
        } else if (t[i] == '}') { p[o++] = '}'; i += 2; }
        else p[o++] = t[i++];
    }
    p[o] = 0;
    return p;
}


int piton_set_contains(void *raw, int64_t value, int64_t type_tag) {
    PitonSet *s = raw;
    if (!s) return 0;
    int64_t needle = piton_encode_needle(value, type_tag);
    for (int64_t i = 0; i < s->length; ++i)
        if (s->items[i] == needle) return 1;
    return 0;
}

int64_t piton_set_contains_tagged(void *raw, int64_t needle) {
    PitonSet *s = raw;
    if (!s) return 0;
    for (int64_t i = 0; i < s->length; ++i)
        if (piton_value_eq_raw(s->items[i], needle)) return 1;
    return 0;
}

void piton_collection_free(void *raw) {
    if (!raw) return;
    piton_value_deep_free(pv_encode(PITON_TAG_OBJECT, (int64_t)raw));
}

int64_t piton_collection_live_count(void) { return live_collections; }

/* ── Dict API ──────────────────────────────────────────────────────────── */

void *piton_dict_new(int64_t capacity) {
    if (capacity < 0) capacity = 0;
    PitonDict *d = calloc(1, sizeof(*d));
    d->header.sub_tag = SUB_TAG_DICT;
    d->header.refcount = 1;
    d->capacity = capacity;
    if (capacity > 0) d->entries = calloc((size_t)capacity, sizeof(PitonDictEntry));
    piton_gc_register(d);
    ++live_dicts;
    return d;
}

void piton_dict_put(void *raw, int64_t key, int64_t value) {
    PitonDict *d = raw;
    if (!d) return;
    int64_t ek = pv_int(key), ev = pv_int(value);  /* auto-encode */
    for (int64_t i = 0; i < d->length; ++i)
        if (piton_value_eq_raw(d->entries[i].key, ek)) {
            piton_value_deep_free(d->entries[i].value);
            d->entries[i].value = ev;
            return;
        }
    if (d->length >= d->capacity) {
        int64_t new_cap = d->capacity ? d->capacity * 2 : 4;
        d->entries = realloc(d->entries, (size_t)new_cap * sizeof(PitonDictEntry));
        memset(d->entries + d->capacity, 0, (size_t)(new_cap - d->capacity) * sizeof(PitonDictEntry));
        d->capacity = new_cap;
    }
    d->entries[d->length].key = ek;
    d->entries[d->length].value = ev;
    ++d->length;
}

int64_t piton_dict_get(void *raw, int64_t key) {
    PitonDict *d = raw;
    if (!d) return pv_none();
    int64_t ek = pv_int(key);
    for (int64_t i = 0; i < d->length; ++i)
        if (piton_value_eq_raw(d->entries[i].key, ek)) {
            int64_t v = d->entries[i].value;
            if (pv_tag(v) == PITON_TAG_INT) return pv_payload_signed(v);
            if (pv_tag(v) == PITON_TAG_BOOL) return pv_payload(v) ? 1 : 0;
            return v;
        }
    return pv_none();
}

int64_t piton_dict_len(void *raw) {
    PitonDict *d = raw;
    return d ? d->length : 0;
}

void piton_dict_print_raw(void *raw) {
    piton_value_print_inner(pv_encode(PITON_TAG_OBJECT, (int64_t)raw), 0);
}

void piton_dict_print(void *raw) {
    piton_dict_print_raw(raw);
    putchar('\n');
}

void piton_dict_free(void *raw) {
    if (!raw) return;
    piton_value_deep_free(pv_encode(PITON_TAG_OBJECT, (int64_t)raw));
}

int64_t piton_dict_live_count(void) { return live_dicts; }

/* ── CALL_UNPACKING_DYNAMIC4_V1 ─────────────────────────────────────────── */

/* Expand a list/tuple into a physical argument buffer (max 4 slots).
   The emitter statically guarantees `raw` is a sequence; the kind field is
   still rechecked defensively. Values are decoded the same way as
   piton_collection_get: INT -> payload, BOOL -> 0/1, others as raw bits.
   Returns the number of items written; raises TypeError through the
   exception channel and returns -1 on violation. */
int64_t piton_unpack_seq4(void *raw, int64_t capacity, int64_t *out4) {
    PitonCollection *c = raw;
    if (!c) {
        piton_raise("TypeError", "argument after * must be a sequence");
        return -1;
    }
    if (c->kind != 1 && c->kind != 2) {
        piton_raise("TypeError", "argument after * must be a list or tuple");
        return -1;
    }
    if (c->length > capacity) {
        piton_raise("TypeError", "too many positional arguments for call");
        return -1;
    }
    for (int64_t i = 0; i < c->length; ++i) {
        int64_t v = c->items[i];
        if (pv_tag(v) == PITON_TAG_INT) { out4[i] = pv_payload_signed(v); continue; }
        if (pv_tag(v) == PITON_TAG_BOOL) { out4[i] = pv_payload(v) ? 1 : 0; continue; }
        out4[i] = v;
    }
    return c->length;
}

/* Expand a string-keyed dict into argument slots by parameter name.
   Contract: every entry key is an interned C string pointer, enforced
   statically by the emitter (CALL_UNPACKING_DYNAMIC4_V1 only admits dicts
   built from constant string keys). `mask` tracks already-bound slots
   (1<<index), catching duplicate keywords across successive `**` expansions
   in the same call. Returns 0 on success; raises TypeError through the
   exception channel and returns -1 on violation. */
int64_t piton_dict_unpack4(void *raw, const char **names, int64_t count,
                           int64_t *out4, int64_t *mask) {
    PitonDict *d = raw;
    if (!d) {
        piton_raise("TypeError", "argument after ** must be a dict");
        return -1;
    }
    for (int64_t i = 0; i < d->length; ++i) {
        const char *key = (const char *)pv_payload(d->entries[i].key);
        if (!key) {
            piton_raise("TypeError", "keywords must be strings");
            return -1;
        }
        int64_t matched = -1;
        for (int64_t j = 0; j < count; ++j)
            if (strcmp(key, names[j]) == 0) { matched = j; break; }
        if (matched < 0) {
            piton_raise("TypeError", "unexpected keyword argument in ** expansion");
            return -1;
        }
        if (*mask & (1LL << matched)) {
            piton_raise("TypeError", "multiple values for argument");
            return -1;
        }
        *mask |= (1LL << matched);
        int64_t v = d->entries[i].value;
        if (pv_tag(v) == PITON_TAG_INT) { out4[matched] = pv_payload_signed(v); continue; }
        if (pv_tag(v) == PITON_TAG_BOOL) { out4[matched] = pv_payload(v) ? 1 : 0; continue; }
        out4[matched] = v;
    }
    return 0;
}

/* ── Set API ───────────────────────────────────────────────────────────── */

void *piton_set_new(int64_t capacity) {
    if (capacity < 0) capacity = 0;
    PitonSet *s = calloc(1, sizeof(*s));
    s->header.sub_tag = SUB_TAG_SET;
    s->header.refcount = 1;
    s->capacity = capacity;
    if (capacity > 0) s->items = calloc((size_t)capacity, sizeof(int64_t));
    piton_gc_register(s);
    ++live_sets;
    return s;
}

void piton_set_add(void *raw, int64_t value) {
    PitonSet *s = raw;
    if (!s) return;
    int64_t ev = pv_int(value);  /* auto-encode */
    for (int64_t i = 0; i < s->length; ++i)
        if (piton_value_eq_raw(s->items[i], ev)) return;
    if (s->length >= s->capacity) {
        int64_t new_cap = s->capacity ? s->capacity * 2 : 4;
        s->items = realloc(s->items, (size_t)new_cap * sizeof(int64_t));
        memset(s->items + s->capacity, 0, (size_t)(new_cap - s->capacity) * sizeof(int64_t));
        s->capacity = new_cap;
    }
    s->items[s->length++] = ev;
}

void piton_set_add_str(void *raw, const char *value) {
    PitonSet *s = raw;
    if (!s) return;
    int64_t ev = piton_box_str_tagged(value);
    for (int64_t i = 0; i < s->length; ++i)
        if (piton_value_eq_raw(s->items[i], ev)) return;
    if (s->length >= s->capacity) {
        int64_t new_cap = s->capacity ? s->capacity * 2 : 4;
        s->items = realloc(s->items, (size_t)new_cap * sizeof(int64_t));
        memset(s->items + s->capacity, 0, (size_t)(new_cap - s->capacity) * sizeof(int64_t));
        s->capacity = new_cap;
    }
    s->items[s->length++] = ev;
}

int64_t piton_set_len(void *raw) {
    PitonSet *s = raw;
    return s ? s->length : 0;
}

void piton_set_print_raw(void *raw) {
    piton_value_print_inner(pv_encode(PITON_TAG_OBJECT, (int64_t)raw), 0);
}

void piton_set_print(void *raw) {
    piton_set_print_raw(raw);
    putchar('\n');
}

void piton_set_free(void *raw) {
    if (!raw) return;
    piton_value_deep_free(pv_encode(PITON_TAG_OBJECT, (int64_t)raw));
}

int64_t piton_set_live_count(void) { return live_sets; }

void piton_set_clear(void *raw) {
    PitonSet *s = raw;
    if (s) s->length = 0;
}

void *piton_set_copy(void *raw) {
    PitonSet *s = raw;
    if (!s) return NULL;
    PitonSet *r = piton_set_new(s->length);
    r->length = s->length;
    for (int64_t i = 0; i < s->length; ++i) r->items[i] = s->items[i];
    return r;
}

int64_t piton_set_pop(void *raw) {
    PitonSet *s = raw;
    if (!s || s->length <= 0) {
        piton_raise_unhandled("KeyError", "pop from an empty set");
        return 0;
    }
    int64_t v = s->items[--s->length];
    if (pv_tag(v) == PITON_TAG_INT) return pv_payload_signed(v);
    if (pv_tag(v) == PITON_TAG_BOOL) return pv_payload(v) ? 1 : 0;
    return v;
}

void *piton_set_union(void *a_raw, void *b_raw) {
    PitonSet *a = a_raw, *b = b_raw;
    PitonSet *r = piton_set_new((a ? a->length : 0) + (b ? b->length : 0));
    if (a) for (int64_t i = 0; i < a->length; ++i) {
        if (!piton_set_contains_tagged(r, a->items[i])) r->items[r->length++] = a->items[i];
    }
    if (b) for (int64_t i = 0; i < b->length; ++i) {
        if (!piton_set_contains_tagged(r, b->items[i])) r->items[r->length++] = b->items[i];
    }
    return r;
}

void *piton_set_intersection(void *a_raw, void *b_raw) {
    PitonSet *a = a_raw, *b = b_raw;
    PitonSet *r = piton_set_new(a ? a->length : 0);
    if (a && b) {
        for (int64_t i = 0; i < a->length; ++i) {
            if (piton_set_contains_tagged(b, a->items[i])) r->items[r->length++] = a->items[i];
        }
    }
    return r;
}

void *piton_set_difference(void *a_raw, void *b_raw) {
    PitonSet *a = a_raw, *b = b_raw;
    PitonSet *r = piton_set_new(a ? a->length : 0);
    if (a) {
        for (int64_t i = 0; i < a->length; ++i) {
            if (!b || !piton_set_contains_tagged(b, a->items[i])) r->items[r->length++] = a->items[i];
        }
    }
    return r;
}

void *piton_set_sym_diff(void *a_raw, void *b_raw) {
    PitonSet *a = a_raw, *b = b_raw;
    PitonSet *r = piton_set_new((a ? a->length : 0) + (b ? b->length : 0));
    if (a) {
        for (int64_t i = 0; i < a->length; ++i) {
            if (!b || !piton_set_contains_tagged(b, a->items[i])) r->items[r->length++] = a->items[i];
        }
    }
    if (b) {
        for (int64_t i = 0; i < b->length; ++i) {
            if (!a || !piton_set_contains_tagged(a, b->items[i])) r->items[r->length++] = b->items[i];
        }
    }
    return r;
}

int64_t piton_set_issubset(void *a_raw, void *b_raw) {
    PitonSet *a = a_raw, *b = b_raw;
    if (!a) return 1;
    if (!b) return a->length == 0;
    for (int64_t i = 0; i < a->length; ++i) {
        if (!piton_set_contains_tagged(b, a->items[i])) return 0;
    }
    return 1;
}

int64_t piton_set_issuperset(void *a_raw, void *b_raw) {
    return piton_set_issubset(b_raw, a_raw);
}

int64_t piton_set_isdisjoint(void *a_raw, void *b_raw) {
    PitonSet *a = a_raw, *b = b_raw;
    if (!a || !b) return 1;
    for (int64_t i = 0; i < a->length; ++i) {
        if (piton_set_contains_tagged(b, a->items[i])) return 0;
    }
    return 1;
}

void piton_set_update(void *a_raw, void *b_raw) {
    PitonSet *a = a_raw, *b = b_raw;
    if (a && b) {
        for (int64_t i = 0; i < b->length; ++i) {
            if (!piton_set_contains_tagged(a, b->items[i])) {
                if (a->length >= a->capacity) {
                    int64_t new_cap = a->capacity ? a->capacity * 2 : 4;
                    a->items = realloc(a->items, (size_t)new_cap * sizeof(int64_t));
                    memset(a->items + a->capacity, 0, (size_t)(new_cap - a->capacity) * sizeof(int64_t));
                    a->capacity = new_cap;
                }
                a->items[a->length++] = b->items[i];
            }
        }
    }
}

/* ── Closure escape (CLOSURES_COMPLETE_V1) ───────────────────────────── */

#define PITON_CLOSURE_MAGIC 0x5049544EC10557LL

typedef struct {
    int64_t magic;
    int64_t addr;
    int64_t n_args;        /* fixed params (closures with *args keep the count WITHOUT the vararg slot) */
    int64_t n_cells;
    int64_t *cells;
    int64_t has_vararg;    /* VARIADIC_CLOSURE_V1: pack extras into a tuple at frame[n_cells+n_args] */
} PitonClosure;

#define PITON_BOUND_METHOD_MAGIC 0x5049544E424D4554LL
typedef struct { int64_t magic, addr, self, n_args; } PitonBoundMethod;
int64_t piton_bound_method_new(int64_t addr, int64_t n_args, int64_t self) {
    PitonBoundMethod *m = calloc(1, sizeof(*m));
    m->magic = PITON_BOUND_METHOD_MAGIC; m->addr = addr; m->self = self; m->n_args = n_args;
    return (int64_t)m;
}
int64_t piton_bound_method_self(int64_t raw) {
    PitonBoundMethod *m = (PitonBoundMethod *)raw;
    if (!m || m->magic != PITON_BOUND_METHOD_MAGIC) {
        fprintf(stderr, "AttributeError: bound method has no __self__\n"); exit(1);
    }
    return m->self;
}

int64_t piton_closure_new8(int64_t addr, int64_t n_args, int64_t n_cells,
                           int64_t c0, int64_t c1, int64_t c2, int64_t c3) {
    PitonClosure *c = calloc(1, sizeof(PitonClosure));
    c->magic = PITON_CLOSURE_MAGIC;
    c->addr = addr;
    c->n_args = n_args;
    c->n_cells = n_cells;
    int64_t cs[4] = {c0, c1, c2, c3};
    c->cells = calloc((size_t)n_cells, sizeof(*c->cells));
    for (int i = 0; i < n_cells && i < 4; i++) c->cells[i] = cs[i];
    return (int64_t)c;
}

int64_t piton_closure_new_frame(int64_t addr, int64_t n_args,
                                int64_t n_cells, const int64_t *cells, int64_t has_vararg) {
    PitonClosure *c = calloc(1, sizeof(PitonClosure));
    c->magic = PITON_CLOSURE_MAGIC;
    c->addr = addr;
    c->n_args = n_args;
    c->n_cells = n_cells;
    c->has_vararg = has_vararg;
    c->cells = calloc((size_t)(n_cells ? n_cells : 1), sizeof(*c->cells));
    if (n_cells > 0) memcpy(c->cells, cells, (size_t)n_cells * sizeof(*c->cells));
    return (int64_t)c;
}

static int piton_is_code_addr(int64_t p);
void piton_raise_not_callable(void);

int64_t piton_closure_call6(int64_t callee, int64_t argc,
                            int64_t a0, int64_t a1, int64_t a2, int64_t a3) {
    if (!callee || ((int64_t *)callee)[0] != PITON_CLOSURE_MAGIC) {
        if (!piton_is_code_addr(callee)) piton_raise_not_callable();
        return ((int64_t(*)(int64_t, int64_t, int64_t, int64_t))callee)(a0, a1, a2, a3);
    }
    PitonClosure *c = (PitonClosure *)callee;
    if (argc != c->n_args) {
        fprintf(stderr, "TypeError: closure called with wrong number of arguments\n");
        exit(2);
    }
    int64_t total = c->n_cells + argc;
    if (total > 4) {
        fprintf(stderr, "TypeError: closure cell count plus arguments exceeds four\n");
        exit(2);
    }
    int64_t x[4] = {a0, a1, a2, a3};
    for (int i = 0; i < c->n_cells && i < 4; i++) {
        for (int j = 3; j > i; j--) x[j] = x[j - 1];
        x[i] = c->cells[i];
    }
    return ((int64_t(*)(int64_t, int64_t, int64_t, int64_t))c->addr)(x[0], x[1], x[2], x[3]);
}

/* CALL_NONCALLABLE_V1: a callee is callable only if it is a magic-tagged heap
 * object or a real code address inside this executable. Without this,
 * `x = 5; x()` treated the value as a code address (SIGSEGV on the int, a wild
 * jump on a heap pointer). The static type cannot decide it: in this untagged
 * model a function value and an int have the same representation, so `g = f`
 * (callable) is indistinguishable from `x = 5` at build time. The executable
 * range is read once from the module and cached; it fails CLOSED (empty range
 * => every non-tagged callee refused) if the headers cannot be read. */
static uintptr_t g_piton_code_lo = 1, g_piton_code_hi = 1; /* empty by default */

static int piton_is_code_addr(int64_t p) {
    if (p == 0) return 0;
#ifdef _WIN32
    if (g_piton_code_hi <= g_piton_code_lo) {
        uintptr_t base = (uintptr_t)GetModuleHandleA(NULL);
        if (base != 0) {
            const IMAGE_DOS_HEADER *dos = (const IMAGE_DOS_HEADER *)base;
            if (dos->e_magic == IMAGE_DOS_SIGNATURE && dos->e_lfanew > 0) {
                const IMAGE_NT_HEADERS *nt =
                    (const IMAGE_NT_HEADERS *)(base + (uintptr_t)dos->e_lfanew);
                if (nt->Signature == IMAGE_NT_SIGNATURE) {
                    const IMAGE_SECTION_HEADER *sections = IMAGE_FIRST_SECTION(nt);
                    uintptr_t lo = (uintptr_t)-1, hi = 0;
                    for (unsigned i = 0; i < nt->FileHeader.NumberOfSections; ++i) {
                        const IMAGE_SECTION_HEADER *sec = &sections[i];
                        if (sec->Characteristics & IMAGE_SCN_CNT_CODE) {
                            uintptr_t start = base + (uintptr_t)sec->VirtualAddress;
                            uintptr_t stop = start + (uintptr_t)sec->Misc.VirtualSize;
                            if (start < lo) lo = start;
                            if (stop > hi) hi = stop;
                        }
                    }
                    if (lo < hi) { g_piton_code_lo = lo; g_piton_code_hi = hi; }
                }
            }
        }
    }
    return (uintptr_t)p >= g_piton_code_lo && (uintptr_t)p < g_piton_code_hi;
#else
    /* host build (float-repr harness): linker symbols __executable_start and
     * _etext are defined by the ELF linker used for native_runtime.c tests. */
    extern char __executable_start[];
    extern char _etext[];
    return (char *)p >= __executable_start && (char *)p < _etext;
#endif
}

void piton_raise_not_callable(void) {
    fprintf(stderr, "TypeError: 'X' object is not callable\n");
    exit(1);
}

int64_t piton_closure_call_frame(int64_t callee, int64_t argc,
                                 const int64_t *args) {
    /* Reject a non-pointer callee BEFORE dereferencing its magic word:
     * reading address 5 faults on x64 even though it is not a code
     * address. */
    if (callee != 0 && (uintptr_t)callee < 0x10000) piton_raise_not_callable();
    if (callee && ((int64_t *)callee)[0] == PITON_BOUND_METHOD_MAGIC) {
        PitonBoundMethod *m = (PitonBoundMethod *)callee;
        if (argc != m->n_args || argc > 3) {
            fprintf(stderr, "TypeError: bound method called with wrong number of arguments\n"); exit(2);
        }
        int64_t a[4] = {m->self, 0, 0, 0};
        for (int64_t i = 0; i < argc; ++i) a[i + 1] = args[i];
        return ((int64_t(*)(int64_t,int64_t,int64_t,int64_t))m->addr)(a[0],a[1],a[2],a[3]);
    }
    if (!callee || ((int64_t *)callee)[0] != PITON_CLOSURE_MAGIC) {
        if (!piton_is_code_addr(callee)) piton_raise_not_callable();
        if (argc > 4) {
            fprintf(stderr, "TypeError: native call exceeds four direct arguments\n");
            exit(2);
        }
        int64_t a[4] = {0, 0, 0, 0};
        for (int64_t i = 0; i < argc; ++i) a[i] = args[i];
        return ((int64_t(*)(int64_t, int64_t, int64_t, int64_t))callee)(a[0], a[1], a[2], a[3]);
    }
    PitonClosure *c = (PitonClosure *)callee;
    if (argc != c->n_args && !(c->has_vararg && argc > c->n_args)) {
        fprintf(stderr, "TypeError: closure called with wrong number of arguments\n");
        exit(2);
    }
    /* VARIADIC_CLOSURE_V1: extras pack into a tuple at frame[n_cells+n_args].
     * Elements are raw int bits (runtime cannot recover tags) -> int subset. */
    int64_t extra = (c->has_vararg && argc > c->n_args) ? argc - c->n_args : 0;
    int64_t total = c->n_cells + c->n_args + (c->has_vararg ? 1 : 0);
    int64_t *frame = calloc((size_t)total, sizeof(*frame));
    if (c->n_cells > 0) memcpy(frame, c->cells, (size_t)c->n_cells * sizeof(*frame));
    int64_t fixed = argc < c->n_args ? argc : c->n_args;
    if (fixed > 0) memcpy(frame + c->n_cells, args, (size_t)fixed * sizeof(*frame));
    if (c->has_vararg) {
        void *tuple = piton_collection_new(2 /*tuple*/, extra);
        /* VARIADIC_CLOSURE_V1 runtime-internal buffer: its lifetime is
         * managed by the call dispatcher (arena until process exit, M13 owns
         * real GC); it is excluded from the user-space live-count tripwire. */
        --live_collections;
        piton_gc_unregister(tuple);
        for (int64_t i = 0; i < extra; ++i) piton_collection_put(tuple, i, 0, args[c->n_args + i]);
        frame[c->n_cells + c->n_args] = (int64_t)tuple;
    }
    int64_t result = ((int64_t(*)(int64_t *))c->addr)(frame);
    free(frame);
    return result;
}

int64_t piton_callback_invoke(int64_t callback, int64_t value) {
    return piton_closure_call_frame(callback, 1, &value);
}

int64_t piton_frame_call(int64_t addr, int64_t argc, const int64_t *args) {
    size_t cap = (argc > 64) ? (size_t)argc : 64u;
    int64_t *frame = calloc(cap, sizeof(*frame));
    if (argc > 0) memcpy(frame, args, (size_t)argc * sizeof(*frame));
    int64_t result = ((int64_t(*)(int64_t *))addr)(frame);
    free(frame);
    return result;
}

/* ── Object API ────────────────────────────────────────────────────────── */

void *piton_object_new(const char *class_name) {
    PitonObject *o = calloc(1, sizeof(*o));
    o->header.sub_tag = SUB_TAG_OBJECT;
    o->header.refcount = 1;
    o->class_name = class_name;
    o->parent_class_name = NULL;
    piton_gc_register(o);
    ++live_objects;
    return o;
}

void *piton_object_new_with_parent(const char *class_name, const char *parent_class_name) {
    PitonObject *o = calloc(1, sizeof(*o));
    o->header.sub_tag = SUB_TAG_OBJECT;
    o->header.refcount = 1;
    o->class_name = class_name;
    o->parent_class_name = parent_class_name;
    piton_gc_register(o);
    ++live_objects;
    return o;
}

void *piton_object_new_with_finalizer(const char *class_name, const char *parent_class_name, int64_t finalizer) {
    PitonObject *o = piton_object_new_with_parent(class_name, parent_class_name);
    o->finalizer = finalizer;
    o->finalizer_called = 0;
    return o;
}

static void piton_object_run_finalizer(PitonObject *o) {
    if (!o || !o->finalizer || o->finalizer_called) return;
    o->finalizer_called = 1;
    (void)((int64_t (*)(int64_t))o->finalizer)((int64_t)o);
}

const char *piton_object_class_name(void *raw) {
    PitonObject *o = raw;
    return o ? o->class_name : NULL;
}

const char *piton_object_parent_class_name(void *raw) {
    PitonObject *o = raw;
    return o ? o->parent_class_name : NULL;
}

void piton_object_set(void *raw, const char *name, int64_t value) {
    PitonObject *o = raw;
    if (!o || !name) return;
    int64_t ev = pv_int(value);  /* auto-encode */
    for (int64_t i = 0; i < o->length; ++i)
        if (strcmp(o->attributes[i].name, name) == 0) {
            piton_value_deep_free(o->attributes[i].value);
            o->attributes[i].value = ev;
            return;
        }
    if (o->length >= 16) return;
    o->attributes[o->length].name = name;
    o->attributes[o->length].value = ev;
    ++o->length;
}

/* Store a native object pointer as an owned tagged value.  The old setter
 * remains the integer-only ABI used by existing generated code. */
void piton_object_set_tagged(void *raw, const char *name, int64_t raw_ptr) {
    PitonObject *o = raw;
    if (!o || !name || !raw_ptr) return;
    int64_t ev = pv_encode(PITON_TAG_OBJECT, raw_ptr);
    for (int64_t i = 0; i < o->length; ++i)
        if (strcmp(o->attributes[i].name, name) == 0) {
            piton_value_deep_free(o->attributes[i].value);
            o->attributes[i].value = ev;
            piton_value_incref(ev);
            return;
        }
    if (o->length >= 16) return;
    o->attributes[o->length].name = name;
    o->attributes[o->length].value = ev;
    ++o->length;
    piton_value_incref(ev);
}

int64_t piton_object_get(void *raw, const char *name) {
    PitonObject *o = raw;
    if (!o || !name) return pv_none();
    for (int64_t i = 0; i < o->length; ++i)
        if (strcmp(o->attributes[i].name, name) == 0) {
            int64_t v = o->attributes[i].value;
            if (pv_tag(v) == PITON_TAG_INT) return pv_payload_signed(v);
            if (pv_tag(v) == PITON_TAG_BOOL) return pv_payload(v) ? 1 : 0;
            return v;
        }
    return pv_none();
}

/* ATTRIBUTE_LOOKUP_V2: read-through access that first consults the object's
 * field map (normal lookup) and, on a miss, delegates to the class-defined
 * __getattr__(self, name). The hook is a plain native function, so its own
 * piton_object_get inside is never rerouted (no recursion). */
int64_t piton_object_lookup(void *raw, const char *name, int64_t fallback) {
    PitonObject *o = raw;
    if (!o || !name) {
        piton_raise_unhandled("AttributeError", "attribute lookup on invalid object");
        return 0;
    }
    for (int64_t i = 0; i < o->length; ++i)
        if (strcmp(o->attributes[i].name, name) == 0) {
            int64_t v = o->attributes[i].value;
            if (pv_tag(v) == PITON_TAG_INT) return pv_payload_signed(v);
            if (pv_tag(v) == PITON_TAG_BOOL) return pv_payload(v) ? 1 : 0;
            return v;
        }
    return ((int64_t (*)(int64_t, const char *))fallback)((int64_t)o, name);
}

int64_t piton_hasattr(void *raw, const char *name) {
    if (!raw || !name) return 0;
    PitonObject *o = raw;
    for (int64_t i = 0; i < o->length; ++i) {
        if (strcmp(o->attributes[i].name, name) == 0) return 1;
    }
    return 0;
}

int64_t piton_getattr(void *raw, const char *name, int has_default, int64_t def_val) {
    if (raw && name) {
        PitonObject *o = raw;
        for (int64_t i = 0; i < o->length; ++i) {
            if (strcmp(o->attributes[i].name, name) == 0) {
                int64_t v = o->attributes[i].value;
                if (pv_tag(v) == PITON_TAG_INT) return pv_payload_signed(v);
                if (pv_tag(v) == PITON_TAG_BOOL) return pv_payload(v) ? 1 : 0;
                return v;
            }
        }
    }
    if (has_default) return def_val;
    piton_raise_unhandled("AttributeError", "object has no attribute");
    return 0;
}

void piton_setattr(void *raw, const char *name, int64_t value) {
    if (!raw) { piton_raise_unhandled("AttributeError", "null object"); return; }
    piton_object_set(raw, name, value);
}

int64_t piton_isinstance_class(void *raw, const char *target_name) {
    if (!raw || !target_name) return 0;
    PitonObject *o = raw;
    if (o->class_name && strcmp(o->class_name, target_name) == 0) return 1;
    if (o->parent_class_name && strcmp(o->parent_class_name, target_name) == 0) return 1;
    return 0;
}

void piton_object_free(void *raw) {
    if (!raw) return;
    piton_value_deep_free(pv_encode(PITON_TAG_OBJECT, (int64_t)raw));
}

/* TYPE_DYNAMIC_CLASS_V1 (Windows): read an attribute as the TAGGED value it
 * was stored with (no INT/BOOL decoding). Dynamic classes built by
 * type(name, bases, ns) carry mixed-kind namespace entries, so the emitter
 * types the result "slot" and print/compare dispatch by tag, exactly like the
 * Linux piton_object_get PitonSlot contract. */
int64_t piton_object_get_slot(void *raw, const char *name) {
    PitonObject *o = raw;
    if (!o || !name) return pv_none();
    for (int64_t i = 0; i < o->length; ++i)
        if (strcmp(o->attributes[i].name, name) == 0)
            return o->attributes[i].value;
    return pv_none();
}

/* Store an already-tagged value verbatim (bumping the refcount of an OBJECT
 * payload); used by type(name, bases, ns) for the namespace entries. */
static void piton_object_set_slot(PitonObject *o, const char *name, int64_t value) {
    if (!o || !name) return;
    for (int64_t i = 0; i < o->length; ++i)
        if (strcmp(o->attributes[i].name, name) == 0) {
            piton_value_deep_free(o->attributes[i].value);
            o->attributes[i].value = value;
            piton_value_incref(value);
            return;
        }
    if (o->length >= 16) {
        piton_raise_unhandled("AttributeError", "attribute limit exceeded");
        return;
    }
    o->attributes[o->length].name = name;
    o->attributes[o->length].value = value;
    ++o->length;
    piton_value_incref(value);
}

/* TYPE_DYNAMIC_CLASS_V1 (Windows): `type(name, bases, namespace)` builds a
 * real class object. The namespace dict must hold string keys (boxed PitonStr)
 * and every entry becomes a class attribute with its tag preserved, so
 * `Dynamic.answer` prints 42 and `Dynamic.__name__` prints the string.
 * Bases: empty tuple / object marker -> parent "object"; a class object ->
 * its name. Anything else is the CPython TypeError (fail closed). */
void *piton_type_new(const char *name, void *bases_raw, void *ns_raw) {
    if (!name) {
        piton_raise_unhandled("TypeError", "type.__new__() name must be str");
        return NULL;
    }
    const char *parent = NULL;
    if (bases_raw) {
        PitonCollection *bases = (PitonCollection *)bases_raw;
        if (bases->header.sub_tag != SUB_TAG_LIST && bases->header.sub_tag != SUB_TAG_TUPLE) {
            piton_raise_unhandled("TypeError", "type() argument 2 must be tuple");
            return NULL;
        }
        for (int64_t i = 0; i < bases->length; ++i) {
            int64_t item = bases->items[i];
            if (pv_tag(item) == PITON_TAG_INT && pv_payload_signed(item) == 0) continue; /* object marker */
            if (pv_tag(item) == PITON_TAG_OBJECT) {
                PitonHeader *h = (PitonHeader *)pv_payload(item);
                if (h && h->sub_tag == SUB_TAG_OBJECT && ((PitonObject *)h)->is_class) {
                    if (parent) {
                        piton_raise_unhandled("NotImplementedError", "dynamic type() multiple inheritance is not modeled");
                        return NULL;
                    }
                    parent = ((PitonObject *)h)->class_name;
                    continue;
                }
            }
            piton_raise_unhandled("TypeError", "type() bases must be classes");
            return NULL;
        }
    }
    /* parent == NULL means "inherits from object" (the Windows model has no
     * explicit object parent), exactly like a `clase X:` definition. */
    PitonObject *cls = piton_object_new_with_parent(name, parent);
    cls->is_class = 1;
    int64_t name_v = pv_encode(PITON_TAG_OBJECT, (int64_t)piton_str_box(name));
    piton_object_set_slot(cls, "__name__", name_v);
    int64_t qual_v = pv_encode(PITON_TAG_OBJECT, (int64_t)piton_str_box(name));
    piton_object_set_slot(cls, "__qualname__", qual_v);
    if (ns_raw) {
        PitonDict *ns = (PitonDict *)ns_raw;
        if (ns->header.sub_tag != SUB_TAG_DICT) {
            piton_raise_unhandled("TypeError", "type() argument 3 must be dict");
            return cls;
        }
        for (int64_t i = 0; i < ns->length; ++i) {
            int64_t key = ns->entries[i].key;
            const char *kname = NULL;
            if (pv_tag(key) == PITON_TAG_OBJECT) {
                PitonStr *k = (PitonStr *)pv_payload(key);
                if (((PitonHeader *)k)->sub_tag == SUB_TAG_STR) kname = k->data;
            }
            if (!kname) {
                piton_raise_unhandled("TypeError", "type.__new__() namespace keys must be strings");
                return cls;
            }
            piton_object_set_slot(cls, kname, ns->entries[i].value);
        }
    }
    return cls;
}

/* SLICE_SLOT_ATTR_V1 (Windows): attribute read on a slot value that a user
 * __getitem__ received. which: 0=start, 1=stop, 2=step. A slice answers the
 * bound or None; any other kind is the CPython AttributeError. */
int64_t piton_slot_attr(int64_t v, int64_t which, const char *attr) {
    if (pv_tag(v) == PITON_TAG_OBJECT) {
        PitonHeader *h = (PitonHeader *)pv_payload(v);
        if (h && h->sub_tag == SUB_TAG_SLICE) {
            PitonSlice *s = (PitonSlice *)h;
            int has = which == 0 ? s->has_start : which == 1 ? s->has_stop : s->has_step;
            if (!has) return pv_none();
            int64_t bound = which == 0 ? s->start : which == 1 ? s->stop : s->step;
            return pv_int(bound);
        }
    }
    char msg[96];
    snprintf(msg, sizeof(msg), "'%s' object has no attribute '%s'",
             pv_tag(v) == PITON_TAG_NONE ? "NoneType" : "int", attr ? attr : "");
    piton_raise_unhandled("AttributeError", msg);
    return pv_none();
}

/* ── Introspection builtins: dir() / help() (Windows) ──────────────────── */

/* DIR_TABLES_V1: per-module metadata the emitter registers from the generated
 * main(). The host-side runtime tests link native_runtime.c alone, so the
 * tables cannot be extern NASM labels; they are plain pointers set at startup
 * (NULL tables = no user globals / no class attribute names). */
static const char **g_piton_dir_globals = NULL;   /* NULL-terminated module-level names */
static const char **g_piton_dir_class_names = NULL; /* class_name per entry, NULL-terminated */
static const char *const *const *g_piton_dir_class_attrs = NULL; /* parallel: attr name array per class */

void piton_dir_set_sources(const char **globals, const char **class_names, const char *const *const *class_attrs) {
    g_piton_dir_globals = globals;
    g_piton_dir_class_names = class_names;
    g_piton_dir_class_attrs = class_attrs;
}

static void piton_dir_add(const char **names, int64_t *count, const char *name) {
    if (!name || !*name || *count >= 512) return;
    for (int64_t i = 0; i < *count; ++i)
        if (strcmp(names[i], name) == 0) return;
    names[(*count)++] = name;
}

static void piton_dir_add_many(const char **names, int64_t *count, const char *const *items) {
    for (int64_t i = 0; items[i]; ++i) piton_dir_add(names, count, items[i]);
}

static int piton_dir_name_order(const char *a, const char *b) { return strcmp(a, b) > 0; }

static const char *const k_piton_dir_object_names[] = {
    "__class__", "__delattr__", "__dict__", "__dir__", "__doc__", "__eq__",
    "__format__", "__ge__", "__getattribute__", "__getstate__", "__gt__",
    "__hash__", "__init__", "__init_subclass__", "__le__", "__lt__",
    "__module__", "__ne__", "__new__", "__reduce__", "__reduce_ex__",
    "__repr__", "__setattr__", "__sizeof__", "__str__", "__subclasshook__",
    "__weakref__", NULL};
static const char *const k_piton_dir_module_names[] = {
    "__doc__", "__loader__", "__name__", "__package__", "__spec__", NULL};
static const char *const k_piton_dir_function_names[] = {
    "__annotations__", "__builtins__", "__call__", "__class__", "__closure__",
    "__code__", "__defaults__", "__delattr__", "__dict__", "__dir__", "__doc__",
    "__eq__", "__format__", "__ge__", "__get__", "__getattribute__",
    "__getstate__", "__globals__", "__gt__", "__hash__", "__init__",
    "__init_subclass__", "__kwdefaults__", "__le__", "__lt__", "__module__",
    "__name__", "__ne__", "__new__", "__qualname__", "__reduce__",
    "__reduce_ex__", "__repr__", "__setattr__", "__sizeof__", "__str__",
    "__subclasshook__", "__type_params__", NULL};

static void piton_dir_add_class_source_attrs(const char **names, int64_t *count, const char *class_name) {
    if (!class_name || !g_piton_dir_class_names || !g_piton_dir_class_attrs) return;
    for (int64_t i = 0; g_piton_dir_class_names[i]; ++i) {
        if (strcmp(g_piton_dir_class_names[i], class_name) != 0) continue;
        if (g_piton_dir_class_attrs[i])
            piton_dir_add_many(names, count, g_piton_dir_class_attrs[i]);
        return;
    }
}

/* kind: 0 = no argument, 1 = class object, 2 = function / bound method,
 * 3 = instance (PitonObject*), 4 = module object, 5 = anything else. The
 * emitter knows the static kind of the subject; the runtime never guesses it
 * from a raw word. */
int64_t piton_builtin_dir(int64_t subject, int64_t has_subject, int64_t kind) {
    const char *names[512];
    int64_t count = 0;
    if (!has_subject || kind == 0) {
        piton_dir_add_many(names, &count, k_piton_dir_module_names);
        if (g_piton_dir_globals)
            for (int64_t i = 0; g_piton_dir_globals[i]; ++i)
                piton_dir_add(names, &count, g_piton_dir_globals[i]);
    } else if (kind == 2) {
        piton_dir_add_many(names, &count, k_piton_dir_function_names);
    } else if (kind == 4) {
        PitonObject *o = (PitonObject *)subject;
        piton_dir_add_many(names, &count, k_piton_dir_module_names);
        if (o)
            for (int64_t i = 0; i < o->length; ++i) piton_dir_add(names, &count, o->attributes[i].name);
    } else {
        piton_dir_add_many(names, &count, k_piton_dir_object_names);
        if (kind == 1) {
            /* CPython's type.__dir__ excludes the __name__/__qualname__
             * getsets of the metaclass; add nothing extra here. */
            PitonObject *o = (PitonObject *)subject;
            if (o)
                for (int64_t i = 0; i < o->length; ++i) {
                    const char *n = o->attributes[i].name;
                    if (strcmp(n, "__name__") && strcmp(n, "__qualname__") &&
                        strcmp(n, "__bases__") && strcmp(n, "__mro__"))
                        piton_dir_add(names, &count, n);
                }
            if (o) piton_dir_add_class_source_attrs(names, &count, o->class_name);
        } else if (kind == 3) {
            PitonObject *o = (PitonObject *)subject;
            if (o)
                for (int64_t i = 0; i < o->length; ++i) {
                    const char *n = o->attributes[i].name;
                    if (strcmp(n, "__bases__") && strcmp(n, "__mro__")) piton_dir_add(names, &count, n);
                }
            if (o) piton_dir_add_class_source_attrs(names, &count, o->class_name);
        }
    }
    for (int64_t i = 1; i < count; ++i) {
        const char *key = names[i];
        int64_t j = i;
        while (j > 0 && piton_dir_name_order(names[j - 1], key)) { names[j] = names[j - 1]; --j; }
        names[j] = key;
    }
    PitonCollection *out = piton_collection_new(1 /*list*/, count);
    for (int64_t i = 0; i < count; ++i)
        out->items[i] = pv_encode(PITON_TAG_OBJECT, (int64_t)piton_str_box(names[i]));
    out->length = count;
    return (int64_t)out;
}

/* HELP_DOCS_V1 (Windows): help() prints only the source docstrings captured
 * by the lowerer (the emitter passes them literally); it never fabricates
 * pydoc output. Output is written through the module's binary stdout. */
int64_t piton_builtin_help_named(const char *kind, const char *name, const char *doc) {
    if (!kind) kind = "object";
    if (!name) name = "object";
    fputs("Help on ", stdout);
    fputs(kind, stdout);
    putchar(' ');
    fputs(name, stdout);
    fputs(":\n\n", stdout);
    if (doc && *doc) {
        fputs(doc, stdout);
        if (doc[strlen(doc) - 1] != '\n') putchar('\n');
    } else {
        fputs("No source documentation available.\n", stdout);
    }
    return pv_none();
}

int64_t piton_builtin_help(int64_t has_subject) {
    if (!has_subject) {
        fputs("Welcome to the native PITON help utility.\n"
              "Use help(object) to inspect source documentation.\n", stdout);
        return pv_none();
    }
    return piton_builtin_help_named("object", NULL, NULL);
}

/* ── M13 cycle collector (Windows runtime) ───────────────────────────── */

static void piton_gc_detach_node(void *raw) {
    if (!raw) return;
    PitonHeader *h = raw;
    int64_t none = pv_none();
    switch (h->sub_tag) {
    case SUB_TAG_LIST: case SUB_TAG_TUPLE: {
        PitonCollection *c = raw;
        for (int64_t i = 0; i < c->length; ++i) {
            int64_t child = c->items[i];
            c->items[i] = none;
            piton_value_deep_free(child);
        }
        break;
    }
    case SUB_TAG_DICT: {
        PitonDict *d = raw;
        for (int64_t i = 0; i < d->length; ++i) {
            int64_t key = d->entries[i].key;
            int64_t value = d->entries[i].value;
            d->entries[i].key = none;
            d->entries[i].value = none;
            piton_value_deep_free(key);
            piton_value_deep_free(value);
        }
        break;
    }
    case SUB_TAG_SET: {
        PitonSet *s = raw;
        for (int64_t i = 0; i < s->length; ++i) {
            int64_t child = s->items[i];
            s->items[i] = none;
            piton_value_deep_free(child);
        }
        break;
    }
    case SUB_TAG_OBJECT: {
        PitonObject *o = raw;
        piton_object_run_finalizer(o);
        for (int64_t i = 0; i < o->length; ++i) {
            int64_t child = o->attributes[i].value;
            o->attributes[i].value = none;
            piton_value_deep_free(child);
        }
        break;
    }
    default: break;
    }
}

static void piton_gc_free_node(void *raw) {
    if (!raw) return;
    PitonHeader *h = raw;
    piton_gc_unregister(raw);
    switch (h->sub_tag) {
    case SUB_TAG_LIST: case SUB_TAG_TUPLE: {
        PitonCollection *c = raw;
        free(c->items); free(c); --live_collections;
        break;
    }
    case SUB_TAG_DICT: {
        PitonDict *d = raw;
        free(d->entries); free(d); --live_dicts;
        break;
    }
    case SUB_TAG_SET: {
        PitonSet *s = raw;
        free(s->items); free(s); --live_sets;
        break;
    }
    case SUB_TAG_RANGE: {
        piton_range_free(raw);
        break;
    }
    case SUB_TAG_OBJECT: {
        PitonObject *o = raw;
        free(o); --live_objects;
        break;
    }
    default: break;
    }
}

/* After module-owned roots are released, every registered node that remains is
 * unreachable except through a cycle.  Protect the whole snapshot, cut its
 * cyclic edges, then reclaim all shells.  This avoids recursive frees on a
 * cyclic graph while preserving normal refcounting before collection. */
void piton_gc_collect(void) {
    size_t n = gc_count;
    if (!n) return;
    void **snapshot = malloc(n * sizeof(*snapshot));
    if (!snapshot) {
        fprintf(stderr, "MemoryError: GC snapshot allocation failed\n");
        exit(1);
    }
    memcpy(snapshot, gc_nodes, n * sizeof(*snapshot));
    for (size_t i = 0; i < n; ++i) {
        PitonHeader *h = snapshot[i];
        ++h->refcount;
    }
    for (size_t i = 0; i < n; ++i) piton_gc_detach_node(snapshot[i]);
    for (size_t i = 0; i < n; ++i) piton_gc_free_node(snapshot[i]);
    free(snapshot);
}


int64_t piton_object_live_count(void) { return live_objects; }

/* ── BigInt API (unchanged logic) ─────────────────────────────────────── */

void *piton_bigint_from_i64(int64_t value) { return piton_bigint_from_i64_impl(value); }

void *piton_bigint_from_str(const char *s) {
    PitonBigInt *a = calloc(1, sizeof(*a));
    a->header.sub_tag = SUB_TAG_BIGINT;
    a->header.refcount = 1;
    a->sign = 1;
    while (*s == ' ' || *s == '\t') ++s;
    if (*s == '-') { a->sign = -1; ++s; }
    else if (*s == '+') ++s;
    while (*s >= '0' && *s <= '9') {
        int digit = *s++ - '0';
        __uint128_t carry = 0;
        for (int64_t i = 0; i < a->count; ++i) {
            carry += (__uint128_t)a->limbs[i] * 10;
            a->limbs[i] = (uint64_t)carry;
            carry >>= 64;
        }
        if (carry) { bi_ensure(a, a->count + 1); a->limbs[a->count++] = (uint64_t)carry; }
        carry = digit;
        for (int64_t i = 0; i < a->count && carry; ++i) {
            carry += a->limbs[i];
            a->limbs[i] = (uint64_t)carry;
            carry >>= 64;
        }
        if (carry) { bi_ensure(a, a->count + 1); a->limbs[a->count++] = (uint64_t)carry; }
    }
    bi_trim(a);
    return a;
}

void piton_bigint_free(void *a) { if (a) { free(((PitonBigInt*)a)->limbs); free(a); } }

/* Correct bit width of a bigint from its limb array.
 * bi_cmp_mag (and the mixed comparison) call bi_bit_width with a LIMB, but that
 * function takes a PitonBigInt*, so it reinterprets the limb value as a pointer.
 * It happens to read mapped heap (the limbs live there) and the limb-by-limb
 * loop afterwards usually rescues the answer, but it faults when the limb value
 * is not a readable address. This computes the width directly. */
static int64_t bi_width_from_limbs(const uint64_t *limbs, long count) {
    for (long i = count - 1; i >= 0; --i) {
        if (limbs[i]) {
            int64_t w = i * 64;
            uint64_t v = limbs[i];
            while (v) { ++w; v >>= 1; }
            return w;
        }
    }
    return 0;
}

/* BIGINT_CMP_MIXED_V1: compare a bigint against a plain int.
 * piton_bigint_cmp casts BOTH operands to PitonBigInt*, so `10 ** 20 > 5`
 * dereferenced the integer 5 as a struct pointer and died. Returns the sign of
 * (bigint - int), exactly like piton_bigint_cmp. */
int64_t piton_bigint_cmp_int(void *raw, int64_t v) {
    PitonBigInt *x = raw;
    if (!x) return v > 0 ? -1 : (v < 0 ? 1 : 0);
    int vs = v < 0 ? -1 : (v > 0 ? 1 : 0);
    if (x->sign != vs) return x->sign < 0 ? -1 : 1;
    uint64_t mag = v < 0 ? (uint64_t)(-(v + 1)) + 1u : (uint64_t)v;
    int width = (int)bi_width_from_limbs(x->limbs, x->count);
    int mw = 0;
    for (uint64_t t = mag; t; t >>= 1) ++mw;
    if (width != mw) return width > mw ? 1 : -1;
    for (long i = x->count - 1; i >= 0; --i) {
        uint64_t lo = (i == 0) ? mag : 0u;
        if (x->limbs[i] != lo) return x->limbs[i] > lo ? 1 : -1;
    }
    return 0;
}


int64_t piton_bigint_cmp(void *a, void *b) {
    PitonBigInt *x = a, *y = b;
    if (x->sign != y->sign) return x->sign < y->sign ? -1 : 1;
    int c = bi_cmp_mag(x, y);
    return x->sign < 0 ? -c : c;
}

void *piton_bigint_neg(void *a) {
    PitonBigInt *x = a;
    PitonBigInt *r = piton_bigint_from_i64_impl(0);
    r->sign = -x->sign;
    if (x->count > 0) {
        bi_ensure(r, x->count);
        memcpy(r->limbs, x->limbs, (size_t)x->count * sizeof(uint64_t));
        r->count = x->count;
    }
    bi_trim(r);
    return r;
}

void *piton_bigint_add(void *a, void *b) {
    PitonBigInt *x = a, *y = b;
    PitonBigInt *r = piton_bigint_from_i64_impl(0);
    if (x->sign == y->sign) { r->sign = x->sign; bi_add_mag(r, x, y); }
    else {
        int c = bi_cmp_mag(x, y);
        if (c == 0) return r;
        if (c > 0) { r->sign = x->sign; bi_sub_mag(r, x, y); }
        else       { r->sign = y->sign; bi_sub_mag(r, y, x); }
    }
    bi_trim(r);
    return r;
}

void *piton_bigint_sub(void *a, void *b) {
    void *nb = piton_bigint_neg(b);
    void *r = piton_bigint_add(a, nb);
    piton_bigint_free(nb);
    return r;
}

void *piton_bigint_mul(void *a, void *b) {
    PitonBigInt *x = a, *y = b;
    PitonBigInt *r = piton_bigint_from_i64_impl(0);
    r->sign = x->sign * y->sign;
    if (x->count == 0 || y->count == 0) return r;
    bi_ensure(r, x->count + y->count);
    for (int64_t i = 0; i < x->count; ++i) {
        __uint128_t carry = 0;
        for (int64_t j = 0; j < y->count || carry; ++j) {
            __uint128_t prod = (__uint128_t)r->limbs[i + j] + carry;
            if (j < y->count) prod += (__uint128_t)x->limbs[i] * y->limbs[j];
            r->limbs[i + j] = (uint64_t)prod;
            carry = prod >> 64;
        }
    }
    r->count = x->count + y->count;
    bi_trim(r);
    return r;
}

/* INT_POW_V1: exact non-negative integer power by square-and-multiply. */
void *piton_bigint_pow_small(int64_t base, int64_t exp) {
    void *acc = piton_bigint_from_i64(1);
    void *b = piton_bigint_from_i64(base);
    while (exp > 0) {
        if (exp & 1) acc = piton_bigint_mul(acc, b);
        exp >>= 1;
        if (exp) b = piton_bigint_mul(b, b);
    }
    return acc;
}

void *piton_bigint_floor_div(void *a, void *b) {
    PitonBigInt *x = a, *y = b;
    if (y->count == 0) { fprintf(stderr, "ZeroDivisionError: division by zero\n"); exit(1); }
    PitonBigInt *abs_x = piton_bigint_neg(x); abs_x->sign = 1;
    PitonBigInt *abs_y = piton_bigint_neg(y); abs_y->sign = 1;
    void *q = bi_div_mod(abs_x, abs_y, NULL);
    piton_bigint_free(abs_x); piton_bigint_free(abs_y);
    if (x->sign * y->sign < 0) {
        PitonBigInt *ax = piton_bigint_neg(x); ax->sign = 1;
        PitonBigInt *ay = piton_bigint_neg(y); ay->sign = 1;
        void *rem = NULL;
        piton_bigint_free(q);
        q = bi_div_mod(ax, ay, &rem);
        PitonBigInt *rr = rem;
        int has_rem = rr && rr->count > 0;
        piton_bigint_free(ax); piton_bigint_free(ay);
        if (has_rem) {
            PitonBigInt *one = piton_bigint_from_i64_impl(1);
            void *nq = piton_bigint_sub(q, one);
            piton_bigint_free(q); piton_bigint_free(one);
            q = nq;
        }
        if (rr) { free(rr->limbs); free(rr); }
    }
    PitonBigInt *result = q;
    result->sign = x->sign * y->sign;
    if (result->count == 0) result->sign = 1;
    return result;
}

void *piton_bigint_mod(void *a, void *b) {
    PitonBigInt *x = a, *y = b;
    if (y->count == 0) { fprintf(stderr, "ZeroDivisionError: modulo by zero\n"); exit(1); }
    PitonBigInt *ax = piton_bigint_neg(x); ax->sign = 1;
    PitonBigInt *ay = piton_bigint_neg(y); ay->sign = 1;
    void *rem = NULL;
    void *q = bi_div_mod(ax, ay, &rem);
    piton_bigint_free(ax); piton_bigint_free(ay); piton_bigint_free(q);
    PitonBigInt *r = rem;
    if (!r) r = piton_bigint_from_i64_impl(0);
    r->sign = y->sign;
    if (r->count == 0) r->sign = 1;
    return r;
}

void piton_bigint_print_raw(void *a) {
    PitonBigInt *bi = a;
    if (!bi || bi->count == 0) { fputs("0", stdout); return; }
    char buf[128]; int pos = 128; buf[--pos] = '\0';
    PitonBigInt *ten = piton_bigint_from_i64_impl(10);
    PitonBigInt *work = piton_bigint_from_i64_impl(0);
    free(work->limbs); free(work);
    work = calloc(1, sizeof(*work));
    work->header = (PitonHeader){SUB_TAG_BIGINT, 1};
    bi_ensure(work, bi->count);
    memcpy(work->limbs, bi->limbs, (size_t)bi->count * sizeof(uint64_t));
    work->count = bi->count; work->sign = 1;
    while (work->count > 0) {
        void *rem = NULL;
        void *q = bi_div_mod(work, ten, &rem);
        PitonBigInt *rr = rem;
        int digit = (rr && rr->count > 0) ? (int)rr->limbs[0] : 0;
        if (rr) { free(rr->limbs); free(rr); }
        free(work->limbs); free(work);
        work = q;
        buf[--pos] = '0' + digit;
    }
    free(work->limbs); free(work);
    free(ten->limbs); free(ten);
    if (bi->sign < 0) buf[--pos] = '-';
    fputs(buf + pos, stdout);
}

void piton_bigint_print(void *a) {
    piton_bigint_print_raw(a);
    putchar('\n');
}

/* ── Exception handler stack (flag-based, no longjmp) ──────────────────── */

#define PITON_MAX_HANDLERS 64

typedef struct {
    const char *accepted;  /* NULL = catch-all, or exception type name */
} PitonHandler;

static PitonHandler handler_stack[PITON_MAX_HANDLERS];
static int handler_sp = 0;

/* Current exception state */
static int piton_exception_active = 0;
static const char *piton_exception_type = NULL;
static const char *piton_exception_message = NULL;

/* Register a handler. Always returns 0. */
int64_t piton_try_push(void) {
    if (handler_sp >= PITON_MAX_HANDLERS) {
        fprintf(stderr, "RuntimeError: too many nested try blocks\n");
        exit(1);
    }
    handler_stack[handler_sp].accepted = NULL;
    ++handler_sp;
    return 0;
}

/* Pop the current handler. */
void piton_try_pop(void) {
    if (handler_sp > 0) --handler_sp;
}

/* Set the accepted type for the current handler. */
void piton_try_set_accepted(const char *type) {
    if (handler_sp > 0)
        handler_stack[handler_sp - 1].accepted = type;
}

/* Raise an exception. If a matching handler exists, set the flag. Otherwise exit. */
void piton_raise(const char *type, const char *message) {
    /* A new raise invalidates any reraise snapshot: a later bare `lanzar`
     * must not report the older exception (RERAISE_STALE_V1). */
    piton_reraise_type = NULL;
    piton_reraise_message = NULL;
    piton_reraise_cause_type = NULL;
    piton_reraise_cause_message = NULL;
    /* Search handler stack in reverse (most recent first) */
    for (int i = handler_sp - 1; i >= 0; --i) {
        PitonHandler *h = &handler_stack[i];
        if (h->accepted == NULL ||
            strcmp(h->accepted, type) == 0 ||
            strcmp(h->accepted, "Exception") == 0) {
            piton_exception_active = 1;
            piton_exception_type = type;
            piton_exception_message = message;
            return;
        }
    }
    /* No handler found — print and exit */
    piton_raise_unhandled(type, message);
}

/* Report an exception with no statically-matching handler and exit. */
static const char *piton_exception_cause_type = NULL;
static const char *piton_exception_cause_msg = NULL;

/* Reraise state (snapshot before handler clears catch state) */
const char *piton_reraise_type = NULL;
const char *piton_reraise_message = NULL;
const char *piton_reraise_cause_type = NULL;
const char *piton_reraise_cause_message = NULL;

/* Exception context (__context__) for implicit chaining */
static const char *piton_exc_context_type = NULL;
static const char *piton_exc_context_message = NULL;

void piton_raise_unhandled(const char *type, const char *message) {
    /* EXCEPTION_CHAINING_V1: the cause prints first, like CPython's
     * "__cause__" chain in the traceback (text-only model — no frames). */
    if (piton_exception_cause_type) {
        fprintf(stderr, "%s", piton_exception_cause_type);
        if (piton_exception_cause_msg && *piton_exception_cause_msg)
            fprintf(stderr, ": %s", piton_exception_cause_msg);
        fprintf(stderr, " -> causada por\n");
    }
    fprintf(stderr, "%s", type ? type : "Exception");
    if (message && *message) fprintf(stderr, ": %s", message);
    fputc('\n', stderr);
    fflush(stderr);
    exit(1);
}

/* EXCEPTION_CHAINING_V1: raise with an explicit cause. The cause must outlive
 * the handler probe, so it is recorded BEFORE the raise runs. */
void piton_raise_chain(const char *type, const char *message,
                       const char *cause_type, const char *cause_msg) {
    piton_exception_cause_type = cause_type;
    piton_exception_cause_msg = cause_msg;
    piton_raise(type, message);
}

/* Check if an exception was caught (for the emitter to test after try_push). */
int64_t piton_catch_flag(void) {
    return piton_exception_active ? 1 : 0;
}

/* Get the caught exception type name (for exception binding). */
const char *piton_catch_type(void) {
    return piton_exception_type;
}

/* Get the caught exception message (for exception binding). */
const char *piton_catch_message(void) {
    return piton_exception_message;
}

/* Get the caught exception message, never NULL (for exception binding). */
const char *piton_catch_message_safe(void) {
    return piton_exception_message ? piton_exception_message : "";
}

/* Clear the catch state after handling. */
void piton_catch_clear(void) {
    piton_exception_active = 0;
    piton_exception_type = NULL;
    piton_exception_message = NULL;
    piton_exception_cause_type = NULL;
    piton_exception_cause_msg = NULL;
}

/* Snapshot the active exception before the handler clears catch state. */
void piton_reraise_save(void) {
    piton_reraise_type = piton_exception_type;
    piton_reraise_message = piton_exception_message;
    piton_reraise_cause_type = piton_exception_cause_type;
    piton_reraise_cause_message = piton_exception_cause_msg;
}

/* Raise an exception with an explicit cause (raise ... from ...). */
void piton_raise_from(const char *type, const char *message,
                      const char *cause_type, const char *cause_message) {
    /* Search handler stack in reverse (most recent first) */
    for (int i = handler_sp - 1; i >= 0; --i) {
        PitonHandler *h = &handler_stack[i];
        if (h->accepted == NULL ||
            strcmp(h->accepted, type) == 0 ||
            strcmp(h->accepted, "Exception") == 0) {
            piton_exception_active = 1;
            piton_exception_type = type;
            piton_exception_message = message;
            piton_exception_cause_type = cause_type;
            piton_exception_cause_msg = cause_message;
            piton_exc_context_type = NULL;
            piton_exc_context_message = NULL;
            return;
        }
    }
    /* No handler found — print chain and exit */
    piton_raise_unhandled(type, message);
}

/* Raise an exception with cause from a saved reraise (bare raise from in handler). */
void piton_raise_from_var(const char *type, const char *message) {
    /* Search handler stack in reverse (most recent first) */
    for (int i = handler_sp - 1; i >= 0; --i) {
        PitonHandler *h = &handler_stack[i];
        if (h->accepted == NULL ||
            strcmp(h->accepted, type) == 0 ||
            strcmp(h->accepted, "Exception") == 0) {
            piton_exception_active = 1;
            piton_exception_type = type;
            piton_exception_message = message;
            piton_exception_cause_type = piton_reraise_type;
            piton_exception_cause_msg = piton_reraise_message;
            piton_exc_context_type = NULL;
            piton_exc_context_message = NULL;
            return;
        }
    }
    /* No handler found — print chain and exit */
    piton_raise_unhandled(type, message);
}

/* Raise an exception with no cause (raise ... from None). */
void piton_raise_from_none(const char *type, const char *message) {
    /* Search handler stack in reverse (most recent first) */
    for (int i = handler_sp - 1; i >= 0; --i) {
        PitonHandler *h = &handler_stack[i];
        if (h->accepted == NULL ||
            strcmp(h->accepted, type) == 0 ||
            strcmp(h->accepted, "Exception") == 0) {
            piton_exception_active = 1;
            piton_exception_type = type;
            piton_exception_message = message;
            piton_exception_cause_type = NULL;
            piton_exception_cause_msg = NULL;
            piton_exc_context_type = NULL;
            piton_exc_context_message = NULL;
            return;
        }
    }
    /* No handler found — print and exit */
    piton_raise_unhandled(type, message);
}

/* Set __context__ from the saved reraise (for bare raise in handler without from). */
void piton_set_context_from_reraise(void) {
    piton_exc_context_type = piton_reraise_type;
    piton_exc_context_message = piton_reraise_message;
}

/* Re-raise the handler's caught exception; falls through to print+exit when unhandled. */
void piton_reraise(void) {
    const char *type = piton_reraise_type ? piton_reraise_type : piton_exception_type;
    const char *message = piton_reraise_type ? piton_reraise_message : piton_exception_message;
    for (int i = handler_sp - 1; i >= 0; --i) {
        PitonHandler *h = &handler_stack[i];
        if (h->accepted == NULL ||
            strcmp(h->accepted, type) == 0 ||
            strcmp(h->accepted, "Exception") == 0) {
            piton_exception_active = 1;
            piton_exception_type = type;
            piton_exception_message = message;
            piton_exception_cause_type = piton_reraise_cause_type;
            piton_exception_cause_msg = piton_reraise_cause_message;
            return;
        }
    }
    piton_raise_unhandled(type, message);
}

/* Module-level propagate: report the reraise snapshot when one is live,
 * else the live exception state. Replaces the bare piton_raise_unhandled
 * call whose missing arguments read garbage registers (AV on Windows). */
void piton_propagate_or_exit(void) {
    if (piton_reraise_type || piton_reraise_message)
        piton_reraise_unhandled();
    else
        piton_raise_unhandled(piton_exception_type, piton_exception_message);
}

/* Re-raise when no statically-matching handler exists (no stack search). */
void piton_reraise_unhandled(void) {
    piton_raise_unhandled(piton_reraise_type, piton_reraise_message);
}

void piton_print_float_raw(double value) {
    char repr[PITON_REPR_MAX];
    int n = piton_repr_double(repr, (unsigned long long)piton_double_bits(value));
    fwrite(repr, 1, (size_t)n, stdout);
}

void piton_print_float(double value) {
    piton_print_float_raw(value);
    fputc('\n', stdout);
}

void piton_print_value_raw(int64_t value) {
    if (value == 0)
        fputs("None", stdout);
    else
        printf("%s", (const char *)value);
}

/* MODULE_METADATA_V1: dynamic print for module __package__ (None or text).
   Native object attributes carry plain string pointers (NOT the tagged
   encoding), so a zero payload means None and anything else is a C string. */
void piton_print_value(int64_t value) {
    piton_print_value_raw(value);
    printf("\n");
}

/* ── MATCH_TYPE_DYNAMIC_V1: discriminacion de kind en runtime ────────────
 * Para parametros sin tipo estatico (el subject de `segun ... caso int()`),
 * el valor crudo solo puede discriminarse en runtime. Espejo de
 * piton_isinstance_dynamic del backend Linux, adaptado al layout Windows
 * (byte0 = sub_tag de PitonHeader, qword1 = refcount) y al convenio de
 * valores crudos Windows (int crudo, double bits, char* imprimible,
 * puntero a coleccion, 0 = None). Mismos limites documentados que Linux:
 * el 0 crudo responde como None y un bool crudo crudo responde como int;
 * bytes/bytearray/complex no existen en este backend (p16 se salta en
 * win32) y esos objetivos siguen fail-closed en el emisor. */
enum {
    PK_NONE = 0, PK_BOOL = 1, PK_INT = 2, PK_FLOAT = 3, PK_STR = 4,
    PK_LIST = 5, PK_TUPLE = 6, PK_DICT = 7, PK_SET = 8, PK_OBJECT = 9,
    PK_BIGINT = 10, PK_RANGE = 11, PK_BYTES = 12, PK_BYTEARRAY = 13,
    PK_COMPLEX = 14
};

static int piton_is_printable_str(const char *s) {
    if (!s) return 0;
    int has = 0;
    for (int i = 0; i < 256; ++i) {
        char c = s[i];
        if (c == 0) return has;
        if ((unsigned char)c < 9 || ((unsigned char)c > 13 && (unsigned char)c < 32)) return 0;
        has = 1;
    }
    return 0;
}

static int piton_is_double_bits(int64_t bits) {
    uint64_t u = (uint64_t)bits;
    uint64_t exp = (u >> 52) & 0x7FF;
    return (exp >= 0x3CC && exp <= 0x434 && (u & 0xFFFFFFFFFFFFFULL) != 0);
}

int64_t piton_isinstance_dynamic(int64_t bits, int32_t kind);

int64_t piton_isinstance_dynamic(int64_t bits, int32_t kind) {
    if (!bits) return kind == PK_NONE;
    if (piton_is_double_bits(bits)) return kind == PK_FLOAT;
    if (bits > 0x400000LL && bits < 0x7FFFFFFFFFFFLL) {
        unsigned char st = *(const unsigned char *)bits;
        if (st >= SUB_TAG_STR && st <= SUB_TAG_RANGE) {
            int64_t refc = ((const int64_t *)bits)[1];
            if (refc > 0 && refc < 1000000LL) {
                switch (st) {
                case SUB_TAG_STR:    return kind == PK_STR;
                case SUB_TAG_LIST:   return kind == PK_LIST;
                case SUB_TAG_TUPLE:  return kind == PK_TUPLE;
                case SUB_TAG_DICT:   return kind == PK_DICT;
                case SUB_TAG_SET:    return kind == PK_SET;
                case SUB_TAG_BIGINT: return kind == PK_INT;
                case SUB_TAG_OBJECT: return kind == PK_OBJECT;
                case SUB_TAG_RANGE:  return kind == PK_RANGE;
                default: break;
                }
            }
        }
        if (piton_is_printable_str((const char *)bits)) return kind == PK_STR;
    }
    return kind == PK_INT;
}

/* MATCH_PRINT_AUTO_V1: print sin newline de un valor crudo cuyo tipo solo
 * se conoce en runtime (parametro sin tipo). Mismo orden de la heuristica
 * que piton_isinstance_dynamic; el default final es %lld, el comportamiento
 * que el emisor ya usaba para enteros (cero regresion para int/bool/0). */
void piton_print_auto_raw(int64_t bits);

void piton_print_auto_raw(int64_t bits) {
    if (!bits) { fputs("0", stdout); return; }
    if (piton_is_double_bits(bits)) {
        union { int64_t i; double d; } u;
        u.i = bits;
        piton_print_float_raw(u.d);
        return;
    }
    if (bits > 0x400000LL && bits < 0x7FFFFFFFFFFFLL) {
        unsigned char st = *(const unsigned char *)bits;
        if (st >= SUB_TAG_STR && st <= SUB_TAG_RANGE) {
            int64_t refc = ((const int64_t *)bits)[1];
            if (refc > 0 && refc < 1000000LL) {
                switch (st) {
                case SUB_TAG_STR: {
                    PitonStr *s = (PitonStr *)bits;
                    if (s->data) fwrite(s->data, 1, (size_t)s->len, stdout);
                    return;
                }
                case SUB_TAG_LIST:
                case SUB_TAG_TUPLE:
                    piton_collection_print_raw((void *)bits);
                    return;
                case SUB_TAG_DICT:
                    piton_dict_print_raw((void *)bits);
                    return;
                case SUB_TAG_SET:
                    piton_set_print_raw((void *)bits);
                    return;
                case SUB_TAG_BIGINT:
                    piton_bigint_print_raw((void *)bits);
                    return;
                case SUB_TAG_RANGE:
                    piton_range_print_raw((PitonRange *)bits);
                    return;
                case SUB_TAG_OBJECT:
                    /* Un objeto sin __str__ emite la direccion: CPython
                     * imprime <Cls object at 0x...> y no puede matchear
                     * de todas formas; se conserva el %lld de antes. */
                    printf("%lld", bits);
                    return;
                default: break;
                }
            }
        }
        if (piton_is_printable_str((const char *)bits)) {
            printf("%s", (const char *)bits);
            return;
        }
    }
    printf("%lld", bits);
}

/* ── Stdlib: abs, min, max, sum, type ────────────────────────────────── */

int64_t piton_abs_int(int64_t x) {
    return x < 0 ? -x : x;
}

double piton_abs_float(double x) {
    return fabs(x);
}

int64_t piton_min_int(int64_t a, int64_t b) {
    return a < b ? a : b;
}

int64_t piton_max_int(int64_t a, int64_t b) {
    return a > b ? a : b;
}

double piton_min_float(double a, double b) {
    return a < b ? a : b;
}

double piton_max_float(double a, double b) {
    return a > b ? a : b;
}

int64_t piton_sum_collection(void *raw) {
    PitonCollection *c = raw;
    if (!c) return 0;
    int64_t total = 0;
    for (int64_t i = 0; i < c->length; ++i) {
        int64_t v = c->items[i];
        if (pv_tag(v) == PITON_TAG_INT)
            total += pv_payload_signed(v);
        else if (pv_tag(v) == PITON_TAG_FLOAT) {
            double *fp = (double *)(uintptr_t)pv_payload(v);
            total += (int64_t)*fp;
        }
    }
    return total;
}

int64_t piton_sum_dict(void *raw) {
    PitonDict *d = raw;
    if (!d) return 0;
    int64_t total = 0;
    for (int64_t i = 0; i < d->length; ++i) {
        int64_t v = d->entries[i].value;
        if (pv_tag(v) == PITON_TAG_INT)
            total += pv_payload_signed(v);
    }
    return total;
}

int64_t piton_sum_set(void *raw) {
    PitonSet *s = raw;
    if (!s) return 0;
    int64_t total = 0;
    for (int64_t i = 0; i < s->length; ++i) {
        int64_t v = s->items[i];
        if (pv_tag(v) == PITON_TAG_INT)
            total += pv_payload_signed(v);
    }
    return total;
}

/* SUM_ELEM_V1 (Windows): helpers for bigint/float element sums.
 * Mirror Linux's piton_sum_seq_bigint / piton_sum_seq_float. */

void *piton_sum_seq_bigint(void *raw) {
    PitonCollection *seq = raw;
    if (!seq) return piton_bigint_from_i64(0);
    PitonBigInt *total = piton_bigint_from_i64(0);
    for (int64_t i = 0; i < seq->length; ++i) {
        int64_t v = seq->items[i];
        int tag = pv_tag(v);
        if (tag == PITON_TAG_INT) {
            void *bi = piton_bigint_from_i64(pv_payload_signed(v));
            void *r = piton_bigint_add(total, bi);
            piton_bigint_free(total);
            total = r;
            piton_bigint_free(bi);
        } else if (tag == PITON_TAG_OBJECT) {
            PitonHeader *h = (PitonHeader *)pv_payload(v);
            if (h && h->sub_tag == SUB_TAG_BIGINT) {
                PitonBigInt *bi = (PitonBigInt *)pv_payload(v);
                void *r = piton_bigint_add(total, bi);
                piton_bigint_free(total);
                total = r;
            }
        } else if (tag == PITON_TAG_FLOAT) {
            double *fp = (double *)(uintptr_t)pv_payload(v);
            int64_t i64 = (int64_t)*fp;
            void *bi = piton_bigint_from_i64(i64);
            void *r = piton_bigint_add(total, bi);
            piton_bigint_free(total);
            total = r;
            piton_bigint_free(bi);
        }
    }
    return total;
}

double piton_sum_seq_float(void *raw) {
    PitonCollection *seq = raw;
    double total = 0.0;
    if (!seq) return 0.0;
    for (int64_t i = 0; i < seq->length; ++i) {
        int64_t v = seq->items[i];
        int tag = pv_tag(v);
        if (tag == PITON_TAG_INT) {
            total += (double)pv_payload_signed(v);
        } else if (tag == PITON_TAG_FLOAT) {
            double *fp = (double *)(uintptr_t)pv_payload(v);
            if (fp) total += *fp;
        }
    }
    return total;
}

/* ── M14 BUILTINS_CORE_V2 ─────────────────────────────────────────────────
   Matriz declarada (paridad Win/Linux):
     ord(str)        -> int   (UTF-8 completo; TypeError si len != 1 char)
     chr(int)        -> str   (UTF-8 encode; ValueError fuera de 0..0x10FFFF)
     bin(int)        -> str   ("0b...", negativos "-0b...")
     pow(int,int>=0) -> int
     pow(float,int)  -> float (exponente entero, negativos incluidos)
     any/all(list|tuple) -> bool (truthiness por tag; str vacio = False)
     round(int)      -> int   (identidad)
     round(float)    -> int   (half-to-even, como CPython)
   Fuera de la matriz = fail-closed con raise explícito.
   ─────────────────────────────────────────────────────────────────────── */

static inline int piton_value_truthy(int64_t v) {
    switch (pv_tag(v)) {
        case PITON_TAG_NONE: return 0;
        case PITON_TAG_BOOL: return pv_payload(v) ? 1 : 0;
        case PITON_TAG_INT:  return pv_payload_signed(v) != 0;
        case PITON_TAG_FLOAT: {
            double *fp = (double *)(uintptr_t)pv_payload(v);
            return fp && *fp != 0.0;
        }
        case PITON_TAG_OBJECT: {
            int64_t ptr = (int64_t)pv_payload(v);
            if (!ptr) return 0;
            PitonHeader *h = (PitonHeader *)(uintptr_t)ptr;
            if (h->sub_tag == SUB_TAG_STR) {
                const char *s = (const char *)(uintptr_t)(ptr + sizeof(PitonHeader));
                return s[0] != '\0';
            }
            if (h->sub_tag == SUB_TAG_LIST || h->sub_tag == SUB_TAG_TUPLE)
                return ((PitonCollection *)(uintptr_t)ptr)->length > 0;
            return 1;
        }
        default: return 1;
    }
}

int64_t piton_all_iterable(void *raw) {
    PitonCollection *c = raw;
    if (!c) return 1;
    for (int64_t i = 0; i < c->length; ++i)
        if (!piton_value_truthy(c->items[i])) return 0;
    return 1;
}

int64_t piton_any_iterable(void *raw) {
    PitonCollection *c = raw;
    if (!c) return 0;
    for (int64_t i = 0; i < c->length; ++i)
        if (piton_value_truthy(c->items[i])) return 1;
    return 0;
}

int64_t piton_pow_int(int64_t b, int64_t e) {
    if (e < 0) {
        piton_raise("TypeError", "pow() negative exponent unsupported (M14 v1)");
        return 0;
    }
    int64_t acc = 1;
    while (e > 0) {
        if (e & 1) acc *= b;
        b *= b;
        e >>= 1;
    }
    return acc;
}

double piton_pow_float(double b, int64_t e) {
    int neg = e < 0;
    if (neg) e = -e;
    double acc = 1.0;
    while (e > 0) {
        if (e & 1) acc *= b;
        b *= b;
        e >>= 1;
    }
    return neg ? 1.0 / acc : acc;
}

int64_t piton_ord(const char *s) {
    if (!s || !s[0]) {
        piton_raise("TypeError", "ord() expected a character, but string of length 0 found");
        return 0;
    }
    const unsigned char *u = (const unsigned char *)s;
    int64_t cp; int len;
    if (u[0] < 0x80) { cp = u[0]; len = 1; }
    else if ((u[0] & 0xE0) == 0xC0) { cp = u[0] & 0x1F; len = 2; }
    else if ((u[0] & 0xF0) == 0xE0) { cp = u[0] & 0x0F; len = 3; }
    else if ((u[0] & 0xF8) == 0xF0) { cp = u[0] & 0x07; len = 4; }
    else {
        piton_raise("TypeError", "ord() received invalid UTF-8");
        return 0;
    }
    for (int i = 1; i < len; ++i) cp = (cp << 6) | (u[i] & 0x3F);
    if (s[len] != '\0') {
        piton_raise("TypeError", "ord() expected a character, but string of length >1 found");
        return 0;
    }
    return cp;
}

/* CHR_NUL_V1: encoded length of a chr() result. strlen stops at NUL, so
 * `chr(0)` measured 0. A chr() result is always exactly one character; the
 * leading byte determines its UTF-8 width, and a leading NUL means chr(0)
 * itself (width 1). */

int64_t piton_chr_len(const char *s) {
    unsigned char ch = s ? (unsigned char)s[0] : 0;
    if (ch == 0) return 1;
    if (ch < 0x80) return 1;
    if (ch < 0xE0) return 2;
    if (ch < 0xF0) return 3;
    return 4;
}
void piton_print_chr_raw(const char *s) {
    fwrite(s, 1, (size_t)piton_chr_len(s), stdout);
}

int64_t piton_chr(int64_t cp) {
    if (cp < 0 || cp > 0x10FFFF) {
        piton_raise("ValueError", "chr() arg not in range(0x110000)");
        return 0;
    }
    char *p = (char *)malloc(5);
    if (cp < 0x80) {
        p[0] = (char)cp; p[1] = 0;
    } else if (cp < 0x800) {
        p[0] = (char)(0xC0 | (cp >> 6)); p[1] = (char)(0x80 | (cp & 0x3F)); p[2] = 0;
    } else if (cp < 0x10000) {
        p[0] = (char)(0xE0 | (cp >> 12)); p[1] = (char)(0x80 | ((cp >> 6) & 0x3F));
        p[2] = (char)(0x80 | (cp & 0x3F)); p[3] = 0;
    } else {
        p[0] = (char)(0xF0 | (cp >> 18)); p[1] = (char)(0x80 | ((cp >> 12) & 0x3F));
        p[2] = (char)(0x80 | ((cp >> 6) & 0x3F)); p[3] = (char)(0x80 | (cp & 0x3F)); p[4] = 0;
    }
    return (int64_t)p;
}

int64_t piton_bin(int64_t v) {
    char *p = (char *)malloc(70);
    size_t o = 0;
    uint64_t m;
    if (v < 0) { p[o++] = '-'; m = (uint64_t)(-(v + 1)) + 1; }
    else m = (uint64_t)v;
    p[o++] = '0'; p[o++] = 'b';
    char tmp[64]; int n = 0;
    do { tmp[n++] = (char)('0' + (m & 1)); m >>= 1; } while (m);
    while (n) p[o++] = tmp[--n];
    p[o] = 0;
    return (int64_t)p;
}

int64_t piton_round_float(double x) {
    double ax = x < 0 ? -x : x;
    if (ax >= 9.0e18) {
        piton_raise("OverflowError", "round() float too large to convert to int");
        return 0;
    }
    int64_t t = (int64_t)ax;
    double frac = ax - (double)t;
    int64_t r;
    if (frac > 0.5) r = t + 1;
    else if (frac < 0.5) r = t;
    else r = (t & 1) ? t + 1 : t;     /* half-to-even */
    return x < 0 ? -r : r;
}

/* ── M14 TYPE_CONVERSION_V1 + MATH_TIER1_V1 ──────────────────────────────
   Matriz declarada (paridad Win/Linux):
     entero/int:   int/bool → identidad; float → trunc hacia cero;
                   str base 10 con espacios alrededor;
                   str invalida → ValueError CAPTURABLE (no crash)
     decimal/float: int/bool → double; float → identidad;
                   str parse double; invalida → ValueError capturable
     texto/str:    int/float/bool/None/str → cadena con el MISMO formato
                   que imprimir() (coherencia interna declarada; float no es
                   repr completo CPython → divergencia heredada del printer)
     booleano/bool: truthiness por tipo (int!=0, float!=0.0, str!="",
                   coleccion no vacia, None→False)
     math: floor/ceil/trunc (float→int), fabs (float→float),
           gcd(int,int) (valor absoluto, euclides), pi/e constantes.
   ─────────────────────────────────────────────────────────────────────── */

int64_t piton_int_from_str(const char *s) {
    if (!s) { piton_raise("TypeError", "int() argument must be a string"); return 0; }
    while (*s == ' ' || *s == '\t' || *s == '\n') ++s;
    if (!*s) { piton_raise("ValueError", "invalid literal for int() with base 10"); return 0; }
    char *end = NULL;
#ifdef _WIN32
#ifdef _WIN32
    int64_t v = (int64_t)_strtoi64(s, &end, 10);
#else
    int64_t v = (int64_t)strtoll(s, &end, 10);
#endif
#else
    int64_t v = (int64_t)strtoll(s, &end, 10);
#endif
    if (end == s) { piton_raise("ValueError", "invalid literal for int() with base 10"); return 0; }
    while (*end == ' ' || *end == '\t' || *end == '\n') ++end;
    if (*end) { piton_raise("ValueError", "invalid literal for int() with base 10"); return 0; }
    return v;
}

double piton_float_from_str(const char *s) {
    if (!s) { piton_raise("TypeError", "float() argument must be a string"); return 0.0; }
    while (*s == ' ' || *s == '\t' || *s == '\n') ++s;
    if (!*s) { piton_raise("ValueError", "could not convert string to float"); return 0.0; }
    char *end = NULL;
    double v = strtod(s, &end);
    if (end == s) { piton_raise("ValueError", "could not convert string to float"); return 0.0; }
    while (*end == ' ' || *end == '\t' || *end == '\n') ++end;
    if (*end) { piton_raise("ValueError", "could not convert string to float"); return 0.0; }
    return v;
}

int64_t piton_str_from_int(int64_t v) {
    char *p = (char *)malloc(24);
    sprintf(p, "%lld", (long long)v);
    return (int64_t)p;
}

int64_t piton_str_from_bool(int64_t v) {
    return (int64_t)(v ? "True" : "False");
}

int64_t piton_str_from_none(void) {
    return (int64_t)"None";
}

/* ── Float presentations (%f/%e/%g, {:.Nf}/{:.Ne}/{:.Ng}/{:.N%}) ──
 * Port of the Linux FMT_FLOAT_V1 engine (decimal rounding via scaled
 * integers, so 1.567 -> "%.2f" -> "1.57" exactly like CPython). */
static double piton_fmtd_round_h(double x) { return floor(x + (x < 0.0 ? -0.5 : 0.5)); }
static double piton_fmtd_pow10(int p) {
    if (p < 0) p = 0;
    if (p > 15) p = 15;
    double r = 1.0;
    for (int i = 0; i < p; ++i) r *= 10.0;
    return r;
}
static int piton_fmtd_frac_digits(int64_t whole_scaled, char *out) {
    int64_t w = whole_scaled < 0 ? -whole_scaled : whole_scaled;
    char rev[64];
    int rn = 0;
    if (w == 0) rev[rn++] = '0';
    while (w) { rev[rn++] = (char)('0' + w % 10); w /= 10; }
    for (int i = 0; i < rn; ++i) out[i] = rev[rn - 1 - i];
    out[rn] = 0;
    return rn;
}

char *piton_float_fmt_fixed(int64_t bits, int prec) {
    double x;
    memcpy(&x, &bits, sizeof(double));
    int p = prec >= 0 ? prec : 6;
    int neg = x < 0;
    if (neg) x = -x;
    double scaled = piton_fmtd_round_h(x * piton_fmtd_pow10(p));
    char digits[80];
    int rn = piton_fmtd_frac_digits((int64_t)scaled, digits);
    char *out = malloc(128);
    int o = 0;
    if (neg) out[o++] = '-';
    if (rn > p) {
        for (int i = 0; i < rn - p; ++i) out[o++] = digits[i];
        if (p > 0) { out[o++] = '.'; for (int i = rn - p; i < rn; ++i) out[o++] = digits[i]; }
    } else {
        out[o++] = '0';
        if (p > 0) {
            out[o++] = '.';
            for (int i = 0; i < p - rn; ++i) out[o++] = '0';
            for (int i = 0; i < rn; ++i) out[o++] = digits[i];
        }
    }
    out[o] = 0;
    return out;
}

char *piton_float_fmt_pct(int64_t bits, int prec) {
    double x;
    memcpy(&x, &bits, sizeof(double));
    x *= 100.0;
    int64_t xb;
    memcpy(&xb, &x, sizeof(double));
    char *s = piton_float_fmt_fixed(xb, prec >= 0 ? prec : 6);
    size_t n = strlen(s);
    char *r = malloc(n + 2);
    memcpy(r, s, n + 1);
    r[n] = '%'; r[n + 1] = 0;
    return r;
}

char *piton_float_fmt_exp(int64_t bits, int prec, int upper) {
    double x;
    memcpy(&x, &bits, sizeof(double));
    int p = prec >= 0 ? prec : 6;
    int neg = x < 0;
    if (neg) x = -x;
    int exp = 0;
    double m = x;
    if (m != 0.0) {
        while (m >= 10.0) { m /= 10.0; ++exp; }
        while (m < 1.0) { m *= 10.0; --exp; }
    }
    double scaled = piton_fmtd_round_h(m * piton_fmtd_pow10(p));
    char digits[80];
    int rn = piton_fmtd_frac_digits((int64_t)scaled, digits);
    char *out = malloc(64);
    int o = 0;
    if (neg) out[o++] = '-';
    if (rn > p + 1) {
        out[o++] = '1';
        if (p > 0) { out[o++] = '.'; for (int i = 0; i < p; ++i) out[o++] = digits[1 + i]; }
        ++exp;
    } else {
        out[o++] = rn > 0 ? digits[0] : '0';
        if (p > 0) { out[o++] = '.'; for (int i = 1; i <= p; ++i) out[o++] = i < rn ? digits[i] : '0'; }
    }
    out[o++] = upper ? 'E' : 'e';
    out[o++] = exp < 0 ? '-' : '+';
    int ae = exp < 0 ? -exp : exp;
    if (ae < 10) { out[o++] = '0'; out[o++] = (char)('0' + ae); }
    else { out[o++] = (char)('0' + ae / 10); out[o++] = (char)('0' + ae % 10); }
    out[o] = 0;
    return out;
}

char *piton_float_fmt_g(int64_t bits, int upper) {
    double x;
    memcpy(&x, &bits, sizeof(double));
    if (x == 0.0) { char *z = malloc(2); z[0] = '0'; z[1] = 0; return z; }
    int neg = x < 0;
    if (neg) x = -x;
    int exp = 0;
    double m = x;
    while (m >= 10.0) { m /= 10.0; ++exp; }
    while (m < 1.0) { m *= 10.0; --exp; }
    if (exp < -4 || exp >= 6) {
        int64_t xb;
        memcpy(&xb, &bits, sizeof(double));
        char *s = piton_float_fmt_exp(xb, 5, upper);
        char *d = s + 1;
        while (d < s + 50 && *d && *d != 'e' && *d != 'E') ++d;
        char *e = d;
        while (e > s && *(e - 1) == '0') --e;
        if (e > s && *(e - 1) == '.') --e;
        for (char *q = d; *q; ++q) e++[0] = q[0];
        return s;
    }
    int p2 = 6 - 1 - exp;
    if (p2 < 0) p2 = 0;
    int64_t xb;
    memcpy(&xb, &bits, sizeof(double));
    char *s = piton_float_fmt_fixed(xb, p2);
    char *d = s;
    while (*d && *d != '.') ++d;
    if (*d == '.') {
        char *q = d + strlen(d) - 1;
        while (q > d && *q == '0') --q;
        if (*q == '.') *q++ = 0;
        else *(q + 1) = 0;
    }
    return s;
}

int64_t piton_str_from_float(double x) {
    char *p = (char *)malloc(PITON_REPR_MAX + 1);
    int n = piton_repr_double(p, (unsigned long long)piton_double_bits(x));
    p[n] = '\0';
    return (int64_t)p;
}

int64_t piton_str_truthy(const char *s) {
    return (s && s[0]) ? 1 : 0;
}

int64_t piton_math_floor(double x) { return (int64_t)floor(x); }
int64_t piton_math_ceil(double x)  { return (int64_t)ceil(x); }
int64_t piton_math_trunc(double x) { return (int64_t)trunc(x); }
double  piton_math_fabs(double x)  { return fabs(x); }

int64_t piton_math_gcd(int64_t a, int64_t b) {
    if (a < 0) a = -a;
    if (b < 0) b = -b;
    while (b) { int64_t t = a % b; a = b; b = t; }
    return a;
}

const char *piton_type_name(int64_t value) {
    uint8_t tag = (uint8_t)((uint64_t)value >> 61);
    switch (tag) {
        case PITON_TAG_NONE:   return "NoneType";
        case PITON_TAG_BOOL:   return "bool";
        case PITON_TAG_INT:    return "int";
        case PITON_TAG_FLOAT:  return "float";
        case PITON_TAG_OBJECT: {
            int64_t ptr = (int64_t)((uint64_t)value & 0x1FFFFFFFFFFFFFFFULL);
            if (!ptr) return "NoneType";
            PitonHeader *h = (PitonHeader *)(uintptr_t)ptr;
            switch (h->sub_tag) {
                case SUB_TAG_STR:      return "str";
                case SUB_TAG_LIST:     return "list";
                case SUB_TAG_TUPLE:    return "tuple";
                case SUB_TAG_DICT:     return "dict";
                case SUB_TAG_SET:      return "set";
                case SUB_TAG_BIGINT:   return "int";
                default:               return "object";
            }
        }
        default: return "unknown";
    }
}

/* Type name from raw pointer + explicit type tag (for emitter-passed values) */
const char *piton_type_from_raw(int64_t raw_ptr, int64_t type_tag) {
    switch (type_tag) {
        case 0: return "<class 'NoneType'>";
        case 1: return "<class 'bool'>";
        case 2: return "<class 'int'>";
        case 3: return "<class 'float'>";
        case 5: return "<class 'str'>";
        case 6: return "<class 'list'>";
        case 7: return "<class 'tuple'>";
        case 8: return "<class 'dict'>";
        case 9: return "<class 'set'>";
        case 12: return "<class 'range'>";
        case 10: return "<class 'int'>";
        default: return "<class 'object'>";
    }
}

/* ── Math functions (STDLIB_TIER1_V1) ─────────────────────────────────── */

static inline double piton_bits_double(int64_t bits) {
    union { double d; int64_t u; } v;
    v.u = bits;
    return v.d;
}

static inline int64_t piton_double_bits(double d) {
    union { double d; int64_t u; } v;
    v.d = d;
    return v.u;
}

int64_t piton_float_sqrt(int64_t bits) {
    double x = piton_bits_double(bits);
    double r = sqrt(x);
    return piton_double_bits(r);
}

int64_t piton_float_floor(int64_t bits) {
    double x = piton_bits_double(bits);
    int64_t r = (int64_t)x;
    if (x < 0 && r != x) --r;
    return r;
}

int64_t piton_float_ceil(int64_t bits) {
    double x = piton_bits_double(bits);
    int64_t r = (int64_t)x;
    if (x > 0 && r != x) ++r;
    return r;
}

int64_t piton_float_sin(int64_t bits) {
    double x = piton_bits_double(bits);
    double r = sin(x);
    return piton_double_bits(r);
}

int64_t piton_float_cos(int64_t bits) {
    double x = piton_bits_double(bits);
    double r = cos(x);
    return piton_double_bits(r);
}

int64_t piton_float_log(int64_t bits) {
    double x = piton_bits_double(bits);
    double r = log(x);
    return piton_double_bits(r);
}

/* ── Sys functions (STDLIB_TIER1_V1) ──────────────────────────────────── */

#include <stdlib.h>

#ifdef _WIN32
/* MinGW's CRT exposes the process argument vector through these globals. */
extern int __argc;
extern char **__argv;
#endif

void piton_exit(int64_t code) {
    exit((int)code);
}

int64_t piton_argv_new(void) {
#ifdef _WIN32
    PitonCollection *c = piton_collection_new(1, __argc);
    for (int i = 0; i < __argc; ++i) {
        PitonStr *s = piton_str_new(__argv[i], (int64_t)strlen(__argv[i]));
        c->items[i] = pv_encode(PITON_TAG_OBJECT, (int64_t)s);
    }
    c->length = __argc;
    return (int64_t)c;
#else
    /* Linux: when compiled standalone (no generated _start defining __argc/__argv),
       return an empty list. When linked with generated code, __argc/__argv are
       provided by the generated _start. */
    extern int __argc __attribute__((weak));
    extern char **__argv __attribute__((weak));
    if (!__argc || !__argv) {
        return (int64_t)piton_collection_new(1, 0);
    }
    PitonCollection *c = piton_collection_new(1, __argc);
    for (int i = 0; i < __argc; ++i) {
        PitonStr *s = piton_str_new(__argv[i], (int64_t)strlen(__argv[i]));
        c->items[i] = pv_encode(PITON_TAG_OBJECT, (int64_t)s);
    }
    c->length = __argc;
    return (int64_t)c;
#endif
}

/* ── Live count totals ────────────────────────────────────────────────── */

int64_t piton_total_live_count(void) {
    return live_collections + live_objects + live_dicts + live_sets;
}

/* ── Terminal functions (TERMINAL_V1) ─────────────────────────────────── */
/* TERMINAL_V1 es POSIX puro (termios/ioctl): termios.h NO existe en MinGW
 * y sin este guard TODO build del backend Windows falla en compile
 * (incluido el runner de CI). El backend x86-64 no referencia
 * piton_terminal_* (verificado por grep); el soporte de terminal de
 * Linux vive spliced en linux_x86.py. Se guarda el WIP intacto para el
 * host POSIX y se enlazan stubs en Windows. */
#ifndef _WIN32
#include <unistd.h>
#include <fcntl.h>
#include <termios.h>
#include <sys/ioctl.h>

static struct termios g_original_termios;
static int g_terminal_initialized = 0;

int64_t piton_terminal_init(void) {
    if (g_terminal_initialized) return 1;
    
    if (!isatty(STDIN_FILENO) || !isatty(STDOUT_FILENO)) {
        return 0;  // Not a TTY
    }
    
    // Save original terminal settings
    if (tcgetattr(STDIN_FILENO, &g_original_termios) != 0) {
        return 0;
    }
    
    struct termios raw = g_original_termios;
    raw.c_lflag &= ~(ECHO | ICANON | ISIG | IEXTEN);
    raw.c_iflag &= ~(IXON | ICRNL | BRKINT | INPCK | ISTRIP);
    raw.c_oflag &= ~(OPOST);
    raw.c_cflag |= (CS8);
    raw.c_cc[VMIN] = 0;   // Non-blocking read
    raw.c_cc[VTIME] = 0;
    
    if (tcsetattr(STDIN_FILENO, TCSAFLUSH, &raw) != 0) {
        return 0;
    }
    
    // Enable alternate screen buffer and hide cursor (ANSI escape codes)
    write(STDOUT_FILENO, "\033[?1049h\033[?25l", 12);
    
    g_terminal_initialized = 1;
    return 1;
}

int64_t piton_terminal_cleanup(void) {
    if (!g_terminal_initialized) return 1;
    
    // Restore cursor and exit alternate screen
    write(STDOUT_FILENO, "\033[?25h\033[?1049l", 11);
    
    // Restore original terminal settings
    if (tcsetattr(STDIN_FILENO, TCSAFLUSH, &g_original_termios) != 0) {
        return 0;
    }
    
    g_terminal_initialized = 0;
    return 1;
}

int64_t piton_terminal_write(int64_t str_val) {
    // Extract string from Piton value
    // str_val is a tagged PitonValue (PK_STR or PK_OBJECT with SUB_TAG_STR)
    int tag = (int)((str_val >> 61) & 7);
    int64_t payload = str_val & ((1LL << 61) - 1);
    
    const char *data = NULL;
    int64_t len = 0;
    
    if (tag == 3) {  // PITON_TAG_STR (if exists)
        // Direct string pointer - not used in our encoding
    } else if (tag == 4) {  // PITON_TAG_OBJECT
        void *obj = (void *)payload;
        if (obj) {
            uint8_t sub_tag = *(uint8_t *)obj;
            if (sub_tag == 5) {  // SUB_TAG_STR
                int64_t *len_ptr = (int64_t *)((char *)obj + 8);  // header(8) + len(8)
                len = *len_ptr;
                data = (const char *)((char *)obj + 16);  // header(8) + len(8) + data
            }
        }
    }
    
    if (data && len > 0) {
        write(STDOUT_FILENO, data, (size_t)len);
    }
    return 1;
}

int64_t piton_terminal_read(int64_t max_bytes) {
    char buf[256];
    int64_t to_read = max_bytes > 255 ? 255 : max_bytes;
    
    ssize_t n = read(STDIN_FILENO, buf, (size_t)to_read);
    if (n <= 0) {
        // Return empty string
        void *empty = piton_str_new("", 0);
        return pv_encode(PITON_TAG_OBJECT, (int64_t)empty);
    }
    
    buf[n] = '\0';
    void *s = piton_str_new(buf, n);
    return pv_encode(PITON_TAG_OBJECT, (int64_t)s);
}

int64_t piton_terminal_size(void) {
    struct winsize ws;
    if (ioctl(STDOUT_FILENO, TIOCGWINSZ, &ws) != 0) {
        // Default fallback
        ws.ws_row = 24;
        ws.ws_col = 80;
    }
    
    // Create tuple (rows, cols)
    PitonCollection *t = piton_collection_new(2, 2);  // tuple kind = 2
    t->items[0] = pv_encode(PITON_TAG_INT, ws.ws_row);
    t->items[1] = pv_encode(PITON_TAG_INT, ws.ws_col);
    t->length = 2;
    return (int64_t)t;
}

#else  /* _WIN32: stubs de enlace (nadie los referencia hoy) */
int64_t piton_terminal_init(void) { return 0; }
int64_t piton_terminal_cleanup(void) { return 0; }
int64_t piton_terminal_write(int64_t str_val) { (void)str_val; return 0; }
int64_t piton_terminal_read(int64_t max_bytes) { (void)max_bytes; return 0; }
int64_t piton_terminal_size(void) { return 0; }
#endif  /* !_WIN32 */

/* ── TIME_NATIVE_V1: time module natives for the Win64 emitter ───────────
 * `piton/x86.py` lowers `time.time()/localtime()/gmtime()/strftime()` (the
 * MIR `native_call` op, the same table linux_x86.py uses) to these helpers.
 * They return Win64-emitter values directly (never the PitonSlot ABI of the
 * legacy block below):
 *   - time.time()      -> IEEE double bits in rax (emitter type "float")
 *   - localtime/gmtime -> PitonCollection* of 9 tagged ints, CPython order
 *                        (tm_year, tm_mon, tm_mday, tm_hour, tm_min, tm_sec,
 *                        tm_wday 0=Monday, tm_yday 1-based, tm_isdst=0)
 *   - strftime(fmt, t) -> malloc'ed C string (emitter type "str")
 *
 * Timestamp argument: the emitter passes the value plus a kind word because
 * the Win64 ABI cannot tell int 0 from None (both are 0 in a GPR):
 *   kind 0 = raw int, 1 = IEEE double bits, 2 = None (current time).
 * Negative floats floor to whole seconds like CPython (localtime(-1.9) is
 * 1969-12-31 23:59:59). NaN -> ValueError, inf / out-of-range -> OverflowError
 * with CPython's messages, routed through piton_raise like every other native.
 *
 * Timezone: UTC. The Linux oracle is a freestanding backend with no TZ
 * database (localtime == gmtime == UTC) and the parity tests pin TZ=UTC, so
 * the Win64 runtime computes the civil decomposition itself (Howard Hinnant's
 * civil_from_days / days_from_civil) instead of calling libc localtime(), which
 * would depend on the host's TZ and diverge from the oracle byte-for-byte.
 */
static double piton_tm_bits_double(int64_t bits) {
    union { double d; int64_t u; } v;
    v.u = bits;
    return v.d;
}

static int64_t piton_tm_is_leap(int64_t y) { return (y % 4 == 0 && (y % 100 != 0 || y % 400 == 0)); }

static int64_t piton_tm_yday(int64_t y, int64_t m, int64_t d) {
    static const int64_t days[12] = {0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334};
    int64_t r = days[m - 1] + d;
    if (m > 2 && piton_tm_is_leap(y)) r += 1;
    return r;
}

/* 0 = Monday .. 6 = Sunday (CPython tm_wday convention). */
static int64_t piton_tm_wday(int64_t y, int64_t m, int64_t d) {
    static const int64_t t[12] = {0, 3, 2, 5, 0, 3, 5, 1, 4, 6, 2, 4};
    if (m < 3) y -= 1;
    int64_t w = (y + y / 4 - y / 100 + y / 400 + t[m - 1] + d) % 7; /* 0 = Sunday */
    return (w + 6) % 7;
}

/* Validate a timestamp (raw int / double bits / None) and convert it to whole
 * seconds since the epoch. Returns 1 on success, 0 after piton_raise. */
static int piton_tm_seconds(int64_t value, int64_t kind, int64_t *out) {
    if (kind == 2) {
        time_t now = time(NULL);
        *out = (int64_t)now;
        return 1;
    }
    if (kind == 1) {
        double v = piton_tm_bits_double(value);
        if (isnan(v)) {
            piton_raise("ValueError", "Invalid value NaN (not a number)");
            return 0;
        }
        if (isinf(v) || v >= 9223372036854775808.0 || v < -9223372036854775808.0) {
            piton_raise("OverflowError", "timestamp out of range for platform time_t");
            return 0;
        }
        int64_t seconds = (int64_t)v;
        if (v < 0.0 && (double)seconds > v) --seconds;
        *out = seconds;
        return 1;
    }
    *out = value;
    return 1;
}

/* CPython stores tm_year in a C int and libc reports EOVERFLOW (OSError)
 * for values that do not fit; keep the same boundary as linux_x86.py. */
static PitonCollection *piton_tm_build(int64_t epoch) {
    int64_t days = epoch / 86400;
    int64_t sod = epoch % 86400;
    if (sod < 0) { sod += 86400; days -= 1; }
    int64_t z = days + 719468;
    int64_t era = (z >= 0 ? z : z - 146096) / 146097;
    int64_t doe = z - era * 146097;
    int64_t yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    int64_t y = yoe + era * 400;
    int64_t doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    int64_t mp = (5 * doy + 2) / 153;
    int64_t dd = doy - (153 * mp + 2) / 5 + 1;
    int64_t m = mp + (mp < 10 ? 3 : -9);
    if (m <= 2) y += 1;
    if (y < -2147481748LL || y > 2147485547LL) {
        piton_raise("OSError", "Value too large for defined data type");
        return NULL;
    }
    int64_t wday = piton_tm_wday(y, m, dd);
    int64_t yday = piton_tm_yday(y, m, dd);
    PitonCollection *s = piton_collection_new(1, 9);
    if (!s) return NULL;
    s->items[0] = pv_int(y);
    s->items[1] = pv_int(m);
    s->items[2] = pv_int(dd);
    s->items[3] = pv_int(sod / 3600);
    s->items[4] = pv_int((sod % 3600) / 60);
    s->items[5] = pv_int(sod % 60);
    s->items[6] = pv_int(wday);
    s->items[7] = pv_int(yday);
    s->items[8] = pv_int(0);
    s->length = 9;
    return s;
}

int64_t piton_time_time(void) {
    struct timespec ts;
    ts.tv_sec = 0;
    ts.tv_nsec = 0;
#ifdef _WIN32
    /* 100ns ticks since 1601-01-01 (UTC); 11644473600s to the Unix epoch. */
    FILETIME ft;
    ULARGE_INTEGER u;
    GetSystemTimeAsFileTime(&ft);
    u.LowPart = ft.dwLowDateTime;
    u.HighPart = ft.dwHighDateTime;
    int64_t ticks = (int64_t)u.QuadPart - 116444736000000000LL;
    ts.tv_sec = ticks / 10000000LL;
    ts.tv_nsec = (ticks % 10000000LL) * 100;
#else
    clock_gettime(CLOCK_REALTIME, &ts);
#endif
    return piton_double_bits((double)ts.tv_sec + (double)ts.tv_nsec / 1e9);
}

/* time.localtime(seconds=None) / time.gmtime(seconds=None): UTC on this
 * backend (see the section comment). */
int64_t piton_time_localtime(int64_t value, int64_t kind) {
    int64_t seconds;
    if (!piton_tm_seconds(value, kind, &seconds)) return 0;
    return (int64_t)piton_tm_build(seconds);
}

int64_t piton_time_gmtime(int64_t value, int64_t kind) {
    int64_t seconds;
    if (!piton_tm_seconds(value, kind, &seconds)) return 0;
    return (int64_t)piton_tm_build(seconds);
}

static int64_t piton_tm_item(int64_t v) {
    if (pv_tag(v) == PITON_TAG_INT) return pv_payload_signed(v);
    if (pv_tag(v) == PITON_TAG_BOOL) return pv_payload(v) ? 1 : 0;
    return 0;
}

static int64_t piton_tm_append(char **buf, int64_t *cap, int64_t *len, const char *s, int64_t n) {
    if (*len + n + 1 > *cap) {
        int64_t nc = *cap ? *cap : 64;
        while (nc < *len + n + 1) nc *= 2;
        char *nb = (char *)realloc(*buf, (size_t)nc);
        if (!nb) return 0;
        *buf = nb;
        *cap = nc;
    }
    memcpy(*buf + *len, s, (size_t)n);
    *len += n;
    (*buf)[*len] = '\0';
    return 1;
}

static int64_t piton_tm_append_int(char **buf, int64_t *cap, int64_t *len, int64_t v, int width, int pad_zero) {
    char tmp[24];
    int i = 0, neg = 0;
    int64_t x = v;
    if (x < 0) { neg = 1; x = -x; }
    do { tmp[i++] = (char)('0' + x % 10); x /= 10; } while (x);
    while (i < width - neg) tmp[i++] = (char)(pad_zero ? '0' : ' ');
    if (neg) tmp[i++] = '-';
    /* digits were collected least-significant first: reverse in place */
    for (int a = neg, b = i - 1; a < b; ++a, --b) { char c = tmp[a]; tmp[a] = tmp[b]; tmp[b] = c; }
    if (neg) { if (!piton_tm_append(buf, cap, len, "-", 1)) return 0; return piton_tm_append(buf, cap, len, tmp + 1, i - 1); }
    return piton_tm_append(buf, cap, len, tmp, i);
}

/* strftime subset shared with linux_x86.py: %Y %y %m %d %e %H %M %S %a %A %b
 * %B %j %u %w %U %W %% (anything else is emitted verbatim like CPython). */
int64_t piton_time_strftime(int64_t fmt, int64_t st) {
    const char *f = (const char *)fmt;
    if (!f) {
        piton_raise("TypeError", "strftime() argument 1 must be str");
        return 0;
    }
    PitonCollection *s = NULL;
    if (st) {
        if (pv_tag(st) == PITON_TAG_OBJECT) s = (PitonCollection *)pv_payload(st);
        else s = (PitonCollection *)st;
    }
    if (!s) {
        piton_raise("TypeError", "Tuple or struct_time argument required");
        return 0;
    }
    if ((s->header.sub_tag != SUB_TAG_LIST && s->header.sub_tag != SUB_TAG_TUPLE) || s->length < 9) {
        piton_raise("TypeError", "Tuple or struct_time argument required");
        return 0;
    }
    /* INT/BOOL items decode to their raw value (what piton_time_localtime
     * and the emitter's list literals both store); anything else is 0 like
     * the Linux reader, which casts the slot bits blindly. */
    int64_t Y = piton_tm_item(s->items[0]);
    int64_t mo = piton_tm_item(s->items[1]);
    int64_t d = piton_tm_item(s->items[2]);
    int64_t H = piton_tm_item(s->items[3]);
    int64_t Mi = piton_tm_item(s->items[4]);
    int64_t Se = piton_tm_item(s->items[5]);
    int64_t wday = piton_tm_item(s->items[6]);
    int64_t yday = piton_tm_item(s->items[7]);
    static const char *abbr[7] = {"Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"};
    static const char *full[7] = {"Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"};
    static const char *mon_abbr[13] = {"", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"};
    static const char *mon_full[13] = {"", "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"};
    int64_t w = wday % 7;
    if (w < 0) w += 7;
    char *buf = (char *)malloc(64);
    if (!buf) return 0;
    int64_t cap = 64, len = 0;
    buf[0] = '\0';
    for (const char *p = f; *p; ++p) {
        if (*p != '%') {
            if (!piton_tm_append(&buf, &cap, &len, p, 1)) goto fail;
            continue;
        }
        ++p;
        if (*p == '%') {
            if (!piton_tm_append(&buf, &cap, &len, "%", 1)) goto fail;
            continue;
        }
        if (!*p) break;
        int ok = 1;
        switch (*p) {
            case 'Y': ok = (int)piton_tm_append_int(&buf, &cap, &len, Y, 4, 1); break;
            case 'y': ok = (int)piton_tm_append_int(&buf, &cap, &len, ((Y % 100) + 100) % 100, 2, 1); break;
            case 'm': ok = (int)piton_tm_append_int(&buf, &cap, &len, mo, 2, 1); break;
            case 'd': ok = (int)piton_tm_append_int(&buf, &cap, &len, d, 2, 1); break;
            case 'e': ok = (int)piton_tm_append_int(&buf, &cap, &len, d, 2, 0); break;
            case 'H': ok = (int)piton_tm_append_int(&buf, &cap, &len, H, 2, 1); break;
            case 'M': ok = (int)piton_tm_append_int(&buf, &cap, &len, Mi, 2, 1); break;
            case 'S': ok = (int)piton_tm_append_int(&buf, &cap, &len, Se, 2, 1); break;
            case 'a': ok = (int)piton_tm_append(&buf, &cap, &len, abbr[w], (int64_t)strlen(abbr[w])); break;
            case 'A': ok = (int)piton_tm_append(&buf, &cap, &len, full[w], (int64_t)strlen(full[w])); break;
            case 'b': ok = (mo >= 1 && mo <= 12) ? (int)piton_tm_append(&buf, &cap, &len, mon_abbr[mo], (int64_t)strlen(mon_abbr[mo])) : 0; break;
            case 'B': ok = (mo >= 1 && mo <= 12) ? (int)piton_tm_append(&buf, &cap, &len, mon_full[mo], (int64_t)strlen(mon_full[mo])) : 0; break;
            case 'j': ok = (int)piton_tm_append_int(&buf, &cap, &len, yday, 3, 1); break;
            case 'u': ok = (int)piton_tm_append_int(&buf, &cap, &len, w + 1, 1, 0); break;
            case 'w': ok = (int)piton_tm_append_int(&buf, &cap, &len, (w + 1) % 7, 1, 0); break;
            default: ok = (int)piton_tm_append(&buf, &cap, &len, p, 1); break;
        }
        if (!ok) goto fail;
    }
    return (int64_t)buf;
fail:
    free(buf);
    return 0;
}

/* The Linux emitter owns these stdlib implementations in linux_x86.py.
 * This legacy duplicate expects the emitter's PitonSeq/PitonSlot ABI, which
 * native_runtime.c does not use; keep it disabled until it is ported to the
 * tagged PitonValue API. */
#if 0
/* RANDOM_V1: random module functions (Mersenne Twister MT19937) */

#include <time.h>
#include <locale.h>
#include <limits.h>

/* Mersenne Twister state (mt19937-64 for 64-bit, mt19937 for 32-bit) */
#define MT_N 624
#define MT_M 397
#define MT_MATRIX_A 0x9908b0dfUL
#define MT_UPPER_MASK 0x80000000UL
#define MT_LOWER_MASK 0x7fffffffUL

typedef struct {
    uint32_t mt[MT_N];
    int mti;
    uint64_t seed_state[2];  /* for seed sequence */
    int seed_mti;
} PitonRandomState;

static PitonRandomState piton_random_state = { .mti = MT_N + 1 };

/* Initialize generator with a seed */
static void piton_random_init_genrand(uint32_t s) {
    piton_random_state.mt[0] = s & 0xffffffffUL;
    for (piton_random_state.mti = 1; piton_random_state.mti < MT_N; piton_random_state.mti++) {
        piton_random_state.mt[piton_random_state.mti] = 
            (1812433253UL * (piton_random_state.mt[piton_random_state.mti - 1] ^ (piton_random_state.mt[piton_random_state.mti - 1] >> 30)) + piton_random_state.mti);
        piton_random_state.mt[piton_random_state.mti] &= 0xffffffffUL;
    }
}

/* Initialize by array with seed sequence */
static void piton_random_init_by_array(uint32_t init_key[], int key_length) {
    int i, j, k;
    piton_random_init_genrand(19650218UL);
    i = 1; j = 0;
    k = (MT_N > key_length ? MT_N : key_length);
    for (; k; k--) {
        uint32_t prev = piton_random_state.mt[(piton_random_state.mti - 1) & (MT_N - 1)];
        piton_random_state.mt[piton_random_state.mti] = 
            (piton_random_state.mt[piton_random_state.mti] ^ ((prev ^ (prev >> 30)) * 1664525UL)) + init_key[j] + j;
        piton_random_state.mt[piton_random_state.mti] &= 0xffffffffUL;
        piton_random_state.mti++;
        if (piton_random_state.mti >= MT_N) {
            piton_random_state.mt[0] = piton_random_state.mt[MT_N - 1];
            piton_random_state.mti = 1;
        }
        if (++j >= key_length) j = 0;
    }
    for (k = MT_N - 1; k; k--) {
        uint32_t prev = piton_random_state.mt[(piton_random_state.mti - 1) & (MT_N - 1)];
        piton_random_state.mt[piton_random_state.mti] = 
            (piton_random_state.mt[piton_random_state.mti] ^ ((prev ^ (prev >> 30)) * 1566083941UL)) - piton_random_state.mti;
        piton_random_state.mt[piton_random_state.mti] &= 0xffffffffUL;
        piton_random_state.mti++;
        if (piton_random_state.mti >= MT_N) {
            piton_random_state.mt[0] = piton_random_state.mt[MT_N - 1];
            piton_random_state.mti = 1;
        }
    }
    piton_random_state.mt[0] = 0x80000000UL; /* MSB is 1; assuring non-zero initial array */
}

/* Initialize with system time if no seed provided */
static void piton_random_default_seed(void) {
    uint32_t seed = (uint32_t)(time(NULL) ^ (uintptr_t)&piton_random_state);
    piton_random_init_genrand(seed);
}

/* Generate 32-bit random number */
static uint32_t piton_random_genrand_int32(void) {
    uint32_t y;
    static const uint32_t mag01[2] = { 0x0UL, MT_MATRIX_A };
    
    if (piton_random_state.mti >= MT_N) {
        int kk;
        if (piton_random_state.mti == MT_N + 1)
            piton_random_init_genrand(5489UL);
        for (int kk = 0; kk < MT_N - MT_M; kk++) {
            uint32_t y = (piton_random_state.mt[kk] & MT_UPPER_MASK) | (piton_random_state.mt[kk + 1] & MT_LOWER_MASK);
            piton_random_state.mt[kk] = piton_random_state.mt[kk + MT_M] ^ (y >> 1) ^ mag01[y & 0x1UL];
        }
        for (; kk < MT_N - 1; kk++) {
            uint32_t y = (piton_random_state.mt[kk] & MT_UPPER_MASK) | (piton_random_state.mt[kk + 1] & MT_LOWER_MASK);
            piton_random_state.mt[kk] = piton_random_state.mt[kk + MT_M] ^ (y >> 1) ^ mag01[y & 0x1UL];
        }
        uint32_t y = (piton_random_state.mt[MT_N - 1] & MT_UPPER_MASK) | (piton_random_state.mt[0] & MT_LOWER_MASK);
        piton_random_state.mt[MT_N - 1] = piton_random_state.mt[MT_M - 1] ^ (y >> 1) ^ mag01[y & 0x1UL];
        piton_random_state.mti = 0;
    }
    y = piton_random_state.mt[piton_random_state.mti++];
    
    /* Tempering */
    y ^= (y >> 11);
    y ^= (y << 7) & 0x9d2c5680UL;
    y ^= (y << 15) & 0xefc60000UL;
    y ^= (y >> 18);
    
    return y;
}

/* Generate 53-bit random double in [0, 1) */
static double piton_random_genrand_real(void) {
    uint32_t a = piton_random_genrand_int32() >> 5;
    uint32_t b = piton_random_genrand_int32() >> 6;
    return (a * 67108864.0 + b) * (1.0 / 9007199254740992.0);
}

/* Public API: random.random() */
int64_t piton_builtin_random_random(long a, long b, long c, long d) {
    (void)a; (void)b; (void)c; (void)d;
    double val = piton_random_genrand_real();
    return piton_double_bits(val);
}

/* randint(a, b) - returns random integer in [a, b] */
int64_t piton_builtin_random_randint(long a, long b, long c, long d) {
    (void)c; (void)d;
    int64_t ai = a;
    int64_t bi = b;
    if (ai > bi) {
        int64_t tmp = ai; ai = bi; bi = ai;
    }
    uint32_t r = piton_random_genrand_int32();
    int64_t range = bi - ai + 1;
    int64_t result = ai + (int64_t)((uint64_t)r % (uint64_t)range);
    return result;
}

/* choice(seq) - returns random element from sequence */
int64_t piton_builtin_random_choice(long seq, long b, long c, long d) {
    (void)b; (void)c; (void)d;
    if (!seq) { piton_raise("TypeError", "choice() arg must be a sequence"); return 0; }
    
    /* Get sequence length and items */
    if (!piton_maybe_ptr(seq)) { piton_raise("TypeError", "choice() arg must be a sequence"); return 0; }
    long *p = (long*)seq;
    int64_t kind = p[1];
    int64_t len = 0;
    
    if (kind == PK_LIST || kind == PK_TUPLE) {
        PitonSeq *s = (PitonSeq*)seq;
        len = s->length;
        if (len == 0) { piton_raise("IndexError", "Cannot choose from empty sequence"); return 0; }
        uint32_t r = piton_random_genrand_int32();
        int64_t idx = (int64_t)((uint64_t)r % (uint64_t)len);
        return s->items[idx].bits;
    } else if (kind == PK_STR) {
        const char *s = (const char*)seq;
        len = strlen(s);
        if (len == 0) { piton_raise("IndexError", "Cannot choose from empty sequence"); return 0; }
        uint32_t r = piton_random_genrand_int32();
        int64_t idx = (int64_t)((uint64_t)r % (uint64_t)len);
        char *p = malloc(2);
        p[0] = s[idx]; p[1] = 0;
        return (int64_t)p;
    }
    piton_raise("TypeError", "choice() arg must be a sequence");
    return 0;
}

/* randrange(a, b, c) - random integer from range(a, b, c) */
int64_t piton_builtin_random_randrange(long a, long b, long c, long d) {
    (void)d;
    int64_t start = 0;
    int64_t stop = a;
    int64_t step = 1;
    
    if (b != 0) {
        start = a;
        stop = b;
        if (c != 0) step = c;
    }
    
    if (step == 0) {
        piton_raise("ValueError", "randrange() arg 3 must not be zero");
        return 0;
    }
    
    int64_t len = 0;
    if (step > 0) {
        if (stop > start) len = (stop - start + step - 1) / step;
    } else {
        if (stop < start) len = (start - stop + (-step) - 1) / (-step);
    }
    
    if (len <= 0) {
        piton_raise("ValueError", "empty range for randrange()");
        return 0;
    }
    
    uint32_t r = piton_random_genrand_int32();
    int64_t idx = (int64_t)((uint64_t)r % (uint64_t)len);
    return start + idx * step;
}

/* getrandbits(k) - returns int with k random bits */
int64_t piton_builtin_random_getrandbits(long k, long b, long c, long d) {
    (void)b; (void)c; (void)d;
    int64_t kbits = k;
    if (kbits < 0) { piton_raise("ValueError", "number of bits must be non-negative"); return 0; }
    if (kbits == 0) return 0;
    if (kbits > 63) { piton_raise("ValueError", "number of bits too large"); return 0; }
    
    uint64_t result = 0;
    int remaining = kbits;
    while (remaining > 0) {
        uint32_t chunk = piton_random_genrand_int32();
        int take = remaining > 32 ? 32 : remaining;
        result |= ((uint64_t)chunk & ((1ULL << take) - 1)) << (kbits - remaining);
        remaining -= take;
    }
    return (int64_t)result;
}

/* seed(a=None, version=2) */
int64_t piton_builtin_random_seed(long a, long b, long c, long d) {
    (void)c; (void)d;
    
    if (a == 0 || a == 0LL) {  /* None or 0 */
        piton_random_default_seed();
    } else if (piton_is_double_bits(a)) {
        /* Float seed - use bits */
        uint64_t bits = *((uint64_t*)&a);
        uint32_t seed[2] = { (uint32_t)(bits & 0xffffffff), (uint32_t)(bits >> 32) };
        piton_random_init_by_array(seed, 2);
    } else {
        int64_t seed = a;
        piton_random_init_genrand((uint32_t)seed);
    }
    return 0;
}

/* shuffle(x) - shuffle sequence x in place */
int64_t piton_builtin_random_shuffle(long seq, long b, long c, long d) {
    (void)b; (void)c; (void)d;
    
    if (!seq) { piton_raise("TypeError", "shuffle() arg must be a sequence"); return 0; }
    if (!piton_maybe_ptr(seq)) { piton_raise("TypeError", "shuffle() arg must be a sequence"); return 0; }
    
    long *p = (long*)seq;
    int64_t kind = p[1];
    
    if (kind != PK_LIST) {
        piton_raise("TypeError", "shuffle() arg must be a list");
        return 0;
    }
    
    PitonSeq *s = (PitonSeq*)seq;
    int64_t len = s->length;
    
    for (int64_t i = len - 1; i > 0; i--) {
        uint32_t r = piton_random_genrand_int32();
        int64_t j = (int64_t)((uint64_t)r % (uint64_t)(i + 1));
        PitonSlot tmp = s->items[i];
        s->items[i] = s->items[j];
        s->items[j] = tmp;
    }
    return 0;
}

/* gauss(mu, sigma) - Gaussian distribution */
int64_t piton_builtin_random_gauss(long mu, long sigma, long c, long d) {
    (void)c; (void)d;
    double mu_d = piton_bits_double(mu);
    double sigma_d = piton_bits_double(sigma);
    
    if (sigma_d <= 0.0) {
        piton_raise("ValueError", "sigma must be positive");
        return 0;
    }
    
    /* Box-Muller transform */
    static int have_spare = 0;
    static double spare;
    
    double u, v, s, mul;
    do {
        double u1 = piton_random_genrand_real();
        double u2 = piton_random_genrand_real();
        u = 2.0 * u1 - 1.0;
        v = 2.0 * u2 - 1.0;
        s = u * u + v * v;
    } while (s >= 1.0 || s == 0.0);
    
    mul = sqrt(-2.0 * log(s) / s);
    spare = v * mul;
    have_spare = 1;
    double z = u * mul;
    
    double result = mu_d + z * sigma_d;
    return piton_double_bits(result);
}

/* ========================================================================
 * TIME_V1: time module functions
 * ======================================================================== */

/* time.time() - returns current time as float seconds since epoch */
int64_t piton_builtin_time_time(long a, long b, long c, long d) {
    (void)a; (void)b; (void)c; (void)d;
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    double result = ts.tv_sec + ts.tv_nsec * 1e-9;
    return piton_double_bits(result);
}

/* Create a struct_time object with the given time components */
static int64_t piton_time_make_struct_time(int year, int month, int day,
                                           int hour, int min, int sec,
                                           int wday, int yday, int isdst) {
    void *obj = piton_object_new_with_parent("struct_time", NULL);
    if (!obj) return 0;
    
    piton_object_set(obj, "tm_year", year);
    piton_object_set(obj, "tm_mon", month);
    piton_object_set(obj, "tm_mday", day);
    piton_object_set(obj, "tm_hour", hour);
    piton_object_set(obj, "tm_min", min);
    piton_object_set(obj, "tm_sec", sec);
    piton_object_set(obj, "tm_wday", wday);
    piton_object_set(obj, "tm_yday", yday);
    piton_object_set(obj, "tm_isdst", isdst);
    piton_object_set(obj, "tm_zone", (int64_t)piton_str_box("UTC"));
    piton_object_set(obj, "tm_gmtoff", 0);
    
    return pv_encode(PITON_TAG_OBJECT, (int64_t)obj);
}

/* time.localtime(seconds=None) - convert timestamp to local time struct_time */
int64_t piton_builtin_time_localtime(long a, long b, long c, long d) {
    (void)b; (void)c; (void)d;
    time_t timer;
    
    if (a == 0 || a == 0LL) {  /* None or 0 */
        timer = time(NULL);
    } else if (piton_is_double_bits(a)) {
        timer = (time_t)piton_bits_double(a);
    } else {
        timer = (time_t)a;
    }
    
    struct tm *tm = localtime(&timer);
    if (!tm) {
        piton_raise("OverflowError", "timestamp out of range for platform time_t");
        return 0;
    }
    
    return piton_time_make_struct_time(
        tm->tm_year + 1900, tm->tm_mon + 1, tm->tm_mday,
        tm->tm_hour, tm->tm_min, tm->tm_sec,
        tm->tm_wday, tm->tm_yday + 1, tm->tm_isdst
    );
}

/* time.gmtime(seconds=None) - convert timestamp to UTC struct_time */
int64_t piton_builtin_time_gmtime(long a, long b, long c, long d) {
    (void)b; (void)c; (void)d;
    time_t timer;
    
    if (a == 0 || a == 0LL) {  /* None or 0 */
        timer = time(NULL);
    } else if (piton_is_double_bits(a)) {
        timer = (time_t)piton_bits_double(a);
    } else {
        timer = (time_t)a;
    }
    
    struct tm *tm = gmtime(&timer);
    if (!tm) {
        piton_raise("OverflowError", "timestamp out of range for platform time_t");
        return 0;
    }
    
    return piton_time_make_struct_time(
        tm->tm_year + 1900, tm->tm_mon + 1, tm->tm_mday,
        tm->tm_hour, tm->tm_min, tm->tm_sec,
        tm->tm_wday, tm->tm_yday + 1, 0  /* isdst = 0 for UTC */
    );
}

/* time.strftime(format, t=None) - format time according to format string */
int64_t piton_builtin_time_strftime(long fmt, long t, long c, long d) {
    (void)c; (void)d;
    
    if (!fmt || !piton_is_str(fmt)) {
        piton_raise("TypeError", "strftime() argument 1 must be str, not NoneType");
        return 0;
    }
    
    const char *format = (const char*)fmt;
    struct tm tm_buf;
    struct tm *tm_ptr = &tm_buf;
    time_t timer;
    
    if (t == 0 || t == 0LL) {  /* None or 0 */
        timer = time(NULL);
        struct tm *local = localtime(&timer);
        if (local) tm_buf = *local;
    } else if (piton_is_str(t)) {
        /* In Python, strftime can take a struct_time or tuple. We only support struct_time object. */
        piton_raise("TypeError", "strftime() argument 2 must be struct_time or tuple, not str");
        return 0;
    } else {
        /* Assume it's a struct_time object */
        void *obj = (void*)piton_payload(t);
        if (!piton_object_class_name(obj) || strcmp(piton_object_class_name(obj), "struct_time") != 0) {
            piton_raise("TypeError", "strftime() argument 2 must be struct_time or tuple");
            return 0;
        }
        /* Extract fields from struct_time object */
        tm_buf.tm_year = (int)piton_payload(piton_object_get(obj, "tm_year"));
        tm_buf.tm_mon = (int)piton_payload(piton_object_get(obj, "tm_mon")) - 1;
        tm_buf.tm_mday = (int)piton_payload(piton_object_get(obj, "tm_mday"));
        tm_buf.tm_hour = (int)piton_payload(piton_object_get(obj, "tm_hour"));
        tm_buf.tm_min = (int)piton_payload(piton_object_get(obj, "tm_min"));
        tm_buf.tm_sec = (int)piton_payload(piton_object_get(obj, "tm_sec"));
        tm_buf.tm_wday = (int)piton_payload(piton_object_get(obj, "tm_wday"));
        tm_buf.tm_yday = (int)piton_payload(piton_object_get(obj, "tm_yday")) - 1;
        tm_buf.tm_isdst = (int)piton_payload(piton_object_get(obj, "tm_isdst"));
    }
    
    char buf[256];
    size_t len = strftime(buf, sizeof(buf), format, tm_ptr);
    if (len == 0) {
        piton_raise("ValueError", "strftime format error");
        return 0;
    }
    
    return (int64_t)piton_str_box(buf);
}

/* ========================================================================
 * LOCALE_V1: locale module functions
 * ======================================================================== */

/* locale.localeconv() - return locale conventions as dict */
int64_t piton_builtin_locale_localeconv(long a, long b, long c, long d) {
    (void)a; (void)b; (void)c; (void)d;
    
    struct lconv *lc = localeconv();
    if (!lc) {
        piton_raise("Error", "localeconv failed");
        return 0;
    }
    
    void *dict = piton_dict_new(0);
    if (!dict) return 0;
    
    #define SET_STR(key, val) do { \
        if (val && *val) { \
            piton_dict_put_tagged(dict, piton_box_str_tagged(key), pv_encode(PITON_TAG_OBJECT, (int64_t)piton_str_box(val))); \
        } else { \
            piton_dict_put_tagged(dict, piton_box_str_tagged(key), pv_encode(PITON_TAG_OBJECT, (int64_t)piton_str_box(""))); \
        } \
    } while(0)
    
    #define SET_INT(key, val) do { \
        piton_dict_put_tagged(dict, piton_box_str_tagged(key), pv_int(val)); \
    } while(0)
    
    SET_STR("decimal_point", lc->decimal_point);
    SET_STR("thousands_sep", lc->thousands_sep);
    SET_STR("int_curr_symbol", lc->int_curr_symbol);
    SET_STR("currency_symbol", lc->currency_symbol);
    SET_STR("mon_decimal_point", lc->mon_decimal_point);
    SET_STR("mon_thousands_sep", lc->mon_thousands_sep);
    SET_STR("positive_sign", lc->positive_sign);
    SET_STR("negative_sign", lc->negative_sign);
    
    SET_INT("frac_digits", lc->frac_digits);
    SET_INT("int_frac_digits", lc->int_frac_digits);
    SET_INT("p_cs_precedes", lc->p_cs_precedes);
    SET_INT("p_sep_by_space", lc->p_sep_by_space);
    SET_INT("n_cs_precedes", lc->n_cs_precedes);
    SET_INT("n_sep_by_space", lc->n_sep_by_space);
    SET_INT("p_sign_posn", lc->p_sign_posn);
    SET_INT("n_sign_posn", lc->n_sign_posn);
    
    /* grouping and mon_grouping are char* arrays - convert to list of ints */
    void *grouping_list = piton_collection_new(1, 0);  /* kind=1 for list */
    if (lc->grouping) {
        for (int i = 0; lc->grouping[i] && lc->grouping[i] != CHAR_MAX; i++) {
            piton_list_append_tagged(grouping_list, pv_encode(PITON_TAG_INT, lc->grouping[i]));
        }
    }
    piton_dict_put_tagged(dict, piton_box_str_tagged("grouping"), pv_encode(PITON_TAG_OBJECT, (int64_t)grouping_list));
    
    void *mon_grouping_list = piton_collection_new(1, 0);
    if (lc->mon_grouping) {
        for (int i = 0; lc->mon_grouping[i] && lc->mon_grouping[i] != CHAR_MAX; i++) {
            piton_list_append_tagged(mon_grouping_list, pv_encode(PITON_TAG_INT, lc->mon_grouping[i]));
        }
    }
    piton_dict_put_tagged(dict, piton_box_str_tagged("mon_grouping"), pv_encode(PITON_TAG_OBJECT, (int64_t)mon_grouping_list));
    
    #undef SET_STR
    #undef SET_INT
    
    return pv_encode(PITON_TAG_OBJECT, (int64_t)dict);
}

/* locale.format_string(format, val, grouping=False) */
int64_t piton_builtin_locale_format_string(long fmt, long val, long grouping, long d) {
    (void)d;
    
    if (!fmt || !piton_is_str(fmt)) {
        piton_raise("TypeError", "format_string() argument 1 must be str");
        return 0;
    }
    
    const char *format = (const char*)fmt;
    struct lconv *lc = localeconv();
    int do_grouping = grouping ? 1 : 0;
    
    char buf[256];
    
    if (piton_is_int(val)) {
        int64_t ival = piton_payload_signed(val);
        if (do_grouping && lc->thousands_sep && *lc->thousands_sep && lc->grouping) {
            /* Simple grouping implementation for %d */
            char *p = buf + sizeof(buf) - 1;
            *p = '\0';
            int64_t n = ival < 0 ? -ival : ival;
            int group_idx = 0;
            int digits_in_group = 0;
            int first = 1;
            
            do {
                if (!first && digits_in_group == (unsigned char)lc->grouping[group_idx]) {
                    const char *sep = lc->thousands_sep;
                    int sep_len = strlen(sep);
                    p -= sep_len;
                    memcpy(p, sep, sep_len);
                    group_idx = lc->grouping[group_idx + 1] ? group_idx + 1 : group_idx;
                    digits_in_group = 0;
                }
                *--p = '0' + (n % 10);
                n /= 10;
                digits_in_group++;
                first = 0;
            } while (n > 0);
            
            if (ival < 0) *--p = '-';
            return (int64_t)piton_str_box(p);
        } else {
            snprintf(buf, sizeof(buf), format, ival);
            return (int64_t)piton_str_box(buf);
        }
    } else if (piton_is_double_bits(val)) {
        double dval = piton_bits_double(val);
        if (do_grouping && lc->thousands_sep && *lc->thousands_sep && lc->grouping) {
            /* For float with grouping - complex, skip for now */
            snprintf(buf, sizeof(buf), format, dval);
            return (int64_t)piton_str_box(buf);
        } else {
            snprintf(buf, sizeof(buf), format, dval);
            return (int64_t)piton_str_box(buf);
        }
    } else {
        piton_raise("TypeError", "format_string() argument 2 must be int or float");
        return 0;
    }
}

#endif  /* disabled legacy helpers */
