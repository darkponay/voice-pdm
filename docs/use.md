# Use PDM

The pages, what you do with them, then the commands of the server. The first settings are in [Set up](setup.md#first-setup).

## The pages

Open `https://svc.example.net/pdm/`, or choose "Phone Directories Manager" in **Navigation**, then **Go**. The login is
[the one of every application of the server](https://github.com/darkponay/voice-apps/blob/main/docs/use.md#the-login).
The pages look and work like CUCM's own administration pages, in English. Each page has its help: **Help > This Page**.

| Menu | What it is for |
|---|---|
| **System > Stalwart Servers** | the mail servers whose address books PDM may read |
| **System > CUCM Refresh Settings** | how often PDM reads CUCM |
| **System > Phone Settings** | how the phones reach PDM, dial, and show the entries |
| **System > Directory Sync Jobs** | the job that puts the line directories on the phones: start, stop, follow |
| **Directory > Line Directory** | one directory per number of a line |
| **Directory > Additional Directory** | directories for many phones: suppliers, emergency numbers... |
| **Directory > Stalwart Address Book** | the address books shared with PDM; only once there is a Stalwart server |
| **Help > Contents**, **Help > This Page** | the online help, in a window of its own |
| **Help > About** | the page that opens first: the version, when CUCM was last read, your previous login |

The **Status** box, at the top of each page, says what the last action did and what is wrong.

- Every administrator manages every directory.
- A menu item opens a **Find and List** page, 50 records per page. Its search row takes a field, a condition and a text.
- A directory's page is laid out as CUCM's Phone Configuration. **Association**, on the left, lists its sources, as a
  phone's lines. Its own settings are on the right, or below in a narrow window.
- The times are in the time zone set on Voice Apps Administration.

The pictures in these documents show made-up data, with simple icons in place of CUCM's.

## Give a directory its entries

A directory has no entries of its own: its **sources** fill it. The steps are the same for a line directory and for an
additional directory:

1. Open the directory: **Directory > Line Directory** or **Directory > Additional Directory**, then click it.
2. In **Association**, click **Add a New Source**.
3. Choose the **Source Type**, then **Next**.
4. Fill in the form (the types are below), then **Save**.
5. The directory's page shows its contacts, exactly as the phones list them. The phones have them within 5 seconds.

   ![Directory Configuration: the directory Office 20A, its three sources and its twelve contacts](images/line-directory.png)

| You have | Source Type |
|---|---|
| a file: an Outlook, Google or phone export, or a list | [CSV File](#a-csv-file) |
| a few numbers to type or to paste | [Manual Entries](#typed-entries) |
| extensions, by partition in CUCM | [CUCM Lines](#cucms-lines) |
| colleagues, from CUCM's end users (LDAP) | [CUCM Users](#cucms-users) |
| an address book on a Stalwart mail server | [Stalwart Address Book](#a-stalwart-address-book) |

Numbers may be written as you like: `01 99 00 26 27`, `+33 1 99 00 26 27`, or a short internal number (6 digits at
most).

### A CSV file

Choose the file, then **Save**. With a header row, PDM finds the name and the phone columns by itself. Without one, each
line is `Name;Number` or `Name;Number;type`. The page says how many lines were skipped, and why.
[The exact format](reference.md#csv-files).

To replace the contacts later: open the source, choose the new file in **Replace with the File**, then **Save**.

### Typed entries

One entry per line, `Name;Number` or `Name;Number;type` (mobile, home or work):

```
Emergency;112
Reception;7000
Smith Jane;01 99 00 26 27;work
```

You can paste two columns from a spreadsheet. Lines that start with `#` are ignored. When a line cannot be used, nothing
is saved: the page keeps your text and lists the lines to correct. To change the entries later, open the source and
change the text.

### CUCM's lines

One entry per directory number (DN) of the partitions you check. PDM computes it from CUCM, and keeps it up to date
every 10 minutes.

1. Check the **Partitions**. `<None>` is the DNs without a partition.
2. **Dialed Number**: "The DN" when the phones reach these partitions through their calling search space, else "The
   external number" (the External Phone Number Mask applied to the DN).
3. **Name Template**: how each entry is named. The default takes the line's Alerting Name, else its Display, else its
   Line Text Label. **Available Fields** lists the others, with an example from your CUCM.
4. **Corrections**, if needed, one per line: `7101;Reception 20A` renames an entry, `7199;-` hides one. The number is
   the DN, or the dialed number as the preview shows it.
5. **Preview** shows the entries as the phones will list them, and the corrections that match no entry. Nothing is
   saved.

   ![Source Configuration: a CUCM Lines source with its partition, its two corrections and its preview](images/source-cucm-lines.png)

6. **Save**.

### CUCM's users

The active users of the LDAP directories you check, and CUCM's local users if you check them. It is computed and kept up
to date like CUCM Lines.

1. Check the **LDAP Directories**, or **All LDAP directories** (also those added later).
2. Check the **Numbers**: Telephone Number, Mobile Number, Home Number, Lines. **Mobile and home numbers are personal**:
   everybody who can open the directory on a phone can read them. The log keeps who checked them.
3. For Lines, check their partitions and choose the **Dialed Number for Lines**.
4. Name Template, Corrections, Preview, **Save**: as for CUCM's lines.

### A Stalwart address book

**Set up a server first**: [Stalwart address books](setup.md#stalwart-address-books). Then:

1. Open **Directory > Stalwart Address Book**, then **Refresh**. The book is in the list, once its owner has shared it.
   The page also lists the books that PDM does not read, and why.

   ![Stalwart Address Books: three books that PDM reads, and one that it does not, with the reason](images/stalwart-address-books.png)

2. For one person's own book, create an additional directory for it:
   [Add an additional directory](#add-an-additional-directory). On a line's directory, every phone that has the line
   would show it.
3. Add a source of the type **Stalwart Address Book** to that directory, and choose the book.
4. In CUCM, subscribe only that person's phones, or their device profile, to the directory's service.

PDM reads the book again every 10 minutes (the server's **Refresh Interval**). The entries are changed in Stalwart, or
in the owner's contacts application. When the owner stops sharing the book, its entries are deleted at once, and the
source says so until you delete it.

Deleting a server on **System > Stalwart Servers** also deletes its sources and their entries. The books stay in
Stalwart.

### Change, order or remove a source

Open the source from **Association**. Then:

- **To change it**: change the form, then **Save**.
- **To read CUCM or Stalwart now**: **Read CUCM Again** or **Read Stalwart Again**, once a minute at most.
- **To put it before another one**: **Move Up**, **Move Down**. When two sources have the same number, the first one
  names it. So a Manual Entries source with `Reception;7000`, placed first, renames 7000. The directory's page shows
  the sources of each number.
- **To remove it with its entries**: **Delete**. It cannot be undone.

A source from CUCM or Stalwart that cannot be read keeps its entries, and says why:
[Sources in error](troubleshoot.md#sources-and-additional-directories).

## Name a line directory

The list has one directory per number that a line gives in CUCM, on a phone or on a device profile.

1. Open it: **Directory > Line Directory**. The search looks in the number, the DN, the partition, the display name, the
   user or the phone.
2. **Display Name on Phone**: the name in the phone's Directories list, 32 characters at most. Without one, the phone
   shows the number.
3. **Entry Sorting**: "By name", or "By number", which suits a directory of extensions.
4. **Save**.

The new sorting is on the phones within seconds. The new name takes the
[directory sync](#keep-the-line-directories-on-the-phones): each phone that has the line is written, and **restarts**.

The list shows the state of each directory:

| State | Meaning |
|---|---|
| In Service | a line in CUCM has the number |
| No Line | no line has the number any more. The directory stays, until you delete it: check it in the list, then **Delete Selected**, or open it, then **Delete** |
| To Check | PDM could not read the lines of the device profiles: nothing can be deleted meanwhile |

A directory whose number is still on a line cannot be deleted: delete its sources to empty it.

## Add an additional directory

An additional directory is a CUCM IP Phone Service of its own. CUCM decides which phones list it.

1. Open **Directory > Additional Directory**, then **Add New**.
2. Type its **Display Name on Phone**, then **Save**. Its page opens. 50 can be created.
3. [Give it its entries](#give-a-directory-its-entries).
4. Under **Publish to CUCM**, check the **Service Name**: it is the name in the phones' list.
5. **On All Phones** puts it on every phone (Enterprise Subscription). CUCM takes this choice only now, when the service
   is created.
6. Click **Publish to CUCM**. A page shows what will be written: confirm it.
7. Without **On All Phones**, subscribe the phones in CUCM: **Device > Phone**, then **Subscribe/Unsubscribe Services**,
   or Bulk Administration for many phones. For Extension Mobility, subscribe the device profiles. Your users can also
   subscribe in the Self Care Portal.
8. In both cases, click **Apply Config** in CUCM on the phones that must show it, or restart them.

The directory's page then says where it shows (**Visible On**), and lists the subscribed phones and device profiles.
**Refresh** reads CUCM now. The directory opens only on those phones:
[the subscription check](reference.md#which-phone-may-open-what). In the list of the additional directories, **CUCM
Service** says the same in short: "Not Published", "All Phones", "Disabled", or how many devices have it.

![Additional Directory Configuration: Suppliers, its CUCM service, and the three devices subscribed to it](images/additional-directory.png)

Later, on the same page:

- **To rename or disable the service**: change it, then **Update in CUCM**. After a new name, use **Update
  Subscriptions** on the service's page in CUCM: each phone keeps a copy of the old one.
- **To take it off the phones and keep it**: **Delete from CUCM**. CUCM restarts the phones that were subscribed to it.
- **To delete it**: **Delete** in the toolbar. The next page offers to delete its CUCM service too. In the list,
  **Delete Selected** deletes those you check.

To make the service by hand in CUCM, `voice-pdm additional url ID` prints the values to type.

## Keep the line directories on the phones

The directory sync writes in CUCM each line number's service, and the phones' subscriptions to it. Without it, the line
directories do not reach the phones. **Each phone it writes restarts.** The complete rules:
[Directory sync](directory-sync.md).

**To start it:** open **System > Directory Sync Jobs**, then click **Start Processing**. The first pass begins at once,
then one pass every 10 minutes. The job goes on by itself, day and night, also after a restart of the server.

**To follow it:** the list shows the next pass first, then the last 20 runs. Click a Job Id:

- the first one shows what the next pass will meet: the items held and why, the phones written in 24 hours, the last
  error;
- the others show their results: how many writes were done, failed, or left.

![Find and List Jobs: the next pass, seven runs, and a warning to check the first Cisco 7841](images/directory-sync-jobs.png)

**To stop it:** **Stop Processing**. A phone already written finishes, then nothing more is written.

**To run one pass now:** check the first job, then **Activate Selected**. While the job is stopped, one pass runs, and
the job stays stopped.

**When a message says "Directory sync stopped by Phone Directories Manager":** the job met a surprise and stopped
itself. Read why, then [clear it](directory-sync.md#the-brakes).

What to expect:

- A new name, a new line on a phone: within one interval, 10 minutes.
- A line taken off a phone: 20 to 30 minutes later. PDM waits, as the line may come back.
- The same phone is written at most once an hour, and 2 times in 24 hours. Beyond, it waits for the next **Start
  Processing**, as something undoes what PDM writes.
- The first phone of each model is written alone. Check its screen, then click **Stop Processing** and
  **Start Processing**: the rest of the model follows.

### Try it on one phone

On the server, with the job stopped:

1. See what would be written, for this phone only:

   ```bash
   sudo -u voice-pdm voice-pdm directory-sync apply --device SEP00AA00000001
   ```

   Nothing is sent. The last line gives the command that writes, with a digest.
2. Copy that command, and run it. The phone restarts, and the command waits until it is back.

   ```bash
   sudo -u voice-pdm voice-pdm directory-sync apply --device SEP00AA00000001 --confirm 1a2b3c4d5e6f
   ```

3. Look at the phone: **Contacts** or **Directories** lists its line's directory.

### Leave a phone alone

**To keep the directory sync from ever writing a phone:** add its device name to **Devices Left Out of Directory Sync**
on **System > Phone Settings**, then **Save** and **Restart PDM to Apply**. Its subscriptions stay as they are.

**To put back the list of services that a phone had before a write:** stop the job, then find the run file's name on the
run's page (**Log File Name**):

```bash
sudo -u voice-pdm voice-pdm directory-sync restore --from 20261130T100412Z-job.json --device SEP00AA00000001
```

It prints what it would send, and the command that sends it.

## Change a setting

1. Open **System > Phone Settings** or **System > CUCM Refresh Settings**. A click on the name of a setting opens its
   description. **Suggested Value** is its default. All of them: [Settings](reference.md#settings).
2. Change the fields, then **Save**. A value that cannot work is not saved, and the page says why.
3. **Settings to Apply** lists what is saved and not in use yet. Click **Restart PDM to Apply**. Nobody is logged out.
   The phones wait a few seconds.

**Set to Default** puts the suggested values in the fields. Nothing is saved before **Save**.

A Stalwart server is used within seconds, without a restart. Its name cannot be changed: add a new server instead.

The connection to CUCM, the administrators and the time zone are on Voice Apps Administration: choose it in
**Navigation**.

## Commands

Run them on the server as the user `voice-pdm`. As root, they refuse: a file of the database that belongs to root could
stop the service.

```bash
sudo -u voice-pdm voice-pdm check
```

An alias makes it shorter: `alias voice-pdm='sudo -u voice-pdm voice-pdm'`

- The running service sees what they change within 5 seconds.
- `voice-pdm --help` lists them all, and `voice-pdm COMMAND --help` tells the options of one.
- `-c FILE`, before the command, names another configuration file, and `-v` shows more messages.

**To look:**

```bash
voice-pdm check                         # the login, CUCM, the directory sync, Stalwart, the database
voice-pdm check --login                 # the login only: nothing is asked of CUCM
voice-pdm settings                      # every setting, its value and where it comes from (never a password)
voice-pdm phone SEP00AA00000001         # the directories this phone may open, and the language of its screens
voice-pdm device SEP00AA00000001        # a phone: its users, lines, numbers, registration
voice-pdm user bjones                   # a user's phones and lines
voice-pdm number "+33 1 99 00 26 27"    # the lines that have a number
voice-pdm report                        # phones without a user, lines without a number...
voice-pdm catalog [--all]               # what CUCM Lines and CUCM Users can use: partitions, LDAP directories
voice-pdm serve                         # the service itself: systemd runs it
```

The exit status of `check` is 0 when the login and CUCM answered, 1 when the login does not answer or CUCM is not set
up, 2 when an error stopped it ("error: ..."). A "WARNING", or the "ERROR" of a Stalwart server, does not change it:
read the lines.

**The directory sync** ([each command in detail](directory-sync.md#the-commands)):

```bash
voice-pdm directory-sync plan [--number N]... [--device D]... [--all]
                                        # what would be written, what is held, the job's state; writes nothing
voice-pdm directory-sync apply [--number N]... [--device D]... [--confirm DIGEST]
                                        # write it, with the job stopped; without --confirm, only show it
voice-pdm directory-sync restore --from FILE --device D [--confirm DIGEST]
                                        # put one phone's list back as it was before a write
voice-pdm directory-sync stop           # stop the job (it is started on its page only)
```

**Directories and sources.** In place of a number, give an additional directory's ID (its "key", in the commands' help):

```bash
voice-pdm directory list
voice-pdm directory label +33199002627 "Office 20A"      # without a name: the name is removed
voice-pdm directory sort +33199002627 number             # or name (the default)
voice-pdm csv import +33199002627 - --name Customers < ~/contacts.csv
voice-pdm csv import +33199002627 - --replace SOURCE_ID < ~/contacts.csv
voice-pdm source list [+33199002627]
voice-pdm source show SOURCE_ID                          # a source; for Manual Entries, its text
voice-pdm source add-manual +33199002627 - --name Emergency < ~/emergency.txt
voice-pdm source add-manual +33199002627 - --replace SOURCE_ID < ~/emergency.txt
voice-pdm source add-lines +33199002627 --partition PT_HQ [--partition "<None>"] [--unassigned] [--dial dn|e164]
                                        [--name Extensions] [--template "{alerting|display}" ...] [--fixes FILE]
voice-pdm source add-users +33199002627 --ldap LDS-Internal [--ldap all] [--local]
                                        [--number telephone|mobile|homephone|lines ...]
                                        [--line-partition PT_Users ...] [--line-dial dn|e164]
                                        [--name Team] [--template "{lastname} {firstname}" ...] [--fixes FILE]
voice-pdm source add-stalwart DIRECTORY mail ACCOUNT BOOK [--name Contacts]
voice-pdm source preview SOURCE_ID [--limit 30]          # what a source from CUCM gives now; nothing is saved
voice-pdm source refresh                                 # read CUCM and Stalwart again now, for every source
voice-pdm source move SOURCE_ID up                       # or down
voice-pdm source remove SOURCE_ID
```

`-` reads the file from the standard input: the user `voice-pdm` then needs no right on your own folder.

**Additional directories:**

```bash
voice-pdm additional list
voice-pdm additional add "Suppliers"                     # prints its ID, such as k7m2q9x4tz3b
voice-pdm additional label k7m2q9x4tz3b "Suppliers Paris"
voice-pdm additional url k7m2q9x4tz3b                    # its Service URL, and the steps in CUCM
voice-pdm additional remove k7m2q9x4tz3b                 # asks first (--yes: does not); its CUCM service stays
```

**Stalwart** (the servers are set on the pages only):

```bash
voice-pdm stalwart servers                               # the servers, never their passwords
voice-pdm stalwart books [--server mail]                 # the books shared, their owners, the sources that use them
voice-pdm stalwart show mail ACCOUNT BOOK                # the entries of a book; nothing is saved
voice-pdm stalwart reset [--server mail]                 # after a refused login, try again now
```
