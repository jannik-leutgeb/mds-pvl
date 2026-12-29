"""Create the normal chat account. Runs inside the Open WebUI container after each start.

Open WebUI creates only the admin from its environment and then closes sign-up,
so the admin adds the account that people chat with. If it exists, nothing happens.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

API = "http://localhost:8080/api/v1/auths"
USER_EMAIL = os.environ["WEBUI_USER_EMAIL"]
USER_PASSWORD = os.environ["WEBUI_USER_PASSWORD"]
START_TIMEOUT = 300


def post(path, body, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(f"{API}/{path}", json.dumps(body).encode(), headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def wait_until_up():
    deadline = time.monotonic() + START_TIMEOUT
    while True:
        try:
            urllib.request.urlopen("http://localhost:8080/health", timeout=5).close()
            return
        except OSError:
            if time.monotonic() > deadline:
                sys.exit("Open WebUI did not start in time, the chat account is missing")
            time.sleep(1)


def main():
    wait_until_up()
    try:
        admin = post("signin", {"email": os.environ["WEBUI_ADMIN_EMAIL"], "password": os.environ["WEBUI_ADMIN_PASSWORD"]})
    except urllib.error.HTTPError as error:
        # the admin password was changed in the UI: the accounts are managed there
        print(f"admin sign-in failed ({error.code}), leaving the accounts as they are")
        return
    try:
        post("add", {"name": "User", "email": USER_EMAIL, "password": USER_PASSWORD, "role": "user"}, admin["token"])
        print(f"created {USER_EMAIL}")
    except urllib.error.HTTPError as error:
        detail = error.read().decode()
        if error.code != 400 or "already registered" not in detail:
            sys.exit(f"could not create {USER_EMAIL}: {error.code} {detail}")


main()
