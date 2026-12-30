FROM node:24-bookworm-slim AS node
FROM --platform=$BUILDPLATFORM node:24-bookworm-slim AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN --mount=type=secret,id=npm_ca \
    if [ -f /run/secrets/npm_ca ]; then export NODE_EXTRA_CA_CERTS=/run/secrets/npm_ca; fi && \
    npm ci --ignore-scripts --no-audit --no-fund
COPY src/ ./src/
COPY index.ts tsconfig.json ./
RUN npm run build && npm prune --omit=dev --ignore-scripts --no-audit --no-fund --offline && test -z "$(find node_modules -name '*.node' -print -quit)"

FROM --platform=$BUILDPLATFORM golang:1.27-bookworm AS scanner
WORKDIR /src
COPY snapshot/scanner/ .
ARG TARGETARCH
RUN GOOS=linux GOARCH=$TARGETARCH CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /figscan .

FROM python:3.12-slim-bookworm
WORKDIR /app
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=scanner /figscan /app/figscan
COPY --from=build /app/node_modules ./node_modules
COPY --from=build /app/dist ./dist
COPY --chmod=0555 .agents/skills/figma-diff-review/SKILL.md .agents/skills/figma-diff-review/checklist.py ./.agents/skills/figma-diff-review/
COPY --chmod=0444 package.json ./
COPY --chmod=0444 src/compat/LICENSE ./dist/src/compat/LICENSE
COPY --chmod=0444 snapshot/engine.py snapshot/service.py snapshot/prewarm.py snapshot/aggregate.py snapshot/quick.py ./
ENV PYTHONDONTWRITEBYTECODE=1 SQLITE_TMPDIR=/cache SNAPSHOT_SOCKET=/ipc/snapshot.sock
RUN node --version && python -c 'import service' && mkdir /ipc /cache && chown 1000:1000 /ipc /cache && chmod 700 /ipc /cache
USER 1000:1000
CMD ["node","dist/index.js","--with-worker"]
