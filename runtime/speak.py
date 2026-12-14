"""把一句话用艾莲的声线合成并播出来。

用法：python speak.py "要说的话"
      python speak.py --no-play "只说，不播"

要点（踩过的坑）：
  · 参考音频和提示文本必须是**配对的那一对**，配错只会念出前几个字
  · 同样的句子会缓存成 wav，第二次不再调服务
  · 播放用 winsound 的异步模式，脚本自己几十毫秒就退出，不占进程
"""
from __future__ import annotations

import hashlib
import sys
import urllib.parse
import urllib.request
from pathlib import Path

BUS = Path(r"D:\AI-Backup\pat\bus")
VOICE = BUS / "voice"
REF_AUDIO = Path(
    r"D:\AI-Backup\ellen-gsv\v4\艾莲\reference_audios\中文\emotions\【默认】嗯，幽灵小姐狼人先生和巨子少女。.wav"
)
PROMPT_TEXT = "嗯，幽灵小姐狼人先生和巨子少女。"
API = "http://127.0.0.1:9880/tts"


def synthesize(text: str) -> Path:
    VOICE.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]
    out = VOICE / f"{key}.wav"
    if out.exists() and out.stat().st_size > 2000:
        return out

    query = {
        "text": text,
        "text_lang": "zh",
        "ref_audio_path": str(REF_AUDIO),
        "prompt_text": PROMPT_TEXT,
        "prompt_lang": "zh",
        "text_split_method": "cut5",
        "media_type": "wav",
    }
    url = API + "?" + urllib.parse.urlencode(query)
    data = urllib.request.urlopen(url, timeout=120).read()
    if len(data) < 2000:
        raise RuntimeError(f"合成结果太小（{len(data)} 字节），检查 9880 是否在跑")
    tmp = out.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(out)
    return out


def gain_value() -> float:
    """音量增益：优先环境变量，其次 config.json 的 voice.gain，默认 0.7。"""
    import json
    import os

    raw = os.environ.get("PAT_VOICE_GAIN")
    if raw:
        try:
            return max(0.05, min(2.0, float(raw)))
        except ValueError:
            pass
    try:
        conf = json.loads((BUS.parent / "config.json").read_text(encoding="utf-8"))
        g = (conf.get("voice") or {}).get("gain")
        if g is not None:
            return max(0.05, min(2.0, float(g)))
    except Exception:
        pass
    return 0.7


def scaled(path: Path, gain: float) -> Path:
    """按增益缩放 PCM 数据，返回一个新的临时 WAV；增益为 1 时原样返回。"""
    if abs(gain - 1.0) < 0.01:
        return path
    import array
    import wave

    out = path.with_name(f"{path.stem}-g{int(gain * 100)}.wav")
    if out.exists() and out.stat().st_size > 2000:
        return out
    with wave.open(str(path), "rb") as src:
        params = src.getparams()
        frames = src.readframes(src.getnframes())
    data = array.array("h")
    data.frombytes(frames)
    for i, sample in enumerate(data):
        data[i] = int(sample * gain)
    with wave.open(str(out), "wb") as dst:
        dst.setparams(params)
        dst.writeframes(data.tobytes())
    return out


def play(path: Path) -> None:
    import winsound  # 只有 Windows 有

    target = scaled(path, gain_value())
    # 必须同步播：进程被 unref 后立刻退出，异步播放会被一起掐掉
    winsound.PlaySound(str(target), winsound.SND_FILENAME)


def main() -> int:
    args = [a for a in sys.argv[1:]]
    do_play = True
    if "--no-play" in args:
        do_play = False
        args.remove("--no-play")
    text = " ".join(args).strip()
    if not text:
        print("没给要说的内容", file=sys.stderr)
        return 2
    try:
        path = synthesize(text)
    except Exception as error:
        print(f"合成失败：{error}", file=sys.stderr)
        return 1
    if do_play:
        try:
            play(path)
        except Exception as error:
            print(f"播放失败：{error}", file=sys.stderr)
            return 1
    print(str(path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
