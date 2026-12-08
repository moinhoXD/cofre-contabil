# -*- coding: utf-8 -*-
"""Leitura de extratos bancários em PDF -> lançamentos no mesmo molde do OFX.

Este módulo só é importado quando o switch do app está em "PDF" (import preguiçoso): no modo OFX
nada daqui é carregado, então a abertura do app não fica mais lenta.

Uso solto, para testar um PDF:   python pdf_extrato.py "C:\\caminho\\extrato.pdf"
"""
import os
import re
import sys
import unicodedata

PARSER_VERSION = 1

_MES = {'jan': 1, 'fev': 2, 'mar': 3, 'abr': 4, 'mai': 5, 'jun': 6, 'jul': 7, 'ago': 8, 'set': 9, 'out': 10,
        'nov': 11, 'dez': 12, 'janeiro': 1, 'fevereiro': 2, 'marco': 3, 'abril': 4, 'maio': 5, 'junho': 6,
        'julho': 7, 'agosto': 8, 'setembro': 9, 'outubro': 10, 'novembro': 11, 'dezembro': 12}

# (regex sobre o texto normalizado da 1ª página, nome do banco) — mais específico primeiro
_BANCOS = [
    (r'sicredi', 'Sicredi'), (r'sicoob|bancoob', 'Sicoob'), (r'bradesco', 'Bradesco'),
    (r'banco\s*ita[uú]|\bita[uú]\s*(?:unibanco|empresas|bba)|\bita[uú]\b', 'Itaú'),
    (r'banco do brasil|bancodobrasil|\bbb\.com\.br', 'Banco do Brasil'), (r'santander', 'Santander'),
    (r'caixa econ|caixa\.gov|caixa federal|\bcef\b', 'Caixa Econômica'),
    (r'banco\s*inter\b|bancointer|\binter\s*(?:pj|empresas)\b', 'Banco Inter'),
    (r'nubank|nu pagamentos|nu financeira', 'Nubank'), (r'\bc6\s*bank|c6bank', 'C6 Bank'),
    (r'cresol', 'Cresol'), (r'unicred', 'Unicred'), (r'viacredi|\bailos\b', 'Viacredi'), (r'banrisul', 'Banrisul'),
    (r'banco safra|\bsafra\b', 'Banco Safra'), (r'banco original', 'Banco Original'), (r'picpay', 'PicPay'),
    (r'pagbank|pagseguro', 'PagBank'), (r'mercado\s*pago|mercadopago', 'Mercado Pago'), (r'\bstone\b', 'Stone'),
    (r'btg pactual|\bbtg\b', 'BTG Pactual'), (r'\bcora\b', 'Banco Cora'), (r'\bneon\b', 'Banco Neon'),
    (r'banco bmg|\bbmg\b', 'Banco BMG'), (r'sofisa', 'Banco Sofisa'), (r'\bxp\s*(?:inc|invest)', 'XP Investimentos'),
    (r'\bbrb\b', 'BRB'), (r'banco do nordeste|\bbnb\b', 'Banco do Nordeste'), (r'banestes', 'Banestes'),
    (r'ef[ií] bank|gerencianet', 'Efí Bank'), (r'asaas', 'Asaas'), (r'infinitepay', 'InfinitePay'),
]

# nomes de arquivo que quase certamente NÃO são extratos (evita abrir PDFs à toa)
_NAO_EXTRATO = re.compile(r'(^|[\W_])(nf|nfe|nfse|nota|das|darf|gps|guia|boleto|comprovante|contrato|recibo|'
                          r'holerite|folha|fgts|esocial|dctf|sped|certidao|procuracao|alvara)([\W_]|$)')

_NUM = r'\d{1,3}(?:\.\d{3})+,\d{2}|\d+,\d{2}'
_AMT = re.compile(r'^(?P<p1>[(\-+–])?(?:R\$)?(?P<p2>[\-+–])?(?P<n>' + _NUM + r')(?P<s1>[)\-+–])?(?P<s2>CR|DB|C|D)?$', re.I)
_DATA = re.compile(r'^(\d{1,2})[/.\-](\d{1,2})(?:[/.\-](\d{4}|\d{2}))?$')
_SO_DATA = re.compile(r'^(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4}|\d{2})$')

_PAPEL = {'credito': 'credit', 'creditos': 'credit', 'entrada': 'credit', 'entradas': 'credit', 'cred': 'credit',
          'debito': 'debit', 'debitos': 'debit', 'saida': 'debit', 'saidas': 'debit', 'deb': 'debit',
          'valor': 'value', 'valores': 'value', 'saldo': 'balance'}

_DEB = re.compile(r'(pagamento|pgto|pag\b|pix enviado|pix env|transf\w* env|enviad|debito|\bdeb\b|saque|tarifa|'
                  r'\btar\b|compra|boleto|ted env|doc env|cheque|\biof\b|juros|encargo|imposto|\bdas\b|darf|fgts|'
                  r'saida|mensalidade|anuidade|seguro)')
_CRED = re.compile(r'(recebimento|recebido|receb\b|credito|\bcred\b|deposito|transf\w* receb|estorno|devolu|'
                   r'resgate|rendimento|pix receb|liquidacao)')


def _norm(s):
    return ''.join(c for c in unicodedata.normalize('NFD', (s or '').lower()) if unicodedata.category(c) != 'Mn')


def _amount(tok):
    """'-1.234,56' / '1.234,56 D' / '(100,00)' -> (valor_absoluto, sinal) com sinal +1, -1 ou 0 (desconhecido)."""
    m = _AMT.match(tok.strip())
    if not m:
        return None
    v = float(m['n'].replace('.', '').replace(',', '.'))
    p1, p2, s1, s2 = (m['p1'] or ''), (m['p2'] or ''), (m['s1'] or ''), (m['s2'] or '').upper()
    if p1 in ('(', '-', '–') or p2 in ('-', '–') or s1 in (')', '-', '–') or s2 in ('D', 'DB'):
        return v, -1
    if p1 == '+' or p2 == '+' or s1 == '+' or s2 in ('C', 'CR'):
        return v, 1
    return v, 0


# ------------------------------------------------------------------ extração de linhas com posição
def _linhas(page):
    """Agrupa as palavras da página em linhas: [{'tk': [(texto,x0,x1)], 'y0':, 'y1':}] (de cima para baixo)."""
    ws = page.get_text('words')
    ws.sort(key=lambda w: ((w[1] + w[3]) / 2, w[0]))
    linhas = []
    for w in ws:
        x0, y0, x1, y1, t = w[0], w[1], w[2], w[3], w[4]
        yc = (y0 + y1) / 2
        L = linhas[-1] if linhas else None
        if L is not None and abs(yc - L['yc']) <= max(2.0, (L['y1'] - L['y0']) * 0.45):
            L['tk'].append([t, x0, x1])
            L['y0'], L['y1'] = min(L['y0'], y0), max(L['y1'], y1)
        else:
            linhas.append({'tk': [[t, x0, x1]], 'y0': y0, 'y1': y1, 'yc': yc})
    for L in linhas:
        L['tk'].sort(key=lambda a: a[1])
        L['tk'] = _juntar(L['tk'])
    return linhas


_PREFIXO = re.compile(r'^[(\-+–]?(?:R\$)?[\-+–]?$')
_SUFIXO = re.compile(r'^(?:C|D|CR|DB|\)|[\-+–]|\(\+\)|\(-\))$', re.I)


def _juntar(tk):
    """Cola sinais/moeda/C-D soltos ao valor: '-' 'R$' '100,00' 'D' -> '-R$100,00D'; remove 'R$' sozinho."""
    out = []
    for t in tk:
        t = list(t)
        if out and t[1] - out[-1][2] < 8:
            p = out[-1]
            if p[0] and _PREFIXO.match(p[0]) and _PREFIXO.match(t[0]) and _PREFIXO.match(p[0] + t[0]):  # '-' + 'R$'
                p[0] += t[0]
                p[2] = t[2]
                continue
            if p[0] and _PREFIXO.match(p[0]) and _AMT.match(p[0] + t[0]):          # prefixo + valor
                p[0] += t[0]
                p[2] = t[2]
                continue
            if _AMT.match(p[0]) and _SUFIXO.match(t[0]) and _AMT.match(p[0] + t[0].replace('(+)', '+').replace('(-)', '-')):
                p[0] += t[0].replace('(+)', '+').replace('(-)', '-')                # valor + sufixo
                p[2] = t[2]
                continue
        out.append(t)
    return [t for t in out if t[0] != 'R$']


# ------------------------------------------------------------------ datas / período / banco
def _data_inicio(tk, i=0):
    """Data no início de tk[i:]: devolve (dia, mes, ano|None, tokens_consumidos) ou None."""
    if i >= len(tk):
        return None
    t0 = tk[i][0].strip(',;')
    m = _DATA.match(t0)
    if m:
        d, mo = int(m[1]), int(m[2])
        if 1 <= d <= 31 and 1 <= mo <= 12:
            a = m[3]
            a = None if a is None else (int(a) if len(a) == 4 else 2000 + int(a))
            n = 1
            # BB: duas datas seguidas (balancete + movimento) -> consome as duas
            if i + 1 < len(tk) and _SO_DATA.match(tk[i + 1][0]):
                n = 2
            return d, mo, a, n
        return None
    if re.fullmatch(r'\d{1,2}', t0) and i + 1 < len(tk):
        j = i + 1
        t1 = _norm(tk[j][0]).strip('.,')
        if t1 == 'de' and j + 1 < len(tk):
            j += 1
            t1 = _norm(tk[j][0]).strip('.,')
        if t1 in _MES and 1 <= int(t0) <= 31:
            mo, a = _MES[t1], None
            j += 1
            if j < len(tk) and _norm(tk[j][0]) == 'de' and j + 1 < len(tk) and re.fullmatch(r'20\d\d', tk[j + 1][0]):
                a, j = int(tk[j + 1][0]), j + 2
            elif j < len(tk) and re.fullmatch(r'20\d\d', tk[j][0]):
                a, j = int(tk[j][0]), j + 1
            return int(t0), mo, a, j - i
    return None


def _periodo(texto):
    """(ano_ini, mes_ini, ano_fim, mes_fim) a partir de 'dd/mm/aaaa a dd/mm/aaaa' ou 'mês/aaaa'."""
    t = _norm(texto)
    m = re.search(r'(\d{2})/(\d{2})/(\d{4})\s*(?:a|ate|-|–)\s*(\d{2})/(\d{2})/(\d{4})', t)
    if m:
        return int(m[3]), int(m[2]), int(m[6]), int(m[5])
    m = re.search(r'\b(janeiro|fevereiro|marco|abril|maio|junho|julho|agosto|setembro|outubro|novembro|dezembro|'
                  r'jan|fev|mar|abr|mai|jun|jul|ago|set|out|nov|dez)[a-z]*\s*(?:/|de|-)\s*(20\d\d)', t)
    if m:
        mo = _MES.get(m[1])
        if mo:
            return int(m[2]), mo, int(m[2]), mo
    m = re.search(r'(?<![\d/])(\d{2})/(20\d\d)(?!\d)', t)
    if m and 1 <= int(m[1]) <= 12:
        return int(m[2]), int(m[1]), int(m[2]), int(m[1])
    return None


def _acha_banco(texto, caminho):
    t = _norm(texto)
    for rx, nome in _BANCOS:
        if re.search(rx, t):
            return nome
    p = _norm(caminho.replace('\\', '/'))
    for rx, nome in _BANCOS:
        if re.search(rx, p):
            return nome
    return 'Banco desconhecido'


def _acha_conta(texto):
    m = re.search(r'(?:conta(?:\s*corrente)?|c/c)\s*[:\-]?\s*(\d[\d.\-]{2,14}\d)', texto, re.I)
    return m[1] if m else ''


# ------------------------------------------------------------------ cabeçalho de colunas
def _ancoras(tk):
    """Se a linha for o cabeçalho da tabela (Crédito/Débito/Valor/Saldo...), devolve as colunas numéricas."""
    achados = []
    for i, (t, x0, x1) in enumerate(tk):
        papel = _PAPEL.get(_norm(t).strip('.:()'))
        if papel:
            if i + 1 < len(tk) and re.fullmatch(r'\(?r\$\)?', _norm(tk[i + 1][0])) and tk[i + 1][1] - x1 < 10:
                x1 = tk[i + 1][2]
            achados.append((papel, x0, (x0 + x1) / 2, x1))
    papeis = {a[0] for a in achados}
    if len(achados) >= 2 and len(papeis) >= 2:
        return achados
    return None


def _papel_do_valor(tok, anc):
    x0, x1 = tok[1], tok[2]
    xc = (x0 + x1) / 2
    melhor, dist = None, 1e9
    for papel, a0, ac, a1 in anc:
        d = min(abs(xc - ac), abs(x1 - a1), abs(x0 - a0))
        if d < dist:
            melhor, dist = papel, d
    return melhor if dist <= 140 else None


# ------------------------------------------------------------------ parser principal
def parse_linhas(paginas, ano_hint=None, mes_hint=None, periodo=None):
    """paginas: lista de listas de linhas. Devolve lista de (ano, mes, dia, descricao, valor)."""
    out = []
    ano_ctx = ano_hint
    atual = None            # data vigente (dia, mes, ano) de cabeçalhos "02 de junho de 2026"
    prev_bal = None
    anc = None

    def ano_de(d, mo, a):
        if a:
            return a
        if periodo:
            ai, mi, af, mf = periodo
            if ai == af:
                return ai
            return ai if mo >= mi else af
        return ano_ctx or ano_hint or 0

    for linhas in paginas:
        ult = None          # último lançamento criado nesta página (para descrições que quebram de linha)
        ult_y1 = None
        pendente = None     # texto de uma linha com data e sem valor (descrição que continua na próxima linha)
        for L in linhas:
            tk = L['tk']
            if not tk:
                continue
            h = _ancoras(tk)
            if h:
                anc = h
                ult = None
                continue
            dt = _data_inicio(tk)
            ini = dt[3] if dt else 0
            if dt and dt[2]:
                ano_ctx = dt[2]
            resto = tk[ini:]
            vals = [(i, t) for i, t in enumerate(resto) if _amount(t[0])]
            texto_tokens = [t[0] for i, t in enumerate(resto) if not _amount(t[0]) and t[0] != 'R$']
            desc = re.sub(r'\s+', ' ', ' '.join(texto_tokens)).strip(' -–:|')
            dn = re.sub(r'\s+', '', _norm(desc))

            # linhas de saldo / totais: só atualizam o saldo corrente
            eh_saldo = dn.startswith(('saldo', 'sdo', 'sldo')) or (not dt and 'saldo' in dn)
            if eh_saldo or dn.startswith(('total', 'subtotal', 'resumo', 'limite')):
                if vals and eh_saldo:
                    v, s = _amount(vals[-1][1][0])
                    prev_bal = v * (s if s else 1)
                if dt:
                    atual = (dt[0], dt[1], dt[2])
                ult = None
                pendente = None
                continue

            if dt and not vals:
                # linha só com data (cabeçalho de dia, "02 JUN 2026") ou início de descrição quebrada
                atual = (dt[0], dt[1], dt[2])
                sem_palavras = re.sub(r'(segunda|terca|quarta|quinta|sexta|sabado|domingo)(-feira)?', '', _norm(desc))
                pendente = desc if (desc and sem_palavras.strip(' ,-–') and 'saldo' not in dn) else None
                ult = None
                continue

            if not vals:
                # continuação da descrição do lançamento anterior (linha logo abaixo, sem valor)
                if ult is not None and ult_y1 is not None and L['y0'] - ult_y1 < (L['y1'] - L['y0']) * 0.9 \
                        and len(out[ult][3]) < 160 and desc and not dt:
                    a = out[ult]
                    out[ult] = (a[0], a[1], a[2], (a[3] + ' ' + desc).strip(), a[4])
                    ult_y1 = L['y1']
                continue

            # ---- linha com valor(es) ----
            if dt:
                dia, mes, ano = dt[0], dt[1], ano_de(dt[0], dt[1], dt[2])
            elif atual:
                dia, mes, ano = atual[0], atual[1], ano_de(atual[0], atual[1], atual[2])
            else:
                continue
            if pendente:
                desc = (pendente + ' ' + desc).strip()
                pendente = None
            if not desc:
                desc = 'Sem descrição'

            valor, bal = None, None
            if anc:
                papeis = [(_papel_do_valor(t, anc), *_amount(t[0])) for i, t in vals]
                for papel, v, s in papeis:
                    if papel == 'balance':
                        bal = v * (s if s else 1)
                for papel, v, s in papeis:      # o saldo já é conhecido: serve para decidir sinais incertos
                    if papel == 'balance' or valor is not None:
                        continue
                    if papel == 'credit':
                        valor = v
                    elif papel == 'debit':
                        valor = -v
                    else:   # coluna 'valor' (ou fora de coluna conhecida)
                        valor = v * s if s else _sinal_incerto(v, desc, bal, prev_bal)
            else:
                v0, s0 = _amount(vals[0][1][0])
                if len(vals) >= 2:
                    vb, sb = _amount(vals[-1][1][0])
                    bal = vb * (sb if sb else 1)
                valor = v0 * s0 if s0 else None
                if valor is None:
                    valor = _sinal_incerto(v0, desc, bal, prev_bal)
            if valor is None:
                continue
            # valor sem sinal na coluna "valor" + saldo disponível: confere o sinal pela variação do saldo
            if bal is not None and prev_bal is not None:
                if abs(prev_bal + valor - bal) > 0.01 and abs(prev_bal - valor - bal) < 0.01:
                    valor = -valor
            if bal is not None:
                prev_bal = bal
            out.append((ano, mes, dia, desc[:140], round(valor, 2)))
            ult, ult_y1 = len(out) - 1, L['y1']
    return out


def _sinal_incerto(v, desc, bal, prev_bal):
    """Valor sem sinal explícito: usa a variação do saldo; sem saldo, usa palavras da descrição."""
    if bal is not None and prev_bal is not None:
        if abs(prev_bal + v - bal) < 0.01:
            return v
        if abs(prev_bal - v - bal) < 0.01:
            return -v
    d = _norm(desc)
    if _DEB.search(d) and not _CRED.search(d):
        return -v
    return v


# ------------------------------------------------------------------ API usada pelo app
def ler_extrato(caminho, nome, ano_hint=None, mes_hint=None, forcar=False):
    """Lê um PDF. Devolve {'banco','conta','rows':[(a,m,d,ds,v)],'stmt':bool} ou None se não for extrato.
    forcar=True: o caminho/nome já indica que é extrato (pasta "Extratos", arquivo "extrato...")."""
    import pymupdf   # carregado só aqui: o app não paga esse custo no modo OFX
    if not forcar and _NAO_EXTRATO.search(_norm(nome)):
        return None
    try:
        doc = pymupdf.open(caminho)
    except Exception:
        return None
    try:
        if doc.needs_pass:
            return None
        if doc.page_count == 0 or doc.page_count > 120:
            return None
        txt1 = ' '.join(doc[i].get_text('text') for i in range(min(2, doc.page_count)))
        if not forcar:
            n = _norm(txt1)
            if not ('extrato' in n and ('saldo' in n or 'periodo' in n or 'lancamento' in n)):
                return None
        paginas = [_linhas(doc[i]) for i in range(doc.page_count)]
    finally:
        doc.close()
    per = _periodo(txt1)
    rows = parse_linhas(paginas, ano_hint=ano_hint, mes_hint=mes_hint, periodo=per)
    rows = [r for r in rows if r[0] >= 1990]
    return {'banco': _acha_banco(txt1, caminho), 'conta': _acha_conta(txt1), 'rows': rows,
            'stmt': True if forcar else bool(rows)}


if __name__ == '__main__':
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(0)
    for p in sys.argv[1:]:
        r = ler_extrato(p, os.path.basename(p), forcar=True)
        if not r:
            print(p, '-> não consegui ler (PDF protegido, vazio ou não é texto).')
            continue
        print('%s\n  banco: %s | conta: %s | lançamentos: %d' % (p, r['banco'], r['conta'], len(r['rows'])))
        for a, m, d, ds, v in r['rows']:
            print('  %02d/%02d/%d  %-60s %12.2f' % (d, m, a, ds[:60], v))
