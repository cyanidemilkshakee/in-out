# Zoho SSO with Keycloak

InOut uses Keycloak as its OIDC provider. Keycloak brokers the user's sign-in to Zoho, then returns the Keycloak session to InOut. The app starts this flow with `kc_idp_hint=zoho`; the Keycloak provider and redirect must match that configuration.

## 1. Create the Zoho OIDC application

Create a server-based OIDC application in the Zoho API Console. You will copy the exact callback from Keycloak and add it to this Zoho application's authorized redirect URIs in step 2. The callback is on Keycloak, not the InOut app host. Zoho requires the redirect URI used in the authorization request to match the URI registered for the application. See [Zoho's OIDC sign-in guide](https://www.zoho.com/developer/oauth/sign-in-using-zoho-oidc.html).

## 2. Add the Zoho OIDC provider in the `inout` realm

In the Keycloak Admin Console, select the `inout` realm, then add an **OpenID Connect v1.0** identity provider. The app sends `kc_idp_hint=zoho`; use the matching provider identifier in Keycloak.

### Copy the redirect URI

Copy the generated **Redirect URI** shown at the top of the form and add that exact value to the Zoho application's authorized redirect URIs. This callback uses the Keycloak hostname, not the InOut app host. In production, use the HTTPS Keycloak hostname configured for the deployment.

### Configure Zoho discovery metadata

**Primary option — discovery endpoint:** Turn **Use discovery endpoint** On and enter the [Zoho `.com` discovery endpoint](https://accounts.zoho.com/.well-known/openid-configuration), which matches the endpoint host shown in your configuration screenshots. Keycloak reads the metadata and fills the issuer and endpoint fields.

Zoho uses different discovery URLs for different data centers. If your organization is hosted elsewhere, choose its region in [Zoho's OIDC guide](https://www.zoho.com/developer/oauth/sign-in-using-zoho-oidc.html) and use that region's discovery endpoint instead.

**Secondary option — import the metadata file:** If you need to upload a file, use [zoho-oidc-discovery-com.json](zoho-oidc-discovery-com.json) with Keycloak's **Import config from file** control. This file is specific to `accounts.zoho.com` and contains public endpoint metadata only. Keycloak supports importing OIDC provider settings from a metadata URL or file; see the [Keycloak OIDC provider guide](https://www.keycloak.org/docs/26.8.1/server_admin/#_identity_broker_oidc).

If you turn discovery off, use endpoint values from the same data center's metadata to populate the fields manually. After discovery or file import, review the populated fields and complete the remaining provider setup in Keycloak.

Set **Default scopes** to `openid email profile`. `openid` requests the OIDC identity, `email` provides the user's email and verification status for invitation linking, and `profile` provides standard profile claims. Do not request `phone` unless InOut needs phone numbers. Zoho documents these scopes in its [OIDC guide](https://www.zoho.com/developer/oauth/sign-in-using-zoho-oidc.html).

Configure other provider options only when required by your Zoho organization. If you need custom claim-to-user mappings, configure them separately under the provider's **Mappers** tab. The provider's **Use PKCE** setting is separate from the app's own Keycloak-to-app PKCE protection, which remains required.

Keep **Trust Email** disabled until a test Zoho ID token confirms `email_verified: true`. Then enable it before applying InOut's invitation flow, which depends on a verified email to link Zoho to the pre-created Keycloak account. If Zoho does not return a verified email claim, resolve that with the Zoho tenant configuration first. Keep the provider visible on the login page so users can choose it; the app can also start the flow directly with `kc_idp_hint=zoho`.

## 3. Apply InOut's invitation-only broker flow

After creating the `zoho` provider and confirming verified email, run the invitation setup check and apply from the repository:

```text
npm run keycloak:invitations:check
npm run keycloak:invitations:apply
npm run keycloak:invitations:check
```

The apply command creates and verifies InOut's `inout-zoho-invitation-gate` first-broker flow, configures **Detect Existing Broker User** and **Automatically Set Existing User** as required executions, and binds that flow to the Zoho provider. It also provisions or verifies the separate `inout-invitations` service client. The flow has no create-user fallback: an uninvited Zoho identity must not create a Keycloak account or gain an InOut role. Do not point this provider at Keycloak's unrestricted default first-broker flow.

The script requires the Zoho provider's **Trust Email** setting to be enabled. It does not create the Zoho OIDC provider; configure it in the previous step. For the complete invitation lifecycle and user-attribute setup, see [Zoho invitation-gated access](zoho-invitation-setup.md).

## 4. Verify the flow

1. Confirm the Zoho provider is enabled in the `inout` realm, signature validation uses Zoho's JWKS URL, and the invitation flow check passes.
2. Confirm the Zoho client has the exact Keycloak broker callback registered for the environment.
3. Use an existing invited account with a verified matching email. Select **Continue with Zoho** on `/login`; Zoho should return to Keycloak, then Keycloak should return to the app callback and establish the app session.
4. Try an uninvited Zoho identity. Keycloak must reject it without creating a user. Accept an invitation first, then confirm that the same invited identity can sign in.
5. If the app displays `identity_provider_failure`, check the Keycloak event log, the Zoho redirect URI, data-center endpoints, and verified-email claim. The app intentionally presents a generic message for upstream broker failures.

For an existing realm, add or update the provider in the Admin Console or through the Admin REST API. Keycloak's startup realm import skips a realm that already exists, so adding the provider only to a startup import file will not update an existing installation. See [Keycloak realm import behavior](https://www.keycloak.org/server/importExport).
