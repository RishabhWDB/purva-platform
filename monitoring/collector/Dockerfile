FROM python:3.13-slim
RUN pip install --no-cache-dir --timeout 60 --retries 10 "psycopg[binary]==3.2.*" \
 && useradd --system --uid 10001 collector
COPY collector.py /app/collector.py
USER collector
EXPOSE 9100
CMD ["python", "-u", "/app/collector.py"]
