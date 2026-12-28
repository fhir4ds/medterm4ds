# terminology-demo — HF Docker Space for medterm4ds operations.
#
# Build context: THIS DIRECTORY (deploy/hf-spaces/terminology-demo, or the
# root of the HF Space repo, which contains the same files):
#   docker build -t terminology-demo deploy/hf-spaces/terminology-demo
# medterm4ds is pip-installed from PyPI at a pinned release version, so the
# image needs no repo sources in the build context.
#
# Runtime volumes (read-only):
#   /data/lookup.duckdb      CPT-excluded lookup DB (deploy/scripts/export_lookup_db_public.py)
#   /data/cache              terminology release root, containing
#                            terminology/<release>/{canonical,lexical,semantic,model}

FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        libgomp1 libffi-dev curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt \
    && pip install --no-cache-dir \
        https://github.com/explosion/spacy-models/releases/download/en_core_web_sm-3.8.0/en_core_web_sm-3.8.0-py3-none-any.whl

# medterm4ds v0.0.18 from PyPI (the DuckDB range that follows fhir4ds; the
# hierarchy no longer fail or invert on lookup.duckdb; the
# OMOP code -> concept_id map builder and
# the wider athena $translate that athena_concept_map.py imports; everything
# of v0.0.15: validated arguments at every boundary, FHIR request-body and
# advertised-address repairs, stage-then-swap cache repairs).
RUN pip install --no-cache-dir "medterm4ds[fhir,search,extraction]==0.0.18"

# Bake the pinned GLiNER NER weights into the image so /extract needs no
# runtime download (pinned revision from services/extraction.py).
RUN python - <<'EOF'
from huggingface_hub import snapshot_download
from medterm4ds.services.extraction import DEFAULT_NER_MODEL, DEFAULT_NER_MODEL_REVISION
snapshot_download(DEFAULT_NER_MODEL, revision=DEFAULT_NER_MODEL_REVISION, local_dir='/app/models/gliner')
print('GLiNER weights baked to /app/models/gliner')
EOF
ENV MEDTERM4DS_NER_MODEL=/app/models/gliner \
    MEDTERM4DS_NER_MODEL_REVISION= \
    HF_HUB_OFFLINE=0

# Data layout: volume mounts when attached (preferred); otherwise fetched
# at container start from the private lookup dataset + public terminology
# repo (see startup_data.py) — never baked into the public image.
ENV MEDTERM4DS_DB=/data/lookup.duckdb \
    MEDTERM4DS_CACHE_DIR=/data/cache \
    MEDTERM4DS_MEMORY_PROFILE=low \
    DEMO_DB_THREADS=2 \
    DEMO_PROVISION_DATA=true

COPY athena_concept_map.py /app/athena_concept_map.py
COPY origin_allowlist.py /app/origin_allowlist.py
COPY demo_app.py /app/demo_app.py
COPY startup_data.py /app/startup_data.py

EXPOSE 7860

HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=5 \
    CMD curl -sf http://localhost:7860/health || exit 1

CMD ["python", "demo_app.py"]
