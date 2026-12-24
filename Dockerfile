FROM python:3.13-slim

RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin haraj \
    && install -d -o haraj -g haraj -m 700 /data

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
COPY haraj ./haraj
RUN pip install --no-cache-dir --disable-pip-version-check .

USER haraj
WORKDIR /data
ENV PYTHONUNBUFFERED=1 \
    HARAJ_MCP_TRANSPORT=http \
    HARAJ_MCP_HOST=0.0.0.0 \
    HARAJ_MCP_PORT=8000 \
    HARAJ_SESSION_FILE=/data/session.json
EXPOSE 8000
VOLUME /data
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"]
ENTRYPOINT ["haraj-mcp"]
