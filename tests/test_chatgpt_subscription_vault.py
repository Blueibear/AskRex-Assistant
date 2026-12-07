"""Exercise subscription credential isolation with synthetic vault entries."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from rex.chatgpt_subscription import SCOPES, SubscriptionSignInError
from rex.chatgpt_subscription_vault import (
    SubscriptionRegistration,
    SubscriptionSessionVault,
    SubscriptionTokens,
)
from rex.credential_vault import (
    InMemoryCredentialVault,
    VaultUnavailableError,
    generate_credential_ref,
)


def tokens(label: str, lifetime: int = 300, scopes: str = SCOPES) -> SubscriptionTokens:
    return SubscriptionTokens(
        f"access-{label}", f"refresh-{label}", f"id-{label}", scopes, int(time.time()) + lifetime
    )


def make_vault(
    tmp_path: Path, vault_class: type[InMemoryCredentialVault] = InMemoryCredentialVault
):
    entries = {}
    registration = SubscriptionRegistration(
        "owner", "oaiapp_first", "subject", generate_credential_ref()
    )

    def open_vault(
        selected: SubscriptionRegistration = registration, actor: str = "owner"
    ) -> SubscriptionSessionVault:
        return SubscriptionSessionVault(
            selected,
            actor_user_id=actor,
            owner_data_dir=lambda owner: tmp_path / owner,
            vault_factory=lambda **kwargs: vault_class(**kwargs, store=entries),
        )

    return registration, open_vault


def test_owner_and_registration_binding(tmp_path: Path) -> None:
    registration, open_vault = make_vault(tmp_path)
    original = tokens("first")
    open_vault().save(original)
    with pytest.raises(PermissionError):
        open_vault(actor="guest")
    for selection, actor in (
        (replace(registration, owner_user_id="guest"), "guest"),
        (replace(registration, subject="another-account"), "owner"),
        (replace(registration, client_id="oaiapp_other"), "owner"),
    ):
        with pytest.raises(SubscriptionSignInError, match="could not be read"):
            open_vault(selection, actor).current_or_refresh(
                lambda _: pytest.fail("unexpected refresh")
            )
    assert open_vault().current_or_refresh(lambda _: pytest.fail("unexpected refresh")) == original
    assert original.access_token not in repr(original)


def test_refresh_serializes_and_reuses_the_protected_replacement(tmp_path: Path) -> None:
    _, open_vault = make_vault(tmp_path)
    original = tokens("old", lifetime=30)
    replacement = tokens("new")
    calls = []
    open_vault().save(original)

    def refresh(current: SubscriptionTokens) -> SubscriptionTokens:
        calls.append(current.refresh_token)
        time.sleep(0.03)
        return replacement

    with ThreadPoolExecutor(max_workers=4) as executor:
        assert (
            list(executor.map(lambda _: open_vault().current_or_refresh(refresh), range(4)))
            == [replacement] * 4
        )
    assert calls == [original.refresh_token]
    assert open_vault().clear_local()
    with pytest.raises(SubscriptionSignInError, match="requires sign-in"):
        open_vault().current_or_refresh(refresh)
    assert calls == [original.refresh_token]


def test_missing_permission_and_scope_revocation_fail_closed(tmp_path: Path) -> None:
    _, open_vault = make_vault(tmp_path)
    vault = open_vault()
    identity_only = tokens("identity-only", scopes="openid profile")
    with pytest.raises(SubscriptionSignInError, match="no current plan permission"):
        vault.save(identity_only)
    vault.save(tokens("old", lifetime=30))
    with pytest.raises(SubscriptionSignInError, match="no longer granted"):
        vault.current_or_refresh(lambda _: identity_only)
    with pytest.raises(SubscriptionSignInError, match="requires sign-in"):
        open_vault().current_or_refresh(lambda _: pytest.fail("unexpected refresh"))
    assert open_vault().clear_local()


def test_vault_failure_cannot_return_a_token_or_write_a_plaintext_fallback(tmp_path: Path) -> None:
    class InterruptedVault(InMemoryCredentialVault):
        def set_secret(self, *args, **kwargs) -> None:
            if self.list_entries():
                raise VaultUnavailableError("synthetic detail")
            super().set_secret(*args, **kwargs)

    _, open_vault = make_vault(tmp_path, InterruptedVault)
    open_vault().save(tokens("old", lifetime=30))
    replacement = tokens("new")

    with pytest.raises(SubscriptionSignInError, match="could not be protected") as error:
        open_vault().current_or_refresh(lambda _: replacement)
    assert error.value.__suppress_context__
    assert replacement.access_token not in str(error.value)
    for file in tmp_path.rglob("*"):
        if file.is_file():
            assert file.suffix == ".lock"
            assert replacement.access_token.encode() not in file.read_bytes()
