FROM python:3.12-slim
RUN apt-get update && apt-get install -y nodejs npm git
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY bot.py .
CMD ["python", "-u", "bot.py"]
