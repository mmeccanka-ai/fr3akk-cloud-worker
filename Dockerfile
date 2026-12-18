FROM python:3.12-slim

# Non-root user UID 1000 (required by Hugging Face Spaces, compatible with Render & Koyeb)
RUN useradd -m -u 1000 user

ENV HOME=/home/user \
    PATH="/home/user/.local/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=7860 \
    DATA_DIR=/app/data

WORKDIR /app

COPY --chown=user:user requirements.txt ./
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

COPY --chown=user:user app/ ./app/
COPY --chown=user:user launcher.py config.example.json ./

RUN mkdir -p /app/data && chown -R user:user /app

USER user

EXPOSE 7860

CMD ["python", "-m", "app.main", "--run"]
