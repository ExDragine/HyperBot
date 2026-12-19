import pytest

from hyperbot import AccessContext, AdvancedHarness, Identity


def user(name, scope="team"):
    return AccessContext(identity=Identity(realm_id="r", actor_id=name), scope_id=scope)


@pytest.fixture
def advanced_harness():
    pytest.importorskip("pydantic_monty")
    pytest.importorskip("stackone_defender")
    return AdvancedHarness()


@pytest.fixture(params=["core", "advanced"])
def harness_profile(request):
    if request.param == "advanced":
        return request.getfixturevalue("advanced_harness")
    return None


@pytest.fixture
def a():
    return user("one")


@pytest.fixture
def allow():
    return lambda *_: True


@pytest.fixture
def now():
    return [100000.0]
