"""Access to CUCM: phones, lines and owners (AXL), registrations (RisPort70), IP Phone Services.

Mostly reads. PDM writes only IP Phone Services and the phones' subscriptions to them
(axl.py): an additional directory's service, by an admin's click on the config page
(web/views.py), and the line services, which lineservices.py plans and lineapply.py writes, for
`voice-pdm directory-sync apply` and `restore` and for the job of linejob.py.
"""
