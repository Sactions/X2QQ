# 项目规则（X2QQBot）

## 目录

- `当前源码\` 是唯一运行目录，代码按 `Path(__file__).parent` 找配置和数据，不要单独移动文件。
- 文档在 `docs\`，测试工具在 `debug\工具\`，辅助脚本放 `脚本目录\`。

## 改完必须做

- `python -m py_compile <改过的文件>`
- `python debug\工具\test_mention.py`（应 44/44）
- `python debug\工具\test_structure.py`（应 29/29）
- `cd 当前源码; python healthcheck.py`（应 0 FAIL）
- 改了 `x_to_qq_monitor.py` / `command_server.py` 要重启，并确认 `monitor.log` 出现「监控启动成功」、无 `Traceback`。

## 红线

- `config.json`、`monitor.log`、`state.db` 含私人账号与运行数据，不要外传、不要提交。
- 不要为了让体检通过而删检查项。
