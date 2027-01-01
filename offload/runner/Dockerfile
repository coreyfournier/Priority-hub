# The sandbox runner: takes code jobs from the NAS enricher and runs each in a new sandbox container (runner.py).
FROM python:3.13.13-slim
RUN apt-get update && apt-get upgrade -y --no-install-recommends && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /opt/runner/requirements.txt
RUN pip install --no-cache-dir --root-user-action=ignore -r /opt/runner/requirements.txt && rm -rf /root/.cache
COPY runner.py /opt/runner/runner.py
ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "/opt/runner/runner.py"]
