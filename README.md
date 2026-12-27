# PDM

**Phone Directories Manager**: PDM gives Cisco IP phones their line directories and additional directories.

Not a Cisco product.

## What it is for

A Cisco IP phone has a **Contacts** or **Directories** button. With Cisco Unified Communications Manager (CUCM) alone,
it shows the call history and CUCM's own directories. It has nothing for the customers of one office, the suppliers, or
the contacts that a team keeps in a file.

PDM adds these directories to the phones. It is for the administrator of CUCM, who fills them on web pages that look and
work like CUCM's own.

![Find and List Directories: ten line directories of three sites, with their phones, sources and contacts](docs/images/line-directories.png)

## What it does

- **Each line has its directory.** Every phone that has the line lists it by name, also during an Extension Mobility
  login once the device profile is subscribed.
- **Additional directories** (suppliers, emergency numbers, one person's contacts...) are shown on the phones you choose
  in CUCM, or on all of them.
- **The entries come from what you have**: a CSV file, a typed list, CUCM's lines, CUCM's users (LDAP), or an address
  book on a Stalwart mail server. One directory can mix them.
- **What comes from CUCM or Stalwart stays up to date** by itself, every 10 minutes.
- **On the phone**: search by name or number, dial, or change the number before dialing. The screens are in the phone's
  own language: English, French, German or Spanish.
- **PDM does the work in CUCM.** It makes the IP Phone Services and subscribes the phones to the ones of their lines,
  when you start it. It stops itself at the first surprise.
- **Only the right phone opens a directory.** PDM checks each request against CUCM's registrations.

## What it does not do

- It does not show the caller's name on incoming calls.
- It does not serve Jabber, nor, by default, the phones registered through Expressway (MRA).
- It has no page for the phones' users: the administrators manage every directory.
- It does not write Extension Mobility device profiles: you subscribe them in CUCM.
- It does not change the entries of an address book: it only reads it.
- It does not read Active Directory. Its users are the ones that CUCM has.

## How it works

```
                  phone ── HTTP ───┐
administrator's browser ── HTTPS ── Apache ── PDM ── Voice Apps (login, CUCM's settings)
                                               │
                                               ├── AXL, RisPort70 ── CUCM publisher
                                               │    (phones, lines, users, registrations, IP Phone Services)
                                               └── JMAP ── Stalwart mail servers, if any (shared address books)
```

- Each directory is an IP Phone Service in CUCM. The phone's button lists the services that the phone is subscribed to.
- The number of a line is its External Phone Number Mask applied to its directory number.
- The **directory sync** writes the services of the lines, and the phones' subscriptions. A phone restarts when it is
  written. Nothing is written until an administrator starts it.
- The directories, the sources and the settings are in one database on the server.

It is installed by [Voice Apps](https://github.com/darkponay/voice-apps), next to the other applications of the same
server, and shares their login page and their menu.

## Documentation

| You want to | Read |
|---|---|
| install it, make its first settings, upgrade it, remove it | [Set up](docs/setup.md) |
| work with its pages and its commands | [Use](docs/use.md) |
| find what is wrong, and correct it | [Troubleshoot](docs/troubleshoot.md) |
| look up a setting, a file, a port, what the installer does | [Reference](docs/reference.md) |
| work on its code | [Develop](docs/develop.md) |
| know exactly what it writes in CUCM, and when | [Directory sync](docs/directory-sync.md) |

The pages have their own help: **Help > Contents**, and **Help > This Page**.

## Status

> PDM 0.3.0. The directory sync was tried on a real CUCM, and the address books on a real Stalwart server. See
> [what was not tested](docs/develop.md#not-tested).
