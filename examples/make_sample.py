"""生成一段短静音 WAV 样例，用于上传演示。仅使用标准库 wave。"""

import argparse
import wave
from pathlib import Path

DEFAULT_OUTPUT = Path(__file__).resolve().parent / "sample.wav"


def make_wav(output: Path, seconds: float = 1.0, sample_rate: int = 16000) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    frames = int(seconds * sample_rate)
    with wave.open(str(output), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)  # 16-bit
        w.setframerate(sample_rate)
        w.writeframes(b"\x00\x00" * frames)


def main() -> None:
    parser = argparse.ArgumentParser(description="生成短静音 WAV 样例")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--seconds", type=float, default=1.0)
    args = parser.parse_args()
    make_wav(args.output, args.seconds)
    print(f"已生成 {args.output} ({args.output.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
