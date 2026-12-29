"""Keeps server data over restarts: Upstash Redis (free) if configured, else a folder (PROFILES_FILE), else nothing."""
import base64, gzip, json, os, urllib.request

URL = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
FILE = os.environ.get("PROFILES_FILE", "")
enabled = bool((URL and TOKEN) or FILE)


def _redis(*cmd):
    req = urllib.request.Request(URL, json.dumps(cmd).encode(), {"Authorization": "Bearer " + TOKEN})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)["result"]


def _path(key):
    return FILE if key == "profiles" else FILE + "." + key


def load(key):
    """None = nothing saved yet. Errors are raised, so that real data is never overwritten by an empty start."""
    if URL and TOKEN:
        v = _redis("GET", "snake:" + key)
        return None if v is None else json.loads(gzip.decompress(base64.b64decode(v)))
    try:
        with open(_path(key), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def save(key, text):
    if URL and TOKEN:
        _redis("SET", "snake:" + key, base64.b64encode(gzip.compress(text.encode())).decode())
    elif FILE:
        with open(_path(key) + ".tmp", "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(_path(key) + ".tmp", _path(key))
