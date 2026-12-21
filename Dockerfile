FROM python:3.11-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    FLASK_APP=run.py \
    UPLOAD_FOLDER=/var/lib/picturify/uploads

COPY requirements.txt requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN sed -i 's/\r$//' entrypoint.sh \
    && chmod +x entrypoint.sh \
    && addgroup --system appgroup \
    && adduser --system --ingroup appgroup --no-create-home appuser \
    && mkdir -p /var/lib/picturify/uploads /app/instance/uploads \
    && chown -R appuser:appgroup /var/lib/picturify /app/instance \
    && chmod 700 /var/lib/picturify /var/lib/picturify/uploads /app/instance /app/instance/uploads

USER appuser

EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/api/v1/health', timeout=3)" || exit 1

ENTRYPOINT ["./entrypoint.sh"]
