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


def flatten_bottom(obj, target_height_mm, cut_mm=0.8):
    """Срезает нижний слой (рельеф, номера, логотипы на дне) и делает основание идеально плоским на Z=0."""
    if cut_mm <= 0.0:
        return
    coords = [v.co for v in obj.data.vertices]
    z_min = min(c.z for c in coords)
    z_max = max(c.z for c in coords)
    if (z_max - z_min) < max(20.0, cut_mm * 5.0):
        return

    bm = bmesh.new()
    bm.from_mesh(obj.data)
    geom = bm.verts[:] + bm.edges[:] + bm.faces[:]
    res = bmesh.ops.bisect_plane(
        bm,
        geom=geom,
        plane_co=(0.0, 0.0, z_min + cut_mm),
        plane_no=(0.0, 0.0, 1.0),
        clear_inner=True,
        clear_outer=False,
    )
    cut_edges = [e for e in res["geom_cut"] if isinstance(e, bmesh.types.BMEdge)]
    if cut_edges:
        filled = bmesh.ops.holes_fill(bm, edges=cut_edges, sides=0)
        new_faces = [f for f in filled.get("faces", []) if isinstance(f, bmesh.types.BMFace)]
        if new_faces:
            bmesh.ops.triangulate(bm, faces=new_faces)

    # Удаляем мелкие оторванные полости-остатки вдавленных цифр/логотипов у самого дна
    bm.verts.ensure_lookup_table()
    visited = set()
    comps = []
    for v in bm.verts:
        if v.index in visited:
            continue
        c_verts = []
        stack = [v]
        visited.add(v.index)
        while stack:
            curr = stack.pop()
            c_verts.append(curr)
            for e in curr.link_edges:
                other = e.other_vert(curr)
                if other.index not in visited:
                    visited.add(other.index)
                    stack.append(other)
        c_faces = set()
        for cv in c_verts:
            c_faces.update(cv.link_faces)
        comps.append((c_verts, c_faces))

    removed_shells = 0
    if len(comps) > 1:
        comps.sort(key=lambda item: len(item[1]), reverse=True)
        to_del = []
        for c_verts, c_faces in comps[1:]:
            c_z_max = max(v.co.z for v in c_verts)
            if len(c_faces) < 2000 and c_z_max <= z_min + cut_mm + 3.0:
                to_del.extend(c_verts)
                removed_shells += 1
        if to_del:
            bmesh.ops.delete(bm, geom=to_del, context='VERTS')

    bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
    bm.to_mesh(obj.data)
    obj.data.update()
    bm.free()

    # Опускаем на Z=0 и возвращаем точную целевую высоту
    coords = [v.co for v in obj.data.vertices]
    new_z_min = min(c.z for c in coords)
    new_z_max = max(c.z for c in coords)
    obj.data.transform(Matrix.Translation(Vector((0.0, 0.0, -new_z_min))))
    cur_h = new_z_max - new_z_min
    if cur_h > 1e-6 and abs(cur_h - target_height_mm) > 0.05:
        scale = target_height_mm / cur_h
        obj.data.transform(Matrix.Scale(scale, 4))
    obj.data.update()
    extra = f", удалено остатков рельефа: {removed_shells}" if removed_shells else ""
    print(f"  [FlatBottom] Дно выровнено (срезано {cut_mm:.1f} мм рельефа/номеров{extra}, высота {target_height_mm:.1f} мм).")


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

    # Подрезаем полость снизу на уровне Z = bottom_mm плоским кубом через MANIFOLD,
    # чтобы дно полости гарантированно оставалось на 100% замкнутым (nm_edges = 0)
    coords = [v.co for v in cavity_obj.data.vertices]
    if coords:
        z_min_c = min(c.z for c in coords)
        if z_min_c < bottom_mm:
            span = max(
                max(abs(c.x) for c in coords),
                max(abs(c.y) for c in coords),
                50.0,
            ) * 2.5
            cut_h = (bottom_mm - z_min_c) + 20.0
            bpy.ops.mesh.primitive_cube_add(
                size=1.0,
                location=(0.0, 0.0, bottom_mm - cut_h * 0.5),
            )
            cutter = bpy.context.active_object
            cutter.scale = (span, span, cut_h)
            bpy.ops.object.transform_apply(location=False, rotation=False, scale=True)
            apply_boolean_difference(cavity_obj, cutter, "CutCavityBottom")
            bpy.data.objects.remove(cutter, do_unlink=True)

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
                    # Узнаём МИНИМАЛЬНУЮ высоту потолка полости над центром и всеми 8 точками по краю отверстия,
                    # чтобы цилиндр гарантированно не пробил верхнюю крышку подставки
                    roof_zs = []
                    for dx, dy in [(0.0, 0.0)] + ring_offsets:
                        loc, _, _, _ = bvh.ray_cast(Vector((x + dx, y + dy, sample_z)), Vector((0, 0, 1)))
                        roof_zs.append(loc.z if loc is not None else (bottom_mm + 10.0))
                    min_roof_z = min(roof_zs)
                    if min_roof_z >= bottom_mm + 2.0:
                        valid_pts.append((x, y, min_roof_z))
            y += step
        x += step

    bm.free()

    if len(valid_pts) < num_holes:
        print(
            f"  [WARNING] Не удалось разместить {num_holes} больших отверстия Ø{hole_diam_mm:.1f} мм в дне "
            f"(найдено точек: {len(valid_pts)}). Шаг больших отверстий пропущен."
        )
        return []

    if num_holes == 1:
        # Берём точку ближе к центру
        best = min(valid_pts, key=lambda p: math.hypot(p[0], p[1]))
        return [best]

    # Выбираем 2 максимально удалённые друг от друга НЕпересекающиеся точки
    min_pair_dist = hole_diam_mm + 2.0
    best_pair = None
    best_score = -1e9
    # Для скорости берём до 250 точек равномерно, если точек много
    pts_sub = valid_pts[::max(1, len(valid_pts) // 250)]
    for i in range(len(pts_sub)):
        for j in range(i + 1, len(pts_sub)):
            p1, p2 = pts_sub[i], pts_sub[j]
            dist = math.hypot(p1[0] - p2[0], p1[1] - p2[1])
            if dist < min_pair_dist:
                continue
            # Небольшой приоритет симметрии относительно (0, 0)
            mid_dist = math.hypot((p1[0] + p2[0]) * 0.5, (p1[1] + p2[1]) * 0.5)
            score = dist - mid_dist * 0.5
            if score > best_score:
                best_score = score
                best_pair = [p1, p2]

    if best_pair is None:
        print(
            f"  [WARNING] Не удалось разместить {num_holes} непересекающихся отверстия Ø{hole_diam_mm:.1f} мм в дне. "
            f"Шаг больших отверстий пропущен."
        )
        return []

    return best_pair


def create_hole_cylinders(hole_positions, hole_diam_mm, bottom_mm):
    """Создаёт цилиндры для дренажных отверстий."""
    radius = hole_diam_mm * 0.5
    cyl_objs = []
    for idx, (hx, hy, roof_z) in enumerate(hole_positions):
        z_bottom = -1.0
        # Всегда режем на 1.0 мм выше указанной толщины дна (строго ниже потолка полости)
        z_top = min(bottom_mm + 1.0, max(bottom_mm + 0.5, roof_z - 0.5))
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


def create_pocket_drain_channels(
    cavity_obj, outer_obj, channel_diam_mm, bottom_mm, min_faces=40, has_bottom_holes=True, max_main_holes=2
):
    """Находит изолированные/приподнятые карманы в полости, удаляет микро-пузыри и пробивает дренажные отверстия 3-4 мм строго внутри полости."""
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

    if not components:
        bm.free()
        return []

    to_delete = []
    kept = []
    for comp_verts, comp_faces in components:
        if len(comp_faces) < min_faces:
            to_delete.extend(comp_verts)
        else:
            z_min = min(v.co.z for v in comp_verts)
            pts = [v.co.copy() for v in comp_verts]
            kept.append((z_min, pts, len(comp_faces)))

    if to_delete:
        bmesh.ops.delete(bm, geom=to_delete, context='VERTS')
        bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
        bm.to_mesh(cavity_obj.data)
        cavity_obj.data.update()
        print(f"  [Pockets] Удалено микро-пузырьков полости: {len(components) - len(kept)}")

    if not kept:
        bm.free()
        return []

    kept.sort(key=lambda item: item[0])
    base_z_min = kept[0][0]

    # Если больших отверстий в дне не было, дренаж 3-4 мм нужен и самой нижней (основной) полости
    targets = kept if not has_bottom_holes else kept[1:]
    if not targets:
        bm.free()
        return []

    outer_bm = bmesh.new()
    outer_bm.from_mesh(outer_obj.data)
    outer_bvh = BVHTree.FromBMesh(outer_bm)
    outer_bm.free()

    cavity_bvh = BVHTree.FromBMesh(bm)
    bm.free()

    # Диаметр отверстий держим строго в диапазоне 3-4 мм
    safe_diam = max(3.0, min(4.0, channel_diam_mm))
    ring_angles = [a * (2.0 * math.pi / 8.0) for a in range(8)]
    cardinal_dirs = [
        Vector((1.0, 0.0, 0.0)),
        Vector((-1.0, 0.0, 0.0)),
        Vector((0.0, 1.0, 0.0)),
        Vector((0.0, -1.0, 0.0)),
    ]
    channels = []

    for idx, (z_min, comp_pts, _n_faces) in enumerate(targets, start=1):
        if has_bottom_holes and z_min <= base_z_min + 0.5:
            continue

        sample_z = z_min + 1.5
        low_pts = [p for p in comp_pts if p.z <= z_min + 4.0] or comp_pts
        x_min = min(p.x for p in low_pts)
        x_max = max(p.x for p in low_pts)
        y_min = min(p.y for p in low_pts)
        y_max = max(p.y for p in low_pts)

        # Ищем все безопасные точки по сетке строго ВНУТРИ самой полости (cavity_bvh)
        step = 1.5
        valid_candidates = []

        for cand_d in (safe_diam, 3.0):
            r_cav = cand_d * 0.5 + 0.4
            r_wall = cand_d * 0.5 + 0.2
            x = x_min + r_cav
            while x <= x_max - r_cav:
                y = y_min + r_cav
                while y <= y_max - r_cav:
                    # Правило 1: центр и весь круг с запасом обязаны быть СТРОГО внутри полости
                    if is_point_inside_bvh(cavity_bvh, (x, y, sample_z)) and all(
                        is_point_inside_bvh(
                            cavity_bvh,
                            (x + r_cav * math.cos(a), y + r_cav * math.sin(a), sample_z),
                        )
                        for a in ring_angles
                    ):
                        # Проверяем высоту потолка полости над точкой
                        loc_roof, _, _, _ = cavity_bvh.ray_cast(Vector((x, y, sample_z)), Vector((0.0, 0.0, 1.0)))
                        roof_z = loc_roof.z if loc_roof is not None else (z_min + 10.0)
                        if roof_z >= z_min + 2.0:
                            z_top = min(z_min + 3.0, roof_z - 0.5)
                            # Правило 2: ищем чистый выход вниз (в нижележащую полость или наружу)
                            z_bot = None
                            probe = Vector((x, y, z_min - 0.2))
                            while probe.z > 0.0:
                                loc, _, _, _ = cavity_bvh.ray_cast(probe, Vector((0.0, 0.0, -1.0)))
                                if loc is None:
                                    break
                                if loc.z < z_min - 0.5:
                                    z_bot = max(bottom_mm + 1.0, loc.z - 2.0)
                                    break
                                probe = loc + Vector((0.0, 0.0, -0.05))

                            if z_bot is None:
                                loc_out, _, _, _ = outer_bvh.ray_cast(
                                    Vector((x, y, z_min - 0.05)), Vector((0.0, 0.0, -1.0))
                                )
                                if loc_out is not None:
                                    z_exit = loc_out.z
                                    if z_exit <= 0.5:
                                        z_bot = -1.0
                                    else:
                                        loc_below, _, _, _ = outer_bvh.ray_cast(
                                            Vector((x, y, z_exit - 0.2)), Vector((0.0, 0.0, -1.0))
                                        )
                                        if loc_below is not None:
                                            gap = z_exit - loc_below.z
                                            if gap >= 1.0:
                                                z_bot = z_exit - min(1.5, gap * 0.5)
                                        else:
                                            z_bot = z_exit - 1.5

                            if z_bot is not None:
                                # Правило 3: на всём проходе через сплошную стенку цилиндр не должен рвать боковую стенку
                                z_pass_lo = max(z_bot + 0.3, 0.4)
                                z_pass_hi = max(z_pass_lo, z_min - 0.2)
                                z_checks = [
                                    z_pass_lo + (z_pass_hi - z_pass_lo) * frac
                                    for frac in (0.25, 0.5, 0.75)
                                ]
                                wall_ok = True
                                for zc in z_checks:
                                    if not all(
                                        is_point_inside_bvh(
                                            outer_bvh,
                                            (x + r_wall * math.cos(a), y + r_wall * math.sin(a), zc),
                                        )
                                        for a in ring_angles
                                    ):
                                        wall_ok = False
                                        break
                                if wall_ok:
                                    # Оцениваем запас до стенок полости (чтобы целиться ровно в центр самой широкой доли)
                                    dists = []
                                    origin = Vector((x, y, sample_z))
                                    for dvec in cardinal_dirs:
                                        l_hit, _, _, d_hit = cavity_bvh.ray_cast(origin, dvec)
                                        dists.append(d_hit if l_hit is not None else 20.0)
                                    clearance = min(dists)
                                    valid_candidates.append((clearance, x, y, cand_d, z_bot, z_top))
                    y += step
                x += step

            if valid_candidates:
                break  # нашли точки для предпочтительного диаметра (3.5 мм), на 3.0 мм не снижаемся

        if not valid_candidates:
            print(
                f"  [WARNING] Не удалось безопасно разместить дренаж Ø{safe_diam:.1f} мм внутри полости на Z={z_min:.1f} мм — "
                f"отверстие не пробито, расставьте дренаж вручную в слайсере."
            )
            continue

        # Сортируем по максимальному запасу от стенок полости
        valid_candidates.sort(key=lambda item: item[0], reverse=True)
        # Для основной полости (когда большие отверстия пропущены) ставим до 2 разнесённых отверстий 3.5 мм, для мелких карманов — 1
        want_count = max_main_holes if (not has_bottom_holes and idx == 1) else 1
        selected = [valid_candidates[0]]
        if want_count > 1:
            min_sep = selected[0][3] + 5.0
            best_second = None
            best_score = -1e9
            for cand in valid_candidates[1:]:
                dist = math.hypot(cand[1] - selected[0][1], cand[2] - selected[0][2])
                if dist >= min_sep:
                    score = cand[0] * 2.0 + dist * 0.25
                    if score > best_score:
                        best_score = score
                        best_second = cand
            if best_second is not None:
                selected.append(best_second)

        for sub_i, (clearance, cx, cy, chosen_diam, z_bot, z_top) in enumerate(selected, start=1):
            height = z_top - z_bot
            z_center = (z_top + z_bot) * 0.5
            bpy.ops.mesh.primitive_cylinder_add(
                vertices=32,
                radius=chosen_diam * 0.5,
                depth=height,
                location=(cx, cy, z_center),
            )
            cyl = bpy.context.active_object
            cyl.name = f"PocketChannel_{idx}_{sub_i}"
            channels.append(cyl)
            print(
                f"  [Pockets] Дренаж полости #{idx}.{sub_i} (Z_min={z_min:.1f} мм, запас={clearance:.1f} мм): "
                f"отверстие ({cx:.1f}, {cy:.1f}) Ø{chosen_diam:.1f} мм, Z=[{z_bot:.1f}..{z_top:.1f}]."
            )

    return channels


def engrave_bottom_label(
    outer_obj, text, text_height_mm=3.0, depth_mm=2.0, avoid_holes=None
):
    """Гравирует номер детали шрифтом Arial на плоском дне (высота 5 мм, глубина 2 мм), обходя отверстия и края."""
    label = (text or "").strip()
    if not label:
        return

    avoid_holes = avoid_holes or []

    # 1. Создаём текстовую кривую с шрифтом Arial
    font_curve = bpy.data.curves.new(name="PartLabelCurve", type='FONT')
    font_curve.body = label
    font_curve.align_x = 'CENTER'
    font_curve.align_y = 'CENTER'
    font_curve.resolution_u = 6
    font_curve.fill_mode = 'FRONT'

    arial_candidates = [
        r"C:\Windows\Fonts\arial.ttf",
        r"C:\Windows\Fonts\ARIAL.TTF",
        r"C:\Windows\Fonts\arialbd.ttf",
    ]
    for fp in arial_candidates:
        if os.path.exists(fp):
            try:
                font_curve.font = bpy.data.fonts.load(fp, check_existing=True)
                break
            except Exception:
                pass

    text_obj = bpy.data.objects.new("PartLabelObj", font_curve)
    bpy.context.collection.objects.link(text_obj)

    bpy.ops.object.select_all(action='DESELECT')
    text_obj.select_set(True)
    bpy.context.view_layer.objects.active = text_obj
    bpy.ops.object.convert(target='MESH')
    text_obj = bpy.context.active_object

    coords = [v.co for v in text_obj.data.vertices]
    if not coords:
        bpy.data.objects.remove(text_obj, do_unlink=True)
        return

    y_min = min(c.y for c in coords)
    y_max = max(c.y for c in coords)
    cur_h = y_max - y_min
    if cur_h <= 1e-6:
        bpy.data.objects.remove(text_obj, do_unlink=True)
        return

    # Масштабируем точно до высоты text_height_mm (5.0 мм)
    scale = text_height_mm / cur_h
    text_obj.data.transform(Matrix.Scale(scale, 4))

    # Центрируем в (0, 0, 0) и поворачиваем на 180° вокруг X, чтобы текст читался правильно при взгляде на дно снизу
    coords = [v.co for v in text_obj.data.vertices]
    cx0 = (min(c.x for c in coords) + max(c.x for c in coords)) * 0.5
    cy0 = (min(c.y for c in coords) + max(c.y for c in coords)) * 0.5
    cz0 = (min(c.z for c in coords) + max(c.z for c in coords)) * 0.5
    text_obj.data.transform(Matrix.Translation(Vector((-cx0, -cy0, -cz0))))
    text_obj.data.transform(Matrix.Rotation(math.pi, 4, 'X'))
    text_obj.data.update()

    # Делаем замкнутый manifold-объём от Z=-0.5 до Z=+depth_mm
    bm = bmesh.new()
    bm.from_mesh(text_obj.data)
    bmesh.ops.remove_doubles(bm, verts=bm.verts[:], dist=1e-4)
    bmesh.ops.triangulate(bm, faces=bm.faces[:])
    for v in bm.verts:
        v.co.z = -0.5
    ext = bmesh.ops.extrude_face_region(bm, geom=bm.faces[:])
    ext_verts = [g for g in ext["geom"] if isinstance(g, bmesh.types.BMVert)]
    bmesh.ops.translate(bm, verts=ext_verts, vec=Vector((0.0, 0.0, depth_mm + 0.5)))
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
    bm.to_mesh(text_obj.data)
    text_obj.data.update()
    bm.free()

    coords = [v.co for v in text_obj.data.vertices]
    tw = max(c.x for c in coords) - min(c.x for c in coords)
    th = max(c.y for c in coords) - min(c.y for c in coords)

    # 2. Ищем свободное место на плоском дне (обходя дренажные отверстия и края подставки)
    outer_bm = bmesh.new()
    outer_bm.from_mesh(outer_obj.data)
    outer_bvh = BVHTree.FromBMesh(outer_bm)
    base_pts = [v.co for v in outer_bm.verts if v.co.z <= 0.25]
    if not base_pts:
        base_pts = [v.co for v in outer_bm.verts]
    bx_min = min(p.x for p in base_pts)
    bx_max = max(p.x for p in base_pts)
    by_min = min(p.y for p in base_pts)
    by_max = max(p.y for p in base_pts)
    bcx = (bx_min + bx_max) * 0.5
    bcy = (by_min + by_max) * 0.5
    outer_bm.free()

    half_w = tw * 0.5 + 1.2
    half_h = th * 0.5 + 1.2

    # Точки проверки по периметру и центру прямоугольника текста
    sample_rel = [
        (0.0, 0.0),
        (-half_w, -half_h), (half_w, -half_h), (-half_w, half_h), (half_w, half_h),
        (0.0, -half_h), (0.0, half_h), (-half_w, 0.0), (half_w, 0.0),
    ]

    candidates = []
    step = 2.0
    x = bx_min + half_w
    while x <= bx_max - half_w:
        y = by_min + half_h
        while y <= by_max - half_h:
            candidates.append((math.hypot(x - bcx, y - bcy), x, y))
            y += step
        x += step
    candidates.sort(key=lambda item: item[0])

    z_check_hi = max(0.6, depth_mm - 0.1)
    chosen_xy = None
    for _, tx, ty in candidates:
        # Проверяем, что прямоугольник текста не пересекает дренажные отверстия (+запас 1.5 мм)
        hole_conflict = False
        for hx, hy, hr in avoid_holes:
            dx = max(abs(hx - tx) - (tw * 0.5), 0.0)
            dy = max(abs(hy - ty) - (th * 0.5), 0.0)
            if math.hypot(dx, dy) < hr + 1.5:
                hole_conflict = True
                break
        if hole_conflict:
            continue

        # Проверяем, что весь прямоугольник текста лежит внутри сплошного дна на глубине [0.4..depth_mm]
        if all(
            is_point_inside_bvh(outer_bvh, (tx + rx, ty + ry, 0.4))
            and is_point_inside_bvh(outer_bvh, (tx + rx, ty + ry, z_check_hi))
            for rx, ry in sample_rel
        ):
            chosen_xy = (tx, ty)
            break

    if chosen_xy is None:
        print(
            f"  [WARNING] Не удалось разместить гравировку '{label}' ({text_height_mm:.0f} мм / {depth_mm:.0f} мм) на дне — "
            f"недостаточно свободного места без пересечения отверстий или краёв."
        )
        bpy.data.objects.remove(text_obj, do_unlink=True)
        return

    tx, ty = chosen_xy
    text_obj.data.transform(Matrix.Translation(Vector((tx, ty, 0.0))))
    text_obj.data.update()
    apply_boolean_difference(outer_obj, text_obj, "BoolLabel")
    bpy.data.objects.remove(text_obj, do_unlink=True)
    print(
        f"  [Label] Гравировка '{label}' на дне в ({tx:.1f}, {ty:.1f}), "
        f"размер {tw:.1f}x{th:.1f} мм, глубина {depth_mm:.1f} мм."
    )


def add_top_pin(outer_obj, diam_mm=0.5, height_mm=2.0, embed_mm=1.5):
    """Добавляет маленькую круглую палочку на самой верхней точке модели для стабильной печати последних слоёв."""
    coords = [v.co for v in outer_obj.data.vertices]
    if not coords:
        return
    top_v = max(coords, key=lambda c: c.z)
    tx, ty, tz = float(top_v.x), float(top_v.y), float(top_v.z)
    z_bot = tz - embed_mm
    z_top = tz + height_mm
    total_h = z_top - z_bot
    z_center = (z_bot + z_top) * 0.5

    bpy.ops.mesh.primitive_cylinder_add(
        vertices=24,
        radius=diam_mm * 0.5,
        depth=total_h,
        location=(tx, ty, z_center),
    )
    pin = bpy.context.active_object
    pin.name = "TopSupportPin"
    apply_boolean_union(outer_obj, pin, "UnionTopPin")
    bpy.data.objects.remove(pin, do_unlink=True)
    print(
        f"  [TopPin] Палочка на макушке ({tx:.1f}, {ty:.1f}): "
        f"Ø{diam_mm:.1f} мм, +{height_mm:.1f} мм (Z=[{z_bot:.1f}..{z_top:.1f}])."
    )


def apply_boolean_union(target_obj, other_obj, name="BoolUnion", solver='MANIFOLD'):
    other_z_min = min((other_obj.matrix_world @ Vector(b)).z for b in other_obj.bound_box)
    before_z_min = min(v.co.z for v in target_obj.data.vertices)
    faces_before = len(target_obj.data.polygons)
    mod = target_obj.modifiers.new(name, 'BOOLEAN')
    mod.operation = 'UNION'
    mod.object = other_obj
    mod.solver = solver
    bpy.context.view_layer.objects.active = target_obj
    bpy.ops.object.modifier_apply(modifier=name)
    faces_after = len(target_obj.data.polygons)
    after_z_min = min(v.co.z for v in target_obj.data.vertices)
    # Если MANIFOLD не присоединил цилиндр (число граней не выросло или нижняя граница не дошла до other_z_min) — повторяем через EXACT
    if solver == 'MANIFOLD' and (faces_after == faces_before or (other_z_min < before_z_min - 0.5 and after_z_min > other_z_min + 0.5)):
        print(f"  [Boolean] MANIFOLD UNION не применился к {name}, переключаюсь на EXACT...")
        mod = target_obj.modifiers.new(name + "_Exact", 'BOOLEAN')
        mod.operation = 'UNION'
        mod.object = other_obj
        mod.solver = 'EXACT'
        bpy.context.view_layer.objects.active = target_obj
        bpy.ops.object.modifier_apply(modifier=name + "_Exact")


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
    part_number="",
    top_pin=True,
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

    # 3. Авто-масштабирование, установка на Z=0 и выравнивание дна (затирание рельефа/номеров)
    auto_scale_and_ground(outer_obj, target_height_mm)
    flatten_bottom(outer_obj, target_height_mm, cut_mm=0.8)

    # 4. Создание внутренней полости
    cavity_obj = create_inner_cavity(
        outer_obj,
        wall_mm,
        bottom_mm,
        SDF_VOXEL_SIZE_MM,
    )

    # 5. Поиск мест и создание отверстий в дне + каналов 3-4 мм для карманов/приподнятых полостей
    hole_positions = find_drain_hole_positions(
        cavity_obj,
        bottom_mm,
        hole_diam_mm,
        num_holes,
    )
    hole_cyls = create_hole_cylinders(hole_positions, hole_diam_mm, bottom_mm)
    channel_cyls = create_pocket_drain_channels(
        cavity_obj,
        outer_obj,
        channel_diam_mm,
        bottom_mm,
        MIN_POCKET_FACES,
        has_bottom_holes=bool(hole_cyls),
    )

    # Запоминаем координаты и радиусы всех отверстий в дне, чтобы гравировка их обошла
    avoid_holes = []
    for cyl in hole_cyls + channel_cyls:
        bb_z_min = min((cyl.matrix_world @ Vector(b)).z for b in cyl.bound_box)
        if bb_z_min <= 0.5:
            avoid_holes.append((cyl.location.x, cyl.location.y, max(cyl.dimensions.x, cyl.dimensions.y) * 0.5))

    # 6. Гравировка номера детали на плоском дне ДО булевых операций полости (пока меш 100% manifold)
    if part_number:
        engrave_bottom_label(
            outer_obj,
            part_number,
            text_height_mm=3.0,
            depth_mm=2.0,
            avoid_holes=avoid_holes,
        )

    # 7. Объединяем полость со всеми дренажными цилиндрами в ОДИН чистый manifold-резак
    # (чтобы внутри полости гарантированно не оставалось "крышечек" цилиндров с нулевой стенкой)
    for idx, cyl in enumerate(hole_cyls + channel_cyls):
        apply_boolean_union(cavity_obj, cyl, f"UnionHole_{idx+1}")
        bpy.data.objects.remove(cyl, do_unlink=True)

    # 8. Одно чистое булево вычитание объединённой полости+отверстий из внешней модели
    apply_boolean_difference(outer_obj, cavity_obj, "BoolCavity")
    bpy.data.objects.remove(cavity_obj, do_unlink=True)

    # 8.5. Жертвенная палочка на самой верхней точке модели (Ø0.5 мм, +2 мм вверх)
    if top_pin:
        add_top_pin(outer_obj, diam_mm=0.5, height_mm=2.0, embed_mm=1.5)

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
    parser.add_argument("--part-number", type=str, default="")
    parser.add_argument("--no-top-pin", action="store_true")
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
            part_number=args.part_number,
            top_pin=not args.no_top_pin,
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
