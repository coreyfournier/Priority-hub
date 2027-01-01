# The run_code sandbox: one short Python script per container, started by the runner (offload/runner) with no
# network, a read-only system, capped memory, time and processes, and no rights. Built by the runner on the GPU
# machine (again every week, without the cache, so system security fixes come in) and by the weekly scan on GitHub.
FROM python:3.13.13-slim

# the system's security fixes at every build
RUN apt-get update && apt-get upgrade -y --no-install-recommends && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /opt/sandbox/requirements.txt
RUN pip install --no-cache-dir --root-user-action=ignore -r /opt/sandbox/requirements.txt && rm -rf /root/.cache

# matplotlib's font cache, built now: the container's system is read-only when scripts run
ENV MPLCONFIGDIR=/opt/mpl MPLBACKEND=Agg PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
RUN mkdir -p /opt/mpl && python -c "import matplotlib.pyplot" && chmod -R a+rX /opt/mpl

COPY run.py /opt/sandbox/run.py
USER 65534:65534
WORKDIR /work
ENTRYPOINT ["python", "/opt/sandbox/run.py"]
