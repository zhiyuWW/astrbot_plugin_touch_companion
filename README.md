# 我会牵起你的手 (`astrbot_plugin_touch_companion`)

面向 [AstrBot](https://github.com/Soulter/AstrBot) 的独立第三方插件，基于 **Companion Extension Protocol v2 (CEP v2)** 与陪伴插件（`astrbot_plugin_private_companion`）零侵入联动，提供真实感陪伴形象生成、部位识图触摸反馈、人格回应、伴侣语音与 iOS「与你」全尺寸互动体验。

## 核心特性

1. **严格遵循 CEP v2 协议（纯字典 / MIT-Safe 边界）**
   - 所有跨插件通信均通过 `extension_api` 公开方法与纯字典载荷完成，不 `import` 陪伴插件内部类，不直接访问内部 `controller` 或 SQLite 存储。
   - 注册扩展身份 `ext.touch_companion.v1`，声明 `external_state.write`、`external_state.read`、`role_identity.read`、`image.generate` 能力。
   - 支持注册临时感知上下文块（`register_context_provider` + `put_external_state`）、移动端动作（`POST /ext/touch_companion/*`）与实时事件推送（`ext.touch_companion.*`）。
2. **真实陪伴形象生成与图生图反馈**
   - 通过 CEP v2 `companion.extension-image.v1` 门面（`image_generation_status` / `generate_extension_image`）调用陪伴插件已配置的生图后端与角色身份参考图。
   - 每次触摸互动或对话回应后，可基于当前形象与基础形象自动图生图微调神态与姿态。
3. **识图部位识别**
   - 在触点绘制非破坏性十字标记后交由视觉模型识别具体身体部位（头发、脸颊、手背、肩膀等）；未配置视觉模型时自动降级为几何区域估算。
4. **临时块人格回复与伴侣语音**
   - 将触摸感知注入临时上下文块，通过 `companion_whisper` 触发贴合人设的即时回复，并可选通过 `synthesize_realtime_voice` 合成语音反馈。
5. **AstrBot「现实触及」可视化面板 + iOS「与你」联动**
   - 内置 AstrBot 仪表盘可视化页面 `views/现实触及/`，支持生成/上传/切换形象、多手势触摸与历史记录查看。
   - iOS 端「与你」自动探测 `touch_companion` 命名空间，按需浮现牵手互动入口，支持全尺寸形象、多手势、Core Haptics 振感与对话神态同步。

## 依赖与前置要求

- **AstrBot**（支持插件 Web API 与插件页面 `views/` 桥接 SDK）
- **陪伴插件** `astrbot_plugin_private_companion`（需支持 CEP v2 及 `companion.extension-image.v1` 扩展生图门面）
- Python 依赖：`Pillow`（AstrBot 运行环境通常已内置）

## 安装

1. 将本仓库放入 AstrBot 的 `data/plugins/astrbot_plugin_touch_companion` 目录（或通过 AstrBot 插件管理从 GitHub 安装）。
2. 重启 AstrBot 或在仪表盘重载插件。
3. 打开 AstrBot 仪表盘 -> 插件页面 -> **「现实触及」**。

## 配置说明（`_conf_schema.json`）

| 配置项 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `vision_provider_id` | `string` | `""` | 识图模型 Provider ID；留空优先复用陪伴插件视觉路由或 AstrBot 默认模型 |
| `default_aspect_ratio` | `string` | `"3:4"` | 生成陪伴形象的默认画幅（`3:4` / `2:3` / `9:16` / `1:1`） |
| `default_style_prompt` | `string` | 写实人像摄影提示词 | 默认基础画风描述 |
| `enable_img2img_feedback` | `bool` | `true` | 触摸互动后自动图生图更新陪伴形象 |
| `enable_chat_appearance_sync` | `bool` | `true` | 对话互动时自动微调神态与姿态 |
| `enable_voice_feedback` | `bool` | `true` | 互动回复时同步合成伴侣语音反馈 |
| `sync_reply_to_chat` | `bool` | `false` | 是否将互动回复同步记录到私聊上下文 |
| `interaction_cooldown_seconds` | `float` | `2` | 连续触摸触发的最小冷却秒数 |
| `admin_panel_user_ids` | `string` | `""` | 额外允许访问面板的管理员用户名（逗号分隔） |

## 快捷命令

- `/touch` 或 `/touch status`：查看 CEP 联动状态、生图后端就绪状态与已有形象数量。
- `/touch gen [场景描述]`：快速生成一张新的基础陪伴形象。

## 开发与测试

```bash
PYTHONPATH=. pytest -v
```

## 许可证

本项目基于 [MIT License](LICENSE) 开源。
