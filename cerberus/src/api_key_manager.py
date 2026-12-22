import os
import json
import logging
from typing import Dict
from cryptography.fernet import Fernet, InvalidToken

from core.atomic_io import SECRET_FILE_MODE, atomic_write_json, publish_new_file, set_aside_unreadable_json
from core.platform_compat import safe_chmod
from src.secret_storage import SecretStorageError

logger = logging.getLogger(__name__)

class APIKeyManager:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.api_keys_file = os.path.join(data_dir, "api_keys.json")
        self.key_file = os.path.join(data_dir, ".key")
        
    def get_or_create_key(self) -> bytes:
        """Get or create encryption key for API keys"""
        if not os.path.exists(self.key_file):
            if self._load_raw():
                # The saved keys can still be recovered with the old key file.
                # A new one would hide that and mix two keys in one store.
                raise SecretStorageError(
                    f"The key file {self.key_file} is missing, but {self.api_keys_file} holds API "
                    "keys encrypted with it. Restore .key from a backup of the data folder, or "
                    "move api_keys.json away to start over."
                )
            key = Fernet.generate_key()
            if publish_new_file(self.key_file, key):
                return key
        safe_chmod(self.key_file, SECRET_FILE_MODE)
        with open(self.key_file, 'rb') as f:
            return f.read()
    
    def encrypt_api_key(self, api_key: str) -> str:
        """Encrypt an API key"""
        if not api_key:
            return ""
        f = Fernet(self.get_or_create_key())
        return f.encrypt(api_key.encode()).decode()
    
    def decrypt_api_key(self, encrypted_key: str) -> str:
        """Decrypt an API key"""
        if not encrypted_key:
            return ""
        f = Fernet(self.get_or_create_key())
        return f.decrypt(encrypted_key.encode()).decode()
    
    def _load_raw(self) -> Dict[str, str]:
        """Load the raw, still-encrypted keys dict from disk.

        Tolerates a missing/corrupt/wrong-shaped file by returning {} — the
        same robustness load() relies on at startup.
        """
        if not os.path.exists(self.api_keys_file):
            return {}
        try:
            with open(self.api_keys_file, 'r', encoding="utf-8") as f:
                encrypted_keys = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            # A corrupt/truncated api_keys.json must not crash load() (called on
            # startup via app_initializer) — treat it as no stored keys.
            logger.warning("Failed to read API keys file: %s", e)
            return {}
        if not isinstance(encrypted_keys, dict):
            # Legacy/wrong shape (e.g. a list) — .items() would raise. Ignore it.
            logger.warning("API keys file has unexpected shape (%s); ignoring", type(encrypted_keys).__name__)
            return {}
        return encrypted_keys

    def save(self, provider: str, api_key: str):
        """Save encrypted API key to file.

        Operates on the raw (still-encrypted) on-disk dict so other providers'
        keys stay encrypted. Loading via load() first would decrypt them and
        write them back as plaintext, which then fails to decrypt on the next
        load() and silently drops those providers.
        """
        keys = self._load_raw()
        keys[provider] = self.encrypt_api_key(api_key)
        set_aside_unreadable_json(self.api_keys_file, dict)
        atomic_write_json(self.api_keys_file, keys, mode=SECRET_FILE_MODE)

    def load(self) -> Dict[str, str]:
        """Load and decrypt API keys"""
        encrypted_keys = self._load_raw()
        decrypted = {}
        for provider, key in encrypted_keys.items():
            try:
                decrypted[provider] = self.decrypt_api_key(key)
            except InvalidToken:
                logger.error(
                    "The saved API key for %s doesn't match %s. Restore .key from a backup, or save the key again.",
                    provider, self.key_file,
                )
            except (SecretStorageError, ValueError) as e:
                logger.error("Failed to decrypt API key for %s: %s", provider, e)
        return decrypted

