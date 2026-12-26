# Thin image derived from the official Hermes Agent image.
#
# It adds HarpyBot's declarative profile templates, the s6 cont-init hook that
# renders them into HERMES_HOME (/opt/data) on every container boot, and the
# Docker CLI + Compose plugin used by the admin profile to manage isolated
# add-on services through the restricted docker-proxy (never a host socket
# mount). It also verifies at build time that the Hermes [google] extra needed
# by the google-workspace skill is importable in /opt/hermes/.venv. The official
# entrypoint, s6 supervision tree and gateway command are kept untouched.
# docker/hermes/.dockerignore allowlists only the seeder, hook and templates so
# no env files, caches or local state can enter the public image.
ARG HERMES_IMAGE=nousresearch/hermes-agent:v1.1.0
FROM ${HERMES_IMAGE}

# Docker CLI and Compose v2 plugin for the admin add-ons zone, plus the ADB
# client and a Python 3.13 venv used by the harpy-mobile skill. Debian ships
# docker-compose as a docker CLI plugin with /usr/bin/docker-compose as well.
RUN DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=3 update \
    && DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
        docker-cli docker-compose android-tools-adb python3.13-venv \
    && rm -rf /var/lib/apt/lists/*

# Verify the google-workspace skill dependencies (Hermes [google] extra) are
# baked into the sealed /opt/hermes/.venv shipped in the GHCR image. Upstream
# nousresearch/hermes-agent:v1.1.0 builds /opt/hermes/.venv with --all-extras
# (excluding only opt-in kittentts), so google-api-python-client, google-auth,
# google-auth-oauthlib, google-auth-httplib2, httplib2 and pyasn1 are already
# present; fail the build fast if a future HERMES_IMAGE bump ever drops them.
RUN /opt/hermes/.venv/bin/python -c "import importlib, importlib.metadata; \
modules = ('googleapiclient.discovery', 'google.oauth2.credentials', 'google.auth.transport.requests', 'google_auth_oauthlib.flow', 'google_auth_httplib2', 'httplib2', 'pyasn1'); \
[importlib.import_module(m) for m in modules]; \
pkgs = ('google-api-python-client', 'google-auth', 'google-auth-oauthlib', 'google-auth-httplib2', 'httplib2', 'pyasn1'); \
print('[harpy] verified [google] extra:', ', '.join(f'{p}=={importlib.metadata.version(p)}' for p in pkgs))"

COPY seed.py /opt/harpy/seed.py
COPY templates/ /opt/harpy/profiles/
COPY skills/ /opt/harpy/skills/
COPY 50-harpy-profiles /etc/cont-init.d/50-harpy-profiles

RUN chmod 0644 /opt/harpy/seed.py \
    && chmod -R a+rX /opt/harpy/profiles /opt/harpy/skills \
    && chmod 0755 /opt/harpy/skills/harpy-google-extras/scripts/google_extras.py \
    && chmod 0755 /etc/cont-init.d/50-harpy-profiles \
    && /opt/hermes/.venv/bin/python /opt/harpy/skills/harpy-google-extras/scripts/google_extras.py --help > /dev/null

# Mobile automation (harpy-mobile skill). mobilerun 1.0.0 requires
# Python >=3.11,<3.14, while the sealed Hermes venv runs Python 3.14, so
# mobilerun is installed into a dedicated Python 3.13 virtualenv instead.
# The ADB key directory lives in the persistent hermes_data volume and is
# also backed by the adb_keys named volume mounted in docker-compose.yml.
# A fresh named volume copies this directory's ownership (hermes, 0700).
ENV ANDROID_USER_HOME=/opt/data/.android
RUN python3.13 -m venv /opt/harpy/mobile-venv \
    && /opt/harpy/mobile-venv/bin/pip install --no-cache-dir --disable-pip-version-check "mobilerun==1.0.0" \
    && /opt/harpy/mobile-venv/bin/python -c "import mobilerun, mobilerun_core; from mobilerun_core import AsyncMobilerun; print('[harpy] mobilerun', mobilerun.__version__)" \
    && adb version \
    && chmod 0755 /opt/harpy/skills/harpy-mobile/scripts/mobile_cli.py \
    && mkdir -p /opt/data/.android \
    && chown 10000:10000 /opt/data/.android \
    && chmod 0700 /opt/data/.android
