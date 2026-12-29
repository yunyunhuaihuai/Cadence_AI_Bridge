# Cadence AI Bridge · v3.2

在 Windows 上从 Cadence SPB 17.4 工程生成可供 AI 审查的原理图、PCB 和元件库资料。源文件只读，Cadence 工具在隔离副本上运行。

## 保存与发布

1. RealTimeSync 监听源工程，空闲约 1 秒后启动 `sync_dialog.py`。只有设计输入变化才在主屏中央询问。
2. 选择「立即上传」后检查文件稳定性，再按最新保存内容增量导出。选择「暂不上传」、关闭确认框或按 Esc 会跳过本次处理，相同输入不会重复询问。
3. 窗口显示解析阶段、耗时和镜像文件处理数。处理期间关窗仅隐藏窗口。成功后约 2 秒自动关闭，异常信息保留约 8 秒。
4. 本地快照保存在 `<sync_root>/<project>/snapshots/<version>/`，常规保留两版。只把新增或变化的输出写入 `<publish_dir>/<project>/current/`，最后写入 `manifest.json`。

**进度表示本地解析和镜像写入。** Google Drive 桌面客户端独立上传。审查前确认客户端同步完成，从 `current/manifest.json` 和 `current/summary.md` 进入，结束前再次核对版本。跳过标记为 `published_stale` 的旧结果。逐文件替换不保证云端整批更新同时可见。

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
- Capture 支持隐藏桌面、Job Object 和合并 PDF / DRC 会话。镜像发布使用同卷暂存、SHA-256 比对和原子替换。清理旧输出前核对本地快照归属、源文件移除及旧内容哈希。

## 文件说明

| 文件 | 说明 |
|---|---|
| `sync_dialog.py` | 保存确认、进度窗口与后台调度 |
| `mirror_publish.py` | 增量发布、镜像修复与 Windows 通知 |
| `export.py` | 主入口：互斥锁、增量扫描、稳定性校验、退避、批处理调度、快照发布与两阶段同步 |
| `review.py` | SCH（PDF/DRC/网表）与 PCB（IPC-2581/Constraint Manager/布线度量/PDF）导出与解析 |
| `allegro_job.py` | 隔离环境构建，隐藏 Allegro `-nograph` 作业（板级与 LIB 批处理）及进程/窗口监控 |
| `capture_job.py` | 隐藏独立 OrCAD Capture 会话调度与弹窗保护 |
| `lib_parser.py` | `.pad` 显式属性与 `.dra` 封装 TSV 解析、JSON/CSV/Markdown 生成 |
| `pcb_review.il` | Allegro SKILL：隔离门禁、DRC 重算、出图胶片、Constraint Manager 与走线几何导出 |
| `lib_export.il` | Allegro SKILL：单会话批量读取 `.pad` 显式属性与 `.dra` 封装 |
| `capture_bootstrap.tcl` / `capture_review.tcl` / `capture_drc.tcl` / `capture_manual.tcl` | Capture Tcl 自动加载、矢量 PDF 导出、整份设计 DRC 回放与手动兜底入口 |
| `config.example.json` | 脱敏配置模板 |

## 快速开始

1. 准备 Windows、Cadence SPB 17.4、Python 3.13（含 Tkinter、PyMuPDF）和 Ghostscript。交互监听另需 RealTimeSync 和已配置的 Google Drive 镜像目录。
2. 复制 `config.example.json` 为本机 `config.json`。设置工程名、源 LIB、工作根目录、自动化目录、Cadence 和 Ghostscript 路径、Capture 配置及 SCH/PCB 映射。源工程、工作目录和镜像目录应互相独立。将 `publish_dir` 指向专用镜像目录，和暂存目录放在同一卷。保持 `sync_enabled: false`，该开关仅控制旧版 FreeFileSync 上传。仅在本地导出时还需移除 `publish_dir`，使用手动入口。
3. 手动执行 `python export.py --config config.json`，直接导出或补写镜像，无需弹窗确认。可追加 `--force` 强制重导，或用 `--sync-handoff` 仅发布工作根目录的交接文档。
4. 在 RealTimeSync 中仅监听源工程，空闲时间设为 1 秒。按本机路径修改以下命令，勿同时启用旧的定时导出或上传任务。

```text
"C:\Python313\pythonw.exe" "D:\Cadence_Sync\_Automation\scripts\sync_dialog.py" --config "D:\Cadence_Sync\_Automation\scripts\config.json"
```

## 隔离测试

在有交互式桌面的 Windows 环境下，于仓库根目录执行以下命令。测试使用临时目录，不调用实际 Cadence 工程或 Google Drive。

```powershell
python -B -X utf8 -m unittest discover -s tests -v
```
