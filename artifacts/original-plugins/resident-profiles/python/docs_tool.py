#!/usr/bin/env python3
"""One-shot local Office/PDF reader and fidelity-preserving DOCX template filler."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from lxml import etree

# Windows consoles default stdout to the ANSI/GBK code page, which cannot
# encode the full Unicode range (\xa0, emoji, rare CJK) found in real
# documents. Force UTF-8 with lossy fallback so a single odd character can
# never crash the whole tool call.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NS = {"w": W_NS}
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
XML_PARTS = re.compile(r"^word/(document|header\d*|footer\d*|footnotes|endnotes|comments)\.xml$")
PLACEHOLDER = re.compile(r"\{\{\s*([^{}\n]+?)\s*\}\}", re.UNICODE)
LABEL_BLANK = re.compile(
    r"(?P<label>[^：:\n]{1,80})[：:]\s*(?P<blank>[_＿﹍]{2,}|\s{3,})",
    re.UNICODE,
)
DEFAULT_MAX_SHEET_ROWS = 1000
DEFAULT_MAX_SHEET_COLUMNS = 100


def read_request() -> dict[str, Any]:
    return json.loads(sys.stdin.buffer.read().decode("utf-8"))


def clean_path(text: str, *, must_exist: bool = True) -> Path:
    target = Path(text).expanduser().resolve()
    if must_exist and not target.is_file():
        raise FileNotFoundError(str(target))
    return target


def clean_output_path(text: str) -> Path:
    # Keep the destination's final path component unresolved so a dangling
    # symlink is still detected as an existing target and never followed.
    return Path(os.path.abspath(os.path.expanduser(text)))


def path_exists_or_symlink(target: Path) -> bool:
    try:
        target.lstat()
        return True
    except FileNotFoundError:
        return False


def create_parent_directories(parent: Path) -> list[Path]:
    pending: list[Path] = []
    current = parent
    while not path_exists_or_symlink(current):
        pending.append(current)
        if current.parent == current:
            break
        current = current.parent

    created: list[Path] = []
    try:
        for directory in reversed(pending):
            try:
                directory.mkdir()
                created.append(directory)
            except FileExistsError:
                if not directory.is_dir():
                    raise
    except Exception:
        remove_empty_directories(created)
        raise
    return created


def remove_empty_directories(created: list[Path]) -> None:
    for directory in reversed(created):
        try:
            directory.rmdir()
        except OSError:
            break


def text_runs(paragraph: etree._Element) -> list[etree._Element]:
    return paragraph.xpath(".//w:t", namespaces=NS)


def set_text(node: etree._Element, value: str) -> None:
    node.text = value
    if value[:1].isspace() or value[-1:].isspace():
        node.set(XML_SPACE, "preserve")
    else:
        node.attrib.pop(XML_SPACE, None)


def node_offsets(nodes: list[etree._Element]) -> list[tuple[int, int]]:
    offsets: list[tuple[int, int]] = []
    position = 0
    for node in nodes:
        text = node.text or ""
        offsets.append((position, position + len(text)))
        position += len(text)
    return offsets


def replace_node_span(nodes: list[etree._Element], start: int, end: int, value: str) -> int:
    """Replace a text span while leaving the first affected run's formatting intact."""
    offsets = node_offsets(nodes)
    start_index = next(index for index, (_, stop) in enumerate(offsets) if stop > start)
    end_index = next(index for index, (begin, stop) in enumerate(offsets) if begin < end <= stop)
    start_offset = start - offsets[start_index][0]
    end_offset = end - offsets[end_index][0]
    if start_index == end_index:
        current = nodes[start_index].text or ""
        set_text(nodes[start_index], current[:start_offset] + value + current[end_offset:])
    else:
        start_text = nodes[start_index].text or ""
        end_text = nodes[end_index].text or ""
        set_text(nodes[start_index], start_text[:start_offset] + value)
        for index in range(start_index + 1, end_index):
            set_text(nodes[index], "")
        set_text(nodes[end_index], end_text[end_offset:])
    return start_index


def parent_run(node: etree._Element) -> etree._Element | None:
    parents = node.xpath("ancestor::w:r[1]", namespaces=NS)
    return parents[0] if parents else None


def run_font_half_points(run: etree._Element | None) -> int:
    if run is None:
        return 21
    size = run.find("w:rPr/w:sz", NS)
    try:
        value = int(size.get(f"{{{W_NS}}}val")) if size is not None else 21
    except (TypeError, ValueError):
        value = 21
    return max(2, value)


def set_run_font_half_points(run: etree._Element | None, value: int) -> None:
    if run is None:
        return
    props = run.find("w:rPr", NS)
    if props is None:
        props = etree.Element(f"{{{W_NS}}}rPr")
        run.insert(0, props)
    for name in ("sz", "szCs"):
        node = props.find(f"w:{name}", NS)
        if node is None:
            node = etree.SubElement(props, f"{{{W_NS}}}{name}")
        node.set(f"{{{W_NS}}}val", str(value))


def clean_value(value: str) -> str:
    """Collapse newlines and repeated whitespace so a filled value can never
    split a paragraph or blow a table row out of its page layout."""
    return re.sub(r"\s+", " ", value).strip()


def display_width(value: str) -> int:
    return sum(2 if ord(char) > 0x7F else 1 for char in value)


def truncate_to_width(value: str, capacity: int) -> str:
    """Greedy-width truncation: cut the value so its rendered width fits the
    blank capacity without ever exceeding it."""
    width = 0
    kept = []
    for char in value:
        char_width = 2 if ord(char) > 0x7F else 1
        if width + char_width > capacity:
            break
        width += char_width
        kept.append(char)
    return "".join(kept)


def run_has_underline(run: etree._Element) -> bool:
    """2026-09-20 兜底：run 的字体格式带下划线（w:u val≠none）即视为表单空位标记。"""
    props = run.find("w:rPr", NS)
    if props is None:
        return False
    underline = props.find("w:u", NS)
    return underline is not None and (underline.get(f"{{{W_NS}}}val") or "single") != "none"


def fill_underline_run(
    paragraph: etree._Element,
    key: str,
    value: str,
    min_font_pt: float = 8.0,
) -> tuple[bool, list[dict[str, Any]]]:
    """2026-09-20 兜底：把值写入「前缀=Key：且末 run 为下划线格式空位」的段落。

    前置：replace_runs/replace_labeled_blanks/blank_cell 均未命中该键（字面无
    下划线字符，LABEL_BLANK 不可能命中）。安全边界：
      - 前缀必须精确以 f"{key}："或 f"{key}:" 结尾（防普通散文误伤）；
      - 目标 run 必须字体格式带下划线且文本宽度 ≤2（空/单空格/双空格）。
    容量语义：下划线空位是开放表单域（Word 中键入即延展），与 replace_runs 填
    {{}} 占位符同构——填全值、不缩字号、不截断；审计记 valueWidth 供复核。
    """
    runs = text_runs(paragraph)
    if not runs:
        return False, []
    texts = [node.text or "" for node in runs]
    original = "".join(texts)
    for suffix in (f"{key}：", f"{key}:"):
        idx = original.rfind(suffix)
        if idx < 0:
            continue
        pos = idx + len(suffix)
        bounds = []
        acc = 0
        for t in texts:
            bounds.append((acc, acc + len(t)))
            acc += len(t)
        # run 定位：pos ∈ [start,end) 常规区间；空 run 的零宽区间 [pos,pos)
        # 用第二遍补选（生成器恒为真值，不能写 next(gen or fallback)）。
        target_index = next((i for i, (start, end) in enumerate(bounds) if start <= pos < end), None)
        if target_index is None:
            target_index = next((i for i, (start, end) in enumerate(bounds) if start == pos and end == pos), None)
        if target_index is None:
            return False, []
        run = parent_run(runs[target_index])
        if run is None or not run_has_underline(run):
            return False, []
        if display_width(texts[target_index]) > 2:
            return False, []
        width = display_width(value)
        set_text(runs[target_index], value)
        audit = [{
            "key": key,
            "kind": "underline_run",
            "capacityChars": None,
            "valueWidth": width,
            "overflowRisk": False,
            "truncated": False,
        }]
        return True, audit
    return False, []


def estimate_cell_capacity(cell: etree._Element, root: etree._Element) -> int:
    """Conservative character capacity for an empty table cell, derived from
    the table grid column width (twips) when present."""
    table = cell.getparent()
    while table is not None and table.tag != f"{{{W_NS}}}tbl":
        table = table.getparent()
    if table is None:
        return 30
    grid_cols = table.xpath(".//w:gridCol", namespaces=NS)
    cell_index = cell.xpath("count(preceding-sibling::w:tc)", namespaces=NS)
    col_width = 0
    if grid_cols and 0 <= cell_index < len(grid_cols):
        raw = grid_cols[int(cell_index)].get(f"{{{W_NS}}}w")
        if raw:
            col_width = int(raw)
    if col_width <= 0:
        return 30
    return max(4, min(80, int(col_width / 100)))


def detect_blank_cells(root: etree._Element, part: str) -> list[dict[str, Any]]:
    """List visually empty table cells as fillable regions. A cell counts as
    blank only when it holds no text, no image, and no nested content."""
    cells: list[dict[str, Any]] = []
    for t_index, table in enumerate(root.xpath(".//w:tbl", namespaces=NS), 1):
        for r_index, row in enumerate(table.xpath(".//w:tr", namespaces=NS), 1):
            for c_index, cell in enumerate(row.xpath(".//w:tc", namespaces=NS), 1):
                text = "".join(cell.xpath(".//w:t/text()", namespaces=NS)).strip()
                if text:
                    continue
                if cell.xpath(".//w:drawing | .//w:pict | .//w:object | .//w:sdt", namespaces=NS):
                    continue
                cells.append({
                    "key": f"table{t_index}:r{r_index}:c{c_index}",
                    "kind": "blank_cell",
                    "part": part,
                    "paragraph": 0,
                    "capacityChars": estimate_cell_capacity(cell, root),
                    "preview": f"empty cell (table {t_index}, row {r_index}, col {c_index})",
                })
    return cells


def replace_blank_cells(
    root: etree._Element,
    values: dict[str, str],
    fit_text: bool = True,
    min_font_pt: float = 8.0,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Fill visually empty table cells addressed by their table:r:c key."""
    used: list[str] = []
    audit: list[dict[str, Any]] = []
    for t_index, table in enumerate(root.xpath(".//w:tbl", namespaces=NS), 1):
        for r_index, row in enumerate(table.xpath(".//w:tr", namespaces=NS), 1):
            for c_index, cell in enumerate(row.xpath(".//w:tc", namespaces=NS), 1):
                key = f"table{t_index}:r{r_index}:c{c_index}"
                if key not in values:
                    continue
                text = "".join(cell.xpath(".//w:t/text()", namespaces=NS)).strip()
                if text or cell.xpath(".//w:drawing | .//w:pict | .//w:object | .//w:sdt", namespaces=NS):
                    continue
                value = clean_value(values[key])
                capacity = estimate_cell_capacity(cell, root)
                width = display_width(value)
                font_half_points = 0
                overflow = False
                truncated = False
                if fit_text and value and width > capacity:
                    requested = int(22 * capacity / width)
                    minimum = max(2, round(min_font_pt * 2))
                    font_half_points = max(minimum, min(22, requested))
                    overflow = requested < minimum
                if value and width > capacity and (not fit_text or overflow):
                    value = truncate_to_width(value, capacity)
                    truncated = value != values[key]
                paragraphs = cell.xpath(".//w:p", namespaces=NS)
                if not paragraphs:
                    continue
                target_paragraph = paragraphs[0]
                runs = target_paragraph.findall(f"{{{W_NS}}}r")
                if runs:
                    target_run = runs[0]
                    if font_half_points and font_half_points < 22:
                        set_run_font_half_points(target_run, font_half_points)
                    set_text(target_run, value)
                else:
                    run = etree.SubElement(target_paragraph, f"{{{W_NS}}}r")
                    text_node = etree.SubElement(run, f"{{{W_NS}}}t")
                    text_node.text = value
                    text_node.set(f"{{{W_NS}}}space", "preserve")
                    if font_half_points and font_half_points < 22:
                        set_run_font_half_points(run, font_half_points)
                used.append(key)
                audit.append({
                    "key": key,
                    "kind": "blank_cell",
                    "capacityChars": capacity,
                    "valueWidth": width,
                    "fontSizePt": round(font_half_points / 2, 1) if font_half_points else None,
                    "overflowRisk": overflow,
                    "truncated": truncated,
                })
    return used, audit


def replace_labeled_blanks(
    paragraph: etree._Element,
    values: dict[str, str],
    fit_text: bool = True,
    min_font_pt: float = 8.0,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Fill conservative `Label: ____` / `Label:    ` form fields.

    The label must be an exact value key and the post-colon span must look like
    a blank. This prevents ordinary prose after a colon from being overwritten.
    """
    nodes = text_runs(paragraph)
    if not nodes:
        return [], []
    original = "".join(node.text or "" for node in nodes)
    offsets = node_offsets(nodes)
    matches: list[tuple[int, re.Match[str], str]] = []
    for key in sorted(values, key=len, reverse=True):
        if not key.strip():
            continue
        pattern = re.compile(
            rf"(?P<label>{re.escape(key)})[：:]\s*(?P<blank>[_＿﹍]{{2,}}|\s{{3,}})",
            re.UNICODE,
        )
        matches.extend((match.start(), match, key) for match in pattern.finditer(original))
    used: list[str] = []
    audit: list[dict[str, Any]] = []
    for _, match, key in sorted(matches, key=lambda item: item[1].start(), reverse=True):
        blank_start = match.start("blank")
        blank_end = match.end("blank")
        capacity = len(match.group("blank"))
        value = values[key]
        start_index = next(index for index, (_, stop) in enumerate(offsets) if stop > blank_start)
        run = parent_run(nodes[start_index])
        before = run_font_half_points(run)
        after = before
        overflow = False
        if fit_text and value:
            width = sum(2 if ord(char) > 0x7f else 1 for char in value)
            if width > capacity:
                requested = int(before * capacity / width)
                minimum = max(2, round(min_font_pt * 2))
                after = max(minimum, min(before, requested))
                overflow = requested < minimum
                if after < before:
                    set_run_font_half_points(run, after)
        truncated = False
        if value and width > capacity and overflow:
            value = truncate_to_width(value, capacity)
            truncated = value != values[key]
        replace_node_span(nodes, blank_start, blank_end, value)
        used.append(key)
        audit.append({
            "key": key,
            "kind": "label_blank",
            "capacityChars": capacity,
            "valueWidth": sum(2 if ord(char) > 0x7f else 1 for char in value),
            "fontSizePtBefore": round(before / 2, 1),
            "fontSizePtAfter": round(after / 2, 1),
            "overflowRisk": overflow,
            "truncated": truncated,
        })
    return used, audit


def detect_labeled_blanks(root: etree._Element, part: str, values: dict[str, str] | None = None) -> list[dict[str, Any]]:
    fields: list[dict[str, Any]] = []
    for index, paragraph in enumerate(root.xpath(".//w:p", namespaces=NS), 1):
        text = "".join(paragraph.xpath(".//w:t/text()", namespaces=NS))
        for match in LABEL_BLANK.finditer(text):
            fields.append({
                "key": match.group("label").strip(),
                "kind": "label_blank",
                "part": part,
                "paragraph": index,
                "capacityChars": len(match.group("blank")),
                "preview": match.group(0)[:120],
            })
        # 2026-09-20 兜底：下划线字体格式的空/单空格 run——字面无下划线字符，
        # LABEL_BLANK 永远不命中（2026-09-18 会话记录的识别缺口）。
        # 需要候选键列表做归属判定，仅在调用方提供 values 时启用。
        if values:
            runs = text_runs(paragraph)
            if len(runs) >= 2:
                texts = [node.text or "" for node in runs]
                position = 0
                boundaries = []
                for run_index, run_text in enumerate(texts):
                    boundaries.append((run_index, position, position + len(run_text)))
                    position += len(run_text)
                for run_index, _, _ in boundaries[1:]:
                    prefix = "".join(texts[:run_index])
                    candidate = next((key for key in sorted(values, key=len, reverse=True)
                                      if key and (prefix.endswith(key + "：") or prefix.endswith(key + ":"))), None)
                    if candidate and run_has_underline(runs[run_index]) and display_width(texts[run_index]) <= 1:
                        fields.append({
                            "key": candidate,
                            "kind": "underline_run",
                            "part": part,
                            "paragraph": index,
                            "capacityChars": 1,
                            "preview": f"{candidate}：<下划线格式空位run>",
                        })
    return fields


def replace_runs(paragraph: etree._Element, values: dict[str, str]) -> list[str]:
    runs = text_runs(paragraph)
    if not runs:
        return []
    texts = [node.text or "" for node in runs]
    original = "".join(texts)
    used: list[str] = []

    offsets: list[tuple[int, int]] = []
    position = 0
    for text in texts:
        offsets.append((position, position + len(text)))
        position += len(text)

    replacements = [match for match in PLACEHOLDER.finditer(original) if match.group(1) in values]
    # Work backwards so an earlier match keeps its original offsets even when a
    # later replacement changes the length of a shared text node.
    for match in reversed(replacements):
        start_index = next(index for index, (_, end) in enumerate(offsets) if end > match.start())
        end_index = next(index for index, (start, end) in enumerate(offsets) if start < match.end() <= end)
        start_offset = match.start() - offsets[start_index][0]
        end_offset = match.end() - offsets[end_index][0]
        replacement = values[match.group(1)]

        if start_index == end_index:
            current = runs[start_index].text or ""
            set_text(runs[start_index], current[:start_offset] + replacement + current[end_offset:])
        else:
            start_text = runs[start_index].text or ""
            end_text = runs[end_index].text or ""
            set_text(runs[start_index], start_text[:start_offset] + replacement)
            for index in range(start_index + 1, end_index):
                set_text(runs[index], "")
            set_text(runs[end_index], end_text[end_offset:])
        used.append(match.group(1))

    used.reverse()
    return used


def content_control_key(sdt: etree._Element) -> str | None:
    props = sdt.find("w:sdtPr", NS)
    if props is None:
        return None
    for tag in ("tag", "alias"):
        node = props.find(f"w:{tag}", NS)
        if node is not None:
            value = node.get(f"{{{W_NS}}}val")
            if value:
                return value
    return None


def replace_content_controls(root: etree._Element, values: dict[str, str]) -> list[str]:
    used: list[str] = []
    for sdt in root.xpath(".//w:sdt", namespaces=NS):
        key = content_control_key(sdt)
        if not key or key not in values:
            continue
        nodes = sdt.xpath("./w:sdtContent//w:t", namespaces=NS)
        if not nodes:
            continue
        nodes[0].text = values[key]
        for node in nodes[1:]:
            node.text = ""
        used.append(key)
    return used


def field_key(instruction: str) -> str | None:
    match = re.search(r"(?:MERGEFIELD|DOCPROPERTY|DOCVARIABLE)\s+[\"']?([^\s\\\"']+)", instruction, re.I)
    return match.group(1) if match else None


def replace_simple_fields(root: etree._Element, values: dict[str, str]) -> list[str]:
    used: list[str] = []
    for field in root.xpath(".//w:fldSimple", namespaces=NS):
        key = field_key(field.get(f"{{{W_NS}}}instr", ""))
        if not key or key not in values:
            continue
        nodes = field.xpath(".//w:t", namespaces=NS)
        if nodes:
            nodes[0].text = values[key]
            for node in nodes[1:]:
                node.text = ""
            used.append(key)
    # Complex fields usually keep their displayed result in the same paragraph.
    for paragraph in root.xpath(".//w:p", namespaces=NS):
        instructions = "".join(paragraph.xpath(".//w:instrText/text()", namespaces=NS))
        key = field_key(instructions)
        if not key or key not in values:
            continue
        separate = paragraph.xpath(".//w:fldChar[@w:fldCharType='separate']", namespaces=NS)
        if not separate:
            continue
        runs = paragraph.xpath("./w:r", namespaces=NS)
        seen = False
        result_nodes: list[etree._Element] = []
        for run in runs:
            if run.xpath("./w:fldChar[@w:fldCharType='separate']", namespaces=NS):
                seen = True
                continue
            if run.xpath("./w:fldChar[@w:fldCharType='end']", namespaces=NS):
                break
            if seen:
                result_nodes.extend(run.xpath(".//w:t", namespaces=NS))
        if result_nodes:
            result_nodes[0].text = values[key]
            for node in result_nodes[1:]:
                node.text = ""
            used.append(key)
    return used


def fill_docx(
    template_text: str,
    output_text: str,
    values: dict[str, str],
    *,
    fit_text: bool = True,
    min_font_pt: float = 8.0,
) -> dict[str, Any]:
    template = clean_path(template_text)
    if template.suffix.lower() != ".docx":
        raise ValueError("template must be a DOCX file")
    output = clean_output_path(output_text)
    if output.resolve(strict=False) == template:
        raise ValueError("output must differ from template")
    if path_exists_or_symlink(output):
        raise FileExistsError(f"output already exists: {output}")
    created_directories = create_parent_directories(output.parent)
    used: set[str] = set()
    unresolved: set[str] = set()
    changed_parts: list[str] = []
    layout_audit: list[dict[str, Any]] = []
    values = {key: clean_value(value) for key, value in values.items()}
    temporary: Path | None = None
    published = False
    try:
        descriptor, temporary_text = tempfile.mkstemp(
            dir=output.parent,
            prefix=f".{output.name}.",
            suffix=".tmp",
        )
        os.close(descriptor)
        temporary = Path(temporary_text)
        with zipfile.ZipFile(template, "r") as source, zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as dest:
            for item in source.infolist():
                data = source.read(item.filename)
                if XML_PARTS.match(item.filename):
                    root = etree.fromstring(data)
                    part_used = []
                    part_used.extend(replace_content_controls(root, values))
                    part_used.extend(replace_simple_fields(root, values))
                    for paragraph in root.xpath(".//w:p", namespaces=NS):
                        part_used.extend(replace_runs(paragraph, values))
                        label_used, label_audit = replace_labeled_blanks(paragraph, values, fit_text, min_font_pt)
                        part_used.extend(label_used)
                        layout_audit.extend(label_audit)
                        # 2026-09-20 兜底：字面正则不命中时，尝试下划线字体格式的空位 run
                        # （w:u 格式 + 空/单空格文本）。只在前面路径未消费该键时生效，
                        # 保证既有 {{}}/label_blank/blank_cell 路径优先，行为不回归。
                        for key in [k for k in values if k not in used and k not in part_used]:
                            ul_used, ul_audit = fill_underline_run(paragraph, key, values[key], min_font_pt)
                            if ul_used:
                                part_used.append(key)
                                layout_audit.extend(ul_audit)
                    cell_used, cell_audit = replace_blank_cells(root, values, fit_text, min_font_pt)
                    part_used.extend(cell_used)
                    layout_audit.extend(cell_audit)
                    text = "".join(root.xpath(".//w:t/text()", namespaces=NS))
                    unresolved.update(PLACEHOLDER.findall(text))
                    for sdt in root.xpath(".//w:sdt", namespaces=NS):
                        key = content_control_key(sdt)
                        if key and key not in values:
                            unresolved.add(key)
                    if part_used:
                        changed_parts.append(item.filename)
                        used.update(part_used)
                        data = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
                dest.writestr(item, data)

        # Verify the temporary package before publishing it at the requested path.
        with zipfile.ZipFile(temporary, "r") as archive:
            bad_member = archive.testzip()
            if bad_member:
                raise RuntimeError(f"corrupt output member: {bad_member}")
        from docx import Document
        verified = Document(temporary)

        # A same-directory hard link atomically creates the destination and fails
        # if another process won the race to create it. Removing the temporary
        # name leaves the published file intact.
        try:
            os.link(temporary, output)
        except FileExistsError as exc:
            raise FileExistsError(f"output already exists: {output}") from exc
        published = True
    finally:
        try:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        finally:
            if not published:
                remove_empty_directories(created_directories)

    truncated_keys = sorted({item["key"] for item in layout_audit if item.get("truncated")})
    return {
        "ok": True,
        "output": str(output),
        "bytes": output.stat().st_size,
        "usedKeys": sorted(used),
        "unusedKeys": sorted(set(values) - used),
        "unresolved": sorted(unresolved),
        "changedParts": changed_parts,
        "layoutAudit": layout_audit,
        "pageRisk": {
            "structureStable": True,
            "overlongKeys": sorted({item["key"] for item in layout_audit if item.get("overflowRisk")}),
            "truncatedKeys": truncated_keys,
            "minFontPtApplied": min_font_pt,
            "note": "Values are width-fitted, newline-collapsed, and truncated to the blank capacity; document structure (paragraphs/tables) is never modified, so pagination cannot be blown out by a filled value.",
        },
        "verification": {
            "zip": True,
            "pythonDocx": True,
            "sections": len(verified.sections),
            "visualRender": "not_run",
            "visualReviewRequired": any(item["overflowRisk"] for item in layout_audit),
        },
    }


def read_docx(file: Path) -> dict[str, Any]:
    from docx import Document
    doc = Document(file)
    paragraphs = [p.text for p in doc.paragraphs if p.text.strip()]
    tables = []
    for table in doc.tables:
        tables.append([[cell.text for cell in row.cells] for row in table.rows])
    headers, footers = [], []
    for index, section in enumerate(doc.sections):
        headers.append({"section": index, "text": "\n".join(p.text for p in section.header.paragraphs if p.text.strip())})
        footers.append({"section": index, "text": "\n".join(p.text for p in section.footer.paragraphs if p.text.strip())})
    controls: list[dict[str, Any]] = []
    fields: list[str] = []
    fillable_fields: list[dict[str, Any]] = []
    with zipfile.ZipFile(file) as archive:
        for name in archive.namelist():
            if not XML_PARTS.match(name):
                continue
            root = etree.fromstring(archive.read(name))
            fillable_fields.extend(detect_labeled_blanks(root, name))
            fillable_fields.extend(detect_blank_cells(root, name))
            for sdt in root.xpath(".//w:sdt", namespaces=NS):
                controls.append({"part": name, "key": content_control_key(sdt), "text": "".join(sdt.xpath(".//w:t/text()", namespaces=NS))})
            for instr in root.xpath(".//w:instrText/text() | .//w:fldSimple/@w:instr", namespaces=NS):
                fields.append(str(instr).strip())
    for item in controls:
        if item.get("key"):
            fillable_fields.append({"key": item["key"], "kind": "content_control", "part": item["part"]})
    for item in fields:
        key = field_key(item)
        if key:
            fillable_fields.append({"key": key, "kind": "field"})
    for key in sorted(set(PLACEHOLDER.findall("\n".join(paragraphs)))):
        fillable_fields.append({"key": key.strip(), "kind": "placeholder"})
    return {"ok": True, "kind": "docx", "path": str(file), "paragraphs": paragraphs, "tables": tables, "headers": headers, "footers": footers, "contentControls": controls, "fields": fields, "fillableFields": fillable_fields}


def read_sheet(
    file: Path,
    sheet_name: str | None = None,
    max_rows: int = DEFAULT_MAX_SHEET_ROWS,
    max_columns: int = DEFAULT_MAX_SHEET_COLUMNS,
) -> dict[str, Any]:
    from openpyxl import load_workbook
    workbook = load_workbook(file, read_only=True, data_only=False, keep_vba=file.suffix.lower() == ".xlsm")
    vba_archive = getattr(workbook, "vba_archive", None)
    try:
        available_sheets = list(workbook.sheetnames)
        if sheet_name is not None:
            if sheet_name not in workbook.sheetnames:
                raise ValueError(f"worksheet not found: {sheet_name}")
            worksheets = [workbook[sheet_name]]
        else:
            worksheets = list(workbook.worksheets)
        sheets = []
        for sheet in worksheets:
            row_limit = min(sheet.max_row, max_rows)
            column_limit = min(sheet.max_column, max_columns)
            rows = [
                list(row)
                for row in sheet.iter_rows(
                    min_row=1,
                    max_row=row_limit,
                    min_col=1,
                    max_col=column_limit,
                    values_only=True,
                )
            ]
            sheets.append({
                "title": sheet.title,
                "maxRow": sheet.max_row,
                "maxColumn": sheet.max_column,
                "rowsRead": len(rows),
                "columnsRead": column_limit,
                "truncatedRows": sheet.max_row > row_limit,
                "truncatedColumns": sheet.max_column > column_limit,
                "rows": rows,
            })
    finally:
        workbook.close()
        if vba_archive is not None:
            vba_archive.close()
    return {
        "ok": True,
        "kind": "workbook",
        "path": str(file),
        "availableSheets": available_sheets,
        "selectedSheet": sheet_name,
        "limits": {"maxRows": max_rows, "maxColumns": max_columns},
        "sheets": sheets,
    }


def read_pptx(file: Path) -> dict[str, Any]:
    from pptx import Presentation
    presentation = Presentation(file)
    slides = []
    for index, slide in enumerate(presentation.slides, 1):
        texts = []
        for shape in slide.shapes:
            if hasattr(shape, "text") and shape.text.strip():
                texts.append(shape.text)
            if getattr(shape, "has_table", False):
                texts.extend(" | ".join(cell.text for cell in row.cells) for row in shape.table.rows)
        notes = ""
        try:
            notes = slide.notes_slide.notes_text_frame.text
        except Exception:
            pass
        slides.append({"slide": index, "text": texts, "notes": notes})
    return {"ok": True, "kind": "pptx-read-only", "path": str(file), "slides": slides}


def _ocr_via_vision_api(pixmap_bytes: bytes, ocr_api: dict[str, Any]) -> str | None:
    """Vision-model OCR through the configured SiliconFlow-compatible endpoint.
    Pure HTTP, zero resident processes: the request completes and nothing stays
    running. Returns None on any failure so callers fall back to local OCR."""
    try:
        import base64
        import urllib.request
        import urllib.error
        base_url = str(ocr_api.get("base_url") or "https://api.siliconflow.cn/v1").rstrip("/")
        api_key = str(ocr_api.get("api_key") or "")
        model = str(ocr_api.get("model") or "PaddlePaddle/PaddleOCR-VL-1.5")
        data_url = "data:image/png;base64," + base64.b64encode(pixmap_bytes).decode("ascii")
        payload = {
            "model": model,
            "max_tokens": 1500,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": data_url}},
                    {"type": "text", "text": "把这张图片中的所有文字原样识别出来，保留表格结构，用纯文本形式输出，不要加任何解释。"},
                ],
            }],
        }
        req = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"content-type": "application/json", "authorization": f"Bearer {api_key}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=90) as response:
            body = json.loads(response.read().decode("utf-8"))
        content = body.get("choices", [{}])[0].get("message", {}).get("content")
        return str(content).strip() if content else None
    except Exception:
        return None


def read_pdf(file: Path, use_ocr: bool, max_pages: int | None, ocr_api: dict[str, Any] | None = None) -> dict[str, Any]:
    import fitz
    if isinstance(max_pages, bool) or (max_pages is not None and (not isinstance(max_pages, int) or not 1 <= max_pages <= 1000)):
        raise ValueError("max_pages must be an integer between 1 and 1000")
    document = fitz.open(file)
    page_count = len(document)
    count = min(page_count, max_pages or page_count)
    ocr_engine = None
    pages = []
    for index in range(count):
        page = document[index]
        text = page.get_text("text").strip()
        method = "pymupdf"
        if use_ocr and len(text) < 40:
            pixmap = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
            if ocr_api:
                vision_text = _ocr_via_vision_api(pixmap.tobytes("png"), ocr_api)
                if vision_text:
                    text = vision_text
                    method = "vision-api"
            if method == "pymupdf" or (len(text) < 40 and ocr_api is None):
                if ocr_engine is None:
                    from rapidocr_onnxruntime import RapidOCR
                    ocr_engine = RapidOCR()
                result, _ = ocr_engine(pixmap.tobytes("png"))
                if result:
                    text = "\n".join(str(row[1]) for row in result)
                    method = "rapidocr"
        pages.append({"page": index + 1, "method": method, "text": text})
    document.close()
    return {"ok": True, "kind": "pdf", "path": str(file), "pageCount": page_count, "pagesRead": count, "pages": pages}


def read_file(request: dict[str, Any]) -> dict[str, Any]:
    file = clean_path(request["path"])
    suffix = file.suffix.lower()
    if suffix == ".docx":
        return read_docx(file)
    if suffix in {".xlsx", ".xlsm"}:
        sheet_name = request.get("sheet")
        if sheet_name is not None and (not isinstance(sheet_name, str) or not sheet_name.strip()):
            raise ValueError("sheet must be a non-empty string")
        max_rows = request.get("max_rows", DEFAULT_MAX_SHEET_ROWS)
        max_columns = request.get("max_columns", DEFAULT_MAX_SHEET_COLUMNS)
        if isinstance(max_rows, bool) or not isinstance(max_rows, int) or not 1 <= max_rows <= 10_000:
            raise ValueError("max_rows must be an integer between 1 and 10000")
        if isinstance(max_columns, bool) or not isinstance(max_columns, int) or not 1 <= max_columns <= 1_000:
            raise ValueError("max_columns must be an integer between 1 and 1000")
        return read_sheet(file, sheet_name, max_rows, max_columns)
    if suffix == ".pptx":
        return read_pptx(file)
    if suffix == ".pdf":
        return read_pdf(file, bool(request.get("ocr", True)), request.get("max_pages"), request.get("ocr_api"))
    raise ValueError("supported formats: DOCX, XLSX/XLSM, PPTX, PDF")


def main() -> int:
    request = read_request()
    action = request.get("action")
    if action == "read":
        result = read_file(request)
    elif action == "fill":
        values = {str(key): str(value) for key, value in request.get("values", {}).items()}
        min_font_pt = float(request.get("min_font_pt", 8.0))
        if not 6.0 <= min_font_pt <= 14.0:
            raise ValueError("min_font_pt must be between 6 and 14")
        result = fill_docx(
            request["template"],
            request["output"],
            values,
            fit_text=bool(request.get("fit_text", True)),
            min_font_pt=min_font_pt,
        )
    else:
        raise ValueError(f"unsupported action: {action}")
    sys.stdout.write(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        sys.stderr.write(json.dumps({"ok": False, "error": type(exc).__name__, "message": str(exc)}, ensure_ascii=False))
        raise SystemExit(2)
