FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app
COPY backend/ backend/
COPY index.html index.html

EXPOSE 8000

CMD ["python", "-m", "backend.app"]
