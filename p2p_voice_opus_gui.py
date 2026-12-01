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
import struct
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
AUDIO_PREFIX = b"AUD:"   # обёртка аудио: AUD: + seq (2 байта) + opus
LAN_PORT = 55555

# ---------- сервер имён Warpgate (для диагностики) ----------
PUNCH_HOST = "ovh1.p2pd.net"
PUNCH_PORT = 5300

# ---------- джиттер и защита от эха ----------
MAX_PENDING = 24         # глубина буфера переупорядочивания (480 мс)
PREBUFFER_PACKETS = 2    # сколько пакетов накопить до старта проигрывания
MIC_GATE_THRESHOLD = 250 # начальный порог тишины (меняется ползунком 0..800)
ECHO_GUARD = False       # True = полу-дуплекс: не говорить поверх звучащего собеседника

# ---------- глобальное состояние ----------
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

# ---------- состояние аудио ----------
pending = {}            # seq -> opus payload (буфер переупорядочивания)
expected_seq = None     # seq следующего проигрываемого пакета
send_seq = 0            # счётчик исходящих пакетов
last_play_time = 0.0    # когда динамик звучал в последний раз (для ECHO_GUARD)
mic_enabled = True
mic_threshold = MIC_GATE_THRESHOLD  # текущий порог, управляется ползунком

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
            except Exception as e:
                print("Warpgate send error:", e, file=sys.stderr)
        # link ещё None: в listen-режиме канал появляется после первого
        # входящего пакета собеседника — до этого отправить некуда.

def reset_audio_state():
    """Сбрасывает состояние звука при новом подключении:
    счётчики пакетов, буфер переупорядочивания, пре-буфер."""
    global send_seq, expected_seq, playback_started
    pending.clear()
    send_seq = 0
    expected_seq = None
    playback_started = False

def feed_audio(seq, payload):
    """Кладёт аудиопакет в буфер переупорядочивания.
    Отбрасывает дубликаты и сильно отставшие пакеты, при рассинхроне
    больше 2 секунд прыгает вперёд, при переполнении выкидывает старейшие."""
    global expected_seq
    if expected_seq is None:
        expected_seq = seq
    diff = (seq - expected_seq) & 0xFFFF
    if diff > 30000:
        return  # дубликат или пакет из прошлого — выбрасываем
    if diff > 100:
        pending.clear()          # рассинхрон: жёсткая синхронизация
        expected_seq = seq
    while len(pending) >= MAX_PENDING:
        del pending[min(pending)]
    pending[seq] = payload

def decode_packet(payload, outdata):
    """Декодирует один opus-пакет в буфер вывода. payload=None — попытка
    маскирования потери (PLC). Возвращает True, если выводили не тишину."""
    frames = BLOCK_SAMPLES
    try:
        pcm_bytes = decoder.decode(payload, frames)
        samples = np.frombuffer(pcm_bytes, dtype=np.int16)
    except Exception:
        outdata.fill(0)
        return False
    if samples.size == 0:
        outdata.fill(0)
        return False
    if samples.size == frames:
        out = samples
    elif samples.size < frames:
        out = np.zeros(frames, dtype=np.int16)
        out[:samples.size] = samples
    else:
        out = samples[:frames]
    outdata[:] = out.reshape(-1, CHANNELS)
    return bool(np.any(out))

def process_message(data):
    """Разбирает входящее сообщение: текст — в GUI, аудио — в буфер порядка."""
    if data.startswith(TEXT_PREFIX):
        text = data[len(TEXT_PREFIX):].decode('utf-8', errors='replace')
        gui_incoming_text.put(text)
    elif data.startswith(AUDIO_PREFIX):
        try:
            seq = struct.unpack(">H", data[4:6])[0]
        except Exception:
            return
        feed_audio(seq, data[6:])
    # прочие данные (например, от старой версии без обёртки) молча игнорируем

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
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
        listen_task = None
    if gate is not None:
        close = getattr(gate, "close", None)
        if close is None:
            aexit = getattr(gate, "__aexit__", None)
            if aexit is not None:
                async def _close():
                    await aexit(None, None, None)
                close = _close
        if close is not None:
            try:
                result = close()
                if asyncio.iscoroutine(result):
                    await result
            except Exception as e:
                wlog("teardown: gate close error:", repr(e))
    gate = None

async def namebump_get(name):
    """Читает имя из реестра namebump. В 0.0.14+ API клиентский:
    await namebump.Client(DEST, PK) + client.get(name) -> Packet.value
    (None, если имени нет). В старых версиях были верхнеуровневые
    namebump.get. Пробуем новый API, затем старый.
    Возвращает: значение (str) | None (имени нет) |
    'NOAPI' (API не найден) | 'NETERR: ...' (не удалось связаться с сервером)."""
    try:
        import namebump
    except Exception as e:
        wlog("namebump import failed:", repr(e))
        return "NETERR: namebump не импортируется"

    wlog("namebump exports:", [a for a in dir(namebump) if not a.startswith("_")][:25])

    # --- новый API (0.0.14+): класс Client с адресом и ключом сервера ---
    DEST = None
    PK = None
    try:
        from namebump.client import DEST, PK
    except Exception as e:
        wlog("namebump.client DEST/PK import failed:", repr(e))

    if DEST is not None and PK is not None and hasattr(namebump, "Client"):
        client = None
        try:
            client = await asyncio.wait_for(namebump.Client(DEST, PK), 15.0)
            pkt = await asyncio.wait_for(client.get(name), 15.0)
            val = getattr(pkt, "value", pkt) if pkt is not None else None
            if isinstance(val, bytes):
                val = val.decode("utf-8", errors="replace")
            wlog("registry get:", name, "->", repr(val)[:80])
            return val
        except Exception as e:
            wlog("namebump Client.get error:", repr(e))
            return f"NETERR: {e!r}"
        finally:
            if client is not None:
                for attr in ("close", "stop"):
                    fn = getattr(client, attr, None)
                    if callable(fn):
                        try:
                            r = fn()
                            if asyncio.iscoroutine(r):
                                await r
                        except Exception:
                            pass
                        break

    # --- старый API (верхнеуровневые функции) ---
    fn = getattr(namebump, "get", None)
    if callable(fn):
        try:
            return await asyncio.wait_for(fn(name), 15.0)
        except Exception as e:
            return f"NETERR: {e!r}"
    return "NOAPI"

async def verify_registration(name):
    """Через 5 секунд после старта слушателя проверяет, что имя реально
    появилось в реестре namebump — иначе подключаться будет не к чему."""
    try:
        await asyncio.sleep(5.0)
        val = await namebump_get(name)
        if val == "NOAPI":
            gui_events.put("diag:Не удалось проверить регистрацию (namebump API не найден)")
        elif isinstance(val, str) and val.startswith("NETERR:"):
            gui_events.put("diag:Регистрация не проверена — реестр недоступен: " + val[7:])
        elif val:
            wlog("registration verified for", name)
            gui_events.put("diag:Имя зарегистрировано в реестре — можно подключаться")
        else:
            wlog("registration NOT confirmed for", name)
            gui_events.put("diag:ИМЯ НЕ НАЙДЕНО в реестре — регистрация не прошла")
    except Exception as e:
        wlog("verify_registration error:", repr(e))

async def start_gate_listen(name):
    """Создаёт шлюз, инициализирует его и запускает приём входящих соединений.
    gate.listen() — долгоживущая корутина: ждать её завершения нельзя."""
    global gate, listen_task
    await teardown_gate()  # гасим предыдущий шлюз/слушатель, если были
    wlog("listen: creating Gate for", name)
    gate = Gate(name=name)
    await enter_gate(gate)
    listen_task = asyncio.create_task(gate.listen(handle_incoming))
    listen_task.add_done_callback(on_listen_task_done)
    # Даём задаче сделать первый шаг: если инициализация упадёт
    # (не хватает файлов в бандле, занят порт и т. п.), исключение
    # дойдёт до on_gate_ready и будет показано в GUI.
    await asyncio.sleep(0.25)
    if listen_task.done():
        exc = listen_task.exception()
        if exc:
            raise exc
    wlog("listen: started, waiting for peers")
    asyncio.create_task(verify_registration(name))
    return gate

async def connect_to_peer(my_name, peer_name):
    """Подключается к собеседнику: UDP (лучше для голоса), затем TCP.
    Каждая попытка изолирована: исключение одной не отменяет следующую.
    Перед созданием нового шлюза старый аккуратно закрывается."""
    global gate, link
    await teardown_gate()  # гасим предыдущий шлюз/слушатель, если были
    wlog("connect: creating Gate for", my_name, "->", peer_name)
    gate = Gate(name=my_name)
    await enter_gate(gate)

    try:
        peer_obj = peer.find(peer_name)
    except Exception as e:
        raise RuntimeError(
            f"Не удалось разрешить имя '{peer_name}': {e!r}. "
            f"Проверьте, что собеседник создал комнату и имя введено точно."
        )
    if peer_obj is None:
        raise RuntimeError(
            f"Имя '{peer_name}' не найдено в реестре (peer.find вернул None). "
            f"Убедитесь, что собеседник нажал «Создать (Интернет)», а имя введено "
            f"символ в символ."
        )
    wlog("connect: peer.find ->", repr(peer_obj)[:120])

    attempts = []
    if UDP is not None:
        attempts.append((UDP, "UDP"))
    attempts.append((TCP, "TCP"))

    for transport, label in attempts:
        wlog("connect: trying transport", label)
        link = None
        try:
            link = await asyncio.wait_for(
                gate.connect(peer_obj, transport=transport), 60.0
            )
        except asyncio.TimeoutError:
            wlog("connect:", label, "timeout 60s")
            gui_events.put(f"diag:{label}: таймаут 60 секунд")
        except Exception as e:
            # Ловим ЛЮБОЕ исключение попытки — иначе оно вылетит из цикла
            # и до TCP-попытки дело не дойдёт.
            wlog("connect:", label, "error:", repr(e))
            gui_events.put(f"diag:{label}: ошибка {e!r}")
        if link is not None:
            wlog("connect: OK via", label, link.winner_plugin)
            gui_events.put(f"plugin:{link.winner_plugin} ({label})")
            asyncio.create_task(read_from_link(link))
            return link

    raise RuntimeError(
        "Пробой не удался ни через UDP, ни через TCP "
        "(проверьте брандмауэр и NAT обеих сторон)"
    )

async def read_from_link(pipe):
    """Чтение данных из соединения (режим connect)."""
    global peer_announced
    if not peer_announced:
        peer_announced = True
        gui_events.put("peer_connected")

    try:
        async for msg in pipe:
            process_message(msg)
    except Exception as e:
        print("read_from_link error:", e, file=sys.stderr)

# ---------- встроенная диагностика ----------
async def diag_run(peer_name):
    """Проверяет по шагам: доступность сервера имён, регистрацию имени,
    пробой через TCP и UDP. Результаты — в окно чата."""
    def rep(s):
        gui_events.put("diag:" + s)
        wlog("[diag]", s)

    loop = asyncio.get_event_loop()
    rep("=== Диагностика начата ===")

    # 1) Сервер имён: TCP
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(PUNCH_HOST, PUNCH_PORT), 5.0
        )
        writer.close()
        rep(f"1. Сервер имён {PUNCH_HOST}:5300 по TCP: ДОСТУПЕН")
    except Exception as e:
        rep(f"1. Сервер имён {PUNCH_HOST}:5300 по TCP: НЕДОСТУПЕН ({e!r})")
        rep("   Это блокирует всё остальное: без сервера имён соединение невозможно.")

    # 1б) Сервер имён: UDP (маршрут есть?)
    transport = None
    try:
        transport, _ = await loop.create_datagram_endpoint(
            asyncio.DatagramProtocol, remote_addr=(PUNCH_HOST, PUNCH_PORT)
        )
        rep(f"1б. Сервер имён {PUNCH_HOST}:5300 по UDP: маршрут ЕСТЬ")
    except Exception as e:
        rep(f"1б. Сервер имён {PUNCH_HOST}:5300 по UDP: НЕТ МАРШРУТА ({e!r})")
    finally:
        if transport is not None:
            try:
                transport.close()
            except Exception:
                pass

    if not peer_name:
        rep("Имя собеседника не указано — шаги 2 и 3 пропущены.")
        rep("=== Диагностика завершена (частично) ===")
        return

    # 2) Регистрация имени в реестре namebump (новый клиентский API)
    val = await namebump_get(peer_name)
    if val == "NOAPI":
        rep("2. Проверка имени: namebump API не найден — шаг пропущен.")
    elif isinstance(val, str) and val.startswith("NETERR:"):
        rep(f"2. Проверка имени: реестр недоступен — {val[7:]}")
    elif val:
        rep(f"2. Имя '{peer_name}': ЗАРЕГИСТРИРОВАНО в реестре (значение: {str(val)[:50]})")
    else:
        rep(f"2. Имя '{peer_name}': НЕ найдено. Убедитесь, что создатель "
            f"нажал «Создать (Интернет)» и имя введено точно.")

    # 3) Пробой: TCP, затем UDP. peer.find разрешает имя — логируем результат.
    global diag_gate
    try:
        my = "diag-" + uuid.uuid4().hex[:6]
        diag_gate = Gate(name=my)
        await enter_gate(diag_gate)
        attempts = [(TCP, "TCP")]
        if UDP is not None:
            attempts.append((UDP, "UDP"))
        for t, label in attempts:
            try:
                peer_obj = peer.find(peer_name)
            except Exception as e:
                rep(f"3. {label}: peer.find упал ({e!r}) — пропускаю попытку")
                continue
            rep(f"3. {label}: peer.find -> {repr(peer_obj)[:100]}")
            rep(f"3. Пробой через {label} (до 60 с)...")
            lk = None
            try:
                lk = await asyncio.wait_for(
                    diag_gate.connect(peer_obj, transport=t), 60.0
                )
            except asyncio.TimeoutError:
                rep(f"   {label}: таймаут 60 секунд")
            except Exception as e:
                rep(f"   {label}: ошибка ({e!r})")
            if lk is None:
                rep(f"   {label}: пробой НЕ удался (link is None)")
            else:
                rep(f"   {label}: УСПЕХ, плагин {lk.winner_plugin}")
                try:
                    await lk.close()
                except Exception:
                    pass
                break
    except Exception as e:
        rep(f"3. Пробой: ошибка инициализации шлюза ({e!r})")

    rep("=== Диагностика завершена ===")

def start_audio():
    global audio_started, in_stream, out_stream, playback_started
    if audio_started:
        return
    audio_started = True
    playback_started = False

    in_stream = sd.InputStream(
        samplerate=SAMPLE_RATE, channels=CHANNELS, dtype=DTYPE,
        blocksize=BLOCK_SAMPLES, latency='low',
        callback=audio_send_callback,
    )
    out_stream = sd.OutputStream(
        samplerate=SAMPLE_RATE, channels=CHANNELS, dtype=DTYPE,
        blocksize=BLOCK_SAMPLES, latency='low',
        callback=audio_play_callback,
    )
    in_stream.start()
    out_stream.start()

# ---------- аудио-колбэки ----------
def audio_send_callback(indata, frames, time_info, status):
    global send_seq
    if status:
        print(f"Mic: {status}", file=sys.stderr)
    if not mic_enabled:
        return
    if ECHO_GUARD and (time.monotonic() - last_play_time) < 0.15:
        return  # полу-дуплекс: не передаём, пока звучит собеседник
    try:
        rms = float(np.sqrt(np.mean(np.square(indata.astype(np.float32)))))
        if rms < mic_threshold:
            return  # тишину не отправляем: меньше трафика и меньше эха
        packet = encoder.encode(indata.tobytes(), frames)
        wire = AUDIO_PREFIX + struct.pack(">H", send_seq) + packet
        send_seq = (send_seq + 1) & 0xFFFF
        net_send(wire)
    except Exception as e:
        print("Encoder error:", e, file=sys.stderr)

def audio_play_callback(outdata, frames, time_info, status):
    global playback_started, expected_seq, last_play_time
    if status:
        print(f"Speaker: {status}", file=sys.stderr)

    if not playback_started:
        if len(pending) >= PREBUFFER_PACKETS:
            playback_started = True
        else:
            outdata.fill(0)
            return

    payload = pending.get(expected_seq) if expected_seq is not None else None

    if payload is not None:
        del pending[expected_seq]
        expected_seq = (expected_seq + 1) & 0xFFFF
        played = decode_packet(payload, outdata)
    elif len(pending) > 0:
        # ожидаемый пакет потерян, но есть более новые: маскируем пропуск
        played = decode_packet(None, outdata)
        expected_seq = (expected_seq + 1) & 0xFFFF
    else:
        # полная тишина в канале: не продвигаем счётчик, ждём
        played = False
        outdata.fill(0)

    if played:
        last_play_time = time.monotonic()

# ---------- GUI ----------
class VoiceChatGUI:
    def __init__(self, root):
        self.root = root
        self.root.title("Govorilka (Warpgate)")
        self.root.geometry("650x700")
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.ui_unlocked = False

        top_frame = tk.Frame(root, pady=10)
        top_frame.pack(fill=tk.X, padx=10)

        # Случайное имя вместо зашитого: имена глобальные (namebump)
        tk.Label(top_frame, text="Ваше имя:").pack(side=tk.LEFT)
        self.entry_my_name = tk.Entry(top_frame, width=15)
        self.entry_my_name.pack(side=tk.LEFT, padx=(0, 10))
        self.entry_my_name.insert(0, f"user-{uuid.uuid4().hex[:6]}")

        self.btn_create = tk.Button(top_frame, text="Создать (Интернет)", command=self.create_room)
        self.btn_create.pack(side=tk.LEFT, padx=(0, 5))

        self.btn_create_lan = tk.Button(top_frame, text="Создать (LAN)", fg="blue", command=self.create_lan_room)
        self.btn_create_lan.pack(side=tk.LEFT, padx=(0, 10))

        tk.Label(top_frame, text="Имя собеседника:").pack(side=tk.LEFT)
        self.entry_peer_name = tk.Entry(top_frame, width=15)
        self.entry_peer_name.pack(side=tk.LEFT, padx=5)

        self.btn_join = tk.Button(top_frame, text="Подключиться", command=self.join_room)
        self.btn_join.pack(side=tk.LEFT)

        # Поле для LAN-тикета
        lan_frame = tk.Frame(root, pady=5)
        lan_frame.pack(fill=tk.X, padx=10)
        tk.Label(lan_frame, text="LAN Тикет:").pack(side=tk.LEFT)
        self.entry_ticket = tk.Entry(lan_frame)
        self.entry_ticket.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=5)
        self.setup_clipboard_bindings(self.entry_ticket)
        self.btn_copy = tk.Button(lan_frame, text="Копировать", command=self.copy_ticket)
        self.btn_copy.pack(side=tk.LEFT)

        self.chat_area = scrolledtext.ScrolledText(root, state='disabled', wrap=tk.WORD, font=("Arial", 10))
        self.chat_area.pack(padx=10, pady=10, fill=tk.BOTH, expand=True)

        bottom_frame = tk.Frame(root, pady=10)
        bottom_frame.pack(fill=tk.X, padx=10)

        self.entry_msg = tk.Entry(bottom_frame, font=("Arial", 10), state='disabled')
        self.entry_msg.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 5))
        self.entry_msg.bind("<Return>", lambda e: self.send_message())
        self.setup_clipboard_bindings(self.entry_msg)

        self.btn_send = tk.Button(bottom_frame, text="Отправить", command=self.send_message, state='disabled')
        self.btn_send.pack(side=tk.RIGHT)

        self.btn_mic = tk.Button(bottom_frame, text="Микрофон: вкл", command=self.toggle_mic)
        self.btn_mic.pack(side=tk.RIGHT, padx=(0, 5))

        btn_diag = tk.Button(bottom_frame, text="Диагностика", command=self.run_diagnostics)
        btn_diag.pack(side=tk.RIGHT, padx=(0, 5))

        # Ползунок порога тишины микрофона: слева ~0 (передавать всё,
        # включая фон), справа 800 (передавать только громкую речь).
        mic_frame = tk.Frame(root, pady=5)
        mic_frame.pack(fill=tk.X, padx=10)
        tk.Label(mic_frame, text="Порог тишины микрофона:").pack(side=tk.LEFT)
        self.scale_threshold = tk.Scale(
            mic_frame, from_=0, to=800, orient=tk.HORIZONTAL,
            length=250, showvalue=True, resolution=1,
            command=self.set_mic_threshold,
        )
        self.scale_threshold.set(mic_threshold)
        self.scale_threshold.pack(side=tk.LEFT, padx=(5, 10))
        tk.Label(mic_frame, text="(тише — пропускайте шум; громче — говорите в микрофон чётче)",
                 fg="gray").pack(side=tk.LEFT)

        self.status = tk.Label(root, text="Не подключено", fg="red", font=("Arial", 9, "bold"))
        self.status.pack(pady=(0, 10))

        self.root.after(100, self.update_gui)

    def set_mic_threshold(self, value):
        """Ползунок плавно меняет порог тишины: применяется к следующему
        же аудио-блоку, без пересборки и перезапуска."""
        global mic_threshold
        try:
            mic_threshold = int(float(value))
        except (ValueError, TypeError):
            pass

    def toggle_mic(self):
        global mic_enabled
        mic_enabled = not mic_enabled
        self.btn_mic.config(text="Микрофон: вкл" if mic_enabled else "Микрофон: выкл")

    def append_chat(self, text, sender="Собеседник"):
        self.chat_area.config(state='normal')
        self.chat_area.insert(tk.END, f"{sender}: {text}\n")
        self.chat_area.config(state='disabled')
        self.chat_area.see(tk.END)

    def unlock_ui(self):
        if self.ui_unlocked:
            return
        self.ui_unlocked = True
        self.status.config(text="Подключено", fg="green")
        self.btn_send.config(state='normal')
        self.entry_msg.config(state='normal')
        self.append_chat("Собеседник найден. Можно писать.", "Система")

    def copy_ticket(self):
        ticket = self.entry_ticket.get().strip()
        if ticket:
            self.root.clipboard_clear()
            self.root.clipboard_append(ticket)
            self.root.update()
            self.append_chat("Тикет скопирован.", "Система")

    def setup_clipboard_bindings(self, widget):
        widget.bind("<Control-KeyPress>", self.handle_clipboard_shortcuts)

    def handle_clipboard_shortcuts(self, event):
        if event.keycode == 86:
            try:
                text = self.root.clipboard_get()
                if event.widget.selection_present():
                    event.widget.delete(tk.SEL_FIRST, tk.SEL_LAST)
                event.widget.insert(tk.INSERT, text)
            except tk.TclError:
                pass
            return "break"
        elif event.keycode == 67:
            if event.widget.selection_present():
                self.root.clipboard_clear()
                self.root.clipboard_append(event.widget.selection_get())
            return "break"
        elif event.keycode == 88:
            if event.widget.selection_present():
                self.root.clipboard_clear()
                self.root.clipboard_append(event.widget.selection_get())
                event.widget.delete(tk.SEL_FIRST, tk.SEL_LAST)
            return "break"
        elif event.keycode == 65:
            event.widget.select_range(0, tk.END)
            event.widget.icursor(tk.END)
            return "break"

    # ---------- Интернет-режим (Warpgate) ----------
    def create_room(self):
        global lan_mode, peer_announced, playback_started
        my_name = self.entry_my_name.get().strip()
        if not my_name:
            messagebox.showwarning("Внимание", "Введите ваше имя.")
            return

        lan_mode = False
        peer_announced = False
        playback_started = False
        self.ui_unlocked = False
        self.status.config(text="Создание комнаты...", fg="blue")
        self.root.update()

        reset_audio_state()
        future = run_async(start_gate_listen(my_name))
        if future:
            future.add_done_callback(lambda f: self.root.after(0, self.on_gate_ready, f))

    def on_gate_ready(self, future):
        try:
            future.result()
            my_name = self.entry_my_name.get().strip()
            self.status.config(text=f"Комната создана. Ждём подключения к '{my_name}'...", fg="green")
            self.btn_create.config(state='disabled')
            self.btn_create_lan.config(state='disabled')
            start_audio()
            self.append_chat(
                f"Комната создана. Сообщите собеседнику ваше имя: {my_name}. "
                f"Первое сообщение/звук придёт от него — после этого канал откроется.",
                "Система"
            )
        except Exception as e:
            self.status.config(text="Ошибка", fg="red")
            self.btn_create.config(state='normal')
            self.btn_create_lan.config(state='normal')
            messagebox.showerror("Ошибка", f"Не удалось создать комнату: {e}")

    def join_room(self):
        global lan_mode, lan_peer, lan_sock, peer_announced, playback_started
        my_name = self.entry_my_name.get().strip()
        peer_name = self.entry_peer_name.get().strip()
        ticket = self.entry_ticket.get().strip()

        if ticket.startswith("LAN:"):
            # --- LAN-режим ---
            try:
                parts = ticket.split(":")
                ip = parts[1]
                port = int(parts[2])
                lan_mode = True
                peer_announced = True
                lan_peer = (ip, port)
                lan_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                lan_sock.bind(('0.0.0.0', 0))
                self.unlock_ui()
                reset_audio_state()
                start_audio()
                threading.Thread(target=self.lan_receive_loop, daemon=True).start()
            except Exception as e:
                self.on_connect_error(e)
        else:
            # --- Интернет-режим (Warpgate) ---
            if not my_name or not peer_name:
                messagebox.showwarning("Внимание", "Введите ваше имя и имя собеседника.")
                return

            self.status.config(text="Подключение...", fg="blue")
            self.btn_join.config(state='disabled')
            self.btn_create.config(state='disabled')
            self.btn_create_lan.config(state='disabled')
            self.ui_unlocked = False
            playback_started = False
            lan_mode = False
            peer_announced = False

            reset_audio_state()
            future = run_async(connect_to_peer(my_name, peer_name))
            if future:
                future.add_done_callback(lambda f: self.root.after(0, self.on_connected, f))

    def lan_receive_loop(self):
        """Чтение данных из LAN-сокета."""
        global lan_peer
        while running and lan_mode:
            try:
                lan_sock.settimeout(0.5)
                data, addr = lan_sock.recvfrom(65536)
                if lan_peer is None:
                    lan_peer = addr
                if not peer_announced:
                    gui_events.put("peer_connected")
                process_message(data)
            except socket.timeout:
                continue
            except Exception as e:
                print("LAN recv error:", e, file=sys.stderr)
                continue

    def on_connected(self, future):
        try:
            future.result()
            self.unlock_ui()
            start_audio()
        except Exception as e:
            self.on_connect_error(e)

    def on_connect_error(self, e):
        print("connect error:", repr(e), file=sys.stderr)
        self.status.config(text="Ошибка подключения", fg="red")
        self.btn_join.config(state='normal')
        self.btn_create.config(state='normal')
        self.btn_create_lan.config(state='normal')
        messagebox.showerror("Ошибка", f"Не удалось подключиться: {e}")

    def run_diagnostics(self):
        """Запускает встроенную диагностику. Если в поле «Имя собеседника»
        что-то вписано — дополнительно проверит регистрацию имени и пробой."""
        peer_name = self.entry_peer_name.get().strip()
        self.append_chat("Запускаю диагностику, результаты появятся здесь...", "Диагностика")
        future = run_async(diag_run(peer_name))
        if future is None:
            self.append_chat("Сетевой поток не запущен — перезапустите программу.", "Диагностика")

    def create_lan_room(self):
        global lan_sock, lan_mode, lan_peer, peer_announced, playback_started
        try:
            lan_mode = True
            lan_peer = None
            peer_announced = False
            playback_started = False
            self.ui_unlocked = False
            lan_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            lan_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            lan_sock.bind(('0.0.0.0', LAN_PORT))

            ip = get_local_ip()
            ticket = f"LAN:{ip}:{LAN_PORT}"
            self.entry_ticket.delete(0, tk.END)
            self.entry_ticket.insert(0, ticket)
            self.status.config(text="LAN Комната создана. Ожидание...", fg="green")
            self.btn_create.config(state='disabled')
            self.btn_create_lan.config(state='disabled')
            reset_audio_state()
            start_audio()
            self.append_chat("LAN Комната создана. Отправьте тикет.", "Система")
            threading.Thread(target=self.lan_receive_loop, daemon=True).start()
        except Exception as e:
            self.status.config(text="Ошибка", fg="red")
            messagebox.showerror("Ошибка LAN", f"Не удалось открыть порт: {e}")

    def send_message(self):
        msg = self.entry_msg.get().strip()
        if not msg:
            return
        try:
            net_send(TEXT_PREFIX + msg.encode('utf-8'))
            self.append_chat(msg, "Вы")
            self.entry_msg.delete(0, tk.END)
        except Exception as e:
            print("send_message error:", e, file=sys.stderr)
            self.append_chat("Не удалось отправить сообщение.", "Система")

    def update_gui(self):
        while True:
            try:
                text = gui_incoming_text.get_nowait()
                self.append_chat(text, "Собеседник")
            except queue.Empty:
                break
        while True:
            try:
                ev = gui_events.get_nowait()
                if ev == "peer_connected":
                    self.unlock_ui()
                elif ev.startswith("plugin:"):
                    self.append_chat(f"Соединение установлено через плагин: {ev.split(':', 1)[1]}", "Система")
                elif ev.startswith("error:"):
                    self.append_chat(ev.split(':', 1)[1], "Система")
                elif ev.startswith("diag:"):
                    self.append_chat(ev.split(':', 1)[1], "Диагностика")
            except queue.Empty:
                break
        self.root.after(100, self.update_gui)

    def on_close(self):
        global running
        running = False
        stop_asyncio_loop()
        self.root.destroy()

if __name__ == "__main__":
    # Лог в файл рядом с программой: у exe нет консоли, и без этого
    # все диагностические print пропадали бы впустую.
    try:
        if getattr(sys, "frozen", False):
            log_dir = os.path.dirname(sys.executable)
        else:
            log_dir = os.path.dirname(os.path.abspath(__file__))
        log_file = open(os.path.join(log_dir, "govorilka.log"), "a",
                        buffering=1, encoding="utf-8")
        sys.stderr = log_file
        sys.stdout = log_file
    except Exception:
        pass

    # Запускаем asyncio в фоне ДО создания GUI
    threading.Thread(target=start_asyncio_loop, daemon=True).start()
    root = tk.Tk()
    app = VoiceChatGUI(root)
    root.mainloop()
