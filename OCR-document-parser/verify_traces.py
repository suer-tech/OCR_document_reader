"""Check the configured Langfuse instance without storing credentials in Git."""
import os
from urllib.parse import urlsplit

import requests


def main():
    host = os.environ["LANGFUSE_HOST"].rstrip("/")
    target = urlsplit(host)
    if not target.hostname or target.username or target.password or target.query or target.fragment:
        raise ValueError("Invalid LANGFUSE_HOST")
    if target.scheme != "https" and not (
        target.scheme == "http" and target.hostname in {"localhost", "127.0.0.1", "::1", "langfuse"}
    ):
        raise ValueError("Use HTTPS for remote Langfuse")
    auth = (os.environ["LANGFUSE_PUBLIC_KEY"], os.environ["LANGFUSE_SECRET_KEY"])
    response = requests.get(f"{host}/api/public/traces", auth=auth, timeout=15, allow_redirects=False)
    if response.status_code != 200:
        raise SystemExit(f"Langfuse returned HTTP {response.status_code}")
    print("Traces found:", len(response.json().get("data", [])))


if __name__ == "__main__":
    main()
