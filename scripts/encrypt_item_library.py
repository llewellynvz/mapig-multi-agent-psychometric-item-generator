"""Encrypt data/published_item_library.json for shipping, with the key kept in .env.

Usage, from the repo root:
    python -m scripts.encrypt_item_library
"""
from cryptography.fernet import Fernet

from backend.agents.derivative_guard import DEFAULT_LIBRARY_PATH, encrypted_path
from backend.setup_api import env_path, read_env, write_env

KEY_NAME = "PUBLISHED_LIBRARY_KEY"


def main() -> None:
    plain = DEFAULT_LIBRARY_PATH.read_bytes()
    key = read_env().get(KEY_NAME)
    if not key:
        key = Fernet.generate_key().decode()
        write_env({KEY_NAME: key})
    target = encrypted_path(DEFAULT_LIBRARY_PATH)
    target.write_bytes(Fernet(key).encrypt(plain))
    print(f"Wrote {target}. The key is {KEY_NAME} in {env_path()}.")


if __name__ == "__main__":
    main()
