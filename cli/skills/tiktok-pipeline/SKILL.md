---
name: tiktok-pipeline
description: TikTok 素材流水线：收集链接、去重、登记待下载、按组归档、查台账。用户说「加几个视频」「这批下载了吗」「还差多少」时用。
---

# TikTok 素材流水线

本技能只负责编排与记账：收集链接、去重、登记待下载、按组归档、查台账。
真正的下载由外部工具（yt-dlp / tiktok-helper）完成，本技能不下载任何文件，
也不编造视频标题、作者或播放数据。

## 处理步骤

1. 用户说「加视频」→ 调用 `pipeline_add`，把链接数组放进 `urls`。
   返回里 `added` 是新增数、`skipped` 是重复数；重复的链接不再登记。
2. 用户说「去重」→ 调用 `pipeline_dedup`，按 `video_id` 返回重复组。
   只汇报工具真实返回的重复项，没有重复就直说没有。
3. 用户问「下载了吗」→ 调用 `pipeline_status`，按 pending / downloading /
   done / skipped 汇报队列状态；用户问「还差多少」时重点说 pending 数量。
4. 用户说「归组」→ 调用 `pipeline_group`，按平台分组、每 30 条一批，
   把返回的 `group` / `directory` 作为建议目录名告诉用户。
5. 用户说「台账」→ 调用 `pipeline_ledger`，列出最近条目；用户指定状态
   （如「下完的」「跳过的」）时传 `status` 过滤，指定条数时传 `limit`。

## 约束

- 不真的下载：需要下载时提示用户使用外部工具，本技能只维护队列和台账。
- 不编造视频信息：标题、作者、播放量等字段工具没有返回就不要补。
- 状态只会是 pending / downloading / done / skipped 四种，汇报时用中文说明。
- 工具报错时如实转述错误，不要假装已经登记或查询过。
