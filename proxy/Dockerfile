# Slice 3 / #306: nginx-unprivileged — runs as uid 101 (non-root), listens on 8082/8443
# under host networking (proxy/nginx.conf); bridge/K8s configs keep 8080/8443
# since each has its own network namespace.
# nginxinc/nginx-unprivileged:1.30-alpine — digest-pinned; re-pin when bumping the tag.
FROM nginxinc/nginx-unprivileged:1.30-alpine@sha256:f5116ed4606f3eb015dd4a8e28cb9b351476dc0ad4bc6e9f93b19cec130cdf03

# Slice D / #300: patch base OS packages (openssl CVE-2026-31789 etc.), then install openssl
# for self-signed cert generation. The proxy terminates inbound TLS, so keep its openssl current.
# Must run as root for apk/openssl — switch back to nginx user afterwards.
USER root
RUN printf '%s\n' 'https://nginx.org/packages/alpine/v3.24/main' >> /etc/apk/repositories && \
    sed -i 's/^nginx=.*/nginx/; s/^nginx-module-geoip=.*/nginx-module-geoip/; s/^nginx-module-image-filter=.*/nginx-module-image-filter/; s/^nginx-module-njs=.*/nginx-module-njs/; s/^nginx-module-xslt=.*/nginx-module-xslt/' /etc/apk/world && \
    apk --no-cache upgrade && \
    apk add --no-cache openssl && \
    sed -i '/nginx\.org/d' /etc/apk/repositories && \
    rm -f /etc/nginx/*.apk-new /etc/nginx/conf.d/*.apk-new && \
    ln -sf /dev/stdout /var/log/nginx/access.log && \
    ln -sf /dev/stderr /var/log/nginx/error.log && \
    chown -R nginx:nginx /var/cache/nginx /etc/nginx/conf.d

# Remove default nginx config
RUN rm -f /etc/nginx/conf.d/default.conf

# Prepare /etc/nginx/ssl (writable by uid 101) and generate self-signed TLS
# cert/key at container startup when not mounted, never baking private keys into image layers.
RUN mkdir -p /etc/nginx/ssl && \
    chmod 700 /etc/nginx/ssl && \
    chown -R nginx:nginx /etc/nginx/ssl && \
    printf '%s\n' \
      '#!/bin/sh' \
      'set -eu' \
      'if [ ! -f /etc/nginx/ssl/server.key ] || [ ! -f /etc/nginx/ssl/server.crt ]; then' \
      '  openssl req -x509 -nodes -days 3650 \' \
      '    -newkey rsa:2048 \' \
      '    -keyout /etc/nginx/ssl/server.key \' \
      '    -out /etc/nginx/ssl/server.crt \' \
      '    -subj "/CN=bnk-forge/O=BNK-Forge/C=AU"' \
      '  chmod 644 /etc/nginx/ssl/server.crt' \
      '  chmod 600 /etc/nginx/ssl/server.key' \
      'fi' \
      'exec "$@"' \
      > /usr/local/bin/proxy-entrypoint.sh && \
    chmod 755 /usr/local/bin/proxy-entrypoint.sh

# Copy our proxy config
COPY nginx.conf /etc/nginx/conf.d/

# Drop back to the unprivileged nginx user (uid 101)
USER nginx

EXPOSE 8082 8443
ENTRYPOINT ["/usr/local/bin/proxy-entrypoint.sh"]
CMD ["nginx", "-g", "daemon off;"]
