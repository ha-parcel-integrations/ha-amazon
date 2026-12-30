"""Italian: amazon.it."""

from ...const import ParcelStatus
from .base import SKIP, Locale

LOCALE = Locale(
    # "Consegnato <day> <month>", "Rimborsato" and "Reso completo" (#106).
    status_confirmed={
        "consegnato": ParcelStatus.DELIVERED,
        "rimborsato": SKIP,
        "reso completo": SKIP,
        "reso avviato": SKIP,
    },
    status_plausible={
        "arriverà": ParcelStatus.IN_TRANSIT,
        # Also "In arrivo oggi": says the day, not that it left the depot.
        "in arrivo": ParcelStatus.IN_TRANSIT,
        # "Ritirato 25 settembre": collected from an Amazon Locker.
        "ritirato": ParcelStatus.DELIVERED,
        "consegna prevista": ParcelStatus.IN_TRANSIT,
        "non ancora spedito": ParcelStatus.REGISTERED,
        "spedito": ParcelStatus.IN_TRANSIT,
        "in consegna": ParcelStatus.OUT_FOR_DELIVERY,
        "annullato": SKIP,
        "reso": SKIP,
    },
    months_confirmed={
        "settembre": 9,
        "ottobre": 10,
        "novembre": 11,
        "dicembre": 12,
    },
    months_plausible={
        "gennaio": 1,
        "febbraio": 2,
        "marzo": 3,
        "aprile": 4,
        "maggio": 5,
        "giugno": 6,
        "luglio": 7,
        "agosto": 8,
    },
    today=("oggi",),
    tomorrow=("domani",),
    upcoming_weekdays=(
        "lunedì",
        "martedì",
        "mercoledì",
        "giovedì",
        "venerdì",
        "sabato",
        "domenica",
    ),
    yesterday=("ieri",),
    collected=("ritirato",),
    arrival=(r"in\s+arrivo\s+(?P<rel>oggi|domani)",),
    # "Consegna con Amazon", "Consegna con Poste Italiane" (#110).
    delivery_by=("Consegna da", "Consegna con"),
    # The card header when Amazon names no courier.
    unnamed_carrier_headers=("informazioni di consegna",),
)
