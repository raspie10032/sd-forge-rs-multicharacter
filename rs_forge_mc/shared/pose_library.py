# SPDX-License-Identifier: GPL-3.0-only
"""Local-only pose catalogue and anatomical retargeting to the editor's MHR rig.

No downloaded pose assets or external requests belong in this module. Libraries
live under ComfyUI/models/rs_pose3d (including configured model paths).
"""
import copy
from functools import lru_cache
import json
from pathlib import Path
import random
import re
import tempfile
import threading
from uuid import uuid4

import numpy as np

from . import mhr
from .pose3d import read_scene

BUNDLED_SCENES = Path(__file__).resolve().parent / 'presets' / 'pose3d'

MAX_CATALOGUE_BYTES = 32_000_000
_save_lock = threading.Lock()


def _unit(v):
    n = np.linalg.norm(v)
    if not np.isfinite(n) or n < 1e-8:
        raise ValueError('Collapsed or invalid pose bone. / 포즈 관절 간 거리가 너무 짧습니다.')
    return v / n


def _basis(x, y):
    y = _unit(y)
    x = _unit(x - y * np.dot(x, y))
    return np.column_stack((x, y, np.cross(x, y)))


def _aim(a, b):
    a, b = _unit(a), _unit(b)
    c = np.clip(a @ b, -1., 1.)
    v = np.cross(a, b)
    if c < -1 + 1e-8:
        axis = _unit(np.cross(a, np.eye(3)[np.argmin(np.abs(a))]))
        return 2 * np.outer(axis, axis) - np.eye(3)
    k = np.array([[0, -v[2], v[1]], [v[2], 0, -v[0]], [-v[1], v[0], 0]])
    return np.eye(3) + k + k @ k / (1 + c)


def euler_xyz(r):
    """Extrinsic XYZ degrees, matching mhr.rotation, including gimbal lock."""
    y = np.arcsin(np.clip(-r[2, 0], -1., 1.))
    if abs(np.cos(y)) > 1e-7:
        x, z = np.arctan2(r[2, 1], r[2, 2]), np.arctan2(r[1, 0], r[0, 0])
    else:
        x, z = np.arctan2(-r[1, 2], r[1, 1]), 0.
    return np.rad2deg([x, y, z]).tolist()


def retarget_points(points, *, partial=False):
    """Preserve 3D bone directions, using the editor's own body proportions.

    Position-only sources cannot recover axial twist/fingers or hidden joints.
    Body/limb alignment is explicit rather than a learned pose approximation.
    """
    d = mhr.asset()
    indices = {k: d['names'].index(v) for k, v in d['controls'].items()}
    targets = {k: np.asarray(v, dtype=float) for k, v in points.items()}
    if any(v.shape != (3,) or not np.isfinite(v).all() for v in targets.values()):
        raise ValueError('Pose points must be finite XYZ triples.')
    angles = copy.deepcopy(d['presets']['standing']) if partial else {}

    def world():
        g = mhr.global_matrices({d['controls'][k]: v for k, v in angles.items()})
        return g, {k: g[i, :3, 3] for k, i in indices.items()}

    def set_world(key, desired, g):
        i = indices[key]
        parent = d['parents'][i]
        parent_r = g[parent, :3, :3] if parent >= 0 else np.eye(3)
        bind_r = mhr.quaternion(d['localTransforms'][i]['quaternion'])
        angles[key] = euler_xyz(bind_r.T @ parent_r.T @ desired)

    for key, side_a, side_b, top, bottom in [
        ('pelvis', 'left_hip', 'right_hip', 'neck', 'pelvis'),
        ('chest', 'left_shoulder', 'right_shoulder', 'neck', 'chest'),
    ]:
        g, current = world()
        desired_basis = _basis(targets[side_a] - targets[side_b], targets[top] - targets[bottom])
        current_basis = _basis(current[side_a] - current[side_b], current[top] - current[bottom])
        set_world(key, desired_basis @ current_basis.T @ g[indices[key], :3, :3], g)
    links = [('neck', 'head')]
    for side in ('left', 'right'):
        links += [(side + '_' + a, side + '_' + b) for a, b in
                  [('shoulder', 'elbow'), ('elbow', 'wrist'), ('hip', 'knee'), ('knee', 'ankle')]]
    for a, b in links:
        if partial and (a not in targets or b not in targets):
            continue
        g, current = world()
        turn = _aim(current[b] - current[a], targets[b] - targets[a])
        set_world(a, turn @ g[indices[a], :3, :3], g)
    person = copy.deepcopy(mhr.default_scene()['people'][0])
    person.update(position=[0, 0, 0], joints=angles)
    vertices, _, _ = mhr.mannequin(person)
    return dict(joints=angles, floor_y=float(-vertices[:, 1].min()))


def retarget_rotations(rotations):
    """SAM3D's MHR-native global rotations -> editable MHR controls.

    Controlled descendants absorb motion of intermediate, non-editable bones.
    No OpenPose 2D/depth guess or second learned rig translation is involved.
    """
    d = mhr.asset()
    desired = np.asarray(rotations, dtype=float)
    if desired.shape != (len(d['names']), 3, 3) or not np.isfinite(desired).all():
        raise ValueError('SAM 3D Body returned invalid MHR rotations.')
    if not np.allclose(desired @ desired.transpose(0, 2, 1), np.eye(3), atol=.003) or not np.allclose(np.linalg.det(desired), 1., atol=.003):
        raise ValueError('SAM 3D Body returned invalid rotation matrices.')
    controls = {v: k for k, v in d['controls'].items()}
    globals_, angles = [], {}
    for i, local in enumerate(d['localTransforms']):
        parent = d['parents'][i]
        base = mhr.quaternion(local['quaternion'])
        parent_r = globals_[parent] if parent >= 0 else np.eye(3)
        if d['names'][i] in controls:
            key = controls[d['names'][i]]
            angles[key] = euler_xyz(base.T @ parent_r.T @ desired[i])
            base = base @ mhr.rotation(angles[key])
        globals_.append(parent_r @ base)
    person = copy.deepcopy(mhr.default_scene()['people'][0])
    person.update(position=[0, 0, 0], rotation=[0, 0, 0], scale=1., bulk=1., joints=angles)
    vertices, _, _ = mhr.mannequin(person)
    return dict(joints=angles, floor_y=float(-vertices[:, 1].min()))


def library_directories():
    import folder_paths
    try:
        directories = folder_paths.get_folder_paths('rs_pose3d')
    except KeyError:
        directories = []
    return list(dict.fromkeys([Path(folder_paths.models_dir) / 'rs_pose3d', *map(Path, directories)]))


def _entry(p, used):
    if not isinstance(p, dict):
        raise ValueError('Invalid pose entry.')
    identity = p.get('id')
    if not isinstance(identity, str) or not 1 <= len(identity) <= 160 or identity in used:
        raise ValueError('Invalid/duplicate pose ID.')
    joints = p.get('joints')
    if not isinstance(joints, dict) or not joints.keys() <= mhr.asset()['controls'].keys():
        raise ValueError('Unknown pose joint.')
    for v in joints.values():
        if not isinstance(v, list) or len(v) != 3 or any(type(a) not in (int, float) for a in v) or not np.isfinite(v).all() or np.max(np.abs(v)) > 180:
            raise ValueError('Pose angles must be finite degrees (-180 to 180).')
    floor = p.get('floor_y', 0.)
    if type(floor) not in (int, float) or not np.isfinite(floor) or abs(floor) > 5:
        raise ValueError('Invalid pose ground offset.')
    return dict(id=identity, name=str(p.get('name', identity))[:160], joints=copy.deepcopy(joints), floor_y=floor)


def _catalogue(path, used):
    if path.stat().st_size > MAX_CATALOGUE_BYTES:
        raise ValueError('Catalogue exceeds 32 MB.')
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict) or data.get('schema') != 'rs.pose-library.v1' or not isinstance(data.get('poses'), list):
        raise ValueError('Unsupported pose library schema.')
    entries, identities = [], set(used)
    for p in data['poses']:
        entry = _entry(p, identities)
        entries.append(entry)
        identities.add(entry['id'])
    return entries


def save_pose(raw, directory=None):
    """Append to the fixed personal catalogue, without replacing installed poses.

    Only local joint rotations are reusable: camera, character identity, body
    proportions, placement and image crop remain properties of the scene.
    """
    return save_poses([raw], directory)[0]


def save_poses(raw_poses, directory=None):
    """Validate and append a complete batch atomically, assigning fresh IDs."""
    if not isinstance(raw_poses, list) or not 1 <= len(raw_poses) <= 2000:
        raise ValueError('Save 1–2000 poses at a time. / 한 번에 1~2000개를 저장하세요.')
    additions = []
    for raw in raw_poses:
        if not isinstance(raw, dict) or not isinstance(raw.get('name'), str) or not 1 <= len(raw['name'].strip()) <= 160:
            raise ValueError('Use a pose name of 1–160 characters. / 포즈 이름을 1–160자로 입력하세요.')
        additions.append(_entry(dict(id='user-' + uuid4().hex, name=raw['name'].strip(),
                                     joints=raw.get('joints'), floor_y=raw.get('floor_y', 0.)), set()))
    directory = library_directories()[0] if directory is None else Path(directory)
    path = directory / 'user-library.json'
    with _save_lock:
        # Reject a damaged catalogue instead of silently losing saved work.
        entries = _catalogue(path, set()) if path.exists() else []
        data = dict(schema='rs.pose-library.v1', poses=[*entries, *additions])
        payload = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        if len(payload.encode('utf-8')) > MAX_CATALOGUE_BYTES:
            raise ValueError('Personal pose catalogue exceeds 32 MB.')
        directory.mkdir(parents=True, exist_ok=True)
        temp = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=directory, prefix='.user-library-', suffix='.tmp', delete=False) as stream:
                temp = Path(stream.name)
                stream.write(payload)
            temp.replace(path)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
    return additions


def _read_scene_preset(entry):
    rating = entry.get('rating')
    if rating not in ('G', 'S', 'Q', 'E'):
        raise ValueError('Scene rating must be G, S, Q or E.')
    scene = read_scene(entry.get('scene'))
    if scene['version'] != 2 or not 1 <= len(scene['people']) <= 3:
        raise ValueError('Scene presets require an MHR scene with 1–3 people.')
    return dict(rating=rating, scene=scene)


def scene_catalogue_key(directories=None):
    if directories is None:
        directories = [*library_directories(), BUNDLED_SCENES]
    key = []
    for directory in map(Path, directories):
        path = directory / 'scene-presets.json'
        try:
            stat = path.stat()
            stamp = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        except OSError:
            stamp = None
        key.append((directory, stamp))
    return tuple(key)


@lru_cache(maxsize=4)
def _scene_catalogue(key):
    filename = 'scene-presets.json'
    entries, warnings, identities = [], [], set()
    for directory, stamp in key:
        if stamp is None:
            continue
        try:
            root = directory.resolve()
            path = (root / filename).resolve()
            if not path.is_relative_to(root):
                raise ValueError('Catalogue must stay inside a configured pose directory.')
            with path.open('rb') as source:
                content = source.read(MAX_CATALOGUE_BYTES + 1)
            if len(content) > MAX_CATALOGUE_BYTES:
                raise ValueError('Catalogue exceeds 32 MB.')
            data = json.loads(content.decode('utf-8'))
            if not isinstance(data, dict) or data.get('schema') != 'rs.pose-scene-library.v1' or not isinstance(data.get('scenes'), list):
                raise ValueError('Unsupported scene library schema.')
            pending = {}
            for raw in data['scenes']:
                identity = raw.get('id') if isinstance(raw, dict) else None
                if not isinstance(identity, str) or not 1 <= len(identity) <= 160 or identity in pending:
                    raise ValueError('Invalid/duplicate scene ID.')
                if identity in identities:
                    if directory == BUNDLED_SCENES:
                        continue
                    raise ValueError('Invalid/duplicate scene ID.')
                pending[identity] = dict(id=identity, name=str(raw.get('name', identity))[:160], **_read_scene_preset(raw))
            entries.extend(pending.values())
            identities.update(pending)
        except (OSError, RuntimeError, UnicodeError):
            warnings.append(f'{filename}: Cannot read the scene catalogue.')
        except (ValueError, TypeError) as error:
            warnings.append(f'{filename}: {error}')
    return entries, warnings


def _with_body_types(preset, body_types):
    scene = preset['scene']
    people = []
    for person, body_type in zip(scene['people'], body_types, strict=True):
        if body_type == 'preset' or body_type == person.get('body_type', 'adult'):
            people.append(person)
            continue
        changed = dict(person, position=list(person['position']))
        if body_type == 'adult':
            changed.pop('body_type', None)
        else:
            changed['body_type'] = body_type
        # Source-photo clipping planes belong to the original body proportions.
        if changed.pop('source_frame', None) is None:
            before = mhr.mannequin(person)[0][:, 1].min()
            after = mhr.mannequin(changed)[0][:, 1].min()
            changed['position'][1] = float(np.clip(changed['position'][1] + before - after, -10, 10))
        people.append(changed)
    return dict(preset, scene=dict(scene, people=people))


def parse_scene_wildcard(wildcard):
    if not isinstance(wildcard, str):
        raise ValueError('Scene wildcard must be text.')
    match = re.fullmatch(r'__pose/([1-3])/(G|S|Q|E|all)(?:/([a-z]+(?:,[a-z]+){0,2}))?__',
                         wildcard.strip(), re.IGNORECASE)
    if not match:
        raise ValueError('Use __pose/2/S__ for a 2-person S scene. Choose 1–3 people and G, S, Q, E or all. / 장면 와일드카드의 인원수와 등급을 확인해 주세요.')
    count, rating = int(match[1]), match[2].upper()
    body_types = match[3].lower().split(',') if match[3] else []
    if body_types and (len(body_types) != count or not set(body_types) <= {'preset', 'adult', *mhr.body_profiles()}):
        raise ValueError('Choose one valid body type per person. / 인원수에 맞춰 각 인물의 체형을 선택해 주세요.')
    return count, rating, body_types


def shuffled_scenes(wildcard, seed, directories=None):
    count, rating, body_types = parse_scene_wildcard(wildcard)
    if type(seed) is not int or not -1 <= seed <= 2**53 - 1:
        raise ValueError('Pose seed must be -1 or a nonnegative integer up to 2⁵³−1. / 포즈 시드 범위를 확인해 주세요.')
    scenes, warnings = _scene_catalogue(scene_catalogue_key(directories))
    choices = [preset for preset in scenes if len(preset['scene']['people']) == count
               and (rating == 'ALL' or preset['rating'] == rating)]
    if not choices:
        detail = f" ({' / '.join(warnings)})" if warnings else ''
        raise ValueError(f'No local scenes for {wildcard}. / 조건에 맞는 장면 프리셋이 없습니다.{detail}')
    rng = random.SystemRandom() if seed == -1 else random.Random(seed)
    rng.shuffle(choices)
    if body_types and any(body_type != 'preset' for body_type in body_types):
        # Only retarget the candidates the caller tries to render.
        return (_with_body_types(preset, body_types) for preset in choices)
    return choices


def read_library(directories=None):
    """Read local catalogues; never resolve a caller-provided filesystem path."""
    entries, warnings, used = [], [], set()
    pose_dirs = library_directories() if directories is None else list(directories)
    for directory in pose_dirs:
        for filename in ('library.json', 'user-library.json'):
            try:
                root = Path(directory).resolve()
                path = (root / filename).resolve()
                if not path.is_relative_to(root):
                    raise ValueError('Catalogue must stay inside a configured pose directory.')
                if not path.is_file():
                    continue
                poses = _catalogue(path, used)
                entries.extend(poses)
                used.update(p['id'] for p in poses)
            except (OSError, RuntimeError, UnicodeError):
                warnings.append(f'{filename}: Cannot read the pose catalogue.')
            except (ValueError, TypeError, AttributeError) as error:
                warnings.append(f'{filename}: {error}')
    scenes, scene_warnings = _scene_catalogue(scene_catalogue_key([*pose_dirs, BUNDLED_SCENES]))
    return dict(poses=entries, scenes=scenes, warnings=warnings + scene_warnings)
