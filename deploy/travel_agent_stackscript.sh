#!/bin/bash
# =============================================================================
# Travel_Agency -- generic agent StackScript (Ubuntu LTS)
# Author: Emily Powers, Nov 2026
#
# Deploys ONE agent from the repo as a private web API on 127.0.0.1:8000.
# Nothing but SSH is open to the internet. Reach the agent from your laptop
# with an SSH tunnel (see README_AGENT.txt in your home folder after deploy).
#
# No secrets live in this file: keys are typed into the fields at deploy time.
# Setup log: /var/log/stackscript.log
# =============================================================================
#
# <UDF name="USERNAME" label="Linux username" example="emily" />
# <UDF name="USER_PASSWORD" label="Password for sudo (SSH login uses your key only)" />
# <UDF name="PUBKEY" label="SSH public keys, whole lines, separated by ;" example="ssh-ed25519 AAAA... emily;ssh-ed25519 AAAA... alice" />
# <UDF name="REPO_URL" label="Repo clone URL (ends in .git)" default="https://github.com/DataWorksAI-com/Travel_Agency.git" />
# <UDF name="BRANCH" label="Branch" default="main" />
# <UDF name="AGENT_DIR" label="Agent folder inside the repo (use . for the repo root)" example="money&customs_agent" />
# <UDF name="AGENT_MODULE" label="Python module that has answer(task)" example="money_customs_agent" />
# <UDF name="MODEL_VAR" label="Model variable name" example="MONEY_AGENT_MODEL" />
# <UDF name="MODEL" label="Model string (provider:model)" example="cohere:command-r-plus-08-2024" />
# <UDF name="PROVIDER_PKG" label="LangChain package for that provider" example="langchain-cohere" />
# <UDF name="KEY_NAME" label="LLM API key variable name" example="COHERE_API_KEY" />
# <UDF name="KEY_VALUE" label="LLM API key value" />
# <UDF name="EXTRA_ENV" label="Extra .env lines, separated by ; (optional)" default="" example="GEOAPIFY_API_KEY=abc;TRAVELPAYOUTS_TOKEN=xyz" />

set -eo pipefail

# Send all output to a log (never use set -x here: it would print your keys)
exec > /var/log/stackscript.log 2>&1
chmod 600 /var/log/stackscript.log
echo "=== Setup started: $(date) ==="

HOME_DIR="/home/$USERNAME"
REPO_NAME="$(basename "$REPO_URL" .git)"
REPO_PATH="$HOME_DIR/$REPO_NAME"
SERVER_DIR="$HOME_DIR/agent_server"

# --- 1. SYSTEM UPDATES AND PACKAGES -----------------------------------------
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get upgrade -y
apt-get install -y git python3-venv python3-pip ufw curl

# --- 2. SWAP (a Nanode has 1 GB RAM; pip installs can run out) --------------
if [ ! -f /swapfile ]; then
    fallocate -l 1G /swapfile
    chmod 600 /swapfile
    mkswap /swapfile
    swapon /swapfile
    echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# --- 3. LIMITED USER WITH YOUR SSH KEY --------------------------------------
adduser --disabled-password --gecos "" "$USERNAME"
echo "$USERNAME:$USER_PASSWORD" | chpasswd
usermod -aG sudo "$USERNAME"

mkdir -p "$HOME_DIR/.ssh"
# One key per line; the field separates keys with ;
IFS=';' read -ra KEYS <<< "$PUBKEY"
: > "$HOME_DIR/.ssh/authorized_keys"
for key in "${KEYS[@]}"; do
    key="$(echo "$key" | xargs)"
    if [ -n "$key" ]; then echo "$key" >> "$HOME_DIR/.ssh/authorized_keys"; fi
done
chmod 700 "$HOME_DIR/.ssh"
chmod 600 "$HOME_DIR/.ssh/authorized_keys"
chown -R "$USERNAME:$USERNAME" "$HOME_DIR/.ssh"

# --- 4. HARDEN SSH ----------------------------------------------------------
# Named 00- so it is read first: sshd keeps the FIRST value it sees, and
# cloud-init's 50-cloud-init.conf can otherwise turn passwords back on.
cat > /etc/ssh/sshd_config.d/00-hardening.conf << 'SSHEOF'
PermitRootLogin no
PasswordAuthentication no
SSHEOF
sshd -t
systemctl restart ssh

# --- 5. LOCAL FIREWALL (backup to the Cloud Firewall) -----------------------
ufw allow OpenSSH
ufw --force enable

# --- 6. CLONE THE REPO AS YOUR USER -----------------------------------------
sudo -u "$USERNAME" git clone -b "$BRANCH" "$REPO_URL" "$REPO_PATH"
AGENT_PATH="$(realpath "$REPO_PATH/$AGENT_DIR")"

# --- 7. PYTHON ENVIRONMENT --------------------------------------------------
sudo -u "$USERNAME" python3 -m venv "$REPO_PATH/venv"
PIP="$REPO_PATH/venv/bin/pip"
sudo -u "$USERNAME" "$PIP" install --upgrade pip

# Shared root requirements first; fall back to the agent's own file
if [ -f "$REPO_PATH/requirements.txt" ]; then
    sudo -u "$USERNAME" "$PIP" install -r "$REPO_PATH/requirements.txt"
elif [ -f "$AGENT_PATH/requirements.txt" ]; then
    sudo -u "$USERNAME" "$PIP" install -r "$AGENT_PATH/requirements.txt"
fi
sudo -u "$USERNAME" "$PIP" install fastapi uvicorn "$PROVIDER_PKG"

# --- 8. WRITE .env (repo root, readable only by your user) ------------------
ENV_FILE="$REPO_PATH/.env"
umask 077
{
    printf '%s=%s\n' "$KEY_NAME" "$KEY_VALUE"
    printf '%s=%s\n' "$MODEL_VAR" "$MODEL"
    if [ -n "${EXTRA_ENV:-}" ]; then
        IFS=';' read -ra EXTRA_LINES <<< "$EXTRA_ENV"
        for line in "${EXTRA_LINES[@]}"; do
            if [ -n "$line" ]; then printf '%s\n' "$line"; fi
        done
    fi
} > "$ENV_FILE"
umask 022
chown "$USERNAME:$USERNAME" "$ENV_FILE"
chmod 600 "$ENV_FILE"

# --- 9. GENERIC API WRAPPER (kept outside the repo) -------------------------
mkdir -p "$SERVER_DIR"
cat > "$SERVER_DIR/server.py" << 'PYEOF'
import importlib
import os

from fastapi import FastAPI
from pydantic import BaseModel

# Load the agent named in AGENT_MODULE (set by the systemd service)
agent = importlib.import_module(os.environ["AGENT_MODULE"])
answer_fn = getattr(agent, os.environ.get("ANSWER_FN", "answer"))

app = FastAPI()


# What the Orchestrator sends: one task string
class Task(BaseModel):
    task: str


# Quick check that the server is up, and which agent it serves
@app.get("/health")
def health():
    return {"status": "ok", "agent": os.environ["AGENT_MODULE"]}


# Run the agent and return its one message
@app.post("/answer")
def run_task(body: Task):
    return {"message": answer_fn(body.task)}
PYEOF
chown -R "$USERNAME:$USERNAME" "$SERVER_DIR"

# --- 10. RUN IT AS A SERVICE (survives logout and reboot) -------------------
cat > /etc/systemd/system/travel-agent.service << SVCEOF
[Unit]
Description=Travel_Agency agent API ($AGENT_MODULE)
After=network-online.target
Wants=network-online.target

[Service]
User=$USERNAME
WorkingDirectory=$AGENT_PATH
EnvironmentFile=$ENV_FILE
Environment="PYTHONPATH=$AGENT_PATH:$REPO_PATH"
Environment="AGENT_MODULE=$AGENT_MODULE"
ExecStart=$REPO_PATH/venv/bin/uvicorn server:app --app-dir $SERVER_DIR --host 127.0.0.1 --port 8000
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
SVCEOF

systemctl daemon-reload
systemctl enable --now travel-agent

# --- 11. CHEAT SHEET IN YOUR HOME FOLDER ------------------------------------
PUBLIC_IP="$(curl -s https://api.ipify.org || echo "<linode-ip>")"
cat > "$HOME_DIR/README_AGENT.txt" << NOTEEOF
Agent: $AGENT_MODULE   (API on 127.0.0.1:8000, private)

On the Linode:
  systemctl status travel-agent           # is it running?
  journalctl -u travel-agent -f           # live logs (Ctrl+C to stop)
  sudo systemctl restart travel-agent     # restart after code or .env changes
  curl http://127.0.0.1:8000/health       # quick check

On your laptop (pick a free local port, e.g. 8101):
  ssh -N -o ServerAliveInterval=30 -L 8101:127.0.0.1:8000 $USERNAME@$PUBLIC_IP
  curl http://127.0.0.1:8101/health
NOTEEOF
chown "$USERNAME:$USERNAME" "$HOME_DIR/README_AGENT.txt"

# --- 12. FINAL CHECK --------------------------------------------------------
sleep 10
if curl -fs http://127.0.0.1:8000/health; then
    echo
    echo "=== Agent is running: $(date) ==="
else
    echo "=== Agent did not answer yet. Check: journalctl -u travel-agent ==="
fi
echo "SSH in with: ssh $USERNAME@$PUBLIC_IP"
