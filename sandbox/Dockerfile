FROM python:3.14-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg chromium curl ca-certificates socat nodejs npm git && rm -rf /var/lib/apt/lists/*
RUN npm install -g agent-browser@0.25.3
COPY hermes /opt/hermes
RUN pip install --no-cache-dir -e '/opt/hermes[acp,mcp]' faster-whisper==1.2.1 beautifulsoup4==4.15.0 yt-dlp==2026.12.12
COPY whisper /opt/whisper
ENV HOME=/work HERMES_HOME=/work/.hermes AGENT_BROWSER_EXECUTABLE_PATH=/usr/bin/chromium AGENT_BROWSER_ARGS=--no-sandbox
RUN python -m compileall -q /opt/hermes/acp_adapter /opt/hermes/agent /opt/hermes/tools
COPY start.py /opt/start.py
RUN useradd -u 11001 -d /work -s /bin/sh sandbox && chmod -R a+rX /opt/whisper && chmod a+r /opt/start.py
USER 11001:11001
WORKDIR /work
ENTRYPOINT ["python","/opt/start.py"]
