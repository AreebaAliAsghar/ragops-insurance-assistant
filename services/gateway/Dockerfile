# API gateway image: plain Nginx with our load-balancing config.
# Build from the repository root:  docker build -f services/gateway/Dockerfile .
FROM nginx:1.27-alpine

COPY services/gateway/nginx.conf /etc/nginx/conf.d/default.conf

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
  CMD wget -q -O- http://127.0.0.1/health || exit 1
