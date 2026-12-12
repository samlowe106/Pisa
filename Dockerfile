# syntax=docker/dockerfile:1

# --- base: what every stage shares, the *runtime* system deps only.
# Build tooling (compilers, curl, git) lives in the build stage below and never reaches the
# runtime image. No python base image: the interpreter is installed by uv in the build stage
# from .python-version, so that file is the only place the Python version is set.
FROM debian:trixie-slim AS base

# uv installs the locked deps into this venv. It lives outside /app so the docker-compose
# `.:/app` volume mount can't shadow it. The uv-managed interpreter lives in /opt/python,
# also outside /app, and is copied into the runtime stage at the same path so the venv's
# interpreter symlinks stay valid.
ENV LANG=C.UTF-8 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_INSTALL_DIR=/opt/python \
    UV_PYTHON_PREFERENCE=only-managed \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    ELAN_HOME=/opt/elan \
    PATH="/opt/venv/bin:/opt/elan/bin:${PATH}"

# Runtime system packages: bubblewrap for the Lean sandbox, ca-certificates so manage.py
# fetch_commons_thumbnail can talk HTTPS. `apt-get upgrade` pulls in Debian security patches
# for packages already in the base image (e.g. util-linux) that `install` alone wouldn't touch,
# since they're not new dependencies of anything being installed here. BuildKit cache mounts
# keep the apt archives warm across rebuilds; removing docker-clean lets apt actually reuse them.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean \
    && apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
        ca-certificates \
        bubblewrap

# The runtime stage drops root for this user. bubblewrap itself doesn't need root: it builds
# its sandbox from unprivileged user namespaces, granted through security_opt in the compose
# files, not container-root. Fixed uid/gid 1000, the first free id on Debian, so a self-hoster's
# own default host account (uid 1000 on most single-user Linux installs) already owns the
# bind-mounted ./data and ./media without a manual chown; see README Self-hosting.
RUN groupadd --gid 1000 app \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin app


# --- build: heavy, rarely-changing work (build tools, uv, Lean toolchain, deps). ---
# Everything expensive lives here so the GitHub Actions layer cache can reuse it across
# runs; the runtime stage copies out only the artifacts (/opt/venv, /opt/elan).
FROM base AS build

# Fail piped RUNs (curl | sh below) when the *left* side fails: without pipefail a failed
# download feeds `sh` empty input, which exits 0 and silently skips the install.
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
        curl \
        build-essential \
        git \
        unzip

# The Lean toolchain (via elan).
# elan-init is rustup-style: the unattended flag is `-y` (NOT `--yes`). With `--yes`
# it can't recognize the request, tries to prompt, and fails in a non-interactive build.
# elan only *records* the default toolchain; `lean --version` forces the actual toolchain
# download so Lean is baked into this layer (otherwise `lean --server` would download
# hundreds of MB on first use in every container, breaking live feedback).
# Pisa only elaborates (`lean file.lean`, `lean --server`), it never links native
# executables, so the toolchain's native-compilation half (~500 MB of static *.a libs,
# LLVM/clang, leanc) is deleted in the same layer to keep it out of the image. Trimming
# must happen here: removing files in a later layer would not shrink the image.
RUN curl -sSf https://raw.githubusercontent.com/leanprover/elan/master/elan-init.sh \
    | sh -s -- -y --default-toolchain leanprover/lean4:stable --no-modify-path \
    && lean --version \
    && TOOLCHAIN="$(dirname "$(dirname "$(elan which lean)")")" \
    && find "$TOOLCHAIN" -name '*.a' -delete \
    && rm -rf "$TOOLCHAIN"/lib/libLLVM* "$TOOLCHAIN"/lib/libclang* "$TOOLCHAIN"/lib/clang \
        "$TOOLCHAIN"/bin/llvm* "$TOOLCHAIN"/bin/clang* "$TOOLCHAIN"/bin/ld.lld* \
        "$TOOLCHAIN"/bin/leanc

# uv (Python package manager), pinned by copying the binary from its official image,
# for reproducible builds, unlike `curl | sh` of whatever is latest. Placed *after* the Lean
# layer so bumping the uv version doesn't invalidate the expensive toolchain download.
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /uvx /usr/local/bin/

WORKDIR /app

# With no arguments, `uv python install` installs the version named in .python-version.
# Its own layer, so a Python bump re-runs only this and the dependency install below.
COPY .python-version ./
RUN uv python install

# Install only the locked *dependencies* before copying source, so this layer caches
# independently of application code. `--no-install-project` skips building the `pisa` app
# itself (it's run via manage.py from /app, and its source isn't present at this layer);
# `--no-dev` excludes the dev group. The uv cache mount speeds re-resolves.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# --- build-dev: build + the dev dependency group (coverage), for the test image. ---
FROM build AS build-dev
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project


# --- runtime (default target): lean production image, no compilers, no build tooling ---
FROM base AS runtime

# Debian often ships a security fix before debian:trixie-slim is republished, and until then
# the base stage's apt layer stays a cache hit. CI passes a fresh APT_REFRESH so this upgrade
# reruns every build without invalidating the expensive build stage.
ARG APT_REFRESH
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get upgrade -y

# Root-owned on purpose: the app user has no reason to modify the interpreter.
COPY --from=build /opt/python /opt/python
COPY --from=build --chown=app:app /opt/venv /opt/venv
COPY --from=build --chown=app:app /opt/elan /opt/elan

# Bypass the elan shim at runtime: inside the bubblewrap sandbox (read-only filesystem, no
# network) the shim re-resolves the `stable` channel on every `lean` invocation and prints
# "warning: failed to query latest release" on stderr, which the editor then shows in its
# Messages panel on every run (ELAN_OFFLINE doesn't prevent it there). `elan which` resolves
# the shim to the actual toolchain binary once, at build time, when the network is up.
RUN ln -s "$(elan which lean)" /usr/local/bin/lean-direct
ENV ELAN_OFFLINE=1 \
    LEAN_EXECUTABLE=/usr/local/bin/lean-direct \
    LEAN_LSP_CMD="/usr/local/bin/lean-direct --server"

WORKDIR /app
RUN chown app:app /app
COPY --chown=app:app . /app
RUN chmod +x /app/scripts/entrypoint.sh

USER 1000:1000
ENTRYPOINT ["/app/scripts/entrypoint.sh"]
# Production default: serve over ASGI (WebSockets + HTTP) with daphne. The dev compose
# overrides this with `runserver` for autoreload.
CMD ["daphne", "-b", "0.0.0.0", "-p", "8000", "pisa.asgi:application"]


# --- test: runtime + dev tooling (coverage). Built by CI (--target test). ---
FROM runtime AS test

# runtime already dropped to non-root; only root can write into the /opt/venv COPY destination.
USER 0:0
COPY --from=build-dev --chown=app:app /opt/venv /opt/venv
USER 1000:1000
# Default command runs the suite under coverage; CI overrides to also emit reports.
CMD ["coverage", "run", "manage.py", "test", "--verbosity=2"]
