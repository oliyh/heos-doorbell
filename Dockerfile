FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
RUN find app -type f | sort | xargs cat | sha256sum | cut -c1-12 > VERSION
ENV DATA_DIR=/data PORT=8099 PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8099
CMD ["python", "-m", "app.main"]
