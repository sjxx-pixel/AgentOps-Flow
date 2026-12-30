FROM python:3.12-slim-trixie AS python
FROM jenkins/inbound-agent:jdk21

USER root
# Keep the demo on Python 3.12, with the official runtime's pip and venv.
COPY --from=python /usr/local/ /usr/local/
ENV AOF_PINNED_DEEPEVAL_VERSION="2.6.5" \
    AOF_PINNED_PROMPTFOO_VERSION="0.109.0"

ARG PIP_INDEX_URL="https://pypi.tuna.tsinghua.edu.cn/simple"
ARG NPM_REGISTRY="https://registry.npmjs.org"

# Pin deepeval 2.x transitive bounds (langchain<1.0, sentry-sdk<3.0) for Python 3.12 compatibility (ISS-021).
RUN apt-get update \
    && apt-get install -y --no-install-recommends git curl openssh-client ca-certificates util-linux nodejs npm \
       libbz2-1.0 libexpat1 libffi8 liblzma5 libreadline8t64 libsqlite3-0 libssl3t64 libuuid1 zlib1g \
    && rm -rf /var/lib/apt/lists/* \
    && usermod -u 1001 jenkins \
    && install -d -o jenkins -g jenkins /home/jenkins /home/jenkins/agent /home/jenkins/.cache /home/jenkins/.cache/pip /home/jenkins/.cache/uv /home/jenkins/.local/share/uv

RUN python3 -m venv /opt/aof-pybase \
    && /opt/aof-pybase/bin/pip install --no-cache-dir -i "${PIP_INDEX_URL}" "uv>=0.6" \
    && /opt/aof-pybase/bin/uv pip install --no-cache --python /opt/aof-pybase/bin/python \
       --index-url "${PIP_INDEX_URL}" \
       pytest==8.3.5 httpx==0.28.1 fastapi==0.115.12 pydantic==2.11.4 uvicorn==0.34.2 \
       "deepeval==${AOF_PINNED_DEEPEVAL_VERSION}" \
       "langchain<1.0" \
       "sentry-sdk<3.0" \
    && ln -sf /opt/aof-pybase/bin/uv /usr/local/bin/uv \
    && ln -sf /opt/aof-pybase/bin/uvx /usr/local/bin/uvx \
    && chmod -R a-w /opt/aof-pybase

RUN mkdir -p /opt/aof-nodebase \
    && PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1 \
       npm --prefix /opt/aof-nodebase --registry="${NPM_REGISTRY}" install --no-audit --no-fund --omit=dev \
       "promptfoo@${AOF_PINNED_PROMPTFOO_VERSION}" \
    && ln -sf /opt/aof-nodebase/node_modules/.bin/promptfoo /usr/local/bin/promptfoo \
    && chmod -R a-w /opt/aof-nodebase

ENV PATH="/opt/aof-pybase/bin:/opt/aof-nodebase/node_modules/.bin:${PATH}" PYTHONDONTWRITEBYTECODE=1
RUN git config --system --add safe.directory '*'
COPY --chmod=0755 agent-untrusted/entrypoint.sh /usr/local/bin/aof-inbound-agent
COPY --chmod=0555 agent-untrusted/aof_eval /opt/aof/aof_eval
COPY --chmod=0555 agent-untrusted/aof_eval_runner.py /opt/aof/aof_eval_runner.py
COPY --chmod=0555 common/aof_snapshot_fetch.py /opt/aof/aof_snapshot_fetch.py
USER jenkins
ENTRYPOINT ["/usr/local/bin/aof-inbound-agent"]
