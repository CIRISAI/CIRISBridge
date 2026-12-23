#!/bin/bash
# Install what an operator workstation needs. Ubuntu 24.04 or later; safe to run again.
set -euo pipefail
[ "$(id -u)" != 0 ] || { echo "run as your own user; sudo is asked for"; exit 1; }
sudo apt-get update
sudo apt-get install -y git age jq rsync curl sqlite3 openssh-client python3 ansible gh
command -v terraform >/dev/null || sudo snap install terraform --classic
REQ="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../ansible" && pwd)/requirements.yml"
ansible-galaxy collection install -r "$REQ"
