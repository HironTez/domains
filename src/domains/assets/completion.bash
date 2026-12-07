# Bash completion for domain, project, scope and tool (installed by `domain install`).
#
# Targets complete from the declarations, like cd completes paths:
#   project enter we<TAB>        -> acme/website      (bare names search every domain)
#   project enter acme/w<TAB>    -> acme/website
#   project enter a<TAB>         -> acme/             (domains, then their projects)

_domains_config() {
    echo "${DOMAINS_CONFIG:-${XDG_CONFIG_HOME:-$HOME/.config}/domains/config.toml}"
}

_domains_root() {
    if [ -n "${DOMAINS_ROOT:-}" ]; then echo "$DOMAINS_ROOT"; return; fi
    local root
    root=$(sed -n 's/^[[:space:]]*root[[:space:]]*=[[:space:]]*"\(.*\)".*/\1/p' "$(_domains_config)" 2>/dev/null | head -n1)
    root=${root/#\~/$HOME}
    echo "${root:-$HOME/domains}"
}

_domains_list() {
    local d
    for d in "$(_domains_root)"/*/decl/domain.toml; do
        [ -e "$d" ] || continue
        d=${d%/decl/domain.toml}; echo "${d##*/}"
    done
}

_domains_hosts() {
    local f
    for f in "${XDG_CONFIG_HOME:-$HOME/.config}"/domains/hosts/*.toml; do
        [ -e "$f" ] || continue
        f=${f##*/}; echo "${f%.toml}"
    done
}

# Children of each domain, as DOMAIN/NAME. KIND is a decl/ subdirectory of directories
# (projects, scopes), of NAME.toml files (tools, services), or a table of domain.toml (devices).
_domains_children() {
    local kind=$1 root dom f n
    root=$(_domains_root)
    for dom in $(_domains_list); do
        if [ "$kind" = devices ]; then
            sed -n 's/^[[:space:]]*\[devices\.\([A-Za-z0-9_-]*\)\].*/\1/p' "$root/$dom/decl/domain.toml" |
                while read -r n; do echo "$dom/$n"; done
            continue
        fi
        for f in "$root/$dom/decl/$kind"/*; do
            [ -e "$f" ] || continue
            n=${f##*/}
            case $kind in
                projects|scopes) [ -d "$f" ] || continue ;;
                *) [[ $n == *.toml ]] || continue; n=${n%.toml} ;;
            esac
            echo "$dom/$n"
        done
    done
}

# Complete DOMAIN/NAME targets of KIND. A bare word matches domains and names in any domain.
_domains_target() {
    local kind=$1 cur=$2 allow_domain=${3:-} t
    local -a out=()
    if [[ $cur == */* ]]; then
        while read -r t; do [[ $t == "$cur"* ]] && out+=("$t"); done < <(_domains_children "$kind")
    else
        for t in $(_domains_list); do
            [[ $t == "$cur"* ]] || continue
            [ -n "$allow_domain" ] && out+=("$t")
            out+=("$t/")
        done
        while read -r t; do [[ ${t#*/} == "$cur"* ]] && out+=("$t"); done < <(_domains_children "$kind")
    fi
    COMPREPLY=($(printf '%s\n' "${out[@]}" | sort -u))
    # "acme/" is a step towards a name, not a finished word: no space after it.
    if [ ${#COMPREPLY[@]} -eq 1 ] && [[ ${COMPREPLY[0]} == */ ]]; then compopt -o nospace; fi
}

_domains_words() { COMPREPLY=($(compgen -W "$1" -- "$2")); }

_domains_complete() {
    local prog=${1##*/} cur prev words cword
    _init_completion -n : || return
    local cmd=${words[1]:-}
    local -a args=()   # positional words after the subcommand, without options
    local i
    for ((i = 2; i < cword; i++)); do [[ ${words[i]} == -* ]] || args+=("${words[i]}"); done
    local n=${#args[@]}

    if [ "$cword" -eq 1 ]; then
        local subs
        case $prog in
            project) subs='enter rm rollback rebind import' ;;
            scope) subs='rm rollback' ;;
            tool) subs='enter archive restore purge' ;;
            *) subs='install uninstall init doctor migrate relock host apply status enter account cache
                     snapshot snapshots rollback reap service device watch' ;;
        esac
        _domains_words "$subs" "$cur"; return
    fi
    case $prev in
        --port|--to|--ports|--image|--name|--reason|--lines|-n|--wait|--drift-lines) return ;;
        --from) _filedir -d; return ;;
    esac
    if [[ $cur == -* ]]; then
        local opts=''
        case $prog:$cmd in
            project:rm) opts='--yes' ;;
            project:enter) opts='--rw --port' ;;
            project:rollback|scope:rollback) opts='--to' ;;
            project:import) opts='--name' ;;
            scope:rm) opts='--detach --yes' ;;
            tool:*) opts='--force' ;;
            domain:install) opts='--no-units' ;;
            domain:init) opts='--image --ports --shared' ;;
            domain:migrate) opts='--phone-host --dry-run' ;;
            domain:relock) opts='--yes' ;;
            domain:enter) opts='--admin --port' ;;
            domain:status) opts='--drift-lines' ;;
            domain:account) opts='--from --interactive' ;;
            domain:snapshot) opts='--reason' ;;
            domain:rollback) opts='--to --yes' ;;
            domain:service) opts='--lines --wait --host --yes --off --generate --unset' ;;
            domain:watch) opts='--interval --settle' ;;
        esac
        _domains_words "$opts" "$cur"; return
    fi

    case $prog in
        project)
            if [[ $cmd == enter && $prev == --rw ]]; then   # a project of the target's domain
                local dom=${args[0]%%/*}
                _domains_words "$(_domains_children projects | sed -n "s|^$dom/||p")" "$cur"
                return
            fi
            case $cmd:$n in
                *:0) _domains_target projects "$cur" ;;
                rebind:1)  # a scope of the project's domain
                    local dom=${args[0]%%/*}
                    _domains_words "$(_domains_children scopes | sed -n "s|^$dom/||p")" "$cur" ;;
                import:1) _filedir -d ;;
            esac ;;
        scope) [ "$n" -eq 0 ] && _domains_target scopes "$cur" ;;
        tool) [ "$n" -eq 0 ] && _domains_target tools "$cur" ;;
        *)
            case $cmd:$n in
                apply:0|status:0|snapshot:0|snapshots:0|migrate:0|relock:0)
                    _domains_words "$(_domains_list)" "$cur" ;;
                enter:0) _domains_words "$(_domains_list)" "$cur" ;;
                rollback:0) _domains_target projects "$cur" yes ;;
                account:0) _domains_words 'add rm list' "$cur" ;;
                account:1|cache:1) _domains_words "$(_domains_list)" "$cur" ;;
                cache:0) _domains_words 'prune' "$cur" ;;
                host:0) _domains_words 'list add setup shell' "$cur" ;;
                host:1) [[ ${args[0]} == add ]] || _domains_words "$(_domains_hosts)" "$cur" ;;
                host:2)
                    case ${args[0]} in
                        add) _domains_words 'ssh android' "$cur" ;;
                        shell) _domains_words "$(_domains_list)" "$cur" ;;
                    esac ;;
                service:0)
                    _domains_words 'list status logs start restart stop rm purge secrets secret seed
                                    backup backups expose run' "$cur" ;;
                service:1)
                    case ${args[0]} in
                        list|backup|backups) _domains_words "$(_domains_list)" "$cur" ;;
                        *) _domains_target services "$cur" ;;
                    esac ;;
                device:0) _domains_words 'info adopt' "$cur" ;;
                device:1) _domains_target devices "$cur" ;;
            esac ;;
    esac
}

complete -F _domains_complete domain project scope tool
