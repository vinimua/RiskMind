"""Resolve local case references using the caller's verified investigation ID."""

import re


_CASE_REFERENCE = re.compile(r"本案件?|此案|当前案件|这个案件|这次")


def resolve_case_reference(question: str, *, investigation_id: str | None = None) -> dict | None:
    mentions = list(dict.fromkeys(_CASE_REFERENCE.findall(question)))
    if not mentions:
        return None
    return {
        "mentions": mentions,
        "investigation_id": investigation_id,
        "basis": "authorized_investigation" if investigation_id is not None else "unresolved",
    }


CASE_REFERENCE_RULE = (
    "case_reference 由后端提供。investigation_id 为空表示当前案件未确定。"
    "已绑定案件仅确认案件身份，模型版本和批次仍需独立证据。"
    "历史案例或相似检索结果不能填补未确定的案件，也不能作为本案批次事实。"
    "遵守用户指定的材料范围。若任务必须取得本案事实而案件未确定，"
    "先请用户明确案件；若问题只问指定材料能否支持结论，可以直接说明证据边界。"
)
