# 自动改卷

> **叠甲声明：** 本 README 由 AI 代笔（作者本人很懒，连项目介绍都外包给 AI 了，有 AI 味属于正常现象）。至于「这项目到底好不好用、能不能直接上生产」，先贴一张图表达我的严谨态度：

<p>
  <img src="docs/assets/disclaimer_meme.jpg" alt="严谨叠甲声明" width="300">
</p>

将扫描答题卡转换为可逐题核对、可自动判分的结构化识别结果，打通 **本地三级版面检测 → 印刷题号与涂卡识别 → 内存暂存方形拼图手写转录 → 合一网页审阅与局域网协同 → 自动判分导成绩单 → 标框回流与本地微调训练** 的完整工程闭环。

- **双工作模式、一体化桌面壳与多模型配置**：工作台提供原生单实例 WebView2 桌面壳 `自动改卷工作台.exe`（支持同窗无缝切换 `8904/8900/8901/8905` 与左上角「← 返回工作台」），内置 **「改试卷（暖色极简 2 步）」⇄「模型迭代（冷色工程 4 步）」** 双模式一键切换、根目录统一明文 `config.json`（支持保存多套 VLM API Key 档案并在任务开始前一键切换、运行中自动锁定防热切）与顶栏内置 **「一键获取更新」**；配备高帧率水波揭屏、同色系逐步骤背景色阶、全站零 Emoji 统一 SVG 线性图标、5 应用手动触发式新手引导与可自由拖动的全局同构 AI 帮手。
- **开源协议与权重说明**：本仓库**代码采用 [MIT License](LICENSE) 开源**（纯代码轻量化，秒级克隆）；自训纯推理权重包（**45.7 MB** 单文件，AES-256 含文件名加密）托管在 [GitHub Releases (`v2026.11.27`)](https://github.com/KJNSAIUDHWI/my_first_project/releases/tag/v2026.11.27)，**权重暂不公开开源，如需解压密码请联系维护者邮箱：`lkqxsdggyx@gmail.com`**。官方 `PP-OCRv6` 印刷题号 ONNX 模型由脚本直接从百度飞桨官方源拉取。
- **适用边界**：支持选择题、填空题、实验题识别核对，以及**标准答案（PDF / Word `.doc` `.docx` / 照片 / 文字 / JSON）实时流式 VLM 解析（显示 `tok/s`）、严格逐空 0/1 与多选漏选自动判分（支持 LaTeX 公式/分数等价与开放空待核）与 Excel 成绩单 CSV 导出**；已在物理标准答题卡版式验证，切换新学科或新版式可在工作台「模型迭代 → 识别与审阅 / 模型训练」中借助分层聚类蒸馏与微调快速适配。
- **延伸文档入口**：
  - [**代码与文件导航 (`docs/02-文件导航.md`)**](docs/02-文件导航.md) — 全仓模块职责、端口与同构 CLI 速查地图
  - [**响应式交互原理展示页 (`docs/项目展示页/index.html`)**](docs/项目展示页/index.html) — 免看视频、手机/电脑自适应的《一张答题卡的旅程》下拉交互式原理演示（直接双击或托管即开）
  - [**宣传视频源码与本地渲染 (`docs/宣传视频/README.md`)**](docs/宣传视频/README.md) — Remotion 原理动画源码与脱敏素材（当前为早期版本源码，可本地预览/渲染）
  - [**问题与需求待办日记 (`docs/待办日记.md`)**](docs/待办日记.md) — 近期工程迭代明细与未竟事项
  - [**作者的吹牛时间 (`docs/作者的吹牛时间.md`)**](docs/作者的吹牛时间.md) — 项目背景、AI 监工心得、成本杠杆账本、UI 审计战报与作者私货

---

## 界面与 UI 审美实拍（所有试卷实例均已完整脱敏）

<table>
  <tr>
    <td align="center" width="50%">
      <img src="docs/assets/ui_workbench_ingest.png" alt="改试卷模式-双贴入工作区" width="100%"><br>
      <sub><b>改试卷模式 · Step 1 贴入试卷与答案</b>（暖杏晨纸 · 拖放/贴路径/Ctrl+V · 居中主 CTA）</sub>
    </td>
    <td align="center" width="50%">
      <img src="docs/assets/ui_workbench_grading.png" alt="改试卷模式-改卷与导分总览" width="100%"><br>
      <sub><b>改试卷模式 · Step 2 改卷与导分</b>（温润陶沙 · 焦糖陶棕单色系 · 唯一主焦点「进去审 →」）</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%">
      <img src="docs/assets/ui_workbench_iter_env.png" alt="模型迭代模式-运行环境同构DAG与共享基座" width="100%"><br>
      <sub><b>模型迭代 · Step 1 运行环境体检 DAG</b>（清透冰青蓝 · 6 节点独占权重 + 下方共享基座双向悬停联动）</sub>
    </td>
    <td align="center" width="50%">
      <img src="docs/assets/ui_workbench_iter_flow.png" alt="模型迭代模式-7节点实时数据流向架构" width="100%"><br>
      <sub><b>模型迭代 · Step 3 实时数据流向架构图</b>（静谧钢青蓝 · 真实增量数据脉冲与费用估算）</sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%">
      <img src="docs/assets/ui_review_overview.png" alt="8904合一审阅台-看答案总览（已脱敏）" width="100%"><br>
      <sub><b>8904 合一审阅台 · 审阅模式（已脱敏）</b>（双层 Canvas 60/144fps · 零遮挡原卷 · 逐行结构化答案侧栏）</sub>
    </td>
    <td align="center" width="50%">
      <img src="docs/assets/ui_review_boxedit.png" alt="8904合一审阅台-原地调框模式（已脱敏）" width="100%"><br>
      <sub><b>8904 合一审阅台 · 原地调框 E（已脱敏）</b>（7 色高辨识度框色板 · 悬停说明 · 迭代模式自动回流训练库）</sub>
    </td>
  </tr>
</table>

---

## 一、CMD 命令行一键拉取与配置

环境要求：Windows x64 + Python 3.10+（推荐 Python 3.13）；本地推理与训练均**自动优先检测并使用本机 CUDA GPU**（无可用显卡时自动回退 CPU），可在工作台一键本机测速选出最优并发与批大小。打开 **CMD** 依次执行：

```bat
:: 1. 克隆纯代码仓库
git clone https://github.com/KJNSAIUDHWI/my_first_project.git 自动改卷
cd 自动改卷

:: 2. 创建虚拟环境并安装依赖（国内可加 -i https://pypi.tuna.tsinghua.edu.cn/simple）
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

:: 3. 拉取百度官方 PP-OCRv6 + 下载 GitHub Release 精简推理权重（45.7 MB）并按提示输密码解压
python scripts\download_weights.py

:: 4. 配置视觉大模型 API 密钥（复制模板为根目录统一 config.json，或在工作台网页右上角可视化管理多套 VLM 档案）
copy config.example.json config.json
```

> **手动下载兜底与后续更新**：如命令行访问 GitHub 较慢，可先点右上角 **Code → Download ZIP** 下载源码，再从 [Releases](https://github.com/KJNSAIUDHWI/my_first_project/releases/tag/v2026.11.27) 手动下载 `autograde_weights_v20261127.7z`（或 `.zip` 权重包）**直接放到项目根目录**，然后执行 `python scripts\download_weights.py`（或打开工作台点「解压模型权重」，解压校验通过后可按需勾选删除压缩包）。校验指纹见 [`scripts/weights_manifest.json`](scripts/weights_manifest.json)。根目录 `config.json` 已加入 `.gitignore` 且受更新器永久保护，绝不上传或被覆盖；后续升级只需点击工作台顶栏 **「更新」** 一键同步最新代码。

---

## 二、怎么用：桌面工作台（推荐）与纯命令行

### 方式 A：双击 `自动改卷工作台.exe`（冷暖双模式工作台）

直接双击根目录 `自动改卷工作台.exe`，或命令行执行 `python apps\workbench\cli.py serve --open`（默认端口 `8888`）。顶栏模式胶囊可在两种工作形态间以圆形水波平滑切换：

- **改试卷模式（默认 · 暖色极简 2 步）**：面向日常改卷老师与协作者，隐藏训练与标框干扰、自动启用**内存暂存 Crop（不向硬盘写大量零碎小图）**、不创建本地训练库：
  1. **贴入试卷与答案**：左侧拖入/选择试卷文件夹或批量图片（支持 `Ctrl+V` 贴图/路径与实时预映射），右侧可选贴入标准答案（PDF / Word `.doc` `.docx` / 照片 / 文本 / JSON），放手即走**独立流式 VLM 解析通道**实时输出结构化答案并显示 `tok/s`（录入后自动上锁防误覆盖）；可在顶栏或开始按钮旁一键切换不同 VLM 模型档案（任务启动后自动锁定冻结快照，杜绝中途串模型），点击居中大按钮 **「开始改试卷」** 一键开跑。
  2. **改卷与导分**：实时查看识别进度与 API 花费、一键补跑失败项（已成功缓存绝不重复扣费）、自定义多选漏选比例并实时重算得分、一键导出带总分与逐题得分的 Excel 成绩单 CSV；点击唯一主按钮 **「进去审 →」** 在桌面壳内同窗无缝进入 `8904` 审阅（左上角随时「← 返回工作台」），点击顶栏 **「协作」** 邀请局域网同伴免安装同步领卷，点击顶栏 **「更新」** 一键获取最新版本。
- **模型迭代模式（冷色完整 4 步）**：面向模型调优与换版式场景，双翼平滑展开 **「运行环境」** 与 **「模型训练」**：
  1. **运行环境**：采用与识别流水线完全同构的 **6 节点体检 DAG + 下方公共运行基座托盘**（共享依赖不重复堆叠，鼠标悬停任意节点或依赖双向高亮调用关系）；非阻塞版本兼容提醒支持按指纹一键忽略（版本变动自动重弹，可随时恢复）；内置自动测速选源补包、根目录权重包输密码解压与可选清理、多套视觉大模型 API 档案可视化管理与零 API 费用本机性能压测。
  2. **导入试卷**：额外展开学科归档标签、自定义批次名与「仅入库（用于标注）」入口。
  3. **识别与审阅**：导入后默认运行 **100% 免费本地 YOLO + 自动版面分组与 1:1 配对体检**；提供可折叠 7 节点实时数据流向架构图与统一处理选项条（可逆「过滤无题号框」、Switch 1 极简画布优先 API 标框蒸馏——含顶部 M1~M4 免费整批统计与异常页跳转、8904 同款缩放平移大画布、右侧可折叠窄配置栏、流式 `AI 自动配置` 实时 `tok/s` 与按钮接力「开始蒸馏」，每页落盘即 SSE 实时热加载到 `8904` 审阅页；Switch 2 独立手写识字开关），并可同窗进入 M1~M4 批量标框（`8900`）与涂卡审核（`8905`）。
  4. **模型训练**：统一管理本地训练数据库（支持自定义 `training_db_dir` 路径、迭代模式静默建库与 `train/` 产物空间一键安全清理），顶部唯一 5 卡模型切换围绕当前模块分三步推进：一键同步已确认标框（覆盖 `M1 / M2 / M3 / M4`）、启动**双模训练（默认防遗忘微调 + 可选 COCO 全量重训，内置 `GradGuardTrainer` 防 NaN 保护与 `old_val / new_val` 双验证指标）**、查看 `8901` 监控并在核对涨跌后手动 **「启用此权重」**（自动备份旧版，随时一键回退）。
- **全局可拖动 AI 帮手**：`8888` 与 `8904` 共享非阻塞自由拖动/调尺寸浮窗，支持 ZCode / OpenCode / WorkBuddy / 豆包 CLI / Antigravity / 自定义模板多引擎并发对话、一键导入配置、同构 CLI 操控页面、以及离屏无头视觉截图自检。

#### 合一审阅台（`8904`）四通道语义配色与常用快捷键

- **四通道语义配色**：无标准答案（或手动关闭判分色）时，改卷模式采用低饱和**暖茶金**、迭代模式采用低饱和**雾岩蓝**，鼠标悬停自动提饱和护眼聚焦；开启判分染色后统一为 **绿（全对 / 得分空）· 红（全错 / 零分空）· 暖琥珀金（多选半对 & 多空填空混合）· 靛紫虚线（低置信度告警）**，未配参考答案的单题以中性灰虚线隔离防撞色。填空悬浮卡与右侧总览卡按整题判分着色，单空仅用纯颜色与 `+分值`（`+2` / `+0`）胶囊表达，去掉多余文字干扰。

| 操作 | 快捷键 / 鼠标 |
|---|---|
| 放大 / 缩小原卷 | 滚轮缩放（**`F`** 一键适配，双层 Canvas 零卡顿 rAF 渲染） |
| 平移原卷画布 | 按住中键拖动 / 按住右键拖动 / `空格 + 左键拖动` |
| 暂隐所有叠层看原字 | 按住 **`Alt`** |
| 看答案（虚/实两态）与单空改字/重识 | 悬停题框出**虚态穿透预览卡**（上滑切换上一题零阻挡）；**单击题框**锁定为实态卡片（可滑入单击单空改字、点 `+2`/`+0` 切人工判分、双击单空或 `Shift/Ctrl` 选多空即时调用 VLM 原地重识），再次单击或按 **`Esc`** 解除锁定 |
| 左侧栏漏斗筛选与状态徽章 | 点击「本批试卷」旁漏斗图标，一键**隐藏背面空页**、仅看待审/低置信度页，或开关「判分色 / 低置信度显示」；列表同步标注 `审阅中 / 已审 / 空页 / 待审 / 他人锁定` |
| 低置信度环节诊断与一键信任 | 开启低置信度显示后，**右键点击**任意紫色低置框即可弹出环节诊断卡（精准指出 `PP-OCRv6` 题号 / 规则补号 / CNN 涂卡 / VLM / YOLO 哪一步偏低）并一键点 **「信任无误」**；或按 **`L`** 逐个脉冲聚焦 |
| 切换审阅 / 原地调框模式 | **`E`**（红/绿/蓝/黄统一层级色板；**左键长按拖**画新框、**左键单击**缩放/移动、**右键单击**删框、**`Ctrl+Z`** 无损撤销；选中父框可一键触发下一级 API 标框；改卷模式下仅本批临时生效，迭代模式自动回流创建 `data/m1\|m2\|m3\|m4` 训练样本） |
| 单框即时调用大模型 API 识别 | 调框模式下选中「单题框」或「姓名学号」框后按 **`R`** |
| 保存并切页 vs 仅切页不保存 | **`D` / `A`** 保存当前页并切下一张/上一张待审；**`→` / `←`** 仅切换浏览不自动保存（均自动尊重漏斗筛选跳过已隐藏的背面空页） |

### 方式 B：纯命令行跑批

```bat
:: 完整识别（默认 --device auto 优先用 GPU；--memory-crops 零小图落盘；可加 --vlm-profile <档案ID> 指定模型）
python -B engine\run.py --recognize --input "D:\papers" --out "D:\grading-results\run-001" --device auto --concurrency 4 --memory-crops

:: 仅补跑失败/结构异常图块（已成功项绝不重复扣费）
python -B scripts\retry_failed_tiles.py --dir "D:\grading-results\run-001"

:: 本机推理 Batch 与并发压测（零 API 费用，自动推荐最优参数）
python -B scripts\benchmark_local.py --samples 4

:: 启动合一审阅与局域网协同服务
python -B apps\review\server.py --dir "D:\grading-results\run-001" --port 8904 --lan
```

---

## 三、项目设计架构与核心思路

```mermaid
flowchart LR
    A[扫描答题卡] --> B[方向校正 & M1 版面分区]
    B --> C[M2 选择题框检测]
    C --> D[PP-OCRv6 题号 + 匈牙利配对 + CNN 涂卡]
    B --> E[M3 填空/实验大题检测]
    E --> F[PP-OCRv6 大题号 & 1500² 内存方形拼图]
    F --> G[多运营商视觉大模型逐行/逐空转录]
    D --> H[8904 合一审阅台 · 自动判分 & 局域网协同]
    G --> H
    H --> I[迭代模式回流 → 独立快照 → 防 NaN 微调训练]
```

项目围绕 **“低成本、可控精度、敢信任、能迭代”** 四个工程约束设计：

1. **三级级联检测 + 专模专用（把客观题完全留在本地）**
   不把整张试卷直接扔给视觉大模型（既贵又慢、还容易题号串行产生幻觉），而是拆成 **方向校正 → M1 版面分区（身份/选择/填空）→ M2 选择题（`PP-OCRv6` 读印刷题号 + 匈牙利算法一对一几何配对 + 几何连续性序列推算补全 `fix_no=True` + 本地轻量 CNN 读多选涂卡）→ M3 填空/实验大题裁切**。选择题 100% 在本地完成，零 API 费用。
2. **`1500×1500` 内存方形拼图 + 强约束防幻觉 Prompt（把 VLM 费用压到几分钱）**
   大题裁图按独立图块 ID 紧凑拼入约 `1500×1500` 方图（改卷模式默认走 `--memory-crops` 内存暂存直传、识别即释放，经启动预检防 OOM），默认 4 并发调用 OpenAI 兼容视觉大模型。Prompt 严禁注入标准答案防幻觉，并显式固化：**划掉重写只取最终答案、印刷逐行与子题号 `(4)①→4.1` 精确映射、含图小题整题舍弃、LaTeX 反斜杠双写防 `\f` 变控制符**，配套 `strict_json` 拒绝重复键与请求指纹缓存断点续跑（实测 10 页约 36.8 秒、约 0.045 元）。
3. **“不盲信 AI”的高帧率人机协同闭环**
   将低置信度框、浅涂卡、序列推算题号（`no_source="sequence"`）与 VLM 异常统一归因到具体题目框，平时可默认隐藏减少视觉干扰，需要时一键开启或按 `L` 逐个脉冲定位；发现歪框/漏框按 `E` 原地调整、单空/多空即点重识，无需切软件。
4. **改卷临时修正与训练快照严格隔离**
   改卷模式下的改字和调框仅保存在当批结果目录（`feedback.json`），绝不建训练库也不污染底库；仅在「模型迭代模式」下由人工显式回流至 `data/m1|m2|m3` → 按父页无泄露划分 `train/val` 独立快照 → `GradGuardTrainer` 梯度守护训练 → 人工确认后一键部署并保留回退备份。

---

## 四、项目目录结构与排错速查

全仓按职责分为 **6 个 Git 托管顶层目录** + 精简根目录文件（前后端均已模块化拆分，详细文件级职责见 [`docs/02-文件导航.md`](docs/02-文件导航.md)）：

| 目录 | 关键文件 | 职责 |
|---|---|---|
| **`apps/`** | `shared/`（SVG 图标、`tour.js` 5 应用引导与可拖动浮窗）、`workbench/`（`8888` 工作台 + `launcher.cs` 原生 WebView2 桌面壳 + `updater.py` 一键更新 + `routing_panel.js` 极简画布蒸馏工作区 + `capture.py` 离屏截图）、`review/`（`8904` 合一审阅台 + 虚/实两态卡片、原地调框与蒸馏逐页原位热加载）、`annotator/`（`8900` M1~M4 标框）、`choice_review/`（`8905` 涂卡审核）、`train_monitor/`（`8901` 训练监控）、`cloud/`（单端口零知识加密云端协作门户、试卷图库与纯净看图、独立区间任务分配中心、`/demo/` 展示挂载与流式推拉同步） | **5 个本地网页应用、原生桌面壳与云端远程协作门户**：冷暖双模式工作台、高帧率审阅台、局域网/云端零知识多人协同、独立区间口令派发、一键更新与全局同构 AI 帮手 |
| **`engine/`** | `run.py`、`recognizer.py`（`recognizer_core/pipeline/stages/transcribe`）、`app_config.py`、`data_catalog.py`、`layout_cluster.py`、`exam_schema.py`（`schema_io/parse/grading`）、`memory_budget.py`、`row_layout.py`、`deskew.py`、`choice_reader.py`、`choice_matcher.py`、`choice_mark_cnn.py`、`printed_number_ocr.py`、`vlm_client.py`、`api_pricing.py`、`paths.py`、`model_registry.py`、`diagnostics.py`、`lan_collab.py` | **核心识别、配置、数据总表与判分引擎**：统一 `config.json` 与多 VLM 档案冻结、统一中文数据母页总表（`catalog.csv` / `batches_meta.json`）、纠偏、三级检测、版面分组与 1:1 配对体检、选择题配对与 CNN 涂卡、`PP-OCRv6` 题号、`1500²` 内存/磁盘拼图与 VLM 转录、PDF/Word 标准答案流式解析与等价判分、定价永久缓存与局域网锁 |
| **`training/`** | `ingest_batch.py`、`vlm_box_infer.py`、`ref_examples.py`、`vlm_prelabel.py`、`crop_sync.py`、`yolo_trainer.py`、`choice_cnn_trainer.py`、`grad_guard.py`、`supervisor.py`、`yolo_snapshot.py`、`snapshot_dataset.py`、`cnn_dataset.py`、`cnn_helpers.py`、`box_log.py`、`row_log.py`、`split_plan.py`、`records.py`、`failure_analyzer.py` | **标准入库、伪标注蒸馏与双模微调训练**：新批次标准化入库 CLI（去重、方向校正与中文总表登记）、M1~M4 细粒度与流式 VLM 预标注、Few-Shot 参考图库、统一裁图回流（拦截未核伪标注）、默认防遗忘微调与可选 COCO 全量重训、`old_val / new_val` 双验证快照、防 NaN 梯度守护与追加式中文日志 |
| **`scripts/`** | `download_weights.py`、`weights_manifest.json`、`retry_failed_tiles.py`、`benchmark_local.py` | **命令行工具与权重校验清单**：根目录 `.7z`/`.zip` 权重包 SHA-256 校验解压与可选清理、无重复扣费补跑失败图块、本机零费用压测 |
| **`tests/`** | `test_app_config_vlm_profiles.py`、`test_weights_root_archive.py`、`test_shell_word_updater.py`、`test_motion_and_splash.py`、`test_workbench.py`、`test_step3_layout.py`、`test_train_ui_layout.py`、`test_layout_cluster.py`、`test_routing_plan.py`、`test_vlm_prelabel.py`、`test_review_prelabel_child.py`、`test_grading_and_subbox.py`、`test_ingest_desktop_stream.py`、`test_recognizer.py`、`test_lan_collab.py`、`test_choice_matching.py`、`test_printed_number_ocr.py`、`test_training_strategy.py`、`test_train_storage_and_paths.py`、`test_grad_guard.py`、`test_train_monitor.py`、`test_data_catalog.py`、`test_cloud_portal.py`、`test_review_ui.cjs`、`test_annotator_ui.cjs` | **自动化回归测试（159 项 Python 单测 + 2 套前端 UI 契约测试）**：覆盖多 VLM 档案与防热切锁、根目录权重安全解压、启动器载入与界面动效、Word 解析与一键更新、Step 3 极简画布/流式蒸馏与训练台重构布局、自定义训练库路径与安全清理、双模防遗忘训练策略、1:1 配对体检与 VLM 预标注、严格 0/1 判分与虚/实两态卡片、中文数据总表与标准入库、云端零知识加密/独立区间派发/纯净看图与公开演示路由 |
| **`docs/`** | `02-文件导航.md`、`待办日记.md`、`作者的吹牛时间.md`、`assets/`、`项目展示页/`、`宣传视频/`（Remotion 源码 + 82 项脱敏素材哈希 + `verify.mjs`） | **公开工程文档、交互演示页与宣传视频源码**：代码地图、迭代日记、作者吹牛记录、脱敏 UI 实拍、手机/电脑自适应交互原理展示页与可本地渲染的 Remotion 原理动画源码 |

- **托管根目录文件**：`自动改卷工作台.exe`（原生 WebView2 桌面壳）、`config.example.json`（配置模板）、`requirements.txt`、`README.md`、`LICENSE`、`.gitignore`、`.gitattributes`。
- **本机运行自动生成与私密项（均已 `.gitignore`，绝不入 Git）**：`config.json`（个人多 VLM 密钥与统一配置）、`models/`（解压后的推理权重）、`batches/`（导入批次与审阅结果）、`data/`（模型迭代训练集，改试卷模式不创建）、`train/`（模型微调产出）、`docs/history/`（本机历史文档原始归档），以及手动放根目录的 `.7z`/`.zip` 权重包。

### 常见问题与一键运行测试

| 现象 | 排查方式 |
|---|---|
| 缺少模型权重 / 解压权重包 | 运行 `python scripts\download_weights.py`，或将 `.7z`/`.zip` 权重包放根目录后在工作台点「解压模型权重」（解压核验通过后可按需清理压缩包） |
| 缺少 Python 依赖 | 运行 `pip install -r requirements.txt`，或在工作台「运行环境」点击自动测速补包 |
| HTTP 401 / 403 鉴权失败 | 打开工作台右上角「API」检查当前档案的 Base URL、Model ID 与 API Key 并点「测试连通性」 |
| 提示任务运行中禁止切换模型（HTTP 409） | 识别、补跑、蒸馏或标准答案解析运行期间自动锁定当前模型防串模，等待任务完成或点击停止后再切换档案 |
| 平台额度耗尽中断 | 充值或调额后用相同命令或点「补跑失败项」即可，已成功的 API 图块缓存会自动复用不重复扣费 |
| 公式显示异常 | 页面会保留原始 LaTeX 文本；首次打开审阅页会自动缓存本地 KaTeX 资源 |

安装依赖后，几条命令即可运行全部自动化回归测试与宣传视频资产核验（不依赖真实试卷数据）：

```bat
python -B -m unittest discover -s tests -v
node tests\test_review_ui.cjs && node tests\test_annotator_ui.cjs
node docs\宣传视频\verify.mjs
```
