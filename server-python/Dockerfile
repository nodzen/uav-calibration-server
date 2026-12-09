FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1
ENV WEB_DIR=/app/web
COPY server-python/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server-python/ .
COPY web/ ./web/
EXPOSE 8000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
