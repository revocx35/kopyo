FROM python:3.13-slim-trixie

# ffmpeg plus the VAAPI drivers for Intel and AMD. Intel's encoder needs the non-free build of its driver.
# NVIDIA needs nothing here: the NVIDIA container toolkit mounts its libraries.
RUN sed -i 's/^Components: main$/Components: main non-free/' /etc/apt/sources.list.d/debian.sources \
 && apt-get update \
 && apt-get install -y --no-install-recommends tini ffmpeg mesa-va-drivers \
 && if [ "$(dpkg --print-architecture)" = amd64 ]; then \
      apt-get install -y --no-install-recommends intel-media-va-driver-non-free i965-va-driver; fi \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY licenses ./licenses
COPY kopyo ./kopyo
RUN python -m compileall -q kopyo \
 && useradd --uid 1000 --create-home --shell /usr/sbin/nologin kopyo \
 && install -d -o 1000 -g 1000 -m 700 /data && mkdir -p /media

# HOME: Kopyo may run as any uid, and nothing is kept there
ENV KOPYO_DATA_DIR=/data HOME=/tmp PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 1000:1000
EXPOSE 8460/tcp
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import os,ssl,urllib.request as u; u.urlopen('https://127.0.0.1:%s/api/health' % os.environ.get('KOPYO_HTTPS_PORT','8460'), context=ssl._create_unverified_context(), timeout=4)"
ENTRYPOINT ["tini", "--"]
CMD ["python", "-m", "kopyo"]
