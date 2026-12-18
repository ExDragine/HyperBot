"""测试桩：用于替代重量级第三方库的假实现。"""

import types


class DummyScheduler:
    def add_listener(self, *_args, **_kwargs):
        return None

    def add_job(self, *_args, **_kwargs):
        return None

    def pause_job(self, *_args, **_kwargs):
        return None

    def reschedule_job(self, *_args, **_kwargs):
        return None

    def remove_job(self, *_args, **_kwargs):
        return None

    def get_job(self, *_args, **_kwargs):
        return types.SimpleNamespace(next_run_time=None)
