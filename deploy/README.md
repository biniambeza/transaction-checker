# Running the bot on Oracle Cloud (free)

## 1. Create the server (once)
1. Sign up at https://cloud.oracle.com (Free Tier). Pick **South Africa Central (Johannesburg)** as home region.
2. Menu ☰ → **Compute → Instances → Create instance**.
   - **Image:** Canonical **Ubuntu 24.04**
   - **Shape:** Ampere → **VM.Standard.A1.Flex**, 1 OCPU, 6 GB memory
   - **Networking:** keep the defaults; "Assign a public IPv4 address" must be on
   - **SSH keys:** "Generate a key pair for me" → **Save private key** (keep this file safe)
3. Click **Create**, wait for **Running**, copy the **Public IP address**.

"Out of capacity"? Try again later; free ARM servers come and go.

## 2. Put the bot on it (from this PC, in the project folder)
```
powershell -ExecutionPolicy Bypass -File .\deploy\deploy.ps1 -Ip <PUBLIC-IP> -Key "<path to the .key file>"
```
Type `yes` if asked about the server's fingerprint. First time takes 10–15 minutes.
It stops the bot on this PC: from now on only the server runs it. Don't use start.bat any more.

## Later
| What | Command (add `-Ip ... -Key ...`) |
|---|---|
| Update the server after code changes | `deploy.ps1` (the server's database is kept) |
| Watch the live log | `deploy.ps1 -Logs` |
| Restart the bot | `deploy.ps1 -Restart` |

On the server: code in `/opt/transaction-checker`, database in `/opt/transaction-checker/data`,
daily database backups (14 days) in `/opt/transaction-checker/backups`.
