import json
import os
import stat
from pathlib import Path

import pytest

from relay.account_pool import AccountStore
from relay.image_api import _write_json
from relay.private_json import write_private_json


@pytest.mark.skipif(os.name == "nt", reason="POSIX creation/access modes")
@pytest.mark.parametrize("kind", ["accounts", "image-api"])
def test_private_before_secret_serialization(tmp_path, monkeypatch, kind):
    target = tmp_path / "private" / f"{kind}.json"
    value = {"key": "synthetic-not-a-credential"}
    original_dump = json.dump
    observed = []

    def observing_dump(value, stream, **kwargs):
        observed.append(stat.S_IMODE(os.fstat(stream.fileno()).st_mode))
        original_dump(value, stream, **kwargs)

    monkeypatch.setattr(json, "dump", observing_dump)
    old_umask = os.umask(0)
    try:
        if kind == "accounts":
            AccountStore(target)._write_payload_sync(value)
        else:
            _write_json(target, value)
    finally:
        os.umask(old_umask)
    assert observed == [0o600]
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    assert json.loads(target.read_text()) == value


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_old_predictable_tmp_is_never_followed(tmp_path):
    target = tmp_path / "accounts.json"
    unrelated = tmp_path / "unrelated"
    unrelated.write_text("unchanged")
    target.with_suffix(".json.tmp").symlink_to(unrelated)
    write_private_json(target, {"accounts": []})
    assert unrelated.read_text() == "unchanged"
    assert json.loads(target.read_text()) == {"accounts": []}


@pytest.mark.parametrize("failure", ["partial-serialization", "replace"])
def test_failed_secret_write_preserves_previous_file_and_removes_temporary(
    tmp_path, monkeypatch, failure
):
    target = tmp_path / "accounts.json"
    write_private_json(target, {"before": True})

    def fail_replace(src, dst):
        assert Path(src).parent == target.parent and Path(dst) == target
        raise OSError("simulated disk fault")

    if failure == "replace":
        monkeypatch.setattr(os, "replace", fail_replace)
    value = {"partial": "synthetic", "end": object() if failure != "replace" else 1}
    with pytest.raises((OSError, TypeError)):
        write_private_json(target, value)
    assert list(tmp_path.iterdir()) == [target]
    assert json.loads(target.read_text()) == {"before": True}
