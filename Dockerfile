FROM --platform=$BUILDPLATFORM node:24-bookworm-slim AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY src/ ./src/
COPY index.ts tsconfig.json ./
RUN npm run build && npm prune --omit=dev --ignore-scripts --no-audit --no-fund && test -z "$(find node_modules -name '*.node' -print -quit)"

FROM node:24-bookworm-slim
WORKDIR /app
COPY --from=build /app/node_modules ./node_modules
COPY --from=build /app/dist ./dist
COPY package.json ./
COPY src/compat/LICENSE ./dist/src/compat/LICENSE
CMD ["node","dist/index.js"]
