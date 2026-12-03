"""Save the user's local API credential for the already running task worker."""
from getpass import getpass
import json
from tempfile import NamedTemporaryFile
from pathlib import Path
import sys

# Support direct execution from any working directory.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from guanwei.config import LOCAL_CREDENTIALS

if __name__ == "__main__":
    key = getpass("OpenAI API key (hidden): ").strip()
    if not key:
        raise SystemExit("Empty input; nothing saved.")
    LOCAL_CREDENTIALS.parent.mkdir(exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", dir=LOCAL_CREDENTIALS.parent, delete=False) as temp:
        json.dump({"api_key": key}, temp)
    Path(temp.name).replace(LOCAL_CREDENTIALS)
    print("Saved locally. The next live task will use this key.")
