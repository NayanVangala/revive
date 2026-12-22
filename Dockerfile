FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg python3-pil \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY server.py README.md ./
COPY scripts ./scripts
COPY revive ./revive
COPY web ./web
ENV HOST=0.0.0.0 PORT=8766 REVIVE_DATA_DIR=/app/data
VOLUME ["/app/data"]
EXPOSE 8766
CMD ["python3", "server.py"]
