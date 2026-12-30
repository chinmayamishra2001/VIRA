# VIRA: Teams bot + web app (/app), flipbooks, access requests, app feedback.
# Linux image: Word/PowerPoint files are converted with LibreOffice; SQL Server through ODBC Driver 18.
#
#   docker build -t vira .
#   docker run --env-file .env -p 8082:8082 -v vira-data:/data vira
#
# Settings come from the environment (an env file or the orchestrator's secrets), never from a .env baked into the image.

FROM python:3.13-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DEBIAN_FRONTEND=noninteractive

# System packages:
#  - msodbcsql18 + unixodbc: SQL Server driver for pyodbc
#  - LibreOffice (writer, impress; no GUI): Word/PowerPoint -> PDF for flipbooks
#  - fonts: metric-compatible replacements for Calibri/Cambria/Arial/Times so converted documents keep their layout
#  - tzdata: local times in emails and pages (TZ below)
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl gnupg tzdata unixodbc \
        libreoffice-writer-nogui libreoffice-impress-nogui \
        fonts-dejavu-core fonts-liberation2 fonts-crosextra-carlito fonts-crosextra-caladea \
 && curl -fsSL https://packages.microsoft.com/keys/microsoft.asc | gpg --dearmor -o /usr/share/keyrings/microsoft-prod.gpg \
 && curl -fsSL https://packages.microsoft.com/config/debian/12/prod.list -o /etc/apt/sources.list.d/mssql-release.list \
 && apt-get update \
 && ACCEPT_EULA=Y apt-get install -y --no-install-recommends msodbcsql18 \
 && apt-get purge -y gnupg && apt-get autoremove -y \
 && rm -rf /var/lib/apt/lists/*

# A normal user: VIRA doesn't need root. Its files (flipbooks, web chat uploads) go to /data (mount a volume there).
RUN useradd --create-home --uid 10001 vira \
 && mkdir -p /data/flipbooks /data/webchat_files \
 && chown -R vira:vira /data

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

# The local embedding model for "recall past chats" (~35 MB). Without it VIRA only matches past chats by shared words.
# Before COPY . . so it is downloaded again only when embeddings.py or requirements.txt changes. The folder is given
# because the settings (config.py) don't exist at build time. Loading it here stops the build if the model can't be used.
COPY embeddings.py .
RUN python -c "from pathlib import Path; import embeddings as e; e.LocalModel(e.download(Path('/app/models') / e.LOCAL_MODEL))"

COPY --chown=vira:vira . .

# Reimbursements: the receipt reader's models come with rapidocr. Loading them here stops the build if they can't be used.
RUN python -c "import reimbursement_ocr; reimbursement_ocr.engine()"

ENV HOST=0.0.0.0 \
    PORT=8082 \
    FLIPBOOK_STORAGE=/data/flipbooks \
    WEBCHAT_STORAGE=/data/webchat_files \
    LIBREOFFICE_PATH=/usr/bin/soffice \
    TZ=Africa/Lagos \
    HOME=/home/vira

USER vira
VOLUME ["/data"]
EXPOSE 8082

# Healthy when VIRA answers on its port ("/" redirects to /app; no sign-in or outside call needed).
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import http.client,os,sys; c=http.client.HTTPConnection('127.0.0.1', int(os.environ.get('PORT','8082')), timeout=4); c.request('GET','/'); sys.exit(0 if c.getresponse().status < 500 else 1)"

CMD ["python", "app.py"]
