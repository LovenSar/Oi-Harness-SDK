"""Health observation, not a container restart policy."""
import json
import math
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

MAX_RESPONSE = 64 * 1024


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def check():
    root = Path(os.getenv('AOVS_DATA', '/data'))
    port = int(os.getenv('AOVS_INTERNAL_PORT', '8765'))
    if not 1 <= port <= 65535: return False
    with (root / 'runtime' / 'heartbeat.json').open('rb') as stream:
        raw = stream.read(MAX_RESPONSE + 1)
    if len(raw) > MAX_RESPONSE: return False
    heartbeat = json.loads(raw)
    if not isinstance(heartbeat, dict): return False
    now = time.time()
    for key in ('updated_epoch', 'scheduler_last_success'):
        stamp = heartbeat.get(key)
        if (type(stamp) not in (int, float) or not math.isfinite(stamp)
                or not -5 <= now - stamp <= 180):
            return False
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open('http://127.0.0.1:' + str(port) + '/health', timeout=5) as response:
        raw = response.read(MAX_RESPONSE + 1)
    if len(raw) > MAX_RESPONSE: return False
    data = json.loads(raw)
    return isinstance(data, dict) and data.get('status') == 'ok'


def main():
    try: return 0 if check() else 1
    except (OSError, ValueError, OverflowError, urllib.error.URLError): return 1


if __name__ == '__main__': raise SystemExit(main())
