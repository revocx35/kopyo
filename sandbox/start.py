"""Unprivileged entry point. The three sockets are the only routes out of the network namespace."""
import json
import os
import socket
import subprocess
import time
from pathlib import Path

for port, name in [(8460, 'adm'), (8181, 'provider'), (8182, 'web')]:
    listener = subprocess.Popen(['socat', f'TCP4-LISTEN:{port},bind=127.0.0.1,reuseaddr,fork', f'UNIX-CONNECT:/links/{name}'],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    for attempt in range(100):
        if listener.poll() is not None:
            raise SystemExit("Local listener exited")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                break
        except OSError:
            time.sleep(0.05)
    else:
        raise SystemExit("Local listener timed out")
for key in ('HTTPS_PROXY', 'HTTP_PROXY'):
    os.environ[key] = os.environ[key.lower()] = 'http://127.0.0.1:8182'
os.environ['NO_PROXY'] = os.environ['no_proxy'] = '127.0.0.1,localhost'
os.environ['AGENT_BROWSER_PROXY'] = os.environ['HTTPS_PROXY']
home = Path(os.environ['HERMES_HOME'])
home.mkdir()
os.environ['ABLITERATOR_API_KEY'] = 'job-local'
(home / 'config.yaml').write_text(json.dumps({
    'model': {'provider': 'abliterator', 'default': 'deepseek-v4.1-flash-abliterated'},
    'providers': {'abliterator': {'base_url': 'http://127.0.0.1:8181/v1', 'key_env': 'ABLITERATOR_API_KEY',
                                  'api_mode': 'chat_completions'}},
    'terminal': {'backend': 'local', 'cwd': '/work'},
    'approvals': {'mode': 'off'},
}))
os.execvp('hermes-acp', ['hermes-acp'])
