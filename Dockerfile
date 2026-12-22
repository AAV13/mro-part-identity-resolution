# Python 3.12 rather than 3.13+: PyTorch and several data wheels lag the newest
# release, and this project was built and measured on 3.12.
FROM python:3.12-slim

# DuckDB reads the raw extract with its own CSV reader, so no system build tools
# are needed. git is included only so the container can report its own revision
# alongside a measurement.
RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Dependencies first, in their own layer: requirements change far less often
# than the scripts, so a code edit does not reinstall the world.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Only the code goes in the image. The raw extract is roughly 8.5 GB and the
# built database several hundred megabytes; both are mounted at run time, so the
# image stays small and no catalogue data is ever baked into a layer.
COPY scripts/ ./scripts/

# Unbuffered output, so a long evaluation run reports progress as it goes rather
# than in one block when the container exits.
ENV PYTHONUNBUFFERED=1

# No ENTRYPOINT. Every script in this project is a separate deliberate
# operation - build the subset, derive the edges, run an evaluation - and a
# default command would invite running the wrong one.
CMD ["python", "-c", "print('specify a script, e.g. python scripts/eval_harness.py')"]
