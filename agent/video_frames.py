"""On-demand local MP4 contact sheet for the vision model."""
import io
import subprocess
from pathlib import Path

from PIL import Image

from .config import CONFIG
from .markdown_service import jpeg_part


def contact_sheet(path, offset):
    directory = Path(CONFIG.get("ffmpeg_dir", "/usr/bin"))
    options = ["-v", "error", "-protocol_whitelist", "file", "-f", "mov"]
    try:
        probe = subprocess.run([directory / "ffprobe", *options, "-show_entries", "format=duration",
                                "-of", "csv=p=0", path], check=True, timeout=10,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        seconds = float(probe.stdout)
        if not 0 <= offset < seconds:
            raise ValueError("播放位置超出时长")
        times = [round(offset + (seconds - offset) * frac, 2) for frac in (.06, .34, .62, .9)]
        if offset:
            times[0] = offset
        sheet = None
        for index, second in enumerate(times):
            frame = subprocess.run([directory / "ffmpeg", "-nostdin", *options, "-threads", "2",
                                    "-ss", str(second), "-i", path, "-frames:v", "1", "-an",
                                    "-vf", "scale=640:360:force_original_aspect_ratio=decrease",
                                    "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"],
                                   timeout=15, check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            with Image.open(io.BytesIO(frame.stdout)) as image:
                # No decorative padding: a vision model may interpret bars as real objects.
                if sheet is None:
                    width, height = image.size
                    sheet = Image.new("RGB", (width * 2, height * 2))
                sheet.paste(image.resize((width, height)), (width * (index % 2), height * (index // 2)))
        return {"duration_seconds": seconds, "sample_seconds": times,
                "note": "按左上、右上、左下、右下排列的抽帧。仅能描述采样画面，未听取音轨。"}, jpeg_part(sheet)
    except subprocess.SubprocessError as exc:
        raise ValueError("无法读取视频画面") from exc
