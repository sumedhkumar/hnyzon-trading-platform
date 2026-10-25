# The throw-away container a rule runs in when HNYZON_RULE_ISOLATION=container (FR-M11-11).
# Build:  docker build -f deploy/rule-worker.Dockerfile -t hnyzon-rule-worker:latest .
# It contains the standard library, the worker script and nothing else: no application code, no keys, no network (the host starts it with --network none).
FROM python:3.12-slim
RUN useradd --system --uid 65534 --no-create-home nobody2 2>/dev/null || true
WORKDIR /app
COPY backend/app/rules/rule_worker.py /app/rule_worker.py
USER 65534:65534
ENTRYPOINT []
