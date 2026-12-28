"""Phone push notifications through Firebase Cloud Messaging (HTTP v1). Optional.

Set ONE of these environment variables on the server (Firebase console -> Project settings -> Service accounts):
  FCM_SERVICE_ACCOUNT       the whole JSON of the service-account key, or
  FCM_SERVICE_ACCOUNT_FILE  the path of that JSON file.
Without them (or without the packages in requirements.txt) nothing is sent and the rest of the server works as before.
Never put the key into the game or into a public repository.
"""
import json
import os

SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
_session = None
_project = ""


def _setup():
    global _session, _project
    raw = os.environ.get("FCM_SERVICE_ACCOUNT", "")
    path = os.environ.get("FCM_SERVICE_ACCOUNT_FILE", "")
    if not raw and not path:
        return False
    try:
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account
        if not raw:
            with open(path, encoding="utf-8") as f:
                raw = f.read()
        info = json.loads(raw)
        cred = service_account.Credentials.from_service_account_info(info, scopes=[SCOPE])
        _session, _project = AuthorizedSession(cred), info["project_id"]
        return True
    except Exception as e:                      # wrong key or missing package: say why, keep the server running
        print("push is off:", e)
        return False


enabled = _setup()


def send(token, title, body, ttl="120s"):
    """Blocking. Returns False when the token is dead and should be forgotten."""
    if not enabled:
        return True
    msg = {"message": {"token": token, "notification": {"title": title, "body": body},
                       "android": {"priority": "HIGH", "ttl": ttl}}}
    try:
        r = _session.post("https://fcm.googleapis.com/v1/projects/%s/messages:send" % _project, json=msg, timeout=10)
        if r.status_code != 200:
            print("push failed:", r.status_code, r.text[:200])
        return r.status_code != 404             # 404 UNREGISTERED: the app was removed
    except Exception as e:
        print("push failed:", e)
        return True
