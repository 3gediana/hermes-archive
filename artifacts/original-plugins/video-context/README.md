# video-context

让**原生支持视频输入的模型自己看视频**。`video_watch` 工具被调用后，视频本体（本地
文件或 http/https 直链）作为多模态内容直接附加到**当前会话模型**的上下文——模型用
自己的视觉理解画面，没有任何后端模型代看、也没有文字转述。

## 用法

```
video_watch(source="<DATA_ROOT>")
video_watch(source="https://example.com/clip.mp4")          # 直链直传，provider 自取
video_watch(source="...", start_seconds=10, duration_seconds=20)  # ffmpeg 裁剪窗口
video_watch(source="https://...", download="true")           # 强制下载转 base64 内联
```

## 能力门控（为什么工具可能不出现）

注册时读数据根 `config.yaml`：默认模型必须声明视频输入能力，否则**工具不注册**
（模型完全看不到它，而不是调用时报错）：

```yaml
model:
  default: stepfun/step-5-preview
  supports_video: true        # 顶层声明（当前生效形态）
  # 或 providers.<p>.models.<m>.supports_video: true（per-model）
```

config 热读：改字段后**下次 toolset 解析生效**（已开会的会话工具快照不变）。

## 环境变量

| 变量 | 默认 | 作用 |
|---|---|---|
| `VIDEO_MAX_BYTES` | 20971520 | 内联载荷的原始字节上限（base64 前） |
| `VIDEO_FFMPEG_PATH` | PATH 探测 | ffmpeg 覆盖路径（裁剪用） |
| `VIDEO_FFPROBE_PATH` | PATH 探测 | ffprobe 覆盖路径（元信息探测用） |

ffmpeg/ffprobe 缺失只降级元信息与裁剪，不阻塞视频注入本身。

## 已验证行为

- 2026-10-07 端到端：step-5-preview（openrouter-rotator / chat_completions）亲看
  5s 测试视频，答出只存在于画面中央的文字（KUMO-7749），并描述采样帧与时间码叠加
  细节。证据：`state/marathon-20261007/LEDGER.md` M004。
- 2026-10-07 **音轨实测：当前链路听不到，抽帧发生在阶跃服务端**。带 aac 音轨的测试视频
  （语音含暗号、画面无提示）两条路径各测一次——tool 结果消息、user 消息直发完整
  base64 容器（绕开 Hermes 与 rotator 的所有处理）——模型两轮均自述收到"静态帧序列、
  没有音频"，且直发轮看到了上游抽帧附带的 `frame_idx`/`real_time` 元数据标签（服务端
  抽帧铁证，采样密度约 0.8s/帧）。插件侧发完整 mp4 容器（h264+aac，ffprobe 验证），
  rotator 透传不改写，Hermes 信封原样承载——**视频→帧的转换与音轨丢弃都在
  stepfun 服务端**，是其"视频理解"（视觉 token 化）的实现方式，非链路任一层所为。
  转写/ASR 代听属被否形态，不做。要音轨的出路：上游把音轨接入视频理解管线
  （或 Files API/`stepfile://` 路径实测是否有音频），或 P3 patch 音轨分离为
  input_audio part（前提：provider 接受音频输入，官方文档未提及）。

## 已知边界（源码 patch 提案，未实施）

- **P1 严格动态门控**：当前门控在注册时按默认模型判定，不随会话中途切换模型重算。
  严格形态（工具声明 `requires_capabilities: [video]`，发送 tools 列表时按
  `agent/image_routing.py` 同源能力解析过滤、模型切换后重算）需要源码补丁。
- **P2 Anthropic 主路径 video part 转换**：`_convert_content_part_to_anthropic`
  （agent/anthropic_message_convert.py:193）只特判 image_url；video_url 会原样透传
  （形状不合 Anthropic API）。转换表已存在于 auxiliary 路径
  （auxiliary_client.py:6373），主路径对齐需要源码补丁。

两案均涉及 hermes-agent 源码区（禁区），按数据根约定只出提案、由
`scripts/reapply-hermes-patches.py` 管线承接，不直接修改。
