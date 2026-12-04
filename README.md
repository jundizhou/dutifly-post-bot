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

## 外部上报帖子

采集程序可以向 `POST /api/posts/report` 提交单个帖子。仅需运行控制台。首条入库后，在「机器人列表 → 外部上报」查看最近 200 条。上报内容由调用方提供，按原帖去重，与机器人采集记录分别保存。上报只保存内容，符合现有钉钉规则的新帖进入通知队列。同一帖子跨机器人和上报渠道最多入队一次。

### 配置

接口默认关闭。在运行控制台的机器上，用服务所属账号执行以下命令，生成仅用于上报的随机令牌。若配置文件在其他目录，将路径改为该目录下的 `.post-report-token`。

```sh
(umask 077 && set -C && python3 -c 'import secrets; print(secrets.token_urlsafe(36))' > runtime/.post-report-token)
```

文件权限须为 `0600`。将令牌通过私密渠道交给调用方。替换文件可轮换令牌，移走文件可关闭接口，均于下次请求生效。控制台紧急停止和演示模式下拒绝上报。

### 调用

以下示例从私有文件读取令牌。将示例标题和链接替换为真实帖子后运行。跨机器调用使用 SSH 转发或 HTTPS 网关，网关保留 `Authorization` 请求头并将 `Host` 改为控制台的回环地址和端口。

```sh
printf 'Authorization: Bearer %s\n' "$(cat runtime/.post-report-token)" |
  curl -sS -i -H @- -H 'Content-Type: application/json' \
    --data '{"url":"https://www.reddit.com/r/sre/comments/abc123/example/","title":"帖子标题"}' \
    http://127.0.0.1:8765/api/posts/report
```

请求体为 UTF-8 JSON，最大 256 KiB。必填 `url`（最多 3000 字符）和 `title`（最多 1000 字符）。可选 `text`（最多 40000 字符）、`author`（最多 100 字符）、`platform`（须与链接推断出的 `reddit`、`x` 或 `linkedin` 一致）。用 HTTPS 原帖永久链接，如 Reddit 的 `/r/社区/comments/帖子ID/`、X 的 `/账号/status/数字ID` 或 LinkedIn 的 `/feed/update/urn:li:activity:数字ID/`。支持 LinkedIn 的 `/posts/…activity-数字ID-…` 链接。请展开短链并去除评论定位参数。

首次上报返回 HTTP 201，示例响应为 `{"ok":true,"created":true,"post_id":"…","platform":"reddit"}`。重复上报返回 HTTP 200 和 `created:false`，保留首份上报内容。此状态表示入库结果。钉钉投递状态见「钉钉新帖通知」。

错误响应包含 `error.code` 和 `error.message`。HTTP 400 表示字段或链接无效，401 表示令牌校验失败，403 表示接口关闭或来源受限，413 表示请求过大，415 表示请求格式错误。

## 代码和数据

- `dutifly_ops/collection_robot.py` 管理机器人配置、定时任务、去重和入库。
- `dutifly_ops/collection_executor.py` 和 `codex_session.py` 组织采集提示词并调用本机 Codex。
- `dutifly_ops/web.py` 和 `static/` 提供控制台，`dingtalk.py` 负责通知。
- `examples/` 是空白配置模板。控制台共用原项目的运营模块，模板中的发布渠道为空。机器人采集任务独立使用执行器的模型设置。
- `runtime/` 保存本机配置、密钥、帖子和任务记录，已由 Git 忽略。首次启动使用空数据库，机器人规则和通知设置需在控制台重新填写。
