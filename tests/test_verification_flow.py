"""入群验证流程编排测试（FR1/FR2/FR5/FR6/FR7/FR8/FR9）。"""

from __future__ import annotations

from collections.abc import Generator
from typing import Any

import pytest

from src.plugins.nonebot_plugin_fanqie_verify.services.verification import (
    notice_render as _notice_render,
)


def _reply_text(reply: object) -> str:
    """把流程回复统一成可断言文本。

    2026-10-07 起「验证通过」返回的是**回执卡片**（含已确认公告说明），
    卡片本身不能直接 ``in``；这里拼出与卡片同口径的文本再断言。
    """
    if isinstance(reply, _notice_render.Card):
        parts = [reply.title, *reply.lines]
        parts.extend(row.preview for row in reply.rows if row.preview)
        parts.extend(row.id_text for row in reply.rows if row.id_text)
        parts.extend(row.badge for row in reply.rows if row.badge)
        return " ".join(part for part in parts if part)
    return str(reply)


from src.plugins.nonebot_plugin_fanqie_verify.services.verification import (
    admin_decision,
    flow as flow_module,
    get_session_store,
    handle_admin_decision_timeout,
    handle_reminder,
    handle_submission,
    handle_timeout,
    restore_pending_sessions,
    review_verification,
    start_verification,
)


class FakeBot:
    """最小 OneBot11 Bot 替身。"""

    self_id = "bot1"

    def __init__(
        self, *, muted_until: int = 0, in_group: bool = True, role: str = "member"
    ) -> None:
        self.calls: list[Any] = []
        self.muted_until = muted_until
        self.in_group = in_group
        self.role = role

    async def send_group_msg(self, **kwargs: Any) -> None:
        self.calls.append(("send_group_msg", kwargs))

    async def set_group_kick(self, **kwargs: Any) -> None:
        self.calls.append(("set_group_kick", kwargs))

    async def set_group_ban(self, **kwargs: Any) -> None:
        self.calls.append(("set_group_ban", kwargs))

    async def send_private_msg(self, **kwargs: Any) -> None:
        self.calls.append(("send_private_msg", kwargs))

    async def get_group_member_info(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("get_group_member_info", kwargs))
        if not self.in_group:
            from nonebot.adapters.onebot.v11.exception import ActionFailed

            raise ActionFailed(retcode=100, retmsg="member not found", data=None)
        return {
            "user_id": kwargs.get("user_id", 0),
            "role": self.role,
            "card": "",
            "nickname": "某用户",
            "shut_up_timestamp": self.muted_until,
        }

    async def call_api(self, api: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("call_api", api, kwargs))
        return {"card": "某用户", "nickname": "某用户"}


@pytest.fixture(autouse=True)
def _fresh_store() -> Generator[None]:
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification import (
        session,
    )

    before = session._store
    session._store = None
    try:
        yield
    finally:
        session._store = before


@pytest.fixture(autouse=True)
def _lenient_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认让测试群 123 通过策略检查（配置作者节点，作者不在白名单约束）。"""
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification import (
        policy as policy_module,
    )
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification.policy import (
        AuthorEntry,
        GroupPolicy,
        VerificationPolicy,
    )

    monkeypatch.setattr(
        policy_module,
        "_policy_cache",
        VerificationPolicy(
            require_all=False,
            required_elements=frozenset({"book_name", "author"}),
            groups={
                123: GroupPolicy(
                    group_id=123,
                    authors=(AuthorEntry(name="阿百川大鬼"),),
                ),
            },
        ),
    )


@pytest.mark.asyncio
async def test_start_verification_sends_guide() -> None:
    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)

    assert get_session_store().is_waiting("123", "10001") is True
    send_calls = [c for c in bot.calls if c[0] == "send_group_msg"]
    assert len(send_calls) == 1
    assert "欢迎新人进群" in str(send_calls[0][1]["message"])


@pytest.mark.asyncio
async def test_start_verification_skips_non_monitored_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """群不在监控范围（未配置群节点）时应跳过验证，不建会话不发引导。"""
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification import (
        policy as policy_module,
    )
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification.policy import (
        AuthorEntry,
        GroupPolicy,
        VerificationPolicy,
    )

    monkeypatch.setattr(
        policy_module,
        "_policy_cache",
        VerificationPolicy(
            require_all=False,
            required_elements=frozenset({"book_name", "author"}),
            groups={
                456: GroupPolicy(
                    group_id=456,
                    authors=(AuthorEntry(name="阿百川大鬼"),),
                ),
            },
        ),
    )

    bot: Any = FakeBot()
    record = await start_verification(bot, group_id=123, user_id=10001)

    assert record is None
    assert get_session_store().is_waiting("123", "10001") is False
    send_calls = [c for c in bot.calls if c[0] == "send_group_msg"]
    assert send_calls == []


@pytest.mark.asyncio
async def test_handle_submission_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """有效截图应通过验证并发送欢迎消息。"""

    async def fake_recognize(url: str, *, models: list[str] | None = None) -> Any:
        _ = (url, models)
        return {
            _m: _ocr_result_with_evidence() for _m in (models or ["PaddleOCR-VL-1.6"])
        }

    monkeypatch.setattr(flow_module, "recognize_image_url_multi", fake_recognize)

    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)

    reply = await handle_submission(
        bot,
        group_id=123,
        user_id=10001,
        image_url="https://example.com/shelf.png",
    )

    assert "验证通过" in _reply_text(reply)
    assert get_session_store().get("123", "10001").status == "approved"  # type: ignore[union-attr]
    welcomes = [c for c in bot.calls if c[0] == "send_group_msg"]
    assert any("欢迎新人进群" in str(c[1]["message"]) for c in welcomes)


@pytest.mark.asyncio
async def test_vision_review_vetoes(monkeypatch: pytest.MonkeyPatch) -> None:
    """OCR 通过但视觉复核否决时，应拒绝。"""
    from unittest.mock import AsyncMock

    async def fake_recognize(url: str, *, models: list[str] | None = None) -> Any:
        _ = (url, models)
        return {
            _m: _ocr_result_with_evidence() for _m in (models or ["PaddleOCR-VL-1.6"])
        }

    monkeypatch.setattr(flow_module, "recognize_image_url_multi", fake_recognize)
    monkeypatch.setattr(
        flow_module.vision,
        "vision_fallback",
        AsyncMock(
            return_value=flow_module.vision.VisionVerdict(
                passed=False, reason="未识别到书评详情标题"
            )
        ),
    )

    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)
    reply = await handle_submission(
        bot, group_id=123, user_id=10001, image_url="https://example.com/shelf.png"
    )

    assert "验证未通过" in _reply_text(reply)


@pytest.mark.asyncio
async def test_vision_review_approves(monkeypatch: pytest.MonkeyPatch) -> None:
    """OCR 通过且视觉复核通过时，应放行。"""
    from unittest.mock import AsyncMock

    async def fake_recognize(url: str, *, models: list[str] | None = None) -> Any:
        _ = (url, models)
        return {
            _m: _ocr_result_with_evidence() for _m in (models or ["PaddleOCR-VL-1.6"])
        }

    monkeypatch.setattr(flow_module, "recognize_image_url_multi", fake_recognize)
    monkeypatch.setattr(
        flow_module.vision,
        "vision_fallback",
        AsyncMock(
            return_value=flow_module.vision.VisionVerdict(passed=True, reason=None)
        ),
    )

    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)
    reply = await handle_submission(
        bot, group_id=123, user_id=10001, image_url="https://example.com/shelf.png"
    )

    assert "验证通过" in _reply_text(reply)


@pytest.mark.asyncio
async def test_ocr_disabled_skips_ocr_and_uses_vision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FANQIE_OCR_ENABLED=False 时应跳过 OCR，直接由视觉模型判定。"""
    from unittest.mock import AsyncMock

    from src.plugins.nonebot_plugin_fanqie_verify.core.config import plugin_config

    recognize_calls: list[str] = []

    async def fake_recognize(url: str, *, models: list[str] | None = None) -> Any:
        _ = models
        recognize_calls.append(url)
        return {_m: _ocr_result_with_evidence() for _m in ["PaddleOCR-VL-1.6"]}

    monkeypatch.setattr(flow_module, "recognize_image_url_multi", fake_recognize)
    monkeypatch.setattr(plugin_config, "fanqie_ocr_enabled", False)
    monkeypatch.setattr(
        flow_module.vision,
        "vision_fallback",
        AsyncMock(
            return_value=flow_module.vision.VisionVerdict(passed=True, reason=None)
        ),
    )

    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)
    reply = await handle_submission(
        bot, group_id=123, user_id=10001, image_url="https://example.com/shelf.png"
    )

    assert recognize_calls == []  # OCR 完全未被调用
    assert "验证通过" in _reply_text(reply)
    record = get_session_store().get("123", "10001")
    assert record is not None
    assert record.status == "approved"


@pytest.mark.asyncio
async def test_vision_pass_vetoed_when_reviewer_is_author(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """**仅视觉路径**（生产在用）：模型判通过、但书评发布者是白名单作者 → 仍要拒绝。

    用户 2026-10-08 新增的边界。这条是确定性兜底 —— 提示词里虽然写了该规则，
    但不能把「拦不拦」寄托在模型是否听话上（那条路径直接采信模型的 passed）。
    """
    from unittest.mock import AsyncMock

    from src.plugins.nonebot_plugin_fanqie_verify.core.config import plugin_config
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification import policy

    monkeypatch.setattr(plugin_config, "fanqie_ocr_enabled", False)
    monkeypatch.setattr(
        flow_module.vision,
        "vision_fallback",
        AsyncMock(
            return_value=flow_module.vision.VisionVerdict(
                passed=True,  # ← 模型说通过
                reason=None,
                is_self_review=True,
                reader_name="百舸川掮客",  # ← 但发布者是作者
                book_name="综漫：吉他雇佣兵无法找到归宿？",
                author="百舸川掮客",
            )
        ),
    )
    monkeypatch.setattr(
        policy,
        "reviewer_author_reason",
        lambda _gid, name: (
            "书评发布者是本群作者（百舸川掮客）" if name == "百舸川掮客" else None
        ),
    )

    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)
    reply = await handle_submission(
        bot, group_id=123, user_id=10001, image_url="https://example.com/shelf.png"
    )

    text = _reply_text(reply)
    assert "发布者是本群作者" in text
    record = get_session_store().get("123", "10001")
    assert record is not None
    assert record.status != "approved"  # 没被放行


@pytest.mark.asyncio
async def test_vision_pass_allowed_for_ordinary_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """对照组：发布者是普通读者 → 照常通过（别把规则做成一律拒绝）。"""
    from unittest.mock import AsyncMock

    from src.plugins.nonebot_plugin_fanqie_verify.core.config import plugin_config
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification import policy

    monkeypatch.setattr(plugin_config, "fanqie_ocr_enabled", False)
    monkeypatch.setattr(
        flow_module.vision,
        "vision_fallback",
        AsyncMock(
            return_value=flow_module.vision.VisionVerdict(
                passed=True,
                reason=None,
                is_self_review=True,
                reader_name="路过的读者",
            )
        ),
    )
    monkeypatch.setattr(policy, "reviewer_author_reason", lambda _gid, _name: None)

    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)
    reply = await handle_submission(
        bot, group_id=123, user_id=10001, image_url="https://example.com/shelf.png"
    )

    assert "验证通过" in _reply_text(reply)


@pytest.mark.asyncio
async def test_notice_gate_runs_on_vision_only_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """**回归**：仅视觉模式（生产配置）下公告闸门必须生效，且**先查公告再验图**。

    2026-10-07 的 bug：闸门原先只写在 OCR 路径的 ``_decide_reject_reason`` 里，
    而生产 ``FANQIE_OCR_ENABLED=false`` 走的是视觉路径 —— 闸门**从未执行**，
    成员未确认公告也能通过。
    """
    from unittest.mock import AsyncMock

    from src.plugins.nonebot_plugin_fanqie_verify.core.config import plugin_config
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification import notices

    vision_calls: list[str] = []

    async def fake_vision(image_url: str, group_id: int) -> Any:
        vision_calls.append(image_url)
        _ = group_id
        return flow_module.vision.VisionVerdict(passed=True, reason=None)

    monkeypatch.setattr(plugin_config, "fanqie_ocr_enabled", False)
    monkeypatch.setattr(
        flow_module.vision, "vision_fallback", AsyncMock(side_effect=fake_vision)
    )
    monkeypatch.setattr(notices, "set_path_override", notices.set_path_override)

    bot: Any = FakeBot()
    # 本群绑定一条公告，且该成员**未**确认阅读
    monkeypatch.setattr(
        notices,
        "load_bindings",
        AsyncMock(return_value={123: ("N1",)}),
    )
    monkeypatch.setattr(
        notices,
        "check_notice_read",
        AsyncMock(
            return_value=notices.NoticeGate(
                blocked=True,
                reason="未确认阅读群公告",
                detail={"unread": ["N1"], "read": [], "bound": ["N1"]},
            )
        ),
    )

    await start_verification(bot, group_id=123, user_id=10001)
    reply = await handle_submission(
        bot, group_id=123, user_id=10001, image_url="https://example.com/shelf.png"
    )

    text = _reply_text(reply)
    assert "请先确认阅读群公告" in text
    assert "不消耗验证次数" in text
    assert "N1" in text  # 拿不到公告列表时显示 id，成员仍知道该确认哪条
    # 关键 1：**没有**调用视觉模型（先查公告、再验图）
    assert vision_calls == []
    # 关键 2：**不消耗重试次数**，会话仍在等待（用户 2026-10-07 拍板）
    record = get_session_store().get("123", "10001")
    assert record is not None
    assert record.status == "waiting"
    assert record.retry_count == 0


@pytest.mark.asyncio
async def test_notice_gate_block_shows_index_when_listing_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """能拿到公告列表时，拦截图里用**序号**指路（与列表命令同一套顺序）。"""
    from unittest.mock import AsyncMock

    from src.plugins.nonebot_plugin_fanqie_verify.core.config import plugin_config
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification import notices

    monkeypatch.setattr(plugin_config, "fanqie_ocr_enabled", False)
    monkeypatch.setattr(
        flow_module.vision,
        "vision_fallback",
        AsyncMock(
            return_value=flow_module.vision.VisionVerdict(passed=True, reason=None)
        ),
    )
    monkeypatch.setattr(
        notices, "load_bindings", AsyncMock(return_value={123: ("N1", "N2")})
    )
    monkeypatch.setattr(
        notices,
        "check_notice_read",
        AsyncMock(
            return_value=notices.NoticeGate(
                blocked=True,
                reason="未确认阅读群公告",
                detail={"unread": ["N2"], "read": ["N1"], "bound": ["N1", "N2"]},
            )
        ),
    )
    monkeypatch.setattr(
        notices,
        "fetch_group_notices",
        AsyncMock(
            return_value=[
                notices.parse_notice({
                    "notice_id": "N1",
                    "message": {"text": "群规一"},
                }),
                notices.parse_notice({
                    "notice_id": "N2",
                    "message": {"text": "群规二"},
                }),
            ]
        ),
    )

    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)
    reply = await handle_submission(
        bot, group_id=123, user_id=10001, image_url="https://example.com/shelf.png"
    )

    text = _reply_text(reply)
    assert "#2" in text  # N2 是列表里的第 2 条（主文本用序号）
    assert "群规二" in text  # 带正文预览，方便成员对上号
    assert "未确认" in text


@pytest.mark.asyncio
async def test_pass_receipt_reports_confirmed_notices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证通过的回执必须**说明公告确认情况**（用户 2026-10-07 指出缺失）。"""
    from unittest.mock import AsyncMock

    from src.plugins.nonebot_plugin_fanqie_verify.core.config import plugin_config
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification import notices

    monkeypatch.setattr(plugin_config, "fanqie_ocr_enabled", False)
    monkeypatch.setattr(
        flow_module.vision,
        "vision_fallback",
        AsyncMock(
            return_value=flow_module.vision.VisionVerdict(passed=True, reason=None)
        ),
    )
    monkeypatch.setattr(
        notices, "load_bindings", AsyncMock(return_value={123: ("N1", "N2")})
    )
    monkeypatch.setattr(
        notices,
        "check_notice_read",
        AsyncMock(
            return_value=notices.NoticeGate(
                blocked=False,
                detail={"read": ["N1", "N2"], "bound": ["N1", "N2"]},
            )
        ),
    )
    monkeypatch.setattr(
        notices,
        "fetch_group_notices",
        AsyncMock(
            return_value=[
                notices.parse_notice({
                    "notice_id": "N1",
                    "message": {"text": "群规一"},
                }),
                notices.parse_notice({
                    "notice_id": "N2",
                    "message": {"text": "群规二"},
                }),
            ]
        ),
    )

    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)
    reply = await handle_submission(
        bot, group_id=123, user_id=10001, image_url="https://example.com/shelf.png"
    )

    assert isinstance(reply, _notice_render.Card)
    text = _reply_text(reply)
    assert "验证通过" in text
    # 卡片里要能看到「已确认阅读公告 1、2（本群共要求 2 条）」
    assert "已确认阅读公告" in text
    assert "#1、#2" in text
    assert "群规一" in text


@pytest.mark.asyncio
async def test_pass_receipt_mentions_no_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """没绑定公告时回执要说明「未设置」，而不是装作已校验。"""
    from unittest.mock import AsyncMock

    from src.plugins.nonebot_plugin_fanqie_verify.core.config import plugin_config
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification import notices

    monkeypatch.setattr(plugin_config, "fanqie_ocr_enabled", False)
    monkeypatch.setattr(
        flow_module.vision,
        "vision_fallback",
        AsyncMock(
            return_value=flow_module.vision.VisionVerdict(passed=True, reason=None)
        ),
    )
    monkeypatch.setattr(notices, "load_bindings", AsyncMock(return_value={}))

    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)
    reply = await handle_submission(
        bot, group_id=123, user_id=10001, image_url="https://example.com/shelf.png"
    )

    assert "本群未设置验证公告" in _reply_text(reply)


@pytest.mark.asyncio
async def test_ocr_disabled_vision_unavailable_counts_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OCR 停用时视觉模型不可用，应按识别失败计次（消耗重试次数）。"""
    from unittest.mock import AsyncMock

    from src.plugins.nonebot_plugin_fanqie_verify.core.config import plugin_config

    monkeypatch.setattr(plugin_config, "fanqie_ocr_enabled", False)
    monkeypatch.setattr(plugin_config, "fanqie_max_attempts", 3)
    monkeypatch.setattr(
        flow_module.vision, "vision_fallback", AsyncMock(return_value=None)
    )

    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)
    reply = await handle_submission(
        bot, group_id=123, user_id=10001, image_url="https://example.com/shelf.png"
    )

    assert "识别失败" in _reply_text(reply)
    record = get_session_store().get("123", "10001")
    assert record is not None
    assert record.retry_count == 1


@pytest.mark.asyncio
async def test_handle_submission_insufficient_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """信息不足应提示重试并计数，不直接踢出。"""

    async def fake_recognize(url: str, *, models: list[str] | None = None) -> Any:
        _ = (url, models)
        return {_m: _ocr_result_empty() for _m in (models or ["PaddleOCR-VL-1.6"])}

    monkeypatch.setattr(flow_module, "recognize_image_url_multi", fake_recognize)

    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)

    reply = await handle_submission(
        bot,
        group_id=123,
        user_id=10001,
        image_url="https://example.com/blank.png",
    )

    assert "剩余尝试次数" in _reply_text(reply)
    record = get_session_store().get("123", "10001")
    assert record is not None
    assert record.retry_count == 1
    assert record.status == "waiting"


@pytest.mark.asyncio
async def test_handle_submission_other_review_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """他人书评（无「我」徽章）应视为信息不足并重试。"""

    async def fake_recognize(url: str, *, models: list[str] | None = None) -> Any:
        _ = (url, models)
        return {
            _m: _ocr_result_other_review() for _m in (models or ["PaddleOCR-VL-1.6"])
        }

    monkeypatch.setattr(flow_module, "recognize_image_url_multi", fake_recognize)

    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)

    reply = await handle_submission(
        bot,
        group_id=123,
        user_id=10001,
        image_url="https://example.com/other.png",
    )

    assert "剩余尝试次数" in _reply_text(reply)
    record = get_session_store().get("123", "10001")
    assert record is not None
    assert record.retry_count == 1
    assert record.status == "waiting"


@pytest.mark.asyncio
async def test_handle_submission_reject_notifies_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """判定拒绝应结束会话并私信管理员决策（不禁言）。"""
    from src.plugins.nonebot_plugin_fanqie_verify.core.config import plugin_config
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification import (
        policy as policy_module,
    )
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification.policy import (
        AuthorEntry,
        GroupPolicy,
        VerificationPolicy,
    )

    monkeypatch.setattr(plugin_config, "fanqie_admin_ids", {90001})
    monkeypatch.setattr(plugin_config, "fanqie_notify_channel", "group")
    monkeypatch.setattr(
        policy_module,
        "_policy_cache",
        VerificationPolicy(
            require_all=False,
            required_elements=frozenset({"book_name", "author"}),
            groups={
                123: GroupPolicy(
                    group_id=123,
                    authors=(AuthorEntry(name="张三"),),
                ),
            },
        ),
    )

    async def fake_recognize(url: str, *, models: list[str] | None = None) -> Any:
        _ = (url, models)
        return {
            _m: _ocr_result_with_author("李四")
            for _m in (models or ["PaddleOCR-VL-1.6"])
        }

    monkeypatch.setattr(flow_module, "recognize_image_url_multi", fake_recognize)

    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)

    reply = await handle_submission(
        bot,
        group_id=123,
        user_id=10001,
        image_url="https://example.com/bad.png",
    )

    assert "验证未通过" in _reply_text(reply)
    # 回归修复：首次未通过不再直接转管理员，而是计入重试并停留在 waiting
    assert "剩余尝试次数" in _reply_text(reply)
    record = get_session_store().get("123", "10001")
    assert record is not None
    assert record.status == "waiting"
    assert record.retry_count == 1
    bans = [c for c in bot.calls if c[0] == "set_group_ban"]
    assert bans == []
    # 未达上限时不应通知管理员（任何渠道）
    notices = [c for c in bot.calls if c[0] in ("send_group_msg", "send_private_msg")]
    assert not any("/keep" in str(c[1]["message"]) for c in notices)


@pytest.mark.asyncio
async def test_handle_submission_policy_rejects_missing_element(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """策略要求指定元素但截图缺少时应拒绝。"""
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification import (
        policy as policy_module,
    )
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification.policy import (
        AuthorEntry,
        GroupPolicy,
        VerificationPolicy,
    )

    monkeypatch.setattr(
        policy_module,
        "_policy_cache",
        VerificationPolicy(
            require_all=False,
            required_elements=frozenset({"book_name", "author", "rating"}),
            groups={
                123: GroupPolicy(
                    group_id=123,
                    authors=(AuthorEntry(name="阿百川大鬼"),),
                ),
            },
        ),
    )

    async def fake_recognize(url: str, *, models: list[str] | None = None) -> Any:
        _ = (url, models)
        return {
            _m: _ocr_result_with_evidence() for _m in (models or ["PaddleOCR-VL-1.6"])
        }

    monkeypatch.setattr(flow_module, "recognize_image_url_multi", fake_recognize)

    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)

    reply = await handle_submission(
        bot,
        group_id=123,
        user_id=10001,
        image_url="https://example.com/shelf.png",
    )

    assert "验证未通过" in _reply_text(reply)
    record = get_session_store().get("123", "10001")
    assert record is not None
    assert record.status == "waiting"
    assert record.retry_count == 1


@pytest.mark.asyncio
async def test_handle_submission_policy_rejects_author(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """作者不在白名单时应拒绝。"""
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification import (
        policy as policy_module,
    )
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification.policy import (
        AuthorEntry,
        GroupPolicy,
        VerificationPolicy,
    )

    monkeypatch.setattr(
        policy_module,
        "_policy_cache",
        VerificationPolicy(
            require_all=False,
            required_elements=frozenset({"book_name", "author"}),
            groups={
                123: GroupPolicy(
                    group_id=123,
                    authors=(AuthorEntry(name="张三"),),
                ),
            },
        ),
    )

    async def fake_recognize(url: str, *, models: list[str] | None = None) -> Any:
        _ = (url, models)
        return {
            _m: _ocr_result_with_author("李四")
            for _m in (models or ["PaddleOCR-VL-1.6"])
        }

    monkeypatch.setattr(flow_module, "recognize_image_url_multi", fake_recognize)

    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)

    reply = await handle_submission(
        bot,
        group_id=123,
        user_id=10001,
        image_url="https://example.com/shelf.png",
    )

    assert "验证未通过" in _reply_text(reply)
    record = get_session_store().get("123", "10001")
    assert record is not None
    assert record.status == "waiting"
    assert record.retry_count == 1


@pytest.mark.asyncio
async def test_policy_reject_reaches_admin_after_max_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """连续未通过达 FANQIE_MAX_ATTEMPTS 次后，才转入待管理员决策。"""
    from src.plugins.nonebot_plugin_fanqie_verify.core.config import plugin_config
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification import (
        policy as policy_module,
    )
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification.policy import (
        AuthorEntry,
        GroupPolicy,
        VerificationPolicy,
    )

    monkeypatch.setattr(plugin_config, "fanqie_max_attempts", 3)
    monkeypatch.setattr(plugin_config, "fanqie_notify_channel", "group")
    monkeypatch.setattr(
        policy_module,
        "_policy_cache",
        VerificationPolicy(
            require_all=False,
            required_elements=frozenset({"book_name", "author"}),
            groups={
                123: GroupPolicy(
                    group_id=123,
                    authors=(AuthorEntry(name="张三"),),
                ),
            },
        ),
    )

    async def fake_recognize(url: str, *, models: list[str] | None = None) -> Any:
        _ = (url, models)
        return {
            _m: _ocr_result_with_author("李四")
            for _m in (models or ["PaddleOCR-VL-1.6"])
        }

    monkeypatch.setattr(flow_module, "recognize_image_url_multi", fake_recognize)

    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)

    replies = [
        await handle_submission(
            bot,
            group_id=123,
            user_id=10001,
            image_url="https://example.com/shelf.png",
        )
        for _ in range(3)
    ]

    # 前两次仍停留在 waiting 并累计重试
    store = get_session_store()
    assert store.get("123", "10001") is not None
    # 第 3 次达上限 → 转管理员决策
    record = store.get("123", "10001")
    assert record is not None
    assert record.status == "awaiting_admin"
    assert "已通知管理员处理" in _reply_text(replies[-1])


@pytest.mark.asyncio
async def test_handle_timeout_notifies_and_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """超时应转入待管理员决策并私信通知（不自动踢出）。"""
    from src.plugins.nonebot_plugin_fanqie_verify.core.config import plugin_config

    monkeypatch.setattr(plugin_config, "fanqie_admin_ids", {90001})
    monkeypatch.setattr(plugin_config, "fanqie_notify_channel", "group")

    bot: Any = FakeBot()

    async def fake_get_bot(bot_id: str) -> FakeBot:
        _ = bot_id
        return bot

    monkeypatch.setattr(flow_module, "_get_bot", fake_get_bot)
    await start_verification(bot, group_id=123, user_id=10001)

    await handle_timeout("123", "10001")

    kicks = [c for c in bot.calls if c[0] == "set_group_kick"]
    assert kicks == []
    # group 渠道：一条群消息，@ 管理员 90001 并给出 /keep 指引
    notices = [
        c
        for c in bot.calls
        if c[0] == "send_group_msg" and "/keep" in str(c[1]["message"])
    ]
    assert len(notices) == 1
    assert any(
        seg.type == "at" and str(seg.data["qq"]) == "90001"
        for seg in notices[0][1]["message"]
    )
    record = get_session_store().get("123", "10001")
    assert record is not None
    assert record.status == "awaiting_admin"


@pytest.mark.asyncio
async def test_handle_timeout_bot_missing_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bot 缺失时超时处理应将会话转 expired，避免永久堆积（0 秒 bug）。"""
    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)

    async def fake_get_bot(bot_id: str) -> Any:
        _ = bot_id
        return None

    monkeypatch.setattr(flow_module, "_get_bot", fake_get_bot)
    await handle_timeout("123", "10001")

    record = get_session_store().get("123", "10001")
    assert record is not None
    assert record.status == "expired"


@pytest.mark.asyncio
async def test_admin_kick_decision() -> None:
    """服务层移出决策：``admin_decision(keep=False)`` 应踢出并结束会话。

    注意：``/kick`` 命令已于 2026-10-07 移除（移出改用 lingchu-bot 的踢出命令），
    但**超时自动移出**仍走这条服务路径，所以此处必须继续有覆盖。
    """
    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)

    reply = await admin_decision(bot, group_id=123, user_id=10001, keep=False)

    assert "已将该成员移出群聊" in _reply_text(reply)
    kicks = [c for c in bot.calls if c[0] == "set_group_kick"]
    assert len(kicks) == 1
    assert get_session_store().get("123", "10001").status == "kicked"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_admin_keep_decision() -> None:
    """管理员 /keep 应通过并保留成员。"""
    bot: Any = FakeBot()
    record = await start_verification(bot, group_id=123, user_id=10001)
    assert record is not None
    store = get_session_store()

    reply = await admin_decision(bot, group_id=123, user_id=10001, keep=True)

    assert "直接批准" in _reply_text(reply)
    assert store.get("123", "10001").status == "approved"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_admin_keep_requires_active_verification() -> None:
    """不在验证流程中的成员不应被 /keep 误批准。"""
    bot: Any = FakeBot()
    reply = await admin_decision(bot, group_id=123, user_id=10001, keep=True)
    assert "不在验证流程" in _reply_text(reply)
    # 未结束任何会话、未发欢迎
    assert get_session_store().get("123", "10001") is None
    welcomes = [c for c in bot.calls if c[0] == "send_group_msg"]
    assert all("欢迎" not in str(c[1]["message"]) for c in welcomes)


@pytest.mark.asyncio
async def test_admin_approve_direct_approves_awaiting_admin() -> None:
    """待管理员决策(awaiting_admin)成员可被直接批准。"""
    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)
    store = get_session_store()
    store.await_admin("123", "10001")

    reply = await admin_decision(bot, group_id=123, user_id=10001, keep=True)

    assert "直接批准" in _reply_text(reply)
    assert store.get("123", "10001").status == "approved"  # type: ignore[union-attr]
    welcomes = [c for c in bot.calls if c[0] == "send_group_msg"]
    assert any("欢迎" in str(c[1]["message"]) for c in welcomes)


@pytest.mark.asyncio
async def test_handle_timeout_member_already_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """成员已退群时，超时处理应跳过动作并结束会话。"""
    from src.plugins.nonebot_plugin_fanqie_verify.core.config import plugin_config

    monkeypatch.setattr(plugin_config, "fanqie_notify_channel", "none")

    bot: Any = FakeBot(in_group=False)

    async def fake_get_bot(bot_id: str) -> FakeBot:
        _ = bot_id
        return bot

    monkeypatch.setattr(flow_module, "_get_bot", fake_get_bot)
    get_session_store().start(
        group_id="123",
        user_id="10001",
        bot_id="bot1",
        platform_id="qq",
        adapter_id="~onebot.v11",
        protocol_id="default",
    )

    await handle_timeout("123", "10001")

    kicks = [c for c in bot.calls if c[0] == "set_group_kick"]
    assert kicks == []
    record = get_session_store().get("123", "10001")
    assert record is not None
    assert record.status == "expired"


@pytest.mark.asyncio
async def test_handle_submission_member_already_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """成员已退群时，提交截图应直接结束会话。"""

    async def fake_recognize(url: str, *, models: list[str] | None = None) -> Any:
        _ = (url, models)
        return {
            _m: _ocr_result_with_evidence() for _m in (models or ["PaddleOCR-VL-1.6"])
        }

    monkeypatch.setattr(flow_module, "recognize_image_url_multi", fake_recognize)

    bot: Any = FakeBot(in_group=False)
    get_session_store().start(
        group_id="123",
        user_id="10001",
        bot_id="bot1",
        platform_id="qq",
        adapter_id="~onebot.v11",
        protocol_id="default",
    )

    reply = await handle_submission(
        bot,
        group_id=123,
        user_id=10001,
        image_url="https://example.com/shelf.png",
    )

    assert "不在群聊" in _reply_text(reply)
    assert get_session_store().get("123", "10001") is None


@pytest.mark.asyncio
async def test_handle_submission_member_muted_state_synced() -> None:
    """成员已处于禁言时，会话应同步 is_muted。"""
    future = int(__import__("time").time()) + 3600
    bot: Any = FakeBot(muted_until=future)
    await start_verification(bot, group_id=123, user_id=10001)

    record = get_session_store().get("123", "10001")
    assert record is not None
    assert record.is_muted is True


@pytest.mark.asyncio
async def test_await_admin_schedules_decision_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """转入待管理员决策后应设置 16h 截止并保留会话。"""
    from src.plugins.nonebot_plugin_fanqie_verify.core.config import plugin_config

    monkeypatch.setattr(plugin_config, "fanqie_admin_decision_timeout", 57600)
    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)

    store = get_session_store()
    store.await_admin("123", "10001")

    record = store.get("123", "10001")
    assert record is not None
    assert record.status == "awaiting_admin"
    assert record.expires_at is not None
    remaining = (
        record.expires_at
        - __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
    ).total_seconds()
    assert 57000 < remaining <= 57600
    assert store.list_awaiting_admin("123") == (record,)


@pytest.mark.asyncio
async def test_admin_decision_timeout_announces_and_kicks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """管理决策超时应群内通报并踢出成员。"""
    bot: Any = FakeBot()

    async def fake_get_bot(bot_id: str) -> FakeBot:
        _ = bot_id
        return bot

    monkeypatch.setattr(flow_module, "_get_bot", fake_get_bot)
    await start_verification(bot, group_id=123, user_id=10001)
    get_session_store().await_admin("123", "10001")

    await handle_admin_decision_timeout("123", "10001")

    announces = [c for c in bot.calls if c[0] == "send_group_msg"]
    assert any("移出群聊" in str(c[1]["message"]) for c in announces)
    kicks = [c for c in bot.calls if c[0] == "set_group_kick"]
    assert len(kicks) == 1
    record = get_session_store().get("123", "10001")
    assert record is not None
    assert record.status == "kicked"


@pytest.mark.asyncio
async def test_admin_decision_timeout_member_left_no_kick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """管理决策超时时成员已退群则仅结束会话。"""
    bot: Any = FakeBot(in_group=False)

    async def fake_get_bot(bot_id: str) -> FakeBot:
        _ = bot_id
        return bot

    monkeypatch.setattr(flow_module, "_get_bot", fake_get_bot)
    get_session_store().start(
        group_id="123",
        user_id="10001",
        bot_id="bot1",
        platform_id="qq",
        adapter_id="~onebot.v11",
        protocol_id="default",
    )
    get_session_store().await_admin("123", "10001")

    await handle_admin_decision_timeout("123", "10001")

    kicks = [c for c in bot.calls if c[0] == "set_group_kick"]
    assert kicks == []
    record = get_session_store().get("123", "10001")
    assert record is not None
    assert record.status == "expired"


@pytest.mark.asyncio
async def test_restore_pending_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重启后应恢复 waiting 与 awaiting_admin 会话并重建超时。"""
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from src.plugins.nonebot_plugin_fanqie_verify.core.config import plugin_config
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification import (
        session as session_module,
    )

    now = datetime.now(UTC)
    persisted: list[Any] = [
        SimpleNamespace(
            group_id="123",
            user_id="10001",
            bot_id="bot1",
            platform_id="qq",
            adapter_id="~onebot.v11",
            protocol_id="default",
            trigger_time=now - timedelta(minutes=2),
            expires_at=now + timedelta(minutes=3),
            retry_count=0,
            review_count=2,
            is_muted=False,
            last_extracted=None,
            status="waiting",
            trace_id="t-waiting-0000000000000000000000000",
        ),
        SimpleNamespace(
            group_id="123",
            user_id="20001",
            bot_id="bot1",
            platform_id="qq",
            adapter_id="~onebot.v11",
            protocol_id="default",
            trigger_time=now - timedelta(hours=1),
            expires_at=now + timedelta(hours=15),
            retry_count=0,
            review_count=1,
            is_muted=False,
            last_extracted=None,
            status="awaiting_admin",
            trace_id="t-await-00000000000000000000000000",
        ),
    ]

    async def fake_list_pending_sessions(session: Any) -> list[Any]:
        _ = session
        return persisted

    monkeypatch.setattr(
        flow_module.repository,
        "list_pending_sessions",
        fake_list_pending_sessions,
    )
    monkeypatch.setattr(plugin_config, "fanqie_message_store_enabled", True)

    session_module._store = None

    restored = await restore_pending_sessions()
    assert restored == 2

    store = get_session_store()
    waiting = store.get("123", "10001")
    awaiting = store.get("123", "20001")
    assert waiting is not None and waiting.status == "waiting"
    assert awaiting is not None and awaiting.status == "awaiting_admin"
    assert len(store.list_waiting()) == 1
    assert len(store.list_awaiting_admin("123")) == 1
    # 重审计数应从数据库恢复，重启后不丢
    assert waiting is not None and waiting.review_count == 2
    assert awaiting is not None and awaiting.review_count == 1
    # trace_id 也要随恢复保留，重启后成员文案的后缀不丢
    assert (
        waiting is not None
        and waiting.trace_id == "t-waiting-0000000000000000000000000"
    )
    assert (
        awaiting is not None
        and awaiting.trace_id == "t-await-00000000000000000000000000"
    )


def _ocr_result_with_evidence() -> Any:
    """构造能提取出有效证据的书评详情页 OCR 结果（本人发布）。"""
    from src.plugins.nonebot_plugin_fanqie_verify.services.ocr import (
        OCRPage,
        OCRResult,
        OCRTextLine,
    )

    return OCRResult(
        job_id="job-pass",
        pages=[
            OCRPage(
                lines=[
                    OCRTextLine(text="书评详情", confidence=0.99, box=_box(0)),
                    OCRTextLine(text="新v学员", confidence=0.98, box=_box(30)),
                    OCRTextLine(text="我", confidence=0.97, box=_box(40)),
                    OCRTextLine(text="刚刚", confidence=0.96, box=_box(60)),
                    OCRTextLine(text="阅读2小时后点评", confidence=0.95, box=_box(80)),
                    OCRTextLine(
                        text="综漫：吉他雇佣兵无法找到归宿？",
                        confidence=0.98,
                        box=_box(200),
                    ),
                    OCRTextLine(text="阿百川大鬼", confidence=0.97, box=_box(220)),
                ]
            )
        ],
    )


def _ocr_result_with_author(author: str) -> Any:
    """构造带指定作者的书评详情页 OCR 结果。"""
    from src.plugins.nonebot_plugin_fanqie_verify.services.ocr import (
        OCRPage,
        OCRResult,
        OCRTextLine,
    )

    return OCRResult(
        job_id="job-author",
        pages=[
            OCRPage(
                lines=[
                    OCRTextLine(text="书评详情", confidence=0.99, box=_box(0)),
                    OCRTextLine(text="新v学员", confidence=0.98, box=_box(30)),
                    OCRTextLine(text="我", confidence=0.97, box=_box(40)),
                    OCRTextLine(text="刚刚", confidence=0.96, box=_box(60)),
                    OCRTextLine(text="阅读2小时后点评", confidence=0.95, box=_box(80)),
                    OCRTextLine(
                        text="综漫：吉他雇佣兵无法找到归宿？",
                        confidence=0.98,
                        box=_box(200),
                    ),
                    OCRTextLine(text=author, confidence=0.97, box=_box(220)),
                ]
            )
        ],
    )


def _ocr_result_empty() -> Any:
    """构造无有效信息的 OCR 结果（无「我」徽章）。"""
    from src.plugins.nonebot_plugin_fanqie_verify.services.ocr import (
        OCRPage,
        OCRResult,
        OCRTextLine,
    )

    return OCRResult(
        job_id="job-empty",
        pages=[OCRPage(lines=[OCRTextLine(text="首页", confidence=0.9, box=_box(0))])],
    )


def _ocr_result_other_review() -> Any:
    """构造他人书评的 OCR 结果（无「我」徽章）。"""
    from src.plugins.nonebot_plugin_fanqie_verify.services.ocr import (
        OCRPage,
        OCRResult,
        OCRTextLine,
    )

    return OCRResult(
        job_id="job-other",
        pages=[
            OCRPage(
                lines=[
                    OCRTextLine(text="书评详情", confidence=0.99, box=_box(0)),
                    OCRTextLine(text="叶月辉夜", confidence=0.98, box=_box(30)),
                    OCRTextLine(text="05-28", confidence=0.97, box=_box(60)),
                    OCRTextLine(text="阅读11小时后点评", confidence=0.96, box=_box(80)),
                    OCRTextLine(
                        text="综漫：吉他雇佣兵无法找到归宿？",
                        confidence=0.98,
                        box=_box(200),
                    ),
                    OCRTextLine(text="阿百川大鬼", confidence=0.97, box=_box(220)),
                ]
            )
        ],
    )


# ---- 重审（review_verification） ----


@pytest.mark.asyncio
async def test_review_self_without_session_rejected() -> None:
    """普通成员无待处理会话时重审被拒绝。"""
    bot: Any = FakeBot()
    reply = await review_verification(
        bot, group_id=123, user_id=10001, triggered_by_admin=False
    )
    assert "没有待处理" in _reply_text(reply)
    assert get_session_store().get("123", "10001") is None


@pytest.mark.asyncio
async def test_review_self_restarts_flow_and_consumes_quota() -> None:
    """普通成员重审自己：重开流程、重试清零、重审计数 +1。"""
    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)
    store = get_session_store()
    store.mark_retry("123", "10001")  # 模拟已失败过一次

    reply = await review_verification(
        bot, group_id=123, user_id=10001, triggered_by_admin=False
    )
    assert "重新发起验证" in _reply_text(reply)
    record = store.get("123", "10001")
    assert record is not None
    assert record.retry_count == 0  # 重审重置 OCR 重试
    assert record.review_count == 1  # 消耗一次重审机会


@pytest.mark.asyncio
async def test_review_self_limited_by_max_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """普通成员重审次数达上限后被拒绝。"""
    from src.plugins.nonebot_plugin_fanqie_verify.core.config import plugin_config

    monkeypatch.setattr(plugin_config, "fanqie_review_max_times", 2)
    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)
    store = get_session_store()

    first = await review_verification(
        bot, group_id=123, user_id=10001, triggered_by_admin=False
    )
    assert "重新发起验证" in _reply_text(first)
    second = await review_verification(
        bot, group_id=123, user_id=10001, triggered_by_admin=False
    )
    assert "重新发起验证" in _reply_text(second)
    reply = await review_verification(
        bot, group_id=123, user_id=10001, triggered_by_admin=False
    )
    assert "上限" in _reply_text(reply)
    record = store.get("123", "10001")
    assert record is not None and record.review_count == 2


@pytest.mark.asyncio
async def test_review_admin_unlimited_and_opens_flow() -> None:
    """管理员重审：无需待处理会话即可重开验证，且不消耗次数。"""
    bot: Any = FakeBot()
    reply = await review_verification(
        bot, group_id=123, user_id=10001, triggered_by_admin=True
    )
    assert "重新发起验证" in _reply_text(reply)
    record = get_session_store().get("123", "10001")
    assert record is not None and record.status == "waiting"
    assert record.review_count == 0  # 管理员重审不计次


@pytest.mark.asyncio
async def test_review_rejects_admin_target() -> None:
    """目标是群管理/群主时拒绝重审。"""
    bot: Any = FakeBot(role="admin")
    reply = await review_verification(
        bot, group_id=123, user_id=10001, triggered_by_admin=True
    )
    assert "管理" in _reply_text(reply)


@pytest.mark.asyncio
async def test_review_rejects_missing_member() -> None:
    """目标不在群聊时拒绝重审。"""
    bot: Any = FakeBot(in_group=False)
    reply = await review_verification(
        bot, group_id=123, user_id=10001, triggered_by_admin=True
    )
    assert "不在群" in _reply_text(reply)


@pytest.mark.asyncio
async def test_handle_timeout_announces_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """成员响应超时应先在群内 @ 成员提示已超时、可重审。"""
    from src.plugins.nonebot_plugin_fanqie_verify.core.config import plugin_config

    monkeypatch.setattr(plugin_config, "fanqie_admin_ids", {90001})
    monkeypatch.setattr(plugin_config, "fanqie_notify_channel", "group")

    bot: Any = FakeBot()

    async def fake_get_bot(bot_id: str) -> FakeBot:
        _ = bot_id
        return bot

    monkeypatch.setattr(flow_module, "_get_bot", fake_get_bot)
    await start_verification(bot, group_id=123, user_id=10001)

    await handle_timeout("123", "10001")

    announces = [c for c in bot.calls if c[0] == "send_group_msg"]
    assert any(
        "超时" in str(c[1]["message"]) and "重审" in str(c[1]["message"])
        for c in announces
    )
    # 仍未移出
    kicks = [c for c in bot.calls if c[0] == "set_group_kick"]
    assert kicks == []
    record = get_session_store().get("123", "10001")
    assert record is not None and record.status == "awaiting_admin"


@pytest.mark.asyncio
async def test_handle_reminder_announces_before_kick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """待管理员决策成员被移出前应收到群内提醒（含剩余时长）。"""
    bot: Any = FakeBot()

    async def fake_get_bot(bot_id: str) -> FakeBot:
        _ = bot_id
        return bot

    monkeypatch.setattr(flow_module, "_get_bot", fake_get_bot)
    await start_verification(bot, group_id=123, user_id=10001)
    get_session_store().await_admin("123", "10001")

    await handle_reminder("123", "10001", remaining_seconds=3540)

    announces = [c for c in bot.calls if c[0] == "send_group_msg"]
    assert any(
        "移出" in str(c[1]["message"]) and "重审" in str(c[1]["message"])
        for c in announces
    )
    # 提醒不触发踢出
    kicks = [c for c in bot.calls if c[0] == "set_group_kick"]
    assert kicks == []
    record = get_session_store().get("123", "10001")
    assert record is not None and record.status == "awaiting_admin"


@pytest.mark.asyncio
async def test_handle_reminder_member_left_no_announce(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """成员已不在群时，移出前提醒应静默跳过。"""
    bot: Any = FakeBot(in_group=False)

    async def fake_get_bot(bot_id: str) -> FakeBot:
        _ = bot_id
        return bot

    monkeypatch.setattr(flow_module, "_get_bot", fake_get_bot)
    await start_verification(bot, group_id=123, user_id=10001)
    get_session_store().await_admin("123", "10001")

    await handle_reminder("123", "10001", remaining_seconds=3540)

    announces = [c for c in bot.calls if c[0] == "send_group_msg"]
    assert all("移出" not in str(c[1]["message"]) for c in announces)
    kicks = [c for c in bot.calls if c[0] == "set_group_kick"]
    assert kicks == []


async def _record_events(monkeypatch: pytest.MonkeyPatch, bot: Any) -> list[str]:
    """Mock 事件写入并返回已记录的事件类型序列。"""
    recorded: list[str] = []

    async def fake_record_event(_session: Any, event: Any) -> Any:
        recorded.append(event.event_type)
        return event

    monkeypatch.setattr(
        flow_module.repository,
        "record_verification_event",
        fake_record_event,
    )

    async def fake_get_bot(bot_id: str) -> FakeBot:
        _ = bot_id
        return bot

    monkeypatch.setattr(flow_module, "_get_bot", fake_get_bot)
    return recorded


@pytest.mark.asyncio
async def test_flow_records_start_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """开启验证应记录 verify.start 事件。"""
    bot: Any = FakeBot()
    recorded = await _record_events(monkeypatch, bot)
    await start_verification(bot, group_id=123, user_id=10001)
    assert "verify.start" in recorded


@pytest.mark.asyncio
async def test_flow_records_pass_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """通过验证应记录 verify.pass 事件。"""

    async def fake_recognize(url: str, *, models: list[str] | None = None) -> Any:
        _ = (url, models)
        return {
            _m: _ocr_result_with_evidence() for _m in (models or ["PaddleOCR-VL-1.6"])
        }

    monkeypatch.setattr(flow_module, "recognize_image_url_multi", fake_recognize)
    bot: Any = FakeBot()
    recorded = await _record_events(monkeypatch, bot)
    await start_verification(bot, group_id=123, user_id=10001)
    await handle_submission(
        bot, group_id=123, user_id=10001, image_url="https://example.com/a.png"
    )
    assert "verify.start" in recorded
    assert "verify.pass" in recorded


@pytest.mark.asyncio
async def test_flow_records_timeout_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """响应超时应记录 verify.timeout 事件。"""
    from src.plugins.nonebot_plugin_fanqie_verify.core.config import plugin_config

    monkeypatch.setattr(plugin_config, "fanqie_admin_ids", {90001})
    monkeypatch.setattr(plugin_config, "fanqie_notify_channel", "group")
    bot: Any = FakeBot()
    recorded = await _record_events(monkeypatch, bot)
    await start_verification(bot, group_id=123, user_id=10001)
    await handle_timeout("123", "10001")
    assert "verify.timeout" in recorded


@pytest.mark.asyncio
async def test_flow_records_reminder_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """移出前提醒应记录 verify.reminder 事件。"""
    bot: Any = FakeBot()
    recorded = await _record_events(monkeypatch, bot)
    await start_verification(bot, group_id=123, user_id=10001)
    get_session_store().await_admin("123", "10001")
    await handle_reminder("123", "10001", remaining_seconds=3540)
    assert "verify.reminder" in recorded


@pytest.mark.asyncio
async def test_flow_records_admin_keep_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """管理员 /keep 应记录 verify.admin_keep 事件。"""
    bot: Any = FakeBot()
    recorded = await _record_events(monkeypatch, bot)
    await start_verification(bot, group_id=123, user_id=10001)
    await admin_decision(bot, group_id=123, user_id=10001, keep=True)
    assert "verify.admin_keep" in recorded


@pytest.mark.asyncio
async def test_flow_records_review_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """普通成员重审应记录 verify.review 事件（含 by_admin 标记）。"""
    bot: Any = FakeBot()
    recorded = await _record_events(monkeypatch, bot)
    await start_verification(bot, group_id=123, user_id=10001)
    await review_verification(
        bot, group_id=123, user_id=10001, triggered_by_admin=False
    )
    assert "verify.review" in recorded


@pytest.mark.asyncio
async def test_private_submission_single_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """私聊验证：恰有一个待验证群时直接验证。"""
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification import (
        handle_private_submission,
    )

    async def fake_recognize(url: str, *, models: list[str] | None = None) -> Any:
        _ = (url, models)
        return {
            _m: _ocr_result_with_evidence() for _m in (models or ["PaddleOCR-VL-1.6"])
        }

    monkeypatch.setattr(flow_module, "recognize_image_url_multi", fake_recognize)
    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)

    reply = await handle_private_submission(
        bot, user_id=10001, image_url="https://example.com/p.png"
    )
    assert "验证通过" in _reply_text(reply)
    record = get_session_store().get("123", "10001")
    assert record is not None and record.status == "approved"


@pytest.mark.asyncio
async def test_private_submission_no_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """私聊验证：无待验证会话时提示。"""
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification import (
        handle_private_submission,
    )

    monkeypatch.setattr(
        flow_module,
        "recognize_image_url_multi",
        lambda _u, *, _models=None: {
            _m: _ocr_result_with_evidence() for _m in (_models or ["PaddleOCR-VL-1.6"])
        },
    )
    bot: Any = FakeBot()
    reply = await handle_private_submission(
        bot, user_id=10001, image_url="https://example.com/p.png"
    )
    assert "没有待验证" in _reply_text(reply)


@pytest.mark.asyncio
async def test_private_submission_multi_group_asks_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """私聊验证：多群待验证且未选群时返回群列表供选择。"""
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification import (
        handle_private_submission,
    )

    monkeypatch.setattr(
        flow_module,
        "recognize_image_url_multi",
        lambda _u, *, _models=None: {
            _m: _ocr_result_with_evidence() for _m in (_models or ["PaddleOCR-VL-1.6"])
        },
    )
    store = get_session_store()
    store.start(
        group_id="123",
        user_id="10001",
        bot_id="bot1",
        platform_id="qq",
        adapter_id="~onebot.v11",
        protocol_id="default",
    )
    store.start(
        group_id="456",
        user_id="10001",
        bot_id="bot1",
        platform_id="qq",
        adapter_id="~onebot.v11",
        protocol_id="default",
    )

    reply = await handle_private_submission(
        FakeBot(),  # type: ignore[arg-type]
        user_id=10001,
        image_url="https://example.com/p.png",
    )
    assert "2 个群等待验证" in _reply_text(reply)
    assert "123" in _reply_text(reply) and "456" in _reply_text(reply)


@pytest.mark.asyncio
async def test_private_submission_multi_group_with_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """私聊验证：多群待验证且已选目标群时验证选定群。"""
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification import (
        handle_private_submission,
    )

    async def fake_recognize(url: str, *, models: list[str] | None = None) -> Any:
        _ = (url, models)
        return {
            _m: _ocr_result_with_evidence() for _m in (models or ["PaddleOCR-VL-1.6"])
        }

    monkeypatch.setattr(flow_module, "recognize_image_url_multi", fake_recognize)
    store = get_session_store()
    store.start(
        group_id="123",
        user_id="10001",
        bot_id="bot1",
        platform_id="qq",
        adapter_id="~onebot.v11",
        protocol_id="default",
    )
    store.start(
        group_id="456",
        user_id="10001",
        bot_id="bot1",
        platform_id="qq",
        adapter_id="~onebot.v11",
        protocol_id="default",
    )
    store.set_private_target("10001", "456")

    reply = await handle_private_submission(
        FakeBot(),  # type: ignore[arg-type]
        user_id=10001,
        image_url="https://example.com/p.png",
    )
    assert "验证通过" in _reply_text(reply)
    assert store.get("123", "10001").status == "waiting"  # type: ignore[union-attr]
    assert store.get("456", "10001").status == "approved"  # type: ignore[union-attr]


def _box(y: int) -> list[list[int]]:
    return [[0, y], [100, y], [100, y + 20], [0, y + 20]]


# ---------------------------------------------------------------------------
# 视觉调用 402（账户余额不足）：专属 kind + 极简成员文案（流程语义不变）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_vision_insufficient_balance_member_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """余额不足：重试条 = 极简「账户余额不足」+后缀；事件 kind 可辨。"""
    from unittest.mock import AsyncMock

    from src.plugins.nonebot_plugin_fanqie_verify.core.config import plugin_config
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification import (
        vision as vision_module,
    )

    monkeypatch.setattr(plugin_config, "fanqie_ocr_enabled", False)
    monkeypatch.setattr(plugin_config, "fanqie_max_attempts", 3)
    monkeypatch.setattr(
        flow_module.vision,
        "vision_fallback",
        AsyncMock(
            side_effect=vision_module.VisionInsufficientBalanceError(
                "Insufficient Balance"
            )
        ),
    )

    events: list[tuple[str | None, dict | None]] = []

    async def capture_event(_record: Any, **kwargs: Any) -> None:
        events.append((kwargs.get("event_type"), kwargs.get("detail")))

    monkeypatch.setattr(flow_module, "_record_event", capture_event)

    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)
    reply = await handle_submission(
        bot, group_id=123, user_id=10001, image_url="https://example.com/shelf.png"
    )

    text = _reply_text(reply)
    assert text.startswith("账户余额不足")
    assert "请重新发送" not in text
    assert "剩余尝试次数" not in text
    record = get_session_store().get("123", "10001")
    assert record is not None
    assert record.retry_count == 1
    assert record.status == "waiting"

    retry_details = [d for (t, d) in events if t == "verify.retry"]
    assert retry_details, events
    assert retry_details[0] is not None
    assert retry_details[0]["kind"] == "账户余额不足"


@pytest.mark.asyncio
async def test_vision_insufficient_balance_cap_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """连挂 3 次：收尾条同为极简句；仍正常转待管理员决策（文案极简不改流程）。"""
    from unittest.mock import AsyncMock

    from src.plugins.nonebot_plugin_fanqie_verify.core.config import plugin_config
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification import (
        vision as vision_module,
    )

    monkeypatch.setattr(plugin_config, "fanqie_ocr_enabled", False)
    monkeypatch.setattr(plugin_config, "fanqie_max_attempts", 3)
    monkeypatch.setattr(
        flow_module.vision,
        "vision_fallback",
        AsyncMock(
            side_effect=vision_module.VisionInsufficientBalanceError(
                "Insufficient Balance"
            )
        ),
    )
    noted: list[str] = []

    async def fake_notify(
        bot: Any,
        *,
        group_id: int,
        user_id: int,
        reply_message_id: int | None = None,
        message: str,
    ) -> None:
        _ = (bot, group_id, user_id, reply_message_id)
        noted.append(message)

    monkeypatch.setattr(flow_module.actions, "notify_admins", fake_notify)

    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)
    replies = [
        await handle_submission(
            bot, group_id=123, user_id=10001, image_url="https://example.com/shelf.png"
        )
        for _ in range(3)
    ]

    text = _reply_text(replies[-1])
    assert text.startswith("账户余额不足")
    assert "已通知管理员处理" not in text
    record = get_session_store().get("123", "10001")
    assert record is not None and record.status == "awaiting_admin"
    assert noted, "达上限必须仍通知管理员（文案极简不改流程）"


# ---------------------------------------------------------------------------
# 事故回归：旧提交持有 claim → 重审替换会话 → 新提交可用、旧失败不污染新会话
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stale_claim_does_not_block_new_submission_after_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """复现 2026-12-29 事故链：旧 claim 不锁死新提交，旧失败不 +1 新会话。"""
    from unittest.mock import AsyncMock

    from src.plugins.nonebot_plugin_fanqie_verify.core.config import plugin_config

    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)
    store = get_session_store()
    old_record = store.get("123", "10001")
    assert old_record is not None and old_record.trace_id is not None
    # 旧提交（视觉调用挂起）占着 claim
    assert store.try_claim("123", "10001", old_record.trace_id) is True

    # 会话超时后用户发「重审」：start 创建新会话（新 trace、retry 归零）
    reply = await review_verification(bot, group_id=123, user_id=10001)
    assert "重新发起验证" in _reply_text(reply)
    new_record = store.get("123", "10001")
    assert new_record is not None
    assert new_record.trace_id is not None
    assert new_record.trace_id != old_record.trace_id

    # 新提交应能正常 claim 并走到识别（仅视觉模式、视觉返回 None → 识别失败）
    monkeypatch.setattr(plugin_config, "fanqie_ocr_enabled", False)
    monkeypatch.setattr(
        flow_module.vision, "vision_fallback", AsyncMock(return_value=None)
    )
    result = await handle_submission(
        bot,
        group_id=123,
        user_id=10001,
        image_url="https://example.com/shelf.png",
    )
    text = _reply_text(result)
    assert "当前没有待处理的验证请求" not in text
    assert "识别失败" in text
    after_new = store.get("123", "10001")
    assert after_new is not None
    assert after_new.retry_count == 1
    assert after_new.status == "waiting"

    # 旧提交迟到的失败收尾：不给新会话 +1 retry，不改状态与 expires_at，
    # 文案里也不应出现新会话的 trace。
    before_retry = after_new.retry_count
    before_expires = after_new.expires_at
    stale_reply = await flow_module._handle_ocr_failure(
        bot, 123, 10001, record=old_record
    )
    assert "当前没有待处理的验证请求" in stale_reply
    assert new_record.trace_id not in stale_reply
    final = store.get("123", "10001")
    assert final is not None
    assert final.retry_count == before_retry
    assert final.expires_at == before_expires
    assert final.status == "waiting"


@pytest.mark.asyncio
async def test_vision_unavailable_does_not_consume_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """视觉上游故障（超时等）：不扣重试次数、保持 waiting、记录专属事件。"""
    from unittest.mock import AsyncMock

    from src.plugins.nonebot_plugin_fanqie_verify.core.config import plugin_config
    from src.plugins.nonebot_plugin_fanqie_verify.services.verification import vision

    monkeypatch.setattr(plugin_config, "fanqie_ocr_enabled", False)
    monkeypatch.setattr(plugin_config, "fanqie_max_attempts", 3)
    monkeypatch.setattr(
        flow_module.vision,
        "vision_fallback",
        AsyncMock(side_effect=vision.VisionUnavailableError("Request timed out")),
    )
    events: list[tuple[str | None, dict[str, Any] | None]] = []

    async def capture_event(_record: Any, **kwargs: Any) -> None:
        events.append((kwargs.get("event_type"), kwargs.get("detail")))

    monkeypatch.setattr(flow_module, "_record_event", capture_event)

    bot: Any = FakeBot()
    await start_verification(bot, group_id=123, user_id=10001)
    store = get_session_store()
    before = store.get("123", "10001")
    assert before is not None

    reply = await handle_submission(
        bot,
        group_id=123,
        user_id=10001,
        image_url="https://example.com/shelf.png",
    )
    text = _reply_text(reply)
    assert "识别服务暂时不可用" in text
    assert "请稍后重新发送截图" in text
    assert before.trace_id is not None
    assert f"（追踪ID: {before.trace_id}）" in text

    after = store.get("123", "10001")
    assert after is not None
    assert after.retry_count == 0
    assert after.status == "waiting"
    assert after.expires_at == before.expires_at

    unavailable = [detail for (t, detail) in events if t == "verify.vision_unavailable"]
    assert unavailable, events
    assert unavailable[0] is not None
    assert "Request timed out" in str(unavailable[0].get("error"))
    assert not [detail for (t, detail) in events if t == "verify.retry"]
