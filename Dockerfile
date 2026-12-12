FROM python:3.12-slim
WORKDIR /app
ARG INSTALL_LOCAL_MODELS=false
COPY requirements*.txt ./
RUN if [ "$INSTALL_LOCAL_MODELS" = true ]; then \
      pip install --no-cache-dir -r requirements-models.txt && python -m spacy download en_core_web_sm; \
    else pip install --no-cache-dir -r requirements.txt; fi
COPY main.py alembic.ini ./
COPY migrations migrations
COPY trustdesk trustdesk
COPY data data
