import json
import os
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests
import yaml

from scripts import check_deployment as check

TARGET = {"storage_version": "2026-12-28", "data_revision": "new"}


@pytest.mark.parametrize(
    "hosted, marker, status",
    [
        (TARGET, "new", "aligned"),
        (TARGET, "old", "rtdb_pending"),
        (dict(TARGET, data_revision="old"), "new", "hosting_pending"),
        (dict(TARGET, storage_version="older"), "new", "hosting_pending"),
    ],
)
def test_unchanged_decision(monkeypatch, tmp_path, hosted, marker, status):
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    monkeypatch.chdir(tmp_path)
    Path("data/current").mkdir(parents=True)
    Path("data/current/manifest.json").write_text(json.dumps(TARGET))
    values = {check.HOSTING: hosted, check.VERSION: marker}

    def get(self, url, **kwargs):
        response = Mock()
        response.json.return_value = values[url]
        return response

    monkeypatch.setattr(requests.Session, "get", get)
    check.main()
    assert output.read_text().strip() == ("retry=false" if status == "aligned" else "retry=true")
    assert status in (tmp_path / "summary").read_text()


def test_unavailable_is_not_a_confirmed_mismatch():
    with pytest.raises(requests.Timeout):
        check.deployment_status(TARGET, Mock(side_effect=requests.Timeout))


@pytest.mark.parametrize("retry", ["true", "false"])
@pytest.mark.parametrize("http_status", [204, 403, 503])
def test_dispatch_payload_without_network(tmp_path, retry, http_status):
    workflow = yaml.safe_load(Path(".github/workflows/crawl.yml").read_text())
    steps = workflow["jobs"]["crawl"]["steps"]
    dispatch = next(s for s in steps if s["name"] == "Dispatch private deployment workflow")
    assert "steps.deployment.outputs.retry == 'true'" in dispatch["if"]
    # A rejected or ambiguous POST must not be repeated in the same crawl.
    curl = tmp_path / "curl"
    curl.write_text("""#!/bin/bash
echo "${!#}" >> "$TMPDIR/requests"
echo "$HTTP_STATUS"
""")
    curl.chmod(0o755)
    result = subprocess.run(
        ["bash", "-c", dispatch["run"]],
        env=dict(
            PATH=f"{tmp_path}:{os.environ['PATH']}",
            TMPDIR=str(tmp_path),
            HTTP_STATUS=str(http_status),
            TOKEN="test",
            PRIVATE_REPO="test/private",
            PUBLIC_REPO="test/crawler",
            PUBLIC_SHA="abc",
            RETRY_UNCHANGED=retry,
        ),
        text=True,
        capture_output=True,
    )
    assert (result.returncode == 0) == (http_status == 204), result.stderr
    (request,) = (tmp_path / "requests").read_text().splitlines()
    event = json.loads(request)
    assert event["event_type"] == "crawler_data_updated"
    payload = event["client_payload"]
    manifest = json.loads(Path("data/current/manifest.json").read_text())
    assert payload["retry_unchanged"] is (retry == "true")
    assert payload["public_sha"] == "abc"
    assert payload["data_version"] == manifest["storage_version"]
    assert payload["data_revision"] == manifest["data_revision"]


@pytest.mark.parametrize("failure_url", [check.HOSTING, check.VERSION])
def test_failed_read_never_emits_dispatch_decision(tmp_path, monkeypatch, failure_url):
    output = tmp_path / "output"
    output.touch()
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.chdir(tmp_path)
    Path("data/current").mkdir(parents=True)
    Path("data/current/manifest.json").write_text(json.dumps(TARGET))

    def get(self, url, **kwargs):
        response = Mock()
        response.json.return_value = TARGET
        if url == failure_url:
            response.raise_for_status.side_effect = requests.HTTPError("503")
        return response

    monkeypatch.setattr(requests.Session, "get", get)
    with pytest.raises(requests.HTTPError):
        check.main()
    assert output.read_text() == ""


def test_pending_deployment_stops_retrying_after_recovery():
    live = {check.HOSTING: dict(TARGET, data_revision="old"), check.VERSION: "old"}
    assert check.deployment_status(TARGET, live.get) == "hosting_pending"
    live[check.HOSTING] = TARGET
    assert check.deployment_status(TARGET, live.get) == "rtdb_pending"
    live[check.VERSION] = TARGET["data_revision"]
    assert check.deployment_status(TARGET, live.get) == "aligned"
