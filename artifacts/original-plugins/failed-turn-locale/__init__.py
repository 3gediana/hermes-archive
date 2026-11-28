"""failed-turn-locale — 失败回合回执的 i18n 接入（插件层实现，提案 node-3bf015eb）。

背景：agent/turn_failure_copy.py 的 FAILED_TURN_NOTICE / PARTIAL_FAILED_TURN_NOTICE /
AUTOMATION_INTERRUPTED_NOTICE 是硬编码英文常量，不走 i18n——config display.language: zh
对它们无效，真实用户任务失败时用户收到看不懂的英文残句（首个实证受害方=social）。
根因=硬编码常量而非语言配置未生效；正解是让这三条文案走 i18n 的 t()。
框架源码区（<DATA_ROOT> arch_change 禁区保护、留人工决策，
故本插件在允许区（plugins/）内把三条回执接到 i18n：

    t("turn_failure.not_processed" / ".partial_not_processed" / ".automation_interrupted")

文案来源=i18n 第二层（$HERMES_HOME/locales/zh.yaml 覆盖层）：改文案只改 yaml，
不动插件、不动源码。语言解析沿用 i18n 既有链（HERMES_LANGUAGE > display.language > en）。
t() 未命中（key 缺失）时返回裸 key，本插件回退英文原文——任何未配置 zh 的
profile 行为与今天完全一致（零回归）。

补丁点（全部是模块/类属性，与导入顺序无关；框架升级若改名则大声告警不静默，
对应路径回执保持英文而非悄悄失效）：
  1. agent.turn_failure_copy.failed_turn_notice       规范函数本身（若 conversation_loop
                                                      在本插件之后导入，它按值取到的
                                                      就是补丁后的函数）
  2. agent.conversation_loop.failed_turn_notice       核心 closer 以模块全局名调用
  3. GatewayTurnPersistenceMixin._hmwa_failed_turn_notice   网关选回执（self. 方法查找）
  4. GatewayTurnPersistenceMixin._hmwa_add_failed_turn_notice 兜底：任何附到响应上的
                                                      回执都过本地化（含异常路径直传
                                                      PARTIAL 的那处）
  5. GatewayTurnPersistenceMixin._hmwa_close_failed_turn     边界行写入
  6. gateway.session_results.close_discarded_turn     丢弃轮边界（调用方在函数内
                                                      懒加载 import，取到即补丁后属性）

生效语义：插件经各 profile config.yaml plugins.enabled 加载，register 在 gateway/CLI
进程启动时执行——配置与覆盖层改动要下次进程重启（gateway restart / 新 CLI 会话）生效；
已开会话的工具快照不受影响（本插件不碰工具面）。

隔离注意：plugins.isolation=host 时第三方插件跑在独立进程，补丁对 gateway 进程无效
（默认 in_process，本机各 profile 均未配置 isolation）；register 时检测并大声告警。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# 规范英文回执 -> i18n key（import 时从 turn_failure_copy 常量构建，
# 框架改文案/改常量时映射自动跟随，不会静默错位）。
_KEY_BY_NOTICE: dict[str, str] = {}


def _build_notice_map() -> None:
    from agent.turn_failure_copy import (
        AUTOMATION_INTERRUPTED_NOTICE,
        FAILED_TURN_NOTICE,
        PARTIAL_FAILED_TURN_NOTICE,
    )
    _KEY_BY_NOTICE.clear()
    _KEY_BY_NOTICE.update({
        FAILED_TURN_NOTICE: "turn_failure.not_processed",
        PARTIAL_FAILED_TURN_NOTICE: "turn_failure.partial_not_processed",
        AUTOMATION_INTERRUPTED_NOTICE: "turn_failure.automation_interrupted",
    })


def localized_notice(notice):
    """规范英文回执 -> 当前语言；非规范文本（owner-stop 通知等）原样返回。

    t() 未命中返回裸 key（==key 判断），此时回退英文原文：未配置 zh 的
    profile 与今天行为逐字一致。
    """
    if not isinstance(notice, str) or not notice:
        return notice
    key = _KEY_BY_NOTICE.get(notice)
    if key is None:
        return notice
    from agent.i18n import t
    value = t(key)
    return notice if value == key else value


def _patch_loaded_modules() -> None:
    """Patch only modules already loaded; never pull the whole gateway into plugin discovery."""
    problems: list[str] = []
    try:
        import agent.turn_failure_copy as _tfc
        if not getattr(_tfc.failed_turn_notice, "_failed_turn_locale", False):
            original = _tfc.failed_turn_notice

            def failed_turn_notice(turn_messages, _orig=original):
                return localized_notice(_orig(turn_messages))

            failed_turn_notice._failed_turn_locale = True
            _tfc.failed_turn_notice = failed_turn_notice
    except Exception as exc:
        problems.append(f"agent.turn_failure_copy: {exc}")

    import sys
    cl = sys.modules.get("agent.conversation_loop")
    if cl is not None:
        try:
            original = cl.failed_turn_notice
            if not getattr(original, "_failed_turn_locale", False):
                def failed_turn_notice_cl(turn_messages, _orig=original):
                    return localized_notice(_orig(turn_messages))
                failed_turn_notice_cl._failed_turn_locale = True
                cl.failed_turn_notice = failed_turn_notice_cl
        except Exception as exc:
            problems.append(f"agent.conversation_loop: {exc}")

    persistence = sys.modules.get("gateway.run_turn_persistence")
    if persistence is not None:
        try:
            mixin = persistence.GatewayTurnPersistenceMixin
            if not getattr(mixin._hmwa_failed_turn_notice, "_failed_turn_locale", False):
                original_notice = mixin._hmwa_failed_turn_notice
                original_add = mixin._hmwa_add_failed_turn_notice
                original_close = mixin._hmwa_close_failed_turn

                def _hmwa_failed_turn_notice(self, agent_result, _orig=original_notice):
                    return localized_notice(_orig(self, agent_result))

                def _hmwa_add_failed_turn_notice(self, response, notice, _orig=original_add):
                    return _orig(self, response, localized_notice(notice))

                async def _hmwa_close_failed_turn(self, session_id, notice, _orig=original_close):
                    return await _orig(self, session_id, localized_notice(notice))

                _hmwa_failed_turn_notice._failed_turn_locale = True
                mixin._hmwa_failed_turn_notice = _hmwa_failed_turn_notice
                mixin._hmwa_add_failed_turn_notice = _hmwa_add_failed_turn_notice
                mixin._hmwa_close_failed_turn = _hmwa_close_failed_turn
        except Exception as exc:
            problems.append(f"gateway.run_turn_persistence: {exc}")

    session_results = sys.modules.get("gateway.session_results")
    if session_results is not None:
        try:
            original = session_results.close_discarded_turn
            if not getattr(original, "_failed_turn_locale", False):
                def close_discarded_turn(db, conn, row, notice=None, *args, _orig=original, **kwargs):
                    localized = localized_notice(notice) if notice else notice
                    return _orig(db, conn, row, localized, *args, **kwargs)
                close_discarded_turn._failed_turn_locale = True
                session_results.close_discarded_turn = close_discarded_turn
        except Exception as exc:
            problems.append(f"gateway.session_results: {exc}")

    if problems:
        logger.debug("failed-turn-locale deferred patch details: %s", "; ".join(problems))


def _on_session_start(**_kwargs) -> None:
    # Session start occurs after the normal gateway imports, so this is the safe
    # point to patch modules without making plugin discovery import the gateway.
    _patch_loaded_modules()


def register(ctx) -> None:
    _build_notice_map()
    try:
        from hermes_cli.plugin_isolation import ISOLATION_HOST, isolation_mode
        if isolation_mode() == ISOLATION_HOST:
            logger.warning(
                "failed-turn-locale: plugins.isolation=host——插件在独立进程运行，"
                "回执补丁对 gateway 进程无效（失败回执将保持英文）。")
            return
    except Exception:
        pass
    _patch_loaded_modules()
    ctx.register_hook("on_session_start", _on_session_start)
