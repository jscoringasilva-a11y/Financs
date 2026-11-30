from flask import Flask, render_template, request, jsonify, redirect, url_for, Response
from flask_sqlalchemy import SQLAlchemy
from datetime import datetime, date, timedelta
import json
import hmac
import unicodedata
from types import SimpleNamespace
from collections import defaultdict
import calendar

app = Flask(__name__)
import os

# Usa o PostgreSQL do Railway (DATABASE_URL); sem ele, cai no SQLite local.
_db_url = os.environ.get('DATABASE_URL', 'sqlite:///financa.db')
# Força o driver psycopg2 (o SQLAlchemy novo usaria outro driver por padrão)
for _prefixo in ('postgres://', 'postgresql://'):
    if _db_url.startswith(_prefixo):
        _db_url = 'postgresql+psycopg2://' + _db_url[len(_prefixo):]
        break
app.config['SQLALCHEMY_DATABASE_URI'] = _db_url
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {'pool_pre_ping': True}
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.secret_key = 'financa-pessoal-secret-2024'

db = SQLAlchemy(app)

@app.template_filter('brl_num')
def brl_num(v):
    """Formata número no padrão brasileiro: 1.234,56"""
    return f"{(v or 0):,.2f}".replace(',', '_').replace('.', ',').replace('_', '.')

# ─── MODELS ───────────────────────────────────────────────────────────────────

class Categoria(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(100), nullable=False)
    tipo = db.Column(db.String(10), nullable=False)  # 'receita' ou 'despesa'
    icone = db.Column(db.String(10), default='💰')
    cor = db.Column(db.String(20), default='#6366f1')
    lancamentos = db.relationship('Lancamento', backref='categoria', lazy=True)

class Conta(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(100), nullable=False)
    tipo = db.Column(db.String(20), nullable=False)  # 'corrente' ou 'poupanca'
    icone = db.Column(db.String(10), default='🏦')
    cor = db.Column(db.String(20), default='#4f8ef7')
    lancamentos = db.relationship('Lancamento', backref='conta', lazy=True)

class Lancamento(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    descricao = db.Column(db.String(200), nullable=False)
    valor = db.Column(db.Float, nullable=False)
    tipo = db.Column(db.String(10), nullable=False)  # 'receita' ou 'despesa'
    data = db.Column(db.Date, nullable=False, default=date.today)
    categoria_id = db.Column(db.Integer, db.ForeignKey('categoria.id'), nullable=True)
    conta_id = db.Column(db.Integer, db.ForeignKey('conta.id'), nullable=True)
    observacao = db.Column(db.String(500))
    criado_em = db.Column(db.DateTime, default=datetime.utcnow)

class Meta(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(200), nullable=False)
    valor_alvo = db.Column(db.Float, nullable=False)
    valor_atual = db.Column(db.Float, default=0)
    prazo = db.Column(db.Date)
    icone = db.Column(db.String(10), default='🎯')
    ativa = db.Column(db.Boolean, default=True)
    criada_em = db.Column(db.DateTime, default=datetime.utcnow)

GRUPOS_PATRIMONIO = {
    'ativo': [
        ('Dinheiro e contas', '🏦'),
        ('Investimentos', '📈'),
        ('Imóveis', '🏠'),
        ('Veículos', '🚗'),
        ('Outros bens', '📦'),
    ],
    'passivo': [
        ('Financiamentos', '🏗️'),
        ('Empréstimos', '💸'),
        ('Cartão de crédito', '💳'),
        ('Outras dívidas', '🧾'),
    ],
}

class Patrimonio(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(200), nullable=False)
    tipo = db.Column(db.String(10), nullable=False)  # 'ativo' ou 'passivo'
    grupo = db.Column(db.String(50), nullable=False)
    valor = db.Column(db.Float, nullable=False, default=0)
    atualizado_em = db.Column(db.DateTime, default=datetime.utcnow)

MESES_PT = ['Jan', 'Fev', 'Mar', 'Abr', 'Mai', 'Jun', 'Jul', 'Ago', 'Set', 'Out', 'Nov', 'Dez']

class Fechamento(db.Model):
    """Fotografia mensal: resultado do mês + ativos/passivos no momento do fechamento."""
    id = db.Column(db.Integer, primary_key=True)
    ano = db.Column(db.Integer, nullable=False)
    mes = db.Column(db.Integer, nullable=False)
    receitas = db.Column(db.Float)          # vazio quando o mês foi informado manualmente
    despesas = db.Column(db.Float)
    saldo_contas = db.Column(db.Float)
    total_ativos = db.Column(db.Float, nullable=False, default=0)
    total_passivos = db.Column(db.Float, nullable=False, default=0)
    manual = db.Column(db.Boolean, default=False)
    detalhes = db.Column(db.Text)           # JSON com cada item do patrimônio na data
    fechado_em = db.Column(db.DateTime, default=datetime.utcnow)
    __table_args__ = (db.UniqueConstraint('ano', 'mes', name='uq_fechamento_ano_mes'),)

    @property
    def patrimonio_liquido(self):
        return (self.total_ativos or 0) - (self.total_passivos or 0)

    @property
    def resultado(self):
        if self.receitas is None or self.despesas is None:
            return None
        return self.receitas - self.despesas

    @property
    def periodo(self):
        return f"{MESES_PT[self.mes - 1]}/{self.ano}"

    @property
    def chave(self):
        return f"{self.ano}-{self.mes:02d}"

class Parcelamento(db.Model):
    """Marca uma compra no cartão como parcelada em N vezes (a 1ª parcela vence no mês da compra).
    O valor total fica no lançamento; aqui só guardamos o número de parcelas."""
    id = db.Column(db.Integer, primary_key=True)
    lancamento_id = db.Column(db.Integer, db.ForeignKey('lancamento.id'), nullable=False, unique=True)
    parcelas = db.Column(db.Integer, nullable=False, default=1)

class ParcelamentoInicio(db.Model):
    """Opcional: mês em que a 1ª parcela vence, quando não é o mês da compra
    (ex.: compra em outubro com a fatura de outubro já fechada e 1ª parcela em dezembro)."""
    id = db.Column(db.Integer, primary_key=True)
    lancamento_id = db.Column(db.Integer, db.ForeignKey('lancamento.id'), nullable=False, unique=True)
    ano = db.Column(db.Integer, nullable=False)
    mes = db.Column(db.Integer, nullable=False)

def _parse_mes(txt):
    """'2026-12' -> (2026, 12). Vazio -> None. Inválido -> ValueError."""
    txt = (txt or '').strip()
    if not txt:
        return None
    t = txt.replace('/', '-')
    partes = t.split('-')
    if len(partes) != 2:
        raise ValueError('mês inválido')
    if len(partes[0]) != 4:          # aceita também MM/AAAA
        partes = partes[::-1]
    ano, mes = int(partes[0]), int(partes[1])
    if not (2000 <= ano <= 2100 and 1 <= mes <= 12):
        raise ValueError('mês inválido')
    return ano, mes

# ─── SEED DATA ────────────────────────────────────────────────────────────────

def seed_categorias():
    if Categoria.query.count() == 0:
        categorias = [
            # Receitas
            Categoria(nome='Salário', tipo='receita', icone='💼', cor='#10b981'),
            Categoria(nome='Freelance', tipo='receita', icone='💻', cor='#06b6d4'),
            Categoria(nome='Investimentos', tipo='receita', icone='📈', cor='#8b5cf6'),
            Categoria(nome='Outros (Receita)', tipo='receita', icone='➕', cor='#3b82f6'),
            # Despesas
            Categoria(nome='Moradia', tipo='despesa', icone='🏠', cor='#f59e0b'),
            Categoria(nome='Alimentação', tipo='despesa', icone='🍽️', cor='#ef4444'),
            Categoria(nome='Transporte', tipo='despesa', icone='🚗', cor='#f97316'),
            Categoria(nome='Saúde', tipo='despesa', icone='🏥', cor='#ec4899'),
            Categoria(nome='Educação', tipo='despesa', icone='📚', cor='#6366f1'),
            Categoria(nome='Lazer', tipo='despesa', icone='🎮', cor='#14b8a6'),
            Categoria(nome='Roupas', tipo='despesa', icone='👕', cor='#a855f7'),
            Categoria(nome='Outros (Despesa)', tipo='despesa', icone='➖', cor='#64748b'),
        ]
        db.session.add_all(categorias)
        db.session.commit()

# ─── HELPERS ──────────────────────────────────────────────────────────────────

def get_resumo_mes(ano, mes):
    r = _resultado_mes(ano, mes)
    # Itens que contam de verdade (sem transferências, aportes, saldo inicial e ajustes; parcela de cada mês)
    lancamentos = [SimpleNamespace(tipo=i['tipo'], valor=i['valor'], categoria=i['l'].categoria)
                   for i in r['itens']]
    return {'receitas': r['receitas'], 'despesas': r['despesas'],
            'saldo': r['receitas'] - r['despesas'], 'lancamentos': lancamentos}

# ─── ROUTES ───────────────────────────────────────────────────────────────────

@app.route('/')
def index():
    hoje = date.today()
    resumo = get_resumo_mes(hoje.year, hoje.month)

    # Saldo total histórico
    total_receitas = db.session.query(db.func.sum(Lancamento.valor)).filter_by(tipo='receita').scalar() or 0
    total_despesas = db.session.query(db.func.sum(Lancamento.valor)).filter_by(tipo='despesa').scalar() or 0
    saldo_total = total_receitas - total_despesas

    # Últimos lançamentos
    ultimos = Lancamento.query.order_by(Lancamento.data.desc(), Lancamento.criado_em.desc()).limit(8).all()

    # Metas ativas
    metas = Meta.query.filter_by(ativa=True).all()

    # Gráfico mensal (últimos 6 meses)
    meses_labels = []
    meses_receitas = []
    meses_despesas = []
    for i in range(5, -1, -1):
        m = hoje.month - i
        a = hoje.year
        while m <= 0:
            m += 12
            a -= 1
        r = get_resumo_mes(a, m)
        meses_labels.append(f"{calendar.month_abbr[m]}/{str(a)[2:]}")
        meses_receitas.append(round(r['receitas'], 2))
        meses_despesas.append(round(r['despesas'], 2))

    # Gastos por categoria no mês
    cat_data = defaultdict(float)
    for l in resumo['lancamentos']:
        if l.tipo == 'despesa':
            nome = l.categoria.nome if l.categoria else 'Sem categoria'
            cat_data[nome] += l.valor
    cat_labels = list(cat_data.keys())
    cat_valores = [round(v, 2) for v in cat_data.values()]

    return render_template('index.html',
        resumo=resumo,
        saldo_total=saldo_total,
        ultimos=ultimos,
        metas=metas,
        meses_labels=json.dumps(meses_labels),
        meses_receitas=json.dumps(meses_receitas),
        meses_despesas=json.dumps(meses_despesas),
        cat_labels=json.dumps(cat_labels),
        cat_valores=json.dumps(cat_valores),
        hoje=hoje
    )

@app.route('/lancamentos')
def lancamentos():
    page = request.args.get('page', 1, type=int)
    tipo = request.args.get('tipo', '')
    categoria_id = request.args.get('categoria_id', '')
    mes = request.args.get('mes', '')

    query = Lancamento.query
    if tipo:
        query = query.filter_by(tipo=tipo)
    if categoria_id:
        query = query.filter_by(categoria_id=categoria_id)
    if mes:
        ano, m = mes.split('-')
        inicio = date(int(ano), int(m), 1)
        ultimo_dia = calendar.monthrange(int(ano), int(m))[1]
        fim = date(int(ano), int(m), ultimo_dia)
        query = query.filter(Lancamento.data >= inicio, Lancamento.data <= fim)

    lancamentos = query.order_by(Lancamento.data.desc(), Lancamento.criado_em.desc()).paginate(page=page, per_page=20)
    categorias = Categoria.query.order_by(Categoria.tipo, Categoria.nome).all()
    contas = Conta.query.order_by(Conta.id).all()

    return render_template('lancamentos.html',
        lancamentos=lancamentos,
        categorias=categorias,
        contas=contas,
        filtro_tipo=tipo,
        filtro_categoria=categoria_id,
        filtro_mes=mes
    )

@app.route('/lancamento/novo', methods=['POST'])
def novo_lancamento():
    data = request.form
    l = Lancamento(
        descricao=data['descricao'],
        valor=float(data['valor']),
        tipo=data['tipo'],
        data=datetime.strptime(data['data'], '%Y-%m-%d').date(),
        categoria_id=int(data['categoria_id']) if data.get('categoria_id') else None,
        conta_id=int(data['conta_id']) if data.get('conta_id') else None,
        observacao=data.get('observacao', '')
    )
    db.session.add(l)
    db.session.commit()
    return redirect(request.referrer or url_for('index'))

@app.route('/lancamento/editar/<int:id>', methods=['POST'])
def editar_lancamento(id):
    l = Lancamento.query.get_or_404(id)
    data = request.form
    l.descricao = data['descricao']
    l.valor = float(data['valor'])
    l.tipo = data['tipo']
    l.data = datetime.strptime(data['data'], '%Y-%m-%d').date()
    l.categoria_id = int(data['categoria_id']) if data.get('categoria_id') else None
    l.conta_id = int(data['conta_id']) if data.get('conta_id') else None
    l.observacao = data.get('observacao', '')
    db.session.commit()
    return redirect(request.referrer or url_for('lancamentos'))

@app.route('/lancamento/excluir/<int:id>', methods=['POST'])
def excluir_lancamento(id):
    l = Lancamento.query.get_or_404(id)
    Parcelamento.query.filter_by(lancamento_id=l.id).delete()
    ParcelamentoInicio.query.filter_by(lancamento_id=l.id).delete()
    db.session.delete(l)
    db.session.commit()
    return redirect(request.referrer or url_for('lancamentos'))

@app.route('/metas')
def metas():
    metas_ativas = Meta.query.filter_by(ativa=True).order_by(Meta.criada_em.desc()).all()
    metas_concluidas = Meta.query.filter_by(ativa=False).order_by(Meta.criada_em.desc()).all()
    return render_template('metas.html', metas_ativas=metas_ativas, metas_concluidas=metas_concluidas)

@app.route('/meta/nova', methods=['POST'])
def nova_meta():
    data = request.form
    m = Meta(
        nome=data['nome'],
        valor_alvo=float(data['valor_alvo']),
        valor_atual=float(data.get('valor_atual', 0)),
        prazo=datetime.strptime(data['prazo'], '%Y-%m-%d').date() if data.get('prazo') else None,
        icone=data.get('icone', '🎯')
    )
    db.session.add(m)
    db.session.commit()
    return redirect(url_for('metas'))

@app.route('/meta/atualizar/<int:id>', methods=['POST'])
def atualizar_meta(id):
    m = Meta.query.get_or_404(id)
    m.valor_atual = float(request.form['valor_atual'])
    if m.valor_atual >= m.valor_alvo:
        m.ativa = False
    db.session.commit()
    return redirect(url_for('metas'))

@app.route('/meta/excluir/<int:id>', methods=['POST'])
def excluir_meta(id):
    m = Meta.query.get_or_404(id)
    db.session.delete(m)
    db.session.commit()
    return redirect(url_for('metas'))

@app.route('/categorias')
def categorias():
    cats = Categoria.query.order_by(Categoria.tipo, Categoria.nome).all()
    return render_template('categorias.html', categorias=cats)

@app.route('/categoria/nova', methods=['POST'])
def nova_categoria():
    data = request.form
    c = Categoria(
        nome=data['nome'],
        tipo=data['tipo'],
        icone=data.get('icone', '💰'),
        cor=data.get('cor', '#6366f1')
    )
    db.session.add(c)
    db.session.commit()
    return redirect(url_for('categorias'))

@app.route('/categoria/excluir/<int:id>', methods=['POST'])
def excluir_categoria(id):
    c = Categoria.query.get_or_404(id)
    db.session.delete(c)
    db.session.commit()
    return redirect(url_for('categorias'))

@app.route('/relatorios')
def relatorios():
    hoje = date.today()
    ano = request.args.get('ano', hoje.year, type=int)

    # Resumo por mês do ano
    meses_data = []
    for m in range(1, 13):
        r = get_resumo_mes(ano, m)
        meses_data.append({
            'mes': calendar.month_name[m],
            'mes_abr': calendar.month_abbr[m],
            'receitas': r['receitas'],
            'despesas': r['despesas'],
            'saldo': r['saldo']
        })

    # Totais do ano
    total_rec = sum(m['receitas'] for m in meses_data)
    total_desp = sum(m['despesas'] for m in meses_data)

    # Por categoria (ano todo)
    inicio_ano = date(ano, 1, 1)
    fim_ano = date(ano, 12, 31)
    itens_ano, _fora = _itens_resultado(inicio_ano, fim_ano)

    cat_desp = defaultdict(float)
    cat_rec = defaultdict(float)
    for i in itens_ano:
        nome = i['l'].categoria.nome if i['l'].categoria else 'Sem categoria'
        if i['tipo'] == 'despesa':
            cat_desp[nome] += i['valor']
        else:
            cat_rec[nome] += i['valor']

    # extract('year', ...) funciona tanto no SQLite quanto no PostgreSQL
    anos_disponiveis = db.session.query(
        db.extract('year', Lancamento.data)
    ).distinct().all()
    anos_disponiveis = sorted([int(a[0]) for a in anos_disponiveis if a[0]], reverse=True)
    if not anos_disponiveis:
        anos_disponiveis = [hoje.year]

    return render_template('relatorios.html',
        meses_data=meses_data,
        total_rec=total_rec,
        total_desp=total_desp,
        ano=ano,
        anos_disponiveis=anos_disponiveis,
        cat_desp=dict(sorted(cat_desp.items(), key=lambda x: x[1], reverse=True)),
        cat_rec=dict(sorted(cat_rec.items(), key=lambda x: x[1], reverse=True)),
        meses_labels=json.dumps([m['mes_abr'] for m in meses_data]),
        meses_rec_json=json.dumps([round(m['receitas'], 2) for m in meses_data]),
        meses_desp_json=json.dumps([round(m['despesas'], 2) for m in meses_data]),
    )

# ─── API ──────────────────────────────────────────────────────────────────────

@app.route('/api/categorias/<tipo>')
def api_categorias(tipo):
    cats = Categoria.query.filter_by(tipo=tipo).order_by(Categoria.nome).all()
    return jsonify([{'id': c.id, 'nome': c.nome, 'icone': c.icone} for c in cats])

# ─── INIT ─────────────────────────────────────────────────────────────────────

def seed_contas():
    if Conta.query.count() == 0:
        contas = [
            Conta(nome='Conta Corrente', tipo='corrente', icone='💳', cor='#4f8ef7'),
            Conta(nome='Poupança', tipo='poupanca', icone='🐷', cor='#10d98a'),
        ]
        db.session.add_all(contas)
        db.session.commit()

@app.route('/contas')
def contas():
    todas = Conta.query.order_by(Conta.id).all()
    resumos = []
    for c in todas:
        rec = sum(l.valor for l in c.lancamentos if l.tipo == 'receita')
        desp = sum(l.valor for l in c.lancamentos if l.tipo == 'despesa')
        saldo = round(rec - desp, 2) + 0.0
        exigivel = a_vencer = 0
        if c.tipo == 'cartao':
            # fatura em aberto (fechamento dia 25, como no banco); o resto são as próximas faturas
            _, exigivel, _ = _fatura_cartao(c, _hoje_brasil(), pagos_ate=date.max, por_fatura=True)
            exigivel = min(exigivel, max(0 - saldo, 0))
            a_vencer = max(round((0 - saldo) - exigivel, 2) + 0.0, 0.0)
        resumos.append({'conta': c, 'saldo': saldo, 'receitas': rec, 'despesas': desp,
                        'exigivel': exigivel, 'a_vencer': a_vencer})
    # Cartão de crédito não entra no saldo total: é dívida (fatura), mostrada à parte
    saldo_total = sum(r['saldo'] for r in resumos if r['conta'].tipo != 'cartao')
    fatura_total = sum(0 - r['saldo'] for r in resumos if r['conta'].tipo == 'cartao')
    tem_cartao = any(r['conta'].tipo == 'cartao' for r in resumos)
    categorias_despesa = Categoria.query.filter_by(tipo='despesa').order_by(Categoria.nome).all()
    hoje = date.today()
    return render_template('contas.html', resumos=resumos, hoje_str=hoje.strftime('%Y-%m-%d'),
                           saldo_total=saldo_total, fatura_total=fatura_total, tem_cartao=tem_cartao,
                           categorias_despesa=categorias_despesa)

@app.route('/cartao/compra-parcelada/<int:id>', methods=['POST'])
def compra_parcelada(id):
    """Compra parcelada no cartão: o total entra na dívida do cartão (passivo) e na despesa do mês da
    compra; as parcelas de meses futuros ficam 'a vencer' e só são pagas quando vencem."""
    cartao = Conta.query.get_or_404(id)
    if cartao.tipo != 'cartao':
        return redirect(url_for('contas'))
    f = request.form
    try:
        valor = round(float(f['valor']), 2)
        n = int(f['parcelas'])
        data_c = datetime.strptime(f['data'], '%Y-%m-%d').date()
    except (KeyError, ValueError):
        return redirect(url_for('contas', erro='dados'))
    descricao = (f.get('descricao') or '').strip()[:190]
    if not descricao or valor <= 0 or not (2 <= n <= 48):
        return redirect(url_for('contas', erro='dados'))
    try:
        inicio = _parse_mes(f.get('primeira_parcela'))
    except ValueError:
        return redirect(url_for('contas', erro='dados'))
    if inicio and inicio < (data_c.year, data_c.month):
        return redirect(url_for('contas', erro='dados'))
    l = Lancamento(descricao=f'{descricao} ({n}x)', valor=valor, tipo='despesa', data=data_c,
                   categoria_id=int(f['categoria_id']) if f.get('categoria_id') else None,
                   conta_id=cartao.id)
    db.session.add(l)
    db.session.flush()
    db.session.add(Parcelamento(lancamento_id=l.id, parcelas=n))
    if inicio and inicio != (data_c.year, data_c.month):
        db.session.add(ParcelamentoInicio(lancamento_id=l.id, ano=inicio[0], mes=inicio[1]))
    db.session.commit()
    return redirect(url_for('contas'))

@app.route('/conta/transferir', methods=['POST'])
def transferir():
    origem_id = int(request.form['origem_id'])
    destino_id = int(request.form['destino_id'])
    valor = float(request.form['valor'])
    descricao = request.form.get('descricao', 'Transferência')
    data_str = request.form.get('data', date.today().strftime('%Y-%m-%d'))
    data_transf = datetime.strptime(data_str, '%Y-%m-%d').date()

    # Saída da conta origem
    saida = Lancamento(
        descricao=f'Transferência → {Conta.query.get(destino_id).nome}',
        valor=valor, tipo='despesa', data=data_transf, conta_id=origem_id
    )
    # Entrada na conta destino
    entrada = Lancamento(
        descricao=f'Transferência ← {Conta.query.get(origem_id).nome}',
        valor=valor, tipo='receita', data=data_transf, conta_id=destino_id
    )
    db.session.add_all([saida, entrada])
    db.session.commit()
    return redirect(url_for('contas'))

def _nome_conta_repetido(nome, ignorar_id=None):
    alvo = _norm(nome)
    return any(_norm(c.nome) == alvo and c.id != ignorar_id for c in Conta.query.all())

@app.route('/conta/nova', methods=['POST'])
def nova_conta():
    nome = (request.form.get('nome') or '').strip()[:100]
    tipo = request.form.get('tipo')
    if not nome or tipo not in ('corrente', 'poupanca', 'cartao'):
        return redirect(url_for('contas', erro='dados'))
    if _nome_conta_repetido(nome):
        return redirect(url_for('contas', erro='repetido'))
    padrao = '🐷' if tipo == 'poupanca' else '💳'
    icone = (request.form.get('icone') or padrao)[:10]
    cores = {'poupanca': '#10d98a', 'cartao': '#f0466e', 'corrente': '#4f8ef7'}
    db.session.add(Conta(nome=nome, tipo=tipo, icone=icone, cor=cores[tipo]))
    db.session.commit()
    return redirect(url_for('contas'))

@app.route('/conta/editar/<int:id>', methods=['POST'])
def editar_conta(id):
    c = Conta.query.get_or_404(id)
    nome = (request.form.get('nome') or '').strip()[:100]
    if not nome:
        return redirect(url_for('contas', erro='dados'))
    if _nome_conta_repetido(nome, ignorar_id=c.id):
        return redirect(url_for('contas', erro='repetido'))
    c.nome = nome
    if request.form.get('icone'):
        c.icone = request.form['icone'][:10]
    db.session.commit()
    return redirect(url_for('contas'))

@app.route('/api/contas')
def api_contas():
    contas = Conta.query.all()
    return jsonify([{'id': c.id, 'nome': c.nome, 'icone': c.icone} for c in contas])

def _saldo_conta(conta, ate=None):
    """Saldo da conta somando os lançamentos (até uma data, se informada) — mesma lógica da tela Contas."""
    total = 0
    for l in conta.lancamentos:
        if ate is not None and l.data > ate:
            continue
        total += l.valor if l.tipo == 'receita' else -l.valor
    return round(total, 2) + 0.0

def _valor_conta_patrimonio(conta, ate=None):
    """Conta comum: o saldo. Cartão de crédito: a dívida em aberto (inclui parcelas a vencer), que é o saldo com sinal trocado."""
    saldo = _saldo_conta(conta, ate)
    return (round(0 - saldo, 2) + 0.0) if conta.tipo == 'cartao' else saldo

def _fim_mes(d):
    return date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])

DIA_FECHAMENTO_CARTAO = 25  # dia em que a fatura do cartão fecha (igual ao extrato do banco) — padrão
# Cartões que fecham em outro dia. Chave: nome da conta em minúsculas e sem acento.
DIA_FECHAMENTO_POR_CARTAO = {'cartao de credito pf': 10}

def _dia_fechamento(cartao):
    return DIA_FECHAMENTO_POR_CARTAO.get(_norm(cartao.nome), DIA_FECHAMENTO_CARTAO)

def _mes_fatura(d, dia=DIA_FECHAMENTO_CARTAO):
    """(ano, mês) do fechamento da fatura em que cai uma compra feita em `d`.
    Compra feita a partir do dia de fechamento vai para a fatura do mês seguinte."""
    a, m = d.year, d.month
    if d.day >= dia:
        a, m = (a + 1, 1) if m == 12 else (a, m + 1)
    return a, m

def _mapa_parcelas(cartao):
    """{id do lançamento: nº de parcelas} das compras parceladas deste cartão."""
    ids = [l.id for l in cartao.lancamentos if l.tipo == 'despesa']
    if not ids:
        return {}
    inicios = {i.lancamento_id: (i.ano, i.mes)
               for i in ParcelamentoInicio.query.filter(ParcelamentoInicio.lancamento_id.in_(ids)).all()}
    return {p.lancamento_id: (p.parcelas, inicios.get(p.lancamento_id))
            for p in Parcelamento.query.filter(Parcelamento.lancamento_id.in_(ids)).all()}

def _fatura_cartao(cartao, ate, pagos_ate=None, por_fatura=False):
    """Devolve (total em aberto, já vencido, a vencer) do cartão.
    - total: compras até `ate` menos os pagamentos até `pagos_ate` (inclui parcelas de meses futuros)
    - já vencido: compras à vista + parcelas cujo mês já chegou (até o mês de `ate`), menos os pagamentos
    - a vencer: parcelas de meses seguintes, que continuam em aberto
    Com por_fatura=True o corte é pelo fechamento da fatura (dia de fechamento de cada cartão), como no
    extrato do banco: 'já vencido' passa a ser a fatura em aberto e 'a vencer' as próximas faturas."""
    pagos_ate = pagos_ate or ate
    mapa = _mapa_parcelas(cartao)
    compras = vencido = 0
    dia_fech = _dia_fechamento(cartao)
    lim_a, lim_m = _mes_fatura(ate, dia_fech)
    for l in cartao.lancamentos:
        if l.tipo != 'despesa' or l.data > ate:
            continue
        compras += l.valor
        n, inicio = mapa.get(l.id, (1, None))
        if n <= 1:
            vencido += l.valor
        else:
            if por_fatura:
                a0, m0 = inicio if inicio else _mes_fatura(l.data, dia_fech)
                k = (lim_a - a0) * 12 + lim_m - m0 + 1
            else:
                a0, m0 = inicio if inicio else (l.data.year, l.data.month)
                k = (ate.year - a0) * 12 + ate.month - m0 + 1
            k = max(0, min(n, k))   # 0 = nenhuma parcela venceu ainda
            vencido += l.valor if k >= n else round(l.valor / n, 2) * k
    pagos = sum(l.valor for l in cartao.lancamentos if l.tipo == 'receita' and l.data <= pagos_ate)
    total = max(round(compras - pagos, 2) + 0.0, 0.0)
    exigivel = min(max(round(vencido - pagos, 2) + 0.0, 0.0), total)
    return total, exigivel, round(total - exigivel, 2) + 0.0

def _a_vencer(cartao, divida, ate=None):
    """Parte da dívida do cartão que ainda não venceu (parcelas de meses futuros)."""
    # Visão de hoje: corte pela fatura (fechamento). Datas passadas (fechamento do mês) seguem pelo mês.
    ref = ate or _hoje_brasil()
    _, vencido, _ = _fatura_cartao(cartao, ref, pagos_ate=ate or date.max, por_fatura=ate is None)
    return max(round(divida - vencido, 2) + 0.0, 0.0)

def _itens_patrimonio(ate=None):
    """Lista os itens do patrimônio já com o valor a usar (valor_exib). Nada é gravado no banco.
    - Item de ativo do grupo 'Dinheiro e contas' com o MESMO NOME de uma conta usa o saldo dela.
    - Toda conta (Conta Corrente, Poupança...) que não tenha item correspondente aparece sozinha nesse grupo."""
    reais = Patrimonio.query.order_by(Patrimonio.nome).all()
    todas = Conta.query.order_by(Conta.id).all()
    por_nome = {_norm(c.nome): c for c in todas}
    lista = []
    ligadas = set()
    for i in reais:
        conta = por_nome.get(_norm(i.nome))
        # Item manual só é trocado pelo saldo da conta se estiver no grupo certo:
        # conta comum -> ativo em "Dinheiro e contas"; cartão -> passivo em "Cartão de crédito"
        if conta is not None and not (
            (conta.tipo != 'cartao' and i.tipo == 'ativo' and i.grupo == 'Dinheiro e contas') or
            (conta.tipo == 'cartao' and i.tipo == 'passivo' and i.grupo == 'Cartão de crédito')):
            conta = None
        if conta is not None:
            ligadas.add(conta.id)
            valor, auto = _valor_conta_patrimonio(conta, ate), True
        else:
            valor, auto = i.valor, False
        lista.append(SimpleNamespace(
            id=i.id, nome=i.nome, tipo=i.tipo, grupo=i.grupo, valor=i.valor,
            valor_exib=valor, auto=auto, fixo=False, atualizado_em=i.atualizado_em,
            cartao=conta is not None and conta.tipo == 'cartao',
            a_vencer=_a_vencer(conta, valor, ate) if (conta is not None and conta.tipo == 'cartao') else 0))
    for c in todas:
        if c.id not in ligadas:
            eh_cartao = c.tipo == 'cartao'
            lista.append(SimpleNamespace(
                id=f'conta-{c.id}', nome=c.nome,
                tipo='passivo' if eh_cartao else 'ativo',
                grupo='Cartão de crédito' if eh_cartao else 'Dinheiro e contas', valor=0,
                valor_exib=_valor_conta_patrimonio(c, ate), auto=True, fixo=True,
                atualizado_em=None, cartao=eh_cartao,
                a_vencer=_a_vencer(c, _valor_conta_patrimonio(c, ate), ate) if eh_cartao else 0))
    lista.sort(key=lambda x: _norm(x.nome))
    return lista

@app.route('/patrimonio')
def patrimonio():
    itens = _itens_patrimonio()
    blocos = {}
    for tipo, grupos in GRUPOS_PATRIMONIO.items():
        blocos[tipo] = []
        for nome_grupo, icone in grupos:
            lista = [i for i in itens if i.tipo == tipo and i.grupo == nome_grupo]
            if lista:
                blocos[tipo].append({
                    'nome': nome_grupo,
                    'icone': icone,
                    'itens': lista,
                    'total': sum(i.valor_exib for i in lista),
                })
    total_ativos = sum(i.valor_exib for i in itens if i.tipo == 'ativo')
    total_passivos = sum(i.valor_exib for i in itens if i.tipo == 'passivo')
    return render_template('patrimonio.html',
        blocos=blocos,
        total_ativos=total_ativos,
        total_passivos=total_passivos,
        patrimonio_liquido=total_ativos - total_passivos,
        grupos=GRUPOS_PATRIMONIO)

def _grupo_valido(tipo, grupo):
    return tipo in GRUPOS_PATRIMONIO and grupo in [g for g, _ in GRUPOS_PATRIMONIO[tipo]]

@app.route('/patrimonio/novo', methods=['POST'])
def novo_patrimonio():
    d = request.form
    if _grupo_valido(d.get('tipo'), d.get('grupo')):
        db.session.add(Patrimonio(
            nome=d['nome'].strip(),
            tipo=d['tipo'],
            grupo=d['grupo'],
            valor=abs(float(d.get('valor') or 0)),
        ))
        db.session.commit()
    return redirect(url_for('patrimonio'))

@app.route('/patrimonio/editar/<int:id>', methods=['POST'])
def editar_patrimonio(id):
    p = Patrimonio.query.get_or_404(id)
    d = request.form
    p.nome = d['nome'].strip()
    if _grupo_valido(p.tipo, d.get('grupo')):
        p.grupo = d['grupo']
    p.valor = abs(float(d.get('valor') or 0))
    p.atualizado_em = datetime.utcnow()
    db.session.commit()
    return redirect(url_for('patrimonio'))

@app.route('/patrimonio/excluir/<int:id>', methods=['POST'])
def excluir_patrimonio(id):
    p = Patrimonio.query.get_or_404(id)
    db.session.delete(p)
    db.session.commit()
    return redirect(url_for('patrimonio'))

# ─── FECHAMENTO MENSAL ────────────────────────────────────────────────────────

def _parse_mes(texto):
    """Converte 'AAAA-MM' em (ano, mes). Retorna None se for inválido."""
    try:
        ano, mes = texto.split('-')
        ano, mes = int(ano), int(mes)
        if 2000 <= ano <= 2100 and 1 <= mes <= 12:
            return ano, mes
    except (AttributeError, ValueError):
        pass
    return None

def _eh_transferencia(l):
    # Transferências entre contas não são receita nem despesa de verdade
    return (l.descricao or '').startswith(('Transferência →', 'Transferência ←'))

# ─── RESULTADO REAL (o que é receita e despesa de verdade) ────────────────────
# Fica fora do resultado: transferência entre contas, aporte em previdência/investimento,
# saldo inicial e ajuste de conciliação. Compra parcelada conta só a parcela de cada mês.

NATUREZAS = {
    'normal': 'receita/despesa normal',
    'transferencia': 'transferência entre contas',
    'aporte': 'aporte ou resgate de investimento/previdência',
    'saldo_inicial': 'saldo inicial',
    'ajuste': 'ajuste de conciliação (a confirmar)',
}

class LancamentoNatureza(db.Model):
    """Exceção manual: força a classificação de um lançamento (com justificativa). Não altera o lançamento."""
    id = db.Column(db.Integer, primary_key=True)
    lancamento_id = db.Column(db.Integer, db.ForeignKey('lancamento.id'), nullable=False, unique=True)
    natureza = db.Column(db.String(20), nullable=False)
    justificativa = db.Column(db.String(300))
    criado_em = db.Column(db.DateTime, default=datetime.utcnow)

class FechamentoHistorico(db.Model):
    """Guarda os valores antigos de um fechamento quando receitas/despesas são recalculadas."""
    id = db.Column(db.Integer, primary_key=True)
    ano = db.Column(db.Integer, nullable=False)
    mes = db.Column(db.Integer, nullable=False)
    receitas_antes = db.Column(db.Float)
    despesas_antes = db.Column(db.Float)
    receitas_depois = db.Column(db.Float)
    despesas_depois = db.Column(db.Float)
    motivo = db.Column(db.String(300))
    alterado_em = db.Column(db.DateTime, default=datetime.utcnow)

class FechamentoAjusteHistorico(db.Model):
    """Guarda o valor antigo de um item do patrimônio corrigido dentro de um fechamento já gravado."""
    id = db.Column(db.Integer, primary_key=True)
    ano = db.Column(db.Integer, nullable=False)
    mes = db.Column(db.Integer, nullable=False)
    item = db.Column(db.String(200), nullable=False)
    valor_antes = db.Column(db.Float)
    valor_depois = db.Column(db.Float)
    pl_antes = db.Column(db.Float)
    pl_depois = db.Column(db.Float)
    motivo = db.Column(db.String(300))
    alterado_em = db.Column(db.DateTime, default=datetime.utcnow)

def _pontas_de_transferencia(lancs):
    """Ids dos lançamentos que são pontas de transferência entre contas.
    Vale o formato antigo ('Transferência →/←') e também qualquer par com 'Transferência' na descrição:
    mesma data, mesmo valor, contas diferentes, uma saída e uma entrada. Entrada sem par
    (ex.: 'Transferência recebida - fulano') continua sendo receita."""
    ids = set()
    grupos = defaultdict(lambda: {'despesa': [], 'receita': []})
    for l in lancs:
        if _eh_transferencia(l):
            ids.add(l.id)
        if l.conta_id is not None and _norm(l.descricao).startswith('transferencia'):
            grupos[(l.data, round(l.valor, 2))][l.tipo].append(l)
    for g in grupos.values():
        entradas = list(g['receita'])
        for saida in g['despesa']:
            par = next((e for e in entradas if e.conta_id != saida.conta_id), None)
            if par is not None:
                entradas.remove(par)
                ids.update((saida.id, par.id))
    return ids

def _natureza_auto(l, ids_transf):
    if l.id in ids_transf:
        return 'transferencia'
    d = _norm(l.descricao)
    if d.startswith(('saldo inicial', 'investimento inicial')):
        return 'saldo_inicial'
    if d == 'ajuste' or d.startswith(('ajuste de conciliacao', 'ajuste de saldo', 'atualizacao de saldo')):
        return 'ajuste'
    if l.conta is not None and 'previdencia' in _norm(l.conta.nome):
        return 'aporte'
    return 'normal'

def _meses_entre(inicio, fim):
    a, m = inicio.year, inicio.month
    while (a, m) <= (fim.year, fim.month):
        yield a, m
        a, m = (a + 1, 1) if m == 12 else (a, m + 1)

def _itens_resultado(inicio, fim):
    """(itens que contam no resultado, itens que ficaram de fora com a natureza de cada um).
    Item que conta: {'l': lançamento, 'tipo', 'valor', 'parcela': (k, n) ou None, 'periodo': (ano, mês)}."""
    lancs = Lancamento.query.filter(Lancamento.data >= inicio, Lancamento.data <= fim).all()
    ids_transf = _pontas_de_transferencia(lancs)
    forcada = {n.lancamento_id: n.natureza for n in LancamentoNatureza.query.all()}
    parceladas = {p.lancamento_id: p.parcelas for p in Parcelamento.query.all() if (p.parcelas or 0) > 1}
    contam, fora = [], []
    for l in lancs:
        nat = forcada.get(l.id) or _natureza_auto(l, ids_transf)
        if nat != 'normal':
            fora.append((l, nat))
        elif l.tipo == 'despesa' and l.id in parceladas:
            continue   # entra abaixo, parcela por parcela
        else:
            contam.append({'l': l, 'tipo': l.tipo, 'valor': l.valor, 'parcela': None,
                           'periodo': (l.data.year, l.data.month)})
    if parceladas:
        inicios = {i.lancamento_id: (i.ano, i.mes) for i in ParcelamentoInicio.query.all()}
        compras = Lancamento.query.filter(Lancamento.id.in_(list(parceladas)), Lancamento.data <= fim).all()
        for l in compras:
            if l.tipo != 'despesa' or (forcada.get(l.id) or 'normal') != 'normal':
                continue
            n = parceladas[l.id]
            a0, m0 = inicios.get(l.id) or (l.data.year, l.data.month)
            base = round(l.valor / n, 2)
            for a, m in _meses_entre(inicio, fim):
                k = (a - a0) * 12 + m - m0
                if 0 <= k < n:
                    valor = base if k < n - 1 else round(l.valor - base * (n - 1), 2)
                    contam.append({'l': l, 'tipo': 'despesa', 'valor': valor, 'parcela': (k + 1, n), 'periodo': (a, m)})
    return contam, fora

def _resultado_periodo(inicio, fim):
    contam, fora = _itens_resultado(inicio, fim)
    receitas = round(sum(i['valor'] for i in contam if i['tipo'] == 'receita'), 2)
    despesas = round(sum(i['valor'] for i in contam if i['tipo'] == 'despesa'), 2)
    return {'receitas': receitas, 'despesas': despesas, 'resultado': round(receitas - despesas, 2),
            'itens': contam, 'fora': fora}

def _resultado_mes(ano, mes):
    return _resultado_periodo(date(ano, mes, 1), date(ano, mes, calendar.monthrange(ano, mes)[1]))

def _pagar_fatura(cartao, origem_id, fim_mes):
    """Paga o que JÁ VENCEU do cartão (compras à vista + parcelas até o mês fechado) com dinheiro
    da conta escolhida. O pagamento tem a data de HOJE (quando o dinheiro realmente sai): se for
    feito depois do fim do mês, a dívida daquele mês continua no passivo em 31/mês.
    Parcelas de meses futuros continuam em aberto. É uma transferência (conta -> cartão), não uma
    despesa nova: as compras já foram contadas quando lançadas. Se não há nada vencido, não faz nada."""
    origem = Conta.query.get(origem_id)
    if origem is None or origem.tipo == 'cartao':
        return
    hoje = _hoje_brasil()
    total_hoje, _, _ = _fatura_cartao(cartao, hoje)
    _, vencido, _ = _fatura_cartao(cartao, fim_mes, pagos_ate=date.max)
    valor = round(min(vencido, total_hoje), 2)
    if valor <= 0:
        return
    db.session.add_all([
        Lancamento(descricao=f'Transferência → {cartao.nome}', valor=valor, tipo='despesa',
                   data=hoje, conta_id=origem.id, observacao='Pagamento de fatura no fechamento'),
        Lancamento(descricao=f'Transferência ← {origem.nome}', valor=valor, tipo='receita',
                   data=hoje, conta_id=cartao.id, observacao='Pagamento de fatura no fechamento'),
    ])
    db.session.commit()

def _calcular_fechamento(ano, mes):
    inicio = date(ano, mes, 1)
    fim = date(ano, mes, calendar.monthrange(ano, mes)[1])

    r = _resultado_periodo(inicio, fim)
    receitas, despesas = r['receitas'], r['despesas']

    # Saldo das contas até o último dia do mês (mesma lógica da tela Contas)
    ate_fim = Lancamento.query.filter(Lancamento.conta_id.isnot(None), Lancamento.data <= fim).all()
    # Cartão de crédito não é dinheiro em conta: fica fora do saldo (aparece como passivo)
    saldo_contas = sum(l.valor if l.tipo == 'receita' else -l.valor
                       for l in ate_fim if l.conta is None or l.conta.tipo != 'cartao')

    # Poupança (e itens ligados a uma conta) entram com o saldo da conta até o fim do mês fechado
    itens = _itens_patrimonio(ate=fim)
    total_ativos = sum(i.valor_exib for i in itens if i.tipo == 'ativo')
    total_passivos = sum(i.valor_exib for i in itens if i.tipo == 'passivo')
    detalhes = [
        {'id': i.id, 'nome': i.nome, 'tipo': i.tipo, 'grupo': i.grupo, 'valor': i.valor_exib}
        for i in itens
    ]
    return {
        'receitas': receitas,
        'despesas': despesas,
        'saldo_contas': saldo_contas,
        'total_ativos': total_ativos,
        'total_passivos': total_passivos,
        'detalhes': json.dumps(detalhes),
    }

@app.route('/fechamento')
def fechamento():
    hoje = date.today()
    regs = Fechamento.query.order_by(Fechamento.ano, Fechamento.mes).all()

    linhas = []
    anterior = None
    for f in regs:
        var = pct = outros = None
        if anterior is not None:
            var = f.patrimonio_liquido - anterior.patrimonio_liquido
            if anterior.patrimonio_liquido:
                pct = var / abs(anterior.patrimonio_liquido) * 100
            if f.resultado is not None:
                outros = var - f.resultado
        linhas.append({'f': f, 'var': var, 'pct': pct, 'outros': outros})
        anterior = f

    # Detalhe de um mês (item a item, comparado com o fechamento anterior)
    detalhe = None
    ver = request.args.get('ver', type=int)
    if ver:
        for i, ln in enumerate(linhas):
            if ln['f'].id != ver:
                continue
            atual = json.loads(ln['f'].detalhes or '[]')
            ant_f = linhas[i - 1]['f'] if i > 0 else None
            ant_lista = json.loads(ant_f.detalhes or '[]') if ant_f else []
            tem_ant = bool(ant_lista)
            mapa_ant = {x['id']: x for x in ant_lista}
            mapa_atual = {x['id']: x for x in atual}
            itens = []
            for x in atual:
                p = mapa_ant.get(x['id'])
                itens.append({
                    'nome': x['nome'], 'tipo': x['tipo'], 'grupo': x['grupo'],
                    'atual': x['valor'],
                    'anterior': p['valor'] if p else None,
                    'novo': tem_ant and p is None,
                })
            for x in ant_lista:
                if x['id'] not in mapa_atual:
                    itens.append({
                        'nome': x['nome'], 'tipo': x['tipo'], 'grupo': x['grupo'],
                        'atual': None, 'anterior': x['valor'], 'novo': False,
                    })
            for it in itens:
                it['var'] = (it['atual'] or 0) - (it['anterior'] or 0) if tem_ant else None
                if it['var'] is None:
                    it['impacto'] = None
                else:
                    it['impacto'] = it['var'] if it['tipo'] == 'ativo' else -it['var']
            itens.sort(key=lambda it: (0 if it['tipo'] == 'ativo' else 1, it['grupo'], it['nome']))
            detalhe = {'linha': ln, 'itens': itens, 'tem_ant': tem_ant, 'ant': ant_f}
            break

    # Mês sugerido para fechar: o mês anterior ao atual
    m_ant, a_ant = hoje.month - 1, hoje.year
    if m_ant == 0:
        m_ant, a_ant = 12, a_ant - 1
    mes_sugerido = f"{a_ant}-{m_ant:02d}"

    # Cartões com fatura em aberto: cada um pode ser pago com uma conta ao fechar o mês
    cartoes_fatura = []
    for c in Conta.query.filter_by(tipo='cartao').order_by(Conta.id).all():
        fatura = max(0 - _saldo_conta(c), 0)
        if fatura > 0:
            cartoes_fatura.append({'conta': c, 'fatura': fatura})
    contas_pagamento = Conta.query.filter(Conta.tipo != 'cartao').order_by(Conta.id).all()

    return render_template('fechamento.html',
        cartoes_fatura=cartoes_fatura,
        contas_pagamento=contas_pagamento,
        linhas=linhas,
        linhas_desc=list(reversed(linhas)),
        detalhe=detalhe,
        mes_sugerido=mes_sugerido,
        mes_max=hoje.strftime('%Y-%m'),
        graf_labels=json.dumps([ln['f'].periodo for ln in linhas]),
        graf_pl=json.dumps([round(ln['f'].patrimonio_liquido, 2) for ln in linhas]),
        graf_ativos=json.dumps([round(ln['f'].total_ativos or 0, 2) for ln in linhas]),
        graf_passivos=json.dumps([round(ln['f'].total_passivos or 0, 2) for ln in linhas]),
    )

@app.route('/fechamento/fechar', methods=['POST'])
def fechar_mes():
    alvo = _parse_mes(request.form.get('mes', ''))
    hoje = date.today()
    if alvo and (alvo[0], alvo[1]) <= (hoje.year, hoje.month):
        ano, mes = alvo
        fim_mes = date(ano, mes, calendar.monthrange(ano, mes)[1])
        for cartao in Conta.query.filter_by(tipo='cartao').order_by(Conta.id).all():
            origem_id = request.form.get(f'pagar_com_{cartao.id}', type=int)
            if origem_id:
                _pagar_fatura(cartao, origem_id, fim_mes)
        dados = _calcular_fechamento(ano, mes)
        f = Fechamento.query.filter_by(ano=ano, mes=mes).first()
        if f is None:
            f = Fechamento(ano=ano, mes=mes)
            db.session.add(f)
        f.receitas = dados['receitas']
        f.despesas = dados['despesas']
        f.saldo_contas = dados['saldo_contas']
        f.total_ativos = dados['total_ativos']
        f.total_passivos = dados['total_passivos']
        f.detalhes = dados['detalhes']
        f.manual = False
        f.fechado_em = datetime.utcnow()
        db.session.commit()
        return redirect(url_for('fechamento', ver=f.id))
    return redirect(url_for('fechamento'))

@app.route('/fechamento/manual', methods=['POST'])
def fechamento_manual():
    """Para informar à mão o patrimônio de um mês que já passou (ex.: o mês anterior ao primeiro fechamento)."""
    alvo = _parse_mes(request.form.get('mes', ''))
    if alvo:
        ano, mes = alvo
        ativos = abs(float(request.form.get('total_ativos') or 0))
        passivos = abs(float(request.form.get('total_passivos') or 0))
        f = Fechamento.query.filter_by(ano=ano, mes=mes).first()
        if f is None:
            db.session.add(Fechamento(
                ano=ano, mes=mes, total_ativos=ativos, total_passivos=passivos, manual=True
            ))
            db.session.commit()
        elif f.manual:
            f.total_ativos = ativos
            f.total_passivos = passivos
            f.fechado_em = datetime.utcnow()
            db.session.commit()
        # Mês já fechado pelo app: não sobrescreve
    return redirect(url_for('fechamento'))

@app.route('/fechamento/excluir/<int:id>', methods=['POST'])
def excluir_fechamento(id):
    # Remove só a fotografia do fechamento; lançamentos e patrimônio não são afetados
    f = Fechamento.query.get_or_404(id)
    db.session.delete(f)
    db.session.commit()
    return redirect(url_for('fechamento'))

# ─── CONECTOR COM O CLAUDE (MCP) ──────────────────────────────────────────────
# Só funciona se existir a variável MCP_TOKEN no Railway (mínimo 24 caracteres).
# O endereço do conector é  /mcp/<MCP_TOKEN>  — o token funciona como chave de acesso.
# O Claude consulta, lança e pode apagar um lançamento (excluir_lancamento, sempre em 2 passos:
# primeiro mostra o que vai sair, depois só apaga com confirmar=true). Não existe ferramenta de editar.

MCP_VERSOES = ['2025-06-18', '2025-03-26', '2024-11-05']

def _hoje_brasil():
    # O servidor roda em UTC; horário de Brasília = UTC-3
    return (datetime.utcnow() - timedelta(hours=3)).date()

def _norm(txt):
    t = unicodedata.normalize('NFKD', str(txt or '')).encode('ascii', 'ignore').decode()
    return t.strip().casefold()

def _parse_valor(v):
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v or '').replace('R$', '').replace(' ', '').strip()
    if ',' in s:
        s = s.replace('.', '').replace(',', '.')
    return float(s)

def _achar_por_nome(itens, nome):
    alvo = _norm(nome)
    exatos = [i for i in itens if _norm(i.nome) == alvo]
    if exatos:
        return exatos[0]
    parciais = [i for i in itens if alvo and (alvo in _norm(i.nome) or _norm(i.nome) in alvo)]
    if len(parciais) == 1:
        return parciais[0]
    # Todas as palavras do que foi dito aparecem no nome (ex.: "cartao pj" -> "Cartão de Crédito PJ")
    palavras = set(alvo.split())
    por_palavras = [i for i in itens if palavras and palavras <= set(_norm(i.nome).split())]
    return por_palavras[0] if len(por_palavras) == 1 else None

MCP_TOOLS = [
    {
        'name': 'listar_categorias_e_contas',
        'description': 'Lista as contas e as categorias (de receita e de despesa) cadastradas no app de finanças. Use antes de lançar, para escolher categoria e conta com os nomes certos.',
        'inputSchema': {'type': 'object', 'properties': {}},
        'annotations': {'readOnlyHint': True},
    },
    {
        'name': 'lancar',
        'description': 'Registra uma receita ou uma despesa no app de finanças. Confirme com o usuário descrição, valor, tipo, data e conta antes de chamar. O valor é sempre positivo; o tipo diz se é receita ou despesa.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'descricao': {'type': 'string', 'description': 'Ex.: Supermercado'},
                'valor': {'type': 'number', 'description': 'Valor em reais, positivo. Ex.: 80.50'},
                'tipo': {'type': 'string', 'enum': ['receita', 'despesa']},
                'data': {'type': 'string', 'description': 'AAAA-MM-DD. Se omitida, usa a data de hoje (Brasília).'},
                'categoria': {'type': 'string', 'description': 'Nome de uma categoria do mesmo tipo (opcional).'},
                'conta': {'type': 'string', 'description': 'Nome da conta (opcional; se omitida, usa a primeira conta).'},
                'observacao': {'type': 'string', 'description': 'Anotação opcional.'},
                'parcelas': {'type': 'integer', 'description': 'Só para despesa no cartão de crédito: número de parcelas (2 a 48). O valor informado é o TOTAL da compra. Padrão 1 (à vista).'},
                'primeira_parcela': {'type': 'string', 'description': 'Opcional, só com parcelas: mês em que a 1ª parcela vence, no formato AAAA-MM (ex.: 2026-12). Se omitido, é o mês da compra.'},
            },
            'required': ['descricao', 'valor', 'tipo'],
        },
        'annotations': {'readOnlyHint': False, 'destructiveHint': False},
    },
    {
        'name': 'ultimos_lancamentos',
        'description': 'Mostra os lançamentos mais recentes do app de finanças.',
        'inputSchema': {
            'type': 'object',
            'properties': {'limite': {'type': 'integer', 'description': 'Quantidade (1 a 30). Padrão 10.'}},
        },
        'annotations': {'readOnlyHint': True},
    },
    {
        'name': 'resumo_mes',
        'description': 'Resumo de um mês: receitas, despesas (sem contar transferências entre contas), resultado e despesas por categoria. Sem parâmetros, usa o mês atual.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'ano': {'type': 'integer'},
                'mes': {'type': 'integer', 'description': '1 a 12'},
            },
        },
        'annotations': {'readOnlyHint': True},
    },
    {
        'name': 'consultar_patrimonio',
        'description': 'Mostra o patrimônio: ativos e passivos por grupo, item a item, com totais e patrimônio líquido.',
        'inputSchema': {'type': 'object', 'properties': {}},
        'annotations': {'readOnlyHint': True},
    },
    {
        'name': 'consultar_contas',
        'description': 'Mostra o saldo de cada conta (entradas, saídas e saldo) e o saldo total.',
        'inputSchema': {'type': 'object', 'properties': {}},
        'annotations': {'readOnlyHint': True},
    },
    {
        'name': 'consultar_metas',
        'description': 'Mostra as metas financeiras (ativas e concluídas) com valor alvo, valor atual, percentual e prazo.',
        'inputSchema': {'type': 'object', 'properties': {}},
        'annotations': {'readOnlyHint': True},
    },
    {
        'name': 'consultar_fechamentos',
        'description': 'Mostra todos os meses já fechados: receitas, despesas, resultado, ativos, passivos, patrimônio líquido e a variação em relação ao mês anterior.',
        'inputSchema': {'type': 'object', 'properties': {}},
        'annotations': {'readOnlyHint': True},
    },
    {
        'name': 'resumo_ano',
        'description': 'Resumo de um ano: receitas, despesas e resultado mês a mês (sem transferências entre contas), mais totais por categoria. Sem parâmetros, usa o ano atual.',
        'inputSchema': {'type': 'object', 'properties': {'ano': {'type': 'integer'}}},
        'annotations': {'readOnlyHint': True},
    },
    {
        'name': 'buscar_lancamentos',
        'description': 'Busca lançamentos com filtros (todos opcionais): texto na descrição, tipo, categoria, conta e período. Mostra os mais recentes e os totais do filtro.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'texto': {'type': 'string', 'description': 'Trecho da descrição.'},
                'tipo': {'type': 'string', 'enum': ['receita', 'despesa']},
                'categoria': {'type': 'string', 'description': 'Nome da categoria.'},
                'conta': {'type': 'string', 'description': 'Nome da conta.'},
                'data_inicio': {'type': 'string', 'description': 'AAAA-MM-DD'},
                'data_fim': {'type': 'string', 'description': 'AAAA-MM-DD'},
                'limite': {'type': 'integer', 'description': 'Quantos mostrar (1 a 100). Padrão 30.'},
            },
        },
        'annotations': {'readOnlyHint': True},
    },
    {
        'name': 'excluir_lancamento',
        'description': 'APAGA DEFINITIVAMENTE um lançamento, pelo número (#id) que aparece em buscar_lancamentos e ultimos_lancamentos. Não dá para desfazer. Funciona em 2 passos: chame primeiro SEM confirmar para ver exatamente o que será apagado, mostre isso ao usuário e só chame de novo com confirmar=true depois que ele disser que pode apagar. Se for uma transferência entre contas, apaga também a outra ponta. Nunca apague vários lançamentos sem o usuário ter confirmado cada um.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'id': {'type': 'integer', 'description': 'Número do lançamento (o #id mostrado na busca).'},
                'confirmar': {'type': 'boolean', 'description': 'true só depois de o usuário confirmar. Sem isso, apenas mostra o que seria apagado.'},
            },
            'required': ['id'],
        },
        'annotations': {'readOnlyHint': False, 'destructiveHint': True},
    },
    {
        'name': 'transferir',
        'description': 'Transfere dinheiro entre duas contas, sem ser receita nem despesa. Para pagar a fatura de um cartão: origem = conta de onde saiu o dinheiro, destino = o cartão. Confirme com o usuário origem, destino, valor e data antes de chamar.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'origem': {'type': 'string', 'description': 'Nome da conta de onde o dinheiro sai (não pode ser cartão de crédito).'},
                'destino': {'type': 'string', 'description': 'Nome da conta que recebe (pode ser o cartão, para pagar a fatura).'},
                'valor': {'type': 'number', 'description': 'Valor em reais, positivo. Ex.: 2170.90'},
                'data': {'type': 'string', 'description': 'AAAA-MM-DD. Se omitida, usa a data de hoje (Brasília).'},
                'observacao': {'type': 'string', 'description': 'Anotação opcional.'},
            },
            'required': ['origem', 'destino', 'valor'],
        },
        'annotations': {'readOnlyHint': False, 'destructiveHint': False},
    },
    {
        'name': 'fechar_mes',
        'description': 'Fecha um mês: grava a foto de receitas, despesas, saldo das contas, ativos e passivos. Funciona em 2 passos: chame primeiro SEM confirmar para ver a prévia, mostre ao usuário e só chame de novo com confirmar=true depois que ele disser que pode fechar. Se o mês já estava fechado, o fechamento é refeito com os números de agora. Não paga fatura de cartão (use transferir para isso).',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'mes': {'type': 'string', 'description': 'Mês a fechar, no formato AAAA-MM. Ex.: 2026-11'},
                'confirmar': {'type': 'boolean', 'description': 'true só depois de o usuário confirmar. Sem isso, apenas mostra a prévia.'},
            },
            'required': ['mes'],
        },
        'annotations': {'readOnlyHint': False, 'destructiveHint': True},
    },
    {
        'name': 'atualizar_patrimonio',
        'description': 'Atualiza o valor de um item manual do Patrimônio, como o saldo devedor do FINANCIAMENTO CAIXA ou o valor de um imóvel. Saldos de contas e cartões são automáticos e não mudam por aqui. Confirme com o usuário o item e o novo valor antes de chamar.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'nome': {'type': 'string', 'description': 'Nome do item do Patrimônio. Ex.: FINANCIAMENTO CAIXA'},
                'valor': {'type': 'number', 'description': 'Novo valor em reais, positivo (use 0 para quitado). Ex.: 124000.50'},
            },
            'required': ['nome', 'valor'],
        },
        'annotations': {'readOnlyHint': False, 'destructiveHint': False},
    },
    {
        'name': 'conciliar_mes',
        'description': 'SOMENTE LEITURA. Mostra a prévia de um mês: receitas, despesas e resultado REGISTRADOS no fechamento ao lado dos valores RECALCULADOS (sem transferências entre contas, aportes, saldo inicial e ajustes; compras parceladas pela parcela do mês), o que ficou de fora e por quê, e a conciliação com a variação do patrimônio. Não altera nada.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'mes': {'type': 'string', 'description': 'Mês no formato AAAA-MM. Ex.: 2026-10'},
            },
            'required': ['mes'],
        },
        'annotations': {'readOnlyHint': True},
    },
    {
        'name': 'reprocessar_resultado',
        'description': 'Recalcula receitas e despesas de fechamentos JÁ GRAVADOS com as regras atuais. Mexe só em receitas e despesas (ativos, passivos e patrimônio daquele mês ficam como estão) e guarda os valores antigos no histórico. Sem confirmar=true só mostra a prévia. Só use confirmar=true depois de o usuário ver a prévia e dizer sim.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'meses': {'type': 'string', 'description': 'Um ou mais meses AAAA-MM separados por vírgula. Ex.: 2026-10,2026-11'},
                'confirmar': {'type': 'boolean', 'description': 'true para gravar. Omita para ver a prévia.'},
            },
            'required': ['meses'],
        },
        'annotations': {'readOnlyHint': False, 'destructiveHint': False},
    },
    {
        'name': 'classificar_lancamento',
        'description': 'Marca a natureza de UM lançamento quando a regra automática errou, sem alterar o lançamento. Naturezas: normal (conta como receita/despesa), transferencia, aporte, saldo_inicial, ajuste. Exige justificativa. Use buscar_lancamentos para achar o número (#id).',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'id': {'type': 'integer', 'description': 'Número do lançamento (o #id).'},
                'natureza': {'type': 'string', 'enum': ['normal', 'transferencia', 'aporte', 'saldo_inicial', 'ajuste']},
                'justificativa': {'type': 'string', 'description': 'Por que essa classificação. Ex.: rendimento confirmado no extrato.'},
            },
            'required': ['id', 'natureza', 'justificativa'],
        },
        'annotations': {'readOnlyHint': False, 'destructiveHint': False},
    },
    {
        'name': 'corrigir_item_fechamento',
        'description': 'Corrige o valor de UM item do patrimônio dentro de um fechamento JÁ GRAVADO (ex.: o saldo do FINANCIAMENTO CAIXA em 31/10, quando o fechamento pegou o saldo de outra data). Ajusta os totais de ativos, passivos e patrimônio daquele mês e guarda o valor antigo no histórico. Não mexe em receitas, despesas nem em outros meses. Sem confirmar=true só mostra a prévia. Só use confirmar=true depois de o usuário ver a prévia e dizer sim.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'mes': {'type': 'string', 'description': 'Mês do fechamento, AAAA-MM. Ex.: 2026-10'},
                'item': {'type': 'string', 'description': 'Nome do item do patrimônio. Ex.: FINANCIAMENTO CAIXA'},
                'valor': {'type': 'number', 'description': 'Valor correto do item na data do fechamento, positivo. Ex.: 126321.16'},
                'motivo': {'type': 'string', 'description': 'Por que está corrigindo. Ex.: saldo devedor em 31/10 informado pelo usuário.'},
                'confirmar': {'type': 'boolean', 'description': 'true para gravar. Omita para ver a prévia.'},
            },
            'required': ['mes', 'item', 'valor'],
        },
        'annotations': {'readOnlyHint': False, 'destructiveHint': False},
    },
]

def _mcp_listar_base(args):
    cats = Categoria.query.order_by(Categoria.tipo, Categoria.nome).all()
    todas = Conta.query.order_by(Conta.id).all()
    linhas = ['Contas (a primeira é a padrão):']
    linhas += [f'- {c.nome}' for c in todas] or ['- (nenhuma)']
    linhas.append('Categorias de receita:')
    linhas += [f'- {c.nome}' for c in cats if c.tipo == 'receita']
    linhas.append('Categorias de despesa:')
    linhas += [f'- {c.nome}' for c in cats if c.tipo == 'despesa']
    return '\n'.join(linhas), False

def _mcp_lancar(args):
    descricao = str(args.get('descricao') or '').strip()[:200]
    tipo = _norm(args.get('tipo'))
    if not descricao:
        return 'Informe a descrição do lançamento.', True
    if tipo not in ('receita', 'despesa'):
        return "O tipo precisa ser 'receita' ou 'despesa'.", True
    try:
        valor = round(_parse_valor(args.get('valor')), 2)
    except (ValueError, TypeError):
        return 'Valor inválido.', True
    if valor <= 0 or valor > 100000000:
        return 'O valor precisa ser maior que zero (sempre positivo).', True

    if args.get('data'):
        try:
            data_l = datetime.strptime(str(args['data']).strip(), '%Y-%m-%d').date()
        except ValueError:
            return 'Data inválida. Use o formato AAAA-MM-DD.', True
    else:
        data_l = _hoje_brasil()

    categoria = None
    if args.get('categoria'):
        cats = Categoria.query.filter_by(tipo=tipo).all()
        categoria = _achar_por_nome(cats, args['categoria'])
        if categoria is None:
            nomes = ', '.join(c.nome for c in sorted(cats, key=lambda c: c.nome))
            return f'Categoria não encontrada para {tipo}. Opções: {nomes}.', True

    todas = Conta.query.order_by(Conta.id).all()
    conta = None
    if args.get('conta'):
        conta = _achar_por_nome(todas, args['conta'])
        if conta is None:
            nomes = ', '.join(c.nome for c in todas)
            return f'Conta não encontrada. Opções: {nomes}.', True
    elif todas:
        conta = todas[0]

    try:
        parcelas = int(args.get('parcelas') or 1)
    except (ValueError, TypeError):
        return 'Número de parcelas inválido.', True
    if parcelas < 1 or parcelas > 48:
        return 'O número de parcelas deve ficar entre 1 e 48.', True
    inicio = None
    if parcelas > 1:
        if tipo != 'despesa' or conta is None or conta.tipo != 'cartao':
            return 'Compra parcelada só vale para despesa no cartão de crédito. Informe a conta do cartão.', True
        try:
            inicio = _parse_mes(str(args.get('primeira_parcela') or ''))
        except ValueError:
            return "Mês da 1ª parcela inválido. Use o formato AAAA-MM (ex.: 2026-12).", True
        if inicio and inicio < (data_l.year, data_l.month):
            return 'A 1ª parcela não pode ser anterior ao mês da compra.', True
        descricao = f'{descricao[:190]} ({parcelas}x)'

    try:
        l = Lancamento(
            descricao=descricao, valor=valor, tipo=tipo, data=data_l,
            categoria_id=categoria.id if categoria else None,
            conta_id=conta.id if conta else None,
            observacao=str(args.get('observacao') or '')[:500],
        )
        db.session.add(l)
        if parcelas > 1:
            db.session.flush()
            db.session.add(Parcelamento(lancamento_id=l.id, parcelas=parcelas))
            if inicio and inicio != (data_l.year, data_l.month):
                db.session.add(ParcelamentoInicio(lancamento_id=l.id, ano=inicio[0], mes=inicio[1]))
        db.session.commit()
    except Exception:
        db.session.rollback()
        return 'Não consegui salvar o lançamento.', True

    texto = (f"Lançamento registrado: {tipo} de R$ {brl_num(valor)} — {descricao} "
             f"({data_l.strftime('%d/%m/%Y')}). "
             f"Categoria: {categoria.nome if categoria else 'sem categoria'}. "
             f"Conta: {conta.nome if conta else 'sem conta'}.")
    if parcelas > 1:
        texto += (f" Parcelado em {parcelas}x de aproximadamente R$ {brl_num(valor / parcelas)}: "
                  "o total entra na dívida do cartão e as parcelas futuras ficam a vencer.")
        if inicio:
            texto += f" A 1ª parcela vence em {inicio[1]:02d}/{inicio[0]}."
    return texto, False

def _mcp_ultimos(args):
    try:
        limite = max(1, min(30, int(args.get('limite') or 10)))
    except (ValueError, TypeError):
        limite = 10
    itens = Lancamento.query.order_by(Lancamento.data.desc(), Lancamento.criado_em.desc()).limit(limite).all()
    if not itens:
        return 'Nenhum lançamento cadastrado.', False
    linhas = []
    for l in itens:
        sinal = '+' if l.tipo == 'receita' else '-'
        linhas.append(
            f"#{l.id} | {l.data.strftime('%d/%m/%Y')} | {sinal}R$ {brl_num(l.valor)} | {l.descricao} | "
            f"{l.categoria.nome if l.categoria else 'sem categoria'} | {l.conta.nome if l.conta else 'sem conta'}"
        )
    return '\n'.join(linhas), False

def _mcp_resumo_mes(args):
    hoje = _hoje_brasil()
    try:
        ano = int(args.get('ano') or hoje.year)
        mes = int(args.get('mes') or hoje.month)
        inicio = date(ano, mes, 1)
    except (ValueError, TypeError):
        return 'Ano ou mês inválido.', True
    fim = date(ano, mes, calendar.monthrange(ano, mes)[1])
    r = _resultado_mes(ano, mes)
    receitas, despesas = r['receitas'], r['despesas']
    por_cat = defaultdict(float)
    for i in r['itens']:
        if i['tipo'] == 'despesa':
            por_cat[i['l'].categoria.nome if i['l'].categoria else 'Sem categoria'] += i['valor']
    linhas = [
        f'Resumo de {mes:02d}/{ano} (sem transferências, aportes, saldo inicial e ajustes; compras parceladas pela parcela do mês):',
        f'Receitas: R$ {brl_num(receitas)}',
        f'Despesas: R$ {brl_num(despesas)}',
        f'Resultado: R$ {brl_num(receitas - despesas)}',
    ]
    if por_cat:
        linhas.append('Despesas por categoria:')
        for nome, v in sorted(por_cat.items(), key=lambda x: x[1], reverse=True):
            linhas.append(f'- {nome}: R$ {brl_num(v)}')
    return '\n'.join(linhas), False

def _rs(v):
    return 'R$ ' + brl_num(v)

def _rs_sinal(v):
    return ('+' if v > 0 else '') + 'R$ ' + brl_num(v)

def _data_br(d):
    return d.strftime('%d/%m/%Y') if d else '—'

def _mcp_patrimonio(args):
    itens = _itens_patrimonio()
    if not itens:
        return 'Nenhum item de patrimônio cadastrado.', False
    linhas = []
    for tipo, titulo in (('ativo', 'ATIVOS'), ('passivo', 'PASSIVOS')):
        do_tipo = [i for i in itens if i.tipo == tipo]
        linhas.append(f'{titulo}: {_rs(sum(i.valor_exib for i in do_tipo))}')
        for grupo, _icone in GRUPOS_PATRIMONIO[tipo]:
            lista = [i for i in do_tipo if i.grupo == grupo]
            if not lista:
                continue
            linhas.append(f'  {grupo}: {_rs(sum(i.valor_exib for i in lista))}')
            for i in lista:
                origem = 'saldo automático da conta' if i.auto else f'atualizado em {_data_br(i.atualizado_em)}'
                linhas.append(f'    - {i.nome}: {_rs(i.valor_exib)} ({origem})')
    ativos = sum(i.valor_exib for i in itens if i.tipo == 'ativo')
    passivos = sum(i.valor_exib for i in itens if i.tipo == 'passivo')
    linhas.append(f'PATRIMÔNIO LÍQUIDO: {_rs(ativos - passivos)}')
    return '\n'.join(linhas), False

def _mcp_contas(args):
    todas = Conta.query.order_by(Conta.id).all()
    if not todas:
        return 'Nenhuma conta cadastrada.', False
    linhas = []
    total = 0
    faturas = 0
    for c in todas:
        rec = sum(l.valor for l in c.lancamentos if l.tipo == 'receita')
        desp = sum(l.valor for l in c.lancamentos if l.tipo == 'despesa')
        saldo = round(rec - desp, 2) + 0.0
        if c.tipo == 'cartao':
            fatura = round(0 - saldo, 2) + 0.0
            faturas += fatura
            _, vencido, _ = _fatura_cartao(c, _hoje_brasil(), pagos_ate=date.max, por_fatura=True)
            vencido = min(vencido, max(fatura, 0))
            a_vencer = max(round(fatura - vencido, 2) + 0.0, 0.0)
            linhas.append(f'{c.nome} (cartão de crédito): dívida em aberto {_rs(fatura)}, sendo fatura em aberto {_rs(vencido)} e próximas faturas {_rs(a_vencer)} (compras {_rs(desp)} | pagamentos {_rs(rec)})')
        else:
            total += saldo
            linhas.append(f'{c.nome}: saldo {_rs(saldo)} (entradas {_rs(rec)} | saídas {_rs(desp)})')
    linhas.append(f'Saldo total das contas (sem o cartão): {_rs(total)}')
    if any(c.tipo == 'cartao' for c in todas):
        linhas.append(f'Fatura total dos cartões: {_rs(faturas)}')
    linhas.append('Obs.: as entradas e saídas incluem transferências entre contas, como na tela Contas.')
    return '\n'.join(linhas), False

def _mcp_metas(args):
    metas_ = Meta.query.order_by(Meta.ativa.desc(), Meta.criada_em.desc()).all()
    if not metas_:
        return 'Nenhuma meta cadastrada.', False
    linhas = []
    for m in metas_:
        pct = (m.valor_atual / m.valor_alvo * 100) if m.valor_alvo else 0
        prazo = f", prazo {_data_br(m.prazo)}" if m.prazo else ''
        status = 'ativa' if m.ativa else 'concluída'
        linhas.append(f'{m.nome} ({status}): {_rs(m.valor_atual)} de {_rs(m.valor_alvo)} ({pct:.0f}%){prazo}')
    return '\n'.join(linhas), False

def _mcp_fechamentos(args):
    regs = Fechamento.query.order_by(Fechamento.ano, Fechamento.mes).all()
    if not regs:
        return 'Nenhum mês fechado ainda.', False
    linhas = []
    anterior = None
    for f in regs:
        partes = [f'{f.periodo}' + (' (informado manualmente)' if f.manual else '')]
        if f.resultado is not None:
            partes.append(f'receitas {_rs(f.receitas)} | despesas {_rs(f.despesas)} | resultado {_rs(f.resultado)}')
        partes.append(f'ativos {_rs(f.total_ativos)} | passivos {_rs(f.total_passivos)} | patrimônio líquido {_rs(f.patrimonio_liquido)}')
        if anterior is not None:
            var = f.patrimonio_liquido - anterior.patrimonio_liquido
            texto = f'variação do patrimônio {_rs_sinal(var)}'
            if anterior.patrimonio_liquido:
                texto += f' ({var / abs(anterior.patrimonio_liquido) * 100:+.2f}%)'
            if f.resultado is not None:
                texto += f' | outros efeitos {_rs_sinal(var - f.resultado)}'
            partes.append(texto)
        linhas.append(' | '.join(partes))
        anterior = f
    return '\n'.join(linhas), False

def _mcp_resumo_ano(args):
    hoje = _hoje_brasil()
    try:
        ano = int(args.get('ano') or hoje.year)
        inicio, fim = date(ano, 1, 1), date(ano, 12, 31)
    except (ValueError, TypeError):
        return 'Ano inválido.', True
    itens, _fora = _itens_resultado(inicio, fim)
    linhas = [f'Resumo de {ano} (sem transferências, aportes, saldo inicial e ajustes; parceladas pela parcela do mês):']
    tot_r = tot_d = 0
    for m in range(1, 13):
        r = round(sum(i['valor'] for i in itens if i['periodo'][1] == m and i['tipo'] == 'receita'), 2)
        d = round(sum(i['valor'] for i in itens if i['periodo'][1] == m and i['tipo'] == 'despesa'), 2)
        tot_r += r
        tot_d += d
        if r or d:
            linhas.append(f'{MESES_PT[m - 1]}: receitas {_rs(r)} | despesas {_rs(d)} | resultado {_rs(r - d)}')
    linhas.append(f'TOTAL: receitas {_rs(tot_r)} | despesas {_rs(tot_d)} | resultado {_rs(tot_r - tot_d)}')
    for tipo, titulo in (('despesa', 'Despesas por categoria'), ('receita', 'Receitas por categoria')):
        por_cat = defaultdict(float)
        for i in itens:
            if i['tipo'] == tipo:
                por_cat[i['l'].categoria.nome if i['l'].categoria else 'Sem categoria'] += i['valor']
        if por_cat:
            linhas.append(f'{titulo}:')
            for nome, v in sorted(por_cat.items(), key=lambda x: x[1], reverse=True):
                linhas.append(f'- {nome}: {_rs(v)}')
    return '\n'.join(linhas), False

def _mcp_buscar(args):
    filtros = []
    if args.get('texto'):
        filtros.append(Lancamento.descricao.ilike('%' + str(args['texto']).strip() + '%'))
    if args.get('tipo'):
        tipo = _norm(args['tipo'])
        if tipo not in ('receita', 'despesa'):
            return "O tipo precisa ser 'receita' ou 'despesa'.", True
        filtros.append(Lancamento.tipo == tipo)
    if args.get('categoria'):
        cat = _achar_por_nome(Categoria.query.all(), args['categoria'])
        if cat is None:
            return 'Categoria não encontrada. Use listar_categorias_e_contas para ver os nomes.', True
        filtros.append(Lancamento.categoria_id == cat.id)
    if args.get('conta'):
        conta = _achar_por_nome(Conta.query.all(), args['conta'])
        if conta is None:
            return 'Conta não encontrada. Use listar_categorias_e_contas para ver os nomes.', True
        filtros.append(Lancamento.conta_id == conta.id)
    for campo, op in (('data_inicio', '>='), ('data_fim', '<=')):
        if args.get(campo):
            try:
                d = datetime.strptime(str(args[campo]).strip(), '%Y-%m-%d').date()
            except ValueError:
                return f'{campo} inválida. Use o formato AAAA-MM-DD.', True
            filtros.append(Lancamento.data >= d if op == '>=' else Lancamento.data <= d)
    try:
        limite = max(1, min(100, int(args.get('limite') or 30)))
    except (ValueError, TypeError):
        limite = 30

    q = Lancamento.query.filter(*filtros)
    total = q.count()
    if total == 0:
        return 'Nenhum lançamento encontrado com esses filtros.', False
    soma = lambda t: db.session.query(db.func.sum(Lancamento.valor)).filter(*filtros, Lancamento.tipo == t).scalar() or 0
    rec, desp = soma('receita'), soma('despesa')
    itens = q.order_by(Lancamento.data.desc(), Lancamento.criado_em.desc()).limit(limite).all()
    linhas = [
        f'{total} lançamento(s) encontrado(s); mostrando {len(itens)} mais recentes.',
        f'Totais do filtro: receitas {_rs(rec)} | despesas {_rs(desp)} (transferências entre contas incluídas).',
    ]
    for l in itens:
        sinal = '+' if l.tipo == 'receita' else '-'
        linhas.append(
            f"#{l.id} | {_data_br(l.data)} | {sinal}R$ {brl_num(l.valor)} | {l.descricao} | "
            f"{l.categoria.nome if l.categoria else 'sem categoria'} | {l.conta.nome if l.conta else 'sem conta'}"
        )
    return '\n'.join(linhas), False

def _linha_lancamento(l):
    sinal = '+' if l.tipo == 'receita' else '-'
    return (f"#{l.id} | {_data_br(l.data)} | {sinal}R$ {brl_num(l.valor)} | {l.descricao} | "
            f"{l.categoria.nome if l.categoria else 'sem categoria'} | {l.conta.nome if l.conta else 'sem conta'}")

def _par_transferencia(l):
    """Se o lançamento é uma ponta de transferência entre contas, devolve a outra ponta (ou None).
    A transferência cria 2 lançamentos: 'Transferência → Destino' (despesa na origem) e
    'Transferência ← Origem' (receita no destino), com a mesma data e o mesmo valor."""
    desc = l.descricao or ''
    if l.conta is None or not (desc.startswith('Transferência →') or desc.startswith('Transferência ←')):
        return None
    saida = desc.startswith('Transferência →')
    nome_outra = desc[len('Transferência →'):].strip()
    desc_par = f"Transferência {'←' if saida else '→'} {l.conta.nome}"
    candidatos = [c for c in Lancamento.query.filter(
        Lancamento.id != l.id,
        Lancamento.data == l.data,
        Lancamento.valor == l.valor,
        Lancamento.tipo == ('receita' if saida else 'despesa'),
        Lancamento.descricao == desc_par,
    ).all() if c.conta is not None and c.conta.nome == nome_outra]
    if not candidatos:
        return None
    # Se houver mais de uma igual no mesmo dia, pega a criada mais perto desta
    candidatos.sort(key=lambda c: abs((c.criado_em - l.criado_em).total_seconds()) if c.criado_em and l.criado_em else 0)
    return candidatos[0]

def _mcp_excluir(args):
    try:
        id_ = int(args.get('id'))
    except (ValueError, TypeError):
        return 'Informe o número (#id) do lançamento. Use buscar_lancamentos para ver os números.', True
    l = Lancamento.query.get(id_)
    if l is None:
        return f'Lançamento #{id_} não encontrado (talvez já tenha sido apagado).', True

    par = _par_transferencia(l)
    alvos = [l] + ([par] if par else [])

    avisos = []
    if par:
        avisos.append('É uma transferência entre contas: as duas pontas serão apagadas juntas.')
    elif (l.descricao or '').startswith('Transferência'):
        avisos.append('Parece uma transferência, mas não achei a outra ponta; só este lançamento será apagado.')
    if Parcelamento.query.filter_by(lancamento_id=l.id).first():
        avisos.append('É uma compra parcelada: o total e todas as parcelas a vencer saem juntos.')
    meses = {(x.data.year, x.data.month) for x in alvos}
    fechados = [f'{m:02d}/{a}' for (a, m) in sorted(meses) if Fechamento.query.filter_by(ano=a, mes=m).first()]
    if fechados:
        avisos.append('O mês ' + ', '.join(fechados) + ' já está fechado: o fechamento guarda uma foto dos números '
                      'e NÃO será atualizado automaticamente.')

    confirmou = str(args.get('confirmar')).strip().lower() in ('true', '1', 'sim')
    if not confirmou:
        linhas = ['Nada foi apagado ainda. Este(s) lançamento(s) seria(m) apagado(s):']
        linhas += [_linha_lancamento(x) for x in alvos]
        linhas += avisos
        linhas.append('Se o usuário confirmar, chame excluir_lancamento de novo com o mesmo id e confirmar=true.')
        return '\n'.join(linhas), False

    resumo = [_linha_lancamento(x) for x in alvos]
    try:
        for x in alvos:
            Parcelamento.query.filter_by(lancamento_id=x.id).delete()
            ParcelamentoInicio.query.filter_by(lancamento_id=x.id).delete()
            db.session.delete(x)
        db.session.commit()
    except Exception:
        db.session.rollback()
        return 'Não consegui apagar o lançamento. Nada foi alterado.', True
    linhas = ['Apagado definitivamente:'] + resumo + avisos
    linhas.append('Use consultar_contas para conferir os saldos.')
    return '\n'.join(linhas), False

def _mcp_transferir(args):
    if not args.get('origem') or not args.get('destino'):
        return 'Informe a conta de origem e a de destino.', True
    todas = Conta.query.order_by(Conta.id).all()
    origem = _achar_por_nome(todas, args['origem'])
    destino = _achar_por_nome(todas, args['destino'])
    if origem is None or destino is None:
        nomes = ', '.join(c.nome for c in todas)
        return f'Conta de origem ou de destino não encontrada. Opções: {nomes}.', True
    if origem.id == destino.id:
        return 'A origem e o destino precisam ser contas diferentes.', True
    if origem.tipo == 'cartao':
        return 'O cartão de crédito não pode ser a origem. Para pagar a fatura, use o cartão como destino.', True
    try:
        valor = round(_parse_valor(args.get('valor')), 2)
    except (ValueError, TypeError):
        return 'Valor inválido.', True
    if valor <= 0 or valor > 100000000:
        return 'O valor precisa ser maior que zero (sempre positivo).', True
    if args.get('data'):
        try:
            data_t = datetime.strptime(str(args['data']).strip(), '%Y-%m-%d').date()
        except ValueError:
            return 'Data inválida. Use o formato AAAA-MM-DD.', True
    else:
        data_t = _hoje_brasil()
    obs = str(args.get('observacao') or '')[:500]
    try:
        db.session.add_all([
            Lancamento(descricao=f'Transferência → {destino.nome}', valor=valor, tipo='despesa',
                       data=data_t, conta_id=origem.id, observacao=obs),
            Lancamento(descricao=f'Transferência ← {origem.nome}', valor=valor, tipo='receita',
                       data=data_t, conta_id=destino.id, observacao=obs),
        ])
        db.session.commit()
    except Exception:
        db.session.rollback()
        return 'Não consegui salvar a transferência. Nada foi alterado.', True
    return (f"Transferência registrada: R$ {brl_num(valor)} de {origem.nome} para {destino.nome} "
            f"({data_t.strftime('%d/%m/%Y')}). Use consultar_contas para conferir os saldos."), False

def _mcp_fechar_mes(args):
    try:
        alvo = _parse_mes(str(args.get('mes') or ''))
    except ValueError:
        alvo = None
    if not alvo:
        return 'Informe o mês no formato AAAA-MM (ex.: 2026-11).', True
    ano, mes = alvo
    hoje = _hoje_brasil()
    if (ano, mes) > (hoje.year, hoje.month):
        return 'Não dá para fechar um mês que ainda não começou.', True
    dados = _calcular_fechamento(ano, mes)
    f = Fechamento.query.filter_by(ano=ano, mes=mes).first()
    resultado = dados['receitas'] - dados['despesas']
    patrimonio = dados['total_ativos'] - dados['total_passivos']
    resumo = (f"{mes:02d}/{ano}: receitas {_rs(dados['receitas'])} | despesas {_rs(dados['despesas'])} | "
              f"resultado {_rs(resultado)} | ativos {_rs(dados['total_ativos'])} | "
              f"passivos {_rs(dados['total_passivos'])} | patrimônio líquido {_rs(patrimonio)}")
    avisos = []
    if f is not None:
        avisos.append('Este mês já estava fechado' + (' (informado manualmente)' if f.manual else '') +
                      ': o fechamento será refeito com os números de agora.')
    if date(ano, mes, calendar.monthrange(ano, mes)[1]) > hoje:
        avisos.append('O mês ainda não acabou: o fechamento vai guardar os números até hoje.')

    confirmou = str(args.get('confirmar')).strip().lower() in ('true', '1', 'sim')
    if not confirmou:
        linhas = ['Nada foi gravado ainda. Prévia do fechamento:', resumo] + avisos
        linhas.append('Se o usuário confirmar, chame fechar_mes de novo com o mesmo mes e confirmar=true.')
        return '\n'.join(linhas), False

    try:
        if f is None:
            f = Fechamento(ano=ano, mes=mes)
            db.session.add(f)
        f.receitas = dados['receitas']
        f.despesas = dados['despesas']
        f.saldo_contas = dados['saldo_contas']
        f.total_ativos = dados['total_ativos']
        f.total_passivos = dados['total_passivos']
        f.detalhes = dados['detalhes']
        f.manual = False
        f.fechado_em = datetime.utcnow()
        db.session.commit()
    except Exception:
        db.session.rollback()
        return 'Não consegui gravar o fechamento. Nada foi alterado.', True
    return '\n'.join(['Mês fechado:', resumo] + avisos), False

def _mcp_atualizar_patrimonio(args):
    if not args.get('nome'):
        return 'Informe o nome do item do Patrimônio.', True
    itens = Patrimonio.query.order_by(Patrimonio.nome).all()
    p = _achar_por_nome(itens, args['nome'])
    if p is None:
        nomes = ', '.join(i.nome for i in itens) or '(nenhum)'
        return f'Item não encontrado. Itens que podem ser atualizados: {nomes}.', True
    if _norm(p.nome) in {_norm(c.nome) for c in Conta.query.all()}:
        return f'{p.nome} usa o saldo da conta automaticamente e não pode ser alterado por aqui.', True
    try:
        novo = round(_parse_valor(args.get('valor')), 2)
    except (ValueError, TypeError):
        return 'Valor inválido.', True
    if novo < 0 or novo > 100000000000:
        return 'O valor precisa ser zero ou maior (sempre positivo).', True
    antigo = p.valor
    try:
        p.valor = novo
        p.atualizado_em = datetime.utcnow()
        db.session.commit()
    except Exception:
        db.session.rollback()
        return 'Não consegui atualizar o item. Nada foi alterado.', True
    return (f'{p.nome} ({p.tipo}, {p.grupo}): de R$ {brl_num(antigo)} para R$ {brl_num(novo)} '
            f'(variação {_rs_sinal(novo - antigo)}). Use consultar_patrimonio para conferir.'), False

def _lista_meses_arg(txt):
    meses = []
    for parte in str(txt or '').replace(';', ',').split(','):
        parte = parte.strip()
        if not parte:
            continue
        alvo = _parse_mes(parte)
        if not alvo:
            return None
        if alvo not in meses:
            meses.append(alvo)
    return meses or None

def _itens_do_fechamento(f):
    try:
        return json.loads(f.detalhes or '[]')
    except (ValueError, TypeError):
        return []

def _linhas_conciliacao_patrimonio(f, ant, r, ano, mes):
    """Explica a variação do patrimônio entre dois fechamentos, linha por linha."""
    var = round(f.patrimonio_liquido - ant.patrimonio_liquido, 2)
    inicio, fim = date(ano, mes, 1), date(ano, mes, calendar.monthrange(ano, mes)[1])
    # 1) lançamentos que mexem no patrimônio mas não são resultado (aporte, saldo inicial, ajuste)
    fora = round(sum((l.valor if l.tipo == 'receita' else -l.valor) for l, nat in r['fora']
                     if nat in ('aporte', 'saldo_inicial', 'ajuste')), 2)
    # 2) compras parceladas: a dívida sobe pelo total na compra; o resultado só pesa a parcela do mês
    ids_parc = {p.lancamento_id for p in Parcelamento.query.all() if (p.parcelas or 0) > 1}
    comprado = round(sum(l.valor for l in Lancamento.query.filter(
        Lancamento.data >= inicio, Lancamento.data <= fim, Lancamento.tipo == 'despesa').all()
        if l.id in ids_parc), 2)
    parcelas_mes = round(sum(i['valor'] for i in r['itens'] if i['parcela']), 2)
    efeito_parc = round(parcelas_mes - comprado, 2)
    # 3) itens manuais do patrimônio (financiamento, imóvel...) que mudaram entre os dois fechamentos
    nomes_contas = {_norm(c.nome) for c in Conta.query.all()}
    antes = {_norm(i['nome']): i for i in _itens_do_fechamento(ant)}
    manual, partes_manual = 0.0, []
    for i in _itens_do_fechamento(f):
        k = _norm(i['nome'])
        if k in nomes_contas:
            continue
        a = antes.get(k)
        d = round(i['valor'] - (a['valor'] if a else 0), 2)
        if d:
            efeito = d if i['tipo'] == 'ativo' else -d
            manual += efeito
            partes_manual.append(f"  · {i['nome']}: {_rs(a['valor'] if a else 0)} → {_rs(i['valor'])} ({_rs_sinal(efeito)} no patrimônio)")
    manual = round(manual, 2)
    resto = round(var - r['resultado'] - fora - efeito_parc - manual, 2)
    linhas = [
        f"Variação do patrimônio (registrada): {_rs_sinal(var)}, explicada assim:",
        f"- Resultado do mês: {_rs_sinal(r['resultado'])}",
        f"- Aportes, saldo inicial e ajustes (fora do resultado): {_rs_sinal(fora)}",
        f"- Compras parceladas (parcelas do mês {_rs(parcelas_mes)} menos dívida lançada na compra {_rs(comprado)}): {_rs_sinal(efeito_parc)}",
        f"- Itens manuais do patrimônio (financiamento etc.): {_rs_sinal(manual)}",
    ] + partes_manual + [
        f"- Diferença ainda não explicada: {_rs_sinal(resto)}",
    ]
    return linhas

def _texto_conciliacao(ano, mes):
    """(linhas, dados) da prévia de um mês: registrado x recalculado."""
    r = _resultado_mes(ano, mes)
    f = Fechamento.query.filter_by(ano=ano, mes=mes).first()
    linhas = [f'=== {mes:02d}/{ano} ===']
    if f is not None and f.receitas is not None:
        linhas.append(f"Registrado no fechamento: receitas {_rs(f.receitas)} | despesas {_rs(f.despesas)} | resultado {_rs(f.receitas - f.despesas)}")
    elif f is not None:
        linhas.append('Fechamento informado manualmente (sem receitas/despesas): não será alterado.')
    else:
        linhas.append('Mês sem fechamento gravado.')
    linhas.append(f"Recalculado agora:       receitas {_rs(r['receitas'])} | despesas {_rs(r['despesas'])} | resultado {_rs(r['resultado'])}")
    por_nat = defaultdict(lambda: [0.0, 0.0, 0])
    for l, nat in r['fora']:
        por_nat[nat][0 if l.tipo == 'receita' else 1] += l.valor
        por_nat[nat][2] += 1
    if por_nat:
        linhas.append('Ficou fora do resultado:')
        for nat, (rec, desp, qtd) in sorted(por_nat.items()):
            partes = []
            if rec:
                partes.append(f'entradas {_rs(rec)}')
            if desp:
                partes.append(f'saídas {_rs(desp)}')
            linhas.append(f"- {NATUREZAS.get(nat, nat)}: {' | '.join(partes)} ({qtd} lançamento(s))")
    parc = [i for i in r['itens'] if i['parcela']]
    if parc:
        total_parc = round(sum(i['valor'] for i in parc), 2)
        linhas.append(f'Parcelas de compras parceladas contadas neste mês: {len(parc)} parcela(s), {_rs(total_parc)}.')
        for i in sorted(parc, key=lambda i: -i['valor'])[:8]:
            linhas.append(f"  · #{i['l'].id} {i['l'].descricao}: parcela {i['parcela'][0]}/{i['parcela'][1]} = {_rs(i['valor'])}")
    if f is not None:
        ant_a, ant_m = (ano - 1, 12) if mes == 1 else (ano, mes - 1)
        ant = Fechamento.query.filter_by(ano=ant_a, mes=ant_m).first()
        if ant is not None:
            linhas += _linhas_conciliacao_patrimonio(f, ant, r, ano, mes)
    return linhas, r, f

def _mcp_conciliar_mes(args):
    alvo = _parse_mes(str(args.get('mes') or ''))
    if not alvo:
        return 'Informe o mês no formato AAAA-MM (ex.: 2026-10).', True
    linhas, _r, _f = _texto_conciliacao(*alvo)
    linhas.append('Nada foi alterado.')
    return '\n'.join(linhas), False

def _mcp_reprocessar(args):
    meses = _lista_meses_arg(args.get('meses'))
    if not meses:
        return 'Informe os meses no formato AAAA-MM, separados por vírgula (ex.: 2026-10,2026-11).', True
    confirmou = str(args.get('confirmar')).strip().lower() in ('true', '1', 'sim')
    saida, a_gravar = [], []
    for ano, mes in meses:
        linhas, r, f = _texto_conciliacao(ano, mes)
        saida += linhas
        if f is None:
            saida.append('-> sem fechamento gravado: nada a reprocessar.')
        elif f.receitas is None:
            saida.append('-> fechamento manual: não é reprocessado.')
        elif round(f.receitas, 2) == r['receitas'] and round(f.despesas, 2) == r['despesas']:
            saida.append('-> já está correto: nada a mudar.')
        else:
            a_gravar.append((f, r))
    if not confirmou:
        saida.append('Nada foi gravado. Se o usuário aprovar a prévia, chame reprocessar_resultado de novo com os mesmos meses e confirmar=true.')
        saida.append('Só receitas e despesas mudam; ativos, passivos e patrimônio de cada mês ficam como estão. Os valores antigos vão para o histórico.')
        return '\n'.join(saida), False
    try:
        for f, r in a_gravar:
            db.session.add(FechamentoHistorico(
                ano=f.ano, mes=f.mes, receitas_antes=f.receitas, despesas_antes=f.despesas,
                receitas_depois=r['receitas'], despesas_depois=r['despesas'],
                motivo='Recálculo: sem transferências, aportes, saldo inicial e ajustes; parcela de cada mês'))
            f.receitas = r['receitas']
            f.despesas = r['despesas']
        db.session.commit()
    except Exception:
        db.session.rollback()
        return 'Não consegui gravar. Nada foi alterado.', True
    saida.append(f'Gravado: {len(a_gravar)} fechamento(s) recalculado(s). Valores antigos guardados no histórico.')
    return '\n'.join(saida), False

def _mcp_classificar(args):
    try:
        lid = int(args.get('id'))
    except (TypeError, ValueError):
        return 'Informe o número do lançamento (#id).', True
    nat = _norm(args.get('natureza'))
    if nat not in NATUREZAS:
        return 'Natureza inválida. Use: ' + ', '.join(NATUREZAS) + '.', True
    just = str(args.get('justificativa') or '').strip()[:300]
    if len(just) < 5:
        return 'Informe a justificativa (por que essa classificação).', True
    l = Lancamento.query.get(lid)
    if l is None:
        return f'Lançamento #{lid} não encontrado.', True
    try:
        reg = LancamentoNatureza.query.filter_by(lancamento_id=lid).first()
        if reg is None:
            reg = LancamentoNatureza(lancamento_id=lid)
            db.session.add(reg)
        reg.natureza = nat
        reg.justificativa = just
        reg.criado_em = datetime.utcnow()
        db.session.commit()
    except Exception:
        db.session.rollback()
        return 'Não consegui salvar. Nada foi alterado.', True
    return (f"#{lid} ({l.descricao}, R$ {brl_num(l.valor)}) marcado como {NATUREZAS[nat]}. O lançamento não foi alterado; "
            f"os fechamentos já gravados só mudam com reprocessar_resultado."), False

def _mcp_corrigir_item_fechamento(args):
    alvo = _parse_mes(str(args.get('mes') or ''))
    if not alvo:
        return 'Informe o mês no formato AAAA-MM (ex.: 2026-10).', True
    ano, mes = alvo
    f = Fechamento.query.filter_by(ano=ano, mes=mes).first()
    if f is None:
        return f'O mês {mes:02d}/{ano} não tem fechamento gravado.', True
    itens = _itens_do_fechamento(f)
    if not itens:
        return 'Este fechamento não guardou o detalhe dos itens, então não dá para corrigir um item.', True
    objs = [SimpleNamespace(nome=i['nome'], ref=i) for i in itens]
    achado = _achar_por_nome(objs, args.get('item'))
    if achado is None:
        return 'Item não encontrado neste fechamento. Itens: ' + ', '.join(i['nome'] for i in itens) + '.', True
    item = achado.ref
    try:
        novo = round(_parse_valor(args.get('valor')), 2)
    except (ValueError, TypeError):
        return 'Valor inválido.', True
    if novo < 0 or novo > 100000000000:
        return 'O valor precisa ser zero ou maior (sempre positivo).', True
    antigo = round(item['valor'], 2)
    delta = round(novo - antigo, 2)
    efeito_pl = delta if item['tipo'] == 'ativo' else -delta
    pl_antes = round(f.patrimonio_liquido, 2)
    pl_depois = round(pl_antes + efeito_pl, 2)
    resumo = (f"{item['nome']} ({item['tipo']}) em {mes:02d}/{ano}: {_rs(antigo)} → {_rs(novo)} | "
              f"patrimônio líquido {_rs(pl_antes)} → {_rs(pl_depois)} ({_rs_sinal(efeito_pl)})")
    if delta == 0:
        return 'Já está com esse valor: nada a mudar. ' + resumo, False
    confirmou = str(args.get('confirmar')).strip().lower() in ('true', '1', 'sim')
    if not confirmou:
        return ('Nada foi gravado ainda. Prévia:\n' + resumo +
                '\nSó este item e os totais do mês mudam; receitas, despesas e outros meses ficam como estão. '
                'Se o usuário confirmar, chame de novo com os mesmos dados e confirmar=true.'), False
    try:
        db.session.add(FechamentoAjusteHistorico(
            ano=ano, mes=mes, item=item['nome'], valor_antes=antigo, valor_depois=novo,
            pl_antes=pl_antes, pl_depois=pl_depois,
            motivo=(str(args.get('motivo') or 'Correção do saldo da época').strip()[:300])))
        item['valor'] = novo
        if item['tipo'] == 'ativo':
            f.total_ativos = round((f.total_ativos or 0) + delta, 2)
        else:
            f.total_passivos = round((f.total_passivos or 0) + delta, 2)
        f.detalhes = json.dumps(itens)
        db.session.commit()
    except Exception:
        db.session.rollback()
        return 'Não consegui gravar. Nada foi alterado.', True
    return 'Corrigido e guardado no histórico:\n' + resumo, False

MCP_FUNCOES = {
    'listar_categorias_e_contas': _mcp_listar_base,
    'lancar': _mcp_lancar,
    'ultimos_lancamentos': _mcp_ultimos,
    'resumo_mes': _mcp_resumo_mes,
    'consultar_patrimonio': _mcp_patrimonio,
    'consultar_contas': _mcp_contas,
    'consultar_metas': _mcp_metas,
    'consultar_fechamentos': _mcp_fechamentos,
    'resumo_ano': _mcp_resumo_ano,
    'buscar_lancamentos': _mcp_buscar,
    'excluir_lancamento': _mcp_excluir,
    'transferir': _mcp_transferir,
    'fechar_mes': _mcp_fechar_mes,
    'atualizar_patrimonio': _mcp_atualizar_patrimonio,
    'conciliar_mes': _mcp_conciliar_mes,
    'reprocessar_resultado': _mcp_reprocessar,
    'classificar_lancamento': _mcp_classificar,
    'corrigir_item_fechamento': _mcp_corrigir_item_fechamento,
}

def _mcp_executar(msg):
    """Trata uma mensagem JSON-RPC. Retorna None quando não há resposta (notificações)."""
    if not isinstance(msg, dict) or 'method' not in msg or msg.get('id') is None:
        return None
    id_ = msg['id']
    metodo = msg['method']
    params = msg.get('params') or {}

    def ok(resultado):
        return {'jsonrpc': '2.0', 'id': id_, 'result': resultado}

    def erro(codigo, texto):
        return {'jsonrpc': '2.0', 'id': id_, 'error': {'code': codigo, 'message': texto}}

    if metodo == 'initialize':
        pedida = params.get('protocolVersion')
        versao = pedida if pedida in MCP_VERSOES else MCP_VERSOES[0]
        return ok({
            'protocolVersion': versao,
            'capabilities': {'tools': {}},
            'serverInfo': {'name': 'financas', 'version': '1.0'},
        })
    if metodo == 'ping':
        return ok({})
    if metodo == 'tools/list':
        return ok({'tools': MCP_TOOLS})
    if metodo == 'tools/call':
        funcao = MCP_FUNCOES.get(params.get('name'))
        if funcao is None:
            return erro(-32602, 'Ferramenta desconhecida.')
        try:
            texto, com_erro = funcao(params.get('arguments') or {})
        except Exception:
            db.session.rollback()
            texto, com_erro = 'Erro ao executar a ferramenta.', True
        return ok({'content': [{'type': 'text', 'text': texto}], 'isError': com_erro})
    return erro(-32601, 'Método não suportado.')

@app.route('/mcp/<token>', methods=['POST', 'GET', 'DELETE'])
def mcp(token):
    esperado = os.environ.get('MCP_TOKEN', '')
    if len(esperado) < 24 or not hmac.compare_digest(token.encode('utf-8'), esperado.encode('utf-8')):
        return 'Not Found', 404
    if request.method != 'POST':
        return '', 405
    try:
        corpo = json.loads(request.get_data(as_text=True))
    except ValueError:
        return jsonify({'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': 'JSON inválido.'}}), 400
    if isinstance(corpo, list):
        respostas = [r for r in (_mcp_executar(m) for m in corpo) if r is not None]
        if not respostas:
            return '', 202
        return jsonify(respostas)
    resposta = _mcp_executar(corpo)
    if resposta is None:
        return '', 202
    return jsonify(resposta)

# ─── BACKUP EM EXCEL ──────────────────────────────────────────────────────────
# Baixar: gera uma planilha com tudo. Restaurar: lê a planilha e SÓ ACRESCENTA o que não existe
# no banco (nunca apaga nem altera o que já está lá).

BACKUP_COLS_LANC = ['ID', 'Data', 'Descrição', 'Valor', 'Tipo', 'Categoria', 'Tipo da categoria',
                    'Conta', 'Observação', 'Parcelas', '1ª parcela (AAAA-MM)']

def _dt_txt(v):
    return v.strftime('%Y-%m-%d %H:%M') if v else ''

def _gerar_backup_xlsx():
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    wb.remove(wb.active)

    def folha(nome, cab, linhas, larguras, fmts=None):
        ws = wb.create_sheet(nome)
        ws.append(cab)
        for c in ws[1]:
            c.font = Font(bold=True, color='FFFFFF')
            c.fill = PatternFill('solid', fgColor='1E3340')
        for lin in linhas:
            ws.append(lin)
        for row in ws.iter_rows(min_row=2):
            for c in row:
                if isinstance(c.value, str) and c.data_type == 'f':
                    c.data_type = 's'          # texto que começa com "=" não vira fórmula
        for col, fmt in (fmts or {}).items():
            for row in ws.iter_rows(min_row=2, min_col=col, max_col=col):
                row[0].number_format = fmt
        for i, w in enumerate(larguras, 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        ws.freeze_panes = 'A2'
        return ws

    lancs = Lancamento.query.order_by(Lancamento.data, Lancamento.id).all()
    parc = {p.lancamento_id: p.parcelas for p in Parcelamento.query.all()}
    inic = {i.lancamento_id: f'{i.ano}-{i.mes:02d}' for i in ParcelamentoInicio.query.all()}

    def linha_lanc(l):
        return [l.id, l.data, l.descricao, round(l.valor, 2), l.tipo,
                l.categoria.nome if l.categoria else '', l.categoria.tipo if l.categoria else '',
                l.conta.nome if l.conta else '', l.observacao or '',
                parc.get(l.id, ''), inic.get(l.id, '')]

    larg = [8, 12, 46, 14, 10, 24, 16, 26, 40, 10, 20]
    fm = {2: 'dd/mm/yyyy', 4: '#,##0.00'}

    ws0 = wb.create_sheet('LEIA-ME')
    ws0.append(['Backup do app de Finanças'])
    ws0['A1'].font = Font(bold=True, size=14)
    ws0.append([f'Gerado em {_hoje_brasil().strftime("%d/%m/%Y")}'])
    ws0.append([''])
    ws0.append(['Para restaurar: no app, menu Backup > Restaurar. Só entra o que estiver faltando no banco.'])
    ws0.append(['A restauração lê as abas: Lançamentos, Contas, Categorias, Metas, Patrimônio e Fechamentos.'])
    ws0.append(['As abas por mês (ex.: 2026-10) e o Resumo mensal são só para consulta e são ignoradas ao restaurar.'])
    ws0.append(['Não troque os nomes das abas nem os títulos das colunas.'])
    ws0.column_dimensions['A'].width = 110

    # Resumo mensal (mesmas regras do app: sem transferências, aportes, saldo inicial e ajustes)
    resumo = defaultdict(lambda: [0.0, 0.0])
    if lancs:
        _itens, _ = _itens_resultado(min(l.data for l in lancs), max(l.data for l in lancs))
        for i in _itens:
            resumo[i['periodo']][0 if i['tipo'] == 'receita' else 1] += i['valor']
    folha('Resumo mensal', ['Mês', 'Receitas', 'Despesas', 'Resultado'],
          [[f'{a}-{m:02d}', round(r, 2), round(d, 2), round(r - d, 2)] for (a, m), (r, d) in sorted(resumo.items())],
          [12, 16, 16, 16], {2: '#,##0.00', 3: '#,##0.00', 4: '#,##0.00'})

    folha('Lançamentos', BACKUP_COLS_LANC, [linha_lanc(l) for l in lancs], larg, fm)

    por_mes = defaultdict(list)
    for l in lancs:
        por_mes[f'{l.data.year}-{l.data.month:02d}'].append(l)
    for chave in sorted(por_mes):
        folha(chave, BACKUP_COLS_LANC, [linha_lanc(l) for l in por_mes[chave]], larg, fm)

    folha('Contas', ['Nome', 'Tipo', 'Ícone', 'Cor'],
          [[c.nome, c.tipo, c.icone or '', c.cor or ''] for c in Conta.query.order_by(Conta.id).all()],
          [30, 12, 8, 12])
    folha('Categorias', ['Nome', 'Tipo', 'Ícone', 'Cor'],
          [[c.nome, c.tipo, c.icone or '', c.cor or ''] for c in Categoria.query.order_by(Categoria.tipo, Categoria.nome).all()],
          [30, 12, 8, 12])
    folha('Metas', ['Nome', 'Valor alvo', 'Valor atual', 'Prazo', 'Ícone', 'Ativa'],
          [[m.nome, round(m.valor_alvo, 2), round(m.valor_atual or 0, 2), m.prazo or '', m.icone or '',
            'Sim' if m.ativa else 'Não'] for m in Meta.query.order_by(Meta.id).all()],
          [36, 16, 16, 12, 8, 8], {2: '#,##0.00', 3: '#,##0.00', 4: 'dd/mm/yyyy'})
    folha('Patrimônio', ['Nome', 'Tipo', 'Grupo', 'Valor', 'Atualizado em'],
          [[p.nome, p.tipo, p.grupo, round(p.valor or 0, 2), _dt_txt(p.atualizado_em)]
           for p in Patrimonio.query.order_by(Patrimonio.id).all()],
          [36, 10, 24, 16, 18], {4: '#,##0.00'})
    folha('Fechamentos', ['Ano', 'Mês', 'Receitas', 'Despesas', 'Saldo contas', 'Total ativos',
                          'Total passivos', 'Manual', 'Detalhes', 'Fechado em'],
          [[f.ano, f.mes, f.receitas if f.receitas is not None else '', f.despesas if f.despesas is not None else '',
            f.saldo_contas if f.saldo_contas is not None else '', f.total_ativos, f.total_passivos,
            'Sim' if f.manual else 'Não', f.detalhes or '', _dt_txt(f.fechado_em)]
           for f in Fechamento.query.order_by(Fechamento.ano, Fechamento.mes).all()],
          [8, 8, 14, 14, 14, 14, 14, 8, 40, 18])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()

def _ler_folha(wb, nome):
    if nome not in wb.sheetnames:
        return None
    linhas = list(wb[nome].iter_rows(values_only=True))
    if not linhas:
        return []
    cab = [str(c or '').strip() for c in linhas[0]]
    saida = []
    for r in linhas[1:]:
        if r is None or all(c in (None, '') for c in r):
            continue
        saida.append({cab[i]: r[i] for i in range(min(len(cab), len(r))) if cab[i]})
    return saida

def _data_celula(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v or '').strip()
    for fmt in ('%d/%m/%Y', '%Y-%m-%d', '%Y-%m-%d %H:%M', '%Y-%m-%d %H:%M:%S'):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    raise ValueError('data inválida')

def _datahora_celula(v):
    if isinstance(v, datetime):
        return v
    try:
        return datetime.strptime(str(v or '').strip(), '%Y-%m-%d %H:%M')
    except ValueError:
        return None

def _num_ou_none(v):
    if v in (None, ''):
        return None
    return _parse_valor(v)

def _sim(v):
    return v is True or _norm(v) in ('sim', 'true', '1', 'verdadeiro')

def _restaurar_backup(arquivo):
    """Lê a planilha de backup e acrescenta ao banco SÓ o que ainda não existe. Devolve (resumo, avisos)."""
    from openpyxl import load_workbook
    from collections import Counter
    wb = load_workbook(arquivo, data_only=True, read_only=True)
    if _ler_folha(wb, 'Lançamentos') is None:
        raise ValueError('Esta planilha não parece um backup do app (não achei a aba "Lançamentos").')

    resumo = {}
    avisos = []

    def conta_res(nome, novos, ja, ign=0):
        resumo[nome] = {'novos': novos, 'ja': ja, 'ign': ign}

    # Categorias
    cats = {(_norm(c.nome), c.tipo): c for c in Categoria.query.all()}
    novos = ja = ign = 0
    for r in _ler_folha(wb, 'Categorias') or []:
        nome, tipo = str(r.get('Nome') or '').strip()[:100], _norm(r.get('Tipo'))
        if not nome or tipo not in ('receita', 'despesa'):
            ign += 1
            continue
        if (_norm(nome), tipo) in cats:
            ja += 1
            continue
        c = Categoria(nome=nome, tipo=tipo, icone=str(r.get('Ícone') or '💰')[:10], cor=str(r.get('Cor') or '#6366f1')[:20])
        db.session.add(c)
        cats[(_norm(nome), tipo)] = c
        novos += 1
    conta_res('Categorias', novos, ja, ign)

    # Contas
    contas = {_norm(c.nome): c for c in Conta.query.all()}
    novos = ja = ign = 0
    for r in _ler_folha(wb, 'Contas') or []:
        nome, tipo = str(r.get('Nome') or '').strip()[:100], _norm(r.get('Tipo'))
        if not nome or tipo not in ('corrente', 'poupanca', 'cartao'):
            ign += 1
            continue
        if _norm(nome) in contas:
            ja += 1
            continue
        c = Conta(nome=nome, tipo=tipo, icone=str(r.get('Ícone') or '🏦')[:10], cor=str(r.get('Cor') or '#4f8ef7')[:20])
        db.session.add(c)
        contas[_norm(nome)] = c
        novos += 1
    conta_res('Contas', novos, ja, ign)
    db.session.flush()

    # Lançamentos (compara data + descrição + valor + tipo + conta; repetidos legítimos são respeitados)
    existentes = Counter()
    for l in Lancamento.query.all():
        existentes[(l.data, _norm(l.descricao), round(l.valor, 2), l.tipo, _norm(l.conta.nome if l.conta else ''))] += 1
    novos = ja = ign = 0
    for r in _ler_folha(wb, 'Lançamentos'):
        try:
            data_l = _data_celula(r.get('Data'))
            desc = str(r.get('Descrição') or '').strip()[:200]
            valor = round(_parse_valor(r.get('Valor')), 2)
            tipo = _norm(r.get('Tipo'))
            if not desc or valor <= 0 or tipo not in ('receita', 'despesa'):
                raise ValueError('linha inválida')
            nome_conta = str(r.get('Conta') or '').strip()
            nome_cat = str(r.get('Categoria') or '').strip()
            parcelas = int(_parse_valor(r['Parcelas'])) if r.get('Parcelas') not in (None, '') else 1
            inicio = _parse_mes(str(r.get('1ª parcela (AAAA-MM)') or ''))
        except (ValueError, TypeError, KeyError):
            ign += 1
            continue
        chave = (data_l, _norm(desc), valor, tipo, _norm(nome_conta))
        if existentes[chave] > 0:
            existentes[chave] -= 1
            ja += 1
            continue
        conta = None
        if nome_conta:
            conta = contas.get(_norm(nome_conta))
            if conta is None:
                conta = Conta(nome=nome_conta[:100], tipo='corrente')
                db.session.add(conta)
                contas[_norm(nome_conta)] = conta
        cat = None
        if nome_cat:
            tipo_cat = _norm(r.get('Tipo da categoria')) or tipo
            cat = cats.get((_norm(nome_cat), tipo_cat))
            if cat is None:
                cat = Categoria(nome=nome_cat[:100], tipo=tipo_cat if tipo_cat in ('receita', 'despesa') else tipo)
                db.session.add(cat)
                cats[(_norm(nome_cat), cat.tipo)] = cat
        l = Lancamento(descricao=desc, valor=valor, tipo=tipo, data=data_l,
                       categoria=cat, conta=conta, observacao=str(r.get('Observação') or '')[:500])
        db.session.add(l)
        if parcelas > 1:
            db.session.flush()
            db.session.add(Parcelamento(lancamento_id=l.id, parcelas=parcelas))
            if inicio and inicio != (data_l.year, data_l.month):
                db.session.add(ParcelamentoInicio(lancamento_id=l.id, ano=inicio[0], mes=inicio[1]))
        novos += 1
    conta_res('Lançamentos', novos, ja, ign)
    db.session.flush()

    # Metas
    existentes = {(_norm(m.nome), round(m.valor_alvo, 2)) for m in Meta.query.all()}
    novos = ja = ign = 0
    for r in _ler_folha(wb, 'Metas') or []:
        try:
            nome = str(r.get('Nome') or '').strip()[:200]
            alvo = round(_parse_valor(r.get('Valor alvo')), 2)
            atual = _num_ou_none(r.get('Valor atual')) or 0
            prazo = _data_celula(r['Prazo']) if r.get('Prazo') not in (None, '') else None
            if not nome:
                raise ValueError
        except (ValueError, TypeError, KeyError):
            ign += 1
            continue
        if (_norm(nome), alvo) in existentes:
            ja += 1
            continue
        db.session.add(Meta(nome=nome, valor_alvo=alvo, valor_atual=atual, prazo=prazo,
                            icone=str(r.get('Ícone') or '🎯')[:10], ativa=_sim(r.get('Ativa'))))
        existentes.add((_norm(nome), alvo))
        novos += 1
    conta_res('Metas', novos, ja, ign)

    # Patrimônio (itens digitados à mão)
    existentes = {(_norm(p.nome), p.tipo, p.grupo) for p in Patrimonio.query.all()}
    novos = ja = ign = 0
    for r in _ler_folha(wb, 'Patrimônio') or []:
        try:
            nome = str(r.get('Nome') or '').strip()[:200]
            tipo = _norm(r.get('Tipo'))
            grupo = str(r.get('Grupo') or '').strip()[:50]
            valor = _parse_valor(r.get('Valor'))
            if not nome or tipo not in ('ativo', 'passivo') or not grupo:
                raise ValueError
        except (ValueError, TypeError):
            ign += 1
            continue
        if (_norm(nome), tipo, grupo) in existentes:
            ja += 1
            continue
        db.session.add(Patrimonio(nome=nome, tipo=tipo, grupo=grupo, valor=valor,
                                  atualizado_em=_datahora_celula(r.get('Atualizado em')) or datetime.utcnow()))
        existentes.add((_norm(nome), tipo, grupo))
        novos += 1
    conta_res('Patrimônio', novos, ja, ign)

    # Fechamentos
    existentes = {(f.ano, f.mes) for f in Fechamento.query.all()}
    novos = ja = ign = 0
    for r in _ler_folha(wb, 'Fechamentos') or []:
        try:
            ano, mes = int(_parse_valor(r.get('Ano'))), int(_parse_valor(r.get('Mês')))
            ativos = _parse_valor(r.get('Total ativos'))
            passivos = _parse_valor(r.get('Total passivos'))
            if not (2000 <= ano <= 2100 and 1 <= mes <= 12):
                raise ValueError
        except (ValueError, TypeError):
            ign += 1
            continue
        if (ano, mes) in existentes:
            ja += 1
            continue
        db.session.add(Fechamento(
            ano=ano, mes=mes, receitas=_num_ou_none(r.get('Receitas')), despesas=_num_ou_none(r.get('Despesas')),
            saldo_contas=_num_ou_none(r.get('Saldo contas')), total_ativos=ativos, total_passivos=passivos,
            manual=_sim(r.get('Manual')), detalhes=str(r.get('Detalhes') or '') or None,
            fechado_em=_datahora_celula(r.get('Fechado em')) or datetime.utcnow()))
        existentes.add((ano, mes))
        novos += 1
    conta_res('Fechamentos', novos, ja, ign)

    wb.close()
    return resumo, avisos

def _contagens_backup():
    return [('Lançamentos', Lancamento.query.count()), ('Contas', Conta.query.count()),
            ('Categorias', Categoria.query.count()), ('Metas', Meta.query.count()),
            ('Itens do patrimônio', Patrimonio.query.count()), ('Fechamentos', Fechamento.query.count())]

@app.route('/backup')
def backup():
    return render_template('backup.html', resultado=None, erro=None, contagens=_contagens_backup())

@app.route('/backup/baixar')
def backup_baixar():
    try:
        dados = _gerar_backup_xlsx()
    except ImportError:
        return render_template('backup.html', resultado=None, contagens=_contagens_backup(),
                               erro='A biblioteca de Excel ainda não foi instalada. Suba também o requirements.txt e aguarde o deploy.')
    nome = f'backup-financas-{_hoje_brasil().strftime("%Y-%m-%d")}.xlsx'
    return Response(dados, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                    headers={'Content-Disposition': f'attachment; filename="{nome}"'})

@app.route('/backup/restaurar', methods=['POST'])
def backup_restaurar():
    import io
    arq = request.files.get('arquivo')
    resultado, erro = None, None
    if not arq or not arq.filename:
        erro = 'Escolha o arquivo de backup (.xlsx).'
    elif not arq.filename.lower().endswith('.xlsx'):
        erro = 'O arquivo precisa ser uma planilha .xlsx (o backup baixado aqui).'
    else:
        conteudo = arq.read(15 * 1024 * 1024 + 1)
        if len(conteudo) > 15 * 1024 * 1024:
            erro = 'Arquivo grande demais.'
        else:
            try:
                resultado, _ = _restaurar_backup(io.BytesIO(conteudo))
                db.session.commit()
            except ImportError:
                db.session.rollback()
                erro = 'A biblioteca de Excel ainda não foi instalada. Suba também o requirements.txt e aguarde o deploy.'
            except ValueError as e:
                db.session.rollback()
                erro = str(e)
            except Exception:
                db.session.rollback()
                erro = 'Não consegui ler esta planilha. Nada foi alterado no banco.'
    return render_template('backup.html', resultado=resultado, erro=erro, contagens=_contagens_backup())

def seed_cartao():
    """Cria os cartões PF e PJ uma única vez (só se ainda não existir nenhum cartão)."""
    if Conta.query.filter_by(tipo='cartao').count() == 0:
        for nome, icone in (('Cartão de Crédito PF', '👤'), ('Cartão de Crédito PJ', '🏢')):
            if not _nome_conta_repetido(nome):
                db.session.add(Conta(nome=nome, tipo='cartao', icone=icone, cor='#f0466e'))
        db.session.commit()

with app.app_context():
    db.create_all()
    seed_categorias()
    seed_contas()
    seed_cartao()

if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=5000)
