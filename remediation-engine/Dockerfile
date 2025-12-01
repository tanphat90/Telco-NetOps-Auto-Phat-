FROM python:3.9-slim
ENV PYTHONUNBUFFERED=1

# Cài đặt libs
RUN pip install --no-cache-dir docker requests

WORKDIR /app
COPY app.py .
CMD ["python", "app.py"]