"""Atualiza os índices (CDI, IPCA, Ibovespa e Bitcoin) embutidos no index.html.

Roda no GitHub Actions (.github/workflows/indices.yml), só com a biblioteca padrão.

Fontes e regras:
- CDI: Banco Central, série SGS 12 (% ao dia). A data de corte ("ate") é o último
  dia com CDI publicado.
- IPCA: Banco Central, série SGS 433 (% ao mês). Meses ainda não divulgados usam
  projeção (média geométrica dos últimos 12 meses divulgados) e ficam listados em
  "ipca_proj".
- Ibovespa: fechamentos diários do Yahoo Finance (^BVSP); guarda a variação de
  cada mês e "ibov_ate". Meses recentes (últimos 3 fechados e o corrente) podem
  ser corrigidos se a fonte revisar o fechamento; meses antigos não mudam.
- Bitcoin: preço diário em reais (Yahoo BTC-BRL; reserva: CoinGecko), em "mkt".

Resiliência:
- Se uma fonte falhar, o dado anterior daquela fonte é mantido e as demais são
  atualizadas. O processo só sai com erro (código 2, depois de gravar o que deu)
  se o CDI ficar defasado além do limite, para o workflow avisar sem perder as
  atualizações parciais.
- Por padrão a busca é incremental (CDI: últimos 120 dias; IPCA: últimos 36
  meses) e mescla com o que já está embutido. Com --full, busca desde o início.
- O "data_base" (data da posição mostrada no app) avança todo dia, mesmo que
  nenhum índice mude; rodar de novo no mesmo dia sem novidade não grava nada.
  A gravação é atômica e o resultado é validado antes de substituir.

Nenhum dado pessoal entra ou sai: o script só mexe nos índices de mercado.

uso:
  python3 scripts/atualizar_indices.py [index.html] [--full] [--hoje AAAA-MM-DD]
  python3 scripts/atualizar_indices.py [index.html] --check   (só valida)
  python3 scripts/atualizar_indices.py [index.html] --fixtures pasta  (testes)
"""
import argparse
import copy
import datetime as dt
import json
import math
import os
import random
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request

try:
    from zoneinfo import ZoneInfo

    FUSO = ZoneInfo("America/Sao_Paulo")
except Exception:  # pragma: no cover - Python antigo sem tzdata
    FUSO = dt.timezone(dt.timedelta(hours=-3))

UA = {"User-Agent": "Mozilla/5.0 (atualizador de indices; github actions)"}
TIMEOUT = 25
TENTATIVAS = 4
# CDI é publicado no dia útil seguinte. Toleramos até 3 dias úteis de atraso
# (feriados prolongados) antes de considerar a defasagem crítica.
MAX_ATRASO_CDI_DIAS_UTEIS = 3
JANELA_CDI_DIAS = 120
JANELA_IPCA_MESES = 36
MESES_IBOV_CORRIGIVEIS = 3

FIX = None  # pasta de fixtures (testes sem internet), definida em main()


def hoje_brasilia():
    return dt.datetime.now(FUSO).date()


def _espera(tent, retry_after=None):
    if retry_after:
        try:
            return min(float(retry_after), 60.0)
        except (TypeError, ValueError):
            pass
    return min(2 ** tent * 2, 30) + random.uniform(0, 1.5)


def baixar(url, nome):
    """Baixa JSON com retry/backoff. Em modo fixtures, lê o arquivo local."""
    if FIX:
        for candidato in (os.path.join(FIX, nome), os.path.join(FIX, nome + ".json")):
            if os.path.exists(candidato):
                with open(candidato, encoding="utf-8") as f:
                    return json.load(f)
        raise RuntimeError("fixture não encontrada: " + nome)
    ultimo = None
    for tent in range(TENTATIVAS):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            ultimo = e
            # 4xx definitivo (exceto 408/429) não melhora repetindo.
            if e.code not in (408, 429) and 400 <= e.code < 500:
                break
            espera = _espera(tent, e.headers.get("Retry-After") if e.headers else None)
        except Exception as e:  # rede, timeout, JSON inválido etc.
            ultimo = e
            espera = _espera(tent)
        print("falhou", nome, "tentativa", tent + 1, ":", ultimo)
        if tent < TENTATIVAS - 1:
            time.sleep(espera)
    raise RuntimeError("sem resposta: %s (%s)" % (nome, ultimo))


def _mais_anos(d, anos):
    try:
        return d.replace(year=d.year + anos)
    except ValueError:  # 29 de fevereiro
        return d.replace(year=d.year + anos, day=28)


def sgs(serie, ini, fim, nome):
    """Série do SGS em janelas de até 9 anos (a API limita diárias a 10 anos)."""
    out, a = [], ini
    while a <= fim:
        b = min(fim, _mais_anos(a, 9) - dt.timedelta(days=1))
        url = (
            "https://api.bcb.gov.br/dados/serie/bcdata.sgs.%d/dados?formato=json"
            "&dataInicial=%s&dataFinal=%s" % (serie, a.strftime("%d/%m/%Y"), b.strftime("%d/%m/%Y"))
        )
        out += baixar(url, "%s_%d.json" % (nome, a.year) if FIX else nome)
        a = b + dt.timedelta(days=1)
        if FIX:
            break
    return [
        (dt.datetime.strptime(x["data"], "%d/%m/%Y").date(), float(x["valor"]))
        for x in out
    ]


# --------------------------------------------------------------------------
# Leitura/escrita do bloco #iv-dados
# --------------------------------------------------------------------------

RE_DADOS = re.compile(r'(<script id="iv-dados" type="application/json">)(.*?)(</script>)', re.S)


def ler_dados(html, arq):
    m = RE_DADOS.search(html)
    if not m:
        raise ValueError("não achei os dados dos investimentos (#iv-dados) em " + arq)
    return m, json.loads(m.group(2).replace("<\\/", "</"))


def gravar_atomico(arq, html):
    pasta = os.path.dirname(os.path.abspath(arq))
    fd, tmp = tempfile.mkstemp(prefix=".indices-", suffix=".tmp", dir=pasta)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(html)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, arq)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --------------------------------------------------------------------------
# Validação
# --------------------------------------------------------------------------

def _mes_seguinte(chave):
    y, m = map(int, chave.split("-"))
    m += 1
    if m > 12:
        y, m = y + 1, 1
    return "%04d-%02d" % (y, m)


def _meses_entre(a, b):
    """Quantidade de meses de a até b (b - a), chaves AAAA-MM."""
    ya, ma = map(int, a.split("-"))
    yb, mb = map(int, b.split("-"))
    return (yb - ya) * 12 + (mb - ma)


def validar(B, antes=None):
    """Levanta ValueError se os índices estiverem inconsistentes."""
    erros = []

    cdi = B.get("cdi") or {}
    off, tx = cdi.get("off") or [], cdi.get("tx") or []
    if len(off) != len(tx) or len(off) < 100:
        erros.append("CDI: off/tx com tamanhos inválidos (%d/%d)" % (len(off), len(tx)))
    if any(b <= a for a, b in zip(off, off[1:])):
        erros.append("CDI: offsets não são estritamente crescentes")
    if any(not (0 <= v <= 1) for v in tx):
        erros.append("CDI: taxa diária fora da faixa plausível (0 a 1% ao dia)")
    try:
        d0 = dt.date.fromisoformat(cdi["d0"])
        ate = dt.date.fromisoformat(B["ate"])
        if off and d0 + dt.timedelta(days=off[-1]) != ate:
            erros.append("CDI: 'ate' não bate com o último dia da série")
        if off and off[0] > 10:
            erros.append("CDI: série não começa perto de d0")
    except Exception:
        erros.append("CDI: d0/ate inválidos")

    for nome, faixa in (("ipca", (-2, 5)), ("ibov", (-50, 50))):
        serie = B.get(nome) or {}
        chaves = sorted(serie)
        if not chaves:
            erros.append("%s: série vazia" % nome.upper())
            continue
        for k in chaves:
            if not re.fullmatch(r"\d{4}-\d{2}", k):
                erros.append("%s: chave de mês inválida %r" % (nome.upper(), k))
                break
            if not (faixa[0] <= serie[k] <= faixa[1]):
                erros.append("%s: valor fora da faixa em %s" % (nome.upper(), k))
                break
        for a, b in zip(chaves, chaves[1:]):
            if _mes_seguinte(a) != b:
                erros.append("%s: meses não contínuos entre %s e %s" % (nome.upper(), a, b))
                break

    btc = ((B.get("mkt") or {}).get("BTC-BRL")) or {}
    if btc:
        px = btc.get("px") or []
        try:
            ini = dt.date.fromisoformat(btc["d0"])
            fim = dt.date.fromisoformat(btc["ate"])
            if len(px) != (fim - ini).days + 1:
                erros.append("Bitcoin: quantidade de preços não bate com o período")
        except Exception:
            erros.append("Bitcoin: d0/ate inválidos")
        if any(not (v > 0) for v in px):
            erros.append("Bitcoin: preço não positivo")

    if antes:
        if B.get("ate", "") < antes.get("ate", ""):
            erros.append("CDI: 'ate' retrocedeu")
        if (B.get("ibov_ate") or "") < (antes.get("ibov_ate") or ""):
            erros.append("Ibovespa: 'ibov_ate' retrocedeu")
        btc_antes = ((antes.get("mkt") or {}).get("BTC-BRL")) or {}
        if btc and btc_antes and btc.get("ate", "") < btc_antes.get("ate", ""):
            erros.append("Bitcoin: 'ate' retrocedeu")

    if erros:
        raise ValueError("; ".join(erros))


def atraso_cdi_dias_uteis(ate, hoje):
    """Dias úteis já vencidos sem CDI (o de ontem é publicado hoje)."""
    n, d = 0, ate + dt.timedelta(days=1)
    while d < hoje:
        if d.weekday() < 5:
            n += 1
        d += dt.timedelta(days=1)
    return n


# --------------------------------------------------------------------------
# Atualização de cada fonte (todas degradam mantendo o dado anterior)
# --------------------------------------------------------------------------

def atualizar_cdi(B, hoje, completo, avisos):
    d0 = dt.date.fromisoformat(B["cdi"]["d0"])
    existente = {
        d0 + dt.timedelta(days=o): v for o, v in zip(B["cdi"]["off"], B["cdi"]["tx"])
    }
    ate_ant = max(existente) if existente else d0
    ini = d0 if completo or not existente else max(d0, ate_ant - dt.timedelta(days=JANELA_CDI_DIAS))
    try:
        novos = sgs(12, ini, hoje, "cdi")
    except Exception as e:
        avisos.append("CDI não atualizado (mantido o anterior): %s" % e)
        return ate_ant
    if not novos:
        avisos.append("CDI: fonte devolveu série vazia; mantido o anterior")
        return ate_ant
    for d, v in novos:  # data repetida/revisada: vale a última
        if d >= d0:
            existente[d] = v
    dias = sorted(existente)
    B["cdi"] = {
        "d0": d0.isoformat(),
        "off": [(d - d0).days for d in dias],
        "tx": [existente[d] for d in dias],
    }
    B["ate"] = dias[-1].isoformat()
    return dias[-1]


def atualizar_ipca(B, hoje, completo, avisos, ate):
    d0 = dt.date.fromisoformat(B["cdi"]["d0"])
    projetados = set(B.get("ipca_proj") or [])
    oficial = {k: v for k, v in (B.get("ipca") or {}).items() if k not in projetados}
    if completo or not oficial:
        ini = dt.date(d0.year, d0.month, 1)
    else:
        ini = hoje - dt.timedelta(days=JANELA_IPCA_MESES * 31)
        ini = dt.date(ini.year, ini.month, 1)
    try:
        for d, v in sgs(433, ini, hoje, "ipca"):
            oficial["%04d-%02d" % (d.year, d.month)] = v
    except Exception as e:
        avisos.append("IPCA não atualizado (mantido o anterior): %s" % e)
    if not oficial:
        avisos.append("IPCA: sem nenhum mês oficial; mantido o anterior")
        return
    ult = sorted(oficial)[-12:]
    proj = (
        round((pow(math.prod(1 + oficial[k] / 100 for k in ult), 1 / 12) - 1) * 100, 2)
        if len(ult) == 12
        else 0.4
    )
    IP = dict(oficial)
    proj_lista = []
    k = max(oficial)
    while True:
        k = _mes_seguinte(k)
        if k > ate.strftime("%Y-%m"):
            break
        IP[k] = proj
        proj_lista.append(k)
    B["ipca"] = dict(sorted(IP.items()))
    B["ipca_proj"] = proj_lista
    B["ipca_proj_valor"] = proj


def _yahoo(simbolo, nome):
    ultimo = None
    for host in ("query1", "query2"):
        try:
            j = baixar(
                "https://%s.finance.yahoo.com/v8/finance/chart/%s?interval=1d&range=2y"
                % (host, simbolo),
                nome,
            )
            r = j["chart"]["result"][0]
            return r
        except Exception as e:
            ultimo = e
    raise RuntimeError("Yahoo sem resposta para %s (%s)" % (nome, ultimo))


def atualizar_ibov(B, hoje, avisos):
    try:
        r = _yahoo("%5EBVSP", "ibov.json")
        pts = []
        for t, c in zip(r["timestamp"], r["indicators"]["quote"][0]["close"]):
            if c:
                d = dt.datetime.fromtimestamp(t, dt.timezone.utc).astimezone(FUSO).date()
                pts.append((d, c))
        if len(pts) < 20:
            raise RuntimeError("poucos pontos (%d)" % len(pts))
        fim_mes = {}
        for d, c in pts:
            fim_mes[d.strftime("%Y-%m")] = (d, c)
        meses = sorted(fim_mes)
        IB = dict(B.get("ibov") or {})
        # Corrige o mês corrente e os últimos meses fechados; o resto é histórico.
        limite = meses[-1]
        for _ in range(MESES_IBOV_CORRIGIVEIS):
            y, m = map(int, limite.split("-"))
            limite = "%04d-%02d" % (y - (m == 1), 12 if m == 1 else m - 1)
        for a, b in zip(meses, meses[1:]):
            if b not in IB or b >= limite:
                IB[b] = round((fim_mes[b][1] / fim_mes[a][1] - 1) * 100, 2)
        ultimo_dia = fim_mes[meses[-1]][0].isoformat()
        if ultimo_dia >= (B.get("ibov_ate") or ""):
            B["ibov"] = dict(sorted(IB.items()))
            B["ibov_ate"] = ultimo_dia
        else:
            avisos.append("Ibovespa: fonte devolveu data antiga; mantido o anterior")
    except Exception as e:
        avisos.append("Ibovespa não atualizado (mantido o anterior): %s" % e)


def serie_diaria(pares):
    pares = sorted(pares)
    ini, fim, out, i, ult = pares[0][0], pares[-1][0], [], 0, None
    d = ini
    while d <= fim:
        while i < len(pares) and pares[i][0] <= d:
            ult = pares[i][1]
            i += 1
        out.append(round(ult, 2))
        d += dt.timedelta(days=1)
    return {"d0": ini.isoformat(), "px": out, "ate": fim.isoformat()}


def _btc_yahoo():
    r = _yahoo("BTC-BRL", "btc.json")
    return [
        (dt.datetime.fromtimestamp(t, dt.timezone.utc).date(), c)
        for t, c in zip(r["timestamp"], r["indicators"]["quote"][0]["close"])
        if c
    ]


def _btc_coingecko():
    j = baixar(
        "https://api.coingecko.com/api/v3/coins/bitcoin/market_chart"
        "?vs_currency=brl&days=365&interval=daily",
        "btc_cg.json",
    )
    return [
        (dt.datetime.fromtimestamp(t / 1000, dt.timezone.utc).date(), c)
        for t, c in j["prices"]
        if c
    ]


def atualizar_btc(B, hoje, avisos):
    MKT = dict(B.get("mkt") or {})
    anterior = MKT.get("BTC-BRL") or {}
    falhas = []
    for fonte in (_btc_yahoo, _btc_coingecko):
        try:
            pares = [(d, c) for d, c in fonte() if d <= hoje and c > 0]
            if len(pares) < 30:
                raise RuntimeError("poucos pontos (%d)" % len(pares))
            novo = serie_diaria(pares)
            if novo["ate"] < anterior.get("ate", ""):
                raise RuntimeError("fonte devolveu série mais antiga que a atual")
            MKT["BTC-BRL"] = novo
            if falhas:
                print("Bitcoin: fonte reserva funcionou após falha de", ", ".join(falhas))
            break
        except Exception as e:
            falhas.append("%s (%s)" % (fonte.__name__, e))
    else:
        avisos.append("Bitcoin não atualizado (mantido o anterior): " + "; ".join(falhas))
    if MKT:
        B["mkt"] = MKT


# --------------------------------------------------------------------------
# Resumo para log / GitHub Actions
# --------------------------------------------------------------------------

CHAVES = ("cdi", "ipca", "ipca_proj", "ipca_proj_valor", "ibov", "ate", "ibov_ate", "mkt")


def _resumo(B, mudou, avisos):
    btc = ((B.get("mkt") or {}).get("BTC-BRL")) or {}
    linhas = [
        "mudou" if mudou else "sem mudança",
        "CDI até %s" % B.get("ate"),
        "IPCA projetado: %s" % (", ".join(B.get("ipca_proj") or []) or "-"),
        "Ibovespa até %s" % B.get("ibov_ate"),
        "Bitcoin até %s" % btc.get("ate"),
    ]
    return " | ".join(linhas)


def _github(B, mudou, avisos):
    saida = os.environ.get("GITHUB_OUTPUT")
    if saida:
        with open(saida, "a", encoding="utf-8") as f:
            f.write("mudou=%s\n" % ("true" if mudou else "false"))
            f.write("cdi_ate=%s\n" % B.get("ate", ""))
            f.write("ibov_ate=%s\n" % B.get("ibov_ate", ""))
    resumo = os.environ.get("GITHUB_STEP_SUMMARY")
    if resumo:
        with open(resumo, "a", encoding="utf-8") as f:
            f.write("### Índices\n\n%s\n" % _resumo(B, mudou, avisos))
            for a in avisos:
                f.write("\n- ⚠️ %s\n" % a)
    if os.environ.get("GITHUB_ACTIONS"):
        for a in avisos:
            print("::warning::" + a)


# --------------------------------------------------------------------------

def main(argv=None):
    global FIX
    p = argparse.ArgumentParser(description="Atualiza os índices embutidos no index.html")
    p.add_argument("arquivo", nargs="?", default="index.html")
    p.add_argument("--full", action="store_true", help="busca as séries desde o início")
    p.add_argument("--check", action="store_true", help="só valida os índices atuais")
    p.add_argument("--fixtures", metavar="PASTA", help="lê respostas de arquivos (testes)")
    p.add_argument("--hoje", metavar="AAAA-MM-DD", help="data de referência (testes)")
    args = p.parse_args(argv)
    FIX = args.fixtures
    hoje = dt.date.fromisoformat(args.hoje) if args.hoje else hoje_brasilia()

    with open(args.arquivo, encoding="utf-8") as f:
        html = f.read()
    m, B = ler_dados(html, args.arquivo)

    if args.check:
        validar(B)
        print("índices válidos |", _resumo(B, False, []))
        return 0

    antes = copy.deepcopy({k: B.get(k) for k in CHAVES})
    avisos = []
    ate = atualizar_cdi(B, hoje, args.full, avisos)
    atualizar_ipca(B, hoje, args.full, avisos, ate)
    atualizar_ibov(B, hoje, avisos)
    atualizar_btc(B, hoje, avisos)

    validar(B, antes)
    mudou = {k: B.get(k) for k in CHAVES} != antes
    data_ant = B.get("data_base")
    if not data_ant or hoje.isoformat() > data_ant:
        B["data_base"] = hoje.isoformat()
    if mudou or B.get("data_base") != data_ant:
        novo = json.dumps(B, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        novo_html = html[: m.start(2)] + novo + html[m.end(2):]
        # Confere que o que será gravado relê exatamente igual.
        _, relido = ler_dados(novo_html, args.arquivo)
        if relido != B:
            raise ValueError("o JSON regravado não confere com o calculado")
        gravar_atomico(args.arquivo, novo_html)

    print(_resumo(B, mudou, avisos))
    for a in avisos:
        print("aviso:", a)
    _github(B, mudou, avisos)

    atraso = atraso_cdi_dias_uteis(ate, hoje)
    if atraso > MAX_ATRASO_CDI_DIAS_UTEIS:
        print(
            "::error::CDI defasado: último dia %s, %d dias úteis de atraso"
            % (ate.isoformat(), atraso)
        )
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
