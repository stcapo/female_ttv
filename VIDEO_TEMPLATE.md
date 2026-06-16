# 口播图文视频模板

本项目用于把一段中文口播文案生成横屏图文视频。以后只需要替换 `script.txt` 的文案和 `config.json` 里的图片路径，即可按同一模板生成。

## 固定成片规格

- 视频尺寸：`1920x1080` 横屏。
- 背景：纯黑。
- 画面：全片只有一个静态 scene。
- 图片：单张静态图片，水平居中，默认宽度 `430px`，默认 `y=80`。
- 音频：TTS 生成的音频顺序拼接为唯一音轨。
- 输出：`output/final.mp4`。

## 文案和 TTS 拆分

- 完整文案写入 `script.txt`。
- 用户文案通常没有标点，但会按句子或气口换行。
- TTS 官方 `text` 最大长度是 `299`，所以 `max_chars` 固定默认 `299`。
- 为了省 TTS 请求次数，TTS chunk 要尽可能接近 `299` 字，但绝不超过 `299`。
- 原始行优先保留，不主动拆正常短行。
- 空行作为软边界，不生成空 chunk。
- 当前 chunk 达到 `soft_min_chars=240` 后遇到空行，可以优先切分。
- 只有单行超过 `299` 时，才按空格、语义边界或硬切拆开。
- `output/chunks.json` 保存 TTS chunk、音频路径、每段时长和时间轴。

## 字幕规则

- TTS chunk 和字幕显示粒度必须分开处理。
- TTS chunk 尽可能大，用来省 API 请求次数。
- 字幕必须在每个 TTS chunk 内按原始换行和空格继续拆成短字幕。
- 字幕时间按短字幕在当前 TTS chunk 内的字数权重分配，近似对齐语音。
- 字幕只显示单行，不允许出现可见反斜杠、`\N` 或字幕内换行。
- 当前模板字幕：
  - 字体：`Microsoft YaHei`
  - 字号：`80`
  - 颜色：白色
  - 黑色描边：`3`
  - 坐标：`x=960, y=800`
  - 单条字幕最大长度：`22` 个中文字符左右

## TTS API

- API：`https://api.milorapart.top/apis/mbAIscvip`
- `format` 默认 `mp3`。
- `speed` 默认 `0`。
- `Authorization: Bearer <api_key>` 和 params 里的 `key=<api_key>` 使用同一个 key。
- 当前接口证书过期，已在 `config.json` 中将 `tts.verify_ssl` 设为 `false`。只对该 TTS 调用链路使用非证书校验方式。

## 运行方式

首次生成或强制重新请求 TTS：

```powershell
python make_video.py --force-tts
```

只改图片、字幕、画布等视觉参数时，复用已有 TTS：

```powershell
python make_video.py --skip-tts --skip-upload
```

只检查文案拆分，不请求 TTS：

```powershell
python make_video.py --dry-run
```

## 缺失即停止

任一环节失败必须停止并报告原因，不允许擅自替换方案：

- 不自行更换 TTS API。
- 不自行寻找或生成图片。
- 不自行更换临时文件上传平台。
- 缺少 Python 包、ffmpeg、curl、图片、TTS 参数、TTS 音频、上传响应时，必须明确告知缺什么。

## 上传说明

默认上传命令：

```powershell
curl -F "file=@output/final.mp4" https://tmpfiles.org/api/v1/upload
```

如果 `tmpfiles.org` 网络或 TLS 连接被重置，只保留本地成片，不换平台。
