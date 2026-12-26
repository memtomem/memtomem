/* What exp.c and log.c, unchanged files of musl 1.2.5, need from musl's own libm.h. */
#ifndef MM_LIBM_H
#define MM_LIBM_H
#include <float.h>
#include <math.h>
#include <stdint.h>
#include <string.h>

#define hidden
#define WANT_ROUNDING 1
#define predict_false(x) __builtin_expect(x, 0)
#define eval_as_double(x) (x)

static inline uint64_t asuint64(double f) {
  uint64_t i;
  memcpy(&i, &f, sizeof i);
  return i;
}
static inline double asdouble(uint64_t i) {
  double f;
  memcpy(&f, &i, sizeof f);
  return f;
}
static inline double fp_barrier(double x) {
  volatile double y = x;
  return y;
}
static inline void fp_force_eval(double x) {
  volatile double y = x;
  (void)y;
}

/* glibc rounds with these instructions on arm64 and with the shift constant elsewhere. */
#if defined(__aarch64__)
#define TOINT_INTRINSICS 1
static inline double roundtoint(double x) { return __builtin_round(x); }
static inline uint64_t converttoint(double x) { return (uint64_t)__builtin_lround(x); }
#else
#define TOINT_INTRINSICS 0
#endif

static inline double __math_uflow(uint32_t sign) {
  double y = fp_barrier(0x1p-767);
  return (sign ? -y : y) * y;
}
static inline double __math_oflow(uint32_t sign) {
  double y = fp_barrier(0x1p769);
  return (sign ? -y : y) * y;
}
static inline double __math_divzero(uint32_t sign) { return fp_barrier(sign ? -1.0 : 1.0) / 0.0; }
static inline double __math_invalid(double x) {
  double y = (x - x) / (x - x);
  return isnan(x) ? y : fp_barrier(y);
}
#endif
