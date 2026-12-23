#!/usr/bin/env python3
"""Run CIRISCore's vault-unseal playbook against each Vault and report what happened.

The playbook applies the unseal keys only when a Vault says it is sealed. Each
Vault gets its own run, so one unreachable host cannot hide the other. SSH host
keys are checked strictly here, whatever CIRISCore's ansible.cfg says.
"""
import concurrent.futures as cf
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ops_alert import finding, report, run  # noqa: E402

HOME = Path.home()
VAULTS = ("vault-us", "vault-eu")
CORE = Path(os.environ.get("CORE_REPO", HOME / "CIRISCore")) / "ansible"
SSH = ("-o ControlMaster=auto -o ControlPersist=60s -o StrictHostKeyChecking=yes -o HostKeyAlgorithms=ssh-ed25519 "
       f"-o UserKnownHostsFile={HOME}/.ciris_bridge_keys/ops_known_hosts -i {HOME}/.ciris_bridge_keys/cirisbridge_ed25519")


def unseal(vault):
    env = dict(os.environ, ANSIBLE_HOST_KEY_CHECKING="True", ANSIBLE_SSH_ARGS=SSH, ANSIBLE_NOCOLOR="1",
               ANSIBLE_SSH_CONTROL_PATH_DIR=str(HOME / ".ansible/cp-ops"))
    cmd = ["ansible-playbook", "-i", "inventory/production-refactored.yml", "runbooks/vault-unseal.yml", "-e", f"target={vault}"]
    try:
        r = subprocess.run(cmd, cwd=CORE, env=env, capture_output=True, text=True, timeout=150)
        return r.stdout + r.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return type(e).__name__


def judge(vault, out):
    """(finding, event) from the playbook's own words, whatever its exit code."""
    if f"Vault on {vault} is STILL sealed" in out:
        return finding("bad", "SEALED, and the unseal keys did not open it", 1), None
    if "vault_unseal_keys is missing or has fewer" in out:
        return finding("bad", "the unseal keys did not load on this machine, so a sealed Vault would stay sealed", 1), None
    if f"{vault}: initialized=True, sealed=True" in out:
        if f"Vault on {vault} is unsealed (" in out:
            return finding("ok", "unsealed"), f"{vault} was sealed and has been unsealed again; something restarted it"
        return finding("bad", "SEALED, and the unseal attempt gave no result", 1), None
    if f"{vault}: initialized=True, sealed=False" in out:
        return finding("ok", "unsealed"), None
    if f"{vault}: initialized=False" in out:
        return finding("bad", "NOT INITIALISED: this Vault holds no data", 1), None
    if f"{vault}: initialized=" in out:
        return finding("bad", "the host answers but its Vault does not; it may not be running"), None
    if "Host key verification failed" in out:
        return finding("unknown", "the host's SSH key is not the recorded one"), None
    if "UNREACHABLE!" in out:
        return finding("unknown", "the host cannot be reached"), None
    return finding("unknown", "no reading from the unseal playbook"), None


def main():
    with cf.ThreadPoolExecutor(len(VAULTS)) as ex:
        seen = {v: judge(v, out) for v, out in zip(VAULTS, ex.map(unseal, VAULTS))}
    return report("vault-unseal", {v: f for v, (f, _) in seen.items()}, [e for _, e in seen.values() if e])


if __name__ == "__main__":
    run("vault-unseal", main)
