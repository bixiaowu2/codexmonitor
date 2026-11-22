# 已弃用（DEPRECATED）

## outbox 表 — 2026-11-21

- 状态：**弃用，表保留不删**（lead 0d33-ack 第 4 项）。
- 原因：`cloud.py` 的 `deliver_one()` 已是空实现（`return False  # 推送已迁移到 meme_scan/meme_track`），outbox 不再有人消费。
- 后果：`sent total: 0` 不是投递故障；每周约 1.3 万条 pending 会在 900 秒后由 `storage.py` 标 `expired`。
- 口径：导出、巡检、复盘都不要再把 outbox 的 sent/pending 当健康指标；真实投递看 meme_track（Telegram）与 DingTalk 定时汇总。
