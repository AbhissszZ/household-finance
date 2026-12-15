# HomeLedger

Local-first shared household finance application using Python's standard library, SQLite, HTML, CSS and JavaScript.

## Features

- Shared two-partner household accounts
- Income, expense and savings transactions
- Savings and investment tracking
- Monthly reports and CSV export
- Regular SIP and annual step-up SIP projections, including year-wise drill-down
- Shared password vault with browser-side AES-256-GCM encryption

## Run

Requires Python 3.9+; no third-party Python packages are required.

```bash
python3 app.py
```

Open <http://127.0.0.1:8765>. The first visit guides you through creating the two household accounts.

Optional settings:

```bash
python3 app.py --host 0.0.0.0 --port 8765
HOMELEDGER_DB=/absolute/path/household.db python3 app.py
```

Do not expose the application directly to the public internet. Use HTTPS through a properly configured reverse proxy, restrict network access, and maintain encrypted backups of the finance database.

## Existing database compatibility

The application creates the vault tables with `CREATE TABLE IF NOT EXISTS` during startup. Existing users, transactions and investments are not rewritten. Back up `data/household.db` before upgrading.

## Private vault security notes

- The vault master password is distinct from the HomeLedger login passwords.
- The master password is never sent to the Python server.
- The browser derives a 256-bit AES key using PBKDF2-HMAC-SHA-256 (600,000 iterations) and a random per-vault salt. Each encrypted record uses AES-256-GCM with a fresh random 96-bit IV.
- The server stores only the salt, encrypted verifier, IVs and ciphertext. Credential fields are encrypted in the browser before API submission.
- The same shared master password is used by both partners on each device.
- The vault locks after five minutes without activity and when the user manually locks it. Logging out also removes the in-memory key when the page is refreshed/closed; manually lock before leaving a still-open session.
- There is no recovery mechanism. If the master password is lost, the encrypted entries cannot be decrypted. Reset Vault permanently deletes the encrypted entries and vault metadata so a new vault can be created.
- A wrong password does **not** automatically erase data. Automatically deleting after a failed unlock would let anyone who can reach the login session destroy the household vault.
- This is a practical first implementation, not a third-party audited password manager. Do not store card CVVs, banking PINs, OTP seeds, or other high-risk secrets until the design has undergone an independent security review. Prefer a dedicated audited password manager for critical credentials.
- Browser clipboard access generally requires HTTPS or localhost. Do not use the vault on an untrusted device or browser extension environment.

## SIP assumptions

The calculator assumes end-of-month contributions, a constant nominal annual return compounded monthly, and (for step-up SIP) an increase at the beginning of each investment year. It excludes taxes, fees, inflation and market volatility. Results are illustrative, not guaranteed.
