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
echo "--- apply again"; bin/domain apply acme; echo "exit=$?"; git -C $d log --oneline | head -3
echo "--- doctor"; bin/domain doctor | grep -v "^  ok"
