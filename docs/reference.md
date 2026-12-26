# Reference of Cisco PDM

Where everything is, and how Cisco PDM behaves exactly. To do something: [Use](use.md). When something is wrong:
[Troubleshoot](troubleshoot.md).

## Settings

Every setting is on a page, and kept in the database:

| Page | Settings |
|---|---|
| "System > CUCM Refresh Settings" | `cucm.inventory_refresh_seconds`, `cucm.registration_refresh_seconds`, `cucm.registration_max_age_seconds`, `cucm.risport_nodes`, `cucm.device_ownership` |
| "System > Phone Settings" | `web.phone_base_url`, `general.default_region`, `phones.language`, `phones.dial_format`, `phones.outside_prefix`, `phones.check_subscriptions`, `phones.device_prefixes`, `phones.line_sync_minutes` (the directory sync job's interval), `phones.line_writes_per_day` (the directory sync job's writes per phone), `phones.line_services_excluded` (the devices the directory sync never writes), `phones.mra_policy`, `phones.expressway_ips` |
| "System > Stalwart Servers" | the Stalwart servers, and Cisco PDM's app password on each |

`cisco-pdm settings` lists each setting of the two first pages with its value, and says where it comes from: the
database (set on the page) or the default. How to change one: [Use](use.md#change-a-setting).

### CUCM Refresh Settings

| Field | Setting | Default | Values |
|---|---|---|---|
| Phone and Line Refresh (seconds) | `cucm.inventory_refresh_seconds` | 600 | 60 or more: how often Cisco PDM reads the phones, lines and users (AXL) |
| Registration Refresh (seconds) | `cucm.registration_refresh_seconds` | 60 | 30 or more: how often it reads each phone's IP address (RisPort70) |
| Registration Validity (seconds) | `cucm.registration_max_age_seconds` | 3600 | 60 or more, and at least twice the refresh: how long the last addresses read are used when RisPort70 no longer answers |
| RisPort70 Nodes | `cucm.risport_nodes` | empty: the publisher, which answers for the whole cluster | servers of this cluster, one per line, tried in order |
| A User's Phones | `cucm.device_ownership` | Either one | the phones owned (Owner User ID), controlled (Controlled Devices), or either: the Users column of the lists |

New RisPort70 nodes are tested before they are saved. They must be servers of this CUCM cluster, as they get the
account's password. If their certificates are self-signed, add them first in "CUCM Certificate" on Cisco Apps
Administration, **System > CUCM Settings**. Another CUCM publisher set there empties this field.

### Phone Settings

| Field | Setting | Default | Values |
|---|---|---|---|
| Cisco PDM Address for Phones | `web.phone_base_url` | `http://svc.example.net/pdm`, for this host | the start of every Service URL in CUCM. The phones must resolve that name |
| Country of National Numbers | `general.default_region` | FR | a two-letter code: the country of the numbers written without a country code |
| Default Screen Language | `phones.language` | English | English, French, German, Spanish: see [the phones' languages](#phone-languages) |
| Dial Format | `phones.dial_format` | `+33123456789` | dial `+33…`, or the outside prefix then the national number |
| Outside Prefix | `phones.outside_prefix` | 0 | digits, or nothing |
| Check Subscriptions | `phones.check_subscriptions` | True | see [which phone may open what](#which-phone-may-open-what) |
| Device Name Prefixes | `phones.device_prefixes` | SEP | the device names that may use the phone screens, and that the directory sync writes |
| Directory Sync Interval (Minutes) | `phones.line_sync_minutes` | 10 | 1 to 60 |
| Directory Sync Writes per Phone (24 Hours) | `phones.line_writes_per_day` | 2 | 1 to 24 |
| Devices Left Out of Directory Sync | `phones.line_services_excluded` | empty | device names, 1 to 50 characters each |
| Phones Through MRA | `phones.mra_policy` | Rejected | rejected, or accepted without checking the IP address (weaker) |
| Expressway-C Addresses | `phones.expressway_ips` | empty | the Expressway-C servers' internal IP addresses, one per line |

A list holds 50 values at most.

### Stalwart Servers

| Field | Values |
|---|---|
| Name | 1 to 32 characters among a-z, 0-9 and "-", starting with a letter or a digit. It cannot be changed |
| Address | `https://server` or `https://server:port`, without a path |
| Cisco PDM Account | Cisco PDM's own account on this server, without a space, ":" or "%". One account serves one server |
| App Password | "app_" and 36 lower-case letters and digits |
| Refresh Interval (minutes) | 1 to 1440, 10 by default |

### Settings that are Cisco Apps'

The connection to CUCM, the administrators and the time zone are set once for every application, on Cisco Apps
Administration. Cisco PDM keeps the last ones it was given, the CUCM account's password included, so that the phones
work while Cisco Apps does not run.

## Configuration file

`/etc/cisco-pdm/config.toml` holds only what Cisco PDM needs before its database and its pages exist. The installer
writes it once, from `config.example.toml`, and never changes it afterwards. No password is in it. After a change by
hand: `systemctl restart cisco-pdm`.

| Setting | As installed | What it is |
|---|---|---|
| `database.path` | `/var/lib/cisco-pdm/cisco-pdm.db` | the database, an absolute path |
| `web.listen_socket` | `/run/cisco-pdm/http.sock` | the Unix socket where Apache reaches the service |
| `web.listen_host` | `127.0.0.1` | the TCP address, used only when `web.listen_socket` is empty |
| `web.listen_port` | `8085` | the TCP port, in the same case |
| `web.trusted_proxies` | `127.0.0.1`, `::1` | over TCP only: the addresses Apache connects from. The pages refuse any other address, and only these may say the address of a phone (`X-Forwarded-For`) |
| `web.admin_base_url` | `https://svc.example.net/pdm` | the address of the pages, with the name of your server. The origin of every form is checked against it. Empty: no pages |

- An unknown or misspelled setting is an error, never ignored: the service does not start, and `cisco-pdm check` says
  why.
- A setting of the pages, or of Cisco Apps, written in this file is ignored: `cisco-pdm check` and `cisco-pdm settings`
  name it.
- **Another name for the server**: only when Cisco Apps was installed again under this name (`cisco-apps-update --host`
  prints it). Change it in `web.admin_base_url`, then install Cisco PDM again, with the same link: its Apache files are
  written for this name. Only the name may change: Apache serves the pages at `/pdm/`.
- **Another folder for the database**: it must belong to the user `cisco-pdm`. The service may only write in
  `/var/lib/cisco-pdm`: allow the other folder with `systemctl edit cisco-pdm`, and the lines `[Service]` and
  `ReadWritePaths=/the/folder`.
- **Leave `web.listen_socket` as it is**: Cisco PDM's two Apache files name this socket, and each upgrade writes these
  files again.
- `CISCO_PDM_CONFIG` in the environment, or `-c FILE`, names another file for a command.

## Which phone may open what

A phone request passes these checks, in this order:

1. **The device.** Only the names of **Device Name Prefixes** (`SEP...`) may use the phone screens. Jabber devices are
   refused: their IP address does not identify anyone.
2. **The address.** The request must come from the IP address with which CUCM shows this phone registered, and no other
   registered phone may use that address. Requests through Expressway (MRA) are refused, unless **Phones Through MRA**
   says otherwise. Do not add Cisco PDM's addresses (`/pdm/phone/`) to the Expressway HTTP allow list.
3. **The directory.**
   - A line directory opens on a phone that uses the line now. During an Extension Mobility login, the lines are the
     device profile's. It opens with contacts or not.
   - An additional directory opens where CUCM shows its service: this is the subscription check.

Cisco PDM reads the registrations every **Registration Refresh**. When a phone would be refused, it asks CUCM again
about that phone, at most once in 10 seconds, and once a minute for one address.

**The subscription check** (**Check Subscriptions**: True). An additional directory opens on a phone when CUCM has one
of these:

- an enabled service that opens it, with Enterprise Subscription;
- a subscription of the phone to an enabled service, whose own copy of the URL opens it.

During an Extension Mobility login, the user's device profile counts, not the phone. Cisco PDM reads the services and
the subscriptions every **Phone and Line Refresh**, when an administrator clicks **Refresh** on the directory's page,
and at once when a phone is refused (at most once a minute; the phone waits 5 seconds at most). Before the first read,
the phone is told that the service is starting. When CUCM has not been read for **Registration Validity**, the phone
gets "Service unavailable". Line directories are not concerned.

With **Check Subscriptions** set to False, any registered desk phone that asks for an additional directory's URL gets
it.
The other checks stay.

A directory's ID (`k7m2q9x4tz3b`) is drawn at random: 12 letters and digits, without 0, o, 1 and l. A phone cannot open
a directory by trying IDs, and a deleted ID is never used again.

**CUCM's copies of the URL.** CUCM keeps a copy of the service's name and URL in each subscription, and the phone opens
that copy. So a subscription counts for the directory that its own copy opens, even after the service was changed.
**Update Subscriptions**, on the service's page in CUCM, rewrites the copies.

**An additional directory's service** is recognized by the ID in its URL: renamed or made again in CUCM, it is still
found. **Publish to CUCM**, **Update in CUCM** and **Delete from CUCM** read CUCM again right before they write, so a
service that is already there is not created twice.

## The screens on the phones

| Key | What it does |
|---|---|
| Dial | dials the entry |
| EditDial | changes the number before dialing |
| Next, Prev | the pages: 32 contacts per page |
| Search | by name, or by number in the second field (see below) |
| Back | the directory's first page, then the phone's Directories list |

(These are the English names.) An entry shows the name, cut to 32 characters, and the number as the phone dials it. The
name is followed by its type (mob, home, work) only when one person has several numbers in the directory.

A search by name finds the words that begin with the text typed; accents, capitals and hyphens do not matter. A search
by number takes 2 digits or more, anywhere in the number. The outside prefix or `00` may be typed before it.

Limits of the phones: softkeys have 8 characters at most, titles and prompts 32, and every text is ISO-8859-1, which is
all the 7900 phones show.

## Phone languages

Cisco PDM's phone screens are in English, French, German or Spanish. Each phone gets the language of its User Locale in
CUCM. Cisco PDM reads it from CUCM's database with the phones and lines, and takes the first of these that is set:

1. during an Extension Mobility login: the logged-in end user's User Locale, else the device profile's, else 3 to 5;
2. logged out, when Extension Mobility is enabled on the phone and its Log Out Profile is a user device profile: that
   profile's User Locale ("Use Current Device Settings" gives the phone's own, 3 to 5);
3. the phone's own User Locale (**Device > Phone**);
4. its Common Device Configuration's (the device pool has none);
5. the enterprise parameter Default User Locale.

A locale that is not installed on the cluster is skipped. The language is the locale's first part: `fr_FR` gives French,
`es_CO` Spanish. A locale in another language (`it_IT`, `pt_BR`...) gives the **Default Screen Language**, which is also
used before CUCM's first read. A phone that CUCM does not have is refused in the language of Default User Locale. The
language that a phone names in its requests (Accept-Language) never decides.

`cisco-pdm phone SEP00AA00000001` says which language a phone's screens use, and why; so does the log, once per phone
("phone SEP... says: ...; its screens: ..."). `cisco-pdm check` lists the User Locales installed on the cluster.

A change in CUCM shows on the phones after the next **Phone and Line Refresh**. When CUCM refuses one of these queries,
the phones and lines are still read; `cisco-pdm check` and `cisco-pdm report` say so, and the phones follow Default User
Locale, else the Default Screen Language.

The name of a CUCM service exists in one language only: every phone lists a directory by the same name.

## Numbers, names and sources

**A line's number** is its External Phone Number Mask applied to the DN: DN `7115` with the mask `+331990026XX` gives
`+33199002615`. A DN already in +E.164, without a mask, is its own number. Another line without a mask has no line
directory. A number of more than 15 digits, or fewer than 4, gets no service.

**Numbers in the sources** are kept in +E.164. National numbers are read in **Country of National Numbers**, also when
they were saved with the outside-line 0 (`0 01 99 00 26 27`). Short internal numbers (6 digits at most, such as `2101`)
are kept as they are.

**Sources are merged in their order.** A number that an earlier source gives is dropped from the later ones: the first
source that has a number names it. Within one source, entries stay as they are.

| Limit | Value |
|---|---|
| Additional directories | 50 |
| Name of a directory on the phone | 32 characters |
| Name of a source | 60 characters |
| CSV file | 5 MB, 20,000 lines, 20,000 contacts |
| Manual Entries | 2,000 lines, 200,000 characters |
| Name Template | 5 lines of 100 characters |
| Corrections | 2,000 lines |

### CSV files

- With a header row (Outlook, Google, phones): the name comes from the name columns, and each phone column gives one
  number. Columns of fax numbers, IDs and customer numbers are skipped.
- Without a header: `Name;Number` or `Name;Number;type`, with the type mobile, home or work.
- The separator is a semicolon, a comma or a tab. The text is UTF-8, UTF-16 or Windows-1252 (Excel's).

### Manual Entries

One entry per line, `Name;Number` or `Name;Number;type` (mobile, home or work): `Reception;7000`,
`Smith Jane;01 99 00 26 27;work`. A tab works too, so columns can be pasted from a spreadsheet. Blank lines, and lines
that start with `#`, are ignored. A line that cannot be used is not skipped: nothing is saved until it is corrected.

### Name Template

For CUCM Lines and CUCM Users. 1 to 5 lines: the first line whose fields all have a value names the entry.

- `{field}` gives a value; `{a|b}` takes the first of them that has one.
- At the end of a field, `:upper` writes it in capitals, `:initial` keeps its initial, `:ascii` takes the accents out:
  `{lastname:upper} {firstname}`.
- When no line can be used, the entry is named by its DN (lines) or its User ID (users).

| Source | Default | Fields |
|---|---|---|
| CUCM Lines | `{alerting\|display\|label}`, then `{dn}` | `dn`, `partition`, `e164`, `alerting`, `alerting_ascii`, `display`, `display_ascii`, `label`, `label_ascii`, `dn_description`, `device`, `device_description`; and the owner of the line's device: `userid`, `firstname`, `lastname`, `displayname`, `department` |
| CUCM Users | `{lastname} {firstname}`, then `{displayname}`, then `{userid}` | `userid`, `firstname`, `lastname`, `displayname`, `department`, `title`, `mail`, `ldap`; and, for a line: `dn`, `partition`, `e164` |

A line shared by several devices takes its fields from one of them: a desk phone first, then another phone (Jabber), a
device profile, then the rest, and line 1 first.

### Which entries CUCM Lines and CUCM Users give

**CUCM Lines**: one entry per DN of the chosen partitions. DNs on no device are left out unless **Include the numbers
that are on no device** is checked. Patterns such as `71XX` are always left out. With "The external number", a line
without an External Phone Number Mask dials its DN, and the preview says so.

**CUCM Users**: the active users of the chosen LDAP directories, and the local users if you check them. They come from
CUCM's own copy, so no LDAP account is needed. Each user gives one entry per number checked: Telephone Number, Mobile
Number, Home Number, and Lines. Lines are those of the devices whose Owner User ID is the user, and the user's Primary
Extension, in the chosen partitions. An LDAP number that is also one of the user's lines is given once, as the line.
Numbers that cannot be used, and users without a number, are left out and counted in the preview.

## The state of the service

`/health` answers on the server only:

```bash
curl --unix-socket /run/cisco-pdm/http.sock http://localhost/health
```

It answers 200 when `"ready"` is true, else 503.

| Key | What it says |
|---|---|
| `ready` | CUCM and the directories were read, and no CUCM read is paused: the phones can be served |
| `cucm` | "set up", or "not set up yet in cisco-apps" |
| `login (cisco-apps)` | "answers", "does not answer" or "not asked yet"; it never changes `ready` |
| `stopped (password refused, restart needed)`, `paused (CUCM refused the password, retried every 35 minutes)` | the CUCM reads that wait |
| `paused (Stalwart refused Cisco PDM's login, retried once an hour)` | the Stalwart servers that wait; they never change `ready` |
| `registrations_age` | seconds since the registrations were read |
| `phones`, `directories`, `published_directories` | how many |
| `jobs (seconds ago)` | each periodic read: when it last worked, its last error |
| `line_settings`, `line services` | the directory sync: [its own keys](directory-sync.md#logs-check-and-health) |

How soon a change is seen:

| What changes | When |
|---|---|
| A directory, a source or a name, on the pages or with a command | within 5 seconds on the phones' screens |
| A name in the phones' Directories list | after the directory sync has written the phone |
| Phones, lines, users, services and subscriptions in CUCM | at the next **Phone and Line Refresh** (10 minutes) |
| CUCM Lines and CUCM Users sources | at the same time, or with **Read CUCM Again**, once a minute at most |
| A Stalwart address book | at the server's **Refresh Interval**, or with **Read Stalwart Again**, once a minute at most |
| A read that failed | tried again after 30 seconds |
| CUCM's password or certificate, on Cisco Apps Administration | within 30 seconds |
| Another CUCM publisher, on Cisco Apps Administration | Cisco PDM restarts by itself, and stops the directory sync job |

## Files and folders

| Path | What it is |
|---|---|
| `/opt/cisco-pdm/src` | the code, owned by root |
| `/opt/cisco-pdm/venv` | its Python environment |
| `/usr/local/bin/cisco-pdm` | the command, a link into this environment |
| `/etc/cisco-pdm/config.toml` | the [configuration file](#configuration-file): root writes it, the group `cisco-pdm` reads it (mode 640) |
| `/var/lib/cisco-pdm/` | the folder of the database, for the user `cisco-pdm` only (mode 700) |
| `/var/lib/cisco-pdm/cisco-pdm.db`, `-wal`, `-shm` | the database: the settings, the directories, the passwords, the state of the directory sync (mode 600) |
| `/var/lib/cisco-pdm/line-services-runs/` | the directory sync's [run files](directory-sync.md#run-files) |
| `/var/lib/cisco-pdm/line-services.lock` | the lock of the directory sync's writers |
| `/var/lib/cisco-pdm/stalwart-pause.json` | the refusals of Stalwart servers, shared by the service and the commands |
| `/run/cisco-pdm/http.sock` | the socket where Apache reaches the service |
| `/run/cisco-apps.d/cisco-pdm/apps.sock` | the socket where Cisco PDM asks Cisco Apps who is logged in |
| `/etc/systemd/system/cisco-pdm.service` | the service. `cisco-pdm.service.old`: the one it replaced |
| `/etc/cisco-apps.d/cisco-pdm.toml` | the product file: Cisco Apps reads it for the login and the **Navigation** menu |
| `/etc/apache2/svc.d/cisco-pdm.conf` | Apache, port 80: the phones |
| `/etc/apache2/svc-ssl.d/cisco-pdm-ssl.conf` | Apache, port 443: the pages |
| `/var/backups/cisco-apps/cisco-pdm/` | Cisco Apps' copy of the previous version and of its database |

`svc` is the first part of the server's name: `cisco-apps-update --site` prints it. A file of Apache or a product file
that the installer replaced is kept next to it, as `.bak`. The files beside the database follow `database.path`.

**To copy the database yourself**, as root: `systemctl stop cisco-pdm` (the phones have no directory meanwhile),
`cp -a /var/lib/cisco-pdm /root/cisco-pdm.saved`, then `systemctl start cisco-pdm`. Keep the copy as private as the
original.

## Network

| From | To | Port | For |
|---|---|---|---|
| the administrators' browsers | this server | TCP 443 | the pages (TCP 80 only sends to 443) |
| the phones | this server | TCP 80 | `http://svc.example.net/pdm/phone/`: the directories |
| this server | the CUCM publisher | TCP 8443 | AXL and RisPort70, with the account set on Cisco Apps Administration |
| this server | the RisPort70 nodes, if any are set | TCP 8443 | RisPort70 |
| this server | the Stalwart servers, if any are set | TCP 443, or the address's own port | the shared address books (JMAP) |
| this server | GitHub and PyPI | TCP 443 | the installation and the upgrades only |

The phones stay on plain HTTP: they cannot follow a redirection to HTTPS. Apache sends any other `/pdm/` address of port
80 to HTTPS.

## The service and Apache

**The service**, `cisco-pdm.service`, runs as the user `cisco-pdm`. It starts again by itself after an error (5 seconds
later), after **Restart Cisco PDM to Apply**, and when Cisco Apps names another CUCM publisher (exit status 75). Local
changes go in a drop-in: `systemctl edit cisco-pdm`.

It listens on a Unix socket that only the group `cisco-pdm` can open; the installer adds Apache's user, `www-data`, to
that group. So no other program of the server can speak to it, or pretend to be Apache. Other PHP applications on the
same server should not run as `www-data`: use php-fpm pools with their own users.

**Apache.** The two sites of the server and their certificate are Cisco Apps'
([its reference](https://github.com/darkponay/cisco-apps/blob/main/docs/reference.md)). Cisco PDM adds one file to each,
from `deploy/apache/`:

- `cisco-pdm.conf` (port 80): the phones' screens, `/pdm/phone/`. They are logged without the end of the address, which
  holds names and numbers searched. Any other `/pdm/` address goes to HTTPS.
- `cisco-pdm-ssl.conf` (port 443): the pages, `/pdm/`, and CUCM's images at `/pdm/static/cucm/`, which Apache reads from
  Cisco Apps' folder, `/var/www/cisco-apps/cucm/`. This file alone tells Cisco PDM that a request came through HTTPS:
  without it, the pages answer "HTTPS only."

An upgrade replaces these two files. Your own lines go in a file of your own in the same folder. For example, to let
only the phones' networks reach the phone screens, `/etc/apache2/svc.d/local.conf`:

```
<Location /pdm/phone/>
    Require ip 192.0.2.0/24 198.51.100.0/24
</Location>
```

Then `apache2ctl configtest && systemctl restart apache2`.

## Passwords and security

- **Passwords**: CUCM's account (given by Cisco Apps) and the Stalwart app passwords are in the database as they are,
  not encrypted. Only the user `cisco-pdm` can read it. Whoever can read a copy of the database can read them: keep the
  backups as private. There is no secret file. No page, log or command shows a password.
- **The login** is Cisco Apps': Cisco PDM never sees an administrator's password. Every administrator manages every
  directory. Ordinary users never log in.
- **The commands** run as the user `cisco-pdm`: as root, Cisco PDM refuses to open a database of another user.
- **The images** of CUCM's look are not part of Cisco PDM: Cisco Apps fetches them from the publisher. The pages work
  without them.
- **Refused logons at CUCM.** Each one counts toward locking the account. When CUCM refuses the password, Cisco PDM
  stops asking, then sends one request every 35 minutes.
- **Refused logins at Stalwart.** Stalwart bans an address after too many. When it refuses the app password, Cisco PDM
  tries again only once an hour, the service and the commands together. They note it in `stalwart-pause.json`: when this
  file cannot be written, they ask nothing of Stalwart.
- **What is logged**: who did what on the pages (with the names of the directories and sources they changed), the
  refused phones and why, the numbers that a change added to an additional directory or removed from it. Never a
  password, never a contact of a Stalwart address book.
- **Premium-rate numbers** in a source are pointed out. The real protection is the phones' calling search space.

## What the installer does

Cisco Apps runs `deploy/install.sh`, as root. In this order:

1. It stops before any change if the server does not run Debian 13, or if Cisco Apps is missing or older than level 8
   (`cisco-apps-update --require 8`). Once Cisco PDM is installed, it also stops while CUCM does not work in Cisco Apps:
   without it, the phones would lose their directories.
2. It creates the system user `cisco-pdm`.
3. It copies the code to `/opt/cisco-pdm/src`. It installs Cisco Apps' library and Cisco PDM in `/opt/cisco-pdm/venv`:
   their Python libraries come from PyPI. It links `/usr/local/bin/cisco-pdm`.
4. It creates `/var/lib/cisco-pdm`, the folder of the database.
5. It writes `/etc/cisco-pdm/config.toml` for the server's name, which Cisco Apps gives (`cisco-apps-update --host`). A
   file already there is kept, and its name too.
6. It writes the product file, `/etc/cisco-apps.d/cisco-pdm.toml`, and runs `cisco-apps-update`: the login then knows
   Cisco PDM, and **Navigation** lists it.
7. It installs `cisco-pdm.service`, enables it and restarts it. The file it replaces is kept as `cisco-pdm.service.old`.
8. It adds `www-data` to the group `cisco-pdm`, and writes the two Apache files. It restarts Apache only when these
   files or the group changed, after `apache2ctl configtest`. If Apache refuses the files, they are taken back.
9. It checks that the login answers (`cisco-pdm check --login`).

An Apache file or a product file that differs from Cisco PDM's is replaced, and kept as `.bak`: the login needs the ones
of this version.

It asks nothing. The Debian packages, Apache's modules, the two sites, their certificate and CUCM's images are Cisco
Apps': this installer never changes them, nor the files of the other applications.
