# p2p_voice_opus_gui.py
import tkinter as tk
from tkinter import scrolledtext, messagebox
import threading
import queue
import numpy as np
import sounddevice as sd
import npien
import opuslib
import sys
import socket

# ---------- аудио-конфиг ----------
SAMPLE_RATE = 16000
CHANNELS = 1
BLOCK_MS = 20
BLOCK_SAMPLES = SAMPLE_RATE * BLOCK_MS // 1000
DTYPE = 'int16'
OPUS_BITRATE = 24000
TEXT_PREFIX = b"TEXT:"
ROOM_ID = "default_voice_room"
LAN_PORT = 55555

# ---------- глобальное состояние ----------
incoming_audio = queue.Queue(maxsize=50)
gui_incoming_text = queue.Queue()
gui_events = queue.Queue()         # <-- НОВОЕ: события для GUI из фоновых потоков
running = True
audio_started = False
peer_announced = False             # <-- НОВОЕ: сработало ли событие "пир найден"
in_stream = None
out_stream = None

lan_sock = None
lan_peer = None
lan_mode = False

# ---------- инициализация кодека ----------
encoder = opuslib.Encoder(SAMPLE_RATE, CHANNELS, opuslib.APPLICATION_VOIP)
encoder.bitrate = OPUS_BITRATE
try: encoder.vbr = True
except: pass
decoder = opuslib.Decoder(SAMPLE_RATE, CHANNELS)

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
    if lan_mode and lan_peer:
        try:
            lan_sock.sendto(data, lan_peer)
        except Exception:
            pass
    else:
        try:
            npien.send(data)
        except Exception:
            pass

# ---------- аудио-колбэки ----------
def audio_send_callback(indata, frames, time_info, status):
    if status: print(status, file=sys.stderr)
    try:
        packet = encoder.encode(indata.tobytes(), BLOCK_SAMPLES)
        net_send(packet)
    except Exception:
        pass

def audio_play_callback(outdata, frames, time_info, status):
    if status: print(status, file=sys.stderr)
    mix = np.zeros(frames, dtype=np.int32)
    while True:
        try: packet = incoming_audio.get_nowait()
        except queue.Empty: break
        try:
            pcm_bytes = decoder.decode(packet, BLOCK_SAMPLES)
            samples = np.frombuffer(pcm_bytes, dtype=np.int16)
            if samples.size == frames:
                mix += samples.astype(np.int32)
        except Exception:
            pass
    np.clip(mix, -32768, 32767, out=mix)
    outdata[:] = mix.astype(np.int16).reshape(-1, CHANNELS)

# ---------- сетевой цикл ----------
def audio_receive_loop():
    global lan_peer, peer_announced
    while running:
        data = None

        if lan_mode and lan_sock:
            try:
                lan_sock.settimeout(0.5)
                data, addr = lan_sock.recvfrom(65536)
                if lan_peer is None:
                    lan_peer = addr
            except socket.timeout:
                continue
            except Exception:
                continue
        else:
            try:
                data, _ = npien.receive(timeout=0.5)
            except Exception:
                continue

        if not data:
            continue

        # <-- НОВОЕ: сообщаем GUI, что связь установлена (сработает один раз)
        if not peer_announced:
            peer_announced = True
            gui_events.put("peer_connected")

        if data.startswith(TEXT_PREFIX):
            text = data[len(TEXT_PREFIX):].decode('utf-8', errors='replace')
            gui_incoming_text.put(text)
            continue

        try:
            incoming_audio.put_nowait(data)
        except queue.Full:
            try: incoming_audio.get_nowait()
            except: pass
            try: incoming_audio.put_nowait(data)
            except: pass

def start_audio():
    global audio_started, in_stream, out_stream
    if audio_started: return
    audio_started = True

    in_stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=CHANNELS, dtype=DTYPE, blocksize=BLOCK_SAMPLES, callback=audio_send_callback)
    out_stream = sd.OutputStream(samplerate=SAMPLE_RATE, channels=CHANNELS, dtype=DTYPE, blocksize=BLOCK_SAMPLES, callback=audio_play_callback)
    in_stream.start()
    out_stream.start()
    threading.Thread(target=audio_receive_loop, daemon=True).start()

# ---------- GUI ----------
class VoiceChatGUI:
    def __init__(self, root):
        self.root = root
        self.root.title("Govorilka")
        self.root.geometry("600x600")
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.ui_unlocked = False   # <-- НОВОЕ: чтобы не разблокировать дважды

        npien.set_appid("voice_chat_3p_gui")

        top_frame = tk.Frame(root, pady=10)
        top_frame.pack(fill=tk.X, padx=10)

        self.btn_create = tk.Button(top_frame, text="Создать (Интернет)", command=self.create_room)
        self.btn_create.pack(side=tk.LEFT, padx=(0, 5))

        self.btn_create_lan = tk.Button(top_frame, text="Создать (LAN)", fg="blue", command=self.create_lan_room)
        self.btn_create_lan.pack(side=tk.LEFT, padx=(0, 10))

        tk.Label(top_frame, text="Тикет:").pack(side=tk.LEFT)
        self.entry_ticket = tk.Entry(top_frame)
        self.entry_ticket.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=5)
        self.entry_ticket.bind("<FocusIn>", lambda e: self.entry_ticket.select_range(0, tk.END))
        self.setup_clipboard_bindings(self.entry_ticket)

        self.btn_copy = tk.Button(top_frame, text="Копировать", command=self.copy_ticket)
        self.btn_copy.pack(side=tk.LEFT, padx=(0, 5))

        self.btn_join = tk.Button(top_frame, text="Подключиться", command=self.join_room)
        self.btn_join.pack(side=tk.LEFT)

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

    # ---------- утилиты ----------
    def append_chat(self, text, sender="Собеседник"):
        self.chat_area.config(state='normal')
        self.chat_area.insert(tk.END, f"{sender}: {text}\n")
        self.chat_area.config(state='disabled')
        self.chat_area.see(tk.END)

    def unlock_ui(self):
        """Разблокирует ввод. Можно вызывать сколько угодно раз."""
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
            self.append_chat("Тикет скопирован в буфер обмена.", "Система")

    def setup_clipboard_bindings(self, widget):
        widget.bind("<Control-KeyPress>", self.handle_clipboard_shortcuts)

    def handle_clipboard_shortcuts(self, event):
        if event.keycode == 86:
            try:
                text = self.root.clipboard_get()
                if event.widget.selection_present():
                    event.widget.delete(tk.SEL_FIRST, tk.SEL_LAST)
                event.widget.insert(tk.INSERT, text)
            except tk.TclError: pass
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

    # ---------- создание/подключение ----------
    def create_room(self):
        global lan_mode, peer_announced
        lan_mode = False
        peer_announced = False
        self.ui_unlocked = False
        self.status.config(text="Создание комнаты...", fg="blue")
        self.root.update()
        try:
            npien.listen(ROOM_ID)
            ticket = npien.create_ticket(ROOM_ID)
            self.entry_ticket.delete(0, tk.END)
            self.entry_ticket.insert(0, ticket)
            self.status.config(text="Комната создана (Интернет). Ожидание...", fg="green")
            self.btn_create.config(state='disabled')
            self.btn_create_lan.config(state='disabled')
            start_audio()
            self.append_chat("Комната создана. Отправьте тикет. Ввод разблокируется, когда кто-то подключится.", "Система")
        except Exception as e:
            self.status.config(text="Ошибка", fg="red")
            messagebox.showerror("Ошибка", f"Не удалось создать комнату: {e}")

    def create_lan_room(self):
        global lan_sock, lan_mode, lan_peer, peer_announced
        try:
            lan_mode = True
            lan_peer = None
            peer_announced = False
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
            self.append_chat("LAN Комната создана. Отправьте тикет. Ввод разблокируется, когда кто-то подключится.", "Система")
        except Exception as e:
            self.status.config(text="Ошибка", fg="red")
            messagebox.showerror("Ошибка LAN", f"Не удалось открыть порт: {e}")

    def join_room(self):
        global lan_sock, lan_mode, lan_peer, peer_announced
        ticket = self.entry_ticket.get().strip()
        if not ticket:
            messagebox.showwarning("Внимание", "Введите тикет для подключения.")
            return

        self.status.config(text="Подключение...", fg="blue")
        self.btn_join.config(state='disabled')
        self.btn_create.config(state='disabled')
        self.btn_create_lan.config(state='disabled')
        self.ui_unlocked = False

        if ticket.startswith("LAN:"):
            try:
                parts = ticket.split(":")
                ip = parts[1]
                port = int(parts[2])

                lan_mode = True
                peer_announced = True   # мы уже знаем адрес пира — событие не нужно
                lan_peer = (ip, port)
                lan_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                lan_sock.bind(('0.0.0.0', 0))

                self.unlock_ui()
                start_audio()
            except Exception as e:
                self.on_connect_error(e)
        else:
            lan_mode = False
            peer_announced = False

            def do_connect():
                try:
                    npien.connect(ROOM_ID, ticket=ticket)
                    self.root.after(0, self.on_connected)
                except Exception as e:
                    self.root.after(0, lambda: self.on_connect_error(e))

            threading.Thread(target=do_connect, daemon=True).start()

    def on_connected(self):
        self.unlock_ui()
        start_audio()

    def on_connect_error(self, e):
        self.status.config(text="Ошибка подключения", fg="red")
        self.btn_join.config(state='normal')
        self.btn_create.config(state='normal')
        self.btn_create_lan.config(state='normal')
        messagebox.showerror("Ошибка", f"Не удалось подключиться: {e}")

    def send_message(self):
        msg = self.entry_msg.get().strip()
        if not msg:
            return
        try:
            net_send(TEXT_PREFIX + msg.encode('utf-8'))
            self.append_chat(msg, "Вы")
            self.entry_msg.delete(0, tk.END)
        except Exception:
            self.append_chat("Не удалось отправить сообщение (нет соединения).", "Система")

    def update_gui(self):
        # Сообщения от собеседника
        while True:
            try:
                text = gui_incoming_text.get_nowait()
                self.append_chat(text, "Собеседник")
            except queue.Empty:
                break

        # События от фоновых потоков (например, "пир найден")
        while True:
            try:
                ev = gui_events.get_nowait()
                if ev == "peer_connected":
                    self.unlock_ui()
            except queue.Empty:
                break

        self.root.after(100, self.update_gui)

    def on_close(self):
        global running
        running = False
        self.root.destroy()

if __name__ == "__main__":
    root = tk.Tk()
    app = VoiceChatGUI(root)
    root.mainloop()
