"""Check the local gateway without forwarding credentials through proxies or redirects."""
import json
import os
import urllib.error
import urllib.request
from pathlib import Path

MAX_RESPONSE = 64 * 1024


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def check():
    token = Path(os.environ['CORTEX_GATEWAY_TOKEN_FILE']).read_text('utf-8').strip()
    request = urllib.request.Request('http://127.0.0.1:8780/health',
                                     headers={'Authorization': 'Bearer ' + token})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(request, timeout=5) as response:
        raw = response.read(MAX_RESPONSE + 1)
    if len(raw) > MAX_RESPONSE: raise ValueError('Health response is too large')
    data = json.loads(raw)
    return isinstance(data, dict) and data.get('ok') is True


def main():
    try: return 0 if check() else 1
    except (OSError, ValueError, KeyError, urllib.error.URLError): return 1


if __name__ == '__main__': raise SystemExit(main())
