"""
Módulo de configuração do banco de dados.

Este módulo gerencia a conexão com o PostgreSQL, fornecendo
a engine, a fábrica de sessões e a base para os modelos SQLAlchemy.
"""

from sqlalchemy import create_engine
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
from .config import settings

# Engine de conexão com o banco de dados.
# pool_pre_ping testa a conexão antes de entregá-la à requisição: conexões que
# ficaram ociosas a noite toda e foram derrubadas (reinício do PostgreSQL, rede,
# firewall) são trocadas por novas, em vez de fazer a primeira visita do dia
# falhar com erro 500. pool_recycle renova as conexões periodicamente.
engine = create_engine(
    settings.DATABASE_URL,
    pool_pre_ping=True,
    pool_recycle=1800,
)

# Fábrica de sessões para interação com o banco
SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine
)

# Classe base para definição dos modelos ORM
Base = declarative_base()


def get_db():
    """
    Gerencia a sessão do banco de dados em requisições.

    Esta função é utilizada como dependência do FastAPI,
    garantindo que a sessão seja aberta antes da requisição
    e fechada após seu término.

    Yields:
        Session: Sessão ativa do SQLAlchemy.
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()