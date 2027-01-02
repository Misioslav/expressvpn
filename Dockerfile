ARG DISTRIBUTION="trixie-slim"

FROM debian:${DISTRIBUTION} AS microsocks-builder

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

ARG MICROSOCKS_COMMIT="c43465543bb79628e9b401c225d2641518729283"
ARG MICROSOCKS_SHA256="2c88e77fc76bd0d82794655e808ab124e4db9c7648ec67d94d392949eaf86292"
ARG MICROSOCKS_URL="https://github.com/rofl0r/microsocks/archive/${MICROSOCKS_COMMIT}.tar.gz"

RUN set -eux; \
    apt-get update; \
    apt-get upgrade -y; \
    apt-get install -y --no-install-recommends build-essential curl ca-certificates; \
    curl -fsSL "${MICROSOCKS_URL}" -o /tmp/microsocks.tar.gz; \
    echo "${MICROSOCKS_SHA256}  /tmp/microsocks.tar.gz" | sha256sum -c -; \
    mkdir -p /tmp/microsocks; \
    tar -xzf /tmp/microsocks.tar.gz -C /tmp/microsocks --strip-components=1; \
    make -C /tmp/microsocks; \
    strip /tmp/microsocks/microsocks; \
    mv /tmp/microsocks/microsocks /usr/local/bin/microsocks; \
    apt-get purge -y --auto-remove build-essential curl; \
    rm -rf /tmp/microsocks /tmp/microsocks.tar.gz; \
    rm -rf /var/lib/apt/lists/*

FROM debian:${DISTRIBUTION}

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

ENV CODE="code" \
    SERVER="smart" \
    HEALTHCHECK="" \
    BEARER="" \
    NETWORK="on" \
    ALLOW_LAN="true" \
    LAN_CIDR="" \
    PROTOCOL="lightwayudp" \
    METRICS_PROMETHEUS="off" \
    METRICS_IP="0.0.0.0" \
    METRICS_PORT="9797" \
    METRICS_PATH="/metrics.cgi" \
    CONTROL_SERVER="off" \
    CONTROL_IP="0.0.0.0" \
    CONTROL_PORT="8000" \
    AUTH_CONFIG="/expressvpn/config.toml" \
    SOCKS="off" \
    SOCKS_LOGS="true" \
    SOCKS_AUTH_ONCE="false" \
    SOCKS_USER="" \
    SOCKS_PASS="" \
    SOCKS_IP="0.0.0.0" \
    SOCKS_PORT="1080" \
    SOCKS_WHITELIST=""

ARG TARGETARCH
ARG EXPRESSVPN_VERSION="14.4.2.17606"
ARG EXPRESSVPN_SHA256="47be9e798084dbab3107d183d5250106960d0b29ae61e3674daea39537854013"
ARG EXPRESSVPN_RUN_URL="https://www.expressvpn.works/clients/linux/expressvpn-linux-universal-${EXPRESSVPN_VERSION}_release.run"
ARG EXPRESSVPN_KEY_FINGERPRINT="1D0B09AD6C93FEE93FDDBD9DAFF2A1415F6A3A38"
ARG CLOUDFLARE_SPEED_CLI_VERSION="1.1.0"
ARG CLOUDFLARE_SPEED_CLI_SHA256_AMD64="d7e2fedc0e2a2fa495e07dbf7bc4dbeb10b35e22acc9d0a894a8de756065f59a"
ARG CLOUDFLARE_SPEED_CLI_SHA256_ARM64="fba3d432e7e380eb6120b29bc0bbc35e9b67bf1a1ea0293409e4e01e2d4a4b3e"

LABEL org.opencontainers.image.title="ExpressVPN" \
      org.opencontainers.image.description="Containerized ExpressVPN client with optional SOCKS5 proxy, Prometheus metrics and a hardened control API" \
      org.opencontainers.image.source="https://github.com/Misioslav/expressvpn" \
      org.opencontainers.image.url="https://github.com/Misioslav/expressvpn" \
      org.opencontainers.image.version="${EXPRESSVPN_VERSION}"

COPY files/strip-expressvpn.sh /tmp/strip-expressvpn.sh
COPY files/expressvpn-release.asc /tmp/expressvpn-release.asc

RUN set -eux; \
    export DEBIAN_FRONTEND=noninteractive; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        curl \
        ca-certificates \
        iproute2 \
        jq \
        iptables \
        iputils-ping \
        procps \
        psmisc \
        libatomic1 \
        libdbus-1-3 \
        libglib2.0-0 \
        busybox \
        socat \
        python3 \
        python3-tomli \
        xz-utils; \
    curl -fsSL "${EXPRESSVPN_RUN_URL}" -o /tmp/expressvpn.run; \
    echo "${EXPRESSVPN_SHA256}  /tmp/expressvpn.run" | sha256sum -c -; \
    curl -fsSL "${EXPRESSVPN_RUN_URL}.asc" -o /tmp/expressvpn.run.asc; \
    signer="$(sqv --keyring /tmp/expressvpn-release.asc --signature-file /tmp/expressvpn.run.asc /tmp/expressvpn.run)" \
        && [ "${signer}" = "${EXPRESSVPN_KEY_FINGERPRINT}" ] \
        || { echo "ExpressVPN installer signature verification failed" >&2; exit 1; }; \
    rm -f /tmp/expressvpn.run.asc /tmp/expressvpn-release.asc; \
    sh /tmp/expressvpn.run --accept --quiet --noprogress -- --no-gui --sysvinit --force-dependencies; \
    rm -f /tmp/expressvpn.run; \
    bash /tmp/strip-expressvpn.sh; \
    rm -f /tmp/strip-expressvpn.sh; \
    arch="${TARGETARCH:-$(dpkg --print-architecture)}"; \
    case "${arch}" in \
        amd64) cf_target="x86_64-unknown-linux-musl"; cf_sha256="${CLOUDFLARE_SPEED_CLI_SHA256_AMD64}" ;; \
        arm64) cf_target="aarch64-unknown-linux-musl"; cf_sha256="${CLOUDFLARE_SPEED_CLI_SHA256_ARM64}" ;; \
        *) echo "Unsupported architecture: ${arch}" >&2; exit 1 ;; \
    esac; \
    cf_pkg="cloudflare-speed-cli-${cf_target}"; \
    cf_archive="/tmp/${cf_pkg}.tar.xz"; \
    cf_url="https://github.com/kavehtehrani/cloudflare-speed-cli/releases/download/${CLOUDFLARE_SPEED_CLI_VERSION}/${cf_pkg}.tar.xz"; \
    curl -fsSL "${cf_url}" -o "${cf_archive}"; \
    echo "${cf_sha256}  ${cf_archive}" | sha256sum -c -; \
    mkdir -p "/tmp/${cf_pkg}-extract"; \
    tar -xJf "${cf_archive}" -C "/tmp/${cf_pkg}-extract" --strip-components=1; \
    install -m 0755 "/tmp/${cf_pkg}-extract/cloudflare-speed-cli" /usr/local/bin/cloudflare-speed-cli; \
    rm -rf "${cf_archive}" "/tmp/${cf_pkg}-extract"; \
    rm -rf /var/lib/apt/lists/*; \
    rm -rf /var/log/*.log

# Copied after the install step so editing a script doesn't invalidate the installer's cached layer.
COPY --from=microsocks-builder /usr/local/bin/microsocks /usr/local/bin/microsocks
COPY files/ /expressvpn/
RUN rm -f /expressvpn/strip-expressvpn.sh /expressvpn/expressvpn-release.asc

HEALTHCHECK --start-period=300s --timeout=30s --interval=30s --retries=5 CMD ["bash", "/expressvpn/healthcheck.sh"]

ENTRYPOINT ["/bin/bash", "/expressvpn/start.sh"]
