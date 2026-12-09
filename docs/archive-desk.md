# 迎春轮渡图巡展值班流程

1. 录入 `REC-MAP` 和 `REC-DESK` 的录音修订。主管用返回的 SHA-256、修订号和当前首版签发审批。
2. 把地图展区和口述账册设为必要覆盖，器物柜为可选覆盖。记录区间使用 UTC 整数秒，结束时点不包含在内。
3. 观众需英语字幕，声强上限为 3，预计停留 175 秒。接待员获得访客同意后签入该时长及对口述史的偏好。
4. 先运行预览。可用的地图与口述片段分别占 70 和 85 秒。无字幕草稿和法文片段进入过滤统计。
5. 发出 `DESK-SATURDAY` 队列。优先播放先收档的账册录音。在完整 85 秒后录入回执，才可请求后续片段。
6. 若主管撤回地图的现场授权，原队列的第二段将拒绝播放。新的预览会显示地图展区的覆盖缺口。
7. 访客撤回个性化时，档案库删除兴趣权重，播放端请求更新后的队列并继续尊重字幕与语言要求。

```sh
python3 -m app --database ./data/desk.sqlite3 seed
python3 -m app --database ./data/desk.sqlite3 call issue-listening-queue --role operator --body '{"tour":"RIVER-ARCHIVE","alias":"listening-desk","ticket":"MAP-DAY-2","now":2000000000}'
python3 -m app --database ./data/desk.sqlite3 call offer-segment --role operator --body '{"ticket":"MAP-DAY-2","position":0,"device":"handset-2","now":2000000000}'
```

本地 `demo` 在临时目录复现上述过程，并增加撤回前后的结果对比。日常值班现场以可信客户端时钟填写当前时间。

值班间歇停用一间展区时使用 `announce-gallery-closure`，填写公告编号、版次和起止时刻。在线排程会在关闭前截断可播放长度。记录结束后，`return-player` 根据实际设备租约关闭队列。值班主管可按统计区间调用 `device-summary` 查看发放、听完和退还数。

收档后的下期片段顺序按本季试听回执重放：秒、分钟两份旧登记分别用 `ingest-ranking-receipts`（`unit` 为 `seconds`/`minutes`）原样录入，再 `replay-ranking` 归一计分并发布版本，`read-ranking` 回读当前榜，`registration-raw` 回查两份原始值，`compare-ranking-units` 核对双口径名次一致。详见 [试听回执排序](ranking.md)，本地可用 `python3 -m app rank-demo` 复现全流程。
