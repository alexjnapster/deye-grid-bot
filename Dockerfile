FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY deye_client.py history.py charge.py schedule.py cards.py smart.py airalert.py weather.py stations.py anker_reader.py safeio.py settings.py inbox.py backup.py webapp.py miniapp.html bot.py ./
# All state (history, schedule, charge backup, invites, live.json) sits next to STATE_FILE on the volume.
ENV STATE_FILE=/data/state.json HISTORY_FILE=/data/history.db SCHEDULE_FILE=/data/schedule.json
VOLUME /data
CMD ["python", "bot.py"]
