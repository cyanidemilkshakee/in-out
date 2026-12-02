import { decode, encode } from "next-auth/jwt"
import { validInteractionSubject } from "./keycloakInteractions"

export const ACCOUNT_CONTINUATION_PROVIDER = "keycloak-required-actions"
export const ACCOUNT_CONTINUATION_COOKIE = "inout_account_continuation"
export const ACCOUNT_CONTINUATION_MAX_AGE = 15 * 60

export async function createAccountContinuation(subject: string, secret: string) {
  return encode({ token: { sub: subject }, secret, salt: ACCOUNT_CONTINUATION_COOKIE,
    maxAge: ACCOUNT_CONTINUATION_MAX_AGE })
}

export async function readAccountContinuation(value: string | undefined, secret: string | undefined) {
  if (!value || !secret) return null
  try {
    const token = await decode({ token: value, secret, salt: ACCOUNT_CONTINUATION_COOKIE })
    const now = Math.floor(Date.now() / 1000)
    if (token && validInteractionSubject(token.sub) && typeof token.iat === "number" &&
      typeof token.exp === "number" && token.exp > now) {
      return { subject: token.sub, issuedAt: token.iat }
    }
  } catch {
    // Missing, expired and altered cookies all require fresh credential proof.
  }
  return null
}
