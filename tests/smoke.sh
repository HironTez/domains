#!/bin/sh
# Smoke test in a throwaway root (run inside a session).
set -u
cd /d/projects/domains-next/domains-next || exit 1
export DOMAINS_ROOT=$(mktemp -d) XDG_CONFIG_HOME=$(mktemp -d) XDG_DATA_HOME=$(mktemp -d)
[ -x /usr/bin/git ] && printf 'git = "/usr/bin/git"\n' > "$XDG_CONFIG_HOME/domains.toml"
export DOMAINS_CONFIG=$XDG_CONFIG_HOME/domains.toml
bin/domain init acme --image registry.fedoraproject.org/fedora-minimal:44 >/dev/null || exit 1
d=$DOMAINS_ROOT/acme/decl
printf 'FROM parent\nRUN true\n' > $d/scopes/base/Containerfile
mkdir -p $d/projects/website
printf 'scope = "base"\n' > $d/projects/website/project.toml
echo "--- apply"; timeout 900 bin/domain apply acme; echo "exit=$?"
echo "--- enter"; timeout 300 bin/project enter acme/website -- sh -c 'echo inside: $DOMAIN $DOMAIN_PROJECT $HOME; ls /d; id -u' </dev/null; echo "exit=$?"
echo "--- status"; bin/domain status acme
echo "--- apply again"; bin/domain apply acme; echo "exit=$?"; /usr/bin/git --git-dir $DOMAINS_ROOT/acme/data/state/decl.git log --oneline | head -3
echo "--- doctor"; bin/domain doctor | grep -v "^  ok"
echo "--- history outside decl/"
test -f $DOMAINS_ROOT/acme/data/state/decl.git/HEAD && echo "ok: data/state/decl.git"
bin/project enter acme/website -- sh -c 'test -f /d/decl/.git/HEAD && echo "ok: history visible"; touch /d/decl/.git/x 2>/dev/null && echo "FAIL: .git writable" || echo "ok: .git read-only"' </dev/null
echo "--- migrate an older decl/.git (planted hook and fsmonitor must not run)"
bin/domain init legacy --image registry.fedoraproject.org/fedora-minimal:44 >/dev/null
printf 'FROM parent\nRUN true\n' > $DOMAINS_ROOT/legacy/decl/scopes/base/Containerfile
L=$DOMAINS_ROOT/legacy/decl; M=$(mktemp -d)/marker
/usr/bin/git -C $L init -q -b main && /usr/bin/git -C $L -c user.name=t -c user.email=t@t add -A && /usr/bin/git -C $L -c user.name=t -c user.email=t@t commit -qm old
/usr/bin/git -C $L remote add origin https://git.example.net/backup.git
printf '#!/bin/sh\ntouch %s.hook\n' $M > $L/.git/hooks/pre-commit; chmod +x $L/.git/hooks/pre-commit
/usr/bin/git -C $L config core.fsmonitor "touch $M.fsmonitor; false"
# control: plain git in decl/ does run the planted hook (what the reconciler used to do)
/usr/bin/git -C $L -c user.name=t -c user.email=t@t commit -q --allow-empty -m control 2>/dev/null
ls $M.hook >/dev/null 2>&1 && echo "ok: control (the hook fires under plain git)" || echo "FAIL: control did not fire"
rm -f $M.*
bin/domain apply legacy 2>&1 | tail -1
bin/domain migrate legacy --dry-run | tail -2
bin/domain migrate legacy
echo "# change" >> $L/scopes/base/Containerfile; bin/domain apply legacy 2>&1 | tail -1
ls $M.* 2>/dev/null && echo "FAIL: planted code ran" || echo "ok: nothing planted ran"
/usr/bin/git --git-dir $DOMAINS_ROOT/legacy/data/state/decl.git log --oneline | head -3
/usr/bin/git --git-dir $DOMAINS_ROOT/legacy/data/state/decl.git remote -v | head -1
