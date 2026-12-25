# Cadence AI Bridge

面向 **Cadence SPB 17.4** 的无感自动导出与同步工具：在隔离工作副本中将 OrCAD Capture 原理图、Allegro PCB（含 Constraint Manager 约束与实际布线度量）以及 LIB 焊盘/封装库导出为 AI 可直接解析的结构化快照，并可选通过 FreeFileSync 两阶段发布到云端。

## 架构 / Architecture

```text
Cadence 源工程保存（只读，不修改源文件）
  ├── RealTimeSync (空闲延时触发)
  └── Windows 计划任务 (定时补查)
          │
          ▼
    export.py (--config config.json)
      ├─ 互斥锁 + 稳定性检查 + SHA-256 增量去重 / 异常退避
      ├─ 复制到 _Automation/staging/ 隔离工作区
      ├─ LIB   : Allegro SKILL 批处理 + padstack_editor -xo
      ├─ SCH   : 隐藏独立 Capture (PDF / DRC) + pstswp.exe (网表)
      └─ PCB   : ipc2581_out.exe + 隐藏独立 Allegro (Constraint Manager / 布线度量 / pdf_out)
          │
          ▼
    原子发布本地快照 (<sync_root>/<project>/snapshots/<version>/)
          │
          ▼
    FreeFileSync 两阶段单向同步（先传快照，再更新 latest.json）
```

## 导出内容

- **SCH 原理图**：矢量 `schematic.pdf`、`schematic-pages.tsv`、`schematic.drc`、`drc-rules.json`、原始 PST 网表（`pst*.dat`）、`connectivity.json`、`schematic-components.csv`、`schematic-connections.csv`。
- **PCB 整板**：`ipc2581.xml`、`board.json`、器件/叠层/网络引脚/钻孔/未布通/布线范围 CSV、顶视布局与逐层铜箔矢量 PDF。
- **Constraint Manager & 布线度量**：`board-constraints.json` / `.tsv`、`board-csets-physical.csv`、`board-csets-spacing.csv`、`board-diffpairs.csv`（含成员线长、偏斜、实际线宽与过孔数）、`board-net-constraints.csv`（含 CSet 继承来源）。
- **LIB 焊盘与封装**：
  - `.pad`：`raw.pxml`、`parameters.json`（含 Allegro SKILL `explicit_fields`，明确区分 `0` 与 `未定义 (NULL)`）、`summary.md`。
  - `.dra`：`footprint.json`、`pins.csv`、`summary.md`。

## 隔离与安全设计

- 对源工程**严格只读**，所有 Cadence 工具仅在隔离工作副本上执行。
- 后台 Allegro / Capture / CLI 进程均使用独立的临时 `HOME`、`TEMP`、`TMP`、`CDS_SITE`、`ALLEGRO_SITE`，关闭 ITC 与 MRU 记录，不污染用户全局 `allegro.mru` 和 `Capture.ini`。
- 后台进程隐藏运行并校验自身 PID 与活动路径；若出现未知模态弹窗会自动仅中止该子进程 PID（Capture DRC 自动响应已知非致命弹窗 `ORCAP-15030` / `ORCAP-1805`）。
- 支持多工程通过共享 `freefilesync.lock` 串行执行云端同步，避免并发冲突。

## 文件说明

| 文件 | 说明 |
|---|---|
| `export.py` | 主入口：互斥锁、增量扫描、稳定性校验、退避、批处理调度、快照发布与两阶段同步 |
| `review.py` | SCH（PDF/DRC/网表）与 PCB（IPC-2581/Constraint Manager/布线度量/PDF）导出与解析 |
| `allegro_job.py` | 隔离环境构建，隐藏 Allegro `-nograph` 作业（板级与 LIB 批处理）及进程/窗口监控 |
| `capture_job.py` | 隐藏独立 OrCAD Capture 会话调度与弹窗保护 |
| `lib_parser.py` | `.pad` 显式属性与 `.dra` 封装 TSV 解析、JSON/CSV/Markdown 生成 |
| `pcb_review.il` | Allegro SKILL：隔离门禁、DRC 重算、出图胶片、Constraint Manager 与走线几何导出 |
| `lib_export.il` | Allegro SKILL：单会话批量读取 `.pad` 显式属性与 `.dra` 封装 |
| `capture_bootstrap.tcl` / `capture_review.tcl` / `capture_drc.tcl` / `capture_manual.tcl` | Capture Tcl 自动加载、矢量 PDF 导出、整份设计 DRC 回放与手动兜底入口 |
| `config.example.json` | 脱敏配置模板 |

## 快速开始 / Usage

1. 复制 `config.example.json` 为 `config.json`，填入本机路径：
   - `project` / `sync_root` / `automation_dir` / `source_lib`
   - `cadence_exe` / `freefilesync_exe` / `snapshot_batch` / `latest_batch`
   - `review.capture.profile_ini` / `review.ghostscript` / `review.SCH` / `review.PCB`
   - 仅本地导出可将 `sync_enabled` 设为 `false`。
2. 依赖环境：Windows、Cadence SPB 17.4、Python 3.x（`pymupdf`）、便携 Ghostscript（用于 Capture PDF），可选 FreeFileSync / RealTimeSync。
3. 手动执行增量导出：
   ```powershell
   python export.py --config path\to\config.json
   ```
   强制全量重导可追加 `--force`；仅同步交接文档可追加 `--sync-handoff`。
4. 自动触发：在 FreeFileSync 配置单向 `.ffs_batch` 同步任务，并在 `RealTimeSync`（`.ffs_real`）与 Windows 任务计划程序中指向 `pythonw.exe export.py --config path\to\config.json`。
   - 注：若本仓库直接置于 `<sync_root>\_Automation\scripts\` 下，且未在配置中指定 `sync_root` / `automation_dir`，脚本会自动向上推导目录结构。
