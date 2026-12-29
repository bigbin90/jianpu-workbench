# 简谱工作台 · Jianpu Workbench

> 把一张清晰的**印刷简谱图片**，变成**可编辑、可跟播、可导出**的电子曲谱，并合成**高质量演奏音频**。

图片 → 123 文本 → MusicXML / 简谱 SVG / 五线谱 SVG / MIDI → WAV / MP3

![界面截图](docs/screenshot.png)

<sub>左：曲库；中：原图对照；右：电子版简谱（可原地切五线谱）；底部播放条支持光标跟随、拖动进度、切换乐器。</sub>

---

## 特性

- **上传新曲谱**：页面左侧「＋ 上传曲谱」→ 拖拽或选图（PNG / JPG / WebP / BMP，≤ 25 MB，手机照片按 EXIF 方向摆正，长边 > 4000px 自动缩小）→ 存到 `atlas/images/<曲名>.png` → 自动多路识别（投票合并 + 唯一解修拍）→ 结果写入 `atlas/out123/` → 立即加入左侧曲库并自动生成电子曲谱与音频。曲名可改、重名拒绝、不覆盖已有曲目。
- **图片识别**：基于开源 OMR 引擎 [dolce](https://github.com/lodebar2026/dolce)（v0.9.2），识别印刷简谱图片（含标题、词曲作者、调号 `1=G`、拍号 `4/4`）→ 可编辑的 **123 文本**。
- **多路重识别**：同一张图做最多 6 种预处理（原图 / 锐化 / 2× / 2×+锐化 / 1.5× / 归一化 1400px，按图片尺寸自动取舍）各识别一遍，按「拍数质检异常数」打分挑最优；再用**逐小节投票合并**（`merge_123`）综合各路结果，并自动尝试**唯一解拍数修复**（`autofix_123`）。只在新结果严格更优时才替换当前文本。
- **电子曲谱复刻**：dolce convert 生成排版好的**简谱 SVG** 与**分页五线谱 SVG**（内嵌 Bravura 乐谱字体），页面内**原地切换简谱 ↔ 五线谱**，不跳新页面。
- **光标跟随播放**：把 MIDI 实际演奏顺序（含反复段展开、连音线合并）对齐回 MusicXML 书写音序，再对齐到简谱 SVG 的每个音符元素，播放时自动高亮 + 滚动；反复段光标会跟着跳回去。
- **高质量演奏音频**：fluidsynth + `MuseScore_General.sf2` 音色库；按拍位加**力度起伏**（强拍/次强拍/弱拍/半拍、16 分快速音型减重、长音加重、和弦低音让位）；dolce 导出的 MIDI 不带倚音，这里按 MusicXML 的 `<grace/>` **补回装饰音**（每个约 45ms、主音 onset 不动、反复段两遍都插）。
- **12 种乐器音色**：钢琴、电钢琴、吉他、小提琴、大提琴、弦乐、竖琴、长笛、双簧管、单簧管、小号、古筝；切换音色只需几秒，从基线 MIDI 重新派生，幂等。
- **导出**：简谱 SVG、五线谱 SVG（逐页）、MusicXML、MIDI、WAV、MP3。
- **校对工具**：123 源码弹窗编辑、自动修拍数（预览/应用/撤销/日志）、全屏进度蒙版。

## 工作流

```
atlas/images/<曲名>.png                     原图（手动放入，曲名即文件名）
  │
  ├─(界面「多路重识别」) dolce omr × 6 变体 → 打分 / 投票合并 / 唯一解修拍 → 最优 123
  ▼
atlas/edits/<曲名>.123                      校对后的 123 文本（没有 edits 时退回 atlas/out123/）
  │
  ├─ dolce convert → <曲名>.musicxml / .jianpu.svg / .staff-*.svg / .mid
  │                  （.mid 另存一份 .base.mid 作为基线）
  │
  ├─ _set_program → _apply_dynamics → _apply_graces      （每次从 .base.mid 重新派生）
  │
  └─ fluidsynth + MuseScore_General.sf2 → <曲名>.wav → ffmpeg → <曲名>.mp3
```

## 环境要求

| 依赖 | 版本 | 用途 |
|---|---|---|
| Python | 3.9+（实测 3.13） | 运行 Web 服务 |
| [dolce CLI](https://github.com/lodebar2026/dolce/releases) | 0.9.2，linux-x64 预编译包 | 简谱识别（OMR）与格式转换 / 排版 |
| Docker | 任意近期版本 | 运行 dolce（配中文字体）与 fluidsynth（**推荐**，见下） |
| `MuseScore_General.sf2` | 206 MB | 演奏音色库 |
| FFmpeg | 含 libmp3lame | WAV → MP3（跑在宿主机） |

Python 包见 [`requirements.txt`](requirements.txt)：`Flask`、`mido`、`Pillow`。

> 开发与实测环境：macOS（x86_64）+ Docker Desktop。Linux x86_64 原生部署见下文「部署建议」；Windows 未验证。

## 快速开始

### 1. 获取代码与 Python 依赖

```bash
git clone <你的仓库地址> jianpu-workbench
cd jianpu-workbench
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
```

### 2. 准备 dolce CLI（必需）

从 [dolce Releases](https://github.com/lodebar2026/dolce/releases) 下载 Linux x64 命令行包（`dolce-cli-0.9.2-linux-x64`），解压到：

```
eval/dolce/dolce-cli-0.9.2-linux-x64/
├── dolce                  # 可执行文件
├── libonnxruntime.so
├── libpdfium.so
├── Bravura.otf
└── models/                # ONNX 识别模型（约 13 MB）
```

服务端代码按这个路径找二进制与模型（见 `app/server.py` 顶部 `DOLCE_DIR` / `MODELS`）。

### 3. 准备音色库

下载 MuseScore 官方 SoundFont `MuseScore_General.sf2`（约 206 MB，来自 MuseScore 官方发布渠道），放到：

```
eval/sf2/MuseScore_General.sf2
```

### 4. 构建两个 Docker 镜像

```bash
docker build -t dolce-fonts:1.0 -f docker/Dockerfile.dolce-fonts docker
docker build -t dolce-synth:1.0 -f docker/Dockerfile.synth docker
```

- `dolce-fonts:1.0`：Ubuntu 24.04 + `fonts-noto-cjk` + `fontconfig`。**必须装中文字体**，否则 dolce 在 Linux 上量字宽为 0，导出的简谱 SVG 每个字 x 偏移都是 0，整行音符叠成一团（不报错，静默坏掉）。
- `dolce-synth:1.0`：Ubuntu 24.04 + `fluidsynth`。

### 5. 启动

```bash
python3 app/server.py
# → http://127.0.0.1:5050
```

### 6. 添加第一首曲目

**方式 A：页面上传（推荐）**

1. 打开页面，点左侧曲库右上角的 **「＋ 上传曲谱」**。
2. 拖拽图片或点击选择，曲名默认取文件名（可改），点 **「上传并识别」**。
3. 全屏蒙版走完「多路识别 → 投票合并 → 修拍候选 → 质检择优 → 生成曲谱与音频」，完成后新曲目已在左侧曲库并自动选中，可直接播放、切换五线谱、导出。

**方式 B：手动放图**

1. 把简谱图片（PNG）放到 `atlas/images/<曲名>.png`（曲名即文件名，支持中文）。
2. 打开页面，在左侧曲库选中它。
3. 点右上角 **「多路重识别」**：会生成最多 6 个预处理变体、逐个识别并打分，给出候选结果，确认后写入文本。
4. 点 **「123 源码」** 核对/修改，再点 **「重新生成」** 走完整导出（带进度蒙版），随后即可播放、切换五线谱、导出文件。

> 也可以直接放现成的 123 文本：`atlas/edits/<曲名>.123`（优先）或 `atlas/out123/<曲名>.123`。

> 仓库不自带任何示例曲谱（曲谱与音频涉版权）。想快速体验，按上面的方式 A 上传一张简谱图片即可。

## 目录结构

```
app/
  server.py                 Flask 服务：识别编排 / 打分合并 / 转换 / MIDI 处理 / 合成 / 时间轴 / 路由
  static/index.html         单页前端（无构建、无外部 CDN，字体本地内嵌）
  static/fonts/Bravura.woff2  五线谱字体（SIL OFL 1.1）
docker/
  Dockerfile.dolce-fonts    识别 / 转换容器
  Dockerfile.synth          音频合成容器
docs/screenshot.png         界面截图
requirements.txt            Python 依赖
LICENSE                     MIT
atlas/                      曲谱数据（**随仓库跟踪**）：上传的原图、识别/校对文本、渲染产物
  images/                   原图
  out123/                   首轮识别结果
  edits/                    人工校对后的 123
  renders/                  渲染产物（musicxml / svg / mid / wav / mp3）
  variants/                 多路重识别的变体图与中间结果
eval/                       第三方下载与构建产物（已忽略，按上文自行获取）
```

> 内部开发笔记（`app/README.md`）、效果评估文档与端到端验证脚本（`tools/`）不随仓库发布，已在 `.gitignore` 中忽略。

## API 一览

服务默认监听 `127.0.0.1:5050`，无鉴权；对外提供访问时请放在反向代理和访问控制后面。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 工作台页面 |
| GET | `/media/<path>` | 读取 `atlas/` 下的原图与渲染产物（支持 Range，音频可拖动） |
| GET | `/api/pieces` | 曲目列表（名称 / 是否已识别 / 是否已改） |
| GET | `/api/piece/<name>` | 曲目详情：123 文本、header（调/拍/速/标题）、已缓存渲染的 assets / qc / timeline |
| POST | `/api/piece/<name>/render` | 同步渲染（可带 `text` 保存、`instrument` 换音色） |
| POST | `/api/piece/<name>/render_job` | 异步渲染，返回 `{job}`；轮询 `/api/jobs/<jid>` 取进度（2→14→26→38→48→52→82→94→96→100%） |
| GET | `/api/jobs/<jid>` | 渲染任务状态与结果 |
| POST | `/api/piece/<name>/audio` | 只换乐器/重合成音频（不重跑 dolce convert） |
| POST | `/api/upload` | 上传一张简谱图片（multipart：`file` + `name`）→ 存 `atlas/images/<曲名>.png`；曲名不合法 400、重名 409、非图片 400、超 25 MB 400 |
| POST | `/api/piece/<name>/recognize` | 首次识别（多路 + 投票合并 + 唯一解修拍），最优结果写入 `atlas/out123/<曲名>.123`；已有人工校对文本（`edits/`）时 409 拒绝覆盖 |
| POST | `/api/piece/<name>/recheck` | 多路重识别，返回候选与打分，不写文件 |
| POST | `/api/piece/<name>/autofix` | 拍数自动修复：`apply=false` 预览，`apply=true` 备份后写入并记日志 |
| GET | `/api/piece/<name>/autofix/log` | 修复日志（可撤销） |

渲染产物：`<曲>.musicxml`、`<曲>.jianpu.svg`、`<曲>.staff-N.svg`（清单 `<曲>.staff.json`）、`<曲>.mid`、`<曲>.base.mid`、`<曲>.wav`、`<曲>.mp3`。

## 验证

本项目在开发时用 CDP 驱动无头 Chrome 做端到端验证（页面布局 / 导出 / 进度蒙版 / 换音色 / 多路重识别 / 自动修拍 / 播放光标跟随与自动滚动），这些脚本属于内部工具，不随仓库发布。

## 部署建议

实测内存峰值（x86_64，Docker linux/amd64）：

| 环节 | 峰值内存 | 耗时（参考） |
|---|---|---|
| Flask 服务常驻 | 约 50–60 MB | — |
| dolce convert（MusicXML / 简谱 / 五线谱 / MIDI） | 10–57 MB | <1 s / 步 |
| dolce omr 单图（小图 0.6 MPx） | 343 MB | 12 s |
| dolce omr 单图（大图 15.7 MPx） | 520 MB | 16 s |
| dolce omr 多路重识别（6 变体同一进程） | 513 MB | 约 140 s |
| fluidsynth 合成（215 s 音频，加载 206 MB SF2） | 233 MB | 3 s |
| ffmpeg 编码 MP3 | 10 MB | 7 s |
| Docker 守护进程 + 容器开销 | 约 150–200 MB | — |

- **2 GB 内存**的服务器比较宽裕；**1 GB 内存**也能跑，但要：去掉 Docker 改原生部署（省 150–200 MB）、关闭后台预热、保证同一时刻只跑一个重活（识别或渲染），并配置 2 GB swap。
- 磁盘：数据目录 `atlas/renders/` 里每首曲子的 WAV 约 5–50 MB，曲目多时注意磁盘；可按需只保留 MP3。
- 并发：目前没有按曲目加锁，**不要对同一首曲目同时触发两个渲染任务**（会重复插入倚音）；单用户顺序操作即可。
- 服务监听 `127.0.0.1`，公网部署请用 Nginx/Caddy 反向代理并加访问控制。

## 仓库体积与 Git LFS

`atlas/` 随仓库跟踪后体积约 **2.1 GB**（2277 个文件，其中 `atlas/renders/*.wav` 约 1.66 GB）。注意两点：

- **GitHub 拒绝推送单个超过 100 MB 的文件**。当前最大的是 `atlas/renders/月下的凤尾竹.wav`（111.8 MB），直接 `git push` 会失败。
  处理方式（任选）：把它加进 `.gitignore` 暂时不跟踪（本地文件保留）、用 Git LFS 管理音频（`git lfs track "atlas/renders/*.wav"`，之后再 `git add`）、或把这个文件转成 MP3 / 压缩。
- GitHub 建议仓库小于 1 GB；2 GB 可以推送，但首次推送较慢、克隆也慢。建议至少把 WAV 交给 Git LFS，MP3 与谱面文件正常跟踪。

## 已知限制

- 识别引擎是第三方 dolce：图片越清晰、印刷越规整效果越好；模糊图 / 手写谱不在设计目标内（手写谱请直接用 dolce 桌面版）。
- 多路重识别与合成依赖本机 Docker（或原生安装的 fluidsynth / dolce）；上传只存图，识别与渲染仍要 Docker。
- 倚音补全靠 MusicXML 与 MIDI 的音高序列对齐；主音是连音线合并音（MIDI 不另起音）时会跳过该倚音。
- 时间轴在等音记谱（如 MusicXML 写 `B#` 而简谱显示 `3`）处可能落不到元素，前端保持上一处高亮。
- 依赖路径写死在 `app/server.py` 顶部（`eval/dolce/...`、`eval/sf2/...`、`atlas/`），改路径需要改常量。

## 第三方组件与许可

| 组件 | 用途 | 许可 |
|---|---|---|
| [dolce](https://github.com/lodebar2026/dolce) | 简谱 OMR 识别与排版转换 | MIT |
| MuseScore_General.sf2 | 演奏音色库 | 见 MuseScore 官方发布页 |
| Bravura 乐谱字体 | 五线谱符号（`app/static/fonts/`） | SIL Open Font License 1.1 |
| fluidsynth | SF2 合成 | LGPL-2.1 |
| FFmpeg | MP3 编码 | LGPL / GPL（视构建而定） |
| Flask / mido / Pillow | Python 运行依赖 | BSD / MIT / HPND |

> 仓库**不包含**任何第三方二进制与音色库（dolce、SF2 请按上文自行下载）。
> `atlas/` 随仓库跟踪，里面是曲谱图片、识别文本与渲染音频——**这些内容的版权归原权利人所有**，公开分发前请自行确认；不想公开某些曲目时，把对应文件加进 `.gitignore` 或改用私有仓库。

## 许可

本项目代码采用 [MIT 许可](LICENSE)。第三方组件遵循上表各自许可；`atlas/` 中曲谱与音频的版权归原权利人所有，不在 MIT 许可范围内。

---

仓库结构与使用说明见上文；曲谱数据放在 `atlas/`（随仓库跟踪），通过页面上传添加。
