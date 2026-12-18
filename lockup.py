# -*- coding: utf-8 -*-
"""IPO 락업(의무보유) 해제 대시보드 빌더.

  1) 38커뮤니케이션 신규상장 목록 → 대상 종목 (스팩·리츠 제외)
  2) OpenDART: 최종 투자설명서(주주별 매각제한표) + 증권발행실적보고서(기관 확약 배정표) 파싱
  3) 네이버 일봉(종목·KOSDAQ·KOSPI)
  4) 해제 이벤트 + 이벤트 스터디(지수 대비 초과수익률)
  5) template.html 에 데이터를 넣어 out/index.html

환경변수 DART_KEY 로 DART 를 갱신한다(없으면 저장된 파싱 결과만 쓰고 주가·HTML 은 갱신). 상태(파싱 결과)는 state/lockup.json 에 누적하고,
없으면 seed/lockup.json 에서 시작한다. 이미 파싱이 끝난 상장 종목은 DART 를 다시 부르지 않는다.
"""
import os, io, re, sys, json, time, html, shutil, zipfile, calendar, bisect, datetime as dt
import requests, urllib3

urllib3.disable_warnings()
ROOT = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(ROOT, 'state', 'lockup.json')
SEED = os.path.join(ROOT, 'seed', 'lockup.json')
OUT = os.path.join(ROOT, 'out', 'index.html')
FROM = '2025-07-01'                    # 대상 상장일 시작
_RAW = os.environ.get('DART_KEY', '').strip()
_M = re.search(r'(?<![0-9A-Za-z])[0-9a-fA-F]{40}(?![0-9A-Za-z])', _RAW)
KEY = _M.group(0) if _M else _RAW      # 따옴표·'DART_API_KEY=' 가 같이 붙어 들어와도 키만 쓴다
S = requests.Session(); S.verify = False
S.headers['User-Agent'] = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36'
log = lambda *a: print(*a, flush=True)


def get(url, retries=4, **kw):
    for i in range(retries):
        try:
            r = S.get(url, timeout=40, **kw)
            if r.status_code == 200: return r
        except Exception as e:
            if i == retries - 1: raise
        time.sleep(1.5 * (i + 1))
    raise RuntimeError('HTTP 실패 ' + url)


# ── DART 원문 표 파서 ────────────────────────────────────────────────────────
TAG = re.compile(r'<[^>]+>')
CELL = re.compile(r'<(T[EHD])\b([^>]*)>(.*?)</\1>', re.S | re.I)
ROW = re.compile(r'<TR\b[^>]*>(.*?)</TR>', re.S | re.I)
TBL = re.compile(r'<TABLE(?=[\s>])[^>]*>(.*?)</TABLE>', re.S | re.I)
ATTR = re.compile(r'(\w+)="([^"]*)"')


def txt(s):
    s = re.sub(r'<BR\s*/?>', ' ', s, flags=re.I).replace('&cr;', ' ')
    return html.unescape(TAG.sub('', s)).replace('\u3000', ' ').replace('\xa0', ' ').strip()


def matrix(tablehtml):
    """COLSPAN/ROWSPAN 을 펼친 직사각 행렬."""
    grid, pending = [], {}
    for rh in ROW.findall(tablehtml):
        cs = [(dict(t=txt(m.group(3))), int(dict(ATTR.findall(m.group(2))).get('COLSPAN', '1') or 1),
               int(dict(ATTR.findall(m.group(2))).get('ROWSPAN', '1') or 1)) for m in CELL.finditer(rh)]
        out, col, qi = [], 0, 0
        while qi < len(cs) or col in pending:
            if col in pending:
                n, cell = pending[col]; out.append(cell)
                if n - 1 <= 0: del pending[col]
                else: pending[col] = (n - 1, cell)
                col += 1; continue
            cell, csp, rsp = cs[qi]; qi += 1
            for _ in range(csp):
                out.append(cell)
                if rsp > 1: pending[col] = (rsp - 1, cell)
                col += 1
        grid.append(out)
    return grid


class DartError(RuntimeError): pass


def dart_fail(what, body):
    """DART 오류 응답(JSON/XML)의 status·message 만 뽑아 예외로 만든다."""
    t = body.decode('utf-8', 'replace') if isinstance(body, bytes) else body
    st = re.search(r'status"?\s*[:>]\s*"?(\d{3})', t); ms = re.search(r'message"?\s*[:>]\s*"?([^"<]+)', t)
    return DartError('%s: DART 응답 %s %s' % (what, st.group(1) if st else '?', ms.group(1).strip() if ms else '(사유 없음)'))


HANGUL = re.compile(r'[가-힣]')
def decode(b):
    best, bn = None, -1
    for enc in ('utf-8', 'euc-kr', 'cp949'):
        try: t = b.decode(enc)
        except Exception: continue
        n = len(HANGUL.findall(t[:200000]))
        if n > bn: best, bn = t, n
    return best if best is not None else b.decode('utf-8', 'replace')


def dart_doc(rno):
    r = get('https://opendart.fss.or.kr/api/document.xml', params=dict(crtfc_key=KEY, rcept_no=rno))
    if r.content[:2] != b'PK': raise dart_fail('원문 ' + rno, r.content)
    z = zipfile.ZipFile(io.BytesIO(r.content))
    n = max(z.namelist(), key=lambda n: z.getinfo(n).file_size)
    time.sleep(0.4)
    return decode(z.read(n))


def dart_list(corp, bgn, end):
    r = get('https://opendart.fss.or.kr/api/list.json', params=dict(crtfc_key=KEY, corp_code=corp, bgn_de=bgn, end_de=end, pblntf_ty='C', page_count=100))
    time.sleep(0.25)
    j = r.json()
    if j.get('status') not in ('000', '013'): raise dart_fail('공시목록', r.text)      # 013 = 조회 결과 없음
    return j.get('list', [])


_CORP = None
def corp_all():
    global _CORP
    if _CORP is None:
        r = get('https://opendart.fss.or.kr/api/corpCode.xml', params=dict(crtfc_key=KEY))
        if r.content[:2] != b'PK': raise dart_fail('회사코드', r.content)
        xml = zipfile.ZipFile(io.BytesIO(r.content)).read('CORPCODE.xml').decode('utf-8')
        _CORP = []
        for m in re.finditer(r'<list>(.*?)</list>', xml, re.S):
            g = lambda t: (re.search(r'<%s>(.*?)</%s>' % (t, t), m.group(1), re.S) or [None, ''])[1].strip()
            _CORP.append((g('corp_code'), g('corp_name'), g('stock_code')))
    return _CORP


# ── 파싱: 주주별 매각제한표 / 기관 확약 배정표 ────────────────────────────────
N = lambda s: int(re.sub(r'[,\s]', '', s)) if s and re.fullmatch(r'[\d,\s]+', s.strip()) and re.search(r'\d', s) else None
PER = re.compile(r'(\d+(?:\.\d+)?)\s*(개월|년|일)')
SKIP = re.compile(r'소계|합계|^계$|합 계|총계|^소 계')


def months(s):
    s = s.replace(' ', '')
    head = s.split('(')[0]
    ms = PER.findall(head if PER.search(head) else s)
    if not ms: return None
    tot = 0
    for v, u in ms[:2]:                       # "2년 6개월" = 30
        v = float(v); tot += v * 12 if u == '년' else (round(v / 30, 2) if u == '일' else v)
    return tot


def holder_tables(x):
    out = []
    for tm in TBL.finditer(x):
        mat = matrix(tm.group(1))
        if len(mat) < 3: continue
        h = 0
        for r in mat:
            if any((N(c['t']) or 0) > 999 for c in r[1:]): break
            h += 1
        if h == 0 or h >= len(mat): continue
        ncol = max(len(r) for r in mat)
        hdr = [' '.join(mat[i][j]['t'] for i in range(h) if j < len(mat[i])).replace('\n', ' ') for j in range(ncol)]
        hz = [re.sub(r'\s', '', s) for s in hdr]
        pc = [j for j, s in enumerate(hz) if re.search(r'(제한|보유|보호예수|매도금지|매각금지)기간|^기간|기간\(상장일', s) or ('기간' in s and ('제한' in s or '의무' in s))]
        if not pc: continue
        pc = pc[0]
        qc = [j for j, s in enumerate(hz) if re.search(r'제한(물량|주식|수량)|의무보유(물량|주식|수량)|보호예수(물량|주식|수량)|매도제한', s) and '율' not in s[-3:] and '비율' not in s]
        if not qc: qc = [j for j, s in enumerate(hz) if re.search(r'공모\s*후', hdr[j]) and ('주식수' in s or '보유주식' in s) and '율' not in s[-3:]]
        if not qc: qc = [j for j, s in enumerate(hz) if ('주식수' in s or s.endswith('주식')) and '율' not in s and '공모전' not in s]
        qc = [j for j in qc if '총발행' not in hz[j] and '발행주식총수' not in hz[j]]
        if not qc: continue
        pref = [j for j in qc if '제한' in hz[j] or '의무' in hz[j] or '보호' in hz[j]]
        qc = pref[0] if pref else qc[-1]
        rows, tot = {}, 0
        for r in mat[h:]:
            if len(r) <= max(pc, qc): continue
            nm = ' '.join(c['t'] for c in r[:2]).replace(' ', '')
            if SKIP.search(nm) or SKIP.search(r[0]['t'].strip()): continue
            q = N(r[qc]['t']); mo = months(r[pc]['t'])
            if q is None or mo is None: continue
            rows[mo] = rows.get(mo, 0) + q; tot += q
        if rows: out.append(dict(pos=tm.start(), sched=rows, total=tot, std=bool(re.search(r'제한\s*물량|매각제한', hdr[qc]))))
    return out


def best_table(x, shares=None):
    ts = [t for t in holder_tables(x) if not shares or t['total'] < shares]
    pool = [t for t in ts if t['std']] or ts
    if not pool: return None
    top = max(pool, key=lambda t: t['total'])
    near = [t for t in pool if t['total'] >= 0.99 * top['total'] and set(top['sched']) <= set(t['sched'])]
    return max(near, key=lambda t: t['pos'])          # 정정 전/후가 같이 있으면 문서 뒤쪽(본문·최신) 표


def parse_alloc(x):
    for tm in TBL.finditer(x):
        mat = matrix(tm.group(1))
        lab = [r[0]['t'].replace(' ', '') for r in mat if r]
        if not any('미확약' in l for l in lab) or not any(re.match(r'\d+(일|주|개월)', l) for l in lab): continue
        out = {}
        for r in mat:
            l = r[0]['t'].replace(' ', '')
            mm = re.match(r'(\d+)(일|주|개월)(확약)?$', l)
            key = ({'일': '%sd', '주': '%sw', '개월': '%sm'}[mm.group(2)] % mm.group(1)) if mm else ('none' if '미확약' in l else ('total' if l in ('계', '합계', '총계') else None))
            if key and len(r) >= 2: out[key] = N(r[-2]['t'])
        if out.get('total'): return out
    return None


def parse_pros(x):
    t = re.sub(r'\s+', ' ', txt(x))
    m = re.search(r'상장\s*예정\s*(?:보통)?주식\s*(?:수)?\s*(?:\(보통주\))?\s*(?:은|는)?\s*(?:총\s*)?([\d,]{7,})\s*(?:주|DR)', t)
    sh = N(m.group(1)) if m else None
    m = re.search(r'([\d,]{6,})\s*(?:주|DR)\s*(?:\([^)]{0,30}\))?\s*(?:는|은)\s*상장\s*직후\s*(?:시장에서\s*)?유통\s*가능', t)
    fl = N(m.group(1)) if m else None
    b = best_table(x, sh)
    return sh, fl, b


# ── 1) 대상 종목 ─────────────────────────────────────────────────────────────
def universe(prev):
    out = []
    try:
        for p in range(1, 60):
            r = get('http://www.38.co.kr/html/fund/index.htm', params={'o': 'nw', 'page': p}); r.encoding = 'euc-kr'
            stop = False
            for row in re.findall(r'<tr bgColor[^>]*>(.*?)</tr>', r.text, re.S):
                tds = [re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', c)).replace('&nbsp;', '').strip() for c in re.findall(r'<td[^>]*>(.*?)</td>', row, re.S)]
                if len(tds) < 9 or not re.match(r'\d{4}/\d\d/\d\d', tds[1]): continue
                if tds[1] < FROM.replace('-', '/'): stop = True; continue
                if re.search(r'스팩|리츠|기업인수목적', tds[0]): continue
                m = re.search(r'code=([0-9A-Z]{6})', row)
                out.append(dict(name=tds[0], list_date=tds[1].replace('/', '-'), offer=N(tds[4]), code38=m and m.group(1)))
            if stop: break
            time.sleep(0.3)
        log('38 신규상장', len(out))
    except Exception as e:
        log('!! 38 목록 실패 — 직전 목록 사용:', repr(e)[:160])
    if not out:
        return [dict(name=v['name'], list_date=v['list_date'], offer=v['offer'], code38=v.get('code38')) for v in prev.values()]
    return out


def key_of(u): return u['name'] + '|' + u['list_date']


# ── 2) DART 파싱 ─────────────────────────────────────────────────────────────
def refresh_company(rec, asof):
    if not rec.get('corp'):
        base = re.sub(r'\(.*?\)', '', rec['name']).strip()
        hit = [c for c in corp_all() if c[2] and c[2] == rec.get('code38')]
        if not hit: hit = [c for c in corp_all() if c[1] == base]
        if len(hit) != 1: rec['err'] = 'DART 회사 매칭 실패(%d)' % len(hit); return
        rec['corp'] = hit[0][0]
    if not rec.get('code'):
        sc = [c[2] for c in corp_all() if c[0] == rec['corp']]
        rec['code'] = (sc[0] if sc and sc[0] else None) or rec.get('code38')
    L = dt.date.fromisoformat(rec['list_date'])
    bg = (L - dt.timedelta(days=200)).strftime('%Y%m%d')
    fl = dart_list(rec['corp'], bg, max(L, dt.date.fromisoformat(asof)).strftime('%Y%m%d'))
    pros = [f for f in fl if '투자설명서' in f['report_nm'] and f['rcept_dt'] <= L.strftime('%Y%m%d')]
    perf = [f for f in fl if '증권발행실적보고서' in f['report_nm']]
    if pros:
        p = max(pros, key=lambda f: f['rcept_no'])
        if p['rcept_no'] != rec.get('pros'):
            sh, flt, b = parse_pros(dart_doc(p['rcept_no']))
            rec.update(pros=p['rcept_no'], shares=sh, float_txt=flt, restricted=b and b['total'],
                       sched={('%g' % k): v for k, v in sorted(b['sched'].items())} if b else {})
    if perf:
        p = max(perf, key=lambda f: f['rcept_no'])
        if p['rcept_no'] != rec.get('perf'):
            rec.update(perf=p['rcept_no'], alloc=parse_alloc(dart_doc(p['rcept_no'])))
    sh, fr = rec.get('shares'), rec.get('float_ref') or rec.get('float_txt')
    if sh and rec.get('restricted') and fr:
        d = (rec['restricted'] - (sh - fr)) / sh; rec['chk'] = 'OK' if abs(d) < 0.02 else 'XX'; rec['chk_diff'] = d
    elif not rec.get('chk'): rec['chk'] = '--'
    rec.pop('err', None)


def fix_codes(R):
    """38 목록의 종목코드는 틀릴 수 있어, DART 에 코드가 올라오면 매번 그 값으로 맞춘다."""
    m = {c[0]: c[2] for c in corp_all() if c[2]}
    for rec in R.values():
        sc = m.get(rec.get('corp'))
        if sc and sc != rec.get('code'):
            log('종목코드 정정', rec['name'], rec.get('code'), '→', sc); rec['code'] = sc


# ── 3) 주가 ──────────────────────────────────────────────────────────────────
def naver(sym):
    r = get('https://fchart.stock.naver.com/sise.nhn', params=dict(symbol=sym, timeframe='day', count=600, requestType=0))
    time.sleep(0.12)
    return [[d[:4] + '-' + d[4:6] + '-' + d[6:], float(c), int(v)] for d, o, h, l, c, v in
            re.findall(r'data="(\d{8})\|([\d.]+)\|([\d.]+)\|([\d.]+)\|([\d.]+)\|(\d+)"', r.text)]


# ── 4) 이벤트 ────────────────────────────────────────────────────────────────
HOL = {'2026-12-25', '2026-12-31', '2027-01-01', '2027-02-08', '2027-02-09', '2027-03-01', '2027-05-05', '2027-05-13',
       '2027-06-03', '2027-08-16', '2027-09-14', '2027-09-15', '2027-09-16', '2027-10-04', '2027-10-11', '2027-12-27', '2027-12-31'}
PERK = {'15d': 0.5, '2w': 0.5, '1m': 1, '3m': 3, '6m': 6}


def addm(d, m):
    if m < 1: return d + dt.timedelta(days=round(m * 30))
    m = int(round(m)); y, mo = d.year + (d.month - 1 + m) // 12, (d.month - 1 + m) % 12 + 1
    return dt.date(y, mo, min(d.day, calendar.monthrange(y, mo)[1]))


def label(m):
    if m < 0.9: return '15일'
    if m < 12 or m % 12: return '%d개월' % m
    return '%d년' % (m // 12)


def build_events(R, PX):
    days = [r[0] for r in PX['KOSDAQ']]; asof = days[-1]
    IDX = {b: {r[0]: r[1] for r in PX[b]} for b in ('KOSDAQ', 'KOSPI')}
    def tday(d):
        s = d.isoformat()
        if s <= asof:
            i = bisect.bisect_left(days, s); return days[i] if i < len(days) else None
        while d.weekday() >= 5 or d.isoformat() in HOL: d += dt.timedelta(days=1)
        return d.isoformat()
    def pxpack(px):
        if not px: return None
        c = [int(x[1]) for x in px]
        try:
            s0 = days.index(px[0][0])
            if days[s0:s0 + len(px)] == [x[0] for x in px]: return dict(s=s0, c=c)
        except ValueError: pass
        return dict(d=[x[0] for x in px], c=c)
    cos, evs = [], []
    for k, r in R.items():
        if not r.get('pros'): continue
        L = dt.date.fromisoformat(r['list_date']); px = PX.get(r.get('code') or '') or []
        bench = 'KOSPI' if '유가' in r['name'] else 'KOSDAQ'; BX = IDX[bench]
        sh = r.get('shares') or 0
        comp = {}
        for kk, v in (r.get('alloc') or {}).items():
            if kk in PERK and v: comp.setdefault(PERK[kk], {}); comp[PERK[kk]]['inst'] = comp[PERK[kk]].get('inst', 0) + v
        for mk, v in (r.get('sched') or {}).items():
            if v: m = float(mk); comp.setdefault(m, {}); comp[m]['hold'] = comp[m].get('hold', 0) + v
        inst_locked = sum(v for kk, v in (r.get('alloc') or {}).items() if kk in PERK and v)
        float0 = sh - (r.get('restricted') or 0) - inst_locked if sh else None
        last = px[-1] if px else None
        adv = sum(x[2] for x in px[-20:]) / len(px[-20:]) if px else None
        cos.append(dict(k=k, n=r['name'], code=r.get('code'), ld=r['list_date'], offer=r.get('offer'), sh=sh or None, fl0=float0,
                        rs=r.get('restricted'), il=inst_locked, it=(r.get('alloc') or {}).get('total'), last=last and int(last[1]),
                        adv=adv and round(adv), chk=r.get('chk'), note=r.get('note'), pros=r.get('pros'), perf=r.get('perf'), bench=bench,
                        px=pxpack(px)))
        cum = float0 or 0
        D = [x[0] for x in px]
        for m in sorted(comp):
            if m > 42: continue
            td = tday(addm(L, m))
            if not td: continue
            c = comp[m]; n = c.get('inst', 0) + c.get('hold', 0)
            e = dict(k=k, p=label(m), m=m, d=td, i=c.get('inst', 0), h=c.get('hold', 0), ps=round(n / sh, 5) if sh else None,
                     pf=round(n / cum, 4) if cum else None, past=td <= asof)
            cum += n
            if e['past'] and td in D:
                i = D.index(td)
                def car(a, b):
                    if i + a - 1 < 0 or i + b >= len(px): return None
                    k0, k1 = BX.get(px[i + a - 1][0]), BX.get(px[i + b][0])
                    if not k0 or not k1: return None
                    return round((px[i + b][1] / px[i + a - 1][1] - 1) - (k1 / k0 - 1), 4)
                e.update(pre=car(-5, -1), d0=car(0, 0), p5=car(0, 5), p10=car(0, 10))
                if i - 11 >= 0:
                    p0, k0 = px[i - 11][1], BX.get(px[i - 11][0])
                    e['path'] = [round((px[i + j][1] / p0 - BX[px[i + j][0]] / k0) * 100, 2) if i + j < len(px) and k0 and BX.get(px[i + j][0]) else None for j in range(-10, 11)]
                if i >= 1 and r.get('offer'): e['mn'] = round(px[i - 1][1] / r['offer'], 3)
                v20 = [x[2] for x in px[max(0, i - 20):i]]
                if v20 and sum(v20):
                    a = sum(v20) / len(v20); e['vr'] = round(px[i][2] / a, 2); e['da'] = round(n / a, 1)
            elif not e['past']:
                if adv: e['da'] = round(n / adv, 1)
                if last and r.get('offer'): e['mn'] = round(last[1] / r['offer'], 3)
            evs.append({a: b for a, b in e.items() if b is not None})
    cos = [{a: b for a, b in c.items() if b is not None} for c in cos]
    return dict(asof=asof, days=days, cos=cos, evs=evs)


# ── main ─────────────────────────────────────────────────────────────────────
def main():
    if not KEY: log('!! DART_KEY 없음 — DART 갱신을 건너뛰고 저장된 파싱 결과만 사용')
    src = STATE if os.path.exists(STATE) else SEED
    R = json.load(io.open(src, encoding='utf-8')) if os.path.exists(src) else {}
    log('상태', src, len(R))
    if KEY and not _M: log('::warning::DART_KEY 형식이 이상합니다 (40자리 영숫자여야 하는데 %d자)' % len(KEY))
    PXI = naver('KOSDAQ'); asof = PXI[-1][0]
    U = universe(R)
    for u in U:
        k = key_of(u)
        rec = R.setdefault(k, {})
        rec.update(name=u['name'], list_date=u['list_date'], offer=u['offer'] or rec.get('offer'), code38=u.get('code38') or rec.get('code38'))
    OV = json.load(io.open(os.path.join(ROOT, 'overrides.json'), encoding='utf-8'))
    for k, rec in R.items():
        done = rec.get('pros') and rec.get('alloc') and rec.get('sched') and rec['list_date'] < asof
        if done or not KEY: continue
        try:
            refresh_company(rec, asof); log('DART', rec['name'], rec['list_date'], rec.get('chk'), 'sched' if rec.get('sched') else '-', 'alloc' if rec.get('alloc') else '-')
        except Exception as e:
            rec['err'] = repr(e)[:200]; log('::warning::DART', rec['name'], rec['err'])
    if KEY:
        try: fix_codes(R)
        except Exception as e: log('::warning::종목코드 확인 실패', repr(e)[:160])
    for k, rec in R.items():
        o = OV.get(rec['name'])
        if o: rec.update(o)
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    json.dump(R, io.open(STATE, 'w', encoding='utf-8'), ensure_ascii=False, indent=0)

    PX = {'KOSDAQ': [[d, c, v] for d, c, v in PXI], 'KOSPI': naver('KOSPI')}
    for rec in R.values():
        c = rec.get('code')
        if c and c not in PX:
            try: PX[c] = naver(c)
            except Exception as e: log('!! 주가', rec['name'], repr(e)[:120])
    data = build_events(R, PX)
    log('기준일', data['asof'], '종목', len(data['cos']), '이벤트', len(data['evs']))
    t = io.open(os.path.join(ROOT, 'template.html'), encoding='utf-8').read()
    js = json.dumps(data, ensure_ascii=False, separators=(',', ':')).replace('</', '<\\/')
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    io.open(OUT, 'w', encoding='utf-8', newline='\n').write(t.replace('/*__DATA__*/null', js))
    log('완료', OUT, os.path.getsize(OUT) // 1024, 'KB')


if __name__ == '__main__':
    main()
