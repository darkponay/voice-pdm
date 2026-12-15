# Cisco PDM

Cisco PDM (Cisco Phone Directories Manager): line and additional XML directories for Cisco IP phones on CUCM.

Each phone's Contacts/Directories button lists its directories: one directory
per number of its lines, filled from the contact sources an admin gives it (CSV
files, entries typed on the config page, CUCM lines and users, Stalwart
address books), and additional directories (suppliers, emergency numbers, a
person's own Stalwart address book...), each a CUCM IP Phone Service of its
own that CUCM puts on the phones it chooses. Cisco PDM's admins, the CUCM accounts that CUCM's
access control groups make admins, manage every directory on a config page,
logging in with their CUCM account. Later, CUCM will also ask the service for
the caller's name on incoming and outgoing calls.

> Status: done: the CUCM layer, the phone directories, the config page
> (admin-only, with every setting and a setup wizard), additional directories
> (each its own CUCM service, published from the config page, opened only where
> CUCM subscribes it), sources typed in or computed from CUCM's lines and users,
> Stalwart address books as sources, and one CUCM IP Phone Service per line
> directory (see "Directory sync": written by a job an admin starts on the config
> page, or from the command line). The directory sync has been tried on a real
> CUCM, and Stalwart address books on a real Stalwart server. The installer
> (`deploy/install.sh`) has not been tried on a real server yet.

## How it decides what a phone shows

- The phone's Contacts/Directories button shows CUCM's own list of the
  phone's Directories services (see "Phone services"): each directory is a
  CUCM IP Phone Service of its own, listed by name.
- Each number of a line gets a CUCM IP Phone Service of its own, named after
  its line directory, and the desk phones that have the line are subscribed to
  it: the phone lists that directory by name among its Directories. Cisco PDM
  writes these services and subscriptions itself (see "Directory sync"). The
  directory opens on a phone that uses the line now (during an Extension
  Mobility login, the profile's lines), with contacts or not: one without
  contacts, or emptied while a phone showed it, opens empty ("Ce répertoire
  est vide." on a French phone; see "Phone languages") rather than refused.
- A line's number is its External Phone Number Mask applied to the DN
  (DN `7115` with mask `+33199002627` gives `+33199002627`).
- Each additional directory is a CUCM IP Phone Service of its own (its page on the
  config page gives the URL and the steps, as does `cisco-pdm additional url KEY`):
  CUCM decides which phones list it, by subscription or Enterprise
  Subscription, and Cisco PDM opens it only on those phones (the subscription
  check, below).
- A request is accepted only from the IP its phone is registered with in CUCM,
  and only if no other registered phone uses that IP (requests through
  Expressway/MRA are refused). Only desk phones (`SEP…`) may use the phone
  screens; Jabber devices are refused.
- A phone's screens are in the language of its User Locale in CUCM (see
  "Phone languages").

## Install on Debian 13 (behind Apache)

Cisco PDM runs on a host set up by cisco-apps, the foundation of the host's Cisco
applications: it installs every system package they need (Apache and its
modules, Python, `git`, `sudo`...), the host's two sites and CUCM's images, and
makes the host's root page, `https://<host>/`, which lists the installed
applications ("Installed Applications", as CUCM's own root page). Install
cisco-apps first (https://github.com/darkponay/cisco-apps, its README.md, "Install
on Debian 13"), at level 3 or later (cisco-apps 0.3.0): Cisco PDM's installer
stops before any change if it is missing or older, and never installs a system
package itself (`git`, to clone Cisco PDM, comes with cisco-apps).

Create Cisco PDM's CUCM account too (see "CUCM setup" below): the setup wizard
tests it. Then, as root (`su -` or `sudo -i` first if you log in with another
account), clone Cisco PDM's public repository and run its installer:

```bash
git clone https://github.com/darkponay/cisco-pdm.git /opt/cisco-pdm/src
bash /opt/cisco-pdm/src/deploy/install.sh --dry-run   # what it would do; nothing is changed
bash /opt/cisco-pdm/src/deploy/install.sh
```

The installer checks cisco-apps, then asks for the service's host name (default:
cisco-apps' host, `cisco-apps-update --host`; or `--host svc.example.net`). The
name is checked before anything is changed, in lower case; on an existing install
it is the one of its bootstrap file (`web.admin_base_url`), and another `--host`
is refused. Then:

1. creates the system user `cisco-pdm`;
2. uses its clone, `/opt/cisco-pdm/src`, as it is (run from another copy of the
   repository, `bash path/to/cisco-pdm/deploy/install.sh`, it copies that copy
   there instead, owned by root), installs it in `/opt/cisco-pdm/venv`, and
   links `/usr/local/bin/cisco-pdm`;
3. creates `/var/lib/cisco-pdm` (mode 700, owned by `cisco-pdm`), the database's
   folder;
4. writes `/etc/cisco-pdm/config.toml`, the bootstrap file (see "Configuration
   and secrets"), for that host name. One that is already there is never
   overwritten;
5. installs the systemd unit `cisco-pdm.service`, enables it and (re)starts it;
6. adds Cisco PDM's two Apache snippets to cisco-apps' sites (see "Service,
   Apache and checks"), written for that host name: `cisco-pdm.conf` to the
   port-80 site's folder (the phones) and `cisco-pdm-ssl.conf` to the HTTPS
   site's (the config page), `/etc/apache2/svc.d/` and `/etc/apache2/svc-ssl.d/`
   for `svc.example.net` (`cisco-apps-update --site` names them), and puts
   `www-data` in the `cisco-pdm` group. A snippet already there that differs
   from Cisco PDM's is shown, and replaced (kept as `.bak`) only if you say so.
   Apache is restarted (after `apache2ctl configtest`) only if a snippet or
   `www-data`'s groups changed; if Apache refuses Cisco PDM's snippets, they are
   taken back, the replaced ones from their `.bak`, and Apache is not restarted.
   Its modules, sites and certificate are cisco-apps';
7. writes Cisco PDM's product file, `/etc/cisco-apps.d/cisco-pdm.toml`, and runs
   `cisco-apps-update`: the host's root page lists Cisco Phone Directories
   Manager (and CUCM's images still missing are fetched);
8. prints a one-time setup code and the address of the setup wizard.

No secret file at any point: CUCM's password and every other setting are set on
the config page. To update Cisco PDM, see "Upgrade an existing install". The
installer has not been tried on a real server yet: read its `--dry-run` first.

### First setup: the setup wizard

Until CUCM is set up (its address, Cisco PDM's account and its password) and
Cisco PDM's address for phones is set, the service runs in setup mode: no CUCM read, `/health` says `"ready": false` and
`"setup_mode": true`, and every page of the config page leads to its setup
wizard, `https://svc.example.net/pdm/setup`. Open it at exactly
that address (the one the installer prints): its name must resolve from your
browser; opened by IP address or by another name, its forms are refused. Type
the setup code there ("Code"), then:

1. "CUCM": the publisher, Cisco PDM's AXL account and its password, the AXL
   version and the CA certificate of CUCM's Tomcat (pasted as PEM, or "Use the Certificate Presented by CUCM" once its SHA-256 fingerprint is compared
   with CUCM's OS Administration page), tested live: a value that cannot work is
   not kept;
2. "Administrators": CUCM access control groups and accounts, read live, with
   the accounts that will be able to log in (refused if nobody);
3. "Phones": Cisco PDM's address for phones (`web.phone_base_url`), region,
   language, dial format, outside prefix, the subscription check...;
4. "Finish" saves everything at once (nothing is saved before), uses up the
   code and restarts the service in normal mode: CUCM's admins then log in as
   usual.

Then run `cisco-pdm check`. The line directories reach the phones once an
admin starts the directory sync job on "System > Directory Sync Jobs" (see
"Directory sync"): it writes each line number's CUCM IP Phone Service and the
phones' subscriptions to it.

A setup code works for an hour (`--minutes`), until the setup is done; only the
last one printed works. Wrong codes are limited per client address (they never
end the code, so nobody can end your wizard by typing wrong ones). A new one, as the
`cisco-pdm` user: `sudo -u cisco-pdm cisco-pdm setup-code`. A code also opens the
wizard on a service that is set up, starting from the current settings: the way
back in when nobody can log in any more (e.g. CUCM's password was changed). The
code is printed once, kept only as a digest and never logged. The command says
on its own standard error that a code was issued, and by whom; the service's log
(`journalctl -u cisco-pdm`) records each opening of the wizard with a code, and
the address it came from.

### Upgrade an existing install

cisco-apps first: this version of Cisco PDM needs its level 3 (cisco-apps 0.3.0 or
later, which installs the system packages, `git` included, that Cisco PDM's
installer no longer installs). Upgrade cisco-apps first whenever Cisco PDM needs
a higher level of it (its README.md, "Upgrade"), or install it if this host does
not have it yet (its README.md, "Install on Debian 13"; it takes over the host's
two Apache sites of an earlier Cisco PDM, see below). Then, as root:

```bash
git -C /opt/cisco-pdm/src pull --ff-only
bash /opt/cisco-pdm/src/deploy/install.sh --dry-run   # what it would do; nothing is changed
bash /opt/cisco-pdm/src/deploy/install.sh
```

An earlier install whose `/opt/cisco-pdm/src` is a copy, not a clone (it has no
`.git` folder): move it aside and clone, then run the installer as above:

```bash
mv /opt/cisco-pdm/src /opt/cisco-pdm/src.copy   # delete it once the new install runs
git clone https://github.com/darkponay/cisco-pdm.git /opt/cisco-pdm/src
```

What it does with what it finds:
- the host's name is the one of `web.admin_base_url` in `/etc/cisco-pdm/config.toml`
  (another `--host` is refused: edit `web.admin_base_url` first to move Cisco PDM);
- `/etc/cisco-pdm/config.toml` is left as it is (a setting of the config page
  still in it is ignored: `cisco-pdm check` and `cisco-pdm settings` name it);
- the systemd unit is replaced by Cisco PDM's; the one it replaces is kept as
  `/etc/systemd/system/cisco-pdm.service.old`. Local changes go in a drop-in:
  `systemctl edit cisco-pdm`;
- an Apache snippet that differs from Cisco PDM's is shown, and replaced (kept
  as `.bak`) only if you say so; without a terminal, it is kept as it is. This
  version's two snippets differ: say yes, unless you changed them yourself. Each
  now drops a client's `X-Cisco-Pdm-Https` header itself, first
  (`RequestHeader unset X-Cisco-Pdm-Https early`), and `cisco-pdm-ssl.conf`
  serves CUCM's images from cisco-apps' folder (`Alias /pdm/static/cucm/`):
  Cisco PDM no longer reads them from CUCM. Its cookie rule also covers the setup
  wizard's cookie;
- the host's sites, `sites-available/svc.conf` and `svc-ssl.conf` for
  `svc.example.net`, which an earlier Cisco PDM placed, are now cisco-apps':
  its installer shows how they differ from its own, and replaces them if you say
  so. Cisco PDM's installer no longer enables Apache modules or sites, nor
  checks the certificate;
- it writes Cisco PDM's product file and runs `cisco-apps-update`: the host's
  root page lists Cisco PDM;
- cisco-pdm is restarted; apache2 only if a snippet or `www-data`'s groups
  changed;
- it links `/usr/local/bin/cisco-pdm`, which `sudo -u cisco-pdm cisco-pdm ...`
  needs (by hand: `ln -s /opt/cisco-pdm/venv/bin/cisco-pdm /usr/local/bin/cisco-pdm`);
- no setup code once CUCM is set up: `sudo -u cisco-pdm cisco-pdm setup-code`
  prints one.

This version reads only the bootstrap settings from `config.toml`
(`database.path`, `web.listen_socket`, `web.listen_host`, `web.listen_port`,
`web.trusted_proxies`, `web.admin_base_url`). Every other setting comes from the
config page only (the database), else it has its default; CUCM's password too
(no secret file, environment variable or systemd credential is read any more),
and CUCM's certificate (pasted as PEM: `cucm.ca_file` is no longer read). A page
setting, `general.secrets_dir`, `cucm.ca_file` or `web.login_domain` still in `config.toml` does not
stop the service: it is ignored, and `cisco-pdm check`, `cisco-pdm settings` and
the log name it. Remove it from the file:

- a page setting: set it on the config page first if it is not set there yet;
- `general.secrets_dir`: also delete that folder, and an older version's
  `/etc/cisco-pdm/secrets` (never read; the installer names it), once CUCM's
  password is saved on System > CUCM Settings;
- `cucm.ca_file`: paste the certificate's PEM into "CUCM Certificate" on System >
  CUCM Settings. Until then, CUCM connections and config-page logins fail unless
  a system authority signed CUCM's certificate: paste it in the setup wizard
  (`sudo -u cisco-pdm cisco-pdm setup-code`, step "CUCM").

This version has no Login Domain (`web.login_domain`, on System > Configuration
Site Access): admins whose CUCM user ID has a domain (`name@example.net`) now
type it in full on the login page, as on Cisco Unified CM Administration. The
upgrade deletes the setting from the database; in `config.toml` it is ignored
and named: remove it.

If CUCM is set up but Cisco PDM's address for phones (`web.phone_base_url`) is
set nowhere, the service starts in setup mode: the setup wizard's "Phones" step
sets it.

This version's phone screens follow each phone's User Locale in CUCM (see
"Phone languages"): `phones.language` is now only the Default Screen Language,
for the phones whose User Locale is in another language, and its default is
now `"en"`. An install that relied on the old implicit `"fr"` (no
`phones.language` set on the config page) now shows English
only on those phones, and before CUCM is read; set "Default Screen Language" on "System > Phone Settings" if French suits them
better. `cisco-pdm phone SEP…` says which language a phone gets, and why.

The config pages, their online help and the command line are in English only:
their French, German and Spanish translations are gone (the phones' screens keep
their four languages). A source the command line adds without `--name` is now
named "Manual Entries", "CUCM Lines" or "CUCM Users", as on the config page; the
notes the jobs stored on sources before read as their English sentence.

The config page's address (`https://svc.example.net/pdm/`) opens its login
page (About once logged in). The copy of CUCM's root page ("Installed
Applications") is now the host's, `https://svc.example.net/`, made by cisco-apps
(see "Config page (HTTPS)"). The list of line directories is "Directory > Line
Directory", `https://svc.example.net/pdm/n/`.

This version brings the directory sync (see "Directory sync"): one CUCM IP Phone
Service per number of a line, written to CUCM by Cisco PDM. The upgrade leaves
its job stopped: nothing is written to CUCM until an admin clicks Start
Processing (or Activate Selected, for one pass) on "System > Directory Sync Jobs", or
runs `cisco-pdm directory-sync apply` with its digest. Its settings, "Directory Sync Writes per Phone (24 Hours)" and "Devices
Left Out of Directory Sync", are on "System > Phone Settings". A directory's name
is now always saved without control characters (a tab inside it is removed). In
a name an older version saved, a tab or a line break goes to CUCM as a space;
any other control character is never sent (see "Directory sync"): save such a
name again.

This version no longer has the phone menu (the Service URL ending in
`/menu?name=#DEVICENAME#`, and its combined form for the 7925G's Application
button): the phones' Contacts/Directories button shows CUCM's own list, where
each directory is a CUCM IP Phone Service of its own, and the line directories'
services are written by the directory sync job (see "Directory sync"). Delete
that IP Phone Service in CUCM before or right after upgrading (its
subscriptions go with it), and clear a 7925G's "Application URL" (Product
Specific Configuration) that points to it: Cisco PDM now answers "404 Not
Found" to a phone that still opens it. The directory sync does not write device
profiles (Extension Mobility), nor phones with service parameter rows or a
Service URL button: they are held (see "Directory sync"; `cisco-pdm
directory-sync plan` lists them). Subscribe them by hand to their lines'
services, or they lose their line directories with the old service.

### Uninstall

As root, Cisco PDM's own pieces only, in this order: the service; its snippets
and its product file, then Apache and the host's root page without them; then its
files and its user:

```bash
systemctl disable --now cisco-pdm                # stopped, and no longer started at boot
site=$(cisco-apps-update --site)                 # svc for svc.example.net: the sites' folders
rm -f /etc/apache2/$site.d/cisco-pdm.conf /etc/apache2/$site.d/cisco-pdm.conf.bak
rm -f /etc/apache2/$site-ssl.d/cisco-pdm-ssl.conf /etc/apache2/$site-ssl.d/cisco-pdm-ssl.conf.bak
rm -f /etc/cisco-apps.d/cisco-pdm.toml /etc/cisco-apps.d/cisco-pdm.toml.bak
gpasswd -d www-data cisco-pdm                    # Apache no longer opens Cisco PDM's socket
apache2ctl configtest && systemctl restart apache2
cisco-apps-update                                # the host's root page no longer lists Cisco PDM
cp -a /var/lib/cisco-pdm /root/cisco-pdm.saved   # only if the database may be needed again
chown -R root:root /root/cisco-pdm.saved          # (its user's number may be given to another user)
rm -f /etc/systemd/system/cisco-pdm.service /etc/systemd/system/cisco-pdm.service.old
rm -rf /etc/systemd/system/cisco-pdm.service.d   # a drop-in (systemctl edit cisco-pdm), if any
systemctl daemon-reload
rm -f /usr/local/bin/cisco-pdm
rm -rf /opt/cisco-pdm /etc/cisco-pdm /var/lib/cisco-pdm
userdel cisco-pdm                                # and its group, cisco-pdm (www-data left it above)
```

The database goes with `/var/lib/cisco-pdm`: copy it first, as above, if it may
be needed again. It holds the passwords set on the config page, so keep the copy
as private (`/root` is readable by root only). If `database.path` (in
`/etc/cisco-pdm/config.toml`) names another folder, copy or delete that database
by hand.

Nothing shared is touched: cisco-apps' sites and their folders, the other
applications' snippets, `/var/www/cisco-apps` and the Debian packages stay (they
are cisco-apps' and the other applications'). In CUCM, the IP Phone Services
Cisco PDM wrote (the line directories' and the additional directories') stay, with
the phones' subscriptions to them, and so do Cisco PDM's API account and its
access control group, `Cisco PDM API` (see "CUCM setup"): delete them there if nothing uses them any more (Device > Device
Settings > Phone Services; CUCM restarts the phones subscribed to a service it
deletes).

### Service, Apache and checks

```bash
journalctl -u cisco-pdm -f        # "setup mode: CUCM is not set up yet" until the setup wizard is done;
                                  # then wait for "directory index loaded" and no errors
```

Every refused login counts toward the account's lockout, so Cisco PDM is careful
with them. If CUCM refuses Cisco PDM's own password, Cisco PDM pauses its CUCM
reads (`/health` lists them as "paused", `"ready": false`, and the config page
says when the next try is), then sends one request again every 35 minutes,
longer than CUCM's 30-minute lockout. So it recovers by itself once a lock ends
(e.g. after the API account's password was mistyped 5 times on ccmadmin). A
changed password does not: save the new one on the config page ("System > CUCM Settings"; it is tested before it is saved), then "Restart Cisco PDM to Apply".

After fixing an account in CUCM, run `cisco-pdm check` (the alias below).

Certificates: if the CUCM Tomcat certificate is not signed by a public CA, paste
its CA (or the self-signed certificate) as PEM on "System > CUCM Settings"
(or in the setup wizard).

The service listens on the Unix socket `/run/cisco-pdm/http.sock`
(`web.listen_socket`). Only members of the `cisco-pdm` group can reach it, so no
other program on this shared host can talk to it directly or pretend to be
Apache.

Apache: the host's two sites are cisco-apps', named after the host's first
label (`cisco-apps-update --site`): `svc` (port 80) and `svc-ssl` (port 443) for
`svc.example.net`. Each includes the snippets of its folder,
`/etc/apache2/svc.d/` and `/etc/apache2/svc-ssl.d/`, and Cisco PDM adds one to
each, from `deploy/apache/`. The installer does this, with the snippets written
for its host name: in them, it replaces the example host `svc.example.net` with
the host name, and the sites' name `svc` with cisco-apps'. By hand, with the same
replacements (here for `svc.example.net`):

```bash
usermod -aG cisco-pdm www-data                 # lets Apache open the socket
cp /opt/cisco-pdm/src/deploy/apache/cisco-pdm.conf /etc/apache2/svc.d/
cp /opt/cisco-pdm/src/deploy/apache/cisco-pdm-ssl.conf /etc/apache2/svc-ssl.d/
apache2ctl configtest && systemctl restart apache2
```

- `cisco-pdm.conf` (port 80): the phones' screens, `/pdm/phone/`, logged without
  their query string; any other `/pdm/` address is sent to HTTPS;
- `cisco-pdm-ssl.conf` (port 443): the config page, `/pdm/`, and CUCM's images at
  `/pdm/static/cucm/`, which Apache serves from cisco-apps' folder,
  `/var/www/cisco-apps/cucm/` (see "Config page (HTTPS)").

Each first drops the `X-Cisco-Pdm-Https` header a client may send: only the
HTTPS snippet sets it, for Cisco PDM. Which site answers for which name
(another site, Debian's `000-default`; `apache2ctl -S` shows it) and the HTTPS
certificate are cisco-apps' matters (its README.md).
Phone paths stay on plain HTTP and are never redirected to HTTPS: phones cannot
follow redirects. PHP applications on this host should not run as `www-data`
(use php-fpm pools with their own users), since `www-data` can open the socket.

Check, on the server:

```bash
curl --unix-socket /run/cisco-pdm/http.sock http://localhost/health
curl -H 'Host: svc.example.net' 'http://127.0.0.1/pdm/phone/dir?name=SEP000000000000&d=33140000101'
```

The second command must answer an XML "Accès refusé" page (127.0.0.1 is not a
phone; the page is in the language of CUCM's Default User Locale: "Access
denied" in English). An Apache error page means the request did not reach Cisco PDM. `web.phone_base_url` must be the start of the
Service URL set in CUCM (`http://svc.example.net/pdm`), and
phones must resolve that name.

Run the command line as the `cisco-pdm` user, so that the database files keep
the right owner (as root, Cisco PDM refuses to open a database that belongs to
another user):

```bash
alias cisco-pdm='sudo -u cisco-pdm /opt/cisco-pdm/venv/bin/cisco-pdm -c /etc/cisco-pdm/config.toml'
cisco-pdm check
```

(`sudo -u cisco-pdm cisco-pdm check` works too: the installer links
`/usr/local/bin/cisco-pdm`, and `/etc/cisco-pdm/config.toml` is the default.)

### Config page (HTTPS)

The config page's address, `web.admin_base_url`
(`https://svc.example.net/pdm/`), opens its login page, or About once logged in.
The host's own address, `https://svc.example.net/`, is cisco-apps' root page, a
copy of CUCM's own `https://<publisher>/`: "Installed Applications", with
"Cisco Phone Directories Manager" (the config page: its login page, or About once
logged in), and Cisco PDM's notice in its Notice box (cisco-apps' preset for
Cisco PDM; the installer writes Cisco PDM's product file).

Only Cisco PDM's admins use the config page, and every admin manages every
directory: each line's directory (its name on the phone, its sources, a contact
preview), the additional directories (Find and List, "Add New", the same
configuration page with "Delete" for the whole directory), and the read-only
"System > Administrators" page. Ordinary users never log in.

A directory's page is laid out as CUCM's Phone Configuration: on the left,
"Association" lists the directory's own parts, its sources ("Source [1] -
Clients"), as a phone's lines, and ends with "Add a New Source" (CUCM's
"Add a new DN"); on the right, the directory's own settings (its name on the
phone), its state and the merged contacts. Each source has its own page, as a
line has Directory Number Configuration: its name, what fills it, its contacts,
and "Delete". The other directories are reached from Find and List or the
menus, as in CUCM.

Entries are listed as the phones show them, in the same order: the name, cut
to 32 characters as the phone cuts it, followed by its type in the page's
language ("mob", "home", "work" in English; each phone names it in its own
language) only when one person has several numbers in the directory, which is
all the type is for; and the number as the phone dials it (`+3228889342`, or
`0…` with `phones.dial_format = "prefix"`). Sources are merged in their order
("Association", changed with "Move Up" / "Move Down" on a source's page):
a number an earlier source gives is dropped from the later ones, so the first
source that has a number names it (a "Manual Entries" with `Accueil;7000`
placed first renames 7000); within one source, entries stay as they are. The
page lists the sources that have each number, and a source's page says when
another source, placed before, names one of its numbers. A directory's
entries are sorted "By name" (the default) or "By number" ("Entry Sorting": short numbers first, in numeric order, which suits a directory of
extensions); the phone's search works either way. Numbers are never reformatted for display, on the pages,
in the commands or as the title of a directory that has no name on the phone.

"Add a New Source" asks for the type first, then "Next", as CUCM's "Add
a New Phone":
- "CSV File": a file (see "CSV files" below); its page replaces the
  contacts with another file.
- "Manual Entries": the entries typed in a text box, one per line,
  `Name;Number` or `Name;Number;type` (mobile, home or work), for example
  `SAMU;15`, `Accueil;7000`, `Dupont Jean;06 12 34 56 78;mobile`; columns
  pasted from a spreadsheet (tab-separated) work too. Blank lines and lines
  starting with `#` are ignored; numbers follow the CSV rules. A line
  that cannot be used is not skipped: nothing is saved, and the page lists each
  line to correct with its number, keeping the text as typed. At most 2,000
  lines. The source's page shows the text again to edit it; if another admin
  saved it (or renamed it) meanwhile, the save is refused (your text is kept,
  their entries are listed below it) until you save again knowingly.
- "CUCM Lines": computed by Cisco PDM from CUCM and kept up to date (every
  10 minutes, or "Read CUCM Again" on its page, at most once a minute): one entry
  per directory number (DN) of the chosen partitions (`<Aucune>`: DNs in no
  partition; the form shows how many DNs each has). DNs on no phone or device profile are
  left out unless "Include the numbers that are on no device" is
  ticked; patterns such as `71XX` are always left out. "Dialed Number": the
  DN (phones must reach these partitions through their CSS) or the external
  number (the line's External Phone Number Mask applied; a line without a mask
  dials its DN, and the preview says so). "Name Template": 1 to 5 lines, the
  first whose fields all have a value names the entry (default
  `{alerting|display|label}` then `{dn}`); `{a|b}` takes the first that
  exists, `:upper`, `:initial`, `:ascii` change it; the page lists the fields
  with an example from CUCM (`{lastname}`, `{firstname}`... are the owner of
  the line's device). A line shared by several devices takes its fields from
  one of them: a desk phone first, then another phone (Jabber), a device
  profile, then the rest (CTI ports...), line 1 first. "Corrections":
  `Number;Name` renames, `Number;-` hides, the number being the DN or the number
  as the preview shows it; corrections that match no entry are listed.
  "Preview" shows the entries exactly as the phones will list them (merged with
  the directory's other sources), without saving anything. If CUCM cannot be
  read, a chosen partition disappears or the source would give no entry at all,
  its entries are kept and its page says why ("in error"); to empty a source
  on purpose, delete it.
- "CUCM Users": computed and kept up to date the same way, from CUCM's
  end users (CUCM's copy of LDAP: no LDAP account is needed): the active users
  of the ticked LDAP directories (or "All LDAP directories", also those
  added later) and, if ticked, the local users. Each gives one entry per ticked
  number: "Telephone Number" (the user's telephoneNumber), "Mobile Number", "Home Number"
  (personal: unticked by default; ticked, the page warns that they are readable
  on every phone that can open the directory, and the log says who switched
  them on) and "Lines": the lines of the devices whose Owner User ID is the
  user and their Primary Extension, in the ticked partitions, dialed as their DN
  or external number. A number from LDAP that is one of the user's lines is
  given once, as the line; numbers that cannot be used and users with no number
  are left out and counted in the preview. One person's entries share their
  name (default `{lastname} {firstname}`, then `{displayname}`, then the user
  ID); the phone adds their type in its language when they have several
  (« (pro) », « (mob) », « (dom) » on a French phone).

"Find and List Directories" ("Directory > Line Directory",
`https://svc.example.net/pdm/n/`) lists one directory per +E.164 number of
a line in CUCM, 50 per page, with its lines (DN / partition), the phones that
carry it, their users, its sources and contacts. As in CUCM's Find, the search
row looks in one field (number, in international or national digits, DN,
partition, name, user, or phone name and description). A line here is any
line CUCM has: on a phone now, a phone's own line while an Extension Mobility
login hides it, or a device profile's line (logged in or not). A directory
whose number no line carries any more stays, shown as "No Line", until an
admin deletes it ("Delete" on its page, after a confirmation); a directory a
line still carries cannot be deleted, only emptied of its sources. If the
device profiles' lines cannot be read, nothing can be deleted ("To Check").

Who is an admin is CUCM's decision. Cisco PDM reads from CUCM, every
`web.admin_refresh_seconds` (60, at most 300) and with its own AXL account, the
members of the access control groups in `web.admin_groups` ("Standard CCM
Super Users" by default), application users and active end users, plus the
accounts listed in `web.admin_users` (all three on "System > Configuration Site Access"). It keeps no list of its own: someone
removed from the group in CUCM loses access at their next click after the next
read. If the list cannot be read for 15 minutes, nobody is let in (and open
sessions get "The rights cannot be checked" until CUCM answers).
`cisco-pdm admins` shows the list, how each password will be checked, and
warns about a group CUCM does not have.

Admins log in with the account they use on Cisco Unified CM Administration.
Cisco PDM never checks a password itself, and sends it to CUCM only for an
account in the admin list, exactly once:
- an application user (e.g. `axladmin`): one AXL `getCCMVersion` request made
  with that account; CUCM answers only if the password is right and the
  account has an AXL role, which "Standard CCM Super Users" has;
- an end user (synced from LDAP): User Data Services, the same check as a
  Jabber login; CUCM checks the password against AD, and the account needs
  the role "Standard CCM End Users".

Every admin types the full CUCM user ID, as on Cisco Unified CM
Administration: no domain is added to a name typed without `@`.

A wrong password, an account that is not an admin and a missing role get the
same answer, never sooner than 1.5 seconds, so the page does not tell who is an
admin. Passwords are never stored or logged. `cisco-pdm admins test USERID`
runs the same check from the command line. Sessions end after 30 minutes idle,
8 hours at most, or when the service restarts. As in CUCM, a box warns 5 minutes
before the idle end ("Your Session is about to expire."); unlike CUCM's, its
"Continue" really extends the session. It is the pages' only script
(`/ui/static/idle.js`, allowed by its exact address in the Content-Security-Policy);
the login page then says the session has expired.

Failed logins are counted per account and per client address, as CUCM (Default
Credential Policy: 5 failures within 30 minutes lock the account) and AD count
them: after 3 failures for an account (10 for one address), Cisco PDM stops
trying it until 30 minutes have passed without a failure, so it alone cannot
lock an account. For Cisco PDM's own CUCM account (`cucm.api_user`, here
`axladmin`, which is also an admin), the limit is 2. If CUCM ever refuses
Cisco PDM's own password (the account locked by mistyped passwords elsewhere),
Cisco PDM pauses its CUCM reads, says on every page when it will try again, and
tries one request every 35 minutes, longer than CUCM's lockout, so it recovers
by itself once the lock ends (a changed password must be saved on "System > CUCM Settings", see above). While it cannot read CUCM for more than 15 minutes,
nobody can log in. The failures CUCM saw (an admin account whose password was
sent) are also kept in the database, so restarting Cisco PDM does not give any
account more tries (the count per address starts again); a name only typed is never stored (it may be a password
typed in the wrong field), and a successful login ends the count.

Every import is logged with the numbers it added and removed (additional
directories), and premium-rate numbers (e.g. 089x) are pointed out: many phones
may dial what an additional directory holds. Blocking such numbers in the phones'
calling search space is the real protection.

The pages look and work like CUCM's own administration pages: header with the
"Navigation" menu (which also leads to Cisco Unified CM Administration), menu
bar, title bar with "Related Links", toolbar, Status box, Find and List with its
search row, and a configuration page laid out like Phone Configuration
("Association", then the directory's settings). As in CUCM, the top of the page
stays and only the content below the toolbar scrolls. The menus are CUCM's:
System (Administrators, Stalwart Servers, the three settings pages and Directory
Sync Jobs, see "Directory sync"), Directory
(Line and Additional Directory, each opening its Find and List, where "Add New" is;
and Stalwart Address Book, an information page) and Help (Contents, This Page, About). A login
lands on About (`/ui/about`), laid out as CUCM's home page (its band with the
masthead picture, the stripes, then the previous login and the notice):
Cisco PDM's version, what it is installed on, how long ago it last read CUCM
(and Stalwart), the admin's previous login (when and from which address), and
a link to the help. The pages, their online help and the command line are in
English only, whatever the browser's language, with nothing to choose: only the
phones' screens come in other languages (see "Phone languages"). The online help
(`/ui/help/`) opens in a window of its own; "This Page" opens the current page's
topic (`web/templates/help/`). The Cisco images of that
look (logo, gradients, icons, favicon) are not part of Cisco PDM: cisco-apps
fetches them from the publisher's public files (no login) into
`/var/www/cisco-apps/cucm/`, and Apache serves them at
`https://svc.example.net/pdm/static/cucm/` (`deploy/apache/cisco-pdm-ssl.conf`);
Cisco PDM neither reads nor serves them. `src/ciscopdm/web/theme.py` lists the
ones the pages use, all of them provided by cisco-apps' level 1. Any may be
missing (no publisher set in cisco-apps, CUCM out of reach): the pages then
show the same colours without them. `cisco-apps-update` fetches the missing
ones (Cisco PDM's installer runs it), `cisco-apps-update --images` all of them
again (e.g. after a CUCM upgrade).
Times on the pages are shown in `web.timezone` (e.g. `"Europe/Paris"`; empty =
the server's time zone, often UTC on a container; set on "System > Configuration Site Access").

The HTTPS site is cisco-apps' `svc-ssl`, with Debian's self-signed certificate
until a real one; Cisco PDM's part of it is its snippet, `cisco-pdm-ssl.conf`
(see "Service, Apache and checks"). The site's other applications share its host
name: Cisco PDM's session cookies are kept from their paths (the snippet's
cookie rule).

`web.admin_base_url`, the config page's address, is in the bootstrap file (the
installer writes it). `cisco-pdm check` also tests UDS. On plain HTTP, `/pdm/` (but not the
phone paths) redirects to HTTPS. The self-signed certificate makes browsers
warn: replace it with one signed by a CA the users' browsers trust (cisco-apps'
README.md).

## CUCM setup

### API user (AXL and RisPort70)

1. **User Management > User Settings > Access Control Group > Add New**: name
   `Cisco PDM API`, then **Assign Role to Group**:
   `Standard AXL API Users`, `Standard AXL Read Only API Access`,
   `Standard CCM Admin Users`, `Standard SERVICEABILITY Read Only`.
2. **User Management > Application User > Add New**: user ID `cisco-pdm-api`,
   a strong password, member of `Cisco PDM API`.
3. **Cisco Unified Serviceability > Tools > Service Activation**: **Cisco AXL
   Web Service** active on the publisher; **SOAP - Real-Time Service APIs**
   running.

If `cisco-pdm check` reports that the SQL query is refused, replace
`Standard AXL Read Only API Access` with `Standard AXL API Access`.

Cisco PDM writes to CUCM in two places, so it needs `Standard AXL API Access`
(read/write); with the read-only role, CUCM refuses the writes:
- publishing additional directories from the config page ("Publish to CUCM"):
  the additional directory's own IP Phone Service, created, updated or deleted
  by an admin's click, after a confirmation, and logged (the page says when CUCM
  refuses);
- the directory sync (see "Directory sync"): each line number's own IP Phone
  Service, and the phones' subscriptions to it (`updatePhone`, which restarts the
  phone), written by the directory sync job once an admin has started its
  processing on "System > Directory Sync Jobs", or by `cisco-pdm directory-sync apply`
  and `restore`.
  Each write is logged.

Members of `Standard CCM Super Users` already have the role.

### Phone services

**What the Contacts/Directories button shows** is CUCM's list of the phone's
Directories services: its lines' directory services (see "Directory sync") and
the additional directories' services it is subscribed to, listed together by
name. On an 8845 with a single Directories service, Contacts opens it directly;
with several, the phone lists them first. On 7900 phones, the Directories list
also starts with the call history (Missed, Received, Placed Calls, which must
stay enabled). Keep CUCM's own `Corporate Directory` and `Personal Directory`
services disabled unless you want them in that list. During an Extension
Mobility login, the phone lists the device profile's services. The directory
sync job does not write device profiles (it holds them and lists them in Held
Items), so subscribe each profile to its lines' services in CUCM (Device >
Device Settings > Device Profile, then Subscribe/Unsubscribe Services).

**An additional directory's service**: "Publish to CUCM" on its page creates it:
an XML service of type Directories, named as the phones should list it, with
the directory's Service URL
(`http://svc.example.net/pdm/phone/dir?d=k7m2q9x4tz3b&name=#DEVICENAME#`),
and Enterprise Subscription if "On All Phones" is ticked (CUCM
allows that choice only when the service is created). "Update in CUCM" writes a new name or enabled state, and puts back Cisco PDM's URL, type
and category; "Delete from CUCM" deletes the service with its
subscriptions (CUCM restarts the phones that were subscribed to it at once),
and deleting the directory offers to delete it too. Each asks
first, reads CUCM again right before writing (a service already there is not
created twice) and is logged with the admin's user ID. Choosing the phones stays
in CUCM: subscribe them (Device > Phone > Subscribe/Unsubscribe Services, or
Bulk Administration), and their Extension Mobility profiles, or let users
subscribe in Self Care; then Apply Config. After a new name or URL, "Update Subscriptions" on the service's page in CUCM rewrites the subscriptions' copies.
The service can also be created by hand with the same values (`cisco-pdm additional
url KEY` prints them). An additional directory's key (`k7m2q9x4tz3b`) is drawn at random: 12
letters and digits, without 0/o and 1/l, so a phone cannot open one by trying
keys; a deleted key is never used again, and phones that still ask for it are
told the directory is gone.

**The subscription check** (`phones.check_subscriptions = true`, the default):
an additional directory opens only on a phone CUCM shows its service on, as Cisco PDM
last read CUCM (every `cucm.inventory_refresh_seconds`, "Refresh" on the
directory's page, and at once when a phone is refused, at most once a minute,
the phone waiting 5 seconds at most): an enabled service that opens it with
Enterprise Subscription, or a subscription of the phone to an enabled service
whose own URL copy opens it. During an Extension Mobility login the user's
device profile counts, not the phone (CUCM gives the phone the profile's
services); who is logged in where is read with the inventory, and again with
the subscriptions when a phone is refused. Any other phone gets "Access denied" (in its language), and the log says which phone
and why (`SEP… refused for k7m2q9x4tz3b: not subscribed in CUCM`). Before the
first read the phone is told the service is starting; when CUCM has not been
read for `cucm.registration_max_age_seconds` (1 hour), "Service unavailable" (likewise)
(like the registration check). Line directories are not affected.
With `check_subscriptions = false`, any registered desk phone that requests an
additional directory's URL gets it (the request must still come from its registered
address). `cisco-pdm phone SEP…` lists the additional directories a phone may open,
and `cisco-pdm check` says whether the check is on.

The page's "CUCM Service" shows what CUCM does with the directory, read with
the inventory (or now, with "Refresh"): the services whose URL opens it
(found by the key in the URL, so a renamed or re-created service is still
found), whether they are enabled, on every phone (Enterprise Subscription) or
on subscribed devices, and the list of those phones and Extension Mobility
profiles, with their model and device pool. It also flags a service that is not
of type Directories, a URL other than Cisco PDM's own (`web.phone_base_url`),
and subscriptions that still hold an older URL. CUCM keeps a copy of the URL in
each subscription and phones open that copy, so a subscription counts for the
directory its own copy opens, even after its service was changed to open
another one; "Update Subscriptions" on the service's page in CUCM rewrites
the copies. A device counts once, and only through an enabled service. The list
of additional directories has a "CUCM Service" column, and `cisco-pdm check`
counts the services and the subscribed devices.

Do not add Cisco PDM's phone services (`/pdm/phone/`) to the Expressway HTTP
allow list: MRA desk phones are not used, and requests through Expressway are
refused.

### Dialing in +E.164

Directory entries hold `+33…` numbers, and that is what the phone dials. CUCM
must route numbers starting with `+` from the phones' calling search space, for
example with a translation pattern `\+33.XXXXXXXXX` that turns them into what
your PSTN route expects (`00XXXXXXXXX` if users dial `0` + the national number).
If you would rather not, set `phones.dial_format = "prefix"`: entries then dial
`0` + the national number (`00123456789`), and `0` + `00` + country code abroad.

### Phone languages

Cisco PDM's phone screens (titles, softkeys, messages, the « (mob) » after a
person's mobile number) are in English, French, German or Spanish: each phone
gets the language of its User Locale in CUCM, as CUCM gives it, rebuilt by
Cisco PDM from CUCM's database (read-only SQL, with the inventory):

1. during an Extension Mobility login: the logged-in end user's User Locale,
   else the login device profile's, else 3-5;
2. logged out, when Extension Mobility is enabled on the phone and its Log Out
   Profile is a user device profile: that profile's User Locale ("Use Current
   Device Settings", an autogenerated profile, gives the phone's own, 3-5);
3. the phone's own User Locale (Device > Phone);
4. its Common Device Configuration's (the device pool has none);
5. the enterprise parameter Default User Locale.

A step without a locale, or with one not installed on the cluster, is skipped.
The phone's own language header (Accept-Language) never decides. The language
is the locale's first part (`fr_FR` gives French, `es_CO` Spanish); a locale in
another language (`it_IT`, `pt_BR`...) gives the Default Screen Language
(`phones.language`, "Default Screen Language", English unless set),
which is also used before CUCM's first read. A phone CUCM does not have is
refused in the enterprise parameter's language. A change in CUCM shows on the
phones after the next inventory read (`cucm.inventory_refresh_seconds`, 10
minutes). If CUCM refuses one of these queries, the inventory is still read: a
note says so (`cisco-pdm check`, `cisco-pdm report`) and the phones fall back to
the enterprise parameter, else the Default Screen Language.

The log says, once per phone, which language its screens are in and why
(`phone SEP… says: ...; its screens: fr (fr_FR, common device configuration)`).
When a phone's Accept-Language names another of these languages, the log says
so at once (INFO): the phone may only be ahead of Cisco PDM's last read, after
an Extension Mobility login or logout or a User Locale changed in CUCM since.
When the phone asks the same under the next inventory read too, Cisco PDM reads
who is logged in where again (at most once a minute); if nobody logged in or
out on it since that read, a warning follows, once per phone and pair of
languages: `phone SEP… asks in de (Accept-Language 'de_DE') but its CUCM User
Locale gives fr (fr_FR, phone) in two consecutive reads of CUCM (the latest
12 s ago): its screens follow CUCM`. A phone used only now and then (a hot-desk
phone opened once per login) may never be warned about. The warning is how a
precedence rule Cisco PDM rebuilds differently from CUCM would show; please
report it. `cisco-pdm phone SEP…` prints a phone's screen
language and why; `cisco-pdm check` lists the installed User Locales and the
Default User Locale.

Limits: a CUCM service's name (a line directory's, an additional directory's) exists in
one language only: every phone lists it as it is named in CUCM. Softkeys have
8 characters at most, titles and prompts 32, and every text is ISO-8859-1 (what
7900 phones show). The German and Spanish screens are drafts, waiting for a
native speaker's review.

## Directory sync

Each +E.164 number of a line (its External Phone Number Mask applied to the DN)
gets one CUCM IP Phone Service of Cisco PDM's: Directories, XML Service,
enabled, priority 50, not Enterprise Subscription, named after its line
directory (the number when the directory has no name), with the URL
`http://svc.example.net/pdm/phone/dir?d=33199002627&name=#DEVICENAME#`
and the description `Cisco PDM: line directory +33199002627`. Every desk phone
that has the line among its own lines is subscribed to it; a phone that lost the
line is unsubscribed, a subscription whose copy of the name or URL is not the
service's is rewritten, and a service no line uses any more is removed.
`cisco-pdm directory-sync plan` shows this plan. Two writers send it to CUCM:

- the directory sync job, inside the service, once an admin has clicked Start
  Processing (or Activate Selected, for one pass) on "System > Directory Sync Jobs"
  (below);
- `cisco-pdm directory-sync apply`, from the command line, with the job stopped.

Behind the scenes it keeps its earlier name, "line services": the log lines'
prefix (`line services: …`), the `"line services"` entry of /health, the run
files' folder `line-services-runs`, the writers' lock `line-services.lock` and
the pages' address `/ui/line-services`.

Both write the same way: the services first (each add and update read back),
then each phone in one `updatePhone`, its whole list of services made from a
fresh `getPhone` (every entry as read, with only the planned changes), checked
against CUCM's other answers, read back after the write, and waited for until
RisPort shows it registered again (3 minutes at most), at least 15 seconds
between two phones; then the services to remove, once none of their rows is
left. Each write is sent once, never resent: a write whose answer is lost (a
time-out, a 404, a 503) is read back once, reported as done, not done or
unknown, and the command-line run stops (the job brakes, below). Every
`updatePhone` restarts the phone (about 10
seconds for a SIP phone, 40 for an SCCP one), and a call in progress may drop. A
run or a pass makes 50 writes at most (one per service, one per phone, the
writes of a number together), and writes at most 3 phones that RisPort does not
show registered (nobody can see them come back): the rest waits.

Never written, only listed as held (by `plan`, `apply`, the page and `check`):

- device profiles (Extension Mobility), devices that are not desk phones (not a
  phone, a name outside "Device Name Prefixes", no model read), and phones with
  an Extension Mobility login, service parameter rows or a Service URL button;
- the devices in "Devices Left Out of Directory Sync" ("System > Phone
  Settings"), which `restore` refuses too;
- a phone whose list would be empty, or lists a service twice;
- a stale copy the plan does not rewrite: "Update Subscriptions" on the
  service's page in CUCM first;
- the update of a service that has subscribers (a new URL after a new "Cisco
  PDM Address for Phones", say), with its number's phone changes; a new name
  goes, unless a subscription is on a device profile or a Service URL button
  (below);
- a number whose add would make a second service with Cisco PDM's description.

Services that are not Cisco PDM's are never changed: their entries go back as
read. A priority other than 50 on Cisco PDM's own service is only reported (AXL
cannot write it). The first phone of a model and protocol Cisco PDM has not
written yet (the first Cisco 8845 SIP, say) is written alone, so that you can
check its screen: once it is written, checked and registered again, the model
counts as tried. A command-line run then writes the rest at its next run; the
job holds the rest of the model until the next Start Processing ("first phone
written: SEP…; check its screen, then Start": in the job's reasons, "Start" is
Start Processing).

A line directory's service, and each phone's copy of it, is named as the directory.
When a directory gets a new name, its service is renamed even if phones are
subscribed to it. On CUCM 15, renaming a service restarted no Cisco 7975 or 7925
SCCP phone (SIP phones were not tried), but each phone kept showing its own copy
of the old name. So each subscribed phone is then rewritten with the new one: one
`updatePhone`, so one restart, per phone, at the usual pace, counted in
"Directory Sync Writes per Phone (24 Hours)". A phone that is held (see above:
an Extension Mobility login, service parameter rows, a Service URL button, a
device left out...) keeps the old name until it can be written.

While a subscription of that service is on a device profile or on a Service URL
button (renames there were not tried), the new name is held with its number's
changes. A device profile is an Extension Mobility profile, or the Autogenerated
Profile (`ADP…`) that CUCM keeps in step with a phone that has Extension Mobility
on: its rows go only with the phone's. To let the new name go, unsubscribe the
Extension Mobility profiles in CUCM and subscribe them again once the phones show
the new name, or give the directory its old name back.
Cisco PDM saves every directory name without control characters: a tab inside a
name is removed (`Bureau<tab>20A` is saved as `Bureau20A`), and spaces are
collapsed. In a name an older version saved, a tab or a line break goes to CUCM
as a space; any other control character is never sent to CUCM: a service write
that would carry it stops a command-line run and brakes the job (below), and a
phone's list that would carry it is held. Save such a name again.

Each write is recorded before its POST: in the database's write log (kept 24
hours), and in a run file beside the database,
`/var/lib/cisco-pdm/line-services-runs/20261130T100412Z-1a2b3c4d5e6f.json` (a
command-line run, named after its digest) or `...-job.json` (a pass that
writes), mode 600: for each phone, its whole list before, sent and after its
write, and the result with CUCM's whole fault text. A run file holds directory
names and copy names: keep it as private as the database. Run files are kept;
delete old ones yourself.

The log, /health and the Directory Sync Jobs pages name phones by their device name,
and also numbers, models, counts and times; they name a
service by the first 8 characters of its uuid (`service 803576ce`). Never a
directory's name, a service's name or a phone's copy of it (a name can be a
person's): only the commands' standard output and the run files show those.

### The job (System > Directory Sync Jobs)

"System > Directory Sync Jobs" is laid out as CUCM's Bulk Administration > Job
Scheduler, each run of the directory sync job being a job there. Its first page,
"Find and List Jobs", lists first the job not executed yet (the next pass), then
the last 20 runs, newest first ("Jobs (1 - 21 of 21)", "21 records found"): each
pass of the job, each confirmed `apply` and `restore` run, each write a restart
cut, settled as Cisco PDM starts. For each: Job Id (a link to its own page: the
run's id in the database; the job not executed yet has the id its run will get),
Scheduled Date Time (when it is due: the next pass, empty while the job is on
hold; a run's launch), Submit Date Time (when it was submitted, queued, as in
CUCM, not when it ran: the job's next pass by itself when it was scheduled, at
the end of the pass before, or at the last Start when no pass ended since; a
pass asked by Activate Selected when it was asked; a confirmed `apply` or
`restore` when the command started; a write settled when Cisco PDM started;
empty while the job is on hold; a run stored before the version that keeps it,
its launch), Description ("Directory
sync pass", "Directory sync: command line apply", "... restore", "Directory
sync: a write cut by a restart, settled"), Status in CUCM's words (Pending,
Processing, Stop Requested or Hold for the job not executed yet; Completed, or
InComplete for any result but Success, for a run) and Last User (empty for the
job not executed yet, until it ran; for a run, "Cisco PDM", the admin who
activated it or "command line (<OS user>)"). The list's times, and the Server
Date and Time, are written in CUCM's order in 24-hour time, the month in
English ("30 November 2026 17:16:43 CET"), a job's page's as CUCM's
("11/30/2026 17:16:43"). Its toolbar and buttons: Select
All, Activate Selected, and Stop Processing while the job is started
(Start Processing while it is on hold); no Delete. Its Status box says when the
job stopped itself and why, a pass in progress, a first phone of a model to
check and a write a restart cut. A job's own page, titled "Directory Sync Jobs"
too, as CUCM's repeats "Job Scheduler" (`/ui/line-services/job?id=N`; Related
Links: Back To Find/List; a Job Id no longer in the list goes back to it, which
says so), shows its Job Details (Job
id, Job Status, Scheduled Date Time, Submit Date Time, Job Description,
Frequency: "Every 10 minutes" (the interval set) for the job's own passes, "Once"
for a pass asked by Activate Selected, a command-line run or a write settled; Job
End Time, Last Modified By: its Last User) and its Job Results (a run's one row).
The page of the job not
executed yet has no Job Results row, but Held Items (up to 20, with their
reasons), Phones Written in 24 Hours and Last Error: what that pass will meet.
Every Cisco PDM admin may use them. No page has a script.

- **On hold after install,** and after the upgrade that brings it: nothing is
  written until an admin clicks Start Processing (or Activate Selected, for one
  pass). Start Processing takes one click, with no question, as CUCM's: the job
  then writes by itself, its first pass at once. The state is kept in the
  database: Started survives a restart of Cisco PDM (on the same installation,
  below).
- **At its interval,** "Directory Sync Interval (Minutes)"
  (`phones.line_sync_minutes`, "System > Phone Settings", 10 by default, from 1
  to 60, applied by "Restart Cisco PDM to Apply"), from the end of one pass to
  the start of the next (at once after Start Processing, and at once after a pass
  that wrote and ended on its 50 writes or its 15 minutes: work is left), a pass
  reads CUCM afresh, plans and writes. A pass never uses the service's other
  data, which can be 10 minutes old. The interval sets when the passes come,
  nothing else: the safety spacings below stay the same whatever it is (the 3
  passes of a removal at least 10 minutes apart, 60 minutes between two writes
  of a phone, a pass's 15 minutes, the 24-hour heartbeat, 3 unregistered phones
  every 10 minutes at most, a brake the database could not store tried again
  within 10 minutes); a shorter one reads CUCM more often. There is no limit on
  how many phones a change restarts: a large
  change (a new mask on many lines, many lines moved) restarts every phone
  concerned, about 2 to 3 SIP phones or 1 SCCP phone a minute, at any time,
  until it is done or someone clicks Stop Processing. Unregistered phones go 3 a
  pass, and 3 every 10 minutes at most whatever the interval (a pass asked by
  Activate Selected may write 3 more), while the registered ones go on.
- **Activate Selected,** with the job not executed yet checked (the first row:
  Select All, or its box), runs that pass now, outside the interval. While the
  job is started, its next pass begins at once. While it is on hold (its Status
  Hold), exactly one pass runs, and the job stays on hold (a stop, from the page
  or the command line, ends it as it ends any pass). It is the same pass: the
  same limits and holds below, and the same brakes. A run already executed is
  never run again: checked with the first row, it is left as it is; checked
  alone, nothing is run ("Only the job not executed yet can be activated (Job
  N, the first row): the jobs checked have run already. Nothing was run.", also
  when the list was shown before a run ended).
- **Per phone:** one write per pass (all its changes in one `updatePhone`), never
  within 60 minutes of its last write by anyone (the job, `apply` or `restore`:
  it waits for a later pass), and at most N writes by the job in 24 hours, N
  being "Directory Sync Writes per Phone (24 Hours)" (`phones.line_writes_per_day`,
  "System > Phone Settings", 2 by default, from 1 to 24, applied by "Restart
  Cisco PDM to Apply"). A phone the job has written N times since the later of
  the last Start and 24 hours ago, and that the plan wants again, is left alone
  until the next Start Processing: something undoes Cisco PDM's writes (Self
  Care, a change in CUCM, a directory renamed again, or a bug). Command-line writes are not limited by N (a
  person decides), but count for the 60 minutes. A new N lifts no hold already
  made: Start Processing does.
- **Removals, the 3-pass rule:** an unsubscription or the removal of a service
  is written only once 3 passes, each from its own fresh reads and at least 10
  minutes apart whatever the interval, planned it, with every pass in between
  planning it too: 20 minutes at the earliest after the first pass that saw it,
  usually 20 to 30 minutes after the change with the default interval (two to
  three intervals with a longer one). A line, a mask or a number back in between costs
  nothing. A phone with a removal waiting keeps its other changes for that same
  write (one restart). Start Processing, and a restart of Cisco PDM, start the
  count again. A command-line run has no such wait: the person who reads its
  list decides.
- **SOAP faults:** an item CUCM refuses with a SOAP fault (a stale copy, for
  example) is held until the next Start Processing, then tried once more.
- **Stop Processing** (on the page, or `cisco-pdm directory-sync stop`) acts at
  once: nothing more is sent, a phone already written finishes (it is waited for
  until it is back, 3 minutes at most), then the pass ends (Stop Requested). Start
  Processing is refused until it has ended.

Start Processing is refused, each with its text, while Cisco PDM is in setup
mode ("Cisco PDM is not set up yet (setup mode): the job was not started"),
without AXL or RisPort ("Cisco PDM has no AXL or RisPort access to CUCM: the job
was not started"), without a "Cisco PDM Address for Phones" ("web.phone_base_url
is not set: the phones would not reach Cisco PDM. The job was not started"),
while CUCM refuses Cisco PDM's password ("CUCM refused Cisco PDM's password: fix
it on CUCM Settings and restart Cisco PDM first"), while a pass is still ending
("the pass in progress ends after SEP…: Start again in a moment"), and while a
command-line run writes ("a command-line run is writing: the job was not
started").

Activate Selected runs nothing with no box checked, and is refused,
each with its text, in the same cases ("Cisco PDM is not set up yet (setup
mode): no pass was run", "Cisco PDM has no AXL or RisPort access to CUCM: no pass
was run", "web.phone_base_url is not set: the phones would not reach Cisco PDM.
No pass was run", "CUCM refused Cisco PDM's password: fix it on CUCM Settings
and restart Cisco PDM first; no pass was run", "the pass in progress ends after
SEP…: no other pass was run", "a command-line run is writing: no pass was run"),
and while a brake holds ("the job stopped itself (see why on this page): Start
Processing once you know why; no pass was run"), while the installation check's
stop holds ("the job was stopped by the installation check (see why on this
page): Start Processing once you know why; no pass was run"), while a Stop of
this process is not stored ("the job is stopped in this process only (its Stop
could not be stored): Stop Processing again first; no pass was run") and while a
pass it asked has not ended ("a pass asked by Activate Selected has not ended
yet: no other pass was run"). A pass asked while a command-line run holds the
writers' lock is not run (the Last Error says so), nor after a restart of Cisco
PDM.

**Job Results** (a run's page) has that run's one row. The runs are kept in the
database (the 20 newest, with when each ended: migration 17; a run stored before
has no Job End Time). Job Launched Date Time is when the run began; Job Result
Status is Success (everything selected done: the job Completed), or, the job
InComplete, Incomplete (writes left for the next run, or a write CUCM refused),
Stopped (a Stop, a command-line run's stop on a surprise, a read before a write
that failed), Braked (the job stopped itself) or Failed (its reads failed:
nothing written); the Status box then says why ("Job 12 ended Braked: the job
stopped itself during this run (a brake): <reason>.", the reason, or a failed
run's error, while the job's state still holds it, else "its reason is in the
journal"). Number Of Records Processed counts the writes CUCM took; Number Of
Records Failed, those not done (a SOAP fault, a refusal) or maybe done; Total
Number Of Records, the writes attempted plus the items held plus the writes
left. Log File Name is the run file's name, never a link (run files hold names).

**The brakes.** On any surprise, the job stops itself: Stopped by "Cisco PDM",
with the reason and the time, and nothing more is written until an admin clicks
Start Processing (Activate Selected is refused meanwhile). It never starts again
by itself. The surprises:

- a write whose result is unknown (after its one read-back, whose verdict is in
  the reason);
- a phone not registered again within 3 minutes, or without a newer time stamp,
  or not confirmed back because RisPort could not be read; a phone RisPort shows
  unregistered before its write while Cisco PDM saw it registered in the last 5
  minutes ("RisPort contradicts itself");
- a phone or a service read back other than sent, a read after a write that
  fails ("written, not checked");
- a write found wrong just before it is sent, and so not sent: a phone's new
  list that breaks Cisco PDM's own rule, a phone or a service written twice in
  one pass (bugs), or a service name with a control character (above);
- CUCM refusing Cisco PDM's password (401) or a role (403), or a CUCM job of the
  service paused or stopped when a pass starts;
- the 3rd SOAP fault since the last Start;
- a change the pass wrote and checked that the plan made after the pass wants
  again (the plan does not converge: a bug), or reads for that check that fail;
- the write log, the run file or the in-flight record that cannot be stored
  before a write (nothing is sent), and the database failing where the job
  must keep something else (a SOAP fault's hold, a model's, its state at
  service start);
- an error not foreseen once the pass has sent anything;
- after a restart of Cisco PDM: a write in flight that does not settle, or a
  crash during a write for the second time in 24 hours (below);
- the wall clock stepping forward more than 24 hours while the job runs (the
  write log's times would all look too old).

While a brake holds, every admin page's Status box shows "Directory sync stopped
by Cisco PDM at hh:mm: <reason>. See System > Directory Sync Jobs (Find and List
Jobs), then Start Processing.", the Directory Sync Jobs pages' own Status box the
brake and its reason, `cisco-pdm check` a WARNING, /health its reason, and the
journal (`journalctl -u cisco-pdm`) an ERROR line, "line services: stopped by
Cisco PDM: <reason>". An admin's own Stop, or a stop from the command line,
shows no warning. To clear a brake: read its reason (the Status box, Held Items,
the run file the braked run's page names), fix the cause or check the phone it
names (its list, its screen; `cisco-pdm directory-sync restore` puts its list
back), then click Start Processing (in the job's reasons, "then Start" means
it). It clears the brake, the holds until the next Start (a phone written N
times, a SOAP fault, a model waiting for its check) and the removals' count; it
keeps the write log, so the 60 minutes still count the writes made before it.

**A restart of Cisco PDM during a write** (a deploy, "Restart Cisco PDM to
Apply", a crash). Before each POST the job stores its in-flight record in the
database; a clean shutdown (systemd's stop or restart, "Restart Cisco PDM to
Apply") marks it "shutdown during a write", a crash leaves it unmarked. Cisco
PDM settles it as it starts, whatever the job's state (started, stopped or
braked), and writes nothing else then (a stopped job stays stopped):

- a phone: a fresh `getPhone` compared with the run file's lists. As before the
  write: not done. As sent: done, and waited for until registered again (within
  3 minutes of the write) when it was registered before. Anything else: brake;
- a service add: looked for by its description. One service: adopted. None, or
  several: brake;
- a service update or removal: settled by the next pass's fresh plan.

A record left by a crash for the second time in 24 hours brakes ("Cisco PDM
restarted during a write twice in 24 hours"): a crash loop never walks through
the phones one restart at a time. A record marked at a clean shutdown never
counts. A record waits only while Cisco PDM is down, or when it could not be
settled at start (a command-line run held the writers' lock then, or CUCM
refused Cisco PDM's password): its next start settles it, or the job's first
pass once started. Meanwhile `cisco-pdm check` and `directory-sync plan` show "a
write in flight: SEP… since <time>", and `directory-sync apply` and `restore`
refuse ("the job's write SEP… of <time> is not settled (a restart of Cisco PDM
cut it): Cisco PDM settles it when it starts, whatever the job's state (if it
could not then: at its next start, or the job's first pass once started); a
write from here would change what it is compared with"). No Start Processing is
needed: once the command-line run is over, `systemctl restart cisco-pdm` settles
it.

**The installation and the heartbeat.** All settings and CUCM's password are in
the database, so a copy of it is a fully set up Cisco PDM. Start stores the
installation (a hash of `/etc/machine-id`, the host name and the database's
path), and the job's loop a heartbeat at each turn. At service start, a Started
job comes up Stopped, by "install", when its installation differs ("database
moved": a copy restored on another host or container, a staging clone, a
migration) or when its heartbeat is older than 24 hours ("not run since
<date>": a backup restored days later, a service down that long). Start its
processing again once you know why. A clone that keeps the same machine-id, host name and
path is not told apart. The job also holds every number whose own service
points to another host than "Cisco PDM Address for Phones" (another Cisco PDM,
or a changed address?).

### The commands

```bash
cisco-pdm directory-sync plan [--number N]... [--device D]... [--all]
cisco-pdm directory-sync apply [--number N]... [--device D]... [--confirm DIGEST]
cisco-pdm directory-sync restore --from FILE --device D [--confirm DIGEST]
cisco-pdm directory-sync stop
```

Run them as the `cisco-pdm` user (the alias of "Service, Apache and checks").
`--number` (repeated) keeps a number's changes: its service's and its phones';
`--device` (repeated) keeps a phone's changes, with the service adds they need.
`--all` makes `plan` list every number and device, not only the first ones.

- **`plan`** reads CUCM and writes nothing. It never takes the writers' lock, so
  it works during a pass. It shows the plan (services to add, update and remove,
  subscriptions, each rename with the phones it restarts over every run, as
  "renaming +33… to 'Bureau' restarts 120 phones", what is held and why), then
  what `apply` with the same scope would write now (the same rename lines, each
  phone that restarts, with its model, protocol, usual downtime and changes; the
  holds; the digest and the command that writes it),
  then the job: its state, its holds until the next Start, the removals waiting
  at its last pass and the phones it wrote in 24 hours.
- **`apply`** without `--confirm` prints the same list and its digest, and sends
  nothing:

  ```
  Read only until --confirm: nothing sent.
  +33199002627  service 803576ce: no change
  renaming +33199002627 to 'Bureau 20A' restarts 1 phone
  Phones to write. Each restarts, and the run waits until it is registered again (at most 3 min):
    SEP00AA00000001  Cisco 8845 SIP     about 10 s down   rename +33199002627 'Essai' -> 'Bureau 20A'
  1 write, 1 phone restarts, about 1 min (at least 15 s between phones). Digest 1a2b3c4d5e6f
  To write them: cisco-pdm directory-sync apply --confirm 1a2b3c4d5e6f
  ```

  The digest is 12 hex characters over what the list writes (each operation,
  number, device, service, name, URL and ASCII name, and the scope). With
  `--confirm DIGEST`, `apply` reads CUCM again and writes only if the digest is
  the same; otherwise it prints "CUCM or Cisco PDM changed since the list was
  shown (digest …): nothing sent. The list now:" and the new list (exit 2). It
  prints one line per write, the run's summary, the run file's path and what is
  left. A run stops at its 3rd SOAP fault.
- **`restore`** puts one phone's list back as a run file has it before its write
  (`--from` takes the file's path, or its name alone in `line-services-runs`):
  without `--confirm`, the list and its digest (12 hex characters over the device
  and the list sent back); with it, one `updatePhone`, with the checks of any
  phone's write (the phone restarts, and is waited for). Its limits: it puts
  phones back only (a service the run added, updated or removed stays as it is;
  it names each service that run added which the phone leaves: while a line has
  its number, the plan subscribes the phones to it again); it sends only while
  CUCM has the phone as that write left it (else it is held: CUCM changed
  since); it refuses a write CUCM did not take (a SOAP fault, a refusal: nothing
  to put back) and a phone that listed nothing before (an empty list is never
  sent: unsubscribe it by hand in CUCM); the holds of any write apply (an
  Extension Mobility login, service parameter rows, another model or
  protocol...). Its write has its own run file, which can be restored from in
  turn. The job's next pass, once started, and the next `apply` write the plan
  again: Start the job only once the cause is fixed.
- **`stop`** writes Stopped, by "command line (<user>)" (`SUDO_USER`, else the OS
  user), to the database, logs it and prints the state. It needs no CUCM, no
  admin login and no lock, so it works when the config page cannot be used. In
  the job's pass, a phone already written finishes, then nothing more is sent.
  It also ends a pass asked by Activate Selected while the job is on hold. It
  stops the job only: an `apply` or a `restore` running in another shell goes on
  (it runs with the job stopped already). There is no start command: Start
  Processing is on the page.

`apply` and `restore` refuse, each with "error: <text>: nothing sent" and exit
2, a `--confirm` that is not 12 hex characters and setup mode ("setup mode: CUCM
not set up yet (cisco-pdm setup-code): … set nowhere") at once; then they take
the writers' lock (`line-services.lock`, beside the database), and refuse:

- "the directory sync job's pass is writing, or another command-line run is (its
  lock, line-services.lock, is taken): try again once it ended";
- "the directory sync job is started: Stop the job on System > Directory Sync
  Jobs, or with cisco-pdm directory-sync stop, first";
- a write of the job in flight (above);
- "the local service does not answer /health (is cisco-pdm running?): whether
  CUCM refuses its password, and whether the saved settings are applied, is not
  known";
- "the service's CUCM jobs are paused or stopped (…): CUCM refused Cisco PDM's
  password, and one more logon could lock its account; fix it on CUCM Settings
  and restart Cisco PDM first";
- "saved settings not applied yet: Restart Cisco PDM to Apply first" (the
  settings the plan reads, "Cisco PDM Address for Phones", "Device Name
  Prefixes" and "Country of National Numbers", or "Devices Left Out of Directory
  Sync", differ from the running service's; "Directory Sync Writes per Phone
  (24 Hours)" alone never refuses);
- "cannot read CUCM (…)", and for `restore` a run file that cannot give that
  phone's list (above).

`plan` refuses the same way in setup mode and while CUCM refuses the password
("…: nothing read"), and only warns for the rest. After CUCM refused the
password to one of these commands, it says "do not run any cisco-pdm command
that contacts CUCM for the next 35 minutes": every refused logon counts toward
locking the account, which an admin may share (`axladmin`).

Exit codes: `apply` and `restore`: 0, everything selected done and checked,
each phone that was registered seen back (`apply` without `--confirm`: the list
shown); 1, something held, refused by a SOAP fault, skipped, or left for the
next run; 2, the run stopped (401, 403, its 3rd SOAP fault, a read before a
write that failed, a write maybe done, a phone or service not as sent, written
not checked, a phone not back, the database not writable, an error not
foreseen) or it refused to start (above, a digest that differs included). `plan`: 0, or 2
when it refused or could not read CUCM. `stop`: 0 once the job is stopped (or
already was); 2 when the database could not be written.

### Logs, check and /health

`apply`, `restore` and `stop` log their own lines at INFO, whatever `-v` says:
to standard error and, through `/dev/log`, to the journal with the identifier
`cisco-pdm-cli`. `journalctl -t cisco-pdm-cli` shows who wrote what (the actor
is "command line (<user>)"); the job's lines are in the service's journal,
`journalctl -u cisco-pdm`, by "job". One line per write (the operation, the
device or the service's uuid, the number, the seconds and, for a phone,
"restarts, back after N s"), one warning per failure with the fault's first
words only (cut before any quote, 60 characters at most), and one summary line
per run, and per pass that did something. Also "line services: started by
<user>", "line services: stopped by <user>", "line services: a pass asked now by
<user>" (Activate Selected), "line services: stopped from the command line by
<user>" (INFO), "line services: stopped by install: <why>: an
admin starts it again on System > Directory Sync Jobs" (WARNING, at service start)
and "line services: stopped by Cisco PDM: <reason>" (ERROR). CUCM's audit log
records the writes too, as Cisco PDM's API account.

`cisco-pdm check` adds three lines:

```
Directory sync 12 number(s) get a service, 12 have Cisco PDM's in CUCM now; to do: subscribe 4 (see "cisco-pdm directory-sync plan")
               3 writes, 3 phones would restart, 1 held (see "cisco-pdm directory-sync plan")
Directory sync job: Started (since 2026-11-30 10:00 UTC); last pass 4 min ago: 2 written, 1 held (run file 20261130T100412Z-job.json); next in 6 min
```

The last one, read from the database, can also be "job: Stopped by install at
…: database moved", "job: Stopped by command line (jdoe) at …", and after a
brake "WARNING: job: Stopped by Cisco PDM at 2026-11-30 10:12 UTC: <reason>".
When they apply, it also gives the removals waiting ("2 written, 1 held, 3
removals waiting"), a pass that runs ("; a pass runs since …"; while the job is
stopped, a pass asked by Activate Selected: "; a pass asked by Activate Selected
runs since …", or "at …, not begun yet"), a write in flight ("; a write in
flight: SEP… since …") and the last error ("; last error at …: …").

`/health` has two entries for the directory sync, and neither changes `"ready"`
(phones work without the job): `line_settings`, a digest of the settings the
plan reads as the service started with them (`apply` compares it with the saved
ones), and `"line services"`: `state` (`"started"` or `"stopped"`; stopped in
this process counts), `changed (seconds ago)`, `braked` and `reason` (the
brake's, or the installation check's), `running` (a pass runs now), `runs in
this service` (false in setup mode, or without AXL, RisPort or a "Cisco PDM
Address for Phones"), `last pass (seconds ago)`, `last pass` (its counts:
`written`, `added`, `updated`, `removed`, `held`, `removals waiting`, `not
done`, `maybe done`, `left`) and `next pass (in seconds)`. No user ID, no name.

## AD

Cisco PDM does not read AD: phones, lines, users and their numbers all come from
CUCM (which may itself sync its users from AD). Older versions read users'
phone numbers from AD; a configuration that still has an `[ad]` section works,
and `cisco-pdm check` and the log say that the section is ignored: remove it,
and the old `ad_password` file (`/etc/cisco-pdm/secrets/ad_password`). Do not
disable the AD account it used if CUCM or another system also uses it.

## Stalwart address books

Cisco PDM can read address books from Stalwart (1.0.3 and later) over JMAP. It
has its OWN account on each server, and reads only the books their owners
share with that account, read-only: no master account, no impersonation, and
Cisco PDM never sees a user's password.

A shared book becomes a "Stalwart Address Book" source of an additional directory
("Add a New Source" on the directory's page; `cisco-pdm source add-stalwart`).
A person's own book goes in an additional directory of its own, whose CUCM service
is subscribed only to that person's phones (or Extension Mobility profile).
On the config page, "Directory > Stalwart Address Book" is an information
page: every book shared with Cisco PDM on each server and the sources that use
it, the books Cisco PDM does not read and why, the owners Stalwart could not
list, and how an owner shares a book.

Cisco PDM reads each server every "Refresh Interval (minutes)" set on its page (10
by default):
- a book that is no longer shared (or was deleted) is emptied at once (they
  are someone's own contacts), and its source says so until it is removed;
- a book whose sharing cannot be checked now (Stalwart unreachable, an owner's
  books not listed, a refused login) keeps its entries, and its source says why;
- a book shared with more than read rights is not read (it keeps what was read
  before): the owner shares it again, read only.
A Stalwart problem never stops the phones' directories (the service stays
"ready"). Names and numbers from these books are never logged, only counts.

Setting up a server (a Stalwart admin and the book owners do this):

1. Create Cisco PDM's account. With an AD-backed Stalwart, that is an AD user
   with a mail address in a hosted domain, in no mail-enabled AD group (members
   of a group get the owner's rights on the group's books). If the login filter
   of Stalwart's LDAP directory requires a group, put the account in it: a group
   without a mail address is not a Stalwart group, so it gives no such rights.
   Sign in with it once on Stalwart's web interface: Stalwart creates the
   account then.
2. In Account > Credentials > App Passwords, create an app password for
   Cisco PDM. Tick only these permissions (Stalwart's internal name in brackets):
   - Sign in to the server (`authenticate`)
   - JMAP: Retrieve principal details and properties (`jmapPrincipalGet`)
   - JMAP: Retrieve address book details and properties (`jmapAddressBookGet`)
   - JMAP: Track changes to address books since a given state (`jmapAddressBookChanges`)
   - JMAP: Retrieve contact card details (`jmapContactCardGet`)
   - JMAP: Search for contact cards matching criteria (`jmapContactCardQuery`)
   - JMAP: Track changes to contact cards since a given state (`jmapContactCardChanges`)
   - JMAP: Retrieve share notification details (`jmapShareNotificationGet`)
   - JMAP: Search for share notifications matching criteria (`jmapShareNotificationQuery`)
   - JMAP: Track changes to share notifications since a given state (`jmapShareNotificationChanges`)

   Nothing else: no "... Management" entry, nothing that creates, modifies or
   removes. Set Cisco PDM's IP address as the only allowed IP. Create it before reducing
   the account's role, if you reduce it. App passwords are checked by Stalwart
   itself, not by AD: Cisco PDM does not need the AD password.
3. On Cisco PDM's config page, "System > Stalwart Servers > Add New": a short name (a-z, 0-9, "-", e.g. `mail`), the server's
   address (`https://mail.example.net`), Cisco PDM's account and the app
   password. Cisco PDM keeps the app password in its database (readable by the
   cisco-pdm user only), never shows it again and never logs it; "Test Connection" checks it at once. No file to edit: the service follows the
   change within seconds.
4. Add Cisco PDM's IP address, as Stalwart sees it (IPv4 or IPv6, a proxy?),
   to Stalwart's allowed IPs: Stalwart bans an address after 100 failed logins
   in a day, also counting failures by others against Cisco PDM's login name,
   and an app password used from an address it does not allow counts as one.
   Cisco PDM itself tries a refused app password again only once an hour, all
   its processes together: it remembers refusals in `stalwart-pause.json` next
   to the database. Run the command line as the cisco-pdm user (`sudo -u
   cisco-pdm cisco-pdm ...`): if that file cannot be written, Cisco PDM sends
   nothing to Stalwart. Saving a new app password on the server's page ends
   the pause at once (as `cisco-pdm stalwart reset`, once the old one is fixed
   in Stalwart).
5. Allow directory queries (the Sharing setting `allowDirectoryQueries`, off
   by default): without it, the sharing page cannot find Cisco PDM's account.
   Every user can then look up the server's accounts, like a global address
   list.
6. Each owner shares a book with Cisco PDM's account, read-only, in Stalwart's
   web interface: Account > Address Books > the book > Sharing.
7. On the config page, add the book as a "Stalwart Address Book" source of an
   additional directory: "Add a New Source" on the directory's page (or
   `cisco-pdm source add-stalwart`, below).

Deleting a server on its page also deletes its "Stalwart Address Book" sources
and their entries (they are someone's own contacts, and nothing would
read them any more). `[[stalwart]]` blocks in `config.toml` (from an earlier
version) are ignored and reported by `cisco-pdm check`.

## Configuration and secrets

Cisco PDM is configured on its config page, with no secret file to fill. Two
places:

- **The bootstrap file**, `/etc/cisco-pdm/config.toml` (see
  `config.example.toml`): what Cisco PDM needs before its database and pages
  exist. The installer writes it; edit it by hand only to change the config
  page's address or where Cisco PDM listens (then `systemctl restart cisco-pdm`):
  `database.path`, where the service listens (`web.listen_socket`, or `web.listen_host`,
  `web.listen_port` and `web.trusted_proxies`), and `web.admin_base_url`, the
  config page's own address (every form's origin is checked against it, the
  setup wizard's first).
- **The config page**, for everything else, kept in the database:

  | Page | Settings |
  |---|---|
  | "System > CUCM Settings" | `cucm.publisher`, `cucm.api_user` and its password, `cucm.axl_version`, `cucm.risport_nodes`, the CA certificate (pasted as PEM: `cucm.ca_pem`), `cucm.device_ownership`, `cucm.inventory_refresh_seconds`, `cucm.registration_refresh_seconds`, `cucm.registration_max_age_seconds` |
  | "System > Phone Settings" | `web.phone_base_url`, `general.default_region`, `phones.language`, `phones.dial_format`, `phones.outside_prefix`, `phones.check_subscriptions`, `phones.device_prefixes`, `phones.line_sync_minutes` (the directory sync job's interval), `phones.line_writes_per_day` (the directory sync job, see "Directory sync"), `phones.line_services_excluded` (the devices the directory sync never writes), `phones.mra_policy`, `phones.expressway_ips` |
  | "System > Configuration Site Access" | `web.admin_groups`, `web.admin_users`, `web.timezone`, `web.admin_refresh_seconds` |
  | "System > Stalwart Servers" | the Stalwart servers and Cisco PDM's app password on each |

  The first ones are set with the setup wizard (see "First setup"). Each page
  shows where each value comes from ("database" or "default"), checks
  the values as Cisco PDM checks its configuration at start, and tests live what
  needs it (CUCM's address, account, password and certificate; the admin
  groups) before saving: a value that cannot work is not saved. Saved settings
  apply when Cisco PDM restarts ("Restart Cisco PDM to Apply": systemd
  starts it again, exit status 75); that logs everyone out.

Each value comes from the config page (the database), else it is Cisco PDM's
default. `cisco-pdm settings` lists every setting with its value and where it
comes from, and whether the service would start in setup mode; for CUCM's
password, only where it comes from.

Passwords (CUCM's, the Stalwart app passwords) are kept in the database as they
are, not encrypted: Cisco PDM makes the database and its `-wal` and `-shm` files
readable by the `cisco-pdm` user only (mode 600). Its backups must stay as
private: whoever can read one can read the passwords. They are never shown again
on a page, logged or printed by a command.

Unknown or misspelled settings in the file are refused, so a typo never falls
back to a default silently. What an older version's settings still in the file
do: see "Upgrade an existing install".

## Commands

```bash
cisco-pdm setup-code                    # a one-time code for the config page's setup wizard (printed once,
                                        # valid 60 min: --minutes; the previous code stops working);
                                        # --if-needed: only while CUCM is not set up (the installer)
cisco-pdm settings                      # every setting the config page sets: its value, where it comes
                                        # from (database, default); CUCM's password: where only
cisco-pdm check                         # CUCM (AXL, RisPort70), its phone services, the directory
                                        # sync and its job (see "Directory sync"), and the database
                                        # (in setup mode: says so first, and does not test CUCM); the
                                        # User Locales, e.g. "User Locales   en_US, fr_FR installed;
                                        # Default User Locale fr_FR"
cisco-pdm device SEP00AA00000001        # a phone: users, lines, numbers, registration
cisco-pdm user jdoe                     # a user's phones and lines
cisco-pdm phone SEP00AA00000001         # the directories this phone would show, and its screens' language
                                        # ("Screen language: fr (fr_FR, enterprise parameter Default User Locale)")
cisco-pdm number "+33 1 99 00 26 27"    # the lines carrying a number
cisco-pdm report                        # phones without users, lines without a number...
cisco-pdm catalog [--all]               # what sources generated from CUCM can use: partitions with
                                        # their DNs, LDAP directories with their users (read-only)
cisco-pdm admins                        # who CUCM makes an admin of the config page, and how
                                        # each password will be checked (AXL or UDS)
cisco-pdm admins test axladmin          # check one admin's password with CUCM, once, as the
                                        # login page will (a wrong one counts toward the lockout:
                                        # CUCM's policy, or AD's for an LDAP user)
cisco-pdm directory-sync plan [--number N]... [--device D]... [--all]
                                        # what Cisco PDM would write in CUCM so that each desk phone
                                        # lists the directory of each of its lines (one IP Phone
                                        # Service per number), what apply would write now (its
                                        # digest), and the job's state; reads CUCM, writes nothing
cisco-pdm directory-sync apply [--number N]... [--device D]... [--confirm DIGEST]
                                        # write it, with the job stopped (see "Directory sync")
cisco-pdm directory-sync restore --from FILE --device D [--confirm DIGEST]
                                        # put one phone's list back as a run file has it before its write
cisco-pdm directory-sync stop           # stop the directory sync job (Start Processing: on System >
                                        # Directory Sync Jobs only)

cisco-pdm directory list
cisco-pdm directory label +33199002627 "Bureau 20A"
cisco-pdm directory sort +33199002627 number   # or name (the default)
cisco-pdm csv import +33199002627 - --name Clients < ~/contacts.csv
cisco-pdm csv import +33199002627 - --replace SOURCE_ID < ~/contacts.csv
cisco-pdm source add-manual +33199002627 - --name Urgences < ~/urgences.txt   # Name;Number[;type] lines
cisco-pdm source add-manual +33199002627 - --replace SOURCE_ID < ~/urgences.txt
cisco-pdm source list [+33199002627]
cisco-pdm source show SOURCE_ID          # a source; for "Manual Entries", its text
cisco-pdm source add-lines +33199002627 --partition PT_HQ [--partition "<None>"]     [--unassigned] [--dial dn|e164] [--name Postes] [--template "{alerting|display}" ...] [--fixes FILE]
cisco-pdm source add-users +33199002627 --ldap LDS-Internal [--ldap all] [--local]     [--number telephone|mobile|homephone|lines ...] [--line-partition PT_Users ...] [--line-dial dn|e164]     [--name Équipe] [--template "{lastname} {firstname}" ...] [--fixes FILE]
cisco-pdm source add-stalwart DIRECTORY mail ACCOUNT BOOK [--name Contacts]   # a shared Stalwart book
cisco-pdm source preview SOURCE_ID       # what a source generated from CUCM gives now (nothing is saved)
cisco-pdm source refresh                 # compute the sources generated from CUCM, read the Stalwart books, now
cisco-pdm source move SOURCE_ID up       # or down: its place in the directory's order
cisco-pdm source remove SOURCE_ID

cisco-pdm additional add "Fournisseurs"  # an additional directory; prints its random key, e.g. k7m2q9x4tz3b
cisco-pdm additional url k7m2q9x4tz3b    # the URL of its CUCM IP Phone Service, and the steps in CUCM
cisco-pdm additional list
cisco-pdm additional label k7m2q9x4tz3b "Fournisseurs Paris"
cisco-pdm csv import k7m2q9x4tz3b - --name Liste < ~/fournisseurs.csv
cisco-pdm additional remove k7m2q9x4tz3b # asks first (--yes: without asking)

cisco-pdm stalwart books [--server mail]        # the books shared with Cisco PDM, their owners, and the
                                                # sources that use them
cisco-pdm stalwart show mail ACCOUNT BOOK       # the entries a shared book gives (nothing is saved)
cisco-pdm stalwart reset [--server mail]        # after a refused login, try again now (app password fixed)
cisco-pdm stalwart servers                      # the servers set on the config page (never their passwords)
```

(`-` reads the file from standard input, so the `cisco-pdm` user does not need
access to your home folder.)

CSV files: either `name;number[;type]` lines without a header, or an export with
a header row (Outlook, Google, phones): the name comes from the name columns and
every phone column gives one number (fax, ID and customer-number columns are
skipped). Semicolon, comma or tab; UTF-8, UTF-16 or Excel's Windows-1252.
Numbers are stored in +E.164, including numbers saved with the outside-line
`0` (`0 06 12 34 56 78`); short internal numbers (up to 6 digits, e.g. `2101`)
are kept as they are.

On the phone: each directory's service (a line's, an additional directory's)
opens it directly from the Contacts/Directories list; 32 contacts per page.
Keys (a French phone's; see "Phone languages"): Appeler, Suivant, Précéd.,
Recherch (by name, or by number in the second field), Retour, Modifier (edit
the number before dialing).
Retour goes back to the directory's first page, then to the phone's Directories list.

The running service picks up changes from these commands within 5 seconds.

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
.venv/bin/pytest
```
