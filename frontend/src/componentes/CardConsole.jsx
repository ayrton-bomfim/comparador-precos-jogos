import { useState } from 'react'
import { Link } from 'react-router-dom'
import SelosPlataforma from './SelosPlataforma'
import { formatarPrecoConsole, imagemConsole } from '../servicos/console'
import '../paginas/Console.css'

// Card de um jogo de console (área separada do PC), usado no catálogo de
// console e nos carrosséis da página inicial.
function CardConsole({ jogo }) {
  const [imagemFalhou, setImagemFalhou] = useState(false)
  const emPromocao = jogo.desconto > 0

  return (
    <Link to={`/console/${jogo.id}`} className="card-jogo card-jogo-clicavel card-console">
      <div className="imagem-jogo">
        {jogo.imagem && !imagemFalhou ? (
          <img
            src={imagemConsole(jogo.imagem)}
            alt={`Capa de ${jogo.nome}`}
            loading="lazy"
            decoding="async"
            onError={() => setImagemFalhou(true)}
          />
        ) : (
          <div className="imagem-jogo-indisponivel" aria-label="Imagem indisponível">Imagem indisponível</div>
        )}
        {emPromocao && <span className="selo-desconto">-{jogo.desconto}%</span>}
      </div>

      <div className="conteudo-card">
        <SelosPlataforma plataformas={jogo.plataformas} />
        <h3>{jogo.nome}</h3>

        <div className="console-card-precos">
          <div className="console-card-preco-principal">
            <span className="rotulo-plataforma console-rotulo-loja">PS Store</span>
            <span>
              {emPromocao && <s>{formatarPrecoConsole(jogo.preco_base)}</s>}
              <strong>{formatarPrecoConsole(jogo.preco_atual)}</strong>
            </span>
          </div>
          {(jogo.preco_assinante !== null || jogo.incluso_assinatura) && (
            <div className="console-card-plus">
              <span>PS Plus</span>
              <strong>{jogo.incluso_assinatura ? 'Incluso no catálogo' : formatarPrecoConsole(jogo.preco_assinante)}</strong>
            </div>
          )}
        </div>
      </div>
    </Link>
  )
}

export default CardConsole
