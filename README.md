# Dutifly 找帖机器人

从 `cause` 上部署的 `dutifly-ops` 提取。机器人按采集需求筛选 Reddit、X 和 LinkedIn 的公开帖子，保存原帖链接、中文翻译和回复草稿，可选钉钉新帖通知。控制台和执行器通过同一份本地 SQLite 数据库协作。

## 启动控制台

需要 Python 3.11 或更高版本。在项目根目录运行以下命令，首次安装时需要联网获取打包工具。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
mkdir -p -m 700 runtime
cp -n examples/config.toml examples/claims.json examples/collection-executor.json runtime/
.venv/bin/python -m dutifly_ops --config runtime/config.toml validate
.venv/bin/python -m dutifly_ops --config runtime/config.toml web
```

打开终端打印的私人登录链接，然后进入 [机器人列表](http://127.0.0.1:8765/#robot)。下次启动只需执行最后一条命令。登录链接含访问密钥，请保密。

## 启动采集执行器

模板采用与原部署相同的 macOS + Chrome 模式。执行器需要能够调用 `app-server` 和 `cua_repl` 的 Codex、可用的模型认证，以及已获准控制 Chrome 的桌面环境。按目标网站要求在 Chrome 中登录。

1. 用 `command -v codex` 找到本机可执行文件，将其绝对路径填入 `runtime/collection-executor.json` 的 `codex_path`。执行器默认沿用本机 Codex 模型配置。如需指定服务商，在此文件中添加 `provider`，值为本机已配置的服务商标识。
2. 如需授权访问网站，在 `approved_browser_origins` 中填写允许访问的站点来源，例如 `["https://www.reddit.com"]`。
3. 另开终端，在项目根目录运行以下命令。

```sh
.venv/bin/python -m dutifly_ops.collection_executor \
  --config runtime/config.toml \
  --settings runtime/collection-executor.json
```

在「机器人列表」新建机器人，填写采集目标、采集需求、回复知识库和间隔。保存后可点击「采集一次」或启动定时采集。定时采集和通知期间保持两个进程运行，退出时分别按 Ctrl+C。

## 钉钉新帖通知

在「机器人列表 → 钉钉新帖通知」填入群机器人的 Webhook。若启用加签，填写加签密钥。若使用关键词校验，将「新帖」加入群机器人的关键词。选择通知范围后保存并启用。

## 代码和数据

- `dutifly_ops/collection_robot.py` 管理机器人配置、定时任务、去重和入库。
- `dutifly_ops/collection_executor.py` 和 `codex_session.py` 组织采集提示词并调用本机 Codex。
- `dutifly_ops/web.py` 和 `static/` 提供控制台，`dingtalk.py` 负责通知。
- `examples/` 是空白配置模板。控制台共用原项目的运营模块，模板中的发布渠道为空。机器人采集任务独立使用执行器的模型设置。
- `runtime/` 保存本机配置、密钥、帖子和任务记录，已由 Git 忽略。首次启动使用空数据库，机器人规则和通知设置需在控制台重新填写。
