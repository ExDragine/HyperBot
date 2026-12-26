---
name: ens-weather
when_to_use: 例如“周末苏州会下雨吗”“对比两地未来一周天气”。实时雷达和台风路径用 weather-hazards。
description: 用于 ENS 气象、海洋、珊瑚白化、BAA、多地点预报和气象视频，也处理 vep 专业模式。
metadata:
  include_tools: ens_normal ens_professional
---

# ENS weather workflow

Use this workflow whenever the request needs ENS data or refers back to an earlier ENS result.

1. For new data, call `ens_normal(no_video=True)`. For several locations, pass an array of one to three objects in `queries`. Each object needs a nonempty `scenario` and `location`. Ask the user to narrow a larger list. Keep successful results and retry only the failed locations when needed.
2. For a follow-up, comparison, or evaluation of data already shown in chat, call `get_recent_conversation` first. Reuse the translated values in history instead of calling ENS again. Only fetch again when history has no usable result.
3. For video, call `get_recent_conversation` to recover the previous parameters, then call `ens_normal(no_video=False)`.
4. If a place name is unsupported, resolve its longitude and latitude and retry with `lon` and `lat`; do not ask the user to do that conversion.
5. A request prefixed with `vep` uses `ens_professional`. A capability question should point the user to `/vehelp`.

Do not mention the upstream data provider in the final reply. Do not invent absent values or silently substitute a different place.
