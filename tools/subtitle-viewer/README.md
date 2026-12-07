# 字幕跟读器（subtitle-viewer）

外部播放视频/音频（手机 B站App、电脑任意播放器）时，手机浏览器打开本页，
列表为两级或三级：书目网格 → 书内网格（?book=）；书内条目若按子目录存放（如剑桥书 `Unit N/`），则再分一层 Unit 网格（?book=&unit=），散文件与平铺书行为不变。选对应字幕 MD，点「▶ 视频开始时点这里」开始对时——页面按时间插值连续滚动（换句不跳变），当前句保持居中。
不检测外部播放器进度；±1s/±5s 按钮校准，点任意时间戳重新锚定（视频拖动后用），⏸ 与视频同停；
时钟准则滚动准，滚动不会相对字幕独立漂移。
文档底部纯文本对照区（英文、中文各一大段，两张卡片各自带「📋 复制」）；顶栏「⬇ 纯文本」直达。
复制在 http 公网（非安全上下文）自动降级为 textarea + execCommand。

## 本地预览
cd subtitle-viewer && python dev_server.py    # http://127.0.0.1:8800（docs 读 config.json 的 src_root，无则 fixtures）
手机同 Wi-Fi 预览：python dev_server.py --lan

## 部署与同步
python sync_subtitles.py [--src 目录] [--dry-run]
线上：http://47.108.230.162/script/subtitles/
源目录默认 config.json 的 src_root；只上传含时间戳的 md（bilibili-subtitles 生成格式）。

日常只新增几集时用定点同步（全量脚本每篇一条 scp，连跑几轮会触发服务器 SSH 连接限流）：

```
python site_sync.py plan                    # 本地 vs 线上：新增 / 内容不同 / 线上有本地无
python site_sync.py push [--dry-run]        # 只传新增或内容不同的篇目（每个书目录一条 scp）+ 全量 manifest
python site_sync.py verify [--book 目录名]  # 线上 manifest 与本地逐条一致、每篇按公网地址取回比 sha256
```

差异判断默认把线上已有的篇目全取回比一遍 sha256：只比 manifest 查不出"在 manifest 里、磁盘上没有"的 404
（2026-11-30 RE1 五篇、12-04 两篇旧文件都这么漏过），重排过的集 count/duration 也不变；`--new-only` 跳过。
线上有、本地无的篇目会随 manifest 下线，脚本先停，确认后加 `--allow-remove`。

## 字幕 md 格式
块间 `---` 分隔；每块：`00:00:08 → 00:00:14`（反引号）+ `**英文**` + 中文段落。
无时间戳的 md 降级为静态阅读模式。

## 新概念 LRC 管线（nce2/，--book 2|3）
书库 `/script/books/新概念N/` 的 mp3 自带 LRC 同步字幕（句级时间戳 + 中英对照，露珠版），
无需转写/翻译，直接转字幕 md。第 2 册 96 课、第 3 册 60 课均已上线。

```bash
cd tools/subtitle-viewer
python nce2/build.py                          # 全量第 2 册 → src_root/新概念2/
python nce2/build.py --book 3                 # 全量第 3 册 → src_root/新概念3/
python nce2/build.py --book 3 --limit 3 --out DIR   # 样张
python nce2/build.py --book 3 --en-only 10 --out DIR # 第 1-N 课英文合辑（欧路精翻备用通道，整段不硬换行）
```

- LRC 缓存：仓库 `tmp/nce2_lrc/`（96 个）、`tmp/nce3_lrc/`（60 个），与 mp3 同名；
  重取：`scp root@47.108.230.162:"/www/wwwroot/47.108.230.162/script/books/新概念N/*.lrc" tmp/nceN_lrc/`。
- 新增册：BOOKS 预设表加一行（书名/标题前缀/缓存目录）即可。
- 中文默认 `LRC 内置`；要逐课精翻替换时改 `--zh-source 精翻` 重生成。
- 块 = LRC 行 = 句；末块 end = start+5s；时间轴规则同 cambridge。
- 音频在音频站播放，字幕页手动对时跟读（同剑桥书模式）。

## 剑桥雅思词汇管线（cambridge/）
《剑桥雅思核心词汇精讲精练》书后 Recording scripts → 时间轴双语字幕：
OCR 提取 → faster-whisper 词级转写 → difflib 词序对齐 → 人工/LLM 翻译 → 生成 md。

```bash
cd tools/subtitle-viewer
python -m cambridge.run --dry          # 只出映射/置信报告
python -m cambridge.run                # 全量（22 个 Unit 合并页 → src_root/剑桥雅思核心词汇精讲精练/Unit N/）
```

- 源数据：全本 `_OCR.pdf` + 49 条 Track 音频（路径见 run.py 常量）；中间产物缓存于仓库 `tmp/cambridge_cache/`（recordings.json / Track*.words.json / match.json），可重跑。改 extract.py 后需删 `tmp/cambridge_cache/recordings.json` 再跑，否则仍读旧提取缓存。
- 翻译：`cambridge/translations/{id}.json`，键 = turn 序号（字符串）；1a–2b 为用户精翻稿，其余为 LLM 翻译待抽查。
- 已知数据妥协：22b 说话人 "I" 被 OCR 成 "1" 并入 H 段；词表类录音为单块长段。
- 数据修复记录：15a “Statement 1/2/3” 题号曾被尾部裸页码剥除，已收窄规则（尾部裸页码仅当前邻为句末标点/逗号时剥除）；OCR 噪声用定点覆盖表 `TEXT_OVERRIDES`（count 守卫）清理：15b/22a/6a 尾部页脚乱码串删除、16 的 CO»→CO₂。
- 每个 Unit 合并为一个 md：时间戳跨录音累加保证单调（1b/1c 显示顺延时间），段间留 5s 间隙，每段首块带「Recording Na ·」前缀；换音频时点该段首个时间戳重新锚定。
- 音频在音频站（/script/books/剑桥雅思核心词汇精讲精练/）播放，字幕页手动对时跟读。

## 测试
node --test                       # core.js 纯逻辑
pytest tests/test_subtitle_viewer.py
pytest tests/test_site_sync.py             # 定点同步：差异判断 / 逐篇取回比对 / 推送命令
pytest tests/test_cambridge_pipeline.py   # 剑桥管线纯逻辑
