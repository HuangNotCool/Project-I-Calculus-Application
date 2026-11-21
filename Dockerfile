FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    texlive-latex-base \
    texlive-latex-recommended \
    texlive-fonts-recommended \
    texlive-pictures \
    tex-gyre \
    texlive-latex-extra \
    texlive-lang-other \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Tạo user không đặc quyền (non-root) để tuân thủ nguyên tắc Least Privilege
RUN useradd -m -u 1000 appuser && \
    mkdir -p /app/instance /app/exports && \
    chown -R appuser:appuser /app

COPY --chown=appuser:appuser . .

ENV PYTHONUNBUFFERED=1 \
    APP_HOST=0.0.0.0 \
    APP_PORT=5000 \
    FLASK_DEBUG=0 \
    LOG_FORMAT=json \
    GIAITICH_EXPORT_DIR=/app/exports

USER appuser

EXPOSE 5000

CMD ["python", "app.py"]
