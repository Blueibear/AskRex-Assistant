"""Protect a ChatGPT plan session using Rex's per-user credential vault."""

from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from rex.chatgpt_subscription import (
    SubscriptionRefreshRejected,
    SubscriptionSignInError,
    _issued_client_id,
    has_plan_permission,
)
from rex.credential_vault import (
    CHATGPT_SUBSCRIPTION_INTEGRATION,
    CredentialVaultBackend,
    VaultCorruptedError,
    VaultUnavailableError,
    generate_credential_ref,
    get_credential_vault,
    validate_credential_ref,
)
from rex.file_transactions import file_transaction
from rex.identity import validate_user_id
from rex.runtime_paths import user_data_dir

_INTEGRATION = CHATGPT_SUBSCRIPTION_INTEGRATION
_SLOT = "oauth_session"
_SELECTION_SLOT = "selected_registration"
_SELECTION_REF = "cred_chatgpt_plan_chosen_registration"
MAX_REGISTRATIONS = 16
MODEL_SLUG_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_MAX_RECORD_BYTES = 65_536
_REFRESH_MARGIN_SECONDS = 60


@dataclass(frozen=True, slots=True, repr=False)
class SubscriptionTokens:
    """A credential generation kept as one protected record."""

    access_token: str
    refresh_token: str
    id_token: str
    scopes: str
    expires_at: int

    @property
    def generation_digest(self) -> str:
        """Compare protected token generations without retaining the credentials."""
        return hashlib.sha256(json.dumps(asdict(self), separators=(",", ":")).encode()).hexdigest()

    def __post_init__(self) -> None:
        for token in (self.access_token, self.refresh_token, self.id_token):
            if (
                not isinstance(token, str)
                or not 1 <= len(token) <= 16_384
                or any(not 33 <= ord(character) <= 126 for character in token)
            ):
                raise SubscriptionSignInError("Invalid ChatGPT session credentials")
        if not isinstance(self.scopes, str) or len(self.scopes) > 1024:
            raise SubscriptionSignInError("Invalid ChatGPT granted scopes")
        if type(self.expires_at) is not int or self.expires_at <= 0:
            raise SubscriptionSignInError("Invalid ChatGPT session expiration")


@dataclass(frozen=True, slots=True, repr=False)
class SubscriptionRegistration:
    """A selected registration from the trusted backend, keyed by verified identity."""

    owner_user_id: str
    client_id: str
    subject: str
    credential_ref: str
    email: str = ""
    model_slug: str | None = None

    def __post_init__(self) -> None:
        validate_user_id(self.owner_user_id)
        validate_credential_ref(self.credential_ref)
        if (
            not _issued_client_id(self.client_id)
            or not isinstance(self.subject, str)
            or not self.subject.strip()
            or len(self.subject) > 1024
        ):
            raise SubscriptionSignInError("Invalid ChatGPT registration identity")
        if (
            not isinstance(self.email, str)
            or len(self.email) > 254
            or any(unicodedata.category(char).startswith("C") for char in self.email)
        ):
            raise SubscriptionSignInError("Invalid ChatGPT registration label")
        if self.model_slug is not None and (
            not isinstance(self.model_slug, str)
            or not MODEL_SLUG_PATTERN.fullmatch(self.model_slug)
        ):
            raise SubscriptionSignInError("Invalid ChatGPT model selection")

    @property
    def selection_id(self) -> str:
        return hashlib.sha256(self.credential_ref.encode()).hexdigest()

    @property
    def vault_account(self) -> str:
        material = json.dumps([self.owner_user_id, self.client_id, self.subject]).encode()
        return hashlib.sha256(material).hexdigest()


def _owner_lock(owner_data_dir: Callable[[str], Path], owner: str) -> Path:
    return owner_data_dir(owner) / "chatgpt-subscription" / "session"


_RegistrationRecord = tuple[SubscriptionRegistration, SubscriptionTokens | None]


def _read_record(
    vault: CredentialVaultBackend, owner: str, reference: str, account: str
) -> _RegistrationRecord | None:
    try:
        raw = vault.get_secret(reference, integration=_INTEGRATION, account=account, slot=_SLOT)
        if raw is None:
            return None
        if len(raw) > _MAX_RECORD_BYTES:
            raise ValueError
        record = json.loads(raw)
        if not isinstance(record, dict) or record.keys() - {"email", "model_slug"} != {
            "client_id",
            "subject",
            "tokens",
        }:
            raise ValueError
        registration = SubscriptionRegistration(
            owner,
            record["client_id"],
            record["subject"],
            reference,
            record.get("email", ""),
            record.get("model_slug"),
        )
        if registration.vault_account != account:
            raise ValueError
        token_data = record["tokens"]
        return registration, None if token_data is None else SubscriptionTokens(**token_data)
    except (
        OSError,
        TypeError,
        ValueError,
        RecursionError,
        VaultCorruptedError,
        VaultUnavailableError,
    ):
        raise SubscriptionSignInError("Stored ChatGPT credentials could not be read") from None


class SubscriptionSessionVault:
    """Serialize protected session changes for an owner and bind them to a registration."""

    def __init__(
        self,
        registration: SubscriptionRegistration,
        *,
        actor_user_id: str,
        vault_factory: Callable[..., CredentialVaultBackend] = get_credential_vault,
        owner_data_dir: Callable[[str], Path] = user_data_dir,
    ) -> None:
        owner = validate_user_id(actor_user_id)
        if owner != registration.owner_user_id:
            raise PermissionError("ChatGPT credentials require the current Rex owner")
        self._registration = registration
        self._account = registration.vault_account
        self._lock_target = _owner_lock(owner_data_dir, owner)
        try:
            self._vault = vault_factory(scope="user", user_id=owner)
        except (OSError, VaultCorruptedError, VaultUnavailableError):
            raise SubscriptionSignInError("ChatGPT credential protection is unavailable") from None

    def _read(self) -> SubscriptionTokens | None:
        record = _read_record(
            self._vault,
            self._registration.owner_user_id,
            self._registration.credential_ref,
            self._account,
        )
        if record is None:
            return None
        registration, tokens = record
        if registration != self._registration:
            raise SubscriptionSignInError("Stored ChatGPT credentials could not be read")
        return tokens

    def _write(self, tokens: SubscriptionTokens | None) -> None:
        payload = json.dumps(
            {
                "client_id": self._registration.client_id,
                "subject": self._registration.subject,
                "email": self._registration.email,
                "model_slug": self._registration.model_slug,
                "tokens": None if tokens is None else asdict(tokens),
            },
            separators=(",", ":"),
        )
        if len(payload) > _MAX_RECORD_BYTES:
            raise SubscriptionSignInError("ChatGPT session credentials exceed the storage limit")
        try:
            self._vault.set_secret(
                self._registration.credential_ref,
                payload,
                integration=_INTEGRATION,
                account=self._account,
                slot=_SLOT,
            )
        except (OSError, ValueError, VaultCorruptedError, VaultUnavailableError):
            raise SubscriptionSignInError("ChatGPT credentials could not be protected") from None

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        try:
            with file_transaction(self._lock_target):
                yield
        except OSError:
            raise SubscriptionSignInError("ChatGPT credential protection is unavailable") from None

    def save(self, tokens: SubscriptionTokens) -> None:
        """Save a generation after the registered identity has been verified."""
        if not has_plan_permission(tokens.scopes) or tokens.expires_at <= time.time():
            raise SubscriptionSignInError("ChatGPT has no current plan permission")
        with self._transaction():
            self._write(tokens)

    def current_or_refresh(
        self, refresh: Callable[[SubscriptionTokens], SubscriptionTokens]
    ) -> SubscriptionTokens:
        """Refresh once with the selected session's token, under its transaction lock."""
        with self._transaction():
            current = self._read()
            if current is None or not has_plan_permission(current.scopes):
                raise SubscriptionSignInError("ChatGPT plan use requires sign-in")
            if current.expires_at > time.time() + _REFRESH_MARGIN_SECONDS:
                return current
            try:
                replacement = refresh(current)
            except SubscriptionRefreshRejected:
                self._write(None)
                raise
            except SubscriptionSignInError:
                raise
            except Exception:
                raise SubscriptionSignInError("ChatGPT session could not be refreshed") from None
            if replacement.expires_at <= time.time():
                raise SubscriptionSignInError("ChatGPT returned an expired session")
            # Preserve the rotating credential state even when the replacement
            # drops plan permission. That record cannot be used for inference.
            self._write(replacement)
            if not has_plan_permission(replacement.scopes):
                raise SubscriptionSignInError("ChatGPT plan permission is no longer granted")
            return replacement

    def clear_local(self) -> bool:
        """Clear local tokens while retaining the verified account registration."""
        with self._transaction():
            if self._read() is None:
                return False
            self._write(None)
            return True

    def sign_out(self, revoke: Callable[[SubscriptionTokens], bool]) -> bool | None:
        """Return remote revocation confirmation, or None when already signed out."""
        with self._transaction():
            current = self._read()
            if current is None:
                return None
            try:
                confirmed = revoke(current) is True
            finally:
                self._write(None)
            return confirmed


class SubscriptionRegistrationStore:
    """Resolve protected registrations and the explicit choice for a Rex owner."""

    def __init__(
        self,
        *,
        owner_user_id: str,
        vault_factory: Callable[..., CredentialVaultBackend] = get_credential_vault,
        owner_data_dir: Callable[[str], Path] = user_data_dir,
    ) -> None:
        self.owner_user_id = validate_user_id(owner_user_id)
        self._owner_data_dir = owner_data_dir
        self._lock_target = _owner_lock(owner_data_dir, self.owner_user_id)
        try:
            self._vault = vault_factory(scope="user", user_id=self.owner_user_id)
        except (OSError, VaultCorruptedError, VaultUnavailableError):
            raise SubscriptionSignInError("ChatGPT credential protection is unavailable") from None

    def _registrations(self) -> dict[str, _RegistrationRecord]:
        matches = [
            entry
            for entry in self._vault.list_entries()
            if entry.integration == _INTEGRATION and entry.slot == _SLOT
        ]
        if len(matches) > MAX_REGISTRATIONS:
            raise SubscriptionSignInError("Too many saved ChatGPT registrations")
        records = {}
        accounts = set()
        for entry in matches:
            if entry.scope != "user" or entry.owner != self.owner_user_id or entry.account is None:
                raise SubscriptionSignInError(
                    "Stored ChatGPT registration does not match this owner"
                )
            record = _read_record(self._vault, self.owner_user_id, entry.key, entry.account)
            if record is None or entry.account in accounts:
                raise SubscriptionSignInError("Stored ChatGPT registrations could not be read")
            accounts.add(entry.account)
            records[entry.key] = record
        return records

    def _selection(self, records: dict[str, _RegistrationRecord]) -> tuple[str | None, str | None]:
        raw = self._vault.get_secret(
            _SELECTION_REF, integration=_INTEGRATION, account=None, slot=_SELECTION_SLOT
        )
        if raw is None:
            # The original one-account version did not store a selection.
            if len(records) > 1:
                raise SubscriptionSignInError("The selected ChatGPT registration is ambiguous")
            return next(iter(records), None), None
        try:
            if len(raw) > 256:
                raise ValueError
            choice = json.loads(raw)
            if choice.keys() != {"reference", "generation"} or choice["reference"] not in records:
                raise ValueError
            return choice["reference"], validate_credential_ref(choice["generation"])
        except (AttributeError, TypeError, ValueError, RecursionError):
            raise SubscriptionSignInError(
                "The selected ChatGPT registration could not be read"
            ) from None

    def _write_selection(self, reference: str) -> None:
        self._vault.set_secret(
            _SELECTION_REF,
            json.dumps({"reference": reference, "generation": generate_credential_ref()}),
            integration=_INTEGRATION,
            account=None,
            slot=_SELECTION_SLOT,
        )

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        try:
            with file_transaction(self._lock_target):
                yield
        except (OSError, VaultCorruptedError, VaultUnavailableError):
            raise SubscriptionSignInError("ChatGPT credential protection is unavailable") from None

    def snapshot(self) -> _RegistrationRecord | None:
        """Return the current protected generation to trusted backend callers."""
        return self.selection_snapshot()[0]

    def selection_snapshot(self) -> tuple[_RegistrationRecord | None, str | None]:
        with self._transaction():
            records = self._registrations()
            reference, generation = self._selection(records)
            return records[reference] if reference is not None else None, generation

    def account_snapshot(
        self,
    ) -> tuple[tuple[SubscriptionRegistration, ...], _RegistrationRecord | None]:
        """Read account choices and selected status material in the same transaction."""
        with self._transaction():
            records = self._registrations()
            selected, _ = self._selection(records)
            return (
                tuple(
                    sorted(
                        (record[0] for record in records.values()),
                        key=lambda item: item.selection_id,
                    )
                ),
                records[selected] if selected is not None else None,
            )

    def select(self, account_id: str, *, visit_is_current: Callable[[], bool]) -> None:
        """Select a registration in this owner's vault, without signing in or refreshing."""
        with self._transaction():
            records = self._registrations()
            selected, _ = self._selection(records)
            for reference, (registration, _) in records.items():
                if registration.selection_id == account_id:
                    if not visit_is_current():
                        raise SubscriptionSignInError(
                            "The Rex desktop visit ended before selection"
                        )
                    if reference != selected:
                        self._write_selection(reference)
                    return
            raise SubscriptionSignInError("This ChatGPT registration is unavailable")

    def selected_tokens(
        self,
        registration: SubscriptionRegistration,
        generation: str | None,
        refresh: Callable[[SubscriptionTokens], SubscriptionTokens],
        *,
        reviewed_token_generation: str | None = None,
    ) -> SubscriptionTokens:
        with self._transaction():
            current, current_generation = self.selection_snapshot()
            if (
                current is None
                or current[0] != registration
                or generation != current_generation
                or (
                    reviewed_token_generation is not None
                    and (
                        current[1] is None
                        or current[1].generation_digest != reviewed_token_generation
                    )
                )
            ):
                raise SubscriptionSignInError(
                    "The ChatGPT connection changed before model discovery"
                )
            return self.session_vault(registration).current_or_refresh(refresh)

    def sign_out_selected(
        self,
        account_id: str | None,
        revoke: Callable[[SubscriptionRegistration, SubscriptionTokens], bool],
    ) -> bool | None:
        with self._transaction():
            current = self.snapshot()
            if current is None:
                return None
            registration, _ = current
            if account_id != registration.selection_id:
                raise SubscriptionSignInError(
                    "The selected ChatGPT registration changed before sign-out"
                )
            return self.session_vault(registration).sign_out(
                lambda tokens: revoke(registration, tokens)
            )

    def save_model(
        self,
        model_slug: str,
        *,
        registration: SubscriptionRegistration,
        tokens: SubscriptionTokens,
        generation: str | None,
        visit_is_current: Callable[[], bool],
    ) -> None:
        """Save a verified catalog choice for the exact selected session."""
        with self._transaction():
            if (
                self.selection_snapshot() != ((registration, tokens), generation)
                or not visit_is_current()
            ):
                raise SubscriptionSignInError(
                    "The ChatGPT connection changed before saving the model"
                )
            if tokens.expires_at <= time.time():
                raise SubscriptionSignInError(
                    "The ChatGPT connection expired before saving the model"
                )
            if registration.model_slug != model_slug:
                self.session_vault(replace(registration, model_slug=model_slug))._write(tokens)

    def session_vault(self, registration: SubscriptionRegistration) -> SubscriptionSessionVault:
        """Open an owner-bound session handle for a trusted backend caller."""
        return SubscriptionSessionVault(
            registration,
            actor_user_id=self.owner_user_id,
            vault_factory=lambda **_: self._vault,
            owner_data_dir=self._owner_data_dir,
        )

    def save_verified(
        self,
        *,
        client_id: str,
        subject: str,
        tokens: SubscriptionTokens,
        expected: _RegistrationRecord | None,
        visit_is_current: Callable[[], bool],
        expected_generation: str | None = None,
        email: str = "",
        add: bool = False,
    ) -> None:
        """Commit the verified registration and credentials as one vault entry."""
        with self._transaction():
            records = self._registrations()
            selected, generation = self._selection(records)
            current = records[selected] if selected is not None else None
            if current != expected or generation != expected_generation:
                raise SubscriptionSignInError("The ChatGPT connection changed during sign-in")
            if add or expected is None:
                if len(records) >= MAX_REGISTRATIONS:
                    raise SubscriptionSignInError("Too many saved ChatGPT registrations")
                if any(
                    (client_id, subject) == (item.client_id, item.subject)
                    for item, _ in records.values()
                ):
                    raise SubscriptionSignInError("This ChatGPT registration is already saved")
                registration = SubscriptionRegistration(
                    self.owner_user_id, client_id, subject, generate_credential_ref(), email
                )
            else:
                registration = expected[0]
                if (client_id, subject) != (registration.client_id, registration.subject):
                    raise SubscriptionSignInError(
                        "ChatGPT identity did not match the selected account"
                    )
                if email:
                    registration = replace(registration, email=email)
            vault = self.session_vault(registration)
            if not visit_is_current():
                raise SubscriptionSignInError("The Rex desktop visit ended during sign-in")
            if tokens.expires_at <= time.time():
                raise SubscriptionSignInError("ChatGPT returned an expired session")
            if add and selected is not None and generation is None:
                # Pin the legacy selection first. If the new credential write
                # fails, the old registration remains selected and usable.
                self._write_selection(selected)
            vault._write(tokens)
