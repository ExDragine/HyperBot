"""Atlas and explicit GroupAgent tasks share one task engine."""

from hyperbot import AccessContext, Atlas, GroupAgent, Identity, SQLiteStore
from hyperbot.atlas import Atlas as AtlasEngine
from hyperbot.atlas.models import Task


def test_atlas_is_the_public_class_across_import_paths():
    assert Atlas.__name__ == "Atlas"
    assert Atlas is AtlasEngine


async def test_group_runtime_can_reopen_atlas_tasks_in_the_same_scope(tmp_path):
    access = AccessContext(identity=Identity(realm_id="demo", actor_id="alice"), scope_id="room")

    def allow(who, action, details):
        return who == access

    async with SQLiteStore(tmp_path) as store:
        atlas = Atlas(storage=store, authorize=allow)
        submitted = await atlas.submit(access, "job", "Review the proposal")
        assert isinstance(submitted, Task)

    async with SQLiteStore(tmp_path) as store:
        engine = GroupAgent(storage=store, authorize=allow).runtime()
        assert type(engine) is Atlas
        assert await engine.get(access, "job") == submitted
