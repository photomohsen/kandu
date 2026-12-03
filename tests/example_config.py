"""The example kandu.yaml, copied into a folder a test made, with its backup pointed into a test folder too.

The example's backup destination, ~/kandu-backups, is the real backup folder of whoever runs the tests. A test
that kept it would list that user's copies, so its result would depend on the machine (#164).
"""
import json
from pathlib import Path

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example" / "kandu.example.yaml"
DEFAULT_DESTINATION = "destination: ~/kandu-backups"


def copy_kandu_yaml(local, backups):
    """Writes the example kandu.yaml to `local`/kandu.yaml, with `backups` as the backup destination."""
    text = EXAMPLE.read_text(encoding="utf-8")
    if text.count(DEFAULT_DESTINATION) != 1:
        raise AssertionError(f"the example kandu.yaml no longer has one line {DEFAULT_DESTINATION!r}")
    text = text.replace(DEFAULT_DESTINATION, f"destination: {json.dumps(str(backups))}")
    (Path(local) / "kandu.yaml").write_text(text, encoding="utf-8")
