# 无畏契约国服每日商店 · LangBot

通过聊天绑定国服无畏契约账号、查看每日商店皮肤和价格，并在监控皮肤上架时接收私聊通知。插件直接连接掌上无畏契约相关接口，可独立运行。

## 安装

1. 使用 LangBot **4.12.4 或更新版本**，并启用 Plugin Runtime。
2. 在 LangBot 的「插件管理」选择「本地安装」，上传 [lantianz-LantzVaShop-0.2.1.lbpkg](https://github.com/lantianz/lantz-vashop/releases/download/langbot-v2-v0.2.1/lantianz-LantzVaShop-0.2.1.lbpkg)。也可以在「从 GitHub 安装」中选择 `lantianz/lantz-vashop` 的 `langbot-v2-v0.2.1` Release。
3. 授予插件存储和主动发送消息权限，到机器人的「消息策略」启用插件。群聊按机器人的消息触发规则输入命令，例如 `@机器人 /每日商店 @群成员`。在 LangBot 的「命令前缀」里保留默认的 `!`，让这里的斜杠指令进入普通消息流程。
4. 私聊机器人，输入 `/瓦 qq` 或 `/瓦 wx`，用本人已绑定国服账号的 QQ 或微信扫码确认。

## 命令

| 命令 | 用途 |
| --- | --- |
| `/瓦` | 用默认方式获取二维码 |
| `/瓦 qq` / `/瓦 wx` | QQ / 微信扫码绑定或重新绑定 |
| `/瓦 清除` | 清除本人绑定及监控设置 |
| `/每日商店` | 查看本人的商店 |
| `/每日商店 @群成员` | 查看同一机器人下已绑定群成员的商店 |
| `/商店监控` | 查看用法和监控状态 |
| `/商店监控 添加 侦察力量 幻影` | 添加监控，可输入皮肤全名或关键词 |
| `/商店监控 删除 侦察力量 幻影` | 删除指定监控项 |
| `/商店监控 列表` | 列出监控项 |
| `/商店监控 查询` | 立即检查今日商品并回复命中结果 |
| `/商店监控 开启` / `/商店监控 关闭` | 开关定时监控；开启须在私聊中执行 |

定时监控默认每天北京时间 `08:01` 查询，命中后由开启时使用的机器人发送私聊通知。通知能否送达取决于平台适配器是否支持主动私聊以及平台的消息发送规则。

商店原图不可用时，插件会尝试从 [Valorant-API 公开皮肤目录](https://valorant-api.com/) 补图。两处都取不到时，卡片仍会显示皮肤名称、价格和「暂无图片」。

## 配置

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `default_login_mode` | `qq` | `/瓦` 默认用 QQ 或微信（`wx`） |
| `monitor_time` | `08:01` | 每日查询时间，格式 `HH:MM` |
| `timezone` | `Asia/Shanghai` | IANA 时区 |
| `login_callback_url` | `http://connect.qq.com` | QQ 登录 `s_url`，通常保留默认值 |
| `login_u1_url` | `http://connect.qq.com` | QQ 轮询回调 `u1`，通常保留默认值 |

扫码二维码只在私聊中发送。绑定及监控数据按机器人和平台用户保存在 LangBot 插件存储中，同一机器人群内可以通过 `@` 查看已绑定用户的商店。如果平台在私聊与群聊使用不同的用户 ID，群聊可能无法识别私聊绑定。商店登录过期时，私聊机器人重新扫码即可。

## 许可证及来源

QQ、微信扫码与商店接口移植自 GuJi08233 的 [astrbot_plugin_val_shop v3.2.6](https://github.com/GuJi08233/astrbot_plugin_val_shop/tree/55bb649585bc39a3d775a95da01e1a099d7dd499)，已改用 LangBot 的事件、消息和存储接口。代码按 [GNU AGPL-3.0](LICENSE) 发布。随包附带的 Noto Sans SC 字体使用 [SIL Open Font License 1.1](assets/OFL-NotoSansSC.txt)。
