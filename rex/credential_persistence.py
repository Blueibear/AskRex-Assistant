"""Transactional persistence for vault secrets and their opaque references."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from rex.credential_vault import (
    VaultCorruptedError,
    VaultUnavailableError,
    generate_credential_ref,
    get_credential_vault,
    validate_credential_ref,
)
from rex.credentials import credential_context_for_name
from rex.file_transactions import file_transaction
from rex.identity import validate_user_id


def _unique_config_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Credential reference registry has duplicate fields")
    return fields


def _strict_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        value = json.loads(
            path.read_text(encoding="utf-8"), object_pairs_hook=_unique_config_fields
        )
    except (OSError, ValueError, RecursionError):
        raise RuntimeError("Credential reference registry cannot be read") from None
    if not isinstance(value, dict):
        raise RuntimeError("Credential reference registry is invalid")
    return value


def _record(
    config: dict[str, Any],
    logical_name: str,
    expected: tuple[str, str | None, str],
    *,
    owner: str | None = None,
) -> dict[str, Any] | None:
    root = config.get("credential_refs")
    if root is None:
        return None
    if not isinstance(root, dict):
        raise RuntimeError("Credential reference registry is invalid")
    section = root.get("household")
    if owner is not None:
        users = root.get("users", {})
        if not isinstance(users, dict):
            raise VaultCorruptedError("User credential reference registry is invalid")
        section = users.get(owner)
    if section is None:
        return None
    if not isinstance(section, dict):
        raise RuntimeError("Credential reference registry section is invalid")
    value = section.get(logical_name)
    if value is None:
        return None
    integration, account, slot = expected
    allowed_fields = {"ref", "integration", "account", "slot"}
    if isinstance(value, dict) and "migrated_from" in value:
        allowed_fields.add("migrated_from")
    if (
        not isinstance(value, dict)
        or set(value) != allowed_fields
        or not isinstance(value.get("ref"), str)
        or value.get("integration") != integration
        or value.get("account") != account
        or value.get("slot") != slot
        or (
            "migrated_from" in value
            and value.get("migrated_from") not in ("env", "credentials.json")
        )
    ):
        raise RuntimeError("Credential reference context is invalid")
    try:
        validate_credential_ref(value["ref"])
    except ValueError as exc:
        raise RuntimeError("Credential reference context is invalid") from exc
    return value


def read_user_secret_reference(
    owner: str, logical_name: str, *, integration: str, account: str, slot: str
) -> str | None:
    """Read a reviewed registry entry without repairing config or opening a vault."""
    from rex.config_manager import resolve_config_path

    owner = validate_user_id(owner)
    path = resolve_config_path()
    with file_transaction(path):
        record = _record(
            _strict_config(path), logical_name, (integration, account, slot), owner=owner
        )
        return record["ref"] if record is not None else None


def rotate_user_secret(
    owner: str,
    logical_name: str,
    secret: str,
    *,
    integration: str,
    account: str,
    slot: str,
    expected_ref: str | None,
    is_current: Callable[[], bool],
) -> str:
    """Replace one reviewed user registry entry after exact vault readback."""
    from rex.config_manager import resolve_config_path, save_config

    owner = validate_user_id(owner)
    if expected_ref is not None:
        validate_credential_ref(expected_ref)
    if not secret or is_current() is not True:
        raise PermissionError("Credential replacement is no longer authorized")

    path = resolve_config_path()
    context = {"integration": integration, "account": account, "slot": slot}
    expected = (integration, account, slot)
    with file_transaction(path):
        original = _strict_config(path)
        previous = _record(original, logical_name, expected, owner=owner)
        if (previous["ref"] if previous else None) != expected_ref or is_current() is not True:
            raise PermissionError("Credential replacement is no longer current")

        updated = copy.deepcopy(original)
        registry = (
            updated.setdefault("credential_refs", {}).setdefault("users", {}).setdefault(owner, {})
        )
        reference = generate_credential_ref()
        registry[logical_name] = {"ref": reference, **context}
        vault = get_credential_vault(scope="user", user_id=owner)

        def check_before_replace() -> None:
            if is_current() is not True or _strict_config(path) != original:
                raise PermissionError("Credential replacement is no longer current")

        try:
            vault.set_secret(reference, secret, **context)
            if vault.get_secret(reference, **context) != secret:
                raise VaultUnavailableError("Credential vault readback failed")
            save_config(updated, path, before_replace=check_before_replace)
            saved = _record(_strict_config(path), logical_name, expected, owner=owner)
            if saved != registry[logical_name]:
                raise VaultUnavailableError("Credential reference readback failed")
        except Exception:
            # A failure after the atomic replace can leave the new reference published.
            # Keep the vault entry if publication happened or cannot be determined.
            with suppress(OSError, RuntimeError, VaultCorruptedError, VaultUnavailableError):
                if _strict_config(path) == original:
                    vault.delete_secret(reference, **context)
            raise

        if expected_ref is not None:
            with suppress(OSError, VaultCorruptedError, VaultUnavailableError):
                vault.delete_secret(expected_ref, **context)
        return reference


def persist_household_secrets(
    values: dict[str, str],
    *,
    config_path: Path | None = None,
    update_config: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, str]:
    """Write nonblank secrets and atomically replace their config references.

    Blank values mean unchanged. New vault entries are read back before the
    reference registry is written and read back. Old entries are deleted only
    after the new registry is durable. On failure, the original registry is
    restored before staged entries are removed.
    """
    from rex.config_manager import resolve_config_path, save_config

    path = resolve_config_path(config_path)
    original_exists = path.exists()
    original = _strict_config(path)
    updated = copy.deepcopy(original)
    vault = None
    staged: list[tuple[str, str, str | None, str]] = []
    replaced: list[tuple[str, str, str | None, str]] = []
    result: dict[str, str] = {}
    config_written = False
    try:
        if update_config is not None:
            update_config(updated)
        for logical_name, raw_secret in values.items():
            secret = raw_secret.strip()
            if not secret:
                continue
            refs = updated.setdefault("credential_refs", {})
            if not isinstance(refs, dict):
                raise RuntimeError("Credential reference registry is invalid")
            household = refs.setdefault("household", {})
            if not isinstance(household, dict):
                raise RuntimeError("Household credential reference registry is invalid")
            expected = credential_context_for_name(logical_name)
            old = _record(original, logical_name, expected)
            integration, account, slot = expected
            if vault is None:
                vault = get_credential_vault(scope="household")
            ref = generate_credential_ref()
            vault.set_secret(ref, secret, integration=integration, account=account, slot=slot)
            staged.append((ref, integration, account, slot))
            if vault.get_secret(ref, integration=integration, account=account, slot=slot) != secret:
                raise RuntimeError("Credential vault readback failed")
            household[logical_name] = {
                "ref": ref,
                "integration": integration,
                "account": account,
                "slot": slot,
            }
            result[logical_name] = ref
            if old is not None:
                replaced.append((old["ref"], integration, account, slot))

        if not staged and update_config is None:
            return {}
        save_config(updated, path)
        config_written = True
        readback = _strict_config(path)
        for logical_name, ref in result.items():
            record = _record(readback, logical_name, credential_context_for_name(logical_name))
            if record is None or record["ref"] != ref:
                raise RuntimeError("Credential reference readback failed")
    except Exception:
        restored = not config_written
        if config_written:
            try:
                if original_exists:
                    save_config(original, path)
                else:
                    path.unlink(missing_ok=True)
                restored = True
            except Exception:
                restored = False
        if restored:
            for ref, integration, account, slot in staged:
                try:
                    assert vault is not None
                    vault.delete_secret(ref, integration=integration, account=account, slot=slot)
                except (
                    Exception
                ):  # noqa: B110 - best-effort rollback cleanup must not hide the primary error
                    pass
        raise

    for ref, integration, account, slot in replaced:
        try:
            assert vault is not None
            vault.delete_secret(ref, integration=integration, account=account, slot=slot)
        except (
            Exception
        ):  # noqa: B110 - best-effort rollback cleanup must not hide the primary error
            pass
    return result


__all__ = ["persist_household_secrets", "read_user_secret_reference", "rotate_user_secret"]
