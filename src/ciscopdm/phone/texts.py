"""Words shown on the phone screens, in each language Cisco PDM has for them.

A phone's screens are in the language of its CUCM User Locale (State.phone_language),
never in the one its request names. Every language has exactly the same keys and
placeholders (tests/test_phone_language.py checks them), within the phones' limits:
- every text encodes in ISO-8859-1: 7900 phones show nothing else;
- softkeys (dial, edit, next, prev, search, back) are 8 characters at most: longer
  labels are cut on 7900 phones and overlap on an 8845;
- titles, prompts and input labels are 32 characters at most (the XML objects' limit),
  with the largest values ("Page 999/999", 9999 results);
- the kind names (« Dupont Jean (mob) ») are 4 characters at most, so that a cut name keeps
  most of its letters.
"results" is a text with plural forms (singular, plural), chosen with language.plural_index().
The German and Spanish texts are drafts, waiting for a native speaker's review.
"""

from __future__ import annotations

import re

from ciscopdm.phone.language import plural_index

TEXTS = {
    "fr": {
        "dial": "Appeler",
        "edit": "Modifier",
        "next": "Suivant",
        "prev": "Précéd.",
        "search": "Recherch",
        "back": "Retour",
        "search_title": "Rechercher",
        "search_prompt": "Nom ou numéro",
        "name_field": "Nom",
        "number_field": "Numéro",
        "page": "Page {page}/{pages}",
        "results": ("{count} résultat", "{count} résultats"),
        "empty_title": "Aucun contact",
        "empty": "Ce répertoire est vide.",
        "no_result": "Aucun contact ne correspond à « {query} ».",
        "gone_title": "Répertoire supprimé",
        "gone": "Ce répertoire n'existe plus.",
        "denied_title": "Accès refusé",
        "denied": "Ce téléphone n'a pas accès à ce service.",
        "starting_title": "Service indisponible",
        "starting": "Le service démarre. Réessayez dans un instant.",
        "unavailable": "Cisco PDM ne peut pas joindre CUCM. Réessayez plus tard.",
        "retry": "Réessayez dans un instant.",
        "kind_mobile": "mob",
        "kind_home": "dom",
        "kind_work": "pro",
    },
    "en": {
        "dial": "Dial",
        "edit": "EditDial",
        "next": "Next",
        "prev": "Prev",
        "search": "Search",
        "back": "Back",
        "search_title": "Search",
        "search_prompt": "Name or number",
        "name_field": "Name",
        "number_field": "Number",
        "page": "Page {page}/{pages}",
        "results": ("{count} result", "{count} results"),
        "empty_title": "No contacts",
        "empty": "This directory is empty.",
        "no_result": 'No contact matches "{query}".',  # Latin-1: every phone has these quotes
        "gone_title": "Directory deleted",
        "gone": "This directory no longer exists.",
        "denied_title": "Access denied",
        "denied": "This phone may not use this service.",
        "starting_title": "Service unavailable",
        "starting": "The service is starting. Try again in a moment.",
        "unavailable": "Cisco PDM cannot reach CUCM. Try again later.",
        "retry": "Try again in a moment.",
        "kind_mobile": "mob",
        "kind_home": "home",
        "kind_work": "work",
    },
    "de": {
        "dial": "Wählen",
        "edit": "Bearb.",
        "next": "Weiter",
        "prev": "Vorige",
        "search": "Suchen",
        "back": "Zurück",
        "search_title": "Suchen",
        "search_prompt": "Name oder Nummer",
        "name_field": "Name",
        "number_field": "Nummer",
        "page": "Seite {page}/{pages}",
        "results": ("{count} Ergebnis", "{count} Ergebnisse"),
        "empty_title": "Keine Kontakte",
        "empty": "Dieses Verzeichnis ist leer.",
        "no_result": 'Für "{query}" wurde kein Kontakt gefunden.',
        "gone_title": "Verzeichnis gelöscht",
        "gone": "Dieses Verzeichnis gibt es nicht mehr.",
        "denied_title": "Zugriff verweigert",
        "denied": "Dieses Telefon darf diesen Dienst nicht nutzen.",
        "starting_title": "Dienst nicht verfügbar",
        "starting": "Der Dienst startet. Bitte gleich noch einmal versuchen.",
        "unavailable": "Cisco PDM erreicht CUCM nicht. Bitte später erneut versuchen.",
        "retry": "Bitte gleich noch einmal versuchen.",
        "kind_mobile": "mob",
        "kind_home": "priv",
        "kind_work": "Büro",
    },
    "es": {
        "dial": "Marcar",
        "edit": "Editar",
        "next": "Siguien.",
        "prev": "Anterior",
        "search": "Buscar",
        "back": "Atrás",
        "search_title": "Buscar",
        "search_prompt": "Nombre o número",
        "name_field": "Nombre",
        "number_field": "Número",
        "page": "Página {page}/{pages}",
        "results": ("{count} resultado", "{count} resultados"),
        "empty_title": "Sin contactos",
        "empty": "Este directorio está vacío.",
        "no_result": "Ningún contacto coincide con «{query}».",
        "gone_title": "Directorio eliminado",
        "gone": "Este directorio ya no existe.",
        "denied_title": "Acceso denegado",
        "denied": "Este teléfono no tiene acceso a este servicio.",
        "starting_title": "Servicio no disponible",
        "starting": "El servicio se está iniciando. Inténtelo de nuevo en un momento.",
        "unavailable": "Cisco PDM no puede conectar con CUCM. Inténtelo más tarde.",
        "retry": "Inténtelo de nuevo en un momento.",
        "kind_mobile": "móv",
        "kind_home": "casa",
        "kind_work": "trab",
    },
}
LANGUAGES = tuple(TEXTS)
KINDS = ("mobile", "home", "work")  # the contact kinds a phone names (contacts.Contact.kind)
_LANGUAGE_PART = re.compile(r"[_-]")


def kind_names(lang: str) -> dict[str, str]:
    """{kind: its short name} in `lang`, for « Dupont Jean (mob) »."""
    return {k: TEXTS[lang][f"kind_{k}"] for k in KINDS}


def results(lang: str, count: int) -> str:
    """« 3 résultats »: the number of entries a search found, in `lang`."""
    forms = TEXTS[lang]["results"]
    return forms[plural_index(lang, count, len(forms))].format(count=count)


def screen_language(locale: str | None, fallback: str) -> str:
    """The language of a phone's screens for its CUCM locale code ("fr_FR"; "fr-CA" is read
    too): its language part, lowercased, when Cisco PDM has texts in it; else `fallback`
    (phones.language, the Default Screen Language)."""
    if locale:
        lang = _LANGUAGE_PART.split(locale.strip(), maxsplit=1)[0].lower()
        if lang in TEXTS:
            return lang
    return fallback


def language_reason(lang: str, locale: str | None, source: str | None) -> str:
    """Why a phone's screens are in `lang`, for the log and the command line: « fr (fr_FR,
    phone) »; « en (it_IT, phone: no Cisco PDM texts in it, Default Screen Language) »;
    « en (no CUCM User Locale known: Default Screen Language) »."""
    if not locale:
        return f"{lang} (no CUCM User Locale known: Default Screen Language)"
    if screen_language(locale, "") != lang:
        return f"{lang} ({locale}, {source}: no Cisco PDM texts in it, Default Screen Language)"
    return f"{lang} ({locale}, {source})"
