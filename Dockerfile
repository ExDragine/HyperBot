# syntax=docker/dockerfile:1.7
# Optional source export only. Build each image from its own exported Dockerfile.
FROM python:3.14-slim AS export
WORKDIR /src
COPY . .
RUN python scripts/export_project.py bot /out/bot && python scripts/export_project.py harness /out/harness

FROM scratch AS sources
COPY --from=export /out/ /
