#!/usr/bin/env bash
# Install or update Cisco PDM on Debian 13, on a host set up by cisco-apps. As root:
#
#   bash deploy/install.sh [--dry-run] [--host svc.example.net] [--repo URL]
#
# cisco-apps comes first, at level 7 (its README.md, "Install on Debian 13"): it installs every system
# package (Apache, its modules, Python, git...), the host's two sites, CUCM's images and the host's
# login page, https://<host>/, which every application shares, with CUCM's settings. This script checks
# it (cisco-apps-update --require), then adds only Cisco PDM's own pieces: its system user, its code and
# service, its bootstrap file, its two Apache snippets in the folders of cisco-apps' sites, and its
# product file (Cisco PDM then uses the shared login, and "Navigation" lists it). It installs no Debian
# package.
#
# Run it from its clone, /opt/cisco-pdm/src (git clone https://github.com/darkponay/cisco-pdm.git
# /opt/cisco-pdm/src). From another copy of the repository, it copies that copy there; run alone, it
# clones --repo there, or updates that clone. To update Cisco PDM (cisco-apps first, when this
# version needs a higher level of it): git -C /opt/cisco-pdm/src pull --ff-only, then run
# /opt/cisco-pdm/src/deploy/install.sh again. Each time:
#   - the host's name is checked before anything is changed: once installed, it is the one of
#     /etc/cisco-pdm/config.toml (web.admin_base_url; another --host is refused);
#   - /etc/cisco-pdm/config.toml is left as it is;
#   - the systemd unit is replaced by Cisco PDM's (the one it replaces is kept as
#     cisco-pdm.service.old; local changes go in "systemctl edit cisco-pdm");
#   - an Apache snippet or the product file that differs from Cisco PDM's is shown, and replaced
#     (kept as .bak) unless you say no: the shared login needs them;
#   - cisco-pdm is restarted, apache2 only if Cisco PDM's snippets or www-data's groups changed;
#   - "cisco-pdm check --login" tells, at the end, whether the shared login answers.
#
# No secret file at any point: the login, CUCM's settings and the time zone are cisco-apps'; every
# other setting is set on Cisco PDM's pages.
#
# --dry-run: says what each step would do, changes nothing (it may be run as any user).
#
# Not yet tried on a real server: read the output of --dry-run first.

set -euo pipefail

REPO_URL="https://github.com/darkponay/cisco-pdm.git"
PREFIX=/opt/cisco-pdm
SRC=$PREFIX/src
VENV=$PREFIX/venv
STATE=/var/lib/cisco-pdm
ETC=/etc/cisco-pdm
CONFIG=$ETC/config.toml
UNIT=/etc/systemd/system/cisco-pdm.service
APACHE=/etc/apache2
# cisco-apps, the host's foundation, and the level of it Cisco PDM relies on (cisco-apps' README.md,
# "For applications"): level 7, the shared login and CUCM's settings (level 6), and the library with the
# pages' common parts.
CISCO_APPS=/usr/local/sbin/cisco-apps-update
CISCO_APPS_LEVEL=7
CISCO_APPS_CLIENT=/opt/cisco-apps/src/client   # the library, installed in Cisco PDM's own environment
CISCO_APPS_CLI=/opt/cisco-apps/venv/bin/cisco-apps
APPS=/etc/cisco-apps.d
PRODUCT=$APPS/cisco-pdm.toml             # Cisco PDM's product file: the shared login and its menu
SITE=""                                  # cisco-apps' sites: $SITE (80) and $SITE-ssl (443), as
                                         # cisco-apps-update --site names them; set by cisco_apps()
APPS_HOST=""                             # the host's name, as cisco-apps has it (--host)
EXAMPLE_HOST_RE='svc\.example\.net'      # the host name written in deploy/apache/*.conf
EXAMPLE_SITE_RE='\bsvc\b'                # and its sites' name, there too (svc.d/, svc-ssl.d/...)

DRY_RUN=0
HOST=""
APACHE_CHANGED=0                         # Apache restarts only if this script changed what it reads
WROTE=0                                  # put() wrote its file
CHECK_PAUSE=2                            # seconds between two tries of check_login
PLACED=()                                # what put() wrote: "new DEST" or "bak DEST" (take_back)

say() { printf '\n==> %s\n' "$*"; }
note() { printf '    %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

usage() {
    sed -n '2,/^$/s/^# \{0,1\}//p' "$0"   # the comment above, up to its first blank line
}

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DRY_RUN=1 ;;
        --host) [ $# -ge 2 ] || die "--host needs a host name"; HOST=$2; shift ;;
        --host=*) HOST=${1#--host=} ;;
        --repo) [ $# -ge 2 ] || die "--repo needs a URL"; REPO_URL=$2; shift ;;
        --repo=*) REPO_URL=${1#--repo=} ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown option: $1 (see --help)" ;;
    esac
    shift
done

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

# A command that changes the system: with --dry-run, only printed.
run() {
    if [ "$DRY_RUN" = 1 ]; then
        printf '    would run:'
        printf ' %q' "$@"
        printf '\n'
    else
        "$@"
    fi
}

# ask QUESTION DEFAULT (y or n): true for yes. Without a terminal, or with --dry-run: the default.
ask() {
    local question=$1 default=$2 answer hint=y/N
    [ "$default" = y ] && hint=Y/n
    if [ "$DRY_RUN" = 1 ] || [ ! -t 0 ]; then
        note "$question [$hint] -> $default (the default: no terminal, or --dry-run)"
        [ "$default" = y ]
        return
    fi
    read -r -p "$question [$hint] " answer || answer=""
    case "${answer:-$default}" in
        [yYoO]*) return 0 ;;
        *) return 1 ;;
    esac
}

lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }

valid_host() {  # an ASCII host name with at least one dot (the names phones and browsers use)
    [[ $1 =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$ ]]
}

valid_site() {  # the name of cisco-apps' sites (the host's first label)
    [[ $1 =~ ^[a-z0-9][a-z0-9-]*$ ]]
}

# ----- 1. the system, cisco-apps and the host's name ----------------------------------

check_system() {
    say "Checking the system"
    if [ "$DRY_RUN" = 1 ]; then
        note "dry run: nothing is changed; each step says what it would do"
    elif [ "$(id -u)" != 0 ]; then
        # "bash $0", never "sudo $0": the script is not executable in git.
        die "run as root (su - or sudo -i first, then bash $0), or with --dry-run to see the steps"
    fi
    local id="" version=""
    if [ -r /etc/os-release ]; then
        id=$(. /etc/os-release && printf '%s' "${ID:-}")
        version=$(. /etc/os-release && printf '%s' "${VERSION_ID:-}")
    fi
    if [ "$id" = debian ] && [ "$version" = 13 ]; then
        note "Debian 13"
    else
        warn "this script is written for Debian 13, not ${id:-an unknown system} ${version}"
        if [ "$DRY_RUN" = 0 ]; then
            ask "Continue anyway?" n || die "stopped: nothing was changed"
        fi
    fi
    if [ ! -d /run/systemd/system ]; then
        [ "$DRY_RUN" = 1 ] || die "systemd is not running here: Cisco PDM runs as a systemd service"
        warn "systemd is not running here"
    fi
}

# cisco-apps: installed first, at the level Cisco PDM relies on (checked before any change: without it,
# git, Python or Apache may be missing). The name of its sites, where Cisco PDM's snippets go, is the
# one it gives (never worked out here), and so is its host's name.
cisco_apps() {
    say "cisco-apps, the host's foundation (system packages, Apache and its sites, CUCM's images): level $CISCO_APPS_LEVEL or later"
    local need="install or upgrade cisco-apps to level $CISCO_APPS_LEVEL first (its README.md, \"Install on Debian 13\" or \"Upgrade\")"
    if [ ! -x "$CISCO_APPS" ]; then
        [ "$DRY_RUN" = 1 ] || die "$need: $CISCO_APPS is not there"
        warn "$need: $CISCO_APPS is not there"
        note "without --dry-run: it stops here"
        return
    fi
    local version
    version=$("$CISCO_APPS" --version 2>/dev/null | head -n 1 || true)
    if "$CISCO_APPS" --require "$CISCO_APPS_LEVEL" >/dev/null 2>&1; then
        note "${version:-cisco-apps}: installed"
    else
        [ "$DRY_RUN" = 1 ] || die "$need: Cisco PDM needs its level $CISCO_APPS_LEVEL or later (${version:-an older cisco-apps})"
        warn "$need: Cisco PDM needs its level $CISCO_APPS_LEVEL or later (${version:-an older cisco-apps})"
        note "without --dry-run: it stops here"
    fi
    SITE=$("$CISCO_APPS" --site 2>/dev/null || true)
    APPS_HOST=$(lower "$("$CISCO_APPS" --host 2>/dev/null || true)")
    if ! valid_site "$SITE"; then
        [ "$DRY_RUN" = 1 ] || die "cisco-apps-update --site names no site ('$SITE'): check cisco-apps' install"
        warn "cisco-apps-update --site names no site ('$SITE')"
        SITE=""
        return
    fi
    note "its sites: $SITE (port 80) and $SITE-ssl (port 443), for ${APPS_HOST:-its host}"
}

# An upgrade from 0.1 deletes Cisco PDM's own CUCM settings as the new version first opens the database, and that cannot
# be undone: while CUCM is not set up in cisco-apps, or does not answer cisco-apps with these settings (a certificate or
# a password it no longer has), every phone would lose its directories. So asked before any change. (A first install
# waits for cisco-apps' setup wizard.) Nothing is asked of CUCM.
cucm_set_up() {
    compgen -G "$STATE/*.db" >/dev/null || return 0
    say "CUCM's settings, which Cisco PDM now takes from cisco-apps"
    local answer
    if answer=$(cd / && runuser -u cisco-apps -- "$CISCO_APPS_CLI" settings --ready 2>&1); then
        note "$answer"
        return
    fi
    printf '%s\n' "$answer" | sed 's/^/    /'
    local need="CUCM must work in cisco-apps first (above): without it, the phones would lose their directories"
    [ "$DRY_RUN" = 1 ] || die "$need. Nothing was changed"
    warn "$need"
    note "without --dry-run: it stops here"
}

ask_host() {
    local default answer
    default=${HOST:-$APPS_HOST}
    if [ -z "$default" ]; then
        default=$(hostname -f 2>/dev/null || hostname 2>/dev/null || true)
    fi
    default=$(lower "$default")
    if [ -z "$HOST" ] && [ "$DRY_RUN" = 0 ] && [ -t 0 ]; then
        read -r -p "Host name of Cisco PDM (the config page and the phones' service) [$default]: " answer || answer=""
        HOST=${answer:-$default}
    else
        HOST=$default
    fi
    HOST=$(lower "$HOST")
}

# The host's name, before anything is changed (the bootstrap file and Apache's snippets are written
# for it): once installed, the one of the bootstrap file's web.admin_base_url (another --host is
# refused); else --host, or asked (default: cisco-apps' host). Always in lower case.
find_host() {
    say "The host's name"
    local found=""
    HOST=$(lower "$HOST")
    if [ -e "$CONFIG" ]; then
        if [ -r "$CONFIG" ]; then
            found=$(sed -n 's|^[[:space:]]*admin_base_url[[:space:]]*=[[:space:]]*"https://\([^/:"]*\).*|\1|p' "$CONFIG" |
                    head -n 1 || true)
            found=$(lower "$found")
        else
            note "$CONFIG cannot be read by this user: the host it names is not known here"
        fi
    fi
    if [ -n "$found" ]; then
        if [ -n "$HOST" ] && [ "$HOST" != "$found" ]; then
            die "Cisco PDM is installed for $found (web.admin_base_url in $CONFIG), not $HOST: to move it, edit web.admin_base_url there first"
        fi
        HOST=$found
        note "$HOST (web.admin_base_url in $CONFIG)"
    else
        ask_host
    fi
    valid_host "$HOST" || die "not a full host name: '$HOST' (give one with --host, e.g. --host svc.example.net)"
    if [ -z "$SITE" ]; then
        SITE=${HOST%%.*}
        note "cisco-apps' sites taken as $SITE and $SITE-ssl (the host's first label) for this dry run"
    fi
    if [ -n "$APPS_HOST" ] && [ "$HOST" != "$APPS_HOST" ]; then
        warn "cisco-apps' sites $SITE and $SITE-ssl are for $APPS_HOST, Cisco PDM's addresses for $HOST: a ServerAlias of theirs must name $HOST"
    fi
    note "Cisco PDM's addresses: http://$HOST/pdm/phone/ (the phones), https://$HOST/pdm/ (the config page)"
}

# ----- 2. where the code comes from -------------------------------------------

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
CHECKOUT=$(cd "$HERE/.." && pwd)
FROM=clone      # copy: from the repository this script is in; clone: git clone/pull into $SRC
CODE=$SRC       # where the files below are read from (config.example.toml, deploy/...)

find_code() {
    if [ -f "$CHECKOUT/pyproject.toml" ] && grep -q '^name = "cisco-pdm"' "$CHECKOUT/pyproject.toml"; then
        FROM=copy
        CODE=$CHECKOUT
    fi
}

# No Debian package step: cisco-apps' level 3 installed every one Cisco PDM needs (python3, python3-venv,
# apache2, ssl-cert, git, sudo...), and the host's packages are its business alone.

system_user() {
    say "The cisco-pdm system user"
    if getent passwd cisco-pdm >/dev/null 2>&1; then
        note "cisco-pdm exists"
    else
        run useradd --system --user-group --home-dir "$STATE" --no-create-home --shell /usr/sbin/nologin cisco-pdm
    fi
}

copy_code() {
    say "The code: $SRC"
    if [ "$FROM" = clone ]; then
        if [ -d "$SRC/.git" ]; then
            run git -C "$SRC" pull --ff-only
        elif [ -e "$SRC" ]; then
            [ "$DRY_RUN" = 1 ] || die "$SRC is there but is not a git clone: run $SRC/deploy/install.sh instead"
            warn "$SRC is there but is not a git clone"
            note "without --dry-run: it stops here (run $SRC/deploy/install.sh instead)"
        else
            run install -d -m 755 "$PREFIX"
            run git clone "$REPO_URL" "$SRC"
        fi
        return
    fi
    if [ "$CHECKOUT" = "$SRC" ]; then
        note "running from $SRC: the code is already there"
        return
    fi
    if [ -d "$SRC/.git" ]; then
        warn "$SRC is a git clone (an earlier install)"
        if [ "$DRY_RUN" = 1 ]; then
            note "without --dry-run: asks whether to replace it with a copy of $CHECKOUT (no: it stops here)"
        else
            ask "Replace it with a copy of $CHECKOUT?" n ||
                die "stopped: update that clone (git -C $SRC pull --ff-only) and run $SRC/deploy/install.sh"
        fi
    fi
    note "copied from $CHECKOUT (without .git, .venv, build files), owned by root"
    run install -d -m 755 "$PREFIX"
    run rm -rf "$SRC.new"
    run install -d -m 755 "$SRC.new"
    if [ "$DRY_RUN" = 1 ]; then
        note "would copy $CHECKOUT to $SRC.new with tar"
    else
        # Never the local configuration or data a test checkout may hold (.gitignore): a
        # config.toml, secrets/, a cisco-pdm.db (its secret table holds passwords).
        tar -C "$CHECKOUT" --exclude=.git --exclude=.venv --exclude=__pycache__ --exclude='*.egg-info' \
            --exclude=./build --exclude=./dist --exclude=./config.toml --exclude=./secrets \
            --exclude='*.db' --exclude='*.db-wal' --exclude='*.db-shm' --exclude='*.db.bak*' \
            --exclude=.pytest_cache -cf - . | tar -C "$SRC.new" --no-same-owner -xf -
    fi
    run chmod -R u=rwX,go=rX "$SRC.new"
    if [ -e "$SRC" ]; then
        run rm -rf "$SRC.old"
        run mv "$SRC" "$SRC.old"
    fi
    run mv "$SRC.new" "$SRC"
    run rm -rf "$SRC.old"
}

python_env() {
    say "The Python environment: $VENV"
    if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' >/dev/null 2>&1; then
        [ "$DRY_RUN" = 1 ] || die "Cisco PDM needs Python 3.11 or later (python3, which cisco-apps installs)"
        warn "Cisco PDM needs Python 3.11 or later: python3 is missing here, or older"
    fi
    [ -x "$VENV/bin/python" ] || run python3 -m venv "$VENV"
    # pip builds in $SRC, a git clone kept from one install to the next: setuptools reuses its build/
    # and never removes a file from it, so a module deleted upstream would stay in the wheel after a
    # git pull. A clean build each time.
    run rm -rf "$SRC/build" "$CISCO_APPS_CLIENT/build"
    # cisco-apps' library first, from its folder: it is on no package index.
    run "$VENV/bin/pip" install --quiet --disable-pip-version-check --upgrade "$CISCO_APPS_CLIENT"
    run "$VENV/bin/pip" install --quiet --disable-pip-version-check --upgrade "$SRC"
    run ln -sfn "$VENV/bin/cisco-pdm" /usr/local/bin/cisco-pdm
    note "the command line: sudo -u cisco-pdm cisco-pdm ... (as the cisco-pdm user)"
}

# ----- 3. the database and the bootstrap file ---------------------------------

state_dir() {
    say "The database folder: $STATE (0700, cisco-pdm)"
    run install -d -m 700 -o cisco-pdm -g cisco-pdm "$STATE"
}

bootstrap_file() {
    say "The bootstrap file: $CONFIG"
    run install -d -m 755 "$ETC"
    if [ -e "$CONFIG" ]; then
        note "already there: kept (never overwritten)"
        if [ -e "$ETC/secrets" ]; then
            note "$ETC/secrets (an older version's secrets folder) is never read: delete it (rm -r $ETC/secrets)"
        fi
        return
    fi
    if [ ! -f "$CODE/config.example.toml" ]; then
        note "would write it from $CODE/config.example.toml (not there yet: the code is cloned first)"
        return
    fi
    {
        printf '# Written by deploy/install.sh on %s for %s.\n' "$(date +%Y-%m-%d)" "$HOST"
        sed "s/svc\.example\.net/$HOST/g" "$CODE/config.example.toml"
    } > "$TMP/config.toml"
    note "the database, the socket, and the config page's address: https://$HOST/pdm"
    note "(every other setting is set on the config page)"
    run install -m 640 -o root -g cisco-pdm "$TMP/config.toml" "$CONFIG"
}

# ----- 4. the shared login (cisco-apps) ------------------------------------------

# put NEW DEST: the file NEW at DEST (0644, root). A DEST that differs is shown, and replaced (kept as
# DEST.bak) unless the admin says no: nobody could log in with an older one. Sets WROTE=1 when it writes DEST.
put() {
    local new=$1 dest=$2
    if [ ! -e "$dest" ]; then
        note "$dest: written"
        run install -m 644 -o root -g root "$new" "$dest"
        PLACED+=("new $dest")
        WROTE=1
    elif cmp -s "$new" "$dest"; then
        note "$dest: unchanged"
    else
        note "$dest differs from Cisco PDM's version:"
        diff -u "$dest" "$new" | sed 's/^/      /' | head -n 80 || true
        if ask "Replace $dest (kept as $dest.bak)?" y; then
            run cp -p "$dest" "$dest.bak"
            run install -m 644 -o root -g root "$new" "$dest"
            PLACED+=("bak $dest")
            WROTE=1
        else
            warn "$dest: kept as it is; Cisco PDM's login may not work with it"
        fi
    fi
}

# Cisco PDM's product file (cisco-apps has Cisco PDM's preset: its name, its address), then
# cisco-apps-update, which opens the login's private socket to Cisco PDM and fetches CUCM's missing images.
shared_login() {
    say "The shared login, https://$HOST/: Cisco PDM's product file $PRODUCT"
    local file=$CODE/deploy/cisco-apps/cisco-pdm.toml
    if [ ! -f "$file" ]; then
        note "would write $PRODUCT (not there yet: the code is cloned first)"
    else
        put "$file" "$PRODUCT"
    fi
    if ! run "$CISCO_APPS"; then
        warn "cisco-apps-update failed (above): nobody may be able to log in to Cisco PDM yet; run $CISCO_APPS once fixed"
    fi
}

# ----- 5. the service -----------------------------------------------------------

service() {
    say "The systemd unit: $UNIT"
    local unit=$CODE/deploy/systemd/cisco-pdm.service
    if [ ! -f "$unit" ]; then
        note "would install $unit (not there yet: the code is cloned first)"
    elif [ -f "$UNIT" ] && cmp -s "$unit" "$UNIT"; then
        note "unchanged"
    else
        if [ -f "$UNIT" ]; then
            note "replaced by Cisco PDM's version; the old one is kept as $UNIT.old"
            note "(local changes belong in a drop-in: systemctl edit cisco-pdm)"
            run cp -p "$UNIT" "$UNIT.old"
        fi
        run install -m 644 "$unit" "$UNIT"
    fi
    run systemctl daemon-reload
    run systemctl enable cisco-pdm
    run systemctl restart cisco-pdm
    if [ "$DRY_RUN" = 1 ]; then
        return
    fi
    # Where it listens, as the kept config.toml says (an existing install may use another socket,
    # or TCP: listen_socket = "").
    local i sock
    sock=$(sed -n 's|^[[:space:]]*listen_socket[[:space:]]*=[[:space:]]*"\([^"]*\)".*|\1|p' "$CONFIG" | head -n 1)
    for i in $(seq 1 30); do
        if [ -n "$sock" ]; then
            [ -S "$sock" ] && break
        else
            systemctl is-active --quiet cisco-pdm && break
        fi
        sleep 0.5
    done
    if { [ -n "$sock" ] && [ ! -S "$sock" ]; } || ! systemctl is-active --quiet cisco-pdm; then
        journalctl -u cisco-pdm -n 30 --no-pager || true
        die "Cisco PDM did not start (above: its last log lines; systemctl status cisco-pdm)"
    fi
    note "running, listening on ${sock:-the TCP address of $CONFIG}"
}

# ----- 6. Apache: Cisco PDM's snippets in cisco-apps' sites ------------------------

# place FILE DEST: deploy/apache/FILE, written for $HOST and $SITE, at DEST (see put).
place() {
    local file=$CODE/deploy/apache/$1 dest=$2 new
    new=$TMP/$(basename "$dest")
    if [ ! -f "$file" ]; then
        note "would write $dest (not there yet: the code is cloned first)"
        WROTE=1
        return
    fi
    # $HOST and $SITE: checked by valid_host and valid_site, safe here. The host is held as a newline
    # (no line has one) while the sites' name is written: the example host holds that name.
    sed -e "s/$EXAMPLE_HOST_RE/\n/g" -e "s/$EXAMPLE_SITE_RE/$SITE/g" -e "s/\n/$HOST/g" "$file" > "$new"
    put "$new" "$dest"
}

# Only Cisco PDM's own pieces: cisco-apps enabled the modules and the sites, and made their folders.
apache() {
    say "Apache: Cisco PDM's snippets in the folders of cisco-apps' sites $SITE (port 80) and $SITE-ssl (port 443)"
    local folder
    for folder in "$APACHE/$SITE.d" "$APACHE/$SITE-ssl.d"; do
        if [ ! -d "$folder" ]; then
            [ "$DRY_RUN" = 1 ] || die "$folder is not there: cisco-apps makes it (its deploy/install.sh)"
            warn "$folder is not there (cisco-apps makes it): without --dry-run, it stops here"
        fi
    done
    if id -nG www-data 2>/dev/null | tr ' ' '\n' | grep -x cisco-pdm >/dev/null; then
        note "www-data is in the cisco-pdm group (it opens Cisco PDM's socket)"
    else
        run usermod -aG cisco-pdm www-data
        APACHE_CHANGED=1
    fi
    WROTE=0
    PLACED=()
    place cisco-pdm.conf "$APACHE/$SITE.d/cisco-pdm.conf"
    place cisco-pdm-ssl.conf "$APACHE/$SITE-ssl.d/cisco-pdm-ssl.conf"
    [ "$WROTE" = 0 ] || APACHE_CHANGED=1
    if [ "$APACHE_CHANGED" = 0 ]; then
        note "nothing changed: apache2 is not restarted"
        return
    fi
    if ! run apache2ctl configtest; then
        # Cisco PDM shares this Apache: never leave it a configuration it refuses.
        [ ${#PLACED[@]} -gt 0 ] ||
            die "Apache refuses its configuration (above; not Cisco PDM's snippets: unchanged): apache2 was not restarted"
        take_back
        run apache2ctl configtest || true
        die "Apache refused Cisco PDM's snippets (above): they were taken back, apache2 was not restarted"
    fi
    run systemctl restart apache2   # a restart, not a reload: www-data's new group
}

# take_back: Apache refused what put wrote. Each file it replaced comes back from its .bak; each
# new one is removed (as Cisco UMB's installer does).
take_back() {
    local entry dest
    for entry in "${PLACED[@]}"; do
        dest=${entry#* }
        if [ "${entry%% *}" = bak ]; then
            run mv -f "$dest.bak" "$dest"
        else
            run rm -f "$dest"
        fi
        note "$dest: taken back"
    done
    PLACED=()
}

# ----- 7. the login answers ----------------------------------------------------------

# As Cisco PDM's own user: cisco-apps opens the private socket a few seconds after cisco-apps-update.
# --login: nothing is asked of CUCM, whose password must not be tried again and again.
check_login() {
    say "The shared login, seen from Cisco PDM"
    local command=("$VENV/bin/cisco-pdm" -c "$CONFIG" check --login) i answer=""
    if [ "$DRY_RUN" = 1 ]; then
        printf '    would run: runuser -u cisco-pdm --'
        printf ' %q' "${command[@]}"
        printf '\n'
        return
    fi
    for i in $(seq 1 10); do
        if answer=$(cd / && runuser -u cisco-pdm -- "${command[@]}" 2>&1); then
            note "it answers"
            case $answer in
                *"not set up yet"*)
                    warn "CUCM is not set up yet on Cisco Apps Administration: until then the phones have no directory" ;;
            esac
            return
        fi
        sleep "$CHECK_PAUSE"
    done
    printf '%s\n' "$answer" | sed 's/^/    /'
    warn "the shared login does not answer Cisco PDM (above): systemctl status cisco-apps"
}

main() {
    check_system
    cisco_apps
    cucm_set_up
    find_code
    find_host
    system_user
    copy_code
    CODE=$SRC
    [ "$DRY_RUN" = 1 ] && [ "$FROM" = copy ] && CODE=$CHECKOUT   # not copied: read from the checkout
    python_env
    state_dir
    bootstrap_file
    shared_login   # before the service: it then has CUCM's settings as it starts, and the phones wait less
    service
    apache
    check_login
    say "Done"
    note "Log in at https://$HOST/ and choose Cisco Phone Directories Manager in Navigation. The first time, once"
    note "CUCM is set on Cisco Apps Administration: Start Processing on System > Directory Sync Jobs writes the line"
    note "directories' IP Phone Services (README \"Directory sync\"). Then: sudo -u cisco-pdm cisco-pdm check."
}

main
