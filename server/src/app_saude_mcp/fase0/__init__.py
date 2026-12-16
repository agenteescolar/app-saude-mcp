"""Fase 0: comparar a rota A (Google Health API) e a rota C (exportação do Health Connect).

Nenhum módulo daqui grava valores de saúde em log. Os relatórios com valores vão só para
arquivos dentro de ``dados/``, que o ``.gitignore`` mantém fora do repositório.
"""

from pathlib import Path

#: Pasta padrão das saídas, relativa à raiz do repositório. Está no .gitignore.
PASTA_PADRAO_SAIDA = Path("dados") / "saida"

#: Fuso usado para decidir a que dia local pertence cada dado.
FUSO_PADRAO = "America/Sao_Paulo"
