---
name: blender-resin-stl-prep
description: >-
  Подготовка STL-моделей фигурок для фотополимерной (SLA/MSLA) печати в Blender 5.2:
  ремонт меша, авто-ориентация по широкому основанию, масштабирование, создание полой
  оболочки с утолщённым дном и дренажными отверстиями, а также учёт ограничений CHITUBOX.
  Использовать при доработке process_stl.py или подготовке новых STL в этом проекте.
---

# Подготовка фигурок для SLA/MSLA в Blender 5.2

## Окружение и пути
- **Blender:** `C:\Program Files\Blender Foundation\Blender 5.2\blender.exe` (установлено расширение `print3d_toolbox`).
- **CHITUBOX:** `C:\Program Files\CHITUBOX\CHITUBOX.exe`.
- **Основной скрипт проекта:** `process_stl.py` (запуск через `run_hollow.bat` или `--background --python`).

## Ключевые технические правила
1. **Ремонт меша перед boolean:**
   - Выполнять итеративную очистку через `bmesh` (до 3 проходов): удаление дублей, удаление не-манифолд рёбер с `> 2` гранями и проволочных рёбер, `holes_fill`, пересчёт нормалей.
   - Цель — `0` не-манифолд рёбер; при их наличии решатель `MANIFOLD` пропускает булеву операцию.
2. **Ориентация и масштаб:**
   - Определять основание по максимальной площади плоских граней среди 6 ортогональных направлений и поворачивать его на `-Z`.
   - Масштабировать равномерно до `TARGET_HEIGHT_MM` и выравнивать низ по `Z = 0.0`.
3. **Полая оболочка (Blender 5.2 SDF Geometry Nodes):**
   - Использовать связку: `GeometryNodeMeshToSDFGrid` -> `GeometryNodeSDFGridOffset` (`Distance = -WALL_THICKNESS_MM`) -> `GeometryNodeGridToMesh`.
   - Для утолщённого дна (`BOTTOM_THICKNESS_MM`) обрезать внутреннюю полость плоскостью `bisect_plane` на высоте `Z = BOTTOM_THICKNESS_MM`.
4. **Дренажные отверстия:**
   - Подбирать 2 позиции на дне через BVH-сканирование сетки, вырезать цилиндрами через `MANIFOLD` boolean (с фоллбэком на `EXACT`).
5. **Ограничения CHITUBOX:**
   - `CHITUBOX.exe` — Qt6 GUI-приложение без CLI-флагов для автоподдержек, нарезки или экспорта (принимает только пути к файлам для открытия).
   - Формат `.ctp` — проприетарный бинарный; запечённые в `.stl` поддержки из Blender не редактируются в CHITUBOX как отдельные опоры.

## Проверка после изменений
Запустить обработку и убедиться, что код возврата `0`, `non-manifold: 0` и файлы появились в `output\`:
```powershell
& "C:\Program Files\Blender Foundation\Blender 5.2\blender.exe" --background --python "c:\Users\Roman\Documents\Stl_test_2\process_stl.py"
```
