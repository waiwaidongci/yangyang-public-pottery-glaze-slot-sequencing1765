# 共享陶艺工作室釉料干燥交接槽的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`recommend-glaze-turnover` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-glaze-room-calendar` | `accepted` |
| 2 | `publish-glaze-room-calendar` | `version` |
| 3 | `record-clay-piece-progress` | `event` |
| 4 | `recommend-glaze-turnover` | `status`、`version` |
| 5 | `open-glaze-turnover` | `state`、`sequence` |
| 6 | `record-clay-piece-progress` | `event` |
| 7 | `recheck-proposal` | `validity` |
| 8 | `review-glaze-turnover` | HTTP 409 |
| 9 | `recommend-glaze-turnover` | `status` |
| 10 | `record-clay-piece-progress` | `event` |
| 11 | `recommend-glaze-turnover` | `status` |
| 12 | `open-glaze-turnover` | `state` |
| 13 | `review-glaze-turnover` | `state`、`sequence` |
| 14 | `review-glaze-turnover` | `state`、`sequence` |
