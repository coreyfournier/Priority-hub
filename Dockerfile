# NoteSearch indexer and MCP server (one image, two commands; see docker-compose.yml).
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MODELS_DIR=/opt/models \
    EMBED_OFFLINE=1 \
    HF_HOME=/tmp/hf \
    XDG_CACHE_HOME=/tmp/cache

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

# The embedding model for meaning-based search, baked in so the containers need no network at runtime
RUN python -c "from fastembed import TextEmbedding; TextEmbedding('BAAI/bge-small-en-v1.5', cache_dir='/opt/models')" \
 && chmod -R a+rX /opt/models

# Folders that named volumes mount on; a new volume takes the owner of the folder it is first mounted on
RUN useradd --system --uid 10001 app \
 && mkdir -p /data /published /enrich /enrich-published /hub /hub-data /hub-published /state \
 && chown app:app /enrich /enrich-published /hub-data /hub-published /state

COPY notesearch ./notesearch

USER app
EXPOSE 8765
CMD ["python", "-m", "notesearch.server"]
