"""Check the public effects of the last deployment without private Actions access."""

import json
import os
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

HOSTING = "https://costit-service.web.app/data/current/manifest.json"
VERSION = "https://costit-service-default-rtdb.firebaseio.com/data_version.json"


def deployment_status(target, read):
    revision = target["data_revision"]
    storage = target["storage_version"]
    if not revision or not storage:
        raise ValueError("Missing crawler snapshot identity")
    hosted = read(HOSTING)
    if hosted["storage_version"] != storage or hosted["data_revision"] != revision:
        return "hosting_pending"
    # The private deploy updates both markers atomically. Only data_version is public.
    if read(VERSION) != revision:
        return "rtdb_pending"
    return "aligned"


def main():
    target = json.loads(Path("data/current/manifest.json").read_text(encoding="utf-8"))
    with requests.Session() as session:
        retries = Retry(total=2, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504))
        session.mount("https://", HTTPAdapter(max_retries=retries))

        def read(url):
            response = session.get(url, headers={"Cache-Control": "no-cache"}, timeout=15)
            response.raise_for_status()
            return response.json()

        status = deployment_status(target, read)

    print(f"deployment_status={status}")
    if "GITHUB_OUTPUT" in os.environ:
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            print(f"retry={str(status != 'aligned').lower()}", file=output)
    if "GITHUB_STEP_SUMMARY" in os.environ:
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
            print(f"- Unchanged catalog deployment: {status}", file=summary)


if __name__ == "__main__":
    main()
