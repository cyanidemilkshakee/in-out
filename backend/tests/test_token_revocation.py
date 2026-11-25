"""Application revocation blocks signed tokens immediately across API workers."""
from datetime import datetime, timezone
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import Depends, FastAPI
import httpx

import auth
import token_revocation


class TokenRevocationTests(unittest.IsolatedAsyncioTestCase):
    async def test_principal_cutoff_rejects_existing_signed_token(self):
        claims = {"sub": "account-1", "jti": "token-1", "iat": 100, "exp": 200}
        with patch("token_revocation._revocation_states", new=AsyncMock(return_value=(100, False))):
            with self.assertRaises(auth.HTTPException) as raised:
                await token_revocation.assert_token_active(claims)
        self.assertEqual(raised.exception.status_code, 401)

    async def test_token_id_revocation_persists_scoped_key_and_expiry(self):
        issuer = "https://identity.test/realms/inout"
        with patch("token_revocation._persist", new=AsyncMock()) as persist, \
             patch("token_revocation.time.time", return_value=100):
            await token_revocation.revoke_token(issuer, "account-1", "token-1", 160)
        persist.assert_awaited_once()
        key, cutoff, expiry = persist.await_args.args
        self.assertNotIn(issuer, key)
        self.assertEqual(cutoff, 0)
        self.assertEqual(expiry, datetime.fromtimestamp(160, timezone.utc))

    async def test_revocation_store_outage_blocks_access(self):
        claims = {"sub": "account-1", "jti": "token-1", "iat": 100, "exp": 200}
        with patch("token_revocation._revocation_states", new=AsyncMock(side_effect=OSError)):
            with self.assertRaises(auth.HTTPException) as raised:
                await token_revocation.assert_token_active(claims)
        self.assertEqual(raised.exception.status_code, 503)

    async def test_verified_request_checks_revocation_before_admitting_route(self):
        app = FastAPI()

        @app.get("/protected")
        async def protected(_claims=Depends(auth.verify_authenticated_request)):
            return {"ok": True}

        claims = {"sub": "account-1", "jti": "token-1", "iat": 100,
            "exp": time.time() + 300, "_inout_verified_access_token": True}
        with patch("auth.verify_keycloak_token", return_value=claims), \
             patch("token_revocation._revocation_states", new=AsyncMock(return_value=(100, False))) as revoked:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://isolated") as client:
                response = await client.get("/protected", headers={"Authorization": "Bearer signed-token"})
        self.assertEqual(response.status_code, 401)
        revoked.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
