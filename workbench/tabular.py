"""Read bounded, literal title-mapping tables without evaluating spreadsheet content."""

import csv
import io
import posixpath
import re
import zipfile
from pathlib import PurePosixPath
from xml.etree import ElementTree as ET

from workbench.content_text import normalize_tags, parse_caption, platform_length, work_platform_fields, work_title
from workbench.errors import DomainError


MAX_TABLE_BYTES = 8 * 1024 * 1024
MAX_XML_BYTES = 24 * 1024 * 1024
MAX_ROWS = 10000
MAX_COLUMNS = 50
MAX_CELL = 5000
NS = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
ALIASES = {
    "source": {"source", "source_path", "filename", "file_name", "path", "素材", "素材路径", "文件名", "目录名", "相对路径", "来源"},
    "title": {"title", "local_name", "platform_title", "标题", "作品标题", "本地名称", "本地作品名称",
              "作品名称", "作品名", "平台标题", "发布标题"},
    "body": {"body", "caption", "description", "正文", "文案", "发布文案", "作品描述"},
    "tags": {"tags", "tag", "标签", "话题", "话题标签"},
    "music_category": {"music_category", "音乐分类", "bgm分类"},
    "account_name": {"account_name", "账号", "账号名称", "目标账号"},
}


def _literal(value, *, preserve=False):
    text = str(value or "")
    if len(text) > MAX_CELL:
        raise ValueError("表格单元格不能超过 5000 字")
    return text if preserve else text.strip()


def _xml(body):
    if b"<!DOCTYPE" in body.upper() or b"<!ENTITY" in body.upper():
        raise ValueError("XLSX 包含不支持的 XML 声明")
    try:
        return ET.fromstring(body)
    except ET.ParseError as exc:
        raise ValueError("XLSX XML 内容损坏") from exc


def _xlsx_rows(body):
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            members = archive.infolist()
            if len(members) > 256 or sum(item.file_size for item in members) > MAX_XML_BYTES:
                raise ValueError("XLSX 结构过大，请只保留需要导入的工作表")
            names = set()
            for item in members:
                path = PurePosixPath(item.filename.replace("\\", "/"))
                if path.is_absolute() or ".." in path.parts or ":" in item.filename or item.filename in names:
                    raise ValueError("XLSX 包含无效或重复的文件路径")
                names.add(item.filename)
                if "externallinks" in item.filename.lower() or "vbaproject" in item.filename.lower():
                    raise ValueError("请移除 XLSX 的外部链接和宏")
                if item.filename.endswith(".rels"):
                    relationships = _xml(archive.read(item))
                    if any(element.get("TargetMode", "").lower() == "external" for element in relationships):
                        raise ValueError("请移除 XLSX 的外部关系，包括外部链接")

            workbook = _xml(archive.read("xl/workbook.xml"))
            sheets = workbook.find("s:sheets", NS)
            if sheets is None or not len(sheets):
                raise ValueError("XLSX 没有工作表")
            relationship_id = sheets[0].get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
            relationships = _xml(archive.read("xl/_rels/workbook.xml.rels"))
            target = next((element.get("Target", "") for element in relationships if element.get("Id") == relationship_id), "")
            sheet_path = posixpath.normpath(target.lstrip("/") if target.startswith("/") else "xl/" + target)
            if not sheet_path.startswith("xl/") or sheet_path not in names:
                raise ValueError("XLSX 工作表引用无效")
            shared = []
            if "xl/sharedStrings.xml" in names:
                root = _xml(archive.read("xl/sharedStrings.xml"))
                for item in root.findall("s:si", NS):
                    shared.append("".join(element.text or "" for element in item.iter("{" + NS["s"] + "}t")))
                    if len(shared) > MAX_ROWS * 4:
                        raise ValueError("XLSX 共享文本过多")
            sheet = _xml(archive.read(sheet_path))
            if sheet.find(".//s:f", NS) is not None:
                raise ValueError("映射表不支持公式，请将公式结果粘贴为文本后导入")
            rows = []
            for row in sheet.findall("s:sheetData/s:row", NS):
                if len(rows) >= MAX_ROWS + 1:
                    raise ValueError("映射表最多支持 10000 行数据")
                values = []
                row_error = ""
                for cell in row.findall("s:c", NS):
                    reference = cell.get("r", "")
                    match = re.fullmatch(r"([A-Z]+)[1-9][0-9]*", reference)
                    column = len(values)
                    if match:
                        column = 0
                        for letter in match[1]:
                            column = column * 26 + ord(letter) - 64
                        column -= 1
                    if column >= MAX_COLUMNS:
                        raise ValueError("映射表最多支持 50 列")
                    if column < len(values):
                        raise ValueError("XLSX 工作表单元格顺序无效")
                    values.extend([""] * (column + 1 - len(values)))
                    kind = cell.get("t", "")
                    value = cell.findtext("s:v", default="", namespaces=NS)
                    if kind == "s":
                        try:
                            index = int(value)
                            if index < 0:
                                raise ValueError
                            value = shared[index]
                        except (ValueError, IndexError) as exc:
                            raise ValueError("XLSX 共享文本引用无效") from exc
                    elif kind == "inlineStr":
                        value = "".join(element.text or "" for element in cell.iter("{" + NS["s"] + "}t"))
                    elif kind == "e":
                        row_error = f"单元格 {reference or column + 1} 含有 Excel 错误值"
                        value = ""
                    values[column] = value
                try:
                    row_number = int(row.get("r", str(len(rows) + 1)))
                except ValueError as exc:
                    raise ValueError("XLSX 行号无效") from exc
                if row_number < 1:
                    raise ValueError("XLSX 行号无效")
                rows.append((row_number, values, row_error))
            return rows
    except (zipfile.BadZipFile, KeyError, RuntimeError, NotImplementedError) as exc:
        raise ValueError("XLSX 无法读取，请使用未加密的标准 XLSX 文件") from exc


def sheet_selection(rows, target_ids):
    """Keep the reviewed sheet order and resolve row-level errors before any work is edited."""
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_ROWS:
        raise DomainError("表格需要 1 至 10000 行数据")
    selected, by_target, errors = [], {}, {}
    for row in rows:
        if not isinstance(row, dict):
            raise DomainError("表格行格式有误")
        number, source, target, error = (row.get("row_number"), row.get("source"), row.get("id"), row.get("error", ""))
        if type(number) is not int or number < 1 or not isinstance(source, str) or len(source) > MAX_CELL:
            raise DomainError("表格行号或来源有误")
        if not isinstance(error, str) or len(error) > 500 or (target is not None and (not isinstance(target, str) or target not in target_ids)):
            raise DomainError("表格行对应的作品或错误信息有误")
        entry = {"row_number": number, "source": source, "id": target}
        if target is None:
            entry.update(ok=False, skipped=not bool(error), error=error or "未选择对应作品")
        else:
            by_target.setdefault(target, []).append(number)
            if error:
                errors[target] = error
        selected.append(entry)
    if target_ids != set(by_target):
        raise DomainError("批量修改含有表格未对应的作品")
    for target, numbers in by_target.items():
        if len(numbers) > 1:
            lines = "、".join(map(str, numbers[:5]))
            more = "等" if len(numbers) > 5 else ""
            errors[target] = f"表格第 {lines} {more}行对应同一作品，请逐行选择对应作品或跳过重复行。"
    return selected, errors


def read_title_mapping(name, body):
    """Return literal rows from the first XLSX sheet or CSV; no matching is performed.

    A source and at least one editable work field are required. The optional
    account name is reference metadata and cannot form an edit by itself.
    Legacy title columns describe the same optional work title. An empty
    title clears it. Conflicting values fail their row while other rows can save.
    Absent fields stay absent; an explicit empty topic column clears topics.
    A caption may supply inferred topics only when no topic column exists.
    Source matching belongs to the work catalog, which reports ambiguous matches.
    """
    if not isinstance(body, bytes) or not body or len(body) > MAX_TABLE_BYTES:
        raise ValueError("映射表需要为 8 MB 以内的非空 CSV 或 XLSX")
    extension = PurePosixPath(name).suffix.lower()
    if extension == ".xlsx":
        numbered_rows = _xlsx_rows(body)
    elif extension == ".csv":
        try:
            text = body.decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                text = body.decode("gb18030")
            except UnicodeDecodeError as exc:
                raise ValueError("CSV 请保存为 UTF-8 或 GB18030 编码") from exc
        try:
            dialect = csv.Sniffer().sniff(text[:8192], delimiters=",\t;")
        except csv.Error:
            dialect = csv.excel
        try:
            numbered_rows = [(number, values, "") for number, values in enumerate(csv.reader(io.StringIO(text, newline=""), dialect), 1)]
        except csv.Error as exc:
            raise ValueError("CSV 内容无法解析，请检查引号和列分隔符") from exc
    else:
        raise ValueError("标题映射支持 CSV 或 XLSX 文件")
    numbered_rows = [(number, row, error) for number, row, error in numbered_rows if error or any(str(value).strip() for value in row)]
    if not numbered_rows or len(numbered_rows) > MAX_ROWS + 1:
        raise ValueError("映射表需要表头，且最多支持 10000 行数据")
    if any(len(row) > MAX_COLUMNS for _, row, _ in numbered_rows):
        raise ValueError("映射表最多支持 50 列")
    if numbered_rows[0][2]:
        raise ValueError("映射表表头含有 Excel 错误值，请修正列名")
    headers = [_literal(value).lower() for value in numbered_rows[0][1]]
    columns, title_columns = {}, {}
    for index, header in enumerate(headers):
        key = next((key for key, aliases in ALIASES.items() if header in aliases), None)
        if key == "title":
            if header in title_columns:
                raise ValueError(f"映射表中 {header} 列重复")
            title_columns[header] = index
        elif key:
            if key in columns:
                raise ValueError(f"映射表中 {key} 列重复")
            columns[key] = index
    if "source" not in columns:
        raise ValueError("映射表需要“素材路径”或“文件名”列，用来找到对应作品")
    if not title_columns and not columns.keys() - {"source", "account_name"}:
        raise ValueError("请至少提供一列要修改的内容，可填作品标题、文案、标签或音乐分类")
    result = []
    for number, row, cell_error in numbered_rows[1:]:
        source_index = columns["source"]
        source = row[source_index].strip() if source_index < len(row) else ""
        try:
            if cell_error:
                raise ValueError(cell_error)
            values = [_literal(value) for value in row]
        except ValueError as exc:
            result.append({"source": source if len(source) <= MAX_CELL else "", "row_number": number,
                           "error": f"映射表第 {number} 行{exc}"})
            continue
        item = {key: values[index] if index < len(values) else "" for key, index in columns.items()}
        if title_columns:
            titles = {values[index] for index in title_columns.values() if index < len(values) and values[index]}
            error = ""
            if len(titles) > 1:
                error = "各列标题不同，请在表格里选定一个作品标题"
            else:
                try:
                    item["title"] = work_title({"title": next(iter(titles), "")})
                except DomainError as exc:
                    error = str(exc)
            if error:
                result.append({"source": item["source"], "row_number": number,
                               "error": f"映射表第 {number} 行{error}"})
                continue
        if "tags" in item:
            item["tags"] = normalize_tags(item["tags"])
        warnings = [] if item["source"] else ["未填写素材路径，可手动选择对应作品。"]
        if "body" in item:
            index = columns["body"]
            raw_copy = _literal(row[index], preserve=True) if index < len(row) else ""
            parsed = parse_caption(raw_copy, explicit_tags=item["tags"]) if "tags" in item else parse_caption(raw_copy)
            item["body"] = parsed["body"]
            item["raw_text"] = parsed["raw_text"]
            if "tags" not in item and parsed["tags"]:
                item["tags"] = parsed["tags"]
            if "title" not in item:
                item["suggested_name"] = parsed["suggested_name"]
            warnings.extend(parsed["warnings"])
        if "title" in item and "body" in item:
            short_title, _ = work_platform_fields(item["title"], item["body"])
            if platform_length(short_title) > 20:
                warnings.append("手填标题将进入抖音短标题框，超过 20 格。草稿可保存，投稿前请缩短。")
        if warnings:
            item["warnings"] = list(dict.fromkeys(warnings))
        item["row_number"] = number
        result.append(item)
    if not result:
        raise ValueError("映射表没有数据行")
    return result
