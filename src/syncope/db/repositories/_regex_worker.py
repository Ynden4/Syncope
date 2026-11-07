"""Isolated regex worker: reads JSON from stdin and writes a boolean list to stdout.

Only the standard library is used so that the process starts quickly and does
not import the application or SQLAlchemy.
"""

import json
import re
import sys


def main() -> None:
    payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    pattern = payload["pattern"]
    values = payload["values"]
    regex = re.compile(pattern)
    result = [regex.search(value) is not None for value in values]
    sys.stdout.buffer.write(json.dumps(result).encode("utf-8"))
    sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
