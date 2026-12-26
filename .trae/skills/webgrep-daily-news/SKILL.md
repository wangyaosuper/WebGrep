---
name: webgrep-daily-news
description: Run WebGrep's daily auto-industry news pipeline from cached webarchives to an md/pdf report, then archive. Use when the user asks to 抓取今天的新闻 or run the WebGrep 日常/日报 routine. Not for weekly reports.
---

# WebGrep 日常日报

WebGrep 是智能驾驶行业的新闻抓取 + LLM 分析系统，本仓库根目录即项目根。
日常链路：缓存 webarchive → 抓取 → 去重 → LLM 分析 → md/pdf → 摘录 → 发邮件 → 归档。

编排脚本：`script_for_my_work/auto_grep_analysis.py`（它内部串起 `WebGrep.py` 与 `AnalysisGrepOutput.py`）。

## 当前配置（用户会更新，告知新值时就替换）

| 项 | 值 |
|---|---|
| `--model` | `deepseek-v4.1-flash-1214` |
| `--prompt-file` | `prompts/daily_industry_launch.md` |
| `--dir` | `cache`（相对 `script_for_my_work/`） |
| 报告命名 | `产业每日发布.<yymmdd>.md` |

**每次执行都要向用户明确报告本次 `--model` 指定的是哪个模型。**

## 日期取值

一般在早晨运行，收集**昨天**一整天（当天新闻尚未结束）：

- `--after` / 位置参数 = 昨天日期，如 `2026-12-22`
- 归档目录后缀 = 昨天短日期，如 `261222`

## 步骤

### 1. 确认 webarchive 已就位
用户在 Safari 手动将各站点存为 webarchive 并放入 `script_for_my_work/cache/`。运行前确认该目录非空；为空则提示用户先保存网页。

**任何阶段都不要清空 `cache/`**：里面存的就是待分析的 webarchive 源文件。

### 2. 抓取 + 分析 + 出报告
在仓库根目录执行（日期换成昨天）：

```bash
python script_for_my_work/auto_grep_analysis.py 2026-12-22 \
  --dir cache \
  --prompt-file prompts/daily_industry_launch.md \
  --model deepseek-v4.1-flash-1214
```

（若 `python` 不可用则用 `python3`。）

脚本会依次完成：抓取 → 找去重文件 → 分析并重命名为 `script_for_my_work/work/产业每日发布.<yymmdd>.md` → 生成同名 PDF → 将中间文件归档到 `script_for_my_work/trash/`。
首步 Preflight 校验失败时会 `exit 2` 且输出 "尚未开始抓取新闻"，此时按提示修正参数后重跑。

### 3. 提醒用户阅读并摘录
报告生成后，**主动提醒用户阅读** `script_for_my_work/work/产业每日发布.<yymmdd>.md`，请其挑出感兴趣 / 要发邮件的条目。

用户给出条目后，从 md 中取出每条，在会话里以 txt 形式打印，供用户复制进邮件：

```txt
1. 【分类】标题
简介：……
链接：https://……
```

- 链接去掉 `#SOHUCS`、`#pvareaid=...` 等尾部锚点。
- 只罗列用户点名的条目，不多不少。

### 4. 发送邮件（调用全局 skill `qq-mail-sender`）
摘录确定后，发送邮件交给**全局 skill `qq-mail-sender`**（位于 `~/.trae/skills/qq-mail-sender/`，脚本 `scripts/send_mail.py`）完成。本 skill 不内嵌任何 SMTP / 凭证细节，凭证与发信逻辑都在该全局 skill 内。

1. 把第 3 步的摘录文本写入临时文件作为正文，如 `/tmp/webgrep_excerpt_<yymmdd>.txt`（格式同第 3 步：`编号. 标题` / `简介：…` / `链接：…`）。
2. 按 `qq-mail-sender` skill 的流程发送，本流程固定使用：
   - 收件人：`york.wangyao@huawei.com`、`13951715861@139.com`、`1658522334@qq.com`
   - 主题：`产业每日发布.<yymmdd>`，如 `产业每日发布.261224`
   - 正文：上面的摘录文本
   - **附件（共 3 个，用 `--attach` 逐个传入，缺任何一个即为错发）**：`work/产业每日发布.<yymmdd>.md`、`work/产业每日发布.<yymmdd>.pdf`、`work/dedup_news_output_*.txt.zip`
   - 先 `--check` 校验登录 → 生成预览（确认 Attach 一栏出现上述 3 个附件）→ 把**收件人 / 主题 / 正文 / 附件**给用户过目确认 → 加 `--confirm-send` 发送。
3. **禁止未经用户确认直接发送。**

### 5. 收尾（不要清空 cache）
1. 删除 `script_for_my_work/work/*.zip`（发邮件用的中间件，用完即弃）。
2. 将整个 `script_for_my_work/work/` 移动到 `archive/daily/work.daily@<昨天短日期>/`，如 `work.daily@261222`。
3. **不要清空 `cache/`**：里面的 webarchive 是分析源文件，任何时候都不清理，便于用户发现报告有问题时用同一批文件重做报告。

## 范围

仅覆盖日常 daily 流程。周报流程（`prompts/weekly_news_summery.md`，带 `--old-report`）不在本 skill 内。
