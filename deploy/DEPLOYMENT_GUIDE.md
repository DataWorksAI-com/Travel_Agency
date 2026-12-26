# Travel Agency: Agent Deployment Guide

Nov 27, 2026 · Emily Powers

> **Placeholders:** `<ssh-public-key>`, `<linux-username>`, and the `203.0.113.x` addresses are slugs. Replace them with your own values. `203.0.113.0/24` is a range reserved for documentation, so these addresses never point to a real server.

## Overview

Each agent runs on its own Linode as a private web API on `127.0.0.1:8000`. Only SSH (port 22) is open to the internet. The Orchestrator runs on a laptop and reaches each agent through an SSH tunnel.

The path for one question: Chainlit UI (laptop, port 8001) → Orchestrator (laptop) → SSH tunnel (laptop port 81xx) → agent API on the Linode (port 8000) → the agent's LLM and data APIs → back the same way.

Two files do the setup:

- `travel_agent_stackscript.sh` sets up one agent Linode. It holds no keys or passwords; you type those into the deploy form.
- `setup_orchestrator.py` patches the Orchestrator to call Linode agents and writes the laptop's `.env`.

## Before you start

You need three things before deploying: an SSH key, a Cloud Firewall, and an API key for your agent's LLM.

**SSH key.** Check for one on your laptop with `ls ~/.ssh`. A file ending in `.pub`, such as `id_ed25519.pub`, is your public key. Print it with `cat ~/.ssh/id_ed25519.pub`. If you have none, make one:

```
ssh-keygen -t ed25519 -C "you@example.com"
```

Press Enter to keep the default filename, so ssh finds it automatically. Share only the `.pub` line; never share the private key.

**Cloud Firewall.** In Cloud Manager, under Networking → Firewalls, create one with these rules:

| Rule | Protocol | Port | Sources | Action |
|---|---|---|---|---|
| accept-inbound-SSH | TCP | 22 | All IPv4, All IPv6 | Accept |
| accept-inbound-icmp | ICMP | (none) | All IPv4, All IPv6 | Accept |
| Default inbound policy | | | | Drop |
| Default outbound policy | | | | Accept |

No other ports are needed, because agents are reached only through SSH tunnels.

**LLM API key.** Each agent on a Linode needs a hosted model, because a Nanode (1 GB RAM) can't run a local one. Cohere, OpenRouter and Anthropic all work. Money & Customs uses Cohere.

## Deploy an agent Linode

The StackScript does the whole server setup in about 5–10 minutes. It runs only when a Linode is created or rebuilt.

1. In Cloud Manager, open StackScripts → Create StackScript, paste in `travel_agent_stackscript.sh`, pick the latest Ubuntu LTS, and save it as private.
2. Open StackScripts → Account StackScripts, click ⋯ next to it, and choose Deploy New Linode. For a Linode that already exists, use ⋯ → Rebuild and set Rebuild From to Account StackScript instead; that keeps its IP and firewall.
3. Fill in the form boxes. The grey text under each box is only an example, so type every value in.
4. Choose a Nanode, a region, and your Cloud Firewall. A root password is optional, because root can't log in over SSH.
5. Click Create (or Rebuild), wait for Running, then wait 5–10 more minutes for the script to finish.

Form values for each agent:

| Field | Money & Customs | Destination | Flights |
|---|---|---|---|
| USERNAME | `<linux-username>` (lowercase) | `<linux-username>` | `<linux-username>` |
| USER_PASSWORD | a password for sudo | same | same |
| PUBKEY | team key line (below) | team key line | team key line |
| AGENT_DIR | `money&customs_agent` | `.` | not ready yet |
| AGENT_MODULE | `money_customs_agent` | `destination_agent.destination_agent` | not ready yet |
| MODEL_VAR | `MONEY_AGENT_MODEL` | `DESTINATION_MODEL` | `FLIGHTS_MODEL` |
| MODEL | `cohere:command-r-plus-08-2024` | your choice, e.g. `anthropic:claude-haiku-4-5` | your choice |
| PROVIDER_PKG | `langchain-cohere` | e.g. `langchain-anthropic` | matching package |
| KEY_NAME | `COHERE_API_KEY` | e.g. `ANTHROPIC_API_KEY` | matching key name |
| KEY_VALUE | your key | your key | your key |
| EXTRA_ENV | (blank) | `GEOAPIFY_API_KEY=...` | `TRAVELPAYOUTS_TOKEN=...` |

Leave REPO_URL and BRANCH at their defaults. Flights needs a small `answer(task)` wrapper before this script can serve it, because it is still a dict spec.

Team key line for PUBKEY (one line, keys separated by `;`, one entry per teammate):

```
ssh-ed25519 <ssh-public-key> name1;ssh-ed25519 <ssh-public-key> name2;ssh-ed25519 <ssh-public-key> name3
```

## Check and maintain the agent

Log in with the username you typed in the form, not the Linode's label: `ssh <linux-username>@<linode-ip>`. Then run these on the Linode:

| Task | Command |
|---|---|
| Is it running? (press q to exit) | `systemctl status travel-agent` |
| Quick check | `curl http://127.0.0.1:8000/health` |
| Last 30 log lines | `sudo journalctl -u travel-agent -n 30 --no-pager` |
| Live logs (Control+C to stop) | `sudo journalctl -u travel-agent -f` |
| Restart | `sudo systemctl restart travel-agent` |
| Setup log | `sudo cat /var/log/stackscript.log` |
| Pull new code | `cd ~/Travel_Agency && git pull && sudo systemctl restart travel-agent` |

A healthy check prints `{"status":"ok","agent":"<module>"}`. The agent runs as a service, so it keeps going after you log out and restarts after a reboot. A cheat sheet is also in `~/README_AGENT.txt`.

To give another teammate access later, log in and add their public key with two `>` signs, so your own key stays:

```
echo "ssh-ed25519 <ssh-public-key> name" >> ~/.ssh/authorized_keys
```

Everyone logs in as the same Linux user, each with their own key.

## Run the Orchestrator locally

One person runs the Orchestrator and UI on their laptop; it calls the Linode agents through tunnels.

1. Clone the repo, using the URL that ends in `.git`: `git clone https://github.com/DataWorksAI-com/Travel_Agency.git`
2. Move into it: `cd Travel_Agency`
3. Run the setup script from the repo root (the `Travel_Agency` folder, not `deploy/`): `python deploy/setup_orchestrator.py`. It's safe to run again.
   - LM Studio: yes. Give its address ending in `/v1` (e.g. `http://192.168.1.50:1234/v1`) and the model ID exactly as LM Studio shows it (e.g. `google/gemma-4-e4b`).
   - Each agent: yes only if its Linode passes its health check; give that Linode's Linux username and IP.
   - Install packages: yes the first time.
4. Open one tunnel per Linode agent, each in its own terminal, and leave them open. On a Mac, `caffeinate -i` keeps the laptop awake while the tunnel is up:

   ```
   caffeinate -i ssh -N -o ServerAliveInterval=30 -L 8101:127.0.0.1:8000 <linux-username>@<linode-ip>
   ```

5. Check each tunnel: `curl http://127.0.0.1:8101/health`
6. Start the LM Studio server with the model loaded.
7. Start the UI on port 8001: activate the venv (`source .venv/bin/activate` on Mac, `.venv\Scripts\Activate.ps1` on Windows), then `chainlit run app.py --port 8001`, and open `http://localhost:8001`.
8. Ask with both cities after "from" and "to", e.g. "I'm traveling from Boston to Paris. What's the exchange rate and should I tip?" On the Linode, `sudo journalctl -u travel-agent -f` shows a `POST /answer` line when the question arrives.

In the laptop's `.env`, `TRAVEL_UI_AGENTS` decides which agents are live. Keep an agent dummy until its tunnel passes the health check, e.g. `TRAVEL_UI_AGENTS=money_customs=real,destination=dummy,flights=dummy`.

## Connection info

Each agent gets its own local tunnel port, chosen so none clash with Chainlit on 8001. Every agent listens on 8000 on its own Linode.

| Agent | Owner | Linux username | Linode IP | Local tunnel port | .env URL variable |
|---|---|---|---|---|---|
| Money & Customs | Emily | `<linux-username>` | `203.0.113.10` | 8101 | `MONEY_AGENT_URL` |
| Destination | Joel & Alice | `<linux-username>` | `203.0.113.20` | 8102 | `DESTINATION_AGENT_URL` |
| Flights | Brinda | `<linux-username>` | `203.0.113.30` | 8103 | `FLIGHTS_AGENT_URL` |

Tunnel to Money & Customs (example):

```
ssh -N -o ServerAliveInterval=30 -L 8101:127.0.0.1:8000 <linux-username>@203.0.113.10
```

## Troubleshooting

Most problems so far were the laptop's SSH settings, the username, or timing, not the agent code.

| Symptom | Cause | Fix |
|---|---|---|
| Host key verification failed or REMOTE HOST IDENTIFICATION HAS CHANGED | The Linode was rebuilt, so its fingerprint changed | On the laptop: `ssh-keygen -R <linode-ip>`, then ssh again and type the full word `yes` |
| Permission denied (publickey) | Wrong username, key not on the Linode, or the script hasn't created the user yet | Use the form's USERNAME, not the Linode label; check `cat ~/.ssh/id_ed25519.pub` matches a PUBKEY entry; wait a few minutes and retry |
| Permission denied right after a rebuild | The StackScript is still installing | Wait 5–10 minutes; the Analytics tab shows high CPU while it works |
| `curl: (7) Failed to connect` on 81xx | No tunnel open on that port | Open the tunnel for that agent |
| `curl: (56) Connection reset by peer` | Tunnel is up, but the agent is still loading | Wait a minute, or check `sudo journalctl -u travel-agent -n 30 --no-pager` |
| UI shows NOT CONNECTED ... timed out (180 s) | Tunnel dropped (often the laptop slept) or the LLM key hit a rate limit | Reopen the tunnel with `caffeinate -i`; check the agent's logs |
| No section for an agent, no `POST /answer` line | The parser found no "from city to city" | Rephrase with both cities, e.g. "from Boston to Paris" |
| UI shows sample data for an agent | That slot is dummy | Set it to real in `TRAVEL_UI_AGENTS`, then restart Chainlit |
| `fatal: repository ... not found` on clone | Used the browser URL ending in `/tree/main` | Use the Code button's HTTPS URL ending in `.git` |
| `zsh: no matches found` | zsh read a `*` as a file pattern | Put quotes around it, e.g. `--include="*.py"` |
| Pydantic V1 / Python 3.14 warning in logs | Ubuntu's newer Python | Only a warning so far; the README recommends Python 3.11 if calls start failing |

## Known issues

- Flights: add an `answer(task)` wrapper so the StackScript can serve it.
- Money & Customs: the reply words the rate backwards. Frankfurter's data is right (base=USD, EUR: 0.91 means 1 USD = 0.91 EUR). Likely fix: add to the prompt "Write it as 1 [home currency] = X [destination currency]".
- Money & Customs: a Japan request returned no rate, likely because the model passed "Japan" instead of "JPY" or skipped the tool.

Money & Customs' customs data covers 22 countries; Switzerland isn't one, so the agent correctly says it has no tipping data there. The request parser only finds trips written as "from city to city".
