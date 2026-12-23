# Context: this directory; release.sh puts the copy of the portal code into code/.
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN apt-get update \
    && apt-get install -y --no-install-recommends ripgrep \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir openpyxl==3.1.5
RUN useradd --uid 10002 --user-group --no-create-home shell
COPY server.py /app/server.py
# Owned by root: the user of the container only reads it.
COPY code /code
WORKDIR /work
USER 10002:10002
# release.sh removes old images by this label.
LABEL uz.kolberg.service=portal-assistant
CMD ["python", "/app/server.py"]
