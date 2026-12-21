"""The registry of phone provider adapters. To add a provider: write adapters/<name>.py (a subclass of base.Adapter) and list it here."""
from raptor.telephony.adapters.exotel import Exotel
from raptor.telephony.adapters.generic import Generic
from raptor.telephony.adapters.myoperator import MyOperator
from raptor.telephony.adapters.ozonetel import Ozonetel
from raptor.telephony.adapters.tata_smartflo import TataSmartflo
from raptor.telephony.adapters.twilio import Twilio

ADAPTERS = {a.name: a for a in (TataSmartflo(), Exotel(), Twilio(), MyOperator(), Ozonetel(), Generic())}
NAMES = tuple(ADAPTERS)          # the same names as the check constraint in db/migrations/2026-12-21_phone_provider_calls.sql


def get(name: str):
    if name not in ADAPTERS:
        raise ValueError(f"Unknown phone provider: {name}")
    return ADAPTERS[name]
