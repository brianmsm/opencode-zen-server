from __future__ import annotations

import subprocess

_ERROR = "Keyring credentials unavailable; unlock the desktop keyring and configure both items"


def validate_credential(value: str) -> str:
    if not value or any(not 33 <= ord(character) <= 126 for character in value):
        raise ValueError("credentials must be non-empty printable ASCII without whitespace")
    return value


def lookup_credential(credential: str) -> str:
    try:
        result = subprocess.run(
            ["secret-tool", "lookup", "application", "zen-free-proxy", "credential", credential],
            shell=False,
            capture_output=True,
            timeout=10,
            check=False,
        )
        if result.returncode != 0:
            raise ValueError(_ERROR)
        # Captured stdout is the secret itself; the extra newline is TTY-only.
        value = result.stdout.decode("ascii")
        return validate_credential(value)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise ValueError(_ERROR) from None
