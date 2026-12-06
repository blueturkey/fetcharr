FROM python:3.12-slim

# lftp = transfer engine (segmented/parallel); openssh-client for SFTP key auth
RUN apt-get update && apt-get install -y --no-install-recommends \
        lftp openssh-client ca-certificates tini iproute2 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY backend ./backend

EXPOSE 8080
ENTRYPOINT ["tini", "--"]
CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8080"]
