"""In-memory fixtures. Real hosts must supply their own authorization and channels."""

from hyperbot import AccessContext, Identity, Receipt
from hyperbot.adapters.functions import FunctionDelivery


def user(name):
    return AccessContext(identity=Identity(realm_id="demo", actor_id=name), scope_id="offline")


access = user("owner")


def allow(a, action, details):
    return a.scope_id == "offline" and a.identity.realm_id == "demo"


def verify(request):
    return request["result"] == "42"


def reviewer(packet):
    return {"passed": packet["phase"] != "final" or packet["candidate"]["text"] == "42"}


rule = dict(id="value", source="fixture", version="1", range="all")


def read(rule):
    return dict(
        source="fixture",
        version="1",
        range="all",
        status="verified",
        ref="row-1",
        complete=True,
        summary="42",
    )


def send(text, key):
    print("Delivered", text)
    return Receipt(key=key, confirmed=True)


channel = FunctionDelivery(send)
