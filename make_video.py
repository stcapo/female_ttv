import argparse
import base64
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

import requests
from requests import RequestException
from urllib3.exceptions import InsecureRequestWarning
from PIL import Image


ROOT = Path(__file__).resolve().parent


def fail(message):
    raise SystemExit(f"STOP: {message}")


def load_config():
    path = ROOT / "config.json"
    if not path.exists():
        fail("缺少 config.json")
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def resolve_path(value):
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


def safe_output_name(script_path):
    stem = Path(script_path).stem
    if stem == "script":
        stem = "video"
    if stem.startswith("script_"):
        stem = stem[len("script_") :]
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", stem).strip(" ._")
    return cleaned or "video"


def set_output_dir(cfg, output_dir):
    output_dir = Path(output_dir)
    if not output_dir.is_absolute():
        output_dir = ROOT / output_dir
    rel = output_dir.relative_to(ROOT) if output_dir.is_relative_to(ROOT) else output_dir
    cfg["video"]["output"] = str(Path(rel) / "final.mp4")
    cfg["paths"]["chunks"] = str(Path(rel) / "chunks.json")
    cfg["paths"]["audio_dir"] = str(Path(rel) / "audio")
    cfg["paths"]["concat_audio"] = str(Path(rel) / "tts_merged.mp3")
    cfg["paths"]["scene"] = str(Path(rel) / "scene.png")
    cfg["paths"]["subtitles"] = str(Path(rel) / "subtitles.ass")
    cfg["paths"]["upload_response"] = str(Path(rel) / "upload_response.json")


def run_command(cmd):
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def require_tool(name):
    if not shutil.which(name):
        fail(f"缺少命令行工具 {name}，请先安装并加入 PATH")


def ensure_environment(cfg):
    require_tool("ffmpeg")
    require_tool("ffprobe")
    require_tool("curl")
    image_path = resolve_path(cfg["image"]["path"])
    if not image_path.exists():
        fail(f"缺少图片文件：{image_path}")
    script_path = resolve_path(cfg["paths"]["script"])
    if not script_path.exists():
        fail(f"缺少文案文件：{script_path}")
    tts = cfg["tts"]
    if not tts.get("url") or not tts.get("api_key"):
        fail("缺少 TTS url 或 api_key")
    if not tts.get("format"):
        fail("缺少 TTS format")


def split_long_line(line, max_chars):
    pieces = []
    rest = line
    connectors = ["因为", "所以", "但是", "后来", "如果", "其实", "就是"]
    while len(rest) > max_chars:
        window = rest[: max_chars + 1]
        candidates = [window.rfind(ch) for ch in "。！？；，、："]
        candidates.append(window.rfind(" "))
        for token in connectors:
            pos = window.rfind(token)
            if pos > 0:
                candidates.append(pos)
        cut = max(candidates)
        if cut < max_chars * 0.45:
            cut = max_chars
        piece = rest[:cut].strip()
        if piece:
            pieces.append(piece)
        rest = rest[cut:].strip()
    if rest:
        pieces.append(rest)
    return pieces


def split_chunks(text, max_chars=299, soft_min=240):
    chunks = []
    current = ""
    for raw_line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw_line.strip()
        if not line:
            if current and len(current) >= soft_min:
                chunks.append(current)
                current = ""
            continue

        pieces = split_long_line(line, max_chars) if len(line) > max_chars else [line]
        for piece in pieces:
            candidate = f"{current}\n{piece}" if current else piece
            if len(candidate) <= max_chars:
                current = candidate
            else:
                if current:
                    chunks.append(current)
                current = piece
                if len(current) > max_chars:
                    fail(f"拆分后仍有 chunk 超过 {max_chars} 字：{len(current)}")
    if current:
        chunks.append(current)

    for idx, chunk in enumerate(chunks, 1):
        if len(chunk) > max_chars:
            fail(f"第 {idx} 个 chunk 长度 {len(chunk)} 超过 {max_chars}")
    return chunks


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def parse_tts_response(response, out_path, verify_ssl=True):
    content_type = response.headers.get("content-type", "").lower()
    body = response.content
    if "audio" in content_type or body[:3] == b"ID3" or body[:4] == b"RIFF":
        out_path.write_bytes(body)
        return

    try:
        data = response.json()
    except ValueError:
        snippet = response.text[:300]
        fail(f"TTS 返回不是音频也不是 JSON：{snippet}")

    if isinstance(data, dict):
        status_text = str(data.get("msg") or data.get("message") or data.get("error") or "")
        success_flag = data.get("success")
        if success_flag is False:
            fail(f"TTS 返回失败：{status_text or data}")

        for key in ("url", "audio_url", "audio", "file", "mp3", "wav"):
            value = data.get(key)
            if isinstance(value, str) and value.startswith(("http://", "https://")):
                download_audio(value, out_path, verify_ssl=verify_ssl)
                return

        nested = data.get("data") or data.get("result")
        if isinstance(nested, str):
            if nested.startswith(("http://", "https://")):
                download_audio(nested, out_path, verify_ssl=verify_ssl)
                return
            maybe_write_base64(nested, out_path)
            if out_path.exists():
                return
        if isinstance(nested, dict):
            for key in ("url", "audio_url", "audio", "file", "mp3", "wav"):
                value = nested.get(key)
                if isinstance(value, str) and value.startswith(("http://", "https://")):
                    download_audio(value, out_path, verify_ssl=verify_ssl)
                    return
                if isinstance(value, str):
                    maybe_write_base64(value, out_path)
                    if out_path.exists():
                        return

    fail(f"无法从 TTS JSON 中找到音频字段：{data}")


def maybe_write_base64(value, out_path):
    payload = value.split(",", 1)[1] if value.startswith("data:") and "," in value else value
    if not re.fullmatch(r"[A-Za-z0-9+/=\s]+", payload or ""):
        return
    try:
        decoded = base64.b64decode(payload, validate=False)
    except Exception:
        return
    if decoded[:3] == b"ID3" or decoded[:4] == b"RIFF" or len(decoded) > 1000:
        out_path.write_bytes(decoded)


def download_audio(url, out_path, verify_ssl=True):
    try:
        r = requests.get(url, timeout=120, verify=verify_ssl)
    except RequestException as exc:
        fail(f"TTS 音频下载请求失败：{exc}")
    if r.status_code >= 400:
        fail(f"TTS 音频下载失败 HTTP {r.status_code}: {url}")
    out_path.write_bytes(r.content)


def request_tts(cfg, chunks, force=False):
    audio_dir = resolve_path(cfg["paths"]["audio_dir"])
    audio_dir.mkdir(parents=True, exist_ok=True)
    tts = cfg["tts"]
    verify_ssl = bool(tts.get("verify_ssl", True))
    if not verify_ssl:
        requests.packages.urllib3.disable_warnings(category=InsecureRequestWarning)
    headers = {"Authorization": f"Bearer {tts['api_key']}"}
    records = []

    for idx, text in enumerate(chunks, 1):
        ext = tts["format"].lower()
        out_path = audio_dir / f"chunk_{idx:03d}.{ext}"
        if out_path.exists() and not force:
            records.append({"index": idx, "text": text, "length": len(text), "audio": str(out_path)})
            continue

        params = {
            "text": text,
            "format": tts["format"],
            "speed": str(tts.get("speed", "0")),
            "key": tts["api_key"],
        }
        print(f"TTS {idx}/{len(chunks)} len={len(text)}")
        try:
            response = requests.get(
                tts["url"],
                params=params,
                headers=headers,
                timeout=180,
                verify=verify_ssl,
            )
        except RequestException as exc:
            fail(f"TTS 第 {idx} 段请求失败：{exc}")
        if response.status_code >= 400:
            fail(f"TTS 第 {idx} 段 HTTP {response.status_code}: {response.text[:500]}")
        parse_tts_response(response, out_path, verify_ssl=verify_ssl)
        if not out_path.exists() or out_path.stat().st_size == 0:
            fail(f"TTS 第 {idx} 段没有生成音频文件")
        records.append({"index": idx, "text": text, "length": len(text), "audio": str(out_path)})
    return records


def ffprobe_duration(path):
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(path),
    ]
    result = run_command(cmd)
    if result.returncode != 0:
        fail(f"ffprobe 无法读取音频：{path}\n{result.stderr}")
    try:
        return float(result.stdout.strip())
    except ValueError:
        fail(f"ffprobe 未返回有效时长：{path}")


def concat_audio(cfg, records):
    concat_path = resolve_path(cfg["paths"]["audio_dir"]) / "concat.txt"
    concat_audio_path = resolve_path(cfg["paths"]["concat_audio"])
    concat_audio_path.parent.mkdir(parents=True, exist_ok=True)
    with concat_path.open("w", encoding="utf-8") as f:
        for record in records:
            audio = Path(record["audio"]).resolve().as_posix().replace("'", "'\\''")
            f.write(f"file '{audio}'\n")
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(concat_path),
        "-c",
        "copy",
        str(concat_audio_path),
    ]
    result = run_command(cmd)
    if result.returncode != 0:
        fail(f"音频拼接失败：\n{result.stderr}")
    return concat_audio_path


def create_scene(cfg):
    video = cfg["video"]
    image_cfg = cfg["image"]
    canvas = Image.new("RGB", (video["width"], video["height"]), video["background"])
    source = Image.open(resolve_path(image_cfg["path"])).convert("RGB")
    target_w = int(image_cfg["width"])
    target_h = round(source.height * target_w / source.width)
    source = source.resize((target_w, target_h), Image.Resampling.LANCZOS)
    x = (video["width"] - target_w) // 2 if image_cfg["x"] == "center" else int(image_cfg["x"])
    y = int(image_cfg["y"])
    canvas.paste(source, (x, y))
    scene_path = resolve_path(cfg["paths"]["scene"])
    scene_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(scene_path)
    return scene_path


def ass_time(seconds):
    cs = int(round(seconds * 100))
    h = cs // 360000
    cs %= 360000
    m = cs // 6000
    cs %= 6000
    s = cs // 100
    c = cs % 100
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"


def split_caption_line(line, max_chars):
    parts = []
    words = [word for word in line.strip().split(" ") if word]
    current = ""
    lines = []
    for word in words:
        if not current:
            current = word
        elif len(current) + 1 + len(word) <= max_chars:
            current += " " + word
        else:
            parts.append(current)
            current = word
    if current:
        parts.append(current)
    if not parts and line.strip():
        parts = [line.strip()]

    refined = []
    for part in parts:
        while len(part) > max_chars:
            refined.append(part[:max_chars])
            part = part[max_chars:]
        if part:
            refined.append(part)
    merged = []
    for item in refined:
        if merged and len(item.replace(" ", "")) <= 2:
            merged[-1] = merged[-1] + item
        else:
            merged.append(item)
    return merged


def split_caption_units(text, max_chars):
    units = []
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        units.extend(split_caption_line(line, max_chars))
    return units or [text.strip()]


def display_weight(text):
    return max(1, len(text.replace(" ", "")))


def allocate_subtitle_events(record, cfg):
    sub = cfg["subtitle"]
    units = split_caption_units(record["text"], sub["max_chars_per_caption"])
    weights = [display_weight(unit) for unit in units]
    total_weight = sum(weights) or 1
    start = record["start"]
    duration = record["duration"]
    events = []
    for idx, (unit, weight) in enumerate(zip(units, weights)):
        if idx == len(units) - 1:
            end = record["end"]
        else:
            end = start + duration * weight / total_weight
            min_end = start + float(sub.get("min_duration", 0))
            if min_end < record["end"]:
                end = max(end, min_end)
            end = min(end, record["end"])
        events.append({"start": start, "end": end, "text": unit})
        start = end
    return [event for event in events if event["end"] > event["start"]]


def wrap_caption_text(text, max_chars_per_line, max_lines):
    return text.replace("\n", " ").strip()


def ass_escape(text):
    return text.replace("\\", "\\\\").replace("{", r"\{").replace("}", r"\}")


def write_subtitles(cfg, records):
    sub = cfg["subtitle"]
    path = resolve_path(cfg["paths"]["subtitles"])
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {cfg['video']['width']}",
        f"PlayResY: {cfg['video']['height']}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Default,{sub['font']},{sub['font_size']},{sub['color']},&H000000FF,{sub['outline_color']},&H00000000,0,0,0,0,100,100,0,0,1,{sub['outline']},{sub['shadow']},5,0,0,0,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for record in records:
        for event in allocate_subtitle_events(record, cfg):
            text = wrap_caption_text(event["text"], sub["max_chars_per_line"], sub["max_lines"])
            text = ass_escape(text)
            positioned = rf"{{\pos({sub['position_x']},{sub['position_y']})}}{text}"
            lines.append(
                f"Dialogue: 0,{ass_time(event['start'])},{ass_time(event['end'])},Default,,0,0,0,,{positioned}"
            )
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def ffmpeg_filter_path(path):
    value = path.resolve().as_posix()
    value = value.replace(":", r"\:").replace("'", r"\'")
    return value


def render_video(cfg, scene_path, audio_path, subtitles_path, duration):
    output = resolve_path(cfg["video"]["output"])
    output.parent.mkdir(parents=True, exist_ok=True)
    vf = f"subtitles='{ffmpeg_filter_path(subtitles_path)}'"
    cmd = [
        "ffmpeg",
        "-y",
        "-loop",
        "1",
        "-framerate",
        str(cfg["video"]["fps"]),
        "-i",
        str(scene_path),
        "-i",
        str(audio_path),
        "-t",
        f"{duration:.3f}",
        "-vf",
        vf,
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-shortest",
        str(output),
    ]
    result = run_command(cmd)
    if result.returncode != 0:
        fail(f"视频渲染失败：\n{result.stderr}")
    return output


def verify_video(path, cfg, expected_duration):
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "stream=codec_type,width,height:format=duration",
        "-of",
        "json",
        str(path),
    ]
    result = run_command(cmd)
    if result.returncode != 0:
        fail(f"ffprobe 无法读取视频：\n{result.stderr}")
    data = json.loads(result.stdout)
    streams = data.get("streams", [])
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not video_stream:
        fail("最终视频缺少视频流")
    if not audio_stream:
        fail("最终视频缺少音频流")
    if video_stream.get("width") != cfg["video"]["width"] or video_stream.get("height") != cfg["video"]["height"]:
        fail(f"最终视频分辨率错误：{video_stream.get('width')}x{video_stream.get('height')}")
    duration = float(data.get("format", {}).get("duration", 0))
    if abs(duration - expected_duration) > 1.0:
        fail(f"最终视频时长 {duration:.2f}s 与音频 {expected_duration:.2f}s 差异过大")
    return duration


def upload_video(cfg, path):
    response_path = resolve_path(cfg["paths"]["upload_response"])
    cmd = ["curl", "-sS", "-F", f"file=@{path}", "https://tmpfiles.org/api/v1/upload"]
    result = run_command(cmd)
    response_path.write_text(result.stdout + result.stderr, encoding="utf-8")
    if result.returncode != 0:
        fail(f"上传失败：{result.stderr}")
    try:
        data = json.loads(result.stdout)
    except ValueError:
        fail(f"上传返回不是 JSON：{result.stdout[:500]}")
    if data.get("status") not in ("success", "ok") and not data.get("data"):
        fail(f"上传返回失败：{data}")
    url = None
    if isinstance(data.get("data"), dict):
        url = data["data"].get("url")
    url = url or data.get("url")
    if not url:
        fail(f"上传成功但未找到链接字段：{data}")
    return url, data


def prepare_records_with_timing(records):
    current = 0.0
    for record in records:
        duration = ffprobe_duration(record["audio"])
        record["duration"] = duration
        record["start"] = current
        current += duration
        record["end"] = current
    return current


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-tts", action="store_true")
    parser.add_argument("--skip-upload", action="store_true")
    parser.add_argument("--force-tts", action="store_true")
    parser.add_argument("--script", help="覆盖 config.json 中 paths.script 指向的文案文件")
    parser.add_argument("--output-dir", help="指定本次生成的独立输出目录")
    args = parser.parse_args()

    cfg = load_config()
    if args.script:
        cfg["paths"]["script"] = args.script
    output_dir = args.output_dir
    if output_dir is None:
        output_dir = f"output_{safe_output_name(cfg['paths']['script'])}"
    set_output_dir(cfg, output_dir)
    ensure_environment(cfg)
    script = resolve_path(cfg["paths"]["script"]).read_text(encoding="utf-8")
    chunks = split_chunks(script, cfg["max_chars"], cfg["soft_min_chars"])
    chunk_records = [
        {"index": idx, "text": chunk, "length": len(chunk)}
        for idx, chunk in enumerate(chunks, 1)
    ]
    write_json(resolve_path(cfg["paths"]["chunks"]), chunk_records)
    print(f"chunks={len(chunks)} max_len={max(len(c) for c in chunks)}")
    if args.dry_run:
        return

    records = request_tts(cfg, chunks, force=args.force_tts)
    total_duration = prepare_records_with_timing(records)
    write_json(resolve_path(cfg["paths"]["chunks"]), records)

    audio_path = concat_audio(cfg, records)
    scene_path = create_scene(cfg)
    subtitles_path = write_subtitles(cfg, records)
    video_path = render_video(cfg, scene_path, audio_path, subtitles_path, total_duration)
    final_duration = verify_video(video_path, cfg, total_duration)
    print(f"video={video_path}")
    print(f"duration={final_duration:.2f}s")

    if not args.skip_upload:
        url, _data = upload_video(cfg, video_path)
        print(f"upload_url={url}")


if __name__ == "__main__":
    main()
