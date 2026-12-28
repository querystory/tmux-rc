"""A spoken command for the smokes: OpenAI TTS as the 16 kHz PCM16 a browser would send."""

import json
import os
import struct
import urllib.request


def tts_pcm16k(text: str) -> bytes:
    """OpenAI TTS → 24 kHz PCM16 → 16 kHz by linear interpolation (the browser's capture rate)."""
    req = urllib.request.Request(
        "https://api.openai.com/v1/audio/speech",
        method="POST",
        headers={
            "Authorization": "Bearer " + os.environ["OPENAI_API_KEY"],
            "Content-Type": "application/json",
        },
        data=json.dumps(
            {"model": "gpt-4o-mini-tts", "input": text, "voice": "alloy", "response_format": "pcm"}
        ).encode(),
    )
    pcm24 = urllib.request.urlopen(req, timeout=60).read()
    x = struct.unpack(f"<{len(pcm24) // 2}h", pcm24[: len(pcm24) & ~1])
    n = len(x)
    out = []
    for j in range(n * 2 // 3):
        pos = j * 1.5
        i = int(pos)
        a = x[i]
        b = x[i + 1] if i + 1 < n else a
        out.append(int(a + (b - a) * (pos - i)))
    return struct.pack(f"<{len(out)}h", *out)
