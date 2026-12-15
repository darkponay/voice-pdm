"""Stalwart address books shared with Cisco PDM (read-only, JMAP).

Cisco PDM has its own account on each Stalwart server. An address book's owner
shares the book with that account, read-only; Cisco PDM reads what is shared with
it and nothing else. There is no master account and no impersonation, and
Cisco PDM never sees a user's password.

- client.py: the JMAP client (HTTP Basic with an app password, one request at a time).
- books.py: the books shared with Cisco PDM on a server, and who owns them.
- cards.py: the entries a book gives (JSContact cards -> Cisco PDM contacts).
"""
