"""The grant of one mapped live operation: what it binds, the modes its account and
actor come with, and that it verifies only for its own worker, issuer and kind."""

import json
import time
import unittest
from typing import Any
from uuid import uuid4

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from loom_source_worker.protocol import (
    AccountBinding,
    LiveOpBinding,
    LiveOpGrant,
    ReadGrantRefused,
    WatchGrant,
    issue_live_op_grant,
    issue_watch_grant,
    verify_account_grant,
    verify_live_op_grant,
    verify_read_grant,
    verify_watch_grant,
)


class TestLiveOpGrant(unittest.TestCase):
    def setUp(self) -> None:
        self.key = Ed25519PrivateKey.generate()
        self.binding = LiveOpBinding(
            worker_id=uuid4(),
            org="acme",
            namespace="ops",
            registration_id=uuid4(),
            profile_digest="a" * 64,
            requester="alice",
        )
        self.account = AccountBinding(
            worker_id=self.binding.worker_id,
            org="acme",
            namespace="ops",
            requester="alice",
            connection_id=uuid4(),
            connection_generation=2,
            profile_digest="b" * 64,
        )
        self.grant = LiveOpGrant(
            request_id=uuid4(),
            operation="live_op",
            binding=self.binding,
            op="get_status",
            op_sha256="c" * 64,
            credential_mode="service",
            account=None,
            actor=None,
            body_sha256="d" * 64,
        )

    def _verify(self, token: str) -> tuple[LiveOpGrant, int]:
        return verify_live_op_grant(
            token, issuer="loom", worker_id=self.binding.worker_id, key=self.key.public_key()
        )

    def _issue(self, grant: LiveOpGrant | None = None, lifetime: int = 20) -> str:
        return issue_live_op_grant(
            grant or self.grant, issuer="loom", key=self.key, lifetime_seconds=lifetime
        )

    def _sign(self, **claims: object) -> str:
        issued_at = int(time.time())
        return jwt.encode(
            {
                "iss": "loom",
                "aud": f"urn:loom:source-worker:{self.binding.worker_id}",
                "iat": issued_at,
                "exp": issued_at + 20,
                "grant": self.grant.model_dump(mode="json"),
                **claims,
            },
            self.key,
            algorithm="EdDSA",
        )

    def _grant(self, **fields: Any) -> dict[str, Any]:
        return self.grant.model_dump(mode="json") | fields

    def test_round_trips_the_operation_its_digest_the_mode_and_the_body_digest(self) -> None:
        actual, expires_at = self._verify(self._issue(lifetime=30))
        self.assertEqual(actual, self.grant)
        self.assertLessEqual(expires_at - int(time.time()), 30)
        obo = self.grant.model_copy(
            update={"credential_mode": "obo", "account": self.account, "actor": "assistant"}
        )
        self.assertEqual(self._verify(self._issue(obo))[0], obo)

    def test_an_account_comes_with_a_persons_mode_and_an_actor_with_obo_alone(self) -> None:
        account = self.account.model_dump(mode="json")
        refused = (
            {"credential_mode": "service", "account": account},
            {"credential_mode": "none", "account": account},
            {"credential_mode": "connected", "account": None},
            {"credential_mode": "obo", "account": None, "actor": "assistant"},
            {"credential_mode": "connected", "account": account, "actor": "assistant"},
            {"credential_mode": "service", "actor": "assistant"},
        )
        for fields in refused:
            grant = self._grant(**fields)
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                LiveOpGrant.model_validate_json(json.dumps(grant))
            with self.subTest(signed=fields), self.assertRaises(ReadGrantRefused):
                self._verify(self._sign(grant=grant))
        accepted = self._grant(credential_mode="connected", account=account)
        self.assertEqual(
            LiveOpGrant.model_validate_json(json.dumps(accepted)).account, self.account
        )

    def test_the_account_is_the_requesters_own_on_this_worker_and_organization(self) -> None:
        for changed in ({"requester": "bob"}, {"org": "other"}, {"worker_id": str(uuid4())}):
            account = self.account.model_dump(mode="json") | changed
            grant = self._grant(credential_mode="connected", account=account)
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                LiveOpGrant.model_validate_json(json.dumps(grant))

    def test_refuses_a_field_outside_its_bound_or_one_it_does_not_hold(self) -> None:
        refused = (
            {"op": "Get-Status"},
            {"op": "g" * 65},
            {"op_sha256": "c" * 63},
            {"body_sha256": "D" * 64},
            {"credential_mode": "admin"},
            {"operation": "live"},
            {"version": 2},
            {"cursor": None},
        )
        for fields in refused:
            grant = self._grant(**fields)
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                LiveOpGrant.model_validate_json(json.dumps(grant))
            with self.subTest(signed=fields), self.assertRaises(ReadGrantRefused):
                self._verify(self._sign(grant=grant))
        absent = self._grant()
        del absent["account"]
        with self.assertRaises(ValueError):
            LiveOpGrant.model_validate_json(json.dumps(absent))

    def test_refuses_a_lifetime_outside_its_bound(self) -> None:
        for lifetime in (0, 31, 5.0, True):
            with self.subTest(lifetime=lifetime), self.assertRaises(ValueError):
                self._issue(lifetime=lifetime)  # type: ignore[arg-type]
        now = int(time.time())
        for claims in ({"exp": now - 1}, {"iat": now + 3}, {"exp": now + 90}):
            with self.subTest(claims=claims), self.assertRaises(ReadGrantRefused):
                self._verify(self._sign(**claims))

    def test_refuses_another_audience_signer_issuer_or_worker(self) -> None:
        elsewhere = self._grant()
        elsewhere["binding"]["worker_id"] = str(uuid4())
        alien_key = Ed25519PrivateKey.generate()
        for token in (
            self._sign(aud="urn:loom:source-worker:other"),
            self._sign(iss="another-loom"),
            issue_live_op_grant(self.grant, issuer="loom", key=alien_key, lifetime_seconds=20),
            self._sign(grant=elsewhere),
        ):
            with self.assertRaises(ReadGrantRefused):
                self._verify(token)

    def test_each_kind_of_grant_fails_the_other_kinds_verification(self) -> None:
        worker, key = self.binding.worker_id, self.key.public_key()
        watch = WatchGrant(
            request_id=uuid4(),
            operation="watch",
            binding=self.account,
            source_id=uuid4(),
            selection_generation=1,
            lease_seconds=60,
            ids_sha256="e" * 64,
        )
        with self.assertRaises(ReadGrantRefused):
            self._verify(issue_watch_grant(watch, issuer="loom", key=self.key, lifetime_seconds=20))
        token = self._issue()
        for verify in (verify_read_grant, verify_account_grant, verify_watch_grant):
            with self.subTest(verify=verify.__name__), self.assertRaises(ReadGrantRefused):
                verify(token, issuer="loom", worker_id=worker, key=key)


if __name__ == "__main__":
    unittest.main()
