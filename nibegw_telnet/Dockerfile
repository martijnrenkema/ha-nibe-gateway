FROM python:3.13-alpine

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

# Same nibe version as the Home Assistant nibe_heatpump integration, so the register maps match.
# paho-mqtt: the status sensor (MQTT discovery).
COPY requirements.txt /app/
RUN pip install --no-cache-dir -r /app/requirements.txt

# Gateway code (plab/), end-to-end test (tests/) and the app entry point.
COPY plab /app/plab
COPY tests /app/tests
COPY run.py status_sensor.py addon_smoke.py BUILD_COMMIT /app/

CMD ["python", "/app/run.py"]
