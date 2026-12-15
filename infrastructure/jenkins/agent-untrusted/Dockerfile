FROM python:3.12-slim-trixie AS python
FROM jenkins/inbound-agent:jdk21

USER root
# Keep the demo on Python 3.12, with the official runtime's pip and venv.
COPY --from=python /usr/local/ /usr/local/
RUN apt-get update \
    && apt-get install -y --no-install-recommends git curl util-linux nodejs npm \
       libbz2-1.0 libexpat1 libffi8 liblzma5 libreadline8t64 libsqlite3-0 libssl3t64 libuuid1 zlib1g \
    && rm -rf /var/lib/apt/lists/* \
    && usermod -u 1001 jenkins \
    && install -d -o jenkins -g jenkins /home/jenkins /home/jenkins/agent /home/jenkins/.cache /home/jenkins/.cache/pip /home/jenkins/.cache/uv /home/jenkins/.local/share/uv \
    && python3 -m venv /opt/aof-pybase \
    && /opt/aof-pybase/bin/pip install --no-cache-dir \
       -i https://pypi.tuna.tsinghua.edu.cn/simple \
       "uv>=0.6" \
       pytest==8.3.5 httpx==0.28.1 fastapi==0.115.12 pydantic==2.11.4 uvicorn==0.34.2 \
    && ln -sf /opt/aof-pybase/bin/uv /usr/local/bin/uv \
    && ln -sf /opt/aof-pybase/bin/uvx /usr/local/bin/uvx \
    && chmod -R a-w /opt/aof-pybase

ENV PATH="/opt/aof-pybase/bin:${PATH}" PYTHONDONTWRITEBYTECODE=1
RUN git config --system --add safe.directory '*'
COPY --chmod=0755 agent-untrusted/entrypoint.sh /usr/local/bin/aof-inbound-agent
COPY --chmod=0555 agent-untrusted/protected_eval_runner.py /opt/aof/protected_eval_runner.py
USER jenkins
ENTRYPOINT ["/usr/local/bin/aof-inbound-agent"]
