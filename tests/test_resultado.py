"""Testes do cálculo de receitas/despesas (resultado real). Rodar: python -m pytest tests -q"""
import os
import sys
import tempfile
from datetime import date

_tmp = tempfile.mkdtemp()
os.environ['DATABASE_URL'] = f'sqlite:///{_tmp}/teste.db'
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
import app as A
import json
from app import db, Lancamento, Conta, Fechamento, Parcelamento, ParcelamentoInicio, FechamentoHistorico, LancamentoNatureza, FechamentoAjusteHistorico


@pytest.fixture()
def ctx():
    with A.app.app_context():
        for m in (FechamentoAjusteHistorico, FechamentoHistorico, LancamentoNatureza, ParcelamentoInicio, Parcelamento, Fechamento, Lancamento):
            m.query.delete()
        Conta.query.delete()
        db.session.commit()
        c = {}
        for chave, nome, tipo in (('cc', 'Conta Corrente', 'corrente'), ('pj', 'CONTA CORRENTE PJ', 'corrente'),
                                  ('pou', 'Poupança', 'poupanca'), ('prev', 'Previdência Privada', 'poupanca'),
                                  ('cart', 'Cartão de Crédito PJ', 'cartao'), ('tes', 'Tesouro direto', 'poupanca')):
            conta = Conta(nome=nome, tipo=tipo)
            db.session.add(conta)
            c[chave] = conta
        db.session.commit()
        yield c


def lanc(conta, desc, valor, tipo, d=date(2026, 11, 10)):
    l = Lancamento(descricao=desc, valor=valor, tipo=tipo, data=d, conta_id=conta.id)
    db.session.add(l)
    db.session.commit()
    return l


def resultado(ano=2026, mes=11):
    r = A._resultado_mes(ano, mes)
    return r['receitas'], r['despesas']


def test_transferencia_de_1000_nao_muda_resultado(ctx):
    lanc(ctx['cc'], 'Salário', 5000, 'receita')
    antes = resultado()
    lanc(ctx['cc'], 'Transferência para Poupança', 1000, 'despesa')
    lanc(ctx['pou'], 'Transferência da Conta Corrente', 1000, 'receita')
    assert resultado() == antes


def test_transferencia_interna_entre_pf_e_pj(ctx):
    lanc(ctx['cc'], 'Transferência interna → Conta Corrente PJ', 2180, 'despesa')
    lanc(ctx['pj'], 'Transferência interna ← Conta Corrente PF', 2180, 'receita')
    assert resultado() == (0, 0)


def test_transferencia_de_terceiro_sem_par_continua_receita(ctx):
    lanc(ctx['cc'], 'Transferência recebida - Denis de Campos', 115.50, 'receita')
    assert resultado() == (115.50, 0)


def test_pagar_fatura_do_cartao_nao_duplica_despesa(ctx):
    lanc(ctx['cart'], 'Compra no cartão', 300, 'despesa')
    lanc(ctx['cc'], 'Transferência → Cartão de Crédito PJ', 300, 'despesa')
    lanc(ctx['cart'], 'Transferência ← Conta Corrente', 300, 'receita')
    assert resultado() == (0, 300)


def test_investir_nao_cria_receita(ctx):
    lanc(ctx['cc'], 'Transferência → Tesouro direto', 204.13, 'despesa')
    lanc(ctx['tes'], 'Transferência ← Conta Corrente', 204.13, 'receita')
    lanc(ctx['prev'], 'Aporte previdência privada - 1', 217.80, 'receita')
    lanc(ctx['prev'], 'Atualização de saldo previdência Bradesco', 436.14, 'receita')
    assert resultado() == (0, 0)


def test_saldo_inicial_e_ajustes_nao_sao_receita(ctx):
    lanc(ctx['cc'], 'SALDO INICIAL', 651.76, 'receita')
    lanc(ctx['pou'], 'INVESTIMENTO INICIAL', 2347.74, 'receita')
    lanc(ctx['pou'], 'Ajuste de conciliação - Caixinha Turbo Nubank', 16.65, 'receita')
    lanc(ctx['cc'], 'Ajuste ', 0.01, 'despesa')
    assert resultado() == (0, 0)


def test_multa_e_juros_de_fatura_continuam_despesa(ctx):
    lanc(ctx['cart'], 'Ajuste - multa e juros', 13.34, 'despesa')
    lanc(ctx['cart'], 'Ajuste de fatura - multa/encargos', 0.89, 'despesa')
    assert resultado() == (0, 14.23)


def test_compra_parcelada_conta_so_a_parcela_do_mes(ctx):
    l = lanc(ctx['cart'], 'Compra 3x', 300, 'despesa', date(2026, 10, 25))
    db.session.add(Parcelamento(lancamento_id=l.id, parcelas=3))
    db.session.commit()
    assert resultado(2026, 10) == (0, 100)
    assert resultado(2026, 11) == (0, 100)
    assert resultado(2026, 12) == (0, 100)
    assert resultado(2027, 1) == (0, 0)


def test_parcelas_somam_o_total_mesmo_com_centavos(ctx):
    l = lanc(ctx['cart'], 'Compra 3x', 100, 'despesa', date(2026, 10, 5))
    db.session.add(Parcelamento(lancamento_id=l.id, parcelas=3))
    db.session.commit()
    total = sum(resultado(2026, m)[1] for m in (10, 11, 12))
    assert round(total, 2) == 100


def test_parcelamento_com_inicio_em_outro_mes(ctx):
    l = lanc(ctx['cart'], 'Compra 2x', 200, 'despesa', date(2026, 10, 30))
    db.session.add_all([Parcelamento(lancamento_id=l.id, parcelas=2), ParcelamentoInicio(lancamento_id=l.id, ano=2026, mes=12)])
    db.session.commit()
    assert resultado(2026, 10) == (0, 0)
    assert resultado(2026, 12) == (0, 100)
    assert resultado(2027, 1) == (0, 100)


def test_ano_inteiro_nao_conta_parcela_duas_vezes(ctx):
    l = lanc(ctx['cart'], 'Compra 3x', 300, 'despesa', date(2026, 10, 25))
    db.session.add(Parcelamento(lancamento_id=l.id, parcelas=3))
    db.session.commit()
    r = A._resultado_periodo(date(2026, 1, 1), date(2026, 12, 31))
    assert r['despesas'] == 300


def test_excecao_manual_com_justificativa(ctx):
    l = lanc(ctx['pou'], 'Ajuste de saldo - Caixinha', 20, 'receita')
    assert resultado() == (0, 0)
    msg, erro = A._mcp_classificar({'id': l.id, 'natureza': 'normal', 'justificativa': 'rendimento confirmado no extrato'})
    assert not erro
    assert resultado() == (20, 0)
    _, erro = A._mcp_classificar({'id': l.id, 'natureza': 'normal', 'justificativa': ''})
    assert erro


def test_reprocessar_so_mexe_em_receitas_e_despesas_e_guarda_historico(ctx):
    lanc(ctx['cc'], 'Salário', 1000, 'receita')
    lanc(ctx['cc'], 'Transferência → Poupança', 500, 'despesa')
    lanc(ctx['pou'], 'Transferência interna ← Conta Corrente', 500, 'receita')
    lanc(ctx['prev'], 'Aporte', 500, 'receita')
    db.session.add(Fechamento(ano=2026, mes=11, receitas=2000, despesas=500, total_ativos=900, total_passivos=300,
                              saldo_contas=10, detalhes='[]'))
    db.session.commit()
    previa, erro = A._mcp_reprocessar({'meses': '2026-11'})
    assert not erro and 'Nada foi gravado' in previa
    assert Fechamento.query.one().receitas == 2000          # prévia não altera nada
    _, erro = A._mcp_reprocessar({'meses': '2026-11', 'confirmar': True})
    assert not erro
    f = Fechamento.query.one()
    assert (f.receitas, f.despesas) == (1000, 0)
    assert (f.total_ativos, f.total_passivos) == (900, 300)  # patrimônio do mês intacto
    h = FechamentoHistorico.query.one()
    assert (h.receitas_antes, h.despesas_antes) == (2000, 500)


def test_atualizar_saldo_do_financiamento_nao_muda_fechamento_antigo(ctx):
    db.session.add(Fechamento(ano=2026, mes=10, receitas=100, despesas=50, total_ativos=1000, total_passivos=700,
                              saldo_contas=0, detalhes='[]'))
    db.session.commit()
    A._mcp_reprocessar({'meses': '2026-10', 'confirmar': True})
    f = Fechamento.query.one()
    assert f.total_passivos == 700 and f.total_ativos == 1000


def test_resultado_e_variacao_do_patrimonio_aparecem_separados(ctx):
    lanc(ctx['cc'], 'Salário', 1000, 'receita', date(2026, 11, 5))
    lanc(ctx['prev'], 'Aporte', 400, 'receita', date(2026, 11, 5))
    db.session.add_all([
        Fechamento(ano=2026, mes=10, receitas=0, despesas=0, total_ativos=1000, total_passivos=0, detalhes='[]'),
        Fechamento(ano=2026, mes=11, receitas=1400, despesas=0, total_ativos=2400, total_passivos=0, detalhes='[]')])
    db.session.commit()
    texto, erro = A._mcp_conciliar_mes({'mes': '2026-11'})
    assert not erro
    assert 'Resultado do mês: +R$ 1.000,00' in texto
    assert 'fora do resultado): +R$ 400,00' in texto
    assert 'Diferença ainda não explicada: R$ 0,00' in texto


def test_conciliar_nao_altera_nada(ctx):
    lanc(ctx['cc'], 'Salário', 1000, 'receita')
    db.session.add(Fechamento(ano=2026, mes=11, receitas=9, despesas=9, total_ativos=0, total_passivos=0, detalhes='[]'))
    db.session.commit()
    A._mcp_conciliar_mes({'mes': '2026-11'})
    f = Fechamento.query.one()
    assert (f.receitas, f.despesas) == (9, 9)
    assert FechamentoHistorico.query.count() == 0


def test_transferencia_formato_misto_ainda_forma_par(ctx):
    lanc(ctx['cc'], 'Transferência → Poupança', 800, 'despesa')
    lanc(ctx['pou'], 'Transferência interna ← Conta Corrente', 800, 'receita')
    assert resultado() == (0, 0)


def test_classificacao_dos_casos_reais(ctx):
    casos = [
        ('cc', 'Salário Elo - TED recebida', 'receita', 'normal'),
        ('cc', 'Pix recebido - CAS Serviços Administrativos', 'receita', 'normal'),
        ('cc', 'Dinheiro devolvido', 'receita', 'normal'),
        ('cc', 'Aluguel apartamento Butantã - QuintoAndar', 'receita', 'normal'),
        ('cc', 'Pix para Heloísa', 'despesa', 'normal'),
        ('cart', 'Wellhub - cobrança 10:07', 'despesa', 'normal'),
        ('cc', 'Saldo inicial', 'receita', 'saldo_inicial'),
        ('pou', 'Ajuste de saldo - Caixinha Nubank', 'receita', 'ajuste'),
        ('prev', 'Previdência privada', 'receita', 'aporte'),
        ('prev', 'Ajuste de saldo da previdência Bradesco', 'receita', 'ajuste'),
        ('cart', 'Ajuste - multa e juros', 'despesa', 'normal'),
    ]
    for chave, desc, tipo, esperado in casos:
        l = lanc(ctx[chave], desc, 10, tipo)
        assert A._natureza_auto(l, set()) == esperado, desc


def test_telas_principais_abrem(ctx):
    lanc(ctx['cc'], 'Salário', 1000, 'receita', date.today())
    l = lanc(ctx['cart'], 'Compra 3x', 300, 'despesa', date.today())
    db.session.add(Parcelamento(lancamento_id=l.id, parcelas=3))
    db.session.commit()
    cli = A.app.test_client()
    for rota in ('/', '/relatorios', '/fechamento', '/contas'):
        assert cli.get(rota).status_code == 200, rota


def _fech(ano, mes, ativos, passivos, itens, rec=0, desp=0):
    f = Fechamento(ano=ano, mes=mes, receitas=rec, despesas=desp, total_ativos=ativos, total_passivos=passivos,
                   detalhes=json.dumps(itens))
    db.session.add(f)
    db.session.commit()
    return f


def test_corrigir_item_de_fechamento_so_mexe_naquele_item(ctx):
    itens = [{'id': 1, 'nome': 'FINANCIAMENTO CAIXA', 'tipo': 'passivo', 'grupo': 'Financiamentos', 'valor': 124959.78},
             {'id': 2, 'nome': 'APARTAMENTO', 'tipo': 'ativo', 'grupo': 'Imóveis', 'valor': 230000}]
    f = _fech(2026, 10, 230000, 124959.78, itens, rec=10, desp=5)
    previa, erro = A._mcp_corrigir_item_fechamento({'mes': '2026-10', 'item': 'financiamento caixa', 'valor': 126321.16})
    assert not erro and 'Nada foi gravado' in previa
    assert Fechamento.query.one().total_passivos == 124959.78
    _, erro = A._mcp_corrigir_item_fechamento({'mes': '2026-10', 'item': 'financiamento caixa', 'valor': 126321.16, 'confirmar': True})
    assert not erro
    f = Fechamento.query.one()
    assert f.total_passivos == 126321.16 and f.total_ativos == 230000
    assert (f.receitas, f.despesas) == (10, 5)
    assert round(f.patrimonio_liquido, 2) == round(230000 - 126321.16, 2)
    h = FechamentoAjusteHistorico.query.one()
    assert (h.valor_antes, h.valor_depois) == (124959.78, 126321.16)
    assert [i['valor'] for i in json.loads(f.detalhes) if i['nome'] == 'FINANCIAMENTO CAIXA'] == [126321.16]


def test_conciliacao_explica_toda_a_variacao_do_patrimonio(ctx):
    # outubro fechado; em novembro: salário, aporte, compra parcelada 3x e queda do financiamento
    itens_out = [{'id': 1, 'nome': 'FINANCIAMENTO CAIXA', 'tipo': 'passivo', 'grupo': 'F', 'valor': 1000}]
    _fech(2026, 10, 0, 1000, itens_out)
    lanc(ctx['cc'], 'Salário', 5000, 'receita', date(2026, 11, 5))
    lanc(ctx['prev'], 'Aporte', 400, 'receita', date(2026, 11, 6))
    k = lanc(ctx['cart'], 'Compra 3x', 300, 'despesa', date(2026, 11, 7))
    db.session.add(Parcelamento(lancamento_id=k.id, parcelas=3))
    db.session.commit()
    # patrimônio de novembro: +5000 conta +400 prev; dívida cartão 300; financiamento 1000 -> 800
    itens_nov = [{'id': 1, 'nome': 'FINANCIAMENTO CAIXA', 'tipo': 'passivo', 'grupo': 'F', 'valor': 800}]
    _fech(2026, 11, 5400, 300 + 800, itens_nov, rec=5000, desp=100)
    texto, erro = A._mcp_conciliar_mes({'mes': '2026-11'})
    assert not erro
    assert 'Diferença ainda não explicada: R$ 0,00' in texto
    assert 'Itens manuais do patrimônio (financiamento etc.): +R$ 200,00' in texto
    assert 'FINANCIAMENTO CAIXA: R$ 1.000,00 → R$ 800,00' in texto


def test_ferramentas_novas_estao_registradas(ctx):
    nomes = {t['name'] for t in A.MCP_TOOLS}
    assert {'conciliar_mes', 'reprocessar_resultado', 'classificar_lancamento', 'corrigir_item_fechamento'} <= nomes
    assert nomes <= set(A.MCP_FUNCOES)
