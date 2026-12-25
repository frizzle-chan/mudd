# The devcontainer only: Bazel builds the production image (//:image).
FROM cgr.dev/chainguard/wolfi-base:latest@sha256:0832f44406b8c9adac5783a829e2cae1daa7a7f32f56e61135f13151995385fc AS packages

# apko.yaml lists the packages; the lock has the exact versions.
COPY .devcontainer/apko.lock.json /tmp/
# hadolint ignore=DL3018,SC2086
RUN packages=$(awk -F'"' -v arch="$(apk --print-arch)" ' \
        $2 == "name" { name = $4 } \
        $2 == "version" { version = $4 } \
        $2 == "architecture" && $4 == arch && name !~ "/" { print name "=" version }' /tmp/apko.lock.json) \
 && echo https://packages.wolfi.dev/os > /etc/apk/repositories \
 && apk add --no-cache $packages \
 && rm /tmp/apko.lock.json

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# What Wolfi doesn't package.
FROM packages AS tools
# Keep in step with MODULE.bazel, which builds the image's (third_party/recutils).
ADD --checksum=sha256:6301592b0020c14b456757ef5d434d49f6027b8e5f3a499d13362f205c486e0e \
    https://ftp.gnu.org/gnu/recutils/recutils-1.9.tar.gz /src/
# For `just images`.
ADD --checksum=sha256:abc59ee738c8c09d97a5b5e473d00cb43316dbe4af941c4c2840e32ca01df386 \
    https://www.lcdf.org/gifsicle/gifsicle-1.100.tar.gz /src/
ADD --checksum=sha256:2a445c03ec6cd9d0b2474ae2db039ff0a54554ebcf44e69e41d86c3e821dae92 \
    https://github.com/tjko/jpegoptim/releases/download/v1.5.7/jpegoptim-1.5.7.tar.gz /src/
WORKDIR /src
RUN for tarball in *.tar.gz; do tar -xzf "$tarball" --no-same-owner; done
# Older C than today's compilers take for granted, as Debian builds it.
RUN cd recutils-1.9 \
 && ./configure --disable-nls --disable-shared \
        CFLAGS='-O2 -std=gnu17 -Wno-error=implicit-function-declaration' \
 && make -j2 && make install-strip DESTDIR=/out
RUN cd gifsicle-1.100 && ./configure --disable-gifview --disable-gifdiff \
 && make -j2 && make install-strip DESTDIR=/out
RUN cd jpegoptim-1.5.7 && ./configure \
 && make -j2 && make install DESTDIR=/out

FROM packages
COPY --from=tools /out/usr/local/bin/ /usr/local/bin/

# Keep in step with MODULE.bazel.
ADD --chmod=644 --checksum=sha256:22b0065da3c51dd7bfddb006bd2cd805d619954479f034a2df88ef7ce4898d4c \
    https://github.com/stgiga/UnifontEX/releases/download/15.1jan23morePona/UnifontExMono.ttf \
    /usr/share/fonts/truetype/unifontex/unifontex.ttf

RUN addgroup -g 1000 mudd \
 && adduser -D -u 1000 -G mudd -s /bin/zsh mudd \
 && mkdir -p /app /opt/aqua \
 && chown mudd:mudd /app /opt/aqua

RUN case "$(uname -m)" in \
      x86_64) arch=amd64 sum=3b0b97bf537eb3d538687b9817af1c58bed8d7ccbf61bf97d5ab62884185aef4 ;; \
      aarch64) arch=arm64 sum=cdc2dafc131a7166d900597116b93be5602a57772e87708fada24dace6682b61 ;; \
    esac \
 && curl -fsSL -o /tmp/aqua.tgz "https://github.com/aquaproj/aqua/releases/download/v2.66.7/aqua_linux_$arch.tar.gz" \
 && echo "$sum  /tmp/aqua.tgz" | sha256sum -c \
 && tar -xzf /tmp/aqua.tgz -C /usr/local/bin aqua \
 && rm /tmp/aqua.tgz

ENV LANG=en_US.UTF-8 \
    LC_ALL=en_US.UTF-8 \
    PYTHONFAULTHANDLER=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONHASHSEED=random \
    DISABLE_TELEMETRY=1 \
    UV_LINK_MODE=copy \
    AQUA_ROOT_DIR=/opt/aqua \
    AQUA_GLOBAL_CONFIG=/app/aqua.yaml \
    PATH=/app/.venv/bin:/home/mudd/.local/bin:/opt/aqua/bin:$PATH

USER mudd
WORKDIR /app

# aqua installs uv and bazel, as pinned in aqua.yaml, and uv installs Python.
# The checkout is mounted over /app; postCreateCommand makes its virtualenv.
COPY aqua.yaml aqua-checksums.json .python-version ./
RUN aqua install --all && uv python install --no-cache
