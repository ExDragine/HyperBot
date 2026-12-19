from ..core import Receipt, invoke


class FunctionDelivery:
    def __init__(self, send, lookup=None):
        self._send, self._lookup = send, lookup

    async def send(self, body: str, key: str) -> Receipt:
        return Receipt.model_validate(await invoke(self._send, body, key))

    async def lookup(self, key: str) -> Receipt | None:
        if not self._lookup:
            return None
        return await invoke(self._lookup, key)
