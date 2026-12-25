"""Parse explicit Allegro 17.4 SKILL exports for standalone .pad padstacks and .dra footprints."""

import csv
import re
from pathlib import Path


_CANONICAL_LAYER_ORDER = [
    "BEGIN_LAYER",
    "DEFAULT_INTERNAL",
    "END_LAYER",
    "SOLDERMASK_TOP",
    "SOLDERMASK_BOTTOM",
    "PASTEMASK_TOP",
    "PASTEMASK_BOTTOM",
    "FILMMASK_TOP",
    "FILMMASK_BOTTOM",
]

_LAYER_MAP = {
    "ETCH/TOP": "BEGIN_LAYER",
    "DEFAULT_INTERNAL": "DEFAULT_INTERNAL",
    "ETCH/BOTTOM": "END_LAYER",
    "PIN/SOLDERMASK_TOP": "SOLDERMASK_TOP",
    "PIN/SOLDERMASK_BOTTOM": "SOLDERMASK_BOTTOM",
    "PIN/PASTEMASK_TOP": "PASTEMASK_TOP",
    "PIN/PASTEMASK_BOTTOM": "PASTEMASK_BOTTOM",
    "PIN/FILMMASKTOP": "FILMMASK_TOP",
    "PIN/FILMMASKBOTTOM": "FILMMASK_BOTTOM",
}


def _to_bool(val):
    if val == "t":
        return True
    if val in ("", "nil"):
        return False
    return None


def _to_num(val, ndigits=4):
    if val in ("", "nil"):
        return None
    try:
        n = float(val)
        return round(n, ndigits)
    except ValueError:
        return val


def _to_int(val):
    if val in ("", "nil"):
        return None
    try:
        return int(float(val))
    except ValueError:
        return None


def _to_bbox(raw):
    if not raw:
        return None
    parts = raw.split(",")
    if len(parts) != 4:
        return None
    try:
        x1, y1, x2, y2 = (round(float(p), 4) for p in parts)
        return [[x1, y1], [x2, y2]]
    except ValueError:
        return None


def _union_bbox(boxes):
    valid = [b for b in boxes if b]
    if not valid:
        return None
    min_x = round(min(b[0][0] for b in valid), 4)
    min_y = round(min(b[0][1] for b in valid), 4)
    max_x = round(max(b[1][0] for b in valid), 4)
    max_y = round(max(b[1][1] for b in valid), 4)
    return {
        "min_x": min_x, "min_y": min_y, "max_x": max_x, "max_y": max_y,
        "width_mm": round(max_x - min_x, 4),
        "height_mm": round(max_y - min_y, 4),
    }


def _pin_sort_key(pin):
    num = str(pin.get("number") or "")
    m = re.fullmatch(r"(\d+)", num)
    if m:
        return (0, int(m.group(1)), num)
    return (1, 0, num)


def parse_lib_export_tsv(text):
    """Parse lib_export.il TSV output into structured padstack and footprint dicts."""
    padstacks = {}
    footprints = {}
    errors = {}

    def ensure_pad(rel):
        if rel not in padstacks:
            padstacks[rel] = {
                "source": "Allegro 17.4 SKILL (axlLoadPadstack / axlDBGetPad)",
                "units": "mm",
                "metadata": {},
                "drill": {},
                "layers": {
                    layer: {
                        "regular": {"defined": False},
                        "thermal": {"defined": False},
                        "anti": {"defined": False},
                        **({"keepout": {"defined": False}} if layer == "DEFAULT_INTERNAL" else {}),
                    }
                    for layer in _CANONICAL_LAYER_ORDER
                },
                "extra_layers": {},
            }
        return padstacks[rel]

    def ensure_fp(rel):
        if rel not in footprints:
            footprints[rel] = {
                "source": "Allegro 17.4 SKILL (axlOpenDesign)",
                "name": Path(rel).stem,
                "design_type": None,
                "units": None,
                "accuracy": None,
                "drawing_bbox_mm": None,
                "properties": {},
                "pins": [],
                "padstacks_used": [],
                "_objs": [],
                "_layer_props": {},
                "texts": [],
            }
        return footprints[rel]

    for raw_line in text.splitlines():
        if not raw_line or raw_line == "done":
            continue
        p = raw_line.split("\t")
        tag = p[0]

        if tag == "pad_missing" and len(p) >= 3:
            errors[p[1]] = f"Allegro axlLoadPadstack 未找到焊盘：{p[2]}"
        elif tag == "pad_meta" and len(p) >= 15:
            ps = ensure_pad(p[1])
            ps["metadata"] = {
                "name": p[2] or None,
                "usage": p[3] or None,
                "type": p[4] or None,
                "is_through": _to_bool(p[5]),
                "plating": p[6] or None,
                "suppress_unconnected": _to_bool(p[7]),
                "uvia": _to_bool(p[8]),
                "keepout": _to_bool(p[9]),
                "plural_via": _to_bool(p[10]),
                "span_lock_count": _to_int(p[11]),
                "start_layer": p[12] or None,
                "end_layer": p[13] or None,
                "bbox_mm": _to_bbox(p[14]),
            }
        elif tag == "pad_drill" and len(p) >= 24:
            ps = ensure_pad(p[1])
            ox, oy = _to_num(p[6]), _to_num(p[7])
            txp, txn = _to_num(p[8]), _to_num(p[9])
            typ, tyn = _to_num(p[10]), _to_num(p[11])
            ps["drill"] = {
                "hole_type": p[2] or None,
                "diameter_mm": _to_num(p[3]),
                "slot_width_mm": _to_num(p[4]),
                "slot_height_mm": _to_num(p[5]),
                "offset_mm": [ox, oy] if ox is not None and oy is not None else None,
                "tolerance_x_mm": [txp, txn] if txp is not None and txn is not None else None,
                "tolerance_y_mm": [typ, tyn] if typ is not None and tyn is not None else None,
                "non_standard": _to_bool(p[12]),
                "tool_size": p[13] or None,
                "figure_name": None if p[14] in ("", "NULL") else p[14],
                "figure_width_mm": _to_num(p[15]),
                "figure_height_mm": _to_num(p[16]),
                "drill_char": p[17] or None,
                "counter_type": p[18] or None,
                "counter_angle": _to_num(p[19]),
                "counter_depth_mm": _to_num(p[20]),
                "counter_diameter_mm": _to_num(p[21]),
                "backdrill_diameter_mm": _to_num(p[22]),
                "multi_drill_data": p[23] or None,
            }
        elif tag == "pad_layer" and len(p) >= 9:
            ps = ensure_pad(p[1])
            raw_layer, ptype, fig = p[2], p[3].lower(), p[4]
            bb = _to_bbox(p[5])
            ox, oy = _to_num(p[6]), _to_num(p[7])
            flash = p[8] or None
            if fig in ("", "NULL") or bb is None:
                entry = {"defined": False}
            else:
                w = round(bb[1][0] - bb[0][0], 4)
                h = round(bb[1][1] - bb[0][1], 4)
                entry = {
                    "defined": True,
                    "figure": fig,
                    "width_mm": w,
                    "height_mm": h,
                    "offset_mm": [ox if ox is not None else 0.0, oy if oy is not None else 0.0],
                    "bbox_mm": bb,
                    "flash": flash,
                }
            canon = _LAYER_MAP.get(raw_layer)
            if canon:
                ps["layers"].setdefault(canon, {})[ptype] = entry
            else:
                ps["extra_layers"].setdefault(raw_layer, {})[ptype] = entry
        elif tag == "dra_error" and len(p) >= 3:
            errors[p[1]] = p[2]
        elif tag == "dra_meta" and len(p) >= 7:
            fp = ensure_fp(p[1])
            fp["name"] = p[2] or fp["name"]
            fp["design_type"] = p[3] or None
            fp["units"] = p[4] or None
            fp["accuracy"] = _to_int(p[5])
            fp["drawing_bbox_mm"] = _to_bbox(p[6])
        elif tag == "dra_prop" and len(p) >= 4:
            fp = ensure_fp(p[1])
            fp["properties"][p[2]] = _to_num(p[3]) if p[2] not in ("VERSION_ID",) else p[3]
        elif tag == "dra_pin" and len(p) >= 12:
            fp = ensure_fp(p[1])
            fp["pins"].append({
                "number": p[2] or "",
                "name": p[3] or "",
                "padstack": p[4] or "",
                "x_mm": _to_num(p[5]),
                "y_mm": _to_num(p[6]),
                "rotation_deg": _to_num(p[7]),
                "is_through": _to_bool(p[8]),
                "start_layer": p[9] or None,
                "end_layer": p[10] or None,
                "bbox_mm": _to_bbox(p[11]),
            })
        elif tag == "dra_padstack" and len(p) >= 11:
            fp = ensure_fp(p[1])
            fp["padstacks_used"].append({
                "name": p[2] or "",
                "usage": p[3] or None,
                "type": p[4] or None,
                "hole_type": p[5] or None,
                "drill_diameter_mm": _to_num(p[6]),
                "plating": p[7] or None,
                "is_through": _to_bool(p[8]),
                "start_layer": p[9] or None,
                "end_layer": p[10] or None,
            })
        elif tag == "dra_obj" and len(p) >= 9:
            fp = ensure_fp(p[1])
            obj_type, layer, bb = p[2], p[3], _to_bbox(p[4])
            fp["_objs"].append({"type": obj_type, "layer": layer, "bbox_mm": bb})
            if obj_type == "text":
                fp["texts"].append({
                    "layer": layer,
                    "text": p[5],
                    "x_mm": _to_num(p[6]),
                    "y_mm": _to_num(p[7]),
                    "rotation_deg": _to_num(p[8]),
                    "bbox_mm": bb,
                })
        elif tag == "dra_obj_prop" and len(p) >= 5:
            fp = ensure_fp(p[1])
            fp["_layer_props"].setdefault(p[2], {})[p[3]] = _to_num(p[4])

    # Finalize footprints
    final_fps = {}
    for rel, fp in footprints.items():
        fp["pins"].sort(key=_pin_sort_key)
        fp["pin_count"] = len(fp["pins"])
        fp["padstacks_used"].sort(key=lambda x: x["name"])
        objs = fp.pop("_objs")
        layer_props = fp.pop("_layer_props")

        layers = {}
        for o in objs:
            lname = o["layer"]
            lrec = layers.setdefault(lname, {"object_count": 0, "types": {}, "_boxes": [], "properties": {}})
            lrec["object_count"] += 1
            lrec["types"][o["type"]] = lrec["types"].get(o["type"], 0) + 1
            if o["bbox_mm"]:
                lrec["_boxes"].append(o["bbox_mm"])
        for lname, lrec in layers.items():
            boxes = lrec.pop("_boxes")
            lrec["overall_bbox_mm"] = _union_bbox(boxes)
            if lname in layer_props:
                lrec["properties"] = layer_props[lname]
        fp["layers"] = dict(sorted(layers.items()))

        pb_top = fp["layers"].get("PACKAGE GEOMETRY/PLACE_BOUND_TOP", {})
        pb_bot = fp["layers"].get("PACKAGE GEOMETRY/PLACE_BOUND_BOTTOM", {})
        pb_props = pb_top.get("properties", {}) or pb_bot.get("properties", {})
        fp["bounds_summary"] = {
            "pins_span_mm": _union_bbox([pin["bbox_mm"] for pin in fp["pins"]]),
            "place_bound_top_mm": pb_top.get("overall_bbox_mm"),
            "place_bound_bottom_mm": pb_bot.get("overall_bbox_mm"),
            "assembly_top_mm": fp["layers"].get("PACKAGE GEOMETRY/ASSEMBLY_TOP", {}).get("overall_bbox_mm"),
            "silkscreen_top_mm": fp["layers"].get("PACKAGE GEOMETRY/SILKSCREEN_TOP", {}).get("overall_bbox_mm"),
            "pastemask_top_shapes_count": fp["layers"].get("PACKAGE GEOMETRY/PASTEMASK_TOP", {}).get("types", {}).get("shape", 0),
            "package_height_max": pb_props.get("PACKAGE_HEIGHT_MAX"),
            "package_height_min": pb_props.get("PACKAGE_HEIGHT_MIN"),
        }
        final_fps[rel] = fp

    return {"padstacks": padstacks, "footprints": final_fps, "errors": errors}


def _fmt_pad_cell(cell):
    if not cell or not cell.get("defined"):
        return "未定义 (NULL)"
    off = cell.get("offset_mm") or [0.0, 0.0]
    parts = [f"{cell.get('figure')} {cell.get('width_mm')}×{cell.get('height_mm')} mm", f"offset=({off[0]}, {off[1]})"]
    if cell.get("flash"):
        parts.append(f"flash={cell['flash']}")
    return " / ".join(parts)


def render_padstack_markdown(pxml_data, explicit):
    lines = ["# 焊盘参数", ""]
    if explicit:
        meta = explicit.get("metadata", {})
        drill = explicit.get("drill", {})
        lines += [
            "## Allegro SKILL 显式属性（明确区分 `0` 与 `未定义 (NULL)`）",
            "",
            f"- 名称：`{meta.get('name')}`，用途：`{meta.get('usage')}`，类型：`{meta.get('type')}`，通孔：`{meta.get('is_through')}`，镀铜：`{meta.get('plating')}`",
            f"- 阻焊/未连接抑制：`suppress_unconnected={meta.get('suppress_unconnected')}`，跨层：`{meta.get('start_layer')}` → `{meta.get('end_layer')}`",
            f"- 钻孔：类型 `{drill.get('hole_type')}`，孔径 `{drill.get('diameter_mm')} mm`，槽孔 `{drill.get('slot_width_mm')}×{drill.get('slot_height_mm')} mm`，偏移 `{drill.get('offset_mm')}`，公差 X `{drill.get('tolerance_x_mm')}` / Y `{drill.get('tolerance_y_mm')}`，钻孔符号 `{drill.get('figure_name')}`",
            "",
            "| 层 | 正焊盘 (REGULAR) | 热焊盘 (THERMAL) | 反焊盘 (ANTI) |",
            "|---|---|---|---|",
        ]
        for layer, ldata in explicit.get("layers", {}).items():
            lines.append(
                f"| `{layer}` | {_fmt_pad_cell(ldata.get('regular'))} "
                f"| {_fmt_pad_cell(ldata.get('thermal'))} "
                f"| {_fmt_pad_cell(ldata.get('anti'))} |"
            )
        ko = explicit.get("layers", {}).get("DEFAULT_INTERNAL", {}).get("keepout")
        if ko is not None:
            lines.append("")
            lines.append(f"- `DEFAULT_INTERNAL` Keepout：{_fmt_pad_cell(ko)}")
        lines.append("")

    lines += [
        "## PXML 原始节点映射",
        "",
        "原始值来自 `raw.pxml`；PXML 中省略的字段请以上方 Allegro SKILL 显式属性表为准。",
        "",
        "| XML 路径 | 原始值 |",
        "|---|---|",
    ]

    def walk(x, path):
        if isinstance(x, dict):
            for k, v in x.items():
                walk(v, path + "/" + k)
        elif isinstance(x, list):
            for i, v in enumerate(x, 1):
                walk(v, path + "[" + str(i) + "]")
        else:
            lines.append("| " + path.replace("|", "\\|") + " | " + str(x).replace("|", "\\|").replace("\n", " ") + " |")

    walk(pxml_data, "padstack")
    return "\n".join(lines) + "\n"


def _fmt_bounds(b):
    if not b:
        return "—"
    return f"({b['min_x']}, {b['min_y']}) → ({b['max_x']}, {b['max_y']}) [{b['width_mm']}×{b['height_mm']} mm]"


def render_footprint_markdown(fp):
    bs = fp.get("bounds_summary", {})
    lines = [
        f"# 封装 {fp['name']}",
        "",
        f"- 类型：`{fp.get('design_type')}`，单位：`{fp.get('units')}`（精度 {fp.get('accuracy')}）",
        f"- 引脚数：{fp.get('pin_count')}，引用焊盘：{len(fp.get('padstacks_used', []))} 种",
        f"- 引脚外接框：{_fmt_bounds(bs.get('pins_span_mm'))}",
        f"- `PLACE_BOUND_TOP`：{_fmt_bounds(bs.get('place_bound_top_mm'))}",
        f"- `ASSEMBLY_TOP`：{_fmt_bounds(bs.get('assembly_top_mm'))}",
        f"- `SILKSCREEN_TOP`：{_fmt_bounds(bs.get('silkscreen_top_mm'))}",
    ]
    if bs.get("pastemask_top_shapes_count"):
        lines.append(f"- 封装自定义 `PACKAGE GEOMETRY/PASTEMASK_TOP` 钢网形状：{bs['pastemask_top_shapes_count']} 个")
    if bs.get("package_height_max") is not None or bs.get("package_height_min") is not None:
        lines.append(f"- 器件高度约束：min=`{bs.get('package_height_min')}`，max=`{bs.get('package_height_max')}`")

    lines += ["", "## 引用焊盘", "", "| 焊盘名 | 用途 | 类型 | 孔型 | 孔径 (mm) | 通孔 |", "|---|---|---|---|---|---|"]
    for ps in fp.get("padstacks_used", []):
        lines.append(
            f"| `{ps['name']}` | {ps.get('usage') or ''} | {ps.get('type') or ''} "
            f"| {ps.get('hole_type') or ''} | {ps.get('drill_diameter_mm')} | {ps.get('is_through')} |"
        )

    lines += ["", "## 引脚表", "", "| 引脚 | 焊盘 | X (mm) | Y (mm) | 角度 (°) | 通孔 | 起止层 |", "|---|---|---|---|---|---|---|"]
    for pin in fp.get("pins", []):
        lines.append(
            f"| `{pin.get('number')}` | `{pin.get('padstack')}` | {pin.get('x_mm')} | {pin.get('y_mm')} "
            f"| {pin.get('rotation_deg')} | {pin.get('is_through')} | {pin.get('start_layer') or ''} → {pin.get('end_layer') or ''} |"
        )

    lines += ["", "## 图层几何统计", "", "| 图层 | 对象数 | 类型分布 | 外接框 (mm) |", "|---|---|---|---|"]
    for lname, lrec in fp.get("layers", {}).items():
        types_str = ", ".join(f"{k}:{v}" for k, v in sorted(lrec.get("types", {}).items()))
        lines.append(f"| `{lname}` | {lrec['object_count']} | {types_str} | {_fmt_bounds(lrec.get('overall_bbox_mm'))} |")

    return "\n".join(lines) + "\n"


def write_footprint_outputs(out_dir, fp, write_json):
    out_dir.mkdir(parents=True, exist_ok=True)
    write_json(out_dir / "footprint.json", fp)
    with (out_dir / "pins.csv").open("w", encoding="utf-8-sig", newline="") as f:
        fields = ["number", "name", "padstack", "x_mm", "y_mm", "rotation_deg", "is_through", "start_layer", "end_layer"]
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(fp.get("pins", []))
    (out_dir / "summary.md").write_text(render_footprint_markdown(fp), encoding="utf-8")
