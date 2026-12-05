import itertools
import json
import shutil
import subprocess
from pathlib import Path

import pytest

import snapshot_bank as sb

ENTRY = {'name': 'BIG LEAD', 'bpm': 128, 'led': 3,
         'blocks': {'dsp0.block1': {'model': 'HD2_DistTeemah', 'on': True, 'values': {'Gain': 0.4}},
                    'dsp1.block2': {'model': 'HD2_DelaySimpleDelay', 'on': False, 'values': {}}}}


def test_every_tag_reads_back():
    for ident in itertools.chain(range(1, 2000), range(sb.IDS - 2000, sb.IDS)):
        tunings = sb.encode(ident)
        assert len(tunings) == 6 and all(-12 <= t <= 12 for t in tunings)
        assert sb.read_tag(False, tunings) == ('bank', ident)


def test_the_players_own_tuning_is_left_alone():
    assert sb.read_tag(False, [0] * 6) == ('free', None)
    assert sb.read_tag(True, [0] * 6) == ('taken', None)
    assert sb.read_tag(True, sb.encode(5)) == ('taken', None)
    assert sb.read_tag(False, [-1] * 6) == ('taken', None)       # a half step down, as a factory preset has it
    assert sb.read_tag(False, [-2] * 6) == ('taken', None)
    assert sb.read_tag(False, [-2, 0, 0, 0, 0, 0]) == ('taken', None)    # drop D
    assert sb.read_tag(None, None) == ('taken', None)


@pytest.mark.parametrize('ident', [0, -1, sb.IDS])
def test_no_tag_outside_the_range(ident):
    with pytest.raises(ValueError):
        sb.encode(ident)


def test_entry_is_checked_and_summed_up():
    entry = sb.clean_entry(ENTRY)
    assert sb.summary(entry) == {'id': None, 'name': 'BIG LEAD', 'folder': '', 'bpm': 128.0, 'on': 1}
    assert sb.clean_entry({**ENTRY, 'name': 'ELEVEN CHARS'}) is None
    assert sb.clean_entry({**ENTRY, 'blocks': {'dsp2.block1': {'model': 'x'}}}) is None
    assert sb.clean_entry({**ENTRY, 'blocks': {'dsp0.block1': {'model': 'x', 'values': {'Gain': 'loud'}}}}) is None


def test_a_duplicate_gets_its_own_copy(tmp_path):
    clock = itertools.count(1)
    store = sb.Store(tmp_path / 'banks.json', now=lambda: float(next(clock)))
    bank = store.change(77, '2:28', 'add', {'entry': ENTRY})
    first = bank['entries'][0]['id']
    copy = store.bank(77, '2:40')
    assert [e['name'] for e in copy['entries']] == ['BIG LEAD']
    store.change(77, '2:40', 'rename', {'id': first, 'name': 'COPY'})
    assert store.bank(77, '2:28')['entries'][0]['name'] == 'BIG LEAD'
    assert store.bank(77, '2:40')['entries'][0]['name'] == 'COPY'
    assert store.bank(77, '3:0')['entries'][0]['name'] == 'COPY'     # the one changed last
    assert store.used() == {77}


def test_organizing(tmp_path):
    store = sb.Store(tmp_path / 'banks.json')
    for name in ('A', 'B', 'C'):
        bank = store.change(1, '2:0', 'add', {'entry': {**ENTRY, 'name': name}})
    a, b, c = (e['id'] for e in bank['entries'])
    store.change(1, '2:0', 'newFolder', {'name': 'Leads'})
    store.change(1, '2:0', 'folder', {'id': b, 'folder': 'Leads'})
    store.change(1, '2:0', 'folder', {'id': a, 'folder': 'Nowhere'})
    store.change(1, '2:0', 'move', {'id': c, 'before': a})
    bank = store.change(1, '2:0', 'delete', {'id': a})
    assert [(e['name'], e['folder']) for e in bank['entries']] == [('C', ''), ('B', 'Leads')]


def reading(custom=False, tunings=(0,) * 6):
    return {'current': 0, 'slots': [ENTRY, {**ENTRY, 'name': 'VERSE'}], 'variax': {'custom': custom, 'tunings': list(tunings)}}


PRESET = {'setlist': 2, 'number': 28, 'name': 'MY PRESET'}


def test_first_save_tags_the_preset(tmp_path):
    panel = sb.Panel(sb.Store(tmp_path / 'banks.json'))
    assert panel.view(reading(), PRESET)['entries'] == []
    assert panel.ask(reading(), PRESET, {'do': 'show', 'on': True}) == {'action': 'bankShow', 'on': True}
    command = panel.ask(reading(), PRESET, {'do': 'save', 'slot': 1, 'place': '2:28'})
    assert command['action'] == 'bankTag'
    # until the tag is read back, and after a reload that dropped it unsaved, the bank is still found
    assert [e['name'] for e in panel.view(reading(), PRESET)['entries']] == ['VERSE']
    tagged = reading(tunings=command['tunings'])
    assert [e['name'] for e in panel.view(tagged, PRESET)['entries']] == ['VERSE']
    assert panel.ask(tagged, PRESET, {'do': 'save', 'slot': 0, 'place': '2:28'}) is None
    # a copy of the preset elsewhere, under another name, finds the bank by its tag
    copy = {'setlist': 2, 'number': 99, 'name': 'COPY'}
    assert len(panel.view(tagged, copy)['entries']) == 2
    # another preset that later takes the old place does not
    assert panel.view(reading(), {'setlist': 2, 'number': 28, 'name': 'OTHER'})['entries'] == []


def test_a_variax_preset_is_never_tagged(tmp_path):
    panel = sb.Panel(sb.Store(tmp_path / 'banks.json'))
    own = reading(custom=True)
    assert panel.ask(own, PRESET, {'do': 'save', 'slot': 0, 'place': '2:28'}) is None
    assert panel.view(own, PRESET)['tag'] == 'taken'
    assert len(panel.view(own, PRESET)['entries']) == 1
    assert panel.view(own, {**PRESET, 'number': 29})['entries'] == []


def test_a_late_click_changes_nothing(tmp_path):
    panel = sb.Panel(sb.Store(tmp_path / 'banks.json'))
    assert panel.ask(reading(), PRESET, {'do': 'save', 'slot': 0, 'place': '2:27'}) is None
    assert panel.ask(reading(), PRESET, {'do': 'save', 'slot': 5, 'place': '2:28'}) is None
    assert not (tmp_path / 'banks.json').exists()


def test_a_damaged_file_is_never_saved_over(tmp_path):
    path = tmp_path / 'banks.json'
    path.write_text('{broken', encoding='utf-8')
    with pytest.raises(ValueError):
        sb.Store(path).change(1, '2:0', 'add', {'entry': ENTRY})
    assert path.read_text(encoding='utf-8') == '{broken'


def test_slot_changes_are_asked_of_the_editor(tmp_path):
    panel = sb.Panel(sb.Store(tmp_path / 'banks.json'))
    panel.ask(reading(), PRESET, {'do': 'save', 'slot': 1, 'place': '2:28'})
    saved = panel.view(reading(), PRESET)['entries'][0]['id']
    command = panel.ask(reading(), PRESET, {'do': 'apply', 'id': saved, 'slot': 0, 'place': '2:28'})
    assert (command['action'], command['slot'], command['entry']['name']) == ('bankSlots', 0, 'VERSE')
    assert panel.ask(reading(), PRESET, {'do': 'apply', 'id': saved, 'slot': 8, 'place': '2:28'}) is None
    assert panel.ask(reading(), PRESET, {'do': 'apply', 'id': 'gone', 'slot': 0, 'place': '2:28'}) is None
    assert panel.ask(reading(), PRESET, {'do': 'reorder', 'source': 3, 'target': 1, 'place': '2:28'}) == \
        {'action': 'bankSlots', 'place': '2:28', 'source': 3, 'target': 1}
    assert panel.ask(reading(), PRESET, {'do': 'reorder', 'source': 1, 'target': 1, 'place': '2:28'}) is None
    assert panel.ask(reading(), PRESET, {'do': 'reorder', 'source': 3, 'target': 1, 'place': '2:27'}) is None


@pytest.mark.skipif(not shutil.which('node'), reason='needs node')
def test_the_editor_changes_the_slots():
    probe = Path(__file__).resolve().parent / 'snapshot_slots_probe.cjs'
    result = subprocess.run([shutil.which('node'), str(probe)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(json.loads(result.stdout)) == 7
