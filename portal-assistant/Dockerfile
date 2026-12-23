FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY portal_assistant ./portal_assistant
# New named volumes take the owner of these directories.
RUN useradd --uid 10001 --user-group --no-create-home assistant \
    && mkdir /data /auth \
    && chown assistant:assistant /data /auth \
    && chmod 700 /data /auth
USER 10001:10001
# release.sh removes old images by this label.
LABEL uz.kolberg.service=portal-assistant
CMD ["python", "-m", "portal_assistant"]
