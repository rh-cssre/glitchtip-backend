# Garage with the dev config baked in, for the CI service. CI services cannot
# mount files and the upstream image is `scratch` with no shell, so baking it
# in is the only way to supply the /etc/garage.toml that Garage refuses to
# start without. compose.s3.yml mounts garage.toml into the upstream image
# instead.
#
# Test fixture, not a shipped artifact. The build-garage CI job builds and
# pushes it for GARAGE_VERSION in .gitlab-ci.yml.
ARG GARAGE_VERSION
FROM dxflrs/garage:${GARAGE_VERSION}
COPY garage.toml /etc/garage.toml
