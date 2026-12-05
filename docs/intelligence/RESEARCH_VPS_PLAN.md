# Research VPS: installation plan (separate host for Stage A / Stage B)

**Status: plan only.** Buying the host, and every step on it, needs the owner's approval. Nothing here touches the
production VPS.

## Host

| Item | Value |
|---|---|
| OS | **Ubuntu 24.04 LTS** (minimal server image) |
| CPU / RAM / disk | **4 vCPU**, **8 GB**, **100 GB NVMe** |
| Network | **its own public IPv4**, not shared with production. Provider quotas (GeckoTerminal about 30 a minute per IP, DexScreener, public RPC) are then separate. |
| Region | close to the production VPS, so the latencies compare |
| Choose | a plan with dedicated or low-steal vCPU. Production showed 10–13 % steal, which makes baselines noisy. |

## What the host must never have (and how that is enforced)

| Never | Enforced by |
|---|---|
| Production wallet keys (`LIVE_PRIVATE_KEY`, `ETH_PRIVATE_KEY`, `LIVE_KEY_ENCRYPTION_KEY(S)`, any `*MNEMONIC*` / `*PRIVATE_KEY*`) | `stage_a_preflight.py` fails if any is set (Stage A and B), and CI runs it. The research worker refuses keys. `backend/.env.staging` is made from `.env.example` with every key empty. |
| User data | It starts from an **empty** database. **No production backup is ever copied or restored here**: it holds `backend/.env` and user rows. No production database URL; the preflight allows only the staging `postgres` and `redis`. |
| Real-money execution | `LIVE_MODE=off` and `ETH_TRADER_MODE=off` (the preflight fails otherwise). With no key, the executor cannot sign ("live mode needs a private key"). The database has no trading accounts with keys, and no users except a staging admin. |
| A path to production | No production SSH key, `BACKUP_PASSPHRASE`, R2 keys or Telegram token on this host. Production's firewall is not opened to this IP. |
| Messages to real users | `TELEGRAM_BOT_TOKEN` and `RESEND_API_KEY` are empty (preflight). |
| Shared provider keys | Keyless by default. Its own keys only if the owner decides; the preflight warns on shared ones. |

**One-off check after install** (approval 5c), all read-only:
- `grep -rlE 'PRIVATE_KEY=.+|MNEMONIC=.+' ~/alpha-staging/backend/.env.staging ~/alpha-staging/.env.staging`
  must print nothing;
- the preflight must print `OK`;
- `ls /var/backups` must hold no `alpha-*.enc`.

## Installation (approval 5a, on the new host only)

```bash
# --- as root, first login (provider console or the initial key) ---
apt update && apt -y full-upgrade
apt -y install ca-certificates curl git ufw fail2ban unattended-upgrades python3-yaml jq
dpkg-reconfigure -f noninteractive unattended-upgrades
timedatectl set-timezone UTC

# non-root operator with the owner's SSH key; no password login
adduser --disabled-password --gecos "" research
install -d -m 700 -o research -g research /home/research/.ssh
install -m 600 -o research -g research /root/.ssh/authorized_keys /home/research/.ssh/authorized_keys
usermod -aG sudo research
cat >/etc/ssh/sshd_config.d/90-hardening.conf <<'EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
EOF
systemctl reload ssh

# firewall: SSH only (staging ports stay on 127.0.0.1; reach them with an SSH tunnel)
ufw default deny incoming && ufw default allow outgoing
ufw allow 22/tcp && ufw --force enable

# swap 4 GB (Postgres + builds), low swappiness
fallocate -l 4G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab
echo 'vm.swappiness=10' > /etc/sysctl.d/90-swap.conf && sysctl --system

# Docker Engine + Compose v2 from Docker's apt repository
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu noble stable" \
  > /etc/apt/sources.list.d/docker.list
apt update && apt -y install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
cat >/etc/docker/daemon.json <<'EOF'
{ "log-driver": "local", "log-opts": { "max-size": "20m", "max-file": "5" }, "live-restore": true }
EOF
systemctl restart docker && usermod -aG docker research
```

```bash
# --- as research ---
# read-only GitHub deploy key for this host only (no push rights, revocable)
ssh-keygen -t ed25519 -N "" -f ~/.ssh/github_ro -C research-host-ro
#   owner adds ~/.ssh/github_ro.pub as a READ-ONLY deploy key on the repo
git clone -c core.sshCommand="ssh -i ~/.ssh/github_ro" --branch feature/alpha-intelligence-v2 \
  git@github.com:Termsany/scanner.git ~/alpha-staging
cd ~/alpha-staging && git rev-parse HEAD
# then STAGE_A_RUNBOOK.md §2 (env files from the examples, preflight, up)
```

**Access to the staging UI:** SSH tunnel, for example
`ssh -L 13000:127.0.0.1:13000 -L 18000:127.0.0.1:18000 research@<host>`. Nothing is published on the internet.

**Host monitoring:** `docker stats`, PSI (`/proc/pressure/*`), `df`, and steal (`vmstat 5`). They are collected by
`stage_a_baseline.sh`. No production watchdog is installed here.

## Teardown (when research ends)
`docker compose -p alpha-staging down -v`, revoke the deploy key, and delete the host at the provider. Nothing
from production was ever on it, so there is nothing to wipe beyond that.
