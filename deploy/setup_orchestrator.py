"""

setup_orchestrator.py -- run the Orchestrator locally, with agents on Linodes.
Author: Emily Powers, Nov 2026

Run from the Travel_Agency repo root (Mac, Windows or Linux):
    python setup_orchestrator.py

What it does (safe to run more than once):
  1. Adds HttpSubagentClient to the end of subagent_client.py
  2. Makes orchestrator_config.get_client() use a Linode agent when its URL
     is set in .env (falls back to the local agent when it isn't)
  3. Creates/updates .env: LM Studio settings, agent URLs, TRAVEL_UI_AGENTS
  4. Optionally creates .venv and installs packages
  5. Prints the exact tunnel and run commands
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path.cwd()

# Local tunnel port for each slot (Chainlit uses 8001, so these don't clash)
SLOTS = {
    "money_customs": {"label": "Money & Customs", "url_var": "MONEY_AGENT_URL", "port": 8101},
    "destination": {"label": "Destination", "url_var": "DESTINATION_AGENT_URL", "port": 8102},
    "flights": {"label": "Flights", "url_var": "FLIGHTS_AGENT_URL", "port": 8103},
}

HTTP_CLIENT_CODE = '''

class HttpSubagentClient(SubagentClient):
    """Calls a subagent running as its own web service (e.g. on a Linode)."""

    def __init__(self, url: str, timeout: int = 180):
        self.url = url.rstrip("/") + "/answer"
        self.timeout = timeout

    def _post(self, task: str) -> str:
        import json
        import urllib.request
        body = json.dumps({"task": task}).encode()
        req = urllib.request.Request(
            self.url, data=body, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.load(resp)["message"]

    async def call(self, task: str) -> str:
        try:
            # Blocking network call, so run it off the event loop
            return await asyncio.to_thread(self._post, task)
        except Exception as exc:
            # Same contract as the others: never raise, return a message
            return f"[subagent unreachable over HTTP] {exc}"
'''

REMOTE_VARS_CODE = '''# Which .env variable points each slot at a Linode (added by setup_orchestrator.py)
REMOTE_URL_VARS = {
    "destination": "DESTINATION_AGENT_URL",
    "flights": "FLIGHTS_AGENT_URL",
    "money_customs": "MONEY_AGENT_URL",
}


'''

REMOTE_CHECK_CODE = '''    # Use the Linode copy when this slot's URL is set in .env (setup_orchestrator.py)
    import os
    from subagent_client import HttpSubagentClient
    url_var = REMOTE_URL_VARS.get(name)
    remote_url = os.getenv(url_var) if url_var else None
    if remote_url:
        return HttpSubagentClient(remote_url)
'''


def ask(question, default=""):
    # Show the default in brackets; Enter keeps it
    suffix = f" [{default}]" if default else ""
    answer = input(f"{question}{suffix}: ").strip()
    return answer or default


def ask_yes(question, default=False):
    hint = "Y/n" if default else "y/N"
    answer = input(f"{question} ({hint}): ").strip().lower()
    return default if not answer else answer.startswith("y")


def check_repo_root():
    needed = ["subagent_client.py", "orchestrator_config.py", "app.py"]
    missing = [f for f in needed if not (ROOT / f).exists()]
    if missing:
        sys.exit(f"Run this from the Travel_Agency repo root. Missing: {', '.join(missing)}")


def patch_subagent_client():
    path = ROOT / "subagent_client.py"
    text = path.read_text(encoding="utf-8")
    if "class HttpSubagentClient" in text:
        print("  subagent_client.py: already has HttpSubagentClient")
        return
    path.write_text(text.rstrip("\n") + "\n" + HTTP_CLIENT_CODE, encoding="utf-8")
    print("  subagent_client.py: added HttpSubagentClient")


def patch_orchestrator_config():
    path = ROOT / "orchestrator_config.py"
    text = path.read_text(encoding="utf-8")
    if "REMOTE_URL_VARS" in text:
        print("  orchestrator_config.py: already patched")
        return

    lines = text.splitlines(keepends=True)
    # Find "def get_client(" at the start of a line
    def_index = next(
        (i for i, line in enumerate(lines) if re.match(r"def get_client\(", line)), None
    )
    if def_index is None:
        sys.exit("Could not find 'def get_client(' in orchestrator_config.py -- patch it by hand.")

    # Insert after a one-line docstring if there is one, else right after the def
    insert_at = def_index + 1
    next_line = lines[insert_at].strip() if insert_at < len(lines) else ""
    if next_line.startswith('"""') and next_line.endswith('"""') and len(next_line) > 6:
        insert_at += 1

    lines.insert(insert_at, REMOTE_CHECK_CODE)
    lines.insert(def_index, REMOTE_VARS_CODE)
    path.write_text("".join(lines), encoding="utf-8")
    print("  orchestrator_config.py: get_client() now checks for Linode URLs")


def set_env(env_lines, key, value):
    # Replace an active KEY= line, or add one at the end; leave # comments alone
    pattern = re.compile(rf"^\s*{re.escape(key)}=")
    for i, line in enumerate(env_lines):
        if pattern.match(line):
            env_lines[i] = f"{key}={value}"
            return
    env_lines.append(f"{key}={value}")


def setup_env():
    env_path = ROOT / ".env"
    example = ROOT / ".env.example"
    if not env_path.exists():
        if example.exists():
            shutil.copy(example, env_path)
            print("  Created .env from .env.example")
        else:
            env_path.write_text("", encoding="utf-8")
            print("  Created an empty .env")

    env_lines = env_path.read_text(encoding="utf-8").splitlines()

    # LM Studio (or any OpenAI-compatible local server) for the Orchestrator
    if ask_yes("\nUse LM Studio for the local model?", default=True):
        base = ask("  LM Studio address, ending in /v1", "http://127.0.0.1:1234/v1")
        model = ask("  Model ID exactly as LM Studio shows it", "google/gemma-4-e4b")
        set_env(env_lines, "LLM_MODEL", f"openai:{model}")
        set_env(env_lines, "LLM_BASE_URL", base)

    # Which agents run on Linodes
    remote = {}
    print("\nWhich agents are on a Linode? (Flights needs an answer() wrapper first.)")
    for slot, info in SLOTS.items():
        if ask_yes(f"  {info['label']}?", default=(slot == "money_customs")):
            user = ask(f"    Linux username on that Linode")
            ip = ask(f"    That Linode's IP address")
            remote[slot] = {"user": user, "ip": ip}
            set_env(env_lines, info["url_var"], f"http://127.0.0.1:{info['port']}")

    # Remote agents run live; everything else stays sample data
    if remote:
        modes = ",".join(f"{slot}={'real' if slot in remote else 'dummy'}" for slot in SLOTS)
        set_env(env_lines, "TRAVEL_UI_AGENTS", modes)

    env_path.write_text("\n".join(env_lines) + "\n", encoding="utf-8")
    print("  .env updated")
    return remote


def install_packages():
    if not ask_yes("\nCreate .venv and install packages now?", default=False):
        return
    venv = ROOT / ".venv"
    if not venv.exists():
        subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
    # Windows keeps the venv's Python in Scripts, Mac/Linux in bin
    py = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    subprocess.run([str(py), "-m", "pip", "install", "--upgrade", "pip"], check=True)
    subprocess.run(
        [str(py), "-m", "pip", "install", "-r", "requirements.txt", "langchain-openai"],
        check=True,
    )
    print("  Packages installed in .venv")


def print_next_steps(remote):
    activate = r".venv\Scripts\Activate.ps1" if os.name == "nt" else "source .venv/bin/activate"
    print("\n=== Next steps ===")
    if remote:
        print("\n1. Open one tunnel per Linode agent, each in its own terminal (leave them open):")
        for slot, r in remote.items():
            port = SLOTS[slot]["port"]
            print(f"   ssh -N -o ServerAliveInterval=30 -L {port}:127.0.0.1:8000 {r['user']}@{r['ip']}")
        print("\n2. Check each one answers:")
        for slot in remote:
            print(f"   curl http://127.0.0.1:{SLOTS[slot]['port']}/health")
    print("\n3. Start the LM Studio server with your model loaded.")
    print("\n4. Run the UI (port 8001, so it doesn't clash with anything):")
    print(f"   {activate}")
    print("   chainlit run app.py --port 8001")
    print("\nAsk with cities, e.g.: I'm traveling from Boston to Paris. What's the exchange rate?")


def main():
    check_repo_root()
    print("Patching code...")
    patch_subagent_client()
    patch_orchestrator_config()
    print("\nSetting up .env...")
    remote = setup_env()
    install_packages()
    print_next_steps(remote)


if __name__ == "__main__":
    main()
