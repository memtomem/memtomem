# The build machine of the Linux program: Alpine with GCC 14.2, the compiler release of the
# manylinux_2_28 image that builds Python's onnxruntime wheel, and musl for a static program.
#
# The digest names an index of all architectures. Alpine keeps only the newest build of a
# package in a release, so an exact version that is gone is a stop to look at, not to skip.
FROM alpine:3.22@sha256:49340b346798875b5592e5d420241f2f9cfba5f47e62ebb1446a1b34734e898f
RUN apk add --no-cache \
    'gcc=14.2.0-r6' 'g++=14.2.0-r6' 'libstdc++-dev=14.2.0-r6' 'musl-dev=1.2.5-r13' \
    'linux-headers=6.14.2-r0' 'python3=3.12.16-r0' 'py3-numpy=2.2.4-r1' 'rustup=1.27.1-r0' \
    bash binutils curl git make patch perl
ARG RUST_VERSION=1.100.1
ENV RUSTUP_HOME=/opt/rustup CARGO_HOME=/opt/cargo PATH=/opt/cargo/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
RUN rustup-init -y --no-modify-path --profile minimal --default-toolchain "$RUST_VERSION" \
    && rustc -vV
