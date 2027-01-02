# Built-in Hermes

The opt-in runner uses Linux, systemd, Python 3.13+ with aiohttp 3.13+, Docker and Kopyo UID 1000. The broker controls Docker, so install the source and service as root in a directory only root can modify. Never give the web container the Docker socket.

1. Run `sandbox/build.sh` with HERMES_SOURCE and WHISPER_BASE pointing to the checkout and model snapshot in the script. Transfer the resulting image to the Docker host if needed.
2. Mount a dedicated 100 GiB scratch filesystem at `/var/lib/kopyo-work` before starting the service. The broker refuses to use the system disk. Install the project under `/opt/kopyo`. Put only ABLITERATOR_API_KEY in `/etc/kopyo-hermes.env` with mode 0600. Install `kopyo-hermes.service` under `/etc/systemd/system`, run `systemctl daemon-reload` and `systemctl enable --now kopyo-hermes`.
3. Include `docker-compose.hermes.yml` after the other Compose files. Start the broker before recreating Kopyo. Select Hermes sandbox as the default agent in ADM.
4. Check that the agent reaches get_request and reports progress. Stopping Kopyo drops the ACP stream. Active jobs restart in a fresh sandbox. To disable, choose another default, drain jobs, remove the override, recreate Kopyo and disable the service.

One sandbox at a time runs with three CPUs, 5 GiB of RAM and a private disk-backed workspace at `/work`. Allow for filesystem overhead and check free space before large transfers. Hermes session state uses a separate 512 MiB tmpfs under `/state`. This container shares the Docker host kernel. It can send data to public HTTPS servers. It has no access to personal Hermes settings or storage. The broker accepts up to 500 model requests per job with three in flight. ACP permits commands and edits inside the job only. Agent-facing loopback HTTP travels over Unix sockets to the internal ADM app. No browser or admin endpoints are exposed there.
