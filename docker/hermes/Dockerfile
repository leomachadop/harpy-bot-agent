# Thin image derived from the official Hermes Agent image.
#
# It only adds HarpyBot's declarative profile templates and the s6 cont-init
# hook that renders them into HERMES_HOME (/opt/data) on every container boot,
# before `hermes gateway run` starts. The official entrypoint, s6 supervision
# tree and gateway command are kept untouched. docker/hermes/.dockerignore
# allowlists only the seeder, hook and templates so no env files, caches or
# local state can enter the public image.
ARG HERMES_IMAGE=nousresearch/hermes-agent:v1.0.7
FROM ${HERMES_IMAGE}

COPY seed.py /opt/harpy/seed.py
COPY templates/ /opt/harpy/profiles/
COPY 50-harpy-profiles /etc/cont-init.d/50-harpy-profiles

RUN chmod 0644 /opt/harpy/seed.py \
    && chmod -R a+rX /opt/harpy/profiles \
    && chmod 0755 /etc/cont-init.d/50-harpy-profiles
