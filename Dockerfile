# syntax = docker/dockerfile:experimental


FROM orthancteam/orthanc:26.11.1-full as build
ARG AUTH_COMMIT_SHA

# Install Dependencies
#  - git: clones the plugin sources
#  - mercurial: kept as a fallback framework source. Since the plugin pins itself to
#    0.12.1-sonador, its CMake takes the release path and fetches an MD5-verified
#    Orthanc 1.13.0 tarball over HTTPS rather than cloning "mainline" over "hg";
#    passing -DORTHANC_FRAMEWORK_SOURCE=hg still works for debugging a build.
#  - libarchive-tools: supplies bsdtar. TAR_EXECUTABLE redirects the framework's
#    framework and third-party extraction away from GNU tar, which unpacks archives via
#    openat2(..., RESOLVE_BENEATH) and so fails with ENOSYS on a pre-5.6 kernel
#    without falling back. Same fix as orthanc-s3; the tarball and its MD5 are
#    unchanged, only the tool that extracts it.
#  - libjsoncpp-dev: Orthanc uses jsoncpp (NOT json-rpc-cpp) for JSON
#  - libpugixml-dev: required by the Orthanc framework core
#  - libboost-all-dev: covers all Boost components the framework links
#  - libcurl4-openssl-dev + libssl-dev: required because ENABLE_WEB_CLIENT is ON
#  - zlib1g-dev / uuid-dev: framework core dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    git mercurial build-essential cmake curl unzip tar ca-certificates libarchive-tools \
    libjsoncpp-dev libpugixml-dev libboost-all-dev \
    libcurl4-openssl-dev libssl-dev zlib1g-dev uuid-dev \
  && mkdir -p /tmp/orthanc

# Create and install plugin, cleanup
RUN cd /tmp/orthanc \
  && export AUTH_COMMIT_SHA=${AUTH_COMMIT_SHA:-master} \
  && echo "Build container for Orthanc Advanced Auth Plugin $AUTH_COMMIT_SHA" \
  && git clone https://code.oak-tree.tech/oak-tree/medical-imaging/orthanc-authorization.git auth && cd auth \
  && git checkout $AUTH_COMMIT_SHA \
  && mkdir -p /tmp/orthanc/build && cd /tmp/orthanc/build \
  && cmake -DCMAKE_BUILD_TYPE=Release -DALLOW_DOWNLOADS=ON -DUSE_SYSTEM_GOOGLE_TEST=OFF -DUSE_SYSTEM_ORTHANC_SDK=OFF \
    -DORTHANC_FRAMEWORK_TAR=/usr/bin/bsdtar -DTAR_EXECUTABLE=/usr/bin/bsdtar /tmp/orthanc/auth/ \
  && make -j$(nproc) OrthancAuthorization \
  && cp libOrthancAuthorization.* /usr/share/orthanc/plugins/


# Sonador CLI, installed into its own virtual environment for the server status probe
# (maintenance/orthanc-server-status.py). The CLI's packages (the Sonador IO client, pydicom,
# highdicom and so on) follow its own requirements and stay apart from the plugin's, which
# are installed into the system Python. The stage starts from the final stage's base image,
# so the environment is built for the Python it runs on. This stage installs the CLI's build
# tools (build-essential, python3-dev, python3-venv). The final stage installs build-essential
# on its own, because plugin packages such as pillow-jpls are built from source there.
# pyjpegls (needed by highdicom) has no wheel for this Python and is built from source.
#
# CLI_CI_COMMIT_SHA: the branch, tag or commit of sonador-cli to install (default master).
FROM oaktreetech/orthanc-s3:latest as cli
ARG CLI_CI_COMMIT_SHA

RUN apt-get update && apt-get install -y --no-install-recommends \
    git ca-certificates build-essential python3-dev python3-venv

RUN export CLI_CI_COMMIT_SHA=${CLI_CI_COMMIT_SHA:-master} \
  && echo "Checkout Sonador CLI $CLI_CI_COMMIT_SHA" \
  && git clone https://code.oak-tree.tech/oak-tree/medical-imaging/sonador-cli.git /opt/sonador-cli \
  && cd /opt/sonador-cli && git checkout $CLI_CI_COMMIT_SHA \
  && git submodule update --init --recursive \
  && python3 -m venv /opt/sonador-cli/.venv \
  && /opt/sonador-cli/.venv/bin/pip install --no-cache-dir --timeout 30 -r requirements.txt \
  && printf '#!/bin/sh\nexec /opt/sonador-cli/.venv/bin/python /opt/sonador-cli/sonador-cli.py "$@"\n' \
    > /usr/local/bin/sonador-cli \
  && chmod 755 /usr/local/bin/sonador-cli


FROM oaktreetech/orthanc-s3:latest
ARG CI_COMMIT_SHA

# Replace container authorization plugin with Sonador project authorization plugin.
# The stock plugin ships in the (non-scanned) staging dir; the active scan dir is
# /usr/share/orthanc/plugins/, so the rebuilt plugin must land there (mirrors orthanc-s3).
RUN rm -rf /usr/share/orthanc/plugins/plugins-available/libOrthancAuthorization.so
COPY --from=build /usr/share/orthanc/plugins/libOrthancAuthorization.* /usr/share/orthanc/plugins/

# Install Python Requests Module and Other Dependencies
#
# libsasl2-modules-gssapi-mit supplies the Cyrus SASL GSSAPI module (libgssapiv2.so) that
# librdkafka dlopen()s at runtime when the Kafka connection negotiates the GSSAPI mechanism.
# It is NOT covered by librdkafka-dev, and it is not covered by the librdkafka that the
# confluent-kafka wheel statically bundles (which is the copy actually linked): both report
# "gssapi" in builtin.features, because that describes how librdkafka was compiled, not what
# it can load. Without this package a GSSAPI negotiation fails at connect time with
# "No worthy mechs found" -- invisible to the build and to any test using another mechanism.
RUN apt-get update && apt-get install -y git build-essential python3-requests libtiff5-dev libjpeg-dev zlib1g-dev \
  libfreetype6-dev liblcms2-dev libwebp-dev libharfbuzz-dev libfribidi-dev librdkafka-dev \
  libsasl2-modules libsasl2-modules-gssapi-mit \
  tcl8.6-dev tk8.6-dev python3-tk libpq-dev

# Pre-build pillow-jpls (a source-only, transitive dependency of highdicom 0.22.x, which
# is pinned by the Sonador IO client and cannot move until pydicom 3 is adopted).
# pillow-jpls 1.3.2 ships no Python 3.14 wheel, so pip builds it from source; its build
# pins conan~=2.0.16, which predates GCC 15 and aborts configure with
# "Invalid setting '15' is not a valid 'settings.compiler.version' value" (upstream
# issue #44; GCC 15 support landed in Conan 2.16). Install a GCC-15-aware Conan and the
# other build backends, then build with isolation disabled so OUR Conan/pybind11 are used
# instead of the (too-old) pinned ones. pybind11 is bumped to a Python-3.14-aware release.
#
# The toolchain is installed into a throwaway prefix (--target) instead of the system
# site-packages, and only the resulting wheel is installed system-wide. Installing the
# toolchain system-wide now fails: setuptools-scm 10 pulls in vcs-versioning, which wants
# a newer "packaging" than the 26.0 that Ubuntu 26.04 ships as the apt package
# python3-packaging, and pip 25 refuses to replace an apt-managed distribution
# ("error: uninstall-no-record-file / Cannot uninstall packaging 26.0 ... no RECORD file
# was found"). Staging into a prefix also keeps conan/cmake/ninja out of the final image.
RUN pip3 install --break-system-packages --ignore-installed --target /tmp/jpls-build \
      "conan>=2.16,<3" scikit-build-core "pybind11>=2.13" ninja cmake setuptools-scm \
  && PATH=/tmp/jpls-build/bin:$PATH PYTHONPATH=/tmp/jpls-build \
     pip3 wheel --no-build-isolation --no-deps --wheel-dir /tmp/jpls-wheel "pillow-jpls==1.3.2" \
  && pip3 install --break-system-packages /tmp/jpls-wheel/pillow_jpls-*.whl \
  && rm -rf /tmp/jpls-build /tmp/jpls-wheel /root/.conan2 /root/.cache/pip

# Install Sonador Python Plugin
RUN --mount=type=secret,id=auto-devops-build-secrets . /run/secrets/auto-devops-build-secrets \
  && mkdir -p /opt/orthanc/ \
  && export CI_COMMIT_SHA=${CI_COMMIT_SHA:-master} \
  && echo "Build container for Sonador/Orthanc Plugin $CI_COMMIT_SHA" \
  && cd /opt/orthanc/ \
  && git clone https://code.oak-tree.tech/oak-tree/medical-imaging/orthanc-sonador.git \
  && cd orthanc-sonador && git checkout $CI_COMMIT_SHA \
  && git submodule update --init --recursive --remote \
  && pip3 install --timeout 30 -r requirements.txt -r requirements-storage-s3.txt --break-system-packages

# Sonador CLI and its virtual environment, from the cli stage
COPY --from=cli /opt/sonador-cli /opt/sonador-cli
COPY --from=cli /usr/local/bin/sonador-cli /usr/local/bin/sonador-cli
