#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MoGrid LabSheet MVP — 实验室/工程 CSV 清洗工具（零依赖，纯标准库）

功能：
  1. 自动识别表头行（跳过标题行/空行/注释行，定位真正的列名行）
  2. 删除空行、全空列
  3. 整行去重（保留首次出现）
  4. 数值列异常值标记（IQR 法：Q1-1.5*IQR ~ Q3+1.5*IQR 之外标记，不删数据）
  5. 单位列检测（列名含单位如 temp_C / 压力(MPa)，或独立单位列识别）
  6. 输出：清洗后 CSV（异常值单元格加 * 后缀标记）+ 清洗日志 JSON

用法：
  python3 labsheet.py 输入.csv [-o 输出.csv] [--log 日志.json] [--no-mark]
  python3 labsheet.py examples/lab.csv
默认输出：<输入名>.clean.csv 和 <输入名>.clean.log.json（同目录）
"""
import argparse
import csv
import json
import re
import sys
from pathlib import Path

# ---------- 基础工具 ----------

def read_rows(path):
    """读 CSV，自动尝试 utf-8-sig / gbk 编码。返回 (rows, encoding)。"""
    raw = Path(path).read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("utf-8", errors="replace")
        enc = "utf-8(replace)"
    # 统一换行，逐行 csv 解析（支持引号内逗号）
    import io
    reader = csv.reader(io.StringIO(text))
    return [row for row in reader], enc


def is_empty_row(row):
    return all((c or "").strip() == "" for c in row)


def try_number(s):
    """尝试把单元格解析为 float，失败返回 None。处理千分位逗号、百分号。"""
    if s is None:
        return None
    t = str(s).strip().replace(",", "").replace("，", "")
    if t == "" or t in ("-", "--", "N/A", "n/a", "NaN", "nan", "null"):
        return None
    if t.endswith("%"):
        t = t[:-1]
    try:
        return float(t)
    except ValueError:
        return None


# ---------- 表头识别 ----------

def score_header_row(row, following_rows):
    """给候选表头行打分：非空单元格越多、含文字越多、下方数据行列数越对齐，分越高。"""
    cells = [c.strip() for c in row]
    nonempty = [c for c in cells if c]
    if len(nonempty) < 2:
        return -1
    # 表头应以文字为主：纯数字单元格多半不是表头
    text_cells = [c for c in nonempty if try_number(c) is None]
    if len(text_cells) < max(2, len(nonempty) // 2):
        return -1
    # 唯一性：表头列名应互不相同
    uniq = len(set(nonempty))
    score = len(nonempty) * 2 + uniq
    # 与下方数据行的列数对齐程度
    width = len(row)
    aligned = sum(1 for r in following_rows[:10] if len(r) == width and not is_empty_row(r))
    score += aligned * 3
    # 下方行里出现数值，说明这行之上是表头
    numeric_below = 0
    for r in following_rows[:10]:
        numeric_below += sum(1 for c in r if try_number(c) is not None)
    score += min(numeric_below, 10)
    return score


def find_header(rows):
    """在前 15 行里找最像表头的一行。返回 (header_index, skipped_info)。"""
    best_idx, best_score = None, -1
    limit = min(15, len(rows))
    for i in range(limit):
        row = rows[i]
        if is_empty_row(row):
            continue
        first = row[0].strip() if row else ""
        if first.startswith("#") or first.startswith("//"):
            continue
        s = score_header_row(row, rows[i + 1:])
        if s > best_score:
            best_idx, best_score = i, s
    if best_idx is None:
        # 兜底：第一行非空行
        for i, row in enumerate(rows):
            if not is_empty_row(row):
                return i, {"method": "fallback-first-nonempty"}
        return 0, {"method": "empty-file"}
    skipped = []
    for i in range(best_idx):
        r = rows[i]
        if is_empty_row(r):
            skipped.append({"line": i + 1, "reason": "空行"})
        elif r and r[0].strip().startswith(("#", "//")):
            skipped.append({"line": i + 1, "reason": "注释行", "content": ",".join(r)[:80]})
        else:
            skipped.append({"line": i + 1, "reason": "标题/元信息行", "content": ",".join(r)[:80]})
    return best_idx, {"method": "scored", "score": best_score, "skipped_before_header": skipped}


# ---------- 单位列检测 ----------

# 常见单位词表（中英文）
UNITS = [
    "mm", "cm", "m", "km", "μm", "um", "nm", "inch", "in",
    "kg", "g", "mg", "t", "lb",
    "s", "ms", "min", "h",
    "°c", "℃", "°f", "k",
    "pa", "kpa", "mpa", "gpa", "bar", "psi",
    "n", "kn", "nm", "n·m", "n.m",
    "v", "mv", "kv", "a", "ma", "w", "kw", "mw",
    "hz", "khz", "mhz", "rpm", "r/min",
    "l", "ml", "m³", "m3", "cm³",
    "mol/l", "mg/l", "ppm", "%", "‰",
    "平方米", "毫米", "厘米", "米", "千克", "克", "秒", "分钟",
    "摄氏度", "帕", "千帕", "兆帕", "牛", "伏", "安", "瓦", "赫兹", "转/分",
]
UNIT_SET = set(u.lower() for u in UNITS)


def detect_units(header, data_rows):
    """检测：①列名内嵌单位（temp_C、压力(MPa)、length[mm]）；②独立单位列（列名含 unit/单位，或整列值都是单位词）。"""
    results = []
    ncols = len(header)
    for j, name in enumerate(header):
        raw = name.strip()
        low = raw.lower()
        # ① 列名内嵌单位：括号/方括号内，或下划线/空格后缀
        unit_found = None
        m = re.search(r"[（(\[]\s*([^）)\]]{1,12})\s*[）)\]]\s*$", raw)
        if m and m.group(1).strip().lower() in UNIT_SET:
            unit_found = m.group(1).strip()
        if not unit_found:
            m2 = re.search(r"[_\s]([A-Za-z°%·/]{1,8})$", raw)
            if m2 and m2.group(1).strip().lower() in UNIT_SET:
                unit_found = m2.group(1).strip()
            elif low.endswith("_c") or low.endswith("℃"):
                unit_found = "°C"
        # ② 独立单位列
        col_values = [r[j].strip() for r in data_rows if j < len(r) and r[j].strip()]
        is_unit_col = False
        if re.search(r"unit|单位", low):
            is_unit_col = True
        elif col_values:
            hit = sum(1 for v in col_values if v.lower() in UNIT_SET)
            if hit / len(col_values) >= 0.8:
                is_unit_col = True
        if unit_found or is_unit_col:
            results.append({
                "column": raw,
                "index": j,
                "embedded_unit": unit_found,
                "is_unit_column": is_unit_col,
                "sample_values": col_values[:3] if is_unit_col else None,
            })
    return results


# ---------- 异常值（IQR） ----------

def quantile(sorted_vals, q):
    if not sorted_vals:
        return None
    pos = (len(sorted_vals) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac


def detect_outliers(header, data_rows):
    """对数值占比>=60% 的列做 IQR 异常检测。返回 {列下标: {统计..., outliers:[{row, value}]}}，row 为数据行序号(0起)。"""
    report = {}
    ncols = len(header)
    for j in range(ncols):
        pairs = []  # (row_idx, value)
        nonempty = 0
        for i, r in enumerate(data_rows):
            if j >= len(r):
                continue
            cell = r[j].strip()
            if cell == "":
                continue
            nonempty += 1
            v = try_number(cell)
            if v is not None:
                pairs.append((i, v))
        if nonempty == 0 or len(pairs) < 4:
            continue
        if len(pairs) / nonempty < 0.6:
            continue  # 不是数值列
        vals = sorted(v for _, v in pairs)
        q1, q3 = quantile(vals, 0.25), quantile(vals, 0.75)
        iqr = q3 - q1
        if iqr == 0:
            continue
        lo, hi = q1 - 1.5 * iqr, q3 + 1.5 * iqr
        outliers = [{"row": i, "value": v} for i, v in pairs if v < lo or v > hi]
        report[j] = {
            "column": header[j].strip(),
            "numeric_count": len(pairs),
            "nonempty_count": nonempty,
            "q1": round(q1, 6), "q3": round(q3, 6), "iqr": round(iqr, 6),
            "lower_fence": round(lo, 6), "upper_fence": round(hi, 6),
            "outliers": outliers,
        }
    return report


# ---------- 主清洗流程 ----------

def clean(input_path, output_path=None, log_path=None, mark=True):
    rows, encoding = read_rows(input_path)
    total_input_rows = len(rows)

    header_idx, header_info = find_header(rows)
    header = [c.strip() for c in rows[header_idx]]
    # 表头空名补位、重名加后缀
    seen = {}
    fixed_header = []
    for j, name in enumerate(header):
        name = name or f"col_{j+1}"
        if name in seen:
            seen[name] += 1
            name = f"{name}_{seen[name]}"
        else:
            seen[name] = 1
        fixed_header.append(name)
    header = fixed_header
    ncols = len(header)

    # 数据行：对齐列数（短补空、长截断并记录）
    data = []
    truncated = 0
    for r in rows[header_idx + 1:]:
        if len(r) > ncols:
            truncated += 1
            r = r[:ncols]
        elif len(r) < ncols:
            r = r + [""] * (ncols - len(r))
        data.append([c.strip() for c in r])

    # 删空行
    before = len(data)
    data = [r for r in data if not is_empty_row(r)]
    empty_removed = before - len(data)

    # 删全空列
    empty_cols = [j for j in range(ncols) if all(r[j] == "" for r in data)]
    if empty_cols and len(empty_cols) < ncols:
        keep = [j for j in range(ncols) if j not in empty_cols]
        header = [header[j] for j in keep]
        data = [[r[j] for j in keep] for r in data]
        ncols = len(header)
    else:
        empty_cols = []

    # 去重（整行）
    seen_rows = set()
    deduped = []
    dup_removed = 0
    for r in data:
        key = tuple(r)
        if key in seen_rows:
            dup_removed += 1
            continue
        seen_rows.add(key)
        deduped.append(r)
    data = deduped

    # 单位检测 + 异常值标记
    units = detect_units(header, data)
    outliers = detect_outliers(header, data)
    outlier_cells = {(o["row"], j) for j, rep in outliers.items() for o in rep["outliers"]}

    # 输出 CSV
    if output_path is None:
        p = Path(input_path)
        output_path = str(p.with_suffix("")) + ".clean.csv"
    out_rows = []
    for i, r in enumerate(data):
        out = []
        for j, cell in enumerate(r):
            if mark and (i, j) in outlier_cells:
                out.append(cell + "*")
            else:
                out.append(cell)
        out_rows.append(out)
    with open(output_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(out_rows)

    # 清洗日志
    log = {
        "tool": "MoGrid LabSheet MVP",
        "input": str(input_path),
        "output": str(output_path),
        "encoding_detected": encoding,
        "input_total_rows": total_input_rows,
        "header_line": header_idx + 1,
        "header": header,
        "header_detection": header_info,
        "rows_after_header": before,
        "empty_rows_removed": empty_removed,
        "empty_columns_removed": len(empty_cols),
        "duplicate_rows_removed": dup_removed,
        "rows_truncated_to_header_width": truncated,
        "output_rows": len(data),
        "output_columns": ncols,
        "unit_detection": units,
        "numeric_columns_iqr": [outliers[j] for j in sorted(outliers)],
        "outlier_cells_marked": len(outlier_cells) if mark else 0,
        "mark_note": "异常值单元格在输出 CSV 中加 * 后缀标记，原始数值不删改" if mark else "未标记（--no-mark）",
    }
    if log_path is None:
        log_path = str(Path(output_path).with_suffix("")) + ".log.json"
    with open(log_path, "w", encoding="utf-8") as f:
        json.dump(log, f, ensure_ascii=False, indent=2)

    return log, output_path, log_path


def main(argv=None):
    ap = argparse.ArgumentParser(description="MoGrid LabSheet — CSV 清洗（表头识别/去空行/去重/IQR异常标记/单位检测）")
    ap.add_argument("input", help="输入 CSV 路径")
    ap.add_argument("-o", "--output", help="输出 CSV 路径（默认 <输入名>.clean.csv）")
    ap.add_argument("--log", help="清洗日志 JSON 路径（默认 <输出名>.log.json）")
    ap.add_argument("--no-mark", action="store_true", help="不在输出 CSV 中给异常值加 * 标记（日志仍记录）")
    args = ap.parse_args(argv)

    if not Path(args.input).exists():
        print(f"错误：文件不存在 {args.input}", file=sys.stderr)
        return 1
    log, out_path, log_path = clean(args.input, args.output, args.log, mark=not args.no_mark)

    print(f"【LabSheet 清洗完成】{args.input}（编码 {log['encoding_detected']}）")
    print(f"  表头：第 {log['header_line']} 行 -> {log['header']}")
    skipped = log["header_detection"].get("skipped_before_header", [])
    if skipped:
        print(f"  跳过表头前 {len(skipped)} 行：" + "；".join(f"L{s['line']} {s['reason']}" for s in skipped))
    print(f"  数据行：{log['rows_after_header']} -> 输出 {log['output_rows']}"
          f"（删空行 {log['empty_rows_removed']}，去重 {log['duplicate_rows_removed']}，"
          f"删全空列 {log['empty_columns_removed']}）")
    if log["unit_detection"]:
        for u in log["unit_detection"]:
            desc = []
            if u["embedded_unit"]:
                desc.append(f"列名内嵌单位 {u['embedded_unit']}")
            if u["is_unit_column"]:
                desc.append("独立单位列")
            print(f"  单位检测：列「{u['column']}」{'，'.join(desc)}")
    total_out = sum(len(c["outliers"]) for c in log["numeric_columns_iqr"])
    print(f"  数值列 {len(log['numeric_columns_iqr'])} 个，IQR 异常值 {total_out} 个"
          + (f"，已在输出中加 * 标记" if log["outlier_cells_marked"] else ""))
    for c in log["numeric_columns_iqr"]:
        if c["outliers"]:
            vals = ", ".join(str(o["value"]) for o in c["outliers"])
            print(f"    列「{c['column']}」正常范围 [{c['lower_fence']}, {c['upper_fence']}]，异常：{vals}")
    print(f"  输出：{out_path}")
    print(f"  日志：{log_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
