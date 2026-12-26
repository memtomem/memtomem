/*
** exp, log and log1p with the results of glibc 2.28 and later, for a program linked with musl.
**
** A score carries every bit of these, and Python on Linux runs with glibc. musl has the same exp
** and log, from Arm's optimized routines, but compiles them differently: glibc rounds with an
** instruction on arm64, and on x86-64 picks a build with fused multiply-adds when the processor
** has them. log1p sums its polynomial in another order. The definitions here come before those of
** libc.a when the program is linked.
**
** build.rs compiles this file once, and on x86-64 again with MM_FMA and the instructions enabled.
*/
#if defined(MM_FMA)
#define NAME(f) mm_##f##_fma
#elif defined(__x86_64__)
#define NAME(f) mm_##f##_base
#else
#define NAME(f) f
#endif

#include "libm/libm.h"

#define exp NAME(exp)
#define log NAME(log)
#define log1p NAME(log1p)
#define __exp_data NAME(exp_data)
#define __log_data NAME(log_data)
double exp(double);
double log(double);
double log1p(double);

#include "libm/exp_data.c"
#undef N
#include "libm/exp.c"
#undef N
#undef T
#include "libm/log_data.c"
#undef N
#include "libm/log.c"

/*
 * log1p, after FreeBSD's s_log1p.c:
 * ====================================================
 * Copyright (C) 1993 by Sun Microsystems, Inc. All rights reserved.
 *
 * Developed at SunPro, a Sun Microsystems, Inc. business.
 * Permission to use, copy, modify, and distribute this
 * software is freely granted, provided that this notice
 * is preserved.
 * ====================================================
 */
static uint32_t high(double x) { return (uint32_t)(asuint64(x) >> 32); }

static double with_high(double x, uint32_t hi) {
  return asdouble((uint64_t)hi << 32 | (asuint64(x) & 0xffffffffu));
}

double log1p(double x) {
  static const double ln2_hi = 6.93147180369123816490e-01, ln2_lo = 1.90821492927058770002e-10;
  static const double Lg1 = 6.666666666666735130e-01, Lg2 = 3.999999999940941908e-01,
                      Lg3 = 2.857142874366239149e-01, Lg4 = 2.222219843214978396e-01,
                      Lg5 = 1.818357216161805012e-01, Lg6 = 1.531383769920937332e-01,
                      Lg7 = 1.479819860511658591e-01;
  int32_t hx = (int32_t)high(x), ax = hx & 0x7fffffff, k = 1;
  uint32_t hu = 1;
  double f = 0, c = 0;

  if (hx < 0x3fda827a) { /* x < sqrt(2) - 1 */
    if (ax >= 0x3ff00000) return x == -1.0 ? __math_divzero(1) : __math_invalid(x);
    if (ax < 0x3c900000) return x;
    if (ax < 0x3e200000) return x - x * x * 0.5;
    if (hx > 0 || hx <= (int32_t)0xbfd2bec3) {
      k = 0;
      f = x;
    }
  } else if (hx >= 0x7ff00000) {
    return x + x;
  }
  if (k != 0) {
    double u = x;
    if (hx < 0x43400000) {
      u = 1.0 + x;
      k = (int32_t)(high(u) >> 20) - 1023;
      c = k > 0 ? 1.0 - (u - x) : x - (u - 1.0);
      c /= u;
    } else {
      k = (int32_t)(high(u) >> 20) - 1023;
    }
    hu = high(u) & 0x000fffff;
    if (hu < 0x6a09e) {
      u = with_high(u, hu | 0x3ff00000);
    } else {
      k += 1;
      u = with_high(u, hu | 0x3fe00000);
      hu = (0x00100000 - hu) >> 2;
    }
    f = u - 1.0;
  }
  double hfsq = 0.5 * f * f;
  if (hu == 0) { /* |f| < 2^-20 */
    if (f == 0) {
      if (k == 0) return 0;
      c += k * ln2_lo;
      return k * ln2_hi + c;
    }
    double R = hfsq * (1.0 - 0.66666666666666666 * f);
    if (k == 0) return f - R;
    return k * ln2_hi - ((R - (k * ln2_lo + c)) - f);
  }
  double s = f / (2.0 + f);
  double z = s * s;
  double z2 = z * z, z4 = z2 * z2, z6 = z4 * z2;
  double R1 = z * Lg1, R2 = Lg2 + z * Lg3, R3 = Lg4 + z * Lg5, R4 = Lg6 + z * Lg7;
  double R = R1 + z2 * R2 + z4 * R3 + z6 * R4;
  if (k == 0) return f - (hfsq - s * (hfsq + R));
  return k * ln2_hi - ((hfsq - (s * (hfsq + R) + (k * ln2_lo + c))) - f);
}

#if defined(__x86_64__) && !defined(MM_FMA)
#undef exp
#undef log
#undef log1p
#define DISPATCH(f)                                                        \
  double mm_##f##_fma(double);                                             \
  double f(double x) { return has_fma() ? mm_##f##_fma(x) : NAME(f)(x); }

#include <cpuid.h>

/* The condition of glibc: FMA and AVX2, and a system that saves their registers. Asked of the
** processor here because a Rust program is not linked with libgcc's __builtin_cpu_supports. */
static int ask_fma(void) {
  unsigned a, b, c, d, saved, high;
  if (!__get_cpuid(1, &a, &b, &c, &d)) return 0;
  if (!(c & bit_FMA) || !(c & bit_AVX) || !(c & bit_OSXSAVE)) return 0;
  __asm__("xgetbv" : "=a"(saved), "=d"(high) : "c"(0));
  if ((saved & 6) != 6) return 0;
  return __get_cpuid_count(7, 0, &a, &b, &c, &d) && (b & bit_AVX2);
}

static int has_fma(void) {
  static int known;
  if (!known) known = 1 + ask_fma();
  return known == 2;
}
DISPATCH(exp)
DISPATCH(log)
DISPATCH(log1p)
#endif
