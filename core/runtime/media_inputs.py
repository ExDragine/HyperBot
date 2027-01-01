"""Apply QQ media limits to the native parts retained for this provider call."""

from dataclasses import dataclass, replace

from pydantic_ai import messages as pai

from core.media import normalize_image_for_model
from core.media_budget import InlineMediaBudget
from core.runtime import inputs

MEDIA_BUDGET_NOTICE = "[媒体未内联：超出本次预算或大小未知；如有附件路径，可分批读取]"


@dataclass(frozen=True)
class MediaInputs:
    model: str
    max_images: int
    max_bytes: int
    role: str | None = None

    def prepare_messages(self, messages: list[pai.ModelMessage]) -> list[pai.ModelMessage]:
        """Newest prompt or tool return first, then attachments in their original order."""
        budget = InlineMediaBudget(max(0, self.max_bytes), max(0, self.max_images))
        result = list(messages)
        for index in reversed(range(len(result))):
            message = result[index]
            if not isinstance(message, pai.ModelRequest):
                continue
            parts = list(message.parts)
            changed = False
            for offset in reversed(range(len(parts))):
                part = parts[offset]
                if isinstance(part, (pai.UserPromptPart, pai.ToolReturnPart)):
                    content = self._bounded(part.content, budget)
                    if content is not part.content:
                        parts[offset] = replace(part, content=content)
                        changed = True
            if changed:
                result[index] = replace(message, parts=parts)
        return result

    def _bounded(self, content, budget):
        items = content if isinstance(content, (list, tuple)) else [content]
        if not any(pai.is_multi_modal_content(item) for item in items):
            return content

        kept = []
        notices = []
        for item in items:
            if not pai.is_multi_modal_content(item):
                kept.append(item)
                continue
            bounded = self._attachment(item, budget)
            if isinstance(bounded, str):
                notices.append(bounded)
            else:
                kept.append(bounded)
        if notices:
            kept.append("\n".join(dict.fromkeys(notices)))
        elif all(a is b for a, b in zip(items, kept, strict=True)):
            return content
        return kept if isinstance(content, (list, tuple)) else kept[0]

    def _attachment(self, item, budget):
        # The host cannot verify the size of a URL or an uploaded-file handle.
        if not isinstance(item, pai.BinaryContent):
            return MEDIA_BUDGET_NOTICE
        kind = item.media_type.partition("/")[0]
        if kind not in inputs.MEDIA_CAPABILITIES:
            kind = "file"
        if not inputs.model_supports(self.model, inputs.MEDIA_CAPABILITIES[kind], role=self.role):
            return inputs.MEDIA_OMITTED_NOTICES[kind]
        if kind == "image":
            image = normalize_image_for_model(item.data)
            if image is None:
                return inputs.INVALID_IMAGE_NOTICE
            if (item.data, item.media_type) != (image.data, image.mime_type):
                item = replace(item, data=image.data, media_type=image.mime_type)
        return item if budget.take(item.data, kind) else MEDIA_BUDGET_NOTICE
