# syntax=docker/dockerfile:1
ARG KEYCLOAK_BASE_IMAGE=quay.io/keycloak/keycloak:26.8.2-3@sha256:7e66a96e4739239070aeaf72e4c5decf0f7f682cfc725b9f7ea2b336eaba38b3
FROM ${KEYCLOAK_BASE_IMAGE} AS provider-api

# Compile against the exact runtime JARs, without fetching a second dependency
# graph. Runtime/API compatibility is deliberately pinned by the provider.
FROM eclipse-temurin:21-jdk AS provider
COPY --from=provider-api /opt/keycloak/lib/lib/main/ /keycloak-libs/
WORKDIR /provider
COPY providers/src/main/ ./src/
RUN mkdir -p classes \
    && javac --release 21 -cp '/keycloak-libs/*' -d classes $(find src/java -name '*.java') \
    && cp -R src/resources/. classes/ \
    && jar --create --file /inout-app-interactions.jar -C classes .

FROM ${KEYCLOAK_BASE_IMAGE} AS builder

# These are build options, not deployment credentials. Do the augmentation once
# so each container starts directly against the configured PostgreSQL database.
ENV KC_DB=postgres \
    KC_HEALTH_ENABLED=true
COPY --from=provider /inout-app-interactions.jar /opt/keycloak/providers/inout-app-interactions.jar
COPY themes/ /opt/keycloak/themes/
RUN /opt/keycloak/bin/kc.sh build

FROM ${KEYCLOAK_BASE_IMAGE}
COPY --from=builder /opt/keycloak/ /opt/keycloak/
COPY password-blacklists/ /opt/keycloak/data/password-blacklists/
COPY --chmod=0555 inout-entrypoint.sh /usr/local/bin/inout-keycloak-entrypoint
ENV KC_DB=postgres \
    KC_HEALTH_ENABLED=true
ENTRYPOINT ["/usr/local/bin/inout-keycloak-entrypoint"]
