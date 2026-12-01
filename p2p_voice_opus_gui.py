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

# ---------- инициализация кодека ----------
encoder = opuslib.Encoder(SAMPLE_RATE, CHANNELS, opuslib.APPLICATION_VOIP)
encoder.bitrate = OPUS_BITRATE
try:
    encoder.vbr = True
except Exception:
    pass
decoder = opuslib.Decoder(SAMPLE_RATE, CHANNELS)

def wlog(*args):
    """Диагностика в лог (stderr уже перенаправлен в govorilka.log)."""
    print("[warpgate]", *args, file=sys.stderr, flush=True)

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

async def start_gate_listen(name):
    """Создаёт шлюз, инициализирует его и запускает приём входящих соединений.
    gate.listen() — долгоживущая корутина: она НЕ завершается, пока шлюз
    принимает соединения, поэтому ждать её завершения нельзя. Запускаем
    как фоновую задачу и возвращаем управление сразу."""
    global gate, listen_task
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
    return gate

async def connect_to_peer(my_name, peer_name):
    """Подключается к собеседнику по имени (режим connect).
    Шлюз создаётся, асинхронно инициализируется (как `async with`) и
    только затем подключается — иначе внутри библиотеки nick_client
    остаётся None."""
    global gate, link
    wlog("connect: creating Gate for", my_name, "->", peer_name)
    gate = Gate(name=my_name)
    await enter_gate(gate)

    peer_obj = peer.find(peer_name)
    # peer.find лишь конструирует адресат по имени; настоящее разрешение
    # имени выполняет gate.connect() через nick_client.

    wlog("connect: calling gate.connect ...")
    link = await gate.connect(peer_obj, transport=TRANSPORT)
    if link is None:
        # Так Warpgate сообщает о неудачном пробое — это НЕ исключение
        raise RuntimeError(
            "Пробой не удался: ни один плагин не сработал "
            "(проверьте брандмауэр и NAT обеих сторон)"
        )
    wlog("connect: OK via", link.winner_plugin)
    gui_events.put(f"plugin:{link.winner_plugin}")

    # Читаем входящие сообщения из установленного соединения
    asyncio.create_task(read_from_link(link))
    return link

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
    if status:
        print(f"Mic: {status}", file=sys.stderr)
    try:
        packet = encoder.encode(indata.tobytes(), frames)
        net_send(packet)
    except Exception as e:
        print("Encoder error:", e, file=sys.stderr)

def audio_play_callback(outdata, frames, time_info, status):
    global playback_started
    if status:
        print(f"Speaker: {status}", file=sys.stderr)

    # Пре-буферизация: ждём, пока не накопится минимум
    if not playback_started:
        if jitter_buffer.qsize() >= PREBUFFER_PACKETS:
            playback_started = True
        else:
            outdata.fill(0)
            return

    # Overrun: выбрасываем старейшие, чтобы не копить задержку
    while jitter_buffer.qsize() > JITTER_MAX - 1:
        try:
            jitter_buffer.get_nowait()
        except queue.Empty:
            break

    try:
        packet = jitter_buffer.get_nowait()
    except queue.Empty:
        outdata.fill(0)
        return

    try:
        pcm_bytes = decoder.decode(packet, 5760)
        samples = np.frombuffer(pcm_bytes, dtype=np.int16)
    except Exception:
        outdata.fill(0)
        return

    if samples.size == frames:
        out = samples
    elif samples.size < frames:
        out = np.zeros(frames, dtype=np.int16)
        out[:samples.size] = samples
    else:
        out = samples[:frames]

    outdata[:] = out.reshape(-1, CHANNELS)

# ---------- GUI ----------
class VoiceChatGUI:
    def __init__(self, root):
        self.root = root
        self.root.title("Govorilka (Warpgate)")
        self.root.geometry("650x650")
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

        self.status = tk.Label(root, text="Не подключено", fg="red", font=("Arial", 9, "bold"))
        self.status.pack(pady=(0, 10))

        self.root.after(100, self.update_gui)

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
        global lan_mode, peer_announced, playback_started, gate, link, listen_task
        my_name = self.entry_my_name.get().strip()
        if not my_name:
            messagebox.showwarning("Внимание", "Введите ваше имя.")
            return

        lan_mode = False
        peer_announced = False
        playback_started = False
        link = None
        listen_task = None
        self.ui_unlocked = False
        self.status.config(text="Создание комнаты...", fg="blue")
        self.root.update()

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
        global lan_mode, lan_peer, lan_sock, peer_announced, playback_started, link, listen_task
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
            link = None
            listen_task = None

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
