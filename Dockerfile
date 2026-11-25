FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY pricempire_mcp ./pricempire_mcp
RUN pip install --no-cache-dir .
# /data = Railway Volume mount path (SQLite lives there and survives redeploys)
ENV MCP_TRANSPORT=http PRICEMPIRE_MCP_HOME=/data PYTHONUNBUFFERED=1
CMD ["python", "-m", "pricempire_mcp.server"]
