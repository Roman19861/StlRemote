---
name: blender-resin-stl-prep
description: >-
  Подготовка STL-моделей фигурок для фотополимерной (SLA/MSLA) печати в Blender 4.x/5.x и PyMeshLab:
  ремонт и умное сжатие меша, авто-ориентация, выравнивание дна с гравировкой номера,
  создание замкнутой полой оболочки OpenVDB SDF с дренажом и сборка Windows-приложения.
  Использовать при доработке process_stl.py, pipeline.py, server.py или подготовке новых STL в этом проекте.
---

# Подготовка фигурок для SLA/MSLA в Blender + PyMeshLab

## Окружение и пути
- **Blender:** автопоиск в `C:\Program Files\Blender Foundation\Blender *\blender.exe` (сортировка по числовой версии, поддержка 4.x / 5.x; опционально через `BLENDER_EXE`).
- **Обязательный флаг Blender CLI:** всегда передавать `--python-exit-code 1` при запуске `--background --python`, иначе Blender молча возвращает код `0` при Python-исключениях.
- **Sculta:** `%LOCALAPPDATA%\Programs\sculta\sculta.exe` (в frozen-сборке вшит в `bin\sculta.exe`).
- **PrusaSlicer (опционально):** `C:\Program Files\Prusa3D\PrusaSlicer\prusa-slicer-console.exe` (`--info`).
- **CHITUBOX:** `C:\Program Files\CHITUBOX\CHITUBOX.exe` — Qt6 GUI без CLI-флагов для автоподдержек/нарезки.

## Ключевые технические правила

1. **Масштабирование, ремонт и умное сжатие (`pipeline.py`, PyMeshLab):**
   - Масштабировать до целевой высоты **строго до** ремонта сетки, чтобы не «мылить» мелкие исходники.
   - Перед вызовом `ms.meshing_decimation_quadric_edge_collapse(...)` **обязательно** вызывать `ms.set_selection_none()` — иначе `meshing_close_holes()` оставляет выделение на нескольких гранях и сжатие почти не срабатывает.
   - Оптимальные параметры сжатия без потери деталей: `qualitythr=0.3, preserveboundary=True, preservenormal=False, preservetopology=True, optimalplacement=True`. К выходному имени добавлять суффикс `_opt500k` / `_opt250k`.

2. **Выравнивание дна (`flatten_bottom` в `process_stl.py`):**
   - После ориентации и масштабирования срезать нижние `0.8 мм` (`bisect_plane` + `holes_fill` + `triangulate`) и удалить мелкие оторванные оболочки-остатки вдавленных цифр (`< 2000` граней, `z_max <= z_min + cut_mm + 3.0`), затем вернуть модель на `Z = 0.0` и восстановить точную целевую высоту.

3. **Замкнутая полость (`create_inner_cavity`):**
   - Связка OpenVDB SDF: `GeometryNodeMeshToSDFGrid` → `GeometryNodeSDFGridOffset` (`Distance = -wall_mm`) → `GeometryNodeGridToMesh`.
   - Подрезать дно полости на `Z = bottom_mm` **плоским кубом через `MANIFOLD DIFFERENCE`**, а **не** `bisect_plane + holes_fill` (который на больших контурах оставляет открытое дно с сотнями non-manifold рёбер и ломает все последующие булевы операции).

4. **Дренажные отверстия и каналы:**
   - Большие отверстия в дне: проверять `min(roof_z)` по **всем 9 точкам** (центр + 8 точек по периметру круга), высоту цилиндра ограничивать `Z = [-1.0 .. min(bottom_mm + 1.0, roof_z - 0.5)]`, чтобы не пробивать крышку подставки.
   - Если `num_holes` непересекающихся отверстий не помещаются — **пропускать** шаг больших отверстий с `[WARNING]` (не сверлить наугад в `(0, 0)`).
   - Дренаж приподнятых/изолированных полостей (`3–4 мм`): искать точки по 2D-сетке **строго внутри `cavity_bvh`** (не по среднему арифметическому, которое на С-образных полостях попадает наружу). Если безопасной точки нет — не сверлить и выдавать `[WARNING]`.

5. **Порядок булевых операций (критично для `non-manifold: 0`):**
   - Сначала выполнить 3D-гравировку номера детали на дне (`Arial`, высота `3 мм`, глубина `2 мм`, поворот `180°` вокруг X для чтения снизу) — **до** `BoolCavity`, пока внешний меш 100% manifold (координаты будущих отверстий уже известны для обхода).
   - Затем объединить `cavity_obj` со всеми цилиндрами отверстий/каналов через `MANIFOLD UNION` (с проверкой `z_min` и фоллбэком на `EXACT`).
   - В конце сделать **одно** вычитание `outer_obj - cavity_obj` — это полностью исключает «крышечки» цилиндров с нулевой стенкой внутри полости.

6. **Десктоп-сборка (`app_desktop.py`, `SLA_STL_Prep.spec`, `installer.iss`):**
   - В frozen-режиме (`sys.frozen`) воркер запускается как `[sys.executable, "--run-job", payload]` с `CREATE_NO_WINDOW`, а пользовательские данные пишутся в `~/Documents/SLA_STL_Prep`.
