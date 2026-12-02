"""Real image/import/OIDC compatibility checks against an isolated provider."""
import base64
import hashlib
import html
import hmac
import re
import secrets
import time
import unittest
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
import jwt

PUBLIC = "http://auth.fixture:1014"
ADMIN = "http://admin.auth.fixture:1015"
ISSUER = PUBLIC + "/realms/inout"
CLIENT_SECRET = "isolated-keycloak-test-client-secret"
CALLBACK = "http://app.fixture:1018/api/auth/callback/keycloak"
CONTINUATION_CALLBACK = CALLBACK + "-required-actions"
PASSWORD_ACTION_CALLBACKS = [
    CALLBACK + "-password-setup",
    CALLBACK + "-password-change",
]


class KeycloakCompatibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = httpx.Client(timeout=20, follow_redirects=False, trust_env=False)
        login = cls.client.post(ADMIN + "/realms/master/protocol/openid-connect/token", data={
            "grant_type": "password", "client_id": "admin-cli", "username": "fixture-master",
            "password": "isolated-keycloak-test-master-password",
        })
        if login.status_code != 200:
            raise AssertionError(f"Fixture master login failed (HTTP {login.status_code})")
        cls.master_token = login.json()["access_token"]
        cls.master_refresh = login.json()["refresh_token"]
        cls.master_expires_at = time.time() + login.json()["expires_in"]
        cls.jwks = cls.client.get(ISSUER + "/protocol/openid-connect/certs").json()
        cls.admin_request("POST", "/roles", json={"name": "fixture-unrelated-role"}).raise_for_status()
        unrelated_role = cls.admin_request("GET", "/roles/fixture-unrelated-role").json()
        cls.users = {}
        for role in ("operator", "zone-admin"):
            username = "fixture-" + role
            password = secrets.token_urlsafe(32)
            created = cls.admin_request("POST", "/users", json={
                "username": username, "enabled": True, "email": username + "@example.invalid",
                "firstName": "Compatibility", "lastName": "Fixture", "emailVerified": True,
                "requiredActions": [], "credentials": [{"type": "password", "value": password, "temporary": False}],
            })
            if created.status_code != 201:
                raise AssertionError(f"Fixture creation failed (HTTP {created.status_code})")
            user_id = created.headers["location"].rsplit("/", 1)[1]
            cls.users[role] = {"id": user_id, "username": username, "password": password}
            defaults = cls.admin_request("GET", f"/users/{user_id}/role-mappings/realm").json()
            if defaults:
                cls.admin_request("DELETE", f"/users/{user_id}/role-mappings/realm", json=defaults).raise_for_status()
            mapping = cls.admin_request("GET", "/roles/" + role).json()
            cls.admin_request("POST", f"/users/{user_id}/role-mappings/realm", json=[mapping, unrelated_role]).raise_for_status()
        # Ensure the public boundary holds even if SCIM is enabled explicitly.
        cls.admin_request("PUT", "", json={"scimApiEnabled": True}).raise_for_status()

    @classmethod
    def tearDownClass(cls):
        for user in cls.users.values():
            cls.admin_request("DELETE", "/users/" + user["id"]).raise_for_status()
        cls.admin_request("DELETE", "/roles/fixture-unrelated-role").raise_for_status()
        cls.client.close()

    @classmethod
    def admin_request(cls, method, path, **kwargs):
        # The master admin-cli token lasts one minute. A full real-provider
        # suite can exceed that without changing the realm's security policy.
        if time.time() >= cls.master_expires_at - 10:
            renewed = cls.client.post(ADMIN + "/realms/master/protocol/openid-connect/token", data={
                "grant_type": "refresh_token", "client_id": "admin-cli", "refresh_token": cls.master_refresh,
            })
            renewed.raise_for_status()
            cls.master_token = renewed.json()["access_token"]
            cls.master_refresh = renewed.json()["refresh_token"]
            cls.master_expires_at = time.time() + renewed.json()["expires_in"]
        return cls.client.request(method, ADMIN + "/admin/realms/inout" + path,
            headers={"Authorization": "Bearer " + cls.master_token}, **kwargs)

    def verify_token(self, token, audience):
        kid = jwt.get_unverified_header(token)["kid"]
        key = next(key for key in self.jwks["keys"] if key["kid"] == kid)
        return jwt.decode(token, jwt.PyJWK.from_dict(key, algorithm="RS256").key,
            algorithms=["RS256"], audience=audience, issuer=ISSUER)

    def assert_application_token_pair(self, tokens, identity, access):
        # Confirm the real provider's token kinds and any optional OIDC binding
        # claims before the application's token validator relies on them.
        self.assertEqual(identity.get("typ"), "ID")
        self.assertEqual(access.get("typ"), "Bearer")
        self.assertEqual(identity["sub"], access["sub"])
        self.assertEqual(identity.get("azp"), "inout-frontend")
        self.assertEqual(access.get("azp"), "inout-frontend")
        for claim in ("sid", "session_state"):
            if claim in identity and claim in access:
                self.assertIsInstance(identity[claim], str)
                self.assertTrue(identity[claim])
                self.assertEqual(identity[claim], access[claim])
        if "at_hash" in identity:
            digest = hashlib.sha256(tokens["access_token"].encode("ascii")).digest()
            expected = base64.urlsafe_b64encode(digest[:len(digest) // 2]).rstrip(b"=").decode()
            self.assertEqual(identity["at_hash"], expected)

    @staticmethod
    def otp_code(secret):
        counter = int(time.time()) // 30
        digest = hmac.new(secret, counter.to_bytes(8, "big"), hashlib.sha1).digest()
        offset = digest[-1] & 15
        return str((int.from_bytes(digest[offset:offset + 4], "big") & 0x7fffffff) % 1_000_000).zfill(6)

    def follow_provider_action(self, browser, response):
        for _ in range(3):
            if response.status_code not in (302, 303):
                return response
            location = urljoin(PUBLIC, response.headers["location"])
            self.assertEqual(urlparse(location).netloc, urlparse(PUBLIC).netloc)
            response = browser.get(location)
        return response

    def sign_in(self, role, client_id="inout-frontend", password_update=None, configure_otp=False, continue_actions=False):
        user = self.users[role]
        verifier = secrets.token_urlsafe(32)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(16)
        nonce = secrets.token_urlsafe(16)
        redirect = {
            "inout-frontend": CONTINUATION_CALLBACK if continue_actions else CALLBACK,
            "inout-postman": "https://oauth.pstmn.io/v1/callback",
            "account-console": ISSUER + "/account/",
        }[client_id]
        with httpx.Client(timeout=20, follow_redirects=False, trust_env=False) as browser:
            page = browser.get(ISSUER + "/protocol/openid-connect/auth", params={
                "client_id": client_id, "redirect_uri": redirect, "response_type": "code", "scope": "openid profile email",
                "state": state, "nonce": nonce, "code_challenge": challenge, "code_challenge_method": "S256",
                "prompt": "login", "max_age": "0",
                **({"kc_idp_hint": ""} if continue_actions else {}),
            })
            self.assertEqual(page.status_code, 200, "OIDC login must present the password form")
            self.assertEqual(page.headers.get("X-RateLimit-Limit-Minute"), "600")
            self.assertNotIn("/css/inout.css", page.text, "Account setup must use the built-in provider pages")
            form = re.search(r'<form\b[^>]*id="kc-form-login"[^>]*>', page.text)
            self.assertIsNotNone(form, "Built-in login form is missing")
            action = html.unescape(re.search(r'action="([^"]+)"', form[0])[1])
            self.assertEqual(urlparse(action).netloc, urlparse(PUBLIC).netloc, "Credentials must stay on the fixture provider")
            completed = browser.post(action, data={"username": user["username"], "password": user["password"], "credentialId": ""})
            if configure_otp:
                completed = self.follow_provider_action(browser, completed)
                self.assertEqual(completed.status_code, 200)
                manual = re.search(r'<a\b[^>]*id="mode-manual"[^>]*>', completed.text)
                self.assertIsNotNone(manual, "Stock OTP setup must retain the manual alternative to its QR code")
                manual_url = urljoin(PUBLIC, html.unescape(re.search(r'href="([^"]+)"', manual[0])[1]))
                self.assertEqual(urlparse(manual_url).netloc, urlparse(PUBLIC).netloc)
                completed = browser.get(manual_url)
                encoded = re.search(r'id="kc-totp-secret-key"[^>]*>([^<]+)<', completed.text)
                self.assertIsNotNone(encoded)
                encoded = re.sub(r"\s", "", html.unescape(encoded[1]))
                secret = base64.b32decode(encoded + "=" * (-len(encoded) % 8))
                form = re.search(r'<form\b[^>]*id="kc-totp-settings-form"[^>]*>', completed.text)
                self.assertIsNotNone(form, "Stock OTP enrollment form must remain available")
                action = html.unescape(re.search(r'action="([^"]+)"', form[0])[1])
                hidden_secret = re.search(r'<input\b[^>]*name="totpSecret"[^>]*value="([^"]+)"', completed.text)
                self.assertIsNotNone(hidden_secret)
                self.assertEqual(urlparse(action).netloc, urlparse(PUBLIC).netloc)
                user["last_otp_counter"] = int(time.time()) // 30
                completed = browser.post(action, data={"totp": self.otp_code(secret),
                    "totpSecret": html.unescape(hidden_secret[1]), "userLabel": "Isolated fixture authenticator", "mode": "manual"})
                self.assertEqual(completed.status_code, 302, "OTP enrollment must complete before issuing a code")
                user["otp_secret"] = secret
            elif user.get("otp_secret"):
                completed = self.follow_provider_action(browser, completed)
                self.assertEqual(completed.status_code, 200)
                form = re.search(r'<form\b[^>]*id="kc-otp-login-form"[^>]*>', completed.text)
                self.assertIsNotNone(form, "Enrolled users must see the stock OTP challenge")
                action = html.unescape(re.search(r'action="([^"]+)"', form[0])[1])
                self.assertEqual(urlparse(action).netloc, urlparse(PUBLIC).netloc)
                # Keycloak rejects replay of the enrollment code. Use a new
                # TOTP window, preserving its default replay protection.
                while int(time.time()) // 30 <= user.get("last_otp_counter", -1):
                    time.sleep(0.25)
                valid_code = self.otp_code(user["otp_secret"])
                rejected = browser.post(action, data={"otp": str((int(valid_code) + 1) % 1_000_000).zfill(6)})
                self.assertEqual(rejected.status_code, 200, "An incorrect OTP must retain the challenge")
                form = re.search(r'<form\b[^>]*id="kc-otp-login-form"[^>]*>', rejected.text)
                self.assertIsNotNone(form)
                action = html.unescape(re.search(r'action="([^"]+)"', form[0])[1])
                self.assertEqual(urlparse(action).netloc, urlparse(PUBLIC).netloc)
                completed = browser.post(action, data={"otp": self.otp_code(user["otp_secret"])})
            if password_update is not None:
                # Exercise the provider's browser UPDATE_PASSWORD action, which
                # can bypass application endpoints and their validation.
                for _ in range(3):
                    if completed.status_code not in (302, 303):
                        break
                    location = completed.headers["location"]
                    self.assertEqual(urlparse(location).netloc, urlparse(PUBLIC).netloc)
                    completed = browser.get(location)
                form = re.search(r'<form\b[^>]*id="kc-passwd-update-form"[^>]*>', completed.text)
                self.assertEqual(completed.status_code, 200)
                self.assertIsNotNone(form)
                action = html.unescape(re.search(r'action="([^"]+)"', form[0])[1])
                self.assertEqual(urlparse(action).netloc, urlparse(PUBLIC).netloc)
                rejected = browser.post(action, data={"password-new": "x", "password-confirm": "different"})
                self.assertEqual(rejected.status_code, 200, "Mismatched confirmation must remain on the provider form")
                form = re.search(r'<form\b[^>]*id="kc-passwd-update-form"[^>]*>', rejected.text)
                self.assertIsNotNone(form, "Rejected password must not complete the required action")
                action = html.unescape(re.search(r'action="([^"]+)"', form[0])[1])
                self.assertEqual(urlparse(action).netloc, urlparse(PUBLIC).netloc)
                completed = browser.post(action, data={
                    "password-new": password_update, "password-confirm": password_update,
                })
                self.assertEqual(completed.status_code, 302, "Strong password must complete the required action")
                user["password"] = password_update
            self.assertEqual(completed.status_code, 302, "Fresh fixture login must complete")
            callback = urlparse(completed.headers["location"])
            self.assertEqual(callback._replace(query="", fragment="").geturl(), redirect)
            query = parse_qs(callback.query)
            self.assertEqual(query["state"], [state])
            exchanged = browser.post(ISSUER + "/protocol/openid-connect/token", data={
                "grant_type": "authorization_code", "client_id": client_id, "code": query["code"][0],
                "redirect_uri": redirect, "code_verifier": verifier,
                **({"client_secret": CLIENT_SECRET} if client_id == "inout-frontend" else {}),
            })
            self.assertEqual(exchanged.status_code, 200, "S256 authorization-code exchange must succeed")
            tokens = exchanged.json()
            id_claims = self.verify_token(tokens["id_token"], client_id)
            self.assertEqual(id_claims["nonce"], nonce)
            self.assertGreaterEqual(id_claims["auth_time"], time.time() - 60)
            if client_id == "inout-frontend":
                access = self.verify_token(tokens["access_token"], "inout-frontend")
                self.assert_application_token_pair(tokens, id_claims, access)
            return tokens, id_claims

    def direct_sign_in(self, role, otp=None):
        # Preserve this helper's historical name for callers; application login
        # now uses the extension's proof and one-use S256 code exchange.
        user = self.users[role]
        verifier = secrets.token_urlsafe(32)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        interaction_base = ADMIN + "/realms/inout/inout-auth"
        client_auth = httpx.BasicAuth("inout-frontend", CLIENT_SECRET)
        proof = self.client.post(interaction_base + "/verify", auth=client_auth, json={
            "mode": "login", "username": user["username"], "currentPassword": user["password"],
            "codeChallenge": challenge, **({"otp": otp} if otp is not None else {})})
        self.assertEqual(proof.status_code, 200, "The custom app form must accept a fully configured account")
        ticket = proof.json()
        self.assertEqual(ticket["subject"], user["id"])
        self.assertEqual(ticket["expiresIn"], 30)
        self.assertNotIn("access_token", ticket)
        result = self.client.post(interaction_base + "/token", auth=client_auth,
            json={"code": ticket["code"], "codeVerifier": verifier})
        if result.status_code != 200:
            error = result.json()
            self.fail("The confidential app form rejected a fully configured account: "
                f"HTTP {result.status_code}, {error.get('error')}, {error.get('error_description')}")
        tokens = result.json()
        claims = self.verify_token(tokens["id_token"], "inout-frontend")
        access = self.verify_token(tokens["access_token"], "inout-frontend")
        self.assertEqual(claims["sub"], user["id"])
        self.assertEqual(access["sub"], user["id"])
        self.assert_application_token_pair(tokens, claims, access)
        # The custom provider records authentication time after proof. A signed
        # token issuance time is not evidence of a fresh authentication.
        self.assertIn("auth_time", claims)
        authenticated = claims["auth_time"]
        self.assertIsInstance(authenticated, int)
        self.assertGreaterEqual(authenticated, time.time() - 30)
        self.assertLessEqual(authenticated, time.time() + 1)
        if "auth_time" in access:
            self.assertEqual(access["auth_time"], authenticated)
        return tokens, claims

    def test_import_discovery_and_separate_admin_console(self):
        discovery = self.client.get(ISSUER + "/.well-known/openid-configuration")
        self.assertEqual(discovery.status_code, 200)
        self.assertEqual(discovery.headers.get("X-RateLimit-Limit-Minute"), "600")
        self.assertEqual(discovery.json()["issuer"], ISSUER)
        self.assertEqual(discovery.json()["authorization_endpoint"], ISSUER + "/protocol/openid-connect/auth")
        clients = self.admin_request("GET", "/clients?clientId=inout-frontend")
        self.assertEqual(clients.status_code, 200)
        client = clients.json()[0]
        self.assertCountEqual(client["redirectUris"], [CALLBACK, *PASSWORD_ACTION_CALLBACKS, CONTINUATION_CALLBACK])
        self.assertEqual(client["webOrigins"], ["http://app.fixture:1018"])
        self.assertIs(client["standardFlowEnabled"], True)
        self.assertIs(client["directAccessGrantsEnabled"], False)
        self.assertEqual(client["attributes"]["inout.app-interactions.enabled"], "true")
        self.assertIs(client["implicitFlowEnabled"], False)
        self.assertEqual(client["attributes"]["pkce.code.challenge.method"], "S256")
        for client_id in ("inout-frontend", "inout-postman"):
            scoped_client = self.admin_request("GET", "/clients?clientId=" + client_id).json()[0]
            self.assertIs(scoped_client["fullScopeAllowed"], False)
            scope_roles = self.admin_request("GET", f"/clients/{scoped_client['id']}/scope-mappings/realm").json()
            expected_roles = {"zone-admin", "operator", "master-admin"} if client_id == "inout-frontend" else {"zone-admin", "operator"}
            self.assertEqual({role["name"] for role in scope_roles}, expected_roles)
        self.assertEqual(set(client["attributes"]["post.logout.redirect.uris"].split("##")), {
            "http://app.fixture:1018/login", "http://app.fixture:1018/logout/complete",
        })
        for method in ("GET", "HEAD"):
            for path in ("/", "/admin", "/admin/"):
                with self.subTest(method=method, path=path):
                    entry = self.client.request(method, ADMIN + path)
                    self.assertEqual(entry.status_code, 302)
                    self.assertEqual(entry.headers.get("Location"), "/admin/master/console/")
                    self.assertEqual(urljoin(ADMIN, entry.headers["Location"]), ADMIN + "/admin/master/console/")
                    self.assertEqual(entry.headers.get("Cache-Control"), "no-store")
                    self.assertEqual(entry.history, [])
                    public = self.client.request(method, PUBLIC + path, headers={
                        "Host": "admin.auth.fixture:1015", "InoutListener": "1015",
                        "X-Forwarded-Host": "admin.auth.fixture:1015", "X-Forwarded-Port": "1015",
                    })
                    self.assertEqual(public.status_code, 404)
                    self.assertIsNone(public.headers.get("Location"))
        console = self.client.get(ADMIN + "/admin/master/console/")
        self.assertEqual(console.status_code, 200)
        self.assertIsNone(console.headers.get("X-RateLimit-Limit-Minute"))
        self.assertIn(ADMIN, console.text, "Admin Console must advertise the separate administration origin")

    def test_frontend_roles_refresh_logout_and_provider_admin_boundary(self):
        for role in ("operator", "zone-admin"):
            with self.subTest(role=role):
                tokens, login_claims = self.direct_sign_in(role)
                access = self.verify_token(tokens["access_token"], "inout-frontend")
                self.assert_scoped_application_claims(access, role)
                self.assertIn("kc-admin-api", access.get("scope", "").split(),
                    "Delegated Keycloak Admin REST calls require the built-in kc-admin-api scope")
                self.assertIn(PUBLIC + "/admin/realms/inout", [access["aud"]] if isinstance(access["aud"], str) else access["aud"],
                    "The token must be audience-bound to this realm's Admin REST API")
                self.assertEqual(access["sub"], self.users[role]["id"])
                headers = {"Authorization": "Bearer " + tokens["access_token"]}
                for method in ("GET", "POST", "PUT", "DELETE"):
                    self.assertEqual(self.client.request(method, PUBLIC + "/admin/realms/inout/users", headers=headers).status_code, 404)
                    self.assertEqual(self.client.request(method, ISSUER + "/scim/v2/Users", headers=headers).status_code, 404)
                internal = self.client.get("http://keycloak:1022/admin/realms/inout/users", headers=headers)
                self.assertEqual(internal.status_code, 403,
                    f"Unexpected internal Admin REST response: {internal.text[:256]}; "
                    f"realm-management roles={access.get('resource_access', {}).get('realm-management', {}).get('roles', [])}")
                refresh = self.client.post(ISSUER + "/protocol/openid-connect/token", data={
                    "grant_type": "refresh_token", "client_id": "inout-frontend", "client_secret": CLIENT_SECRET,
                    "refresh_token": tokens["refresh_token"],
                })
                self.assertEqual(refresh.status_code, 200)
                renewed = refresh.json()
                self.assertEqual(self.verify_token(renewed["id_token"], "inout-frontend").get("auth_time"), login_claims.get("auth_time"))
                self.assertEqual(self.verify_token(renewed["access_token"], "inout-frontend")["sub"], access["sub"])
                logout = self.client.post(ISSUER + "/protocol/openid-connect/revoke", data={
                    "client_id": "inout-frontend", "client_secret": CLIENT_SECRET,
                    "token_type_hint": "refresh_token", "token": renewed["refresh_token"],
                })
                self.assertEqual(logout.status_code, 200)
                after_logout = self.client.post(ISSUER + "/protocol/openid-connect/token", data={
                    "grant_type": "refresh_token", "client_id": "inout-frontend", "client_secret": CLIENT_SECRET,
                    "refresh_token": renewed["refresh_token"],
                })
                self.assertEqual(after_logout.status_code, 400, "Revocation must invalidate the app refresh session")

    def test_account_console_self_service_for_both_application_roles(self):
        for role in ("operator", "zone-admin"):
            with self.subTest(role=role):
                tokens, _ = self.sign_in(role, "account-console")
                access = self.verify_token(tokens["access_token"], "account")
                self.assertIn("manage-account", access["resource_access"]["account"]["roles"])
                for path in ("/account/supportedLocales", "/account/?userProfileMetadata=true"):
                    response = self.client.get(ISSUER + path,
                        headers={"Accept": "application/json", "Authorization": "Bearer " + tokens["access_token"]})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.headers.get("X-RateLimit-Limit-Minute"), "600")

    def assert_scoped_application_claims(self, access, role):
        self.assertIn(role, access["realm_access"]["roles"])
        self.assertNotIn("fixture-unrelated-role", access["realm_access"]["roles"],
            "Tokens must exclude user roles outside the client's explicit scope")
        self.assertNotIn("operator" if role == "zone-admin" else "zone-admin", access["realm_access"]["roles"],
            "Scope mappings must never assign a role the user does not hold")
        account_roles = access.get("resource_access", {}).get("account", {}).get("roles", [])
        self.assertTrue({"manage-account", "view-profile"}.issubset(account_roles))
        management_roles = access.get("resource_access", {}).get("realm-management", {}).get("roles", [])
        self.assertEqual(management_roles, [])

    def test_postman_preserves_scoped_api_roles_and_audience(self):
        for role in ("operator", "zone-admin"):
            with self.subTest(role=role):
                tokens, _ = self.sign_in(role, "inout-postman")
                self.assert_scoped_application_claims(self.verify_token(tokens["access_token"], "inout-frontend"), role)

    def test_password_grant_requires_the_confidential_app_and_rejects_invalid_credentials(self):
        user = self.users["operator"]
        for client_id, secret, password, error in (
            ("inout-postman", None, user["password"], "unauthorized_client"),
            ("inout-frontend", None, user["password"], "unauthorized_client"),
            ("inout-frontend", "wrong-isolated-client-secret", user["password"], "unauthorized_client"),
            ("inout-frontend", CLIENT_SECRET, "incorrect-isolated-fixture-password", "unauthorized_client"),
            ("inout-frontend", CLIENT_SECRET, user["password"], "unauthorized_client"),
        ):
            with self.subTest(client=client_id, expected_error=error):
                result = self.client.post(ISSUER + "/protocol/openid-connect/token", data={
                    "grant_type": "password", "client_id": client_id, "username": user["username"], "password": password,
                    **({"client_secret": secret} if secret is not None else {}),
                })
                self.assertIn(result.status_code, (400, 401))
                self.assertEqual(result.json()["error"], error)

    def test_disabled_accounts_cannot_use_the_app_password_grant(self):
        username = "fixture-disabled-" + secrets.token_hex(4)
        password = secrets.token_urlsafe(32)
        created = self.admin_request("POST", "/users", json={
            "username": username, "enabled": False, "email": username + "@example.invalid",
            "firstName": "Disabled", "lastName": "Fixture", "emailVerified": True,
            "requiredActions": [], "credentials": [{"type": "password", "value": password, "temporary": False}],
        })
        self.assertEqual(created.status_code, 201)
        user_id = created.headers["location"].rsplit("/", 1)[1]
        try:
            role = self.admin_request("GET", "/roles/operator").json()
            self.admin_request("POST", f"/users/{user_id}/role-mappings/realm", json=[role]).raise_for_status()
            rejected = self.client.post(ADMIN + "/realms/inout/inout-auth/verify",
                auth=httpx.BasicAuth("inout-frontend", CLIENT_SECRET), json={"mode": "login",
                    "username": username, "currentPassword": password,
                    "codeChallenge": base64.urlsafe_b64encode(hashlib.sha256(secrets.token_bytes(32)).digest()).rstrip(b"=").decode()})
            self.assertEqual(rejected.status_code, 401)
            self.assertEqual(rejected.json(), {"error": "credentials"})
            for claim in ("access_token", "id_token", "refresh_token"):
                self.assertNotIn(claim, rejected.json(), "Disabled accounts must receive no session credentials")
        finally:
            self.admin_request("DELETE", "/users/" + user_id).raise_for_status()

    def test_public_oidc_login_returns_to_app_and_requires_pkce(self):
        params = {"client_id": "inout-frontend", "redirect_uri": CALLBACK, "response_type": "code",
            "scope": "openid", "state": secrets.token_urlsafe(16), "nonce": secrets.token_urlsafe(16), "prompt": "login"}
        # Enforcing S256 must reject a code request that omits the challenge.
        missing_pkce = self.client.get(ISSUER + "/protocol/openid-connect/auth", params=params)
        if missing_pkce.status_code in (302, 303):
            self.assertEqual(parse_qs(urlparse(missing_pkce.headers["location"]).query).get("error"), ["invalid_request"])
        else:
            self.assertEqual(missing_pkce.status_code, 400)
        verifier = secrets.token_urlsafe(32)
        params.update(code_challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode(),
            code_challenge_method="S256")
        with httpx.Client(timeout=20, follow_redirects=False, trust_env=False) as browser:
            page = browser.get(ISSUER + "/protocol/openid-connect/auth", params=params)
            self.assertEqual(page.status_code, 200)
            self.assertIn("Returning to InOut sign-in.", page.text)
            self.assertIn('href="http://app.fixture:1018/login?error=identity_provider_failure"', page.text)
            self.assertNotIn('id="kc-form-login"', page.text)
            self.assertNotIn("login-actions/reset-credentials", page.text)

    def test_required_totp_enrollment_completes_in_browser(self):
        username = "fixture-mfa-" + secrets.token_hex(4)
        created = self.admin_request("POST", "/users", json={"username": username, "enabled": True,
            "email": username + "@example.invalid", "firstName": "MFA", "lastName": "Fixture", "emailVerified": True,
            "requiredActions": ["CONFIGURE_TOTP"],
            "credentials": [{"type": "password", "value": secrets.token_urlsafe(32), "temporary": False}]})
        self.assertEqual(created.status_code, 201)
        user_id = created.headers["location"].rsplit("/", 1)[1]
        password = secrets.token_urlsafe(32)
        try:
            role = self.admin_request("GET", "/roles/operator").json()
            self.admin_request("POST", f"/users/{user_id}/role-mappings/realm", json=[role]).raise_for_status()
            self.admin_request("PUT", f"/users/{user_id}/reset-password", json={
                "type": "password", "value": password, "temporary": False}).raise_for_status()
            self.users["mfa"] = {"id": user_id, "username": username, "password": password}
            challenge = base64.urlsafe_b64encode(hashlib.sha256(secrets.token_bytes(32)).digest()).rstrip(b"=").decode()
            proof = {"mode": "login", "username": username, "currentPassword": password, "codeChallenge": challenge}
            client_auth = httpx.BasicAuth("inout-frontend", CLIENT_SECRET)
            interactions = ADMIN + "/realms/inout/inout-auth"
            incomplete = self.client.post(interactions + "/verify", auth=client_auth, json=proof)
            self.assertEqual(incomplete.status_code, 409, "App login must not bypass mandatory OTP enrollment")
            self.assertEqual(incomplete.json(), {"error": "not_ready", "subject": user_id})
            pending = self.client.post(interactions + "/required-actions", auth=client_auth, json={"subject": user_id})
            self.assertEqual(pending.status_code, 409)
            _, identity = self.sign_in("mfa", configure_otp=True, continue_actions=True)
            self.assertEqual(identity["sub"], user_id)
            user = self.admin_request("GET", f"/users/{user_id}").json()
            self.assertEqual(user["requiredActions"], [])
            ready = self.client.post(interactions + "/required-actions", auth=client_auth, json={"subject": user_id})
            self.assertEqual(ready.json(), {"ok": True})
        finally:
            self.admin_request("DELETE", "/users/" + user_id).raise_for_status()
            self.users.pop("mfa", None)

    def test_required_webauthn_actions_present_native_registration(self):
        user = self.users["zone-admin"]
        path = "/users/" + user["id"]
        try:
            for required_action in ("webauthn-register", "webauthn-register-passwordless"):
                with self.subTest(action=required_action):
                    self.admin_request("PUT", path, json={"requiredActions": [required_action]}).raise_for_status()
                    with httpx.Client(timeout=20, follow_redirects=False, trust_env=False) as browser:
                        challenge = base64.urlsafe_b64encode(hashlib.sha256(secrets.token_bytes(32)).digest()).rstrip(b"=").decode()
                        page = browser.get(ISSUER + "/protocol/openid-connect/auth", params={
                            "client_id": "inout-frontend", "redirect_uri": CONTINUATION_CALLBACK, "response_type": "code",
                            "scope": "openid", "state": secrets.token_urlsafe(16), "nonce": secrets.token_urlsafe(16),
                            "code_challenge": challenge, "code_challenge_method": "S256",
                            "prompt": "login", "max_age": "0", "kc_idp_hint": "",
                        })
                        form = re.search(r'<form\b[^>]*id="kc-form-login"[^>]*>', page.text)
                        self.assertIsNotNone(form)
                        target = html.unescape(re.search(r'action="([^"]+)"', form[0])[1])
                        self.assertEqual(urlparse(target).netloc, urlparse(PUBLIC).netloc)
                        result = self.follow_provider_action(browser, browser.post(target, data={
                            "username": user["username"], "password": user["password"], "credentialId": "",
                        }))
                        self.assertEqual(result.status_code, 200)
                        self.assertIn('id="registerWebAuthn"', result.text)
                    self.assertEqual(self.admin_request("GET", path).json()["requiredActions"], [required_action])
        finally:
            self.admin_request("PUT", path, json={"requiredActions": []}).raise_for_status()

    def test_wrong_password_is_generic_and_provider_login_returns_to_app(self):
        errors = []
        client_auth = httpx.BasicAuth("inout-frontend", CLIENT_SECRET)
        for username in (self.users["operator"]["username"], "fixture-user-does-not-exist"):
            rejected = self.client.post(ADMIN + "/realms/inout/inout-auth/verify", auth=client_auth, json={
                "mode": "login", "username": username, "currentPassword": "incorrect-isolated-fixture-password",
                "codeChallenge": base64.urlsafe_b64encode(hashlib.sha256(secrets.token_bytes(32)).digest()).rstrip(b"=").decode(),
            })
            self.assertEqual(rejected.status_code, 401)
            errors.append(rejected.json())
        self.assertEqual(errors, [{"error": "credentials"}, {"error": "credentials"}],
            "An unknown account and an incorrect password must have the same app-facing error")
        page = self.client.get(ISSUER + "/protocol/openid-connect/auth", params={
            "client_id": "inout-frontend", "redirect_uri": CALLBACK, "response_type": "code", "scope": "openid",
            "state": secrets.token_urlsafe(16), "nonce": secrets.token_urlsafe(16),
            "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(secrets.token_bytes(32)).digest()).rstrip(b"=").decode(),
            "code_challenge_method": "S256",
        })
        self.assertEqual(page.status_code, 200)
        self.assertIn("Returning to InOut sign-in.", page.text)
        self.assertNotIn('id="kc-form-login"', page.text)
    def test_provider_rejects_weak_passwords_without_changing_the_credential(self):
        realm = self.admin_request("GET", "").json()
        self.assertIn("length(12)", realm.get("passwordPolicy", ""))
        self.assertIn("notUsername", realm["passwordPolicy"])
        self.assertIn("notEmail", realm["passwordPolicy"])
        user = self.users["operator"]
        for password in ("x", "password123456"):
            rejected = self.admin_request("PUT", f"/users/{user['id']}/reset-password", json={
                "type": "password", "value": password, "temporary": False,
            })
            self.assertEqual(rejected.status_code, 400, rejected.text)
        self.direct_sign_in("operator")
        self.admin_request("PUT", f"/users/{user['id']}/reset-password", json={
            "type": "password", "value": user["password"], "temporary": True,
        }).raise_for_status()
        challenge = base64.urlsafe_b64encode(hashlib.sha256(secrets.token_bytes(32)).digest()).rstrip(b"=").decode()
        incomplete = self.client.post(ADMIN + "/realms/inout/inout-auth/verify",
            auth=httpx.BasicAuth("inout-frontend", CLIENT_SECRET), json={"mode": "login",
                "username": user["username"], "currentPassword": user["password"], "codeChallenge": challenge})
        self.assertEqual(incomplete.status_code, 409, "App login must not bypass required password updates")
        self.assertEqual(incomplete.json(), {"error": "account_setup_required"},
            "Only the provider's post-proof required-action status may offer account setup")
        new_password = secrets.token_urlsafe(32)
        setup = self.client.post(ADMIN + "/realms/inout/inout-auth/verify",
            auth=httpx.BasicAuth("inout-frontend", CLIENT_SECRET), json={
                "mode": "setup", "username": user["username"], "currentPassword": user["password"],
                "newPassword": new_password, "expectedSubject": user["id"],
            })
        self.assertEqual(setup.status_code, 200, setup.text)
        user["password"] = new_password
        self.direct_sign_in("operator")

if __name__ == "__main__":
    unittest.main(verbosity=2)
