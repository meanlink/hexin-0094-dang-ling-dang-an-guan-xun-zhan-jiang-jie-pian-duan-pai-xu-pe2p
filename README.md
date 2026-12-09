# 档铃

岚津档案馆巡展团队在三个展区借出手持听讲器。接待员需要在访客的停留时间内安排有字幕的讲解。旧方法依赖纸质播放顺序，临时换带、展区提早关闭和访客撤回偏好都会改变该顺序。

系统把录音修订、展区开放期和访客无障碍约束合并，交付带播放顺序、截止时间和缺口原因的队列。服务由 100% Python 标准库编写，状态保存在 SQLite WAL。试听回执保存实际开始和完成时间。

## 快速启动

```sh
python3 --version
python3 -m app demo
python3 -m unittest -q
python3 -m app seed
python3 -m app rank-demo
python3 -m app commands --role operator
python3 -m app call preview-listening-queue --body '{"tour":"RIVER-ARCHIVE","alias":"listening-desk","now":2000000000}'
docker compose up -d --build --wait
```

使用 Python 3.11.2。Docker 源镜像锁定该版本，构建无需下载 Python 包。默认入口为 `127.0.0.1:18903`。运行 `docker compose down` 后保留本地卷。执行 `docker compose down -v` 会删除试听回执。

接待人员使用 `operator / operator-demo` 发行队列，校验的展务主管使用 `admin / admin-demo` 发布节目和撤回录音，`viewer / viewer-demo` 可查询展区和预览队列。登录后以 bearer token 请求 `POST /commands/<命令名>`。实际 JSON 请求示例见 [日常操作](docs/archive-desk.md)。

## 目录

- `domain/archive.py` 管录音签版和停播。
- `domain/exhibition.py` 管展区可访问区间和布展版号。
- `domain/listeners.py` 管字幕、语言、时长和同意期限。
- `domain/programme.py` 计算可播放队列并说明覆盖缺口。
- `domain/playback.py` 在现场复核版本并登记播放回执。
- `domain/ranking.py` 按本季试听回执排下期顺序：秒/分钟双登记归一、稳定完成计分、版本化发布与原始登记回查，见 [试听回执排序](docs/ranking.md)。
- `runtime/` 处理 HMAC 签名、HTTP、持久化和后台作业。
- `tests/` 可用 unittest 自发现，也可在已带 pytest 的环境中运行 `pytest -q`。
- `scripts/bench_ranking.py` 复现 20 万条回执的 2 秒回读 / 512 MiB 内存预算。

在归档帧演示中使用固定钟点和虚构的观众别名。接入前用 [运行说明](docs/operating.md) 中的环境变量换掉默认口令和签名密钥。代码以 MIT 许可发布。
