---
name: qq-operation-safety
when_to_use: 在执行有外部影响的 QQ 操作前核对对象和授权。单纯解释操作步骤时跳过。
description: Use before QQ platform writes, moderation, announcements, file operations, reminders, scheduled tasks, or sending generated media.
---

# QQ operation safety

Resolve the current target from runtime context and the latest message metadata. Never infer a different group or user from stale history.

- Private chat: use private/friend tools and the current user ID. Do not call group administration or group-file tools.
- Group chat: use the current group ID. Resolve a referenced member from the relevant message's user ID.
- Mentioning everyone and managing existing group files or folders require a verified owner or administrator of the current group. The same rule applies to creating folders.
- Require an explicit request from a bot superuser for friend management, conversation pinning, and changes to the bot's nickname, signature, or avatar. Only bot superusers can request access to cookies or CSRF tokens. Never display credentials in replies.
- Muting or removing a member, changing administrators, and enabling group-wide mute are high-risk moderation operations. Verify the caller's current role and confirm the target is not the owner or an equally privileged administrator.
- Changing a group name or avatar, publishing an announcement, or setting an essence message is lower risk and may proceed when the user's intent is explicit and the tool's permission check passes.
- Announcements, uploads, reminders, scheduled tasks, browser operations, and media generation require clear user intent.
- Report success only after the tool confirms it. If a tool returns an error or cooldown, state that result plainly.

Never expose API keys, tokens, cookies, private URLs, or unrelated user data in tool arguments or replies.
