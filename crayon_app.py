import ctypes
import json
import os
import sys
import threading

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QImage, QPainter, QPixmap
from PySide6.QtWidgets import (QApplication, QDoubleSpinBox, QFileDialog, QFormLayout,
                               QGroupBox, QLabel, QPushButton, QSpinBox, QVBoxLayout, QWidget)

import crayon_art as engine

F4, F5 = 0x73, 0x74
STYLE = """
QWidget { background: #ffffff; color: #1c1c1e; font: 10pt 'Segoe UI'; }
QPushButton { background: #f2f2f7; border: none; border-radius: 9px; padding: 9px; }
QPushButton:hover { background: #e5e5ea; }
QPushButton#main { background: #0a84ff; color: white; font-weight: 600; }
QSpinBox, QDoubleSpinBox { background: #f2f2f7; border: none; border-radius: 7px; padding: 5px; }
QGroupBox { border: none; margin-top: 4px; }
"""
ADVANCED = {"key": "Нажатие клавиши", "char": "Ввод символа", "mouse": "Клик мышью",
            "shift": "Shift", "hex": "Поле HEX", "enter": "Enter",
            "first": "Ожидание камеры", "poll": "Проверка камеры"}


class Output(QObject):
    """Перехватывает print из движка и передаёт строки в панель."""
    line = Signal(str)
    done = Signal()
    moved = Signal(float, float, float)

    def write(self, text):
        if text.strip():
            self.line.emit(text.strip())

    def flush(self):
        pass


class Ghost(QWidget):
    """Полупрозрачный арт поверх игры: показывает, где он окажется на полу."""

    def __init__(self):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                         | Qt.Tool | Qt.WindowTransparentForInput)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.image = None
        # окно не должно попадать в скриншоты слежения
        self.hidden_from_capture = bool(
            ctypes.windll.user32.SetWindowDisplayAffinity(int(self.winId()), 0x11))

    def load(self, pixels):
        size = len(pixels)
        self.image = QImage(size, size, QImage.Format_ARGB32)
        self.image.fill(Qt.transparent)
        for row, line in enumerate(pixels):
            for col, color in enumerate(line):
                if color:
                    self.image.setPixel(col, row, 0xFF000000 | int(color, 16))

    def place(self, aim, step_px, x, y):
        if self.image is None:
            return
        scale = self.devicePixelRatioF()   # игра в пикселях, Qt в своих единицах
        side = self.image.width() * step_px
        self.setGeometry(round((aim[0] - x - step_px / 2) / scale),
                         round((aim[1] - y - step_px / 2) / scale),
                         round(side / scale), round(side / scale))
        self.show()
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setOpacity(0.45)
        painter.drawImage(self.rect(), self.image)


class Panel(QLabel):
    """Консоль поверх игры: хранит только последние строки, клики проходят насквозь."""

    def __init__(self):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                         | Qt.Tool | Qt.WindowTransparentForInput)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setStyleSheet("background: #ffffff; color: #1c1c1e; padding: 14px;"
                           "border: 1px solid #d1d1d6; font: 10pt 'Segoe UI';")
        self.setWordWrap(True)
        self.setAlignment(Qt.AlignTop)
        self.lines = []
        screen = QApplication.primaryScreen().availableGeometry()
        self.setGeometry(screen.right() - 340, screen.top() + 12, 328, 190)
        # не попадать в скриншоты, по которым идёт слежение
        ctypes.windll.user32.SetWindowDisplayAffinity(int(self.winId()), 0x11)

    def add(self, text):
        self.lines = (self.lines + [text])[-6:]
        self.setText("\n".join(self.lines))


def spin(value, low, high, decimals=0, step=1):
    box = QDoubleSpinBox() if decimals else QSpinBox()
    if decimals:
        box.setDecimals(decimals)
    box.setRange(low, high)
    box.setSingleStep(step)
    box.setValue(value)
    return box


class Settings(QWidget):
    def __init__(self, output, panel):
        super().__init__()
        self.output, self.panel = output, panel
        self.path, self.busy, self.f5_was, self.f4_was = None, False, False, False
        self.ghost, self.cfg = Ghost(), None
        output.moved.connect(self.move_ghost)
        engine.on_move = output.moved.emit
        self.setWindowTitle("CrayonArt")
        self.setMinimumWidth(360)
        layout = QVBoxLayout(self)

        choose = QPushButton("Выбрать фото")
        choose.clicked.connect(self.choose)
        self.preview = QLabel("Фото не выбрано", alignment=Qt.AlignCenter)
        self.preview.setMinimumHeight(192)
        layout.addWidget(choose)
        layout.addWidget(self.preview)

        form = QFormLayout()
        self.step = spin(0.1, 0.01, 1, 3, 0.01)
        self.size_box = spin(24, 4, 64)
        self.colors = spin(24, 2, 256)
        form.addRow("Шаг, сек", self.step)
        form.addRow("", QLabel("dot 0.04 · small brush 0.1 · brush 0.2"))
        form.addRow("Разрешение", self.size_box)
        form.addRow("Цвета", self.colors)
        layout.addLayout(form)

        toggle = QPushButton("Дополнительно")
        advanced = QGroupBox()
        extra = QFormLayout(advanced)
        self.timings = {}
        for key, title in ADVANCED.items():
            self.timings[key] = spin(engine.SPEEDS["stable"][key], 0.001, 1, 3, 0.005)
            extra.addRow(title + ", сек", self.timings[key])
        self.slow = spin(engine.BACK_SLOWDOWN, 0, 80)
        self.recharge = spin(engine.RECHARGE, 0.1, 5, 2, 0.05)
        extra.addRow("Замедление спиной, %", self.slow)
        extra.addRow("Зарядов в секунду", self.recharge)
        reset = QPushButton("Вернуть стандартные")
        reset.clicked.connect(self.reset)
        extra.addRow(reset)
        advanced.hide()
        toggle.clicked.connect(lambda: (advanced.setVisible(not advanced.isVisible()),
                                        self.adjustSize()))
        layout.addWidget(toggle)
        layout.addWidget(advanced)

        self.info = QLabel()
        layout.addWidget(self.info)
        setup = QPushButton("Настроить координаты")
        setup.clicked.connect(lambda: self.run(engine.calibrate))
        start = QPushButton("Старт (F5)")
        start.setObjectName("main")
        start.clicked.connect(self.start)
        layout.addWidget(setup)
        layout.addWidget(start)
        layout.addWidget(QLabel("F4 - показать или убрать призрак арта"))

        for box in [self.step, self.size_box, self.colors, self.slow, self.recharge,
                    *self.timings.values()]:
            box.valueChanged.connect(self.refresh)
        output.done.connect(self.finished)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.hotkey)
        self.timer.start(50)

    def reset(self):
        for key, box in self.timings.items():
            box.setValue(engine.SPEEDS["stable"][key])
        self.slow.setValue(20)
        self.recharge.setValue(0.95)

    def apply(self):
        engine.MOVE_TIME = self.step.value()
        engine.SIZE = self.size_box.value()
        engine.MAX_COLORS = self.colors.value()
        engine.BACK_SLOWDOWN = self.slow.value()
        engine.RECHARGE = self.recharge.value()
        engine.T.update({k: box.value() for k, box in self.timings.items()})

    def choose(self):
        path, _ = QFileDialog.getOpenFileName(self, "Фото", "",
                                              "Картинки (*.png *.jpg *.jpeg *.bmp *.webp)")
        if path:
            self.ghost.hide()
            self.path = path
            self.refresh()

    def refresh(self):
        if not self.path or self.busy:
            return
        self.ghost.hide()
        self.apply()
        try:
            pixels = engine.load_pixels(self.path)
        except Exception as error:
            self.info.setText(f"Не удалось открыть фото: {error}")
            return
        image = QPixmap(os.path.join(engine.APP_DIR, "preview.png"))
        self.preview.setPixmap(image.scaled(192, 192))
        self.info.setText(f"Примерное время: {engine.estimate_minutes(pixels):.0f} мин")

    def hotkey(self):
        show = engine.pressed(F4)
        if show and not self.f4_was and not self.busy:
            self.toggle_ghost()
        self.f4_was = show
        down = engine.pressed(F5)
        if down and not self.f5_was:
            self.start()
        self.f5_was = down

    def read_config(self):
        if not self.path or not os.path.exists(engine.CONFIG):
            self.info.setText("Сначала выбери фото и настрой координаты")
            return False
        with open(engine.CONFIG) as file:
            self.cfg = json.load(file)
        return True

    def move_ghost(self, step_px, x, y):
        # запоминаем размер шага, чтобы в следующий раз показать призрак сразу
        key = f"{engine.MOVE_TIME:.3f}"
        if self.cfg.setdefault("steps", {}).get(key) != step_px:
            self.cfg["steps"][key] = step_px
            engine.save(self.cfg)
        self.ghost.place(self.cfg["aim"], step_px, x, y)
        if self.busy and not self.ghost.hidden_from_capture:
            self.ghost.hide()  # иначе собьёт слежение

    def toggle_ghost(self):
        if self.ghost.isVisible():
            self.ghost.hide()
            return
        if not self.read_config():
            return
        self.apply()
        self.ghost.load(engine.load_pixels(self.path))
        step_px = self.cfg.get("steps", {}).get(f"{engine.MOVE_TIME:.3f}")
        if step_px:
            self.ghost.place(self.cfg["aim"], step_px, 0, 0)
            return

        def measure():   # размер шага ещё неизвестен: два пробных шага
            print("Переключись в игру, измеряю шаг.")
            engine.countdown()
            step, drift = engine.measure_step(self.cfg)
            engine.on_move(step, *drift)

        self.run(measure)

    def start(self):
        if not self.path:
            self.info.setText("Сначала выбери фото")
            return
        if not os.path.exists(engine.CONFIG):
            self.info.setText("Сначала настрой координаты")
            return
        with open(engine.CONFIG) as file:
            cfg = json.load(file)
        path = self.path
        self.cfg = cfg
        self.apply()
        self.ghost.load(engine.load_pixels(path))
        self.ghost.hide()

        def job():
            pixels = engine.load_pixels(path)
            print("Закрой окно мелка и переключись в игру. F7 пауза, F8 стоп.")
            engine.countdown()
            engine.draw(cfg, pixels)
            print("Готово!")

        self.run(job, drawing=True)

    def run(self, job, drawing=False):
        if self.busy:
            return
        self.busy, self.drawing = True, drawing
        self.apply()
        engine.pause_requested = False
        self.showMinimized()
        self.panel.show()

        def worker():
            try:
                job()
            except engine.Stop:
                print("Остановлено.")
            except SystemExit:
                pass
            except Exception as error:
                print(f"Ошибка: {error}")
            finally:
                engine.release_all()
                self.output.done.emit()

        threading.Thread(target=worker, daemon=True).start()

    def finished(self):
        if self.drawing:
            self.ghost.hide()
        self.busy = False
        self.showNormal()
        self.activateWindow()
        QTimer.singleShot(5000, lambda: self.busy or self.panel.hide())


def main():
    app = QApplication(sys.argv)
    app.setStyleSheet(STYLE)
    output, panel = Output(), Panel()
    output.line.connect(panel.add)
    sys.stdout = sys.stderr = output
    window = Settings(output, panel)
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
