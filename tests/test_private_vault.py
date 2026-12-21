import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from cryptography.exceptions import InvalidTag

from rex.private_vault import (
    Binding,
    DictionaryStore,
    Operation,
    Scope,
    Vault,
    household_status,
    new_key,
    recover,
)


class TestVault(unittest.TestCase):
    def setUp(self):
        self.who = Binding("a", "session", "phone")
        self.now = 0
        self.allow = True
        self.approvals = {"once": (self.who, Scope("a"))}
        self.v = Vault(
            lambda: self.who,
            lambda who, scope, op: self.allow,
            lambda who, scope, token: self.approvals.pop(token, None) == (who, scope),
            clock=lambda: self.now,
        )
        self.addCleanup(self.v.lock)
        self.scope = Scope("a")
        self.key = new_key()
        self.v.unlock(self.scope, self.key)
        self.data = self.v.seal("item", b"synthetic private example")

    def test_ciphertext(self):
        self.assertNotIn(b"synthetic private example", self.data)
        self.assertNotEqual(self.v.seal("item", b"synthetic private example"), self.data)
        self.assertEqual(self.v.open_record("item", self.data), b"synthetic private example")

    def test_tamper_locks(self):
        with self.assertRaises(InvalidTag):
            self.v.open_record("item", bytes([self.data[0] ^ 1]) + self.data[1:])
        with self.assertRaises(PermissionError):
            self.v.open_record("item", self.data)

    def test_wrong_record(self):
        with self.assertRaises(InvalidTag):
            self.v.open_record("other", self.data)

    def test_wrong_scope_even_with_same_key(self):
        self.v.unlock(Scope("a", shared=True), self.key)
        with self.assertRaises(InvalidTag):
            self.v.open_record("item", self.data)

    def test_no_owner_override(self):
        with self.assertRaises(PermissionError):
            self.v.unlock(Scope("b"), self.key)

    def test_changes_lock(self):
        for changed in (
            Binding("b", "session", "phone"),
            Binding("a", "new", "phone"),
            Binding("a", "session", "other"),
            None,
        ):
            self.who = Binding("a", "session", "phone")
            self.v.unlock(self.scope, self.key)
            self.who = changed
            with self.assertRaises(PermissionError):
                self.v.open_record("item", self.data)

    def test_expiry(self):
        self.now = 300
        with self.assertRaises(PermissionError):
            self.v.seal("item", b"expired")

    def test_revocation(self):
        self.allow = False
        with self.assertRaises(PermissionError):
            self.v.recovery_kit("once")

    def test_recovery(self):
        secret, kit = self.v.recovery_kit("once")
        self.assertEqual(recover(self.scope, secret, kit), self.key)
        with self.assertRaises(InvalidTag):
            recover(self.scope, new_key(), kit)
        with self.assertRaises(InvalidTag):
            recover(Scope("b"), secret, kit)
        with self.assertRaises(PermissionError):
            self.v.recovery_kit("once")

    def test_no_approval(self):
        with self.assertRaises(PermissionError):
            self.v.recovery_kit("")

    def test_device(self):
        def allowed(device, entity, op):
            return (device, entity, op) == ("node", "light.den", Operation.LIGHT_STATUS)

        self.assertTrue(household_status("node", "light.den", allowed, lambda _: True))
        for device, entity in [("other", "light.den"), ("node", "lock.door"), ("node", "light.x")]:
            with self.assertRaises(PermissionError):
                household_status(device, entity, allowed, lambda _: self.fail())
        with self.assertRaises(ValueError):
            household_status("node", "light.den", allowed, lambda _: "secret")

    def test_store(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            store = DictionaryStore(root, self.v)
            data = b"private synthetic phrase"
            store.save(data)
            self.assertEqual(store.load(), data)
            (file,) = root.iterdir()
            self.assertNotIn(data, file.read_bytes())
            self.v.unlock(Scope("house", shared=True), new_key())
            with self.assertRaises(FileNotFoundError):
                store.load()
            store.save(b"common")
            self.v.unlock(self.scope, self.key)
            self.assertEqual(store.load(), data)
            file.write_bytes(b"invalid")
            with self.assertRaises(ValueError):
                store.load()
            with self.assertRaises(PermissionError):
                store.save(b"replacement")
