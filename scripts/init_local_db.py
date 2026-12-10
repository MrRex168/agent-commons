"""Create the local Compose database environment without displaying its password."""

import os
import secrets
from pathlib import Path


def main() -> None:
    path = Path(".env.compose")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        print("Using existing .env.compose.")
        return
    try:
        with os.fdopen(fd, "w") as file:
            file.write(f"AGENT_COMMONS_LOCAL_DB_PASSWORD={secrets.token_hex(32)}\n")
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    print("Created .env.compose for the local database.")


if __name__ == "__main__":
    main()
