"""Focus Mode: the selected block shown large in its scene, with its own controls.

A WebView2 pane (focus_view.cs, compiled to FocusView.exe) sits over HX Edit's signal flow and edit panel
and shows focus_view.html. This module builds what the page needs to draw any block, from HX Edit's own
files in the prepared copy's res folder, and drives the pane:

- HelixModelDefs.bin: every model's parameters (name, range, default, display type);
- HelixControls.json: how each display type is shown (format, units, the names of a switch's positions);
- HX_ModelCatalog.bin: the models' names, pictures, categories (with HX Edit's category colours) and the
  order of their parameters, which is also the order of the Floor's parameter pages;
- floor_store: the scene of each category, the same assignment the Floor look page sends to the Floor;
- settings.json "presetLooks": what a preset changes in that (its own background, a block's background or picture).

The live values come from focus_view.js (it reads the edit buffer inside HX Edit). Nothing here talks to
the device.
"""
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import struct
import subprocess
from threading import Event, Thread
from urllib.parse import quote

import msgpack

import capture_icons
import floor_store
import snapshot_bank

ROOT = Path(__file__).resolve().parent
PAGE = 'focus_view.html'
# The page and its pictures are local folders served under these names (WebView2 virtual hosts).
HOSTS = {'app': 'app.focus.example', 'models': 'models.focus.example', 'full': 'full.focus.example',
         'captures': 'captures.focus.example', 'capturesfull': 'capturesfull.focus.example',
         'scenes': 'scenes.focus.example', 'plates': 'plates.focus.example', 'realgear': 'realgear.focus.example'}
NAM_ENGINES = ('HD2_AmpNAMLite', 'HD2_AmpNAMPedal', 'HD2_AmpNAMLite16', 'HD2_AmpNAMLite14')
NAM_TINT = (0xB0, 0x70, 0xE0)          # nam_catalog.NAM_CATEGORY_COLOR: HX Edit shows NAM blocks in this colour
# The kinds of NAM capture, as the block picker's NAM categories file them by a capture's gear (tone_view.js
# captureGroup; the names are nam_catalog.NAM_CATEGORY_GROUPS). A gear in none of them is "NAM Other".
NAM_KINDS = (('NAM Amp', ('amp', 'preamp')), ('NAM Amp + cab', ('amp-cab', 'amp-pedal-cab')), ('NAM Cab', ('cab',)),
             ('NAM Pedal', ('pedal', 'pedal-amp')), ('NAM Other', ()))
NEUTRAL = (0x98, 0x98, 0x98)
# A block's own switches that the page shows another way (bypass is the stomp switch) or not at all.
HIDDEN = ('@enabled', '@stereo', '@bypassvolume', '@type', '@model', '@position', '@path')
LABEL_KEYS = {label: key for key, label in floor_store.CATEGORY_LABELS.items()}
# The 800 x 480 backgrounds are already framed for the Floor: the gear's base is at 300 of 480.
SMALL_SCENE = {'w': 800, 'h': 480, 'focus': [0.5, 0.625], 'zoom': 1.0, 'gain': 1.0}


def _clean(value):
    """The msgpack files end every string with a NUL."""
    if isinstance(value, dict):
        return {_clean(k): _clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value.rstrip('\0') if isinstance(value, str) else value


def _control(controls, display):
    """A display type's rules, following aliases (comp_attack -> time_ms)."""
    spec, seen = controls.get(display) or {}, set()
    while isinstance(spec, dict) and 'alias' in spec and spec['alias'] not in seen:
        seen.add(spec['alias'])
        spec = controls.get(spec['alias']) or {}
    if not isinstance(spec, dict):
        return {}
    return {key: spec[key] for key in ('format', 'formatUnits', 'dspToDisplayScale', 'minimumValue', 'maximumValue',
                                       'isDiscrete') if key in spec}


def parameters(model, order, controls):
    """A model's controls, in the order HX Edit lists them: [{id, name, min, max, default, display, kind, sync}].

    order: the catalog's "params" for the model (None: the definition's own order). An entry that is a list,
    [{TempoSyncN}, {SyncSelectN}, {parameter}], is a time or rate control that can follow the tempo: one control
    with a Sync switch. kind: "knob" (a range), "switch" (two positions) or "steps" (a few named positions)."""
    known = {str(p.get('symbolicID', '')): p for p in model.get('params') or [] if isinstance(p, dict)}

    def usable(key):
        p = known[key]
        return not (p.get('stereo-only') or key.startswith(('SyncSelect', 'TempoSync')) or key in HIDDEN)

    keys = []
    for entry in order or []:
        try:
            if isinstance(entry, list):
                sync, note = next(iter(entry[0])), next(iter(entry[1]))
                key, label = next(iter(entry[2].items()))
                keys.append((key, label, (sync, note)))
            else:
                key, label = next(iter(entry.items()))
                keys.append((key, label, None))
        except (AttributeError, IndexError, StopIteration, TypeError):
            continue
    keys = [k for k in keys if k[0] in known and k[0] not in HIDDEN]
    listed = {k[0] for k in keys}
    keys += [(key, None, None) for key in known if key not in listed and usable(key)]
    result = []
    for key, label, sync in keys:
        p = known[key]
        spec = _control(controls, p.get('displayType', ''))
        positions = spec.get('format') if spec.get('isDiscrete') and isinstance(spec.get('format'), list) else None
        kind = 'switch' if p.get('valueType') == 2 or (positions and len(positions) == 2) else 'steps' if positions else 'knob'
        item = {'id': key, 'name': label or p.get('name') or key, 'min': p.get('min'), 'max': p.get('max'),
                'default': p.get('default'), 'display': p.get('displayType', ''), 'kind': kind}
        if p.get('valueType') == 0:
            item['whole'] = True                         # whole numbers only (a slot, a number of semitones)
        if sync and sync[0] in known and sync[1] in known:
            item['sync'] = {'switch': sync[0], 'note': sync[1], 'min': known[sync[1]].get('min', 1)}
        result.append(item)
    return result


def _tint(text):
    try:
        value = int(str(text), 16)
    except ValueError:
        return list(NEUTRAL)
    return [(value >> 16) & 255, (value >> 8) & 255, value & 255]


def _png_size(path):
    with open(path, 'rb') as file:
        head = file.read(24)
    if head[:8] != b'\x89PNG\r\n\x1a\n':
        raise ValueError('not a PNG')
    return struct.unpack('>II', head[16:24])


def _folder(value):
    path = Path(value) if isinstance(value, str) and value else None
    return path if path and path.is_dir() else None


# Larger pictures found without any setting, when they are there: the art pack (release gear-art-*, three zips unzipped
# into the clone's art/ folder, which git ignores) and the checkout's own full-size folders. Named folders come first.
PACK = ROOT.parent / 'art'
LOCAL_ART = {'full': (ROOT / 'helix_model_icons' / 'full', PACK / 'helix-gear-art' / 'full'),
             # (and the capture pictures Art packs downloads: floor_send.CAPTURE_DIR)
             'capturesfull': (PACK / 'nam-gear-art' / 'full',
                              Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'HX Edit NAM' / 'art' / 'nam-gear-art' / 'full'),
             'plates': (ROOT / 'focus_backgrounds' / 'plates', PACK / 'focus-backgrounds' / 'sources')}


def art_folders(resources, settings=None):
    """The folders the page's pictures come from: {name: folder}. Always: the prepared copy's model pictures
    (256 px), the capture pictures (128 px) and the Floor's backgrounds (800 x 480). Larger ones when this PC has
    them (settings.json "focusArt": {"models", "captures", "scenes"}, the same as JSON in HX_EDIT_FOCUS_ART, else
    LOCAL_ART: the art pack unzipped into art/, or the checkout's own full-size renders). With "Real gear names" on, the
    real-gear pictures this PC has (settings.json "realGearArt", nam_catalog.real_gear_art) as "realgear"."""
    art = (settings or {}).get('focusArt') if isinstance((settings or {}).get('focusArt'), dict) else {}
    try:                                           # a test build names this PC's folders without touching settings.json
        named = json.loads(os.environ.get('HX_EDIT_FOCUS_ART') or '{}')
        art = {**art, **named} if isinstance(named, dict) else art
    except ValueError:
        pass
    look = (settings or {}).get('floorLook') if isinstance((settings or {}).get('floorLook'), dict) else {}
    # (floorLook.gearArt counts only when it is a full-size set, the same rule as the Floor's send (floor_send.capture_art):
    # an older setting may still name the 256 px flash-day set, which would show the old pictures before the re-keyed ones)
    from floor_send import full_captures
    gear_art = look.get('gearArt') if full_captures(look.get('gearArt')) else None
    # (the model pictures as the panes show them: the 3D set kept beside HX Edit's own (nam_catalog.patch_model_art),
    # whichever set HX Edit itself shows (Classic's "Chain pictures", Reveal B12); HX Edit's own folder without it)
    gear = Path(resources) / 'icons_models_3d'
    folders = {'app': ROOT, 'models': gear if gear.is_dir() else Path(resources) / 'icons_models', 'captures': ROOT / 'nam_capture_icons',
               'scenes': ROOT / 'focus_backgrounds' / 'backgrounds'}
    for name, choices in (('full', (art.get('models'),)),
                          ('capturesfull', (art.get('captures'), gear_art)),
                          ('plates', (art.get('scenes'),))):
        choices = (*choices, *(str(folder) for folder in LOCAL_ART.get(name, ())))
        found = next((folder for folder in map(_folder, choices) if folder), None)
        if found:
            folders[name] = found
    from nam_catalog import real_gear_art          # (only the settings given: a test or pane never reads this PC's)
    real = real_gear_art(settings if isinstance(settings, dict) else {})
    if real:
        folders['realgear'] = real
    return {name: folder for name, folder in folders.items() if Path(folder).is_dir()}


def _url(host, name):
    return f'https://{HOSTS[host]}/{quote(name)}'


def scenes(folders):
    """{scene: {name, pictures: [urls, best first], w, h, focus, zoom, gain}}: where the gear stands in each."""
    try:
        styles = json.loads((ROOT / 'focus_backgrounds' / 'styles.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        styles = {}
    result = {}
    for entry in floor_store.scenes():
        ident, style = entry['id'], styles.get(entry['id']) if isinstance(styles.get(entry['id']), dict) else {}
        scene = {'name': entry['name'], 'pictures': [_url('scenes', f'{ident}.png')], **SMALL_SCENE}
        plate = folders.get('plates') and folders['plates'] / str(style.get('plate') or f'{ident}.png')
        if plate and plate.is_file():
            try:
                width, height = _png_size(plate)
            except (OSError, ValueError, struct.error):
                width = height = 0
            if width and height:
                focus = style.get('focus') if isinstance(style.get('focus'), list) and len(style['focus']) == 2 else [0.5, 0.56]
                scene.update(pictures=[_url('plates', plate.name), *scene['pictures']], w=width, h=height, focus=focus,
                             zoom=float(style.get('zoom', 1.0)), gain=float(style.get('gain', 1.0)))
                scene['small'] = {**SMALL_SCENE, 'picture': _url('scenes', f'{ident}.png')}
        result[ident] = scene
    return result


def assignment(settings=None):
    """Category -> scene, as the Floor look page has it (floor_store: the Floor tool's defaults until changed)."""
    look = (settings or {}).get('floorLook') if isinstance((settings or {}).get('floorLook'), dict) else {}
    chosen = look.get('assign') if isinstance(look.get('assign'), dict) else {}
    category = dict(floor_store.DEFAULT_ASSIGN['category'])
    category.update({key: value for key, value in (chosen.get('category') or {}).items()
                     if isinstance(key, str) and isinstance(value, str)})
    default = chosen.get('default') if isinstance(chosen.get('default'), str) else floor_store.DEFAULT_ASSIGN['default']
    return {'default': default, 'category': category}


# ---- looks: one background per kind of block (the defaults), and what a preset changes ----------------------------
# settings.json "presetLooks": {"<setlist>:<preset>": {"name": the preset's name when its look was chosen,
#   "scene": one background for the whole preset (optional),
#   "blocks": {<model symbol> or "slot:<capture slot>": {"scene": ..., "picture": ...}}}}
# The most specific choice wins: the block's own in this preset, then the preset's, then the default for its kind.
# A block is known by its model (a NAM block by its capture slot), not by its place in the chain: the Floor can look
# that up, and it stays with the block when the chain is rearranged.
LOOKS_KEY = 'presetLooks'
PRESET_KEY = re.compile(r'(\d{1,2}):(\d{1,3})')
SCENE_ID = re.compile(r'[a-z0-9_]{1,40}')
SLOT_KEY = re.compile(r'slot:(\d{1,3})')
MODEL_KEY = re.compile(r'[A-Za-z0-9_]{1,64}')
PICTURE_ID = re.compile(r'(?:model|capture):[A-Za-z0-9_. -]{1,80}')


def _block_key(key):
    if not isinstance(key, str):
        return False
    slot = SLOT_KEY.fullmatch(key)
    return 1 <= int(slot[1]) <= 128 if slot else bool(MODEL_KEY.fullmatch(key))


def _choice(value):
    """A block's own look as it is kept: {"scene"?, "picture"?}, each only if well formed."""
    value = value if isinstance(value, dict) else {}
    kept = {}
    if isinstance(value.get('scene'), str) and SCENE_ID.fullmatch(value['scene']):
        kept['scene'] = value['scene']
    if isinstance(value.get('picture'), str) and PICTURE_ID.fullmatch(value['picture']):
        kept['picture'] = value['picture']
    return kept


def preset_looks(settings=None):
    """The looks chosen for presets, as settings.json keeps them; anything malformed is left out."""
    stored = (settings or {}).get(LOOKS_KEY)
    looks = {}
    for key, value in stored.items() if isinstance(stored, dict) else ():
        where = PRESET_KEY.fullmatch(key) if isinstance(key, str) else None
        if not where or int(where[1]) > 31 or int(where[2]) > 127 or not isinstance(value, dict):
            continue
        blocks = value.get('blocks') if isinstance(value.get('blocks'), dict) else {}
        entry = {'name': str(value.get('name') or '')[:32],
                 'blocks': {block: _choice(choice) for block, choice in blocks.items() if _block_key(block) and _choice(choice)}}
        if isinstance(value.get('scene'), str) and SCENE_ID.fullmatch(value['scene']):
            entry['scene'] = value['scene']
        if 'scene' in entry or entry['blocks']:
            looks[f'{int(where[1])}:{int(where[2])}'] = entry
    return looks


def _kind_scene(assign, kind, scenes):
    """The default background of a kind of block, as the page works it out: the kind's, else "everything else"."""
    chosen = assign['category'].get(kind)
    return chosen if chosen in scenes else assign['default'] if assign['default'] in scenes else None


def tidy_looks(looks, assign, scenes, models):
    """The looks without what says nothing: a block's own background that is the one it would have anyway (the
    preset's, else the default for its kind) is not a choice of its own, so it is not kept, and it does not hold the
    block back when that default is changed later. A NAM block (kept by its capture slot) is an amp to the Floor."""
    for key in list(looks):
        entry = looks[key]
        whole = entry.get('scene') if entry.get('scene') in scenes else None
        for block in list(entry['blocks']):
            own = entry['blocks'][block]
            kind = 'amp' if SLOT_KEY.fullmatch(block) else str((models.get(block) or {}).get('key') or '')
            if 'scene' in own and own['scene'] == (whole or _kind_scene(assign, kind, scenes)):
                del own['scene']
            if not own:
                del entry['blocks'][block]
        if 'scene' not in entry and not entry['blocks']:
            del looks[key]
    return looks


FLOOR_ASKS = ('refresh', 'send', 'apply', 'check', 'use', 'artGet', 'artStop')
ART_VARIANTS = ('named', 'plain', 'captures')   # floor_send.ART_FILES (the real-gear pack with brand names, or plain), or the full-size capture pictures
GEAR_CHOICES = ('helix-3d', 'real-3d', 'real-named', 'real-plain')     # nam_catalog.GEAR_CHOICES: Show gear as


def checked_floor_ask(value):
    """Floor look's Art packs tab or its chip asking (floor_packs.js, in either pane: {do, variant?, choice?}), as (do,
    argument) or None: "refresh" (its state again), "send" (Update your Floor, asked on the page first: HX Edit closes),
    "apply" (Apply now), "check" (Check the Floor again: HX Edit closes for a moment), "use" with a Show gear as choice,
    "artGet" with the variant ("named", "plain" or "captures"), "artStop"."""
    if not isinstance(value, dict) or value.get('do') not in FLOOR_ASKS:
        return None
    if value['do'] == 'artGet':
        return ('artGet', value['variant']) if value.get('variant') in ART_VARIANTS else None
    if value['do'] == 'use':
        return ('use', value['choice']) if value.get('choice') in GEAR_CHOICES else None
    return value['do'], None


def floor_view(state):
    """Art packs' state for the page (floor_send.FloorActions.state, with what it last said): only what JSON carries;
    {} for anything else."""
    try:
        found = json.loads(json.dumps(state if isinstance(state, dict) else {}, default=str))
    except (TypeError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def look_view(settings=None):
    """What the page's Change look panel works with: the defaults in force, the Floor tool's own defaults (for the
    "Default" marks and for putting them back), the kinds of block, and every preset's look."""
    return {'assign': assignment(settings),
            'factory': {'default': floor_store.DEFAULT_ASSIGN['default'], 'category': dict(floor_store.DEFAULT_ASSIGN['category'])},
            'categories': [[key, label] for key, label in floor_store.CATEGORY_LABELS.items()],
            'presets': preset_looks(settings)}


def look_change(settings, change, preset, scenes, pictures, models):
    """One change asked for in the Change look panel, as the settings.json keys to save ({} when it is refused).

    preset: the loaded preset {setlist, number, name} (HX Edit's own header), which a preset's or a block's change
    must name. scenes / pictures / models: what this editor has (the catalog's), so nothing unknown is kept.
      {"scope": "block", "preset": {setlist, number}, "key": model or "slot:n", "scene": id | None}   (or "picture")
      {"scope": "preset", "preset": {...}, "scene": id | None}     one background for the whole preset, or none
      {"scope": "preset", "preset": {...}, "clear": True}          back on the defaults
      {"scope": "preset", "preset": {...}, "adopt": True}          a look kept under another name here is this preset's
      {"scope": "default", "category": kind or "default", "scene": id}
      {"scope": "default", "reset": True}"""
    settings = settings if isinstance(settings, dict) else {}
    if not isinstance(change, dict):
        return {}
    scope = change.get('scope')

    def scene(value):
        return value if isinstance(value, str) and SCENE_ID.fullmatch(value) and value in scenes else None

    # What showed as a default before this change follows the default (tidy_looks), before and after it.
    before = preset_looks(settings)
    looks = tidy_looks(preset_looks(settings), assignment(settings), scenes, models)

    def kept(extra=None):
        changed = dict(extra or {})
        after = tidy_looks(looks, assignment({**settings, **changed}), scenes, models)
        if after != before:
            changed[LOOKS_KEY] = after
        return changed

    if scope == 'default':
        look = dict(settings.get('floorLook')) if isinstance(settings.get('floorLook'), dict) else {}
        if change.get('reset') is True:
            look.pop('assign', None)
            return kept({'floorLook': look})
        chosen, kind = scene(change.get('scene')), change.get('category')
        if not chosen or (kind != 'default' and kind not in floor_store.CATEGORY_LABELS):
            return {}
        now = assignment(settings)
        if kind == 'default':
            now['default'] = chosen
        else:
            now['category'][kind] = chosen
        look['assign'] = floor_store.assignment(now, list(scenes))
        return kept({'floorLook': look})

    if scope not in ('block', 'preset') or not isinstance(preset, dict) or not isinstance(change.get('preset'), dict):
        return {}
    setlist, number = preset.get('setlist'), preset.get('number')
    if type(setlist) is not int or type(number) is not int or not 0 <= setlist <= 31 or not 0 <= number <= 127:
        return {}
    if change['preset'].get('setlist') != setlist or change['preset'].get('number') != number:
        return {}                                      # asked for a preset that is no longer the loaded one
    name = str(preset.get('name') or '')[:32]
    key = f'{setlist}:{number}'
    saved = looks.get(key)
    if scope == 'preset' and change.get('adopt') is True:
        if not saved or saved['name'] == name:
            return {}
        saved['name'] = name
        return kept()
    if scope == 'preset' and change.get('clear') is True:
        if key not in looks:
            return {}
        del looks[key]
        return kept()
    # A look kept under another name was another preset's (this number has been written over or the presets moved).
    entry = saved if saved and saved['name'] == name else {'name': name, 'blocks': {}}
    if scope == 'preset':
        if 'scene' not in change or (change['scene'] is not None and not scene(change['scene'])):
            return {}
        if change['scene'] is None:
            entry.pop('scene', None)
        else:
            entry['scene'] = change['scene']
    else:
        block = change.get('key')
        slot = SLOT_KEY.fullmatch(block) if isinstance(block, str) else None
        if not _block_key(block) or (not slot and block not in models):
            return {}
        own = dict(entry['blocks'].get(block) or {})
        touched = False
        if 'scene' in change:
            if change['scene'] is not None and not scene(change['scene']):
                return {}
            touched = True
            own.pop('scene', None) if change['scene'] is None else own.update(scene=change['scene'])
        if 'picture' in change:
            if change['picture'] is not None and change['picture'] not in pictures:
                return {}
            touched = True
            own.pop('picture', None) if change['picture'] is None else own.update(picture=change['picture'])
        if not touched:
            return {}
        if own:
            entry['blocks'][block] = own
        else:
            entry['blocks'].pop(block, None)
    if 'scene' in entry or entry['blocks']:
        looks[key] = entry
    else:
        looks.pop(key, None)
    return kept()


def catalog(resources, settings=None):
    """Everything the page needs to draw any block of this copy of HX Edit.

    {"models": {symbol: {name, category, key, tint, pictures, picture, scene, params}}, "controls": {display type: rules},
     "scenes": {...}, "captures": {"pictures": [url templates with {icon}]}, "nam": [NAM engine symbols],
     "pictures": {picture id: {name, group, urls}}: every picture a block can be given in place of its own (the models'
     renders as "model:<HX Edit's picture file>", the capture pictures as "capture:<id>"),
     "nam_kinds": [{name, gears}]: the kinds of NAM capture, in the block picker's order (the last takes the rest)}"""
    resources = Path(resources)
    definitions = _clean(msgpack.unpackb((resources / 'HelixModelDefs.bin').read_bytes()))
    tree = _clean(msgpack.unpackb((resources / 'HX_ModelCatalog.bin').read_bytes()))
    controls = json.loads((resources / 'HelixControls.json').read_text(encoding='utf-8', errors='replace'))
    folders = art_folders(resources, settings)
    from nam_catalog import real_gear_picture
    try:
        renders = json.loads((ROOT / 'helix_model_icons' / 'icons.json').read_text(encoding='utf-8')).get('icons') or {}
    except (OSError, ValueError):
        renders = {}
    assigned = assignment(settings)
    known_scenes = scenes(folders)

    def scene_for(key):
        scene = assigned['category'].get(key, assigned['default'])
        return scene if scene in known_scenes else assigned['default'] if assigned['default'] in known_scenes else None

    # A model's entry in the catalog: the first category that lists it (the NAM categories list the NAM block again).
    listed = {}
    for category in tree.get('categories') or []:
        name = str(category.get('name') or '')
        if name in ('Favorites', 'Connected Devices') or name.startswith('NAM '):
            continue
        for folder in [category, *(category.get('subcategories') or [])]:
            for entry in folder.get('models') or []:
                if isinstance(entry, dict) and entry.get('id'):
                    listed.setdefault(entry['id'], (category, entry))
    models, used, gallery = {}, set(), {}
    for model in definitions:
        if not isinstance(model, dict) or not model.get('symbolicID'):
            continue
        symbol = model['symbolicID']
        category, entry = listed.get(symbol, ({}, {}))
        label = str(category.get('name') or '')
        key = LABEL_KEYS.get(label, '')
        nam = symbol in NAM_ENGINES
        if nam:
            label, key = 'NAM', 'amp'                     # the Floor files it under Amp: the same scene
        image = str(entry.get('image') or '')
        pictures = []
        render = renders.get(image) if isinstance(renders.get(image), dict) else None
        real = render and real_gear_picture(folders.get('realgear'), render.get('render'))
        if real:
            pictures.append(_url('realgear', real.name))  # Real gear names: the real gear's picture first
        if render and 'full' in folders and (folders['full'] / Path(str(render.get('full'))).name).is_file():
            pictures.append(_url('full', Path(str(render['full'])).name))
        if image and not image.startswith('icon-') and (folders['models'] / image).is_file():
            pictures.append(_url('models', image))        # (the stock input/output pictures are strips of glyphs)
        params = parameters(model, entry.get('params'), controls)
        used.update(p['display'] for p in params)
        title = str(entry.get('name') or model.get('name') or symbol).strip()
        own = f'model:{image}' if pictures and PICTURE_ID.fullmatch(f'model:{image}') else None
        if own and not nam:
            gallery.setdefault(own, {'name': title, 'group': label, 'urls': pictures})
        models[symbol] = {'name': title, 'category': label, 'key': key,
                          'tint': list(NAM_TINT) if nam else _tint(category.get('color')) if category else list(NEUTRAL),
                          'pictures': pictures, 'picture': own, 'scene': scene_for(key), 'params': params,
                          # what HX Edit can bypass has an "@enabled" switch of its own (an input or an output has none)
                          'bypass': any(isinstance(p, dict) and p.get('symbolicID') == '@enabled' for p in model.get('params') or [])}
    used.add('sync_note')
    # The models a block can be changed to, as HX Edit's own picker groups them. A stereo folder lists the mono
    # models again (a block keeps being mono or stereo), so only folders with models of their own are kept; "All"
    # repeats the folders beside it. Inputs, outputs, splits and merges are not models of a block.
    lists = []
    for category in tree.get('categories') or []:
        name = str(category.get('name') or '')
        if name in ('None', 'Favorites', 'Connected Devices', 'Input', 'Output', 'Split', 'Merge') or name.startswith('NAM '):
            continue
        shelves, seen = [], set()
        for folder in category.get('subcategories') or [category]:
            if str(folder.get('name') or '') == 'All' and len(category.get('subcategories') or []) > 1:
                continue
            symbols = [entry['id'] for entry in folder.get('models') or []
                       if isinstance(entry, dict) and entry.get('id') in models and entry.get('name')
                       and entry['id'] not in NAM_ENGINES and entry['id'] not in seen]
            seen.update(symbols)                           # (a model listed again under Stereo is the same model)
            if symbols:
                shelves.append({'name': str(folder.get('name') or '') if folder is not category else '', 'models': symbols})
        if shelves:
            lists.append({'name': name, 'tint': _tint(category.get('color')), 'folders': shelves})
    capture_pictures = [_url(host, '{icon}.png').replace('%7Bicon%7D', '{icon}')
                        for host in ('capturesfull', 'captures') if host in folders]
    try:
        icons = capture_icons.known_icons()
    except (OSError, ValueError, KeyError):
        icons = ()
    for icon in icons if capture_pictures else ():
        gallery[f'capture:{icon}'] = {'name': icon.replace('_', ' ').capitalize(), 'group': 'NAM',
                                      'urls': [url.replace('{icon}', quote(icon)) for url in capture_pictures]}
    return {'models': models, 'controls': {display: _control(controls, display) for display in sorted(used) if display},
            'scenes': known_scenes, 'captures': {'pictures': capture_pictures}, 'nam': list(NAM_ENGINES), 'lists': lists,
            'pictures': gallery, 'nam_kinds': [{'name': name, 'gears': list(gears)} for name, gears in NAM_KINDS]}


def model_loads(resources):
    """{model: DSP load} as HX Edit counts it (HelixModelDefs.bin), for checking a DSP's room before a model is changed."""
    try:
        definitions = _clean(msgpack.unpackb((Path(resources) / 'HelixModelDefs.bin').read_bytes()))
    except (OSError, ValueError, msgpack.exceptions.ExtraData):
        return {}
    return {model['symbolicID']: float(model['load']) for model in definitions
            if isinstance(model, dict) and model.get('symbolicID') and isinstance(model.get('load'), (int, float))}


def frida_options(models):
    """What focus_view.js needs: the value names to read for each model, and the NAM engines."""
    names = {}
    for symbol, model in models.items():
        keys = []
        for p in model['params']:
            keys.append(p['id'])
            if p.get('sync'):
                keys += [p['sync']['switch'], p['sync']['note']]
        names[symbol] = keys
    return {'focusParameters': names, 'focusNamEngines': list(NAM_ENGINES)}


def write_notify(settings=None):
    """Whether HX Edit's own sliders are shown a value set in the pane (a second write for its views only; on
    unless settings.json has "focusWriteNotify": false, which leaves exactly a stock slider's write)."""
    return (settings or {}).get('focusWriteNotify') is not False


def prepare_focus():
    """FocusView.exe, built beside the TONE3000 pane with the same WebView2 SDK (compiled once per source)."""
    from tone_browser import SDK_ASSETS, SDK_VERSION, place_sdk
    source = ROOT / 'focus_view.cs'
    build = ROOT / 'build' / f'tone-browser-{SDK_VERSION}'
    exe = build / 'FocusView.exe'
    if exe.is_file() and (not source.is_file() or exe.stat().st_mtime_ns >= source.stat().st_mtime_ns):
        return exe
    place_sdk(build)                      # (shared with the TONE3000 window: only what is missing or differs)
    compiler = Path(os.environ.get('WINDIR', r'C:\Windows')) / 'Microsoft.NET' / 'Framework' / 'v4.0.30319' / 'csc.exe'
    references = ['System.Windows.Forms.dll', 'System.Drawing.dll', 'System.Web.Extensions.dll',
                  *(str(build / Path(name).name) for name in SDK_ASSETS[:2])]
    temporary = build / 'FocusView-new.exe'
    result = subprocess.run(
        [str(compiler), '/nologo', '/target:winexe', '/platform:x86', '/codepage:65001', f'/out:{temporary}',
         *(f'/reference:{assembly}' for assembly in references), str(source)],
        capture_output=True, text=True, errors='replace', timeout=45, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode:
        raise OSError(f'Could not build the Focus Mode pane.\n\n{result.stdout.strip()}')
    temporary.replace(exe)
    return exe


def pane_command(exe, parent, profile, folders, page=PAGE):
    """FocusView.exe <parent window> <profile folder> <page url> <host=folder>… (the Workbench: page workbench.html)"""
    return [str(exe), str(int(parent)), str(profile), _url('app', page),
            *(f'{HOSTS[name]}={folder}' for name, folder in folders.items())]


class FocusView:
    """The pane's process and what it shows. Lines to the pane: "P <json>" goes to the page as it is,
    "C <json>" is for the pane itself (its place, shown or hidden). Lines from it: {type: ready | action | error}.

    on_action(name, value): what the page asks for ("exit": back to the normal editor).

    The Workbench (workbench.WorkbenchView) is the same pane with another page: PAGE_NAME and PROFILE say which."""
    PAGE_NAME = PAGE
    PROFILE = 'Focus WebView'

    def __init__(self, resources, *, settings=None, on_action=None, trace=None, process_factory=subprocess.Popen, exe=None):
        self.resources = Path(resources)
        self.settings = settings if isinstance(settings, dict) else {}
        self.on_action = on_action
        self.trace = trace or (lambda value: None)
        self.process_factory = process_factory
        self.exe = exe
        self.process = None
        self.on = False
        self.bank_panel, self.bank_read = snapshot_bank.Panel(), None
        self.on_ready = None          # called once when the page next reports ready (the launcher's switch, S3)
        self.on_shown = None          # called once when the pane's window is first shown over HX Edit (the start-up cover, J4)
        self.window = None
        self.bounds = None
        self.raised = True            # the pane above HX Edit's other child windows (set_raise)
        self.state = None
        self.page_ready = False
        self.failed = None
        self.queue = Queue()
        self.closed = Event()
        self._catalog = None
        self._pictures = {}
        self.dsp = None
        self.look = look_view(self.settings)             # the defaults and every preset's look (show_look after a change)
        self.floor = None                                # floor_view: Floor look's Art packs (show_floor)
        self.worker = Thread(target=self._run, daemon=True)
        self.worker.start()

    def catalog(self):
        if self._catalog is None:
            self._catalog = catalog(self.resources, self.settings)
        return self._catalog

    def frida_options(self):
        return {**frida_options(self.catalog()['models']), 'focusWriteNotify': write_notify(self.settings),
                'focusLoads': model_loads(self.resources)}

    def receive(self, value):
        """A message from focus_view.js. True when it was one of this pane's."""
        kind = value.get('type')
        if kind == 'focusBounds':
            self.queue.put(('bounds', (value.get('window'), value.get('bounds'))))
        elif kind == 'focusState':
            self.queue.put(('state', value.get('state')))
        elif kind == 'dspLoad':                          # the DSP meter's figures (dsp_meter.js), for the pane's own meters
            self.queue.put(('dsp', list(value.get('dsp') or [None, None])[:2]))
        elif kind == 'focusPreset':                      # focus_view.js is ready for the preset the page chose
            self.queue.put(('load', value.get('number')))
        elif kind == 'dspNotice':                        # a refusal the DSP meter would show: it is hidden under the pane
            if not self.on:
                return False
            self.notice(value.get('text'))
        else:
            return False
        return True

    def show_floor(self, state):
        """Floor look's Art packs and its one line (floor_send.FloorActions.state) for the page (floor_packs.js)."""
        self.queue.put(('floor', floor_view(state)))

    def show_look(self, settings=None):
        """The looks as settings.json has them now, to the page (after a change here or on the Floor look page)."""
        self.queue.put(('look', look_view(settings)))

    def changed_look(self, value, settings=None):
        """The page's Change look request as the settings.json keys to save ({}: refused): look_change, for the preset
        HX Edit has loaded and with only the scenes, pictures and models this editor has."""
        state = self.state if isinstance(self.state, dict) else {}
        found = self.catalog()
        return look_change(settings, value, state.get('preset'), found['scenes'], found['pictures'], found['models'])

    def notice(self, text):
        """A line for the page to show for a moment (something asked for in the pane did not happen)."""
        if isinstance(text, str) and text.strip():
            self.queue.put(('notice', text.strip()[:200]))

    def set_on(self, on):
        self.queue.put(('on', bool(on)))

    def set_raise(self, on):
        """Whether the pane keeps itself above HX Edit's other child windows (False while a tool's window is placed over
        the Workbench's lower panel)."""
        self.queue.put(('raise', bool(on)))

    def _read_bank(self, value):
        """The snapshot bank's reading in a state, kept for the page's requests and replaced by what the page draws."""
        raw = value.get('bank') if isinstance(value, dict) else None
        self.bank_read = (raw, value.get('preset')) if raw else None
        if raw:
            self.state = {**self.state, 'bank': self.bank_panel.view(raw, value.get('preset'))}

    def checked_bank(self, value):
        """The Workbench's snapshot bank (snapshot_bank.Panel): a change to the bank on this PC is made here; returns
        the command for focus_view.js, if one is needed."""
        raw, preset = self.bank_read or (None, None)
        try:
            command = self.bank_panel.ask(raw, preset, value)
        except (OSError, ValueError) as error:
            self.trace({'type': 'focusView', 'event': 'bank-failed', 'error': str(error)})
            self.notice(f'The snapshot bank was not changed. {error}')
            return None
        if not (isinstance(value, dict) and value.get('do') == 'show'):
            self.queue.put(('bank', None))
        return command

    def with_pictures(self, state):
        """The state with a picture for every capture: its own when it has one of the pack's, else the one the library
        picks from its name and gear (capture_icons.pick), as the NAM tab and the chain do."""
        captures = state.get('captures') if isinstance(state, dict) else None
        if not isinstance(captures, list):
            return state
        known = set(capture_icons.known_icons())
        for capture in captures:
            if not isinstance(capture, dict) or capture.get('icon') in known:
                continue
            key = (str(capture.get('name') or ''), str(capture.get('gear') or ''))
            if key not in self._pictures:
                try:
                    self._pictures[key] = capture_icons.pick(key[0], key[1] or None)
                except (OSError, ValueError, KeyError, IndexError):
                    self._pictures[key] = ''
            capture['icon'] = self._pictures[key]
        return state

    def _block(self, value):
        state = self.state if isinstance(self.state, dict) else {}
        if not isinstance(value, dict):
            return None
        return next((b for b in state.get('blocks') or [] if isinstance(b, dict) and b.get('dsp') == value.get('dsp')
                     and b.get('id') == value.get('id')), None)

    def checked_snapshot(self, value):
        """The page's request to recall a snapshot, as the command for focus_view.js, or None: one of the preset's
        snapshots, by its place (0 = snapshot 1)."""
        state = self.state if isinstance(self.state, dict) else {}
        count = len(state.get('snapshots') or [])
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < min(count, 8):
            return None
        return {'action': 'snapshot', 'index': value}

    NAME = re.compile(r'[\x20-\x7e]{1,10}')

    def checked_rename(self, value):
        """The Workbench's name box, as the command for focus_view.js, or None. Only a snapshot of the loaded preset,
        renamed in the edit buffer ({what: 'snapshot', index, name}: the Floor's 10 printable characters, not the name
        it has now). A preset's own name ({what: 'preset', ...}): HX Edit renames a preset only on the Floor's stored
        copy (its Librarian, "rename preset"), never in the edit buffer, so the page keeps it pending and asks for it
        right after HX Edit's own Save (_checked_preset_rename)."""
        state = self.state if isinstance(self.state, dict) else {}
        names = state.get('snapshots') or []
        if isinstance(value, dict) and value.get('what') == 'preset':
            return self._checked_preset_rename(state, value)
        if not isinstance(value, dict) or value.get('what') != 'snapshot':
            return None
        index, name = value.get('index'), value.get('name')
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < min(len(names), 8):
            return None
        if not isinstance(name, str) or not self.NAME.fullmatch(name) or name != name.rstrip() or name == names[index]:
            return None
        return {'action': 'rename', 'what': 'snapshot', 'index': index, 'name': name}

    PRESET_NAME = re.compile(r'[\x20-\x7e]{1,16}')

    def _checked_preset_rename(self, state, value):
        # The Workbench's pending preset name (Nick, 2026-11-24: "rename at the next Save"), asked right after HX Edit's
        # own Save: {what: 'preset', setlist, number, name}. Only the loaded preset (the one just saved), only a name the
        # Floor keeps (16 printable characters, no space at its end) that differs from its name now, and only when the
        # script says it can (state "presetRenameReady": its guards held, HX Edit's Librarian model is there).
        preset = state.get('preset') if isinstance(state.get('preset'), dict) else {}
        setlist, number, name = value.get('setlist'), value.get('number'), value.get('name')
        if state.get('presetRenameReady') is not True:
            return None
        if any(isinstance(n, bool) or not isinstance(n, int) for n in (setlist, number)):
            return None
        if (setlist, number) != (preset.get('setlist'), preset.get('number')) or not 0 <= setlist <= 7 or not 0 <= number <= 127:
            return None
        if not isinstance(name, str) or not self.PRESET_NAME.fullmatch(name) or name != name.rstrip() or name == preset.get('name'):
            return None
        return {'action': 'presetRename', 'setlist': setlist, 'number': number, 'name': name}

    def checked_preset(self, value):
        """The page's request for another preset of the loaded setlist, as the command for focus_view.js, or None:
        'previous' or 'next' of the loaded one (around the ends, as the Floor's own footswitches), or a preset's
        number from the list the page was given."""
        state = self.state if isinstance(self.state, dict) else {}
        preset = state.get('preset') if isinstance(state.get('preset'), dict) else {}
        now = preset.get('number')
        if isinstance(now, bool) or not isinstance(now, int) or not 0 <= now <= 127:
            return None
        if value == 'previous':
            number = (now - 1) % 128
        elif value == 'next':
            number = (now + 1) % 128
        elif isinstance(value, int) and not isinstance(value, bool) and (isinstance(state.get('presets'), list) or state.get('looking')):
            # (while the Workbench looks at another setlist, HX Edit's list shows that one and the loaded setlist's
            # names are not read: a number of the loaded setlist is then one of the Floor's 128)
            number = value
            count = len(state['presets']) if isinstance(state.get('presets'), list) else 128
            if not 0 <= number < count or number > 127 or number == now:
                return None
        elif isinstance(value, dict):
            # The Workbench's setlists (Batch 3): {setlist, number}. Of the loaded setlist: as a number. Of another:
            # only the one HX Edit's list shows now, the Workbench having looked at it (state "looking", read): loaded as
            # a double-click in that list loads it (setlists.js), never by guessing at what the Floor has.
            setlist, number = value.get('setlist'), value.get('number')
            if any(isinstance(n, bool) or not isinstance(n, int) for n in (setlist, number)) or not 0 <= number <= 127:
                return None
            if setlist == preset.get('setlist'):
                return self.checked_preset(number)
            looking = state.get('looking') if isinstance(state.get('looking'), dict) else {}
            names = looking.get('names') if looking.get('state') == 'ok' and looking.get('setlist') == setlist else None
            if not 0 <= setlist <= 7 or not isinstance(names, list) or number >= len(names):
                return None
            return {'action': 'presetIn', 'setlist': setlist, 'number': number}
        else:
            return None
        return {'action': 'preset', 'number': number}

    def checked_look(self, value):
        """The Workbench's look at another setlist ({setlist}), as the command for focus_view.js, or None: one of the
        setlists HX Edit's chooser lists (state "setlists"). Looking loads nothing: HX Edit's list is asked for that
        setlist's names (the Librarian's "get preset names"), as its own chooser does."""
        state = self.state if isinstance(self.state, dict) else {}
        lists = state.get('setlists') if isinstance(state.get('setlists'), dict) else {}
        names = lists.get('names') if isinstance(lists.get('names'), list) else []
        setlist = value.get('setlist') if isinstance(value, dict) else None
        if isinstance(setlist, bool) or not isinstance(setlist, int) or not 0 <= setlist < min(len(names), 8):
            return None
        return {'action': 'look', 'setlist': setlist}

    def checked_model(self, value):
        """The page's request to change a block's model, as the command for focus_view.js, or None: only a block
        of the chain (not an input, an output, the split or the join), and only a model HX Edit's picker offers."""
        block = self._block(value)
        symbol = value.get('symbol') if isinstance(value, dict) else None
        if not block or not str(block.get('id', '')).startswith('block') or not isinstance(symbol, str):
            return None
        offered = {s for group in self.catalog()['lists'] for folder in group['folders'] for s in folder['models']}
        if symbol not in offered or symbol == block.get('model'):
            return None
        return {'action': 'model', 'dsp': block['dsp'], 'id': block['id'], 'symbol': symbol}

    def checked_capture(self, value):
        """The page's request to put a capture on a block, or None: a capture that is on the Floor (by its slot), on a
        block of the chain. A NAM block changes capture; another block becomes a NAM block with that capture."""
        block = self._block(value)
        slot = value.get('slot') if isinstance(value, dict) else None
        state = self.state if isinstance(self.state, dict) else {}
        on_floor = {c.get('slot') for c in state.get('captures') or [] if isinstance(c, dict)}
        if (not block or not str(block.get('id', '')).startswith('block') or isinstance(slot, bool) or not isinstance(slot, int)
                or not 1 <= slot <= 127 or slot not in on_floor):
            return None
        return {'action': 'capture', 'dsp': block['dsp'], 'id': block['id'], 'slot': slot}

    def _empty(self, dsp, lane, place):
        """Whether a place of a path's lane is empty in the state the page was shown."""
        state = self.state if isinstance(self.state, dict) else {}
        return not any(isinstance(b, dict) and b.get('dsp') == dsp and str(b.get('id', '')).startswith('block')
                       and b.get('position') == place and b.get('path') == lane for b in state.get('blocks') or [])

    @staticmethod
    def _cell(value):
        """(dsp, lane, place) of a request, or None: a path, its lane A or B, one of its eight places."""
        if not isinstance(value, dict):
            return None
        found = tuple(value.get(key) for key in ('dsp', 'lane', 'place'))
        if any(isinstance(x, bool) or not isinstance(x, int) for x in found):
            return None
        dsp, lane, place = found
        return found if dsp in (0, 1) and lane in (0, 1) and 0 <= place <= 7 else None

    def checked_add(self, value):
        """The Workbench's request to add a block on an empty place, as the command for focus_view.js, or None: a model
        HX Edit's picker offers, or a capture that is on the Floor (a NAM block with that capture)."""
        where = self._cell(value)
        if not where or not self._empty(*where):
            return None
        command = {'action': 'add', 'dsp': where[0], 'lane': where[1], 'place': where[2]}
        symbol, slot = value.get('symbol'), value.get('slot')
        if isinstance(symbol, str) and slot is None:
            offered = {s for group in self.catalog()['lists'] for folder in group['folders'] for s in folder['models']}
            return {**command, 'symbol': symbol} if symbol in offered else None
        state = self.state if isinstance(self.state, dict) else {}
        on_floor = {c.get('slot') for c in state.get('captures') or [] if isinstance(c, dict)}
        whole = not isinstance(slot, bool) and isinstance(slot, int) and 1 <= slot <= 127
        if symbol is None and whole and slot in on_floor:
            return {**command, 'slot': slot}
        # an IR block with one of the Floor's plain IRs (the IRs drawer)
        if symbol == self.IR_BLOCK and whole and slot in self._plain_irs():
            return {**command, 'symbol': symbol, 'slot': slot}
        return None

    # The IR block the IRs drawer adds (HX Edit's IR 1024, the one its IR list's drag puts in the chain), and the IR
    # models whose IR a drawer's IR may replace.
    IR_BLOCK = 'HD2_ImpulseResponse1024'
    IR_MODEL = re.compile(r'HD2_ImpulseResponse\d{3,4}[A-Za-z]*')

    def _plain_irs(self):
        state = self.state if isinstance(self.state, dict) else {}
        return {i.get('slot') for i in state.get('irs') or [] if isinstance(i, dict)}

    def checked_ir(self, value):
        """The IRs drawer's request to put another of the Floor's plain IRs on an IR block, as the command for
        focus_view.js, or None: only an IR block of the chain, and only an IR the drawer was shown."""
        block = self._block(value)
        slot = value.get('slot') if isinstance(value, dict) else None
        if (not block or not str(block.get('id', '')).startswith('block') or not self.IR_MODEL.fullmatch(str(block.get('model', '')))
                or isinstance(slot, bool) or not isinstance(slot, int) or slot not in self._plain_irs() or slot == block.get('slot')):
            return None
        return {'action': 'ir', 'dsp': block['dsp'], 'id': block['id'], 'slot': slot}

    def checked_remove(self, value):
        """The Workbench's request to remove a block, or None: only a block of the chain the page was shown."""
        block = self._block(value)
        if not block or not str(block.get('id', '')).startswith('block'):
            return None
        return {'action': 'remove', 'dsp': block['dsp'], 'id': block['id']}

    def checked_move(self, value):
        """The Workbench's request to move a block to an empty place (lane A or B) of its own path, or of the other
        path ("to": that path's DSP), or None."""
        block = self._block(value)
        if not block or not str(block.get('id', '')).startswith('block'):
            return None
        to = value.get('to', block['dsp'])
        where = self._cell({**value, 'dsp': to}) if isinstance(to, int) and not isinstance(to, bool) else None
        if not where or not self._empty(*where) or (where[0] == block['dsp'] and (where[1], where[2]) == (block.get('path'), block.get('position'))):
            return None
        command = {'action': 'move', 'dsp': block['dsp'], 'id': block['id'], 'lane': where[1], 'place': where[2]}
        return {**command, 'to': to} if to != block['dsp'] else command

    def checked_split(self, value):
        """The Workbench's request to move the split or the mixer of a path with a lane B to another gap of lane A
        (0 = before place 1, 8 = after place 8), or None. Lane B's blocks stay between them: the split no later than
        the first of them, the mixer no earlier than after the last, and the split before the mixer."""
        node = self._block(value)
        place = value.get('place') if isinstance(value, dict) else None
        if (not node or node.get('id') not in ('split', 'join') or isinstance(place, bool) or not isinstance(place, int)
                or not 0 <= place <= 8 or place == node.get('position')):
            return None
        state = self.state if isinstance(self.state, dict) else {}
        dsp = node['dsp']
        lane_b = [b.get('position') for b in state.get('blocks') or [] if isinstance(b, dict) and b.get('dsp') == dsp
                  and str(b.get('id', '')).startswith('block') and b.get('path') == 1 and isinstance(b.get('position'), int)]
        topology = (state.get('topology') or [None, None])[dsp] if isinstance(state.get('topology'), list) else None
        if not lane_b and not (isinstance(topology, str) and 'B' in topology):
            return None                                                          # one lane: no split or mixer shown
        other = self._block({'dsp': dsp, 'id': 'join' if node['id'] == 'split' else 'split'})
        other_at = other.get('position') if other and isinstance(other.get('position'), int) else None
        if node['id'] == 'split':
            if (lane_b and place > min(lane_b)) or (other_at is not None and place >= other_at):
                return None
        elif (lane_b and place < max(lane_b) + 1) or (other_at is not None and place <= other_at):
            return None
        return {'action': 'moveSplit', 'dsp': dsp, 'id': node['id'], 'place': place}

    # The controllers the Bypass and controllers tab offers: HX Edit's own numbers, checked against its tab
    # (2026-11-22/23): 0 None (the assignment taken away), 1-3 EXP Pedal 1-3, 4 Variax Volume, 5 Variax Tone,
    # Footswitch n = n + 5 (HX Edit offers no Footswitch 6, 11, and nothing at 17), 18 MIDI CC, 19 Snapshots.
    CONTROLLERS = (0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 12, 13, 14, 15, 16, 18, 19)

    def checked_assign(self, value):
        """The Bypass and controllers tab's request, as the command for focus_view.js, or None: a block's footswitch
        (its number 1-12, LED colour 0-11 of HX Edit's list, a label of up to 16 plain characters, latching or
        momentary) or one of its controls' controller (EXP Pedal 1, EXP Pedal 2, Snapshots) and range (0-1)."""
        block = self._block(value)
        if not block or not isinstance(value, dict):
            return None
        field, new, key = value.get('field'), value.get('value'), value.get('key')
        command = {'action': 'assign', 'dsp': block['dsp'], 'id': block['id'], 'field': field}
        whole = isinstance(new, int) and not isinstance(new, bool)
        if field == 'fsIndex':
            return {**command, 'value': new} if whole and 1 <= new <= 12 else None
        if field == 'fsColor':
            return {**command, 'value': new} if whole and 0 <= new <= 11 else None
        if field == 'fsLabel':
            ok = isinstance(new, str) and len(new) <= 16 and all(32 <= ord(c) < 127 for c in new)
            return {**command, 'value': new} if ok else None
        if field == 'fsMomentary':
            return {**command, 'value': new} if isinstance(new, bool) else None
        if field == 'fsCc':                                                     # the bypass's MIDI In: 0 is Off
            return {**command, 'value': new} if whole and 0 <= new <= 127 else None
        model = self.catalog()['models'].get(block.get('model')) or {}
        if not isinstance(key, str) or key not in {p.get('id') for p in model.get('params') or []}:
            return None
        command['key'] = key
        if field == 'controller':
            return {**command, 'value': new} if whole and new in self.CONTROLLERS else None
        if field == 'cc':                                                       # a control's CC number on MIDI CC
            return {**command, 'value': new} if whole and 0 <= new <= 127 else None
        if field in ('min', 'max'):
            number = isinstance(new, (int, float)) and not isinstance(new, bool)
            return {**command, 'value': float(new)} if number and 0.0 <= new <= 1.0 else None
        return None

    def checked_snap_value(self, value):
        """The Snapshot values grid's request: a value of the selected block in one snapshot, or its on/off there, as
        the command for focus_view.js (which recalls that snapshot, writes, and recalls the one that was on), or None.
        Only a control that snapshots move (its controller is Snapshots, 19, as the tab read it) or the block's
        on/off, checked as a knob's value is (checked_set)."""
        state = self.state if isinstance(self.state, dict) else {}
        snapshot = value.get('snapshot') if isinstance(value, dict) else None
        count = min(len(state.get('snapshots') or []), 8)
        if isinstance(snapshot, bool) or not isinstance(snapshot, int) or not 0 <= snapshot < count:
            return None
        selected, assign = state.get('selected') or {}, state.get('assign') or {}
        if (value.get('dsp'), value.get('id')) != (selected.get('dsp'), selected.get('id')) or \
                (assign.get('dsp'), assign.get('id')) != (selected.get('dsp'), selected.get('id')):
            return None
        key = value.get('key')
        controls = assign.get('controls') if isinstance(assign.get('controls'), dict) else {}
        if key != '@enabled' and (controls.get(key) or {}).get('controller') != 19:
            return None
        checked = self.checked_set({'dsp': value.get('dsp'), 'id': value.get('id'), 'key': key, 'value': value.get('value'), 'phase': 'single'})
        if not checked:
            return None
        return {'action': 'snapValue', 'dsp': checked['dsp'], 'id': checked['id'], 'snapshot': snapshot, 'key': key, 'value': checked['value']}

    # The split's types, as HX Edit's panel offers them (Split > Split Y, Split A/B, Split Crossover, Split Dynamic).
    SPLIT_TYPES = ('HD2_AppDSPFlowSplitY', 'HD2_AppDSPFlowSplitAB', 'HD2_AppDSPFlowSplitXOver', 'HD2_AppDSPFlowSplitDyn')

    def checked_split_type(self, value):
        """The Workbench's request to change the split's type, as the command for focus_view.js, or None: only a split
        the page was shown, and only one of the four types HX Edit's panel offers, other than the one it has."""
        node = self._block(value)
        symbol = value.get('symbol') if isinstance(value, dict) else None
        if not node or node.get('id') != 'split' or symbol not in self.SPLIT_TYPES or symbol == node.get('model'):
            return None
        return {'action': 'splitType', 'dsp': node['dsp'], 'symbol': symbol}

    # An input's or an output's place in HX Edit's own lists (HelixControls.json input_type: 17 names, output_type: 13);
    # path 2's outputs cannot go to Path 2A / 2B / 2A+B (2, 3, 4). (R7)
    ROUTES = {'input': 17, 'output': 13}

    def checked_endpoint(self, value):
        """The Workbench's request to set where an input takes its signal or an output sends it ({dsp, id, value}: the
        number the preset keeps as @input / @output), or None: only an input or output that is there, a number of HX
        Edit's own list for it."""
        node = self._block(value)
        new = value.get('value') if isinstance(value, dict) else None
        if not node or node.get('id') not in ('inputA', 'inputB', 'outputA', 'outputB') or node.get('dsp') not in (0, 1):
            return None
        kind = 'input' if node['id'].startswith('input') else 'output'
        if isinstance(new, bool) or not isinstance(new, int) or not 0 <= new < self.ROUTES[kind]:
            return None
        if kind == 'output' and node['dsp'] == 1 and new in (2, 3, 4):
            return None
        return {'action': 'endpoint', 'dsp': node['dsp'], 'id': node['id'], 'key': '@' + kind, 'value': new}

    def checked_route(self, value):
        """The Workbench's request to give lane B its own input or output in place of the split or the mixer (HX Edit's
        "Create Input" / "Create Output"), or to put the split or the mixer back, or None: only what the path's shape
        (global @topology0/1) says is there. "SABJ" has both nodes, "ABJ" an input B, "SAB" an output B, "AB" both."""
        node = self._block(value)
        state = self.state if isinstance(self.state, dict) else {}
        topology = state.get('topology') if isinstance(state.get('topology'), list) else []
        if not node or node.get('id') not in ('split', 'join', 'inputB', 'outputB') or node.get('dsp') not in (0, 1):
            return None
        word = topology[node['dsp']] if len(topology) > node['dsp'] else None
        if not isinstance(word, str) or 'B' not in word:
            return None
        present = {'split': word.startswith('S'), 'join': word.endswith('J'),
                   'inputB': not word.startswith('S'), 'outputB': not word.endswith('J')}
        # HX Edit's way back ("Restore Split" / "Restore Merge", seen with the chain probe) adds the split or the mixer
        # again ("back"); a removal on input B / output B, or on the split again, is refused (-4, seen).
        if not present[node['id']]:
            return None
        if node['id'] in ('inputB', 'outputB'):
            return {'action': 'route', 'dsp': node['dsp'], 'id': 'split' if node['id'] == 'inputB' else 'join', 'back': True}
        return {'action': 'route', 'dsp': node['dsp'], 'id': node['id']}

    def checked_set(self, value):
        """The page's request to set a value, as the command for focus_view.js, or None when it is not one of the
        selected kind: a control of that block's model (kept inside its range), its tempo switch or note, or its
        bypass. {dsp, id, key, value, phase}."""
        state = self.state if isinstance(self.state, dict) else {}
        if not isinstance(value, dict) or value.get('phase') not in ('single', 'begin', 'move', 'end'):
            return None
        block = next((b for b in state.get('blocks') or [] if isinstance(b, dict) and b.get('dsp') == value.get('dsp')
                      and b.get('id') == value.get('id')), None)
        model = self.catalog()['models'].get(block.get('model')) if block else None
        key, new = value.get('key'), value.get('value')
        if not model or not isinstance(key, str) or isinstance(new, str) or new is None:
            return None
        command = {'action': 'set', 'dsp': block['dsp'], 'id': block['id'], 'key': key, 'phase': value['phase']}
        if key == '@enabled':
            return {**command, 'value': bool(new)} if model.get('bypass') and isinstance(new, bool) else None
        if key == 'Index' and block.get('model') in NAM_ENGINES:
            return None                                                          # a capture is chosen from the list
        for p in model['params']:
            sync = p.get('sync') or {}
            if key == sync.get('switch'):
                return {**command, 'value': bool(new)} if isinstance(new, bool) else None
            if key == sync.get('note'):
                notes = self.catalog()['controls'].get('sync_note', {}).get('format') or []
                low = sync.get('min', 1)
                if isinstance(new, bool) or not isinstance(new, (int, float)) or not notes:
                    return None
                return {**command, 'value': int(min(max(round(new), low), low + len(notes) - 1))}
            if key != p['id']:
                continue
            low, high = p.get('min'), p.get('max')
            if isinstance(low, bool) or isinstance(high, bool):                  # a switch
                return {**command, 'value': bool(new)} if isinstance(new, bool) else None
            if isinstance(new, bool) or not isinstance(new, (int, float)) or new != new:
                return None
            if not isinstance(low, (int, float)) or not isinstance(high, (int, float)):
                return None
            new = min(max(new, low), high)
            return {**command, 'value': int(round(new)) if p.get('whole') else float(new)}
        return None

    def close(self):
        self.closed.set()
        self.queue.put(('close', None))

    # -- the worker: the only thread that touches the pane's process ---------------------------------------------
    def _start(self):
        exe = self.exe or prepare_focus()
        profile = Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'HX Edit NAM' / self.PROFILE
        profile.mkdir(parents=True, exist_ok=True)
        command = pane_command(exe, self.window, profile, art_folders(self.resources, self.settings), self.PAGE_NAME)
        self.process = self.process_factory(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding='utf-8',
                                            errors='replace', creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        Thread(target=self._read, args=(self.process.stdout,), daemon=True).start()

    def _read(self, output):
        try:
            for line in output:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    self.queue.put(('pane', event))
        except (OSError, ValueError):
            pass
        self.queue.put(('pane', {'type': 'gone'}))

    def _write(self, prefix, value):
        if self.process is None or self.process.poll() is not None:
            return False
        try:
            self.process.stdin.write(prefix + ' ' + json.dumps(value, separators=(',', ':')) + '\n')
            self.process.stdin.flush()
            return True
        except (OSError, ValueError):
            return False

    def _place(self):
        bounds = self.bounds if isinstance(self.bounds, dict) else None
        self._write('C', {'visible': bool(self.on and bounds), 'raise': self.raised,
                          **({key: int(bounds[key]) for key in ('x', 'y', 'w', 'h')} if bounds else {})})

    def _show_state(self):
        if self.page_ready and self.state is not None:
            self._write('P', {'type': 'state', 'state': self.state})

    def _show_dsp(self):
        if self.page_ready and self.dsp is not None:
            self._write('P', {'type': 'dsp', 'dsp': self.dsp})

    def _show_look(self):
        if self.page_ready and self.look is not None:
            self._write('P', {'type': 'look', 'look': self.look})

    def _handle(self, kind, value):
        if kind == 'raise':
            self.raised = bool(value)
            self._place()
        elif kind == 'on':
            self.on = value
            if value:
                self.failed = None
            self._place()
            self._show_state()
        elif kind == 'bounds':
            window, bounds = value
            if isinstance(window, int) and window:
                self.window = window
            self.bounds = bounds if isinstance(bounds, dict) else None
            if self.on and self.process is None and self.window and self.bounds and not self.failed:
                try:
                    self._start()
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    self.failed = str(error)
                    self.trace({'type': 'focusView', 'event': 'start-failed', 'error': self.failed})
                    self._act('failed', self.failed)
            self._place()
        elif kind == 'state':
            self.state = self.with_pictures(value)
            self._read_bank(value)
            self._show_state()
        elif kind == 'bank':                    # the bank changed on this PC: drawn again from the last reading
            if self.state is not None and self.bank_read:
                self.state = {**self.state, 'bank': self.bank_panel.view(*self.bank_read)}
                self._show_state()
        elif kind == 'dsp':
            self.dsp = value
            self._show_dsp()
        elif kind == 'look':
            self.look = value
            self._show_look()
        elif kind == 'floor':
            self.floor = value
            if self.page_ready:
                self._write('P', {'type': 'floor', 'floor': value})
        elif kind == 'load':
            if self.on and isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 127:
                self._act('load', value)
        elif kind == 'notice':
            if self.on and self.page_ready:
                self._write('P', {'type': 'notice', 'text': value})
        elif kind == 'pane':
            event = value.get('type')
            if event == 'shown':                       # the pane's own (dark) window is up over HX Edit, page or not
                self.trace({'type': 'focusView', 'event': 'shown'})
                shown, self.on_shown = self.on_shown, None
                if shown:
                    try:
                        shown()
                    except Exception:    # (the launcher's own bookkeeping: never the pane's)
                        pass
            elif event == 'ready':                       # the page has loaded: what it draws with, then what to draw
                self.page_ready = True
                self._write('P', {'type': 'catalog', 'catalog': self.catalog()})
                self._show_look()
                if getattr(self, 'floor', None) is not None:
                    self._write('P', {'type': 'floor', 'floor': self.floor})
                self._place()
                self._show_state()
                self._show_dsp()
                self.trace({'type': 'focusView', 'event': 'ready'})
                ready, self.on_ready = self.on_ready, None
                if ready:
                    try:
                        ready()
                    except Exception:    # (the launcher's own bookkeeping: never the pane's)
                        pass
            elif event == 'action':
                self._act(str(value.get('name') or ''), value.get('value'))
            elif event == 'error':
                self.failed = str(value.get('text') or 'The Focus Mode pane failed.')
                self.trace({'type': 'focusView', 'event': 'error', 'error': self.failed})
                self._act('failed', self.failed)
            elif event == 'gone':
                self.process, self.page_ready = None, False
                if self.on and not self.closed.is_set():
                    self._act('failed', self.failed or 'The Focus Mode pane closed.')

    def _idle(self):
        """Half a second with nothing to do (the Workbench measures its blocks' DSP then)."""

    def _act(self, name, value):
        if self.on_action:
            try:
                self.on_action(name, value)
            except Exception as error:               # the pane keeps running whatever the launcher does
                self.trace({'type': 'focusView', 'event': 'action-failed', 'error': str(error)})

    def _run(self):
        while not self.closed.is_set():
            try:
                kind, value = self.queue.get(timeout=.5)
            except Empty:
                self._idle()
                continue
            if kind == 'close':
                break
            try:
                self._handle(kind, value)
            except Exception as error:
                self.trace({'type': 'focusView', 'event': 'worker-failed', 'error': str(error)})
        if self.process is not None:
            self._write('C', {'close': True})
            try:
                self.process.wait(timeout=2)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    self.process.kill()
                except OSError:
                    pass
