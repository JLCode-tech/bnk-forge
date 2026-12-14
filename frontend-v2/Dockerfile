# =============================================================================
# BNK-Forge Frontend — Optimized Dockerfile
# =============================================================================
#
# OPT-001: BuildKit cache mounts for npm ci (~335MB node_modules).
# First build: full npm ci (~60-90s). Cached builds: ~5s (cache hit).
#
# syntax=docker/dockerfile:1

# Build stage
# node:22-alpine — digest-pinned; re-pin when bumping the tag.
FROM node:22-alpine@sha256:2dcba0c1231f6aeb65339ab6c76a46f4c1e5f697de5a48243abdcbf50edbc498 AS build
WORKDIR /app
# Copy VERSION file from repo root
COPY VERSION ./VERSION
# Copy package files first (changes less often → better layer caching)
COPY frontend-v2/package.json frontend-v2/package-lock.json ./
# OPT-001: BuildKit cache mount for npm — survives across builds
RUN --mount=type=cache,target=/root/.npm \
    npm ci
COPY frontend-v2/ .
# Clear VITE_API_URL so production build uses relative URLs via proxy
# This ensures the app works when accessed from any IP, not just localhost
ENV VITE_API_URL=""
ENV VITE_WS_URL=""
RUN npm run build

# Runtime stage — tiny nginx image (~40MB)
# Slice 3 / #306: nginx-unprivileged — runs as uid 101 (non-root), listens on 8080.
# nginxinc/nginx-unprivileged:1.30-alpine — digest-pinned; re-pin when bumping the tag.
FROM nginxinc/nginx-unprivileged:1.30-alpine@sha256:f5116ed4606f3eb015dd4a8e28cb9b351476dc0ad4bc6e9f93b19cec130cdf03
# Slice D / #300: patch base OS packages. The pinned base ships openssl 3.3.3-r0 with the
# CRITICAL CVE-2026-31789; `apk upgrade` pulls the fixed 3.3.7-r0 — keeps the Trivy CRITICAL gate green.
# Must run as root for apk — the image drops back to USER nginx after setup.
USER root
RUN printf '%s\n' 'https://nginx.org/packages/alpine/v3.24/main' >> /etc/apk/repositories && \
    sed -i 's/^nginx=.*/nginx/; s/^nginx-module-geoip=.*/nginx-module-geoip/; s/^nginx-module-image-filter=.*/nginx-module-image-filter/; s/^nginx-module-njs=.*/nginx-module-njs/; s/^nginx-module-xslt=.*/nginx-module-xslt/' /etc/apk/world && \
    apk --no-cache upgrade && \
    sed -i '/nginx\.org/d' /etc/apk/repositories && \
    rm -f /etc/nginx/*.apk-new /etc/nginx/conf.d/*.apk-new && \
    ln -sf /dev/stdout /var/log/nginx/access.log && \
    ln -sf /dev/stderr /var/log/nginx/error.log && \
    chown -R nginx:nginx /var/cache/nginx /etc/nginx/conf.d
RUN rm -f /etc/nginx/conf.d/default.conf
COPY frontend-v2/nginx.conf /etc/nginx/conf.d/
COPY --from=build /app/dist /usr/share/nginx/html/
COPY frontend-v2/docker/99-brand-config.sh /docker-entrypoint.d/99-brand-config.sh
RUN chmod +x /docker-entrypoint.d/99-brand-config.sh
# Restore nginx file ownership so uid 101 can serve files
RUN chown -R nginx:nginx /usr/share/nginx/html
# Drop back to the unprivileged nginx user (uid 101)
USER nginx
EXPOSE 8080
CMD ["nginx", "-g", "daemon off;"]
