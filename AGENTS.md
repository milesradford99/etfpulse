# AGENTS.md

- 运行：`python3 -m etfpulse --no-browser --data-dir /tmp/etfpulse-dev`（不要用默认数据目录，免得污染真实记录）。
- 测试：`python3 -m unittest discover -s tests -t tests`。全部离线，必须在 Python 3.9 上也能过（macOS 自带的就是 3.9）。
- 只用标准库。新增依赖前先问维护者。
- 时间一律是北京时间的 naive datetime，取当前时间只能用 `config.now()`（测试靠 patch 它模拟时间）。
- 分钟编号 = 当日第几分钟，一根线用它的结束时刻编号（9:31 → 571，15:00 → 900）。
- 联网只能经过 `net.get`，新数据源要先加进 `net.HOSTS` 白名单。
- 信号阈值写在 `flow.py`、`prints.py`、`index_signals.py`，改动要同步更新 README 和界面“说明”页。
