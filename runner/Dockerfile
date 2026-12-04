ARG BASE_IMAGE
FROM ${BASE_IMAGE}

# Install the runner's download, archive, locking and monitoring tools.
# Alpine also needs GNU env for shebangs that use `env -S`.
# Keep the official Nix image's tools and certificates in its default profile.
RUN if command -v apk > /dev/null 2>&1; then \
        apk add --no-cache bash ca-certificates coreutils curl findutils flock \
            git grep gzip jq make procps-ng sed shadow tar xz; \
    elif command -v apt-get > /dev/null 2>&1; then \
        apt-get update && \
        apt-get install -y --no-install-recommends bash ca-certificates \
            coreutils curl findutils git grep gzip jq make procps sed tar util-linux xz-utils && \
        rm -rf /var/lib/apt/lists/*; \
    elif command -v nix-env > /dev/null 2>&1; then \
        mkdir -p /opt && \
        nix-env --profile /opt/runner-tools --install --attr \
            nixpkgs.gnumake nixpkgs.gnused nixpkgs.jq nixpkgs.procps nixpkgs.util-linux nixpkgs.xz; \
    fi
ENV PATH="/opt/runner-tools/bin:${PATH}"

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]
