---
name: qq-account
when_to_use: 例如“查群成员资料”“处理好友申请”。群禁言、群公告和入群审批用 qq-group。
description: 好友申请与管理、账号资料、在线状态、群和成员信息查询。
metadata:
  include_tools: send_friend_nudge send_profile_like delete_friend get_friend_requests accept_friend_request reject_friend_request get_login_info get_impl_info get_user_profile get_friend_list get_friend_info get_group_list get_group_info get_group_member_list get_group_member_info get_peer_pins set_peer_pin set_avatar set_nickname set_bio get_custom_face_url_list get_cookies get_csrf_token
---

好友申请与管理、账号资料、在线状态、群和成员信息查询。只根据当前请求选择操作和目标。写入前遵守 qq-operation-safety，核实权限和工具结果。

只有机器人超级用户可以处理好友申请、删除好友、调整会话置顶、修改头像、昵称和个性签名，或读取 Cookie 和 CSRF 令牌。不要在聊天回复中展示账号凭据。
