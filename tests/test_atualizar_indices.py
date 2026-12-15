"""Testes do atualizador de índices. Rodam sem internet, com fixtures geradas."""
import datetime as dt
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(RAIZ, "scripts", "atualizar_indices.py")

spec = importlib.util.spec_from_file_location("atualizar_indices", SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def dias_uteis(inicio, n):
    dias, d = [], inicio
    while len(dias) < n:
        if d.weekday() < 5:
            dias.append(d)
        d += dt.timedelta(days=1)
    return dias


def dados_base():
    d0 = dt.date(2026, 1, 5)  # segunda-feira
    dias = dias_uteis(d0, 120)
    ate = dias[-1]
    btc_ini = ate - dt.timedelta(days=39)
    return {
        "versao": 1,
        "data_base": "2026-01-01",
        "ate": ate.isoformat(),
        "dia0": d0.isoformat(),
        "cdi": {
            "d0": d0.isoformat(),
            "off": [(d - d0).days for d in dias],
            "tx": [0.05] * len(dias),
        },
        "ipca": {"2026-01": 0.3, "2026-02": 0.4, "2026-03": 0.5,
                 "2026-04": 0.4, "2026-05": 0.3},
        "ipca_proj": [ate.strftime("%Y-%m")],
        "ipca_proj_valor": 0.38,
        "ibov": {"2026-01": 1.0, "2026-02": 2.0, "2026-03": -1.0,
                 "2026-04": 3.0, "2026-05": 9.99},
        "ibov_ate": "2026-05-29",
        "mkt": {"BTC-BRL": {
            "d0": btc_ini.isoformat(),
            "px": [300000.0] * 40,
            "ate": ate.isoformat(),
        }},
        "ativos": [],
        "movs": [],
        "cots": [],
        "encerrados": [],
    }


def ts(d):
    return int(dt.datetime(d.year, d.month, d.day, 15, tzinfo=dt.timezone.utc).timestamp())


def fixture_yahoo(pares):
    return {"chart": {"result": [{
        "timestamp": [ts(d) for d, _ in pares],
        "indicators": {"quote": [{"close": [c for _, c in pares]}]},
    }]}}


class Integracao(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.B = dados_base()
        self.ate = dt.date.fromisoformat(self.B["ate"])
        self.html = os.path.join(self.tmp.name, "index.html")
        self.fix = os.path.join(self.tmp.name, "fixtures")
        os.makedirs(self.fix)
        self.gravar_html(self.B)

    def gravar_html(self, B):
        with open(self.html, "w", encoding="utf-8") as f:
            f.write('<script id="iv-dados" type="application/json">'
                    + json.dumps(B) + "</script>")

    def ler_B(self):
        with open(self.html, encoding="utf-8") as f:
            _, B = mod.ler_dados(f.read(), self.html)
        return B

    def fixture(self, nome, obj):
        with open(os.path.join(self.fix, nome), "w", encoding="utf-8") as f:
            json.dump(obj, f)

    def fixtures_completas(self):
        # CDI: revisa o último dia (duplicado) e adiciona o próximo dia útil.
        prox = self.ate + dt.timedelta(days=1)
        while prox.weekday() >= 5:
            prox += dt.timedelta(days=1)
        self.prox = prox
        self.fixture("cdi_2026.json", [
            {"data": self.ate.strftime("%d/%m/%Y"), "valor": "0.06"},
            {"data": prox.strftime("%d/%m/%Y"), "valor": "0.055"},
        ])
        self.fixture("ipca_2026.json", [
            {"data": "01/06/2026", "valor": "0.45"},
        ])
        # Ibovespa: fechamentos mensais; maio deve ser corrigido de 9.99 para 10.0.
        pares = []
        for mes, fech in [(1, 100.0), (2, 102.0), (3, 100.98), (4, 104.0094),
                          (5, 114.41034), (6, 125.851374)]:
            for dia in range(1, 26):
                d = dt.date(2026, mes, dia)
                pares.append((d, fech if dia == 25 else fech * 0.99))
        self.fixture("ibov.json", fixture_yahoo(pares))
        pares_btc = [(self.ate - dt.timedelta(days=i), 310000.0) for i in range(39, -1, -1)]
        pares_btc.append((self.prox, 320000.0))
        self.fixture("btc.json", fixture_yahoo(pares_btc))

    def rodar(self, hoje, *extra):
        return subprocess.run(
            [sys.executable, SCRIPT, self.html, "--fixtures", self.fix,
             "--hoje", hoje.isoformat(), *extra],
            capture_output=True, text=True,
        )

    def test_atualiza_e_depois_nao_muda(self):
        self.fixtures_completas()
        hoje = self.prox + dt.timedelta(days=1)
        r = self.rodar(hoje, "--full")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        B = self.ler_B()
        self.assertEqual(B["ate"], self.prox.isoformat())
        self.assertEqual(B["cdi"]["tx"][-2], 0.06)   # revisão valeu, sem duplicar
        self.assertEqual(len(B["cdi"]["off"]), len(set(B["cdi"]["off"])))
        self.assertEqual(B["ipca"]["2026-06"], 0.45)
        self.assertEqual(B["ibov"]["2026-05"], 10.0)  # mês fechado recente corrigido
        self.assertEqual(B["mkt"]["BTC-BRL"]["ate"], self.prox.isoformat())
        self.assertEqual(B["data_base"], hoje.isoformat())

        with open(self.html, encoding="utf-8") as f:
            antes = f.read()
        r2 = self.rodar(hoje, "--full")  # de novo no mesmo dia, sem novidade
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertIn("sem mudança", r2.stdout)
        with open(self.html, encoding="utf-8") as f:
            self.assertEqual(f.read(), antes)  # nada gravado, nada a commitar

        amanha = hoje + dt.timedelta(days=1)
        r3 = self.rodar(amanha, "--full")  # dia seguinte, índices iguais
        self.assertEqual(r3.returncode, 0, r3.stdout + r3.stderr)
        B3 = self.ler_B()
        self.assertEqual(B3["data_base"], amanha.isoformat())  # posição avança
        self.assertEqual(B3["cdi"], B["cdi"])

    def test_fonte_fora_do_ar_degrada_sem_falhar(self):
        self.fixtures_completas()
        os.unlink(os.path.join(self.fix, "cdi_2026.json"))  # BCB fora do ar
        hoje = self.ate + dt.timedelta(days=1)
        r = self.rodar(hoje, "--full")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("CDI não atualizado", r.stdout)
        B = self.ler_B()
        self.assertEqual(B["ate"], self.ate.isoformat())       # CDI mantido
        self.assertEqual(B["ipca"]["2026-06"], 0.45)          # resto atualizou

    def test_cdi_defasado_demais_sinaliza_erro(self):
        hoje = self.ate + dt.timedelta(days=21)
        r = self.rodar(hoje, "--full")  # sem nenhuma fixture: tudo falha
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("defasado", r.stdout)

    def test_check(self):
        r = subprocess.run([sys.executable, SCRIPT, self.html, "--check"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("válidos", r.stdout)


class Validacao(unittest.TestCase):
    def test_rejeita_offset_duplicado(self):
        B = dados_base()
        B["cdi"]["off"][10] = B["cdi"]["off"][9]
        with self.assertRaises(ValueError):
            mod.validar(B)

    def test_rejeita_mes_faltando_no_ipca(self):
        B = dados_base()
        del B["ipca"]["2026-03"]
        with self.assertRaises(ValueError):
            mod.validar(B)

    def test_rejeita_ate_que_retrocede(self):
        B = dados_base()
        antes = dict(B, ate="2027-01-01")
        with self.assertRaises(ValueError):
            mod.validar(B, antes)

    def test_atraso_cdi(self):
        sexta = dt.date(2026, 6, 12)
        self.assertEqual(mod.atraso_cdi_dias_uteis(sexta, dt.date(2026, 6, 15)), 0)
        self.assertEqual(mod.atraso_cdi_dias_uteis(sexta, dt.date(2026, 6, 18)), 3)


class Baixar(unittest.TestCase):
    def setUp(self):
        mod.FIX = None

    def _resposta(self, obj):
        m = mock.MagicMock()
        m.read.return_value = json.dumps(obj).encode()
        m.__enter__.return_value = m
        m.__exit__.return_value = False
        return m

    def test_retry_em_429_respeitando_retry_after(self):
        erro = urllib.error.HTTPError("u", 429, "rate", {"Retry-After": "7"}, None)
        with mock.patch("urllib.request.urlopen",
                        side_effect=[erro, self._resposta({"ok": 1})]) as abrir, \
             mock.patch("time.sleep") as dormir:
            self.assertEqual(mod.baixar("https://exemplo", "x"), {"ok": 1})
        self.assertEqual(abrir.call_count, 2)
        dormir.assert_called_once_with(7.0)

    def test_nao_repete_404(self):
        erro = urllib.error.HTTPError("u", 404, "no", {}, None)
        with mock.patch("urllib.request.urlopen", side_effect=erro) as abrir, \
             mock.patch("time.sleep"):
            with self.assertRaises(RuntimeError):
                mod.baixar("https://exemplo", "x")
        self.assertEqual(abrir.call_count, 1)


if __name__ == "__main__":
    unittest.main()
