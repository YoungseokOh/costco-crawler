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
def test_dispatch_payload_without_network(retry):
    workflow = yaml.safe_load(Path(".github/workflows/crawl.yml").read_text())
    steps = workflow["jobs"]["crawl"]["steps"]
    dispatch = next(s for s in steps if s["name"] == "Dispatch private deployment workflow")
    assert "steps.deployment.outputs.retry == 'true'" in dispatch["if"]
    script = dispatch["run"].split('response_file="$(mktemp)"')[0]
    assert "curl" not in script
    result = subprocess.run(
        ["bash", "-c", script + '\necho "$payload"'],
        env=dict(
            PATH=os.environ["PATH"],
            TOKEN="test",
            PUBLIC_REPO="test/crawler",
            PUBLIC_SHA="abc",
            RETRY_UNCHANGED=retry,
        ),
        text=True,
        capture_output=True,
        check=True,
    )
    payload = json.loads(result.stdout)["client_payload"]
    manifest = json.loads(Path("data/current/manifest.json").read_text())
    assert payload["retry_unchanged"] is (retry == "true")
    assert payload["public_sha"] == "abc"
    assert payload["data_version"] == manifest["storage_version"]
    assert payload["data_revision"] == manifest["data_revision"]
