"""Static background export. Never changes the system wallpaper."""
from dataclasses import replace
from PyQt6.QtGui import QImage, QPainter
from core.presentation import Presentation
from .canvas import CoreCanvas


def save_background(path, prefs):
    tile = CoreCanvas(Presentation(), track_tasks=False)
    tile.configure(replace(prefs, power="Still", background=True))
    tile.resize(1920, 1080)
    image = QImage(tile.size(), QImage.Format.Format_RGB32)
    painter = QPainter(image)
    tile.render(painter)
    painter.end()
    return image.save(str(path), "PNG")
