import Link from "next/link"
import type { Metadata } from "next"
import styles from "../login.module.css"

export const metadata: Metadata = {
  title: "Zoho SSO is not set up",
}

export default function ZohoNotConfiguredPage() {
  return (
    <main className={styles.container}>
      <section className={styles.card} aria-labelledby="zoho-signin-title">
        <header className={styles.header}>
          <p className={styles.brand}>IN / OUT</p>
          <h1 id="zoho-signin-title">Zoho SSO is not set up</h1>
          <p className={styles.hint}>Zoho is not configured as an identity provider for InOut. You can sign in with your InOut credentials.</p>
        </header>
        <Link className={styles.returnButton} href="/login">Back to sign in</Link>
      </section>
    </main>
  )
}
