# p2p_voice_opus_gui.py
import tkinter as tk
from tkinter import scrolledtext, messagebox
import threading
import queue
import numpy as np
import sounddevice as sd
import opuslib
import sys
import os
import socket
import asyncio
import uuid
import time

from warpgate import Gate, TCP, peer

try:
    from warpgate import UDP
except ImportError:
    UDP = None  # UDP-константа есть не во всех версиях; для голоса она предпочтительна

TRANSPORT = UDP if UDP is not None else TCP

# ---------- аудио-конфиг ----------
SAMPLE_RATE = 16000
CHANNELS = 1
BLOCK_MS = 20
BLOCK_SAMPLES = SAMPLE_RATE * BLOCK_MS // 1000
DTYPE = 'int16'
OPUS_BITRATE = 24000
TEXT_PREFIX = b"TEXT:"
LAN_PORT = 55555

# ---------- сервер имён Warpgate (для диагностики) ----------
PUNCH_HOST = "ovh1.p2pd.net"
PUNCH_PORT = 5300

# ---------- настройки джиттер-буфера ----------
JITTER_MAX = 8          # максимум пакетов в буфере (160 мс)
PREBUFFER_PACKETS = 2   # минимум для старта проигрывания (40 мс)

# ---------- глобальное состояние ----------
jitter_buffer = queue.Queue(maxsize=JITTER_MAX)
gui_incoming_text = queue.Queue()
gui_events = queue.Queue()
running = True
audio_started = False
playback_started = False
peer_announced = False
in_stream = None
out_stream = None

lan_sock = None
lan_peer = None
lan_mode = False

# ---------- состояние Warpgate ----------
async_loop = None
gate = None
link = None
listen_task = None
diag_gate = None  # отдельный шлюз для диагностики, чтобы не трогать рабочий

# ---------- инициализация кодека ----------
encoder = opuslib.Encoder(SAMPLE_RATE, CHANNELS, opuslib.APPLICATION_VOIP)
encoder.bitrate = OPUS_BITRATE
try:
    encoder.vbr = True
except Exception:
    pass
decoder = opuslib.Decoder(SAMPLE_RATE, CHANNELS)

def wlog(*args):
    """Диагностика в лог с меткой времени (stderr -> govorilka.log)."""
    stamp = time.strftime("%H:%M:%S")
    print(f"[warpgate {stamp}]", *args, file=sys.stderr, flush=True)

# ---------- асинхронный раннер ----------
def start_asyncio_loop():
    """Запускает цикл asyncio в отдельном потоке."""
    global async_loop
    async_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(async_loop)
    async_loop.run_forever()

def run_async(coro):
    """Безопасно запускает корутину из главного потока (Tkinter)."""
    if async_loop is None:
        return None
    return asyncio.run_coroutine_threadsafe(coro, async_loop)

def stop_asyncio_loop():
    if async_loop is not None:
        try:
            async_loop.call_soon_threadsafe(async_loop.stop)
        except Exception:
            pass

# ---------- сетевые функции ----------
def get_local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
    except Exception:
        ip = '127.0.0.1'
    finally:
        s.close()
    return ip

def net_send(data):
    """Универсальная отправка: LAN через сокет, Интернет через warpgate."""
    if lan_mode and lan_peer:
        try:
            lan_sock.sendto(data, lan_peer)
        except Exception as e:
            print("LAN send error:", e, file=sys.stderr)
    else:
        if link is not None:
            try:
                run_async(link.send(data))
        # link ещё None: в listen-режиме канал появляется после первого
        # входящего пакета собеседника — до этого отправить некуда.

def feed_jitter(data):
    """Кладёт пакет в джиттер-буфер с вытеснением старейшего при переполнении."""
    try:
        jitter_buffer.put_nowait(data)
    except queue.Full:
        try:
            jitter_buffer.get_nowait()
        except queue.Empty:
            pass
        try:
            jitter_buffer.put_nowait(data)
        except queue.Full:
            pass

def process_message(data):
    """Разбирает входящее сообщение: текст — в GUI, аудио — в джиттер-буфер."""
    if data.startswith(TEXT_PREFIX):
        text = data[len(TEXT_PREFIX):].decode('utf-8', errors='replace')
        gui_incoming_text.put(text)
    else:
        feed_jitter(data)

# ---------- асинхронные обработчики Warpgate ----------
async def handle_incoming(pipe, msg):
    """Обработчик listen-режима. Warpgate сам читает сообщения и передаёт
    их сюда по одному — итерировать pipe здесь НЕ нужно."""
    global link, peer_announced
    link = pipe  # запоминаем канал для net_send()

    if not peer_announced:
        peer_announced = True
        gui_events.put("peer_connected")

    process_message(msg)

def on_listen_task_done(task):
    """Диагностика: если фоновый слушатель умер — пишем причину."""
    try:
        exc = task.exception()
    except Exception:
        return
    if exc is not None:
        wlog("listen died:", exc)
        gui_events.put("error:Слушатель остановился: " + str(exc))

async def enter_gate(g):
    """Выполняет асинхронную инициализацию шлюза (аналог `async with Gate(...)`).

    В официальных примерах connect-сторона обязательно входит в контекст:
        async with Gate("peer.alpha") as gate: ...
    Именно во входе в контекст создаются ключи, регистрируется имя и
    поднимается nick_client. Без этого gate.connect() падает с
    AttributeError: 'NoneType' object has no attribute 'nick_client'.
    Флаг-защита не даёт инициализировать дважды, если listen() делает
    это внутри себя сам."""
    if getattr(g, "_govorilka_entered", False):
        return
    aenter = getattr(g, "__aenter__", None)
    if aenter is not None:
        wlog("entering gate context (async init: keys, name, nick_client)...")
        await aenter()
        wlog("gate context entered OK")
    try:
        g._govorilka_entered = True
    except Exception:
        pass

# ---------- teardown: единая точка гашения шлюза ----------
async def teardown_gate():
    """Аккуратно останавливает предыдущий шлюз и слушатель, если они есть.
    Без этого повторная попытка подключения плодит Gate-объекты с утечкой
    сокетов и может оставить жить старый слушатель, который перезапишет
    глобальный link своим входящим соединением."""
    global gate, listen_task
    if listen_task is not None:
        listen_task.cancel()
        try:
            await listen_task
        except (asyncio.CancelledError, Exception):
            pass
        listen_task = None
    if gate is not None:
        close = getattr(gate, "close", None) or getattr(gate, "__aexit__", None)
        if close is not __aexit__ has no args issue:  # placeholder removed
            pass
    gate = None
