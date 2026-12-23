#!/usr/bin/env python3
"""Run CIRISCore's vault-unseal runbook and report both Vaults through ops_alert.

The runbook applies the unseal keys only when a Vault says it is sealed. SSH
host keys are checked strictly here, whatever CIRISCore's ansible.cfg says.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ops_alert  # noqa: E402

HOME = Path.home()
JOB = HOME / "CIRISCore/scripts/runbook-watch.py"
LAST = HOME / ".cache/ciris-ops/vault-unseal.last.json"
SSH = ("-o ControlMaster=auto -o ControlPersist=60s -o StrictHostKeyChecking=yes -o HostKeyAlgorithms=ssh-ed25519 "
       f"-o UserKnownHostsFile={HOME}/.ciris_bridge_keys/ops_known_hosts -i {HOME}/.ciris_bridge_keys/cirisbridge_ed25519")


def main():
    env = dict(os.environ, ANSIBLE_HOST_KEY_CHECKING="True", ANSIBLE_SSH_ARGS=SSH,
               ANSIBLE_SSH_CONTROL_PATH_DIR=str(HOME / ".ansible/cp-ops"))
    began, out, state = time.time(), "", {}
    try:
        r = subprocess.run([str(JOB), "vault-unseal"], env=env, capture_output=True, text=True, timeout=200)
        out = r.stdout + r.stderr
        if r.returncode in (0, 1) and LAST.stat().st_mtime >= began - 1:
            state = json.loads(LAST.read_text())
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        out += type(e).__name__
    why = "the host's SSH key is not the recorded one" if "Host key verification failed" in out else "no reading from the unseal job"
    found = {}
    for v in ("vault-us", "vault-eu"):
        sealed = str(state.get(v, {}).get("sealed")).lower()
        found[v] = {"false": ("ok", "unsealed", 2), "true": ("bad", "SEALED, and the keys did not open it", 1)}.get(sealed, ("unknown", why, 2))
    return ops_alert.report("vault-unseal", found)


if __name__ == "__main__":
    sys.exit(main())
