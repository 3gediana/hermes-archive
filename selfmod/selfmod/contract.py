"""contract.py — 修改后的契约自检框架。

契约自检回答的问题不是“这次改动看起来对不对”，而是：

    系统赖以继续运行的最低事实还成立吗？

生产版 Hermes 把这类检查散落在 integration-selftest、插件加载、YAML/JSON
解析和 Python 编译里。本模块把它们提炼成统一契约项：

* 文件/目录存在；
* Python 文件可编译；
* 配置文件可解析；
* 接口模块可在全新解释器里 import，且关键属性存在；
* 调用方自定义 callable。

检查器只报告事实，不做语义评审。语义判断永远应该回到人或上层 agent。
"""
from __future__ import annotations

import configparser
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .boundary import is_within


class ContractError(ValueError):
    """契约定义本身不合法。"""


Checker = Callable[[Path], Any]


@dataclass(frozen=True)
class ContractItem:
    """一项契约。

    ``target`` 的含义随 kind 变化：

    * ``file_exists`` / ``dir_exists`` / ``python_compile`` / ``config_parse``：路径；
    * ``importable``：模块名；
    * ``callable``：接收 root 的 Python callable。

    声明式 JSON 契约文件不能表达 callable；callable 只适合受信任的 Python
    调用方，不应从外部文本反序列化执行。
    """

    name: str
    kind: str
    target: Any = None
    attributes: tuple[str, ...] = ()
    required: bool = True
    format: str | None = None
    timeout: float = 20.0
    description: str = ""

    def __post_init__(self) -> None:
        if not str(self.name).strip():
            raise ContractError("契约项 name 不能为空")
        kind = str(self.kind).strip().lower()
        allowed = {"file_exists", "dir_exists", "python_compile", "config_parse", "importable", "callable"}
        if kind not in allowed:
            raise ContractError(f"未知契约类型 {self.kind!r}；允许: {sorted(allowed)}")
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "attributes", tuple(str(item) for item in (self.attributes or ())))
        if kind == "callable" and not callable(self.target):
            raise ContractError(f"契约 {self.name!r} 的 callable target 不可调用")

    @staticmethod
    def file_exists(name: str, path: str | os.PathLike[str], **kwargs: Any) -> "ContractItem":
        return ContractItem(name, "file_exists", path, **kwargs)

    @staticmethod
    def dir_exists(name: str, path: str | os.PathLike[str], **kwargs: Any) -> "ContractItem":
        return ContractItem(name, "dir_exists", path, **kwargs)

    @staticmethod
    def python_compile(name: str, path: str | os.PathLike[str], **kwargs: Any) -> "ContractItem":
        return ContractItem(name, "python_compile", path, **kwargs)

    @staticmethod
    def config_parse(
        name: str,
        path: str | os.PathLike[str],
        *,
        format: str | None = None,
        **kwargs: Any,
    ) -> "ContractItem":
        return ContractItem(name, "config_parse", path, format=format, **kwargs)

    @staticmethod
    def importable(
        name: str,
        module: str,
        *,
        attributes: Iterable[str] = (),
        **kwargs: Any,
    ) -> "ContractItem":
        return ContractItem(name, "importable", module, attributes=tuple(attributes), **kwargs)

    @staticmethod
    def custom(name: str, checker: Checker, **kwargs: Any) -> "ContractItem":
        return ContractItem(name, "callable", checker, **kwargs)

    def to_dict(self) -> dict[str, Any]:
        target: Any
        if self.kind == "callable":
            target = "<callable>"
        else:
            target = os.fspath(self.target) if isinstance(self.target, os.PathLike) else self.target
        return {
            "name": self.name,
            "kind": self.kind,
            "target": target,
            "attributes": list(self.attributes),
            "required": self.required,
            "format": self.format,
            "timeout": self.timeout,
            "description": self.description,
        }


@dataclass
class ContractResult:
    name: str
    kind: str
    passed: bool
    required: bool
    detail: str
    duration_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "passed": self.passed,
            "required": self.required,
            "detail": self.detail,
            "duration_ms": self.duration_ms,
        }


@dataclass
class ContractReport:
    passed: bool
    results: list[ContractResult] = field(default_factory=list)
    definition_paths: tuple[str, ...] = ()
    started_at: str = ""
    duration_ms: int = 0

    @property
    def failed_required(self) -> list[ContractResult]:
        return [item for item in self.results if item.required and not item.passed]

    @property
    def failed_optional(self) -> list[ContractResult]:
        return [item for item in self.results if not item.required and not item.passed]

    def summary(self) -> str:
        total = len(self.results)
        failed = len(self.failed_required)
        optional_failed = len(self.failed_optional)
        if total == 0 and self.passed:
            base = "契约自检为空：0 项（vacuous pass；不等于系统被验证过）"
        elif self.passed:
            base = f"契约自检通过：{total} 项"
        else:
            base = f"契约自检失败：{failed}/{total} 个必需项失败"
        if optional_failed:
            base += f"；另有 {optional_failed} 个可选项失败"
        return base

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "selfmod-contract-report/v1",
            "passed": self.passed,
            "summary": self.summary(),
            "started_at": self.started_at,
            "duration_ms": self.duration_ms,
            "definition_paths": list(self.definition_paths),
            "results": [item.to_dict() for item in self.results],
        }


def _resolve_read_path(root: Path, raw: Any) -> Path:
    if raw is None or str(raw).strip() == "":
        raise ContractError("契约路径不能为空")
    candidate = Path(os.fspath(raw)).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve(strict=False)
    if not is_within(resolved, root):
        raise ContractError(f"契约读取路径越界: {candidate}")
    return resolved


def _check_file_exists(root: Path, item: ContractItem) -> tuple[bool, str]:
    path = _resolve_read_path(root, item.target)
    if not path.is_file():
        return False, f"文件不存在或不是普通文件: {path}"
    return True, f"文件存在（{path.stat().st_size} bytes）"


def _check_dir_exists(root: Path, item: ContractItem) -> tuple[bool, str]:
    path = _resolve_read_path(root, item.target)
    if not path.is_dir():
        return False, f"目录不存在: {path}"
    return True, "目录存在"


def _check_python_compile(root: Path, item: ContractItem) -> tuple[bool, str]:
    path = _resolve_read_path(root, item.target)
    if not path.is_file():
        return False, f"Python 文件不存在: {path}"
    try:
        # compile(bytes) 会按 PEP263 识别源码编码 cookie，比固定 utf-8 更接近解释器。
        compile(path.read_bytes(), str(path), "exec")
    except Exception as exc:  # noqa: BLE001
        return False, f"Python 编译失败: {exc}"
    return True, "Python 编译通过"


def _parse_json(path: Path) -> tuple[bool, str]:
    try:
        json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return False, f"JSON 解析失败: {exc}"
    return True, "JSON 可解析"


def _parse_ini(path: Path) -> tuple[bool, str]:
    parser = configparser.ConfigParser()
    try:
        parser.read_string(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return False, f"INI 解析失败: {exc}"
    return True, f"INI 可解析（{len(parser.sections())} 个 section）"


def _parse_toml(path: Path) -> tuple[bool, str]:
    try:
        import tomllib  # type: ignore[import-not-found]
    except ModuleNotFoundError:
        return False, "当前 Python 无 tomllib（需要 3.11+）；请注册自定义 TOML 契约"
    try:
        tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return False, f"TOML 解析失败: {exc}"
    return True, "TOML 可解析"


def _parse_yaml(path: Path) -> tuple[bool, str]:
    try:
        import yaml  # type: ignore
    except ModuleNotFoundError:
        return False, (
            "YAML 不属于 Python 标准库；当前环境无 PyYAML。"
            "selfmod 保持零依赖，请安装 PyYAML 或注册自定义 YAML 契约"
        )
    try:
        yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return False, f"YAML 解析失败: {exc}"
    return True, "YAML 可解析"


def _check_config_parse(root: Path, item: ContractItem) -> tuple[bool, str]:
    path = _resolve_read_path(root, item.target)
    if not path.is_file():
        return False, f"配置文件不存在: {path}"
    fmt = (item.format or path.suffix.lstrip(".")).strip().lower()
    if fmt in {"json"}:
        return _parse_json(path)
    if fmt in {"ini", "cfg"}:
        return _parse_ini(path)
    if fmt in {"toml"}:
        return _parse_toml(path)
    if fmt in {"yaml", "yml"}:
        return _parse_yaml(path)
    return False, f"无法识别配置格式: {fmt or '<empty>'}（请显式设置 format）"


def _check_importable(root: Path, item: ContractItem) -> tuple[bool, str]:
    module = str(item.target or "").strip()
    if not module:
        return False, "importable 契约缺模块名"
    code = r'''
import importlib, json, sys
root, module_name, attrs_json = sys.argv[1], sys.argv[2], sys.argv[3]
sys.path.insert(0, root)
try:
    module = importlib.import_module(module_name)
except BaseException as exc:
    print(json.dumps({"ok": False, "error": type(exc).__name__ + ": " + str(exc)}, ensure_ascii=False), file=sys.stderr)
    raise SystemExit(2)
missing = [name for name in json.loads(attrs_json) if not hasattr(module, name)]
if missing:
    print(json.dumps({"ok": False, "error": "missing attributes: " + ",".join(missing)}, ensure_ascii=False))
    raise SystemExit(3)
print(json.dumps({"ok": True, "file": getattr(module, "__file__", "")}, ensure_ascii=False))
'''
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", code, str(root), module, json.dumps(list(item.attributes))],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(1.0, float(item.timeout)),
        )
    except subprocess.TimeoutExpired:
        return False, f"import 超时（>{item.timeout}s）"
    except Exception as exc:  # noqa: BLE001
        return False, f"import 子进程启动失败: {exc}"
    output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    if proc.returncode != 0:
        return False, f"import 失败（exit={proc.returncode}）: {output[-800:]}"
    try:
        payload = json.loads((proc.stdout or "").strip().splitlines()[-1])
        location = payload.get("file") or module
    except Exception:  # noqa: BLE001
        location = module
    return True, f"接口可 import: {location}"


def _callable_outcome(result: Any) -> tuple[bool, str]:
    """约定 callable 返回值，避免每个调用方发明一套隐语。"""
    if result is None or result is True:
        return True, "自定义契约通过"
    if result is False:
        return False, "自定义契约返回 False"
    if isinstance(result, str):
        return False, result
    if isinstance(result, tuple) and len(result) == 2:
        return bool(result[0]), str(result[1])
    if isinstance(result, Mapping):
        return bool(result.get("ok", result.get("passed"))), str(result.get("detail") or result.get("error") or "自定义契约完成")
    return bool(result), f"自定义契约返回 {result!r}"


def run_contract_item(root: str | os.PathLike[str], item: ContractItem) -> ContractResult:
    """执行单项契约。异常永远变成失败结果，不让自检本身炸掉编排器。"""
    root_path = Path(root).expanduser().resolve(strict=False)
    started = time.monotonic()
    try:
        if item.kind == "file_exists":
            passed, detail = _check_file_exists(root_path, item)
        elif item.kind == "dir_exists":
            passed, detail = _check_dir_exists(root_path, item)
        elif item.kind == "python_compile":
            passed, detail = _check_python_compile(root_path, item)
        elif item.kind == "config_parse":
            passed, detail = _check_config_parse(root_path, item)
        elif item.kind == "importable":
            passed, detail = _check_importable(root_path, item)
        elif item.kind == "callable":
            try:
                passed, detail = _callable_outcome(item.target(root_path))
            except Exception as exc:  # noqa: BLE001
                passed, detail = False, f"自定义契约异常: {type(exc).__name__}: {exc}"
        else:  # dataclass 已拦截，这里只是防御未来编辑事故
            passed, detail = False, f"未知契约类型: {item.kind}"
    except Exception as exc:  # noqa: BLE001
        passed, detail = False, f"契约执行失败: {type(exc).__name__}: {exc}"
    return ContractResult(
        item.name,
        item.kind,
        bool(passed),
        bool(item.required),
        str(detail),
        int((time.monotonic() - started) * 1000),
    )


class ContractSuite:
    """一组契约。definition_paths 会被 guard 自动并入不可修改保护区。"""

    def __init__(
        self,
        root: str | os.PathLike[str],
        items: Iterable[ContractItem] = (),
        *,
        definition_paths: Iterable[str | os.PathLike[str]] = (),
        name: str = "default",
    ) -> None:
        self.root = Path(root).expanduser().resolve(strict=False)
        self.items = list(items)
        self.definition_paths = tuple(
            str(Path(path).expanduser().resolve(strict=False)) for path in definition_paths
        )
        self.name = name

    def extend(self, items: Iterable[ContractItem]) -> None:
        self.items.extend(items)

    def run(self, extra_items: Iterable[ContractItem] = ()) -> ContractReport:
        started_at = datetime.now().astimezone().isoformat(timespec="seconds")
        started = time.monotonic()
        results = [run_contract_item(self.root, item) for item in [*self.items, *list(extra_items)]]
        passed = all(item.passed for item in results if item.required)
        return ContractReport(
            passed=passed,
            results=results,
            definition_paths=self.definition_paths,
            started_at=started_at,
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "root": str(self.root),
            "definition_paths": list(self.definition_paths),
            "items": [item.to_dict() for item in self.items],
        }


def contract_item_from_dict(data: Mapping[str, Any]) -> ContractItem:
    """把 JSON 契约行转成 ContractItem；callable  deliberately 不支持。"""
    if not isinstance(data, Mapping):
        raise ContractError("契约项必须是对象")
    kind = str(data.get("kind") or data.get("type") or "").strip().lower()
    if kind == "callable":
        raise ContractError("声明式契约文件不允许反序列化 callable")
    target = data.get("target")
    if kind in {"file_exists", "dir_exists", "python_compile", "config_parse"}:
        target = data.get("path", target)
    if kind == "importable":
        target = data.get("module", target)
    return ContractItem(
        name=str(data.get("name") or data.get("id") or ""),
        kind=kind,
        target=target,
        attributes=tuple(str(x) for x in (data.get("attributes") or ())),
        required=bool(data.get("required", True)),
        format=data.get("format"),
        timeout=float(data.get("timeout", 20.0)),
        description=str(data.get("description") or ""),
    )


def load_contract_file(
    path: str | os.PathLike[str],
    root: str | os.PathLike[str],
) -> ContractSuite:
    """读取 JSON 契约定义文件。

    文件形状：

    ``{"schema": "selfmod-contracts/v1", "contracts": [...]}``

    契约文件定义“怎样才算系统还活着”，因此加载后其路径会随 suite 交给
    guard，自动进入保护区。
    """
    file_path = Path(path).expanduser()
    if not file_path.is_absolute():
        file_path = Path(root).expanduser() / file_path
    file_path = file_path.resolve(strict=False)
    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise ContractError(f"契约文件读取失败: {file_path}: {exc}") from exc
    if not isinstance(data, Mapping):
        raise ContractError(f"契约文件必须是 JSON object: {file_path}")
    schema = str(data.get("schema") or "selfmod-contracts/v1")
    if schema != "selfmod-contracts/v1":
        raise ContractError(f"契约 schema 不支持: {schema}")
    rows = data.get("contracts")
    if not isinstance(rows, list):
        raise ContractError(f"契约文件缺 contracts 列表: {file_path}")
    items = [contract_item_from_dict(row) for row in rows]
    return ContractSuite(
        root,
        items,
        definition_paths=[file_path],
        name=str(data.get("name") or file_path.stem),
    )


def merge_suites(
    root: str | os.PathLike[str],
    suites: Iterable[ContractSuite | None],
    *,
    name: str = "merged",
) -> ContractSuite:
    """合并多个 suite，同时保留全部 definition_paths。"""
    items: list[ContractItem] = []
    paths: list[str] = []
    for suite in suites:
        if suite is None:
            continue
        items.extend(suite.items)
        for path in suite.definition_paths:
            if path not in paths:
                paths.append(path)
    return ContractSuite(root, items, definition_paths=paths, name=name)
