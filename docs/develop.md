# Work on Cisco PDM

Cisco PDM is a Python application (3.11 or later): Starlette and Jinja2 for the pages, httpx for CUCM and Stalwart,
SQLite for the data. To create an application of your own:
[Create an application](https://github.com/darkponay/cisco-apps/blob/main/docs/developers/README.md).

## Run the tests

From the repository's folder, with a clone of Cisco Apps next to it:

```bash
python3 -m venv .venv
.venv/bin/pip install -e ../cisco-apps/client   # Cisco Apps' library, from its clone
.venv/bin/pip install -e '.[test]'
.venv/bin/pytest
```

On Windows, the same with `.venv\Scripts\` in place of `.venv/bin/`.

- No test needs a network, a CUCM or a Stalwart server.
- The tests of the installer run its steps in bash, without changing the computer. Without bash (Git Bash on Windows),
  they are skipped.
- `tests/test_docs_layout.py` checks the sections and the links of these documents. It is the same file in every
  application.
- `tests/test_docs.py` checks that what these documents say of the settings, the commands and the directory sync is what
  the code does.

## The code

Cisco Apps' library, `ciscoapps_client`, draws the pages and does the login, the logout and the end of a session.
Cisco PDM gives it data. It has no script, and a small style sheet for the two columns of a directory's page. How to
make a page: [Cisco Apps' rules for pages](https://github.com/darkponay/cisco-apps/blob/main/docs/developers/pages.md). The
installation follows [its contract](https://github.com/darkponay/cisco-apps/blob/main/docs/developers/contract.md).

The installer is nearly the same code in Cisco PDM, Cisco UMB, Cisco PRC, Cisco CLM and Cisco STM: a correction made in
one belongs in the others too.

| File | What it does |
|---|---|
| `src/ciscopdm/server.py` | the service: the data kept in memory, the periodic reads, `/health` |
| `src/ciscopdm/cli.py` | the commands |
| `src/ciscopdm/config.py`, `store.py` | the settings and their limits; the database |
| `src/ciscopdm/shared.py` | what Cisco Apps gives: CUCM's address, account and certificate, the time zone |
| `src/ciscopdm/access.py`, `proxy.py` | the lines that a phone uses now; the phone's address behind Apache |
| `src/ciscopdm/numbers.py`, `contacts.py` | masks and +E.164; the contacts, how they are sorted and searched |
| `src/ciscopdm/cucm/` | CUCM: `soap.py`, `axl.py` and `risport.py` (the requests), `inventory.py` (phones, lines, users), `registrations.py` (the check of a phone's address), `services.py` (IP Phone Services), `catalog.py` (partitions, LDAP directories) |
| `src/ciscopdm/cucm/lineservices.py`, `lineapply.py`, `linejob.py` | the directory sync: the plan, its writing, the job |
| `src/ciscopdm/phone/` | the phones' screens: `views.py`, `xml.py`, their words in `texts.py`, the directories in `index.py` |
| `src/ciscopdm/sources/` | the sources: `csvfile.py`, `manual.py`, `generated.py` (from CUCM), `naming.py` (Name Template, Corrections) |
| `src/ciscopdm/stalwart/` | Stalwart: `client.py` (JMAP), `books.py`, `cards.py`, `sync.py` |
| `src/ciscopdm/web/` | the pages: `views.py` (directories, sources, Stalwart servers), `settings.py` and `fields.py` (the settings), `linelist.py`, `linejob.py` (the job). `templates/help/`: the online help, one template per topic |
| `deploy/` | the installer, the service, Apache's two files, the product file |

Rules to keep:

- **The phones' words** are in `phone/texts.py`, with the same keys in each language. Softkeys have 8 characters at
  most, titles and prompts 32, and every text is ISO-8859-1. The pages, the help and the commands are in English only.
- **A setting of a page** is declared in `config.py` and in `web/fields.py`, and written in
  [reference](reference.md#settings) and in the help of its page. `tests/test_docs.py` compares them.
- **The help**: a topic is a file of `templates/help/`, listed in `HELP` of `web/views.py`.
- **A write to CUCM** is sent once, never resent, and read back.
- **The texts of the directory sync** quoted in these documents are compared with the code by `tests/test_docs.py`.

## Install by hand

To try a version that is not published, on a server with Cisco Apps, as root, from a copy of the repository:

- `cisco-apps-install --folder /root/cisco-pdm`: the same as from a link, with the copy of the previous version and the
  way back.
- `bash deploy/install.sh`: the installer alone, without them.

| Option of `deploy/install.sh` | What it does |
|---|---|
| `--dry-run` | says what each step would do, and changes nothing. Any user may run it |
| `--host NAME` | another name for the server than Cisco Apps', at the first installation only |
| `--repo URL` | where to take the code when the script runs alone, outside a copy of the repository |

In a terminal, it asks before it replaces an Apache file or a product file that differs. Cisco Apps runs it without one:
it then takes the default answers.

## Not tested

The directory sync was tried on a real CUCM, and the address books on a real Stalwart server. These were not:

- the new name of a service on SIP phones. On CUCM 15, it restarted no Cisco 7975 or 7925 SCCP phone;
- the new name of a service that a device profile or a Service URL button is subscribed to: the directory sync holds it;
- writing a device profile, or a phone with a Service URL button: the directory sync holds them.

The German and Spanish screens of the phones wait for the review of a native speaker.

Cisco PDM works out a phone's User Locale by itself, from CUCM's database. When a phone asks for another language, the
log warns: "asks in de ... but its CUCM User Locale gives fr ...". Please report it: a rule may differ from CUCM's.
