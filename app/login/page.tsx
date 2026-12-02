import LoginForm from "./LoginForm"
import styles from "./login.module.css"
import { auth, keycloakEnabled } from "../../auth"
import type { AppSession } from "../../lib/keycloakSession"
import { safeAuthRedirect } from "../../lib/authRequestBoundary"
import { isStepUpDurationMinutes } from "../../lib/userManagementStepUp"
import { hasAdminAccess } from "../../lib/applicationRoles"

export default async function LoginPage(props: {
  searchParams: Promise<{ from?: string; error?: string; stepUp?: string; durationMinutes?: string }>
}) {
  const searchParams = await props.searchParams
  const destination = new URL(safeAuthRedirect(searchParams?.from, process.env.AUTH_URL || process.env.NEXTAUTH_URL || "http://localhost"))
  const redirectTo = destination.pathname + destination.search + destination.hash
  const session = searchParams?.stepUp === "1" ? await auth() as AppSession | null : null
  const stepUpLogin = searchParams?.stepUp === "1" && redirectTo === "/admin/users" && !!session?.access_token && hasAdminAccess(session.roles)
  const selectedDuration = Number(searchParams?.durationMinutes)

  const errorMessages: Record<string, string> = {
    Configuration: "Sign-in is temporarily unavailable. Please try again later.",
    session_ended: "Your session ended because your password or access changed. Sign in again to continue.",
    auth_failed: "Sign-in did not complete. Start again from the InOut sign-in page.",
    signin_use_login: "Start sign-in from this page using your InOut credentials.",
    required_actions_incomplete: "Your account security steps could not be confirmed. Sign in again to continue in Keycloak.",
    password_setup_use_login: "Start temporary password setup from this page. Enter the temporary password, then choose Change temporary password.",
    password_setup_signout_required: "An account is already signed in here. Sign out first to protect that session. Then enter the temporary account's credentials and choose Change temporary password.",
    password_setup_cancelled: "Password setup was canceled in Keycloak. No app session was created. Sign in again and complete the password change.",
    password_setup_unconfirmed: "Keycloak did not confirm the password change, so no app session was created. Sign in again and complete password setup.",
    password_change_signin_required: "Sign in to the account whose password you want to change, then open Account and security.",
    OAuthSignin: "Company sign-in could not start. Try again or use your InOut credentials.",
    OAuthSignInError: "Company sign-in could not start. Try again or use your InOut credentials.",
    OAuthCallback: "Company sign-in did not complete. Check that your account is assigned in Zoho Directory and try again.",
    OAuthCallbackError: "Company sign-in did not complete. Check that your account is assigned in Zoho Directory and try again.",
    identity_provider_failure: "Company sign-in did not complete. Check your organization account and try again.",
    OAuthAccountNotLinked: "This company account is not linked to an InOut account. Contact an administrator.",
    AccountNotLinked: "This company account is not linked to an InOut account. Contact an administrator.",
    OAuthProfileParseError: "The identity provider returned account details the app could not use. Contact an administrator.",
    AccessDenied: "Your organization did not allow this sign-in. Contact an administrator.",
    CallbackRouteError: "Company sign-in could not be completed. Start again from this page.",
    InvalidCheck: "The sign-in session expired or could not be verified. Start again from this page.",
    InvalidCallbackUrl: "The sign-in return address was invalid. Start again from this page.",
    InvalidProvider: "Company sign-in is not configured correctly. Contact an administrator.",
    Verification: "The sign-in link is invalid or expired. Start again from this page.",
    default: "Sign-in failed. Please try again.",
  }
  const initialError = searchParams?.error
    ? Object.hasOwn(errorMessages, searchParams.error) ? errorMessages[searchParams.error] : errorMessages.default
    : undefined

  return (
    <main className={styles.container}>
      <section className={styles.card} aria-labelledby="login-title">
        <header className={styles.header}>
          <div className={styles.logo} aria-hidden="true">
            <svg width="36" height="36" viewBox="0 0 36 36" fill="none">
              <rect width="36" height="36" rx="8" fill="#e0f0e8" />
              <path
                d="M11 18h14M18 11l7 7-7 7"
                stroke="#087443"
                strokeWidth="2.2"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            </svg>
          </div>
          <p className={styles.brand}>IN / OUT</p>
          <h1 id="login-title">{stepUpLogin ? "Re-authenticate" : "Sign in"}</h1>
          <p className={styles.hint}>Use your organization account to continue.</p>
        </header>

        {keycloakEnabled ? (
          <LoginForm
            redirectTo={redirectTo}
            stepUpLogin={stepUpLogin}
            initialError={initialError}
            passwordSetupSignoutRequired={searchParams?.error === "password_setup_signout_required"}
            initialDurationMinutes={stepUpLogin && isStepUpDurationMinutes(selectedDuration) ? selectedDuration : undefined}
          />
        ) : (
          <div className={styles.errorBanner} role="status">
            Sign-in is unavailable. Contact your administrator.
          </div>
        )}
        {process.env.KEYCLOAK_ADMIN_CONSOLE_URL ? (
          <a
            className={styles.adminConsoleLink}
            href={process.env.KEYCLOAK_ADMIN_CONSOLE_URL}
            target="_blank"
            rel="noopener noreferrer"
          >
            Keycloak administration
          </a>
        ) : null}
      </section>
    </main>
  )
}
