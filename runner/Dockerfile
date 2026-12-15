ARG BASE_IMAGE
FROM ${BASE_IMAGE}

# Install PostgreSQL and the runner's download, archive, locking and monitoring tools.
# Alpine also needs GNU env for shebangs that use `env -S`.
# Keep the official Nix image's tools and certificates in its default profile.
RUN if command -v apk > /dev/null 2>&1; then \
        apk add --no-cache bash ca-certificates coreutils curl findutils flock \
            git grep gzip jq make postgresql procps-ng runuser sed shadow tar xz; \
    elif command -v apt-get > /dev/null 2>&1; then \
        apt-get update && \
        apt-get install -y --no-install-recommends bash ca-certificates \
            coreutils curl findutils git grep gzip jq make postgresql procps sed \
            tar util-linux xz-utils && \
        ln -s /usr/lib/postgresql/*/bin /opt/runner-postgres-bin && \
        rm -rf /var/lib/apt/lists/*; \
    elif command -v nix-env > /dev/null 2>&1; then \
        mkdir -p /opt && \
        nix-env --profile /opt/runner-tools --install --attr \
            nixpkgs.gnumake nixpkgs.gnused nixpkgs.jq nixpkgs.postgresql \
            nixpkgs.procps nixpkgs.util-linux nixpkgs.xz && \
        nix-env --profile /opt/runner-users --install --attr nixpkgs.shadow; \
    fi

# Use the same standalone uv binary on all supported base images.
COPY --from=ghcr.io/astral-sh/uv:0.13.5@sha256:32a7bb39b496babbd997b0a39a4d66c126bdaf5661b302bf6f06abda8deca6ff /uv /opt/uv/bin/uv
ENV PATH="/opt/runner-tools/bin:/opt/runner-postgres-bin:/opt/runner-users/bin:/opt/uv/bin:${PATH}"

ARG RUNNER_NO_NIX=0
ENV RUNNER_NO_NIX=${RUNNER_NO_NIX}
RUN if [ "$RUNNER_NO_NIX" = 1 ]; then \
        UV_PYTHON_BIN_DIR=/opt/uv/bin uv python install --no-cache \
            --install-dir /opt/runner-python 3.13 && \
        ln -s python3.13 /opt/uv/bin/python3; \
    fi

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]
