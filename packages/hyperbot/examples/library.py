"""Version a private dataset without an API key, network calls or a running bot."""

import asyncio

from hyperbot import AccessContext, ActionPolicy, Identity, Library, Product, SQLiteStore


async def main():
    owner = AccessContext(identity=Identity(realm_id="demo", actor_id="alice"), scope_id="reports")

    def authorize(access, action, details):
        return access == owner and action in {"library_read", "library_save", "library_manage"}

    async with SQLiteStore() as store:
        library = Library(storage=store, authorize=authorize)
        first = await library.save(owner, Product(name="totals", kind="dataset", content="[40,2]"))
        key = first["id"]
        await library.save(owner, Product(name="totals", kind="dataset", content="[42]"), key=key, expected=1)
        restored = await library.rollback(owner, key, 1, 2)
        assert restored["version"] == 3
        assert (await library.get(owner, key))["content"] == "[40,2]"
        publish = ActionPolicy(scope="code", risk="external")
        assert publish.decide(["library"]) == "deny"
        assert publish.decide(["library", "code"]) == "approve"
        print("Restored dataset as v3. Publishing requires separate approval.")


if __name__ == "__main__":
    asyncio.run(main())
