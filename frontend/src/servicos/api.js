export const API_URL = import.meta.env.VITE_API_URL || 'http://localhost:8000'
export const API_JOGOS_URL = `${API_URL}/api/jogos`

// Respostas que costumam ser passageiras: erro interno, gateway/proxy fora do ar
// e os códigos 52x do Cloudflare quando a API demora ou recusa a conexão.
const STATUS_TRANSITORIOS = new Set([408, 500, 502, 503, 504, 520, 521, 522, 523, 524])

function esperar(milissegundos, sinal) {
  return new Promise((resolve, reject) => {
    const temporizador = window.setTimeout(resolve, milissegundos)
    sinal?.addEventListener('abort', () => {
      window.clearTimeout(temporizador)
      reject(sinal.reason ?? new DOMException('A requisição foi cancelada.', 'AbortError'))
    }, { once: true })
  })
}

/**
 * `fetch` para leituras (GET) que tenta de novo quando a falha é passageira:
 * erro de rede, tempo limite estourado ou status da lista acima. Erros 4xx são
 * devolvidos na hora, como no fetch comum. Respeita o `signal` de quem chamou:
 * se ele for abortado, nada é repetido.
 *
 * Usar apenas em requisições idempotentes; envios (POST/PUT/DELETE) não devem
 * ser repetidos automaticamente.
 */
export async function buscarComRetentativa(
  url,
  opcoes = {},
  { tentativas = 3, tempoLimiteMs = 25000, esperaInicialMs = 800 } = {},
) {
  const sinalExterno = opcoes.signal

  for (let tentativa = 1; ; tentativa += 1) {
    if (sinalExterno?.aborted) {
      throw sinalExterno.reason ?? new DOMException('A requisição foi cancelada.', 'AbortError')
    }

    const controle = new AbortController()
    const repassarCancelamento = () => controle.abort(sinalExterno.reason)
    sinalExterno?.addEventListener('abort', repassarCancelamento, { once: true })
    let tempoEsgotado = false
    const temporizador = window.setTimeout(() => {
      tempoEsgotado = true
      controle.abort()
    }, tempoLimiteMs)

    try {
      const resposta = await fetch(url, { ...opcoes, signal: controle.signal })
      if (!STATUS_TRANSITORIOS.has(resposta.status) || tentativa >= tentativas) {
        return resposta
      }
    } catch (erro) {
      if (sinalExterno?.aborted) throw erro
      if (tentativa >= tentativas) {
        throw tempoEsgotado ? new Error('O servidor demorou demais para responder.') : erro
      }
    } finally {
      window.clearTimeout(temporizador)
    }

    sinalExterno?.removeEventListener('abort', repassarCancelamento)
    // Espera crescente entre as tentativas: 0,8 s, 1,6 s, 3,2 s...
    await esperar(esperaInicialMs * 2 ** (tentativa - 1), sinalExterno)
  }
}
