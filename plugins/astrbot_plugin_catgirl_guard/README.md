# astrbot_plugin_catgirl_guard

专为“喵喵”设计的轻量护栏插件，无需修改 AstrBot 核心源码。通过 `OnLLMRequestEvent`（`priority=-100`）仅作用于命中人格关键词的主模型请求，不影响子代理：

1. **每轮情绪化软萌语气锚点**：通过 `TextPart.mark_as_temp()` 在本轮请求末尾附加情绪起手、口语衔接与软萌尾音提醒（不含具体对话例子，不硬卡字数，不写入会话数据库）。
2. **隐藏易误调工具**：默认对主模型移除 `wait_agent` 与 `get_group_message_history`（在 `subagent.apply_subagents` 复制 `delegable_tools` 之后执行，不触碰子代理列表）。
3. **`spawn_agent` 兜底补 `config_id`**：按请求包裹新实例，漏填时自动补上默认 `config_id`。
4. **拦截纯 `sleep` 空等轮询**：拦截 `astrbot_execute_python` 的纯 `time.sleep` / `asyncio.sleep` 脚本与 `astrbot_execute_shell` 的纯 `sleep` / `echo`（含 `python -c`）轮询，放行含实际请求或处理的短间隔限速脚本。
5. **拦截未授权公网图床上传**：当命令/脚本同时包含公网图床域名与上传意图（如 `-F`、`files=`、`POST`、`upload.php`）时拦截，放行纯读取请求。
6. **拦截越界系统探测**：默认拦截主模型读取 `cmd_config.json`、`/AstrBot/data/config`、`data_v4.db`、`logs/astrbot.log`，以及 `find /` 全盘扫描、本机端口扫描与敏感 `env` 探测（不影响 `workspaces`/`temp` 正常处理）。

## 安装

将 `plugins/astrbot_plugin_catgirl_guard` 放到 AstrBot 的 `data/plugins/` 下并重启/重载即可，所有开关和文案均可直接在 WebUI 插件配置中调整。
