FROM python:3.12-slim

ARG VERSION=0.1.8

LABEL org.opencontainers.image.title="GitHub PR Agent" \
      org.opencontainers.image.description="Automated GitHub pull request monitoring, branch updates, squash merging and optional Slack notifications through MCP." \
      org.opencontainers.image.source="https://github.com/juturu-loknath/github-pr-agent" \
      org.opencontainers.image.version="${VERSION}"

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . ./
RUN chmod +x watch.sh stop.sh cleanup.sh

ENTRYPOINT ["python", "server.py"]
