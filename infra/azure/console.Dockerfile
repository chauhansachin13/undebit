# Console served by Caddy on the same address as the API, so the build calls the API by relative paths.
# Build from the repository root:
#   docker build -f infra/azure/console.Dockerfile -t undebit-console .
FROM node:24-alpine AS build
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
ENV VITE_API_URL=""
RUN npm run build

FROM caddy:2-alpine
COPY infra/azure/Caddyfile /etc/caddy/Caddyfile
COPY --from=build /web/dist /srv
