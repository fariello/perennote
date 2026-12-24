"""AES-256-GCM AEAD envelope encryption and external master-key management.

Protects ``workspace_credentials`` payloads with a fresh 256-bit Data Encryption
Key (DEK) and 96-bit random nonces per credential, wrapped by a versioned Key
Encryption Key (KEK) from an external key ring. Canonical JSON Additional
Authenticated Data (AAD) binds ``(key_version, workspace_id, credential_id,
purpose)`` so ciphertext cannot be transplanted across workspaces, rows,
purposes, or key versions without detection.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ENVELOPE_FORMAT_VERSION = 1
ENVELOPE_ALGORITHM = "AES-256-GCM-ENVELOPE"
DEK_BYTES = 32
KEK_BYTES = 32
NONCE_BYTES = 12


class CryptoError(Exception):
    """Base error for encryption, decryption, and master-key loading failures."""


class InsecureKeyPermissionsError(CryptoError):
    """Raised when a master key file allows group or world access (mode & 0o077 != 0)."""


def _require_non_empty_str(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CryptoError(f"{name} must be a non-empty string.")
    return value


def _b64encode(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _b64decode(encoded: Any, *, field_name: str) -> bytes:
    if not isinstance(encoded, str) or not encoded:
        raise CryptoError(f"Invalid envelope field: {field_name}.")
    try:
        return base64.b64decode(encoded.encode("ascii"), validate=True)
    except (ValueError, binascii.Error) as exc:
        raise CryptoError(f"Malformed base64 in envelope field: {field_name}.") from exc


def _decode_key_material(raw_value: str) -> bytes:
    """Decode a 32-byte master key from base64, urlsafe-base64, or hex without leaking it."""
    text = raw_value.strip()
    if not text:
        raise CryptoError("Master key entry is empty.")

    candidates: list[bytes] = []
    if len(text) == KEK_BYTES * 2:
        try:
            candidates.append(bytes.fromhex(text))
        except ValueError:
            pass

    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        padded = text + "=" * ((4 - len(text) % 4) % 4)
        try:
            decoded = decoder(padded.encode("ascii"))
            if len(decoded) == KEK_BYTES:
                candidates.append(decoded)
        except (ValueError, binascii.Error):
            pass

    for candidate in candidates:
        if len(candidate) == KEK_BYTES:
            return candidate
    raise CryptoError("Master key must decode to exactly 32 bytes (256 bits).")


@dataclass(frozen=True)
class KeyRing:
    """Versioned collection of 256-bit Key Encryption Keys (KEKs)."""

    keys: Mapping[str, bytes]
    active_version: str

    def __post_init__(self) -> None:
        if not self.keys:
            raise CryptoError("KeyRing must contain at least one key.")
        if not isinstance(self.active_version, str) or not self.active_version.strip():
            raise CryptoError("KeyRing active_version must be a non-empty string.")
        if self.active_version not in self.keys:
            raise CryptoError("KeyRing active_version is not present in keys.")
        validated: dict[str, bytes] = {}
        for ver, key_bytes in self.keys.items():
            if not isinstance(ver, str) or not ver.strip():
                raise CryptoError("Key version identifiers must be non-empty strings.")
            if not isinstance(key_bytes, (bytes, bytearray)) or len(key_bytes) != KEK_BYTES:
                raise CryptoError("Each KEK in KeyRing must be exactly 32 bytes.")
            validated[ver] = bytes(key_bytes)
        object.__setattr__(self, "keys", validated)

    def get_key(self, key_version: str) -> bytes:
        try:
            return self.keys[key_version]
        except KeyError as exc:
            raise CryptoError(f"Unknown key version: {key_version!r}.") from exc

    def __repr__(self) -> str:
        versions = sorted(self.keys.keys())
        return f"KeyRing(active_version={self.active_version!r}, versions={versions!r})"


def build_aad(
    *,
    key_version: str,
    workspace_id: str,
    credential_id: str,
    purpose: str,
) -> bytes:
    """Build canonical JSON AAD binding key version, workspace, credential row, and purpose."""
    payload = {
        "credential_id": _require_non_empty_str("credential_id", credential_id),
        "key_version": _require_non_empty_str("key_version", key_version),
        "purpose": _require_non_empty_str("purpose", purpose),
        "workspace_id": _require_non_empty_str("workspace_id", workspace_id),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )


def encrypt_payload(
    plaintext: bytes | str,
    *,
    workspace_id: str,
    credential_id: str,
    purpose: str,
    key_ring: KeyRing,
    key_version: str | None = None,
) -> tuple[str, str]:
    """Encrypt plaintext using a fresh 256-bit DEK and return ``(key_version, envelope_json)``."""
    raw_plaintext = plaintext.encode("utf-8") if isinstance(plaintext, str) else bytes(plaintext)
    chosen_version = key_version if key_version is not None else key_ring.active_version
    kek = key_ring.get_key(chosen_version)

    aad = build_aad(
        key_version=chosen_version,
        workspace_id=workspace_id,
        credential_id=credential_id,
        purpose=purpose,
    )
    dek = os.urandom(DEK_BYTES)
    wrap_nonce = os.urandom(NONCE_BYTES)
    data_nonce = os.urandom(NONCE_BYTES)

    wrapped_dek = AESGCM(kek).encrypt(wrap_nonce, dek, aad)
    ciphertext = AESGCM(dek).encrypt(data_nonce, raw_plaintext, aad)

    envelope = {
        "alg": ENVELOPE_ALGORITHM,
        "ciphertext": _b64encode(ciphertext),
        "data_nonce": _b64encode(data_nonce),
        "key_version": chosen_version,
        "v": ENVELOPE_FORMAT_VERSION,
        "wrap_nonce": _b64encode(wrap_nonce),
        "wrapped_dek": _b64encode(wrapped_dek),
    }
    encoded = json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return chosen_version, encoded


def parse_envelope(envelope_text: str) -> dict[str, Any]:
    """Validate and parse an AEAD envelope JSON string without decrypting it."""
    if not isinstance(envelope_text, str) or not envelope_text.strip():
        raise CryptoError("Encrypted envelope must be a non-empty string.")
    try:
        parsed = json.loads(envelope_text)
    except json.JSONDecodeError as exc:
        raise CryptoError("Encrypted envelope is not valid JSON.") from exc
    if not isinstance(parsed, dict):
        raise CryptoError("Encrypted envelope must be a JSON object.")
    if parsed.get("v") != ENVELOPE_FORMAT_VERSION:
        raise CryptoError("Unsupported encrypted envelope format version.")
    if parsed.get("alg") != ENVELOPE_ALGORITHM:
        raise CryptoError("Unsupported encrypted envelope algorithm.")
    key_version = _require_non_empty_str("key_version", parsed.get("key_version"))

    wrap_nonce = _b64decode(parsed.get("wrap_nonce"), field_name="wrap_nonce")
    data_nonce = _b64decode(parsed.get("data_nonce"), field_name="data_nonce")
    wrapped_dek = _b64decode(parsed.get("wrapped_dek"), field_name="wrapped_dek")
    ciphertext = _b64decode(parsed.get("ciphertext"), field_name="ciphertext")

    if len(wrap_nonce) != NONCE_BYTES or len(data_nonce) != NONCE_BYTES:
        raise CryptoError("Encrypted envelope contains an invalid nonce length.")
    if len(wrapped_dek) != DEK_BYTES + 16:
        raise CryptoError("Encrypted envelope contains an invalid wrapped DEK length.")
    if len(ciphertext) < 16:
        raise CryptoError("Encrypted envelope ciphertext is truncated.")

    return {
        "key_version": key_version,
        "wrap_nonce": wrap_nonce,
        "data_nonce": data_nonce,
        "wrapped_dek": wrapped_dek,
        "ciphertext": ciphertext,
    }


def is_valid_envelope(
    envelope_text: str,
    *,
    expected_key_version: str | None = None,
) -> bool:
    """Return True if ``envelope_text`` is a structurally valid AEAD envelope."""
    try:
        parsed = parse_envelope(envelope_text)
    except CryptoError:
        return False
    if expected_key_version is not None and parsed["key_version"] != expected_key_version:
        return False
    return True


def decrypt_payload(
    envelope_text: str,
    *,
    workspace_id: str,
    credential_id: str,
    purpose: str,
    key_ring: KeyRing,
    expected_key_version: str | None = None,
) -> bytes:
    """Decrypt an AEAD envelope after verifying key version and canonical JSON AAD."""
    parsed = parse_envelope(envelope_text)
    envelope_version: str = parsed["key_version"]
    if expected_key_version is not None and envelope_version != expected_key_version:
        raise CryptoError("Envelope key_version does not match expected row key_version.")

    kek = key_ring.get_key(envelope_version)
    aad = build_aad(
        key_version=envelope_version,
        workspace_id=workspace_id,
        credential_id=credential_id,
        purpose=purpose,
    )
    try:
        dek = AESGCM(kek).decrypt(parsed["wrap_nonce"], parsed["wrapped_dek"], aad)
        if len(dek) != DEK_BYTES:
            raise CryptoError("Decrypted DEK length is invalid.")
        return AESGCM(dek).decrypt(parsed["data_nonce"], parsed["ciphertext"], aad)
    except InvalidTag as exc:
        raise CryptoError("Credential authentication failed (tampered payload or AAD mismatch).") from exc


def rotate_payload(
    envelope_text: str,
    *,
    workspace_id: str,
    credential_id: str,
    purpose: str,
    key_ring: KeyRing,
    target_key_version: str | None = None,
    expected_key_version: str | None = None,
) -> tuple[str, str]:
    """Decrypt an envelope under its current KEK and re-encrypt under the target key version."""
    plaintext = decrypt_payload(
        envelope_text,
        workspace_id=workspace_id,
        credential_id=credential_id,
        purpose=purpose,
        key_ring=key_ring,
        expected_key_version=expected_key_version,
    )
    return encrypt_payload(
        plaintext,
        workspace_id=workspace_id,
        credential_id=credential_id,
        purpose=purpose,
        key_ring=key_ring,
        key_version=target_key_version,
    )


def encrypt_json(
    data: Mapping[str, Any],
    *,
    workspace_id: str,
    credential_id: str,
    purpose: str,
    key_ring: KeyRing,
    key_version: str | None = None,
) -> tuple[str, str]:
    """Serialize a mapping to UTF-8 JSON and encrypt it into an AEAD envelope."""
    serialized = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return encrypt_payload(
        serialized,
        workspace_id=workspace_id,
        credential_id=credential_id,
        purpose=purpose,
        key_ring=key_ring,
        key_version=key_version,
    )


def decrypt_json(
    envelope_text: str,
    *,
    workspace_id: str,
    credential_id: str,
    purpose: str,
    key_ring: KeyRing,
    expected_key_version: str | None = None,
) -> dict[str, Any]:
    """Decrypt an AEAD envelope and parse its UTF-8 JSON object payload."""
    raw = decrypt_payload(
        envelope_text,
        workspace_id=workspace_id,
        credential_id=credential_id,
        purpose=purpose,
        key_ring=key_ring,
        expected_key_version=expected_key_version,
    )
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CryptoError("Decrypted credential payload is not valid JSON.") from exc
    if not isinstance(parsed, dict):
        raise CryptoError("Decrypted credential payload must be a JSON object.")
    return parsed


def _split_versioned_entry(item: str) -> tuple[str, str] | None:
    """Split a ``version:key`` or ``version=key`` entry without confusing trailing base64 ``=`` padding."""
    prefix = item.rstrip("=")
    colon_idx = prefix.find(":")
    eq_idx = prefix.find("=")
    if colon_idx == -1 and eq_idx == -1:
        return None
    if colon_idx != -1 and (eq_idx == -1 or colon_idx < eq_idx):
        sep_idx = colon_idx
    else:
        sep_idx = eq_idx
    return item[:sep_idx], item[sep_idx + 1 :]


def _parse_keyring_text(text: str, *, active_override: str | None = None) -> KeyRing:
    stripped = text.strip()
    if not stripped:
        raise CryptoError("Master key configuration is empty.")

    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise CryptoError("Master key JSON could not be parsed.") from exc
        if not isinstance(obj, dict):
            raise CryptoError("Master key JSON must be an object.")
        if "keys" in obj and isinstance(obj["keys"], dict):
            raw_keys = obj["keys"]
            active = active_override or obj.get("active_version")
        else:
            raw_keys = {k: v for k, v in obj.items() if k != "active_version"}
            active = active_override or obj.get("active_version")
        decoded = {str(ver): _decode_key_material(str(val)) for ver, val in raw_keys.items()}
        if not decoded:
            raise CryptoError("Master key JSON contains no keys.")
        chosen_active = str(active) if active else sorted(decoded.keys())[-1]
        return KeyRing(keys=decoded, active_version=chosen_active)

    has_multi_or_version = ("," in stripped) or (_split_versioned_entry(stripped) is not None)
    if has_multi_or_version:
        decoded_map: dict[str, bytes] = {}
        order: list[str] = []
        for entry in stripped.split(","):
            item = entry.strip()
            if not item:
                continue
            split = _split_versioned_entry(item)
            if split is None:
                raise CryptoError("Malformed multi-key entry; expected version:key or version=key.")
            ver, val = split
            ver = ver.strip()
            if not ver:
                raise CryptoError("Key version identifier must be non-empty.")
            decoded_map[ver] = _decode_key_material(val)
            order.append(ver)
        if not decoded_map:
            raise CryptoError("Master key list contains no keys.")
        chosen_active = active_override or order[-1]
        return KeyRing(keys=decoded_map, active_version=chosen_active)

    version = active_override or "v1"
    return KeyRing(keys={version: _decode_key_material(stripped)}, active_version=version)


def check_key_file_permissions(path: Path) -> None:
    """Fail closed if a master key file is missing, not a regular file, or allows group/other access."""
    if not path.exists():
        raise CryptoError("Master key file does not exist.")
    st = os.stat(path)
    if not stat.S_ISREG(st.st_mode):
        raise CryptoError("Master key path must be a regular file.")
    if os.name == "posix":
        mode = stat.S_IMODE(st.st_mode)
        if mode & 0o077 != 0:
            raise InsecureKeyPermissionsError(
                f"Master key file has insecure permissions ({oct(mode)}); expected 0o600."
            )


def load_master_keyring(
    *,
    key_file: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> KeyRing:
    """Load the versioned master key ring from a 0600 file or environment variables."""
    environ = os.environ if env is None else env
    active_override = (environ.get("PERENNOTE_MASTER_KEY_VERSION") or "").strip() or None

    resolved_file = key_file or (environ.get("PERENNOTE_MASTER_KEY_FILE") or "").strip() or None
    if resolved_file is not None:
        path = Path(resolved_file).expanduser()
        check_key_file_permissions(path)
        try:
            content = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise CryptoError("Unable to read master key file.") from exc
        return _parse_keyring_text(content, active_override=active_override)

    multi = (environ.get("PERENNOTE_MASTER_KEYS") or "").strip()
    if multi:
        return _parse_keyring_text(multi, active_override=active_override)

    single = (environ.get("PERENNOTE_MASTER_KEY") or "").strip()
    if single:
        return _parse_keyring_text(single, active_override=active_override)

    raise CryptoError(
        "No master encryption key configured (set PERENNOTE_MASTER_KEY_FILE, "
        "PERENNOTE_MASTER_KEYS, or PERENNOTE_MASTER_KEY)."
    )


def generate_master_key_file(
    path: Path | str,
    *,
    key_version: str = "v1",
    overwrite: bool = False,
) -> tuple[Path, KeyRing]:
    """Atomically create a 0600 master key file containing a fresh 256-bit key."""
    version = _require_non_empty_str("key_version", key_version)
    target = Path(path).expanduser()
    if target.exists() and not overwrite:
        raise FileExistsError(f"Master key file already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)

    raw_key = os.urandom(KEK_BYTES)
    payload = {
        "active_version": version,
        "keys": {version: _b64encode(raw_key)},
    }
    encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"

    tmp_path = target.parent / f".{target.name}.{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(tmp_path), flags, 0o600)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(target))
        if os.name == "posix":
            os.chmod(target, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return target, KeyRing(keys={version: raw_key}, active_version=version)
