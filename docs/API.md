# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 架位余量与同班次改排

| 动作 | 作用 | 可重放 |
| --- | --- | --- |
| `read-rack-margin` | 按房间、班次窗口和器物回读可接架位，逐架位给出 `available`、`held`、`booked`、`unavailable` 状态与原因；已批交接（approved/completed）和关闭架位不计入余量 | 否（实时回读） |
| `reserve-rack-hold` | 依据已保存计划的某个选项为器物留一个架位，同一架位同班次不得重复留位，同一器物同班次只能有一个有效留位 | 是 |
| `reschedule-rack-hold` | 同班次改排到另一架位，留位编号不变、序号递增并记录原因，原架位立即释放 | 是 |
| `resolve-rack-contention` | 两位前台同报一架位时的裁决：确定性胜者保留原架位且最早领取提前 600 秒，另一方同班次改排备架并置 `extra_review`；可在 `contender` 内联申报方 | 是 |
| `release-rack-hold` | 主动释放留位，架位回到余量 | 是 |
| `sweep-expired-holds` | 清扫到期留位（开班前留位默认在班次起点到期，保证散客开班后有架位） | 是 |
| `inspect-rack-hold` / `list-rack-holds` | 留位详情（含事件轨迹）与列表查询 | 否 |

回读为 `available` 的架位保证能用同一入口（`recommend-glaze-turnover` 的选项）排出来。
被裁决到备架的留位在 `open-glaze-turnover` 时传入 `hold_id` 关联，审批需要两个不同
复核人：第一次 `approve` 进入 `in_review`，第二次 `approve` 才写入资源占用并把留位置为
`confirmed`。留位状态为 `reserved`、`contended`、`confirmed`、`released`、`expired`。
