import { API_URL, buscarComRetentativa } from './api'

const API_CONSOLE_URL = `${API_URL}/api/console`

async function lerJson(resposta, mensagemErro) {
  if (!resposta.ok) throw new Error(mensagemErro)
  return resposta.json()
}

export async function listarJogosConsole(parametros, sinal) {
  const consulta = new URLSearchParams()
  Object.entries(parametros).forEach(([chave, valor]) => {
    if (valor !== null && valor !== undefined && valor !== '') consulta.set(chave, valor)
  })
  const resposta = await buscarComRetentativa(`${API_CONSOLE_URL}/jogos?${consulta}`, { signal: sinal })
  return lerJson(resposta, 'Não foi possível carregar os jogos de console.')
}

export async function buscarVitrineConsole() {
  const resposta = await buscarComRetentativa(`${API_CONSOLE_URL}/vitrine`)
  return lerJson(resposta, 'Não foi possível carregar os destaques de console.')
}

export async function buscarJogoConsole(id) {
  const resposta = await buscarComRetentativa(`${API_CONSOLE_URL}/jogos/${id}`)
  if (resposta.status === 404) throw new Error('Jogo não encontrado.')
  return lerJson(resposta, 'Não foi possível carregar os dados do jogo.')
}

export async function buscarHistoricoConsole(id, edicaoId) {
  const sufixo = edicaoId ? `?edicao_id=${edicaoId}` : ''
  const resposta = await buscarComRetentativa(`${API_CONSOLE_URL}/jogos/${id}/historico${sufixo}`)
  return lerJson(resposta, 'Não foi possível carregar o histórico de preços.')
}

export function formatarPrecoConsole(valor) {
  if (valor === null || valor === undefined) return '—'
  if (Number(valor) === 0) return 'Grátis'
  return Number(valor).toLocaleString('pt-BR', { style: 'currency', currency: 'BRL' })
}

// Imagens da PS Store aceitam ?w= para baixar uma versão menor.
export function imagemConsole(url, largura = 480) {
  if (!url) return null
  return url.includes('?') ? url : `${url}?w=${largura}`
}
