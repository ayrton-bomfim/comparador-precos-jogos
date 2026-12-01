import { useMemo } from 'react'
import { formatarPrecoConsole } from '../servicos/console'
import '../paginas/Console.css'

function formatarData(iso) {
  return new Date(iso).toLocaleDateString('pt-BR', { day: '2-digit', month: '2-digit', year: 'numeric' })
}

function formatarEixo(valor) {
  return valor.toLocaleString('pt-BR', { style: 'currency', currency: 'BRL' })
}

// Gráfico em degraus do preço de uma edição de console. Os registros só marcam
// mudanças (formato de /api/console/jogos/{id}/historico): cada preço vale até
// o registro seguinte, e o último vale até hoje.
function GraficoPrecoConsole({ registros }) {
  const largura = 720
  const altura = 220
  const margem = { topo: 16, direita: 16, base: 28, esquerda: 72 }

  const serie = useMemo(() => {
    if (!registros.length) return []
    const ultimo = registros[registros.length - 1]
    return [...registros, { ...ultimo, data_coleta: new Date().toISOString() }]
  }, [registros])

  if (serie.length < 3) return null

  const tempos = serie.map((registro) => new Date(registro.data_coleta).getTime())
  const valores = serie.flatMap((registro) => [registro.preco_atual, registro.preco_sem_desconto].filter((v) => v !== null))
  const minimoT = Math.min(...tempos)
  const maximoT = Math.max(...tempos, minimoT + 86400000)
  const maiorValor = Math.max(...valores, 1)
  const topo = maiorValor * 1.1
  const x = (t) => margem.esquerda + ((t - minimoT) / (maximoT - minimoT)) * (largura - margem.esquerda - margem.direita)
  const y = (v) => altura - margem.base - (v / topo) * (altura - margem.topo - margem.base)

  let caminho = ''
  serie.forEach((registro, indice) => {
    const px = x(tempos[indice])
    const py = y(registro.preco_atual)
    caminho += indice === 0 ? `M${px},${py}` : `H${px}V${py}`
  })

  return (
    <svg className="console-grafico" viewBox={`0 0 ${largura} ${altura}`} role="img" aria-label="Gráfico do histórico de preço">
      {[0, 0.5, 1].map((fracao) => {
        const valor = maiorValor * fracao
        return (
          <g key={fracao}>
            <line x1={margem.esquerda} x2={largura - margem.direita} y1={y(valor)} y2={y(valor)} className="console-grafico-grade" />
            <text x={margem.esquerda - 8} y={y(valor) + 4} textAnchor="end" className="console-grafico-rotulo">
              {formatarEixo(valor)}
            </text>
          </g>
        )
      })}
      <path d={caminho} className="console-grafico-linha" />
      {serie.slice(0, -1).map((registro, indice) => (
        <circle key={`${registro.data_coleta}-${indice}`} cx={x(tempos[indice])} cy={y(registro.preco_atual)} r="3.5" className="console-grafico-ponto">
          <title>{`${formatarData(registro.data_coleta)}: ${formatarPrecoConsole(registro.preco_atual)}`}</title>
        </circle>
      ))}
      <text x={margem.esquerda} y={altura - 8} className="console-grafico-rotulo">{formatarData(serie[0].data_coleta)}</text>
      <text x={largura - margem.direita} y={altura - 8} textAnchor="end" className="console-grafico-rotulo">hoje</text>
    </svg>
  )
}

export default GraficoPrecoConsole
