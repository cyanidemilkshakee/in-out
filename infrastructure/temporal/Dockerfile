# syntax=docker/dockerfile:1
# `backend` is supplied as a Compose additional build context (service:db-provision).
# Rebuild the version-matched SQL tool with the fixed x/net release instead of
# inheriting the vulnerable binary from the upstream admin-tools image.
FROM golang:1.26.10-alpine@sha256:87c65a688975c0b1d4585d204874c45ca78354670e3a5f11368c5a492303d696 AS tool-builder
RUN apk add --no-cache git
WORKDIR /src
RUN git clone --depth 1 --branch v1.32.2 https://github.com/temporalio/temporal.git . \
    && test "$(git rev-parse HEAD)" = "6d085822273f4336796e6959c73ab1d14a23eb77"
RUN go mod edit -require=golang.org/x/net@v0.62.0 \
    && go mod download golang.org/x/net@v0.62.0 \
    && go mod tidy \
    && CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/temporal-sql-tool ./cmd/tools/sql

FROM temporalio/admin-tools:1.32.2@sha256:4a95866efba29d7e17ab012df5232795e8b0ad0f7d5f9d1ec4df321f7792a754 AS schema
FROM backend
COPY --chmod=0555 --from=tool-builder /out/temporal-sql-tool /usr/local/bin/temporal-sql-tool
COPY --from=schema /etc/temporal/schema /etc/temporal/schema
COPY initialize_schema.py /maintenance/temporal/initialize_schema.py
CMD ["python", "/maintenance/temporal/initialize_schema.py"]
