# syntax=docker/dockerfile:1
FROM node:22-alpine AS build
WORKDIR /build

# Phase 1 can start the topology before the Vue source lands.
RUN --mount=type=bind,source=.,target=/src \
    if [ -f /src/frontend/package.json ]; then \
        cp -R /src/frontend/. . && npm ci && npm run build && test -f dist/index.html; \
    else \
        mkdir dist && cp /src/infrastructure/docker/frontend-pending.html dist/index.html; \
    fi

FROM nginx:1.27-alpine
COPY infrastructure/docker/nginx.conf /etc/nginx/nginx.conf
COPY --from=build /build/dist/ /usr/share/nginx/html/
USER nginx
EXPOSE 8080
ENTRYPOINT []
CMD ["nginx", "-g", "daemon off;"]
