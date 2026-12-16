#!/bin/bash
# Set up an operator workstation from an encrypted archive. Repeatable: a second
# run changes nothing that already matches. See README.md beside this file.
#
#   restore.sh [--map FILE]... [--yes] [--force] ARCHIVE.tar.age
#   restore.sh --check
#
# ARCHIVE  age-encrypted tar with MANIFEST.sha256 and a laptop/ tree whose paths
#          are relative to the old home directory.
# --map    what to restore (default: bridge.map beside this script, plus restore.map
#          from inside the archive if it has one). Only listed paths leave the
#          archive. Repeat it to name several maps.
# --yes    do not ask before writing.
# --force  replace files that differ (the old one is kept as NAME.before-TIMESTAMP).
#
# Plaintext is unpacked in RAM (/dev/shm) and removed on exit. Contents are never printed.
set -euo pipefail
umask 077
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
MAPS=(); YES=0; FORCE=0; CHECK=0; ARC=""
die(){ echo "ERROR: $*" >&2; exit 1; }
while [ $# -gt 0 ]; do case "$1" in
  --map) [ $# -ge 2 ] || die "--map needs a file"; MAPS+=("$2"); shift 2;;
  --yes) YES=1; shift;; --force) FORCE=1; shift;; --check) CHECK=1; shift;;
  -h|--help) sed -n '2,19p' "$0"; exit 0;;
  -*) die "unknown option $1";; *) [ -z "$ARC" ] || die "one archive only"; ARC=$1; shift;; esac; done

check(){
  local bad=0
  ok(){ echo "ok    $1"; }; no(){ echo "FAIL  $1"; bad=1; }
  for t in git ssh age ansible-playbook terraform gh jq python3; do command -v "$t" >/dev/null && ok "tool $t" || no "tool $t is missing"; done
  local k=$HOME/.ciris_bridge_keys/cirisbridge_ed25519 r=$HOME/CIRISBridge
  if [ -f "$k" ]; then
    [ "$(stat -c %a "$k")" = 600 ] && ok "ssh key mode" || no "ssh key is not mode 600"
    [ "$(ssh-keygen -y -P '' -f "$k" 2>/dev/null | cut -d' ' -f1,2)" = "$(cut -d' ' -f1,2 "$k.pub" 2>/dev/null)" ] && ok "ssh key pair matches" || no "ssh key pair does not match"
  else no "ssh key is missing"; fi
  ( cd "$r/ansible" 2>/dev/null && ansible-vault view --vault-password-file "$HOME/.vault_pass" inventory/production.yml >/dev/null 2>&1 ) && ok "production inventory decrypts" || no "production inventory does not decrypt"
  jq -e '.resources | length > 0' "$r/terraform/terraform.tfstate" >/dev/null 2>&1 && ok "terraform state reads" || no "terraform state is missing or empty"
  [ $bad = 0 ] && echo "All local checks passed. Nothing was contacted over the network." || return 1
}
[ $CHECK = 1 ] && { check; exit; }

[ -n "$ARC" ] || die "give the archive path (or --help)"
[ -f "$ARC" ] || die "no such file: $ARC"
[ "$(id -u)" != 0 ] || die "run as your own user, not root"
command -v age >/dev/null || die "age is not installed"
DEF=0; [ ${#MAPS[@]} -gt 0 ] || { DEF=1; MAPS=("$HERE/bridge.map"); }
for m in "${MAPS[@]}"; do [ -f "$m" ] || die "no such map: $m"; done
lsblk -snro TYPE "$(findmnt -nro SOURCE -T "$HOME")" 2>/dev/null | grep -qx crypt \
  || die "$HOME is not on an encrypted (LUKS) disk. Set up disk encryption first."

if [ -f "$ARC.sha256" ]; then
  [ "$(sha256sum < "$ARC" | cut -d' ' -f1)" = "$(cut -d' ' -f1 "$ARC.sha256")" ] || die "archive checksum does not match"
  echo "archive checksum OK"
fi
ST=$(mktemp -d /dev/shm/workstation.XXXXXX)
trap 'chmod -R u+rwX "$ST" 2>/dev/null; rm -rf "$ST"' EXIT
trap 'exit 130' INT TERM HUP
mkdir "$ST/x"; age -d "$ARC" | tar --no-same-owner -xpf - -C "$ST/x"
( cd "$ST/x" && sha256sum -c --quiet MANIFEST.sha256 ) || die "the files do not match MANIFEST.sha256"
echo "contents OK: $(wc -l < "$ST/x/MANIFEST.sha256") files"
SRC=$ST/x/laptop; [ -d "$SRC" ] || die "no laptop/ tree in this archive"
if [ $DEF = 1 ] && [ -f "$ST/x/restore.map" ]; then MAPS+=("$ST/x/restore.map"); fi

# Read the maps. Lines: "PATH", "@clone URL DIR", "@memory DIR". '#' starts a comment.
CLONES=(); : > "$ST/plan"; MISSING=0
plan(){ # source file, destination relative to $HOME
  local d=$HOME/$2 s=new
  if [ -e "$d" ]; then if cmp -s "$1" "$d"; then s=same; else s=differs; fi; fi
  printf '%s\t%s\t%s\n' "$s" "$1" "$2" >> "$ST/plan"; }
while IFS= read -r line || [ -n "$line" ]; do
  line=${line%%#*}; line=$(sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//' <<<"$line"); [ -n "$line" ] || continue
  set -f; read -r a b c <<<"$line"; set +f
  case "$a" in
    @clone) [ -n "$c" ] || die "bad map line: $line"; case "$c" in /*|*..*) die "bad map path: $c";; esac; CLONES+=("$b $c"); continue;;
    # Claude Code keys a project's memory by its absolute path, which can change with the user name.
    @memory) m=$(find "$SRC/.claude/projects" -mindepth 2 -maxdepth 2 -type d -path "*-$b/memory" 2>/dev/null | head -1)
      [ -n "$m" ] || { echo "not in archive: memory of $b"; MISSING=1; continue; }
      t=.claude/projects/$(printf '%s' "$HOME/$b" | sed 's/[^A-Za-z0-9]/-/g')/memory
      while IFS= read -r -d '' f; do plan "$f" "$t/${f#"$m"/}"; done < <(find "$m" -type f -print0); continue;;
    @*) die "unknown map line: $line";; esac
  case "$line" in /*|*..*) die "bad map path: $line";; esac
  if [ -f "$SRC/$line" ]; then plan "$SRC/$line" "$line"
  elif [ -d "$SRC/$line" ]; then while IFS= read -r -d '' f; do plan "$f" "${f#"$SRC"/}"; done < <(find "$SRC/$line" -type f -print0)
  else echo "not in archive: $line"; MISSING=1; fi
done < <(for m in "${MAPS[@]}"; do cat "$m"; echo; done)

echo; echo "Plan for $HOME:"
for c in "${CLONES[@]}"; do set -- $c; [ -e "$HOME/$2" ] && echo "  have     ~/$2" || echo "  clone    ~/$2"; done
sort -t$'\t' -k3,3 -u "$ST/plan" | awk -F'\t' '$1!="same"{printf "  %-8s ~/%s\n",$1,$3} $1=="same"{n++} END{printf "  %d files already match\n",n}'
if [ $YES = 0 ]; then read -r -p "Write these files? [y/N] " a </dev/tty; [ "$a" = y ] || { echo "nothing written"; exit 0; }; fi

NOW=$(date -u +%Y%m%dT%H%M%SZ); SKIP=0; N=0; NOCLONE=()
for c in "${CLONES[@]}"; do set -- $c; [ -e "$HOME/$2" ] && continue
  ( umask 022; GIT_TERMINAL_PROMPT=0 git clone -q "$1" "$HOME/$2" ) </dev/null || { echo "could not clone $1: skipping ~/$2 (sign in with 'gh auth login' and run this again)"; NOCLONE+=("$2"); SKIP=1; }
done
while IFS=$'\t' read -r s f d; do
  [ "$s" = same ] && continue
  for c in "${NOCLONE[@]}"; do [[ $d == "$c"/* ]] && continue 2; done
  if [ "$s" = new ] && [ -e "$HOME/$d" ] && ! cmp -s "$f" "$HOME/$d"; then s=differs; fi   # a clone may have brought it
  if [ "$s" = differs ]; then
    [ $FORCE = 1 ] || { echo "kept yours, differs: ~/$d (use --force to replace)"; SKIP=1; continue; }
    cp -p "$HOME/$d" "$HOME/$d.before-$NOW"
  fi
  mkdir -p "$(dirname "$HOME/$d")"
  case "$d" in *.sh|*.py) mode=700;; *) mode=600;; esac
  install -m $mode "$f" "$HOME/$d"; N=$((N+1))
done < <(sort -t$'\t' -k3,3 -u "$ST/plan")
for d in .ssh .ciris_bridge_keys .gnupg; do if [ -d "$HOME/$d" ]; then chmod 700 "$HOME/$d"; fi; done
echo "wrote $N files"
[ $SKIP = 0 ] && [ $MISSING = 0 ] || echo "Some items were skipped; see the lines above."
echo "Next: $HERE/restore.sh --check"
