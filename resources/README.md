# 示例曲目（resources/）

53 首测试用的简谱曲目，方便克隆后立刻体验识别、校对、播放与导出。

> **版权提示**：这些曲谱图片、123 文本与音频的版权归原词曲作者及出版方所有，这里**仅供功能测试**。
> 如果你不便公开分发，删除整个 `resources/` 目录即可，主程序不依赖它（见根目录 README 的「添加第一首曲目」）。

## 目录

```
resources/
  images/<曲名>.png        原图（曲名即文件名）
  123/<曲名>.123           人工校对后的 123 文本；<曲名>.inst 是该曲选定的乐器（General MIDI program 号）
  renders/<曲名>.*         渲染产物：musicxml / jianpu.svg / staff-*.svg（清单 staff.json）/ mid / base.mid / mp3
  manifest.json            每首曲目的文件清单与来源（123 来自 edits 还是首轮识别）
  import.sh                一键导入到 atlas/
```

说明：

- **不放 WAV**：每首 5–50 MB，53 首约 1.8 GB。页面播放会自动回退到 MP3（`playUrl()` 优先 WAV、其次 MP3）。
- **3 首没有渲染产物**（铁血丹心3、铁血丹心gepu、雨碎江南）：在页面打开时会自动走一次完整渲染（需要 Docker）。
- **2 首的 123 来自首轮识别、未经人工校对**（神话、荷塘月色F）。
- 其余曲目的渲染产物是**生成时刻**的版本；如果你改了 123，点「重新生成」即可更新。

## 导入

```bash
bash resources/import.sh        # 只覆盖同名文件，不删除任何已有数据
python3 app/server.py           # → http://127.0.0.1:5050
```

`import.sh` 等价于：

```bash
mkdir -p atlas/images atlas/out123 atlas/edits atlas/renders
cp resources/images/*.png  atlas/images/
cp resources/123/*.123     atlas/edits/        # 人工校对后的文本放 edits/
cp resources/123/*.inst    atlas/edits/        # 有的话
cp resources/renders/*     atlas/renders/      # 必须最后拷：保证 musicxml 比 123 新，页面直接用缓存、不必重渲染
```

导入后即可：选中曲目 → 播放（光标跟随）→ 简谱/五线谱切换 → 导出 SVG / MusicXML / MIDI / MP3；
点「多路重识别」可重新识别并与现有文本对比打分。
