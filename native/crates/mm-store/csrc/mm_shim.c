/*
** The pieces of sqlite-vec and FTS5 that the native scans share with the SQL path.
**
** This file is compiled with floating-point contraction off. Where the reference builds fuse a
** multiply and an add, it is written as fma(), so results do not depend on this compiler.
*/
#include <math.h>
#include <string.h>

/* The one change made to sqlite-vec.c: vec0 takes its float L2 distance from this file. */
#define MM_REFERENCE_L2
#include "sqlite-vec.c"

/* The part of the scalar loop that the arm64 compilers vectorized, and so did not fuse. */
#if defined(__aarch64__)
#define MM_UNFUSED(n) ((n) & ~(size_t)3)
#define MM_TAIL_ADD(acc, t) fmaf(t, t, acc)
#else
#define MM_UNFUSED(n) (n)
#define MM_TAIL_ADD(acc, t) ((acc) + (t) * (t))
#endif

static f32 l2_from(f32 acc, const f32 *a, const f32 *b, size_t i, size_t n) {
  for (; i < n; i++) {
    f32 t = a[i] - b[i];
    acc = MM_TAIL_ADD(acc, t);
  }
  return acc;
}

static f32 l2_scalar(const f32 *a, const f32 *b, size_t n) {
  f32 acc = 0;
  size_t main = MM_UNFUSED(n);
  for (size_t i = 0; i < main; i++) {
    f32 t = a[i] - b[i];
    acc += t * t;
  }
  return sqrtf(l2_from(acc, a, b, main, n));
}

/* `distance_l2_sqr_float` of the wheel for this target. */
static f32 mm_reference_l2(const f32 *a, const f32 *b, size_t n) {
#ifdef SQLITE_VEC_ENABLE_NEON
  if (n > 16) {
    float32x4_t sum[4] = {vdupq_n_f32(0), vdupq_n_f32(0), vdupq_n_f32(0), vdupq_n_f32(0)};
    size_t main = n & ~(size_t)15;
    for (size_t i = 0; i < main; i += 16) {
      for (int j = 0; j < 4; j++) {
        float32x4_t t = vsubq_f32(vld1q_f32(a + i + 4 * j), vld1q_f32(b + i + 4 * j));
        sum[j] = vfmaq_f32(sum[j], t, t);
      }
    }
    f32 acc = vaddvq_f32(vaddq_f32(vaddq_f32(sum[0], sum[1]), vaddq_f32(sum[2], sum[3])));
    return sqrtf(l2_from(acc, a, b, main, n));
  }
#endif
#ifdef SQLITE_VEC_ENABLE_AVX
  if (n % 16 == 0) return l2_sqr_float_avx(a, b, &n);
#endif
  return l2_scalar(a, b, n);
}

int mm_vec_register(sqlite3 *db) { return sqlite3_vec_init(db, 0, 0); }

const char *mm_vec_build(void) { return SQLITE_VEC_DEBUG_STRING; }

#if !defined(SQLITE_VEC_ENABLE_NEON) && !defined(SQLITE_VEC_ENABLE_AVX)
#define MM_LANES 8
/*
** `l2_scalar` for MM_LANES rows at once. Each lane performs the additions of one row in that
** row's own order, so the result of every row is the scalar function's.
*/
static void l2_lanes(const f32 *base, const f32 *q, size_t dim, f32 *out) {
  f32 acc[MM_LANES] = {0};
  size_t main = MM_UNFUSED(dim);
  for (size_t i = 0; i < main; i++) {
    for (int r = 0; r < MM_LANES; r++) {
      f32 t = base[r * dim + i] - q[i];
      acc[r] += t * t;
    }
  }
  for (int r = 0; r < MM_LANES; r++) {
    out[r] = sqrtf(l2_from(acc[r], base + r * dim, q, main, dim));
  }
}
#endif

/* Distances of the first `n` rows of one vec0 chunk. */
void mm_l2_chunk(const float *base, const float *q, size_t dim, int n, float *out) {
  int i = 0;
#ifdef MM_LANES
  for (; i + MM_LANES <= n; i += MM_LANES) {
    l2_lanes(base + (size_t)i * dim, q, dim, out + i);
  }
#endif
  for (; i < n; i++) {
    out[i] = mm_reference_l2(base + (size_t)i * dim, q, dim);
  }
}

/* The scalar form, for a test that the lanes agree with it. */
float mm_l2_scalar(const float *a, const float *b, size_t dim) { return l2_scalar(a, b, dim); }

static fts5_api *fts5_api_of(sqlite3 *db) {
  fts5_api *api = 0;
  sqlite3_stmt *stmt = 0;
  if (sqlite3_prepare_v2(db, "SELECT fts5(?1)", -1, &stmt, 0) == SQLITE_OK) {
    sqlite3_bind_pointer(stmt, 1, (void *)&api, "fts5_api_ptr", 0);
    sqlite3_step(stmt);
  }
  sqlite3_finalize(stmt);
  return api;
}

/* mm_hits(tbl): instances of the query's phrases in the current row, as bm25() counts them. */
static void mm_hits(const Fts5ExtensionApi *api, Fts5Context *fts, sqlite3_context *ctx, int argc,
                    sqlite3_value **argv) {
  int n = 0;
  int rc = api->xInstCount(fts, &n);
  if (rc == SQLITE_OK) {
    sqlite3_result_int(ctx, n);
  } else {
    sqlite3_result_error_code(ctx, rc);
  }
}

typedef struct {
  int count;
  char *first;
  int cap;
  int len;
} Tokens;

static int take_token(void *ctx, int flags, const char *token, int n, int start, int end) {
  Tokens *t = (Tokens *)ctx;
  (void)start;
  (void)end;
  if (flags & FTS5_TOKEN_COLOCATED) return SQLITE_OK;
  if (t->count++ == 0) {
    if (n > t->cap) return SQLITE_TOOBIG;
    memcpy(t->first, token, n);
    t->len = n;
  }
  return SQLITE_OK;
}

/*
** How many tokens unicode61 makes of `text`, or -1. A phrase of none is dropped from an FTS5
** query. The first token is written to `first`, which holds `cap` bytes, and its size to `len`.
*/
int mm_fts_tokens(sqlite3 *db, const char *text, int n, char *first, int cap, int *len) {
  fts5_api *api = fts5_api_of(db);
  fts5_tokenizer tok;
  void *user = 0;
  Fts5Tokenizer *inst = 0;
  Tokens t = {0, first, cap, 0};
  if (!api || api->xFindTokenizer(api, "unicode61", &user, &tok) != SQLITE_OK) return -1;
  if (tok.xCreate(user, 0, 0, &inst) != SQLITE_OK) return -1;
  int rc = tok.xTokenize(inst, &t, FTS5_TOKENIZE_QUERY, text, n, take_token);
  tok.xDelete(inst);
  *len = t.len;
  return rc == SQLITE_OK ? t.count : -1;
}

/* The IDF of a phrase as fts5Bm25GetData() computes it. */
double mm_bm25_idf(sqlite3_int64 nRow, sqlite3_int64 nHit) {
  double idf = log((nRow - nHit + 0.5) / (nHit + 0.5));
  if (idf <= 0.0) idf = 1e-6;
  return idf;
}

/*
** The rank of one row as fts5Bm25Function() computes it, with the fusing of the reference builds
** written out. On x86-64 there is none. On arm64 the divisor is fused, and the sum is fused
** except for as many whole groups of phrases as the compiler vectorized. That group differs
** between builds of Python, whose own scores then differ in the last bit: it is none in uv's
** macOS builds up to 3.14.7 (Clang 20), 4 in its Linux 3.13.18 (Clang 23) and 8 in Apple's SQLite.
*/
#if defined(__aarch64__)
#define MM_MULADD(a, b, c) fma(a, b, c)
#if defined(__APPLE__)
#define MM_BM25_UNFUSED(n) 0
#else
#define MM_BM25_UNFUSED(n) ((n) / 4 * 4)
#endif
#else
#define MM_MULADD(a, b, c) ((a) * (b) + (c))
#define MM_BM25_UNFUSED(n) (n)
#endif
double mm_bm25_rank(int nPhrase, const double *aIDF, const double *aFreq, double D, double avgdl) {
  const double k1 = 1.2;
  const double b = 0.75;
  double score = 0.0;
  double norm = b * D;
  norm = norm / avgdl;
  norm = (1 - b) + norm;
  for (int i = 0; i < nPhrase; i++) {
    double top = aFreq[i] * (k1 + 1.0);
    double bottom = MM_MULADD(k1, norm, aFreq[i]);
    double part = top / bottom;
    if (i < MM_BM25_UNFUSED(nPhrase)) {
      double share = aIDF[i] * part;
      score = score + share;
    } else {
      score = MM_MULADD(aIDF[i], part, score);
    }
  }
  return -1.0 * score;
}

typedef struct {
  int nPhrase;
  double avgdl;
  double *aIDF;
  double *aFreq;
} Bm25;

static int count_row(const Fts5ExtensionApi *api, Fts5Context *fts, void *n) {
  (void)api;
  (void)fts;
  *(sqlite3_int64 *)n += 1;
  return SQLITE_OK;
}

/* fts5Bm25GetData(): the query's IDFs and the average length, once per statement. */
static int bm25_data(const Fts5ExtensionApi *api, Fts5Context *fts, Bm25 **out) {
  Bm25 *p = (Bm25 *)api->xGetAuxdata(fts, 0);
  if (!p) {
    int nPhrase = api->xPhraseCount(fts);
    sqlite3_int64 nRow = 0, nToken = 0;
    p = sqlite3_malloc64(sizeof(Bm25) + 2 * sizeof(double) * (sqlite3_uint64)nPhrase);
    if (!p) return SQLITE_NOMEM;
    p->nPhrase = nPhrase;
    p->aIDF = (double *)&p[1];
    p->aFreq = &p->aIDF[nPhrase];
    int rc = api->xRowCount(fts, &nRow);
    if (rc == SQLITE_OK) rc = api->xColumnTotalSize(fts, -1, &nToken);
    if (rc == SQLITE_OK) p->avgdl = (double)nToken / (double)nRow;
    for (int i = 0; rc == SQLITE_OK && i < nPhrase; i++) {
      sqlite3_int64 nHit = 0;
      rc = api->xQueryPhrase(fts, i, &nHit, count_row);
      if (rc == SQLITE_OK) p->aIDF[i] = mm_bm25_idf(nRow, nHit);
    }
    if (rc != SQLITE_OK) {
      sqlite3_free(p);
      return rc;
    }
    rc = api->xSetAuxdata(fts, p, sqlite3_free);
    if (rc != SQLITE_OK) return rc;
  }
  *out = p;
  return SQLITE_OK;
}

/* mm_bm25(tbl): bm25() without column weights, on every compiler alike. */
static void mm_bm25(const Fts5ExtensionApi *api, Fts5Context *fts, sqlite3_context *ctx, int argc,
                    sqlite3_value **argv) {
  Bm25 *p = 0;
  int nInst = 0, nTok = 0;
  (void)argc;
  (void)argv;
  int rc = bm25_data(api, fts, &p);
  if (rc == SQLITE_OK) rc = api->xInstCount(fts, &nInst);
  if (rc == SQLITE_OK) memset(p->aFreq, 0, sizeof(double) * p->nPhrase);
  for (int i = 0; rc == SQLITE_OK && i < nInst; i++) {
    int phrase, column, offset;
    rc = api->xInst(fts, i, &phrase, &column, &offset);
    if (rc == SQLITE_OK) p->aFreq[phrase] += 1.0;
  }
  if (rc == SQLITE_OK) rc = api->xColumnSize(fts, -1, &nTok);
  if (rc == SQLITE_OK) {
    sqlite3_result_double(ctx, mm_bm25_rank(p->nPhrase, p->aIDF, p->aFreq, nTok, p->avgdl));
  } else {
    sqlite3_result_error_code(ctx, rc);
  }
}

int mm_fts_register(sqlite3 *db) {
  fts5_api *api = fts5_api_of(db);
  if (!api) {
    /* Asking reads the schema, so an unreadable file shows here first. */
    int rc = sqlite3_extended_errcode(db);
    return rc == SQLITE_OK ? SQLITE_ERROR : rc;
  }
  int rc = api->xCreateFunction(api, "mm_hits", 0, mm_hits, 0);
  if (rc == SQLITE_OK) rc = api->xCreateFunction(api, "mm_bm25", 0, mm_bm25, 0);
  return rc;
}
