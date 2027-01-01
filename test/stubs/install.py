"""模块桩安装器：在 sys.modules 中预置假模块，阻止真实第三方库导入。"""

import sys
import types

from .dummies import DummyScheduler


def install_stub(module_name: str, **attrs):
    """在 sys.modules 中安装假模块，阻止真实库被导入。"""
    module = types.ModuleType(module_name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[module_name] = module
    if "." in module_name:
        parent, child = module_name.rsplit(".", 1)
        if parent not in sys.modules:
            install_stub(parent)
        setattr(sys.modules[parent], child, module)
    return module


def install_all_third_party_stubs():
    """安装所有必要的第三方库桩。"""

    install_stub(
        "tools.agent_tools",
        direct_tools=[],
        restricted_tools=[],
        skill_tools=[],
        tool_metadata={},
        subagent_tools={
            "main": [],
            "skills": [],
            "restricted": [],
        },
    )

    sys.modules["tools"].standalone_tools = lambda: types.SimpleNamespace(
        direct_tools=[], restricted_tools=[], skill_tools=[], tool_metadata={},
    )

    install_stub("nonebot_plugin_apscheduler", scheduler=DummyScheduler())
