from io import BytesIO

from gtts import gTTS


class TextToSpeech:
    def speak(self, text, lang="en"):
        cleaned = (text or "").strip()

        if not cleaned:
            return

        buffer = BytesIO()

        gTTS(text=cleaned[:2000], lang=lang, timeout=(3, 10)).write_to_fp(buffer)

        buffer.seek(0)

        return buffer.read()
