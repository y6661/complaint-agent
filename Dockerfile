# Complaint Agent (V2.1). Build:  docker compose build    Run: docker compose up -d
# Optional extras at build time: --build-arg WITH_BACKUP=1 (cryptography for encrypted offsite backups),
#                                --build-arg WITH_ML=1 (scikit-learn / lightgbm; large).
FROM python:3.12-slim

ARG WITH_ML=0
ARG WITH_BACKUP=0
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATA_DIR=/data \
    CA_PACKAGED=1 \
    HOST=0.0.0.0 \
    PORT=8790

WORKDIR /app/server
COPY server/requirements.txt server/requirements-core-lock.txt server/requirements-backup.txt server/requirements-ml.txt ./
RUN pip install -r requirements.txt -c requirements-core-lock.txt \
 && if [ "$WITH_BACKUP" = "1" ]; then pip install -r requirements-backup.txt; fi \
 && if [ "$WITH_ML" = "1" ]; then pip install scikit-learn==1.9.1 lightgbm==4.7.0 numpy==2.5.5 scipy==1.18.1 joblib==1.6.0; fi

# Only what the service needs at runtime (no tests, no local data, no .env: see .dockerignore)
COPY server/app ./app
COPY server/admin ./admin
COPY server/knowledge ./knowledge
COPY server/mockdata ./mockdata
COPY server/rules.default.json ./rules.default.json
# B investigation kernel + engine (app/agent_b.py finds them under /app)
COPY b_core /app/b_core
COPY research/plan_b /app/research/plan_b

RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin ca \
 && mkdir -p /data && chown ca:ca /data
USER ca
VOLUME ["/data"]
EXPOSE 8790
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8790/health', timeout=4).status == 200 else 1)"
CMD ["sh", "-c", "exec python -m uvicorn app.main:app --host \"$HOST\" --port \"$PORT\""]
