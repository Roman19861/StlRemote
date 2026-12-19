# SLA STL Prep

Локальный конвейер и веб-сервер для автоматической подготовки 3D-фигурок (`.stl`) к фотополимерной (SLA/MSLA) печати.

## Что делает
1. **Предварительное масштабирование** до целевой высоты (по умолчанию `200 мм` или из имени файла вроде `25см`) **до** ремонта сетки, чтобы не «мылить» мелкие исходники.
2. **Ремонт сетки** через `PyMeshLab` + финальная чистка `non-manifold` рёбер в `Blender 5.2`.
3. **4-ракурсный рендер превью** через `Sculta` (`*_preview.png`).
4. **Полая оболочка** через `OpenVDB SDF` в фоне `Blender 5.2`: стенка `1.8 мм`, утолщённое дно `5.0 мм`, 2 дренажных отверстия `Ø 10 мм` в основании и автоматические каналы `3.5 мм` для изолированных карманов.
5. **Финальный контроль геометрии** через `PrusaSlicer CLI` (`--info`).

## Требования
* Windows + Python 3.11+
* [Blender 5.2](https://www.blender.org/) (`C:\Program Files\Blender Foundation\Blender 5.2\blender.exe`)
* [PrusaSlicer](https://www.prusa3d.com/page/prusaslicer_428/) (`prusa-slicer-console.exe`, опционально для проверки `--info`)
* [Sculta](https://github.com/wrong-nebula/sculta) (`%LOCALAPPDATA%\Programs\sculta\sculta.exe`, опционально для PNG-превью)

## Установка и запуск
```powershell
pip install -r requirements.txt
```

* **Веб-интерфейс (для работы по локальной сети):** запустите `start_server.bat` (или `python server.py`) и откройте `http://127.0.0.1:8000` (или `http://<IP-сервера>:8000` с другого ПК).
* **Пакетная обработка из папки:** положите `.stl` рядом со скриптами и запустите `run_hollow.bat`.
