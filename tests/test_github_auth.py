"""github_auth without GitHub: credentials from the environment, the private key, the JWT and the token's life."""

import os
import tempfile
import unittest

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from config import (
    APP_JWT_BACKDATE_S,
    APP_JWT_EXPIRES_IN_S,
    FIRST_WAIT_WITHOUT_RETRY_AFTER_S,
    INSTALLATION_TOKEN_LIFETIME_S,
    INSTALLATION_TOKEN_PERMISSIONS,
    INSTALLATION_TOKEN_REFRESH_MARGIN_S,
    INSTALLATION_TOKEN_UNUSABLE_MARGIN_S,
    LONGEST_WAIT_WITHOUT_RETRY_AFTER_S,
    NEW_TOKEN_REPLICATION_S,
)
from github_auth import (
    AppSettings,
    AuthSettingsInvalid,
    InstallationToken,
    PersonalAccessToken,
    TokenAnswerUnreadable,
    TokenState,
    after_failed_refresh,
    after_refresh,
    after_rejected_token,
    app_jwt,
    auth_settings_from_environment,
    installation_token_request,
    read_private_key,
    response_to_rejected_token,
    token_from_answer,
    token_repository_names,
    usable_token,
    wants_refresh,
)

NOW = 1_800_000_000.0  # time.time()
MONOTONIC = 5_000.0  # time.monotonic()
# The length of GitHub's newer installation tokens (ghs_APPID_JWT), about 520 characters
LONG_TOKEN = "ghs_" + "a" * 516
APP_ENV = {
    "GITHUB_APP_CLIENT_ID": "Iv23liExample",
    "GITHUB_APP_INSTALLATION_ID": "123456",
    "GITHUB_APP_PRIVATE_KEY_PATH": "/secrets/github-app/private-key.pem",
}


def token(received_at=MONOTONIC, lifetime_s=INSTALLATION_TOKEN_LIFETIME_S):
    return InstallationToken("ghs_secret", received_at, float(lifetime_s))


class AuthSettingsFromEnvironmentTest(unittest.TestCase):
    def test_a_personal_access_token_alone(self):
        environ = {"GITHUB_ACCESS_TOKEN": " ghp_secret\n", "HOME": "/home/x"}
        self.assertEqual(
            auth_settings_from_environment(environ), PersonalAccessToken("ghp_secret")
        )
        self.assertEqual(environ, {"HOME": "/home/x"})

    def test_the_app_with_every_variable(self):
        environ = dict(APP_ENV)
        self.assertEqual(
            auth_settings_from_environment(environ),
            AppSettings("Iv23liExample", 123456, "/secrets/github-app/private-key.pem"),
        )
        self.assertEqual(environ, {})

    def test_the_app_wins_over_a_personal_access_token_and_says_so(self):
        environ = {**APP_ENV, "GITHUB_ACCESS_TOKEN": "ghp_secret"}
        settings = auth_settings_from_environment(environ)
        self.assertIsInstance(settings, AppSettings)
        self.assertTrue(settings.ignored_personal_access_token)
        self.assertEqual(environ, {})

    def test_some_app_variables_refuse_to_start_and_name_the_missing(self):
        environ = {
            "GITHUB_APP_CLIENT_ID": "Iv23liExample",
            "GITHUB_ACCESS_TOKEN": "ghp_secret",
        }
        with self.assertRaises(AuthSettingsInvalid) as raised:
            auth_settings_from_environment(environ)
        message = str(raised.exception)
        self.assertIn("GITHUB_APP_INSTALLATION_ID", message)
        self.assertIn("GITHUB_APP_PRIVATE_KEY_PATH", message)
        self.assertNotIn("ghp_secret", message)
        self.assertEqual(environ, {})  # removed even when refusing

    def test_an_installation_id_that_is_not_a_number(self):
        with self.assertRaises(AuthSettingsInvalid):
            auth_settings_from_environment(
                {**APP_ENV, "GITHUB_APP_INSTALLATION_ID": "12a"}
            )

    def test_no_credentials(self):
        for environ in ({}, {"GITHUB_ACCESS_TOKEN": "  "}):
            with self.subTest(environ=environ), self.assertRaises(AuthSettingsInvalid):
                auth_settings_from_environment(environ)

    def test_a_blank_app_variable_counts_as_unset(self):
        environ = {"GITHUB_APP_CLIENT_ID": " ", "GITHUB_ACCESS_TOKEN": "ghp_secret"}
        self.assertEqual(
            auth_settings_from_environment(environ), PersonalAccessToken("ghp_secret")
        )

    def test_the_token_is_not_in_the_repr(self):
        self.assertNotIn("ghp_secret", repr(PersonalAccessToken("ghp_secret")))


class ReadPrivateKeyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.directory = tempfile.TemporaryDirectory()

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def write(self, name, data):
        path = os.path.join(self.directory.name, name)
        with open(path, "wb") as file:
            file.write(data)
        return path

    def pem(self, key, private_format, encryption=None):
        return key.private_bytes(
            serialization.Encoding.PEM,
            private_format,
            encryption or serialization.NoEncryption(),
        )

    def test_the_key_as_github_issues_it(self):
        # GitHub's download is PKCS#1 ("BEGIN RSA PRIVATE KEY")
        pem = self.pem(self.key, serialization.PrivateFormat.TraditionalOpenSSL)
        self.assertTrue(pem.startswith(b"-----BEGIN RSA PRIVATE KEY-----"))
        key = read_private_key(self.write("github.pem", pem))
        self.assertEqual(key.private_numbers(), self.key.private_numbers())

    def test_a_pkcs8_key(self):
        pem = self.pem(self.key, serialization.PrivateFormat.PKCS8)
        read_private_key(self.write("pkcs8.pem", pem))

    def test_keys_that_are_refused(self):
        cases = {
            "garbage": b"not a key",
            "public key": self.key.public_key().public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            ),
            "encrypted": self.pem(
                self.key,
                serialization.PrivateFormat.PKCS8,
                serialization.BestAvailableEncryption(b"password"),
            ),
            "not RSA": self.pem(
                ec.generate_private_key(ec.SECP256R1()),
                serialization.PrivateFormat.PKCS8,
            ),
        }
        for name, data in cases.items():
            with self.subTest(name), self.assertRaises(AuthSettingsInvalid) as raised:
                read_private_key(self.write(f"{name}.pem", data))
            self.assertIsNone(raised.exception.__cause__)
            self.assertNotIn("PRIVATE KEY", str(raised.exception))

    def test_a_missing_file(self):
        with self.assertRaises(AuthSettingsInvalid) as raised:
            read_private_key(os.path.join(self.directory.name, "missing.pem"))
        self.assertIsNone(raised.exception.__cause__)


class AppJwtTest(unittest.TestCase):
    def test_claims_and_signature(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        encoded = app_jwt("Iv23liExample", key, NOW + 0.9)
        self.assertEqual(jwt.get_unverified_header(encoded)["alg"], "RS256")
        claims = jwt.decode(
            encoded,
            key.public_key(),
            algorithms=["RS256"],
            options={"verify_exp": False, "verify_iat": False},
        )
        self.assertEqual(
            claims,
            {
                "iat": int(NOW) - APP_JWT_BACKDATE_S,
                "exp": int(NOW) + APP_JWT_EXPIRES_IN_S,
                "iss": "Iv23liExample",
            },
        )

    def test_github_s_limits(self):
        # iat in the past, exp at most 10 minutes ahead even with a few seconds of drift
        self.assertGreaterEqual(APP_JWT_BACKDATE_S, 30)
        self.assertLessEqual(APP_JWT_EXPIRES_IN_S, 10 * 60 - 30)


class TokenRequestTest(unittest.TestCase):
    def test_repository_names(self):
        self.assertEqual(
            token_repository_names(["WATonomous/infra-config", "watonomous/slurm-gha"]),
            ["infra-config", "slurm-gha"],
        )

    def test_repository_names_that_are_refused(self):
        for full_names in (
            ["WATonomous/infra-config", "other/repo"],
            ["infra-config"],
            ["WATonomous/"],
            ["/infra-config"],
            ["a/b/c"],
            [],
        ):
            with self.subTest(full_names), self.assertRaises(ValueError):
                token_repository_names(full_names)

    def test_the_request_is_narrowed(self):
        url, body = installation_token_request(
            "https://api.github.com", 123456, ["infra-config"]
        )
        self.assertEqual(
            url, "https://api.github.com/app/installations/123456/access_tokens"
        )
        self.assertEqual(
            body,
            {
                "repositories": ["infra-config"],
                "permissions": {"actions": "read", "administration": "write"},
            },
        )
        body["permissions"]["contents"] = "write"
        self.assertNotIn("contents", INSTALLATION_TOKEN_PERMISSIONS)


class TokenFromAnswerTest(unittest.TestCase):
    DATE = "Mon, 07 Dec 2026 17:00:00 GMT"

    def test_a_long_token_timed_by_github_s_clock(self):
        body = {"token": LONG_TOKEN, "expires_at": "2026-12-07T17:59:30Z"}
        received = token_from_answer(body, self.DATE, MONOTONIC)
        self.assertEqual(received.value, LONG_TOKEN)
        self.assertEqual(received.received_at, MONOTONIC)
        self.assertEqual(received.lifetime_s, 3570)
        self.assertNotIn(LONG_TOKEN, repr(received))

    def test_without_a_date_the_documented_hour(self):
        body = {"token": "ghs_x", "expires_at": "2026-12-07T18:00:00Z"}
        for date in (None, "", "not a date"):
            with self.subTest(date=date):
                received = token_from_answer(body, date, MONOTONIC)
                self.assertEqual(received.lifetime_s, INSTALLATION_TOKEN_LIFETIME_S)

    def test_never_longer_than_the_documented_hour(self):
        body = {"token": "ghs_x", "expires_at": "2026-12-08T17:00:00Z"}
        received = token_from_answer(body, self.DATE, MONOTONIC)
        self.assertEqual(received.lifetime_s, INSTALLATION_TOKEN_LIFETIME_S)

    def test_an_offset_other_than_z(self):
        body = {"token": "ghs_x", "expires_at": "2026-12-07T12:30:00-05:00"}
        self.assertEqual(token_from_answer(body, self.DATE, MONOTONIC).lifetime_s, 1800)

    def test_answers_that_are_refused(self):
        cases = {
            "no token": {"expires_at": "2026-12-07T18:00:00Z"},
            "empty token": {"token": "", "expires_at": "2026-12-07T18:00:00Z"},
            "not a string": {"token": 5, "expires_at": "2026-12-07T18:00:00Z"},
            "a space": {"token": "ghs_a b", "expires_at": "2026-12-07T18:00:00Z"},
            "a line break": {
                "token": "ghs_a\nX: y",
                "expires_at": "2026-12-07T18:00:00Z",
            },
            "not ASCII": {"token": "ghs_é", "expires_at": "2026-12-07T18:00:00Z"},
            "no expiry": {"token": "ghs_secret"},
            "an expiry without offset": {
                "token": "ghs_secret",
                "expires_at": "2026-12-07T18:00:00",
            },
            "an expiry that is not a time": {
                "token": "ghs_secret",
                "expires_at": "soon",
            },
            "already expired": {
                "token": "ghs_secret",
                "expires_at": "2026-12-07T16:59:00Z",
            },
            "expiring within the margin": {
                "token": "ghs_secret",
                "expires_at": "2026-12-07T17:00:30Z",
            },
        }
        for name, body in cases.items():
            with self.subTest(name), self.assertRaises(TokenAnswerUnreadable) as raised:
                token_from_answer(body, self.DATE, MONOTONIC)
            self.assertNotIn("ghs_secret", str(raised.exception))


class TokenLifeTest(unittest.TestCase):
    def test_an_hour_s_token(self):
        held = token()
        self.assertEqual(
            held.refresh_at,
            MONOTONIC
            + INSTALLATION_TOKEN_LIFETIME_S
            - INSTALLATION_TOKEN_REFRESH_MARGIN_S,
        )
        self.assertEqual(
            held.usable_until,
            MONOTONIC
            + INSTALLATION_TOKEN_LIFETIME_S
            - INSTALLATION_TOKEN_UNUSABLE_MARGIN_S,
        )
        self.assertLess(held.refresh_at, held.usable_until)

    def test_a_short_token_is_kept_half_its_life(self):
        held = token(lifetime_s=600)
        self.assertEqual(held.refresh_at, MONOTONIC + 300)

    def test_refresh_and_use_over_a_token_s_life(self):
        state = TokenState()
        self.assertTrue(wants_refresh(state, MONOTONIC))
        self.assertIsNone(usable_token(state, MONOTONIC))

        state = after_refresh(token())
        held = state.token
        self.assertFalse(wants_refresh(state, held.refresh_at - 1))
        self.assertIs(usable_token(state, held.refresh_at - 1), held)
        self.assertTrue(wants_refresh(state, held.refresh_at))
        self.assertIs(usable_token(state, held.usable_until - 1), held)
        self.assertIsNone(usable_token(state, held.usable_until))


class FailedRefreshTest(unittest.TestCase):
    def test_the_old_token_is_kept_and_the_wait_doubles_to_its_cap(self):
        state = after_refresh(token())
        now = state.token.refresh_at
        waits = []
        for _ in range(8):
            state = after_failed_refresh(state, now)
            waits.append(state.no_refresh_before - now)
            self.assertFalse(wants_refresh(state, now))
            self.assertTrue(wants_refresh(state, state.no_refresh_before))
        self.assertEqual(waits[0], FIRST_WAIT_WITHOUT_RETRY_AFTER_S)
        self.assertEqual(waits[1], 2 * FIRST_WAIT_WITHOUT_RETRY_AFTER_S)
        self.assertEqual(waits[-1], LONGEST_WAIT_WITHOUT_RETRY_AFTER_S)
        self.assertEqual(state.token, token())
        self.assertEqual(after_refresh(token()).failed_refreshes, 0)

    def test_the_wait_github_asks_for(self):
        state = after_failed_refresh(TokenState(), MONOTONIC, wait_github_asks_for_s=7)
        self.assertEqual(state.no_refresh_before, MONOTONIC + 7)


class RejectedTokenTest(unittest.TestCase):
    def test_a_new_token_is_sent_again_after_a_wait(self):
        held = token()
        self.assertEqual(response_to_rejected_token(held, MONOTONIC), "wait")
        self.assertEqual(
            response_to_rejected_token(held, MONOTONIC + NEW_TOKEN_REPLICATION_S - 0.1),
            "wait",
        )

    def test_an_older_token_is_replaced(self):
        held = token()
        self.assertEqual(
            response_to_rejected_token(held, MONOTONIC + NEW_TOKEN_REPLICATION_S),
            "refresh",
        )

    def test_a_rejected_token_is_dropped_and_a_refresh_is_due_at_once(self):
        state = after_failed_refresh(after_refresh(token()), MONOTONIC + 100)
        state = after_rejected_token(state)
        self.assertIsNone(state.token)
        self.assertTrue(wants_refresh(state, MONOTONIC + 100))


if __name__ == "__main__":
    unittest.main()
