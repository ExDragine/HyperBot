from . import Conflict, Receipt, Unconfirmed, digest, invoke


async def submit_once(store, table, partition, operation, body, channel, validate, guard):
    """Reserve before handoff. An interrupted send can only be looked up."""
    key = digest(table, partition, operation)
    signature = digest(body)

    def claim(s):
        validate(s)
        items = s.setdefault("outbox", {})
        if key in items:
            if items[key]["hash"] != signature:
                raise Conflict("operation changed")
            return False, items[key].get("receipt")
        items[key] = {"hash": signature}
        return True, None

    await guard()
    first, old = await store.apply(table, partition, claim)
    if old:
        return Receipt.model_validate(old)
    await guard()
    validate(await store.apply(table, partition))
    result = await invoke(channel.send, body, key) if first else await invoke(channel.lookup, key)
    if result is None:
        raise Unconfirmed(key)
    receipt = Receipt.model_validate(result)
    if receipt.key != key or not receipt.confirmed:
        raise Unconfirmed(key)
    await guard()

    def finish(s):
        s["outbox"][key]["receipt"] = receipt.model_dump()

    await store.apply(table, partition, finish)
    return receipt
