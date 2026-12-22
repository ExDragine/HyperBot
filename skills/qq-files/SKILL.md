---
name: qq-files
when_to_use: 例如“把群文件移到资料夹”“找好友发来的文件”。只分析已上传的文档时直接读工作区。
description: 查询或管理 QQ 群文件、文件夹及好友文件。
metadata:
  include_tools: upload_private_file upload_group_file get_private_file_download_url persist_group_file get_group_file_download_url get_group_files move_group_file rename_group_file delete_group_file create_group_folder rename_group_folder delete_group_folder
---

查询或管理 QQ 群文件、文件夹及好友文件。只根据当前请求选择操作和目标。写入前遵守 qq-operation-safety，核实权限和工具结果。

只有当前群的群主或管理员能转存、移动、重命名和删除群文件，或创建、重命名和删除群文件夹。工具会实时复核身份。
