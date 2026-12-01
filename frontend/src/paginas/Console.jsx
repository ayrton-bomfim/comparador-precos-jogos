import { useEffect, useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import Cabecalho from '../componentes/Cabecalho'
import CardConsole from '../componentes/CardConsole'
import { useTema } from '../contextos/TemaContext'
import { listarJogosConsole } from '../servicos/console'
import './Catalogo.css'
import './Console.css'

const PLATAFORMAS = [
  ['todas', 'PS4 e PS5'],
  ['ps5', 'PS5'],
  ['ps4', 'PS4'],
]

const PRECOS = [
  ['qualquer', 'Qualquer preço'],
  ['promocao', 'Em promoção'],
  ['ps-plus', 'Com PS Plus'],
  ['gratis', 'Grátis'],
  ['ate-50', 'Até R$ 50'],
  ['ate-100', 'Até R$ 100'],
]

const ORDENACOES = [
  ['relevancia', 'Relevância'],
  ['recentes', 'Lançamentos'],
  ['desconto', 'Maior desconto'],
  ['menor-preco', 'Menor preço'],
  ['maior-preco', 'Maior preço'],
  ['nome', 'Nome (A–Z)'],
]

const POR_PAGINA = 24

function escolherValido(valor, lista, padrao) {
  return lista.some(([chave]) => chave === valor) ? valor : padrao
}

function rotuloDe(lista, valor) {
  return lista.find(([chave]) => chave === valor)?.[1] || valor
}

function paginasAoRedor(atual, total) {
  const inicio = Math.max(1, Math.min(atual - 2, total - 4))
  const fim = Math.min(total, inicio + 4)
  return Array.from({ length: fim - inicio + 1 }, (_, indice) => inicio + indice)
}

function FormBusca({ busca, onPesquisar }) {
  const [texto, setTexto] = useState(busca)

  return (
    <form
      className="catalogo-busca"
      role="search"
      onSubmit={(evento) => {
        evento.preventDefault()
        onPesquisar(texto.trim())
      }}
    >
      <svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="7" /><path d="m20 20-3.5-3.5" /></svg>
      <input
        type="search"
        value={texto}
        onChange={(evento) => setTexto(evento.target.value)}
        placeholder="Busque por jogo ou publicadora..."
        aria-label="Pesquisar jogo de console"
      />
    </form>
  )
}

function Console() {
  const { tema, setTema } = useTema()
  const [searchParams, setSearchParams] = useSearchParams()

  const plataforma = escolherValido(searchParams.get('plataforma'), PLATAFORMAS, 'todas')
  const preco = escolherValido(searchParams.get('preco'), PRECOS, 'qualquer')
  const ordenacao = escolherValido(searchParams.get('ordenacao'), ORDENACOES, 'relevancia')
  const busca = searchParams.get('busca') || ''
  const pagina = Math.max(1, Number(searchParams.get('pagina')) || 1)

  const parametros = useMemo(() => ({
    pagina,
    por_pagina: POR_PAGINA,
    plataforma: plataforma === 'todas' ? null : plataforma,
    preco,
    ordenacao,
    busca,
  }), [pagina, plataforma, preco, ordenacao, busca])
  const chave = JSON.stringify(parametros)

  // Guarda a chave da consulta junto da resposta: enquanto a resposta não for
  // a da consulta atual, a página está carregando (e mostra a anterior esmaecida).
  const [resultado, setResultado] = useState({ chave: null, dados: null, erro: null })
  const carregando = resultado.chave !== chave
  const dados = resultado.dados
  const erro = carregando ? null : resultado.erro

  useEffect(() => {
    const controle = new AbortController()
    listarJogosConsole(parametros, controle.signal)
      .then((resposta) => setResultado({ chave, dados: resposta, erro: null }))
      .catch((falha) => {
        if (!controle.signal.aborted) setResultado((anterior) => ({ ...anterior, chave, erro: falha.message }))
      })
    return () => controle.abort()
  }, [parametros, chave])

  function alterarFiltros(mudancas, manterPagina = false) {
    const proximos = new URLSearchParams(searchParams)
    Object.entries(mudancas).forEach(([chave, valor]) => {
      if (valor === null || valor === undefined || valor === '') proximos.delete(chave)
      else proximos.set(chave, String(valor))
    })
    if (!manterPagina) proximos.delete('pagina')
    setSearchParams(proximos)
  }

  function irParaPagina(numero) {
    alterarFiltros({ pagina: numero === 1 ? null : numero }, true)
    window.scrollTo({ top: 0, behavior: 'smooth' })
  }


  const filtrosAtivos = useMemo(() => [
    busca && { chave: 'busca', rotulo: `“${busca}”` },
    preco !== 'qualquer' && { chave: 'preco', rotulo: rotuloDe(PRECOS, preco) },
  ].filter(Boolean), [busca, preco])

  const jogos = dados?.jogos || []
  const total = dados?.total || 0
  const totalPaginas = dados?.total_paginas || 1
  const totais = dados?.totais_plataforma || {}

  return (
    <div className={`app tema-${tema}`}>
      <Cabecalho tema={tema} setTema={setTema} />

      <main className="pagina-jogos pagina-console">
        <section className="cabecalho-jogos">
          <div>
            <span className="eyebrow">CONSOLE</span>
            <h1>Jogos de PlayStation</h1>
            <p>
              Preços da PlayStation Store brasileira para PS4 e PS5. Esta área é separada do
              catálogo de PC: no console os preços e as promoções seguem outras regras.
            </p>
          </div>
        </section>

        <section className="catalogo-controles" aria-label="Filtros dos jogos de console">
          <div className="catalogo-abas" role="tablist" aria-label="Plataforma">
            {PLATAFORMAS.map(([valor, rotulo]) => (
              <button
                key={valor}
                type="button"
                role="tab"
                aria-selected={plataforma === valor}
                className={`catalogo-aba${plataforma === valor ? ' ativa' : ''}`}
                onClick={() => alterarFiltros({ plataforma: valor === 'todas' ? null : valor })}
              >
                {rotulo}
                {valor !== 'todas' && totais[valor] !== undefined && (
                  <span className="catalogo-aba-total">{totais[valor].toLocaleString('pt-BR')}</span>
                )}
              </button>
            ))}
          </div>

          <FormBusca key={busca} busca={busca} onPesquisar={(texto) => alterarFiltros({ busca: texto || null })} />

          <div className="catalogo-filtros">
            <label className="catalogo-filtro">
              <span>Preço</span>
              <select value={preco} onChange={(evento) => alterarFiltros({ preco: evento.target.value === 'qualquer' ? null : evento.target.value })}>
                {PRECOS.map(([valor, rotulo]) => <option key={valor} value={valor}>{rotulo}</option>)}
              </select>
            </label>
            <label className="catalogo-filtro catalogo-filtro--ordem">
              <span>Ordenar por</span>
              <select value={ordenacao} onChange={(evento) => alterarFiltros({ ordenacao: evento.target.value === 'relevancia' ? null : evento.target.value })}>
                {ORDENACOES.map(([valor, rotulo]) => <option key={valor} value={valor}>{rotulo}</option>)}
              </select>
            </label>
          </div>
        </section>

        <section className="resultado-jogos">
          <div className="resultado-cabecalho catalogo-resumo" aria-live="polite">
            <span className="catalogo-resumo-total">
              {carregando && !dados
                ? 'Carregando jogos...'
                : `${total.toLocaleString('pt-BR')} ${total === 1 ? 'jogo' : 'jogos'}`}
            </span>
            {filtrosAtivos.map((item) => (
              <button
                key={item.chave}
                type="button"
                className="catalogo-etiqueta"
                onClick={() => alterarFiltros({ [item.chave]: null })}
                aria-label={`Remover filtro ${item.rotulo}`}
              >
                {item.rotulo}
                <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18" /></svg>
              </button>
            ))}
          </div>

          {erro ? (
            <div className="sem-resultados">
              <strong>Não foi possível carregar os jogos</strong>
              <span>{erro}</span>
            </div>
          ) : jogos.length > 0 ? (
            <div className={`grade-jogos pagina-grade-jogos${carregando ? ' console-carregando' : ''}`}>
              {jogos.map((jogo) => <CardConsole key={jogo.id} jogo={jogo} />)}
            </div>
          ) : !carregando ? (
            <div className="sem-resultados">
              <strong>Nenhum jogo encontrado</strong>
              <span>Tente alterar a busca ou remover algum filtro.</span>
            </div>
          ) : null}

          {totalPaginas > 1 && (
            <div className="paginacao-jogos" aria-label="Paginação dos jogos de console">
              <button type="button" className="paginacao-extremo" onClick={() => irParaPagina(1)} disabled={pagina === 1} aria-label="Ir para a primeira página">«</button>
              <button type="button" className="paginacao-adjacente" onClick={() => irParaPagina(pagina - 1)} disabled={pagina === 1} aria-label="Ir para a página anterior">‹</button>
              {paginasAoRedor(pagina, totalPaginas).map((numero) => (
                <button
                  key={numero}
                  type="button"
                  className={pagina === numero ? 'pagina-ativa' : ''}
                  onClick={() => irParaPagina(numero)}
                  aria-current={pagina === numero ? 'page' : undefined}
                  aria-label={`Ir para a página ${numero}`}
                >
                  {numero}
                </button>
              ))}
              <button type="button" className="paginacao-adjacente" onClick={() => irParaPagina(pagina + 1)} disabled={pagina === totalPaginas} aria-label="Ir para a próxima página">›</button>
              <button type="button" className="paginacao-extremo" onClick={() => irParaPagina(totalPaginas)} disabled={pagina === totalPaginas} aria-label="Ir para a última página">»</button>
            </div>
          )}
        </section>
      </main>
    </div>
  )
}

export default Console
