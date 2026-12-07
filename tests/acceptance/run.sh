#!/bin/sh
# Acceptance test: init, apply, sessions, status and the declarations' history, end to end, in a
# throwaway root. Needs rootless Podman that can build images and run containers (on the main
# machine, or inside a session with nested containers). Takes a few minutes: it builds an image.
#   make acceptance        (or: sh tests/acceptance/run.sh)
set -u
cd "$(dirname "$0")/../.." || exit 1
IMAGE=${DOMAINS_TEST_IMAGE:-registry.fedoraproject.org/fedora-minimal:44}
GIT=$(command -v git) || { echo "git not found"; exit 1; }
[ -x /usr/bin/git ] && GIT=/usr/bin/git        # a wrapper on PATH may refuse `git init`
TMP=$(mktemp -d) || exit 1
trap 'podman unshare rm -rf "$TMP" 2>/dev/null || rm -rf "$TMP"' EXIT
export DOMAINS_ROOT=$TMP/root XDG_CONFIG_HOME=$TMP/config XDG_DATA_HOME=$TMP/data XDG_CACHE_HOME=$TMP/cache
export DOMAINS_CONFIG=$TMP/config.toml
mkdir -p "$DOMAINS_ROOT" && printf 'git = "%s"\n' "$GIT" > "$DOMAINS_CONFIG"
failed=0
ok()   { echo "ok    $*"; }
fail() { echo "FAIL  $*"; failed=$((failed + 1)); }
check() { what=$1; shift; if "$@" >"$TMP/out" 2>&1; then ok "$what"; else fail "$what"; tail -20 "$TMP/out"; fi; }

check "init" bin/domain init acme --image "$IMAGE"
d=$DOMAINS_ROOT/acme/decl
printf 'FROM parent\nRUN true\n' > "$d/scopes/base/Containerfile"
mkdir -p "$d/projects/website" && printf 'scope = "base"\n' > "$d/projects/website/project.toml"
check "apply" timeout 900 bin/domain apply acme
check "project session runs" timeout 300 bin/project enter acme/website -- sh -c \
    'test "$DOMAIN/$DOMAIN_PROJECT" = acme/website && test -d /d/projects/website' </dev/null
check "status" bin/domain status acme
check "apply again" bin/domain apply acme
check "history in data/state/decl.git" test -f "$DOMAINS_ROOT/acme/data/state/decl.git/HEAD"
check "history has commits" sh -c "'$GIT' --git-dir '$DOMAINS_ROOT/acme/data/state/decl.git' log --oneline | grep -q ."
check "history visible, read-only in sessions" bin/project enter acme/website -- sh -c \
    'test -f /d/decl/.git/HEAD && ! touch /d/decl/.git/x 2>/dev/null' </dev/null
check "doctor" sh -c 'bin/domain doctor; true'

# An older domain with decl/.git: a planted hook and fsmonitor must never run on the main machine.
check "init legacy" bin/domain init legacy --image "$IMAGE"
L=$DOMAINS_ROOT/legacy/decl M=$TMP/marker
printf 'FROM parent\nRUN true\n' > "$L/scopes/base/Containerfile"
G() { "$GIT" -C "$L" -c user.name=t -c user.email=t@example.invalid "$@"; }
G init -q -b main && G add -A && G commit -qm old && G remote add origin https://git.example.invalid/backup.git
printf '#!/bin/sh\ntouch %s.hook\n' "$M" > "$L/.git/hooks/pre-commit" && chmod +x "$L/.git/hooks/pre-commit"
G config core.fsmonitor "touch $M.fsmonitor; false"
G commit -q --allow-empty -m control 2>/dev/null
check "control: plain git runs the planted hook" test -e "$M.hook"
rm -f "$M".*
bin/domain apply legacy >"$TMP/legacy-apply" 2>&1
check "apply refuses decl/.git and names migrate" grep -q "domain migrate" "$TMP/legacy-apply"
check "migrate --dry-run" bin/domain migrate legacy --dry-run
check "migrate" bin/domain migrate legacy
echo "# change" >> "$L/scopes/base/Containerfile"
check "apply after migrate" bin/domain apply legacy
check "nothing planted ran" sh -c "! ls '$M'.* 2>/dev/null"
check "old history kept" sh -c "'$GIT' --git-dir '$DOMAINS_ROOT/legacy/data/state/decl.git' log --format=%s | grep -qx old"
check "backup URL kept" sh -c "'$GIT' --git-dir '$DOMAINS_ROOT/legacy/data/state/decl.git' remote get-url origin | grep -q backup.git"

echo "$failed failed"
[ "$failed" -eq 0 ]
