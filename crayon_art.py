import ctypes
import json
import os
import sys
import time
from ctypes import wintypes
from tkinter import Tk, filedialog

import numpy as np
import pydirectinput
from PIL import Image, ImageGrab, ImageOps

# ---------- настройки ----------
SIZE = 24             # размер картинки в точках
MAX_COLORS = 24
MOVE_TIME = 0.1       # длина шага, спросит при запуске
BACK_SLOWDOWN = 20    # на сколько % шаг вниз (спиной) медленнее
MAX_SETTLE = 0.4      # дольше этого не ждём остановки камеры
CHARGES = 20          # запас зарядов мелка (с небольшим резервом)
RECHARGE = 0.95       # зарядов в секунду (в игре 1, берём с запасом)
MAX_SHIFT = 40        # насколько пикселей можно сдвинуть точку клика для поправки
COUNTDOWN = 5
# -------------------------------
# паузы в секундах: stable - проверенные, beta - ускоренные
SPEEDS = {
    "stable": dict(key=0.02, char=0.01, mouse=0.05, shift=0.03,
                   hex=0.1, enter=0.1, first=0.08, poll=0.03),
    "beta": dict(key=0.017, char=0.004, mouse=0.025, shift=0.02,
                 hex=0.05, enter=0.05, first=0.05, poll=0.02),
}
T = dict(SPEEDS["stable"])
MARK_KEY, PAUSE_KEY, STOP_KEY = 0x75, 0x76, 0x77  # F6, F7, F8
# в .exe настройки храним рядом с самим .exe, а не во временной папке
APP_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
CONFIG = os.path.join(APP_DIR, "crayon_config.json")

pydirectinput.PAUSE = 0
pause_requested = False
on_move = lambda step_px, x, y: None  # интерфейс двигает по нему призрак


class Stop(Exception):
    pass


def pressed(key):
    return bool(ctypes.windll.user32.GetAsyncKeyState(key) & 0x8000)


def wait(seconds):
    global pause_requested
    end = time.perf_counter() + seconds
    while True:
        if pressed(STOP_KEY):
            raise Stop
        if pressed(PAUSE_KEY):
            pause_requested = True
        left = end - time.perf_counter()
        if left <= 0:
            return
        time.sleep(min(left, 0.01))


def press(key):
    pydirectinput.keyDown(key)
    wait(T["key"])
    pydirectinput.keyUp(key)
    wait(T["key"])


def click(point):
    pydirectinput.moveTo(*point)
    wait(T["mouse"])
    pydirectinput.mouseDown()
    wait(T["mouse"])
    pydirectinput.mouseUp()


def release_all():
    for key in ("w", "a", "s", "d", "shift"):
        pydirectinput.keyUp(key)
    pydirectinput.mouseUp()


# ---------- ввод цвета ----------
class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class INPUTUNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", INPUTUNION)]


def set_color(hex_field, color):
    click(hex_field)
    wait(T["hex"])
    for _ in range(9):
        press("backspace")
    for char in f"#{color}FF":
        for flags in (0x0004, 0x0006):
            event = INPUT(type=1)
            event.u.ki = KEYBDINPUT(0, ord(char), flags, 0, 0)
            ctypes.windll.user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(event))
            wait(T["char"])
    wait(T["hex"])
    press("enter")
    wait(T["enter"])


# ---------- слежение за положением ----------
def grab(area):
    return np.asarray(ImageGrab.grab(bbox=tuple(area)).convert("L"), dtype=float)


def find_shift(before, after, expected, radius):
    """Насколько пикселей прошёл персонаж (по сдвигу пола). None, если не понять."""
    edges = [np.diff(i, axis=0)[:, :-1] + np.diff(i, axis=1)[:-1, :] for i in (before, after)]
    h, w = edges[0].shape
    window = np.outer(np.hanning(h), np.hanning(w))
    a, b = (np.fft.rfft2(e * window) for e in edges)
    cross = b * np.conj(a)
    corr = np.fft.irfft2(cross / (np.abs(cross) + 1e-9), s=(h, w))
    dx = np.arange(-radius, radius + 1) + int(expected[0])
    dy = np.arange(-radius, radius + 1) + int(expected[1])
    found = corr[np.ix_(-dy % h, -dx % w)]  # пол едет в обратную сторону
    i, j = np.unravel_index(found.argmax(), found.shape)
    return (int(dx[j]), int(dy[i])) if found[i, j] > 0.03 else None


def grab_still(area):
    """Ждёт ровно столько, сколько нужно, чтобы камера остановилась."""
    end = time.perf_counter() + MAX_SETTLE
    wait(T["first"])
    previous = grab(area)
    while True:
        wait(T["poll"])
        frame = grab(area)
        if np.abs(frame - previous).mean() < 1 or time.perf_counter() > end:
            return frame
        previous = frame


def walk(cfg, key, scale, expected, radius):
    """Делает шаг и возвращает измеренное смещение (или None)."""
    pydirectinput.moveTo(*cfg["aim"])  # персонаж смотрит вверх, A и D идут боком
    wait(T["mouse"])
    before = grab(cfg["area"])
    duration = MOVE_TIME * scale
    if key == "s":
        duration /= 1 - BACK_SLOWDOWN / 100
    pydirectinput.keyDown("shift")
    wait(T["shift"])
    pydirectinput.keyDown(key)
    wait(duration)
    pydirectinput.keyUp(key)
    wait(T["shift"])
    pydirectinput.keyUp("shift")
    return find_shift(before, grab_still(cfg["area"]), expected, radius)


# ---------- настройка ----------
def mark(text):
    print(text + " и нажми F6")
    while pressed(MARK_KEY):
        wait(0.02)
    while not pressed(MARK_KEY):
        wait(0.02)
    point = wintypes.POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(point))
    return [point.x, point.y]


def countdown():
    for i in range(COUNTDOWN, 0, -1):
        print(f"{i}...")
        wait(1)


def calibrate():
    print("\nНАСТРОЙКА. Открой окно мелка (Z).")
    title = mark("Наведи мышь на заголовок окна")
    corner = mark("Наведи мышь туда, куда перетащить заголовок (в угол)")
    print("Не трогай мышь...")
    wait(1)
    pydirectinput.moveTo(*title)
    wait(0.2)
    pydirectinput.mouseDown()
    for i in range(1, 21):
        pydirectinput.moveTo(title[0] + (corner[0] - title[0]) * i // 20,
                             title[1] + (corner[1] - title[1]) * i // 20)
        wait(0.02)
    wait(0.1)
    pydirectinput.mouseUp()
    cfg = {"hex": mark("Наведи на поле HEX, правее текста"),
           "aim": mark("Наведи туда, где ставить точку: НАД персонажем, ~150 пикселей")}
    print("Теперь участок пола для слежения: без окон, чата и персонажа, от 150x150, например слева снизу.")
    first = mark("Левый верхний угол участка")
    second = mark("Правый нижний угол участка")
    cfg["area"] = first + second
    if second[0] - first[0] < 150 or second[1] - first[1] < 150:
        print("Участок слишком маленький, начни настройку заново.")
        sys.exit(1)

    mark_tile(cfg)
    print("Закрой окно мелка (Z).")
    save(cfg)
    return cfg


def mark_tile(cfg):
    first = mark("Наведи на левый край любого тайла пола")
    second = mark("Наведи на правый край этого же тайла")
    cfg["tile"] = max(1, abs(second[0] - first[0]))


def save(cfg):
    with open(CONFIG, "w") as file:
        json.dump(cfg, file)


def ask_int(text, default, low, high):
    while True:
        answer = input(f"{text} от {low} до {high} (Enter = {default}): ").strip()
        if not answer:
            return default
        if answer.isdigit() and low <= int(answer) <= high:
            return int(answer)
        print("Неверное значение.")


def window_on_top(width=520, height=340):
    """Окно консоли: поверх всех окон, в правом верхнем углу."""
    user32 = ctypes.windll.user32
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    window = user32.GetForegroundWindow()  # при запуске это и есть консоль
    x = user32.GetSystemMetrics(0) - width
    user32.SetWindowPos(window, wintypes.HWND(-1), x, 0, width, height, 0x0040)


def ask_step():
    print("Длина шага в секундах: dot - 0.04, small brush - 0.1, brush - 0.2")
    while True:
        text = input("Твой шаг (Enter = 0.1): ").strip().replace(",", ".")
        try:
            value = float(text or 0.1)
        except ValueError:
            value = 0
        if 0.01 <= value <= 1:
            return value
        print("Введи число от 0.01 до 1.")


def measure_step(cfg):
    """Пробный шаг вправо и влево: сколько пикселей персонаж проходит."""
    right = walk(cfg, "d", 1, (80, 0), 78)
    left = walk(cfg, "a", 1, (-80, 0), 78)
    if not right or not left:
        print("Не вижу смещения. Настрой заново и выбери участок с деталями.")
        raise Stop
    drift = [right[0] + left[0], right[1] + left[1]]
    return (abs(right[0]) + abs(left[0])) / 2, drift


def estimate_minutes(pixels):
    total, charges, last, current = 0.0, CHARGES, 0.0, None
    for row in range(SIZE):
        cols = range(SIZE) if row % 2 == 0 else range(SIZE - 1, -1, -1)
        for number, col in enumerate(cols):
            down = number == 0
            total += (T["mouse"] + 2 * T["shift"] + T["first"] + T["poll"] + 0.06) + MOVE_TIME / (1 - BACK_SLOWDOWN / 100 if down else 1)
            color = pixels[row][col]
            if color is None:
                continue
            if color != current:
                change = 20 * T["key"] + 18 * T["char"] + 2 * T["mouse"] + 2 * T["hex"] + T["enter"]
                total, current = total + change + 0.1, color
            charges = min(CHARGES, charges + (total - last) * RECHARGE)
            if charges < 1:
                total += (1 - charges) / RECHARGE
                charges = 1
            charges, last = charges - 1, total
            total += 2 * T["mouse"] + 0.05
    return total / 60


# ---------- картинка и рисование ----------
def load_pixels(path):
    image = ImageOps.exif_transpose(Image.open(path)).convert("RGBA")
    image = ImageOps.fit(image, (SIZE, SIZE), Image.LANCZOS)
    alpha = image.getchannel("A")
    rgb = image.convert("RGB").quantize(MAX_COLORS).convert("RGB")
    rgb.resize((SIZE * 16, SIZE * 16), Image.NEAREST).save(os.path.join(APP_DIR, "preview.png"))
    return [[None if alpha.getpixel((c, r)) < 128 else "%02X%02X%02X" % rgb.getpixel((c, r))
             for c in range(SIZE)] for r in range(SIZE)]


def draw(cfg, pixels):
    global pause_requested
    step_px, drift = measure_step(cfg)
    position = [float(drift[0]), float(drift[1])]  # где персонаж на самом деле
    on_move(step_px, *position)
    side = SIZE * step_px / cfg["tile"]
    print(f"Шаг: {step_px:.0f} пикс.")
    print(f"Размер арта: примерно {side:.1f} x {side:.1f} тайла")
    print(f"Время рисования: примерно {estimate_minutes(pixels):.0f} мин")
    print("Нажми F6, чтобы начать (F8 - отмена).")
    while not pressed(MARK_KEY):
        wait(0.02)
    started = time.perf_counter()
    charges, last = CHARGES, time.perf_counter()
    current, lost = None, 0

    press("z")                   # открываем окно мелка
    wait(0.5)

    for row in range(SIZE):
        cols = range(SIZE) if row % 2 == 0 else range(SIZE - 1, -1, -1)
        for col in cols:
            if pause_requested:
                release_all()
                print("Пауза. Не двигай персонажа. F7 - продолжить, F8 - выход.")
                while pressed(PAUSE_KEY):
                    wait(0.02)
                while not pressed(PAUSE_KEY):
                    wait(0.02)
                countdown()
                pause_requested, current = False, None

            target = (col * step_px, row * step_px)
            for axis, keys in ((1, ("w", "s")), (0, ("a", "d"))):
                delta = target[axis] - position[axis]
                if abs(delta) < step_px * 0.5:
                    continue     # мелкую ошибку поправим точкой клика
                scale = min(max(abs(delta) / step_px, 0.6), 1.5)
                expected = [0, 0]
                expected[axis] = step_px * scale * (1 if delta > 0 else -1)
                moved = walk(cfg, keys[delta > 0], scale, expected,
                             max(8, int(step_px * 0.7)))
                if moved is None:
                    moved, lost = expected, lost + 1
                position[0] += moved[0]
                position[1] += moved[1]
                on_move(step_px, *position)

            color = pixels[row][col]
            if color is None:
                continue
            if color != current:
                set_color(cfg["hex"], color)
                current = color

            # ждём заряд мелка
            while True:
                now = time.perf_counter()
                charges = min(CHARGES, charges + (now - last) * RECHARGE)
                last = now
                if charges >= 1:
                    break
                wait(0.05)
            charges -= 1

            fix = [max(-MAX_SHIFT, min(MAX_SHIFT, target[i] - position[i])) for i in (0, 1)]
            click((int(cfg["aim"][0] + fix[0]), int(cfg["aim"][1] + fix[1])))
        print(f"Ряд {row + 1}/{SIZE} готов (не распознано шагов: {lost})")
    print(f"Заняло {(time.perf_counter() - started) / 60:.1f} мин")


def main():
    global MOVE_TIME, SIZE, MAX_COLORS
    if sys.platform != "win32":
        print("Только для Windows.")
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        ctypes.windll.user32.SetProcessDPIAware()
    window_on_top()

    try:
        if os.path.exists(CONFIG) and input("Настроить заново? (y/N): ").lower() != "y":
            with open(CONFIG) as file:
                cfg = json.load(file)
        else:
            cfg = calibrate()
        if "tile" not in cfg:
            mark_tile(cfg)
            save(cfg)
        MOVE_TIME = ask_step()
        SIZE = ask_int("Разрешение (точек по стороне)", SIZE, 4, 64)
        MAX_COLORS = ask_int("Количество цветов", MAX_COLORS, 2, 256)
        beta = input("Режим: 1 - стабильный, 2 - бета (быстрее) (Enter = 1): ").strip() == "2"
        T.update(SPEEDS["beta" if beta else "stable"])

        root = Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        path = filedialog.askopenfilename(title="Выбери фото")
        root.destroy()
        if not path:
            return
        pixels = load_pixels(path)

        input("Мелок в активной руке, окно мелка ЗАКРЫТО. Нажми Enter...")
        print("Переключись в игру! F7 - пауза, F8 - стоп.")
        countdown()
        draw(cfg, pixels)
        print("Готово!")
    except Stop:
        print("Остановлено.")
    finally:
        release_all()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        traceback.print_exc()
    input("Нажми Enter, чтобы закрыть...")
