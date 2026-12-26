# Troubleshoot Cisco PDM

Search this page for the words you see. "..." stands for a name, a number or a reason. The pages say what is wrong in
their **Status** box.

## First checks

On the server, as root. The first line that fails says where to look.

```bash
systemctl status cisco-pdm --no-pager        # does the service run?
sudo -u cisco-pdm cisco-pdm check            # what it needs, one line each
curl --unix-socket /run/cisco-pdm/http.sock http://localhost/health   # its state: "ready": true when all is well
journalctl -u cisco-pdm -n 50 --no-pager     # its log, the last lines
systemctl status cisco-apps --no-pager       # the login page of every application
```

When all is well, `check` says no "WARNING", "ERROR" or "error:". On the pages, look at **Help > About** first: "Last
Successful CUCM Read" must be a few minutes old at most.

For one phone, `sudo -u cisco-pdm cisco-pdm phone SEP00AA00000001` lists the directories it may open.

Without the command line: **System > Installed Applications**, on Cisco Apps Administration, says whether Cisco PDM
runs.

## The pages do not open

A refused page has a heading, for example "This page is not available now." Search for the sentence under it, or for
the heading when there is no sentence.

| What you see | Why | What to do |
|---|---|---|
| The browser finds nothing at `https://svc.example.net/` | Apache or the server is stopped | `apache2ctl configtest`, then `systemctl restart apache2` |
| "The common login of this server does not answer", or `cisco-apps does not answer on ...` from `cisco-pdm check` | Cisco Apps' service is stopped: nobody can open the pages. The phones go on with the last settings | `systemctl restart cisco-apps`; its log: `journalctl -u cisco-apps` |
| Apache's "Service Unavailable" at `/pdm/` | Cisco PDM's service is stopped. The phones have no directory meanwhile | `systemctl restart cisco-pdm`, then the first checks above |
| The login page comes back again and again | Cisco PDM's Apache file is not the one of its installer | [Install it again](setup.md#install), with the same link |
| "cisco-pdm is not among the applications of this server now" | Cisco PDM was installed or upgraded a moment ago, or its product file, `/etc/cisco-apps.d/cisco-pdm.toml`, is missing or wrong | Wait a minute. If it stays, install it again, with the same link |
| "HTTPS only." | The request did not come through Cisco PDM's Apache file for HTTPS, or that file was changed. Or Cisco PDM listens on a TCP address, and Apache's address is not in [`web.trusted_proxies`](reference.md#configuration-file) | Open `https://svc.example.net/pdm/`. If it stays, install it again, with the same link |
| "Form refused (wrong origin)." | The address in the browser is not the one of `web.admin_base_url`: another name, or the IP address | Open the pages with the server's exact name: `cisco-apps-update --host` prints it |
| "The attempted action was a violation of security protocols and will not be allowed. ..." | The page was opened before your last login | Load the page again |
| "Form refused (expired page)." when you log out | The same | "click here", on this page, opens the About page: log out there |
| "This form was already sent, or its page is too old: nothing was done again. ..." | A second click, or a page open for hours | Check the page as it is now, then try again if needed |
| "The service is starting: reload the page in a minute." | CUCM has not been read yet | Wait. If it lasts: [Cisco PDM does not read CUCM](#cisco-pdm-does-not-read-cucm) |
| "The rights cannot be checked: the list of administrators could not be read from CUCM for 15 minutes" | CUCM does not answer Cisco Apps. Your session is still there | [Cisco Apps' table on CUCM](https://github.com/darkponay/cisco-apps/blob/main/docs/troubleshoot.md#cucm) |
| "The requested page does not exist." | The address is not one of Cisco PDM's: an old bookmark, for example | "click here", on this page, opens the About page |
| "An error has occurred" | Cisco PDM made a mistake: its log says which one | `journalctl -u cisco-pdm -n 50 --no-pager`. Load the page again; if it stays, `systemctl restart cisco-pdm` |
| "Not Found" at `/pdm/` | `web.admin_base_url` is empty in `/etc/cisco-pdm/config.toml`: there are no pages then | [Set it](reference.md#configuration-file), then `systemctl restart cisco-pdm` |
| Your password is refused, nobody can log in | The login page is Cisco Apps' | [Its own table](https://github.com/darkponay/cisco-apps/blob/main/docs/troubleshoot.md#nobody-can-log-in) |
| CUCM's images are missing | They are Cisco Apps' | [Its own table](https://github.com/darkponay/cisco-apps/blob/main/docs/troubleshoot.md#images-of-cucm) |

## The service does not start

`journalctl -u cisco-pdm -n 50 --no-pager` shows a line that begins with `error:`. When the mistake is in the
configuration file, `sudo -u cisco-pdm cisco-pdm check` shows it too.

| What you see | Why | What to do |
|---|---|---|
| `configuration file not found: ...` | `/etc/cisco-pdm/config.toml` is missing | Install it again, with the same link: the installer writes it |
| `...: invalid TOML: ...` | The file is not well written: a quote is missing, for example | Correct the line that the message names |
| `unknown setting(s) in [web]: ...`, or `unknown section or setting at top level: ...` | A name is misspelled: an unknown name is refused | Correct it: [the settings](reference.md#configuration-file) |
| `web.admin_base_url must be an https:// address such as ...` | This address begins with `http://`, or is not complete | Write it as `https://svc.example.net/pdm` |
| `cannot open the database ...`, or `cannot create the database folder ...` | The service cannot write in the folder of `database.path`. It may write in `/var/lib/cisco-pdm` only. (`cisco-pdm check` does not have this limit: it may say "OK") | Put `/var/lib/cisco-pdm/cisco-pdm.db` back in `database.path`. For another folder: make the user `cisco-pdm` its owner, then `systemctl edit cisco-pdm`, and write `[Service]` and `ReadWritePaths=/the/folder` on two lines |
| `... was created by a newer version of Cisco PDM` | An older version was installed over a newer one, and the newer one changed the database | Install the newer version again |
| `run cisco-pdm as the owner of ...`, from a command | The command was run as root. The files it leaves could stop the service | `sudo -u cisco-pdm cisco-pdm check` |
| `cannot read /etc/cisco-pdm/config.toml: Permission denied`, from a command | The command was run by another user | The same |

After a correction: `systemctl restart cisco-pdm`.

A warning `config.toml still sets ...` stops nothing. The setting is ignored: it is on the pages, or on Cisco Apps
Administration for what every application shares. Remove it from the file.

## The phones

The texts below are the English ones. A phone shows them in French, German or Spanish if its User Locale says so.

| What the phone shows | Why | What to do |
|---|---|---|
| "Access denied": "This phone may not use this service." | Cisco PDM refused the phone | The log says why: [next table](#access-denied) |
| "Service unavailable": "The service is starting. Try again in a moment." | CUCM has not been read yet | Wait a minute, then [Cisco PDM does not read CUCM](#cisco-pdm-does-not-read-cucm) |
| "Service unavailable": "Cisco PDM cannot reach CUCM. Try again later." | CUCM does not answer, or an additional directory's subscriptions were not read for one hour | [Cisco PDM does not read CUCM](#cisco-pdm-does-not-read-cucm) |
| "Service unavailable": "Try again in a moment." | CUCM took too long to say who is logged in on the phone | Try again |
| "Directory deleted": "This directory no longer exists." | An administrator deleted it | In CUCM, unsubscribe the phone from its service, or delete the service |
| "No contacts": "This directory is empty." | The directory has no source, or its sources give nothing | [Give it its entries](use.md#give-a-directory-its-entries) |
| `No contact matches "...".` | The search found nothing | Press Back |
| Any other error, or nothing opens | The phone does not reach the server | The phone must resolve `svc.example.net` and reach its port 80. The start of the Service URL must be **Cisco PDM Address for Phones** |
| A number does not dial | CUCM does not route `+33…`, or not from this phone's calling search space | [Dialing](setup.md#dialing) |

### Access denied

```bash
journalctl -u cisco-pdm --since "10 minutes ago" | grep SEP00AA00000001
```

| What the log says | Why | What to do |
|---|---|---|
| "refused SEP... from ...: unknown-device" | CUCM gave no registration for this phone | Check in **Device > Phone** that it is registered. A new phone: wait for the next read, 10 minutes at most |
| "...: not-registered" | CUCM shows the phone, but not registered | Check it in **Device > Phone** |
| "...: ip-mismatch" | The request did not come from the phone's address | A NAT or a proxy is between the phone and the server: remove it |
| "...: shared-ip" | Several registered phones have the same address | The same; `cisco-pdm check` names them. If it is an Expressway-C, add it to **Expressway-C Addresses**: its phones then count as MRA (next line) |
| "...: mra-rejected" | The phone is registered through Expressway | Nothing: it is refused on purpose. To accept it: **Phones Through MRA** ([Settings](reference.md#phone-settings)) |
| "...: no-data" | The registrations could not be read for one hour | [Cisco PDM does not read CUCM](#cisco-pdm-does-not-read-cucm) |
| "refused SEP...: not a desk phone (phones.device_prefixes)" | Its name does not begin with a prefix of **Device Name Prefixes** | Add the prefix, if it is a desk phone |
| "SEP... refused for ...: not subscribed in CUCM" | The phone is not subscribed to the additional directory's service | Subscribe it, then **Refresh** on the directory's page |
| "SEP... refused for ...: Extension Mobility profile ... not subscribed in CUCM" | During a login, the device profile counts | Subscribe the device profile |
| "SEP... asked for directory ..., which it may not see" | The line is not on this phone, as CUCM was last read | A new phone or line: wait for the next read, 10 minutes at most. A line taken off: the directory sync removes the subscription |

### The directory is not in the phone's list

1. `sudo -u cisco-pdm cisco-pdm check`: the line "Provisioning" must not say "WARNING". Otherwise set **Services
   Provisioning** to **Internal**: [What the Directories button shows](setup.md#what-the-directories-button-shows).
2. **For a line directory**: `sudo -u cisco-pdm cisco-pdm directory-sync plan --device SEP00AA00000001` says if the
   phone is still to be written, or held and why: [Held phones](#held-phones-and-services).
3. **For an additional directory**: its page, under **Subscriptions in CUCM**, lists the phones that have it. A phone
   just subscribed shows it after **Apply Config** on the phone's page in CUCM, or a restart.
4. **During an Extension Mobility login**, the list is the device profile's. Subscribe it:
   [Extension Mobility](setup.md#extension-mobility).
5. **The line has no number**: `sudo -u cisco-pdm cisco-pdm report` says "no +E.164 number", and why (no External Phone
   Number Mask, or a mask that cannot be used).

**An old name** stays in the list when the phone still has its copy. For a line directory, the directory sync rewrites
it. For an additional directory, use **Update Subscriptions** on the service's page in CUCM.

### The screens are in the wrong language

`sudo -u cisco-pdm cisco-pdm phone SEP00AA00000001` prints the language of the phone's screens, and where it comes from.
The rule: [Phone languages](reference.md#phone-languages).

- The User Locale was changed in CUCM: wait for the next read, 10 minutes at most.
- `check` says "Cisco PDM has no screens in ...": the phones with this locale show the **Default Screen Language**.
- The log warns "phone SEP... asks in de ... but its CUCM User Locale gives fr ...: its screens follow CUCM": the phone
  and Cisco PDM do not agree on the locale. Check the phone's User Locale in CUCM. If Cisco PDM is wrong, please report
  it.

## Cisco PDM does not read CUCM

The pages and `sudo -u cisco-pdm cisco-pdm check` say it. CUCM's settings are on Cisco Apps Administration, **System >
CUCM Settings**. Cisco PDM takes a change there within 30 seconds, without a restart. Meanwhile the phones go on for one
hour, with the last addresses read. After that, they get "Access denied".

| What you see | Why | What to do |
|---|---|---|
| "CUCM is not set up yet..." | Cisco Apps does not know CUCM | Set it up on Cisco Apps Administration |
| "cisco-apps does not give CUCM's account: cucm_password = true is missing in ..." | The product file was changed by hand | Install Cisco PDM again, with the same link |
| "CUCM refuses the password of the account ... (locked?): Cisco PDM no longer reads CUCM and will try again at ..." | The account is locked, or its password changed in CUCM | [See below](#cucm-refuses-the-password) |
| "HTTP 401: CUCM refused the API user (wrong password or unknown user)" | The same | The same |
| "HTTP 403: CUCM accepted the API user but it lacks a role" | A role is missing | [CUCM setup](setup.md#the-account-and-the-lines), step 1 |
| "cannot reach CUCM: ..." | The network, a firewall, or CUCM's certificate | Check TCP port 8443 from this server, then **Test Connection** on CUCM Settings |
| `check` stops at "RisPort70" | SOAP - Real-Time Service APIs does not run, or a role is missing | [CUCM setup](setup.md#the-account-and-the-lines), steps 1 and 2 |
| "WARNING: ... is used by ... registered phones" | These phones are behind one address, and are refused | If it is an Expressway-C, add it to **Expressway-C Addresses** |

A certificate that is not trusted:
[Cisco Apps](https://github.com/darkponay/cisco-apps/blob/main/docs/troubleshoot.md#cucm).

### CUCM refuses the password

Every refused logon counts toward locking the account. So Cisco PDM stops reading CUCM, then sends one request every 35
minutes.

1. In CUCM, open **User Management > Application User**, the account, then **Edit Credential**: it says whether the
   account is locked.
2. **It is locked.** CUCM's "Default Credential Policy" locks an account after 5 wrong passwords in 30 minutes, for 30
   minutes: Cisco PDM goes on by itself afterwards. With "Enhanced Security Credential Policy", it is 3 in 15 minutes,
   and an administrator must unlock it.
3. **Its password changed.** Save the new one on Cisco Apps Administration, **System > CUCM Settings**. Cisco PDM takes
   it within 30 seconds.
4. Then run `sudo -u cisco-pdm cisco-pdm check` once. If it is refused again, do not run any other command for 35
   minutes.

## Sources and additional directories

A source that cannot be read is "in error" on its page, with a note that says why. It keeps its entries, except where
the note says that they were deleted.

| What you see | What to do |
|---|---|
| "CUCM could not be read (...): the previous entries are kept." | [Cisco PDM does not read CUCM](#cisco-pdm-does-not-read-cucm) |
| "Partition ... not found in CUCM: renamed or deleted? ...", "LDAP directory ... not found in CUCM: renamed or deleted? ..." | Open the source, check its new name, then **Save** |
| "The source no longer gives any entry: the previous entries are kept. ..." | Check the source's form with **Preview**. To empty it, delete it |
| "This source was saved by another version of Cisco PDM: ..." | Delete the source, and add it again |
| "... lines of the file were skipped." | The page gave the reasons after the import: correct the file and import it again |
| "File refused: ..." | The file is empty, larger than 5 MB, has more than 20,000 lines, or no usable contact: [CSV files](reference.md#csv-files) |
| "line ...: “...” is not of the form Name;Number or Name;Number;type" | Correct that line. Nothing was saved |
| "Update failed. This source was changed meanwhile by ..." | Another administrator saved it first. Compare, then **Save** again: yours replaces theirs |
| "The request is too large." | The file has more than 5 MB: cut it in two sources |
| "... was changed since the question was shown: it was not deleted. ..." | Another administrator changed it, or its sources. The page shows it as it is now: check it, then delete it again |
| A name is not the one of your source | An earlier source has the same number: [change their order](use.md#change-order-or-remove-a-source) |

**The CUCM service of an additional directory:**

| What you see | What to do |
|---|---|
| "CUCM refuses to write for the account ...: it needs the role “Standard AXL API Access”." | [CUCM setup](setup.md#the-account-and-the-lines), step 1 |
| "CUCM is not answering yet: the operation goes on; ..." | Wait, then load the page again |
| "No clear answer from CUCM (...): check below whether the service was published." | Click **Refresh** under **CUCM Service** on the same page, before you try again: a published service has a group of its own, **Phone Service** |
| "This service changed in CUCM since the page was shown (name or state): nothing was written. ..." | Check the service, then try again |
| "CUCM now has another service that opens “...”, which the question did not name: ..." | Nothing was deleted. Click **Delete** again: the question names every service |
| "More devices are subscribed to “...” than the question said. ..." | Nothing was deleted: CUCM would restart these phones. Click **Delete** again: the question counts them |
| "Its URL no longer opens this directory (...)" | In CUCM, put the **Service URL** shown on this page back on the service. If its new URL is the right one, use **Update Subscriptions** on the service's page |
| "Its Service Type is not “Directories”: ...", "Its Service Category is not “XML Service”.", "Its URL is not Cisco PDM's: ..." | **Update in CUCM** puts Cisco PDM's values back |
| "none: no CUCM phone service opens this directory, it is on no phone" | **Publish to CUCM** |

## Settings

| What you see | What to do |
|---|---|
| "Update failed. This configuration was changed by another administrator while this page was open. ..." | The page shows their values: make your changes again |
| "Some saved settings are not in use yet: ..." | Click **Restart Cisco PDM to Apply** |
| "The saved settings do not give a valid configuration..." | Cisco PDM goes on with those it has. **Saved Settings That Cannot Be Used** lists the saved values: correct the fields on their page, then **Save** |
| "Cisco PDM was not restarted: it could not start with the saved settings." | The same: correct the settings first |
| "Cisco PDM cannot restart by itself here: ..." | `systemctl restart cisco-pdm` on the server |
| "...: not a server of this CUCM cluster (Cisco Unified CM Administration > System > Server). ..." | Type the RisPort70 nodes as CUCM names them |
| "These nodes cannot be used (...): ..." | Check their names, their certificates, and the service SOAP - Real-Time Service APIs on them |
| `check` says "Phone URLs WARNING: they reach ... characters ..." | 7900 phones cut long addresses: use a shorter host name |

## The directory sync

Look at **System > Directory Sync Jobs**: the Status box says if the job stopped itself. Then click the first Job Id:
**Held Items** says what waits, and why. How it works: [Directory sync](directory-sync.md).

**"Directory sync stopped by Cisco PDM at ..."**: the job met a surprise. Nothing more is written until you start it
again. [How to clear a brake](directory-sync.md#the-brakes).

**"Stopped by install"**: the database was moved, or the job did not run for 24 hours, or CUCM's publisher changed.
Check that no other Cisco PDM writes to this CUCM, then **Start Processing**:
[why](directory-sync.md#the-installation-and-the-heartbeat).

### Held phones and services

| Held Items says | What to do |
|---|---|
| "first phone written: SEP...; check its screen, then Start (the rest of the model waits until then)" | Check that phone, then **Start Processing** |
| "written ... times in 24 hours ..." | Something undoes what Cisco PDM writes: Self Care, or a change in CUCM. Find it, then **Start Processing** |
| "... got a SOAP fault (...): tried once more after the next Start" | Correct what CUCM's text says, then **Start Processing** |
| "written ... ago: waits (60 minutes at least between two writes of a phone)", "not registered: waits for the next run or pass ...", "CUCM changed since the read ...", "... subscriptions remain ...", a removal waiting | Nothing: a later pass does it |
| "left out on System > Phone Settings" | Nothing, or take it off **Devices Left Out of Directory Sync** |
| "a device profile: only phones are written ..." | Subscribe it by hand: [Extension Mobility](setup.md#extension-mobility) |
| "an Extension Mobility login is active" | Nothing: it is written after the logout |
| "... service parameter rows (an update would delete them)", "... Service URL buttons: a round trip of buttons is untested" | Subscribe this phone yourself in CUCM: **Device > Phone**, then **Subscribe/Unsubscribe Services** |
| "stale copy of service ...: Update Subscriptions on it in CUCM first" | Do it on that service's page in CUCM |
| "service ... needs an update ... and has ... subscription rows" | Its address changed: in CUCM, put [the right Service URL](directory-sync.md#what-it-writes) on the service's page, save, then **Update Subscriptions**. Its name changed: [Names](directory-sync.md#names) |
| "no service added while service ... has Cisco PDM's description for it: correct or delete it in CUCM first" | Delete the service that is too many |
| "a second service of Cisco PDM's for ..., kept: ... Service URL ... (bind ... to service ... in CUCM first)" | In CUCM, point these Service URL buttons to the other service it names |
| "its service ... points to another host than web.phone_base_url ..." | Another Cisco PDM writes to this CUCM, or **Cisco PDM Address for Phones** changed: correct the wrong one |

A service is named by the first 8 characters of its uuid. In CUCM, the uuid is in the address of the service's page
(`key=...`). `cisco-pdm directory-sync plan` names the number of each service that it would write.

### When a button is refused

**Start Processing** and **Activate Selected** are refused with a text that says why:

| Start Processing says | Activate Selected says | What to do |
|---|---|---|
| "CUCM is not set up yet in Cisco Apps Administration: the job was not started" | "CUCM is not set up yet in Cisco Apps Administration: no pass was run" | Set CUCM on Cisco Apps Administration, **System > CUCM Settings** |
| "web.phone_base_url is not set: the phones would not reach Cisco PDM. The job was not started" | "web.phone_base_url is not set: the phones would not reach Cisco PDM. No pass was run" | **System > Phone Settings**, Cisco PDM Address for Phones, then **Restart Cisco PDM to Apply** |
| "CUCM refused Cisco PDM's password: save the right one in Cisco Apps Administration (System > CUCM Settings) first" | "CUCM refused Cisco PDM's password: save the right one in Cisco Apps Administration (System > CUCM Settings) first; no pass was run" | [CUCM refuses the password](#cucm-refuses-the-password) |
| "the pass in progress ends after SEP...: Start again in a moment" | "the pass in progress ends after SEP...: no other pass was run" | Wait for the pass to end, 3 minutes at most after a Stop |
| "a command-line run is writing: the job was not started" | "a command-line run is writing: no pass was run" | Wait for that run to end |
| (it is what lifts the brake) | "the job stopped itself (see why on this page): Start Processing once you know why; no pass was run" | [Clear the brake](directory-sync.md#the-brakes) |
| (it is what starts it again) | "the job was stopped by the installation check (see why on this page): Start Processing once you know why; no pass was run" | [The installation and the heartbeat](directory-sync.md#the-installation-and-the-heartbeat) |
| | "the job is stopped in this process only (its Stop could not be stored): Stop Processing again first; no pass was run" | Click **Stop Processing** again |
| | "a pass asked by Activate Selected has not ended yet: no other pass was run" | Wait for it to end |

With no box checked, or only runs already executed, Activate Selected runs nothing, and the Status box says so. A pass
asked while a command-line run holds the writers' lock is not run (Last Error says so), nor is it after a restart of
Cisco PDM.

### When a command is refused

`apply` and `restore` say `error: <text>: nothing sent` and end with 2:

| The text | What to do |
|---|---|
| "--confirm ...: a digest is 12 hex characters, as this command prints it" | Copy the digest again |
| "CUCM is not set up yet: ..." | Set CUCM on Cisco Apps Administration, **System > CUCM Settings** |
| "the directory sync job's pass is writing, or another command-line run is (its lock, line-services.lock, is taken): try again once it ended" | Wait, or `cisco-pdm directory-sync stop` |
| "the directory sync job is started: Stop the job on System > Directory Sync Jobs, or with cisco-pdm directory-sync stop, first" | Stop the job |
| `the job's write SEP... of <time> is not settled (a restart of Cisco PDM cut it): Cisco PDM settles it when it starts, whatever the job's state (if it could not then: at its next start, or the job's first pass once started); a write from here would change what it is compared with` | `systemctl restart cisco-pdm` |
| "the local service does not answer /health (is cisco-pdm running?): whether CUCM refuses its password, and whether the saved settings are applied, is not known" | `systemctl status cisco-pdm` |
| "the service's CUCM jobs are paused or stopped (...): CUCM refused its account's password, and one more logon could lock it; save the right one on Cisco Apps Administration (System > CUCM Settings) first" | [CUCM refuses the password](#cucm-refuses-the-password) |
| "saved settings not applied yet: Restart Cisco PDM to Apply first" | Click **Restart Cisco PDM to Apply** on the settings page |
| "cannot read CUCM (...)" | `cisco-pdm check` |
| "SEP... is left out on System > Phone Settings (Devices Left Out of Directory Sync): Cisco PDM never writes it" (`restore`) | Take the device off that list first |
| "the run file ... cannot be read (...)", or that it cannot give that phone's list (`restore`) | Check the file's name and the device |
| "the list SEP... gets back from ... is not the one shown (digest ...): run it without --confirm to see it and its digest" (`restore`) | Do what it says |

"saved settings not applied yet" means that the settings the plan reads, "Cisco PDM Address for Phones", "Device Name
Prefixes" and "Country of National Numbers", or "Devices Left Out of Directory Sync", differ from the running service's.
The two other settings of the job never refuse `apply`.

`plan` refuses in the same way ("...: nothing read") while CUCM is not set up, and while CUCM refuses the password. It
only warns for the rest.

After CUCM refused the password to one of these commands, it says "do not run any cisco-pdm command that contacts CUCM
for the next 35 minutes": every refused logon counts toward locking the account.

## Stalwart

| What you see | Why | What to do |
|---|---|---|
| "Stalwart “...” refuses Cisco PDM's connection (...): its app password was refused. ..." | The app password is wrong, expired or deleted | Make a new one ([Stalwart address books](setup.md#stalwart-address-books), step 2) and save it on **System > Stalwart Servers** |
| "app password wrong, expired or deleted" | The same | The same |
| "Cisco PDM's address is not allowed for this app password, or the server banned it (Blocked IPs), or the account may not log in" | As it says | In Stalwart: the app password's allowed IP, then **Blocked IPs**, then the account |
| "too many failed logins: the server banned Cisco PDM's address (Blocked IPs)" | Stalwart banned the address | Take it off **Blocked IPs**, and add it to the allowed IPs ([step 3](setup.md#stalwart-address-books)) |
| "This address book is no longer shared with Cisco PDM (or was deleted in Stalwart): its entries were deleted. ..." | Its owner stopped sharing it | Delete the source, or ask the owner to share it again |
| "This address book is shared with more rights than reading (...): Cisco PDM does not read it. ..." | The owner gave the right to change it. The entries stay as they were last read | Ask the owner to share it read-only |
| "The Stalwart server “...” no longer exists in Cisco PDM ..." | The server was deleted | Add it again with the same name, or delete the source |
| "cannot write ...stalwart-pause.json ...: nothing is sent, ..." | Cisco PDM notes a refused login in this file, and asks nothing of Stalwart without it | Begin the commands with `sudo -u cisco-pdm`. The file must belong to `cisco-pdm` |
| The owner does not find Cisco PDM's account | Directory queries are off | [Stalwart address books](setup.md#stalwart-address-books), step 4 |

After a refused login, Cisco PDM tries again once an hour at most. A new app password, saved on the server's page, ends
the wait. If you corrected the cause in Stalwart: `sudo -u cisco-pdm cisco-pdm stalwart reset`.

## Commands

| What you see | What to do |
|---|---|
| `run cisco-pdm as the owner of ...`, `cannot read /etc/cisco-pdm/config.toml: Permission denied` | Begin the command with `sudo -u cisco-pdm` |
| A file cannot be read | The user `cisco-pdm` has no right on your folder: use `-` and `< file` ([Commands](use.md#commands)) |

## Installation and upgrade

These messages are in the "Installation Log" of the page "Installation Status". `error:` says what stopped the
installation, `WARNING:` what is still to be done.

| What you see | Why | What to do |
|---|---|---|
| "... needs cisco-apps level 8: upgrade Cisco Apps first.", "install or upgrade cisco-apps to level 8 first" | Cisco Apps is missing, or too old. Nothing was changed | [Upgrade Cisco Apps](https://github.com/darkponay/cisco-apps/blob/main/docs/setup.md#upgrade), then install Cisco PDM again |
| "CUCM must work in cisco-apps first (above): without it, the phones would lose their directories. Nothing was changed" | The new version cannot read CUCM with the settings of Cisco Apps | Correct **System > CUCM Settings** on Cisco Apps Administration, then install again |
| "CUCM is not set up yet on Cisco Apps Administration: until then the phones have no directory" | It is installed, but Cisco Apps does not know CUCM yet | Set CUCM up on Cisco Apps Administration |
| "Cisco PDM is installed for ... (web.admin_base_url in ...), not ...: to move it, edit web.admin_base_url there first" | The installer was run by hand with another `--host` | Leave `--host` out. To change the name: [Configuration file](reference.md#configuration-file) |
| An error of `pip` | The server cannot download the Python libraries from PyPI | Let it reach `pypi.org` and `files.pythonhosted.org`, port 443, then install again |
| "Cisco PDM did not start (above: its last log lines; systemctl status cisco-pdm)" | The service stops by itself. The lines above this message say why | [The service does not start](#the-service-does-not-start) |
| "Apache refused Cisco PDM's snippets (above): they were taken back, apache2 was not restarted" | Apache does not accept its configuration with Cisco PDM's two files. The other applications go on | The lines above this message name the file and the line. A file of your own in the same folder, such as `local.conf`, may be the cause: correct it, then install again |
| "Apache refuses its configuration (above; not Cisco PDM's snippets: unchanged): apache2 was not restarted" | Another file of Apache is wrong | `apache2ctl configtest` names it. Correct it, then install again |
| "... a ServerAlias of theirs must name ..." | The server's name in Cisco Apps is not the one of `web.admin_base_url` | If the server changed its name, correct `web.admin_base_url` in `/etc/cisco-pdm/config.toml`, then install again |
| "cisco-apps-update failed (above)" | Cisco Apps could not add Cisco PDM to the login and the menu | Correct what the lines above it say, then run `cisco-apps-update` |
| "the shared login does not answer Cisco PDM (above): systemctl status cisco-apps" | It is installed, but Cisco Apps' service is stopped, or does not know Cisco PDM yet | `systemctl status cisco-apps`, then `cisco-apps-update`, then the first checks above |

Refusals of a link, "Interrupted", the way back to the previous version:
[Cisco Apps](https://github.com/darkponay/cisco-apps/blob/main/docs/troubleshoot.md#installation-and-upgrade).

## Logs

```bash
journalctl -u cisco-pdm -f              # as it comes: the pages, the phones refused, CUCM, the directory sync's job
journalctl -u cisco-pdm --since today   # today's
journalctl -t cisco-pdm-cli             # what directory-sync apply, restore and stop wrote
journalctl -t cisco-apps-install        # the installations and upgrades: who asked, how each one ended
```

| Line | Meaning |
|---|---|
| `directory index loaded: ... directories` | the directories are ready |
| `CUCM is not set up yet in cisco-apps ...: nothing is read, and the phones wait` | set CUCM up |
| `CUCM refused the API user's password (account locked, or password changed?): nothing is sent before ...` | [CUCM refuses the password](#cucm-refuses-the-password) |
| `CUCM accepts the API user's password again` | the reads go on |
| `inventory refresh failed: ...` | CUCM did not answer one read: tried again 30 seconds later |
| `restarting: ...` | **Restart Cisco PDM to Apply**, or another CUCM publisher |
| `line services: ...` | the directory sync: [its lines](directory-sync.md#logs-check-and-health) |

What the log never holds: [Passwords and security](reference.md#passwords-and-security).
