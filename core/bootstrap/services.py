"""Wire the Milky host once regardless of NoneBot plugin load order."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from core.infrastructure.configs import RuntimeConfig, current_config

if TYPE_CHECKING:
    from core.application.tasks.manager import TaskManager


@dataclass(slots=True)
class BotServices:
    config: RuntimeConfig | None = None
    tasks: TaskManager | None = None

    def configuration(self) -> RuntimeConfig:
        if self.config is None:
            self.config = current_config()
        return self.config


def host(driver=None) -> BotServices:
    if driver is None:
        from nonebot import get_driver

        driver = get_driver()
    services = getattr(driver, "_hyperbot_services", None)
    if services is None:
        services = BotServices()
        vars(driver)["_hyperbot_services"] = services
    return services


def bot_config() -> RuntimeConfig:
    return host().configuration()



def configure_milky() -> None:
    from core.adapters.milky.bindings.milky_services import milky_services
    from core.application.qq.qq_services import bind_qq_services

    bind_qq_services(milky_services)


def task_manager() -> TaskManager:
    manager = host().tasks
    if manager is None:
        raise RuntimeError("Clockwork is not running")
    return manager


def configure_tasks(scheduler, engine):
    from core.adapters.scheduler.task_manager import build_task_manager

    configure_milky()
    manager = build_task_manager(scheduler, engine)
    services = host()
    executor = task_executor(manager, config=services.configuration())
    manager.set_job_func(executor.execute)
    services.tasks = manager
    return manager


def task_executor(manager: TaskManager, *, config: RuntimeConfig | None = None):
    from core.adapters.scheduler.dispatch import HandlerDispatcher
    from core.application.tasks.task_execution import TaskExecutor

    snapshot = config or current_config()
    return TaskExecutor(manager, HandlerDispatcher(manager, snapshot), lambda: snapshot.AGENT_JOB_TIMEOUT_SECONDS)
