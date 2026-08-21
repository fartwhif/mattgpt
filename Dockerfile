FROM python:3.11-slim

RUN pip install --no-cache-dir fastapi uvicorn jinja2 docker pyyaml python-dotenv

WORKDIR /app
COPY . .

EXPOSE 8000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
