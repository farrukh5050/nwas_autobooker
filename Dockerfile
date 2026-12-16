FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1 \
    ROLE=worker

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN useradd --create-home app
USER app

CMD ["python", "run_all.py"]
