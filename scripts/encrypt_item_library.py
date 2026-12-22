"""Encrypt data/published_item_library.json for shipping, with the key kept in .env.

Usage, from the repo root:
    python -m scripts.encrypt_item_library
"""
from cryptography.fernet import Fernet

from backend.agents.derivative_guard import DEFAULT_LIBRARY_PATH, encrypted_path
from backend.settings import settings
from backend.setup_api import env_path, write_env

KEY_NAME = "PUBLISHED_LIBRARY_KEY"


def main() -> None:
    plain = DEFAULT_LIBRARY_PATH.read_bytes()
    target = encrypted_path(DEFAULT_LIBRARY_PATH)
    key = settings.PUBLISHED_LIBRARY_KEY
    if not key and target.exists():
        raise SystemExit(
            f"{target} exists but {KEY_NAME} is not set. A new key would lock out everyone who has the old one. "
            f"If the key is in {env_path()}, an empty {KEY_NAME} system variable hides it: remove that variable. "
            f"Otherwise put the old key there, or delete the file first to start with a new key."
        )
    if not key:
        key = Fernet.generate_key().decode()
        write_env({KEY_NAME: key})
        print(f"Saved a new {KEY_NAME} in {env_path()}.")
    target.write_bytes(Fernet(key).encrypt(plain))
    print(f"Wrote {target}.")


if __name__ == "__main__":
    main()
