# HomeLedger — household expense and investment manager

A lightweight, responsive two-person household finance app for laptop and mobile browsers. Built with Python's standard library, SQLite, and plain HTML/CSS/JavaScript. No frontend build, Node.js, paid service, or cloud account is required.

## Quick start in VSCodium

1. Install **Python 3.10 or newer**, then open this `household-finance` folder in **VSCodium**.
2. Open **Terminal → New Terminal**.
3. Run:

   ```bash
   python3 app.py
   ```

   On Windows, use `py app.py` or `python app.py` if `python3` is not available.
4. Visit **http://127.0.0.1:8765** in your laptop browser.
5. On first launch, create two household accounts (husband and wife), each with their own **login ID** and **password** (minimum 10 characters). Sign in with either account. Both partners work on the **same household ledger**.
6. Stop the server with **Ctrl+C**. Your data remains in `data/household.db`.

**No demo passwords are preconfigured.** You set both passwords yourself the first time you start the app. Protect your SQLite data file and back it up regularly. Losing both passwords currently requires manual account recovery; there is no password-reset interface in this version.

## Features

- **Overview:** monthly income, expenses, savings transfers, unallocated cash flow, category share, and recent activity.
- **Transactions:** add, edit, delete and categorize entries as income, expense or money set aside; filter by month and type; export *all* transactions to CSV. Up to 100 transactions display per page.
- **Reports:** twelve months of cash flow and top spending categories.
- **Savings & investments:** separate manual asset register for bank savings, fixed deposits, mutual funds, stocks, PPF/EPF, gold, and other assets; assign each to husband, wife, or jointly; update current values and see absolute gains/losses.
- **SIP calculator:** experiment with monthly investment, return assumptions and investment duration; monthly compounding with deposits at the end of each month; does not include taxes, fees, or inflation. Projections are illustrative, never guaranteed.
- **Multi-user access:** separate sign-ins, shared data, password hashing with PBKDF2-SHA256, session cookies and CSRF protection.
- **Responsive UI:** side navigation on laptop; tap-to-open drawer on mobile; cards and charts reflow; wide tables scroll horizontally on narrow devices. No third-party fonts, trackers or frontend CDNs.

**Cash-flow interpretation:** `available = income − expenses − savings transfers`. A savings transfer is not classified as an expense. The investment register is maintained separately; updating it does not automatically create a transaction, and adding a transfer does not automatically update an asset. The portfolio value is a *snapshot*, not a performance history. The app does not connect to banks, fetch market prices, calculate taxes, or import broker feeds.

## Testing

Run the automated API tests with optional `pytest`:

```bash
python3 -m pytest -q tests
```

Tests use a temporary database and cover initial household setup, two independent logins, shared ledger, CSRF, accounting totals, CSV export, asset changes, and validation. The application itself needs only Python.

## Use on a mobile device on the same Wi-Fi

For local testing, you can bind to the machine's LAN address:

```bash
python3 app.py --host 0.0.0.0 --port 8765
```

Find your computer's private IP address, then open `http://YOUR-LAN-IP:8765` on your phone while it is connected to the same trusted Wi-Fi. You may need a local firewall rule. **This is for short-lived testing on a trusted network only**, because local HTTP is unencrypted. Do not expose this development server to the public internet or forward your router port.

## Later server hosting

The app uses a file-based SQLite database and can run on a small Linux server. For a **private** deployment, place it behind an HTTPS reverse proxy with authentication and/or VPN, use secure cookies (`HOMELEDGER_HTTPS=1`), and configure service management, firewall access, regular database backups and system updates. Run a single app process (threads are supported), keep the database on persistent private storage, and replace the development HTTP layer with a properly hardened production serving stack before internet exposure. **This built-in HTTP server is intended for local testing, not hardened public hosting**; production deployment needs additional security hardening, monitoring, and recovery controls.

Environment options:

- `HOMELEDGER_DB` – alternate absolute SQLite database file path.
- `HOMELEDGER_HTTPS=1` – mark session cookies `Secure` when behind a correctly configured HTTPS reverse proxy.
- `--host` and `--port` – bind address and port, default `127.0.0.1:8765`.

For backup while the server is stopped, copy the entire `data/` folder to encrypted storage. To safely back up while running, use SQLite's backup API rather than copying a potentially active database file.

## Project files

- `app.py` – backend and local HTTP server; creates SQLite tables on first run.
- `static/index.html` – application structure and forms.
- `static/style.css` – fully responsive desktop/mobile styling.
- `static/app.js` – UI interactions, formatting and SIP calculation.
- `static/favicon.svg` – icon.
- `tests/test_app.py` – API tests.

Data is stored locally; there are no third-party APIs or analytics calls.
-----

Next plan of Action
1. Shared Password vault
2. 