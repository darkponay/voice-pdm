"""Stalwart address books shared with PDM (read-only, JMAP).

PDM has its own account on each Stalwart server. An address book's owner
shares the book with that account, read-only; PDM reads what is shared with
it and nothing else. There is no master account and no impersonation, and
PDM never sees a user's password.

- client.py: the JMAP client (HTTP Basic with an app password, one request at a time).
- books.py: the books shared with PDM on a server, and who owns them.
- cards.py: the entries a book gives (JSContact cards -> PDM contacts).
"""
