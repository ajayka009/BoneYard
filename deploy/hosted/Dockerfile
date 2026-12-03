# BONE-YARD hosted demo image: one Core_Engine (Run_Mode SIM) per container.
# The container uses the in-process EmbeddedBroker, so no Mosquitto or MQTT port is needed.
# A separate Caddy container terminates TLS and provides shared Basic Auth for both apps.

FROM node:20-slim AS web
WORKDIR /src
COPY skeleton-core/ui_components/web/package*.json skeleton-core/ui_components/web/
RUN npm --prefix skeleton-core/ui_components/web ci
COPY app1-yard-dispatcher/ui/package*.json app1-yard-dispatcher/ui/
RUN npm --prefix app1-yard-dispatcher/ui ci
COPY app2-drone-dfr-utm/ui/package*.json app2-drone-dfr-utm/ui/
RUN npm --prefix app2-drone-dfr-utm/ui ci
COPY skeleton-core/ui_components/web/ skeleton-core/ui_components/web/
COPY app1-yard-dispatcher/ui/ app1-yard-dispatcher/ui/
COPY app2-drone-dfr-utm/ui/ app2-drone-dfr-utm/ui/
RUN npm --prefix skeleton-core/ui_components/web run build && npm --prefix app1-yard-dispatcher/ui run build && npm --prefix app2-drone-dfr-utm/ui run build

FROM python:3.12-slim
RUN pip install --no-cache-dir uv
WORKDIR /opt/boneyard
COPY pyproject.toml uv.lock ./
COPY skeleton-core/ skeleton-core/
COPY app1-yard-dispatcher/ app1-yard-dispatcher/
COPY app2-drone-dfr-utm/ app2-drone-dfr-utm/
RUN find /opt/boneyard -name "\._*" -delete
RUN uv sync --frozen --no-dev
COPY --from=web /src/skeleton-core/ui_components/web/dist skeleton-core/ui_components/web/dist
COPY --from=web /src/app1-yard-dispatcher/ui/dist app1-yard-dispatcher/ui/dist
COPY --from=web /src/app2-drone-dfr-utm/ui/dist app2-drone-dfr-utm/ui/dist
COPY deploy/hosted/entrypoint.sh /usr/local/bin/boneyard-entrypoint
RUN chmod 0755 /usr/local/bin/boneyard-entrypoint && useradd --system --home /opt/boneyard boneyard && chown -R boneyard /opt/boneyard
ENV BONEYARD_HOSTED=false
ENV BONEYARD_RUN_MODE=SIM
ENV BONEYARD_BROKER_MODE=embedded
EXPOSE 8000
USER boneyard
ENTRYPOINT ["/usr/local/bin/boneyard-entrypoint"]
