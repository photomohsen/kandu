"""A throwaway age key, made inside a test's own folder, and files sealed to it. Never a real key or secrets file."""
import os
import shutil
import subprocess
from pathlib import Path


def _age_dir():
    """The folder that holds both `age` and `age-keygen`, found before a test moves `$HOME`; None without them."""
    search = os.pathsep.join([os.environ.get("PATH", ""), os.path.expanduser("~/.local/bin")])
    age, keygen = shutil.which("age", path=search), shutil.which("age-keygen", path=search)
    if not age or not keygen or os.path.dirname(age) != os.path.dirname(keygen):
        return None
    return os.path.dirname(age)


AGE_DIR = _age_dir()
NO_AGE = "age and age-keygen are not installed"


def with_age(path):
    """`path` with the age tools' folder in front, for a test's own `PATH`."""
    return f"{AGE_DIR}{os.pathsep}{path}"


def make_key(folder):
    """Writes a new identity file in `folder`; returns (its path, its recipient)."""
    identity = Path(folder) / "identity.txt"
    subprocess.run([os.path.join(AGE_DIR, "age-keygen"), "-o", str(identity)], check=True, capture_output=True)
    recipient = subprocess.run([os.path.join(AGE_DIR, "age-keygen"), "-y", str(identity)], check=True,
                               capture_output=True, text=True).stdout.strip()
    return identity, recipient


def seal(text, recipient, target):
    """Seals `text` to `recipient` at `target`. The plaintext goes through a pipe, never a file."""
    sealed = subprocess.run([os.path.join(AGE_DIR, "age"), "-r", recipient], input=text.encode(), check=True,
                            capture_output=True).stdout
    Path(target).write_bytes(sealed)
    return Path(target)


def files_holding(folder, value, skip=()):
    """Every file under `folder`, but those in `skip`, whose bytes contain `value`."""
    found = []
    for path in Path(folder).rglob("*"):
        if path.is_file() and path not in skip and value.encode() in path.read_bytes():
            found.append(path)
    return found
