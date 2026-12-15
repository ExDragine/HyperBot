"""Disclose domain tools only while this turn's skill reads are in context."""

from deepagents.middleware.skills import SkillsMiddleware

from .workspace import SKILLS_BACKEND_PATH


class CompactSkillsMiddleware(SkillsMiddleware):
    def format_skills_list(self, skills):
        """Share the conventional path once, preserving SDK annotations and unusual paths."""
        if len(skills) < 2:
            return super().format_skills_list(skills)
        entries = []
        shared = False
        for skill in skills:
            entry = super().format_skills_list([skill])
            path = f"{SKILLS_BACKEND_PATH}/{skill['name']}/SKILL.md"
            suffix = f"\n  -> Read `{path}` for full instructions"
            if skill["path"] == path and entry.endswith(suffix):
                entry = entry.removesuffix(suffix)
                shared = True
            entries.append(entry)
        if shared:
            entries.insert(0, f"技能正文默认路径：{SKILLS_BACKEND_PATH}/<技能名>/SKILL.md，使用前先读取。")
        return "\n".join(entries)

    @property
    def name(self) -> str:
        # Replace the built-in SkillsMiddleware in its original graph slot.
        return "SkillsMiddleware"


class TurnSkillsMiddleware(CompactSkillsMiddleware):
    def _disclose_skill_tools(self, request, reads, resolved):
        # Skill access ends at the next user message. The harness may place
        # pinned skill instructions immediately before the current message.
        current_user = next(
            (
                index for index in range(len(request.messages) - 1, -1, -1)
                if request.messages[index].type == "human"
                and not request.messages[index].additional_kwargs.get("lc_source")
            ),
            0,
        )
        while current_user and request.messages[current_user - 1].additional_kwargs.get("lc_source") == "pinned_skill":
            current_user -= 1
        current_reads = [read for read in reads if read[0] >= current_user]
        return super()._disclose_skill_tools(request, current_reads, resolved)
