# The sandbox image of a Cyber security test: the agent server, plus the
# testing tools and the four scope commands the test agent is told to use
# (server/flavors/agents/cyber-test/skills/cyber-run-checks).
#
# The image is not what limits a test. A sandbox of this image is started in
# the Cyber egress group, whose network policy leaves it one way out: the scope
# gateway (server/cyber/gateway), which decides every request.
#
# Build from the repository root:
#   docker build -f containers/cyber-sandbox/Dockerfile \
#     --build-arg AGENT_SERVER_IMAGE=<the agent-server image of this deployment> \
#     -t openhands-cyber-sandbox .
ARG AGENT_SERVER_IMAGE
FROM ${AGENT_SERVER_IMAGE}

# Both tools: ProjectDiscovery, MIT license, from their GitHub releases,
# checked against the checksums published with each release.
ARG TARGETARCH
ARG KATANA_VERSION=1.9.0
ARG KATANA_SHA256_AMD64=143281b738bfc745469447930529c085ac84122cf5c94ed25ed54542f1a8f59f
ARG KATANA_SHA256_ARM64=363fcda8823f246bab8a3ede695dd4432c22dfd2a5a958ce653e28e32e2e13db
ARG NUCLEI_VERSION=3.11.1
ARG NUCLEI_SHA256_AMD64=ea63d4ae232808cd7c6bc00d0142428e231fab59dae01042246097d195835ab6
ARG NUCLEI_SHA256_ARM64=8044e3d9768ba0a744b2872c1a87e813006f013da97ca9f50f7661a4203bec07
# nuclei-templates (MIT). GitHub publishes no checksum for a tag's archive:
# this is the archive's checksum when this version was chosen.
ARG NUCLEI_TEMPLATES_VERSION=10.5.4
ARG NUCLEI_TEMPLATES_SHA256=403b5f3f23386ff59f044f374206125f75d8f777af844c53af12e498a8dc88e2

USER root

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl unzip \
    && rm -rf /var/lib/apt/lists/*

RUN set -eu; \
    case "${TARGETARCH}" in \
      amd64) katana_sha="${KATANA_SHA256_AMD64}"; nuclei_sha="${NUCLEI_SHA256_AMD64}" ;; \
      arm64) katana_sha="${KATANA_SHA256_ARM64}"; nuclei_sha="${NUCLEI_SHA256_ARM64}" ;; \
      *) echo "unsupported architecture: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    cd /tmp; \
    releases=https://github.com/projectdiscovery; \
    curl -fsSLo katana.zip "${releases}/katana/releases/download/v${KATANA_VERSION}/katana_${KATANA_VERSION}_linux_${TARGETARCH}.zip"; \
    echo "${katana_sha}  katana.zip" | sha256sum -c -; \
    curl -fsSLo nuclei.zip "${releases}/nuclei/releases/download/v${NUCLEI_VERSION}/nuclei_${NUCLEI_VERSION}_linux_${TARGETARCH}.zip"; \
    echo "${nuclei_sha}  nuclei.zip" | sha256sum -c -; \
    unzip -q katana.zip katana -d /usr/local/bin; \
    unzip -q nuclei.zip nuclei -d /usr/local/bin; \
    chmod 755 /usr/local/bin/katana /usr/local/bin/nuclei; \
    rm -f katana.zip nuclei.zip

# Only the categories the scope commands run. The rest of the collection
# (other protocols, fuzzing, default logins, and so on) is not in the image.
RUN set -eu; \
    cd /tmp; \
    curl -fsSLo templates.tar.gz "https://github.com/projectdiscovery/nuclei-templates/archive/refs/tags/v${NUCLEI_TEMPLATES_VERSION}.tar.gz"; \
    echo "${NUCLEI_TEMPLATES_SHA256}  templates.tar.gz" | sha256sum -c -; \
    mkdir -p /opt/cyber/templates; \
    root="nuclei-templates-${NUCLEI_TEMPLATES_VERSION}"; \
    tar -xzf templates.tar.gz -C /opt/cyber/templates --strip-components=1 \
      "${root}/http/technologies" "${root}/http/exposures" "${root}/http/misconfiguration" \
      "${root}/http/exposed-panels" "${root}/http/cves" "${root}/http/vulnerabilities" \
      "${root}/LICENSE.md"; \
    chmod -R a+rX /opt/cyber; \
    rm -f templates.tar.gz

COPY --chmod=755 containers/cyber-sandbox/bin/ /usr/local/bin/

# The image keeps the user the agent server was built to run as.
ARG AGENT_SERVER_USER=openhands
USER ${AGENT_SERVER_USER}
