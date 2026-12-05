"""Snapshot banks: more snapshots than a preset's eight, kept on this PC for each preset.

A bank follows a preset that was duplicated or copied and pasted by a small tag the preset itself carries: its six
Variax string tunings (-12..12) while Variax custom tuning is off, when they play no part. Tried on a Helix Floor
2026-12-05: the numbers came through Import, Save Preset As and a power cycle. Each place (setlist, preset) a tag is
seen at has its own copy of the bank, taken from the one changed last, so a duplicate goes its own way afterwards.

An entry: {"id", "name", "folder", "bpm", "led", "blocks": {"dsp0.block1": {"model", "on", "values": {key: v}}}}.
Pure but for Store, which reads and writes snapshot-banks.json."""
import copy
import json
import os
import re
import secrets
import time
from pathlib import Path

STRINGS, SPAN = 6, 25                       # six tunings of 25 values each
CHECK = 233                                 # tag number = bank id * CHECK + its check; below SPAN ** STRINGS
IDS = SPAN ** STRINGS // CHECK              # bank ids are 1 .. IDS - 1 (0: no tag)
NAME = re.compile(r'[\x20-\x7e]{1,10}')     # the Floor's snapshot names
FOLDER = re.compile(r'[^\x00-\x1f]{1,24}')
BLOCK = re.compile(r'dsp[01]\.block\d{1,2}')
KEY = re.compile(r'@?[A-Za-z0-9_ ]{1,48}')
MAX_ENTRIES, MAX_FOLDERS = 200, 20


def _check(ident):
    return (ident * 7919 + 101) % CHECK


def encode(ident):
    """The six string tunings that carry this bank id."""
    if not 0 < ident < IDS:
        raise ValueError('bank id out of range')
    number, tunings = ident * CHECK + _check(ident), []
    for _ in range(STRINGS):
        number, digit = divmod(number, SPAN)
        tunings.append(digit - SPAN // 2)
    return tunings


def read_tag(custom_tuning, tunings):
    """What a preset's Variax tuning says: ('bank', id), ('free', None) when a tag may be written there, or
    ('taken', None) when they are the player's own (custom tuning on, or numbers that are not a tag of ours)."""
    if custom_tuning is not False or not isinstance(tunings, (list, tuple)) or len(tunings) != STRINGS \
            or any(type(t) is not int or not -12 <= t <= 12 for t in tunings):
        return 'taken', None
    if not any(tunings):
        return 'free', None
    number = 0
    for t in reversed(tunings):
        number = number * SPAN + t + SPAN // 2
    ident, check = divmod(number, CHECK)
    return ('bank', ident) if 0 < ident < IDS and check == _check(ident) else ('taken', None)


def new_ident(used):
    while True:
        ident = 1 + secrets.randbelow(IDS - 1)
        if ident not in used:
            return ident


def clean_entry(value):
    """A snapshot as the bank keeps it, or None when it is not one."""
    if not isinstance(value, dict) or not isinstance(value.get('name'), str) or not NAME.fullmatch(value['name']) \
            or not isinstance(value.get('blocks'), dict):
        return None
    blocks = {}
    for at, block in value['blocks'].items():
        if not BLOCK.fullmatch(str(at)) or not isinstance(block, dict) or not isinstance(block.get('model'), str):
            return None
        values = block.get('values') if isinstance(block.get('values'), dict) else {}
        if any(not KEY.fullmatch(str(k)) or not isinstance(v, (bool, int, float)) for k, v in values.items()):
            return None
        kept = {'model': block['model'][:80], 'values': dict(values)}
        if isinstance(block.get('on'), bool):
            kept['on'] = block['on']
        blocks[at] = kept
    entry = {'name': value['name'], 'blocks': blocks, 'folder': '', 'bpm': None, 'led': None}
    if isinstance(value.get('folder'), str) and FOLDER.fullmatch(value['folder']):
        entry['folder'] = value['folder']
    bpm, led = value.get('bpm'), value.get('led')
    if type(bpm) in (int, float) and 20 <= bpm <= 500:
        entry['bpm'] = float(bpm)
    if type(led) is int and 0 <= led <= 32:
        entry['led'] = led
    return entry


def summary(entry):
    """What a card lists: name, BPM and the number of blocks on."""
    return {'id': entry.get('id'), 'name': entry['name'], 'folder': entry.get('folder', ''), 'bpm': entry.get('bpm'),
            'on': sum(block.get('on') is True for block in entry['blocks'].values())}


def empty_bank():
    return {'folders': [], 'entries': [], 'changed': 0.0}


class Store:
    def __init__(self, path=None, now=time.time):
        root = Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'HX Edit NAM'
        self.path, self.now = Path(path or root / 'snapshot-banks.json'), now

    def load(self):
        """{"banks": {id: {place: bank}}}. A file that cannot be read is an error, never an empty store: saving over it
        would lose every bank."""
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {'banks': {}}
        if not isinstance(data, dict) or not isinstance(data.get('banks'), dict):
            raise ValueError('snapshot-banks.json is not a bank file')
        return data

    def save(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        part = self.path.with_suffix('.part')
        part.write_text(json.dumps(data, indent=1), encoding='utf-8')
        os.replace(part, self.path)

    def bank(self, ident, place):
        """The bank of tag `ident` at `place` ("setlist:preset"). A place not seen before gets its own copy of the
        one changed last."""
        data = self.load()
        places = data['banks'].get(str(ident), {})
        if place in places:
            return places[place]
        if not places or not ident:             # 0: a preset that cannot carry a tag; its bank stays with its place
            return empty_bank()
        found = copy.deepcopy(max(places.values(), key=lambda b: b['changed']))
        data['banks'][str(ident)][place] = found
        self.save(data)
        return found

    def used(self):
        return {int(ident) for ident in self.load()['banks'] if int(ident)}

    def given(self, place, name):
        """The tag id given to the preset `name` at `place`, which the preset may not carry yet (not saved)."""
        found = self.load().get('places', {}).get(place)
        return found['ident'] if found and found.get('name') == name else None

    def give(self, place, name, ident):
        data = self.load()
        data.setdefault('places', {})[place] = {'ident': ident, 'name': name}
        self.save(data)

    def change(self, ident, place, do, value=None):
        """One change to a bank, saved; returns the bank. do: add (an entry), delete (id), rename (id, name),
        move (id, before: id or None), folder (id, folder), newFolder (name). Anything malformed changes nothing."""
        bank = self.bank(ident, place)
        entries, value = bank['entries'], value if isinstance(value, dict) else {}
        found = next((e for e in entries if e['id'] == value.get('id')), None)
        if do == 'add':
            entry = clean_entry(value.get('entry'))
            if entry is None or len(entries) >= MAX_ENTRIES:
                return bank
            entry['id'] = secrets.token_hex(6)
            entries.append(entry)
        elif do == 'newFolder':
            name = value.get('name')
            if not isinstance(name, str) or not FOLDER.fullmatch(name) or name in bank['folders'] \
                    or len(bank['folders']) >= MAX_FOLDERS:
                return bank
            bank['folders'].append(name)
        elif found is None:
            return bank
        elif do == 'delete':
            entries.remove(found)
        elif do == 'rename' and isinstance(value.get('name'), str) and NAME.fullmatch(value['name']):
            found['name'] = value['name']
        elif do == 'folder' and value.get('folder') in ['', *bank['folders']]:
            found['folder'] = value['folder']
        elif do == 'move' and value.get('before') != found['id']:
            entries.remove(found)
            at = next((i for i, e in enumerate(entries) if e['id'] == value.get('before')), len(entries))
            entries.insert(at, found)
        else:
            return bank
        bank['changed'] = self.now()
        data = self.load()
        data['banks'].setdefault(str(ident), {})[place] = bank
        self.save(data)
        return bank


class Panel:
    """The Workbench's snapshot bank panel: what the page draws from the editor's reading (focus_view.js focusBank),
    and what the page asks for."""

    def __init__(self, store=None):
        self.store = store or Store()

    def _where(self, raw, preset):
        """(place, name, tag kind, bank id or None) of the loaded preset, or None while it cannot be read."""
        if not isinstance(raw, dict) or not isinstance(preset, dict) \
                or type(preset.get('setlist')) is not int or type(preset.get('number')) is not int:
            return None
        place, name = f"{preset['setlist']}:{preset['number']}", str(preset.get('name') or '')
        variax = raw.get('variax') if isinstance(raw.get('variax'), dict) else {}
        kind, ident = read_tag(variax.get('custom'), variax.get('tunings'))
        if kind == 'taken':
            ident = 0
        elif kind == 'free':
            ident = self.store.given(place, name)
        return place, name, kind, ident

    def view(self, raw, preset):
        try:
            where = self._where(raw, preset)
            if where is None:
                return None
            place, _, kind, ident = where
            bank = empty_bank() if ident is None else self.store.bank(ident, place)
        except (OSError, ValueError) as error:
            return {'error': str(error)}
        slots = [clean_entry(slot) for slot in raw.get('slots') or []]
        return {'place': place, 'tag': kind, 'current': raw.get('current'),
                'slots': [summary(slot) if slot else None for slot in slots],
                'folders': bank['folders'], 'entries': [summary(entry) for entry in bank['entries']]}

    def ask(self, raw, preset, value):
        """One request of the page, done. Returns the command for focus_view.js, or None. do: show {on}; save {slot,
        folder}; apply {id, slot} (a bank snapshot into a slot); reorder {source, target} (slots of the preset);
        delete, rename, move, folder, newFolder (Store.change)."""
        if not isinstance(value, dict):
            return None
        do = value.get('do')
        if do == 'show':
            return {'action': 'bankShow', 'on': value.get('on') is True}
        where = self._where(raw, preset)
        # (the page names the preset it showed: a late click never lands in another preset's bank)
        if where is None or value.get('place') != where[0]:
            return None
        place, name, kind, ident = where
        # (the slots themselves are changed in the editor, focus_view.js focusSlotPlan; the bank stays as it is)
        if do == 'reorder':
            source, target = value.get('source'), value.get('target')
            if any(type(n) is not int or not 0 <= n < 8 for n in (source, target)) or source == target:
                return None
            return {'action': 'bankSlots', 'place': place, 'source': source, 'target': target}
        if do == 'apply':
            slot, entries = value.get('slot'), [] if ident is None else self.store.bank(ident, place)['entries']
            entry = next((e for e in entries if e['id'] == value.get('id')), None)
            if entry is None or type(slot) is not int or not 0 <= slot < 8:
                return None
            return {'action': 'bankSlots', 'place': place, 'slot': slot, 'entry': entry}
        if do == 'save':
            slot, slots = value.get('slot'), raw.get('slots') or []
            if type(slot) is not int or not 0 <= slot < len(slots) or clean_entry(slots[slot]) is None:
                return None
            entry = {**slots[slot], 'folder': value.get('folder') or ''}
            if ident is None:
                ident = new_ident(self.store.used())
                self.store.give(place, name, ident)
            self.store.change(ident, place, 'add', {'entry': entry})
        elif ident is None:
            if do != 'newFolder':
                return None
            ident = new_ident(self.store.used())
            self.store.give(place, name, ident)
            self.store.change(ident, place, do, value)
        elif do in ('delete', 'rename', 'move', 'folder', 'newFolder'):
            self.store.change(ident, place, do, value)
        else:
            return None
        # a preset that carries no tag yet gets it with its first change; the preset's own Save keeps it
        return {'action': 'bankTag', 'tunings': encode(ident)} if kind == 'free' else None
