"""
Aplica as alterações de estrutura em bancos que já existem.

Cada migração pode ser executada mais de uma vez sem efeito colateral.
Instalações novas não precisam disto: criar_tabelas.py já cria tudo atualizado.

Execução, a partir da raiz do projeto:

    python -m backend.ferramentas.migrar_banco            (banco do .env)
    set DESCTRL_ENV=dev && python -m backend.ferramentas.migrar_banco   (banco local)
"""

from sqlalchemy import text

from ..banco_dados import engine
from ..servicos.busca_jogos import expressao_nome_busca

MIGRACOES = [
    (
        "2026-11-17: vitrine aceita indicações da curadoria na seção da comunidade",
        """
        ALTER TABLE vitrine_itens DROP CONSTRAINT IF EXISTS vitrine_itens_tipo_check;
        ALTER TABLE vitrine_itens ADD CONSTRAINT vitrine_itens_tipo_check CHECK (
            tipo IN ('estudio_brasileiro', 'jogo_brasileiro', 'oportunidade', 'curadoria_comunidade')
        );
        ALTER TABLE vitrine_itens DROP CONSTRAINT IF EXISTS vitrine_item_conteudo;
        ALTER TABLE vitrine_itens ADD CONSTRAINT vitrine_item_conteudo CHECK (
            (tipo = 'estudio_brasileiro' AND nome IS NOT NULL AND jogo_id IS NULL)
            OR (tipo IN ('jogo_brasileiro', 'oportunidade', 'curadoria_comunidade') AND jogo_id IS NOT NULL)
        );
        """,
    ),
    (
        "2026-11-17: visão materializada com o preço atual de cada jogo por loja",
        """
        CREATE MATERIALIZED VIEW IF NOT EXISTS precos_atuais AS
        WITH ultimo AS (
            SELECT DISTINCT ON (jogo_id, loja)
                jogo_id,
                CASE WHEN lower(plataforma) = 'steam' THEN 'steam' ELSE 'epic' END AS loja,
                preco_atual,
                desconto
            FROM historico_precos
            WHERE lower(plataforma) IN ('steam', 'epic', 'epic games', 'epic games store')
            ORDER BY jogo_id, loja, data_coleta DESC
        )
        SELECT
            jogo_id,
            max(preco_atual) FILTER (WHERE loja = 'steam') AS preco_steam,
            max(desconto) FILTER (WHERE loja = 'steam') AS desconto_steam,
            max(preco_atual) FILTER (WHERE loja = 'epic') AS preco_epic,
            max(desconto) FILTER (WHERE loja = 'epic') AS desconto_epic
        FROM ultimo
        GROUP BY jogo_id;
        CREATE UNIQUE INDEX IF NOT EXISTS precos_atuais_jogo_id ON precos_atuais (jogo_id);
        """,
    ),
    (
        "2026-11-23: identidade entre lojas (ITAD) e registro de mesclagens",
        """
        ALTER TABLE jogos ADD COLUMN IF NOT EXISTS itad_id VARCHAR(40);
        CREATE INDEX IF NOT EXISTS ix_jogos_itad_id ON jogos (itad_id);
        CREATE TABLE IF NOT EXISTS mesclagens_jogos (
            id BIGSERIAL PRIMARY KEY,
            jogo_mantido_id INTEGER NOT NULL,
            jogo_removido_id INTEGER NOT NULL,
            nome_mantido VARCHAR(255),
            nome_removido VARCHAR(255),
            steam_id VARCHAR(50),
            epic_id VARCHAR(255),
            itad_id VARCHAR(40),
            criterio VARCHAR(40) NOT NULL,
            detalhes JSONB,
            criado_em TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """,
    ),
    (
        "2026-11-24: marcos da atualização diária do catálogo",
        """
        CREATE TABLE IF NOT EXISTS controle_coleta (
            chave VARCHAR(60) PRIMARY KEY,
            valor TEXT NOT NULL,
            atualizado_em TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS ix_jogos_steam_disponibilidade_br
            ON jogos (steam_disponibilidade_br);
        """,
    ),
    (
        "2026-11-24: sequências de ID alinhadas ao maior ID gravado",
        # Algumas cargas antigas gravaram IDs explícitos sem avançar a
        # sequência (epic_catalogo e epic_ofertas estavam ~40 IDs atrás), e
        # o cadastro de jogos novos da Epic falhava com chave duplicada.
        # Só avança: nunca volta uma sequência.
        """
        SELECT setval(seq, GREATEST(maior, ultimo))
        FROM (
            SELECT 'epic_catalogo_id_seq'::regclass AS seq,
                   (SELECT coalesce(max(id), 1) FROM epic_catalogo) AS maior,
                   (SELECT last_value FROM epic_catalogo_id_seq) AS ultimo
            UNION ALL
            SELECT 'epic_ofertas_id_seq'::regclass,
                   (SELECT coalesce(max(id), 1) FROM epic_ofertas),
                   (SELECT last_value FROM epic_ofertas_id_seq)
            UNION ALL
            SELECT 'steam_catalogo_id_seq'::regclass,
                   (SELECT coalesce(max(id), 1) FROM steam_catalogo),
                   (SELECT last_value FROM steam_catalogo_id_seq)
            UNION ALL
            SELECT 'jogos_id_seq'::regclass,
                   (SELECT coalesce(max(id), 1) FROM jogos),
                   (SELECT last_value FROM jogos_id_seq)
        ) AS s;
        """,
    ),
    (
        "2026-11-30: avisos no site ligados por padrão e alertas sem favorito removidos",
        # Contas que nunca mexeram nas preferências ficavam com os avisos no site
        # desligados (só eram ligados quando o usuário abria o Perfil). Quem já
        # escolheu (notificacao_preferencias_configuradas) não é alterado.
        # Alertas de jogos que saíram dos favoritos não aparecem mais em lugar
        # nenhum do site; agora a remoção do favorito também apaga o alerta.
        """
        ALTER TABLE usuarios ALTER COLUMN notificacao_site SET DEFAULT TRUE;
        UPDATE usuarios SET notificacao_site = TRUE
        WHERE NOT notificacao_preferencias_configuradas AND NOT notificacao_site;
        DELETE FROM alertas_preco a
        WHERE NOT EXISTS (
            SELECT 1 FROM favoritos f
            WHERE f.usuario_id = a.usuario_id AND f.jogo_id = a.jogo_id
        );
        """,
    ),
    (
        "2026-12-01: índice da busca por nome sem acentos, símbolos e pontuação",
        # A busca do catálogo compara o nome normalizado (servicos/busca_jogos.py);
        # sem este índice de trigramas ela leria a tabela inteira a cada consulta.
        f"""
        CREATE INDEX IF NOT EXISTS ix_jogos_nome_busca_trgm
            ON jogos USING gin (({expressao_nome_busca("nome")}) gin_trgm_ops);
        """,
    ),
    (
        "2026-12-01: área de jogos de console (PlayStation), separada do catálogo de PC",
        """
        CREATE TABLE IF NOT EXISTS console_jogos (
            id SERIAL PRIMARY KEY,
            loja VARCHAR(20) NOT NULL DEFAULT 'playstation',
            id_loja VARCHAR(60) NOT NULL,
            nome VARCHAR(255) NOT NULL,
            plataformas JSONB,
            generos JSONB,
            publicadora VARCHAR(255),
            data_lancamento DATE,
            classificacao_indicativa VARCHAR(60),
            descricao TEXT,
            imagem_capa VARCHAR(500),
            imagem_banner VARCHAR(500),
            url_loja VARCHAR(500),
            posicao_loja INTEGER,
            edicao_principal_id VARCHAR(80),
            preco_atual NUMERIC(10, 2),
            preco_base NUMERIC(10, 2),
            desconto INTEGER NOT NULL DEFAULT 0,
            preco_assinante NUMERIC(10, 2),
            incluso_assinatura BOOLEAN NOT NULL DEFAULT FALSE,
            gratuito BOOLEAN NOT NULL DEFAULT FALSE,
            promocao_fim TIMESTAMPTZ,
            preco_atualizado_em TIMESTAMPTZ,
            jogo_pc_id INTEGER REFERENCES jogos(id) ON DELETE SET NULL,
            ligacao_criterio VARCHAR(40),
            ligacao_confianca NUMERIC(4, 3),
            ativo BOOLEAN NOT NULL DEFAULT TRUE,
            visualizacoes INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_console_jogos_loja_id UNIQUE (loja, id_loja)
        );
        CREATE INDEX IF NOT EXISTS ix_console_jogos_id ON console_jogos (id);
        CREATE INDEX IF NOT EXISTS ix_console_jogos_preco_atual ON console_jogos (preco_atual);
        CREATE INDEX IF NOT EXISTS ix_console_jogos_desconto ON console_jogos (desconto);
        CREATE INDEX IF NOT EXISTS ix_console_jogos_jogo_pc_id ON console_jogos (jogo_pc_id);
        CREATE INDEX IF NOT EXISTS ix_console_jogos_ativo ON console_jogos (ativo);
        ALTER TABLE console_jogos ADD COLUMN IF NOT EXISTS posicao_loja INTEGER;
        CREATE INDEX IF NOT EXISTS ix_console_jogos_posicao_loja ON console_jogos (posicao_loja);

        CREATE TABLE IF NOT EXISTS console_edicoes (
            id SERIAL PRIMARY KEY,
            console_jogo_id INTEGER NOT NULL REFERENCES console_jogos(id) ON DELETE CASCADE,
            id_loja VARCHAR(80) NOT NULL UNIQUE,
            nome VARCHAR(255) NOT NULL,
            tipo VARCHAR(40),
            plataformas JSONB,
            preco_atual NUMERIC(10, 2),
            preco_base NUMERIC(10, 2),
            desconto INTEGER NOT NULL DEFAULT 0,
            preco_assinante NUMERIC(10, 2),
            incluso_assinatura BOOLEAN NOT NULL DEFAULT FALSE,
            gratuito BOOLEAN NOT NULL DEFAULT FALSE,
            promocao_fim TIMESTAMPTZ,
            ativo BOOLEAN NOT NULL DEFAULT TRUE,
            atualizado_em TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS ix_console_edicoes_id ON console_edicoes (id);
        CREATE INDEX IF NOT EXISTS ix_console_edicoes_console_jogo_id ON console_edicoes (console_jogo_id);

        CREATE TABLE IF NOT EXISTS console_historico_precos (
            id BIGSERIAL PRIMARY KEY,
            edicao_id INTEGER NOT NULL REFERENCES console_edicoes(id) ON DELETE CASCADE,
            preco_atual NUMERIC(10, 2) NOT NULL,
            preco_base NUMERIC(10, 2),
            desconto INTEGER NOT NULL DEFAULT 0,
            preco_assinante NUMERIC(10, 2),
            promocao_fim TIMESTAMPTZ,
            data_coleta TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        ALTER TABLE console_historico_precos ADD COLUMN IF NOT EXISTS promocao_fim TIMESTAMPTZ;
        CREATE INDEX IF NOT EXISTS ix_console_historico_precos_edicao_id
            ON console_historico_precos (edicao_id);
        """,
    ),
]


def migrar():
    with engine.begin() as conexao:
        banco = conexao.execute(text("SELECT current_database()")).scalar()
        print(f"Banco: {banco}")
        for descricao, sql in MIGRACOES:
            conexao.execute(text(sql))
            print(f"  OK  {descricao}")
    print("Migrações concluídas.")


if __name__ == "__main__":
    migrar()
