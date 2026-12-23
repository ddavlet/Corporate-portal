FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN useradd --uid 10003 --user-group --no-create-home fetch
# Owned by root: the user of the container only reads it.
COPY server.py guard.py page.py /app/
WORKDIR /app
USER 10003:10003
# release.sh removes old images by this label.
LABEL uz.kolberg.service=portal-assistant
CMD ["python", "/app/server.py"]
