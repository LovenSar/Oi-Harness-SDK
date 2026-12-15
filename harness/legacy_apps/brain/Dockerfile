FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONUTF8=1 \
    TIKTOKEN_CACHE_DIR=/opt/token-cache AOVS_DATA=/data
WORKDIR /opt/aovs
COPY requirements-docker.txt requirements-optional.txt ./
RUN pip install --no-cache-dir -r requirements-docker.txt \
 && mkdir -p /opt/token-cache \
 && python -c "import tiktoken; tiktoken.get_encoding('o200k_base'); tiktoken.get_encoding('cl100k_base')" \
 && chmod -R a+rX /opt/token-cache \
 && groupadd --gid 10001 aovs \
 && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin aovs \
 && mkdir -p /data && chown 10001:10001 /data
RUN mkdir -p /opt/build-info && pip freeze --all > /opt/build-info/python-packages.txt
COPY --chown=10001:10001 . .
USER 10001:10001
EXPOSE 8765
STOPSIGNAL SIGTERM
CMD ["python", "deployment/container_entrypoint.py"]
