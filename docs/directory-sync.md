# Directory sync

The directory sync puts the line directories on the phones. It writes to CUCM one IP Phone Service per line number, and
the phones' subscriptions to it. This page gives its exact behavior.

- To start it, stop it and follow it day to day: [Use](use.md#keep-the-line-directories-on-the-phones).
- When it stops, or holds a phone: [Troubleshoot](troubleshoot.md#the-directory-sync).

## What it writes

Each +E.164 number of a line (its External Phone Number Mask applied to the DN) gets one CUCM IP Phone Service of PDM's
own:

| In CUCM | Value |
|---|---|
| Service Name | the name of the line directory, or the number when the directory has no name |
| Service Description | `PDM: line directory +33199002627` |
| Service URL | `http://svc.example.net/pdm/phone/dir?d=33199002627&name=#DEVICENAME#` |
| Service Category, Service Type | XML Service, Directories |
| Enable, Enterprise Subscription | enabled, not Enterprise Subscription |
| Priority | 50 |

PDM knows its own services by this description, or by this URL.

Then, on the phones:

- every desk phone that has the line among its own lines is subscribed to the service;
- a phone that lost the line is unsubscribed;
- a subscription whose copy of the name or of the URL is not the service's is rewritten;
- a service that no line uses any more is removed.

`voice-pdm directory-sync plan` shows all this before anything is written.

Two writers send it to CUCM:

- **the job**, inside the service, once an administrator has clicked **Start Processing** (or **Activate Selected**, for
  one pass) on **System > Directory Sync Jobs**;
- **`voice-pdm directory-sync apply`**, on the command line, with the job stopped.

In the log and in the files, the directory sync is named "line services": the log lines begin with `line services: ...`,
`/health` has a `"line services"` entry, the run files are in `line-services-runs`, and the writers' lock is
`line-services.lock`.

## How it writes

The job and the command line write in the same way:

1. The services to add and to update. Each one is read back.
2. Then each phone, in one `updatePhone`. Its whole list of services is made from a fresh `getPhone`: every entry as
   read, with only the planned changes. The list is checked against CUCM's other answers before the write, and read back
   after it. PDM then waits until RisPort shows the phone registered again, 3 minutes at most. There are at least 15
   seconds between two phones.
3. Then the services to remove, once no subscription to them is left.

**Every `updatePhone` restarts the phone**: about 10 seconds for a SIP phone, 40 for an SCCP one. A call in progress may
drop.

Each write is sent once, never resent. When its answer is lost (a time-out, a 404, a 503), it is read back once and
reported as done, not done or unknown; the command-line run then stops, and the job brakes ([below](#the-brakes)).

A run or a pass makes 50 writes at most: one per service, one per phone, the writes of a number together. It writes at
most 3 phones that RisPort does not show registered, as nobody can see them come back. The rest waits.

**The first phone of a model.** The first phone of a model and protocol that PDM has not written yet (the first Cisco
8845 SIP, say) is written alone, so that you can check its screen. Once it is written, checked and registered again, the
model counts as tried. A command-line run then writes the rest at its next run. The job holds the rest of the model
until the next Start Processing ("first phone written: SEP...; check its screen, then click Start Processing (Stop
Processing first, if the job is started): the rest of the model waits until then"). While the job is started, the page
has **Stop Processing** in the place of **Start Processing**: click it first.

Services that are not PDM's are never changed: their entries go back as they were read. A priority other than 50 on
PDM's own service is only reported, as AXL cannot write it.

## What it never writes

These are only listed, as "held": by `plan`, by `apply`, on the job's page and by `check`.

- Device profiles (Extension Mobility).
- Devices that are not desk phones: not a phone, a name outside **Device Name Prefixes**, no model read.
- Phones with an Extension Mobility login, with service parameter rows, or with a Service URL button.
- The devices in **Devices Left Out of Directory Sync** (**System > Phone Settings**), which `restore` refuses too.
- A phone whose list would be empty, or that lists a service twice.
- A stale copy that the plan does not rewrite. Use **Update Subscriptions** on the service's page in CUCM first.
- The update of a service that has subscribers (a new URL after a new **PDM Address for Phones**, say), with its
  number's phone changes. A new name goes, unless a subscription is on a device profile or a Service URL button.
- A number whose new service would be a second one with PDM's description.

A subscription held for good keeps its service in CUCM: a service is removed only once no device has a row of it.

## Names

A line directory's service, and each phone's copy of it, is named as the directory. After a new name, the service is
renamed even if phones are subscribed to it. Each phone keeps showing its own copy of the old name, so each subscribed
phone is then rewritten: one `updatePhone`, so one restart, per phone, at the usual pace, counted in "Directory Sync
Writes per Phone (24 Hours)". A held phone keeps the old name until it can be written.

The new name is held, with its number's changes, while a subscription of the service is on a device profile or on a
Service URL button. The device profile may be an Extension Mobility profile, or the Autogenerated Profile (`ADP...`)
that CUCM keeps in step with a phone that has Extension Mobility on: its rows go only with the phone's. To let the new
name go, unsubscribe the Extension Mobility profiles in CUCM, and subscribe them again once the phones show the new
name; or give the directory its old name back.

PDM saves every directory name without control characters: a tab inside a name is removed (`Bureau<tab>20A` is saved as
`Bureau20A`), and spaces are collapsed. Should the database hold a name with such a character all the same, a tab or a
line break goes to CUCM as a space; any other control character is never sent to CUCM: a service write that would carry
it stops a command-line run and brakes the job (below), and a phone's list that would carry it is held. Save such a name
again.

## Run files

Each write is recorded before it is sent:

- in the database's write log, kept 24 hours;
- in a run file beside the database, mode 600:
  `/var/lib/voice-pdm/line-services-runs/20261130T100412Z-1a2b3c4d5e6f.json` for a command-line run (named after its
  digest), or `...-job.json` for a pass that writes.

For each phone, a run file holds its whole list before the write, as sent and after it, and the result with CUCM's whole
fault text. `voice-pdm directory-sync restore` reads it to put a phone's list back.

A run file holds directory names and copy names: keep it as private as the database. Run files are never deleted by PDM:
delete the old ones yourself.

The log, `/health` and the pages of the job name phones by their device name, and show numbers, models, counts and
times. They name a service by the first 8 characters of its uuid (`service 803576ce`). They never show a directory's
name, a service's name or a phone's copy of it, as a name can be a person's: only the commands' standard output and the
run files do.

## The pages of the job

**System > Directory Sync Jobs** is laid out as CUCM's **Bulk Administration > Job Scheduler**: each run of the
directory sync is a job there. Every administrator may use them.

### Find and List Jobs

The list shows first the job not executed yet (the next pass), then the last 20 runs, newest first. A run is a pass of
the job, a confirmed `apply` or `restore`, or a write that a restart cut and that PDM settled as it started.

| Column | What it holds |
|---|---|
| Job Id | a link to the job's own page. The job not executed yet has the id its run will get |
| Scheduled Date Time | when it is due: the next pass; empty while the job is on hold; for a run, its launch |
| Submit Date Time | when it was submitted, as in CUCM, not when it ran (see below) |
| Description | "Directory sync pass", "Directory sync: command line apply", "Directory sync: command line restore", "Directory sync: a write cut by a restart, settled" |
| Status | for the job not executed yet: Pending, Processing, Stop Requested or Hold; for a run: Completed, or InComplete for any result but Success |
| Last User | who ran it: "Phone Directories Manager" (the job by itself), the administrator who activated it, or `command line (<OS user>)`; empty for the job not executed yet, until it ran |

Submit Date Time is, for the job's next pass by itself, when it was scheduled: at the end of the pass before, or at the
last Start when no pass ended since. For a pass asked by Activate Selected, it is when it was asked; for a confirmed
`apply` or `restore`, when the command started; for a write settled, when PDM started. It is empty while the job is on
hold.

The list's times, and the Server Date and Time, are written "30 November 2026 17:16:43 CET"; a job's page writes them
"11/30/2026 17:16:43". Both are in 24-hour time, in the time zone set on Voice Apps Administration.

The toolbar has **Select All**, **Activate Selected**, and **Stop Processing** while the job is started, or **Start
Processing** while it is on hold. The Status box says when the job stopped itself and why, a pass in progress, a first
phone of a model to check, and a write that a restart cut.

### The page of a job

Its title is "Directory Sync Jobs"; **Back To Find/List**, in Related Links, goes back. A Job Id no longer in the list
goes back to it, and the list says so.

**Job Details**: Job id, Job Status, Scheduled Date Time, Submit Date Time, Job Description, Frequency ("Every 10
minutes", the interval set, for the job's own passes; "Once" for a pass asked by Activate Selected, a command-line run
or a write settled), Job End Time, and Last Modified By (its Last User).

**Job Results** has one row for a run, none for the job not executed yet:

| Column | What it holds |
|---|---|
| Job Launched Date Time | when the run began |
| Job Result Status | Success, Incomplete, Stopped, Braked or Failed (next table) |
| Number Of Records Processed | the writes CUCM took |
| Number Of Records Failed | the writes not done (a SOAP fault, a refusal) or maybe done |
| Total Number Of Records | the writes attempted, plus the items held, plus the writes left |
| Log File Name | the run file's name, never a link, as run files hold names |

| Job Result Status | Meaning |
|---|---|
| Success | everything selected is done; the job is Completed |
| Incomplete | writes are left for the next run, or CUCM refused a write |
| Stopped | Stop Processing, `directory-sync stop`, a command-line run's stop on a surprise, or a read before a write that failed |
| Braked | the job stopped itself |
| Failed | its reads failed: nothing was written |

For any result but Success, the Status box says why ("Job 12 ended Braked: ..."). It gives the reason of a brake, or the
error of a failed run, while the job's state still holds it; else "its reason is in the journal (journalctl -u
voice-pdm)".

The page of the job not executed yet shows what that pass will meet:

- **Held Items**: one line that counts each kind, then up to 20 items with their reasons, in this order: those until the
  next Start Processing, the removals waiting, those of the last pass, CUCM's, and the devices left out.
- **Phones Written in 24 Hours**: the phones the job wrote, not the command line's.
- **Last Error**: the last error that ended a pass without stopping the job.

![Directory Sync Jobs: the page of the next pass, with four items held and six phones written in 24 hours](images/directory-sync-job.png)

## The job

**On hold after the installation.** Nothing is written until an administrator clicks **Start Processing** (or **Activate
Selected**, for one pass). Start Processing takes one click, with no question, as CUCM's. The job then writes by itself,
its first pass at once. Its state is in the database: a started job stays started after a restart of PDM.

**The interval.** "Directory Sync Interval (Minutes)" (`phones.line_sync_minutes`, "System > Phone Settings", 10 by
default, from 1 to 60, applied by "Restart PDM to Apply") goes from the end of one pass to the start of the next. A pass
begins at once after Start Processing, and after a pass that wrote and ended on its 50 writes or on its 15 minutes, as
work is left. Each pass reads CUCM afresh, plans, and writes. The interval sets when the passes come, nothing else: the
safety spacings below stay the same whatever it is (the 3 passes of a removal at least 10 minutes apart, 60 minutes
between two writes of a phone, a pass's 15 minutes, the 24-hour heartbeat, 3 unregistered phones every 10 minutes at
most, a brake the database could not store tried again within 10 minutes). A shorter one reads CUCM more often.

**No limit on the number of phones.** A large change (a new mask on many lines, many lines moved) restarts every phone
concerned, about 2 to 3 SIP phones or 1 SCCP phone a minute, at any time of the day, until it is done or someone clicks
Stop Processing. Unregistered phones go 3 a pass, and 3 every 10 minutes at most whatever the interval (a pass asked by
Activate Selected may write 3 more), while the registered ones go on.

**Activate Selected**, with the job not executed yet checked (the first row, or Select All), runs that pass now. While
the job is started, its next pass begins at once. While it is on hold, exactly one pass runs, and the job stays on hold.
It is the same pass, with the same limits, holds and brakes. A run already executed is never run again.

**Per phone.** A phone gets one write per pass (all its changes in one `updatePhone`), never within 60 minutes of its
last write by anyone (the job, `apply` or `restore`), and at most N writes by the job in 24 hours. N is "Directory Sync
Writes per Phone (24 Hours)" (`phones.line_writes_per_day`, "System > Phone Settings", 2 by default, from 1 to 24,
applied by "Restart PDM to Apply"). A phone that the job has written N times since the later of the last Start and 24
hours ago, and that the plan wants again, is left alone until the next Start Processing: something undoes PDM's writes
(Self Care, a change in CUCM, a directory renamed again, or a bug). The command line's writes are not limited by N, but
they count for the 60 minutes. A new N frees no phone already left alone: Start Processing does (Stop Processing first,
if the job is started).

**Removals, the 3-pass rule.** An unsubscription, or the removal of a service, is written only once 3 passes planned it,
each from its own fresh reads, at least 10 minutes apart whatever the interval, and with every pass in between planning
it too. That is 20 minutes at the earliest after the first pass that saw it: usually 20 to 30 minutes after the change
with the default interval, two to three intervals with a longer one. A line, a mask or a number back in between costs
nothing. A phone with a removal waiting keeps its other changes for that same write, for one restart. Start Processing,
and a restart of PDM, start the count again. A command-line run has no such wait: the person who reads its list decides.

**SOAP faults.** An item that CUCM refuses with a SOAP fault is held until the next Start Processing, then tried once
more.

**Another host.** The job holds every number whose own service points to another host than **PDM Address for Phones**:
another PDM, or a changed address.

**Stop Processing** (on the page, or `voice-pdm directory-sync stop`) acts at once. Nothing more is sent. A phone
already written finishes: it is waited for until it is back, 3 minutes at most. Then the pass ends. Start Processing is
refused until it has ended ([every refusal](troubleshoot.md#when-a-button-is-refused)).

## The brakes

On any surprise, the job stops itself. Its state is then "Stopped by Phone Directories Manager", with the reason and
the time. Nothing more is written until an administrator clicks **Start Processing**; Activate Selected is refused
meanwhile. The job never starts again by itself.

The surprises:

- a write whose result is unknown after its one read-back;
- a phone not registered again within 3 minutes, or without a newer time stamp, or not confirmed back because RisPort
  could not be read;
- a phone that RisPort shows unregistered before its write, while PDM saw it registered in the last 5 minutes ("RisPort
  contradicts itself");
- a phone or a service read back other than sent, or a read after a write that fails ("written, not checked");
- a write found wrong just before it is sent, and so not sent: a phone's new list that breaks PDM's own rule, a phone or
  a service written twice in one pass (bugs), or a service name with a control character (above);
- CUCM refusing PDM's password (401) or a role (403), or a CUCM job of the service paused or stopped when a pass starts;
- the 3rd SOAP fault since the last Start;
- a change that the pass wrote and checked, and that the plan made after the pass wants again (a bug), or reads for that
  check that fail;
- the write log, the run file or the in-flight record that cannot be stored before a write (nothing is sent), and the
  database failing where the job must keep something else;
- an error not foreseen, once the pass has sent anything;
- after a restart of PDM: a write in flight that does not settle, or a crash during a write for the second time in 24
  hours;
- the clock stepping forward more than 24 hours while the job runs, as the write log's times would all look too old.

Where a brake shows:

- on every page, in the Status box: `Directory sync stopped by Phone Directories Manager at hh:mm: <reason>. See
  System > Directory Sync Jobs (Find and List Jobs), then Start Processing.`;
- on the pages of the job, in their own Status box;
- in `voice-pdm check`, as a WARNING; in `/health`, as its reason;
- in the journal (`journalctl -u voice-pdm`), as an ERROR line: `line services: stopped by PDM: <reason>`.

An administrator's own Stop, or a stop from the command line, shows no warning.

**To clear a brake:**

1. Read its reason: the Status box, Held Items, and the run file that the braked run's page names.
2. Correct the cause, or check the phone it names: its services in CUCM, its screen. `voice-pdm directory-sync restore`
   puts its list back ([below](#the-commands)).
3. Click **Start Processing**. In the job's reasons, "then Start" means it.

Start Processing clears the brake, the holds until the next Start (a phone written N times, a SOAP fault, a model
waiting for its check) and the removals' count. It keeps the write log: the 60 minutes still count the writes made
before it.

## A restart of PDM during a write

It happens with an upgrade, with **Restart PDM to Apply**, or with a crash. Before each write, the job stores an
in-flight record in the database. A clean shutdown marks that record; a crash leaves it unmarked. PDM settles it as it
starts, whatever the job's state, and writes nothing else then:

- **a phone**: a fresh `getPhone` is compared with the run file's lists. As before the write: not done. As sent: done,
  and waited for until it is registered again, when it was registered before. Anything else: the job brakes;
- **a service added**: it is looked for by its description. One service: it is adopted. None, or several: the job
  brakes;
- **a service updated or removed**: the next pass's fresh plan settles it.

A record left by a crash for the second time in 24 hours brakes the job ("PDM restarted during a write twice in 24
hours"), so a crash loop never restarts the phones one by one. A record marked by a clean shutdown never counts.

A record waits only while PDM is down, or when it could not be settled at the start: a command-line run held the
writers' lock, or CUCM refused PDM's password. Meanwhile `voice-pdm check` and `directory-sync plan` show
`a write in flight: SEP... since <time>`, and `apply` and `restore` refuse. Once the command-line run is over,
`systemctl restart voice-pdm` settles it; no Start Processing is needed.

## The installation and the heartbeat

The settings and CUCM's password are in the database, so a copy of the database is a complete PDM. Two checks keep a
copy from writing to CUCM. Start stores the installation (a hash of `/etc/machine-id`, the host name and the database's
path). The job stores a heartbeat at each turn.

When PDM starts, a started job comes up stopped, by "install":

- when its installation is another one ("database moved"): a copy restored on another host or container, a clone, a
  migration;
- when its heartbeat is older than 24 hours (`not run since <date>`): a backup restored days later, a service stopped
  that long.

It also comes up stopped when Voice Apps Administration names another CUCM publisher ("another CUCM publisher was set on
Voice Apps Administration"). Click **Start Processing** once you know why.

A clone that keeps the same machine-id, host name and path is not told apart: stop its job yourself.

## The commands

```bash
voice-pdm directory-sync plan [--number N]... [--device D]... [--all]
voice-pdm directory-sync apply [--number N]... [--device D]... [--confirm DIGEST]
voice-pdm directory-sync restore --from FILE --device D [--confirm DIGEST]
voice-pdm directory-sync stop
```

Run them as the `voice-pdm` user ([the alias](use.md#commands)). A command that is refused
[says why](troubleshoot.md#when-a-command-is-refused). `--number` (it may be repeated) keeps a number's changes: its
service's and its phones'. `--device` (it may be repeated) keeps a phone's changes, with the services they need. `--all`
makes `plan` list every number and every device, not only the first ones.

**`plan`** reads CUCM and writes nothing. It works during a pass. It shows:

- the plan: the services to add, update and remove, the subscriptions, each rename with the phones it restarts
  ("renaming +33… to 'Bureau' restarts 120 phones"), what is held and why;
- what `apply` with the same options would write now, with its digest;
- the job: its state, its holds until the next Start, the removals waiting, and the phones it wrote in 24 hours.

**`apply`** without `--confirm` prints the list and its digest, and sends nothing:

```
Read only until --confirm: nothing sent.
+33199002627  service 803576ce: no change
renaming +33199002627 to 'Bureau 20A' restarts 1 phone
Phones to write. Each restarts, and the run waits until it is registered again (at most 3 min):
  SEP00AA00000001  Cisco 8845 SIP     about 10 s down   rename +33199002627 'Essai' -> 'Bureau 20A'
1 write, 1 phone restarts, about 1 min (at least 15 s between phones). Digest 1a2b3c4d5e6f
To write them: voice-pdm directory-sync apply --confirm 1a2b3c4d5e6f
```

The digest is 12 hex characters over everything the list writes. With `--confirm DIGEST`, `apply` reads CUCM again and
writes only if the digest is the same. Otherwise it prints "CUCM or PDM changed since the list was shown (digest ...):
nothing sent. The list now:" and the new list, and ends with 2. While it writes, it prints one line per write; then the
run's summary, the run file's path, and what is left. It stops at its 3rd SOAP fault.

**`restore`** puts one phone's list back as a run file has it before its write. `--from` takes the file's path, or its
name alone when it is in `line-services-runs`. Without `--confirm`, it prints the list and its digest; with it, it makes
one `updatePhone`, with the checks of any write: the phone restarts. Its limits:

- it puts phones back only: a service that the run added, updated or removed stays as it is. It names each added
  service that leaves the phone;
- it sends only while CUCM has the phone as that write left it; else the phone is held, as CUCM changed since;
- it refuses a write that CUCM did not take, as there is nothing to put back;
- it refuses a phone that listed nothing before, as an empty list is never sent: unsubscribe it by hand in CUCM;
- the holds of any write apply (an Extension Mobility login, service parameter rows, another model or protocol...).

Its write has its own run file, which can be restored from in turn. The job's next pass, once started, and the next
`apply` write the plan again: start the job only once the cause is corrected.

**`stop`** stops the job, and prints its state. It needs no CUCM, no login and no lock: it works when the pages cannot
be used. In the job's pass, a phone already written finishes, then nothing more is sent. It also ends a pass asked by
Activate Selected. It does not stop an `apply` or a `restore` running in another shell. There is no start command: Start
Processing is on the page. The job is then stopped by `command line (<user>)`: `SUDO_USER`, else the OS user.

### Exit codes

| Command | 0 | 1 | 2 |
|---|---|---|---|
| `plan` | the plan is shown | | it refused, or could not read CUCM |
| `apply`, `restore` | everything selected is done and checked, each phone that was registered seen back; without `--confirm`, the list is shown | something is held, refused by a SOAP fault, skipped, or left for the next run | the run stopped on an error or a surprise, or it refused to start |
| `stop` | the job is stopped, or already was | | the database could not be written |

## Logs, check and /health

**The log.** The job's lines are in the service's journal: `journalctl -u voice-pdm`. `apply`, `restore` and `stop` log
theirs to standard error and to the journal, with the identifier `voice-pdm-cli`: `journalctl -t voice-pdm-cli` shows
who wrote what. There is one line per write, one warning per failure with the first words of CUCM's fault, and one
summary per run, and per pass that did something. CUCM's audit log records the writes too, as PDM's account.

| Line | When |
|---|---|
| `line services: started by <user>` | Start Processing |
| `line services: stopped by <user>` | Stop Processing |
| `line services: a pass asked now by <user>` | Activate Selected |
| `line services: stopped from the command line by <user>` | `directory-sync stop` |
| `line services: stopped by install: <why>: an admin starts it again on System > Directory Sync Jobs` | as PDM starts |
| `line services: stopped by PDM: <reason>` | a brake |

**`voice-pdm check`** has three lines for the directory sync:

```
Directory sync 12 number(s) get a service, 12 have PDM's in CUCM now; to do: subscribe 4 (see "voice-pdm directory-sync plan")
               3 writes, 3 phones would restart, 1 held (see "voice-pdm directory-sync plan")
Directory sync job: Started (since 2026-11-30 10:00 UTC); last pass 4 min ago: 2 written, 1 held (run file 20261130T100412Z-job.json); next in 6 min
```

The last one can also be:

- "job: Stopped by install at ...: database moved";
- "job: Stopped by command line (jdoe) at ...";
- after a brake, `WARNING: job: Stopped by Phone Directories Manager at 2026-11-30 10:12 UTC: <reason>`.

When they apply, it also gives the removals waiting ("2 written, 1 held, 3 removals waiting"), a pass that runs ("; a
pass runs since ..."), a pass asked by Activate Selected while the job is stopped, a write in flight ("; a write in
flight: SEP... since ...") and the last error ("; last error at ...: ...").

**`/health`** has two entries for the directory sync. Neither changes `"ready"`: the phones work without the job.

- `line_settings`: a digest of the settings the plan reads, as the service started with them. `apply` compares it with
  the saved ones.
- `"line services"`, with these keys:

| Key | What it says |
|---|---|
| `state` | `"started"` or `"stopped"` |
| `changed (seconds ago)` | since when |
| `braked`, `reason` | whether a brake holds, and its reason (or the installation check's) |
| `running` | a pass runs now |
| `runs in this service` | false without CUCM, or without **PDM Address for Phones** |
| `last pass (seconds ago)` | when the last pass ended |
| `last pass` | its counts: `written`, `added`, `updated`, `removed`, `held`, `removals waiting`, `not done`, `maybe done`, `left` |
| `next pass (in seconds)` | when the next one is due |

`/health` gives no user ID and no name.
