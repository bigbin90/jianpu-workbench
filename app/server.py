#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""简谱校对播放工作台 —— 本地 Flask 服务

用法： python3 app/server.py   →  http://127.0.0.1:5050

数据流：
  图片(atlas/images) → dolce 识别 → 123 文本(atlas/out123)
  校对编辑 → atlas/edits → dolce convert → MusicXML / 五线谱 SVG / 简谱 SVG / MIDI
  MIDI → fluidsynth + MuseScore_General.sf2 → WAV → ffmpeg → MP3
"""
import os
import re
import json
import glob as _glob
import difflib
import time
import uuid
import subprocess
import threading
import shutil
import xml.etree.ElementTree as ET
from collections import Counter
from flask import Flask, jsonify, request, send_from_directory, abort

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE)
ATLAS = os.path.join(ROOT, 'atlas')
IMAGES = os.path.join(ATLAS, 'images')
OUT123 = os.path.join(ATLAS, 'out123')
EDITS = os.path.join(ATLAS, 'edits')
RENDERS = os.path.join(ATLAS, 'renders')
SF2 = os.path.join(ROOT, 'eval', 'sf2', 'MuseScore_General.sf2')
LOCAL_DOLCE = os.path.join(ROOT, 'eval', 'dolce-main', 'crates', 'target', 'release', 'dolce')
MODELS = os.path.join(ROOT, 'eval', 'dolce', 'dolce-cli-0.9.2-linux-x64', 'models')
DOLCE_DIR = 'eval/dolce/dolce-cli-0.9.2-linux-x64'

# 上传曲谱图片：统一存到 atlas/images/（曲名.png）；识别结果与渲染产物也都在 atlas/ 下
UPLOAD_MAX_BYTES = 25 * 1024 * 1024      # 单张上限 25 MB
UPLOAD_MAX_SIDE = 4000                   # 长边超过 4000px 等比缩小：OMR 内存随像素涨（实测 15.7MPx 峰值 520MB）
UPLOAD_NAME_MAX = 60

for d in (EDITS, RENDERS):
    os.makedirs(d, exist_ok=True)

app = Flask(__name__, static_folder=os.path.join(BASE, 'static'), static_url_path='/static')


def _dolce(args):
    """dolce 命令：本地二进制已编译好就直调，否则走 docker 里的 linux 版。args 用 /ws 路径。"""
    if os.path.exists(LOCAL_DOLCE):
        a = [x.replace('/ws', ROOT) for x in args]
        env = os.environ.copy()
        env['OMR_MODELS'] = MODELS
        return [LOCAL_DOLCE] + a, env
    cmd = ['docker', 'run', '--rm', '--platform', 'linux/amd64',
           '-v', ROOT + ':/ws', '-w', '/ws/' + DOLCE_DIR,
           'dolce-fonts:1.0', './dolce'] + args
    return cmd, None


# 注意：必须用装了字体的镜像（dolce-fonts:1.0 = ubuntu:24.04 + fonts-noto-cjk + fontconfig）。
# 裸 ubuntu:24.04 没有任何系统字体，dolce 在 Linux 上量字宽会得到 ~0，
# 导出的 jianpu.svg 里每个字的 x 偏移全是 0 → 浏览器里整行音符叠成一团（不报错，静默坏掉）。


def run(cmd, timeout=240, env=None):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    return p.returncode, ((p.stdout or '') + (p.stderr or ''))[-2000:]


# ---------------------------------------------------------------- 工具函数

def meter_beats(m):
    """'4/4' -> 4.0（按四分音符拍算）；'6/8' -> 3.0"""
    try:
        a, b = m.split('/')
        return int(a) * 4.0 / int(b)
    except Exception:
        return None


def parse_header(text):
    h = {'K': None, 'M': None, 'Q': None, 'T': []}
    for line in text.splitlines():
        if line.startswith('K:'):
            h['K'] = line[2:].strip()
        elif line.startswith('M:'):
            h['M'] = line[2:].strip()
        elif line.startswith('Q:'):
            h['Q'] = line[2:].strip()
        elif line.startswith('T:'):
            h['T'].append(line[2:].strip())
    return h


def qc_musicxml(mx_path, meter):
    try:
        root = ET.parse(mx_path).getroot()
    except Exception as e:
        return {'error': str(e)}
    parts = root.findall('part')
    if not parts:
        return {'error': 'no part'}
    part = parts[0]
    divisions = 1
    measures = 0
    notes = 0
    rests = 0
    bad = []
    beat_list = []
    mnums = []
    exp = meter_beats(meter) if meter else None
    for m in part.findall('measure'):
        at = m.find('attributes')
        if at is not None and at.find('divisions') is not None:
            divisions = int(at.find('divisions').text)
        s = 0
        for n in m.findall('note'):
            s += int(n.findtext('duration') or 0)
            if n.find('rest') is not None:
                rests += 1
            else:
                notes += 1
        measures += 1
        mnums.append(m.get('number'))
        if exp is not None:
            b = s / divisions
            beat_list.append(b)
            if abs(b - exp) > 1e-6:
                bad.append({'measure': m.get('number'), 'beats': round(b, 3), 'expected': exp})
    # 弱起（anacrusis）豁免：首小节不足标称拍且其余小节多数符合拍号 → 不算异常；
    # 末小节若恰好补足（exp - 首小节）也一并豁免。条件较严，避免把“拍号认错”误当弱起放过。
    pickup = None
    if exp and len(beat_list) >= 3 and 0 < beat_list[0] < exp - 1e-6:
        rest = [round(x * 2) / 2 for x in beat_list[1:] if x > 0]
        if rest and abs(Counter(rest).most_common(1)[0][0] - exp) < 1e-6:
            pickup = round(beat_list[0], 3)
            drop = {mnums[0]}
            if abs(beat_list[-1] - (exp - beat_list[0])) < 1e-6:
                drop.add(mnums[-1])
            bad = [x for x in bad if x['measure'] not in drop]
    # 拍号自检：多数小节拍数和标称拍号不一致 → 很可能拍号认错（如 3/4 认成 4/4）
    hint = None
    guess = None
    if exp and beat_list:
        rounded = [round(x * 2) / 2 for x in beat_list if x > 0]
        if rounded:
            mode, cnt = Counter(rounded).most_common(1)[0]
            if abs(mode - exp) > 1e-6 and cnt >= max(2, len(rounded) * 0.4):
                hint = f'多数小节是 {mode:g} 拍，标称 {meter} 应为 {exp:g} 拍 —— 拍号可能认错，请对照原图改 M: 行'
                if abs(mode - round(mode)) < 1e-6:
                    guess = f'{int(round(mode))}/4'
    return {'measures': measures, 'notes': notes, 'rests': rests,
            'bad': bad, 'parts': len(parts), 'meter_hint': hint, 'meter_guess': guess,
            'pickup': pickup}


def _mx_written(mx_path):
    """MusicXML 的书写顺序音符表（跳过和弦音）：[(pitch, dur_beats, is_rest, jianpu_digit)]。
    pitch 用 MIDI 号；jianpu_digit 按 MusicXML 的调号（<fifths>）折成 0-7，只用来和 SVG 里的数字对齐。"""
    try:
        root = ET.parse(mx_path).getroot()
        part = root.find('part')
    except Exception:
        return []
    step_pc = {'C': 0, 'D': 2, 'E': 4, 'F': 5, 'G': 7, 'A': 9, 'B': 11}
    digits = {0: '1', 2: '2', 4: '3', 5: '4', 7: '5', 9: '6', 11: '7'}
    div = 1
    tonic = 0
    out = []
    for m in part.findall('measure'):
        at = m.find('attributes')
        if at is not None:
            if at.find('divisions') is not None:
                div = int(at.find('divisions').text)
            k = at.find('key')
            if k is not None and k.find('fifths') is not None:
                tonic = (int(k.findtext('fifths')) * 7) % 12
        for n in m.findall('note'):
            if n.find('chord') is not None:
                continue
            dur = int(n.findtext('duration') or 0) / div
            if n.find('rest') is not None:
                out.append((-1, dur, True, '0'))
                continue
            p = n.find('pitch')
            if p is None:
                continue
            step = p.findtext('step')
            alt = int(p.findtext('alter') or 0)
            o = int(p.findtext('octave'))
            midi = 12 * (o + 1) + step_pc[step] + alt
            pc = (step_pc[step] + alt - tonic) % 12
            out.append((midi, dur, False, digits.get(pc, '#')))
    return out


def _svg_digits(svg_path):
    """从简谱 SVG 里按文档顺序取音符数字（font-size=12 加粗的 0-7 文本），与前端 noteEls 的筛选一致。"""
    try:
        root = ET.parse(svg_path).getroot()
    except Exception:
        return []
    out = []
    for t in root.iter():
        if not t.tag.endswith('text'):
            continue
        if (t.get('font-size') or '') != '12' or (t.get('font-weight') or '') != 'bold':
            continue
        tx = (t.text or '').strip()
        for ch in tx:
            if ch in '01234567':
                out.append((ch, t))
    return [c for c, _ in out]


def _mid_expanded(mid_path):
    """MIDI 实际演奏顺序的音符：[(t0, t1, pitch, dur_beats)]，按实际速度换算成秒。
    注意 dolce 导出的 MIDI 会按演唱顺序展开反复（音频时长 ≠ 书写时长），时间轴必须从这里取。"""
    import mido
    mid = mido.MidiFile(mid_path)
    tpb = mid.ticks_per_beat or 480
    tempos = []
    for tr in mid.tracks:
        tick = 0
        for msg in tr:
            tick += msg.time
            if msg.type == 'set_tempo':
                tempos.append((tick, msg.tempo))
    tempos.sort()
    if not tempos or tempos[0][0] != 0:
        tempos.insert(0, (0, 500000))

    def sec(tk):
        s = 0.0
        prev = 0
        tempo = tempos[0][1]
        for tt, tmp in tempos:
            if tt >= tk:
                break
            s += (tt - prev) * tempo / 1e6 / tpb
            prev = tt
            tempo = tmp
        return s + (tk - prev) * tempo / 1e6 / tpb

    notes = []
    for tr in mid.tracks:
        if not any(m.type == 'note_on' for m in tr):
            continue
        tick = 0
        open_ = {}
        for msg in tr:
            tick += msg.time
            if msg.type == 'note_on' and msg.velocity > 0:
                open_.setdefault(msg.note, []).append(tick)
            elif msg.type == 'note_off' or (msg.type == 'note_on' and msg.velocity == 0):
                q = open_.get(msg.note)
                if q:
                    st = q.pop(0)
                    notes.append((sec(st), sec(tick), msg.note, (tick - st) / tpb))
    notes.sort(key=lambda x: (x[0], x[2]))
    bpm = 60000000.0 / tempos[0][1]
    return notes, round(bpm, 1)


def _align_seq(a, b, depth=0):
    """序列对齐，返回 {b 的下标: a 的下标}。反复段落（b 里整段重复 a）difflib 只认第一遍，
    剩下的会落进 insert；insert 段如果够长，就再拿它和 a 单独对一次（递归，限深 4）。"""
    import difflib
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    m = {}
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == 'equal':
            for k in range(i2 - i1):
                m[j1 + k] = i1 + k
        elif tag == 'insert' and depth < 4 and (j2 - j1) >= 4:
            sub = _align_seq(a, b[j1:j2], depth + 1)
            for jj, ii in sub.items():
                m[j1 + jj] = ii
        else:                           # replace / 太短的 insert：段内按比例落位
            for j in range(j1, j2):
                if j2 > j1 and i2 > i1:
                    m[j] = min(i2 - 1, i1 + int((j - j1) * (i2 - i1) / (j2 - j1)))
    return m


def timeline(mx_path, mid_path, svg_path=None):
    """播放光标时间轴：以 MIDI（实际发声顺序/时长）为准，把每个发声音映射到简谱 SVG 的音符序号。
    映射链：MIDI 展开音序 →(音高对齐，处理连音线合并与反复展开)→ MusicXML 书写音序
           →(数字串对齐)→ SVG 音符元素。
    这样反复段（|: :|、1./2. 房子）里光标会跟着跳回去重走一遍，不会和音频脱节。"""
    import difflib
    try:
        notes, bpm = _mid_expanded(mid_path)
    except Exception:
        return {'bpm': None, 'items': []}
    if not notes:
        return {'bpm': bpm, 'items': []}
    written = _mx_written(mx_path)
    svg = _svg_digits(svg_path) if svg_path else []

    # 1) 书写音符 ↔ SVG 数字：按数字串做序列对齐（个别装饰音/缺字会有 insert/replace）
    w2svg = {}
    if svg and written:
        mxd = ''.join(w[3] for w in written)
        svgs = ''.join(svg)
        for j, i in _align_seq(svgs, mxd, 1).items():
            if 0 <= i < len(svg):
                w2svg[j] = i

    # 2) MIDI 展开音序 ↔ 书写非休止音序：按音高对齐（MIDI 会把连音线两端并成一个音，时值不可靠）
    wnotes = [(i, w[0]) for i, w in enumerate(written) if not w[2]]
    items = []
    if wnotes:
        aa = [p for _, p in wnotes]
        bb = [n[2] for n in notes]
        e2w = _align_seq(aa, bb)
        matched = sum(1 for j in e2w if aa[e2w[j]] == bb[j])
        good = matched / max(1, len(notes))
        for j, (t0, t1, pitch, dur) in enumerate(notes):
            item = {'t0': round(t0, 3), 't1': round(t1, 3), 'rest': False}
            wi = e2w.get(j)
            if wi is not None and good > 0.4 and aa[wi] == bb[j]:
                w = wnotes[wi][0]
                if w in w2svg:
                    item['el'] = w2svg[w]
                item['vi'] = w
            items.append(item)
    items.sort(key=lambda x: x['t0'])
    # 倚音（书写时值 0 的非休止音）在时间轴里标 grace：光标沿用其后主音的 SVG 元素
    #（简谱 SVG 里倚音是小字号数字，不在前端 noteEls 的 12 号加粗集合里）
    grace_w = {i for i, w in enumerate(written) if not w[2] and w[1] == 0}
    if grace_w:
        main_el = None
        for it in reversed(items):
            if it.get('vi') in grace_w:
                it['grace'] = True
                if main_el is not None:
                    it['el'] = main_el
                else:
                    it.pop('el', None)
            else:
                main_el = it.get('el')     # 紧跟的主音没有元素可映射（如等音记谱）时置空，不借更远的音符
    return {'bpm': bpm, 'items': items, 'written': len(written), 'svg_notes': len(svg)}


# ---------------------------------------------------------------- 渲染

# General MIDI program（0 起）。音色来自 MuseScore_General.sf2
INSTRUMENTS = {
    'piano': 0, 'epiano': 4, 'guitar': 24, 'violin': 40, 'cello': 42,
    'strings': 48, 'harp': 46, 'flute': 73, 'oboe': 68, 'clarinet': 71,
    'trumpet': 56, 'koto': 107,
}

# 混响：让 SF2 的干声松一点；chorus 关掉（古典/流行独奏不需要）
REVERB_OPTS = ('-o synth.reverb.active=1 -o synth.reverb.room-size=0.6 '
               '-o synth.reverb.damp=0.4 -o synth.reverb.width=0.6 -o synth.reverb.level=0.35 '
               '-o synth.chorus.active=0')


def _inst_path(name):
    return os.path.join(EDITS, name + '.inst')


def get_instrument(name):
    try:
        return int(open(_inst_path(name)).read().strip())
    except Exception:
        return 0


def set_instrument(name, program):
    try:
        program = int(program)
    except Exception:
        program = 0
    with open(_inst_path(name), 'w') as f:
        f.write(str(program))
    return program


def _set_program(mid_path, program):
    """给 MIDI 插 Program Change（dolce 导出的 MIDI 不带），原地覆盖保存。"""
    import mido
    mid = mido.MidiFile(mid_path)
    for t in mid.tracks:
        for i in reversed(range(len(t))):
            if t[i].type == 'program_change':
                del t[i]
    for t in mid.tracks:
        if any(m.type in ('note_on', 'note_off') for m in t):
            t.insert(0, mido.Message('program_change', channel=0, program=program, time=0))
    mid.save(mid_path)


def _pickup_beats(name):
    """弱起（前奏小节不完整）的拍数：第一小节比拍号少几拍就补几拍。从同名 musicxml 读。"""
    mx = os.path.join(RENDERS, name + '.musicxml')
    try:
        root = ET.parse(mx).getroot()
        part = root.find('part')
        div = 1
        meter = None
        for m in part.findall('measure'):
            at = m.find('attributes')
            if at is not None:
                if at.find('divisions') is not None:
                    div = int(at.find('divisions').text)
                ts = at.find('time')
                if ts is not None and ts.find('beats') is not None:
                    meter = int(ts.findtext('beats')) * 4.0 / int(ts.findtext('beat-type'))
            s = sum(int(n.findtext('duration') or 0) for n in m.findall('note')) / div
            if meter and 0 < s < meter - 1e-6:
                return round(meter - s, 3)
            return 0.0
    except Exception:
        pass
    return 0.0


def _apply_dynamics(mid_path):
    """力度起伏：dolce 导出的 MIDI 所有音 velocity 都是 100，听着像打字机。
    按拍位给绝对力度：强拍重、次强拍略重、弱拍平、半拍（八分后半）更轻；
    16 分及更短的快速装饰性音型再轻 5（不让跑动抢旋律）、2 拍以上长音略重 2；
    再叠一点确定性抖动；和弦低音略让主旋律。只改 velocity，不动音高/时值，可重复调用。"""
    import mido
    try:
        mid = mido.MidiFile(mid_path)
    except Exception:
        return
    name = os.path.basename(mid_path)[:-4]
    bpb = 4.0
    for msg in mid.tracks[0]:
        if msg.type == 'time_signature':
            bpb = msg.numerator * 4.0 / msg.denominator
            break
    pickup = _pickup_beats(name)
    tpb = mid.ticks_per_beat or 480
    for t in mid.tracks:
        if not any(m.type == 'note_on' for m in t):
            continue
        # 预扫每个音的实际时值（拍）：后面据此让快速音型更轻
        durs = {}
        _t = 0
        _open = {}
        for msg in t:
            _t += msg.time
            if msg.type == 'note_on' and msg.velocity > 0:
                _open.setdefault((msg.channel, msg.note), []).append(_t)
            elif msg.type == 'note_off' or (msg.type == 'note_on' and msg.velocity == 0):
                q = _open.get((msg.channel, msg.note))
                if q:
                    st = q.pop(0)
                    durs[(msg.channel, msg.note, st)] = (_t - st) / tpb
        tick = 0
        idx = 0
        last_onset = None
        prev_vel = 0
        for msg in t:
            tick += msg.time
            if msg.type == 'note_on' and msg.velocity > 0:
                beat = tick / tpb - pickup
                pos = beat % bpb
                frac = pos - int(pos)
                near = round(pos * 2) / 2
                if abs(pos - near) < 0.08:
                    if int(near) == 0:
                        acc = 12
                    elif abs(int(near) - bpb / 2) < 1e-6:
                        acc = 4
                    else:
                        acc = 0
                else:
                    acc = -7
                dur = durs.get((msg.channel, msg.note, tick))
                if dur is not None:
                    if dur <= 0.3:
                        acc -= 5          # 16 分及更短的装饰性跑动：轻一点，不抢主旋律
                    elif dur >= 2.0:
                        acc += 2          # 长音稍微多给一点
                jit = ((idx * 37 + tick // 24 * 13) % 7) - 3
                vel = 88 + acc + jit
                if tick == last_onset:
                    vel = prev_vel - 6      # 和弦里后出现的音让一点
                else:
                    last_onset = tick
                vel = max(35, min(118, vel))
                msg.velocity = vel
                prev_vel = vel
                idx += 1
    mid.save(mid_path)


# ---------------------------------------------------------------- 倚音（装饰音）补进演奏
# dolce 的 MIDI 导出不处理 <grace/>（play 模块没有 grace 逻辑）：MusicXML / 谱面 / 简谱 SVG 里
# 都有倚音（123 记谱 {3_}、{3_2__}），但 MIDI 里一个都没有 → 装饰音在录音里完全听不到。
# 做法：MusicXML 书写音序 ↔ MIDI 实际演奏音序（含反复展开）按音高对齐，找到「带倚音的主音」
# 每次出现的位置，在主音 onset 之前插入倚音（每个约 45ms、依次紧挨、最后一个在主音 onset 收回），
# 力度取主音的 78%。主音 onset 和节拍网格一动不动（倚音抢的是前一个音的尾巴）。
# 幂等：每次合成都从 .base.mid（dolce 原始导出）重新派生，不在已插入过的 MIDI 上重复插。

def _base_mid_path(name):
    return os.path.join(RENDERS, name + '.base.mid')


def _ensure_base_mid(name):
    """dolce 原始 MIDI 的基线副本；没有就把当前 .mid 当基线（老渲染产物里从没插过倚音）。"""
    bp = _base_mid_path(name)
    mp = os.path.join(RENDERS, name + '.mid')
    if not os.path.exists(bp):
        if not os.path.exists(mp):
            return None
        try:
            shutil.copyfile(mp, bp)
        except OSError:
            return None
    return bp


def _mx_graces(mx_path):
    """MusicXML → (书写音高序列[不含倚音与休止], {主音下标: [倚音 MIDI 音高, ...]})。
    连续多个倚音（{3_2__}）按书写顺序列出；和弦音（<chord/>）跳过。"""
    try:
        root = ET.parse(mx_path).getroot()
        part = root.find('part')
    except Exception:
        return [], {}
    step_pc = {'C': 0, 'D': 2, 'E': 4, 'F': 5, 'G': 7, 'A': 9, 'B': 11}
    pitched, gmap, pending = [], {}, []
    for m in part.findall('measure'):
        for n in m.findall('note'):
            if n.find('chord') is not None:
                continue
            p = n.find('pitch')
            if n.find('grace') is not None:
                if p is not None:
                    pending.append(12 * (int(p.findtext('octave')) + 1) + step_pc[p.findtext('step')]
                                   + int(p.findtext('alter') or 0))
                continue
            if p is None:              # 休止符：不参与音高对齐；挂着的倚音丢掉（倚音后接休止很少见）
                pending = []
                continue
            idx = len(pitched)
            if pending:
                gmap[idx] = pending
                pending = []
            pitched.append(12 * (int(p.findtext('octave')) + 1) + step_pc[p.findtext('step')]
                           + int(p.findtext('alter') or 0))
    return pitched, gmap


def _apply_graces(mid_path, mx_path, grace_sec=0.045, vel_scale=0.78):
    """把倚音插入 MIDI（原地覆盖保存）。返回插入的倚音个数；对齐不可靠 / 没有倚音时返回 0 且不改文件。"""
    import mido
    if not os.path.exists(mx_path):
        return 0
    pitched, gmap = _mx_graces(mx_path)
    if not gmap or not pitched:
        return 0
    mid = mido.MidiFile(mid_path)
    tpb = mid.ticks_per_beat or 480
    tempo = 500000
    for tr in mid.tracks:
        found = False
        for m in tr:
            if m.type == 'set_tempo':
                tempo = m.tempo
                found = True
                break
        if found:
            break
    sec_per_tick = tempo / 1e6 / tpb
    d = max(6, int(round(grace_sec / sec_per_tick)))
    ti = next((i for i, tr in enumerate(mid.tracks) if any(m.type == 'note_on' for m in tr)), None)
    if ti is None:
        return 0
    # 展开成绝对 tick 事件，并给排序优先级：
    # 原 note_off(0) < 插入的倚音 note_off(1) < 元事件(1.5) < 插入的倚音 note_on(2) < 原 note_on(3)
    # （同一 tick 先停再起：主音 onset 处先收倚音再起主音；前一音末尾处先收前音再起倚音）
    abs_ev, notes, open_ = [], [], {}
    tick = 0
    for m in mid.tracks[ti]:
        tick += m.time
        if m.type == 'note_off' or (m.type == 'note_on' and m.velocity == 0):
            abs_ev.append((tick, 0, m))
        elif m.type == 'note_on':
            abs_ev.append((tick, 3, m))
        else:
            abs_ev.append((tick, 1.5, m))
        if m.type == 'note_on' and m.velocity > 0:
            open_.setdefault((m.channel, m.note), []).append((tick, m.velocity))
        elif m.type == 'note_off' or (m.type == 'note_on' and m.velocity == 0):
            q = open_.get((m.channel, m.note))
            if q:
                st, vel = q.pop(0)
                notes.append((st, m.note, vel, m.channel))
    notes.sort(key=lambda x: (x[0], x[1]))
    bb = [n[1] for n in notes]
    e2w = _align_seq(pitched, bb)
    matched = sum(1 for j in e2w if pitched[e2w[j]] == bb[j])
    if matched < max(1, int(len(bb) * 0.4)):
        return 0
    added = []
    for j, (st, pitch, vel, ch) in enumerate(notes):
        wi = e2w.get(j)
        if wi is None or wi not in gmap or pitched[wi] != pitch:
            continue
        gs = gmap[wi]
        k = len(gs)
        start = max(0, st - k * d)
        gv = max(45, min(100, int(round(vel * vel_scale))))
        for m_i, gp in enumerate(gs):
            on = start + m_i * d
            off = min(st, start + (m_i + 1) * d)
            if off <= on:
                continue
            added.append((on, 2, mido.Message('note_on', channel=ch, note=gp, velocity=gv)))
            added.append((off, 1, mido.Message('note_off', channel=ch, note=gp, velocity=0)))
    if not added:
        return 0
    evs = sorted(abs_ev + added, key=lambda x: (x[0], x[1]))
    newt = mido.MidiTrack()
    prev = 0
    for tk, pri, m in evs:
        newt.append(m.copy(time=tk - prev))
        prev = tk
    mid.tracks[ti] = newt
    mid.save(mid_path)
    return len(added) // 2

def _encode_mp3(name):
    wav = os.path.join(RENDERS, name + '.wav')
    try:
        run(['ffmpeg', '-y', '-v', 'error', '-i', wav, '-codec:a', 'libmp3lame', '-qscale:a', '2',
             os.path.join(RENDERS, name + '.mp3')], timeout=180)
    except Exception:
        pass


def _mid_to_audio(name, program=0, timeout=240, mp3=True, progress=None):
    """MIDI → WAV。fluidsynth 在容器 /tmp 里写再 cp 出来：避开 Docker 共享盘写入瓶颈（44s → 4s）。
    mp3=False 时 mp3 编码丢到后台线程（播放用 wav，不等它）。
    progress(pct, stage) 可选：上报合成/编码进度。"""
    mid = os.path.join(RENDERS, name + '.mid')
    if not os.path.exists(mid):
        return 'no midi'
    # 每次都从基线 MIDI（dolce 原始导出）重新派生：音色 / 力度 / 倚音都在派生时做，
    # 反复切音色不会在已插入倚音的 MIDI 上再插一遍。
    bp = _ensure_base_mid(name)
    if bp:
        try:
            shutil.copyfile(bp, mid)
        except OSError:
            pass
    try:
        _set_program(mid, 0 if program is None else program)   # program 0（钢琴）也要写回：原来 if program: 跳过 0，切回钢琴不生效
    except Exception as e:
        return 'program: ' + str(e)
    try:
        _apply_dynamics(mid)
    except Exception as e:
        return 'dynamics: ' + str(e)
    try:
        _apply_graces(mid, os.path.join(RENDERS, name + '.musicxml'))
    except Exception:
        pass
    if progress:
        progress(52, 'audio')
    inner = (f'fluidsynth -ni -g 1.35 -r 44100 {REVERB_OPTS} '
             f'-F /tmp/{name}.wav /ws/eval/sf2/MuseScore_General.sf2 /ws/atlas/renders/{name}.mid '
             f'&& cp /tmp/{name}.wav /ws/atlas/renders/{name}.wav')
    rc, out = run(['docker', 'run', '--rm', '--platform', 'linux/amd64',
                   '-v', ROOT + ':/ws', 'dolce-synth:1.0', 'sh', '-c', inner], timeout=timeout)
    if rc != 0:
        return out[-300:]
    if progress:
        progress(82, 'mp3' if mp3 else 'audio_done')
    if mp3:
        _encode_mp3(name)
        if progress:
            progress(94, 'mp3')
    else:
        threading.Thread(target=_encode_mp3, args=(name,), daemon=True).start()
    return None


def _text_path(name):
    """该曲的 123 文本路径：优先 edits/，还没人工改过的曲目（神话、荷塘月色F）退回首轮识别 out123/。
    以前 render_piece 写死 edits/<name>.123，这两首一渲染就 FileNotFoundError。"""
    ep = os.path.join(EDITS, name + '.123')
    if os.path.exists(ep):
        return ep
    op = os.path.join(OUT123, name + '.123')
    return op if os.path.exists(op) else ep


def _ver(name):
    """缓存版本号：123 文本 mtime + 乐器 program + 渲染产物 mtime（重渲染后 SVG 变化也要刷掉浏览器缓存）。"""
    ts = 0
    for ext in ('musicxml', 'jianpu.svg', 'mid', 'wav'):
        p = os.path.join(RENDERS, f'{name}.{ext}')
        if os.path.exists(p):
            ts = max(ts, int(os.path.getmtime(p)))
    return f"{int(os.path.getmtime(_text_path(name)))}_{get_instrument(name)}_{ts}"


def render_piece(name, program=None, progress=None):
    """对 edits/<name>.123 做全套导出，返回素材 url 与时间轴。progress(pct, stage) 可选。"""
    def pg(pct, stage):
        if progress:
            try:
                progress(pct, stage)
            except Exception:
                pass
    pg(2, 'prepare')
    if program is not None:
        program = set_instrument(name, program)
    else:
        program = get_instrument(name)

    R = '/ws/atlas/renders'
    s123 = '/ws/' + os.path.relpath(_text_path(name), ROOT).replace(os.sep, '/')

    # 注意：不删除旧五线谱分页文件。环境对删除有累计配额（同一 turn 内删到 50 个后再删
    # 会触发 [safe-delete] SAFE_DELETE_BULK_CONFIRM_REQUIRED，并直接中断当前请求/线程，
    # 表现为前端 ERR_EMPTY_RESPONSE 或任务永远卡在 running）。改为渲染后写清单
    # <name>.staff.json 记录本次产出的页（按 mtime ≥ 本次开始时间识别），旧的多余页留在盘上但不被引用。
    t_staff = time.time() - 1.0

    # 1) 文本 → MusicXML / 简谱 SVG / 五线谱 SVG / MIDI
    jobs = [
        ('musicxml', ['convert', s123, '-f', 'musicxml', '-o', f'{R}/{name}.musicxml'], 14, 'musicxml'),
        ('jianpu_svg', ['convert', s123, '--view=jianpu', '-o', f'{R}/{name}.jianpu.svg'], 26, 'jianpu'),
        ('staff_svg', ['convert', s123, '--view=staff', '-o', f'{R}/{name}.staff.svg'], 38, 'staff'),
        ('mid', ['convert', s123, '-o', f'{R}/{name}.mid'], 48, 'mid'),
    ]
    errs = []
    for key, args, pct, stage in jobs:
        cmd, env = _dolce(args)
        rc, out = run(cmd, timeout=240, env=env)
        if rc != 0:
            errs.append(f'{key}: {out[-200:]}')
        if key == 'staff_svg':
            _write_staff_manifest(name, t_staff)
        pg(pct, stage)

    # dolce 刚导出的 MIDI 存一份基线；_mid_to_audio 每次从它派生（音色/力度/倚音）
    _mid = os.path.join(RENDERS, name + '.mid')
    if os.path.exists(_mid):
        try:
            shutil.copyfile(_mid, _base_mid_path(name))
        except OSError:
            pass

    # 2) MIDI → WAV → MP3
    e = _mid_to_audio(name, program, progress=pg)
    if e:
        errs.append('wav: ' + e)
    pg(96, 'finish')

    qc = qc_musicxml(os.path.join(RENDERS, name + '.musicxml'), parse_header_file(name)['M'])
    tl = timeline(os.path.join(RENDERS, name + '.musicxml'), os.path.join(RENDERS, name + '.mid'),
                  os.path.join(RENDERS, name + '.jianpu.svg'))
    assets = _asset_urls(name, _ver(name))
    pg(100, 'done')
    return {'assets': assets, 'qc': qc, 'timeline': tl, 'errors': errs,
            'instrument': program}


def _staff_manifest_path(name):
    return os.path.join(RENDERS, name + '.staff.json')


def _staff_sort_key(p):
    m = re.search(r'\.staff(?:-(\d+))?\.svg$', os.path.basename(p))
    return int(m.group(1)) if (m and m.group(1)) else 0


def _write_staff_manifest(name, since):
    """记录本次渲染产出的五线谱页（mtime >= since 的 <name>.staff*.svg，按页号排序），不删任何旧文件。"""
    pages = [os.path.basename(f) for f in
             sorted(_glob.glob(os.path.join(RENDERS, name + '.staff*.svg')), key=_staff_sort_key)
             if os.path.getmtime(f) >= since]
    try:
        with open(_staff_manifest_path(name), 'w', encoding='utf-8') as f:
            json.dump({'pages': pages}, f, ensure_ascii=False)
    except OSError:
        pass
    return pages


def _staff_pages(name):
    """五线谱分页 SVG 文件：单页是 <名>.staff.svg，多页是 <名>.staff-1.svg, staff-2.svg …（按页号自然排序）。
    优先读渲染时写的 <名>.staff.json 清单（只含最近一次产出的页，避免页数变少时拼进旧页）；
    没有清单时退回按文件名 glob。"""
    mf = _staff_manifest_path(name)
    if os.path.exists(mf):
        try:
            pages = json.load(open(mf, encoding='utf-8')).get('pages') or []
            fs = [os.path.join(RENDERS, p) for p in pages]
            return [f for f in fs if os.path.exists(f)]
        except Exception:
            pass
    return sorted(_glob.glob(os.path.join(RENDERS, name + '.staff*.svg')), key=_staff_sort_key)


def _asset_urls(name, ver):
    """渲染产物的相对 URL。staff_svgs 为五线谱各页（按页号），staff_svg 保留第一页兼容旧字段。"""
    assets = {}
    for key, ext in (('musicxml', 'musicxml'), ('jianpu_svg', 'jianpu.svg'),
                     ('mid', 'mid'), ('wav', 'wav'), ('mp3', 'mp3')):
        p = os.path.join(RENDERS, f'{name}.{ext}')
        if os.path.exists(p):
            assets[key] = f'/media/atlas/renders/{name}.{ext}?v={ver}'
    staff = _staff_pages(name)
    if staff:
        urls = ['/media/atlas/renders/' + os.path.basename(f) + f'?v={ver}' for f in staff]
        assets['staff_svg'] = urls[0]
        assets['staff_svgs'] = urls
    return assets


def parse_header_file(name):
    return parse_header(open(_text_path(name), encoding='utf-8').read())


# ---------------------------------------------------------------- 多路识别择优
# 同一张图用几种预处理各认一遍，按“拍数质检异常最少”挑一份。
# 实测：一剪梅 base 21 处异常 → 锐化后 16 处；小小 base 57 处(拍号也认错) → 2 倍放大 27 处且拍号认对 3/4。
# 选优只在异常数严格变少时才替换（避免把本来对的曲子改坏）。

VARIANTS_DIR = os.path.join(ATLAS, 'variants')


def _build_variants(name, outdir):
    """写出预处理变体图，返回变体名列表（base 恒为第一个）。"""
    from PIL import Image, ImageFilter
    src = os.path.join(IMAGES, name + '.png')
    im = Image.open(src)
    if im.mode not in ('L', 'RGB'):
        im = im.convert('L')
    w, h = im.size
    imgs = {'base': im}
    imgs['sharp'] = im.filter(ImageFilter.UnsharpMask(radius=2, percent=150))
    if w < 1300 and w * 2 <= 3200:
        imgs['x2'] = im.resize((w * 2, h * 2), Image.Resampling.LANCZOS)
        imgs['sharp2x'] = imgs['x2'].filter(ImageFilter.UnsharpMask(radius=2, percent=150))
    if w * 1.5 <= 3200:      # 1.5 倍：介于原图和 2 倍之间，实测对白狐这类窄图更稳（x15 一路异常 9）
        imgs['x15'] = im.resize((int(w * 1.5), int(h * 1.5)), Image.Resampling.LANCZOS)
    if abs(w - 1400) > 120:
        s = 1400.0 / w
        imgs['a1400'] = im.resize((1400, max(1, int(round(h * s)))), Image.Resampling.LANCZOS)
    order = [k for k in ('base', 'sharp', 'x2', 'sharp2x', 'x15', 'a1400') if k in imgs]
    for k in order:
        imgs[k].save(os.path.join(outdir, f'{name}__{k}.png'))
    return order


def _score_123(p123, mx):
    """给一份 123 打分：拍数质检异常数（若拍号疑似认错，改用猜的拍号再算，代价 +1）。"""
    try:
        text = open(p123, encoding='utf-8').read()
    except Exception:
        return None
    hd = parse_header(text)
    q = qc_musicxml(mx, hd['M']) if os.path.exists(mx) else {'error': 'no musicxml'}
    if 'error' in q:
        return {'bad': 999, 'score': 999, 'error': q['error'], 'text': text,
                'meter': hd['M'], 'fix_meter': None, 'measures': 0, 'notes': 0}
    bad = len(q['bad'])
    score = bad
    fix = None
    if q.get('meter_guess'):
        q2 = qc_musicxml(mx, q['meter_guess'])
        if len(q2['bad']) + 1 < score:      # +1：改了拍号算一点代价，只略好一点就不改
            score = len(q2['bad']) + 1
            fix = q['meter_guess']
    return {'bad': bad, 'score': score, 'measures': q['measures'], 'notes': q['notes'],
            'meter': hd['M'], 'fix_meter': fix, 'text': text}


# ---------------------------------------------------------------- B：多路逐小节对齐 + 投票合并
# 思路（通用，不针对某一首曲子）：几路预处理各认一遍后，用 DP 把每路的小节单元对齐到
# 参考路（分数最低的一路），同一槽位上“合法读法”按票数合并：
#   合法 = 该读法换算出的拍数 == 标称拍（首小节允许弱起）；
#   合法者里票多胜，平票保参考路，再平票取路序靠前；没有合法读法时退化为多数票。
# 解析要点：多声部（V:1/V:2）按声部各自对齐，保持原结构；只有 x 的占位（dolce 多声部占位）忽略。

_B_DIRECTIVE = re.compile(r'^(%|\[P:|[A-Za-z][A-Za-z0-9_-]*:)')
_B_BARS = ('|', '||', '|:', ':|', '|]')


def parse_123_groups(text):
    """123 文本 → (header[不含 V:], groups[{voice, units[(bar_before, chunk, tail)], lyrics, end_line}], has_v)"""
    header, groups = [], []
    cur = None
    voice = 1
    has_v = False
    for raw in text.splitlines():
        s = raw.rstrip()
        if not s.strip():
            continue
        if s.startswith('w:'):
            if cur is not None:
                cur['lyrics'].append(s)
            else:
                header.append(s)
            continue
        if _B_DIRECTIVE.match(s):
            if s.startswith('V:'):
                has_v = True
                m = re.match(r'V:\s*(\d+)', s)
                voice = int(m.group(1)) if m else 1
            else:
                header.append(s)
            continue
        toks = [t for t in s.split() if t != 'x']   # x = 多声部占位，不是音符
        if not toks or all(t == '$' for t in toks):
            continue
        end_line = False
        units, pend_bar, buf = [], '', []
        for t in toks:
            if t == '$':
                end_line = True
                continue
            if t in _B_BARS:
                if buf:
                    units.append([pend_bar, ' '.join(buf), ''])
                    buf = []
                    pend_bar = t
                elif units:
                    units[-1][2] = (units[-1][2] + ' ' + t).strip()
                    pend_bar = ''
                else:
                    pend_bar = t
            else:
                buf.append(t)
        if buf:
            units.append([pend_bar, ' '.join(buf), ''])
        elif pend_bar and units:
            units[-1][2] = (units[-1][2] + ' ' + pend_bar).strip()
        cur = {'voice': voice, 'units': [tuple(u) for u in units if u[1]],
               'lyrics': [], 'end_line': end_line}
        if cur['units']:
            groups.append(cur)
    return header, groups, has_v


def _b_unit_str(u):
    return ' '.join(x for x in u if x)


def _b_align(ref, other, gap=0.32):
    """DP 全局对齐：other 的小节单元 → ref 的下标映射 {ref_idx: other_idx}；相似度 < 0.45 不认作同一小节。"""
    n, m = len(ref), len(other)
    if n == 0 or m == 0:
        return {}
    S = [[(1.0 if ref[i] == other[j] else difflib.SequenceMatcher(None, ref[i], other[j], autojunk=False).ratio())
          for j in range(m)] for i in range(n)]
    NEG = -1e9
    dp = [[NEG] * (m + 1) for _ in range(n + 1)]
    bt = [[0] * (m + 1) for _ in range(n + 1)]
    dp[0][0] = 0.0
    for i in range(1, n + 1):
        dp[i][0] = dp[i - 1][0] - gap
        bt[i][0] = 1
    for j in range(1, m + 1):
        dp[0][j] = dp[0][j - 1] - gap
        bt[0][j] = 2
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            best, b = dp[i - 1][j - 1] + (S[i - 1][j - 1] - 0.5), 0
            u = dp[i - 1][j] - gap
            l = dp[i][j - 1] - gap
            if u > best:
                best, b = u, 1
            if l > best:
                best, b = l, 2
            dp[i][j], bt[i][j] = best, b
    mp = {}
    i, j = n, m
    while i > 0 and j > 0:
        b = bt[i][j]
        if b == 0:
            if S[i - 1][j - 1] >= 0.45:
                mp[i - 1] = j - 1
            i -= 1
            j -= 1
        elif b == 1:
            i -= 1
        else:
            j -= 1
    return mp


def _mx_beats(mx_path):
    """MusicXML 第一部分每个小节的拍数列表。"""
    try:
        root = ET.parse(mx_path).getroot()
        part = root.find('part')
    except Exception:
        return []
    div, out = 1, []
    for m in part.findall('measure'):
        at = m.find('attributes')
        if at is not None and at.find('divisions') is not None:
            div = int(at.find('divisions').text)
        out.append(sum(int(n.findtext('duration') or 0) for n in m.findall('note')) / div)
    return out


def merge_123(cands):
    """cands: [{variant, text, beats, score, order}] → {text, stats, ref, nominal}。"""
    parsed = []
    for idx, c in enumerate(cands):
        h, g, has_v = parse_123_groups(c['text'])
        items = [(gr['voice'], u) for gr in g for u in gr['units']]
        units = [_b_unit_str(u) for _, u in items]
        voices = [v for v, _ in items]
        beats = c.get('beats') or []
        parsed.append({'variant': c['variant'], 'score': c.get('score', 999), 'order': c.get('order', idx),
                       'header': h, 'groups': g, 'units': units, 'voices': voices,
                       'beats': list(beats) if len(beats) == len(units) else None, 'has_v': has_v})
    parsed.sort(key=lambda x: (x['score'], x['order']))
    ref = parsed[0]
    n = len(ref['units'])
    vids = sorted(set(ref['voices']))

    def vidx(voices, v):
        return [i for i, x in enumerate(voices) if x == v]

    rev = [dict() for _ in range(n)]      # slot → {variant: 该路下标}
    for i in range(n):
        rev[i][ref['variant']] = i
    for c in parsed:
        if c is ref:
            continue
        for v in vids:
            ri, ci = vidx(ref['voices'], v), vidx(c['voices'], v)
            if not ci:
                continue
            mp = _b_align([ref['units'][k] for k in ri], [c['units'][k] for k in ci])
            for a, b in mp.items():
                rev[ri[a]][c['variant']] = ci[b]

    # 标称拍：头部 M: 优先；若参考路各小节拍数众数与 M: 明显不符（拍号读错），以众数为准
    meter = None
    for line in ref['header']:
        if line.startswith('M:'):
            meter = line[2:].strip()
    nominal = meter_beats(meter) if meter else None
    if ref['beats']:
        cnt = Counter(round(b * 4) / 4 for b in ref['beats'])
        mode_b, mode_n = cnt.most_common(1)[0]
        if mode_n >= max(2, int(0.4 * len(ref['beats']))) and (nominal is None or abs(mode_b - nominal) > 1e-6):
            nominal = mode_b

    var_order = {c['variant']: k for k, c in enumerate(parsed)}
    slot_choice = [None] * n
    stats = {'slots': n, 'replaced': 0, 'no_valid': 0, 'pickup': 0, 'default': 0}
    for i in range(n):
        votes = {}
        for c in parsed:
            ci = rev[i].get(c['variant'])
            if ci is None:
                continue
            u = c['units'][ci]
            r = votes.setdefault(u, {'n': 0, 'vars': [], 'beats': None, 'ref': (c is ref)})
            r['n'] += 1
            r['vars'].append(c['variant'])
            if c['beats'] is not None:
                b = c['beats'][ci]
                r['beats'] = b if r['beats'] is None else max(r['beats'], b)
        for u, r in votes.items():
            b = r['beats']
            if nominal is None or b is None:
                r['ok'] = None
            elif abs(b - nominal) < 1e-6:
                r['ok'] = True
            elif i == 0 and 0 < b < nominal:
                r['ok'] = True          # 弱起
                stats['pickup'] += 1
            else:
                r['ok'] = False
        valid = [u for u, r in votes.items() if r['ok'] is True]
        refu = ref['units'][i]
        if valid:
            # 弱起首小节：若参考路合法且所有合法读法拍数相同（都是弱起），保参考路
            if i == 0 and votes[refu]['ok'] is True and all(
                    abs((votes[u]['beats'] or 0) - (votes[refu]['beats'] or 0)) < 1e-6 for u in valid):
                ch = refu
            else:
                ch = sorted(valid, key=lambda u: (votes[u]['n'], 1 if votes[u]['ref'] else 0,
                                                  -min(var_order[v] for v in votes[u]['vars'])), reverse=True)[0]
        else:
            mx = max(r['n'] for r in votes.values())
            top = [u for u, r in votes.items() if r['n'] == mx]
            stats['no_valid'] += 1
            ch = refu if refu in top else min(top, key=lambda u: min(var_order[v] for v in votes[u]['vars']))
        if nominal is None:
            stats['default'] += 1
        if ch != refu:
            stats['replaced'] += 1
        slot_choice[i] = ch

    out_lines = list(ref['header'])
    k, cur_v = 0, None
    for g in ref['groups']:
        cnt = len(g['units'])
        us = slot_choice[k:k + cnt]
        k += cnt
        if ref['has_v'] and g['voice'] != cur_v:
            out_lines.append('V:%d' % g['voice'])
            cur_v = g['voice']
        line = ' '.join(us)
        if g['end_line']:
            line += ' $'
        out_lines.append(line)
        out_lines.extend(g['lyrics'])
    return {'text': '\n'.join(out_lines) + '\n', 'stats': stats, 'ref': ref['variant'], 'nominal': nominal}


# ---------------------------------------------------------------- C：唯一解拍数自动修复（低误伤）
# 纯 Python 按 123 语法算每小节拍数（与 dolce 的 MusicXML 逐小节比对：3824 个可解析小节 0 误差）。
# 只对「拍数不合法」的小节枚举单 token 时值标记改动（加/去一个 _ . -），
# 只改一个 token 后恰好合法且结果唯一时才采用；多个候选解 → 有歧义 → 不改。
# 含三连音 `3:`、未知符号 `X` 等无法解析的小节直接跳过；无 M: 拍号不修。

_C_GRACE = re.compile(r'\{[^}]*\}')
_C_QUOTED = re.compile(r'"[^"]*"')
_C_CTRL = re.compile(r'![^!]*!')
_C_TOK = re.compile(r"^(?P<head>[(\[]*(?:[#b=]*)([0-7])[',]*)(?P<mods>[_\.\-]*)(?P<tail>[)\]]*)$")
_C_BARS = _B_BARS


def _c_merge_braces(tokens):
    """{...} 内的 token 并成一个（grace group 不计时值）。"""
    out, depth = [], 0
    for t in tokens:
        if depth > 0:
            out[-1] += ' ' + t
        else:
            out.append(t)
        depth += t.count('{') - t.count('}')
        if depth < 0:
            depth = 0
    return out


def _c_tok_parts(tok):
    """token → {head, u, d, k, tail, empty, decor}；无法解析返回 None。"""
    if ':' in tok or 'X' in tok:
        return None
    body = _C_QUOTED.sub('', tok)
    body = _C_GRACE.sub('', body)
    body = _C_CTRL.sub('', body).strip()
    if body == '' or body in _C_BARS or body in ('$', 'x') or re.match(r'^\[\d+$', body):
        return {'empty': True}      # [1 [2 [3… 是反复房子记号，不计时值
    m = _C_TOK.match(body)
    if not m:
        return None
    mods = m.group('mods')
    return {'head': m.group('head'), 'tail': m.group('tail'), 'mods': mods,
            'u': mods.count('_'), 'd': mods.count('.'), 'k': mods.count('-'),
            'decor': tok != body}


def _c_tok_beats(p):
    if p is None:
        return None
    if p.get('empty'):
        return 0.0
    base = 0.5 ** p['u']
    if p['d']:
        base *= (2 - 0.5 ** p['d'])
    return base + p['k']


def _c_unit_beats(tokens):
    tot = 0.0
    for t in tokens:
        v = _c_tok_beats(_c_tok_parts(t))
        if v is None:
            return None
        tot += v
    return tot


def _c_split_units(tokens):
    """一行 token → 小节单元列表（单元含小节线 token；`$` 忽略）。"""
    units, cur, has_note = [], [], False
    for t in tokens:
        if t == '$':
            continue
        if t in _C_BARS:
            if has_note:
                cur.append(t)
                units.append(cur)
                cur, has_note = [], False
            elif units:
                units[-1].append(t)
            else:
                cur = [t]
        else:
            cur.append(t)
            has_note = True
    if has_note:
        units.append(cur)
    return units


def _c_token_edits(tok):
    """单 token 时值标记单步改动 → [(新 token, 说明)]。规范顺序：_ 附点 -"""
    p = _c_tok_parts(tok)
    if p is None or p.get('empty') or p.get('decor'):
        return []
    head, tail, u, d, k = p['head'], p['tail'], p['u'], p['d'], p['k']

    def build(uu, dd, kk):
        return head + '_' * uu + '.' * dd + '-' * kk + tail

    out = []
    if u < 3:
        out.append((build(u + 1, d, k), '加一拍线 _'))
    if u > 0:
        out.append((build(u - 1, d, k), '去一拍线 _'))
    if d == 0:
        out.append((build(u, 1, k), '加附点 .'))
    elif d == 1:
        out.append((build(u, 0, k), '去附点 .'))
    if d == 0:
        out.append((build(u, d, k + 1), '加延时线 -'))
    if k > 0:
        out.append((build(u, d, k - 1), '去延时线 -'))
    return out


def autofix_123(text):
    """唯一解拍数自动修复。返回 {text, fixes[], ambiguous, unparsed, bad_before, bad_left, units, nominal}。"""
    lines = text.split('\n')
    meter = None
    for l in lines:
        if l.startswith('M:'):
            meter = l[2:].strip()
            break
    nominal = meter_beats(meter) if meter else None
    if not nominal:
        return {'text': text, 'fixes': [], 'ambiguous': 0, 'unparsed': 0, 'bad_left': 0, 'error': 'no meter'}

    music = []      # (line_idx, [unit_tokens])
    for li, raw in enumerate(lines):
        s = raw.strip()
        if not s or s.startswith('w:') or _B_DIRECTIVE.match(s):
            continue
        units = _c_split_units(_c_merge_braces(s.split()))
        if units:
            music.append((li, units))
    flat = []       # (line_idx, pos_in_line, unit_tokens, beats)；纯 x 占位单元（多声部占位）不参与
    for li, units in music:
        for ui, ut in enumerate(units):
            if all((t in _C_BARS) or t == 'x' for t in ut):
                continue
            flat.append((li, ui, ut, _c_unit_beats(ut)))
    n = len(flat)
    if n == 0:
        return {'text': text, 'fixes': [], 'ambiguous': 0, 'unparsed': 0, 'bad_left': 0, 'error': 'no units'}

    def is_pickup(bb):
        return bb is not None and 0 < bb < nominal - 1e-9

    b0 = flat[0][3]
    pickup = b0 if is_pickup(b0) else None
    bad_idx, unparsed = [], 0
    for i, (li, ui, ut, bb) in enumerate(flat):
        if bb is None:
            unparsed += 1
            continue
        if abs(bb - nominal) < 1e-6:
            continue
        if i == 0 and is_pickup(bb):
            continue
        if i == n - 1 and pickup is not None and abs(bb - (nominal - pickup)) < 1e-6:
            continue
        bad_idx.append(i)

    fixes, ambiguous = [], 0
    for i in bad_idx:
        li, ui, ut, bb = flat[i]
        if i == 0:
            targets = {nominal}
        elif i == n - 1 and pickup is not None:
            targets = {nominal, nominal - pickup}
        else:
            targets = {nominal}
        cands = {}
        for ti, tok in enumerate(ut):
            for nt, desc in _c_token_edits(tok):
                new_ut = list(ut)
                new_ut[ti] = nt
                nb = _c_unit_beats(new_ut)
                if nb is not None and any(abs(nb - t) < 1e-6 for t in targets):
                    cands.setdefault(' '.join(new_ut), (nt, ti, desc, nb))
        if len(cands) == 1:
            key, (nt, ti, desc, nb) = next(iter(cands.items()))
            fixes.append({'unit': i, 'line': li, 'pos': ui, 'old_tok': ut[ti], 'new_tok': nt,
                          'desc': desc, 'old_beats': round(bb, 3), 'new_beats': round(nb, 3),
                          'old_unit': ' '.join(ut), 'new_unit': key})
        elif len(cands) > 1:
            ambiguous += 1

    # 重建文本：只改被修复的小节所在行，其余逐字保留
    by_line = {}
    for f in fixes:
        by_line.setdefault(f['line'], {})[f['pos']] = f
    out = list(lines)
    for li, posmap in by_line.items():
        li_units = next(u for (l2, u) in music if l2 == li)
        new_units = [posmap[ui]['new_unit'] if ui in posmap else ' '.join(ut)
                     for ui, ut in enumerate(li_units)]
        s = ' '.join(new_units)
        if lines[li].rstrip().endswith('$'):
            s += ' $'
        out[li] = s

    # 修完重算剩余坏小节（用改后的拍数，首尾弱起关系可能变化）
    fixed = {f['unit']: f['new_beats'] for f in fixes}
    beats2 = [fixed.get(i, flat[i][3]) for i in range(n)]
    pickup2 = beats2[0] if is_pickup(beats2[0]) else None
    bad_left = 0
    for i, bb in enumerate(beats2):
        if bb is None:
            continue
        if abs(bb - nominal) < 1e-6 or (i == 0 and is_pickup(bb)):
            continue
        if i == n - 1 and pickup2 is not None and abs(bb - (nominal - pickup2)) < 1e-6:
            continue
        bad_left += 1
    return {'text': '\n'.join(out), 'fixes': fixes, 'ambiguous': ambiguous, 'unparsed': unparsed,
            'bad_before': len(bad_idx), 'bad_left': bad_left, 'units': n, 'nominal': nominal}


def recheck_piece(name, current_text=None):
    """多路识别，返回 {results, best, improved}；不写 edits，由前端决定是否采用。"""
    vdir = os.path.join(VARIANTS_DIR, name)
    # 注意：这里不做任何删除（既不 shutil.rmtree(vdir)，也不 os.remove 残留的 __fx_*）。
    # 环境的删除保护是累计计数的：同一 turn 内删到 50 个文件后，再删一个就打印
    # [safe-delete] SAFE_DELETE_BULK_CONFIRM_REQUIRED 并直接中断当前请求/工作线程 —— 前端表现为
    # ERR_EMPTY_RESPONSE（没有响应体也没有 traceback），渲染任务则永远卡在 running。
    # 变体名只由原图尺寸决定，同名覆盖即可；上一轮留下的 __fx_* 会被本轮 convert 一并处理但
    # 不参与下面的打分列表（只评本轮 fx_files 里的），所以不需要清理。
    indir = os.path.join(vdir, 'in')
    outd = os.path.join(vdir, 'out')
    mxd = os.path.join(vdir, 'mx')
    for d in (indir, outd, mxd):
        os.makedirs(d, exist_ok=True)
    variants = _build_variants(name, indir)
    rel = f'/ws/atlas/variants/{name}'
    cmd, env = _dolce(['omr', f'{rel}/in', '-f', '123', '-o', f'{rel}/out'])
    rc, out = run(cmd, timeout=900, env=env)
    if rc != 0:
        return {'error': '识别失败：' + out[-300:], 'results': []}
    cmd, env = _dolce(['convert', f'{rel}/out', '-f', 'musicxml', '-o', f'{rel}/mx'])
    run(cmd, timeout=300, env=env)

    results = []
    for v in variants:
        s = _score_123(os.path.join(outd, f'{name}__{v}.123'), os.path.join(mxd, f'{name}__{v}.musicxml'))
        if s is None:
            continue
        s['variant'] = v
        results.append(s)
    if not results:
        return {'error': '没有产出任何变体结果', 'results': []}

    # 当前编辑区文本的分数（拿同一把尺子量，保证“没有更好就不替换”）
    cur_score = None
    if current_text is not None:
        with open(os.path.join(outd, '__current.123'), 'w', encoding='utf-8') as f:
            f.write(current_text)
        cmd, env = _dolce(['convert', f'{rel}/out/__current.123', '-f', 'musicxml', '-o', f'{rel}/mx/__current.musicxml'])
        run(cmd, timeout=300, env=env)
        cs = _score_123(os.path.join(outd, '__current.123'), os.path.join(mxd, '__current.musicxml'))
        cur_score = cs['score'] if cs else None

    # ---- B：多路逐小节对齐 + 投票合并，产出“合并”候选；与单路用同一把尺子打分
    #      同分时 min() 取先出现的单路（合并排最后）→ 没有严格更好就不采用合并结果。
    cands = []
    for k, r in enumerate(results):
        beats = _mx_beats(os.path.join(mxd, f'{name}__{r["variant"]}.musicxml'))
        cands.append({'variant': r['variant'], 'text': r['text'], 'beats': beats,
                      'score': r['score'], 'order': k})
    merged_stats = None
    try:
        mg = merge_123(cands)
        mp = os.path.join(outd, '__merged.123')
        with open(mp, 'w', encoding='utf-8') as f:
            f.write(mg['text'])
        cmd, env = _dolce(['convert', f'{rel}/out/__merged.123', '-f', 'musicxml', '-o', f'{rel}/mx/__merged.musicxml'])
        run(cmd, timeout=300, env=env)
        ms = _score_123(mp, os.path.join(mxd, '__merged.musicxml'))
        merged_stats = dict(mg['stats'], ref=mg['ref'], nominal=mg['nominal'])
        if ms and ms.get('score', 999) < 999:
            ms['variant'] = '合并'
            results.append(ms)
        else:
            merged_stats['error'] = (ms or {}).get('error', '打分失败')
    except Exception as e:
        merged_stats = {'error': str(e)}

    # ---- C：自动修拍数也作为候选：对上面每一路（含「合并」）各跑一次唯一解修复，
    #      只在确实有修复时才参与打分；同分保留原候选（修复候选排最后）。
    fx_summary = []
    try:
        src_results = list(results)
        fx_files = []
        for k, r in enumerate(src_results):
            fr = autofix_123(r['text'])
            if fr.get('fixes'):
                p = os.path.join(outd, f'__fx_{k}.123')
                with open(p, 'w', encoding='utf-8') as f:
                    f.write(fr['text'])
                fx_files.append((p, r['variant'], len(fr['fixes']), fr))
        if fx_files:
            cmd, env = _dolce(['convert', f'{rel}/out', '-f', 'musicxml', '-o', f'{rel}/mx'])
            run(cmd, timeout=300, env=env)
            for p, var, nfix, fr in fx_files:
                stem = os.path.basename(p)[:-4]
                fx = _score_123(p, os.path.join(mxd, stem + '.musicxml'))
                if fx and fx.get('score', 999) < 999:
                    fx['variant'] = var + '+修拍'
                    fx['fixes'] = nfix
                    results.append(fx)
                    fx_summary.append({'variant': fx['variant'], 'fixes': nfix, 'score': fx['score'],
                                       'ambiguous': fr.get('ambiguous', 0)})
    except Exception as e:
        fx_summary.append({'error': str(e)})

    best = min(results, key=lambda r: r['score'])
    base = next((r for r in results if r['variant'] == 'base'), results[0])
    ref = cur_score if cur_score is not None else base['score']
    improved = best['score'] < ref
    btxt = best['text']
    if best['fix_meter']:
        btxt = re.sub(r'(?m)^M:.*$', 'M:' + best['fix_meter'], btxt, count=1)
    keys = ('variant', 'bad', 'score', 'measures', 'notes', 'meter', 'fix_meter', 'fixes')
    return {'results': [{k: r[k] for k in keys if k in r} for r in results],
            'best': {'variant': best['variant'], 'score': best['score'], 'bad': best['bad'],
                     'text': btxt, 'fix_meter': best['fix_meter'], 'fixes': best.get('fixes')},
            'merged': merged_stats, 'autofix': fx_summary,
            'base_score': base['score'], 'current_score': ref, 'improved': improved}


def piece_names():
    imgs = {f[:-4] for f in os.listdir(IMAGES) if f.endswith('.png')} if os.path.isdir(IMAGES) else set()
    rec = {f[:-4] for f in os.listdir(OUT123) if f.endswith('.123')} if os.path.isdir(OUT123) else set()
    return sorted(imgs | rec)


# ---------------------------------------------------------------- 路由

@app.get('/')
def index():
    return send_from_directory(os.path.join(BASE, 'static'), 'index.html')


@app.get('/media/<path:rel>')
def media(rel):
    full = os.path.abspath(os.path.join(ROOT, rel))
    if not full.startswith(ROOT + os.sep):
        abort(403)
    return send_from_directory(os.path.dirname(full), os.path.basename(full))


@app.get('/api/pieces')
def api_pieces():
    out = []
    for n in piece_names():
        out.append({
            'name': n,
            'image': f'/media/atlas/images/{n}.png',
            'has_123': os.path.exists(os.path.join(OUT123, n + '.123')),
            'edited': os.path.exists(os.path.join(EDITS, n + '.123')),
        })
    return jsonify(out)


@app.get('/api/piece/<name>')
def api_piece(name):
    if name not in piece_names():
        abort(404)
    tp = _text_path(name)          # edits/ 或 out123/（神话、荷塘月色F 没有 edits 文件，不能直接 getmtime(ep)）
    text = open(tp, encoding='utf-8').read() if os.path.exists(tp) else ''

    header = parse_header(text)
    mx = os.path.join(RENDERS, name + '.musicxml')
    res = None
    if os.path.exists(mx) and os.path.exists(tp) and os.path.getmtime(mx) >= os.path.getmtime(tp):
        qc = qc_musicxml(mx, header['M'])
        tl = timeline(mx, os.path.join(RENDERS, name + '.mid'), os.path.join(RENDERS, name + '.jianpu.svg'))
        assets = _asset_urls(name, _ver(name))
        res = {'assets': assets, 'qc': qc, 'timeline': tl, 'errors': [],
               'instrument': get_instrument(name)}
    return jsonify({'name': name, 'text': text, 'header': header,
                    'image': f'/media/atlas/images/{name}.png',
                    'instrument': get_instrument(name), 'render': res})


@app.post('/api/piece/<name>/render')
def api_render(name):
    if name not in piece_names():
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    text = data.get('text')
    if text is not None:
        with open(os.path.join(EDITS, name + '.123'), 'w', encoding='utf-8') as f:
            f.write(text)
    program = data.get('instrument')
    res = render_piece(name, program if program is not None else None)
    return jsonify({'ok': not res['errors'], **res, 'header': parse_header_file(name)})


# ---------------------------------------------------------------- 异步渲染任务（全屏进度用）
JOBS = {}
JOBS_LOCK = threading.Lock()


def start_render_job(name, text=None, program=None):
    """写入（可选保存文本）后后台跑 render_piece，进度写入 JOBS[jid]；前端轮询 /api/jobs/<jid>。"""
    if text is not None:
        with open(os.path.join(EDITS, name + '.123'), 'w', encoding='utf-8') as f:
            f.write(text)
    jid = uuid.uuid4().hex[:12]
    job = {'id': jid, 'name': name, 'status': 'running', 'pct': 0, 'stage': 'prepare',
           't0': time.time()}
    with JOBS_LOCK:
        JOBS[jid] = job
        # 只保留最近 40 个任务记录
        if len(JOBS) > 60:
            for k in sorted(JOBS, key=lambda k: JOBS[k]['t0'])[:20]:
                JOBS.pop(k, None)

    def work():
        def cb(pct, stage):
            with JOBS_LOCK:
                job['pct'] = pct
                job['stage'] = stage
        try:
            res = render_piece(name, program, progress=cb)
            with JOBS_LOCK:
                job.update(status='done', pct=100, stage='done',
                           result={'ok': not res['errors'], **res, 'header': parse_header_file(name)})
        except Exception as e:
            with JOBS_LOCK:
                job.update(status='error', error=str(e))
    threading.Thread(target=work, daemon=True).start()
    return jid


@app.post('/api/piece/<name>/render_job')
def api_render_job(name):
    if name not in piece_names():
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    jid = start_render_job(name, data.get('text'), data.get('instrument'))
    return jsonify({'job': jid})


@app.get('/api/jobs/<jid>')
def api_job(jid):
    with JOBS_LOCK:
        job = JOBS.get(jid)
        job = dict(job) if job else None
    if not job:
        return jsonify({'error': 'no such job'}), 404
    return jsonify(job)


@app.post('/api/piece/<name>/audio')
def api_audio(name):
    """只换乐器/重渲染音频（不重跑 dolce convert），几秒出结果。"""
    if name not in piece_names():
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    program = set_instrument(name, data.get('instrument', 0))
    e = _mid_to_audio(name, program, mp3=False)
    return jsonify({'ok': e is None, 'error': e, 'instrument': program,
                    'assets': _asset_urls(name, _ver(name))})


@app.post('/api/piece/<name>/recheck')
def api_recheck(name):
    """多路重识别（几种预处理各认一遍，按质检挑最好的一路）。只识别不改文件，返回最优文本给前端。"""
    if name not in piece_names():
        abort(404)
    if not os.path.exists(os.path.join(IMAGES, name + '.png')):
        return jsonify({'error': '没有原图，无法重识别', 'results': []})
    data = request.get_json(force=True, silent=True) or {}
    return jsonify(recheck_piece(name, data.get('text')))


# ---------------------------------------------------------------- 上传新曲谱 + 首次识别

_BAD_NAME_CHARS = set('/\\:*?"<>|') | {chr(c) for c in range(32)}


def _safe_piece_name(name):
    """曲名（= 文件名主干）校验：不允许路径分隔符 / 控制字符 / 首尾点，长度 ≤ 60。返回 (name, None) 或 (None, 错误)。"""
    name = (name or '').strip()
    if not name:
        return None, '曲名不能为空'
    if len(name) > UPLOAD_NAME_MAX:
        return None, '曲名太长（最多 %d 个字符）' % UPLOAD_NAME_MAX
    if name.startswith('.') or name.endswith('.'):
        return None, '曲名不能以点开头或结尾'
    if any(ch in _BAD_NAME_CHARS for ch in name):
        return None, '曲名不能包含 / \\ : * ? " < > | 或控制字符'
    return name, None


@app.post('/api/upload')
def api_upload():
    """上传一张简谱图片 → 存为 atlas/images/<曲名>.png。
    只存图不识别；识别走 POST /api/piece/<曲名>/recognize（结果写 atlas/out123/，渲染产物在 atlas/renders/）。
    不删除任何文件；同名曲目直接拒绝，不覆盖。"""
    f = request.files.get('file')
    if f is None or not f.filename:
        return jsonify({'error': '没有收到文件'}), 400
    # 客户端显式传了 name 就严格按它来（空串也报错）；没传才退回文件名主干
    if 'name' in request.form:
        raw = request.form.get('name')
    else:
        raw = os.path.splitext(os.path.basename(f.filename))[0]
    name, err = _safe_piece_name(raw)
    if err:
        return jsonify({'error': err}), 400
    data = f.read(UPLOAD_MAX_BYTES + 1)
    if len(data) > UPLOAD_MAX_BYTES:
        return jsonify({'error': '图片太大（上限 25 MB）'}), 400
    dst = os.path.join(IMAGES, name + '.png')
    if os.path.exists(dst):
        return jsonify({'error': '已存在同名曲目「%s」，请换一个曲名' % name}), 409
    import io
    from PIL import Image, ImageOps
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
        im = ImageOps.exif_transpose(im)          # 手机照片按 EXIF 方向摆正
    except Exception as e:
        return jsonify({'error': '不是可识别的图片：' + str(e)[:120]}), 400
    if im.mode not in ('L', 'RGB'):
        im = im.convert('RGB')
    w, h = im.size
    side = max(w, h)
    scaled = False
    if side > UPLOAD_MAX_SIDE:
        s = UPLOAD_MAX_SIDE / float(side)
        im = im.resize((max(1, int(round(w * s))), max(1, int(round(h * s)))), Image.Resampling.LANCZOS)
        scaled = True
    os.makedirs(IMAGES, exist_ok=True)
    im.save(dst)
    return jsonify({'ok': True, 'name': name, 'image': '/media/atlas/images/%s.png' % name,
                    'size': [im.size[0], im.size[1]], 'scaled': scaled,
                    'saved': os.path.relpath(dst, ROOT)})


@app.post('/api/piece/<name>/recognize')
def api_recognize(name):
    """首次识别（上传新曲后）：多路识别 + 投票合并 + 唯一解修拍，取质检最优写入 atlas/out123/<曲名>.123。
    已有人工校对文本（edits/）时拒绝，避免覆盖人工结果——那种情况请用「多路重识别」（只在更优时替换）。"""
    if name not in piece_names():
        abort(404)
    if not os.path.exists(os.path.join(IMAGES, name + '.png')):
        return jsonify({'error': '没有原图，无法识别'}), 400
    if os.path.exists(os.path.join(EDITS, name + '.123')):
        return jsonify({'error': '这首已有人工校对的文本，为避免覆盖请用「多路重识别」'}), 409
    r = recheck_piece(name, None)
    if r.get('error'):
        return jsonify(r), 500
    best = r['best']
    os.makedirs(OUT123, exist_ok=True)
    out = os.path.join(OUT123, name + '.123')
    with open(out, 'w', encoding='utf-8') as f:
        f.write(best['text'])
    return jsonify({'ok': True, 'name': name, 'written': os.path.relpath(out, ROOT),
                    'results': r['results'],
                    'best': {k: best[k] for k in ('variant', 'score', 'bad', 'fix_meter', 'fixes') if k in best},
                    'merged': r.get('merged'), 'autofix': r.get('autofix')})


AUTOFIX_DIR = os.path.join(ATLAS, 'autofix')
AUTOFIX_LOG = os.path.join(ATLAS, 'autofix_log.json')


def _autofix_log_append(name, entry):
    try:
        log = json.load(open(AUTOFIX_LOG, encoding='utf-8')) if os.path.exists(AUTOFIX_LOG) else []
    except Exception:
        log = []
    log.append(entry)
    with open(AUTOFIX_LOG, 'w', encoding='utf-8') as f:
        json.dump(log, f, ensure_ascii=False, indent=1)


@app.post('/api/piece/<name>/autofix')
def api_autofix(name):
    """唯一解拍数自动修复：先只预览（apply=false）；apply=true 时备份原文本并记日志（可撤销）。"""
    if name not in piece_names():
        abort(404)
    data = request.get_json(force=True, silent=True) or {}
    text = data.get('text')
    if text is None:
        ep = os.path.join(EDITS, name + '.123')
        op = os.path.join(OUT123, name + '.123')
        text = open(ep if os.path.exists(ep) else op, encoding='utf-8').read() if os.path.exists(ep) or os.path.exists(op) else ''
    r = autofix_123(text)
    if data.get('apply') and r.get('fixes'):
        import time as _time
        os.makedirs(AUTOFIX_DIR, exist_ok=True)
        ts = _time.strftime('%Y%m%d-%H%M%S')
        bak = os.path.join(AUTOFIX_DIR, f'{name}__{ts}.123')
        with open(bak, 'w', encoding='utf-8') as f:
            f.write(text)
        r['backup'] = os.path.relpath(bak, ROOT)
        _autofix_log_append(name, {'name': name, 'ts': ts, 'backup': r['backup'], 'fixes': r['fixes'],
                                   'ambiguous': r['ambiguous'], 'bad_before': r.get('bad_before'),
                                   'bad_left': r['bad_left']})
    return jsonify(r)


@app.get('/api/piece/<name>/autofix/log')
def api_autofix_log(name):
    try:
        log = json.load(open(AUTOFIX_LOG, encoding='utf-8')) if os.path.exists(AUTOFIX_LOG) else []
    except Exception:
        log = []
    return jsonify([e for e in log if e.get('name') == name])


if __name__ == '__main__':
    app.run(host='127.0.0.1', port=5050, debug=False)
