# Image of the android-promote Cloud Run job. Built by `.github/android-builder/promote --deploy`,
# which copies .github/scripts/play_release.py next to this file.
FROM python:3.12-slim
COPY play_release.py /app/play_release.py
ENV PLAY_TOKEN_SOURCE=metadata \
    PLAY_CONFIRM_REQUIRED=1 \
    PLAY_ALLOWED_COMMANDS=promote,status \
    PYTHONUNBUFFERED=1
USER nobody
ENTRYPOINT ["python3", "-I", "/app/play_release.py"]
