# Set up PDM

The examples use `svc.example.net` for the server and `cucm-pub.example.net` for the CUCM publisher. Put your own names
in their place.

## Before you begin

- Voice Apps is installed on the server and set up:
  https://github.com/darkponay/voice-apps, version 1.3.0 or later (its
  [Set up](https://github.com/darkponay/voice-apps/blob/main/docs/setup.md)).
- The CUCM account that is set there has the three roles that PDM needs: [CUCM setup](#cucm-setup), step 1. You can add
  them afterwards, but the phones wait until then.
- The phones can reach the server by its name, on port 80 (HTTP): `http://svc.example.net/pdm`. Their DNS server knows
  that name.
- The phones are desk phones (`SEP...`), registered to CUCM. Jabber and phones through Expressway (MRA) are refused.
- Optional: a Stalwart mail server, 1.0.3 or later, if you want its address books in the directories.

## Install

1. Open Voice Apps Administration, `https://svc.example.net/voice-apps/`, then **Software Upgrades > Install/Upgrade**.
2. Paste this link, then **Next**:

   `https://github.com/darkponay/voice-pdm`

3. The page says what it found. Click **Install**, and wait for "Installation Status" to say "Installation successful:
   Phone Directories Manager 0.3.0 is installed and running." (with the version you install). You may leave the page
   meanwhile: the installation goes on.

The first installation restarts Apache: every application of the server is unreachable for a few seconds.

PDM is then in the **Navigation** menu, as "Phone Directories Manager". Nothing else is to be done on the server, and
nothing is asked: the host's name, the login, the administrators, the connection to CUCM and the time zone are
Voice Apps'.

The same on the server's command line, as root: `voice-apps-install https://github.com/darkponay/voice-pdm`

(What the installer does: [reference](reference.md#what-the-installer-does). By hand, for development:
[develop](develop.md#install-by-hand).)

## First setup

1. Open `https://svc.example.net/`, choose "Phone Directories Manager" in **Navigation**, and log in with your CUCM
   account. The About page opens. "Last Successful CUCM Read: ... ago" says that PDM reads CUCM.
2. Open **System > Phone Settings**. Check these fields:

   | Field | What to set |
   |---|---|
   | Country of National Numbers | the country of the numbers written without a country code: `FR`, `BE`, `CH`... |
   | Dial Format | how CUCM routes the numbers: see [Dialing](#dialing) |
   | Outside Prefix | what the users dial first for an outside number, often 0 |
   | PDM Address for Phones | right by default: `http://svc.example.net/pdm` |

   ![Phone Settings: the address for the phones, the screen language and the dialing settings](images/phone-settings.png)

3. If you changed something: **Save**, then **Restart PDM to Apply**. The pages come back after a few seconds.
4. Do the rest of the [CUCM setup](#cucm-setup) below: the Directories button, dialing.
5. Open **Directory > Line Directory**. The list shows one directory per line number. Click a number, and give its
   directory a name and a source: [Give a directory its entries](use.md#give-a-directory-its-entries). One directory is
   enough for a first test.
6. On the server, see what the directory sync would write. Nothing is written, and no phone restarts:

   ```bash
   sudo -u voice-pdm voice-pdm directory-sync plan
   ```

7. Open **System > Directory Sync Jobs** and click **Start Processing**.

   **It restarts the phones**, as each one is given the directories of its lines: about 10 seconds for a SIP phone, 40
   for an SCCP one, and a call in progress may drop. Choose the time. Then PDM keeps the phones up to date by itself, at
   any time of the day.

   To begin with one phone only: [Try it on one phone](use.md#try-it-on-one-phone).
8. After the first phone of each model, the rest of that model waits. The Status box names that phone: check its screen,
   then click **Stop Processing** and **Start Processing**.

The help says the same on the pages: **Help > Contents**, "To begin".

## CUCM setup

### The account and the lines

1. **Give the account its roles.** PDM uses the CUCM account that is set in Voice Apps
   ([how to create it](https://github.com/darkponay/voice-apps/blob/main/docs/setup.md#cucm-setup)). Its access control
   group needs:

   | Role | What for |
   |---|---|
   | `Standard AXL API Access` | reading and writing CUCM's configuration (AXL) |
   | `Standard CCM Admin Users` | required with the next one |
   | `Standard SERVICEABILITY Read Only` | where the phones are registered (RisPort70) |

   The group `Standard CCM Super Users` already gives the first one.

   PDM writes to CUCM in two places, so the read-only role (`Standard AXL Read Only API Access`) is not enough:

   - an additional directory's IP Phone Service, when an administrator clicks **Publish to CUCM**, **Update in CUCM** or
     **Delete from CUCM**;
   - each line number's IP Phone Service and the phones' subscriptions to it: the directory sync, once an administrator
     has started it.

   Both are logged.
2. **Check two services** in Cisco Unified Serviceability: **Cisco AXL Web Service** is activated on the publisher
   (**Tools > Service Activation**), and **SOAP - Real-Time Service APIs** is running.
3. **Check the lines.** A line has a directory when its **External Phone Number Mask** gives a complete number: DN
   `7115` with the mask `+33199002627` gives `+33199002627`. `sudo -u voice-pdm voice-pdm report` lists the lines
   without one.

### What the Directories button shows

The phone's **Contacts** or **Directories** button shows CUCM's own list of the phone's Directories services: its lines'
directories, and the additional directories it is subscribed to, by name. With a single one, a Cisco 8845 opens it
directly. A 7900 phone shows its call history first.

1. Open **System > Enterprise Parameters**. **Services Provisioning** must be **Internal**, and so must it be where a
   phone or a Common Phone Profile sets its own. `voice-pdm check` names the phones that have another value.
2. Open **Device > Device Settings > Phone Services**. Keep the call history services enabled (Missed, Received and
   Placed Calls).
3. Disable `Corporate Directory` and `Personal Directory` there, unless you want them in the same list.

### Extension Mobility

During an Extension Mobility login, the phone lists the services of the user's device profile, not its own. The
directory sync does not write device profiles, so subscribe each one yourself, after the first pass:

1. Open **Device > Device Settings > Device Profile**, then the profile.
2. In **Related Links**, choose **Subscribe/Unsubscribe Services**.
3. Subscribe it to the services of its lines, and to the additional directories you want.

### Dialing

The entries hold `+33…` numbers, and that is what the phone dials. CUCM must route the numbers that begin with `+` from
the phones' calling search space. For example, a translation pattern `\+33.XXXXXXXXX` turns them into what your route to
the outside expects (`00XXXXXXXXX`, if the users dial 0 and then the national number).

If you prefer not to, set **Dial Format** to "Outside prefix, then the national number" on **System > Phone Settings**.
The phones then dial `0` and the national number (`00123456789`), and `0`, `00` and the country code for the other
countries.

An additional directory can be on many phones. Block the numbers you do not want them to dial (premium-rate numbers) in
their calling search space.

### The language of the phones

PDM's screens on a phone are in the language of its **User Locale** in CUCM: English, French, German or Spanish. There
is nothing to set in PDM, except **Default Screen Language** (**System > Phone Settings**), for the phones in another
language. The exact rule: [Phone languages](reference.md#phone-languages).

## Stalwart address books

Only if you have a Stalwart mail server. PDM has an account of its own on it, and reads only the address books that
their owners share with that account, read-only. It never sees a user's password. A Stalwart administrator does steps 1
to 4:

1. **Create PDM's account**, for example `voice-pdm@example.net`.

   If Stalwart takes its accounts from Active Directory, it is an AD user with a mail address in a hosted domain. Put it
   in no AD group that has a mail address: a member of such a group gets the owner's rights on the group's address
   books. If the login filter of Stalwart's LDAP directory requires a group, use one without a mail address. Then log in
   once with this account on Stalwart's web interface: Stalwart creates the account at that moment.
2. **Create an app password** with that account: **Account > Credentials > App Passwords**. Tick these permissions only
   (Stalwart's internal name in brackets):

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

   No "... Management" entry, and nothing that creates, modifies or removes. Give PDM's IP address as the only allowed
   one. If you reduce the account's role, do it after this step.

   Stalwart checks an app password itself, without Active Directory: PDM never needs the account's own password.
3. **Allow PDM's IP address** in Stalwart's allowed IPs, as Stalwart sees it (IPv4 or IPv6, a proxy?). Otherwise
   Stalwart may ban it: it does so after 100 failed logins in a day. Other people's attempts on this account count too,
   and so does an app password used from an address that it does not allow.
4. **Allow directory queries**: the Sharing setting `allowDirectoryQueries`, off by default. Without it, the owners
   cannot find PDM's account when they share. Every user can then look up the server's accounts, as in a global address
   list.
5. In PDM, open **System > Stalwart Servers**, then **Add New**. Fill in a short name (`mail`), the address
   (`https://mail.example.net`), the account and the app password, then **Save**. No restart is needed.
6. Click **Test Connection**. The page says what Stalwart answered.

   ![Stalwart Server Configuration: the server mail after a successful test, with no address book shared yet](images/stalwart-server.png)

7. **Each owner shares a book** with PDM's account, read-only, on Stalwart's web interface: **Account > Address Books**,
   the address book, **Sharing**.

Then add the book to a directory: [A Stalwart address book](use.md#a-stalwart-address-book).

## Check that it works

On the server, as root:

```bash
sudo -u voice-pdm voice-pdm check
```

Each line names what was tested. All is well when "Login", "AXL", "AXL SQL", "RisPort70" and "Database" answer, and no
line says "WARNING", "ERROR" or "error:".

```bash
curl -H 'Host: svc.example.net' 'http://127.0.0.1/pdm/phone/dir?name=SEP000000000000&d=33199002627'
```

The answer is a short XML text with "Access denied" (in the language of your CUCM): the server is not a phone, and is
refused as it must be. An error page of Apache would mean that the request did not reach PDM.

On a phone, after the directory sync has written it:

1. Press **Contacts** or **Directories**. The line's directory is in the list.
2. Open it. The contacts are listed, or "This directory is empty."
3. Dial one of them.

If something is wrong: [Troubleshoot](troubleshoot.md).

## Upgrade

The same as the installation, with the same link: **Software Upgrades > Install/Upgrade**, or, as root on the server,
`voice-apps-install https://github.com/darkponay/voice-pdm`. The page shows the version installed and the one it found.

- **What stays**: the settings, the directories, the state of the directory sync, `/etc/voice-pdm/config.toml` and your
  own Apache file (`zz-local.conf`).
- **What restarts**: PDM. Its pages do not answer for a few seconds, and nobody is logged out. The phones wait
  meanwhile. If the directory sync was writing a phone, PDM settles it as it starts
  ([how](directory-sync.md#a-restart-of-pdm-during-a-write)). Apache restarts only when PDM's Apache files changed:
  every application of the server is then unreachable for a few seconds.
- **If CUCM does not work in Voice Apps**, the installation stops before any change: the phones would lose their
  directories.
- **If the new version needs a newer Voice Apps**, the page says so, and nothing is changed:
  [upgrade Voice Apps](https://github.com/darkponay/voice-apps/blob/main/docs/setup.md#upgrade) first.
- **If the new version does not run**, the one before comes back by itself:
  [Backups and the way back](https://github.com/darkponay/voice-apps/blob/main/docs/reference.md#backups-and-the-way-back).

## Uninstall

1. **Stop the directory sync**: **System > Directory Sync Jobs**, **Stop Processing**. Otherwise it writes again what
   you delete in CUCM.
2. **In CUCM**, delete the IP Phone Services that PDM wrote: **Device > Device Settings > Phone Services**, the ones
   whose URL begins with `http://svc.example.net/pdm/phone/`. The phones' subscriptions go with them. CUCM restarts the
   phones that were subscribed. Without this step, the services stay in the phones' lists, and open nothing.
3. **On the server**, as root. These commands remove only what is PDM's: first its service, then its Apache files and
   its place in the menu, then its files and its user.

   ```bash
   systemctl disable --now voice-pdm                # stopped, and no longer started at boot
   site=$(voice-apps-update --site)                 # the sites' folders: <site>.d/ and <site>-ssl.d/
   rm -f /etc/apache2/$site.d/voice-pdm.conf /etc/apache2/$site.d/voice-pdm.conf.bak
   rm -f /etc/apache2/$site-ssl.d/voice-pdm-ssl.conf /etc/apache2/$site-ssl.d/voice-pdm-ssl.conf.bak
   rm -f /etc/voice-apps.d/voice-pdm.toml /etc/voice-apps.d/voice-pdm.toml.bak
   gpasswd -d www-data voice-pdm                    # Apache no longer opens PDM's socket
   apache2ctl configtest && systemctl restart apache2
   voice-apps-update                                # "Navigation" no longer lists PDM
   cp -a /var/lib/voice-pdm /root/voice-pdm.saved   # only if the database may be needed again
   chown -R root:root /root/voice-pdm.saved         # (its user's number may be given to another user)
   rm -f /etc/systemd/system/voice-pdm.service /etc/systemd/system/voice-pdm.service.old
   rm -rf /etc/systemd/system/voice-pdm.service.d   # your changes made with "systemctl edit voice-pdm", if any
   systemctl daemon-reload
   rm -f /usr/local/bin/voice-pdm
   rm -rf /opt/voice-pdm /etc/voice-pdm /var/lib/voice-pdm
   rm -rf /var/backups/voice-apps/voice-pdm         # Voice Apps' copy of the previous version and of its database
   userdel voice-pdm                                # and its group, voice-pdm (www-data left it above)
   ```

- **The database** goes with `/var/lib/voice-pdm`. It holds passwords (CUCM's account, the Stalwart servers'): keep a
  copy as private as the original. Only root can read `/root`.
- If `database.path`, in `/etc/voice-pdm/config.toml`, names another folder, copy or delete that database by hand.
- If you added lines for `/pdm/` to a file of your own (`zz-local.conf`), take them out.
- **What is shared stays**: Voice Apps, its Apache sites, CUCM's images, the other applications and the Debian packages.
- **In CUCM**, the account of Voice Apps stays.
