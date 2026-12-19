import bpy
import bmesh
from mathutils import Vector, Matrix, Euler
from mathutils.bvhtree import BVHTree
import math
import os
import sys
import time

# ==============================================================================
# НАСТРОЙКИ (в миллиметрах)
# ==============================================================================
TARGET_HEIGHT_MM = 200.0     # Целевая высота фигурки (20 см = 200 мм)
WALL_THICKNESS_MM = 1.8      # Толщина стенок по периметру
BOTTOM_THICKNESS_MM = 5.0    # Толщина дна
HOLE_DIAMETER_MM = 10.0      # Диаметр дренажных отверстий
NUM_HOLES = 2                # Количество отверстий в дне
CHANNEL_DIAMETER_MM = 3.5    # Диаметр каналов для изолированных карманов (3-4 мм)
MIN_POCKET_FACES = 40        # Микро-карманы меньше этого порога удаляются
SDF_VOXEL_SIZE_MM = 0.5      # Точность воксельной сетки для полости (0.4-0.6 мм оптимально)
OUTPUT_DIR_NAME = "output"   # Папка для готовых STL


def clear_scene():
    bpy.ops.wm.read_factory_settings(use_empty=True)


def import_stl(filepath):
    if hasattr(bpy.ops.wm, "stl_import"):
        bpy.ops.wm.stl_import(filepath=filepath)
    else:
        bpy.ops.import_mesh.stl(filepath=filepath)
    objs = [o for o in bpy.context.scene.objects if o.type == 'MESH']
    if not objs:
        raise RuntimeError(f"No mesh imported from {filepath}")
    if len(objs) > 1:
        bpy.ops.object.select_all(action='DESELECT')
        for o in objs:
            o.select_set(True)
        bpy.context.view_layer.objects.active = objs[0]
        bpy.ops.object.join()
    return bpy.context.view_layer.objects.active


def export_stl(obj, filepath):
    bpy.ops.object.select_all(action='DESELECT')
    obj.select_set(True)
    bpy.context.view_layer.objects.active = obj
    if hasattr(bpy.ops.wm, "stl_export"):
        bpy.ops.wm.stl_export(filepath=filepath, export_selected_objects=True)
    else:
        bpy.ops.export_mesh.stl(filepath=filepath, use_selection=True)


def repair_mesh(obj):
    """Чистит сетку от дубликатов, вырожденных граней, дырок и мелкого мусора."""
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    bm.verts.ensure_lookup_table()
    bm.edges.ensure_lookup_table()
    bm.faces.ensure_lookup_table()

    # 1. Объединяем совпадающие вершины и убираем вырожденные грани
    bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=1e-5)
    bmesh.ops.dissolve_degenerate(bm, edges=bm.edges, dist=1e-5)

    # 2. Закрываем открытые границы (дырки)
    boundary_edges = [e for e in bm.edges if e.is_boundary]
    if boundary_edges:
        bmesh.ops.holes_fill(bm, edges=boundary_edges, sides=0)

    # 3. Удаляем мелкие оторванные островки (< 0.5% от основного объёма и < 500 граней)
    bm.verts.ensure_lookup_table()
    visited = set()
    islands = []
    for v in bm.verts:
        if v.index in visited:
            continue
        island_verts = []
        stack = [v]
        visited.add(v.index)
        while stack:
            curr = stack.pop()
            island_verts.append(curr)
            for e in curr.link_edges:
                other = e.other_vert(curr)
                if other.index not in visited:
                    visited.add(other.index)
                    stack.append(other)
        islands.append(island_verts)

    if len(islands) > 1:
        islands.sort(key=len, reverse=True)
        main_count = len(islands[0])
        to_delete = []
        for isl in islands[1:]:
            if len(isl) < max(200, main_count * 0.005):
                to_delete.extend(isl)
        if to_delete:
            bmesh.ops.delete(bm, geom=to_delete, context='VERTS')
            print(f"  [Repair] Удалено мелких островков/вершин: {len(to_delete)}")

    # 4. Если остались non-manifold рёбра (например, 3+ грани на одном ребре), чистим итеративно
    for _ in range(3):
        bm.edges.ensure_lookup_table()
        bad_edges = [e for e in bm.edges if not e.is_manifold]
        if not bad_edges:
            break
        # Удаляем лишние грани на рёбрах с >2 гранями (или самые мелкие)
        faces_to_del = set()
        for e in bad_edges:
            if len(e.link_faces) > 2:
                sorted_f = sorted(e.link_faces, key=lambda f: f.calc_area())
                faces_to_del.update(sorted_f[:-2])
            elif len(e.link_faces) == 0:
                pass
        if faces_to_del:
            bmesh.ops.delete(bm, geom=list(faces_to_del), context='FACES')
        # Удаляем wire-рёбра без граней
        wire_edges = [e for e in bm.edges if e.is_wire]
        if wire_edges:
            bmesh.ops.delete(bm, geom=wire_edges, context='EDGES')
        # Снова закрываем дырки
        boundary_edges = [e for e in bm.edges if e.is_boundary]
        if boundary_edges:
            bmesh.ops.holes_fill(bm, edges=boundary_edges, sides=0)

    # 5. Пересчёт нормалей наружу
    bm.faces.ensure_lookup_table()
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces)

    non_manifold = sum(1 for e in bm.edges if not e.is_manifold)
    bm.to_mesh(obj.data)
    obj.data.update()
    bm.free()
    print(f"  [Repair] После чистки non-manifold рёбер: {non_manifold}")
    return non_manifold


def auto_orient_base_down(obj, forced_axis=None):
    """Находит самое широкое плоское основание среди 6 сторон (или использует forced_axis) и поворачивает его вниз (-Z)."""
    dirs = [
        ("-Z", Vector((0, 0, -1)), Matrix.Identity(4)),
        ("+Z", Vector((0, 0, 1)), Euler((math.pi, 0, 0), 'XYZ').to_matrix().to_4x4()),
        ("-Y", Vector((0, -1, 0)), Euler((math.pi / 2, 0, 0), 'XYZ').to_matrix().to_4x4()),
        ("+Y", Vector((0, 1, 0)), Euler((-math.pi / 2, 0, 0), 'XYZ').to_matrix().to_4x4()),
        ("-X", Vector((-1, 0, 0)), Euler((0, -math.pi / 2, 0), 'XYZ').to_matrix().to_4x4()),
        ("+X", Vector((1, 0, 0)), Euler((0, math.pi / 2, 0), 'XYZ').to_matrix().to_4x4()),
    ]
    dir_map = {label: rot_mat for label, _, rot_mat in dirs}

    if forced_axis in dir_map:
        if forced_axis != "-Z":
            obj.data.transform(dir_map[forced_axis])
            obj.data.update()
            print(f"  [Orient] Применена ось основания от диспетчера: {forced_axis} -> вниз (-Z).")
        else:
            print("  [Orient] Основание уже внизу (-Z) по данным диспетчера.")
        return

    bm = bmesh.new()
    bm.from_mesh(obj.data)
    bm.faces.ensure_lookup_table()

    coords = [v.co for v in bm.verts]
    mins = Vector((min(c.x for c in coords), min(c.y for c in coords), min(c.z for c in coords)))
    maxs = Vector((max(c.x for c in coords), max(c.y for c in coords), max(c.z for c in coords)))
    size = maxs - mins
    tol = max(size) * 0.015

    proj_map = {
        "-Z": -mins.z, "+Z": maxs.z,
        "-Y": -mins.y, "+Y": maxs.y,
        "-X": -mins.x, "+X": maxs.x,
    }

    best_label = "-Z"
    best_area = -1.0
    best_rot = Matrix.Identity(4)

    for label, d, rot_mat in dirs:
        max_proj = proj_map[label]
        area = 0.0
        for f in bm.faces:
            if f.normal.dot(d) > 0.90:
                c = f.calc_center_median()
                if c.dot(d) >= max_proj - tol:
                    area += f.calc_area()
        if area > best_area:
            best_area = area
            best_label = label
            best_rot = rot_mat

    bm.free()

    if best_label != "-Z":
        obj.data.transform(best_rot)
        obj.data.update()
        print(f"  [Orient] Основание обнаружено на стороне {best_label} (площадь={best_area:.2f}), повёрнуто вниз (-Z).")
    else:
        print(f"  [Orient] Основание уже внизу (-Z, площадь={best_area:.2f}).")


def auto_scale_and_ground(obj, target_height_mm):
    """Масштабирует модель до заданной высоты и ставит на Z=0 по центру основания."""
    coords = [v.co for v in obj.data.vertices]
    z_min = min(c.z for c in coords)
    z_max = max(c.z for c in coords)
    cur_height = z_max - z_min
    if cur_height <= 1e-6:
        raise RuntimeError("Zero height mesh")

    scale = target_height_mm / cur_height
    obj.data.transform(Matrix.Scale(scale, 4))

    coords = [v.co for v in obj.data.vertices]
    z_min = min(c.z for c in coords)
    # Центрируем по XY относительно нижней части (основания)
    base_pts = [c for c in coords if c.z <= z_min + 2.0]
    cx = (min(c.x for c in base_pts) + max(c.x for c in base_pts)) * 0.5
    cy = (min(c.y for c in base_pts) + max(c.y for c in base_pts)) * 0.5

    obj.data.transform(Matrix.Translation(Vector((-cx, -cy, -z_min))))
    obj.data.update()
    print(f"  [Scale] Масштаб x{scale:.4f} -> высота {target_height_mm:.1f} мм, дно на Z=0.0.")


def create_inner_cavity(outer_obj, wall_mm, bottom_mm, voxel_size_mm):
    """Создаёт внутреннюю полость через OpenVDB SDF с отступом wall_mm и подрезкой дна на bottom_mm."""
    cavity_mesh = outer_obj.data.copy()
    cavity_obj = bpy.data.objects.new("InnerCavity", cavity_mesh)
    bpy.context.collection.objects.link(cavity_obj)

    mod = cavity_obj.modifiers.new("HollowSDF", 'NODES')
    ng = bpy.data.node_groups.new("HollowSDF_Tree", 'GeometryNodeTree')
    ng.interface.new_socket("Geometry", in_out='INPUT', socket_type='NodeSocketGeometry')
    ng.interface.new_socket("Geometry", in_out='OUTPUT', socket_type='NodeSocketGeometry')
    mod.node_group = ng

    n_in = ng.nodes.new('NodeGroupInput')
    n_out = ng.nodes.new('NodeGroupOutput')
    n_m2sdf = ng.nodes.new('GeometryNodeMeshToSDFGrid')
    n_off = ng.nodes.new('GeometryNodeSDFGridOffset')
    n_g2m = ng.nodes.new('GeometryNodeGridToMesh')

    band_width = max(8, int(math.ceil(wall_mm / voxel_size_mm)) + 4)
    n_m2sdf.inputs['Voxel Size'].default_value = voxel_size_mm
    n_m2sdf.inputs['Band Width'].default_value = band_width
    n_off.inputs['Distance'].default_value = -wall_mm
    n_g2m.inputs['Threshold'].default_value = 0.0
    n_g2m.inputs['Adaptivity'].default_value = 0.05

    ng.links.new(n_in.outputs['Geometry'], n_m2sdf.inputs['Mesh'])
    ng.links.new(n_m2sdf.outputs['SDF Grid'], n_off.inputs['Grid'])
    ng.links.new(n_off.outputs['Grid'], n_g2m.inputs['Grid'])
    ng.links.new(n_g2m.outputs['Mesh'], n_out.inputs['Geometry'])

    bpy.context.view_layer.objects.active = cavity_obj
    bpy.ops.object.modifier_apply(modifier="HollowSDF")

    # Подрезаем полость снизу на уровне Z = bottom_mm, чтобы толщина дна была ровно bottom_mm
    bm = bmesh.new()
    bm.from_mesh(cavity_obj.data)
    geom = bm.verts[:] + bm.edges[:] + bm.faces[:]
    res = bmesh.ops.bisect_plane(
        bm,
        geom=geom,
        plane_co=(0.0, 0.0, bottom_mm),
        plane_no=(0.0, 0.0, 1.0),
        clear_inner=True,
        clear_outer=False,
    )
    # Заполняем срез снизу
    cut_edges = [e for e in res['geom_cut'] if isinstance(e, bmesh.types.BMEdge)]
    if cut_edges:
        bmesh.ops.holes_fill(bm, edges=cut_edges, sides=0)
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
    bm.to_mesh(cavity_obj.data)
    cavity_obj.data.update()
    bm.free()

    print(f"  [Cavity] Полость создана (стенка {wall_mm} мм, дно {bottom_mm} мм, граней: {len(cavity_obj.data.polygons):,}).")
    return cavity_obj


def is_point_inside_bvh(bvh, pt):
    """Проверяет, находится ли точка внутри замкнутого меша (raycast по +Z)."""
    count = 0
    origin = Vector(pt)
    direction = Vector((0.0, 0.0, 1.0))
    while True:
        loc, norm, idx, dist = bvh.ray_cast(origin, direction)
        if loc is None:
            break
        count += 1
        origin = loc + direction * 1e-4
    return (count % 2) == 1


def find_drain_hole_positions(cavity_obj, bottom_mm, hole_diam_mm, num_holes):
    """Находит оптимальные центры отверстий в основании, гарантированно попадающие в полость."""
    radius = hole_diam_mm * 0.5
    margin = radius + 1.0  # запас от внутренней стенки полости
    sample_z = bottom_mm + 1.5

    bm = bmesh.new()
    bm.from_mesh(cavity_obj.data)
    bvh = BVHTree.FromBMesh(bm)

    slice_pts = [v.co for v in bm.verts if bottom_mm <= v.co.z <= bottom_mm + 10.0]
    if not slice_pts:
        slice_pts = [v.co for v in bm.verts]
    xs = [p.x for p in slice_pts]
    ys = [p.y for p in slice_pts]
    x_min, x_max = min(xs), max(xs)
    y_min, y_max = min(ys), max(ys)

    step = 2.0
    angles = [i * (2.0 * math.pi / 8.0) for i in range(8)]
    ring_offsets = [(margin * math.cos(a), margin * math.sin(a)) for a in angles]

    valid_pts = []
    x = x_min + margin
    while x <= x_max - margin:
        y = y_min + margin
        while y <= y_max - margin:
            if is_point_inside_bvh(bvh, (x, y, sample_z)):
                if all(is_point_inside_bvh(bvh, (x + dx, y + dy, sample_z)) for dx, dy in ring_offsets):
                    # Узнаём высоту потолка полости над этой точкой
                    loc, _, _, _ = bvh.ray_cast(Vector((x, y, sample_z)), Vector((0, 0, 1)))
                    roof_z = loc.z if loc is not None else (bottom_mm + 10.0)
                    valid_pts.append((x, y, roof_z))
            y += step
        x += step

    bm.free()

    if len(valid_pts) < num_holes:
        print(f"  [Holes] ВНИМАНИЕ: найдено только {len(valid_pts)} подходящих точек для отверстий {hole_diam_mm} мм!")
        if not valid_pts:
            return [(0.0, 0.0, bottom_mm + 5.0)]
        return valid_pts[:num_holes]

    # Выбираем 2 максимально удалённые друг от друга точки (или сбалансированные по центру)
    best_pair = None
    best_score = -1.0
    # Для скорости берём до 250 точек равномерно, если точек много
    pts_sub = valid_pts[::max(1, len(valid_pts) // 250)]
    for i in range(len(pts_sub)):
        for j in range(i + 1, len(pts_sub)):
            p1, p2 = pts_sub[i], pts_sub[j]
            dist = math.hypot(p1[0] - p2[0], p1[1] - p2[1])
            # Небольшой приоритет симметрии относительно (0, 0)
            mid_dist = math.hypot((p1[0] + p2[0]) * 0.5, (p1[1] + p2[1]) * 0.5)
            score = dist - mid_dist * 0.5
            if score > best_score:
                best_score = score
                best_pair = [p1, p2]

    return best_pair


def create_hole_cylinders(hole_positions, hole_diam_mm, bottom_mm):
    """Создаёт цилиндры для дренажных отверстий."""
    radius = hole_diam_mm * 0.5
    cyl_objs = []
    for idx, (hx, hy, roof_z) in enumerate(hole_positions):
        z_bottom = -1.0
        # Заходим внутрь полости минимум на 2 мм выше дна, но не пробиваем потолок полости
        z_top = min(bottom_mm + 6.0, max(bottom_mm + 2.0, roof_z - 0.5))
        height = z_top - z_bottom
        z_center = (z_bottom + z_top) * 0.5

        bpy.ops.mesh.primitive_cylinder_add(
            vertices=48,
            radius=radius,
            depth=height,
            location=(hx, hy, z_center),
        )
        cyl = bpy.context.active_object
        cyl.name = f"DrainHole_{idx+1}"
        cyl_objs.append(cyl)
        print(f"  [Holes] Отверстие #{idx+1}: ({hx:.1f}, {hy:.1f}) мм, диаметр {hole_diam_mm} мм, Z=[{z_bottom:.1f}..{z_top:.1f}].")

    return cyl_objs


def create_pocket_drain_channels(cavity_obj, outer_obj, channel_diam_mm, bottom_mm, min_faces=40):
    """Находит изолированные карманы в полости, удаляет микро-пузыри и пробивает каналы 3-4 мм вниз."""
    bm = bmesh.new()
    bm.from_mesh(cavity_obj.data)
    bm.verts.ensure_lookup_table()
    bm.faces.ensure_lookup_table()

    visited = set()
    components = []
    for v in bm.verts:
        if v.index in visited:
            continue
        comp_verts = []
        stack = [v]
        visited.add(v.index)
        while stack:
            curr = stack.pop()
            comp_verts.append(curr)
            for e in curr.link_edges:
                other = e.other_vert(curr)
                if other.index not in visited:
                    visited.add(other.index)
                    stack.append(other)
        comp_faces = set()
        for cv in comp_verts:
            comp_faces.update(cv.link_faces)
        components.append((comp_verts, comp_faces))

    if len(components) <= 1:
        bm.free()
        return []

    to_delete = []
    kept = []
    for comp_verts, comp_faces in components:
        if len(comp_faces) < min_faces:
            to_delete.extend(comp_verts)
        else:
            z_min = min(v.co.z for v in comp_verts)
            kept.append((z_min, comp_verts, comp_faces))

    if to_delete:
        bmesh.ops.delete(bm, geom=to_delete, context='VERTS')
        bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
        bm.to_mesh(cavity_obj.data)
        cavity_obj.data.update()
        print(f"  [Pockets] Удалено микро-пузырьков полости: {len(components) - len(kept)}")

    if len(kept) <= 1:
        bm.free()
        return []

    # Сортируем по z_min: самая нижняя компонента — главная полость основания
    kept.sort(key=lambda item: item[0])
    base_z_min = kept[0][0]

    # BVH по оставшимся (нижним) компонентам и внешней оболочке
    outer_bm = bmesh.new()
    outer_bm.from_mesh(outer_obj.data)
    outer_bvh = BVHTree.FromBMesh(outer_bm)
    outer_bm.free()

    cavity_bvh = BVHTree.FromBMesh(bm)
    bm.free()

    channels = []
    for idx, (z_min, comp_verts, comp_faces) in enumerate(kept[1:], start=1):
        if z_min <= base_z_min + 0.5:
            continue
        # Нижняя площадка кармана
        low_pts = [v.co for v in comp_verts if v.co.z <= z_min + 2.0]
        cx = sum(p.x for p in low_pts) / len(low_pts)
        cy = sum(p.y for p in low_pts) / len(low_pts)

        # Ищем, на какой глубине снизу находится нижняя полость или дно модели
        z_top = z_min + 2.5
        z_bot = -1.0
        # Проверяем лучом вниз из (cx, cy, z_min - 0.2) до пересечения с полостью ниже
        probe = Vector((cx, cy, z_min - 0.2))
        while probe.z > 0.0:
            loc, norm, f_idx, dist = cavity_bvh.ray_cast(probe, Vector((0.0, 0.0, -1.0)))
            if loc is None:
                break
            # Если попали в нижележащую полость — уходим чуть внутрь неё
            if loc.z < z_min - 0.5:
                z_bot = max(bottom_mm + 1.0, loc.z - 2.0)
                break
            probe = loc + Vector((0.0, 0.0, -0.05))

        # Подбираем диаметр (3.5 мм или 3.0 мм), чтобы не порвать наружную стенку по пути
        chosen_diam = channel_diam_mm
        for cand_d in (channel_diam_mm, 3.0):
            r = cand_d * 0.5
            mid_z = (z_min + max(z_bot, 0.5)) * 0.5
            ok = True
            for a in range(8):
                ang = a * (2.0 * math.pi / 8.0)
                pt = (cx + r * math.cos(ang), cy + r * math.sin(ang), mid_z)
                if not is_point_inside_bvh(outer_bvh, pt):
                    ok = False
                    break
            if ok:
                chosen_diam = cand_d
                break

        height = z_top - z_bot
        z_center = (z_top + z_bot) * 0.5
        bpy.ops.mesh.primitive_cylinder_add(
            vertices=32,
            radius=chosen_diam * 0.5,
            depth=height,
            location=(cx, cy, z_center),
        )
        cyl = bpy.context.active_object
        cyl.name = f"PocketChannel_{idx}"
        channels.append(cyl)
        print(f"  [Pockets] Изолированный карман #{idx} (Z_min={z_min:.1f} мм): канал ({cx:.1f}, {cy:.1f}) Ø{chosen_diam:.1f} мм, Z=[{z_bot:.1f}..{z_top:.1f}].")

    return channels


def apply_boolean_difference(target_obj, cutter_obj, name="BoolDiff", solver='MANIFOLD'):
    faces_before = len(target_obj.data.polygons)
    mod = target_obj.modifiers.new(name, 'BOOLEAN')
    mod.operation = 'DIFFERENCE'
    mod.object = cutter_obj
    mod.solver = solver
    bpy.context.view_layer.objects.active = target_obj
    bpy.ops.object.modifier_apply(modifier=name)
    faces_after = len(target_obj.data.polygons)
    if faces_after == faces_before and solver == 'MANIFOLD':
        print(f"  [Boolean] MANIFOLD не применился к {name}, переключаюсь на EXACT...")
        mod = target_obj.modifiers.new(name + "_Exact", 'BOOLEAN')
        mod.operation = 'DIFFERENCE'
        mod.object = cutter_obj
        mod.solver = 'EXACT'
        bpy.context.view_layer.objects.active = target_obj
        bpy.ops.object.modifier_apply(modifier=name + "_Exact")


def prescale_before_repair(obj, target_height_mm):
    """Предварительно масштабирует мелкую модель до ~target_height_mm перед ремонтом во избежание 'мыла'."""
    max_dim = max(obj.dimensions.x, obj.dimensions.y, obj.dimensions.z)
    if max_dim > 1e-6 and max_dim < target_height_mm * 0.5:
        factor = target_height_mm / max_dim
        obj.data.transform(Matrix.Scale(factor, 4))
        obj.data.update()
        print(f"  [PreScale] Предварительный масштаб x{factor:.4f} перед ремонтом (max_dim {max_dim:.2f} -> {target_height_mm:.1f} мм).")


def process_file(
    filepath,
    output_dir,
    out_path=None,
    skip_repair=False,
    forced_axis=None,
    target_height_mm=TARGET_HEIGHT_MM,
    wall_mm=WALL_THICKNESS_MM,
    bottom_mm=BOTTOM_THICKNESS_MM,
    hole_diam_mm=HOLE_DIAMETER_MM,
    num_holes=NUM_HOLES,
    channel_diam_mm=CHANNEL_DIAMETER_MM,
):
    t0 = time.time()
    fname = os.path.basename(filepath)
    base_name = os.path.splitext(fname)[0]
    if out_path is None:
        out_path = os.path.join(output_dir, f"{base_name}_hollow.stl")

    print("=" * 60)
    print(f"Обработка: {fname}")

    clear_scene()
    outer_obj = import_stl(filepath)

    # 1. Предварительный масштаб и ремонт сетки
    if not skip_repair:
        prescale_before_repair(outer_obj, target_height_mm)
        repair_mesh(outer_obj)
    else:
        bm = bmesh.new()
        bm.from_mesh(outer_obj.data)
        nm = sum(1 for e in bm.edges if not e.is_manifold)
        bm.free()
        if nm > 0:
            print(f"  [Repair] Обнаружено {nm} non-manifold рёбер после внешнего ремонта, дочищаю...")
            repair_mesh(outer_obj)
        else:
            print("  [Repair] Сетка уже чистая (non-manifold: 0).")

    # 2. Авто-ориентация (широкое основание вниз)
    auto_orient_base_down(outer_obj, forced_axis=forced_axis)

    # 3. Авто-масштабирование и установка на Z=0
    auto_scale_and_ground(outer_obj, target_height_mm)

    # 4. Создание внутренней полости
    cavity_obj = create_inner_cavity(
        outer_obj,
        wall_mm,
        bottom_mm,
        SDF_VOXEL_SIZE_MM,
    )

    # 5. Поиск мест и создание отверстий в дне + каналов для карманов
    hole_positions = find_drain_hole_positions(
        cavity_obj,
        bottom_mm,
        hole_diam_mm,
        num_holes,
    )
    hole_cyls = create_hole_cylinders(hole_positions, hole_diam_mm, bottom_mm)
    channel_cyls = create_pocket_drain_channels(
        cavity_obj, outer_obj, channel_diam_mm, bottom_mm, MIN_POCKET_FACES
    )

    # 6. Булево вычитание полости, каналов и отверстий из внешней модели
    apply_boolean_difference(outer_obj, cavity_obj, "BoolCavity")
    bpy.data.objects.remove(cavity_obj, do_unlink=True)

    for idx, cyl in enumerate(hole_cyls + channel_cyls):
        apply_boolean_difference(outer_obj, cyl, f"BoolHole_{idx+1}")
        bpy.data.objects.remove(cyl, do_unlink=True)

    # 7. Финальная проверка целостности
    bm = bmesh.new()
    bm.from_mesh(outer_obj.data)
    non_manifold = sum(1 for e in bm.edges if not e.is_manifold)
    bm.free()

    dims = outer_obj.dimensions
    print(f"  [Result] Габариты: {dims.x:.2f} x {dims.y:.2f} x {dims.z:.2f} мм, граней: {len(outer_obj.data.polygons):,}, non-manifold: {non_manifold}")

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    export_stl(outer_obj, out_path)
    print(f"  [Saved] {out_path} ({time.time() - t0:.1f} сек)")


def _parse_cli_args():
    if "--" not in sys.argv:
        return None
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--bottom-axis", default="AUTO")
    parser.add_argument("--skip-repair", action="store_true")
    parser.add_argument("--target-height", type=float, default=TARGET_HEIGHT_MM)
    parser.add_argument("--wall", type=float, default=WALL_THICKNESS_MM)
    parser.add_argument("--bottom", type=float, default=BOTTOM_THICKNESS_MM)
    parser.add_argument("--hole-diam", type=float, default=HOLE_DIAMETER_MM)
    parser.add_argument("--num-holes", type=int, default=NUM_HOLES)
    parser.add_argument("--channel-diam", type=float, default=CHANNEL_DIAMETER_MM)
    return parser.parse_args(sys.argv[sys.argv.index("--") + 1:])


def main():
    args = _parse_cli_args()
    if args is not None:
        forced = args.bottom_axis if args.bottom_axis in {"+X", "-X", "+Y", "-Y", "+Z", "-Z"} else None
        process_file(
            args.input,
            os.path.dirname(os.path.abspath(args.output)),
            out_path=args.output,
            skip_repair=args.skip_repair,
            forced_axis=forced,
            target_height_mm=args.target_height,
            wall_mm=args.wall,
            bottom_mm=args.bottom,
            hole_diam_mm=args.hole_diam,
            num_holes=args.num_holes,
            channel_diam_mm=args.channel_diam,
        )
        return

    workspace = os.path.dirname(os.path.abspath(__file__))
    output_dir = os.path.join(workspace, OUTPUT_DIR_NAME)

    stl_files = sorted(
        f for f in os.listdir(workspace)
        if f.lower().endswith(".stl") and not f.lower().endswith("_hollow.stl")
    )
    if not stl_files:
        print("В папке не найдено STL-файлов.")
        return

    for f in stl_files:
        process_file(os.path.join(workspace, f), output_dir)


if __name__ == "__main__":
    main()
