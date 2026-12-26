---
name: qq-tasks
when_to_use: 例如“每天八点提醒我”“列出我的定时任务”。取消前先核对目标。当前对话的追问和续答不属于自动任务。
description: 创建提醒、查询和管理自动任务。
metadata:
  include_tools: create_scheduled_task list_my_scheduled_tasks cancel_my_scheduled_task pause_my_scheduled_task resume_my_scheduled_task create_reminder
---

创建提醒、查询和管理自动任务。只根据当前请求选择操作和目标。写入前遵守 qq-operation-safety，核实权限和工具结果。
