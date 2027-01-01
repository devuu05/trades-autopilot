FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app app
COPY run.py .
ENV HOST=0.0.0.0 DATABASE_PATH=/data/autopilot.db
VOLUME /data
EXPOSE 8100
CMD ["python", "run.py"]
