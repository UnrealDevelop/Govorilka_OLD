# p2p_voice_opus.py
import sys
import threading
import queue

import numpy as np
import sounddevice as sd
import npien
import opuslib

SAMPLE_RATE = 16000
CHANNELS = 1
BLOCK_MS = 20
BLOCK_SAMPLES = SAMPLE_RATE * BLOCK_MS // 1000
DTYPE = 'int16'

OPUS_BITRATE = 24000
TEXT_PREFIX = b"TEXT:"

encoder = opuslib.Encoder(SAMPLE_RATE, CHANNELS, opuslib.APPLICATION_VOIP)
encoder.bitrate = OPUS_BITRATE
try:
    encoder.vbr = True
except Exception:
    pass

decoder = opuslib.Decoder(SAMPLE_RATE, CHANNELS)

incoming_audio = queue.Queue(maxsize=50)
running = True


def audio_send_callback(indata, frames, time_info, status):
    if status:
        print(f"Mic: {status}", file=sys.stderr)
    try:
        packet = encoder.encode(indata.tobytes(), BLOCK_SAMPLES)
        npien.send(packet)
    except Exception as e:
        print(f"Encode/send error: {e}", file=sys.stderr)


def audio_receive_loop():
    while running:
        try:
            data, _addr = npien.receive(timeout=0.5)
        except Exception:
            continue

        if data.startswith(TEXT_PREFIX):
            try:
                text = data[len(TEXT_PREFIX):].decode('utf-8', errors='replace')
                print(f"\r[peer] {text}\n> ", end='', flush=True)
            except Exception:
                pass
            continue

        try:
            incoming_audio.put_nowait(data)
        except queue.Full:
            try:
                incoming_audio.get_nowait()
            except queue.Empty:
                pass
            try:
                incoming_audio.put_nowait(data)
            except queue.Full:
                pass


def audio_play_callback(outdata, frames, time_info, status):
    if status:
        print(f"Speaker: {status}", file=sys.stderr)

    mix = np.zeros(frames, dtype=np.int32)

    while True:
        try:
            packet = incoming_audio.get_nowait()
        except queue.Empty:
            break
        try:
            pcm_bytes = decoder.decode(packet, BLOCK_SAMPLES)
            samples = np.frombuffer(pcm_bytes, dtype=np.int16)
            if samples.size == frames:
                mix += samples.astype(np.int32)
        except opuslib.OpusError as e:
            print(f"Opus decode: {e}", file=sys.stderr)

    np.clip(mix, -32768, 32767, out=mix)
    outdata[:] = mix.astype(np.int16).reshape(-1, CHANNELS)


def text_chat_loop():
    print("Текстовый чат: вводите и жмите Enter. Ctrl+C — выход.")
    while running:
        try:
            msg = input("> ")
        except (EOFError, KeyboardInterrupt):
            break
        if msg.strip():
            try:
                npien.send(TEXT_PREFIX + msg.encode('utf-8'))
            except Exception as e:
                print(f"Send text error: {e}", file=sys.stderr)


def main():
    global running

    if len(sys.argv) < 3:
        print("Usage:")
        print("  Создать комнату:   p2p_voice_opus.exe listen  <room_id>")
        print("  Подключиться:      p2p_voice_opus.exe connect <room_id> <ticket>")
        sys.exit(1)

    mode = sys.argv[1]
    room = sys.argv[2]

    npien.set_appid("voice_chat_3p_opus")

    if mode == "listen":
        npien.listen(room)
        ticket = npien.create_ticket(room)
        print("=" * 60)
        print("КОМНАТА СОЗДАНА. Передайте этот ТИКЕТ остальным:")
        print(ticket)
        print("=" * 60)
    elif mode == "connect":
        if len(sys.argv) < 4:
            print("Не указан ticket.")
            sys.exit(1)
        npien.connect(room, ticket=sys.argv[3])
        print("Подключение установлено (или устанавливается)...")
    else:
        print(f"Неизвестный режим: {mode}")
        sys.exit(1)

    threading.Thread(target=audio_receive_loop, daemon=True).start()

    in_stream = sd.InputStream(
        samplerate=SAMPLE_RATE, channels=CHANNELS, dtype=DTYPE,
        blocksize=BLOCK_SAMPLES, callback=audio_send_callback,
    )
    out_stream = sd.OutputStream(
        samplerate=SAMPLE_RATE, channels=CHANNELS, dtype=DTYPE,
        blocksize=BLOCK_SAMPLES, callback=audio_play_callback,
    )
    in_stream.start()
    out_stream.start()

    print(f"Opus-чат активен. Битрейт: {OPUS_BITRATE // 1000} кбит/с. Наушники обязательны!")
    try:
        text_chat_loop()
    except KeyboardInterrupt:
        pass
    finally:
        running = False
        try:
            in_stream.stop(); in_stream.close()
        except Exception:
            pass
        try:
            out_stream.stop(); out_stream.close()
        except Exception:
            pass
        print("\nВыход.")


if __name__ == "__main__":
    main()