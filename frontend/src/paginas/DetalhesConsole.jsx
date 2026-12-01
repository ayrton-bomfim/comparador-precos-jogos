import { useEffect, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import Cabecalho from '../componentes/Cabecalho'
import GraficoPrecoConsole from '../componentes/GraficoPrecoConsole'
import SelosPlataforma from '../componentes/SelosPlataforma'
import { useTema } from '../contextos/TemaContext'
import {
  buscarHistoricoConsole,
  buscarJogoConsole,
  formatarPrecoConsole,
  imagemConsole,
} from '../servicos/console'
import './Console.css'

function formatarData(iso, comHora = false) {
  if (!iso) return null
  const data = new Date(iso.length === 10 ? `${iso}T12:00:00` : iso)
  return data.toLocaleDateString('pt-BR', comHora
    ? { day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit' }
    : { day: '2-digit', month: '2-digit', year: 'numeric' })
}

const TIPOS_EDICAO = {
  FULL_GAME: 'Jogo completo',
  PREMIUM_EDITION: 'Edição especial',
  GAME_BUNDLE: 'Pacote',
}

function DetalhesConsole() {
  const { id } = useParams()
  const { tema, setTema } = useTema()
  // Cada resposta guarda de qual jogo/edição é: ao trocar de jogo, a anterior é ignorada.
  const [carga, setCarga] = useState({ id: null, jogo: null, erro: null })
  const [escolha, setEscolha] = useState({ id: null, edicao: null })
  const [cargaHistorico, setCargaHistorico] = useState({ chave: null, dados: null })
  const [descricaoAberta, setDescricaoAberta] = useState(false)

  const jogo = carga.id === id ? carga.jogo : null
  const erro = carga.id === id ? carga.erro : null
  const edicaoPadrao = jogo ? (jogo.edicoes.find((e) => e.principal)?.id || jogo.edicoes[0]?.id || null) : null
  const edicaoSelecionada = escolha.id === id ? escolha.edicao : edicaoPadrao
  const setEdicaoSelecionada = (edicao) => setEscolha({ id, edicao })
  const chaveHistorico = `${id}:${edicaoSelecionada}`
  const historico = cargaHistorico.chave === chaveHistorico ? cargaHistorico.dados : null

  useEffect(() => {
    let ativo = true
    buscarJogoConsole(id)
      .then((dados) => ativo && setCarga({ id, jogo: dados, erro: null }))
      .catch((falha) => ativo && setCarga({ id, jogo: null, erro: falha.message }))
    return () => { ativo = false }
  }, [id])

  useEffect(() => {
    if (!edicaoSelecionada) return undefined
    let ativo = true
    const chave = `${id}:${edicaoSelecionada}`
    buscarHistoricoConsole(id, edicaoSelecionada)
      .then((dados) => ativo && setCargaHistorico({ chave, dados }))
      .catch(() => ativo && setCargaHistorico({ chave, dados: { registros: [] } }))
    return () => { ativo = false }
  }, [id, edicaoSelecionada])

  const registros = historico?.registros || []
  const menorRegistrado = registros.length ? Math.min(...registros.map((r) => r.preco_atual)) : null

  if (erro) {
    return (
      <div className={`app tema-${tema}`}>
        <Cabecalho tema={tema} setTema={setTema} />
        <main className="pagina-console-detalhe">
          <div className="sem-resultados">
            <strong>{erro}</strong>
            <Link to="/console">Voltar para os jogos de console</Link>
          </div>
        </main>
      </div>
    )
  }

  if (!jogo) {
    return (
      <div className={`app tema-${tema}`}>
        <Cabecalho tema={tema} setTema={setTema} />
        <main className="pagina-console-detalhe"><p className="console-carregando-texto">Carregando jogo...</p></main>
      </div>
    )
  }

  const emPromocao = jogo.desconto > 0
  const edicao = jogo.edicoes.find((e) => e.id === edicaoSelecionada)

  return (
    <div className={`app tema-${tema}`}>
      <Cabecalho tema={tema} setTema={setTema} />

      <main className="pagina-console-detalhe">
        <section
          className="console-hero"
          style={jogo.imagem_banner ? { '--console-banner': `url("${imagemConsole(jogo.imagem_banner, 1600)}")` } : undefined}
        >
          <div className="console-hero-conteudo">
            <Link to="/console" className="console-voltar">‹ Jogos de console</Link>
            <div className="console-hero-grade">
              {jogo.imagem && (
                <img className="console-hero-capa" src={imagemConsole(jogo.imagem, 720)} alt={`Capa de ${jogo.nome}`} />
              )}
              <div className="console-hero-info">
                <SelosPlataforma plataformas={jogo.plataformas} />
                <h1>{jogo.nome}</h1>
                <dl className="console-ficha">
                  {jogo.publicadora && (<><dt>Publicadora</dt><dd>{jogo.publicadora}</dd></>)}
                  {jogo.data_lancamento && (<><dt>Lançamento</dt><dd>{formatarData(jogo.data_lancamento)}</dd></>)}
                  {jogo.generos.length > 0 && (<><dt>Gêneros</dt><dd>{jogo.generos.join(', ')}</dd></>)}
                  {jogo.classificacao_indicativa && (<><dt>Classificação</dt><dd>{jogo.classificacao_indicativa}</dd></>)}
                </dl>
              </div>

              <aside className="console-caixa-preco">
                <span className="console-caixa-loja">PlayStation Store</span>
                <div className="console-caixa-valores">
                  {emPromocao && <span className="console-caixa-desconto">-{jogo.desconto}%</span>}
                  <div>
                    {emPromocao && <s>{formatarPrecoConsole(jogo.preco_base)}</s>}
                    <strong>{formatarPrecoConsole(jogo.preco_atual)}</strong>
                  </div>
                </div>
                {emPromocao && jogo.promocao_fim && (
                  <p className="console-caixa-nota">Promoção até {formatarData(jogo.promocao_fim, true)}</p>
                )}
                {(jogo.preco_assinante !== null || jogo.incluso_assinatura) && (
                  <p className="console-caixa-plus">
                    <span>PS Plus</span>
                    {jogo.incluso_assinatura
                      ? 'Incluso no catálogo da assinatura'
                      : `${formatarPrecoConsole(jogo.preco_assinante)} para assinantes`}
                  </p>
                )}
                {jogo.url_loja && (
                  <a className="console-botao-loja" href={jogo.url_loja} target="_blank" rel="noopener noreferrer">
                    Ver na PlayStation Store ↗
                  </a>
                )}
                <Link className="console-botao-previsao" to={`/previsoes?console=${jogo.id}`}>
                  Ver previsão de preço
                </Link>
                {jogo.preco_atualizado_em && (
                  <p className="console-caixa-nota">Preço consultado em {formatarData(jogo.preco_atualizado_em, true)}</p>
                )}
              </aside>
            </div>
          </div>
        </section>

        <div className="console-secoes">
          {jogo.edicoes.length > 0 && (
            <section className="console-secao">
              <h2>Edições à venda</h2>
              <div className="console-edicoes" role="list">
                {jogo.edicoes.map((item) => (
                  <button
                    type="button"
                    role="listitem"
                    key={item.id}
                    className={`console-edicao${item.id === edicaoSelecionada ? ' selecionada' : ''}`}
                    onClick={() => setEdicaoSelecionada(item.id)}
                    title="Ver o histórico de preço desta edição"
                  >
                    <span className="console-edicao-nome">
                      {item.nome}
                      <small>
                        {[TIPOS_EDICAO[item.tipo], item.plataformas.join(' / ')].filter(Boolean).join(' · ')}
                      </small>
                    </span>
                    <span className="console-edicao-preco">
                      {item.desconto > 0 && <span className="console-edicao-desconto">-{item.desconto}%</span>}
                      {item.desconto > 0 && <s>{formatarPrecoConsole(item.preco_base)}</s>}
                      <strong>{formatarPrecoConsole(item.preco_atual)}</strong>
                      {(item.preco_assinante !== null || item.incluso_assinatura) && (
                        <small className="console-edicao-plus">
                          PS Plus: {item.incluso_assinatura ? 'incluso' : formatarPrecoConsole(item.preco_assinante)}
                        </small>
                      )}
                    </span>
                  </button>
                ))}
              </div>
            </section>
          )}

          <section className="console-secao">
            <h2>Histórico de preço</h2>
            {edicao && <p className="console-secao-sub">{edicao.nome}</p>}
            {!historico ? (
              <p className="console-carregando-texto">Carregando histórico...</p>
            ) : registros.length === 0 ? (
              <p className="console-secao-sub">Ainda não há preços registrados para esta edição.</p>
            ) : (
              <>
                <div className="console-historico-resumo">
                  <div><span>Menor preço registrado</span><strong>{formatarPrecoConsole(menorRegistrado)}</strong></div>
                  <div><span>Registros desde</span><strong>{formatarData(registros[0].data_coleta)}</strong></div>
                  <div><span>Mudanças registradas</span><strong>{registros.length - 1}</strong></div>
                </div>
                {registros.length > 1 ? (
                  <GraficoPrecoConsole registros={registros} />
                ) : (
                  <p className="console-secao-sub">
                    O acompanhamento começou em {formatarData(registros[0].data_coleta)}. O gráfico aparece quando o preço mudar.
                  </p>
                )}
              </>
            )}
          </section>

          {jogo.descricao && (
            <section className="console-secao">
              <h2>Sobre o jogo</h2>
              <p className={`console-descricao${descricaoAberta ? ' aberta' : ''}`}>{jogo.descricao}</p>
              {jogo.descricao.length > 600 && (
                <button type="button" className="console-ler-mais" onClick={() => setDescricaoAberta((v) => !v)}>
                  {descricaoAberta ? 'Mostrar menos' : 'Ler mais'}
                </button>
              )}
            </section>
          )}
        </div>
      </main>
    </div>
  )
}

export default DetalhesConsole
