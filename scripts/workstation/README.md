# Operator workstation: set up from an encrypted archive

Brings a new machine to the point where it can run this repository. The same steps
work every time, and a second run changes nothing that already matches.

This repository is public. The archive, its passphrase and any private map stay out
of it: nothing here holds a secret or says where one is kept.

## Steps

1. Install Ubuntu 24.04 or later **with disk encryption (LUKS)**. `restore.sh` refuses
   to write to an unencrypted home.
2. Get the tools:

       sudo apt-get install -y git
       git clone https://github.com/CIRISAI/CIRISBridge ~/CIRISBridge
       ~/CIRISBridge/scripts/workstation/install-tools.sh

3. Restore. It asks for the passphrase, checks every file against the archive's
   manifest, prints what it would write, and waits for `y`:

       ~/CIRISBridge/scripts/workstation/restore.sh /path/to/archive.tar.age

4. Check the result, without touching the network:

       ~/CIRISBridge/scripts/workstation/restore.sh --check

5. Sign in: `gh auth login`.
6. If the machine has a new public IPv4 address, add it to the providers' SSH and API
   allow-lists before connecting. Then try **one** connection per host. The hosts run
   fail2ban, so do not retry in a loop.
7. `cd ~/CIRISBridge/terraform && terraform init && terraform plan`. The plan should
   show no changes. Do not apply one that does until you know why.

## What gets restored

Only the paths in a map leave the archive. `bridge.map` covers this repository. Add
others with `--map`, once per file; if you use `--map`, name `bridge.map` too when you
want it. A map line is one of:

| Line | Meaning |
|---|---|
| `path/from/home` | a file, or a directory with everything in it |
| `@clone URL DIR` | clone a repository into `~/DIR` if it is not there |
| `@memory DIR` | Claude Code memory of the project in `~/DIR` |

Existing files that differ are kept unless you pass `--force`, which saves the old one
as `NAME.before-TIMESTAMP`.

## What the archive must look like

An `age -p` encrypted tar, with an optional `ARCHIVE.sha256` beside it:

    MANIFEST.sha256     sha256sum of every other file
    laptop/             files, at their path relative to the home directory
    (anything else)     checked against the manifest, never restored by this script

## One machine at a time

Terraform state is a local file, and scheduled watchers run from an operator's crontab.
Run both on one machine only. Stop them on the old one before starting them on the new.
