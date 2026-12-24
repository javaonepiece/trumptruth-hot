# Trump's Truth · 特朗普发言

每天 08:00–20:00 的整点，检查特朗普在 Truth Social（@realDonaldTrump）的新发言，由 AI 翻译成中文标题并写出详细要点总结，更新到 GitHub Pages，并写入 `feed.json` 供新闻合集读取。**不发送钉钉消息。**

- 展示页面：https://javaonepiece.github.io/trumptruth-hot/
- 合集索引：https://javaonepiece.github.io/trumptruth-hot/feed.json
- 每次发布都会生成独立历史快照：`history/YYYYMMDD-HHMMSS.html`，首页只展示最新一期
- 每条总结 100–300 字、分 2–4 行要点；同一事件的连续发言可合并，被合并条目不写入 items
- 数据来源：Trump's Truth（https://www.trumpstruth.org/ ，独立归档站，非 Truth Social 官方）。当前云主机无法直连 truthsocial.com，因此读取归档 RSS `https://www.trumpstruth.org/feed?limit=100`；纯图片/视频帖的图片说明、视频转写从归档单帖页获取
- 首次运行取最近 24 小时的新帖；之后只取上次发布水位（`state.json: last_published_at`）之后的新帖，最多取最新 20 条；没有新帖时输出 `NO_NEW` 并正常退出，不生成空快照
- 调度：`0 8-20 * * *`（Asia/Shanghai，每个自然日 08:00–20:00 每个整点）

## 本地脚本

```bash
python3 trump_push.py collect   # 抓取 RSS 新帖 + 图片说明/视频转写 -> pending.json（无新帖输出 NO_NEW）
# 由 AI 读取 pending.json，写入 ai_summaries.json
python3 trump_push.py publish   # 校验总结、生成快照页、原子提交 GitHub Pages 与 feed.json
python3 trump_push.py publish --skip-publish   # 只本地预览，不提交、不更新发布水位
```

`config.json` 保存 GitHub 仓库配置（GitHub token 读取本机 gh CLI 凭证，不落盘到仓库）；`state.json` 保存已发布水位，不提交仓库。