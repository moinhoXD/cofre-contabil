#!/usr/bin/env python3
"""Cofre Contábil: organizador local de documentos financeiros.
Uso: python app.py [pasta_raiz]   (só biblioteca padrão; pywebview é opcional)"""
from datetime import datetime
import zipfile
from xml.sax.saxutils import escape
import os, sys, re, csv, io, json, hashlib, threading, webbrowser, subprocess, unicodedata, queue, time, shutil
from functools import lru_cache
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse

try:
    import soundcard as sc
    import numpy as np
except Exception:
    sc = None
    np = None

FROZEN = getattr(sys, 'frozen', False)
# HERE: onde ficam os recursos (index.html). No .exe do PyInstaller é a pasta temporária/_internal.
HERE = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
# Dados do usuário: no .exe vão para %APPDATA%\CofreContabil (Program Files não é gravável).
if FROZEN:
    _base = os.environ.get('APPDATA') or os.path.expanduser('~')
    DATA_DIR = os.path.join(_base, 'CofreContabil')
    os.makedirs(DATA_DIR, exist_ok=True)
else:
    DATA_DIR = HERE
CFG = os.path.join(DATA_DIR, 'config.json')
PORT = 8765
DIST = []  # sem trechos padrão: o usuário cadastra os seus
DCLS = 'Distribuição de lucro'
CLASSES = [DCLS, 'Fornecedores', 'Água', 'Energia', 'Telefone']
MESES = ['jan', 'fev', 'mar', 'abr', 'mai', 'jun', 'jul', 'ago', 'set', 'out', 'nov', 'dez']
CATS = {'Vendas': ['venda', 'pix recebido', 'cartão', 'cliente'], 'Aluguel': ['aluguel'],
        'Folha': ['salário', 'folha', 'inss', 'fgts'], 'Impostos': ['das', 'imposto', 'darf', 'simples'],
        'Fornecedores': ['fornecedor', 'compra', 'insumo'],
        'Serviços': ['energia', 'internet', 'água', 'contador', 'software'], 'Devoluções': ['devolu', 'estorno', 'reembols']}

CFG_LOCK = threading.RLock()
cfg = {'root': '', 'folders': {}}
for _p in (CFG, CFG + '.bak'):  # se o config principal estiver corrompido, tenta a cópia de segurança
    if os.path.exists(_p):
        try:
            cfg.update(json.load(open(_p, encoding='utf-8')))
            break
        except Exception:
            pass
if len(sys.argv) > 1 and os.path.isdir(sys.argv[1]):
    cfg['root'] = os.path.abspath(sys.argv[1])


cfg.setdefault('pdfs', [])
cfg.setdefault('source', 'ofx')   # de onde vêm os lançamentos: 'ofx' (padrão) ou 'pdf'
if cfg['source'] not in ('ofx', 'pdf'):
    cfg['source'] = 'ofx'


WINDOW = None  # janela do pywebview (quando houver)
LOG = os.path.join(DATA_DIR, 'erro.log')


def log_err(msg):
    try:
        with open(LOG, 'a', encoding='utf-8') as f:
            f.write(datetime.now().isoformat(timespec='seconds') + '  ' + msg + '\n')
    except Exception:
        pass


def jsnum(v):  # mesmo formato de número do JavaScript (chave antiga das alterações manuais)
    return str(int(v)) if v == int(v) else repr(v)


def save_cfg():
    """Grava de forma atômica (arquivo temporário + replace) e mantém uma cópia .bak."""
    with CFG_LOCK:
        tmp = CFG + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(CFG):
            try:
                shutil.copyfile(CFG, CFG + '.bak')
            except OSError:
                pass
        os.replace(tmp, CFG)


def prune_pdfs():
    """Tira do histórico os PDFs que foram apagados ou movidos."""
    with CFG_LOCK:
        keep = [x for x in cfg['pdfs'] if os.path.isfile(x.get('path', ''))]
        if len(keep) != len(cfg['pdfs']):
            cfg['pdfs'] = keep
            save_cfg()


@lru_cache(maxsize=200000)
def norm(s):   # pura e chamada milhares de vezes com os mesmos textos (nomes de pasta/arquivo): vale guardar
    return ''.join(c for c in unicodedata.normalize('NFD', s.lower()) if unicodedata.category(c) != 'Mn')


FULL = ['janeiro', 'fevereiro', 'marco', 'abril', 'maio', 'junho', 'julho', 'agosto', 'setembro', 'outubro',
        'novembro', 'dezembro']


@lru_cache(maxsize=65536)
def month_of(name):
    for t in re.findall(r'[a-z]+', norm(name)):
        if t in FULL:
            return FULL.index(t)
        if t in MESES:
            return MESES.index(t)
    m = re.match(r'\s*(\d{4})[-_. /](\d{1,2})(?!\d)', name) or re.match(r'\s*(\d{1,2})(?!\d)', name)
    if m and 1 <= int(m.groups()[-1]) <= 12:
        return int(m.groups()[-1]) - 1


@lru_cache(maxsize=65536)
def year_of(name):
    m = re.search(r'(?<!\d)(20\d\d)(?!\d)', name)
    return int(m[1]) if m else None


@lru_cache(maxsize=65536)
def doc_type(fn):
    n = norm(fn)
    if 'extrato' in n or n.endswith('.ofx'):
        return 'Extrato bancário'
    if re.search(r'(^|[\W_])(nf|nfe|nota)', n) or n.endswith('.xml'):
        return 'Nota fiscal'
    return 'Comprovante'


@lru_cache(maxsize=200000)
def cat_of(d):
    d = d.lower()
    if re.search(r'devolu|estorno|reembols', d):
        return 'Devoluções'
    return next((k for k, w in CATS.items() if any(x in d for x in w)), 'Outros')


def num(s):
    s = s.strip()
    neg = s.startswith('(') or s.startswith('-')
    s = re.sub(r'[^\d,.]', '', s)
    if ',' in s:
        s = s.replace('.', '').replace(',', '.')
    try:
        v = abs(float(s))
    except ValueError:
        return None
    return -v if neg else v


def pdate(s):
    m = re.match(r'\s*(\d{1,2})[/-](\d{1,2})[/-](\d{4})', s)
    if m:
        return int(m[3]), int(m[2]), int(m[1])
    m = re.match(r'\s*(\d{4})-(\d{2})-(\d{2})', s)
    if m:
        return int(m[1]), int(m[2]), int(m[3])


def read(path):
    with open(path, 'rb') as f:
        raw = f.read()
    try:
        return raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        return raw.decode('latin-1')


BANK_CODES = {
    '001': 'Banco do Brasil',
    '1': 'Banco do Brasil',
    '033': 'Santander',
    '33': 'Santander',
    '104': 'Caixa Econômica',
    '237': 'Bradesco',
    '341': 'Itaú',
    '077': 'Banco Inter',
    '77': 'Banco Inter',
    '260': 'Nubank',
    '336': 'C6 Bank',
    '756': 'Sicoob',
    '748': 'Sicredi',
    '041': 'Banrisul',
    '41': 'Banrisul',
    '422': 'Banco Safra',
    '212': 'Banco Original',
    '380': 'PicPay',
    '290': 'PagBank',
    '070': 'BRB',
    '70': 'BRB',
    '655': 'Banco Neon',
    '136': 'Unicred',
    '208': 'BTG Pactual',
    '318': 'Banco BMG',
    '637': 'Banco Sofisa',
    '102': 'XP Investimentos',
    '085': 'Viacredi',
    '85': 'Viacredi',
    '403': 'Banco Cora',
    '323': 'Mercado Pago',
    '197': 'Stone',
}

BANK_KEYWORDS = [
    ('itau', 'Itaú'),
    ('bradesco', 'Bradesco'),
    ('banco do brasil', 'Banco do Brasil'),
    ('bancodobrasil', 'Banco do Brasil'),
    ('bb', 'Banco do Brasil'),
    ('santander', 'Santander'),
    ('caixa economica', 'Caixa Econômica'),
    ('caixa', 'Caixa Econômica'),
    ('cef', 'Caixa Econômica'),
    ('inter', 'Banco Inter'),
    ('nubank', 'Nubank'),
    ('nu pagamentos', 'Nubank'),
    ('c6', 'C6 Bank'),
    ('sicoob', 'Sicoob'),
    ('sicredi', 'Sicredi'),
    ('banrisul', 'Banrisul'),
    ('safra', 'Banco Safra'),
    ('original', 'Banco Original'),
    ('picpay', 'PicPay'),
    ('pagbank', 'PagBank'),
    ('pagseguro', 'PagBank'),
    ('neon', 'Banco Neon'),
    ('unicred', 'Unicred'),
    ('btg', 'BTG Pactual'),
    ('bmg', 'Banco BMG'),
    ('sofisa', 'Banco Sofisa'),
    ('xp', 'XP Investimentos'),
    ('viacredi', 'Viacredi'),
    ('cora', 'Banco Cora'),
    ('mercado pago', 'Mercado Pago'),
    ('mercadopago', 'Mercado Pago'),
    ('stone', 'Stone'),
]


def detect_bank(text, full_path, fn):
    # 1. Checa tags OFX: <BANKID>
    m = re.search(r'<BANKID>\s*([0-9A-Za-z]+)', text, re.I)
    if m:
        raw_code = m.group(1).strip()
        code_no_zero = raw_code.lstrip('0') or '0'
        for cand in (raw_code, code_no_zero, code_no_zero.zfill(3)):
            if cand in BANK_CODES:
                return BANK_CODES[cand]

    # <ORG>
    m = re.search(r'<ORG>\s*([^<\r\n]+)', text, re.I)
    if m:
        org_norm = norm(m.group(1))
        for kw, bname in BANK_KEYWORDS:
            if len(kw) <= 2:
                if re.search(r'(^|[\W_])' + re.escape(kw) + r'([\W_]|$)', org_norm):
                    return bname
            elif kw in org_norm:
                return bname

    # <FID>
    m = re.search(r'<FID>\s*([^<\r\n]+)', text, re.I)
    if m:
        fid_norm = norm(m.group(1))
        for kw, bname in BANK_KEYWORDS:
            if len(kw) <= 2:
                if re.search(r'(^|[\W_])' + re.escape(kw) + r'([\W_]|$)', fid_norm):
                    return bname
            elif kw in fid_norm:
                return bname

    # 2. Checa caminho da pasta e nome do arquivo
    pn = norm(full_path.replace('\\', '/') + '/' + fn)
    for kw, bname in BANK_KEYWORDS:
        if len(kw) <= 2:
            if re.search(r'(^|[\W_])' + re.escape(kw) + r'([\W_]|$)', pn):
                return bname
        elif kw in pn:
            return bname

    return 'Banco desconhecido'


def detect_acct(text):
    m = re.search(r'<ACCTID>\s*([^<\r\n]+)', text, re.I)
    return m.group(1).strip() if m else ''


_RX_TRN = re.compile(r'<STMTTRN>(.*?)(?=</STMTTRN>|<STMTTRN>|$)', re.S | re.I)
_RX_DT = re.compile(r'<DTPOSTED>(\d{4})(\d{2})(\d{2})')
_RX_AMT = re.compile(r'<TRNAMT>\s*([-+\d.,]+)')
_RX_MEMO = re.compile(r'<(?:MEMO|NAME)>\s*([^<\r\n]+)')
_RX_FIT = re.compile(r'<FITID>\s*([^<\r\n]+)')


def read_tx(path, ext, raw=None):
    t = raw if raw is not None else read(path)
    out = []
    if ext == 'ofx':
        for b in _RX_TRN.findall(t):
            d = _RX_DT.search(b)
            a = _RX_AMT.search(b)
            m = _RX_MEMO.search(b)
            if d and a:
                out.append((int(d[1]), int(d[2]), int(d[3]), (m[1] if m else 'Sem descrição').strip(),
                            float(a[1].replace(',', '.')),
                            (_RX_FIT.search(b) or [0, ''])[1].strip()))
        return out
    rows = list(csv.reader(io.StringIO(t), delimiter=';' if t.count(';') >= t.count(',') else ','))
    if len(rows) < 2:
        return out
    h = [norm(x) for x in rows[0]]
    find = lambda ks: next((i for i, x in enumerate(h) if any(k in x for k in ks)), None)
    di, si, vi = find(['data']), find(['descri', 'hist', 'memo', 'lancamento']), find(['valor', 'amount', 'montante'])
    di, si, vi = (0 if di is None else di), (1 if si is None else si), (len(h) - 1 if vi is None else vi)
    for r in rows[1:]:
        try:
            d, v = pdate(r[di]), num(r[vi])
            if d and v is not None:
                out.append((*d, r[si].strip(), v, ''))
        except IndexError:
            pass
    return out


# ───────── Índice de extrações (cache em disco) + conferência em segundo plano ─────────
# Cada extrato (OFX ou PDF) é lido UMA vez e o resultado fica em extracoes.json (chave: caminho + data + tamanho).
# Ao abrir, o app mostra na hora o que já está no índice; uma thread confere a pasta em segundo plano e só lê o que é
# novo ou mudou. Arquivo apenas "tocado" (mesma data de conteúdo) não é relido: compara tamanho + impressão digital.
INDEX_FILE = os.path.join(DATA_DIR, 'extracoes.json')
OFX_PV = 1                      # suba se o leitor de OFX mudar (reprocessa tudo); o de PDF usa pdf_extrato.PARSER_VERSION
INDEX_LOCK = threading.RLock()
INDEX = {'root': '', 'files': {}}
BG = {'busy': False, 'left': 0, 'total': 0, 'ver': 0, 'pdf_missing': False}
BG_EVT = threading.Event()


def load_index():
    try:
        with open(INDEX_FILE, encoding='utf-8') as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get('files'), dict):
            INDEX['root'], INDEX['files'] = d.get('root', ''), d['files']
    except Exception:
        pass


def save_index():
    with INDEX_LOCK:
        snap = json.dumps({'v': 1, 'root': INDEX['root'], 'files': INDEX['files']}, ensure_ascii=False, separators=(',', ':'))
    try:
        tmp = INDEX_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write(snap)
        os.replace(tmp, INDEX_FILE)
    except Exception:
        import traceback
        log_err('save_index: ' + traceback.format_exc())


def quick_hash(full, size):
    """Impressão digital barata: tamanho + 64 KB do começo + 64 KB do fim."""
    h = hashlib.md5(str(size).encode())
    with open(full, 'rb') as f:
        h.update(f.read(65536))
        if size > 131072:
            f.seek(-65536, 2)
            h.update(f.read(65536))
    return h.hexdigest()


# ───────── Instantâneo da pasta: UMA varredura compartilhada por sig(), scan() e pela conferência em segundo plano ─────────
SNAP_LOCK = threading.Lock()
_SNAP = {'t': 0.0, 'root': None, 'emps': [], 'h': ''}


def _walk(dp, parts, items, h):
    """Mesma ordem do os.walk (arquivos do diretório, em ordem; depois as subpastas, em ordem), porém com os.scandir:
    no Windows tamanho e data já vêm na própria listagem, sem uma consulta extra por arquivo."""
    try:
        with os.scandir(dp) as it:
            ents = list(it)
    except OSError:
        return
    h.update(dp.encode('utf-8', 'surrogatepass'))
    dirs, files = [], []
    for e in ents:
        try:
            isd = e.is_dir()
        except OSError:
            isd = False
        (dirs if isd else files).append(e)
    for e in sorted(files, key=lambda e: e.name):
        fn = e.name
        if fn.startswith(('.', '~$')):
            continue
        try:
            st = e.stat()
        except OSError:
            continue
        h.update(('%s%d%d' % (fn, st.st_mtime_ns, st.st_size)).encode('utf-8', 'surrogatepass'))
        items.append((e.path, parts + [fn], fn, st.st_mtime_ns, st.st_size))
    for e in sorted((d for d in dirs if not d.name.startswith('.')), key=lambda e: e.name):
        if not e.is_symlink():   # como o os.walk: não entra em atalhos de pasta
            _walk(e.path, parts + [e.name], items, h)


def snapshot(max_age=2.0):
    """{'emps': [(empresa, [(caminho, partes, nome, mtime_ns, tamanho)])], 'h': assinatura dos arquivos}.
    Reaproveitado por alguns segundos: antes eram três varreduras completas da pasta (assinatura, leitura e conferência)."""
    root = cfg['root']
    with SNAP_LOCK:
        if _SNAP['root'] == root and _SNAP['h'] and time.time() - _SNAP['t'] < max_age:
            return dict(_SNAP)
        h = hashlib.md5(json.dumps(root).encode())
        emps = []
        if root and os.path.isdir(root):
            try:
                names = sorted(n for n in os.listdir(root) if not n.startswith('.') and os.path.isdir(os.path.join(root, n)))
            except OSError:
                names = []
            for emp in names:
                items = []
                _walk(os.path.join(root, emp), [emp], items, h)
                emps.append((emp, items))
        _SNAP.update(t=time.time(), root=root, emps=emps, h=h.hexdigest())
        return dict(_SNAP)


@lru_cache(maxsize=32768)
def _ym(segs):
    y = m = None
    yi = mi = 0
    for i, seg in enumerate(segs, 1):  # primeiro ano / mês encontrados no caminho
        if y is None and year_of(seg):
            y, yi = year_of(seg), i
        if m is None and month_of(seg) is not None:
            m, mi = month_of(seg), i
    return y, m, yi, mi


def period_of(parts, full, fn):
    """(ano, mês 0-11, índice da pasta do ano, índice da pasta do mês) a partir do caminho / nome / data do arquivo."""
    y, m, yi, mi = _ym(tuple(parts[1:-1]))
    if y is None or m is None:  # sem pasta de período: tenta o nome e depois a data do arquivo
        stem, mt = os.path.splitext(fn)[0], datetime.fromtimestamp(os.path.getmtime(full))
        y = y or year_of(stem) or mt.year
        if m is None:
            m = month_of(stem)
            m = mt.month - 1 if m is None else m
    return y, m, yi, mi


def _pv(ext):
    if ext == 'ofx':
        return 'o%d' % OFX_PV
    import pdf_extrato   # só regex/stdlib: barato (a biblioteca de PDF em si só carrega ao ler um PDF)
    return 'p%d' % pdf_extrato.PARSER_VERSION


def index_one(full, parts, fn, ext, mt, sz):
    """Lê UM arquivo e devolve a entrada do índice (ou None se não deu para ler agora)."""
    key = '/'.join(parts)
    y, m, _, _ = period_of(parts, full, fn)
    ent = {'ext': ext, 'mt': mt, 'sz': sz, 'pv': _pv(ext), 'bank': 'Outros', 'acct': '', 'stm': False, 'rows': []}
    if ext == 'ofx':
        raw = read(full)
        ent.update(bank=detect_bank(raw, full, fn), acct=detect_acct(raw), stm=True)
        try:
            ent['rows'] = [list(r) for r in read_tx(full, 'ofx', raw)]
        except Exception:
            import traceback
            log_err('ofx %s: %s' % (key, traceback.format_exc()))
            ent['err'] = True     # arquivo com defeito: não fica tentando de novo até ele mudar
    else:
        import pdf_extrato
        try:
            info = pdf_extrato.ler_extrato(full, fn, ano_hint=y, mes_hint=m + 1, forcar='extrato' in norm(key))
        except ImportError:   # biblioteca de PDF (pymupdf) não instalada
            BG['pdf_missing'] = True
            return None
        if info:
            ent.update(bank=info['banco'], acct=info['conta'], stm=bool(info['stmt']),
                       rows=[list(r) + [''] for r in info['rows']])
    try:
        ent['h'] = quick_hash(full, sz)
    except OSError:
        ent['h'] = ''
    return ent


def bg_pass():
    """Confere a pasta em segundo plano: lê só o que é novo/alterado e esquece o que foi apagado."""
    root = cfg['root']
    if not root or not os.path.isdir(root):
        return
    with INDEX_LOCK:
        if INDEX['root'] != root:
            INDEX['root'], INDEX['files'] = root, {}
    present, todo, changed = set(), [], False
    for emp, items in snapshot(1.0)['emps']:     # varredura nova (max_age=0)
        for full, parts, fn, mt, sz in items:
            ext = fn.rsplit('.', 1)[-1].lower()
            if ext not in ('ofx', 'pdf'):
                continue
            key = '/'.join(parts)
            present.add(key)
            e = INDEX['files'].get(key)
            if e and e.get('ext') == ext and e.get('pv') == _pv(ext) and e.get('sz') == sz:
                if e.get('mt') == mt:
                    continue                       # igual ao que já foi lido
                try:
                    if e.get('h') and quick_hash(full, sz) == e['h']:   # só "tocado": mesmo conteúdo, não relê
                        e['mt'] = mt
                        changed = True
                        continue
                except OSError:
                    pass
            todo.append((full, parts, fn, ext, mt, sz))
    with INDEX_LOCK:
        gone = [k for k in INDEX['files'] if k not in present]
        for k in gone:
            del INDEX['files'][k]
    if gone:
        changed = True
    fonte = cfg.get('source', 'ofx')
    todo.sort(key=lambda t: (t[3] != fonte, t[3] != 'ofx'))   # primeiro a fonte escolhida; OFX (rápido) antes de PDF
    BG.update(busy=bool(todo), left=len(todo), total=len(todo))
    t_ui = t_disk = time.time()
    for full, parts, fn, ext, mt, sz in todo:
        if ext == 'pdf' and BG['pdf_missing']:
            BG['left'] -= 1
            continue
        try:
            ent = index_one(full, parts, fn, ext, mt, sz)
        except Exception:
            import traceback
            log_err('index %s: %s' % ('/'.join(parts), traceback.format_exc()))
            ent = None
        if ent is not None:
            with INDEX_LOCK:
                INDEX['files']['/'.join(parts)] = ent
            changed = True
        BG['left'] -= 1
        now = time.time()
        if now - t_ui > 1.5:          # a tela mostra o que já foi lido, sem esperar o fim
            BG['ver'] += 1
            t_ui = now
        if now - t_disk > 10:         # gravar o índice inteiro é o passo caro: só de vez em quando
            save_index()
            t_disk = now
    if changed:
        save_index()
        BG['ver'] += 1
    BG.update(busy=False, left=0)


def bg_loop():
    time.sleep(0.8)          # deixa a janela abrir primeiro
    while True:
        try:
            bg_pass()
        except Exception:
            import traceback
            log_err('bg_pass: ' + traceback.format_exc())
            BG.update(busy=False, left=0)
        BG_EVT.wait(timeout=25)    # confere de novo a cada ~25 s (ou na hora, se pedirem)
        BG_EVT.clear()


# linhas de lançamentos já prontas (texto JSON) por arquivo: só são refeitas se o arquivo do índice mudar
_TXC = {}
_CATS = {}     # categoria -> posição (a lista vai junto na resposta)


def _file_rows(key, fid, e):
    c = _TXC.get(key)
    if c and c[0] is e and c[1] == fid:
        return c[2]
    seen, out = {}, []
    for r in e['rows']:
        yy, mm, dd, ds, v = r[:5]
        fitid = r[5] if len(r) > 5 else ''
        # id único por lançamento: caminho + FITID (ou data/descrição/valor) + nº da ocorrência
        fk = key + '|' + (fitid or '%d-%02d-%02d|%s|%s' % (yy, mm, dd, ds, v))
        n = seen.get(fk, 0)
        seen[fk] = n + 1
        tid = hashlib.md5(('%s#%d' % (fk, n)).encode('utf-8')).hexdigest()[:12]
        ci = _CATS.setdefault(cat_of(ds), len(_CATS))
        # [ano?]: o 1º campo (índice do arquivo) é colocado na montagem; aqui vai o resto: m, d, ds, v, categoria, id, tem-lk
        out.append(json.dumps([yy, mm - 1, dd, ds, v, ci, tid, 1 if n == 0 else 0], ensure_ascii=False,
                              separators=(',', ':'))[1:])
    _TXC[key] = (e, fid, out)
    return out


def scan():
    """Monta empresas, arquivos e lançamentos (já em texto JSON compacto) a partir do ÍNDICE + instantâneo da pasta."""
    root = cfg['root']
    src = cfg.get('source', 'ofx')
    fo, fi, rows, live = [], [], [], set()
    if not root or not os.path.isdir(root):
        return fo, fi, rows
    files_idx = INDEX['files']
    for emp, items in snapshot()['emps']:
        fid = re.sub(r'\W+', '-', norm(emp)).strip('-') or 'x'
        fo.append((fid, emp))
        for full, parts, fn, mt, sz in items:
            y, m, yi, mi = period_of(parts, full, fn)
            ext = fn.rsplit('.', 1)[-1].lower()
            key = '/'.join(parts)
            b_name, acct_id, is_stm, pend = 'Outros', '', False, False
            if ext in ('ofx', 'pdf'):
                e = files_idx.get(key)
                if e is None or e.get('ext') != ext:
                    pend = True                       # ainda não lido (a conferência em segundo plano cuida disso)
                elif ext == src and e.get('stm'):
                    is_stm = True
                    b_name, acct_id = e.get('bank', 'Outros'), e.get('acct', '')
                    live.add(key)
                    idx = len(fi)                     # posição deste arquivo na lista: as linhas apontam para ele
                    for rest in _file_rows(key, fid, e):
                        rows.append('[%d,%s' % (idx, rest))
            fi.append({'f': fid, 'y': y, 'm': m, 'nm': fn, 'tp': doc_type(fn), 'yi': yi, 'mi': mi,
                       'path': key, 'bank': b_name, 'acct': acct_id, 'stm': is_stm, 'ext': ext, 'pend': pend})
    for k in [k for k in _TXC if k not in live]:      # esquece o cache de arquivos que saíram
        del _TXC[k]
    return fo, fi, rows


cache = {'sig': None, 'emps': [], 'files_json': '[]', 'rows_json': '[]', 'cats': []}
SCAN_LOCK = threading.Lock()
CFG_KEYS = ('partner', 'rules', 'classes', 'ov', 'acc', 'bank', 'banks', 'file_banks')


def sig():
    """Assinatura SÓ dos arquivos da pasta + fonte + versão do índice (o config não entra: salvar uma
    classificação não deve reescanear tudo)."""
    h = snapshot()['h']
    return hashlib.md5(('%s|%s|%d' % (h, cfg.get('source', 'ofx'), BG['ver'])).encode()).hexdigest()


def build_folders(emps):
    out = []
    for fid, emp in emps:
        c = cfg['folders'].get(emp, {})
        rules = c.get('rules')
        if rules is None:  # compatível com configs antigas (lista simples de distribuição)
            rules = [{'t': x, 'c': DCLS} for x in c.get('dist', DIST)]
        out.append({'id': fid, 'name': emp, 'partner': c.get('partner', 'Sócio'), 'rules': rules,
                    'classes': c.get('classes', list(CLASSES)), 'ov': c.get('ov', {}),
                    'acc': c.get('acc', {}), 'bank': c.get('bank', {}),
                    'banks': c.get('banks', {}), 'file_banks': c.get('file_banks', {})})
    return out


def bg_state():
    return {'busy': BG['busy'], 'left': BG['left'], 'total': BG['total'], 'pdf_missing': BG['pdf_missing']}


def data_json():
    """Corpo da resposta de /api/data. Lançamentos viajam em formato compacto: [índice do arquivo, ano, mês, dia,
    descrição, valor, categoria, id, tem-lk]; o JS recompõe os campos que são iguais para todo o arquivo
    (empresa, nome, caminho, banco, conta). Isso é ~4x menor que um objeto por lançamento."""
    s = sig()
    with SCAN_LOCK:
        if cache['sig'] != s:
            emps, fi, rows = scan()
            cache.update(sig=s, emps=emps,
                         files_json=json.dumps(fi, ensure_ascii=False, separators=(',', ':')),
                         rows_json='[' + ','.join(rows) + ']',
                         cats=sorted(_CATS, key=_CATS.get))
        emps, fj, rj, cats = cache['emps'], cache['files_json'], cache['rows_json'], cache['cats']
    with CFG_LOCK:  # serializa dentro do lock: ninguém altera o config no meio
        folders = json.dumps(build_folders(emps), ensure_ascii=False, separators=(',', ':'))
    return ('{"folders":%s,"files":%s,"rows":%s,"cats":%s,"root":%s,"sig":"%s","source":"%s","bg":%s}' % (
        folders, fj, rj, json.dumps(cats, ensure_ascii=False), json.dumps(cfg['root'], ensure_ascii=False), s,
        cfg.get('source', 'ofx'), json.dumps(bg_state()))).encode('utf-8')


def data():
    return json.loads(data_json())


def make_xlsx(rows, path, widths=None):
    """Gera um .xlsx simples (só biblioteca padrão)."""
    def cell(r, c, v):
        ref = chr(65 + c) + str(r)
        if isinstance(v, (int, float)):
            return '<c r="%s" s="2"><v>%s</v></c>' % (ref, v)
        st = ' s="1"' if r == 1 else ''
        return '<c r="%s" t="inlineStr"%s><is><t>%s</t></is></c>' % (ref, st, escape(str(v)))
    body = ''.join('<row r="%d">%s</row>' % (i, ''.join(cell(i, j, v) for j, v in enumerate(r)))
                   for i, r in enumerate(rows, 1))
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rel = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    head = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    files = {
        '[Content_Types].xml': head + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>',
        '_rels/.rels': head + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="%s/officeDocument" Target="xl/workbook.xml"/></Relationships>' % rel,
        'xl/workbook.xml': head + '<workbook %s xmlns:r="%s"><sheets><sheet name="Lançamentos" sheetId="1" r:id="rId1"/></sheets></workbook>' % (ns, rel),
        'xl/_rels/workbook.xml.rels': head + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="%s/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="%s/styles" Target="styles.xml"/></Relationships>' % (rel, rel),
        'xl/styles.xml': head + '<styleSheet %s><fonts count="2"><font><sz val="11"/></font><font><b/><sz val="11"/></font></fonts><fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills><borders count="1"><border/></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="3"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf fontId="1" applyFont="1"/><xf numFmtId="4" applyNumberFormat="1"/></cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>' % ns,
        'xl/worksheets/sheet1.xml': head + '<worksheet %s><cols>%s</cols><sheetData>%s</sheetData></worksheet>' % (ns, ''.join('<col min="%d" max="%d" width="%s" customWidth="1"/>' % (k + 1, k + 1, w) for k, w in enumerate(widths or [12, 42, 24, 24, 24, 16])), body),
    }
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
        for k, v in files.items():
            z.writestr(k, v)


class Pdf:
    """Gerador de PDF mínimo (Helvetica, só biblioteca padrão)."""
    W_ = {**{str(d): .556 for d in range(10)}, '.': .278, ',': .278, ' ': .278, '-': .333, 'R': .722, '$': .556, '/': .278}

    def __init__(s, landscape):
        s.W, s.H = (842, 595) if landscape else (595, 842)
        s.M = 36
        s.pages = []
        s.new()

    def new(s):
        s.cur = []
        s.pages.append(s.cur)
        s.y = s.H - s.M

    def tw(s, t, size, bold=False):
        return sum(s.W_.get(c, .58 if bold else .54) for c in t) * size

    def clip(s, t, w, size, bold=False):
        while t and s.tw(t, size, bold) > w:
            t = t[:-2] + '…' if not t.endswith('…') else t[:-2] + '…'
            if len(t) <= 1:
                break
        return t

    def txt(s, x, t, size=9, bold=False, right=False, w=None):
        t = str(t)
        if w:
            t = s.clip(t, w, size, bold)
        if right:
            x -= s.tw(t, size, bold)
        e = t.encode('cp1252', 'replace').decode('latin-1').replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')
        s.cur.append('BT /%s %s Tf %.1f %.1f Td (%s) Tj ET' % ('F2' if bold else 'F1', size, x, s.y, e))

    def rule(s):
        s.cur.append('0.7 G 0.5 w %d %.1f m %d %.1f l S' % (s.M, s.y - 3, s.W - s.M, s.y - 3))

    def down(s, n=13, need=0):
        s.y -= n
        if s.y < s.M + 14 + need:
            return True
        return False

    def save(s, path):
        n = len(s.pages)
        for i, pg in enumerate(s.pages):
            pg.append('BT /F1 8 Tf %d 22 Td (Cofre Contábil  -  página %d de %d) Tj ET'.encode('cp1252').decode('latin-1')
                      % (s.M, i + 1, n))
        out = bytearray(b'%PDF-1.4\n')
        offs = []

        def obj(i, body):
            offs.append(len(out))
            out.extend(b'%d 0 obj\n' % i + body + b'\nendobj\n')
        kids = ' '.join('%d 0 R' % (5 + 2 * i) for i in range(n))
        obj(1, b'<< /Type /Catalog /Pages 2 0 R >>')
        obj(2, ('<< /Type /Pages /Kids [%s] /Count %d >>' % (kids, n)).encode())
        obj(3, b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>')
        obj(4, b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>')
        for i, pg in enumerate(s.pages):
            st = '\n'.join(pg).encode('latin-1', 'replace')
            obj(5 + 2 * i, ('<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] /Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> '
                            '/Contents %d 0 R >>' % (s.W, s.H, 6 + 2 * i)).encode())
            obj(6 + 2 * i, b'<< /Length %d >>\nstream\n' % len(st) + st + b'\nendstream')
        x = len(out)
        out.extend(b'xref\n0 %d\n0000000000 65535 f \n' % (len(offs) + 1))
        for o in offs:
            out.extend(b'%010d 00000 n \n' % o)
        out.extend(b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF' % (len(offs) + 1, x))
        open(path, 'wb').write(bytes(out))


def fmt(v):
    t = 'R$ ' + '{:,.2f}'.format(abs(v)).replace(',', '#').replace('.', ',').replace('#', '.')
    return '-' + t if v < -0.004 else t


def make_pdf(path, b):
    p = Pdf(b.get('mode') == 'landscape')
    L, R = p.M, p.W - p.M
    p.y = p.H - p.M - 6
    p.txt(L, 'Relatório financeiro', 16, True)
    p.down(16)
    p.txt(L, b.get('title', ''), 10, w=R - L)
    p.down(18)
    p.txt(L, 'Entradas: %s     Saídas: %s     Resultado: %s     Não incluído: %s transações' % (
        fmt(b['i']), fmt(b['o']), fmt(b['i'] - b['o']), b['cut']), 10, True)
    p.down(22)
    cw = [(R - L) * .40, (R - L) * .20, (R - L) * .20, (R - L) * .20]
    xs = [L, L + cw[0], L + cw[0] + cw[1], L + cw[0] + cw[1] + cw[2]]

    def ghead():
        p.txt(xs[0], 'Grupo', 9, True)
        for k, h in enumerate(('Entradas', 'Saídas', 'Saldo'), 1):
            p.txt(xs[k] + cw[k] - 6, h, 9, True, right=True)
        p.rule()
        p.down(14)
    ghead()
    for g in b['groups']:
        if p.y < p.M + 30:
            p.new()
            ghead()
        p.txt(xs[0], g[0], 9, w=cw[0] - 8)
        for k in (1, 2, 3):
            p.txt(xs[k] + cw[k] - 6, fmt(g[k]), 9, right=True)
        p.down(13)
    p.down(10)
    # lançamentos
    wd, wg, wv = 58, (R - L) * .22, 82
    xd, xs2 = L, L + 64
    xg = R - wv - wg - 10
    xv = R

    def rhead():
        p.txt(xd, 'Data', 9, True)
        p.txt(xs2, 'Descrição', 9, True)
        p.txt(xg, 'Grupo', 9, True)
        p.txt(xv, 'Valor', 9, True, right=True)
        p.rule()
        p.down(14)
    if p.y < p.M + 60:
        p.new()
    p.txt(L, 'Lançamentos incluídos (%d)' % len(b['rows']), 11, True)
    p.down(16)
    rhead()
    for r in b['rows']:
        if p.y < p.M + 18:
            p.new()
            rhead()
        p.txt(xd, r[0], 8.5)
        p.txt(xs2, r[1], 8.5, w=xg - xs2 - 8)
        p.txt(xg, r[2], 8.5, w=wg)
        p.txt(xv, fmt(r[3]), 8.5, right=True)
        p.down(12.5)
    p.save(path)


def reveal_native(p):
    if sys.platform.startswith('win'):
        # string única com aspas: com lista, caminhos com espaço fazem o Explorer abrir "Documentos"
        subprocess.Popen('explorer /select,"%s"' % os.path.normpath(p))
    elif sys.platform == 'darwin':
        subprocess.Popen(['open', '-R', p])
    else:
        subprocess.Popen(['xdg-open', os.path.dirname(p)])


def open_native(p):
    if sys.platform.startswith('win'):
        os.startfile(p)
    else:
        subprocess.Popen(['open' if sys.platform == 'darwin' else 'xdg-open', p])


@lru_cache(maxsize=8)
def _hann(n):
    return np.hanning(n)


class AudioCaptureHub:
    def __init__(self):
        self.lock = threading.Lock()
        self.subscribers = set()
        self.running = False

    def is_available(self):
        return sc is not None and np is not None

    def subscribe(self):
        q = queue.Queue(maxsize=4)
        with self.lock:
            self.subscribers.add(q)
            if not self.running and self.is_available():
                self.running = True
                threading.Thread(target=self._run, daemon=True).start()
        return q

    def unsubscribe(self, q):
        with self.lock:
            self.subscribers.discard(q)

    def _run(self):
        import warnings
        warnings.filterwarnings('ignore')
        while True:
            with self.lock:
                if not self.subscribers:
                    self.running = False
                    return
            try:
                sp = sc.default_speaker()
                if not sp:
                    time.sleep(0.3)
                    continue
                mic = sc.get_microphone(id=str(sp.name), include_loopback=True)
                with mic.recorder(samplerate=44100, blocksize=1024) as rec:
                    while True:
                        with self.lock:
                            if not self.subscribers:
                                self.running = False
                                return
                            subs = list(self.subscribers)
                        data = rec.record(numframes=1024)
                        mono = data.mean(axis=1)
                        windowed = mono * _hann(len(mono))
                        fft = np.abs(np.fft.rfft(windowed))[:64]
                        scaled = np.clip(fft * 35.0, 0, 255).astype(int).tolist()
                        for s in subs:
                            try:
                                s.put_nowait(scaled)
                            except queue.Full:
                                pass
            except Exception:
                time.sleep(0.4)


audio_hub = AudioCaptureHub()


_PAGE = {'mt': None, 'b': b''}


def page_bytes():
    path = os.path.join(HERE, 'index.html')
    mt = os.stat(path).st_mtime_ns
    if _PAGE['mt'] != mt:
        with open(path, 'rb') as f:
            _PAGE.update(mt=mt, b=f.read())
    return _PAGE['b']


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def out(self, obj, code=200, ctype='application/json', raw=None):
        body = raw if raw is not None else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def ok_host(self):
        return self.headers.get('Host', '').split(':')[0] in ('127.0.0.1', 'localhost')

    def do_GET(self):
        if not self.ok_host():
            return self.out({}, 403)
        p = urlparse(self.path).path
        if p == '/':
            return self.out(None, ctype='text/html; charset=utf-8', raw=page_bytes())
        if p == '/splash':
            return self.out(None, ctype='text/html; charset=utf-8', raw=SPLASH_HTML.encode('utf-8'))
        if p == '/api/data':
            return self.out(None, raw=data_json())
        if p == '/api/pdfs':
            dl = os.path.join(os.path.expanduser('~'), 'Downloads')
            prune_pdfs()  # remove do histórico o que foi apagado/movido
            return self.out({'dir': dl, 'items': [dict(x, exists=True) for x in cfg['pdfs']]})
        if p == '/api/sig':
            return self.out({'sig': sig(), 'bg': bg_state()})
        if p == '/api/audio-status':
            return self.out({'available': audio_hub.is_available()})
        if p == '/api/audio-stream':
            if not audio_hub.is_available():
                return self.out({'error': 'soundcard/numpy não disponíveis'}, 501)
            self.close_connection = True
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Cache-Control', 'no-cache')
            self.send_header('Connection', 'close')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            q = audio_hub.subscribe()
            try:
                while True:
                    try:
                        bins = q.get(timeout=0.8)
                        self.wfile.write(f'data: {json.dumps(bins)}\n\n'.encode('utf-8'))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b': ping\n\n')
                        self.wfile.flush()
            except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, OSError):
                pass
            except Exception:
                pass
            finally:
                audio_hub.unsubscribe(q)
            return
        self.out({}, 404)

    def do_POST(self):
        if not self.ok_host():
            return self.out({}, 403)
        og = self.headers.get('Origin')
        if og and og not in (f'http://127.0.0.1:{PORT}', f'http://localhost:{PORT}'):
            return self.out({}, 403)  # bloqueia páginas de outros sites falando com o app
        n = int(self.headers.get('Content-Length', 0))
        b = json.loads(self.rfile.read(n) or b'{}')
        p = urlparse(self.path).path
        if p == '/api/config':
            try:
                with CFG_LOCK:
                    for x in b:
                        cfg['folders'][x['name']] = {k: x[k] for k in CFG_KEYS if k in x}
                    save_cfg()
                return self.out({'ok': 1})
            except Exception as e:
                import traceback
                log_err('config: ' + traceback.format_exc())
                return self.out({'error': 'Não consegui salvar: %s' % e})
        if p == '/api/root':
            d = os.path.abspath(os.path.expanduser(b.get('path', '')))
            if not os.path.isdir(d):
                return self.out({'error': 'Pasta não encontrada: ' + d})
            with CFG_LOCK:
                cfg['root'] = d
                save_cfg()
            _SNAP['t'] = 0
            BG_EVT.set()
            return self.out({'ok': 1})
        if p == '/api/source':
            src = b.get('source')
            if src not in ('ofx', 'pdf'):
                return self.out({'error': 'Fonte inválida.'})
            if src == 'pdf':
                import importlib.util
                if importlib.util.find_spec('pymupdf') is None:   # só verifica; nada é carregado
                    return self.out({'error': 'Falta a biblioteca de leitura de PDF. Rode: python -m pip install pymupdf '
                                              '(ou refaça o build.bat) e tente de novo.'})
                BG['pdf_missing'] = False
            with CFG_LOCK:
                cfg['source'] = src
                save_cfg()
            _SNAP['t'] = 0
            BG_EVT.set()          # confere já os arquivos da fonte escolhida (se algo estiver pendente)
            return self.out({'ok': 1, 'source': src})
        if p == '/api/browse':
            import traceback
            # 1) diálogo nativo do pywebview (não depende de tkinter)
            if WINDOW is not None:
                try:
                    import webview
                    kind = getattr(getattr(webview, 'FileDialog', None), 'FOLDER', None) or webview.FOLDER_DIALOG
                    res = WINDOW.create_file_dialog(kind)
                    return self.out({'path': (res[0] if res else '')})
                except Exception:
                    log_err('browse/webview: ' + traceback.format_exc())
            # 2) reserva: tkinter em processo separado
            try:
                import tempfile
                fd, tmp = tempfile.mkstemp(suffix='.txt')
                os.close(fd)
                cmd = [sys.executable, '--pick-folder', tmp] if FROZEN else \
                      [sys.executable, os.path.abspath(__file__), '--pick-folder', tmp]
                r = subprocess.run(cmd, timeout=300, capture_output=True, text=True)
                chosen = open(tmp, encoding='utf-8').read().strip()
                os.remove(tmp)
                if not chosen and r.returncode != 0:
                    log_err('browse/tk: ' + (r.stderr or 'código %s' % r.returncode))
                    return self.out({'path': '', 'error': 'Não consegui abrir o seletor de pastas (veja %s).' % LOG})
                return self.out({'path': chosen})
            except Exception:
                log_err('browse/tk: ' + traceback.format_exc())
                return self.out({'path': '', 'error': 'Não consegui abrir o seletor de pastas (veja %s).' % LOG})
        if p == '/api/quit':
            self.out({'ok': 1, 'mode': 'window' if WINDOW is not None else 'browser'})
            threading.Thread(target=do_quit, daemon=True).start()
            return
        if p == '/api/export':
            try:
                dl = os.path.join(os.path.expanduser('~'), 'Downloads')
                os.makedirs(dl, exist_ok=True)
                csv_mode = b.get('format') == 'csv'
                nome = re.sub(r'\W+', '_', b.get('name', 'relatorio')) + '_' + datetime.now().strftime('%Y%m%d_%H%M%S') + ('.csv' if csv_mode else '.xlsx')
                path = os.path.join(dl, nome)
                if csv_mode:
                    # CSV padrão brasileiro: separador ';', decimal com vírgula, UTF-8 com BOM
                    with open(path, 'w', encoding='utf-8-sig', newline='') as fh:
                        w = csv.writer(fh, delimiter=';', lineterminator='\r\n')
                        for r in b['rows']:
                            # coluna 4 (Valor) sempre com 2 casas e vírgula; demais números ficam como estão
                            w.writerow([('%.2f' % c).replace('.', ',') if k == 3 and isinstance(c, (int, float)) else c for k, c in enumerate(r)])
                    reveal_native(path)
                else:
                    make_xlsx(b['rows'], path, b.get('widths'))
                    open_native(path)
                return self.out({'path': path})
            except Exception as e:
                return self.out({'error': 'Não consegui gerar a planilha: %s' % e})
        if p == '/api/pdf':
            try:
                dl = os.path.join(os.path.expanduser('~'), 'Downloads')
                os.makedirs(dl, exist_ok=True)
                path = os.path.join(dl, 'relatorio_%s_%s.pdf' % (b.get('mode', 'retrato'), datetime.now().strftime('%Y%m%d_%H%M%S')))
                make_pdf(path, b)
                cfg['pdfs'].insert(0, {'path': path, 'name': os.path.basename(path), 'mode': b.get('mode'),
                                       'title': b.get('title', ''), 'when': datetime.now().isoformat(timespec='seconds')})
                del cfg['pdfs'][50:]
                save_cfg()
                open_native(path)
                return self.out({'path': path})
            except Exception as e:
                return self.out({'error': 'Não consegui gerar o PDF: %s' % e})
        if p in ('/api/openpdf', '/api/revealpdf'):
            ok = [x['path'] for x in cfg['pdfs']]
            if b.get('path') not in ok or not os.path.isfile(b['path']):
                return self.out({'error': 'Arquivo não encontrado (foi movido ou apagado).'})
            (open_native if p == '/api/openpdf' else reveal_native)(b['path'])
            return self.out({'ok': 1})
        if p == '/api/open':
            root = os.path.realpath(cfg['root'])
            full = os.path.realpath(os.path.join(root, b.get('path', '')))
            if not full.startswith(root + os.sep) or not os.path.isfile(full):
                return self.out({'error': 'Arquivo não encontrado.'})
            open_native(full)
            return self.out({'ok': 1})
        if p == '/api/reveal':
            root = os.path.realpath(cfg['root'])
            req_p = b.get('path', '').replace('/', os.sep).replace('\\', os.sep)
            full = os.path.realpath(os.path.join(root, req_p))
            if not full.startswith(root + os.sep) and full != root:
                return self.out({'error': 'Caminho fora da pasta permitida.'})
            if not os.path.exists(full):
                return self.out({'error': 'Arquivo não encontrado no disco.'})
            reveal_native(full)
            return self.out({'ok': 1})
        self.out({}, 404)


QUITTING = False


# ───────── Abertura: cadeado em janela transparente → janela principal "liga" como uma TV ─────────
SPLASH_ON = os.environ.get('COFRE_SEM_SPLASH') != '1'   # defina COFRE_SEM_SPLASH=1 para desligar a abertura animada
SPLASH = None
SPLASH_HTML = """<!doctype html><html><head><meta charset="utf-8"><style>
html,body{margin:0;height:100%;background:transparent;overflow:hidden;user-select:none;cursor:default}
body{display:flex;align-items:center;justify-content:center}
.w{position:relative;width:240px;height:240px;display:flex;align-items:center;justify-content:center;transition:transform .6s ease,opacity .6s ease}
.w.out{opacity:0;transform:scale(1.25)}
.ring{position:absolute;inset:0;width:240px;height:240px}
.ring .tr{stroke:rgba(255,255,255,.2)}
.ring .ar{stroke:#da7a55;stroke-linecap:round;stroke-dasharray:150 478;transform-origin:50% 50%;animation:spin 1.3s linear infinite}
.done .ring .ar{animation:none;stroke-dasharray:628 0;transition:stroke-dasharray .35s ease}
@keyframes spin{to{transform:rotate(360deg)}}
svg.lock{position:relative;width:80px;height:96px;color:#da7a55;overflow:visible}
.sh-g{transform-box:fill-box;transform-origin:0% 100%}
.bd{transform-box:fill-box;transform-origin:center}
.done .sh-g{animation:qOpen .85s cubic-bezier(.4,0,.2,1) forwards}
.done .bd{animation:qPop .4s .5s ease both}
@keyframes qOpen{0%{transform:translateY(0) rotate(0)}22%{transform:translateY(3px) rotate(0)}58%{transform:translateY(-15px) rotate(0)}100%{transform:translateY(-15px) rotate(-20deg)}}
@keyframes qPop{0%{transform:scale(1)}50%{transform:scale(1.09)}100%{transform:scale(1)}}
</style></head><body><div class="w" id="w">
<svg class="ring" viewBox="0 0 240 240" fill="none"><circle class="tr" cx="120" cy="120" r="100" stroke-width="3"/><circle class="ar" cx="120" cy="120" r="100" stroke-width="3.5"/></svg>
<svg class="lock" viewBox="0 0 80 96" fill="none"><defs><mask id="k"><rect width="80" height="96" fill="#fff"/><circle cx="40" cy="62" r="8" fill="#000"/><rect x="36.5" y="62" width="7" height="11" rx="3.5" fill="#000"/></mask></defs>
<g class="sh-g"><path d="M20 44 L20 26 Q20 8 40 8 Q60 8 60 26 L60 44" stroke="currentColor" stroke-width="9" stroke-linecap="round"/></g>
<g class="bd"><rect x="8" y="42" width="64" height="46" rx="10" fill="currentColor" mask="url(#k)"/></g></svg>
</div><script>
function finish(){var w=document.getElementById('w');w.classList.add('done');setTimeout(function(){w.classList.add('out')},1150)}
</script></body></html>"""


def _on_ui(form, fn):
    from System import Func, Type
    if form.InvokeRequired:
        form.Invoke(Func[Type](fn))
    else:
        fn()


def center_main():
    """Centraliza a janela principal na área útil da tela (sem cobrir a barra de tarefas) e limita o
    tamanho ao que cabe na tela. O pywebview aplica a escala do Windows duas vezes e joga a janela pro canto."""
    from System.Drawing import Point, Size
    from System.Windows.Forms import Screen
    f = WINDOW.native

    def _f():
        wa = Screen.PrimaryScreen.WorkingArea
        w, h = min(f.Width, wa.Width), min(f.Height, wa.Height)
        if (w, h) != (f.Width, f.Height):
            f.Size = Size(w, h)
        f.Location = Point(wa.X + (wa.Width - w) // 2, wa.Y + (wa.Height - h) // 2)
    _on_ui(f, _f)


def center_only():
    """Caminho sem abertura animada: espera a janela existir e centraliza."""
    import traceback
    try:
        WINDOW.events.shown.wait(30)
        center_main()
    except Exception:
        log_err('center_only: ' + traceback.format_exc())


def prep_splash():
    """Cadeado sem fundo: o WebView2 fica transparente e, por baixo dele, a janela tem uma cor-chave
    (#010101) que o Windows torna invisível. (Só a cor-chave não bastava: o WebView2 pintava por cima.)"""
    from System.Drawing import Color, Point
    from System.Windows.Forms import FormStartPosition
    f = SPLASH.native

    def _f():
        key = Color.FromArgb(255, 1, 1, 1)
        f.BackColor = key
        f.TransparencyKey = key
        wv = getattr(getattr(f, 'browser', None), 'webview', None) or getattr(f, 'webview', None)
        if wv is not None:
            wv.DefaultBackgroundColor = Color.Transparent
        try:
            # fora da barra de tarefas SEM recriar a janela (ShowInTaskbar = False recria o handle e derruba o WebView2)
            import ctypes
            u = ctypes.WinDLL('user32', use_last_error=True)
            u.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
            u.GetWindowLongW.restype = ctypes.c_int
            u.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
            hwnd = int(f.Handle.ToInt64())
            u.SetWindowLongW(hwnd, -20, u.GetWindowLongW(hwnd, -20) | 0x00000080)   # WS_EX_TOOLWINDOW
        except Exception:
            pass
        f.StartPosition = FormStartPosition.Manual
        f.Location = Point(-10000, -10000)   # aparece fora da tela e só vai pro centro depois da escala do DPI
    _on_ui(f, _f)


def center_splash():
    from System.Drawing import Point
    from System.Windows.Forms import Screen
    f = SPLASH.native

    def _f():
        b = Screen.PrimaryScreen.Bounds
        f.Location = Point(b.X + (b.Width - f.Width) // 2, b.Y + (b.Height - f.Height) // 2)
    _on_ui(f, _f)


def startup():
    """Roda depois que o GUI sobe: espera o app carregar, fecha o cadeado e "liga" a janela principal."""
    import traceback
    try:
        # a janela do cadeado é criada depois da principal: espera ela existir antes de configurar
        for _ in range(100):
            if SPLASH.native is not None:
                break
            time.sleep(0.1)
        try:
            prep_splash()
        except Exception:
            log_err('prep_splash: ' + traceback.format_exc())
        SPLASH.show()
        time.sleep(0.3)   # deixa o WinForms aplicar a escala do DPI antes de centralizar
        try:
            center_splash()
        except Exception:
            log_err('center_splash: ' + traceback.format_exc())
        t0 = time.time()
        WINDOW.events.loaded.wait(60)
        for _ in range(150):  # até 15 s esperando a página terminar de carregar os dados
            try:
                if WINDOW.evaluate_js('!!window.__ready'):
                    break
            except Exception:
                pass
            time.sleep(0.1)
        time.sleep(max(0, 2.4 - (time.time() - t0)))  # o cadeado fica pelo menos um tempinho na tela
        try:
            SPLASH.evaluate_js('finish()')
        except Exception:
            log_err('splash finish: ' + traceback.format_exc())
        time.sleep(1.9)
        try:
            SPLASH.destroy()
        except Exception:
            log_err('splash destroy: ' + traceback.format_exc())
        try:
            center_main()  # antes de aparecer: nada de janela "pulando" pela tela
        except Exception:
            log_err('center_main: ' + traceback.format_exc())
        WINDOW.show()  # já com a barra normal do Windows
        time.sleep(0.2)
        try:
            center_main()  # confere de novo depois do primeiro show (o Windows pode reescalar a janela)
        except Exception:
            pass
        time.sleep(0.2)
        try:
            WINDOW.evaluate_js('window.tvOn&&window.tvOn()')
        except Exception:
            pass
        time.sleep(1.7)
    except Exception:
        log_err('startup: ' + traceback.format_exc())
    finally:
        try:
            WINDOW.show()
        except Exception:
            pass


def do_quit():
    """Encerra o app (chamado depois que o usuário confirmou no pop-up)."""
    global QUITTING
    QUITTING = True
    time.sleep(0.15)
    if WINDOW is not None:
        try:
            WINDOW.destroy()
            time.sleep(2.5)
        except Exception:
            import traceback
            log_err('quit: ' + traceback.format_exc())
    os._exit(0)


def on_closing():
    """Clique no X da janela: cancela o fechamento e pede confirmação na tela."""
    if QUITTING:
        return True

    def ask():
        try:
            ok = WINDOW.evaluate_js('(window.askQuit&&window.askQuit())||false')
        except Exception:
            ok = False
        if not ok:  # a página não respondeu: nunca deixa o usuário preso
            do_quit()
    threading.Thread(target=ask, daemon=True).start()
    return False


def pick_folder(outfile):
    import tkinter as tk
    from tkinter import filedialog
    r = tk.Tk()
    r.withdraw()
    r.attributes('-topmost', 1)
    d = filedialog.askdirectory()
    with open(outfile, 'w', encoding='utf-8') as f:
        f.write(d or '')


def main():
    prune_pdfs()
    load_index()
    url = f'http://127.0.0.1:{PORT}/'
    try:
        srv = ThreadingHTTPServer(('127.0.0.1', PORT), H)
    except OSError:  # porta ocupada: provavelmente o app já está aberto, só abre outra janela nele
        srv = None
    if srv:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        threading.Thread(target=bg_loop, daemon=True).start()
    try:
        import webview  # janela própria (pip install pywebview)
        global WINDOW
        global SPLASH
        if SPLASH_ON:
            # a janela principal nasce escondida (e vira a "master"); só o cadeado aparece, em janela transparente
            WINDOW = webview.create_window('Cofre Contábil', url + '?w=1', width=1280, height=820,
                                           hidden=True, background_color='#000000')
            SPLASH = webview.create_window('Cofre Contábil', url + 'splash', width=300, height=300,
                                           frameless=True, on_top=True, resizable=False, easy_drag=False,
                                           hidden=True, background_color='#010101', shadow=False)
            WINDOW.events.closing += on_closing
            webview.start(startup)
        else:
            WINDOW = webview.create_window('Cofre Contábil', url, width=1280, height=820)
            WINDOW.events.closing += on_closing
            webview.start(center_only)
        return
    except Exception:
        import traceback
        log_err('webview: ' + traceback.format_exc())
        WINDOW = None
    # fallback: navegador padrão
    print('Cofre Contábil rodando em', url, '(Ctrl+C para sair)')
    webbrowser.open(url)
    if srv:
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    if len(sys.argv) > 2 and sys.argv[1] == '--pick-folder':
        pick_folder(sys.argv[2])
    else:
        main()
