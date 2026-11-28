"""boundary.py — 修改边界：声明式白名单/黑名单，默认拒绝。

这套边界解决的不是"黑客突破操作系统"的问题，而是一个更常见、更真实的
问题：agent 在自修改时把"看起来差不多"的文件当成可改对象，碰了源码、
凭据、备份、契约，最后把自己的安全机制改没。生产版 Hermes 的教训是：

    纪律写在提示词里只是愿望；边界写在代码里才是闸门。

本模块只做路径判定，不写任何文件。规则语义有意简单：

* 目标必须在调用方传入的 root 内；
* 先查内置保护区，再查 deny，最后查 allow；
* deny 永远压过 allow，顺序不影响结果；
* 没有任何 allow 命中时默认拒绝；
* selfmod 包自身安装目录是内置禁区，调用方无法用 allow 覆盖。
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Mapping


class BoundaryError(ValueError):
    """边界规则或路径形状不合法。"""


@dataclass(frozen=True)
class BoundaryRule:
    """一条声明式规则。

    pattern 是 root 相对路径 glob，统一使用正斜杠：

    * ``config.yaml``：只匹配根目录下这个文件；
    * ``agent/**``：匹配 ``agent`` 及其整棵子树；
    * ``**/*.py``：匹配任意深度的 Python 文件；
    * ``**``：匹配 root 内全部路径。

    字段 ``action`` 只能是 ``allow`` 或 ``deny``。规则不携带绝对路径，
    因为可修改面必须永远相对于调用方声明的 root 计算。
    """

    action: str
    pattern: str
    reason: str = ""

    def __post_init__(self) -> None:
        action = str(self.action).strip().lower()
        if action not in {"allow", "deny"}:
            raise BoundaryError(f"未知规则动作: {self.action!r}（只允许 allow/deny）")
        pattern = normalize_pattern(self.pattern)
        if not pattern:
            raise BoundaryError("规则 pattern 不能为空")
        object.__setattr__(self, "action", action)
        object.__setattr__(self, "pattern", pattern)

    def to_dict(self) -> dict[str, str]:
        return {"action": self.action, "pattern": self.pattern, "reason": self.reason}


@dataclass(frozen=True)
class BoundaryDecision:
    """一次边界校验结果。它既服务程序判断，也服务事后审计。"""

    path: str
    operation: str
    allowed: bool
    reason: str
    relative_path: str | None = None
    matched_rule: BoundaryRule | None = None
    protected: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "operation": self.operation,
            "allowed": self.allowed,
            "reason": self.reason,
            "relative_path": self.relative_path,
            "matched_rule": self.matched_rule.to_dict() if self.matched_rule else None,
            "protected": self.protected,
        }


def normalize_pattern(pattern: str) -> str:
    """规范化 root 相对 glob，拒绝会造成歧义的穿越段。"""
    text = str(pattern or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.lstrip("/")
    text = re.sub(r"/+", "/", text)
    parts = [part for part in text.split("/") if part not in {"", "."}]
    if any(part == ".." for part in parts):
        raise BoundaryError(f"规则 pattern 不允许包含 '..': {pattern!r}")
    return "/".join(parts)


def _split_posix(value: str) -> tuple[str, ...]:
    if value in {"", "."}:
        return ()
    return tuple(part for part in value.split("/") if part not in {"", "."})


def glob_match(pattern: str, relative_path: str) -> bool:
    """按路径段匹配 glob；``*`` 不跨目录，``**`` 可跨零层或多层。

    Python 的 :mod:`fnmatch` 把斜杠当普通字符，直接用它会让 ``*`` 意外跨
    目录。这里先把 pattern 和相对路径切成段再匹配，语义更接近现代 shell
    的 globstar，也更适合当安全边界。
    """
    pat_parts = _split_posix(normalize_pattern(pattern))
    value_parts = _split_posix(relative_path.replace("\\", "/"))

    @lru_cache(maxsize=None)
    def rec(pi: int, vi: int) -> bool:
        if pi == len(pat_parts):
            return vi == len(value_parts)
        token = pat_parts[pi]
        if token == "**":
            # 零层也行，所以 agent/** 同时覆盖 agent 本身和 agent 下面的文件。
            return any(rec(pi + 1, next_vi) for next_vi in range(vi, len(value_parts) + 1))
        if vi >= len(value_parts):
            return False
        return fnmatch.fnmatchcase(value_parts[vi], token) and rec(pi + 1, vi + 1)

    return rec(0, 0)


def package_root() -> Path:
    """selfmod 包自身的安装目录。它是不可授权覆盖的内置禁区。"""
    return Path(__file__).resolve().parent


def intrinsic_protected_paths() -> tuple[Path, ...]:
    """内置保护区。以后若增加更多安全机制文件，只应在这里加。"""
    return (package_root(),)


def _normcase_text(path: Path | str, *, case_sensitive: bool) -> str:
    text = os.path.normcase(os.path.normpath(os.fspath(path)))
    return text if case_sensitive else text.casefold()


def is_within(path: Path | str, parent: Path | str, *, case_sensitive: bool | None = None) -> bool:
    """判断 path 是否等于 parent 或位于 parent 内，跨盘符时安全返回 False。"""
    if case_sensitive is None:
        case_sensitive = os.name != "nt"
    try:
        path_text = _normcase_text(path, case_sensitive=case_sensitive)
        parent_text = _normcase_text(parent, case_sensitive=case_sensitive)
        common = os.path.commonpath([path_text, parent_text])
    except (OSError, ValueError):
        return False
    return common == parent_text


def _has_nt_stream_syntax(raw: str) -> bool:
    """拒绝 Windows NTFS 备用数据流形状（file.txt:stream）。

    pathlib 会把冒号当成普通文件名字符；在 Windows 上这可能绕开“文件名”
    直觉。边界层宁可保守拒绝，也不试图聪明地区分所有 NTFS 语法。
    """
    if os.name != "nt":
        return False
    text = raw.strip().strip('"').replace("/", "\\")
    if len(text) >= 2 and text[1] == ":":
        text = text[2:]
    if text.startswith("\\\\?\\"):
        text = text[4:]
    return ":" in text


class BoundaryPolicy:
    """一个 root 下的修改边界。

    ``rules`` 是声明式白名单/黑名单；``protected_paths`` 是即使 allow 命中
    也不可碰的保护区。包自身目录会自动并入保护区，不需要也不允许调用方
    再做一次“授权”。
    """

    def __init__(
        self,
        root: str | os.PathLike[str],
        rules: Iterable[BoundaryRule | Mapping[str, Any]] = (),
        *,
        protected_paths: Iterable[str | os.PathLike[str]] = (),
        case_sensitive: bool | None = None,
    ) -> None:
        if root is None or str(root).strip() == "":
            raise BoundaryError("root 必填：边界不接受隐式当前目录")
        self.root = Path(root).expanduser().resolve(strict=False)
        self.case_sensitive = (os.name != "nt") if case_sensitive is None else bool(case_sensitive)
        self.rules = tuple(self._coerce_rule(rule) for rule in rules)

        protected: list[Path] = []
        for item in intrinsic_protected_paths():
            protected.append(Path(item).expanduser().resolve(strict=False))
        for item in protected_paths:
            candidate = Path(item).expanduser()
            if not candidate.is_absolute():
                candidate = self.root / candidate
            protected.append(candidate.resolve(strict=False))
        # 去重但保持顺序；审计报告里稳定的顺序比集合语义更重要。
        seen: set[str] = set()
        unique: list[Path] = []
        for path in protected:
            key = _normcase_text(path, case_sensitive=self.case_sensitive)
            if key not in seen:
                seen.add(key)
                unique.append(path)
        self.protected_paths = tuple(unique)

    @staticmethod
    def _coerce_rule(rule: BoundaryRule | Mapping[str, Any]) -> BoundaryRule:
        if isinstance(rule, BoundaryRule):
            return rule
        if isinstance(rule, Mapping):
            return BoundaryRule(
                action=str(rule.get("action") or ""),
                pattern=str(rule.get("pattern") or ""),
                reason=str(rule.get("reason") or ""),
            )
        raise BoundaryError(f"规则必须是 BoundaryRule 或 dict，得到: {type(rule).__name__}")

    @classmethod
    def from_file(
        cls,
        root: str | os.PathLike[str],
        rules_file: str | os.PathLike[str],
        *,
        protected_paths: Iterable[str | os.PathLike[str]] = (),
        case_sensitive: bool | None = None,
    ) -> "BoundaryPolicy":
        """从 JSON 规则文件加载边界。

        规则文件本身自动加入保护区：它定义“哪里能改”，当然不能反过来被
        agent 当成普通可改文件。JSON 形状：

        ``{"rules": [{"action": "allow", "pattern": "agent/**"}]}``
        """
        path = Path(rules_file).expanduser()
        if not path.is_absolute():
            path = Path(root).expanduser() / path
        path = path.resolve(strict=False)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 - 边界加载必须把错误变成可读问题
            raise BoundaryError(f"边界规则文件读取失败: {path}: {exc}") from exc
        raw_rules = data.get("rules") if isinstance(data, Mapping) else None
        if not isinstance(raw_rules, list):
            raise BoundaryError(f"边界规则文件缺 rules 列表: {path}")
        return cls(
            root,
            raw_rules,
            protected_paths=[path, *list(protected_paths)],
            case_sensitive=case_sensitive,
        )

    def resolve_path(self, path: str | os.PathLike[str]) -> Path:
        """把输入解析成绝对路径；相对路径按 root 相对解释。"""
        raw = os.fspath(path).strip().strip('"')
        if not raw:
            raise BoundaryError("目标路径不能为空")
        if "\x00" in raw:
            raise BoundaryError("目标路径包含 NUL 字符")
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = self.root / candidate
        return candidate.resolve(strict=False)

    def relative_path(self, path: Path) -> str | None:
        """返回 root 相对 POSIX 路径；不在 root 内则返回 None。"""
        if not is_within(path, self.root, case_sensitive=self.case_sensitive):
            return None
        try:
            rel = os.path.relpath(os.fspath(path), os.fspath(self.root))
        except (OSError, ValueError):
            return None
        if rel == ".":
            return ""
        return rel.replace(os.sep, "/").replace("\\", "/")

    def is_protected(self, path: Path) -> Path | None:
        """若 path 落入内置或调用方声明的保护区，返回该保护区。"""
        for protected in self.protected_paths:
            if is_within(path, protected, case_sensitive=self.case_sensitive):
                return protected
        return None

    def validate(self, path: str | os.PathLike[str], *, operation: str = "write") -> BoundaryDecision:
        """校验一个修改目标。它不关心修改内容，只回答“这里能不能碰”。"""
        operation = str(operation or "write").strip() or "write"
        raw_path = os.fspath(path)
        try:
            target = self.resolve_path(raw_path)
        except BoundaryError as exc:
            return BoundaryDecision(str(path), operation, False, str(exc))
        except (OSError, RuntimeError) as exc:
            return BoundaryDecision(str(path), operation, False, f"路径解析失败: {exc}")

        if _has_nt_stream_syntax(raw_path):
            return BoundaryDecision(
                str(target), operation, False,
                "禁区：Windows 备用数据流路径不允许作为自修改目标",
            )

        protected = self.is_protected(target)
        if protected is not None:
            return BoundaryDecision(
                str(target), operation, False,
                f"内置禁区：安全机制保护区不可修改（{protected}）",
                protected=True,
            )

        rel = self.relative_path(target)
        if rel is None:
            return BoundaryDecision(
                str(target), operation, False,
                f"越界：目标不在 root 内（root={self.root}）",
            )
        if rel == "":
            return BoundaryDecision(
                str(target), operation, False,
                "禁区：不能把整个 root 当成一个修改目标；请把改动收敛到具体文件/子目录",
                rel,
            )

        match_rel = rel if self.case_sensitive else rel.casefold()
        deny_hit: BoundaryRule | None = None
        allow_hit: BoundaryRule | None = None
        for rule in self.rules:
            pattern = rule.pattern if self.case_sensitive else rule.pattern.casefold()
            if glob_match(pattern, match_rel):
                if rule.action == "deny" and deny_hit is None:
                    deny_hit = rule
                elif rule.action == "allow" and allow_hit is None:
                    allow_hit = rule

        if deny_hit is not None:
            reason = deny_hit.reason or f"命中禁止规则 {deny_hit.pattern!r}"
            return BoundaryDecision(str(target), operation, False, reason, rel, deny_hit)
        if allow_hit is None:
            return BoundaryDecision(
                str(target), operation, False,
                "默认拒绝：没有任何 allow 规则命中该目标",
                rel,
            )
        return BoundaryDecision(
            str(target), operation, True,
            allow_hit.reason or f"白名单内：命中 {allow_hit.pattern!r}",
            rel,
            allow_hit,
        )

    def validate_many(
        self,
        paths: Iterable[str | os.PathLike[str]],
        *,
        operation: str = "write",
    ) -> list[BoundaryDecision]:
        return [self.validate(path, operation=operation) for path in paths]

    def validate_request(self, request: Mapping[str, Any]) -> list[BoundaryDecision]:
        """校验一个声明式修改请求。

        支持两种形状：

        * ``{"path": "..."}``；
        * ``{"targets": ["...", "..."]}``。

        operation 可选，默认 ``write``。本函数只给判定，不执行修改。
        """
        if not isinstance(request, Mapping):
            raise BoundaryError("修改请求必须是 dict-like 对象")
        operation = str(request.get("operation") or request.get("mode") or "write")
        if "targets" in request:
            raw_targets = request.get("targets")
            if not isinstance(raw_targets, (list, tuple)) or not raw_targets:
                raise BoundaryError("targets 必须是非空列表")
            return self.validate_many(raw_targets, operation=operation)
        target = request.get("path", request.get("target", request.get("target_path")))
        if target is None:
            raise BoundaryError("修改请求缺少 path/target/targets")
        return [self.validate(target, operation=operation)]

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": str(self.root),
            "case_sensitive": self.case_sensitive,
            "rules": [rule.to_dict() for rule in self.rules],
            "protected_paths": [str(path) for path in self.protected_paths],
        }
